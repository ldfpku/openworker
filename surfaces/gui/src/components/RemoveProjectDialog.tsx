import { isComposing } from "../ime";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ProjectInfo } from "../types";
import { BTN_BORDERED } from "./buttons";
import { Icon } from "./Icon";
import { IconButton } from "./IconButton";

export function RemoveProjectDialog({
  project,
  sessionCount,
  onCancel,
  onConfirm,
}: {
  project: ProjectInfo;
  sessionCount: number;
  onCancel: () => void;
  onConfirm: (deleteSessions: boolean) => void | Promise<void>;
}) {
  const { t } = useTranslation();
  const [deleteSessions, setDeleteSessions] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || isComposing(e)) return;
      e.preventDefault();
      if (!busy) onCancel();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [busy, onCancel]);

  const confirm = async () => {
    setBusy(true);
    try {
      await onConfirm(deleteSessions);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 backdrop-blur-[1px] p-4"
      role="alertdialog"
      aria-modal="true"
      data-testid="remove-project-dialog"
      onClick={(e) => {
        if (e.target === e.currentTarget && !busy) onCancel();
      }}
    >
      <div className="w-full max-w-[440px] rounded-xl2 border border-line bg-panel shadow-2xl p-5">
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-[16px] font-semibold text-ink">
            {t("remove_project.title", { name: project.name })}
          </h2>
          <IconButton icon="x" size={16} label={t("modal.close")} onClick={onCancel} />
        </div>

        <div className="rounded-lg border border-line bg-paper px-3 py-2.5 text-[12.5px] text-ink leading-relaxed mb-4 flex items-start gap-2">
          <Icon name="folder" size={15} className="shrink-0 text-accent mt-0.5" />
          <div>
            <div>{t("remove_project.disk_safe_note")}</div>
            <div className="mt-1 font-mono text-[11.5px] text-muted break-all">{project.path}</div>
          </div>
        </div>

        <div className="space-y-2 mb-5">
          <label className="flex items-start gap-2.5 rounded-lg border border-line px-3 py-2.5 cursor-pointer hover:bg-paper">
            <input
              type="radio"
              className="mt-0.5 accent-[var(--accent)]"
              name="remove-project-mode"
              checked={!deleteSessions}
              onChange={() => setDeleteSessions(false)}
            />
            <span className="text-[13px] text-ink">{t("remove_project.keep_sessions")}</span>
          </label>
          <label className="flex items-start gap-2.5 rounded-lg border border-line px-3 py-2.5 cursor-pointer hover:bg-paper">
            <input
              type="radio"
              className="mt-0.5 accent-[var(--accent)]"
              name="remove-project-mode"
              data-testid="remove-project-delete-sessions"
              checked={deleteSessions}
              onChange={() => setDeleteSessions(true)}
            />
            <span className="text-[13px] text-danger">
              {t("remove_project.delete_sessions", { count: sessionCount })}
            </span>
          </label>
        </div>

        <div className="flex items-center justify-end gap-2">
          <button type="button" className={BTN_BORDERED} onClick={onCancel} disabled={busy}>
            {t("folder_gate.cancel")}
          </button>
          <button
            type="button"
            data-testid="remove-project-confirm"
            className="px-3.5 py-1.5 rounded-lg text-[13px] font-medium bg-danger text-white hover:opacity-90 disabled:opacity-50"
            onClick={() => void confirm()}
            disabled={busy}
          >
            {t("remove_project.confirm")}
          </button>
        </div>
      </div>
    </div>
  );
}
