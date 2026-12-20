import { useState } from "react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { initIme, isComposing, resetImeForTest } from "../ime";

const apiMocks = vi.hoisted(() => ({
  getRecentWorkspaces: vi.fn(),
  openWorkspace: vi.fn(),
}));

const tauriMocks = vi.hoisted(() => ({
  chooseFolder: vi.fn(),
}));

vi.mock("../api", () => ({
  getRecentWorkspaces: apiMocks.getRecentWorkspaces,
  openWorkspace: apiMocks.openWorkspace,
}));

vi.mock("../tauri", () => ({
  chooseFolder: tauriMocks.chooseFolder,
}));

import { FolderGate } from "./FolderGate";

beforeAll(() => {
  initIme();
});

afterEach(() => {
  cleanup();
  resetImeForTest();
  vi.clearAllMocks();
});

describe("FolderGate", () => {
  it("renders accessible dialog controls and restores focus to the trigger on cancel", async () => {
    apiMocks.getRecentWorkspaces.mockResolvedValue([]);
    const onChoose = vi.fn();

    function Host() {
      const [open, setOpen] = useState(false);
      return (
        <div>
          <button data-testid="trigger" onClick={() => setOpen(true)}>
            New project
          </button>
          {open && (
            <FolderGate
              create
              onChoose={onChoose}
              onCancel={() => setOpen(false)}
            />
          )}
        </div>
      );
    }

    render(<Host />);
    const trigger = screen.getByTestId("trigger");
    trigger.focus();
    fireEvent.click(trigger);

    const dialog = screen.getByTestId("folder-gate-dialog");
    expect(dialog.getAttribute("role")).toBe("dialog");
    expect(dialog.getAttribute("aria-modal")).toBe("true");
    expect(screen.getByTestId("folder-gate-close")).toBeTruthy();
    expect(screen.getByTestId("folder-gate-cancel")).toBeTruthy();

    fireEvent.click(screen.getByTestId("folder-gate-close"));
    await waitFor(() => expect(screen.queryByTestId("folder-gate-dialog")).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    expect(onChoose).not.toHaveBeenCalled();
  });

  it("ignores Escape during Chinese IME composition and shields underlying window bubble Escape listeners afterwards", async () => {
    apiMocks.getRecentWorkspaces.mockResolvedValue([]);
    const onCancel = vi.fn();
    const underlyingComposerEscape = vi.fn();

    // Earlier-mounted bubble listener (mirrors Composer's voice dictation Escape handler).
    const bubbleListener = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || isComposing(e)) return;
      underlyingComposerEscape();
    };
    window.addEventListener("keydown", bubbleListener);
    try {
      render(<FolderGate create onChoose={vi.fn()} onCancel={onCancel} />);
      const input = screen.getByPlaceholderText("/path/to/your/project");

      fireEvent.compositionStart(input);
      fireEvent.keyDown(input, { key: "Escape" });
      expect(onCancel).not.toHaveBeenCalled();
      expect(underlyingComposerEscape).not.toHaveBeenCalled();

      fireEvent.compositionEnd(input);
      // Past the 50ms WKWebView composition tail:
      await new Promise((r) => setTimeout(r, 65));

      fireEvent.keyDown(input, { key: "Escape" });
      expect(onCancel).toHaveBeenCalledTimes(1);
      expect(underlyingComposerEscape).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("keydown", bubbleListener);
    }
  });

  it("guards backdrop against text-selection drag-out and preserves non-empty typed paths", () => {
    apiMocks.getRecentWorkspaces.mockResolvedValue([]);
    const onCancel = vi.fn();
    render(<FolderGate create onChoose={vi.fn()} onCancel={onCancel} />);

    const overlay = screen.getByTestId("folder-gate-dialog");
    const input = screen.getByPlaceholderText("/path/to/your/project");

    // 1. Drag starting inside input and releasing on backdrop must NOT close:
    fireEvent.pointerDown(input);
    fireEvent.pointerUp(overlay);
    fireEvent.click(overlay);
    expect(onCancel).not.toHaveBeenCalled();

    // 2. When the user has typed a path, accidental backdrop click does NOT close:
    fireEvent.change(input, { target: { value: "D:\\dev\\new-repo" } });
    fireEvent.pointerDown(overlay);
    fireEvent.pointerUp(overlay);
    fireEvent.click(overlay);
    expect(onCancel).not.toHaveBeenCalled();

    // Explicit Cancel button still closes even with typed text:
    fireEvent.click(screen.getByTestId("folder-gate-cancel"));
    expect(onCancel).toHaveBeenCalledTimes(1);

    // 3. When input is cleared/empty, genuine backdrop click closes:
    onCancel.mockClear();
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.pointerDown(overlay);
    fireEvent.pointerUp(overlay);
    fireEvent.click(overlay);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("shows error on openWorkspace failure and still allows cancelling; drops stale in-flight responses after cancel", async () => {
    apiMocks.getRecentWorkspaces.mockResolvedValue([]);
    apiMocks.openWorkspace.mockResolvedValueOnce({ ok: false, error: "Permission denied" });

    const onChoose = vi.fn();
    const onCancel = vi.fn();
    const { unmount } = render(<FolderGate create onChoose={onChoose} onCancel={onCancel} />);

    const input = screen.getByPlaceholderText("/path/to/your/project");
    fireEvent.change(input, { target: { value: "/restricted/dir" } });
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(screen.getByText("Permission denied")).toBeTruthy());
    expect(onChoose).not.toHaveBeenCalled();

    // Now simulate a slow in-flight openWorkspace request that resolves AFTER the user cancels:
    let resolvePending!: (v: any) => void;
    apiMocks.openWorkspace.mockImplementationOnce(
      () => new Promise((resolve) => { resolvePending = resolve; }),
    );

    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    fireEvent.click(screen.getByTestId("folder-gate-cancel"));
    expect(onCancel).toHaveBeenCalledTimes(1);
    unmount();

    await act(async () => {
      resolvePending({ ok: true, path: "/restricted/dir", git_branch: "main" });
    });
    expect(onChoose).not.toHaveBeenCalled();
  });

  it("ignores Escape while native OS folder picker is open and discards late picker results after explicit close", async () => {
    apiMocks.getRecentWorkspaces.mockResolvedValue([]);
    let resolvePicker!: (v: string | null) => void;
    tauriMocks.chooseFolder.mockImplementationOnce(
      () => new Promise((resolve) => { resolvePicker = resolve; }),
    );

    const onChoose = vi.fn();
    const onCancel = vi.fn();
    const { unmount } = render(<FolderGate create onChoose={onChoose} onCancel={onCancel} />);

    fireEvent.click(screen.getByRole("button", { name: "Browse…" }));
    // Escape while native OS picker is open must not tear down FolderGate underneath it:
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onCancel).not.toHaveBeenCalled();

    // Explicit × close cancels and invalidates the pending picker generation:
    fireEvent.click(screen.getByTestId("folder-gate-close"));
    expect(onCancel).toHaveBeenCalledTimes(1);
    unmount();

    await act(async () => {
      resolvePicker("/tmp/late-picked");
    });
    expect(apiMocks.openWorkspace).not.toHaveBeenCalled();
    expect(onChoose).not.toHaveBeenCalled();
  });
});
