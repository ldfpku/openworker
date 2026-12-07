// OB-5 meets the 1.3.2 per-message metrics: one clock, one elapsed time on screen. The answer's
// own "took ..." (engine stopwatch, `time.perf_counter`) is the turn's time; the footer under
// it adds what the bubble does not carry (tokens of every call, issues, auto-approved, Trace
// link, ratings) and only says a time of its own for answers that have no metrics.
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { Transcript } from "./Transcript";
import type { Item } from "../types";

vi.mock("../api", () => ({ getSessionFooters: vi.fn(), putTurnFeedback: vi.fn() }));

afterEach(cleanup);

const footer = (over: Record<string, any> = {}) => ({
  turn_id: "t1", seq: 1, status: "completed", duration_ms: 14_000, total: 41_000, at_least: false,
  warn: 1, auto_approved: 0, asked: 0, last_message_id: "m2", started_at: 1_000_000, feedback: null, ...over,
});

describe("turn footer under an answer", () => {
  it("leaves its own time out when the answer shows the stopwatch's elapsed time", () => {
    const items: Item[] = [
      { kind: "user", text: "go", mid: "m1" },
      { kind: "assistant", text: "Done.", mid: "m2", ts: 1000, timings: { elapsed_ms: 13_400, tok_per_s: 40 } },
    ];
    render(<Transcript items={items} onApprove={vi.fn()} footerSessionId="s1"
      footers={{ turns: [footer()] as any, recording: true }} />);
    expect(screen.getByTestId("bubble-elapsed").textContent).toContain("13.4s");
    const text = screen.getByTestId("turn-footer").textContent || "";
    expect(text).not.toContain("14s");
    expect(text).toContain("41k tokens this turn");
    expect(text).toContain("1 issue");
  });

  it("says the recorded time when the answer has no metrics (older messages)", () => {
    const items: Item[] = [
      { kind: "user", text: "go", mid: "m1" },
      { kind: "assistant", text: "Done.", mid: "m2", ts: 1000 },
    ];
    render(<Transcript items={items} onApprove={vi.fn()} footerSessionId="s1"
      footers={{ turns: [footer()] as any, recording: true }} />);
    expect(screen.queryByTestId("bubble-elapsed")).toBeNull();
    expect(screen.getByTestId("turn-footer").textContent).toContain("14s");
  });

  it("shows nothing for the answer of a turn that is still running", () => {
    const items: Item[] = [{ kind: "user", text: "go", mid: "m1" }, { kind: "assistant", text: "Working on it", mid: "m2" }];
    render(<Transcript items={items} onApprove={vi.fn()} running footerSessionId="s1"
      footers={{ turns: [footer({ last_message_id: "m2" })] as any, recording: true }} />);
    expect(screen.queryByTestId("turn-footer")).toBeNull();
  });
});
