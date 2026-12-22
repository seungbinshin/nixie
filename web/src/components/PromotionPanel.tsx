import { useEffect, useRef, useState } from "react";
import { ApiError, request } from "../api";
import { hrefFor } from "../route";
import type { WikiDoc } from "../types";
import "./PromotionPanel.css";

interface Candidate {
  id: string;
  summary_id: string;
  source_ids: string[];
  source: string;
  text: string;
  confidence: number;
  supersedes_id: string | null;
  status: "pending" | "confirmed" | "rejected" | "reverted";
  user_confirmed: boolean;
  memory_id: string | null;
}

interface Memory {
  id: string;
  text: string;
  superseded_by_id: string | null;
  valid_from: string | null;
}

interface Props {
  api: string;
  doc: WikiDoc;
  onNavigate(href: string): void;
  say(text: string): void;
}

const status = { pending: "확인 대기", confirmed: "승격 완료", rejected: "거부됨", reverted: "되돌림" };
const decisions = {
  confirm: ["승격 검토", "승격 확인", "이 내용을 확인하고 나만 볼 수 있는 메모리로 저장합니다."],
  reject: ["거부", "거부 확인", "이 후보를 거부합니다. 원문과 기존 메모리는 유지됩니다."],
  undo: ["승격 되돌리기", "되돌리기 확인", "승격한 메모리의 사용을 중지합니다. 대체했던 메모리가 유효하면 다시 사용합니다."],
};
type Review = { id: string; action: keyof typeof decisions };

function eligible(m: Memory) {
  return !m.superseded_by_id && (!m.valid_from || Date.parse(m.valid_from) <= Date.now());
}

function failure(err: unknown, action?: Review["action"]) {
  if (err instanceof ApiError) {
    if (err.status === 409 && err.message === "Archive integrity check failed")
      return "보관 문서의 무결성을 확인하지 못해 승격 처리를 중단했습니다.";
    if (err.status === 409 && action === "undo") return "후속 메모리가 있거나 이미 처리된 승격은 되돌릴 수 없습니다.";
    if (err.status === 404 || err.status === 409)
      return "후보 또는 연결된 메모리의 상태가 바뀌었습니다. 목록을 새로 불러와 주세요.";
    if (err.status === 422) return "후보 내용, 확신도와 대체할 메모리를 확인해 주세요.";
  }
  return "처리 결과를 확인할 수 없습니다. 다시 시도하기 전에 목록을 새로 불러와 주세요.";
}

export function PromotionPanel({ api, doc, onNavigate, say }: Props) {
  const url = api + "/promotions";
  const [items, setItems] = useState<Candidate[] | null>(null);
  const [memories, setMemories] = useState<Memory[] | null>(null);
  const [editing, setEditing] = useState(false);
  const [review, setReview] = useState<Review | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const saving = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    request<{ items: Candidate[] }>(url + "?summary_id=" + encodeURIComponent(doc.id), { signal })
      .then((data) => { if (!signal.aborted) setItems(data.items); })
      .catch(() => { if (!signal.aborted) setError("승격 후보를 불러오지 못했습니다."); });
    return () => controller.abort();
  }, [url, doc.id, refresh]);

  // Only retrieve owner facts when choosing a predecessor or showing an existing one.
  const needMemories = editing || !!items?.some((item) => item.supersedes_id);
  useEffect(() => {
    if (!needMemories) return;
    const controller = new AbortController();
    const { signal } = controller;
    request<Memory[]>(api + "/memories", { signal })
      .then((data) => { if (!signal.aborted) setMemories(data); })
      .catch(() => { if (!signal.aborted) setError("기존 메모리를 불러오지 못했습니다."); });
    return () => controller.abort();
  }, [api, needMemories, refresh, items]);

  function reload() {
    setReview(null);
    setError("");
    setItems(null);
    setMemories(null);
    setRefresh((n) => n + 1);
  }

  async function submit(path: string, body?: unknown) {
    if (saving.current) return;
    saving.current = true;
    setBusy(true);
    setError("");
    try {
      const saved = await request<Candidate>(url + path, { method: "POST", body });
      setItems((rows) => [saved, ...(rows ?? []).filter((item) => item.id !== saved.id)]);
      setEditing(false);
      setReview(null);
      say(saved.status === "pending" ? "후보를 등록했습니다. 확인 후에만 메모리로 저장됩니다." : status[saved.status]);
      setMemories(null);
    } catch (err) {
      setReview(null);
      setError(failure(err, review?.action));
    } finally {
      saving.current = false;
      setBusy(false);
    }
  }

  function propose(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!items || !memories) return;
    const form = new FormData(e.currentTarget);
    const text = String(form.get("text") ?? "").trim();
    const confidence = String(form.get("confidence") ?? "");
    if (!text || !confidence || !(Number(confidence) >= 0 && Number(confidence) <= 1)) {
      setError("후보 내용과 0부터 1 사이의 확신도를 입력해 주세요.");
      return;
    }
    void submit("", { summary_id: doc.id, text, confidence: Number(confidence), supersedes_id: form.get("previous") || undefined });
  }

  const byId = new Map(memories?.map((m) => [m.id, m]));
  return <section className="promotion-panel" aria-labelledby="promotion-heading">
    <div className="promotion-row">
      <h3 id="promotion-heading">메모리 승격</h3>
      {!editing && <button type="button" className="btn btn--small" disabled={!items || busy} onClick={() => {
        setReview(null); setEditing(true);
      }}>후보 작성</button>}
    </div>
    <p className="muted small">직접 확인한 후보만 비공개 메모리로 저장합니다. 요약과 원문은 그대로 남습니다.</p>
    {editing && <form onSubmit={propose}>
      <fieldset disabled={busy}>
        <label>후보 내용<textarea name="text" required maxLength={2000} rows={4} defaultValue={doc.body.slice(0, 2000)} /></label>
        {doc.body.length > 2000 && <p className="small">요약 앞부분 2,000자만 가져왔습니다. 기억할 사실을 짧게 정리해 주세요.</p>}
        <div className="wiki-fields">
          <label>확신도 (0~1)<input name="confidence" type="number" required step="any" min={0} max={1} placeholder="예) 0.8" /></label>
          <label>대체할 메모리<select name="previous" disabled={!memories}>
            <option value="">기존 메모리 유지</option>
            {memories?.filter(eligible).map((m) => <option key={m.id} value={m.id}>{m.text} · {m.id}</option>)}
          </select></label>
        </div>
        <div className="promotion-row">
          <button className="btn btn--primary" type="submit" disabled={!items || !memories}>후보 등록</button>
          <button className="btn" type="button" onClick={() => {
            setEditing(false);
            if (memories || !items?.some((item) => item.supersedes_id)) setError("");
          }}>취소</button>
        </div>
      </fieldset>
    </form>}
    {error && <p role="alert" className="error">{error} <button type="button" className="linklike" onClick={reload}>목록 새로고침</button></p>}
    {!error && (!items || (needMemories && !memories)) && <p role="status">불러오는 중…</p>}
    {items?.map((item) => {
      const active = review?.id === item.id ? review.action : null;
      const prev = item.supersedes_id ? byId.get(item.supersedes_id) : null;
      const blocked = item.supersedes_id && (!prev || !eligible(prev));
      const actions: Review["action"][] = item.status === "pending" ? ["confirm", "reject"]
        : item.status === "confirmed" ? ["undo"] : [];
      return <article key={item.id} aria-labelledby={"fact-" + item.id}>
        <div className="promotion-row"><span className="tag">{status[item.status]}</span>
          <span className="small">확신도 {item.confidence}</span>
          {item.user_confirmed && <span className="muted small">직접 확인함</span>}
          {item.memory_id && <span className="muted small">메모리 {item.memory_id}</span>}
        </div>
        <p className="promotion-text" id={"fact-" + item.id}>{item.text}</p>
        {item.supersedes_id && <p className="small">대체 대상 · {prev && prev.text + " · "}{item.supersedes_id}</p>}
        {item.status === "pending" && blocked && memories && <p className="error small">선택한 메모리를 대체할 수 없습니다.</p>}
        <details className="small muted"><summary>출처 {item.source}</summary>
          <ul>{item.source_ids.map((id) => {
            const href = hrefFor({ wiki: id });
            return <li key={id}><a href={href} onClick={(e) => {
              if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button !== 0) return;
              e.preventDefault(); onNavigate(href);
            }}>원문 {id}</a></li>;
          })}</ul>
        </details>
        {active ? <>
          <p id={"review-" + item.id}>{decisions[active][2]}</p>
          <div className="promotion-row">
            <button type="button" className="btn" disabled={busy} onClick={() => setReview(null)}>취소</button>
            <button type="button" className="btn btn--primary" aria-describedby={"review-" + item.id}
              disabled={busy || (active === "confirm" && !!blocked)} onClick={() => void submit(
                "/" + encodeURIComponent(item.id) + "/" + active, active === "confirm" ? { confirmed: true } : undefined
              )}>{decisions[active][1]}</button>
          </div>
        </> : actions.length > 0 && <div className="promotion-row">
          {actions.map((action) => <button type="button" className="btn btn--small" key={action}
            disabled={busy || editing || (action === "confirm" && !!blocked)}
            onClick={() => setReview({ id: item.id, action })}>{decisions[action][0]}</button>)}
        </div>}
      </article>;
    })}
  </section>;
}
