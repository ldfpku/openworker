// The rail's glance layer: the Context section carries its value on the collapsed
// header, a fresh context payload on assistant_message updates it (including the
// compaction stamp), and collapsed headers still answer with a summary value.
import { expect } from "@playwright/test";
import { test } from "./fixtures";

test("context reads from `ready`: percentage on the header, breakdown when expanded", async ({ page }) => {
  await page.goto("/");

  // Collapsed header already carries the value: 68k of a 200k window = 34%.
  await expect(page.getByTestId("ctx-summary")).toContainText("34%");

  // Expanded: the proportional breakdown plus the free remainder.
  await page.getByTestId("rail-toggle-context").click();
  const panel = page.getByTestId("ctx-panel");
  await expect(panel).toContainText("68k of 200k");
  await expect(panel).toContainText("System prompt");
  await expect(panel).toContainText("Tools");
  await expect(panel).toContainText("Conversation");
  await expect(panel).toContainText("Free");
});

test("a turn's context payload updates the meter and surfaces the compaction note", async ({ page }) => {
  await page.goto("/");
  await page.getByPlaceholder(/Ask the coworker/).fill("compact the context");
  await page.getByRole("button", { name: "Send" }).click();

  // 41k of 200k after the fold — the header value moved with the turn.
  await expect(page.getByTestId("ctx-summary")).toContainText("21%");
  await page.getByTestId("rail-toggle-context").click();
  await expect(page.getByTestId("ctx-compacted")).toContainText("12");
});

test("collapsed section headers still answer with a summary value", async ({ page }) => {
  await page.goto("/");
  // Progress reports the live turn while it runs.
  await page.getByPlaceholder(/Ask the coworker/).fill("run a tool");
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.getByTestId("rail-toggle-progress")).toContainText("Working…");
});

test("header actions stay out of the way until the header is hovered", async ({ page }) => {
  await page.goto("/");
  const refresh = page.getByRole("button", { name: "Refresh artifacts" });
  // No artifacts yet → no folder button; the refresh action exists but is invisible at rest.
  await expect(refresh).toHaveCSS("opacity", "0");
  await page.getByTestId("rail-toggle-artifacts").hover();
  await expect(refresh).toHaveCSS("opacity", "1");
});
