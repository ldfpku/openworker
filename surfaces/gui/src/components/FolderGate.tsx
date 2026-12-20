import { isComposing } from "../ime";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { getRecentWorkspaces, openWorkspace, type RecentWorkspace } from "../api";
import { chooseFolder } from "../tauri";
import { BTN_ACCENT, BTN_BORDERED } from "./buttons";
import { IconButton } from "./IconButton";

interface Props {
  onChoose: (path: string, branch?: string | null) => void;
  onCancel?: () => void;
  create?: boolean; // "New project" mode: create the folder if missing
}

export function FolderGate({ onChoose, onCancel, create }: Props) {
  const { t } = useTranslation();
  const titleId = useId();
  const [recents, setRecents] = useState<RecentWorkspace[]>([]);
  const [path, setPath] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [picking, setPicking] = useState(false);

  const mountedRef = useRef(true);
  const opGenRef = useRef(0);
  const pickingRef = useRef(false);
  const pressedOriginRef = useRef<"inside" | "outside" | null>(null);
  const previousFocusRef = useRef<HTMLElement | null>(
    typeof document !== "undefined" ? (document.activeElement as HTMLElement | null) : null,
  );

  useEffect(() => {
    mountedRef.current = true;
    let active = true;
    getRecentWorkspaces()
      .then((list) => {
        if (active && mountedRef.current) setRecents(list);
      })
      .catch(() => {});
    return () => {
      active = false;
      mountedRef.current = false;
    };
  }, []);

  const cancel = useCallback(() => {
    if (!onCancel) return;
    opGenRef.current += 1;
    const prev = previousFocusRef.current;
    onCancel();
    queueMicrotask(() => {
      if (prev && prev.isConnected && typeof prev.focus === "function") {
        prev.focus();
      }
    });
  }, [onCancel]);

  useEffect(() => {
    if (!onCancel) return;
    // Capture phase intercepts Escape before earlier-mounted window bubble listeners
    // (such as Composer's active dictation cancel handler) while still letting IME
    // composition cancel its candidate popup first.
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      if (isComposing(e) || pickingRef.current) return;
      e.preventDefault();
      e.stopPropagation();
      cancel();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [onCancel, cancel]);

  const open = async (p: string, doCreate = false) => {
    const trimmed = p.trim();
    if (!trimmed || busy || pickingRef.current) return;
    const gen = ++opGenRef.current;
    setBusy(true);
    setError("");
    try {
      const res = await openWorkspace(trimmed, doCreate);
      if (!mountedRef.current || gen !== opGenRef.current) return;
      if (res.ok) onChoose(res.path, res.git_branch);
      else setError(res.error || t("folder_gate.open_error"));
    } catch {
      if (!mountedRef.current || gen !== opGenRef.current) return;
      setError(t("folder_gate.open_error"));
    } finally {
      if (mountedRef.current && gen === opGenRef.current) {
        setBusy(false);
      }
    }
  };

  const browse = async () => {
    if (busy || pickingRef.current) return;
    const gen = ++opGenRef.current;
    pickingRef.current = true;
    setPicking(true);
    let picked: string | null = null;
    try {
      picked = await chooseFolder();
    } catch {
      picked = null;
    } finally {
      pickingRef.current = false;
      if (mountedRef.current) setPicking(false);
    }
    if (!mountedRef.current || gen !== opGenRef.current) return;
    if (picked) {
      setPath(picked);
      await open(picked, create); // a picked folder already exists; create flag is harmless
    }
  };

  return (
    <div
      className="gate-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      data-testid="folder-gate-dialog"
      onPointerDown={(e) => {
        pressedOriginRef.current = e.target === e.currentTarget ? "outside" : "inside";
      }}
      onMouseDown={(e) => {
        if (pressedOriginRef.current === null) {
          pressedOriginRef.current = e.target === e.currentTarget ? "outside" : "inside";
        }
      }}
      onPointerUp={(e) => {
        if (e.target !== e.currentTarget) {
          pressedOriginRef.current = "inside";
        }
      }}
      onMouseUp={(e) => {
        if (e.target !== e.currentTarget) {
          pressedOriginRef.current = "inside";
        }
      }}
      onClick={(e) => {
        const origin = pressedOriginRef.current;
        pressedOriginRef.current = null;
        if (!onCancel || origin === "inside" || e.target !== e.currentTarget) return;
        // Keep typed/pasted paths safe from accidental outside clicks; explicit × / Cancel / Esc still close.
        if (path.trim().length > 0 || busy || pickingRef.current) return;
        cancel();
      }}
    >
      <div className="gate">
        <div className="flex items-center justify-between">
          <div className="gate-mark">✦</div>
          {onCancel && (
            <IconButton
              icon="x"
              size={16}
              label={t("modal.close")}
              data-testid="folder-gate-close"
              onClick={cancel}
            />
          )}
        </div>
        <h2 id={titleId}>{create ? t("sidebar.new_project") : t("folder_gate.choose_folder")}</h2>
        <p className="gate-sub">
          {create
            ? t("folder_gate.create_sub")
            : t("folder_gate.choose_sub")}
        </p>

        <div className="gate-input">
          <input
            placeholder={t("folder_gate.path_placeholder")}
            value={path}
            onChange={(e) => setPath(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && !isComposing(e) && void open(path, create)}
            disabled={busy || picking}
            autoFocus
          />
          <button
            type="button"
            className={BTN_BORDERED}
            onClick={() => void browse()}
            disabled={busy || picking}
            title={t("folder_gate.pick_folder")}
          >
            {t("folder_gate.browse")}
          </button>
          <button
            type="button"
            className={BTN_ACCENT}
            onClick={() => void open(path, create)}
            disabled={!path.trim() || busy || picking}
          >
            {create ? t("folder_gate.create") : t("folder_gate.open")}
          </button>
        </div>
        {error && <div className="gate-error">{error}</div>}

        {recents.length > 0 && (
          <>
            <div className="gate-label">{t("sidebar.recent")}</div>
            <div className="gate-recents">
              {recents.map((w) => (
                <button
                  type="button"
                  className="gate-recent"
                  key={w.path}
                  onClick={() => void open(w.path)}
                  disabled={busy || picking}
                  title={w.path}
                >
                  <span className="folder">📁 {w.name}</span>
                  <span className="dim">{w.path}</span>
                </button>
              ))}
            </div>
          </>
        )}

        {onCancel && (
          <div className="gate-foot justify-end">
            <button
              type="button"
              className={BTN_BORDERED}
              data-testid="folder-gate-cancel"
              onClick={cancel}
            >
              {t("folder_gate.cancel")}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
