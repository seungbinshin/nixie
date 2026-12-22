import { describe, expect, it } from "vitest";
import { sha256, syncBundle, type Bundle } from "../wikiSync";

// In-memory stand-in for a folder from showDirectoryPicker()
class FakeFile {
  constructor(public text = "") {}
}
class FakeDir {
  dirs = new Map<string, FakeDir>();
  files = new Map<string, FakeFile>();
  constructor(public name = "wiki") {}
  async getDirectoryHandle(n: string, o?: { create?: boolean }) {
    if (!this.dirs.has(n)) {
      if (!o?.create) throw new DOMException("Missing directory", "NotFoundError");
      this.dirs.set(n, new FakeDir(n));
    }
    return this.dirs.get(n)!;
  }
  async getFileHandle(n: string, o?: { create?: boolean }) {
    if (!this.files.has(n)) {
      if (!o?.create) throw new DOMException("Missing file", "NotFoundError");
      this.files.set(n, new FakeFile());
    }
    const f = this.files.get(n)!;
    return {
      getFile: async () => ({ text: async () => f.text, size: f.text.length,
        arrayBuffer: async () => new TextEncoder().encode(f.text).buffer }),
      createWritable: async () => ({ write: async (t: string) => { f.text = t; }, close: async () => undefined }),
    };
  }
  async removeEntry(n: string) {
    if (!this.files.delete(n)) throw new DOMException("Missing file", "NotFoundError");
  }
}

const handle = (dir: FakeDir) => dir as unknown as FileSystemDirectoryHandle;

async function bundle(): Promise<Bundle> {
  const files = [
    { path: "docs/a.md", content: "# 휴가 신청 요청\n", read_only: true },
    { path: "index.md", content: "# 업무 위키\n", read_only: false },
  ];
  return { seq: 1, count: 1, deletion_revision: 0, integrity_ok: true,
           files: await Promise.all(files.map(async (f) => ({ ...f, sha256: await sha256(f.content) }))) };
}

describe("local wiki folder", () => {
  it("writes new files, keeps equal ones, and restores an archived document changed on the computer", async () => {
    const root = new FakeDir();
    const b = await bundle();
    const first = await syncBundle(root as unknown as FileSystemDirectoryHandle, b);
    expect([first.written, first.restored, first.unchanged]).toEqual([2, 0, 0]);
    expect((await root.getDirectoryHandle("docs")).files.get("a.md")!.text).toBe("# 휴가 신청 요청\n");

    (await root.getDirectoryHandle("docs")).files.get("a.md")!.text = "# 누군가 고친 내용\n";
    const second = await syncBundle(handle(root), b, first.manifest);
    expect([second.written, second.restored, second.unchanged]).toEqual([0, 1, 1]);
    expect((await root.getDirectoryHandle("docs")).files.get("a.md")!.text).toBe("# 휴가 신청 요청\n");
  });

  it("removes unchanged withdrawn documents and empty topic hubs, never unrelated local files", async () => {
    const root = new FakeDir();
    const b = await bundle();
    b.files.push({ ...b.files[0], path: "topics/근무.md", read_only: false });
    const { manifest } = await syncBundle(handle(root), b);
    expect(JSON.stringify(manifest)).not.toContain("휴가 신청");
    const docs = await root.getDirectoryHandle("docs");
    docs.files.set("personal.md", new FakeFile("직접 작성"));
    const next = { ...b, count: 0, deletion_revision: 1, files: [b.files[1]] };
    const after = await syncBundle(handle(root), next, manifest);
    expect([after.removed, after.preserved]).toEqual([2, 0]);
    expect([...docs.files.keys()]).toEqual(["personal.md"]);
    expect((await root.getDirectoryHandle("topics")).files.size).toBe(0);
    expect(after.manifest.files.map((f) => f.path)).toEqual(["index.md"]);
    await expect(syncBundle(handle(root), b, after.manifest)).rejects.toThrow(/stale/);
    expect(docs.files.has("a.md")).toBe(false);
  });

  it("preserves edited copies, tolerates missing files and refuses to adopt a different folder's files", async () => {
    const root = new FakeDir();
    const b = await bundle();
    b.files.push({ ...b.files[0], path: "topics/근무.md", read_only: false });
    const before = await syncBundle(handle(root), b);
    const docs = await root.getDirectoryHandle("docs");
    docs.files.get("a.md")!.text = "직접 작성한 메모";
    (await root.getDirectoryHandle("topics")).files.clear();
    const next = { ...b, count: 0, deletion_revision: 1, files: [b.files[1]] };
    const out = await syncBundle(handle(root), next, before.manifest);
    expect([out.removed, out.preserved]).toEqual([0, 1]);
    expect(docs.files.get("a.md")!.text).toBe("직접 작성한 메모");
    await expect(syncBundle(handle(root), b)).rejects.toThrow(/unmanaged/);
    expect(docs.files.get("a.md")!.text).toBe("직접 작성한 메모");
  });

  it("validates the whole bundle, deletion generation and managed paths before changing any files", async () => {
    const root = new FakeDir();
    const b = await bundle();
    const { manifest } = await syncBundle(handle(root), b);
    const empty = { ...b, count: 0, files: [b.files[1]], deletion_revision: 1 };
    for (const invalid of [
      { ...empty, integrity_ok: false }, { ...empty, seq: 0 }, { ...empty, deletion_revision: 0 },
      { ...empty, count: 1 }, { ...empty, files: [] }, { ...empty, files: [{ ...b.files[1], content: "corrupt" }] },
      { ...empty, files: [...empty.files, { ...b.files[1], path: "topics/../other.md" }] },
    ]) await expect(syncBundle(handle(root), invalid, manifest)).rejects.toThrow();
    const bad = { ...manifest, files: [...manifest.files, { path: "../old.md", sha256: b.files[0].sha256 }] };
    await expect(syncBundle(handle(root), empty, bad)).rejects.toThrow(/bad path/);
    expect((await root.getDirectoryHandle("docs")).files.get("a.md")!.text).toBe(b.files[0].content);
    expect(root.files.get("index.md")!.text).toBe(b.files[1].content);
  });

  it("cannot write a stale bundle when a deletion arrives during preflight", async () => {
    const root = new FakeDir();
    const b = await bundle();
    let revision = 0;
    const pending = syncBundle(handle(root), b, undefined, { currentRevision: () => revision });
    revision++;
    await expect(pending).rejects.toThrow(/stale/);
    expect(root.files.size + root.dirs.size).toBe(0);
  });

  it("continues cleanup after a link refresh is interrupted by a second deletion", async () => {
    const root = new FakeDir();
    const b = await bundle();
    const { manifest } = await syncBundle(handle(root), b);
    let checkpoint = manifest;
    let revision = 1;
    const changed = { ...b.files[0], content: "# 링크 정리", sha256: await sha256("# 링크 정리") };
    const refresh = { ...b, deletion_revision: 1, files: [changed, b.files[1]] };
    await expect(syncBundle(handle(root), refresh, manifest, {
      currentRevision: () => revision,
      checkpoint: async (next) => { checkpoint = next; revision++; },
    })).rejects.toThrow(/stale/);
    const empty = { ...b, count: 0, deletion_revision: 2, files: [b.files[1]] };
    const final = await syncBundle(handle(root), empty, checkpoint);
    expect([final.removed, final.preserved]).toEqual([1, 0]);
    expect((await root.getDirectoryHandle("docs")).files.size).toBe(0);
  });

  it("refuses paths that leave the folder", async () => {
    const b = await bundle();
    b.files[0].path = "../x.md";
    await expect(syncBundle(new FakeDir() as unknown as FileSystemDirectoryHandle, b)).rejects.toThrow("bad path");
  });
});
