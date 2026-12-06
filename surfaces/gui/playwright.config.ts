import { defineConfig, devices } from "@playwright/test";

// E2E harness for the GUI. Tests are hermetic: every /v1 request and the event WebSocket are mocked
// at the network layer (see e2e/fixtures.ts), so they run without the Python backend and never
// mutate real state — safe for CI and for asserting regressions in the interaction flows.
const PORT = 5199;

export default defineConfig({
  testDir: "./e2e",
  // Compile the app once before the first spec (see e2e/global-setup.ts).
  globalSetup: "./e2e/global-setup.ts",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? "line" : [["list"]],
  use: {
    baseURL: `http://localhost:${PORT}`,
    trace: "on-first-retry",
  },
  // Two engines because we ship two: WebView2 (Chromium) on Windows, WKWebView (WebKit) on
  // macOS. `npm run e2e` runs chromium only, so a machine without the WebKit build keeps
  // working; `npm run e2e:webkit` (CI: the macOS lane) runs the same specs in WebKit. It
  // exists because of 2026-10-13: a confirm button that disarmed on blur could not be
  // clicked on a Mac — WebKit drops focus on mousedown over a <button> — and every check
  // we had ran in Chromium or jsdom, where it worked.
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"] } },
    { name: "webkit", use: { ...devices["Desktop Safari"] } },
  ],
  webServer: {
    // Dev server on a dedicated port so it never collides with a running `npm run dev` (5173).
    command: `npm run dev -- --port ${PORT} --strictPort`,
    url: `http://localhost:${PORT}`,
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
  },
});
