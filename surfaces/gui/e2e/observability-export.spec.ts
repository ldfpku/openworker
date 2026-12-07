// Observability phase 3: Settings > Recording and export. The backend is mocked at the network
// layer, as in every spec here: off by default with a plain statement of what sending does, a
// destination saved with keys that come back masked, and the read-only page under a policy.
import { expect } from "@playwright/test";
import { test } from "./fixtures";

const json = (body: unknown, status = 200) => ({ status, contentType: "application/json", body: JSON.stringify(body) });
const base = {
  record: true,
  retention_days: 30,
  destination: { kind: "off" },
  include: { messages: false, tool_io: false, context: false, names: false },
  secrets: {},
  managed: null,
  notice: null,
};
const off = { state: "off", last_sent_at: null, sent: 0, sent_today: 0, failed: 0, dropped: 0, last_error: "" };

async function openPage(page: any) {
  await page.goto("/");
  await page.getByTestId("account-row").click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Recording and export", exact: true }).click();
}

test("Recording and export: off by default, says plainly what sending does, keys come back masked", async ({ page }) => {
  let snapshot: any = { ...base };
  const puts: any[] = [];
  await page.route(/\/v1\/observability\/settings$/, async (route) => {
    if (route.request().method() === "PUT") {
      const patch = route.request().postDataJSON();
      puts.push(patch);
      snapshot = { ...snapshot, ...patch, secrets: { public_key: "pk-lf-••••••••3a91", secret_key: "sk-lf-••••••••" } };
      return route.fulfill(json({ ok: true, ...snapshot }));
    }
    return route.fulfill(json(snapshot));
  });
  await page.route(/\/v1\/observability\/status/, (route) => route.fulfill(json(off)));
  await openPage(page);
  await expect(page.getByTestId("obs-section")).toBeVisible();
  await expect(page.getByTestId("obs-warning")).toContainText("Sending is off by default");
  await expect(page.getByTestId("obs-warning")).toContainText("conversation content");
  await expect(page.getByTestId("obs-dest-off")).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByTestId("obs-status-pill")).toHaveText("Off");

  await page.getByTestId("obs-dest-langfuse").click();
  const card = page.getByTestId("obs-langfuse");
  await card.getByLabel("Langfuse address").fill("https://langfuse.acme.internal");
  await card.getByLabel("Public key").fill("pk-lf-1234567890ab3a91");
  await card.getByLabel("Secret key").fill("sk-lf-very-secret");
  await card.getByLabel("Secret key").blur();
  await expect.poll(() => puts.length).toBeGreaterThan(0);
  expect(puts[puts.length - 1].destination).toEqual({ kind: "langfuse", host: "https://langfuse.acme.internal" });
  // the key fields empty again and the page never shows the secret
  await expect(card.getByLabel("Secret key")).toHaveValue("");
  await expect(card.getByLabel("Public key")).toHaveAttribute("placeholder", "pk-lf-••••••••3a91");
  await expect(page.locator("body")).not.toContainText("sk-lf-very-secret");
});

test("Recording and export: a policy makes the page read-only", async ({ page }) => {
  await page.route(/\/v1\/observability\/settings$/, (route) =>
    route.fulfill(json({
      ...base,
      destination: { kind: "langfuse", host: "https://langfuse.acme.internal" },
      include: { messages: true, tool_io: false, context: false, names: false },
      managed: { by: "Acme Corp", name: "Security team default", at: "2026-10-12" },
    })));
  await page.route(/\/v1\/observability\/status/, (route) => route.fulfill(json({ ...off, state: "managed" })));
  await openPage(page);
  await expect(page.getByTestId("obs-managed")).toContainText("Managed by Acme Corp");
  await expect(page.getByTestId("obs-managed-callout")).toContainText("Langfuse");
  await expect(page.getByTestId("obs-dest-langfuse")).toHaveCount(0);
  for (const sw of await page.getByRole("switch").all()) await expect(sw).toBeDisabled();
});
