import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Wiki } from "../components/Wiki";

vi.mock("../components/PromotionPanel", () => ({ PromotionPanel: () => <div>승격 관리</div> }));

const props = { api: "/u/demo/owner", docId: null, version: 0, onNavigate: vi.fn(), say: vi.fn() };
const original = {
  id: "d1", title: "배포 결정", topic: "운영", tags: ["배포"], kind: "episode", episode_type: "decision",
  source: "회의록", ts: "2026-01-05T00:00:00Z", snippet: "금요일", follows: null,
};
const second = { ...original, id: "d2", title: "배포 결과" };
const summary = { ...original, id: "s1", title: "주간 회고", kind: "summary", episode_type: "summary" };
const page = (items: typeof original[], has_more = false) => Response.json({ items, topics: [], integrity_ok: true, has_more });
const search = () => act(async () => { await vi.advanceTimersByTimeAsync(250); });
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
  vi.clearAllMocks();
  if (nativeModal) Object.defineProperty(HTMLDialogElement.prototype, "showModal", nativeModal);
  else Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
});

describe("wiki summaries", () => {
  it("keeps selected originals across pages, excludes summaries and posts once after explicit review", async () => {
    let finish!: (response: Response) => void;
    const fetch = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(page([summary, original], true))
      .mockResolvedValueOnce(page([second]))
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { finish = resolve; }));
    render(<Wiki {...props} />);
    await search();
    fireEvent.click(screen.getByText("요약할 문서 선택"));
    expect(screen.queryByLabelText("주간 회고 요약 대상으로 선택")).toBeNull();
    expect((screen.getByText("선택 문서 요약 (0건)") as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByLabelText("배포 결정 요약 대상으로 선택"));
    fireEvent.click(screen.getByText("다음 페이지"));
    await search();
    fireEvent.click(screen.getByLabelText("배포 결과 요약 대상으로 선택"));
    fireEvent.click(screen.getByText("선택 문서 요약 (2건)"));
    const dialog = within(screen.getByRole("dialog", { name: "요약 문서 만들기" }));
    expect(dialog.getByText("d1")).toBeTruthy();
    expect(dialog.getByText("d2")).toBeTruthy();
    fireEvent.change(dialog.getByLabelText("요약 제목 (선택)"), { target: { value: " 주간 회고 " } });
    fireEvent.change(dialog.getByLabelText("주제 (선택)"), { target: { value: " 운영 " } });
    expect(fetch).toHaveBeenCalledTimes(2);
    const save = dialog.getByText("요약 생성 및 보관");
    fireEvent.click(save);
    fireEvent.click(save);
    expect(fetch).toHaveBeenCalledTimes(3);
    const [url, init] = fetch.mock.calls[2];
    expect([url, init?.method]).toEqual([props.api + "/archive/summaries", "POST"]);
    expect(JSON.parse(String(init?.body))).toEqual({ source_ids: ["d1", "d2"], title: "주간 회고", topic: "운영" });
    await act(async () => { finish(Response.json({ id: "s1" })); });
    expect(props.onNavigate).toHaveBeenCalledWith("/?wiki=s1");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("caps selection at ten and releases the limit on deselection", async () => {
    const docs = Array.from({ length: 11 }, (_, i) => ({ ...original, id: String(i), title: "기록 " + i }));
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(page(docs));
    render(<Wiki {...props} />);
    await search();
    fireEvent.click(screen.getByText("요약할 문서 선택"));
    const boxes = screen.getAllByLabelText(/요약 대상으로 선택/) as HTMLInputElement[];
    boxes.slice(0, 10).forEach((box) => fireEvent.click(box));
    expect(boxes[10].disabled).toBe(true);
    fireEvent.click(boxes[1]);
    expect(boxes[10].disabled).toBe(false);
    fireEvent.click(screen.getByText("선택 취소"));
    expect(screen.queryByLabelText(/요약 대상으로 선택/)).toBeNull();
  });

  it("summarizes one open original with server defaults and keeps the form after an error", async () => {
    const fetch = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(Response.json({ ...original, body: "원본", refs: [], backlinks: [] }))
      .mockResolvedValueOnce(Response.json({}, { status: 422 }));
    await act(async () => { render(<Wiki {...props} docId="d1" />); });
    fireEvent.click(screen.getByText("이 문서 요약"));
    await act(async () => { fireEvent.click(screen.getByText("요약 생성 및 보관")); });
    expect(JSON.parse(String(fetch.mock.calls[1][1]?.body))).toEqual({ source_ids: ["d1"] });
    expect(screen.getByRole("alert").textContent).toContain("원문 선택");
    expect((screen.getByText("요약 생성 및 보관") as HTMLButtonElement).disabled).toBe(false);
    expect(props.onNavigate).not.toHaveBeenCalled();
  });

  it("separates ordered source IDs and generator information from related documents and notes", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({
      ...summary, body: "요약 본문", model: "nixie-extractive", model_version: "1.0",
      source_ids: ["d2", "d1"], sources: [original, second], refs: [{ id: "d3", title: "다른 기록" }],
      backlinks: [{ id: "d4", title: "이어지는 메모", kind: "note" }],
    }));
    await act(async () => { render(<Wiki {...props} docId="s1" />); });
    const sources = within(screen.getByRole("region", { name: "요약 근거" }));
    expect(sources.getByText(/nixie-extractive.*버전 1.0/)).toBeTruthy();
    expect(sources.getByText("d2")).toBeTruthy();
    const links = sources.getAllByRole("link");
    expect(links.map((a) => a.getAttribute("href"))).toEqual(["/?wiki=d2", "/?wiki=d1"]);
    fireEvent.click(links[1]);
    expect(props.onNavigate).toHaveBeenCalledWith("/?wiki=d1");
    expect(screen.getByText("다른 기록")).toBeTruthy();
    expect(screen.getByText("이어지는 메모")).toBeTruthy();
    expect(screen.getByText("승격 관리")).toBeTruthy();
    expect(screen.queryByText("이 문서 요약")).toBeNull();
  });
});
