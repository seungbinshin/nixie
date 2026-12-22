import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Wiki } from "../components/Wiki";
import { deletionNotice } from "../components/DeletionButton";

const api = "/u/demo/owner";
const item = {
  id: "d1", title: "배포 결정", topic: "개발", tags: ["배포"], kind: "episode", episode_type: "decision",
  source: "회의록", ts: "2026-01-05T00:00:00Z", snippet: "금요일 배포", follows: null,
};
const list = { items: [item], topics: [{ topic: "개발", count: 51, last: item.ts }], integrity_ok: true, has_more: true };
const props = () => ({ api, docId: null, version: 0, onNavigate: vi.fn(), say: vi.fn() });
const change = (field: HTMLElement, value: string) => fireEvent.change(field, { target: { value } });
const flushSearch = () => act(async () => { await vi.advanceTimersByTimeAsync(250); });
const nativeModal = Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, "showModal");

beforeEach(() => {
  vi.useFakeTimers();
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true, value(this: HTMLDialogElement) { this.open = true; },
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  if (nativeModal) Object.defineProperty(HTMLDialogElement.prototype, "showModal", nativeModal);
  else Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
});

describe("work archive", () => {
  it("keeps the document on a failed request and clears it on confirmed withdrawal", async () => {
    const receipt = { revision: 5, target_type: "archive", target_id: item.id, affected: { archive: [item.id], memory: [] } };
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({
      ...item, body: item.snippet, refs: [], backlinks: [], read_only: true,
    })).mockResolvedValueOnce(Response.json({ detail: "retry" }, { status: 503 })).mockResolvedValueOnce(Response.json(receipt));
    const p = { ...props(), docId: item.id, onDeleted: vi.fn() };
    await act(async () => { render(<Wiki {...p} />); });
    fireEvent.click(screen.getByText("문서 삭제 요청"));
    const dialog = within(screen.getByRole("dialog", { name: "문서 삭제 요청" }));
    expect(dialog.getByText(/후속 메모/)).toBeTruthy();
    expect(dialog.getByText(/ZIP/)).toBeTruthy();
    expect(dialog.getByText(/동기화/)).toBeTruthy();
    await act(async () => { fireEvent.click(dialog.getByText("삭제 확인")); });
    expect(dialog.getByRole("alert")).toBeTruthy();
    expect(screen.getByText(item.snippet)).toBeTruthy();
    expect(p.onDeleted).not.toHaveBeenCalled();
    expect(p.onNavigate).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(dialog.getByText("삭제 확인")); });
    expect(fetch).toHaveBeenCalledTimes(3);
    const [path, init] = fetch.mock.calls[2];
    expect([path, init?.method]).toEqual([api + "/deletions", "POST"]);
    expect(JSON.parse(String(init?.body))).toEqual({ target_type: "archive", target_id: item.id, confirmed: true });
    expect(p.onDeleted).toHaveBeenCalledWith(receipt);
    expect(deletionNotice(receipt)).toBe("문서 1건을 조회와 검색에서 제외했습니다.");
    expect(p.onNavigate).toHaveBeenCalledWith("/?wiki");
    expect(screen.queryByText(item.title)).toBeNull();
    expect(screen.queryByText(item.snippet)).toBeNull();
  });

  it("does not leave metadata or the note editor behind when a refreshed document is unavailable", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({
      ...item, body: item.snippet, refs: [], backlinks: [], read_only: true,
    })).mockResolvedValueOnce(Response.json({}, { status: 404 }));
    const p = { ...props(), docId: item.id };
    const view = render(<Wiki {...p} />);
    await flushSearch();
    expect(screen.getByText(item.title)).toBeTruthy();
    await act(async () => { view.rerender(<Wiki {...p} version={1} />); });
    expect(screen.getByRole("alert").textContent).toContain("찾을 수 없습니다");
    expect(screen.queryByText(item.title)).toBeNull();
    expect(screen.queryByLabelText(/후속 메모/)).toBeNull();
    expect(screen.queryByText("이 문서 요약")).toBeNull();
  });

  it("preserves plain search, combines filters and resets pagination on a criteria change", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async () => Response.json(list));
    const query = (index: number) => Object.fromEntries(new URL(String(fetch.mock.calls[index][0]), location.origin).searchParams);
    render(<Wiki {...props()} />);
    await flushSearch();
    expect(query(0)).toEqual({ q: "", limit: "50", offset: "0" });
    expect(screen.getByRole("link", { name: /배포 결정.*결정.*회의록.*#배포/ }).getAttribute("href")).toBe("/?wiki=d1");

    change(screen.getByLabelText("업무 위키 검색"), "금요일");
    fireEvent.click(screen.getByText("개발", { selector: "button" }));
    fireEvent.click(screen.getByText("검색 조건"));
    change(screen.getByLabelText("문서 종류"), "episode");
    change(screen.getByLabelText("에피소드 유형"), "decision");
    change(screen.getByLabelText("태그"), " 배포 ");
    change(screen.getByLabelText("출처"), "회의록");
    change(screen.getByLabelText("시작일 (KST)"), "2026-01-05");
    change(screen.getByLabelText("종료일 (KST)"), "2026-01-04");
    fireEvent.click(screen.getByLabelText("다양한 주제와 출처 우선"));
    await flushSearch();
    expect(screen.getByRole("alert").textContent).toContain("종료일");
    expect(fetch).toHaveBeenCalledTimes(1);
    change(screen.getByLabelText("종료일 (KST)"), "2026-01-05");
    await flushSearch();
    const filtered = { q: "금요일", limit: "50", offset: "0", topic: "개발", kind: "episode", tag: "배포",
      source: "회의록", episode_type: "decision", since: "2026-01-05", until: "2026-01-05", diverse: "true" };
    expect(query(1)).toEqual(filtered);
    fetch.mockResolvedValueOnce(Response.json({ ...list, has_more: false }));
    fireEvent.click(screen.getByText("다음 페이지"));
    await flushSearch();
    expect(query(2)).toEqual({ ...filtered, offset: "50" });
    expect((screen.getByText("다음 페이지") as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByText("조건 초기화"));
    await flushSearch();
    expect(query(3)).toEqual({ q: "금요일", topic: "개발", limit: "50", offset: "0" });
  });

  it("ignores late results and displays the integrity status even for legacy documents", async () => {
    let complete!: (response: Response) => void;
    const fetch = vi.spyOn(globalThis, "fetch")
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { complete = resolve; }))
      .mockResolvedValueOnce(Response.json({ ...list, integrity_ok: false, has_more: undefined,
        items: [{ ...item, title: "이전 작업", kind: "task", source: undefined, episode_type: undefined }] }));
    render(<Wiki {...props()} />);
    await flushSearch();
    change(screen.getByLabelText("업무 위키 검색"), "이전 작업");
    expect(fetch.mock.calls[0][1]?.signal?.aborted).toBe(true);
    await flushSearch();
    await act(async () => { complete(Response.json(list)); });
    expect(screen.getByText(/무결성 오류/)).toBeTruthy();
    expect(screen.getByText("이전 작업")).toBeTruthy();
    expect(screen.queryByText(item.title)).toBeNull();
    expect(screen.queryByText("다음 페이지")).toBeNull();
  });

  it("archives one episode and navigates to its read-only document", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({ id: item.id }))
      .mockResolvedValueOnce(Response.json({ ...item, body: item.snippet, refs: [], backlinks: [], read_only: true }));
    const p = props();
    const { rerender } = render(<Wiki {...p} />);
    fireEvent.click(screen.getByText("새 에피소드"));
    const form = within(screen.getByRole("dialog"));
    change(form.getByLabelText("제목"), item.title);
    change(form.getByLabelText("주제"), item.topic);
    change(form.getByRole("combobox"), "decision");
    change(form.getByLabelText("출처"), item.source);
    change(form.getByLabelText("태그"), " 배포, ,배포,검토 ");
    change(form.getByLabelText("내용"), item.snippet);
    await act(async () => { fireEvent.click(form.getByText("보관")); });
    expect(fetch).toHaveBeenCalledTimes(1);
    const [url, init] = fetch.mock.calls[0];
    expect([url, init?.method]).toEqual([api + "/archive/episodes", "POST"]);
    expect(JSON.parse(String(init?.body))).toEqual({ title: item.title, topic: item.topic,
      body: item.snippet, episode_type: "decision", source: item.source, tags: ["배포", "검토"] });
    expect(p.onNavigate).toHaveBeenCalledWith("/?wiki=d1");
    await act(async () => { rerender(<Wiki {...p} docId={item.id} />); });
    expect(screen.getByText("보관됨 · 수정 불가")).toBeTruthy();
    expect(screen.getByText("출처 회의록")).toBeTruthy();
    expect(screen.getByText("#배포")).toBeTruthy();
    expect(screen.getByText(item.snippet)).toBeTruthy();
    expect(screen.getByRole("textbox")).toBe(screen.getByLabelText(/후속 메모/));
  });

  it("retains the draft on invalid tags or a rejected submission", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({}, { status: 422 }));
    const p = props();
    render(<Wiki {...p} />);
    fireEvent.click(screen.getByText("새 에피소드"));
    const form = within(screen.getByRole("dialog"));
    for (const name of ["제목", "주제", "내용"]) change(form.getByLabelText(name), "관찰 기록");
    change(form.getByLabelText("태그"), "가".repeat(65));
    fireEvent.click(form.getByText("보관"));
    expect(form.getByRole("alert").textContent).toContain("태그");
    expect(fetch).not.toHaveBeenCalled();
    change(form.getByLabelText("태그"), "");
    await act(async () => { fireEvent.click(form.getByText("보관")); });
    expect(form.getByRole("alert").textContent).toContain("입력값");
    expect(JSON.parse(String(fetch.mock.calls[0][1]?.body))).toMatchObject({ source: "owner", episode_type: "observation" });
    expect((form.getByLabelText("내용") as HTMLTextAreaElement).value).toBe("관찰 기록");
    expect(p.onNavigate).not.toHaveBeenCalled();
  });
});
