import { useCallback, useEffect, useRef, useState } from "react";
import { kstShort } from "../time";
import { canWrite, chooseFolder, folderSupported, savedFolder, syncFolder, type SyncResult } from "../wikiSync";

// Keep syncing while the user is in chat, including when a memory deletion
// withdraws a copy from the archive. Never display a browser prompt in the background.
export function useWikiFolder(api: string, version: number, deletionVersion: number, revision: { current: number }) {
  const [folder, setFolder] = useState("");
  const [sync, setSync] = useState<SyncResult | null>(null);
  const [error, setError] = useState("");
  const [syncing, setSyncing] = useState(false);
  const ticket = useRef(0);

  const run = useCallback(async (action: "auto" | "pick" | "manual") => {
    const id = ++ticket.current;
    const pick = action === "pick";
    setSyncing(true);
    try {
      const h = pick ? await chooseFolder() : await savedFolder(api);
      if (!h || id !== ticket.current) return;
      if (!pick) setFolder(h.name);
      if (!(await canWrite(h, action !== "auto"))) {
        setError("폴더에 쓰기 권한이 없어 이전 사본이 남아 있을 수 있습니다. 동기화를 다시 눌러 주세요.");
        return;
      }
      const result = await syncFolder(api, h, pick, () => revision.current);
      if (id !== ticket.current) return;
      setFolder(result.folder);
      setSync(result);
      setError("");
    } catch (e) {
      if (id === ticket.current && (e as DOMException)?.name !== "AbortError") {
        setError(e instanceof Error && e.message === "unmanaged file"
          ? "같은 이름의 파일이 있어 동기화를 중단했습니다. 빈 전용 폴더를 선택해 주세요."
          : "로컬 동기화를 완료하지 못했습니다. 이전 사본이 남아 있을 수 있으니 다시 동기화해 주세요.");
      }
    } finally {
      if (id === ticket.current) setSyncing(false);
    }
  }, [api, revision]);

  useEffect(() => {
    if (!api || !folderSupported()) return;
    void run("auto");
    return () => { ++ticket.current; };
  }, [api, version, deletionVersion, run]);

  if (!folderSupported()) return null;
  return { folder, sync, syncing, error, run };
}

export function WikiFolder({ state }: { state: ReturnType<typeof useWikiFolder> }) {
  if (!state) return null;
  const { folder, sync, syncing, error, run } = state;
  return <>
    <button type="button" className="btn btn--small" disabled={syncing} aria-busy={syncing}
            onClick={() => void run(folder ? "manual" : "pick")}>
      {folder ? "로컬 폴더 동기화" : "로컬 폴더에 저장"}
    </button>
    {folder && <button type="button" className="btn btn--small btn--ghost" disabled={syncing}
                       onClick={() => void run("pick")}>폴더 바꾸기</button>}
    {error ? <p className="small error" role="alert">{error}</p> : sync && (
      <p className="muted small" role="status">
        '{sync.folder}' 동기화 {kstShort(sync.at)} · 새 파일 {sync.written} · 되돌림 {sync.restored} · 변경 없음 {sync.unchanged} · 정리 {sync.removed}
        {sync.preserved > 0 && <span className="error"> · 수정한 사본 {sync.preserved}건은 직접 정리해 주세요.</span>}
      </p>
    )}
  </>;
}
