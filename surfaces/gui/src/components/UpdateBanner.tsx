import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { getHealth } from "../api";
import { Markdown } from "./Markdown";
import {
  cleanReleaseNotes,
  closeReleaseNotesModal,
  currentAppVersion,
  getBundledReleaseNotes,
  getOrderedBundledReleases,
  hasUnseenCurrentReleaseNotes,
  markCurrentReleaseNotesSeen,
  openReleaseNotesModal,
  useReleaseNotesModalState,
} from "../releaseNotes";
import {
  checkForUpdate,
  clearPendingUpdate,
  downloadUpdate,
  installUpdate,
  isTauri,
  type UpdateInfo,
} from "../tauri";

export {
  cleanReleaseNotes,
  closeReleaseNotesModal,
  hasUnseenCurrentReleaseNotes,
  markCurrentReleaseNotesSeen,
  openReleaseNotesModal,
};

// Auto-update prompt (desktop shell only — the browser build never renders this).
// Deliberately a ShockerLoc-style confirmation dialog, not a silent background install:
// swapping the app under a user mid-session would kill their running coworker turn, and
// users expect to read the release notes before confirming an upgrade. "Later" dismisses
// that VERSION for this app run while keeping UpdateBadge visible in the header; periodic
// checks repeat every 30 minutes (FB-001 — the app can sit open for weeks).

const FIRST_CHECK_MS = 3_000;
const RECHECK_MS = 30 * 60_000;

/** Half-applied update detector. The Windows 1.0.5→1.0.6 upgrade left a 1.0.6 GUI running a
 * 1.0.5 `openworker-server.exe` (its files were locked during install), and nothing in the UI
 * said so — the only symptom was `openworker/1.0.5` in Cloudflare AI Gateway logs. The shell
 * injects its own version (`__OCW_APP_VERSION__`); the sidecar reports its build in
 * /v1/health. If they differ, say so plainly and tell the user how to repair it. Servers older
 * than 1.0.7 don't report a version — that is itself a mismatch when the shell is ≥1.0.7. */
export function SidecarVersionWarning() {
  const { t } = useTranslation();
  const [mismatch, setMismatch] = useState<{ app: string; sidecar: string } | null>(null);

  useEffect(() => {
    if (!isTauri()) return;
    const appVersion = (globalThis as any).__OCW_APP_VERSION__;
    if (typeof appVersion !== "string" || !appVersion) return;
    let cancelled = false;
    // The sidecar boots after the window; retry a few times before giving up quietly.
    const attempt = (left: number) => {
      getHealth()
        .then((h) => {
          if (cancelled) return;
          const sidecar = h.version ?? "<1.0.7";
          if (sidecar !== appVersion) setMismatch({ app: appVersion, sidecar });
        })
        .catch(() => {
          if (!cancelled && left > 0) setTimeout(() => attempt(left - 1), 2_000);
        });
    };
    attempt(15);
    return () => {
      cancelled = true;
    };
  }, []);

  if (!mismatch) return null;
  return (
    <div
      className="fixed bottom-[64px] left-3 z-[35] w-[276px] rounded-xl border border-line bg-panel shadow-2xl px-4 py-3.5"
      role="alert"
      data-testid="sidecar-version-warning"
    >
      <div className="text-[13px] font-semibold text-warnInk">{t("update.sidecar_mismatch_title")}</div>
      <div className="text-[12px] text-muted mt-0.5">
        {t("update.sidecar_mismatch", { app: mismatch.app, sidecar: mismatch.sidecar })}
      </div>
    </div>
  );
}

// downloading: background pre-fetch in flight (button locked).
// ready: bytes cached in the shell — install is instant.
// fallback: pre-fetch failed — the button does the full download-on-click as before.
type Phase = "downloading" | "ready" | "fallback" | "installing" | "error";

interface SharedUpdateSnapshot {
  available: UpdateInfo | null;
  phase: Phase;
  reopen: () => void;
  adoptFound: (u: UpdateInfo, openDialog?: boolean) => void;
}

let sharedSnapshot: SharedUpdateSnapshot = {
  available: null,
  phase: "downloading",
  reopen: () => {},
  adoptFound: () => {},
};
const snapshotListeners = new Set<() => void>();

function publishSnapshot(next: SharedUpdateSnapshot) {
  sharedSnapshot = next;
  snapshotListeners.forEach((fn) => fn());
}

export function useSharedUpdate(): SharedUpdateSnapshot {
  const [snap, setSnap] = useState<SharedUpdateSnapshot>(() => sharedSnapshot);
  useEffect(() => {
    const sync = () => setSnap(sharedSnapshot);
    snapshotListeners.add(sync);
    sync();
    return () => {
      snapshotListeners.delete(sync);
    };
  }, []);
  return snap;
}

/** Persistent ShockerLoc-style upgrade badge (`v1.3.2 可升级`) in the brand header.
 * Stays visible even if the user clicked "Later" on the upgrade dialog; clicking reopens
 * the ShockerLoc-style dialog with release highlights and one-click upgrade. */
export function UpdateBadge() {
  const { t } = useTranslation();
  const { available, phase, reopen } = useSharedUpdate();
  if (!available) return null;

  const label =
    phase === "downloading"
      ? t("update.badge_downloading", { version: available.version })
      : phase === "error"
        ? t("update.badge_failed")
        : t("update.badge_available", { version: available.version });

  return (
    <button
      type="button"
      onClick={reopen}
      title={t("update.badge_title")}
      data-testid="update-badge"
      className="px-2 py-0.5 rounded-full text-[11px] leading-tight font-medium bg-warnSoft text-warnInk border border-warnInk/25 hover:opacity-90 cursor-pointer shrink-0 tabular-nums"
    >
      {label}
    </button>
  );
}

export function UpdateBanner() {
  const { t } = useTranslation();
  const [update, setUpdate] = useState<UpdateInfo | null>(null);
  const [cardOpen, setCardOpen] = useState(false);
  const [phase, setPhase] = useState<Phase>("downloading");
  // Per-run, per-version dismissal — no localStorage, so a restart re-offers, and a
  // NEWER release found by a later check overrides an earlier "Later".
  const dismissed = useRef<string | null>(null);
  // Version the background pre-fetch was kicked off for: keeps periodic re-checks of
  // the same release from re-firing the download or resetting the button state.
  const fetched = useRef<string | null>(null);

  const startPrefetch = (v: string) => {
    if (fetched.current === v) return;
    fetched.current = v;
    setPhase("downloading");
    downloadUpdate()
      .then(() => fetched.current === v && setPhase("ready"))
      .catch(() => fetched.current === v && setPhase("fallback"));
  };

  const offer = (u: UpdateInfo, forceOpen = false) => {
    setUpdate((prev) => (prev?.version === u.version && prev?.notes === u.notes ? prev : u));
    if (!forceOpen && u.version === dismissed.current) return;
    if (forceOpen) dismissed.current = null;
    setCardOpen(true);
    startPrefetch(u.version);
  };

  const reopenRef = useRef<() => void>(() => {});
  reopenRef.current = () => {
    if (!update) return;
    dismissed.current = null;
    setCardOpen(true);
    startPrefetch(update.version);
  };

  const adoptRef = useRef<(u: UpdateInfo, openDialog?: boolean) => void>(() => {});
  adoptRef.current = (u: UpdateInfo, openDialog = false) => {
    setUpdate((prev) => (prev?.version === u.version && prev?.notes === u.notes ? prev : u));
    startPrefetch(u.version);
    if (openDialog) {
      dismissed.current = null;
      setCardOpen(true);
    }
  };

  useEffect(() => {
    publishSnapshot({
      available: update,
      phase,
      reopen: () => reopenRef.current(),
      adoptFound: (u, openDialog) => adoptRef.current(u, openDialog),
    });
  }, [update, phase]);

  useEffect(() => {
    return () => {
      publishSnapshot({
        available: null,
        phase: "downloading",
        reopen: () => {},
        adoptFound: () => {},
      });
    };
  }, []);

  useEffect(() => {
    if (!isTauri()) return;
    const check = () => checkForUpdate().then((u) => u && offer(u)).catch(() => {});
    const timer = setTimeout(check, FIRST_CHECK_MS);
    const interval = setInterval(check, RECHECK_MS);
    return () => {
      clearTimeout(timer);
      clearInterval(interval);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const dismissLater = () => {
    if (!update || phase === "installing") return;
    dismissed.current = update.version;
    setCardOpen(false);
    // Free the pre-fetched bundle (tens of MB) — a dismissed release may sit
    // unused for weeks; clicking UpdateBadge re-downloads on demand.
    fetched.current = null;
    clearPendingUpdate().catch(() => {});
  };

  useEffect(() => {
    if (!update || !cardOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && phase !== "installing") {
        e.stopPropagation();
        dismissLater();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [update, cardOpen, phase]);

  if (!update || !cardOpen) return null;

  const install = async () => {
    setPhase("installing");
    try {
      await installUpdate(); // success restarts the app — nothing to do after
    } catch {
      setPhase("error");
    }
  };

  const busy = phase === "downloading" || phase === "installing";
  const highlights = cleanReleaseNotes(update.notes) || t("update.default_notes");

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && phase !== "installing") dismissLater();
      }}
    >
      <div
        className="w-full max-w-[520px] rounded-2xl border border-line bg-panel shadow-2xl px-5 py-4"
        role="dialog"
        aria-modal="true"
        aria-label={t("update.banner_title", { version: update.version })}
        data-testid="update-banner"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="text-[15px] font-semibold text-ink">
            {t("update.banner_title", { version: update.version })}
          </div>
          <span className="text-[11.5px] font-medium px-2 py-0.5 rounded-full bg-accentSoft text-accent tabular-nums">
            v{update.version}
          </span>
        </div>
        <div className="text-[12.5px] text-muted mt-1">
          {t("update.ready", { version: update.version })}
        </div>
        <div
          className="mt-3 rounded-xl border border-line bg-paper px-3.5 py-3 max-h-[50vh] overflow-y-auto text-[13px] leading-relaxed text-ink"
          data-testid="update-notes"
        >
          <Markdown text={highlights} />
        </div>
        <div className="mt-2.5 text-[12px] text-muted leading-snug">
          {t("update.preserve_hint")}
        </div>
        {phase === "error" && (
          <div className="text-[12px] text-warnInk mt-2">
            {t("update.install_failed")}
          </div>
        )}
        <div className="flex items-center justify-end gap-2 mt-4">
          <button
            type="button"
            className="px-3 py-1.5 rounded-full text-[13px] text-muted hover:text-ink hover:bg-paper"
            onClick={dismissLater}
            disabled={phase === "installing"}
            data-testid="update-later"
          >
            {t("update.later")}
          </button>
          <button
            type="button"
            className="px-4 py-1.5 rounded-full bg-accent text-white text-[13px] font-medium disabled:opacity-50"
            onClick={install}
            disabled={busy}
            data-testid="update-install"
          >
            {busy ? t("update.downloading") : t("update.restart_to_update")}
          </button>
        </div>
      </div>
    </div>
  );
}

/** ShockerLoc-style post-update & on-demand Release Notes dialog.
 *  - Auto-opens once ("updated" mode) on first launch of a newly installed desktop version
 *    so users who upgraded from an older client or via setup.exe still read what changed.
 *  - Opens anytime ("manual" mode) from Settings ▸ Setup & updates or the account menu. */
export function ReleaseNotesModal() {
  const { t } = useTranslation();
  const { open, mode } = useReleaseNotesModalState();

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        closeReleaseNotesModal();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  if (!open) return null;

  const version = currentAppVersion();
  const currentNotes = getBundledReleaseNotes(version) || t("update.default_notes");
  const olderReleases = getOrderedBundledReleases().filter(
    (entry) => entry.version !== version.replace(/^v/i, ""),
  );
  const title =
    mode === "updated"
      ? t("update.updated_title", { version })
      : t("update.manual_title", { version });

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) closeReleaseNotesModal();
      }}
    >
      <div
        className="w-full max-w-[540px] rounded-2xl border border-line bg-panel shadow-2xl px-5 py-4"
        role="dialog"
        aria-modal="true"
        aria-label={title}
        data-testid="release-notes-modal"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="text-[15px] font-semibold text-ink">{title}</div>
          {version && (
            <span className="text-[11.5px] font-medium px-2 py-0.5 rounded-full bg-accentSoft text-accent tabular-nums">
              v{version}
            </span>
          )}
        </div>
        {mode === "updated" && (
          <div className="text-[12.5px] text-muted mt-1">{t("update.updated_subtitle")}</div>
        )}
        <div
          className="mt-3 rounded-xl border border-line bg-paper px-3.5 py-3 max-h-[52vh] overflow-y-auto text-[13px] leading-relaxed text-ink space-y-3"
          data-testid="current-release-notes"
        >
          <Markdown text={currentNotes} />
          {olderReleases.length > 0 && (
            <details
              className="pt-2.5 border-t border-line text-[12.5px]"
              data-testid="previous-release-notes"
            >
              <summary className="cursor-pointer font-medium text-muted hover:text-ink select-none">
                {t("update.previous_releases")}
              </summary>
              <div className="mt-2.5 space-y-3">
                {olderReleases.map((rel) => (
                  <div key={rel.version} className="space-y-1">
                    <div className="text-[12px] font-semibold text-ink tabular-nums">
                      v{rel.version}
                    </div>
                    <Markdown text={rel.notes} />
                  </div>
                ))}
              </div>
            </details>
          )}
        </div>
        <div className="flex items-center justify-end mt-4">
          <button
            type="button"
            className="px-4 py-1.5 rounded-full bg-accent text-white text-[13px] font-medium"
            onClick={closeReleaseNotesModal}
            data-testid="release-notes-close"
          >
            {t("update.got_it")}
          </button>
        </div>
      </div>
    </div>
  );
}
