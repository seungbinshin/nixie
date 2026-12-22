import { useEffect, useState } from "react";
import { ApiError, request } from "../api";
import { hrefFor } from "../route";
import { kstFull, kstShort } from "../time";
import { IconBack, IconFollowUp } from "../icons";
import { Markdown } from "./Markdown";
import type { WikiDoc, WikiItem, WikiList } from "../types";
import { canWrite, chooseFolder, folderSupported, savedFolder, syncBundle, type Bundle, type SyncResult } from "../wikiSync";
import { emptyFilters, EpisodeDialog, KIND, WikiFilters, WikiMeta } from "./WikiControls";
import { SOURCE_LIMIT, SummaryDialog, SummaryEvidence, type SummarySource } from "./SummaryControls";
import { PromotionPanel } from "./PromotionPanel";

const PAGE_SIZE = 50;

interface Props {
  api: string;
  docId: string | null;
  version: number; // changes when the archive changes (real-time)
  onNavigate(href: string): void;
  say(text: string): void;
}

/** Work archive as a wiki. Documents are read-only; a follow-up note becomes a new document. */
export function Wiki({ api, docId, version, onNavigate, say }: Props) {
  const [q, setQ] = useState("");
  const [topic, setTopic] = useState("");
  const [filters, setFilters] = useState(emptyFilters);
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [selection, setSelection] = useState<SummarySource[] | null>(null);
  const [summarizing, setSummarizing] = useState(false);
  const invalidDates = !!(filters.since && filters.until && filters.since > filters.until);
  const [list, setList] = useState<WikiList | null>(null);
  const [doc, setDoc] = useState<WikiDoc | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const [saving, setSaving] = useState(false);
  const [sync, setSync] = useState<SyncResult | null>(null);
  const [syncing, setSyncing] = useState(false);
  const [folder, setFolder] = useState<string | null>(null);

  // Cancel both the debounce timer and any in-flight search when the criteria change.
  useEffect(() => {
    if (docId || invalidDates) return;
    const controller = new AbortController();
    const { signal } = controller;
    setLoading(true);
    setError(null);
    const timer = window.setTimeout(async () => {
      const qs = new URLSearchParams({ q, limit: String(PAGE_SIZE), offset: String(offset) });
      if (topic) qs.set("topic", topic);
      for (const [key, value] of Object.entries(filters)) {
        if (value && String(value).trim()) qs.set(key, String(value).trim());
      }
      try {
        const result = await request<WikiList>(`${api}/archive?${qs}`, { signal });
        if (!signal.aborted) setList(result);
      } catch {
        if (!signal.aborted) setError("목록을 불러오지 못했습니다.");
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    }, 250);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [api, docId, q, topic, filters, offset, invalidDates, version]);

  useEffect(() => {
    setDoc(null);
    setNote("");
    setSummarizing(false);
  }, [api, docId]);

  useEffect(() => { setSelection(null); }, [api]);

  useEffect(() => {
    if (!docId) return;
    const controller = new AbortController();
    const { signal } = controller;
    setError(null);
    request<WikiDoc>(`${api}/archive/${encodeURIComponent(docId)}`, { signal }).then((d) => {
      if (!signal.aborted) setDoc(d);
    }).catch((e) => {
      if (!signal.aborted) setError(e instanceof ApiError && e.status === 404
        ? "이 문서를 찾을 수 없습니다." : "문서를 불러오지 못했습니다.");
    });
    return () => controller.abort();
  }, [api, docId, version]);

  // local folder: show the saved folder; sync by itself when the archive changes and permission is still granted
  useEffect(() => {
    if (!folderSupported()) return;
    void savedFolder().then(async (h) => {
      if (!h) return;
      setFolder(h.name);
      if (version > 0 && (await canWrite(h, false))) {
        try {
          setSync(await syncBundle(h, await request<Bundle>(`${api}/archive/bundle`)));
        } catch {
          /* the next manual sync reports the error */
        }
      }
    });
  }, [api, version]);

  const runSync = async (pick: boolean) => {
    setSyncing(true);
    try {
      let h = pick ? null : await savedFolder();
      if (!h) h = await chooseFolder();
      if (!(await canWrite(h, true))) {
        say("폴더 쓰기 권한이 없습니다.");
        return;
      }
      setFolder(h.name);
      const r = await syncBundle(h, await request<Bundle>(`${api}/archive/bundle`));
      setSync(r);
      say(`로컬 폴더 '${r.folder}'에 동기화했습니다. 새 파일 ${r.written}개, 원본으로 되돌린 파일 ${r.restored}개.`);
    } catch (e) {
      if ((e as DOMException)?.name !== "AbortError") say("로컬 폴더에 저장하지 못했습니다.");
    } finally {
      setSyncing(false);
    }
  };

  const addNote = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!doc || !note.trim()) return;
    setSaving(true);
    try {
      const n = await request<{ id: string }>(`${api}/archive/${encodeURIComponent(doc.id)}/notes`, { method: "POST", body: { text: note } });
      setNote("");
      say("후속 메모를 새 문서로 보관했습니다.");
      onNavigate(hrefFor({ wiki: n.id }));
    } catch {
      say("메모를 보관하지 못했습니다.");
    } finally {
      setSaving(false);
    }
  };

  const go = (id: string) => (e: React.MouseEvent<HTMLAnchorElement>) => {
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button !== 0) return;
    e.preventDefault();
    onNavigate(hrefFor({ wiki: id }));
  };

  const sources = docId ? (doc && doc.id === docId && doc.kind !== "summary" ? [doc] : []) : selection;
  const summaryDialog = summarizing && sources?.length ? (
    <SummaryDialog api={api} sources={sources} onClose={() => setSummarizing(false)} onSaved={(id) => {
      setSummarizing(false);
      if (!docId) setSelection(null);
      say("요약을 새 문서로 보관했습니다.");
      onNavigate(hrefFor({ wiki: id }));
    }} />
  ) : null;

  const tools = (
    <div className="wiki-tools">
      <button type="button" className="btn btn--small btn--primary" aria-haspopup="dialog" onClick={() => setCreating(true)}>새 에피소드</button>
      {selection ? <>
        <button type="button" className="btn btn--small btn--primary" aria-haspopup="dialog"
                disabled={!selection.length || !list?.integrity_ok} onClick={() => setSummarizing(true)}>
          선택 문서 요약 ({selection.length}건)
        </button>
        <button type="button" className="btn btn--small btn--ghost" onClick={() => setSelection(null)}>선택 취소</button>
        <p role="status" className="small muted">원문을 최대 {SOURCE_LIMIT}건까지 선택할 수 있습니다. 다른 페이지에서도 선택이 유지됩니다.</p>
      </> : (
        <button type="button" className="btn btn--small" disabled={!list?.integrity_ok}
                onClick={() => setSelection([])}>요약할 문서 선택</button>
      )}
      {creating && <EpisodeDialog api={api} topic={topic} onClose={() => setCreating(false)} onSaved={(id) => {
        setCreating(false);
        say("에피소드를 보관했습니다.");
        onNavigate(hrefFor({ wiki: id }));
      }} />}
      {folderSupported() ? (
        <>
          <button type="button" className="btn btn--small" disabled={syncing} aria-busy={syncing} onClick={() => void runSync(false)}>
            {folder ? "로컬 폴더 동기화" : "로컬 폴더에 저장"}
          </button>
          {folder && <button type="button" className="btn btn--small btn--ghost" onClick={() => void runSync(true)}>폴더 바꾸기</button>}
        </>
      ) : null}
      <a className="btn btn--small btn--ghost" href={`${api}/archive/export.zip`} download="nixie-wiki.zip">ZIP 내려받기</a>
      {sync && (
        <p className="muted small" role="status">
          '{sync.folder}' 동기화 {kstShort(sync.at)} · 새 파일 {sync.written} · 되돌림 {sync.restored} · 변경 없음 {sync.unchanged}
        </p>
      )}
    </div>
  );

  if (docId) {
    return (
      <section className="conversation wiki" aria-labelledby="main-h">
        <header className="conv-head">
          <p><a href={hrefFor({ wiki: "" })} onClick={(e) => { e.preventDefault(); onNavigate(hrefFor({ wiki: "" })); }}><IconBack /> 업무 위키</a></p>
          <h2 id="main-h" tabIndex={-1}>{doc ? doc.title : "업무 위키 문서"}</h2>
          {doc && (
            <p className="conv-meta">
              <WikiMeta item={doc} />
              <time dateTime={doc.ts}>{kstFull(doc.ts)}</time>
              <span className="tag tag--lock">보관됨 · 수정 불가</span>
              {doc.kind !== "summary" && <button type="button" className="btn btn--small" aria-haspopup="dialog"
                onClick={() => setSummarizing(true)}>이 문서 요약</button>}
            </p>
          )}
        </header>
        <div className="messages wiki-doc" tabIndex={0} aria-label="문서 본문">
          {error ? <p className="error" role="alert">{error}</p> : !doc ? <p className="muted" role="status">불러오는 중…</p> : (
            <>
              <Markdown text={doc.body} headingShift={1} onNavigate={onNavigate} />
              {doc.kind === "summary" && <>
                <SummaryEvidence doc={doc} go={go} />
                <PromotionPanel key={doc.id} api={api} doc={doc} onNavigate={onNavigate} say={say} />
              </>}
              {(doc.follows || doc.refs.length > 0) && (
                <section aria-labelledby="refs-h" className="wiki-links">
                  <h3 id="refs-h">관련 문서</h3>
                  <ul>
                    {doc.follows && <li>이어지는 원문: <a href={hrefFor({ wiki: doc.follows.id })} onClick={go(doc.follows.id)}>{doc.follows.title}</a></li>}
                    {doc.refs.map((r) => <li key={r.id}><a href={hrefFor({ wiki: r.id })} onClick={go(r.id)}>{r.title}</a></li>)}
                  </ul>
                </section>
              )}
              {doc.backlinks.length > 0 && (
                <section aria-labelledby="back-h" className="wiki-links">
                  <h3 id="back-h">이 문서를 이어 가는 문서</h3>
                  <ul>{doc.backlinks.map((b) => <li key={b.id}><a href={hrefFor({ wiki: b.id })} onClick={go(b.id)}>{b.title}</a> <span className="muted">({KIND[b.kind] ?? b.kind})</span></li>)}</ul>
                </section>
              )}
            </>
          )}
        </div>
        {doc && (
          <form className="composer" onSubmit={addNote}>
            <label htmlFor="note-input">후속 메모 (원문은 바뀌지 않고, 메모가 새 문서로 보관됩니다)</label>
            <div className="composer-row">
              <textarea id="note-input" rows={2} value={note} onChange={(e) => setNote(e.target.value)} />
              <button type="submit" className="btn btn--primary" disabled={saving || !note.trim()} aria-busy={saving}>보관</button>
            </div>
          </form>
        )}
        {summaryDialog}
      </section>
    );
  }

  return (
    <section className="conversation wiki" aria-labelledby="main-h">
      <header className="conv-head">
        <h2 id="main-h" tabIndex={-1}>업무 위키</h2>
        <p className="conv-meta">에이전트가 수행한 업무를 자동으로 보관합니다 · 보관 문서는 수정할 수 없습니다
          {list && !list.integrity_ok && <span className="error"> · 무결성 오류</span>}</p>
        {tools}
      </header>
      <div className="messages">
        <div className="wiki-search">
          <label htmlFor="wiki-q" className="sr-only">업무 위키 검색</label>
          <input id="wiki-q" type="search" placeholder="검색 (예: 회의실, 휴가, 사용자1)" value={q} onChange={(e) => { setQ(e.target.value); setOffset(0); }} />
          {list && list.topics.length > 0 && (
            <div className="quick" role="group" aria-label="주제">
              <button type="button" className="chip" aria-pressed={!topic} onClick={() => { setTopic(""); setOffset(0); }}>전체</button>
              {list.topics.map((t) => (
                <button key={t.topic} type="button" className="chip" aria-pressed={topic === t.topic} onClick={() => { setTopic(topic === t.topic ? "" : t.topic); setOffset(0); }}>
                  {t.topic} <span className="muted">{t.count}</span>
                </button>
              ))}
            </div>
          )}
          <WikiFilters filters={filters} onChange={(next) => { setFilters(next); setOffset(0); }} />
        </div>
        {invalidDates ? <p className="error" role="alert">종료일은 시작일과 같거나 이후여야 합니다.</p> :
          error ? <p className="error" role="alert">{error}</p> : loading || !list ? <p className="muted" role="status">불러오는 중…</p> :
          list.items.length === 0 ? <p className="muted">{q || topic || Object.values(filters).some(Boolean) ? "맞는 문서가 없습니다." : "아직 보관된 업무가 없습니다. 에이전트에게 업무를 맡기면 자동으로 보관됩니다."}</p> : (
            <ul className="wiki-list">
              {list.items.map((d: WikiItem) => {
                const selectable = selection && d.kind !== "summary";
                const checked = selection?.some((item) => item.id === d.id) ?? false;
                return <li key={d.id} className={selectable ? "summary-picker" : undefined}>
                  {selectable && <label>
                    <input type="checkbox" aria-label={d.title + " 요약 대상으로 선택"} checked={checked}
                           disabled={!checked && selection.length >= SOURCE_LIMIT}
                           onChange={() => setSelection(checked ? selection.filter((item) => item.id !== d.id)
                             : [...selection, { id: d.id, title: d.title }])} />
                  </label>}
                  <a className="wiki-item" href={hrefFor({ wiki: d.id })} onClick={go(d.id)}>
                    <span className="room-row">
                      <span className="room-name">{d.follows && <><IconFollowUp /><span className="sr-only">후속 메모: </span></>}{d.title}</span>
                      <time className="room-time" dateTime={d.ts} title={kstFull(d.ts)}>{kstShort(d.ts)}</time>
                    </span>
                    <span className="wiki-meta"><WikiMeta item={d} /></span>
                    <span className="room-last">{d.snippet}</span>
                  </a>
                </li>;
              })}
            </ul>
          )}
        {!invalidDates && (offset > 0 || list?.has_more) && (
          <nav className="wiki-pages" aria-label="검색 결과 페이지">
            <button type="button" className="btn btn--small" disabled={loading || !offset}
              onClick={() => setOffset(offset - PAGE_SIZE)}>이전 페이지</button>
            <span role="status">{offset / PAGE_SIZE + 1}페이지</span>
            <button type="button" className="btn btn--small" disabled={loading || !!error || !list?.has_more}
              onClick={() => setOffset(offset + PAGE_SIZE)}>다음 페이지</button>
          </nav>
        )}
      </div>
      {summaryDialog}
    </section>
  );
}
