import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { SettingsView } from "./SettingsView";

const getSettings = vi.fn();
const setEnhanceSettings = vi.fn(async (_model: string) => ({ ok: true }));

vi.mock("../api", () => ({
  getSettings: (...args: unknown[]) => getSettings(...args),
  // The Settings nav reads the upgradable-skill count for its badge.
  getSkillUpdates: vi.fn(async () => ({ ok: true, available_count: 0 })),
  getTrustedWorkspaces: vi.fn(async () => [] as unknown[]),
  setAutoApprove: vi.fn(async () => ({ ok: true })),
  setAutoApproveShadow: vi.fn(async () => ({ ok: true })),
  setAutoWorkspaceIgnore: vi.fn(async () => ({ ok: true })),
  setCompactionSettings: vi.fn(async () => ({ ok: true })),
  setGuidanceSettings: vi.fn(async () => ({ ok: true })),
  setEnhanceSettings: (model: string) => setEnhanceSettings(model),
  setContextBar: vi.fn(async () => ({ ok: true })),
  setOnboarded: vi.fn(async () => ({ ok: true, onboarded: false })),
  setPdfSettings: vi.fn(async () => ({ ok: true })),
  setScratchBase: vi.fn(async () => ({ ok: true })),
  setSessionsPeek: vi.fn(async () => ({ ok: true })),
  setWorkspaceTrusted: vi.fn(async () => ({ ok: true })),
}));

const settings = (extra: Record<string, unknown> = {}) => ({
  scratch_base: "~/OpenWorker",
  sessions_peek: 5,
  context_bar: false,
  models: ["custom:localai", "aigw:anthropic/claude-haiku-5-5"],
  model_labels: { "custom:localai": "SMJ 本地模型 · custom" },
  guidance_model: "",
  ...extra,
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("SettingsView — Enhance prompt model", () => {
  it("defaults to the session's model when nothing is pinned", async () => {
    getSettings.mockResolvedValue(settings());
    render(<SettingsView initialTab="context" />);
    const select = (await screen.findByTestId("enhance-model")) as HTMLSelectElement;
    expect(select.value).toBe("");
    // Every model on the person's list is offered, under its short label.
    const options = Array.from(select.options).map((o) => o.textContent);
    expect(options).toContain("SMJ 本地模型");
    expect(options).toContain("aigw:anthropic/claude-haiku-5-5");
  });

  it("shows the saved pin and saves a change", async () => {
    getSettings.mockResolvedValue(settings({ enhance_model: "custom:localai" }));
    render(<SettingsView initialTab="context" />);
    const select = (await screen.findByTestId("enhance-model")) as HTMLSelectElement;
    expect(select.value).toBe("custom:localai");

    fireEvent.change(select, { target: { value: "" } });
    expect(setEnhanceSettings).toHaveBeenCalledWith("");
    expect(select.value).toBe("");
  });

  it("still shows a pin that is no longer on the model list as itself", async () => {
    // Without its own option the <select> would silently display "the session's model"
    // and claim a setting that is not the one in force.
    getSettings.mockResolvedValue(settings({ enhance_model: "custom:retired-model" }));
    render(<SettingsView initialTab="context" />);
    const select = (await screen.findByTestId("enhance-model")) as HTMLSelectElement;
    expect(select.value).toBe("custom:retired-model");
  });
});
