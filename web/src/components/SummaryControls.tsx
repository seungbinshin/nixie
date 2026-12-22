import { useEffect, useRef, useState } from "react";
import { ApiError, request } from "../api";
import { hrefFor } from "../route";
import type { WikiDoc } from "../types";
import "./SummaryControls.css";

export const SOURCE_LIMIT = 10;
export type SummarySource = Pick<WikiDoc, "id" | "title">;

interface DialogProps {
  api: string;
  sources: SummarySource[];
  onClose(): void;
  onSaved(id: string): void;
}

export function SummaryDialog({ api, sources, onClose, onSaved }: DialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!ref.current?.open) ref.current?.showModal();
  }, []);

  async function submit(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (saving || !sources.length || sources.length > SOURCE_LIMIT) return;
    const data = new FormData(e.currentTarget);
    const title = String(data.get("title") ?? "").trim() || undefined;
    const topic = String(data.get("topic") ?? "").trim() || undefined;
    setError("");
    setSaving(true);
    try {
      const saved = await request<{ id: string }>(api + "/archive/summaries", {
        method: "POST", body: { source_ids: sources.map((source) => source.id), title, topic },
      });
      if (ref.current) onSaved(saved.id);
    } catch (err) {
      const status = err instanceof ApiError ? err.status : 0;
      setError(status === 404 || status === 422
        ? "원문 선택과 입력 내용을 확인해 주세요."
        : status === 409 ? "원문을 확인할 수 없습니다. 위키 목록을 새로고침해 주세요."
        : "요약을 보관하지 못했습니다. 위키에서 저장 여부를 확인한 후 다시 시도해 주세요.");
      setSaving(false);
    }
  }

  return <dialog className="settings summary-dialog" ref={ref} aria-labelledby="summary-title" onClose={onClose}
                 onCancel={(e) => { if (saving) e.preventDefault(); }}>
    <form onSubmit={submit}>
      <h2 id="summary-title">요약 문서 만들기</h2>
      <p className="small muted">설정된 모델로 원문을 요약합니다. 모델이 없으면 원문에서 문장을 발췌합니다.
        원문은 유지되며 요약은 수정할 수 없는 새 문서로 보관됩니다.</p>
      <ul className="summary-docs" aria-label="선택한 원문">
        {sources.map(({ id, title }) => <li key={id}>{title} <span className="small muted">{id}</span></li>)}
      </ul>
      <fieldset disabled={saving}>
        <label className="wiki-field">요약 제목 (선택)<input name="title" maxLength={120} /></label>
        <label className="wiki-field">주제 (선택)<input name="topic" maxLength={120} /></label>
      </fieldset>
      {error && <p role="alert" className="error">{error}</p>}
      {saving && <p role="status">원문 {sources.length}건을 요약하고 있습니다.</p>}
      <div className="dialog-actions">
        <button type="button" className="btn" disabled={saving} onClick={() => ref.current?.close()}>취소</button>
        <button type="submit" className="btn btn--primary" disabled={saving} aria-busy={saving}>요약 생성 및 보관</button>
      </div>
    </form>
  </dialog>;
}

export function SummaryEvidence({ doc, go }: {
  doc: WikiDoc;
  go(id: string): React.MouseEventHandler<HTMLAnchorElement>;
}) {
  const titles = new Map(doc.sources?.map(({ id, title }) => [id, title]));
  const ids = doc.source_ids ?? [...titles.keys()];
  const version = doc.model_version === "unreported" ? null : doc.model_version;
  return <section className="wiki-links summary-evidence" aria-labelledby="summary-evidence-h">
    <h3 id="summary-evidence-h">요약 근거</h3>
    <p className="small muted">생성 모델 {doc.model || "제공되지 않음"} · 버전 {version || "제공되지 않음"}
      {doc.generator_version && ` · 요약기 v${doc.generator_version}`}</p>
    <ul>
      {ids.map((id) => <li key={id}>
        <a href={hrefFor({ wiki: id })} onClick={go(id)}>{titles.get(id) || id}</a>
        {titles.get(id) && titles.get(id) !== id && <span className="small muted"> {id}</span>}
      </li>)}
    </ul>
  </section>;
}
