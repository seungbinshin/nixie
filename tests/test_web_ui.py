"""Web UI end to end: real gateway + 5 agent sandboxes + the static build in web/dist + Chromium.

The browser context adds the two headers that the SSO proxy (nginx + oauth2-proxy) adds in production.
Skipped when web/dist is not built or Chromium is not available.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
import yaml

from nixie.gateway import GatewaySettings, create_gateway
from nixie.pilot import provision
from nixie.sandbox import ProcessBackend, SandboxManager
from util import ThreadServer, free_port, get, post, wait_until

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "web" / "dist"
CHROMIUM = os.environ.get("NIXIE_CHROME_PATH") or ("/opt/pw-browsers/chromium" if Path("/opt/pw-browsers/chromium").exists()
                                                  else shutil.which("chromium") or shutil.which("google-chrome"))
PROXY_SECRET = "ui-proxy-secret"

pytestmark = pytest.mark.skipif(not (DIST / "index.html").exists() or not CHROMIUM,
                                reason="web/dist not built or no Chromium")


def sso(user: str) -> dict[str, str]:
    return {"X-Auth-Request-User": user, "X-Nixie-Proxy-Secret": PROXY_SECRET, "X-Nixie-Request": "1"}


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    root = tmp_path_factory.mktemp("ui")
    port = free_port()
    gw = f"http://127.0.0.1:{port}"
    plan = yaml.safe_load((ROOT / "examples" / "pilot" / "plan.yaml").read_text(encoding="utf-8"))
    plan.pop("defaults", None)
    (root / "plan.yaml").write_text(yaml.safe_dump(plan, allow_unicode=True), encoding="utf-8")
    provision(root / "plan.yaml", root / "users", gw)
    mgr = SandboxManager(ProcessBackend(), root / "users", idle_seconds=60)
    st = GatewaySettings(auth_mode="sso", proxy_secret=PROXY_SECRET, web_root=DIST, cookie_secure=False,
                         stream_poll=0.3, admin_token="adm")
    with ThreadServer(create_gateway(mgr, reap_interval=1, settings=st), port=port):
        yield gw, root


@pytest.fixture(scope="module")
def pw():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        yield p


@pytest.fixture(scope="module")
def browser(pw):
    b = pw.chromium.launch(executable_path=CHROMIUM)
    yield b
    b.close()


RENDER_CHECK = """() => {
  // Windows rendering: (1) no faux bold: a weight must exist in the font file; (2) no symbol characters that
  // depend on the PC's fonts (arrows, shapes, emoji) in the UI chrome; icons are SVG.
  const real = {"Gowun Dodum": [400], "Jua": [400], "Dongle": [300, 400, 700]};
  const bad = [];
  for (const el of document.querySelectorAll("body *")) {
    if (![...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())) continue;
    const cs = getComputedStyle(el);
    const fam = cs.fontFamily.split(",")[0].replace(/["']/g, "").trim();
    if (real[fam] && !real[fam].includes(Number(cs.fontWeight))) bad.push(fam + " " + cs.fontWeight + ": " + el.textContent.slice(0, 30));
    if (cs.fontSynthesisWeight && cs.fontSynthesisWeight !== "none") bad.push("synthesis on " + el.tagName);
  }
  const chrome = [...document.querySelectorAll("button, .pane-title, .room-name, .conv-head, .hero, .switcher, .topbar")]
    .map(e => e.textContent).join(" ");
  const sym = chrome.match(/[\u2190-\u21FF\u2900-\u297F\u25A0-\u25FF\u2B00-\u2BFF]|\p{Extended_Pictographic}/gu);
  if (sym) bad.push("symbol glyphs: " + sym.join(""));
  return bad;
}"""


def open_as(browser, gw: str, user: str, path: str = "/", **ctx):
    context = browser.new_context(extra_http_headers={"X-Auth-Request-User": user, "X-Nixie-Proxy-Secret": PROXY_SECRET},
                                  locale="ko-KR", timezone_id="Asia/Seoul", **ctx)
    page = context.new_page()
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(gw + path)
    page.get_by_text("실시간 연결됨").wait_for(timeout=20000)
    return context, page, errors


def test_realtime_rooms_keyboard_approval_once(stack, browser):
    gw, _ = stack
    ctx, page, errors = open_as(browser, gw, "user2")
    try:
        page.get_by_role("heading", name="대화방").wait_for()
        rooms = page.locator(".rooms a[data-nav]")
        wait_until(lambda: rooms.count() == 4, timeout=20)  # my agent, work wiki, 2 rooms of 2 participants
        assert "사용자2 · 사용자1" in rooms.nth(2).inner_text()

        # user1's agent asks user2's agent; user2's open page updates without reload
        r = post(f"{gw}/u/user1/owner/schedule", headers=sso("user1"),
                 json={"peer": "user2", "title": "주간 회의", "duration_min": 60,
                       "window_start": "2026-11-19T13:00", "window_end": "2026-11-19T18:00"})
        assert r.status_code == 200 and r.json()["status"] == "pending_owner_approval", r.text
        card = page.locator("article.card").first
        card.wait_for(timeout=15000)
        assert "11/19 13:00–14:00 KST" in card.inner_text()
        page.locator(".rooms .badge").first.wait_for(timeout=15000)  # unread mark on the room
        page.locator(".notice--unread").first.wait_for(timeout=15000)
        assert rooms.nth(2).inner_text().find("사용자1") >= 0  # most recent room first

        # keyboard only: Alt+3 -> approvals, Tab to "승인", press Enter twice fast
        page.keyboard.press("Alt+3")
        assert page.evaluate("document.activeElement.id") == "approvals-h"
        for _ in range(8):
            page.keyboard.press("Tab")
            if page.evaluate("document.activeElement.textContent") == "승인":
                break
        assert page.evaluate("document.activeElement.textContent") == "승인"
        page.keyboard.press("Enter")
        page.keyboard.press("Enter")
        page.get_by_text("승인했습니다.").first.wait_for(timeout=20000)
        ev = get(f"{gw}/u/user1/owner/events", headers=sso("user1")).json()
        assert len(ev) == 1 and ev[0]["start"] == "2026-11-19T04:00:00Z"
        lines = get(f"{gw}/u/user1/owner/rooms/user1~user2", headers=sso("user1")).json()["lines"]
        assert [l["intent"] for l in lines].count("meeting.confirm") == 1

        # open the room: read-only, KST text, unread mark goes away
        page.locator(".rooms a[data-nav]", has_text="사용자1").first.click()
        page.locator(".conv-meta .tag", has_text="읽기 전용").wait_for()
        assert page.locator("main textarea").count() == 0
        assert "KST" in page.locator(".messages").inner_text()
        assert page.evaluate(RENDER_CHECK) == []  # default font (Gowun Dodum + Jua)
        wait_until(lambda: page.locator(".rooms .badge").count() == 0, timeout=15)
        assert "room=user1~user2" in page.url
        assert errors == [], errors
    finally:
        ctx.close()


def test_chat_inbox_links_deeplink_and_mobile(stack, browser):
    gw, root = stack
    tok = [l for l in (root / "users" / "user3" / "secrets.env").read_text().splitlines()
           if l.startswith("INGEST_TOKEN=")][0].split("=", 1)[1]
    post(f"{gw}/u/user3/ingest/notifications", headers={"X-Ingest-Token": tok},
         json={"items": [{"title": "결재 요청: 장비 구매", "source": "approval", "external_id": "A-1",
                          "source_url": "https://approval.example/doc/A-1"}]})
    ctx, page, errors = open_as(browser, gw, "user3", "/?room=user2~user3")
    try:
        page.locator(".conv-meta .tag", has_text="읽기 전용").wait_for()  # deep link opens the room
        link = page.get_by_role("link", name="원문 열기 (새 탭, approval.example)")
        assert link.get_attribute("target") == "_blank" and link.get_attribute("rel") == "noopener noreferrer"

        page.locator(".rooms a[data-nav]").first.click()  # my agent
        box = page.get_by_label("하댕이에게 보낼 메시지")  # default agent: 하댕이
        box.fill("/help")
        box.press("Enter")
        page.get_by_text("Commands:").wait_for(timeout=20000)
        assert page.locator(".msg--mine").count() >= 1
        assert errors == [], errors
    finally:
        ctx.close()

    ctx, page, errors = open_as(browser, gw, "user3", viewport={"width": 390, "height": 844})
    try:
        assert page.get_by_role("group", name="화면 선택").is_visible()
        assert page.evaluate("document.scrollingElement.scrollWidth <= window.innerWidth")
        page.get_by_role("button", name="대화방", exact=True).click()
        assert page.locator(".rooms").is_visible() and not page.locator("main").is_visible()
        page.get_by_role("button", name="대화", exact=True).click()
        page.get_by_role("button", name="대화방 목록").click()  # round menu button in the chat header
        assert page.locator(".rooms").is_visible() and not page.locator("main").is_visible()
        page.get_by_role("button", name="승인·알림").click()
        assert page.get_by_role("heading", name="알림함").is_visible()
        assert errors == [], errors
    finally:
        ctx.close()


def test_character_theme_markdown_panels_concurrency_wiki(stack, browser):
    gw, _ = stack
    ctx, page, errors = open_as(browser, gw, "user5")
    try:
        # first visit: choose the agent character; the header shows its picture and name
        page.get_by_text("함께 일할 에이전트를 골라 주세요").wait_for(timeout=20000)
        page.locator(".onboard .char-option", has_text="하냥이").click()
        page.locator("#main-h", has_text="하냥이").wait_for(timeout=15000)
        assert page.get_by_role("img", name="하냥이 (고양이)").first.is_visible()

        # customize: name, color, font (keyboard-usable dialog)
        page.locator(".topbar").get_by_role("button", name="꾸미기").click()
        dlg = page.get_by_role("dialog", name="에이전트와 화면 꾸미기")
        dlg.get_by_label("에이전트 이름").fill("나비")
        dlg.get_by_label("민트").check()
        dlg.get_by_label("주아").check()
        dlg.get_by_role("button", name="저장").click()
        page.locator("#main-h", has_text="나비").wait_for(timeout=15000)
        assert page.evaluate("getComputedStyle(document.body).fontFamily").lstrip('"').startswith("Jua")
        assert page.evaluate(RENDER_CHECK) == []  # Jua only has 400: emphasis must not be faux bold
        prof = get(f"{gw}/auth/me", headers=sso("user5")).json()["profile"]
        assert (prof["agent_name"], prof["character"], prof["theme"]["accent"], prof["theme"]["font"]) == \
            ("나비", "hanyang", "#22b8a0", "jua")

        box = page.get_by_label("나비에게 보낼 메시지")
        # a slow request (wakes user1's agent) and, at the same time, more requests
        box.fill("/ask user1 점심 메뉴 추천해 줘")
        box.press("Enter")
        page.locator(".inflight").wait_for(timeout=5000)
        assert box.is_enabled()
        box.fill("/remember public 회의는 오전이 좋음")
        box.press("Enter")
        box.fill("/help")
        box.press("Enter")
        page.get_by_text("Commands:").wait_for(timeout=20000)
        page.locator(".inflight").wait_for(state="detached", timeout=30000)

        # markdown: the /wiki reply has bold text and a wiki link
        box.fill("/wiki")
        box.press("Enter")
        strong = page.locator(".md strong", has_text="최근 보관 문서")
        strong.wait_for(timeout=20000)
        link = page.locator(".md a[href^='/?wiki=']", has_text="회의는 오전이 좋음").first  # order depends on which request ended first
        assert link.is_visible()

        # panels: minimize and maximize with the keyboard; Esc restores
        page.get_by_role("button", name="승인 대기 최소화").focus()
        page.keyboard.press("Enter")
        assert page.get_by_role("button", name="승인 대기 펼치기").get_attribute("aria-expanded") == "false"
        assert not page.locator("#approvals-body").is_visible()
        page.keyboard.press("Enter")
        assert page.locator("#approvals-body").is_visible()
        page.get_by_role("button", name="알림함 최대화").focus()
        page.keyboard.press("Enter")
        assert not page.locator("main").is_visible() and page.locator("#inbox-body").is_visible()
        page.keyboard.press("Escape")
        assert page.locator("main").is_visible()

        # work wiki: archived automatically, read-only, follow-up note becomes a new document
        link.click()
        page.locator(".tag--lock", has_text="보관됨 · 수정 불가").wait_for(timeout=15000)
        assert "회의는 오전이 좋음" in page.locator(".wiki-doc").inner_text()
        page.get_by_label("후속 메모 (원문은 바뀌지 않고, 메모가 새 문서로 보관됩니다)").fill("다음 주에 다시 확인")
        page.get_by_role("button", name="보관").click()
        page.locator("#main-h", has_text="후속 메모:").wait_for(timeout=15000)
        page.locator(".conv-head a", has_text="업무 위키").click()
        page.get_by_role("heading", name="업무 위키").wait_for()
        assert page.get_by_role("link", name="ZIP 내려받기").get_attribute("href").endswith("/archive/export.zip")
        page.locator(".wiki-item").nth(1).wait_for(timeout=15000)  # ask + remember + note (list is debounced)
        assert errors == [], errors
    finally:
        ctx.close()


def test_pwa_installable_and_sso_redirect(stack, browser, pw, tmp_path):
    gw, _ = stack
    # a normal (not incognito) profile, as on a Windows desktop with Edge or Chrome
    ctx = pw.chromium.launch_persistent_context(
        str(tmp_path / "profile"), executable_path=CHROMIUM,
        extra_http_headers={"X-Auth-Request-User": "user4", "X-Nixie-Proxy-Secret": PROXY_SECRET})
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(gw + "/")
    page.get_by_text("실시간 연결됨").wait_for(timeout=20000)
    try:
        cdp = ctx.new_cdp_session(page)
        wait_until(lambda: page.evaluate("navigator.serviceWorker.getRegistration().then(r => !!(r && r.active))"),
                   timeout=15)
        res = cdp.send("Page.getInstallabilityErrors")
        assert res["installabilityErrors"] == [], res
        manifest = cdp.send("Page.getAppManifest")
        assert not manifest.get("errors"), manifest
        assert errors == [], errors
    finally:
        ctx.close()
    # no SSO identity -> the page sends the browser to the SSO start URL with the deep link
    ctx = browser.new_context()
    page = ctx.new_page()
    page.goto(gw + "/?room=user3~user4")
    page.wait_for_url("**/oauth2/start?rd=*", timeout=15000)  # (no oauth2-proxy in this test: 404 after that)
    assert page.url.endswith("/oauth2/start?rd=%2F%3Froom%3Duser3~user4"), page.url
    ctx.close()


def test_owner_memory_create_confirm_replace_and_read_on_mobile(stack, browser):
    gw, _ = stack
    ctx, page, errors = open_as(browser, gw, "user5")
    try:
        page.get_by_role("button", name="메모리", exact=True).click()
        dialog = page.get_by_role("dialog", name="내 메모리")
        dialog.get_by_role("button", name="새 메모리").click()
        page.locator('textarea[name="text"]').fill("회의는 월요일")
        page.locator('input[name="confidence"]').fill("0.85")
        page.get_by_role("button", name="저장", exact=True).click()
        dialog.get_by_text("회의는 월요일", exact=True).click()
        page.get_by_label("직접 확인함").check()
        page.get_by_label("고정", exact=True).check()
        page.get_by_role("button", name="저장", exact=True).click()
        dialog.get_by_text("고정 · 확인 완료").click()
        page.get_by_role("button", name="새 내용으로 대체").click()
        page.locator('textarea[name="text"]').fill("회의는 화요일")
        page.get_by_role("button", name="대체 저장").click()
        dialog.get_by_text("대체됨 · 고정").wait_for()
        page.get_by_role("button", name="닫기", exact=True).click()
        page.set_viewport_size({"width": 390, "height": 844})
        page.get_by_role("button", name="메모리", exact=True).click()
        dialog.get_by_text("회의는 화요일", exact=True).click()
        page.get_by_text("이전 내용 · 회의는 월요일").wait_for()
        assert page.evaluate("document.querySelector('dialog[open]').scrollWidth <= innerWidth")
        rows = get(f"{gw}/u/user5/owner/memories", headers=sso("user5")).json()
        first, second = rows[-2:]
        assert first["confidence"] == 0.85 and first["pinned"] and first["user_confirmed"]
        assert first["superseded_by_id"] == second["id"] and second["supersedes_id"] == first["id"]
        assert second["visibility"] == "private" and not errors
    finally:
        ctx.close()


def test_wiki_episode_filters_and_chat_evidence(stack, browser):
    gw, _ = stack
    ctx, page, errors = open_as(browser, gw, "user5", "/?wiki", viewport={"width": 390, "height": 844})
    try:
        page.get_by_role("button", name="새 에피소드").click()
        dialog = page.get_by_role("dialog", name="새 에피소드")
        dialog.get_by_label("제목").fill("분기점검 기록")
        dialog.get_by_label("주제").fill("운영")
        dialog.get_by_label("에피소드 유형").select_option("decision")
        dialog.get_by_label("태그").fill("회고, 운영팀")
        dialog.get_by_label("출처").fill("점검 회의")
        dialog.get_by_label("내용").fill("격주 목요일에 진행")
        assert dialog.evaluate("el => el.scrollWidth <= innerWidth")
        dialog.get_by_role("button", name="보관").click()
        page.locator("#main-h", has_text="분기점검 기록").wait_for()
        doc_id = page.url.split("?wiki=")[-1]
        page.locator(".wiki-doc", has_text="격주 목요일에 진행").wait_for()
        page.locator(".conv-head a", has_text="업무 위키").click()
        page.locator(".wiki-filters summary").click()
        page.get_by_label("문서 종류").select_option("episode")
        page.get_by_label("에피소드 유형").select_option("decision")
        page.get_by_label("출처", exact=True).fill("점검 회의")
        page.get_by_label("시작일 (KST)").fill("2000-01-01")
        page.get_by_label("종료일 (KST)").fill("2099-12-31")
        page.get_by_label("다양한 주제와 출처 우선").check()
        page.get_by_label("태그").fill("미등록")
        page.get_by_text("맞는 문서가 없습니다.").wait_for()
        page.get_by_label("태그").fill("회고")
        page.locator(".wiki-item", has_text="분기점검 기록").wait_for()
        assert page.locator(".wiki-item").count() == 1
        assert page.locator(".wiki-filters").evaluate("el => el.scrollWidth <= innerWidth")
        page.goto(gw + "/")
        box = page.locator("#composer-input")
        box.fill("/wiki 분기점검")
        box.press("Enter")
        page.get_by_text("참고 문서 1건", exact=True).click()
        link = page.get_by_role("link", name=doc_id, exact=True)
        assert link.get_attribute("href") == "/?wiki=" + doc_id
        link.click()
        page.locator("#main-h", has_text="분기점검 기록").wait_for()
        assert not errors, errors
    finally:
        ctx.close()


def test_wiki_summary_owner_review_undo_and_source_navigation(stack, browser):
    gw, _ = stack
    headers = sso("user4")
    api = f"{gw}/u/user4/owner"
    previous = post(api + "/memories", headers=headers, json={"text": "검토일 월요일", "user_confirmed": True}).json()["id"]
    sources = [post(api + "/archive/episodes", headers=headers,
                    json={"title": title, "topic": "운영", "body": "화요일로 변경"}).json()
               for title in ("검토일 변경", "운영 회의록")]
    ctx, page, errors = open_as(browser, gw, "user4", "/?wiki", viewport={"width": 390, "height": 844})
    try:
        def click(label):
            page.get_by_role("button", name=label, exact=True).click()

        click("요약할 문서 선택")
        for source in sources:
            page.get_by_label(source["title"] + " 요약 대상으로 선택").check()
        click("선택 문서 요약 (2건)")
        dialog = page.get_by_role("dialog", name="요약 문서 만들기")
        dialog.get_by_label("요약 제목 (선택)").fill("운영 검토일 요약")
        click("요약 생성 및 보관")
        page.locator("#main-h", has_text="운영 검토일 요약").wait_for()
        evidence = page.locator(".summary-evidence")
        evidence.get_by_text("생성 모델 nixie-extractive", exact=False).wait_for()
        assert evidence.get_by_role("link").count() == 2
        assert all(d["id"] in evidence.inner_text() for d in sources)
        panel = page.locator(".promotion-panel")
        click("후보 작성")
        panel.get_by_label("후보 내용").fill("검토일 화요일")
        panel.get_by_label("확신도 (0~1)").fill("0.9")
        panel.get_by_label("대체할 메모리").select_option(previous)
        click("후보 등록")
        panel.get_by_text("확인 대기", exact=True).wait_for()
        click("승격 검토")
        assert get(api + "/memories", headers=headers).json()[-1]["id"] == previous
        click("승격 확인")
        panel.get_by_text("승격 완료", exact=True).wait_for()
        assert panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        # Reopen the exact summary from the promoted fact, including after a reload.
        page.goto(gw + "/")
        click("메모리")
        page.get_by_role("dialog").get_by_text("검토일 화요일", exact=True).click()
        page.get_by_role("link", name="요약 근거와 승격 내역 보기").click()
        panel.get_by_text("승격 완료", exact=True).wait_for()
        click("승격 되돌리기")
        click("되돌리기 확인")
        panel.get_by_text("되돌림", exact=True).wait_for()
        row = get(api + "/memories", headers=headers).json()[-1]
        assert row["id"] == previous and row["superseded_by_id"] is None
        click("후보 작성")
        panel.get_by_label("후보 내용").fill("검토일 미정")
        panel.get_by_label("확신도 (0~1)").fill("0.4")
        click("후보 등록")
        click("거부")
        click("거부 확인")
        panel.get_by_text("거부됨", exact=True).wait_for()
        evidence.get_by_role("link", name="검토일 변경", exact=True).click()
        page.locator("#main-h", has_text="검토일 변경").wait_for()
        page.locator(".wiki-links").get_by_role("link", name="운영 검토일 요약").wait_for()
        assert not errors, errors
    finally:
        ctx.close()


def test_owner_deletion_clears_open_tabs_search_and_derived_content(stack, browser):
    gw, _ = stack
    headers = sso("user3")
    api = f"{gw}/u/user3/owner"
    token = "삭제전파테스트"
    post(api + "/chat", headers=headers, json={"text": "/remember " + token})
    source = post(api + "/archive/episodes", headers=headers,
                  json={"title": "원문경계검증", "topic": "검증", "body": "원문 세부 내용"}).json()
    summary = post(api + "/archive/summaries", headers=headers,
                   json={"source_ids": [source["id"]], "title": "파생경계검증"}).json()
    post(api + "/chat", headers=headers, json={"text": "/wiki 원문경계검증"})
    ctx, page, errors = open_as(browser, gw, "user3", "/?wiki=" + source["id"], viewport={"width": 390, "height": 844})
    other_ctx, other, other_errors = open_as(browser, gw, "user3", "/?wiki=" + summary["id"])
    try:
        def click(p, label):
            p.get_by_role("button", name=label, exact=True).click(timeout=5000)

        other.locator(".summary-evidence").wait_for()
        for tab in (page, other):
            click(tab, "메모리")
            tab.get_by_role("dialog").get_by_text(token, exact=True).click()
        click(page, "메모리 삭제 요청")
        confirm = page.get_by_role("dialog", name="메모리 삭제 요청")
        assert confirm.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert confirm.get_by_role("button", name="취소").evaluate("el => el === document.activeElement")
        page.keyboard.press("Escape")
        page.get_by_role("dialog", name="메모리 정보").wait_for()
        assert not get(api + "/deletions", headers=headers).json()["items"]
        click(page, "메모리 삭제 요청")
        click(page, "삭제 확인")
        for tab in (page, other):
            tab.get_by_role("dialog", name="내 메모리").wait_for(timeout=10000)
            assert token not in tab.get_by_role("dialog").inner_text()
            click(tab, "닫기")
        assert token not in get(api + "/chat", headers=headers).text
        assert get(api + "/archive", params={"q": token}, headers=headers).json()["items"] == []

        # A second window holds the derived summary. One tab holds selected
        # sources in a dialog, and another has cached the /wiki response.
        picker = other_ctx.new_page()
        picker.goto(gw + "/?wiki")
        picker.get_by_text("실시간 연결됨").wait_for()
        click(picker, "요약할 문서 선택")
        picker.get_by_label(source["title"] + " 요약 대상으로 선택").check()
        click(picker, "선택 문서 요약 (1건)")
        picker.get_by_role("dialog", name="요약 문서 만들기").wait_for()
        chat = other_ctx.new_page()
        chat.goto(gw)
        chat.get_by_text("실시간 연결됨").wait_for()
        cached = chat.locator(".md a", has_text=source["title"])
        cached.first.wait_for()
        # Let SSE arrive before the POST resolves. The issuing tab must
        # clear its old document without requesting it a second time.
        held, rereads = [], []

        def hold_receipt(route):
            if route.request.method == "POST":
                held.append((route, route.fetch()))
            else:
                route.continue_()

        page.route("**/owner/deletions", hold_receipt)
        page.on("request", lambda r: rereads.append(r.url) if r.url == api + "/archive/" + source["id"] else None)
        click(page, "문서 삭제 요청")
        confirm = page.get_by_role("dialog", name="문서 삭제 요청")
        assert confirm.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        click(page, "삭제 확인")
        other.get_by_text("이 문서를 찾을 수 없습니다.").wait_for(timeout=10000)
        page.locator("#main-h", has_text=source["title"]).wait_for(state="detached", timeout=10000)
        assert len(held) == 1 and not rereads
        route, receipt = held[0]
        route.fulfill(response=receipt)
        page.wait_for_url(gw + "/?wiki", timeout=10000)
        assert not other.locator(".summary-evidence, .promotion-panel, .composer").count()
        picker.get_by_role("dialog").wait_for(state="detached", timeout=10000)
        picker.get_by_role("button", name="요약할 문서 선택").wait_for()
        cached.first.wait_for(state="detached", timeout=10000)
        for tab in (page, other, picker):
            rendered = tab.locator("main").inner_text()
            assert source["title"] not in rendered and summary["title"] not in rendered
        receipts = get(api + "/deletions", headers=headers).json()["items"]
        assert [r["target_type"] for r in receipts] == ["memory", "archive"]
        assert summary["id"] in receipts[-1]["affected"]["archive"]
        assert get(api + "/archive/bundle", headers=headers).json()["integrity_ok"]
        # Refreshing a withdrawn deep link returns an expected 404.
        assert not errors, errors
        assert not [e for e in other_errors if "404" not in e], other_errors
    finally:
        other_ctx.close()
        ctx.close()


def test_local_wiki_tracks_only_managed_files_and_removes_copies_outside_wiki(stack, pw, tmp_path):
    """Use Chromium's isolated origin-private storage. Never open a real folder picker."""
    gw, _ = stack
    headers = sso("user2")
    api = f"{gw}/u/user2/owner"
    source = post(api + "/archive/episodes", headers=headers,
                  json={"title": "동기화 확인", "topic": "사본검증", "body": "테스트 본문"}).json()
    # Chromium's incognito process cannot round-trip an OPFS handle through IndexedDB.
    ctx = pw.chromium.launch_persistent_context(
        str(tmp_path / "profile"), executable_path=CHROMIUM,
        extra_http_headers={"X-Auth-Request-User": "user2", "X-Nixie-Proxy-Secret": PROXY_SECRET})
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        ctx.add_init_script("""window.showDirectoryPicker = async () =>
          (await navigator.storage.getDirectory()).getDirectoryHandle("시험폴더", {create: true});""")
        page.goto(gw + "/?wiki")
        page.get_by_text("실시간 연결됨").wait_for()
        page.get_by_role("button", name="로컬 폴더에 저장").click()
        page.get_by_text("시험폴더", exact=False).first.wait_for(timeout=7000)
        page.evaluate("""async name => {
          const folder = await window.showDirectoryPicker();
          const docs = await folder.getDirectoryHandle('docs');
          await docs.getFileHandle(name);
          const file = await docs.getFileHandle('personal.md', {create:true});
          const writer = await file.createWritable();
          await writer.write('personal');
          await writer.close();
        }""", source["id"] + ".md")
        page.goto(gw + "/")
        page.get_by_text("실시간 연결됨").wait_for()
        result = post(api + "/deletions", headers=headers,
                      json={"target_type": "archive", "target_id": source["id"], "confirmed": True})
        assert result.status_code == 200

        def cleaned():
            return page.evaluate("""async name => {
              const folder = await window.showDirectoryPicker();
              const docs = await folder.getDirectoryHandle('docs');
              const topics = await folder.getDirectoryHandle('topics');
              const missing = async (dir, key) => {
                try { await dir.getFileHandle(key); return false; }
                catch (e) { if (e.name !== 'NotFoundError') throw e; return true; }
              };
              const read = async (dir, key) => (await (await dir.getFileHandle(key)).getFile()).text();
              return await missing(docs, name) && await missing(topics, '사본검증.md')
                  && !(await read(folder, 'index.md')).includes('동기화 확인')
                  && await read(docs, 'personal.md') === 'personal';
            }""", source["id"] + ".md")

        wait_until(cleaned, timeout=8)
        # The next account in this browser must explicitly connect a new
        # folder and cannot take ownership of the first account's index.
        read_index = """async () => {
          const folder = await window.showDirectoryPicker();
          return (await (await folder.getFileHandle('index.md')).getFile()).text();
        }"""
        before = page.evaluate(read_index)
        ctx.set_extra_http_headers({"X-Auth-Request-User": "user1", "X-Nixie-Proxy-Secret": PROXY_SECRET})
        page.goto(gw + "/?wiki")
        page.get_by_text("실시간 연결됨").wait_for()
        page.get_by_role("button", name="로컬 폴더에 저장").click(timeout=5000)
        page.get_by_text("같은 이름의 파일이 있어", exact=False).wait_for(timeout=5000)
        assert page.evaluate(read_index) == before
        assert not errors, errors
    finally:
        ctx.close()
