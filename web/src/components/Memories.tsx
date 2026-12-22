import { useEffect, useRef, useState } from "react";
import { ApiError, request } from "../api";
import { kstFull } from "../time";
import { hrefFor } from "../route";
import type { DeletionReceipt } from "../types";
import { DeletionButton, deletionNotice } from "./DeletionButton";
import "./Memories.css";

interface Memory {
  id: string;
  text: string;
  visibility: "private" | "trusted" | "public";
  source: string;
  promotion_summary_id?: string;
  confidence: number | null;
  valid_from: string | null;
  valid_to: string | null;
  supersedes_id: string | null;
  superseded_by_id: string | null;
  pinned: boolean;
  user_confirmed: boolean;
}

type Editor = { kind: "new" } | { kind: "edit" | "replace"; item: Memory };
const visibility = { private: "나만 보기", trusted: "신뢰한 에이전트와 공유", public: "공개" };
const localTime = (iso?: string | null) => iso ? kstFull(iso).slice(0, 16).replace(" ", "T") : "";

interface Props {
  api: string;
  version?: number;
  onDeleted?(receipt: DeletionReceipt): void;
}

export function Memories({ api, version = 0, onDeleted }: Props) {
  const [open, setOpen] = useState(false);
  const [notice, setNotice] = useState("");
  return <>
    <button type="button" className="btn btn--small" data-keep aria-haspopup="dialog"
            onClick={() => { setNotice(""); setOpen(true); }}>메모리</button>
    {open && <MemoryDialog key={api + ":" + version} api={api} notice={notice} onClose={() => setOpen(false)}
                           onDeleted={(receipt) => { setNotice(deletionNotice(receipt)); onDeleted?.(receipt); }} />}
  </>;
}

function MemoryDialog({ api, notice, onDeleted, onClose }: Props & { notice: string; onClose(): void }) {
  const url = api + "/memories";
  const ref = useRef<HTMLDialogElement>(null);
  const [items, setItems] = useState<Memory[]>([]);
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(25);
  const [editor, setEditor] = useState<Editor | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const current = editor?.kind === "edit" ? editor.item : undefined;
  const previous = editor?.kind === "replace" ? editor.item : undefined;

  useEffect(() => {
    if (!ref.current?.open) ref.current?.showModal();
    const controller = new AbortController();
    const { signal } = controller;
    request<Memory[]>(url, { signal }).then((rows) => {
      if (!signal.aborted) { setItems(rows.reverse()); setLoading(false); }
    }).catch(() => {
      if (!signal.aborted) { setError("메모리를 불러오지 못했습니다."); setLoading(false); }
    });
    return () => controller.abort();
  }, [url, refresh]);

  function show(next: Editor | null) {
    setEditor(next);
    setError("");
    if (ref.current) ref.current.scrollTop = 0;
  }

  function reload() {
    setLoading(true);
    setRefresh((n) => n + 1);
    show(null);
  }

  async function save(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (saving) return;
    const form = new FormData(e.currentTarget);
    const value = (key: string) => String(form.get(key) ?? "").trim();
    if (!value("source") || (!current && !value("text"))) {
      setError("내용과 출처를 입력해 주세요.");
      return;
    }
    const fields = {
      source: value("source"), confidence: value("confidence") ? Number(value("confidence")) : null,
      pinned: form.has("pinned"), user_confirmed: form.has("user_confirmed"),
    };
    // Send only edited fields. In particular, keep untouched sub-minute timestamps intact.
    const body: Record<string, unknown> = {};
    for (const [key, val] of Object.entries(fields)) {
      if (val !== current?.[key as keyof Memory]) body[key] = val;
    }
    for (const key of ["valid_from", "valid_to"] as const) {
      if (value(key) !== localTime(current?.[key])) body[key] = value(key) ? value(key) + ":00+09:00" : null;
    }
    if (!current) Object.assign(body, { text: value("text"), visibility: "private", supersedes_id: previous?.id });
    if (!Object.keys(body).length) return show(null);
    setSaving(true);
    setError("");
    try {
      if (current) await request(url + "/" + encodeURIComponent(current.id), { method: "PATCH", body });
      else await request(url, { method: "POST", body });
      setQuery("");
      reload();
    } catch (err) {
      setError(err instanceof ApiError && err.status === 422
        ? "유효 기간과 대체할 메모리의 상태를 확인해 주세요."
        : "저장하지 못했습니다. 다시 시도해 주세요.");
    } finally {
      setSaving(false);
    }
  }

  const matches = items.filter((m) => (m.text + " " + m.source).toLowerCase().includes(query.trim().toLowerCase()));
  const byId = new Map(items.map((m) => [m.id, m]));
  const related = (id: string) => byId.get(id)?.text ?? "조회할 수 없는 기록";
  const now = Date.now();
  const status = (m: Memory) => {
    const next = m.superseded_by_id && byId.get(m.superseded_by_id);
    if (m.superseded_by_id && !next) return "후속 기록 삭제됨";
    if (next && (!next.valid_from || Date.parse(next.valid_from) <= now)) return "대체됨";
    if (m.valid_from && Date.parse(m.valid_from) > now) return "적용 예정";
    if (m.valid_to && Date.parse(m.valid_to) <= now) return "만료";
    return "유효";
  };
  return <dialog className="settings memories" ref={ref} aria-labelledby="memories-title"
                 onCancel={(e) => { if (saving) e.preventDefault(); }} onClose={onClose}>
    <div className="mem-head">
      <h2 id="memories-title">{current ? "메모리 정보" : previous ? "메모리 대체" : editor ? "새 메모리" : "내 메모리"}</h2>
      <button type="button" className="btn btn--small" disabled={saving} onClick={() => ref.current?.close()}>닫기</button>
    </div>
    {!editor ? <div className="mem-list">
      {notice && <p className="deletion-notice" role="status">{notice}</p>}
      <p className="muted">고정하거나 확인한 메모리는 질문과 관련이 있을 때 우선 사용합니다.</p>
      <div className="row">
        <input type="search" aria-label="메모리 검색" placeholder="내용 또는 출처 검색" value={query}
               onChange={(e) => { setQuery(e.target.value); setLimit(25); }} />
        <button type="button" className="btn btn--primary" disabled={loading || !!error} onClick={() => show({ kind: "new" })}>새 메모리</button>
      </div>
      {loading ? <p role="status">불러오는 중…</p> : error ? <div>
        <p className="error" role="alert">{error}</p><button className="linklike" onClick={reload}>다시 시도</button>
      </div> : <>
        {!matches.length && <p className="muted">{query ? "검색 결과가 없습니다." : "저장된 메모리가 없습니다."}</p>}
        <ul>{matches.slice(0, limit).map((m) => <li key={m.id}>
          <button className="mem-item" type="button" onClick={() => show({ kind: "edit", item: m })}>
            <span>{m.text}</span>
            <small>{[status(m), m.pinned && "고정", m.user_confirmed && "확인 완료",
              visibility[m.visibility], m.source].filter(Boolean).join(" · ")}</small>
          </button>
        </li>)}</ul>
        {matches.length > limit && <button className="btn" onClick={() => setLimit(limit + 25)}>더 보기</button>}
      </>}
    </div> : <form key={editor.kind} onSubmit={save} autoComplete="off">
      {current ? <div className="mem-text">
        <p>{current.text}</p><small>{visibility[current.visibility]}</small>
        {current.promotion_summary_id && <p><a href={hrefFor({ wiki: current.promotion_summary_id })}>
          요약 근거와 승격 내역 보기
        </a></p>}
        {current.supersedes_id && <p className="help">이전 내용 · {related(current.supersedes_id)}</p>}
        {current.superseded_by_id && <p className="help">후속 내용 · {related(current.superseded_by_id)}</p>}
        {!current.superseded_by_id && <button type="button" className="linklike" disabled={saving}
          onClick={() => show({ kind: "replace", item: current })}>새 내용으로 대체</button>}
      </div> : <label>내용
        <textarea name="text" rows={3} required defaultValue={previous?.text} />
        <span className="help">{previous && "유효 시작 시점에 이전 내용을 대체합니다. "}새 메모리는 나만 볼 수 있습니다.</span>
      </label>}
      <div className="mem-fields">
        <label>출처<input name="source" required maxLength={128} defaultValue={current?.source ?? "owner"} /></label>
        <label>확신도 (0~1)<input name="confidence" type="number" min={0} max={1} step="any"
          placeholder="미지정" defaultValue={current?.confidence ?? ""} /></label>
        <label>유효 시작 (KST)<input name="valid_from" type="datetime-local" defaultValue={localTime(current?.valid_from)} /></label>
        <label>유효 종료 (KST)<input name="valid_to" type="datetime-local" defaultValue={localTime(current?.valid_to)} /></label>
      </div>
      <div className="mem-flags">
        <label><input name="pinned" type="checkbox" defaultChecked={current?.pinned} /> 고정</label>
        <label><input name="user_confirmed" type="checkbox" defaultChecked={current?.user_confirmed} /> 직접 확인함</label>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      <div className="dialog-actions">
        {current && <DeletionButton api={api} kind="memory" id={current.id} preview={current.text} disabled={saving}
          onDeleted={(receipt) => {
            setItems([]);
            setQuery("");
            reload();
            onDeleted?.(receipt);
          }} />}
        <button type="button" className="btn" disabled={saving} onClick={() => show(previous ? { kind: "edit", item: previous } : null)}>취소</button>
        <button className="btn btn--primary" disabled={saving}>{saving ? "저장 중…" : previous ? "대체 저장" : "저장"}</button>
      </div>
    </form>}
  </dialog>;
}
