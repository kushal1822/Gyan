import type { EchoMode } from "./protocol";

// A getter, because merely reading window.sessionStorage throws when the browser blocks storage.
type StoreGetter<T> = () => T | null;
type ReadableStore = Pick<Storage, "getItem">;
type WritableStore = Pick<Storage, "setItem">;

const key = (sessionId: string) => `gyan.echo.${sessionId}`;
const micKey = (sessionId: string) => `gyan.mic.${sessionId}`;

/** Echo mode chosen at the mic check for this session, if this tab remembers one. */
export function loadEchoMode(
  getStore: StoreGetter<ReadableStore>,
  sessionId: string
): EchoMode | null {
  try {
    const value = getStore()?.getItem(key(sessionId));
    return value === "headset" || value === "speakers" ? value : null;
  } catch {
    return null;
  }
}

/** Remember the chosen echo mode so a reload mid-interview resumes in the same mode. */
export function saveEchoMode(
  getStore: StoreGetter<WritableStore>,
  sessionId: string,
  mode: EchoMode
): void {
  try {
    getStore()?.setItem(key(sessionId), mode);
  } catch {
    // Storage blocked (private mode, quota): the mode just won't survive a reload.
  }
}

/** Microphone deviceId chosen at the mic check for this session, if this tab remembers one. */
export function loadMicDeviceId(
  getStore: StoreGetter<ReadableStore>,
  sessionId: string
): string | null {
  try {
    const value = getStore()?.getItem(micKey(sessionId))?.trim();
    return value ? value : null;
  } catch {
    return null;
  }
}

/** Remember the chosen microphone deviceId for this tab; blank clears back to default. */
export function saveMicDeviceId(
  getStore: StoreGetter<WritableStore>,
  sessionId: string,
  deviceId: string | null | undefined
): void {
  try {
    const trimmed = deviceId?.trim() ?? "";
    getStore()?.setItem(micKey(sessionId), trimmed);
  } catch {
    // Storage blocked (private mode, quota): falls back to browser default on reload.
  }
}
