import { useEffect, useState } from "react";

declare const __APP_VERSION__: string;
declare const __RELEASE_NOTES__: Record<string, string>;

export const SEEN_RELEASE_NOTES_KEY = "coworker:seen-release-notes:v1";

/** Strip redundant leading H1 (`# smjworker 1.3.2`) and legacy bare-version placeholders
 * so upgrade dialogs and Settings display only meaningful Markdown release highlights. */
export function cleanReleaseNotes(notes: string | undefined): string {
  const trimmed = (notes || "").trim();
  if (!trimmed) return "";
  const body = trimmed.replace(/^#\s+[^\r\n]+(?:\r?\n)+/, "").trim();
  if (!body) return "";
  if (/^(?:smjworker|openworker)\s+v?\d+\.\d+\.\d+$/i.test(body)) return "";
  return body;
}

export function currentAppVersion(): string {
  const injected = (globalThis as any).__OCW_APP_VERSION__;
  if (typeof injected === "string" && injected.trim()) return injected.trim();
  return typeof __APP_VERSION__ === "string" ? __APP_VERSION__.trim() : "";
}

export function bundledReleaseNotesMap(): Record<string, string> {
  const override = (globalThis as any).__OCW_RELEASE_NOTES__;
  if (override && typeof override === "object") return override as Record<string, string>;
  return typeof __RELEASE_NOTES__ === "object" && __RELEASE_NOTES__ ? __RELEASE_NOTES__ : {};
}

function parseSemver(v: string): [number, number, number] {
  const parts = v.replace(/^v/i, "").split(".").map((n) => parseInt(n, 10) || 0);
  return [parts[0] || 0, parts[1] || 0, parts[2] || 0];
}

function compareSemverDesc(a: string, b: string): number {
  const pa = parseSemver(a);
  const pb = parseSemver(b);
  for (let i = 0; i < 3; i += 1) {
    if (pa[i] !== pb[i]) return pb[i] - pa[i];
  }
  return 0;
}

export function getBundledReleaseNotes(version?: string): string {
  const v = (version ?? currentAppVersion()).replace(/^v/i, "");
  if (!v) return "";
  const map = bundledReleaseNotesMap();
  return cleanReleaseNotes(map[v]);
}

export function getOrderedBundledReleases(): { version: string; notes: string }[] {
  const map = bundledReleaseNotesMap();
  return Object.keys(map)
    .sort(compareSemverDesc)
    .map((version) => ({ version, notes: cleanReleaseNotes(map[version]) }))
    .filter((entry) => Boolean(entry.notes));
}

export function hasUnseenCurrentReleaseNotes(): boolean {
  const ver = currentAppVersion();
  if (!ver) return false;
  if (!getBundledReleaseNotes(ver)) return false;
  try {
    return localStorage.getItem(SEEN_RELEASE_NOTES_KEY) !== ver;
  } catch {
    return false;
  }
}

export function markCurrentReleaseNotesSeen(): void {
  const ver = currentAppVersion();
  if (!ver) return;
  try {
    localStorage.setItem(SEEN_RELEASE_NOTES_KEY, ver);
  } catch {
    /* localStorage may be unavailable; ignore quietly */
  }
}

export type ReleaseNotesModalMode = "updated" | "manual";

type ModalState = { open: boolean; mode: ReleaseNotesModalMode };

let modalState: ModalState = { open: false, mode: "manual" };
const modalListeners = new Set<() => void>();

function emitModal(next: ModalState) {
  modalState = next;
  modalListeners.forEach((fn) => fn());
}

export function openReleaseNotesModal(mode: ReleaseNotesModalMode = "manual"): void {
  emitModal({ open: true, mode });
}

export function closeReleaseNotesModal(): void {
  markCurrentReleaseNotesSeen();
  emitModal({ open: false, mode: modalState.mode });
}

export function useReleaseNotesModalState(): ModalState {
  const [state, setState] = useState<ModalState>(() => modalState);
  useEffect(() => {
    const sync = () => setState(modalState);
    modalListeners.add(sync);
    sync();
    return () => {
      modalListeners.delete(sync);
    };
  }, []);
  return state;
}
