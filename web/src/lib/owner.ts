import { OWNER_KEY_STORAGE } from "./protocol";

function bytesToBase64Url(bytes: Uint8Array): string {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

function generateOwnerKey(): string {
  const bytes = new Uint8Array(16); // 128-bit random key
  crypto.getRandomValues(bytes);
  return bytesToBase64Url(bytes);
}

let memoryFallbackKey: string | null = null;

/**
 * Returns this browser's persistent 128-bit base64url owner key, creating it once.
 * Never throws in SSR or private-browsing storage-restricted contexts.
 */
export function getOrCreateOwnerKey(): string {
  if (typeof window === "undefined") {
    return "";
  }
  try {
    const existing = window.localStorage.getItem(OWNER_KEY_STORAGE);
    if (existing && existing.length >= 16) {
      return existing;
    }
    const created = generateOwnerKey();
    window.localStorage.setItem(OWNER_KEY_STORAGE, created);
    return created;
  } catch {
    if (!memoryFallbackKey) {
      memoryFallbackKey = generateOwnerKey();
    }
    return memoryFallbackKey;
  }
}

export function peekOwnerKey(): string | null {
  if (typeof window === "undefined") return null;
  try {
    return window.localStorage.getItem(OWNER_KEY_STORAGE);
  } catch {
    return memoryFallbackKey;
  }
}
