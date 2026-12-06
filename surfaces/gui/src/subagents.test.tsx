// Background subagents on the GUI side: spend folds into the session totals without
// moving the context figure; the usage notice never renders; a delivered report is a
// quiet card; the animal glyph is stable per seed.
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { AgentGlyph, glyphName } from "./components/AgentGlyph";
import { ConnectorMessageCard } from "./components/ConnectorMessageCard";
import { itemsFromMessages } from "./itemsFromMessages";
import { addAgentUsage, addTurnUsage, emptyUsage, usageFromMessages } from "./usage";

afterEach(cleanup);

const DELTA = { "gpt-x": { input: 500, output: 100, cache_read: 0, cache_write: 0, turns: 2 } };

describe("subagent usage", () => {
  it("adds a child's spend per model but leaves the context figure alone", () => {
    let u = addTurnUsage(emptyUsage(), { model: "gpt-x", input: 100, output: 10, cache_read: 0, cache_write: 0 });
    u = addAgentUsage(u, DELTA);
    expect(u.byModel["gpt-x"].input).toBe(600);
    expect(u.byModel["gpt-x"].output).toBe(110);
    expect(u.context).toBe(100); // the child ran in its own window
  });

  it("rebuilds from the agent_task notice on reload and ignores junk", () => {
    const u = usageFromMessages([
      { role: "notice", kind: "agent_task", agent_usage: DELTA },
      { role: "notice", kind: "agent_task", agent_usage: null },
    ]);
    expect(u.byModel["gpt-x"].input).toBe(500);
    expect(addAgentUsage(emptyUsage(), "nope")).toEqual(emptyUsage());
  });
});

describe("agent_task notice", () => {
  it("is bookkeeping: it renders nothing", () => {
    const items = itemsFromMessages([
      { role: "user", content: "go" },
      { role: "notice", kind: "agent_task", text: "Subagent 'x' done", agent_usage: DELTA },
    ]);
    expect(items.some((i) => i.kind === "notice")).toBe(false);
  });
});

describe("subagent report card", () => {
  const source = {
    connector: "subagent",
    kind: "dm" as const,
    channel_id: "agent-3",
    channel_name: "repo survey",
    sender_id: "agent-3",
    sender_name: "repo survey",
    ts: 1719700000,
    text: "Found **three** entry points.",
    title: "repo survey",
    task_id: "agent-3",
    status: "error",
    icon_seed: 4,
  };

  it("shows the run's name, glyph and the report as markdown", () => {
    const { container } = render(<ConnectorMessageCard source={source} />);
    expect(screen.getByTestId("subagent-report")).toBeTruthy();
    expect(screen.getByText("repo survey")).toBeTruthy();
    expect(screen.getByText("three").tagName).toBe("STRONG");
    expect(container.querySelector("svg[data-glyph]")?.getAttribute("data-glyph")).toBe(glyphName(4));
  });

  it("is delivered as a connector item, not a user bubble", () => {
    const items = itemsFromMessages([{ role: "user", content: "[Subagent 'repo survey' done] x", source }]);
    expect(items[0].kind).toBe("connector");
  });
});

describe("AgentGlyph", () => {
  it("maps a seed to a stable animal and colour family", () => {
    const a = render(<AgentGlyph seed={13} />).container.querySelector("svg")!;
    expect(a.getAttribute("data-glyph")).toBe(glyphName(13));
    expect(a.getAttribute("class")).toContain("aglyph-f1"); // floor(13 / 10) % 8
  });
});
