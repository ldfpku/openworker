// Settings > Customize: the Web search providers as radio rows with a key per service, and
// the "Fetch pages through the search service" switch. The fixture answers GET/POST
// /v1/web-search, PUT/DELETE /v1/web-search/keys/{name} and
// POST /v1/web-search/fetch-via-provider from per-test state.
import { expect } from "@playwright/test";
import { test } from "./fixtures";

async function openCustomize(page) {
  await page.goto("/");
  await page.getByTestId("account-row").click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Customize", exact: true }).click();
  await expect(page.getByTestId("customization-tab")).toBeVisible();
}

test("customize: add a key, pick the provider, flip the fetch switch", async ({ page }) => {
  await openCustomize(page);
  await expect(page.getByTestId("customization-tab").getByText("Web search", { exact: true })).toBeVisible();

  // DuckDuckGo is in use; keyed rows say where the key is, or offer Add key.
  await expect(page.getByTestId("websearch-in-use-duckduckgo")).toHaveText("In use");
  await expect(page.getByTestId("websearch-status-duckduckgo")).toHaveText("No key. Rate-limited, fine for occasional searches.");
  await expect(page.getByTestId("websearch-status-brave")).toHaveText("Key from environment BRAVE_API_KEY");
  await expect(page.getByTestId("websearch-key-button-tavily")).toHaveText("Add key");
  await expect(page.getByTestId("websearch-radio-tavily")).toBeDisabled();
  await expect(page.getByTestId("websearch-radio-brave")).toBeEnabled();

  // A wrong key is refused with the server's message; a good one is stored.
  await page.getByTestId("websearch-key-button-tavily").click();
  const input = page.getByTestId("websearch-key-input");
  await expect(input).toHaveAttribute("type", "password");
  await input.fill("bad-tavily-key");
  await page.getByTestId("websearch-key-save").click();
  await expect(page.getByTestId("websearch-error")).toContainText("401 Unauthorized");
  await expect(page.getByTestId("websearch-radio-tavily")).toBeDisabled();
  await input.fill("tvly-good-key");
  await page.getByTestId("websearch-key-save").click();
  await expect(page.getByTestId("websearch-key-input")).toHaveCount(0);
  await expect(page.getByTestId("websearch-status-tavily")).toHaveText("Key saved");
  await expect(page.getByTestId("websearch-key-button-tavily")).toHaveText("Update key");

  // Now it can be picked; the pill moves and the fetch switch comes alive (Tavily offers it).
  const fetchSwitch = page.getByTestId("websearch-fetch-toggle").getByRole("switch");
  await expect(fetchSwitch).toBeDisabled();
  await expect(page.getByTestId("websearch-fetch-note")).toContainText("DuckDuckGo doesn't offer this.");
  await page.getByTestId("websearch-radio-tavily").click();
  await expect(page.getByTestId("websearch-in-use-tavily")).toHaveText("In use");
  await expect(page.getByTestId("websearch-in-use-duckduckgo")).toHaveCount(0);
  await expect(fetchSwitch).toBeEnabled();
  await expect(page.getByTestId("websearch-fetch-note")).toHaveCount(0);

  await expect(fetchSwitch).toHaveAttribute("aria-checked", "false");
  await fetchSwitch.click();
  await expect(fetchSwitch).toHaveAttribute("aria-checked", "true");
});

test("customize: removing the active provider's only key falls back to DuckDuckGo", async ({ page }) => {
  await openCustomize(page);
  await page.getByTestId("websearch-key-button-tavily").click();
  await page.getByTestId("websearch-key-input").fill("tvly-good-key");
  await page.getByTestId("websearch-key-save").click();
  await page.getByTestId("websearch-radio-tavily").click();
  await expect(page.getByTestId("websearch-in-use-tavily")).toBeVisible();
  await page.getByTestId("websearch-key-button-tavily").click();
  await page.getByTestId("websearch-key-remove").click();
  await expect(page.getByTestId("websearch-in-use-duckduckgo")).toBeVisible();
  await expect(page.getByTestId("websearch-key-button-tavily")).toHaveText("Add key");
  await expect(page.getByTestId("websearch-radio-tavily")).toBeDisabled();
});
