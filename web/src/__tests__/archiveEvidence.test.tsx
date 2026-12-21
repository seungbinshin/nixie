import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AgentChat } from "../components/AgentChat";
import { DEFAULT_THEME } from "../theme";
import type { ChatMessage } from "../types";

const scroll = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollIntoView");
afterEach(() => {
  cleanup();
  if (scroll) Object.defineProperty(HTMLElement.prototype, "scrollIntoView", scroll);
  else Reflect.deleteProperty(HTMLElement.prototype, "scrollIntoView");
});

function chat(messages: ChatMessage[]) {
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
  const onNavigate = vi.fn();
  render(<AgentChat owner="민수" profile={{ agent_name: "하댕이", character: "hadaeng", theme: DEFAULT_THEME, chosen: true }}
    messages={messages} inflight={[]} onSend={vi.fn()} onCustomize={vi.fn()} onChoose={vi.fn()}
    onNavigate={onNavigate} menuExpanded={false} onMenu={vi.fn()} />);
  return onNavigate;
}

const reply: ChatMessage = { id: 1, role: "agent", ts: "2026-05-01T09:00:00Z", text: "회의 결과입니다." };

describe("archive evidence in owner chat", () => {
  it("keeps the answer separate and expands unique document links in reference order", () => {
    const onNavigate = chat([{ ...reply, data: { archive_ids: [" b ", "", "a&v=1", "b", "  "] } }]);
    expect(screen.getByText(reply.text).textContent).toBe(reply.text);
    const summary = screen.getByText("참고 문서 2건");
    expect(summary.closest("details")?.open).toBe(false);
    fireEvent.click(summary);
    expect(summary.closest("details")?.open).toBe(true);
    const links = screen.getAllByRole("link");
    expect(links.map((link) => link.textContent)).toEqual(["b", "a&v=1"]);
    expect(links[1].getAttribute("href")).toBe("/?wiki=a%26v%3D1");
    fireEvent.click(links[1]);
    expect(onNavigate).toHaveBeenCalledWith("/?wiki=a%26v%3D1");

    // Stop jsdom before it tries to follow the browser's default new-tab action.
    document.addEventListener("click", (e) => {
      expect(e.defaultPrevented).toBe(false);
      e.preventDefault();
    }, { once: true });
    fireEvent.click(links[0], { ctrlKey: true });
    expect(onNavigate).toHaveBeenCalledTimes(1);
  });

  it("omits the disclosure for old replies, blank references and owner messages", () => {
    chat([reply, { ...reply, id: 2, data: { archive_ids: ["  "] } },
      { ...reply, id: 3, role: "owner", data: { archive_ids: ["doc"] } }]);
    expect(screen.queryByText(/참고 문서/)).toBeNull();
  });
});
