import { chromium, type FullConfig } from "@playwright/test";

// Vite serves modules on demand, so the first page load compiles the whole app graph.
// Without a warm-up, the first wave of specs (one per worker: access-section,
// accounts-page, approval-card, artifacts …) paid that compile inside its own 30s test
// budget and timed out on `page.goto` whenever the machine was busy — while every later
// spec loaded in under a second. Playwright starts `webServer` before global setup, so
// load the app once here, before any test runs. Requests to the sidecar fail here (no
// fixtures yet); only the module graph matters.
export default async function globalSetup(config: FullConfig): Promise<void> {
  const baseURL = config.projects.find((p) => p.use?.baseURL)?.use?.baseURL;
  if (!baseURL) return;
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    await page.goto(baseURL, { waitUntil: "load", timeout: 180_000 });
  } finally {
    await browser.close();
  }
}
