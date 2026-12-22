import { useEffect, useRef, useState } from "react";
import { ApiError, request } from "../api";
import type { WikiItem } from "../types";
import "./WikiControls.css";

export const KIND: Record<string, string> = {
  task: "작업", approval: "승인", meeting: "일정", note: "후속 메모", episode: "에피소드", summary: "요약",
};
const EPISODE: Record<string, string> = {
  task: "업무", decision: "결정", outcome: "결과", follow_up: "후속 조치",
  observation: "관찰", incident: "사건", lesson: "교훈",
};
const options = (labels: Record<string, string>) =>
  Object.entries(labels).map(([value, label]) => <option key={value} value={value}>{label}</option>);

export function WikiMeta({ item }: { item: Pick<WikiItem, "kind" | "episode_type" | "topic" | "source" | "tags"> }) {
  return <>
    <span className="tag">{KIND[item.kind] ?? item.kind}</span>
    {item.episode_type && item.episode_type !== "summary" && <span className="tag">{EPISODE[item.episode_type] ?? item.episode_type}</span>}
    <span>{item.topic}</span>
    {item.source && <span>출처 {item.source}</span>}
    {[...new Set(item.tags)].map((tag) => <span key={tag}>#{tag}</span>)}
  </>;
}

export const emptyFilters = { kind: "", episode_type: "", tag: "", source: "", since: "", until: "", diverse: false };
type Filters = typeof emptyFilters;

export function WikiFilters({ filters, onChange }: { filters: Filters; onChange(next: Filters): void }) {
  const count = Object.values(filters).filter(Boolean).length;
  const field = (key: keyof Omit<Filters, "diverse">) => ({
    value: filters[key],
    onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) =>
      onChange({ ...filters, [key]: e.target.value }),
  });
  return <details className="wiki-filters">
    <summary>검색 조건{count > 0 && <span className="muted"> · {count}개 적용</span>}</summary>
    <div className="wiki-fields">
      <label>문서 종류<select {...field("kind")}><option value="">전체</option>{options(KIND)}</select></label>
      <label>에피소드 유형<select {...field("episode_type")}><option value="">전체</option>{options(EPISODE)}<option value="summary">요약</option></select></label>
      <label>태그<input {...field("tag")} maxLength={64} placeholder="태그 하나" /></label>
      <label>출처<input {...field("source")} maxLength={128} /></label>
      <label>시작일 (KST)<input type="date" {...field("since")} max={filters.until} /></label>
      <label>종료일 (KST)<input type="date" {...field("until")} min={filters.since} /></label>
    </div>
    <div className="wiki-filter-actions">
      <label className="check"><input type="checkbox" checked={filters.diverse}
        onChange={(e) => onChange({ ...filters, diverse: e.target.checked })} />다양한 주제와 출처 우선</label>
      <button type="button" className="btn btn--small btn--ghost" onClick={() => onChange(emptyFilters)}>조건 초기화</button>
    </div>
  </details>;
}

interface EpisodeProps {
  api: string;
  topic: string;
  onClose(): void;
  onSaved(id: string): void;
}

export function EpisodeDialog({ api, topic, onClose, onSaved }: EpisodeProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!ref.current?.open) ref.current?.showModal();
  }, []);

  async function save(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (saving) return;
    const form = new FormData(e.currentTarget);
    const value = (key: string) => String(form.get(key) ?? "").trim();
    if (!value("title") || !value("topic") || !value("body")) {
      setError("제목, 주제, 내용을 입력해 주세요.");
      return;
    }
    const tags = [...new Set(value("tags").split(",").map((tag) => tag.trim()).filter(Boolean))];
    if (tags.length > 30 || tags.some((tag) => tag.length > 64)) {
      setError("태그는 최대 30개까지, 각 64자 이내로 입력해 주세요.");
      return;
    }
    setError("");
    setSaving(true);
    try {
      const doc = await request<{ id: string }>(api + "/archive/episodes", {
        method: "POST",
        body: { title: value("title"), topic: value("topic"), body: value("body"), tags,
          episode_type: value("episode_type"), source: value("source") || "owner" },
      });
      onSaved(doc.id);
    } catch (err) {
      setError(err instanceof ApiError && err.status === 422
        ? "에피소드의 입력값을 확인해 주세요." : "에피소드를 보관하지 못했습니다. 다시 시도해 주세요.");
      setSaving(false);
    }
  }

  return <dialog className="settings" ref={ref} aria-labelledby="episode-title" onClose={onClose}
                 onCancel={(e) => { if (saving) e.preventDefault(); }}>
    <form onSubmit={save}>
      <h2 id="episode-title">새 에피소드</h2>
      <p className="muted small">보관한 문서는 수정할 수 없습니다. 나중에 후속 메모를 추가할 수 있습니다.</p>
      <fieldset disabled={saving}>
        <label className="wiki-field">제목<input name="title" maxLength={120} required /></label>
        <div className="wiki-fields">
          <label>주제<input name="topic" maxLength={120} required defaultValue={topic} /></label>
          <label>에피소드 유형<select name="episode_type" defaultValue="observation">{options(EPISODE)}</select></label>
          <label>출처<input name="source" maxLength={128} defaultValue="owner" /></label>
          <label>태그<input name="tags" placeholder="쉼표로 구분" /></label>
        </div>
        <label className="wiki-field">내용<textarea name="body" maxLength={100000} required rows={6} /></label>
      </fieldset>
      {error && <p role="alert" className="error">{error}</p>}
      <div className="dialog-actions">
        <button type="button" className="btn" disabled={saving} onClick={() => ref.current?.close()}>취소</button>
        <button className="btn btn--primary" type="submit" disabled={saving} aria-busy={saving}>보관</button>
      </div>
    </form>
  </dialog>;
}
