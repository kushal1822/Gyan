"use client";

/**
 * Single integration seam between UI screens and the voice/preflight engine.
 *
 * When web-audio publishes `@/lib/interview/useInterview`, swap the re-export
 * below from `./useInterviewMock` to `@/lib/interview/useInterview` (keeping
 * mock routing for `mock-*` session IDs used by Playwright UI specs).
 */
import type { UseInterviewOptions, UseInterviewResult } from "@/lib/protocol";
import {
  listMics as realListMics,
  runEchoTest as realRunEchoTest,
  useMicLevel as realUseMicLevel,
  type EchoTestOptions,
  type EchoTestResult,
  type MicDevice,
  type UseMicLevelResult,
} from "@/lib/preflight";
import { useInterview as realUseInterview } from "@/lib/interview/useInterview";
import { useInterviewMock, type MockInterviewSeed } from "./useInterviewMock";

export type {
  EchoTestOptions,
  EchoTestResult,
  MicDevice,
  MockInterviewSeed,
  UseMicLevelResult,
};

export function isMockSessionId(sessionId: string): boolean {
  return sessionId.startsWith("mock-");
}

export { realUseInterview, useInterviewMock };

export function useInterview(
  options: UseInterviewOptions,
  mockSeed?: MockInterviewSeed
): UseInterviewResult {
  return useInterviewMock(options, mockSeed);
}

export async function listMics(mockMode = false): Promise<MicDevice[]> {
  if (mockMode) {
    return [
      {
        deviceId: "mock-mic-1",
        label: "USB-C Headset Microphone (Built-in)",
        groupId: "g1",
      },
      {
        deviceId: "mock-mic-2",
        label: "Laptop Internal Array Microphone",
        groupId: "g2",
      },
    ];
  }
  return realListMics();
}

export function useMicLevel(
  deviceId?: string | null,
  enabled = true,
  mockMode = false
): UseMicLevelResult {
  const real = realUseMicLevel(mockMode ? null : deviceId, !mockMode && enabled);

  if (mockMode) {
    return {
      level: enabled ? 0.42 : 0,
      active: enabled,
      error: null,
      start: async () => {},
      stop: () => {},
    };
  }

  return real;
}

export async function runEchoTest(
  options: EchoTestOptions = {},
  mockMode = false
): Promise<EchoTestResult> {
  if (mockMode) {
    await new Promise((r) => setTimeout(r, 350));
    const isLaptop = options.deviceId === "mock-mic-2";
    return {
      mode: isLaptop ? "speakers" : "headset",
      echoDb: isLaptop ? 9.4 : 1.8,
      ecSetting: "all",
      ambientRms: 0.008,
      playbackRms: isLaptop ? 0.024 : 0.01,
    };
  }
  return realRunEchoTest(options);
}
