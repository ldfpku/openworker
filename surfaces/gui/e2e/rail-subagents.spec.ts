// The rail's Subagents section (background subagents): a spawned run appears with the
// start event and settles to done when the background finish event lands; one waiting on
// an approval reads amber with a running clock.
import { expect } from "@playwright/test";
import { test } from "./fixtures";

test("a spawned subagent appears in the Subagents section and settles to done", async ({ page }) => {
  await page.goto("/");
  await page.getByPlaceholder(/Ask the coworker/).fill("spawn a subagent");
  await page.getByRole("button", { name: "Send" }).click();

  const head = page.getByTestId("rail-toggle-subagents");
  // The row appears with the start event and settles to done when the background finish
  // event lands (asserting the transient "running" state would race it).
  await expect(head).toContainText("1 done");
  await head.click();
  const list = page.getByTestId("agent-tasks");
  await expect(list).toContainText("repo survey");
  await expect(list.getByTestId("agent-row")).toHaveAttribute("data-status", "done");
});

test("a subagent waiting on an approval is flagged and shows how long it has waited", async ({ page }) => {
  await page.goto("/");
  await page.getByPlaceholder(/Ask the coworker/).fill("spawn a waiting subagent");
  await page.getByRole("button", { name: "Send" }).click();

  const head = page.getByTestId("rail-toggle-subagents");
  await expect(head).toContainText("1 waiting for approval");
  await head.click();
  const row = page.getByTestId("agent-row");
  await expect(row).toContainText("fixer");
  await expect(page.getByTestId("agent-status")).toContainText("Waiting for approval · 1m");
  await expect(page.getByTestId("agent-status")).toHaveClass(/attention/);
});
