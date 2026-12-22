import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Notice } from "../types";

const notice: Notice = {
  id: "a1", ts: "", kind: "update", title: "Update", body: "Details", source: "nixie",
  source_url: null, ref_type: "room", ref_id: "a~b", read_at: null,
};

// A fresh module graph for each tab. Only browser storage and the lock manager are shared.
async function openTab() {
  vi.resetModules();
  return (await import("../App")).desktopNotify;
}

const showNotification = vi.fn(async (_title: string, _opts: NotificationOptions) => {});

let tabA: Awaited<ReturnType<typeof openTab>>;
let tabB: typeof tabA;

beforeEach(async () => {
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  vi.stubGlobal("Notification", { permission: "granted" });
  const getRegistration = async () => ({ showNotification });
  vi.stubGlobal("navigator", { userAgent: navigator.userAgent, serviceWorker: { getRegistration } });
  tabA = await openTab();
  tabB = await openTab();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  showNotification.mockClear();
  localStorage.clear();
});

describe("desktopNotify", () => {
  it("shows the same notice once across two concurrent tabs", async () => {
    let queue = Promise.resolve();
    const request = vi.fn((_name: string, run: () => unknown) => {
      const result = queue.then(run);
      queue = result.then(() => {});
      return result;
    });
    Object.assign(navigator, { locks: { request } });
    await Promise.all([tabA([notice]), tabB([notice])]);
    expect(showNotification).toHaveBeenCalledTimes(1);
    expect(showNotification).toHaveBeenCalledWith("Update", expect.objectContaining({
      tag: "nixie-a1", data: { url: "/?room=a~b" },
    }));
    expect(request).toHaveBeenCalledTimes(2);
    expect(request.mock.calls[0][0]).toBe(request.mock.calls[1][0]);
  });

  it("expires each claim after five minutes even without Web Locks", async () => {
    const now = vi.spyOn(Date, "now").mockReturnValue(1000);
    await Promise.all([tabA([notice]), tabB([notice])]);
    now.mockReturnValue(300999);
    await tabB([notice, { ...notice, id: "a2" }]);
    expect(showNotification.mock.calls.map(([, opts]) => opts.tag)).toEqual(["nixie-a1", "nixie-a2"]);
    now.mockReturnValue(301000);
    await tabA([notice]);
    expect(showNotification).toHaveBeenCalledTimes(3);
  });

  it.each(["getItem", "setItem"] as const)("falls back to once per page if %s fails", async (method) => {
    vi.spyOn(Storage.prototype, method).mockImplementation(() => { throw new Error("storage blocked"); });
    await Promise.all([tabA([notice]), tabA([notice])]);
    expect(showNotification).toHaveBeenCalledTimes(1);
    await tabB([notice, notice]);
    expect(showNotification).toHaveBeenCalledTimes(2);
  });

  it("handles silently dropped writes once per page", async () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {});
    await Promise.all([tabA([notice]), tabA([notice])]);
    expect(showNotification).toHaveBeenCalledTimes(1);
  });

  it("does not claim notices in a visible tab or without permission", async () => {
    vi.spyOn(document, "visibilityState", "get").mockReturnValueOnce("visible");
    await tabA([notice]);
    vi.stubGlobal("Notification", { permission: "denied" });
    await tabA([notice]);
    expect(showNotification).not.toHaveBeenCalled();
    vi.stubGlobal("Notification", { permission: "granted" });
    await tabA([notice]);
    expect(showNotification).toHaveBeenCalledTimes(1);
  });
});
