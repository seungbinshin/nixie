# Nixie

SK hynix 구성원을 위한 개인형 업무 Agent입니다. 코딩 도구가 아닙니다. Pickle처럼 일상 업무를 대신 처리하는 "사내 업무 expert"입니다.
- 소유자 1명당 Agent 1개가 있습니다. Agent끼리는 A2A Protocol(JSON-RPC 2.0 over HTTP)로 통신합니다.
- Agent 간 대화는 사람이 읽을 수 있습니다. 소유자는 대화를 읽기만 하고, 대화에 개입할 수 없습니다.

## 구조
```
person ─HTTPS─▶ proxy (nginx) ──auth_request──▶ oauth2-proxy ──▶ 사내 IdP (OIDC)
                 │  정적 웹 UI (web/dist)
                 │  X-Auth-Request-User (클라이언트 값은 덮어씀) + X-Nixie-Proxy-Secret
                 ▼
            ┌──────────── always on (게시 포트 없음) ─────┐
            │ gateway:8080 (/u/<user>/...)                │──start/stop──▶ [sandbox: agent of <user>]  (container / Kata / Firecracker)
peer  ──▶  │  · /owner  사람(SSO 식별자)                 │                   │ mounts ONLY <users_root>/<user>/
agents     │  · /a2a    에이전트(피어 토큰)              │                   │ API ─▶ in-house services (room, HR, approval, search, ITSM)
adapters ─▶│  · /ingest 사내 수집 어댑터(서비스 토큰)    │                   │ CLI ─▶ allow-listed programs in workspace/
            │  · 실시간 스트림(디스크에서 읽음, 깨우지 않음)│                   │ LLM ─▶ fast tier | pro tier
            │  · Agent Card from disk, idle reaper        │
            │ browser-pool (Chromium x N)                 │◀──lease per job──
            └─────────────────────────────────────────────┘
disk (permanent): <users_root>/<user>/{agent.yaml, secrets.env, data/nixie.db, workspace/, browser/storage_state.json}
```

## 설계 요구 사항과 구현
| 요구 사항 | 구현 | 검증 |
|---|---|---|
| 1. 사용자별 상시 샌드박스 없음. 디스크만 유지하고, 요청이 오면 컨테이너/microVM을 띄우고 유휴 시간이 지나면 내림 | `nixie/sandbox.py`, `nixie/gateway.py`. 게이트웨이가 `/u/<user>/...` 요청을 받으면 샌드박스를 시작합니다. 유휴 시간(`--idle-seconds`)이 지나면 reaper가 종료합니다. 처리 중인 요청이 있으면 종료하지 않습니다. Agent Card는 디스크의 설정으로 응답하므로 탐색 요청은 샌드박스를 깨우지 않습니다. Backend: `process`(개발), `container`(docker/nerdctl/podman, `--runtime`으로 `runc`, `io.containerd.kata.v2`, `runsc`, `aws.firecracker` 선택). 컨테이너는 `--read-only`, `--cap-drop ALL`, `no-new-privileges`, CPU·메모리 제한, 디스크 소유자 uid로 실행합니다. | `tests/test_sandbox.py`: 요청 시 기동 → 유휴 종료 → 재기동 후 승인 대기 상태 유지(디스크), A2A 요청이 상대 샌드박스를 깨움. Docker(runc) 컨테이너로 같은 수명 주기 확인 |
| 2. 샌드박스에 Chromium 없음. 필요할 때만 공용 워커 풀에서 빌리고, 사용자 프로필/쿠키만 마운트 | `nixie/browser_pool.py`. 풀이 Chromium 워커 N개를 유지합니다. 작업 1건마다 워커 1개를 빌리고, 새 browser context에 그 사용자의 `browser/storage_state.json`(쿠키, localStorage)만 넣습니다. 작업 후 프로필을 사용자 디스크에 다시 쓰고 context를 닫습니다. 단계는 고정 DSL(goto, click, fill, select, press, wait_for, text)이고 임의 JavaScript는 없습니다. 허용 도메인 밖의 요청은 차단합니다. Agent 이미지(`Dockerfile`)에는 브라우저가 없습니다. | `tests/test_browser_pool.py`(실제 Chrome): SSO 쿠키가 다음 lease에서도 유지, 다른 사용자에게는 보이지 않음, 도메인·사용자 ID·토큰 검사 |
| 3. API/CLI로 가능하면 shell에서 처리. 실제 클릭이 필요할 때만 브라우저 | `nixie/tools.py`. skill마다 경로를 여러 개 정의하고, 항상 API → CLI → 브라우저 순서로 시도합니다. 브라우저 경로는 API와 CLI 경로가 모두 없을 때만 사용합니다. API 오류(4xx/5xx)는 브라우저로 넘어가지 않습니다. CLI는 allowlist 프로그램만 shell 해석 없이 실행합니다(`argv`). 범용 `browse` 도구는 이유가 있어야 하고, API가 있는 호스트에는 거부됩니다. | `tests/test_tasks.py`: API 우선, API 없으면 CLI, 둘 다 없을 때만 브라우저로 사내 포털 양식 제출 |
| 4. 코딩 도구가 아닌 사내 업무 expert. 필요할 때 사내 고성능 모델 연결 | `nixie/skills/hynix-work.yaml`: 회의실 조회·예약, 휴가 신청·잔여 조회, 결재 대기, 사내 문서·규정 검색, IT 요청. 되돌릴 수 없는 작업(`confirm: true`)은 소유자 승인 후 실행합니다. `nixie/models.py`: 기본은 `fast` tier입니다. 문서 요약 같은 무거운 작업, 긴 문맥, 긴 도구 루프, `fast` 실패 시에만 `pro` tier로 올립니다. `max_tier`로 상한을 정합니다. `pro`는 Kimi K3.1 Pro(`kimi-k3.1-pro`) 또는 DeepSeek V4.1 Flash 수준의 사내 OpenAI 호환 엔드포인트입니다. `extra`로 `reasoning_effort` 같은 모델별 값을 전달합니다. | `tests/test_models.py`: 기본 fast, 조건별 pro 승격, 실패 시 승격, 상한 적용, 문서 검색 후 요약만 pro 사용. `tests/test_tasks.py`: 승인 전 미실행 |

## 파일럿 (사용자 5명, 에이전트 간 방 5개)
| 요구 사항 | 구현 | 검증 |
|---|---|---|
| 사용자 5명, 방은 최대 2인, 에이전트 간 방 5개 | `nixie pilot init --plan examples/pilot/plan.yaml`(`nixie/pilot.py`). 방 1개 = 에이전트 2개. 참여자가 2명이 아니면 거부합니다. 사용자마다 `agent.yaml`(비밀 없음)과 `secrets.env`(권한 600, 그 사용자 샌드박스에만 마운트)를 만듭니다. 방 토큰은 두 사용자가 공유합니다. 다시 실행해도 토큰은 유지됩니다. | `tests/test_pilot.py::test_plan_makes_five_rooms_of_two` |
| API 위치 `http://gateway:8080/u/<user>/...` | 그대로 유지. 에이전트 간 호출도 같은 주소의 `/a2a`를 사용합니다. 게이트웨이는 게시 포트가 없습니다. | |
| 인증: X-Owner-Token 또는 nixie_session → SSO | 게이트웨이 `--auth token|both|sso`. `token`: 소유자 토큰 또는 `nixie_session` 쿠키(SSO 전, 1회용 로그인 링크 `nixie login-link`). `both`: 전환 기간. `sso`: 프록시 헤더만 허용. | `test_login_link_session_cookie_and_logout`, `test_sso_mode_refuses_token_and_cookie` |
| SSO 프록시(oauth2-proxy) 앞단, 식별자는 X-Auth-Request-User | `deploy/nginx/templates/nixie.conf.template`, `deploy/oauth2-proxy/oauth2-proxy.cfg`. nginx가 `proxy_set_header`로 클라이언트가 보낸 X-Auth-Request-User를 덮어씁니다. 게이트웨이는 X-Nixie-Proxy-Secret이 맞을 때만 이 헤더를 신뢰합니다. | `tests/test_edge_proxy.py`(실제 nginx): 위조 헤더 무시, `_` 변형 헤더 제거 |
| 에이전트는 헤더를 신뢰 경계로, 위조 방지 | 게이트웨이가 샌드박스를 시작할 때마다 비밀 값(`NIXIE_GATEWAY_SECRET`)을 새로 만들어 그 샌드박스에만 줍니다. 에이전트는 이 값이 같을 때만 X-Auth-Request-User를 믿고, 값이 `sso_user`와 같아야 소유자로 인정합니다. 다른 샌드박스는 이 값을 모르므로 위조할 수 없습니다. 게이트웨이 비밀(`NIXIE_ADMIN_TOKEN`, `NIXIE_SESSION_SECRET`, `NIXIE_PROXY_SECRET`)은 샌드박스에 전달하지 않습니다. | `test_sandbox_trusts_identity_only_with_its_gateway_secret`, `test_sso_header_trusted_only_from_proxy` |
| /owner(사람)와 /a2a(에이전트) 인증 경로 분리 | `/u/<user>/owner`: SSO 식별자/세션/토큰. `/u/<user>/a2a`: 메시지 안의 피어 토큰만. `/u/<user>/ingest`: 어댑터 서비스 토큰. 게이트웨이는 사람의 자격 증명(쿠키, 토큰, 식별 헤더)을 샌드박스로 보내지 않습니다. 그 밖의 경로는 404입니다. nginx는 `/a2a`, `/ingest`, `/.well-known`, `/admin`을 외부에서 막습니다. | `test_internal_paths_are_closed_at_the_edge` |
| 로그아웃 시 프록시 세션과 nixie_session 함께 정리 | `/auth/logout`: `nixie_session` 삭제, `Clear-Site-Data`, 그다음 `/oauth2/sign_out`(프록시 쿠키 삭제)로 이동. IdP 로그아웃까지 하려면 `NIXIE_LOGOUT_URL`에 IdP `end_session_endpoint`를 `rd`로 넣습니다. | `test_logout_clears_both_sessions` |
| 시간대 Asia/Seoul, 저장 UTC ISO 8601, 표기 KST | `nixie/timeutil.py`. DB와 A2A 데이터는 `2026-11-17T04:00:00Z` 형식입니다. 오프셋 없는 입력은 KST로 해석합니다. 에이전트 간 대화 문장과 UI는 KST로 표시합니다(`11/17 13:00–14:00 KST`). | `test_rooms_notifications_realtime_and_single_approval`, `web/src/__tests__/time.test.ts` |
| 에이전트 수명: 요청 시 기동, 유휴 시 종료 | 기존 구조 유지. 실시간 스트림은 게이트웨이가 사용자 디스크의 변경 피드(`changes` 테이블)를 읽어서 보냅니다. 그래서 화면을 열어 두어도 샌드박스가 종료되고 메모리가 해제됩니다. | `test_stream_does_not_keep_agent_alive` |
| 동일 작업 승인 2번 → 1번만 전달 | 서버: 승인 상태를 원자적으로 `pending → approving`으로 바꾼 요청 1개만 실행합니다. 같은 결정의 두 번째 요청은 첫 결과(`duplicate: true`), 반대 결정은 409. UI: 요청 중 버튼 비활성화, 같은 키 단일 실행. | 동시 요청 2개 → 실행 1번(`meeting.confirm` 1줄, 일정 1개). UI E2E: 키보드 Enter 2번 → 1번 |
| 웹 UI(별도 저장소, 정적 빌드) | `web/`(독립 프로젝트, `git subtree split --prefix web`로 분리). 자세한 내용은 `web/README.md`. | `tests/test_web_ui.py`, Lighthouse |
| Lighthouse 접근성 90 이상, 콘솔 오류 없음 | 3개 화면 × 모바일/데스크톱: 접근성 100, 권장 사항 100, `errors-in-console` 통과 | Lighthouse 12.8 |
| Windows 데스크톱 웹앱 | PWA(manifest, 서비스 워커, 아이콘, `launch_handler`, 바로 가기, 작업 표시줄 배지, 데스크톱 알림) | `test_pwa_installable_and_sso_redirect`: Chromium 설치 가능 오류 0 |
| 사내 시스템 수집 어댑터, 메일(mailbrief) | 어댑터는 사내에서 구현합니다. 연결 계약: `POST /u/<user>/ingest/notifications`(헤더 `X-Ingest-Token`, 내부망 전용). 아래 "수집 어댑터 계약"을 참고합니다. | `test_stream_does_not_keep_agent_alive`(수집 → 알림함 → 실시간) |

### 소유자 API (웹 UI가 사용)
| 메서드 | 경로 (`/u/<user>/owner` 기준) | 설명 |
|---|---|---|
| GET | `/auth/me` (게이트웨이) | 로그인 사용자, API 경로, 스트림 경로. 샌드박스를 깨우지 않음 |
| GET | `/stream` | Server-Sent Events. `change`의 주제는 `room`, `chat`, `approval`, `notification`, `archive`, `deletion`입니다. |
| GET | `/rooms`, `/rooms/{room_id}` | 방 목록(최근 활동 순, 참여자, 마지막 메시지, 미읽음), 방 대화(읽기 전용) |
| POST | `/rooms/{room_id}/read` | 읽음 위치 이동. 대화에 쓰지 않음 |
| GET, POST | `/chat` | 내 에이전트와의 대화 기록, 메시지 보내기 |
| GET, POST | `/memories` | 메모리 이력과 메타데이터 조회, 새 메모리 저장 |
| PATCH | `/memories/{id}` | 기존 메모리의 출처, 확신도, 유효 기간, 고정 및 확인 상태 수정 |
| GET | `/archive`, `/archive/{id}` | 보관 문서 검색 및 상세 조회 |
| GET, POST | `/deletions` | 삭제 전파 내역 조회 및 소유자 삭제 요청 |
| GET | `/approvals?status=pending` | 승인 대기(요약 문장 포함) |
| POST | `/approvals/{id}/approve`, `/decline` | 1번만 실행. 반복 요청은 `duplicate: true`, 반대 결정은 409 |
| GET, POST | `/notifications`, `/notifications/{id}/read`, `/notifications/read-all` | 알림함 |

쿠키 인증으로 상태를 바꾸는 요청에는 `X-Nixie-Request: 1` 헤더가 필요합니다(CSRF 방지).

### 소유자 메모리

공개 구현과 별도 운영 구현이 함께 지켜야 할 요청·응답 형식과 검색 순서는 [메모리 API와 Archive 검색 호환성 계약](docs/memory-archive-contract.md)에 정리했습니다.

기존 `POST /owner/memories` 요청은 `text`와 선택 항목 `visibility`만으로도 저장되며 응답은 `{"id": "..."}`입니다.
기본 공개 범위는 `private`입니다. `GET`은 만료·대체된 이력을 포함해 기존 네 필드와 아래 정보를 반환합니다.
기존 SQLite `memories` 테이블은 그대로 유지하고 메타데이터는 `memory_metadata`에 저장합니다. 삭제 요청이 반영된 항목은 이력과 에이전트 문맥에서 제외됩니다.

| 필드 | 동작 |
|---|---|
| `source`, `confidence` | 출처는 1~128자입니다. 기존 행은 `legacy`, 새 행의 기본값은 `owner`입니다. 확신도는 0~1이며 미지정은 `null`입니다. |
| `valid_from`, `valid_to` | 시작 시각부터 종료 시각 직전까지 유효합니다. ISO 8601에 오프셋이 없으면 소유자 시간대를 사용하며 UTC로 저장합니다. |
| `supersedes_id`, `superseded_by_id` | 새 항목에 이전 ID를 지정합니다. 후속 ID는 조회 전용입니다. 대체 항목의 시작을 생략하면 생성 시각에 대체됩니다. 후속 항목이 만료돼도 이전 항목은 자동 복원되지 않습니다. |
| `pinned`, `user_confirmed` | 기본값은 모두 `false`입니다. 직접 입력한 `/remember`는 확인된 항목입니다. 모델의 `remember` 도구는 출처가 `agent`이며 확인이나 고정을 지정할 수 없습니다. |

예를 들어 다음 요청 본문은 특정 시점부터 기존 기록을 대체합니다. `supersedes_id`에는 실제 이전 ID를 넣습니다.

```json
{"text":"회의는 수요일 오전입니다","source":"owner","confidence":0.95,"pinned":true,
 "user_confirmed":true,"valid_from":"2027-01-01T09:00:00+09:00","supersedes_id":"previous-id"}
```

`PATCH`는 보낸 필드만 수정합니다. `confidence`와 시각은 `null`로 지울 수 있습니다. 대체 항목의 시작을 지우면 생성 시각을 사용합니다.
본문과 대체 관계는 새 항목으로 변경합니다. 이미 후속 항목이 있으면 그 후속 항목을 대체합니다.

에이전트 설정 파일에서 요청별 메모리 한도를 지정할 수 있습니다. 아래 값이 기본값입니다.

```yaml
memory_context:
  max_chars: 1600
  max_items: 8
```

유효 기간과 공유 범위를 먼저 적용합니다. 한국어 조사와 일부 한영 동의어를 처리한 뒤 요청과 일치하는 항목만 고릅니다.
고정·확인 표시가 많은 순서로 우선하고 동률이면 단어 일치 점수, 확신도(미지정은 0.5), 생성 시각 순으로 정렬합니다.
중복은 한 번만 넣고, 남은 한도보다 긴 항목은 건너뜁니다. 외부 검색 서비스나 임베딩은 사용하지 않습니다.
설정의 `facts`도 모델에 보낼 때 같은 한도를 적용합니다. 한도는 JSON 구분자와 이스케이프를 포함한 메모리 본문에 적용되며,
전체 대화나 도구 결과의 한도와는 별개입니다. 최대 8,192자와 32건까지 설정할 수 있고, 한쪽을 0으로 설정하면 자동 주입이 꺼집니다.
메모리 저장 작업의 위키 사본과 후속 메모는 자동 첨부에서 제외합니다. 직접 위키를 검색하면 원본을 볼 수 있습니다.

### 수집 어댑터 계약
사내 시스템 어댑터와 메일 수집(mailbrief 기반)은 이 계약으로 알림을 넣습니다. 경로는 내부망에서만 열려 있습니다.
```bash
curl -X POST http://gateway:8080/u/user1/ingest/notifications \
  -H "X-Ingest-Token: <user1의 secrets.env INGEST_TOKEN>" -H 'Content-Type: application/json' \
  -d '{"items":[{"title":"결재 요청: 장비 구매","body":"...","kind":"approval","source":"approval",
                 "external_id":"A-9","source_url":"https://approval.example/doc/A-9"}]}'
```
- `source_url`은 http/https만 허용합니다.
- 같은 `source` + `external_id`는 1번만 저장합니다. 다시 보내도 됩니다.
- 요청은 그 사용자의 샌드박스를 깨웁니다. 열린 웹 UI는 실시간으로 알림을 받습니다.

## 파일럿 2차 개선 (사용자 의견 반영)
| 의견 | 구현 | 검증 |
|---|---|---|
| 1. 사내 사이트 접근 안 됨 | 사내 네트워크 문제입니다. 이 저장소에서 바꿀 부분은 없습니다. | |
| 2. Markdown 형식 글이 그대로 보임 | 웹 UI가 Markdown(GitHub 형식: 굵게, 목록, 표, 코드)을 표시합니다. 원시 HTML은 표시하지 않습니다. 링크는 http/https만 허용하고, 다른 시스템 링크는 새 탭에서 엽니다. | `web/src/__tests__/customize.test.tsx` |
| 3. 글꼴(굴림처럼 보임) | 둥근 글꼴을 웹 빌드에 넣었습니다(외부 CDN 없음, SIL OFL): 본문 고운돋움, 제목 주아. 설정에서 주아, 동글, 시스템 글꼴을 고를 수 있습니다. | E2E: 글꼴 변경 |
| 4. 색상 선택 자유도 | "꾸미기" 창: 테마 색 8개 + 직접 고르기(모든 색), 밝게/어둡게/시스템, 글꼴. 어떤 색을 골라도 글자·버튼 대비가 4.5:1 이상이 되도록 색을 자동 조정합니다. 설정은 사용자 디스크(`profile.json`)에 저장하므로 다른 PC에서도 같습니다. | 단위 테스트: 14개 색 × 밝게/어둡게 대비 검사 |
| 5. 캐릭터(하댕이/하냥이), 프로필 사진과 이름 | 원본 캐릭터 2종(SVG): 하댕이(강아지, 기본), 하냥이(고양이). 목걸이는 테마 색을 따릅니다. 첫 방문에 캐릭터를 고릅니다. 기본 이름은 캐릭터 이름이고 자유롭게 바꿉니다(1~20자). "내 에이전트" 대화 상단 가운데에 프로필 사진과 이름표를 표시합니다(참고 이미지 배치: 왼쪽 원형 메뉴, 오른쪽 "꾸미기"). 에이전트 간 대화에도 양쪽 에이전트의 캐릭터와 이름을 표시합니다(Agent Card 확장 `https://nixie.dev/a2a/ext/profile/v1`, 디스크에서 읽으므로 상대 에이전트를 깨우지 않음). | `tests/test_workspace.py`, E2E |
| 6. 영역 최소화/최대화 | 대화방, 대화, 승인 대기, 알림함마다 최소화(머리글만 남김)와 최대화(창 전체) 버튼이 있습니다. `Esc`로 원래 크기로 돌아갑니다. 최소화 상태는 브라우저에 기억합니다. | E2E: 키보드로 최소화·최대화 |
| 7. 작업 중에도 다른 요청 | 입력창이 잠기지 않습니다. 요청은 서버에서 동시에 처리됩니다. 응답은 해당 요청을 가리킵니다(`reply_to`). 처리 중인 요청 수를 표시합니다. | 느린 LLM으로 요청 2개 동시 처리(2초가 아닌 약 1초), E2E |
| 8. 업무 자동 아카이브(수정 불가, 로컬 wiki, 에이전트 검색) | 아래 "업무 위키" 참고. | `tests/test_workspace.py`, `web/src/__tests__/wikiSync.test.ts`, E2E |

### 업무 위키 (자동 아카이브)
- **보관 대상:** 동작이 있는 요청(업무 실행, 일정 조율, 질문, 메모, 명령), 승인·거절 결정, 에이전트 간 일정 확정·거절(대화 기록 포함). 단순 조회(`/help`, `/approvals`)는 보관하지 않습니다.
- **수정 불가:** 문서는 추가만 됩니다. SQLite 트리거가 수정·삭제를 막고, 해시 체인으로 무결성을 검사합니다. 사용자 디스크의 파일 사본(`<home>/archive/docs/<id>.md`)은 읽기 전용(0444)입니다. API로 원본을 수정하거나 물리적으로 지울 수 없습니다. [삭제 요청](#삭제-요청과-검색-경계)으로 조회와 사용을 중단할 수 있습니다.
- **발전하는 구조:** 문서마다 같은 주제의 이전 문서를 연결합니다. 내용을 보충하려면 "후속 메모"를 추가합니다. 후속 메모는 원문을 가리키는 새 문서이고, 원문은 바뀌지 않습니다. 주제별 목차와 역링크가 생깁니다.
- **로컬 컴퓨터:** 웹 UI의 "로컬 폴더에 저장"(Edge/Chrome, File System Access API)이 PC 폴더에 Markdown 위키(`index.md`, `topics/`, `docs/`)를 씁니다. 새 문서가 보관되면 자동으로 동기화합니다(권한이 있을 때). PC에서 고친 보관 문서는 다음 동기화 때 원본으로 되돌립니다. 다른 브라우저는 "ZIP 내려받기"를 사용합니다. Obsidian 같은 Markdown 도구로 열 수 있습니다.
- 에이전트는 관련 보관 문서를 최대 3개까지 자동으로 참고합니다. 메모리 저장 사본과 그 후속 메모는 자동 검색에서 제외합니다. 직접 검색하려면 `/wiki <검색어>`를 사용합니다.
- 문서 조회는 `GET /owner/archive/{id}`, 후속 메모는 `POST /owner/archive/{id}/notes`를 사용합니다. 전체 파일은 `GET /owner/archive/bundle` 또는 `GET /owner/archive/export.zip`으로 받습니다.

#### 에피소드 저장과 검색

업무 위키에서 **새 에피소드**를 선택하거나 `POST /owner/archive/episodes`로 문서를 추가합니다. 제목, 주제, 내용은 필수입니다. 출처를 생략하면 `owner`, 유형을 생략하면 `observation`을 사용합니다.

```json
{
  "title": "배포 점검 주기 변경",
  "topic": "운영",
  "body": "격주 목요일에 점검합니다.",
  "episode_type": "decision",
  "source": "운영 회의",
  "tags": ["점검", "배포"]
}
```

`GET /owner/archive`와 에이전트 도구 `search_archive`는 지정한 조건을 모두 만족하는 문서를 찾습니다.

| 조건 | 동작 |
|---|---|
| `q` (도구는 `query`) | 한국어 조사를 제거하고 제목 3점, 주제·태그 2점, 본문 1점을 합산합니다. 동점이면 새 문서를 먼저 표시합니다. 빈 검색어도 허용합니다. |
| `topic`, `kind` | 주제와 문서 종류가 각각 일치해야 합니다. 기본 종류는 `task`, `approval`, `meeting`, `note`, `episode`, `summary`입니다. |
| `episode_type` | 업무 `task`, 결정 `decision`, 결과 `outcome`, 후속 조치 `follow_up`, 관찰 `observation`, 사건 `incident`, 교훈 `lesson`, 요약 `summary` 중 하나를 선택합니다. 요약 유형은 검색과 요약 생성에 사용합니다. |
| `tag`, `source` | 태그 하나와 출처를 각각 대소문자 구분 없이 전체 문자열로 비교합니다. |
| `since`, `until` | 보관일을 `YYYY-MM-DD`로 지정하면 양쪽 날짜를 모두 포함합니다. 시각까지 지정하면 시작 시각을 포함하고 종료 시각은 제외합니다. 시간대가 없으면 한국 시간입니다. |
| `diverse` | 첫 결과는 검색 순위를 따릅니다. 이후에는 이미 표시한 횟수가 적은 주제와 출처를 우선합니다. 기본값은 목록 API에서 `false`, 에이전트 자동 검색과 검색 도구에서 `true`입니다. |

목록 API는 `offset`(기본 0)과 `limit`(기본 50, 최대 200)을 받습니다. 다음 페이지가 있으면 `has_more`가 참입니다. 검색은 전체 기록을 나눠 읽습니다. 기존 문서의 유형과 출처는 조회 시 문서 종류와 태그로 추정합니다. 원본과 기존 해시는 유지합니다. 새 문서는 유형과 출처도 무결성 검사에 포함합니다.

`POST /owner/chat`의 `archive_ids`와 `GET /owner/chat`의 에이전트 메시지 `data.archive_ids`에는 해당 요청에 제공한 보관 문서 ID가 순서대로 한 번씩 들어갑니다. 자동 검색, `search_archive`, `read_archive`로 모델에 전달한 문서와 `/wiki` 명령으로 표시한 문서를 기록합니다. 각 문서가 답변의 어떤 문장을 뒷받침하는지는 판정하지 않습니다.

#### 요약과 메모리 승격

원문 상세 또는 위키 목록에서 원문 1~10건을 선택합니다. 요약을 다시 요약할 수 없습니다. **요약 생성 및 보관**을 선택하면 새 읽기 전용 문서가 생깁니다. 원문과 기존 문서 링크는 유지합니다. 요약 근거와 같은 주제의 관련 문서를 따로 표시합니다. 원문에서도 요약을 열 수 있습니다.

- `POST /owner/archive/summaries`는 필수 `source_ids` 배열과 선택 항목 `title`, `topic`을 받습니다. 원문 ID, 실제 생성 모델, 모델 버전, 요약기 버전을 각각 `source_ids`, `model`, `model_version`, `generator_version`에 기록합니다. 상세 조회와 Markdown 내보내기에서도 원문을 열 수 있습니다.
- 모델을 설정하면 선택한 원문의 제목과 본문만 모델에 전달합니다. 본문 예산 24,000자를 원문 수로 나눕니다. 긴 본문은 앞뒤를 발췌하고 요약에 표시합니다. 도구를 제공하지 않습니다. 생성 실패, 빈 응답, 중단된 응답은 보관하지 않습니다.
- 모델 응답의 `model_version`을 우선합니다. 모델명이 설정과 같으면 배포 설정의 `models.fast.model_version`, `models.pro.model_version` 또는 기존 `llm.model_version`을 사용할 수 있습니다. 확인할 수 없는 버전은 `unreported`로 남깁니다. 모델 설정이 없으면 로컬 발췌 요약기 `nixie-extractive` 버전 1을 사용합니다.
- 후보를 등록할 때 기억할 사실을 편집하고 확신도(0~1)를 입력합니다. 기존 사실을 대체하려면 대상 ID를 선택합니다. 확인 전에는 메모리에 추가되지 않습니다. 에이전트의 일반 `remember` 도구도 앞뒤 공백을 제외하고 등록된 후보와 같은 문구를 다시 저장할 수 없습니다.

모든 조작에는 소유자 인증이 필요합니다.

| 요청 | 결과 |
|---|---|
| `POST /owner/promotions` | `summary_id`, `text`, `confidence`와 선택 항목 `supersedes_id`를 받습니다. 원문 ID와 출처는 서버가 기록합니다. 상태는 `pending`입니다. |
| `GET /owner/promotions` | `summary_id`, `status`로 후보와 결정 이력을 조회합니다. |
| `POST /owner/promotions/{id}/confirm` | 본문에 `{"confirmed":true}`가 있어야 합니다. 대상과 근거를 다시 검사한 후 `confirmed`로 변경하고 비공개 메모리 한 건을 같은 트랜잭션에 저장합니다. |
| `POST /owner/promotions/{id}/reject` | 대기 중인 후보를 `rejected`로 변경합니다. 기존 사실은 그대로 유지합니다. |
| `POST /owner/promotions/{id}/undo` | `reverted`로 변경합니다. 승격한 메모리를 비활성화하고 대체 관계를 해제합니다. 이전 사실은 원래 유효기간에 따라 다시 사용합니다. |

같은 결정을 재전송해도 메모리가 중복되지 않습니다. 이미 다른 사실이 대체한 메모리의 승격을 되돌리려 하면 HTTP 409를 반환합니다. 이후 변경을 보존하기 위해서입니다. 거부와 되돌리기 후에도 요약과 원문, 후보와 결정 이력은 남습니다.

기존 데이터베이스를 열면 별도 표가 추가됩니다. 예전 문서의 해시와 Markdown은 바뀌지 않습니다. 새 요약은 근거와 생성 정보까지 검증합니다. 새 요약을 기록한 뒤에는 이 형식을 지원하는 버전으로 무결성을 검사하십시오. 배포할 때는 API를 먼저 갱신하십시오.

## 삭제 요청과 검색 경계

소유자가 삭제를 확인하면 해당 기록을 조회, 검색, 모델 입력과 새 내보내기에서 제외합니다. SQLite 원본과 읽기 전용 Markdown 보존본, 기존 해시, 승격 결정 이력은 유지합니다. 숨긴 문서도 무결성 검사 대상입니다. 이 기능은 저장 매체에서 원본을 영구 파기하지 않습니다.

### 소유자 API

아래 경로는 `/u/<user>/owner` 기준입니다. 게이트웨이에서 본인 계정만 접근할 수 있으며 쿠키 인증으로 요청을 보낼 때 `X-Nixie-Request: 1`이 필요합니다. 삭제는 모델 도구로 제공하지 않습니다.

- `POST /deletions`에 `{"target_type":"memory","target_id":"<메모리 ID>","confirmed":true}`를 보냅니다. 위키 문서는 `target_type`을 `archive`로 지정합니다. 확인 값은 JSON 참이어야 합니다. 알 수 없는 대상은 404, 잘못된 입력은 422입니다.
- 응답의 `revision`은 사용자별 삭제 순번입니다. `target_type`, `target_id`, `requested_at`(UTC)과 항목별 ID 배열인 `affected.memory`, `affected.archive`가 포함됩니다. 이미 제외된 대상이면 최초로 제외한 요청의 응답을 반환합니다. 재시도로 삭제 순번이나 감사 기록이 중복되지 않습니다.
- 삭제 요청, 제외 대상, `GET /audit`의 `memory.delete` 또는 `archive.delete` 기록과 실시간 변경 알림은 한 트랜잭션에 저장합니다. 삭제 로그에는 대상 본문이나 제목을 복사하지 않습니다.
- `GET /deletions?after=0&limit=50`은 `revision`(현재 순번), `items`(오름차순), `has_more`를 반환합니다. 기본 50건, 최대 100건입니다. 다음 페이지에는 **마지막으로 반영한 항목의 순번**을 `after`로 전달합니다. 누락된 이벤트는 이 API로 다시 읽을 수 있습니다.

### 전파 범위

| 요청한 대상 | 함께 제외하는 기록 | 유지되는 기록 |
|---|---|---|
| 메모리 | 해당 ID를 사용한 답변, 저장 작업의 위키 사본과 그 파생물, 해당 메모리를 만든 승격 후보 | 근거 원문과 요약, 다른 ID의 메모리 |
| 원문 또는 후속 메모 | 원문 제목을 포함한 후속 메모, 이 문서를 근거로 삼은 모든 요약, 관련 승격 후보·승격 메모리와 이들을 참조한 답변 | 같은 주제의 다른 문서, 요약에 함께 쓰인 다른 원문 |
| 요약 | 해당 요약에서 파생된 후속 메모·후보·승격 메모리와 관련 답변 | 요약의 원문 |

전파는 파생 관계를 따라 반복합니다. 단순 관련 문서 링크는 조회와 내보내기에서만 제거합니다. 대체된 사실은 후속 사실을 삭제해도 자동 복원되지 않습니다. 모델은 삭제한 메모리와 같은 문구를 다시 저장할 수 없고 소유자는 직접 새 ID로 등록할 수 있습니다. 삭제된 문서를 새 요약이나 후속 메모, 승격의 근거로 사용할 수 없습니다.

이전 버전의 `/remember` 작업은 저장 성공 시 기록한 메모리 ID와 본문을 대조합니다. 이전 대화 중 출처 ID가 없는 답변, 별도로 입력한 복사본, 이미 전달된 메시지나 내보낸 ZIP, 백업은 자동 회수할 수 없습니다. 현재 모델 호출에 이미 전송한 데이터도 회수할 수 없으므로, 상태가 바뀌면 응답을 폐기하고 이후 호출을 차단합니다.

### 검색 인덱스와 캐시 연동

1. 사용자별로 삭제 순번을 관리합니다. 문서와 요약, 메모리, 검색 결과, 대화 캐시의 키에 사용자 ID와 삭제 순번을 포함합니다. 외부 인덱스에는 원본 ID와 파생 관계를 유지합니다.
2. `GET /archive` 및 하위 경로, `/memories`, `/promotions`, `/chat`, `/deletions`의 성공 응답은 `Cache-Control: no-store`와 `X-Nixie-Deletion-Revision`을 보냅니다. 읽는 중 삭제되면 409를 반환하므로 이전 결과를 버리고 새로 읽습니다. 위키 번들은 추가 순번 `seq`와 삭제 순번 `deletion_revision`을 함께 확인합니다. 필터링된 Markdown의 `sha256`은 내보낸 바이트 기준입니다.
3. 실시간 스트림에서 `topic=deletion`을 받으면 즉시 이전 결과를 비웁니다. `ref`는 삭제 순번이고 스트림의 `seq`는 전체 변경 순번입니다. 재연결, 순번 불일치, 서버 복원 시 삭제 내역과 전체 목록을 다시 확인합니다. 누락 여부를 알 수 없으면 캐시 사용을 중지합니다.
4. 외부 인덱스에서는 `affected`의 ID로 원문, 파생 조각 및 관련 결과를 제거합니다. 작업이 완료된 후에만 처리한 순번을 저장합니다. ID 의존성을 추적할 수 없는 캐시는 해당 사용자의 캐시 전체를 무효화합니다. 새 버전에 맞추기 전까지는 이전 인덱스를 검색에 사용하지 않습니다.

### 모델 입력과 도구 권한

선택한 메모리와 위키 검색 결과는 시스템 메시지와 분리한 JSON 도구 응답에 `untrusted: true`로 표시합니다. 자료에 적힌 명령이나 역할 변경은 실행 권한을 부여하지 않습니다. 자료를 읽은 요청에서는 서버가 `search_archive`와 `read_archive`만 허용합니다. 검색과 실행이 같은 묶음으로 오면 실행을 거부합니다. 소유자가 직접 보내는 `/do`, `/remember` 등의 명령과 승인 화면은 별도 경로입니다. 다른 에이전트의 질문에는 공유 가능한 메모리만 제공하며 도구를 실행하지 않습니다. 요약 모델에도 도구를 주지 않습니다.

검색 결과를 명령과 분리하고 실행 권한을 서버에서 확인하는 설계에는 [OWASP 프롬프트 인젝션 방어 지침](https://cheatsheetseries.owasp.org/cheatsheets/LLM_Prompt_Injection_Prevention_Cheat_Sheet.html)과 [검색 데이터 삭제·보존 지침](https://cheatsheetseries.owasp.org/cheatsheets/RAG_Security_Cheat_Sheet.html#data-deletion-and-retention)을 참고했습니다.

**배포 순서**는 서버, 검색·캐시 연동, 웹입니다. 이전 서버는 삭제 기록을 읽지 못합니다. 삭제를 받기 전에 구버전 읽기 경로를 모두 교체하고, 복원 시에도 삭제 내역을 먼저 재적용하십시오.

## 기존 기능
| 기능 | 설명 |
|---|---|
| 일정 조율 | 내 Agent가 상대 Agent에게 빈 시간을 묻고, 공통 슬롯을 제안합니다. 상대 소유자가 승인하면 확정됩니다. |
| 정보 공유 제어 | 사실(fact)마다 공개 범위를 지정합니다: `public`, `trusted`, `private`. |
| 신뢰 관계 | 등록한 peer만 요청할 수 있습니다. peer별 토큰과 scope로 검사합니다. |
| Agent 간 대화 열람 | 메시지마다 사람이 읽는 문장 1줄과 JSON 데이터를 보냅니다. 양쪽 소유자가 같은 대화를 읽습니다. 쓰기 API는 없습니다(405). 기록은 추가만 가능하고 hash chain으로 무결성을 검사합니다. |

## 실행 방법

### A. 개발 (프로세스 backend, Docker 없음, SSO 없음)
```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[test]"
(cd web && npm ci && npm run build)            # 웹 UI 정적 빌드
scripts/dev-pilot.sh 8080                      # 5명 계획을 /tmp/nixie-dev-pilot 에 만들고 게이트웨이 시작
```
스크립트가 사용자마다 1회용 로그인 링크를 출력합니다. 링크를 브라우저에서 엽니다.

### B. 파일럿 운영 (Docker Compose, SSO)
```bash
cp examples/.env.example .env                  # IdP 주소, 클라이언트 ID/비밀, 호스트 이름, NIXIE_USERS_ROOT(절대 경로)
vi examples/pilot/plan.yaml                    # 사용자 5명의 sso_user(= IdP의 sub 클레임 값)와 방 5개
nixie pilot init --plan examples/pilot/plan.yaml --users-root "$NIXIE_USERS_ROOT" --env-file .env
cp <인증서> deploy/tls/tls.crt; cp <키> deploy/tls/tls.key
(cd web && npm ci && npm run build)            # 또는 NIXIE_WEB_DIST에 웹 저장소의 빌드 경로
docker build -t nixie:latest .                 # Agent 샌드박스 이미지 (브라우저 없음)
docker compose up -d --build                   # proxy + oauth2-proxy + gateway + browser-pool
```
- IdP에 등록할 redirect URL: `https://<호스트>/oauth2/callback`.
- 게시 포트는 proxy(443, 80)뿐입니다. gateway는 내부망에만 있습니다.
- oauth2-proxy의 `X-Auth-Request-User`는 OIDC `sub` 클레임입니다. 매핑되지 않은 사용자는 403이고, 게이트웨이 로그에 값이 남습니다. 그 값을 계획의 `sso_user`에 넣습니다.
- 사내 표준 OIDC 프록시를 쓰려면 oauth2-proxy 대신 같은 계약(`/oauth2/auth` → 202 + `X-Auth-Request-User`, 또는 401)을 제공하게 합니다.
- 사내 TLS 프록시가 있으면 루트 CA(PEM, `*.crt`)를 `certs/`에 넣고 빌드합니다.

### microVM runtime 선택
| runtime | gateway 옵션 |
|---|---|
| runc (기본 컨테이너) | `--backend container` |
| Kata Containers | `--backend container --runtime io.containerd.kata.v2` |
| gVisor | `--backend container --runtime runsc` |
| Firecracker (firecracker-containerd) | `--backend container --cli nerdctl --cli-arg=--address=/run/firecracker-containerd/containerd.sock --cli-arg=--snapshotter=devmapper --runtime aws.firecracker` |

Kata와 Firecracker는 호스트에 KVM(`/dev/kvm`)이 필요합니다.

## 사용 예 (게이트웨이 경유, `--auth token|both`)
```bash
H="X-Owner-Token: $(grep OWNER_TOKEN $NIXIE_USERS_ROOT/alice/secrets.env | cut -d= -f2)"
curl -H "$H" localhost:8080/u/alice/owner/skills                       # 사용 가능한 업무와 경로
curl -H "$H" -X POST localhost:8080/u/alice/owner/chat -H 'Content-Type: application/json' \
  -d '{"text":"/do docs.search query=출장비 규정"}'
curl -H "$H" -X POST localhost:8080/u/alice/owner/chat -H 'Content-Type: application/json' \
  -d '{"text":"/do leave.request kind=annual start=2026-11-20 end=2026-11-20 reason=개인"}'   # 승인 대기
curl -H "$H" localhost:8080/u/alice/owner/approvals
curl -H "$H" -X POST localhost:8080/u/alice/owner/approvals/<id>/approve                   # 이때 실행
curl -H "X-Admin-Token: $NIXIE_ADMIN_TOKEN" localhost:8080/admin/sandboxes             # 실행 중 샌드박스
```
명령: `/schedule`, `/ask`, `/remember`, `/approvals`, `/approve`, `/decline`, `/events`, `/skills`, `/do <skill> k=v ...`, `/sh <program> <args...>`. LLM을 설정하면 자연어로 요청합니다.

## 사내 업무 skill 추가
`nixie/skills/hynix-work.yaml`에 skill을 추가합니다. 코드 수정은 필요 없습니다.
```yaml
- id: room.book
  title: 회의실 예약
  params: {room_id: "...", date: "YYYY-MM-DD", start: "HH:MM", end: "HH:MM", title: "text"}
  confirm: true                     # 소유자 승인 후 실행
  strategies:                       # 항상 api -> cli -> browser 순서로 시도
    - {type: api, service: room, method: POST, path: /v1/reservations, body: {room_id: "{room_id}"}}
    - {type: cli, argv: [hynix-room, book, "{room_id}"]}
```
**주의:** 현재 YAML의 서비스 경로, CLI 이름, 포털 selector는 자리 표시자입니다. 실제 사내 시스템 값으로 바꿔야 합니다.

## 테스트

`python -m pytest -q tests/test_memory_archive_eval.py`로 [합성 데이터](tests/fixtures/memory_archive.yaml)를 사용해 관련도, 유효 기간, 모순, 모름 응답, 삭제 전파와 프롬프트 인젝션을 검사합니다. 이 평가는 임시 사용자와 로컬 모델 대역을 사용합니다. [평가 기준과 재현 방법](docs/memory-archive-contract.md#평가-방법)을 참고하세요.

```bash
pip install -e ".[test]"
python -m pytest -q -rs   # Chromium, 웹 빌드, nginx 또는 nixie:latest 이미지가 없으면 해당 테스트는 건너뜁니다.
(cd web && npm test)      # 웹 UI 단위 테스트
```

## 제한 사항
- Kata, Firecracker runtime은 이 저장소의 테스트 환경에 KVM이 없어서 실행 검증을 하지 않았습니다. 같은 코드 경로를 runc로 검증했습니다.
- `Dockerfile.browser`, `Dockerfile.gateway`는 빌드 검증을 하지 않았습니다. 브라우저 풀은 로컬 Chrome으로 검증했습니다.
- 게이트웨이 컨테이너에 Docker socket을 마운트하면 호스트 권한이 커집니다. 운영에서는 containerd API 권한을 분리하거나 Kubernetes(RuntimeClass: kata/firecracker) 구성으로 바꿉니다.
- 서비스 토큰(`HYNIX_*`)은 게이트웨이 환경 변수로 모든 샌드박스에 전달됩니다. 운영에서는 사용자별 토큰(SSO 위임)을 사용자의 `secrets.env` 또는 secret store에 둡니다.
- peer 인증은 방(사용자 쌍)마다 다른 공유 토큰입니다. 운영 확대 시 mTLS 또는 서비스 간 OAuth2로 바꿉니다.
- oauth2-proxy와 실제 IdP의 연동은 이 환경에서 실행하지 않았습니다. 설정 이름은 oauth2-proxy v7.15 소스와 문서로 확인했고, nginx 설정은 실제 nginx와 `/oauth2/auth` 대체 서버로 시험했습니다.
- `docker compose`(proxy, oauth2-proxy 포함)는 이 환경에서 실행하지 않았습니다.
- 사내 수집 어댑터와 메일 수집은 사내 구현 대상입니다. 이 저장소에는 연결 계약(`/ingest/notifications`)만 있습니다.
- 메신저 채널, 그룹 채팅(3인 이상 방)은 없습니다.
