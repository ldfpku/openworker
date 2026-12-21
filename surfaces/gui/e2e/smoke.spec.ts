import { test, expect } from "./fixtures";

test("app loads with the projects and recent nav and composer", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByText("smjworker").first()).toBeVisible();
  // New session + Search are the fixed top nav.
  await expect(page.getByRole("button", { name: /New session/i })).toBeVisible();
  // Permanent Projects + Recent sections render cleanly.
  await expect(page.getByTestId("projects-section")).toBeVisible();
  await expect(page.getByTestId("recent-header")).toBeVisible();
});
