// The archive is authoritative. Keep one local mirror per owner. Track only
// paths and digests, never document bodies or a directory-wide file listing.
import { request } from "./api";

export interface BundleFile { path: string; content: string; sha256: string; read_only: boolean }
interface Generation { seq: number; deletion_revision: number }
export interface Bundle extends Generation { count: number; files: BundleFile[]; integrity_ok: boolean }
interface ManagedFile { path: string; sha256: string; prior?: string[] }
interface Manifest extends Generation { files: ManagedFile[] }
interface SyncOptions {
  currentRevision?(): number;
  checkpoint?(next: Manifest): Promise<void>;
}
export interface SyncResult {
  written: number; restored: number; unchanged: number; removed: number; preserved: number; folder: string; at: string;
}

type PermissionMode = { mode: "readwrite" };
type DirHandle = FileSystemDirectoryHandle & {
  queryPermission?(d: PermissionMode): Promise<PermissionState>;
  requestPermission?(d: PermissionMode): Promise<PermissionState>;
};
type Picker = (o?: { id?: string; mode?: "read" | "readwrite"; startIn?: string }) => Promise<DirHandle>;

export function folderSupported(): boolean {
  return typeof (window as unknown as { showDirectoryPicker?: Picker }).showDirectoryPicker === "function"
    && !!navigator.locks;
}

interface Mirror { handle: DirHandle; manifest?: Manifest }

// The old "folder" key has no owner or manifest. Never use it for automatic
// writes or cleanup. Users must choose a dedicated folder on first use.
async function mirror(api: string, value?: Mirror): Promise<Mirror | undefined> {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const r = indexedDB.open("nixie-wiki", 1);
    r.onupgradeneeded = () => r.result.createObjectStore("kv");
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
  try {
    return await new Promise((resolve, reject) => {
      const tx = db.transaction("kv", value ? "readwrite" : "readonly");
      const store = tx.objectStore("kv");
      const key = "mirror:" + api;
      const op = value ? store.put(value, key) : store.get(key);
      tx.oncomplete = () => resolve(value ?? op.result);
      tx.onabort = () => reject(tx.error);
    });
  } finally {
    db.close();
  }
}

export async function savedFolder(api: string): Promise<DirHandle | undefined> {
  // Wait for a first sync in another tab to finish binding the folder.
  return navigator.locks.request("nixie-wiki", async () => (await mirror(api))?.handle);
}

export async function chooseFolder(): Promise<DirHandle> {
  const pick = (window as unknown as { showDirectoryPicker: Picker }).showDirectoryPicker;
  return pick({ id: "nixie-wiki", mode: "readwrite", startIn: "documents" });
}

export async function canWrite(h: DirHandle, ask: boolean): Promise<boolean> {
  const mode: PermissionMode = { mode: "readwrite" };
  if ((await h.queryPermission?.(mode)) === "granted") return true;
  return ask ? (await h.requestPermission?.(mode)) === "granted" : false;
}

export async function sha256(value: string | ArrayBuffer): Promise<string> {
  const d = await crypto.subtle.digest("SHA-256", typeof value === "string" ? new TextEncoder().encode(value) : value);
  return Array.from(new Uint8Array(d)).map((b) => b.toString(16).padStart(2, "0")).join("");
}

function checkPaths(files: Manifest["files"]) {
  const paths = new Set<string>();
  for (const { path, sha256, prior = [] } of files) {
    const key = path.normalize("NFC").toLowerCase();
    if (path !== "index.md" && !/^docs\/[a-zA-Z0-9_-]+\.md$/.test(path)
        && !/^topics\/[^\\/:*?"<>|\x00-\x1f]+\.md$/.test(path)) throw new Error("bad path");
    if (paths.has(key) || ![sha256, ...prior].every((h) => /^[0-9a-f]{64}$/.test(h))) throw new Error("invalid manifest");
    paths.add(key);
  }
  if (!paths.has("index.md")) throw new Error("missing index");
}

async function fileAt(root: DirHandle, path: string, create: boolean) {
  const [first, name] = path.split("/");
  const dir = name ? await root.getDirectoryHandle(first, { create }) : root;
  const handle = await dir.getFileHandle(name ?? first, { create });
  return { dir, handle, name: name ?? first };
}

async function existing(root: DirHandle, path: string) {
  try {
    return await fileAt(root, path, false);
  } catch (e) {
    if ((e as DOMException).name !== "NotFoundError") throw e;
    return null;
  }
}

export async function syncBundle(root: DirHandle, bundle: Bundle, previous?: Manifest,
                                 options: SyncOptions = {}): Promise<SyncResult & { manifest: Manifest }> {
  const { seq, deletion_revision, files } = bundle;
  const stale = () => deletion_revision < (options.currentRevision?.() ?? 0);
  if (stale() || bundle.integrity_ok !== true || !Number.isSafeInteger(seq) || !Number.isSafeInteger(deletion_revision)
      || seq < (previous?.seq ?? 0) || deletion_revision < (previous?.deletion_revision ?? 0)) {
    throw new Error("stale or invalid archive");
  }
  checkPaths(files);
  if (previous) checkPaths(previous.files);
  if (bundle.count !== files.filter((f) => f.path.startsWith("docs/")).length) throw new Error("incomplete archive");
  const paths = new Set(files.map((f) => f.path));
  const missing = previous?.files.filter((f) => !paths.has(f.path)) ?? [];
  if (missing.length && deletion_revision === previous?.deletion_revision) throw new Error("unexpected missing files");

  // Check the complete input and all file name collisions before changing the folder.
  const managed = new Map(previous?.files.map((f) => [f.path, f]));
  for (const f of files) {
    if (await sha256(f.content) !== f.sha256) throw new Error("invalid file digest");
    if (!managed.has(f.path) && await existing(root, f.path)) throw new Error("unmanaged file");
  }
  if (stale()) throw new Error("stale archive");
  const manifest = { seq, deletion_revision, files: files.map(({ path, sha256 }) => ({ path, sha256 })) };
  const out = { written: 0, restored: 0, unchanged: 0, removed: 0, preserved: 0,
    folder: root.name, at: new Date().toISOString(), manifest };
  for (const f of missing) {
    const entry = await existing(root, f.path);
    if (!entry) continue;
    const digest = await sha256(await (await entry.handle.getFile()).arrayBuffer());
    if (digest !== f.sha256 && !f.prior?.includes(digest)) {
      out.preserved++;
      continue;
    }
    await entry.dir.removeEntry(entry.name);
    out.removed++;
  }

  // If a write is interrupted, either side of the atomic file swap may
  // still be on disk. Keep both digests until the last write completes.
  if (stale()) throw new Error("stale archive");
  const pending = manifest.files.map((file) => {
    const old = managed.get(file.path);
    if (!old || file.path === "index.md") return file;
    const prior = [old.sha256, ...(old.prior ?? [])].filter((hash) => hash !== file.sha256);
    return prior.length ? { ...file, prior } : file;
  });
  await options.checkpoint?.({ ...manifest, files: pending });
  for (const f of files) {
    if (stale()) throw new Error("stale archive");
    const { handle } = await fileAt(root, f.path, true);
    const cur = await handle.getFile();
    if (await sha256(await cur.arrayBuffer()) === f.sha256) {
      out.unchanged++;
      continue;
    }
    const w = await handle.createWritable();
    await w.write(f.content);
    if (stale()) {
      await w.abort();
      throw new Error("stale archive");
    }
    await w.close();
    if (cur.size && f.read_only) out.restored++;
    else out.written++;
  }
  if (pending.some((f) => "prior" in f)) await options.checkpoint?.(manifest);
  return out;
}

/** Read the binding and fetch the bundle inside one cross-tab lock. A queued
 * automatic sync may never switch back to a folder the owner disconnected. */
export function syncFolder(api: string, folder: DirHandle, picked: boolean,
                           currentRevision: () => number): Promise<SyncResult> {
  return navigator.locks.request("nixie-wiki", async () => {
    const current = await mirror(api);
    const same = current && await current.handle.isSameEntry(folder);
    if (!same && !picked) throw new Error("folder changed");
    const bundle = await request<Bundle>(api + "/archive/bundle");
    const result = await syncBundle(folder, bundle, same ? current.manifest : undefined, {
      currentRevision,
      checkpoint: async (manifest) => { await mirror(api, { handle: folder, manifest }); },
    });
    const { written, restored, unchanged, removed, preserved, at } = result;
    return { written, restored, unchanged, removed, preserved, at, folder: folder.name };
  });
}
