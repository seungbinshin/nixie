import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import * as stream from "../stream";
import { DEFAULT_THEME } from "../theme";

const scroll = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollIntoView");
const owner = {
  user: "demo", api: "/u/demo/owner", name: "데모", stream: "/u/demo/owner/stream",
  profile: { agent_name: "하댕이", character: "hadaeng", theme: DEFAULT_THEME, chosen: true },
};
const chat = (text: string) => Response.json({ messages: [
  { id: 1, role: "agent", ts: "2026-05-01T09:00:00Z", text, data: { archive_ids: ["doc"] } },
] });

let handlers: stream.StreamHandlers;
let revision: number;
const read = vi.fn<() => Promise<Response>>();

beforeEach(() => {
  revision = 0;
  read.mockReset();
  vi.stubGlobal("matchMedia", () => ({ matches: false }));
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
  vi.spyOn(stream, "openStream").mockImplementation((_url, h) => { handlers = h; return () => {}; });
  vi.spyOn(globalThis, "fetch").mockImplementation(async (url) => {
    const path = String(url).replace(owner.api, "");
    if (path === "/auth/me") return Response.json(owner);
    if (path.startsWith("/deletions?")) return Response.json({ revision, items: [], has_more: false });
    if (path === "/chat") return read();
    if (path === "/notifications") return Response.json({ items: [], unread: 0 });
    return Response.json([]);
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
  if (scroll) Object.defineProperty(HTMLElement.prototype, "scrollIntoView", scroll);
  else Reflect.deleteProperty(HTMLElement.prototype, "scrollIntoView");
});

describe("owner deletion events", () => {
  it("never restores a stale chat response that arrives after deletion or replays a duplicate change", async () => {
    let finish!: (r: Response) => void;
    read.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce(chat("새 답변"));
    await act(async () => { render(<App />); });
    const change = { topic: "deletion", ref: "1", seq: 9, ts: "" } as const;
    await act(async () => { handlers.onChange(change); });
    expect(screen.getByText("새 답변")).toBeTruthy();
    await act(async () => { finish(chat("이전 검색 결과")); handlers.onChange(change); });
    expect(screen.queryByText("이전 검색 결과")).toBeNull();
    expect(screen.getByText("새 답변")).toBeTruthy();
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("checks for missed withdrawals on first connection and when restored from the back-forward cache", async () => {
    read.mockResolvedValueOnce(chat("최초 연결 전"))
      .mockResolvedValueOnce(chat("연결 이후"))
      .mockResolvedValueOnce(chat("복원 이후"));
    await act(async () => { render(<App />); });
    expect(screen.getByText("최초 연결 전")).toBeTruthy();
    revision = 4;
    await act(async () => { handlers.onState("live"); });
    expect(screen.queryByText("최초 연결 전")).toBeNull();
    expect(screen.getByText("연결 이후")).toBeTruthy();
    revision = 7;
    await act(async () => { window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true })); });
    expect(screen.queryByText("연결 이후")).toBeNull();
    expect(screen.getByText("복원 이후")).toBeTruthy();
  });
});
