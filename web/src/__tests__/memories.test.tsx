import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Memories } from "../components/Memories";

const url = "/u/demo/owner/memories";
const item = {
  id: "abc", text: "회의는 오전에", visibility: "trusted", source: "calendar", confidence: 0.87,
  valid_from: "2030-05-10T01:15:23.456789Z", valid_to: "2030-07-10T03:00:00Z",
  pinned: false, user_confirmed: false, supersedes_id: null, superseded_by_id: null,
};

const nativeModal = Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, "showModal");

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  if (nativeModal) Object.defineProperty(HTMLDialogElement.prototype, "showModal", nativeModal);
  else Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
});

async function open() {
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async () => Response.json([item]));
  render(<Memories api="/u/demo/owner" />);
  expect(fetch).not.toHaveBeenCalled();
  // jsdom has dialog elements but no showModal implementation.
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true, value(this: HTMLDialogElement) { this.open = true; },
  });
  fireEvent.click(screen.getByText("메모리"));
  await screen.findByText(item.text);
  expect(fetch.mock.calls[0][0]).toBe(url);
  return fetch;
}

describe("owner memories", () => {
  it("searches locally and patches only edited fields without losing timestamp precision", async () => {
    const fetch = await open();
    const search = screen.getByRole("searchbox");
    fireEvent.change(search, { target: { value: "출장" } });
    expect(screen.queryByText(item.text)).toBeNull();
    fireEvent.change(search, { target: { value: "calendar" } });
    fireEvent.click(screen.getByText(item.text));
    expect((screen.getByLabelText("유효 시작 (KST)") as HTMLInputElement).value).toBe("2030-05-10T10:15");
    fireEvent.click(screen.getByLabelText("고정"));
    fireEvent.click(screen.getByLabelText("직접 확인함"));
    fireEvent.change(screen.getByLabelText("유효 종료 (KST)"), { target: { value: "" } });
    expect(fetch).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByText("저장"));
    await screen.findByText("내 메모리");
    const [path, init] = fetch.mock.calls[1];
    expect([path, init?.method]).toEqual([url + "/abc", "PATCH"]);
    expect(JSON.parse(String(init?.body))).toEqual({ pinned: true, user_confirmed: true, valid_to: null });
  });

  it("creates private memories with an explicit KST offset", async () => {
    const fetch = await open();
    fireEvent.click(screen.getByText("새 메모리"));
    fireEvent.change(screen.getByRole("textbox", { name: /내용/ }), { target: { value: "정기 보고" } });
    fireEvent.change(screen.getByLabelText("유효 시작 (KST)"), { target: { value: "2030-01-03T09:15" } });
    fireEvent.click(screen.getByText("저장"));
    await screen.findByText("내 메모리");
    const [path, init] = fetch.mock.calls[1];
    expect([path, init?.method]).toEqual([url, "POST"]);
    expect(JSON.parse(String(init?.body))).toMatchObject({
      text: "정기 보고", visibility: "private", valid_from: "2030-01-03T09:15:00+09:00",
    });
  });

  it("replaces by id without inheriting sharing or silently retrying a failed save", async () => {
    const fetch = await open();
    fireEvent.click(screen.getByText(item.text));
    fireEvent.click(screen.getByText("새 내용으로 대체"));
    const text = screen.getByRole("textbox", { name: /내용/ }) as HTMLTextAreaElement;
    fireEvent.change(text, { target: { value: "회의는 오후에" } });
    fetch.mockResolvedValueOnce(Response.json({ detail: "invalid" }, { status: 422 }));
    fireEvent.click(screen.getByText("대체 저장"));
    await screen.findByRole("alert");
    expect(text.value).toBe("회의는 오후에");
    expect(fetch).toHaveBeenCalledTimes(2);
    const [path, init] = fetch.mock.calls[1];
    expect([path, init?.method]).toEqual([url, "POST"]);
    expect(JSON.parse(String(init?.body))).toMatchObject({
      text: "회의는 오후에", supersedes_id: item.id, visibility: "private",
    });
    fireEvent.click(screen.getByText("취소"));
    expect(screen.getByText("메모리 정보")).toBeTruthy();
  });
});
