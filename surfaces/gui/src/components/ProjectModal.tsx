import { isComposing } from "../ime";
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  createProject,
  revealProject,
  saveSessionAsProject,
  updateProject,
  type Persona,
} from "../api";
import { chooseFolder } from "../tauri";
import { baseName } from "../paths";
import { fullPersonaName } from "../personaScope";
import type { ProjectInfo } from "../types";
import { BTN_ACCENT, BTN_BORDERED } from "./buttons";
import { Icon } from "./Icon";
import { IconButton } from "./IconButton";

function previewDirName(name: string): string {
  const cleaned = (name || "")
    .replace(/[<>:"/\\|?*\x00-\x1f]/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/^[.\s]+|[.\s]+$/g, "")
    .slice(0, 60);
  return cleaned || "project";
}

function joinPreviewPath(parent: string, child: string): string {
  const sep = parent.includes("\\") ? "\\" : "/";
  const trimmed = parent.replace(/[\\/]+$/, "");
  return trimmed ? `${trimmed}${sep}${child}` : child;
}

export interface ProjectModalProps {
  mode: "create" | "edit" | "save-session";
  defaultParentDir: string;
  personas: Persona[] | null;
  project?: ProjectInfo | null;
  sessionId?: string;
  onClose: () => void;
  onSaved: (project: ProjectInfo) => void;
  onJumpToExisting?: (project: ProjectInfo) => void;
  onOpenMemory?: (project: ProjectInfo) => void;
}

export function ProjectModal({
  mode,
  defaultParentDir,
  personas,
  project,
  sessionId,
  onClose,
  onSaved,
  onJumpToExisting,
  onOpenMemory,
}: ProjectModalProps) {
  const { t } = useTranslation();
  const isEdit = mode === "edit";
  const isSaveSession = mode === "save-session";

  const [name, setName] = useState(project?.name || "");
  const [nameTouched, setNameTouched] = useState(!!project?.name);
  const [folderMode, setFolderMode] = useState<"auto" | "existing">(
    isEdit ? "existing" : "auto",
  );
  const [parentDir, setParentDir] = useState(defaultParentDir);
  const [existingPath, setExistingPath] = useState(project?.path || "");
  const [defaultAgent, setDefaultAgent] = useState(project?.default_agent || "");
  const [instructions, setInstructions] = useState(project?.instructions || "");
  const [showMore, setShowMore] = useState(isEdit);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [duplicate, setDuplicate] = useState<ProjectInfo | null>(null);
  const nameRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    nameRef.current?.focus();
    if (isEdit && nameRef.current) {
      nameRef.current.select();
    }
  }, [isEdit]);

  useEffect(() => {
    if (!parentDir && defaultParentDir) setParentDir(defaultParentDir);
  }, [defaultParentDir, parentDir]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || isComposing(e)) return;
      e.preventDefault();
      onClose();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [onClose]);

  const personaOptions = useMemo(
    () => (personas || []).filter((p) => p.enabled),
    [personas],
  );

  const previewPath = useMemo(() => {
    const base = parentDir || defaultParentDir || "~/OpenWorker/Projects";
    return joinPreviewPath(base, previewDirName(name));
  }, [parentDir, defaultParentDir, name]);

  const pickExistingFolder = async () => {
    setError("");
    setDuplicate(null);
    const picked = await chooseFolder();
    if (!picked) return;
    setExistingPath(picked);
    if (!nameTouched && !name.trim()) {
      const auto = baseName(picked);
      if (auto) {
        setName(auto);
        window.setTimeout(() => nameRef.current?.select(), 0);
      }
    }
  };

  const pickParentDir = async () => {
    const picked = await chooseFolder();
    if (picked) setParentDir(picked);
  };

  const submit = async () => {
    const cleanName = name.trim();
    if (!cleanName) {
      setError(t("project_modal.error_name_required"));
      nameRef.current?.focus();
      return;
    }
    if (folderMode === "existing" && !existingPath.trim()) {
      setError(t("project_modal.error_path_required"));
      return;
    }
    setBusy(true);
    setError("");
    setDuplicate(null);
    try {
      if (isEdit && project) {
        const res = await updateProject(project.project_id, {
          name: cleanName,
          path: existingPath.trim(),
          default_agent: defaultAgent || null,
          instructions: instructions.trim() || null,
        });
        if (!res.ok || !res.project) {
          if (res.code === "duplicate_project" && res.existing) setDuplicate(res.existing);
          setError(res.error || t("project_modal.save_failed"));
          return;
        }
        onSaved(res.project);
        return;
      }

      if (isSaveSession && sessionId) {
        const res = await saveSessionAsProject(sessionId, {
          name: cleanName,
          mode: folderMode,
          ...(folderMode === "auto"
            ? { parent_dir: parentDir.trim() || undefined }
            : { path: existingPath.trim() }),
        });
        if (!res.ok || !res.project) {
          setError(res.error || t("project_modal.save_failed"));
          return;
        }
        onSaved(res.project);
        return;
      }

      const res = await createProject({
        name: cleanName,
        mode: folderMode,
        ...(folderMode === "auto"
          ? { parent_dir: parentDir.trim() || undefined }
          : { path: existingPath.trim() }),
        default_agent: defaultAgent || null,
        instructions: instructions.trim() || null,
      });
      if (!res.ok || !res.project) {
        if (res.code === "duplicate_project" && res.existing) setDuplicate(res.existing);
        setError(res.error || t("project_modal.create_failed"));
        return;
      }
      onSaved(res.project);
    } catch {
      setError(isEdit ? t("project_modal.save_failed") : t("project_modal.create_failed"));
    } finally {
      setBusy(false);
    }
  };

  const title = isEdit
    ? t("project_modal.title_edit")
    : isSaveSession
      ? t("project_modal.title_save_session")
      : t("project_modal.title_create");

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 backdrop-blur-[1px] p-4"
      role="dialog"
      aria-modal="true"
      data-testid="project-modal"
      onClick={(e) => {
        // Keep typed project name/path safe from accidental backdrop clicks; × / Cancel / Esc still close.
        if (
          e.target === e.currentTarget &&
          !busy &&
          !name.trim() &&
          !existingPath.trim()
        ) {
          onClose();
        }
      }}
    >
      <div className="w-full max-w-[480px] rounded-xl2 border border-line bg-panel shadow-2xl p-5">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-[16px] font-semibold text-ink">{title}</h2>
          <IconButton
            icon="x"
            size={16}
            label={t("modal.close")}
            data-testid="project-modal-close"
            onClick={onClose}
          />
        </div>

        <div className="space-y-4">
          <div>
            <label className="block text-[13px] font-medium text-ink mb-1.5" htmlFor="project-name-input">
              {t("project_modal.name_label")}
            </label>
            <input
              ref={nameRef}
              id="project-name-input"
              className="w-full px-3 py-2 rounded-lg border border-line bg-paper text-[13px] text-ink outline-none focus:border-accent"
              placeholder={t("project_modal.name_placeholder")}
              maxLength={60}
              value={name}
              onChange={(e) => {
                setName(e.target.value);
                setNameTouched(true);
              }}
              onKeyDown={(e) => {
                if (isComposing(e)) return;
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void submit();
                }
              }}
              disabled={busy}
            />
          </div>

          {!isEdit ? (
            <div>
              <div className="text-[13px] font-medium text-ink mb-1.5">
                {t("project_modal.folder_label")}
              </div>
              <div className="grid grid-cols-2 gap-1 p-1 rounded-lg border border-line bg-paper mb-2.5">
                <button
                  type="button"
                  data-testid="project-mode-auto"
                  className={
                    "px-2.5 py-1.5 rounded-md text-[12.5px] transition-colors " +
                    (folderMode === "auto"
                      ? "bg-panel text-ink font-medium shadow-sm"
                      : "text-muted hover:text-ink")
                  }
                  onClick={() => {
                    setFolderMode("auto");
                    setError("");
                    setDuplicate(null);
                  }}
                >
                  {t("project_modal.mode_auto")}
                </button>
                <button
                  type="button"
                  data-testid="project-mode-existing"
                  className={
                    "px-2.5 py-1.5 rounded-md text-[12.5px] transition-colors " +
                    (folderMode === "existing"
                      ? "bg-panel text-ink font-medium shadow-sm"
                      : "text-muted hover:text-ink")
                  }
                  onClick={() => {
                    setFolderMode("existing");
                    setError("");
                    setDuplicate(null);
                  }}
                >
                  {t("project_modal.mode_existing")}
                </button>
              </div>

              {folderMode === "auto" ? (
                <div className="rounded-lg border border-line bg-paper/70 px-3 py-2 text-[12px] text-muted">
                  <div className="flex items-center gap-2">
                    <Icon name="folder" size={13} className="shrink-0 text-faint" />
                    <span className="flex-1 min-w-0 font-mono truncate" title={previewPath}>
                      {previewPath}
                    </span>
                    <button
                      type="button"
                      className="text-accent hover:underline shrink-0"
                      onClick={() => void pickParentDir()}
                    >
                      {t("project_modal.change_location")}
                    </button>
                  </div>
                </div>
              ) : (
                <div className="flex items-center gap-2">
                  <input
                    className="flex-1 min-w-0 px-3 py-2 rounded-lg border border-line bg-paper text-[12.5px] font-mono text-ink outline-none focus:border-accent"
                    placeholder={t("project_modal.path_placeholder")}
                    value={existingPath}
                    onChange={(e) => setExistingPath(e.target.value)}
                    disabled={busy}
                  />
                  <button
                    type="button"
                    className={BTN_BORDERED}
                    onClick={() => void pickExistingFolder()}
                    disabled={busy}
                  >
                    {t("folder_gate.browse")}
                  </button>
                </div>
              )}
            </div>
          ) : (
            <div>
              <div className="text-[13px] font-medium text-ink mb-1.5">
                {t("project_modal.folder_label")}
              </div>
              <div className="flex items-center gap-2">
                <input
                  className="flex-1 min-w-0 px-3 py-2 rounded-lg border border-line bg-paper text-[12px] font-mono text-ink outline-none focus:border-accent"
                  value={existingPath}
                  onChange={(e) => setExistingPath(e.target.value)}
                  disabled={busy}
                />
                <button
                  type="button"
                  className={BTN_BORDERED}
                  onClick={() => void pickExistingFolder()}
                  disabled={busy}
                >
                  {t("project_modal.rebind_folder")}
                </button>
                {project?.exists && (
                  <button
                    type="button"
                    className={BTN_BORDERED}
                    onClick={() => project && void revealProject(project.project_id)}
                  >
                    {t("project_modal.open_folder")}
                  </button>
                )}
              </div>
              <p className="mt-1 text-[11.5px] text-faint">{t("project_modal.rename_decoupled_hint")}</p>
            </div>
          )}

          {!isSaveSession && (
            <div className="pt-1">
              {!isEdit && (
                <button
                  type="button"
                  className="inline-flex items-center gap-1.5 text-[12.5px] text-muted hover:text-ink"
                  onClick={() => setShowMore((v) => !v)}
                >
                  <Icon name={showMore ? "chevronDown" : "chevronRight"} size={13} />
                  {t("project_modal.more_options")}
                </button>
              )}

              {showMore && (
                <div className={`space-y-3 ${isEdit ? "" : "mt-3"}`}>
                  <div>
                    <label className="block text-[13px] font-medium text-ink mb-1" htmlFor="project-default-agent">
                      {t("project_modal.default_agent_label")}
                    </label>
                    <select
                      id="project-default-agent"
                      className="w-full px-3 py-2 rounded-lg border border-line bg-paper text-[13px] text-ink outline-none focus:border-accent"
                      value={defaultAgent}
                      onChange={(e) => setDefaultAgent(e.target.value)}
                      disabled={busy}
                    >
                      <option value="">{t("project_modal.default_agent_follow")}</option>
                      {personaOptions.map((p) => (
                        <option key={p.id} value={p.id}>
                          {fullPersonaName(p.name, p.id)}
                        </option>
                      ))}
                    </select>
                  </div>

                  <div>
                    <label className="block text-[13px] font-medium text-ink mb-1" htmlFor="project-instructions">
                      {t("project_modal.instructions_label")}
                    </label>
                    <textarea
                      id="project-instructions"
                      className="w-full min-h-[88px] px-3 py-2 rounded-lg border border-line bg-paper text-[13px] text-ink outline-none focus:border-accent resize-y"
                      placeholder={t("project_modal.instructions_placeholder")}
                      value={instructions}
                      onChange={(e) => setInstructions(e.target.value)}
                      disabled={busy}
                    />
                  </div>

                  {isEdit && project && onOpenMemory && (
                    <button
                      type="button"
                      className="inline-flex items-center gap-1.5 text-[12.5px] text-accent hover:underline"
                      onClick={() => {
                        onClose();
                        onOpenMemory(project);
                      }}
                    >
                      <Icon name="sliders" size={13} />
                      {t("project_modal.view_memory")}
                    </button>
                  )}
                </div>
              )}
            </div>
          )}

          {error && (
            <div className="rounded-lg border border-red-300/60 bg-red-500/5 px-3 py-2 text-[12.5px] text-danger flex items-center justify-between gap-2">
              <span>{error}</span>
              {duplicate && onJumpToExisting && (
                <button
                  type="button"
                  className="text-accent font-medium hover:underline shrink-0"
                  onClick={() => onJumpToExisting(duplicate)}
                >
                  {t("project_modal.open_existing")}
                </button>
              )}
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 mt-5 pt-3 border-t border-line">
          <button
            type="button"
            className={BTN_BORDERED}
            data-testid="project-modal-cancel"
            onClick={onClose}
            disabled={busy}
          >
            {t("folder_gate.cancel")}
          </button>
          <button
            type="button"
            className={BTN_ACCENT}
            data-testid="project-modal-submit"
            onClick={() => void submit()}
            disabled={busy || !name.trim()}
          >
            {isEdit
              ? t("project_modal.submit_save")
              : isSaveSession
                ? t("project_modal.submit_save_session")
                : t("project_modal.submit_create")}
          </button>
        </div>
      </div>
    </div>
  );
}
