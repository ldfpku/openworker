import { describe, expect, it } from "vitest";
import { firstWords, formatDuration, traceRows, turnMatches, turnTexts, wakeKey } from "./obs3";

describe("obs3 (Trace helpers)", () => {
  it("formats durations the way the panel does", () => {
    expect(formatDuration(null)).toBe("—");
    expect(formatDuration(40)).toBe("<0.1s");
    expect(formatDuration(3400)).toBe("3.4s");
    expect(formatDuration(41_000)).toBe("41s");
    expect(formatDuration(134_000)).toBe("2m 14s");
  });

  it("names a wake reason's key, with the review batch special case", () => {
    expect(wakeKey(null)).toBeNull();
    expect(wakeKey({ reason: "review", batched: 3 })).toBe("p3.wake.review_batch");
    expect(wakeKey({ reason: "timer" })).toBe("p3.wake.timer");
  });

  it("joins messages of yours to the turn they started, by message id", () => {
    const items = [
      { kind: "user", text: "first question", mid: "u1" },
      { kind: "assistant", text: "a", mid: "a1" },
      { kind: "user", text: "second", mid: "u2" },
    ];
    const turns = [
      { turn_id: "t1", first_message_id: "u1", duration_ms: 1000, status: "done" },
      { turn_id: "t2", first_message_id: "u2", duration_ms: null, status: "running" },
    ];
    const rows = traceRows(items, turns, true);
    expect(rows.map((r) => r.turnId)).toEqual(["t1", "t2"]);
    expect(rows[1].working).toBe(true);
    expect(rows[0].working).toBe(false);
  });

  it("splits the conversation per turn and searches it", () => {
    const items = [
      { kind: "user", text: "read notes.md", mid: "u1" },
      { kind: "tool", name: "read_file", args: { path: "notes.md" } },
      { kind: "assistant", text: "done", mid: "a1" },
    ];
    const texts = turnTexts([{ turn_id: "t1", first_message_id: "u1", last_message_id: "a1" }], items);
    expect(turnMatches(1, texts.get("t1"), [], "NOTES.md")).toBe(true);
    expect(turnMatches(1, texts.get("t1"), [], "zebra")).toBe(false);
    expect(turnMatches(2, texts.get("t1"), [], "2")).toBe(true);
    expect(firstWords("a   b\nc", 70)).toBe("a b c");
  });
});
