import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { registerTsHook } from "./audio-ts-loader.mjs";

registerTsHook();

const store = await import("../../src/lib/echo-mode-store");

function memoryStorage(): Pick<Storage, "getItem" | "setItem"> {
  const data = new Map<string, string>();
  return {
    getItem: (key) => data.get(key) ?? null,
    setItem: (key, value) => {
      data.set(key, String(value));
    },
  };
}

describe("echo mode store", () => {
  it("remembers the chosen mode per session across a reload", () => {
    const storage = memoryStorage();
    store.saveEchoMode(() => storage, "s1", "speakers");
    assert.equal(store.loadEchoMode(() => storage, "s1"), "speakers");
    assert.equal(store.loadEchoMode(() => storage, "s2"), null);
  });

  it("ignores unknown values and storage that throws or is missing", () => {
    const storage = memoryStorage();
    storage.setItem("gyan.echo.s1", "loudspeaker");
    assert.equal(store.loadEchoMode(() => storage, "s1"), null);

    const blocked = {
      getItem: () => {
        throw new Error("blocked");
      },
      setItem: () => {
        throw new Error("blocked");
      },
    };
    assert.equal(store.loadEchoMode(() => blocked, "s1"), null);
    assert.doesNotThrow(() => store.saveEchoMode(() => blocked, "s1", "headset"));
    assert.equal(store.loadEchoMode(() => null, "s1"), null);
  });

  it("survives a browser that throws on merely reading window.sessionStorage", () => {
    const denied = () => {
      throw new DOMException("The operation is insecure.", "SecurityError");
    };
    assert.equal(store.loadEchoMode(denied, "s1"), null);
    assert.doesNotThrow(() => store.saveEchoMode(denied, "s1", "headset"));
  });
});

describe("mic device store", () => {
  it("remembers a chosen microphone deviceId per session and clears blank values", () => {
    const storage = memoryStorage();
    store.saveMicDeviceId(() => storage, "s1", "  usb-mic-7  ");
    assert.equal(store.loadMicDeviceId(() => storage, "s1"), "usb-mic-7");
    assert.equal(store.loadMicDeviceId(() => storage, "s2"), null);

    store.saveMicDeviceId(() => storage, "s1", "   ");
    assert.equal(store.loadMicDeviceId(() => storage, "s1"), null);
  });

  it("survives blocked or missing sessionStorage without throwing", () => {
    const denied = () => {
      throw new DOMException("The operation is insecure.", "SecurityError");
    };
    assert.equal(store.loadMicDeviceId(denied, "s1"), null);
    assert.doesNotThrow(() => store.saveMicDeviceId(denied, "s1", "usb-mic-7"));
    assert.equal(store.loadMicDeviceId(() => null, "s1"), null);
  });
});
