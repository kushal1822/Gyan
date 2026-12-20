import path from "node:path";
import { defineConfig } from "@playwright/test";

const FAKE_AUDIO_WAV = path.resolve(__dirname, "tests", "fixtures", "long_answer.wav");
const BASE_URL = process.env.E2E_BASE_URL || "http://127.0.0.1:3000";

export default defineConfig({
  testDir: "./tests/e2e",
  timeout: 60_000,
  expect: {
    timeout: 25_000,
  },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: "list",
  use: {
    baseURL: BASE_URL,
    channel: "msedge",
    headless: true,
    permissions: ["microphone"],
    launchOptions: {
      args: [
        "--no-proxy-server",
        "--use-fake-ui-for-media-stream",
        "--use-fake-device-for-media-stream",
        `--use-file-for-fake-audio-capture=${FAKE_AUDIO_WAV}`,
        "--autoplay-policy=no-user-gesture-required",
      ],
    },
  },
});
