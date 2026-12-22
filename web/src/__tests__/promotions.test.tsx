import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PromotionPanel } from "../components/PromotionPanel";
import type { WikiDoc } from "../types";

const api = "/u/demo/owner";
const url = api + "/promotions";
const doc: WikiDoc = {
  id: "summary-1", ts: "2026-11-20T12:00:00.000Z", title: "주간 요약", topic: "회의", kind: "summary",
  tags: ["summary"], body: "회의는 오전에 합니다.", sha256: "", refs: [], follows: null, backlinks: [], read_only: true,
};
const pending = {
  id: "c1", text: "회의는 오전에", source: "archive:" + doc.id, source_ids: ["d1", "d2"], summary_id: doc.id,
  confidence: 0.9, supersedes_id: "old", status: "pending", user_confirmed: false, memory_id: null,
};
const confirmed = { ...pending, status: "confirmed", user_confirmed: true, memory_id: "saved" };
const prior = { id: "old", text: "회의는 오후에" };

function setup(rows: unknown[], memories: unknown[] = [prior]) {
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async (path, init) => {
    if (init?.method === "GET" && path === url + "?summary_id=" + doc.id) return Response.json({ items: rows });
    if (init?.method === "GET" && path === api + "/memories") return Response.json(memories);
    throw new Error("Unexpected request");
  });
  const writes = () => fetch.mock.calls.filter(([, init]) => init?.method === "POST")
    .map(([path, init]) => [path, init?.body && JSON.parse(String(init.body))]);
  const navigate = vi.fn();
  render(<PromotionPanel api={api} doc={doc} onNavigate={navigate} say={vi.fn()} />);
  return { fetch, writes, navigate };
}

afterEach(() => { cleanup(); vi.restoreAllMocks(); });
const click = (text: string) => fireEvent.click(screen.getByText(text));

describe("owner memory promotions", () => {
  it("saves a draft with an eligible predecessor without confirming it or writing directly to memories", async () => {
    const { fetch, writes } = setup([], [prior, { id: "replaced", text: "이전", superseded_by_id: "old" },
      { id: "later", text: "예정", valid_from: "2999-01-01T00:00:00Z" }]);
    await waitFor(() => expect((screen.getByText("후보 작성") as HTMLButtonElement).disabled).toBe(false));
    expect(fetch).toHaveBeenCalledTimes(1);
    click("후보 작성");
    await screen.findByText("회의는 오후에 · old");
    expect(screen.getAllByRole("option")).toHaveLength(2);
    const text = screen.getByLabelText("후보 내용") as HTMLTextAreaElement;
    expect(text.value).toBe(doc.body);
    fireEvent.change(text, { target: { value: "  회의는 오전에  " } });
    fireEvent.change(screen.getByLabelText("확신도 (0~1)"), { target: { value: "0.9" } });
    fireEvent.change(screen.getByLabelText("대체할 메모리"), { target: { value: "old" } });
    expect(writes()).toEqual([]);
    fetch.mockResolvedValueOnce(Response.json(pending));
    click("후보 등록");
    await screen.findByText("확인 대기");
    expect(writes()).toEqual([[url, { text: pending.text, summary_id: doc.id, supersedes_id: "old", confidence: 0.9 }]]);
    expect(screen.queryByText("승격 확인")).toBeNull();
  });

  it("preserves source links, requires review, ignores a double click, and offers a reversible confirmation", async () => {
    const { fetch, writes, navigate } = setup([pending]);
    await screen.findByText("대체 대상 · 회의는 오후에 · old");
    expect(screen.getByText("확신도 0.9")).toBeTruthy();
    click("출처 " + pending.source);
    click("원문 d2");
    expect(navigate).toHaveBeenCalledWith("/?wiki=d2");
    click("승격 검토");
    click("취소");
    click("승격 검토");
    expect(writes()).toEqual([]);
    let finish!: (response: Response) => void;
    fetch.mockImplementationOnce(() => new Promise<Response>((resolve) => { finish = resolve; }));
    click("승격 확인");
    click("승격 확인");
    expect(writes()).toEqual([[url + "/c1/confirm", { confirmed: true }]]);
    await act(async () => { finish(Response.json(confirmed)); });
    expect(screen.getByText("승격 완료")).toBeTruthy();
    expect(screen.getByText("직접 확인함")).toBeTruthy();
    click("승격 되돌리기");
    expect(writes()).toHaveLength(1);
    fetch.mockResolvedValueOnce(Response.json({ ...confirmed, status: "reverted", user_confirmed: false }));
    click("되돌리기 확인");
    await screen.findByText("되돌림");
    expect(writes()[1]).toEqual([url + "/c1/undo", undefined]);
    expect(screen.queryByText("승격 검토")).toBeNull();
    expect(screen.queryByText("직접 확인함")).toBeNull();
  });

  it("blocks a stale replacement but allows an explicit rejection without a memory write", async () => {
    const { fetch, writes } = setup([pending], [{ ...prior, superseded_by_id: "another" }]);
    await screen.findByText("선택한 메모리를 대체할 수 없습니다.");
    expect((screen.getByText("승격 검토") as HTMLButtonElement).disabled).toBe(true);
    click("거부");
    expect(writes()).toEqual([]);
    fetch.mockResolvedValueOnce(Response.json({ ...pending, status: "rejected" }));
    click("거부 확인");
    await screen.findByText("거부됨");
    expect(writes()).toEqual([[url + "/c1/reject", undefined]]);
    expect(screen.queryByText("거부")).toBeNull();
  });

  it("reports a broken archive without claiming that the candidate was confirmed", async () => {
    const { fetch, writes } = setup([{ ...pending, supersedes_id: null }]);
    await screen.findByText("확인 대기");
    click("승격 검토");
    fetch.mockResolvedValueOnce(Response.json({ detail: "Archive integrity check failed" }, { status: 409 }));
    click("승격 확인");
    expect((await screen.findByRole("alert")).textContent).toContain("무결성");
    expect(screen.getByText("확인 대기")).toBeTruthy();
    expect(writes()).toHaveLength(1);
  });

  it("preserves the confirmed state on a blocked undo and reloads without repeating the decision", async () => {
    const { fetch, writes } = setup([confirmed]);
    await screen.findByText("대체 대상 · 회의는 오후에 · old");
    click("승격 되돌리기");
    fetch.mockResolvedValueOnce(Response.json({}, { status: 409 }));
    click("되돌리기 확인");
    expect((await screen.findByRole("alert")).textContent).toContain("후속 메모리");
    expect(screen.getByText("승격 완료")).toBeTruthy();
    click("목록 새로고침");
    await screen.findByText("승격 완료");
    expect(writes()).toEqual([[url + "/c1/undo", undefined]]);
  });
});
