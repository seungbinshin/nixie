const PREFIX = "nixie.notify.";
const TTL = 5 * 60 * 1000;
const pageClaims = new Set<string>();
let nextSweep = 0;

function active(key: string, now: number): boolean {
  const expires = Number(localStorage.getItem(key)?.split(":")[0]);
  return expires > now && expires <= now + TTL;
}

async function claim(id: string, locked: boolean): Promise<boolean> {
  if (pageClaims.has(id)) return false;
  const key = PREFIX + id;
  const now = Date.now();
  try {
    // Reclaim expired keys even if those notices never arrive again.
    if (now >= nextSweep) {
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const k = localStorage.key(i);
        if (k?.startsWith(PREFIX) && !active(k, now)) localStorage.removeItem(k);
      }
      nextSweep = now + TTL;
    }
    if (active(key, now)) return false;
    const value = `${now + TTL}:${Math.random()}`;
    localStorage.setItem(key, value);
    // Without Web Locks, give competing writers a turn and check which claim survived.
    if (!locked) await new Promise((resolve) => setTimeout(resolve, 0));
    const saved = localStorage.getItem(key);
    if (saved !== null) return saved === value;
  } catch {
    // Storage may be disabled, or readable but full.
  }
  // Also handle a storage implementation that silently discards writes.
  if (pageClaims.has(id)) return false;
  pageClaims.add(id);
  return true;
}

export async function claimDesktopNotice(id: string): Promise<boolean> {
  // Serialize the check, write and cleanup across tabs. Do not hold the lock during display.
  try {
    if (navigator.locks) return await navigator.locks.request(PREFIX, () => claim(id, true));
  } catch {
    // Some contexts allow storage but block Web Locks.
  }
  return claim(id, false);
}
