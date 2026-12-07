import { chromium, firefox, webkit, type BrowserType, type FullConfig } from "@playwright/test";

// Vite serves modules on demand, so the first page load compiles the whole app graph.
// Without a warm-up, the first wave of specs (one per worker: access-section,
// accounts-page, approval-card, artifacts …) paid that compile inside its own 30s test
// budget and timed out on `page.goto` whenever the machine was busy — while every later
// spec loaded in under a second. Playwright starts `webServer` before global setup, so
// load the app once here, before any test runs. Requests to the sidecar fail here (no
// fixtures yet); only the module graph matters.
//
// Any installed engine will do — the compile happens in Vite, not in the browser. A lane
// installs only its own engine (CI's macOS lane: `playwright install webkit`, no
// Chromium), so try the configured projects' engines in turn and use the first that
// launches. The warm-up only saves time: if none launches, skip it and let the specs run.
const ENGINES: Record<string, BrowserType> = { chromium, webkit, firefox };

export function warmUpEngines(config: FullConfig): BrowserType[] {
  const names = config.projects
    .map((p) => p.use?.browserName ?? "chromium")
    .filter((n, i, all) => all.indexOf(n) === i);
  return names.map((n) => ENGINES[n]).filter((e): e is BrowserType => !!e);
}

export default async function globalSetup(config: FullConfig): Promise<void> {
  const baseURL = config.projects.find((p) => p.use?.baseURL)?.use?.baseURL;
  if (!baseURL) return;
  for (const engine of warmUpEngines(config)) {
    let browser;
    try {
      browser = await engine.launch();
    } catch {
      continue; // this engine is not installed on this machine — try the next one
    }
    try {
      const page = await browser.newPage();
      await page.goto(baseURL, { waitUntil: "load", timeout: 180_000 });
    } finally {
      await browser.close();
    }
    return;
  }
}
