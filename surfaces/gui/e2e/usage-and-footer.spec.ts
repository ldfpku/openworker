// Observability phase 2: the Usage tab on the Activity page, and the turn footer's 👍👎 under
// an answer. The backend is mocked at the network layer, as in every spec here.
import { expect } from "@playwright/test";
import { test, seedSessionMessages } from "./fixtures";

const TS = 1755600000;
const SESSION = "pinned-cowork-1";
const json = (body: unknown) => ({ status: 200, contentType: "application/json", body: JSON.stringify(body) });

test("Activity has a Usage tab that reads the ledger", async ({ page }) => {
  const total = { key: {}, total: 84_000, input_fresh: 60_000, cache_read: 10_000, cache_write: 0, output: 14_000, calls: 9,
    unreported: 0, failed: 0, turns: 6, checked: 6, with_warn: 1 };
  await page.route(/\/v1\/observability\/rollup/, (route) => {
    const url = new URL(route.request().url());
    const group = url.searchParams.get("group");
    const groups = group === "all" ? [total] : group === "persona_id,task_id"
      ? [{ ...total, key: { persona_id: "cowork", task_id: null } }] : [];
    return route.fulfill(json({ groups, no_turn: { calls: 0, total: 0 }, not_checked: 0, kept_from: 0, turns: 6,
      names: { cowork: "OpenWorker" } }));
  });
  await page.route(/\/v1\/observability\/(turns|approver|ratings)/, (route) =>
    route.fulfill(json(route.request().url().includes("/ratings")
      ? { up: 2, down: 0, reasons: {}, down_turns: [], more: 0 }
      : route.request().url().includes("/approver") ? { shown: false, by_reviewer: [] } : { turns: [] })));
  await page.goto("/");
  await page.getByTestId("account-row").click();
  await page.getByTestId("account-menu").getByRole("button", { name: "Activity", exact: true }).click();
  await expect(page.getByTestId("activity-tabs")).toBeVisible();
  await page.getByTestId("activity-tab-usage").click();
  await expect(page.getByTestId("activity-tab-usage")).toHaveAttribute("aria-selected", "true");
  await expect(page.getByTestId("usage-coworkers")).toContainText("Coworker (default)");
  await page.getByTestId("activity-tab-log").click();
  await expect(page.getByTestId("activity-tab-log")).toHaveAttribute("aria-selected", "true");
});

test("an answer carries a footer: one elapsed time, tokens, issues and a rating", async ({ page }) => {
  await seedSessionMessages(page, SESSION, [
    { role: "user", content: "What does greet.py do?", ts: TS, mid: "u1" },
    { role: "assistant", content: "It greets.", ts: TS + 3, mid: "a1", timings: { elapsed_ms: 2600, tok_per_s: 40 } },
  ]);
  await page.route(new RegExp(`/v1/sessions/${SESSION}/footers$`), (route) =>
    route.fulfill(json({ recording: true, turns: [{ turn_id: "t1", seq: 1, status: "done", started_at: TS * 1000,
      duration_ms: 2700, first_message_id: "u1", last_message_id: "a1", total: 12_000, at_least: false, warn: 1,
      auto_approved: 0, asked: 0, feedback: null }] })));
  let put: any = null;
  await page.route(new RegExp(`/v1/sessions/${SESSION}/turns/t1/feedback$`), (route) => {
    put = route.request().postDataJSON();
    return route.fulfill(json({ feedback: { turn_id: "t1", session_id: SESSION, rating: "up", reasons: [], rated_at: 1,
      changed_at: null } }));
  });
  await page.goto("/");
  await page.getByText("Draft the launch note").first().click();
  const foot = page.getByTestId("turn-footer");
  await expect(foot).toContainText("12k tokens this turn");
  await expect(foot).toContainText("1 issue");
  // the bubble's own stopwatch is the turn's time; the footer does not say a second one
  await expect(page.getByTestId("bubble-elapsed")).toContainText("2.6s");
  await expect(foot).not.toContainText("2.7s");
  await page.getByTestId("turn-footer-up").click();
  await expect.poll(() => put?.rating).toBe("up");
  await expect(page.getByTestId("turn-footer-where")).toContainText("Saved on this machine");
});
