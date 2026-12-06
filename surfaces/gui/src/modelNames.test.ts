import { describe, expect, it } from "vitest";
import { canonicalModel, canonicalModels, sameModel } from "./modelNames";
import { addTurnUsage, emptyUsage } from "./usage";

describe("canonicalModel", () => {
  it("drops a prefix naming the default provider", () => {
    expect(canonicalModel("openai:gpt-test-1")).toBe("gpt-test-1");
    expect(canonicalModel("gpt-test-1")).toBe("gpt-test-1");
    expect(canonicalModel("  openai:gpt-test-1 ")).toBe("gpt-test-1");
  });

  it("keeps every other prefix, and colons inside the name", () => {
    expect(canonicalModel("anthropic:model-a")).toBe("anthropic:model-a");
    expect(canonicalModel("aigw:model-b")).toBe("aigw:model-b");
    expect(canonicalModel("ollama:qwen-test:32b")).toBe("ollama:qwen-test:32b");
    expect(canonicalModel("openai-codex:gpt-test-1")).toBe("openai-codex:gpt-test-1");
    expect(canonicalModel("openai:qwen-test:32b")).toBe("qwen-test:32b");
  });

  it("leaves an empty or prefix-only id alone", () => {
    expect(canonicalModel("")).toBe("");
    expect(canonicalModel("openai:")).toBe("openai:");
  });
});

describe("sameModel", () => {
  it("treats the prefixed and bare spellings as one model", () => {
    expect(sameModel("openai:gpt-test-1", "gpt-test-1")).toBe(true);
    expect(sameModel("gpt-test-1", "openai:gpt-test-1")).toBe(true);
  });

  it("tells different providers apart", () => {
    expect(sameModel("anthropic:gpt-test-1", "gpt-test-1")).toBe(false);
    expect(sameModel("aigw:gpt-test-1", "gpt-test-1")).toBe(false);
  });
});

describe("canonicalModels", () => {
  it("canonicalizes, drops duplicates and keeps order", () => {
    expect(canonicalModels(["anthropic:model-a", "openai:gpt-test-1", "gpt-test-1", ""])).toEqual([
      "anthropic:model-a",
      "gpt-test-1",
    ]);
  });
});

describe("usage rows", () => {
  it("folds openai:<m> and <m> into one row", () => {
    let u = emptyUsage();
    u = addTurnUsage(u, { model: "openai:gpt-test-1", input: 10, output: 1 });
    u = addTurnUsage(u, { model: "gpt-test-1", input: 5, output: 2 });
    expect(Object.keys(u.byModel)).toEqual(["gpt-test-1"]);
    expect(u.byModel["gpt-test-1"].input).toBe(15);
    expect(u.byModel["gpt-test-1"].output).toBe(3);
  });
});
