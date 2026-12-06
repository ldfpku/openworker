import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { getHealth } from "../api";
import { Markdown } from "./Markdown";
import {
  checkForUpdate,
  clearPendingUpdate,
  downloadUpdate,
  installUpdate,
  isTauri,
  type UpdateInfo,
} from "../tauri";

// Auto-update prompt (desktop shell only — the browser build never renders this).
// Deliberately a PROMPT, not a silent background install: swapping the app under a
// user mid-session would kill their running coworker turn, and quiet self-mutation
// sits badly with the local-first trust posture. "Later" dismisses that VERSION for
// this app run; long-lived instances still hear about the next release because the
// check repeats every 30 minutes (FB-001 — the app can sit open for weeks).
//
// The first check runs shortly after boot settles (the splash and session restore own
// the first seconds). Once a release is offered, the bytes are pre-fetched in the
// background (FB-003) so "Restart to update" is instant instead of a multi-minute
// download; if the pre-fetch fails the button falls back to download-on-click.
// Update integrity is enforced below this layer: the shell verifies the manifest's
// minisign signature against the pubkey compiled into tauri.conf.json.

const FIRST_CHECK_MS = 15_000;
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

/** Strip redundant leading H1 (`# smjworker 1.3.2`) and legacy bare-version placeholders
 * so the upgrade card and Settings page display only meaningful Markdown release highlights. */
export function cleanReleaseNotes(notes: string | undefined): string {
  const trimmed = (notes || "").trim();
  if (!trimmed) return "";
  const body = trimmed.replace(/^#\s+[^\r\n]+(?:\r?\n)+/, "").trim();
  if (!body) return "";
  if (/^(?:smjworker|openworker)\s+v?\d+\.\d+\.\d+$/i.test(body)) return "";
  return body;
}

interface SharedUpdateSnapshot {
  available: UpdateInfo | null;
  phase: Phase;
  reopen: () => void;
}

let sharedSnapshot: SharedUpdateSnapshot = {
  available: null,
  phase: "downloading",
  reopen: () => {},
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
 * Stays visible even if the user clicked "Later" on the banner card; clicking reopens
 * the card with release highlights and one-click upgrade. */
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

  const offer = (u: UpdateInfo) => {
    setUpdate((prev) => (prev?.version === u.version && prev?.notes === u.notes ? prev : u));
    if (u.version === dismissed.current) return;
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

  useEffect(() => {
    publishSnapshot({
      available: update,
      phase,
      reopen: () => reopenRef.current(),
    });
  }, [update, phase]);

  useEffect(() => {
    return () => {
      publishSnapshot({ available: null, phase: "downloading", reopen: () => {} });
    };
  }, []);

  useEffect(() => {
    if (!isTauri()) return;
    const check = () => checkForUpdate().then((u) => u && offer(u)).catch(() => {});
    const t = setTimeout(check, FIRST_CHECK_MS);
    const i = setInterval(check, RECHECK_MS);
    return () => {
      clearTimeout(t);
      clearInterval(i);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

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
  const highlights = cleanReleaseNotes(update.notes);

  return (
    // Docked over the sidebar column (FB-002, owner call): 300px grid column minus the
    // 12px side margins (wider when displaying Markdown release highlights), bottom offset
    // clearing the ~57px account row so the card sits just above it.
    <div
      className={
        "fixed bottom-[64px] left-3 z-[35] rounded-xl border border-line bg-panel shadow-2xl px-4 py-3.5 " +
        (highlights ? "w-[340px] max-w-[calc(100vw-24px)]" : "w-[276px]")
      }
      role="status"
      data-testid="update-banner"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="text-[13px] font-semibold">{t("update.banner_title")}</div>
        <span className="text-[11px] font-medium px-1.5 py-0.5 rounded bg-accentSoft text-accent tabular-nums">
          v{update.version}
        </span>
      </div>
      <div className="text-[12px] text-muted mt-0.5">
        {t("update.ready", { version: update.version })}
      </div>
      {highlights && (
        <div
          className="mt-2.5 pt-2 border-t border-line max-h-[220px] overflow-y-auto text-[12px] leading-relaxed text-ink"
          data-testid="update-notes"
        >
          <Markdown text={highlights} />
        </div>
      )}
      {highlights && (
        <div className="mt-2 text-[11px] text-faint leading-snug">
          {t("update.preserve_hint")}
        </div>
      )}
      {phase === "error" && (
        <div className="text-[12px] text-warnInk mt-1.5">
          {t("update.install_failed")}
        </div>
      )}
      <div className="flex items-center gap-2 mt-2.5">
        <button
          className="px-3 py-1.5 rounded-full bg-accent text-white text-[13px] disabled:opacity-50"
          onClick={install}
          disabled={busy}
          data-testid="update-install"
        >
          {busy ? t("update.downloading") : t("update.restart_to_update")}
        </button>
        <button
          className="px-2 py-1.5 text-[13px] text-faint hover:text-muted"
          onClick={() => {
            dismissed.current = update.version;
            setCardOpen(false);
            // Free the pre-fetched bundle (tens of MB) — a dismissed release may sit
            // unused for weeks; clicking UpdateBadge re-downloads on demand.
            fetched.current = null;
            clearPendingUpdate().catch(() => {});
          }}
          disabled={phase === "installing"}
          data-testid="update-later"
        >
          {t("update.later")}
        </button>
      </div>
    </div>
  );
}
