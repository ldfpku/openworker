import { isComposing } from "../ime";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { Persona } from "../api";
import type { ProjectInfo, SessionInfo } from "../types";
import { isProjectScoped, shortPersonaName } from "../personaScope";
import { Icon } from "./Icon";
import { baseName } from "../paths";
import { sessionDisplayTitle } from "../sessionTitle";

// Command-palette search (Codex-style): clicking Search opens this overlay over the whole app
// rather than filtering the sidebar in place (which made the grouped list collapse). It searches
// ALL sessions, split into Pinned + Recent + Archived, filters as you type, and supports ↑/↓ +
// Enter + ⌘1–9. Archived conversations are included (last, under their own heading): search
// is where people go when they cannot find something, and "I archived it" is the usual reason.

const byRecent = (a: SessionInfo, b: SessionInfo) =>
  (b.updated_at || "").localeCompare(a.updated_at || "");

export function SearchModal({
  sessions,
  personas,
  projects,
  onSelect,
  onClose,
}: {
  sessions: SessionInfo[];
  personas?: Persona[];
  projects?: ProjectInfo[];
  onSelect: (id: string, workspace: string, agent: string, projectId?: string | null) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  const personaOf = (id: string) => personas?.find((p) => p.id === id);
  const projectById = new Map((projects || []).map((p) => [p.project_id, p]));
  const tagFor = (s: SessionInfo) => {
    if (s.project_id) {
      const proj = projectById.get(s.project_id);
      if (proj) return proj.name;
    }
    return s.workspace && isProjectScoped(personaOf(s.agent))
      ? baseName(s.workspace)
      : shortPersonaName(personaOf(s.agent)?.name, s.agent);
  };

  const q = query.trim().toLowerCase();
  const real = sessions.filter((s) => !s.session_id.startsWith("__"));
  const match = (s: SessionInfo) =>
    !q ||
    (s.title || s.session_id).toLowerCase().includes(q) ||
    tagFor(s).toLowerCase().includes(q);

  const filtered = real.filter(match);
  const pinned = filtered.filter((s) => s.pinned && !s.archived).sort(byRecent);
  const recent = filtered.filter((s) => !s.pinned && !s.archived).sort(byRecent);
  const archived = filtered.filter((s) => s.archived).sort(byRecent);
  const ordered = [...pinned, ...recent, ...archived]; // flat order drives keyboard nav + ⌘N

  // Reset the highlight whenever the result set changes.
  useEffect(() => {
    setActive(0);
  }, [q]);

  const choose = (s?: SessionInfo) => {
    const target = s || ordered[active];
    if (!target) return;
    if (target.project_id) {
      onSelect(target.session_id, target.workspace, target.agent, target.project_id);
    } else {
      onSelect(target.session_id, target.workspace, target.agent);
    }
    onClose();
  };

  const onKey = (e: React.KeyboardEvent) => {
    // Escape / the arrows / Enter all drive the IME's candidate list while it is up.
    if (isComposing(e)) return;
    if (e.key === "Escape") {
      e.preventDefault();
      onClose();
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      setActive((i) => Math.min(i + 1, ordered.length - 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActive((i) => Math.max(i - 1, 0));
    } else if (e.key === "Enter") {
      e.preventDefault();
      choose();
    } else if ((e.metaKey || e.ctrlKey) && e.key >= "1" && e.key <= "9") {
      const idx = Number(e.key) - 1;
      if (ordered[idx]) {
        e.preventDefault();
        choose(ordered[idx]);
      }
    }
  };

  const row = (s: SessionInfo, idx: number) => {
    const isActive = idx === active;
    return (
      <button
        key={s.session_id}
        className={
          "w-full flex items-center gap-3 px-3 py-2 rounded-lg text-left " +
          (isActive ? "bg-accentSoft" : "hover:bg-paper")
        }
        onMouseEnter={() => setActive(idx)}
        onClick={() => choose(s)}
      >
        <span className="min-w-0 flex-1 truncate text-[13px] text-ink">
          {sessionDisplayTitle(s)}
        </span>
        <span className="text-[12px] text-faint shrink-0">{tagFor(s)}</span>
        {idx < 9 && (
          <kbd className="text-[11px] text-faint bg-paper border border-line rounded px-1.5 py-0.5 shrink-0 font-sans">
            ⌘{idx + 1}
          </kbd>
        )}
      </button>
    );
  };

  return (
    <div className="fixed inset-0 z-50" onKeyDown={onKey}>
      <div className="absolute inset-0 bg-black/30 backdrop-blur-[1px]" onClick={onClose} />
      <div className="absolute left-1/2 top-[14vh] -translate-x-1/2 w-[640px] max-w-[92vw] rounded-xl2 border border-line bg-panel shadow-2xl overflow-hidden">
        <div className="px-4 pt-3.5 pb-2.5 border-b border-line flex items-center gap-2.5">
          <Icon name="search" size={16} className="text-faint shrink-0" />
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={t("search.placeholder")}
            className="flex-1 bg-transparent outline-none text-[14px] text-ink placeholder:text-faint"
          />
          <kbd className="text-[11px] text-faint bg-paper border border-line rounded px-1.5 py-0.5 font-sans">
            Esc
          </kbd>
        </div>
        <div className="max-h-[52vh] overflow-y-auto hairline-scroll py-2">
          {ordered.length === 0 ? (
            <div className="px-4 py-8 text-center text-[13px] text-faint">{t("search.no_results")}</div>
          ) : (
            <>
              {pinned.length > 0 && (
                <div className="px-2">
                  <div className="px-2 py-1 text-[11px] uppercase tracking-[0.05em] text-faint font-semibold">
                    {t("search.pinned")}
                  </div>
                  {pinned.map((s, i) => row(s, i))}
                </div>
              )}
              {recent.length > 0 && (
                <div className="px-2 mt-1">
                  <div className="px-2 py-1 text-[11px] uppercase tracking-[0.05em] text-faint font-semibold">
                    {t("search.recent")}
                  </div>
                  {recent.map((s, i) => row(s, pinned.length + i))}
                </div>
              )}
              {archived.length > 0 && (
                <div className="px-2 mt-1" data-testid="search-archived">
                  <div className="px-2 py-1 text-[11px] uppercase tracking-[0.05em] text-faint font-semibold">
                    {t("search.archived")}
                  </div>
                  {archived.map((s, i) => row(s, pinned.length + recent.length + i))}
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
