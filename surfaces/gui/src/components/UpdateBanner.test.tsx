// Auto-update dialog + post-update release notes modal: periodic check + per-version
// "Later" + background pre-download + post-update "Updated to vX.Y.Z" acknowledgment,
// driven through a mocked __TAURI__ global (the browser build renders nothing, so the
// e2e harness never sees this — these unit tests are the coverage).
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import {
  ReleaseNotesModal,
  UpdateBadge,
  UpdateBanner,
  cleanReleaseNotes,
  closeReleaseNotesModal,
  hasUnseenCurrentReleaseNotes,
  openReleaseNotesModal,
} from "./UpdateBanner";
import { SEEN_RELEASE_NOTES_KEY } from "../releaseNotes";

const FIRST_CHECK_MS = 3_000;
const RECHECK_MS = 30 * 60_000;

let invoke: ReturnType<typeof vi.fn>;
let available: { version: string; notes: string } | null;
let download: () => Promise<void>;

const memoryStorage = (() => {
  let store: Record<string, string> = {};
  return {
    getItem: (k: string) => (k in store ? store[k] : null),
    setItem: (k: string, v: string) => {
      store[k] = String(v);
    },
    removeItem: (k: string) => {
      delete store[k];
    },
    clear: () => {
      store = {};
    },
  };
})();

beforeEach(() => {
  vi.useFakeTimers();
  Object.defineProperty(globalThis, "localStorage", {
    value: memoryStorage,
    configurable: true,
  });
  memoryStorage.clear();
  closeReleaseNotesModal();
  memoryStorage.clear();
  available = { version: "1.2.0", notes: "" };
  download = async () => {};
  invoke = vi.fn(async (cmd: string) => {
    if (cmd === "check_for_update") return available;
    if (cmd === "download_update") return download();
    if (cmd === "install_update") return null;
    return null;
  });
  (globalThis as any).__TAURI__ = { core: { invoke } };
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  delete (globalThis as any).__TAURI__;
  delete (globalThis as any).__OCW_APP_VERSION__;
});

const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

describe("UpdateBanner", () => {
  it("shows after the boot-settle check finds an update, including fallback notes when manifest notes are empty", async () => {
    render(<UpdateBanner />);
    expect(screen.queryByTestId("update-banner")).toBeNull();

    await advance(FIRST_CHECK_MS);
    expect(screen.getByTestId("update-banner").textContent).toContain("Update to v1.2.0");
    expect(screen.getByTestId("update-notes").textContent).toContain(
      "Bug fixes and improvements.",
    );
    // Pre-download resolved immediately → the button is ready and enabled.
    const btn = screen.getByTestId("update-install") as HTMLButtonElement;
    expect(btn.textContent).toBe("Restart to update");
    expect(btn.disabled).toBe(false);
  });

  it("Later hides the banner and a same-version re-check keeps it hidden", async () => {
    render(<UpdateBanner />);
    await advance(FIRST_CHECK_MS);

    fireEvent.click(screen.getByTestId("update-later"));
    expect(screen.queryByTestId("update-banner")).toBeNull();

    await advance(RECHECK_MS);
    expect(screen.queryByTestId("update-banner")).toBeNull();
  });

  it("a NEWER version found by a later check overrides the dismissal", async () => {
    render(<UpdateBanner />);
    await advance(FIRST_CHECK_MS);
    fireEvent.click(screen.getByTestId("update-later"));

    available = { version: "1.3.0", notes: "" };
    await advance(RECHECK_MS);
    expect(screen.getByTestId("update-banner").textContent).toContain("v1.3.0");
  });

  it("button reads Downloading… (disabled) until the pre-download resolves", async () => {
    let finish!: () => void;
    download = () => new Promise((resolve) => (finish = resolve));
    render(<UpdateBanner />);
    await advance(FIRST_CHECK_MS);

    const btn = screen.getByTestId("update-install") as HTMLButtonElement;
    expect(btn.textContent).toBe("Downloading…");
    expect(btn.disabled).toBe(true);

    await act(async () => finish());
    expect(btn.textContent).toBe("Restart to update");
    expect(btn.disabled).toBe(false);
  });

  it("a failed pre-download falls back to the enabled download-on-click path", async () => {
    download = () => Promise.reject(new Error("offline"));
    render(<UpdateBanner />);
    await advance(FIRST_CHECK_MS);

    const btn = screen.getByTestId("update-install") as HTMLButtonElement;
    expect(btn.textContent).toBe("Restart to update");
    expect(btn.disabled).toBe(false);

    fireEvent.click(btn);
    expect(invoke).toHaveBeenCalledWith("install_update", undefined);
  });

  it("renders Markdown release highlights and keeps UpdateBadge visible after Later", async () => {
    available = {
      version: "1.3.2",
      notes: "# smjworker 1.3.2\n\n【新增与改进】\n\n- 助手消息性能指标 · 新增有效用时与解码速率显示。",
    };
    render(
      <>
        <UpdateBadge />
        <UpdateBanner />
      </>,
    );
    await advance(FIRST_CHECK_MS);

    expect(screen.getByTestId("update-notes").textContent).toContain("助手消息性能指标");
    expect(screen.getByTestId("update-notes").textContent).not.toContain("# smjworker 1.3.2");
    expect(screen.getByTestId("update-badge").textContent).toContain("v1.3.2");

    // Clicking Later hides the dialog, but the ShockerLoc-style badge stays in the header.
    fireEvent.click(screen.getByTestId("update-later"));
    expect(screen.queryByTestId("update-banner")).toBeNull();
    expect(screen.getByTestId("update-badge").textContent).toContain("v1.3.2");

    // Clicking the badge re-opens the ShockerLoc-style release highlights dialog.
    await act(async () => {
      fireEvent.click(screen.getByTestId("update-badge"));
    });
    expect(screen.getByTestId("update-banner")).toBeTruthy();
    expect(screen.getByTestId("update-notes").textContent).toContain("助手消息性能指标");
  });

  it("cleanReleaseNotes ignores legacy bare-version placeholders", () => {
    expect(cleanReleaseNotes("smjworker 1.3.1")).toBe("");
    expect(cleanReleaseNotes("OpenWorker 1.2.0")).toBe("");
    expect(cleanReleaseNotes("# smjworker 1.3.2\n\nFix title tags.")).toBe("Fix title tags.");
  });
});

describe("ReleaseNotesModal (post-update & on-demand)", () => {
  it("detects unseen release notes after an upgrade, renders current + previous notes, and remembers acknowledgment", async () => {
    expect(hasUnseenCurrentReleaseNotes()).toBe(true);

    render(<ReleaseNotesModal />);
    expect(screen.queryByTestId("release-notes-modal")).toBeNull();

    await act(async () => {
      openReleaseNotesModal("updated");
    });

    const modal = screen.getByTestId("release-notes-modal");
    expect(modal.textContent).toContain("Updated to v9.9.9");
    expect(screen.getByTestId("current-release-notes").textContent).toContain(
      "支持在升级前后随时查看更新重点",
    );
    expect(screen.getByTestId("previous-release-notes").textContent).toContain("v9.9.8");

    fireEvent.click(screen.getByTestId("release-notes-close"));
    expect(screen.queryByTestId("release-notes-modal")).toBeNull();
    expect(localStorage.getItem(SEEN_RELEASE_NOTES_KEY)).toBe("9.9.9");
    expect(hasUnseenCurrentReleaseNotes()).toBe(false);

    // Can still be opened manually from Settings or Account menu after acknowledgment.
    await act(async () => {
      openReleaseNotesModal("manual");
    });
    expect(screen.getByTestId("release-notes-modal").textContent).toContain(
      "v9.9.9 Release Notes",
    );
  });
});
