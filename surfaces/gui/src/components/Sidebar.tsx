import { isComposing } from "../ime";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
declare const __APP_VERSION__: string;
const APP_VERSION = typeof __APP_VERSION__ === "string" ? __APP_VERSION__ : "";
import { useTranslation } from "react-i18next";
import { formatRelative } from "../relTime";
import {
  announceCloudChanged,
  AUTOMATIONS_CHANGED,
  CLOUD_CHANGED,
  cloudLogin,
  cloudLogout,
  getAutomations,
  getCloudStatus,
  getPersonas,
  getSettings,
  INBOX_UNLOCK,
  PERSONAS_CHANGED,
  waitForCloudSignIn,
  type Automation,
  type CloudStatus,
  type Persona,
} from "../api";
import type { ProjectInfo, SessionInfo } from "../types";
import { UpdateBadge, openReleaseNotesModal } from "./UpdateBanner";
import { getBundledReleaseNotes } from "../releaseNotes";
import { shortPersonaName } from "../personaScope";
import { BASELINE_PERSONA } from "../personaLifecycle";
import { rawSessionTitle, sessionDisplayTitle } from "../sessionTitle";
import { ConnectorIcon } from "../connectors/ConnectorIcon";
import { Icon, type IconName } from "./Icon";
import { IconButton } from "./IconButton";
import { SearchModal } from "./SearchModal";

function IssueRing({ n }: { n: number }) {
  const { t } = useTranslation();
  if (!n) return null;
  return (
    <span
      className="w-1.5 h-1.5 rounded-full border border-warnInk shrink-0"
      title={t("steps.issues.unseen", { count: n })}
      data-testid="issue-ring"
    />
  );
}

function AttnBadge({ n }: { n: number }) {
  const { t } = useTranslation();
  if (!n) return null;
  return (
    <span
      className="text-[11px] font-semibold text-ink bg-faint/30 rounded-full px-1.5 leading-[15px] shrink-0"
      title={t("sidebar.awaiting_attention", { n })}
    >
      {n > 99 ? "99+" : n}
    </span>
  );
}

function UnseenBadge({ n, failed }: { n: number; failed?: boolean }) {
  const { t } = useTranslation();
  if (!n) return null;
  return (
    <span
      className="text-[11px] font-semibold text-ink bg-faint/30 rounded-full px-1.5 leading-[15px] shrink-0"
      title={failed ? t("sidebar.unseen_failed", { count: n }) : t("sidebar.unseen_new", { count: n })}
    >
      {n > 99 ? "99+" : n}
    </span>
  );
}

function LiveDot({ state }: { state?: "working" | "sleeping" | "idle" }) {
  const { t } = useTranslation();
  if (state !== "working" && state !== "sleeping") return null;
  return state === "working" ? (
    <span className="w-1.5 h-1.5 rounded-full bg-accent animate-pulse shrink-0" title={t("sidebar.status_working")} />
  ) : (
    <span
      className="w-1.5 h-1.5 rounded-full bg-faint/60 shrink-0"
      title={t("sidebar.status_sleeping")}
    />
  );
}

function OriginIcon({ s }: { s: SessionInfo }) {
  const { t } = useTranslation();
  if (s.origin !== "slack") return null;
  return (
    <ConnectorIcon
      connector={{ logo: "slack", brand_color: "#611f69" }}
      size={12}
      title={s.origin_label || t("sidebar.from_slack")}
    />
  );
}

function ConnectorDot({ subs }: { subs?: string[] }) {
  if (!subs || subs.length === 0) return null;
  return (
    <span
      className="w-1.5 h-1.5 rounded-full bg-faint shrink-0"
      data-brand={subs[0]}
      title={subs.join(", ")}
    />
  );
}

interface Props {
  agent: string;
  workspace: string;
  activeProjectId?: string | null;
  sessions: SessionInfo[];
  projects: ProjectInfo[];
  activeSession: string;
  onNewSession: (agent?: string) => void;
  onNewSessionInProject: (project: ProjectInfo) => void;
  onSelectSession: (id: string, workspace: string, agent: string, projectId?: string | null) => void;
  onNewProject: () => void;
  onRenameProject: (projectId: string, name: string) => void;
  onEditProject: (project: ProjectInfo) => void;
  onTogglePinProject: (projectId: string, pinned: boolean) => void;
  onArchiveProject: (projectId: string, archived: boolean) => void;
  onRequestRemoveProject: (project: ProjectInfo) => void;
  onRevealProject: (projectId: string) => void;
  onMoveSessionToProject: (sessionId: string, projectId: string | null) => void;
  onRenameSession: (id: string, title: string) => void;
  onDeleteSession: (id: string) => void;
  onArchiveSession: (id: string, archived: boolean) => void;
  onTogglePin: (id: string, pinned: boolean) => void;
  onManage: () => void;
  onOpenScheduled: () => void;
  onOpenAutomation: (id: string) => void;
  onOpenIntegrations: () => void;
  onOpenAudit: () => void;
  onOpenInbox: () => void;
  onOpenLibrary: () => void;
  onOpenHelp: () => void;
  onStartTour: () => void;
  scheduledActive: boolean;
  integrationsActive: boolean;
  auditActive: boolean;
  inboxActive: boolean;
  libraryActive: boolean;
  helpActive: boolean;
  collapsed?: boolean;
  onCollapse?: () => void;
  onPeekLeave?: () => void;
}

const EXPANDED_STORAGE_KEY = "ocw:project-collapsed";

function loadCollapsedSet(): Set<string> {
  try {
    const raw = localStorage.getItem(EXPANDED_STORAGE_KEY);
    if (!raw) return new Set();
    const arr = JSON.parse(raw);
    return Array.isArray(arr) ? new Set(arr.filter((x) => typeof x === "string")) : new Set();
  } catch {
    return new Set();
  }
}

function saveCollapsedSet(set: Set<string>) {
  try {
    localStorage.setItem(EXPANDED_STORAGE_KEY, JSON.stringify([...set]));
  } catch {
    /* ignore storage errors */
  }
}

export function Sidebar(props: Props) {
  const { t } = useTranslation();
  const [searchModalOpen, setSearchModalOpen] = useState(false);
  const [appMenuOpen, setAppMenuOpen] = useState(false);
  const [cloud, setCloud] = useState<CloudStatus | null>(null);
  const [inboxUnlocked, setInboxUnlocked] = useState(() => {
    try {
      return typeof localStorage !== "undefined" && localStorage?.getItem("ocw:inbox-unlocked") === "1";
    } catch {
      return false;
    }
  });
  const refreshCloud = () => getCloudStatus().then(setCloud).catch(() => {});
  useEffect(() => {
    refreshCloud();
    const onFocus = () => refreshCloud();
    window.addEventListener("focus", onFocus);
    window.addEventListener(CLOUD_CHANGED, onFocus);
    const unlock = () => {
      try {
        if (typeof localStorage !== "undefined") localStorage?.setItem("ocw:inbox-unlocked", "1");
      } catch {
        /* ignore */
      }
      setInboxUnlocked(true);
    };
    window.addEventListener(INBOX_UNLOCK, unlock);
    return () => {
      window.removeEventListener("focus", onFocus);
      window.removeEventListener(CLOUD_CHANGED, onFocus);
      window.removeEventListener(INBOX_UNLOCK, unlock);
    };
  }, []);

  const [automations, setAutomations] = useState<Automation[]>([]);
  useEffect(() => {
    const load = () => getAutomations().then(setAutomations).catch(() => {});
    load();
    const timer = setInterval(load, 15_000);
    window.addEventListener(AUTOMATIONS_CHANGED, load);
    return () => {
      clearInterval(timer);
      window.removeEventListener(AUTOMATIONS_CHANGED, load);
    };
  }, []);

  // Session inline rename & kebab menu
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editValue, setEditValue] = useState("");
  const [confirmDelId, setConfirmDelId] = useState<string | null>(null);
  const [movePickerOpen, setMovePickerOpen] = useState(false);
  const [moveQuery, setMoveQuery] = useState("");
  const [rowMenu, setRowMenu] = useState<{
    id: string;
    top: number;
    left: number;
    anchor: HTMLElement;
  } | null>(null);
  const closeRowMenu = () => {
    setRowMenu(null);
    setConfirmDelId(null);
    setMovePickerOpen(false);
    setMoveQuery("");
  };
  const openRowMenu = (id: string, anchor: HTMLElement) => {
    const r = anchor.getBoundingClientRect();
    const MENU_W = 196;
    const MENU_H = 220;
    setConfirmDelId(null);
    setMovePickerOpen(false);
    setMoveQuery("");
    setRowMenu({
      id,
      top: r.bottom + 4 + MENU_H > window.innerHeight ? Math.max(8, r.top - MENU_H) : r.bottom + 4,
      left: Math.max(8, Math.min(window.innerWidth - MENU_W - 8, r.right - MENU_W)),
      anchor,
    });
  };

  // Project inline rename & kebab menu
  const [editingProjectId, setEditingProjectId] = useState<string | null>(null);
  const [editProjectValue, setEditProjectValue] = useState("");
  const [projMenu, setProjMenu] = useState<{
    id: string;
    top: number;
    left: number;
    anchor: HTMLElement;
  } | null>(null);
  const closeProjMenu = () => setProjMenu(null);
  const openProjMenu = (id: string, anchor: HTMLElement) => {
    const r = anchor.getBoundingClientRect();
    const MENU_W = 188;
    const MENU_H = 260;
    setProjMenu({
      id,
      top: r.bottom + 4 + MENU_H > window.innerHeight ? Math.max(8, r.top - MENU_H) : r.bottom + 4,
      left: Math.max(8, Math.min(window.innerWidth - MENU_W - 8, r.right - MENU_W)),
      anchor,
    });
  };

  const [showArchived, setShowArchived] = useState(false);
  const [expandedArchivedProj, setExpandedArchivedProj] = useState<Set<string>>(new Set());
  const [justArchived, setJustArchived] = useState<{ id: string; title: string } | null>(null);
  const archivedBandRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!justArchived) return;
    const timer = window.setTimeout(() => setJustArchived(null), 8000);
    return () => window.clearTimeout(timer);
  }, [justArchived]);
  const justArchivedListed =
    !!justArchived && props.sessions.some((s) => s.session_id === justArchived.id && s.archived);
  useEffect(() => {
    if (justArchivedListed) archivedBandRef.current?.scrollIntoView?.({ block: "nearest" });
  }, [justArchivedListed]);

  const [personas, setPersonas] = useState<Persona[] | null>(null);
  useEffect(() => {
    const load = () =>
      getPersonas()
        .then(setPersonas)
        .catch(() => setPersonas(null));
    load();
    window.addEventListener(PERSONAS_CHANGED, load);
    return () => window.removeEventListener(PERSONAS_CHANGED, load);
  }, []);
  const personaOf = (id: string) => personas?.find((p) => p.id === id);

  const [peek, setPeek] = useState(5);
  useEffect(() => {
    getSettings()
      .then((s) => {
        if (s.sessions_peek) setPeek(s.sessions_peek);
      })
      .catch(() => {});
  }, []);

  const RECENT_PEEK = 5;
  const [recentExpanded, setRecentExpanded] = useState(false);
  const [filterMenuOpen, setFilterMenuOpen] = useState(false);
  useEffect(() => {
    if (!rowMenu && !projMenu && !filterMenuOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !isComposing(e)) {
        closeRowMenu();
        closeProjMenu();
        setFilterMenuOpen(false);
      }
    };
    const onScroll = (e: Event) => {
      const target = e.target;
      if (
        rowMenu &&
        (target === document || (target instanceof Node && target.contains(rowMenu.anchor)))
      ) {
        closeRowMenu();
      }
      if (
        projMenu &&
        (target === document || (target instanceof Node && target.contains(projMenu.anchor)))
      ) {
        closeProjMenu();
      }
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("scroll", onScroll, true);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("scroll", onScroll, true);
    };
  }, [rowMenu, projMenu, filterMenuOpen]);
  const [filterPersonas, setFilterPersonas] = useState<Set<string>>(new Set());
  const toggleFilterPersona = (id: string) =>
    setFilterPersonas((prev) => {
      const next = new Set(prev);
      next.has(id) ? next.delete(id) : next.add(id);
      return next;
    });
  const personaVisible = (agent: string) =>
    filterPersonas.size === 0 || filterPersonas.has(agent);

  // Project expand/collapse state (persisted across reloads)
  const [collapsedProjects, setCollapsedProjects] = useState<Set<string>>(loadCollapsedSet);
  const [projShowAll, setProjShowAll] = useState<Set<string>>(new Set());
  const toggleProjectOpen = (projectId: string) => {
    setCollapsedProjects((prev) => {
      const next = new Set(prev);
      if (next.has(projectId)) next.delete(projectId);
      else next.add(projectId);
      saveCollapsedSet(next);
      return next;
    });
  };
  const toggleSet = (set: Set<string>, key: string) => {
    const next = new Set(set);
    next.has(key) ? next.delete(key) : next.add(key);
    return next;
  };

  // Auto-expand the active project when switching into it
  useEffect(() => {
    if (!props.activeProjectId) return;
    setCollapsedProjects((prev) => {
      if (!prev.has(props.activeProjectId!)) return prev;
      const next = new Set(prev);
      next.delete(props.activeProjectId!);
      saveCollapsedSet(next);
      return next;
    });
  }, [props.activeProjectId]);

  const realSessions = useMemo(
    () =>
      props.sessions.filter(
        (s) => !s.session_id.startsWith("__") && s.team?.role !== "worker",
      ),
    [props.sessions],
  );

  // Aggregate attention & liveness globally and per project
  const { totalAttention, attnByProject, liveByProject } = useMemo(() => {
    let total = 0;
    const attnMap = new Map<string, number>();
    const liveMap = new Map<string, "working" | "sleeping">();
    for (const s of props.sessions) {
      if (s.session_id.startsWith("__") || s.archived) continue;
      const a = s.attention || 0;
      if (a > 0) {
        total += a;
        if (s.project_id) attnMap.set(s.project_id, (attnMap.get(s.project_id) || 0) + a);
      }
      if (s.project_id) {
        if (s.liveness === "working") liveMap.set(s.project_id, "working");
        else if (s.liveness === "sleeping" && liveMap.get(s.project_id) !== "working") {
          liveMap.set(s.project_id, "sleeping");
        }
      }
    }
    return { totalAttention: total, attnByProject: attnMap, liveByProject: liveMap };
  }, [props.sessions]);

  useEffect(() => {
    if (totalAttention > 0 && !inboxUnlocked) {
      try {
        if (typeof localStorage !== "undefined") localStorage?.setItem("ocw:inbox-unlocked", "1");
      } catch {
        /* ignore */
      }
      setInboxUnlocked(true);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [totalAttention]);

  const projectById = useMemo(() => {
    const map = new Map<string, ProjectInfo>();
    for (const p of props.projects) map.set(p.project_id, p);
    return map;
  }, [props.projects]);

  const archivedProjectIds = useMemo(
    () => new Set(props.projects.filter((p) => p.archived).map((p) => p.project_id)),
    [props.projects],
  );

  // Sessions per project (newest first)
  const sessionsByProject = useMemo(() => {
    const map = new Map<string, SessionInfo[]>();
    for (const s of realSessions) {
      if (!s.project_id) continue;
      if (!map.has(s.project_id)) map.set(s.project_id, []);
      map.get(s.project_id)!.push(s);
    }
    for (const list of map.values()) {
      list.sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || ""));
    }
    return map;
  }, [realSessions]);

  const activeProjects = useMemo(() => {
    const list = props.projects.filter((p) => !p.archived);
    return [...list].sort((a, b) => {
      if (a.pinned !== b.pinned) return a.pinned ? -1 : 1;
      const aSess = sessionsByProject.get(a.project_id)?.[0]?.updated_at || "";
      const bSess = sessionsByProject.get(b.project_id)?.[0]?.updated_at || "";
      const aTs = [a.last_activity || "", a.updated_at || "", aSess].sort().pop() || "";
      const bTs = [b.last_activity || "", b.updated_at || "", bSess].sort().pop() || "";
      return bTs.localeCompare(aTs);
    });
  }, [props.projects, sessionsByProject]);

  const archivedProjects = useMemo(
    () => props.projects.filter((p) => p.archived),
    [props.projects],
  );

  const pinnedSessions = useMemo(
    () =>
      realSessions
        .filter((s) => s.pinned && !s.archived && (!s.project_id || !archivedProjectIds.has(s.project_id)))
        .sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || "")),
    [realSessions, archivedProjectIds],
  );

  // Unassigned sessions (not in any existing project) → Recent
  const recentSessions = useMemo(
    () =>
      realSessions
        .filter((s) => !s.archived && !s.pinned)
        .filter((s) => !s.project_id || !projectById.has(s.project_id))
        .filter((s) => personaVisible(s.agent))
        .sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || "")),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [realSessions, projectById, filterPersonas],
  );

  // Individually archived sessions whose project is not archived
  const archivedSessions = useMemo(
    () =>
      realSessions
        .filter((s) => s.archived && (!s.project_id || !archivedProjectIds.has(s.project_id)))
        .filter((s) => personaVisible(s.agent))
        .sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || "")),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [realSessions, archivedProjectIds, filterPersonas],
  );

  const agentsWithSessions = useMemo(
    () => new Set(realSessions.filter((s) => !s.archived).map((s) => s.agent)),
    [realSessions],
  );

  const appMenuItem = (
    icon: IconName,
    label: string,
    onClick: () => void,
    active?: boolean,
    trailing?: ReactNode,
  ) => (
    <button
      className={
        "w-full flex items-center gap-2.5 px-3 py-1.5 text-[13px] text-left " +
        (active ? "text-ink bg-chromeHover" : "hover:bg-chromeHover")
      }
      onClick={() => {
        setAppMenuOpen(false);
        onClick();
      }}
    >
      <Icon name={icon} size={15} className="shrink-0 text-muted" />
      <span className="flex-1">{label}</span>
      {trailing != null && <span aria-hidden>{trailing}</span>}
    </button>
  );

  const accountEmail = cloud?.signed_in ? cloud.account : "";
  const accountName = accountEmail
    ? accountEmail.split("@")[0].replace(/^./, (c) => c.toUpperCase())
    : "";

  const roleHint = (agentId: string) => {
    if (!agentId || agentId === BASELINE_PERSONA) return "";
    const p = personaOf(agentId);
    if (p?.default) return "";
    return shortPersonaName(p?.name, agentId);
  };

  const rowActions = (s: SessionInfo, rawTitle: string) => {
    const menuOpen = rowMenu?.id === s.session_id;
    const inProject = !!s.project_id && projectById.has(s.project_id);
    const mq = moveQuery.trim().toLowerCase();
    const moveTargets = activeProjects.filter(
      (p) => p.project_id !== s.project_id && (!mq || p.name.toLowerCase().includes(mq)),
    );
    const item = (testid: string, icon: IconName, label: string, onClick: () => void) => (
      <button
        className="w-full flex items-center gap-2 px-2.5 py-1.5 text-[13px] text-left hover:bg-paper"
        data-testid={testid}
        role="menuitem"
        onClick={() => {
          closeRowMenu();
          onClick();
        }}
      >
        <Icon name={icon} size={13} className="shrink-0 text-muted" />
        <span className="flex-1 truncate">{label}</span>
      </button>
    );
    return (
      <span
        className={(menuOpen ? "flex" : "hidden group-hover:flex") + " items-center shrink-0"}
        onClick={(e) => e.stopPropagation()}
      >
        <IconButton
          icon="moreHorizontal"
          label={t("sidebar.session_actions")}
          size={14}
          tiny
          active={menuOpen}
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          data-testid="row-menu"
          className="rotate-90"
          onClick={(e) => (menuOpen ? closeRowMenu() : openRowMenu(s.session_id, e.currentTarget))}
        />
        {menuOpen && (
          <>
            <div className="fixed inset-0 z-40" onClick={closeRowMenu} />
            <div
              className="fixed z-50 w-[196px] rounded-xl border border-line bg-panel shadow-xl py-1"
              style={{ top: rowMenu!.top, left: rowMenu!.left }}
              role="menu"
            >
              {item("row-menu-rename", "pencil", t("sidebar.rename"), () => {
                setEditingId(s.session_id);
                setEditValue(rawTitle);
              })}
              {item("row-menu-pin", "pin", s.pinned ? t("sidebar.unpin") : t("sidebar.pin"), () =>
                props.onTogglePin(s.session_id, !s.pinned),
              )}
              {item(
                "row-menu-archive",
                "archive",
                s.archived ? t("sidebar.unarchive") : t("sidebar.archive"),
                () => {
                  props.onArchiveSession(s.session_id, !s.archived);
                  setJustArchived(s.archived ? null : { id: s.session_id, title: sessionDisplayTitle(s) });
                },
              )}

              {(activeProjects.length > 0 || inProject) && (
                <>
                  <div className="h-px bg-line my-1 mx-2" />
                  {activeProjects.length > (inProject ? 1 : 0) && (
                    <div>
                      <button
                        className="w-full flex items-center gap-2 px-2.5 py-1.5 text-[13px] text-left hover:bg-paper"
                        data-testid="row-menu-move"
                        role="menuitem"
                        onClick={() => setMovePickerOpen((v) => !v)}
                      >
                        <Icon name="folder" size={13} className="shrink-0 text-muted" />
                        <span className="flex-1 truncate">
                          {inProject ? t("sidebar.move_to_other_project") : t("sidebar.move_to_project")}
                        </span>
                        <Icon
                          name={movePickerOpen ? "chevronDown" : "chevronRight"}
                          size={12}
                          className="text-faint shrink-0"
                        />
                      </button>
                      {movePickerOpen && (
                        <div className="px-2 pb-1 space-y-0.5">
                          {activeProjects.length >= 6 && (
                            <input
                              className="w-full px-2 py-1 mb-1 rounded-md border border-line bg-paper text-[12px] outline-none"
                              placeholder={t("sidebar.search_projects")}
                              value={moveQuery}
                              onChange={(e) => setMoveQuery(e.target.value)}
                              onKeyDown={(e) => e.stopPropagation()}
                              autoFocus
                            />
                          )}
                          <div className="max-h-36 overflow-y-auto space-y-0.5">
                            {moveTargets.length === 0 ? (
                              <div className="px-2 py-1 text-[11.5px] text-faint">
                                {t("sidebar.no_matching")}
                              </div>
                            ) : (
                              moveTargets.map((proj) => (
                                <button
                                  key={proj.project_id}
                                  className="w-full flex items-center gap-1.5 px-2 py-1 rounded-md text-[12px] text-left hover:bg-paper truncate"
                                  data-testid={`row-move-target-${proj.project_id}`}
                                  onClick={() => {
                                    closeRowMenu();
                                    props.onMoveSessionToProject(s.session_id, proj.project_id);
                                  }}
                                >
                                  <Icon name={proj.is_git ? "branch" : "folder"} size={11} className="text-faint shrink-0" />
                                  <span className="truncate">{proj.name}</span>
                                </button>
                              ))
                            )}
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                  {inProject &&
                    item("row-menu-remove-project", "arrowLeft", t("sidebar.move_to_recent"), () =>
                      props.onMoveSessionToProject(s.session_id, null),
                    )}
                </>
              )}

              <div className="h-px bg-line my-1 mx-2" />
              {confirmDelId === s.session_id ? (
                <button
                  title={t("sidebar.confirm_delete")}
                  className="w-full flex items-center gap-2 px-2.5 py-1.5 text-[13px] text-left font-medium text-danger hover:bg-paper"
                  data-testid="row-menu-delete"
                  role="menuitem"
                  onClick={() => {
                    closeRowMenu();
                    props.onDeleteSession(s.session_id);
                  }}
                >
                  <Icon name="trash" size={13} className="shrink-0" />
                  <span className="flex-1">{t("sidebar.delete_confirm")}</span>
                </button>
              ) : (
                <button
                  className="w-full flex items-center gap-2 px-2.5 py-1.5 text-[13px] text-left text-danger hover:bg-paper"
                  data-testid="row-menu-delete"
                  role="menuitem"
                  onClick={() => setConfirmDelId(s.session_id)}
                >
                  <Icon name="trash" size={13} className="shrink-0" />
                  <span className="flex-1">{t("sidebar.delete")}</span>
                </button>
              )}
            </div>
          </>
        )}
      </span>
    );
  };

  const sessionRow = (
    s: SessionInfo,
    opts: { showTime?: boolean; compact?: boolean; showRole?: boolean } = {},
  ) => {
    const rawTitle = rawSessionTitle(s);
    const title = sessionDisplayTitle(s);
    const editing = editingId === s.session_id;
    const active = s.session_id === props.activeSession;
    const role = opts.showRole ? roleHint(s.agent) : "";
    const commitRename = () => {
      const next = editValue.trim();
      if (next && next !== rawTitle) props.onRenameSession(s.session_id, next);
      setEditingId(null);
    };
    const tip = role ? `${title} · ${role}` : title;
    return (
      <div
        key={s.session_id}
        className={
          "group flex items-center gap-2 rounded-lg text-left cursor-pointer " +
          (opts.compact ? "px-2 py-1.5 " : "px-2 py-2 ") +
          (active ? "bg-ink/[0.055]" : "hover:bg-chromeHover")
        }
        onClick={() => {
          if (!editing) props.onSelectSession(s.session_id, s.workspace, s.agent, s.project_id ?? null);
        }}
        title={editing ? undefined : tip}
      >
        {editing ? (
          <input
            className="flex-1 min-w-0 px-1.5 py-0.5 rounded-md bg-panel border border-accent text-[13px] text-ink outline-none"
            value={editValue}
            autoFocus
            onClick={(e) => e.stopPropagation()}
            onChange={(e) => setEditValue(e.target.value)}
            onBlur={commitRename}
            onKeyDown={(e) => {
              e.stopPropagation();
              if (isComposing(e)) return;
              if (e.key === "Enter") commitRename();
              else if (e.key === "Escape") setEditingId(null);
            }}
          />
        ) : (
          <>
            <span
              className={
                "min-w-0 flex-1 flex items-center gap-1.5 truncate text-[13px] " +
                (active ? "font-medium text-ink" : "text-ink")
              }
            >
              {s.pinned && <Icon name="pin" size={11} className="text-faint shrink-0" />}
              <span className="truncate">{title}</span>
              {role && (
                <span className="text-[10.5px] text-faint shrink-0 px-1 rounded bg-paper/70">
                  {role}
                </span>
              )}
            </span>
            <span
              className={
                "flex items-center gap-1.5 shrink-0 group-hover:hidden" +
                (rowMenu?.id === s.session_id ? " hidden" : "")
              }
            >
              {opts.showTime && formatRelative(s.updated_at, t, { style: "compact" }) && (
                <span className="text-[11px] text-faint tabular-nums">
                  {formatRelative(s.updated_at, t, { style: "compact" })}
                </span>
              )}
              <OriginIcon s={s} />
              <ConnectorDot subs={s.subscriptions} />
              <LiveDot state={s.liveness} />
              <IssueRing n={s.issues_unseen || 0} />
              <AttnBadge n={s.attention || 0} />
            </span>
            {rowActions(s, rawTitle)}
          </>
        )}
      </div>
    );
  };

  const projectMenu = (p: ProjectInfo) => {
    const menuOpen = projMenu?.id === p.project_id;
    const item = (
      testid: string,
      icon: IconName,
      label: string,
      onClick: () => void,
      danger?: boolean,
    ) => (
      <button
        className={
          "w-full flex items-center gap-2 px-2.5 py-1.5 text-[13px] text-left hover:bg-paper " +
          (danger ? "text-danger" : "")
        }
        data-testid={testid}
        role="menuitem"
        onClick={() => {
          closeProjMenu();
          onClick();
        }}
      >
        <Icon name={icon} size={13} className={"shrink-0 " + (danger ? "" : "text-muted")} />
        <span className="flex-1 truncate">{label}</span>
      </button>
    );
    return (
      <span
        className={(menuOpen ? "flex" : "hidden group-hover:flex") + " items-center gap-0.5 shrink-0"}
        onClick={(e) => e.stopPropagation()}
      >
        {!p.archived && (
          <IconButton
            icon="plus"
            label={t("sidebar.new_session_in_project")}
            size={13}
            tiny
            data-testid={`project-new-session-${p.project_id}`}
            onClick={() => props.onNewSessionInProject(p)}
          />
        )}
        <IconButton
          icon="moreHorizontal"
          label={t("sidebar.project_actions")}
          size={14}
          tiny
          active={menuOpen}
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          data-testid={`project-menu-${p.project_id}`}
          className="rotate-90"
          onClick={(e) => (menuOpen ? closeProjMenu() : openProjMenu(p.project_id, e.currentTarget))}
        />
        {menuOpen && (
          <>
            <div className="fixed inset-0 z-40" onClick={closeProjMenu} />
            <div
              className="fixed z-50 w-[188px] rounded-xl border border-line bg-panel shadow-xl py-1"
              style={{ top: projMenu!.top, left: projMenu!.left }}
              role="menu"
            >
              {!p.archived &&
                item("proj-menu-new-session", "plus", t("sidebar.new_session"), () =>
                  props.onNewSessionInProject(p),
                )}
              {item("proj-menu-rename", "pencil", t("sidebar.rename"), () => {
                setEditingProjectId(p.project_id);
                setEditProjectValue(p.name);
              })}
              {item("proj-menu-settings", "sliders", t("sidebar.project_settings"), () =>
                props.onEditProject(p),
              )}
              {p.exists &&
                item("proj-menu-reveal", "folder", t("sidebar.open_project_folder"), () =>
                  props.onRevealProject(p.project_id),
                )}
              {!p.archived &&
                item(
                  "proj-menu-pin",
                  "pin",
                  p.pinned ? t("sidebar.unpin_project") : t("sidebar.pin_project"),
                  () => props.onTogglePinProject(p.project_id, !p.pinned),
                )}
              {item(
                "proj-menu-archive",
                "archive",
                p.archived ? t("sidebar.unarchive_project") : t("sidebar.archive_project"),
                () => props.onArchiveProject(p.project_id, !p.archived),
              )}
              <div className="h-px bg-line my-1 mx-2" />
              {item(
                "proj-menu-remove",
                "trash",
                t("sidebar.remove_project"),
                () => props.onRequestRemoveProject(p),
                true,
              )}
            </div>
          </>
        )}
      </span>
    );
  };

  const renderProjectBlock = (p: ProjectInfo) => {
    const allInProject = sessionsByProject.get(p.project_id) || [];
    const list = allInProject.filter((s) => !s.archived && !s.pinned && personaVisible(s.agent));
    const isActiveProj = props.activeProjectId === p.project_id;
    const expanded = !collapsedProjects.has(p.project_id);
    const showAll = projShowAll.has(p.project_id);
    const shown = showAll ? list : list.slice(0, peek);
    const editing = editingProjectId === p.project_id;
    const commitProjectRename = () => {
      const next = editProjectValue.trim();
      if (next && next !== p.name) props.onRenameProject(p.project_id, next);
      setEditingProjectId(null);
    };
    return (
      <div key={p.project_id} data-testid={`project-item-${p.project_id}`}>
        <div
          className={
            "group flex items-center gap-1.5 px-1.5 py-1.5 rounded-lg cursor-pointer select-none " +
            (isActiveProj ? "bg-chromeHover/70 text-ink" : "text-ink hover:bg-chromeHover")
          }
          onClick={() => {
            if (!editing) toggleProjectOpen(p.project_id);
          }}
          title={editing ? undefined : p.exists ? p.path : t("sidebar.project_missing_path", { path: p.path })}
        >
          <Icon
            name={p.is_git ? "branch" : "folder"}
            size={14}
            className={"shrink-0 " + (isActiveProj ? "text-ink" : "text-muted")}
          />
          {editing ? (
            <input
              className="flex-1 min-w-0 px-1.5 py-0.5 rounded-md bg-panel border border-accent text-[13px] text-ink outline-none"
              data-testid={`project-rename-input-${p.project_id}`}
              value={editProjectValue}
              autoFocus
              onClick={(e) => e.stopPropagation()}
              onChange={(e) => setEditProjectValue(e.target.value)}
              onBlur={commitProjectRename}
              onKeyDown={(e) => {
                e.stopPropagation();
                if (isComposing(e)) return;
                if (e.key === "Enter") commitProjectRename();
                else if (e.key === "Escape") setEditingProjectId(null);
              }}
            />
          ) : (
            <>
              <span
                className={
                  "min-w-0 flex-1 truncate text-[13px] " +
                  (isActiveProj ? "font-semibold" : "font-medium")
                }
              >
                {p.name}
              </span>
              {!p.exists && (
                <button
                  type="button"
                  className="text-warnInk shrink-0"
                  title={t("sidebar.project_missing_path", { path: p.path })}
                  onClick={(e) => {
                    e.stopPropagation();
                    props.onEditProject(p);
                  }}
                >
                  <Icon name="warning" size={12} />
                </button>
              )}
              <span
                className={
                  "flex items-center gap-1 shrink-0 group-hover:hidden" +
                  (projMenu?.id === p.project_id ? " hidden" : "")
                }
              >
                {p.pinned && <Icon name="pin" size={11} className="text-faint shrink-0" />}
                <LiveDot state={liveByProject.get(p.project_id)} />
                <AttnBadge n={attnByProject.get(p.project_id) || 0} />
                <Icon
                  name={expanded ? "chevronDown" : "chevronRight"}
                  size={12}
                  className="text-faint shrink-0"
                />
              </span>
              {projectMenu(p)}
            </>
          )}
        </div>
        {expanded && (
          <div className="space-y-0.5 pl-[18px] mt-0.5">
            {shown.length > 0 ? (
              <>
                {shown.map((s) => sessionRow(s, { compact: true, showTime: true, showRole: true }))}
                {!showAll && list.length > peek && (
                  <button
                    className="px-2 py-1 text-[12px] text-faint hover:text-muted"
                    onClick={() => setProjShowAll((set) => toggleSet(set, p.project_id))}
                  >
                    {t("sidebar.show_more_n", { n: list.length - peek })}
                  </button>
                )}
              </>
            ) : (
              <button
                className="w-full text-left px-2 py-1 text-[12px] text-faint hover:text-muted"
                onClick={() => props.onNewSessionInProject(p)}
              >
                {t("sidebar.empty_project_hint")}
              </button>
            )}
          </div>
        )}
      </div>
    );
  };

  const pinnedBand = () =>
    pinnedSessions.length > 0 ? (
      <div>
        <div className="px-1.5 text-[11px] uppercase tracking-[0.07em] text-faint font-semibold mb-1">
          {t("sidebar.pinned")}
        </div>
        <div className="space-y-0.5">
          {pinnedSessions.map((s) => sessionRow(s, { showRole: true }))}
        </div>
      </div>
    ) : null;

  const scheduledBand = () =>
    automations.length > 0 ? (
      <div data-testid="scheduled-band">
        <div className="px-1.5 text-[11px] uppercase tracking-[0.07em] text-faint font-semibold mb-1">
          {t("sidebar.scheduled")}
        </div>
        <div className="space-y-0.5">
          {automations.map((a) => (
            <button
              key={a.id}
              className="w-full flex items-center gap-2 px-1.5 py-1 rounded-lg text-left hover:bg-chromeHover"
              data-testid={`scheduled-${a.id}`}
              title={a.title}
              onClick={() => props.onOpenAutomation(a.id)}
            >
              <div className="flex-1 min-w-0">
                <div className="text-[13px] text-ink truncate">{a.title}</div>
                <div className="text-[11px] text-faint truncate">{a.schedule}</div>
              </div>
              <UnseenBadge n={a.unseen_runs || 0} failed={a.unseen_failed} />
            </button>
          ))}
        </div>
      </div>
    ) : null;

  const projectsSection = () => (
    <div data-testid="projects-section">
      <div className="flex items-center justify-between px-1.5 mb-1">
        <span className="text-[11px] uppercase tracking-[0.07em] text-faint font-semibold">
          {t("sidebar.projects")}
        </span>
        <IconButton
          icon="folderPlus"
          label={t("sidebar.new_project")}
          size={14}
          small
          className="-mr-1"
          data-testid="new-project-btn"
          onClick={() => props.onNewProject()}
        />
      </div>
      {activeProjects.length === 0 ? (
        <button
          type="button"
          className="w-full text-left px-2 py-2 rounded-lg text-[12px] text-faint hover:text-ink hover:bg-chromeHover leading-snug"
          onClick={() => props.onNewProject()}
        >
          {t("sidebar.no_projects_yet")}
        </button>
      ) : (
        <div className="space-y-0.5">{activeProjects.map(renderProjectBlock)}</div>
      )}
    </div>
  );

  const recentHeader = () => {
    const filterPersonaList = (personas || []).filter(
      (p) => (p.enabled && p.surfaced) || agentsWithSessions.has(p.id),
    );
    return (
      <div className="relative flex items-center justify-between px-1.5 mb-1" data-testid="recent-header">
        <span className="text-[11px] uppercase tracking-[0.07em] text-faint font-semibold">
          {t("sidebar.recent")}
          {filterPersonas.size > 0 && (
            <span className="ml-1 text-accent normal-case">({filterPersonas.size})</span>
          )}
        </span>
        {filterPersonaList.length > 1 && (
          <IconButton
            icon="sliders"
            label={t("sidebar.filter_coworker")}
            size={14}
            small
            className="-mr-1"
            active={filterMenuOpen || filterPersonas.size > 0}
            onClick={() => setFilterMenuOpen((v) => !v)}
          />
        )}
        {filterMenuOpen && (
          <>
            <div className="fixed inset-0 z-40" onClick={() => setFilterMenuOpen(false)} />
            <div
              className="absolute right-0 top-7 z-50 w-56 rounded-xl border border-line bg-panel shadow-xl p-1.5"
              role="menu"
              data-testid="group-filter-menu"
            >
              <div className="px-2 pt-1 pb-1 flex items-center justify-between">
                <span className="text-[11px] uppercase tracking-[0.06em] text-faint font-semibold">
                  {t("sidebar.filter_coworker")}
                </span>
                {filterPersonas.size > 0 && (
                  <button
                    className="text-[11px] text-accent"
                    onClick={() => setFilterPersonas(new Set())}
                  >
                    {t("sidebar.clear")}
                  </button>
                )}
              </div>
              <div className="max-h-52 overflow-y-auto">
                {filterPersonaList.map((p) => {
                  const checked = filterPersonas.has(p.id);
                  return (
                    <button
                      key={p.id}
                      className="w-full flex items-center gap-2 px-2 py-1.5 rounded-lg text-[13px] text-left hover:bg-paper"
                      onClick={() => toggleFilterPersona(p.id)}
                    >
                      <span
                        className={
                          "w-3.5 h-3.5 rounded border grid place-items-center shrink-0 text-white " +
                          (checked ? "bg-accent border-accent" : "border-line")
                        }
                      >
                        {checked && <span className="text-[9px] leading-none">✓</span>}
                      </span>
                      <span className="flex-1 truncate">{t(p.name)}</span>
                    </button>
                  );
                })}
              </div>
              <div className="px-2 pt-1 pb-0.5 text-[11px] text-faint leading-snug">
                {t("sidebar.filter_all_hint")}
              </div>
            </div>
          </>
        )}
      </div>
    );
  };

  const archivedCount = archivedProjects.length + archivedSessions.length;
  const archivedBand = () => {
    if (archivedCount === 0) return null;
    const hint =
      justArchived && archivedSessions.some((s) => s.session_id === justArchived.id)
        ? justArchived
        : null;
    return (
      <div className="mt-2 pt-1.5 border-t border-line" ref={archivedBandRef} data-testid="archived-band">
        <button
          className="w-full flex items-center gap-1.5 px-1.5 py-1 rounded text-[12px] text-faint hover:text-muted"
          aria-expanded={showArchived}
          onClick={() => setShowArchived((v) => !v)}
        >
          <Icon name={showArchived ? "chevronDown" : "chevronRight"} size={13} className="shrink-0" />
          {t("sidebar.archived_n", { n: archivedCount })}
        </button>
        {hint && (
          <div
            className="flex items-center gap-2 px-1.5 py-1 text-[12px] text-muted"
            role="status"
            data-testid="archived-hint"
          >
            <Icon name="archive" size={12} className="shrink-0 text-faint" />
            <span className="min-w-0 flex-1 truncate">
              {t("sidebar.archived_just", { title: hint.title })}
            </span>
            <button
              className="shrink-0 text-accent hover:underline"
              data-testid="archived-undo"
              onClick={() => {
                props.onArchiveSession(hint.id, false);
                setJustArchived(null);
              }}
            >
              {t("sidebar.archived_undo")}
            </button>
          </div>
        )}
        {showArchived && (
          <div className="space-y-1 mt-1">
            {archivedProjects.map((p) => {
              const pSessions = sessionsByProject.get(p.project_id) || [];
              const open = expandedArchivedProj.has(p.project_id);
              return (
                <div key={p.project_id} data-testid={`archived-project-${p.project_id}`}>
                  <div className="group flex items-center gap-1.5 px-1.5 py-1 rounded-lg text-muted hover:bg-chromeHover">
                    <button
                      className="flex-1 min-w-0 flex items-center gap-1.5 text-left"
                      onClick={() =>
                        setExpandedArchivedProj((prev) => toggleSet(prev, p.project_id))
                      }
                    >
                      <Icon name="archive" size={13} className="shrink-0 text-faint" />
                      <span className="truncate text-[12.5px]">{p.name}</span>
                    </button>
                    <button
                      className="text-[11px] text-accent hover:underline shrink-0"
                      onClick={() => props.onArchiveProject(p.project_id, false)}
                    >
                      {t("sidebar.unarchive")}
                    </button>
                    <IconButton
                      icon="trash"
                      size={12}
                      tiny
                      label={t("sidebar.remove_project")}
                      onClick={() => props.onRequestRemoveProject(p)}
                    />
                  </div>
                  {open && pSessions.length > 0 && (
                    <div className="pl-[18px] space-y-0.5 mt-0.5">
                      {pSessions.map((s) => sessionRow(s, { compact: true, showRole: true }))}
                    </div>
                  )}
                </div>
              );
            })}
            {archivedSessions.map((s) => sessionRow(s, { compact: true, showRole: true }))}
          </div>
        )}
      </div>
    );
  };

  return (
    <div
      className="sidebar flex flex-col min-h-0 bg-chrome border-r border-line"
      onMouseLeave={props.onPeekLeave}
    >
      <div className="brand px-3.5 pt-2.5 pb-2 flex items-center gap-2" data-tauri-drag-region>
        {props.onCollapse && (
          <IconButton
            icon="sidebar"
            label={props.collapsed ? t("sidebar.dock") + " (⌘B)" : t("sidebar.collapse") + " (⌘B)"}
            size={16}
            className="nav-pin-btn shrink-0"
            onClick={props.onCollapse}
          />
        )}
        <div className="brand-wordmark text-[14px] flex items-center gap-2 min-w-0">
          <Icon name="logo" size={18} className="shrink-0" />
          smjworker
          <span className="beta-tag">BETA</span>
          <UpdateBadge />
        </div>
      </div>

      <div className="px-2.5 pt-2">
        <button
          className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-[13px] text-left font-medium text-ink hover:bg-chromeHover"
          data-tour="new-session"
          onClick={() => props.onNewSession()}
        >
          <Icon name="plus" size={15} className="shrink-0" /> {t("sidebar.new_session")}
        </button>
      </div>

      <div className="px-2.5 mt-1">
        <button
          className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-[13px] text-left text-muted hover:bg-chromeHover hover:text-ink"
          onClick={() => setSearchModalOpen(true)}
        >
          <Icon name="search" size={15} className="shrink-0" /> {t("sidebar.search")}
        </button>
      </div>

      <div className="px-2.5 mt-1">
        <button
          className={
            "w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-[13px] text-left hover:bg-chromeHover hover:text-ink " +
            (props.scheduledActive ? "text-ink bg-chromeHover" : "text-muted")
          }
          data-testid="nav-automations"
          onClick={props.onOpenScheduled}
        >
          <Icon name="clock" size={15} className="shrink-0" />
          <span className="flex-1">{t("sidebar.automations")}</span>
        </button>
      </div>

      <div className="flex-1 overflow-y-auto px-2.5 mt-[20px] pb-2">
        <div className="space-y-5">
          {pinnedBand()}
          {scheduledBand()}
          {projectsSection()}
          <div>
            {recentHeader()}
            <div className="space-y-0.5">
              {recentSessions.length === 0 ? (
                <div className="px-2 py-1.5 text-[12px] text-faint leading-snug">
                  {t("sidebar.no_conversations")}
                </div>
              ) : (
                <>
                  {(recentExpanded
                    ? recentSessions
                    : recentSessions.slice(0, RECENT_PEEK)
                  ).map((s) => sessionRow(s, { showRole: true }))}
                  {recentSessions.length > RECENT_PEEK && (
                    <button
                      className="w-full text-left px-2 py-1.5 text-[12px] text-muted hover:text-ink"
                      onClick={() => setRecentExpanded((v) => !v)}
                    >
                      {recentExpanded
                        ? t("sidebar.show_less")
                        : t("sidebar.show_n_more", { n: recentSessions.length - RECENT_PEEK })}
                    </button>
                  )}
                </>
              )}
              {archivedBand()}
            </div>
          </div>
        </div>
      </div>

      <div className="px-2.5 py-2 border-t border-line">
        <div className="relative">
          {appMenuOpen && (
            <>
              <div className="fixed inset-0 z-30" onClick={() => setAppMenuOpen(false)} />
              <div
                className="absolute z-40 bottom-full left-0 right-0 mb-1 rounded-xl border border-line bg-panel shadow-2xl py-1"
                data-testid="account-menu"
                role="menu"
              >
                {cloud?.signed_in ? (
                  <div
                    className="px-3 py-1.5 mb-1 text-[11px] text-faint truncate border-b border-line"
                    title={accountEmail}
                  >
                    {accountEmail}
                  </div>
                ) : (
                  <>
                    <div className="px-3 py-1.5 text-[11px] text-faint border-b border-line">
                      {t("sidebar.not_signed_in")}
                    </div>
                    <button
                      className="w-full flex items-center gap-2.5 px-3 py-1.5 mb-1 text-[13px] text-left text-accent hover:bg-paper"
                      data-testid="account-sign-in"
                      onClick={async () => {
                        setAppMenuOpen(false);
                        await cloudLogin().catch(() => {});
                        waitForCloudSignIn((s) => {
                          if (s) setCloud(s);
                          if (s?.signed_in) announceCloudChanged();
                        });
                      }}
                    >
                      <Icon name="plug" size={15} className="shrink-0" /> {t("sidebar.sign_in")}
                    </button>
                  </>
                )}
                {appMenuItem(
                  "inbox",
                  t("nav.inbox"),
                  props.onOpenInbox,
                  props.inboxActive,
                  <AttnBadge n={totalAttention} />,
                )}
                {appMenuItem("book", t("nav.expert_library"), props.onOpenLibrary, props.libraryActive)}
                {appMenuItem("plug", t("nav.connectors"), props.onOpenIntegrations, props.integrationsActive)}
                <div className="h-px bg-line my-1 mx-2" />
                {appMenuItem(
                  "gear",
                  t("nav.settings"),
                  props.onManage,
                  false,
                  <span className="text-[11px] text-faint">⌘ ,</span>,
                )}
                {appMenuItem("audit", t("nav.activity"), props.onOpenAudit, props.auditActive)}
                {appMenuItem("file", t("nav.help"), props.onOpenHelp, props.helpActive)}
                {appMenuItem("sparkle", t("nav.guided_tour"), props.onStartTour)}
                {cloud?.signed_in && (
                  <>
                    <div className="h-px bg-line my-1 mx-2" />
                    {appMenuItem("signOut", t("sidebar.sign_out"), async () => {
                      await cloudLogout().catch(() => {});
                      announceCloudChanged();
                    })}
                  </>
                )}
                {APP_VERSION && (
                  <>
                    <div className="h-px bg-line my-1 mx-2" />
                    <div className="px-2.5 py-1.5 flex items-center justify-between gap-2 text-[11.5px] text-faint">
                      <div className="select-text" data-testid="app-version">
                        {t("Version {{version}}", { version: APP_VERSION })}
                      </div>
                      {getBundledReleaseNotes(APP_VERSION) && (
                        <button
                          type="button"
                          className="text-accent hover:underline cursor-pointer shrink-0"
                          data-testid="account-release-notes"
                          onClick={() => {
                            setAppMenuOpen(false);
                            openReleaseNotesModal("manual");
                          }}
                        >
                          {t("update.view_release_notes_short")}
                        </button>
                      )}
                    </div>
                  </>
                )}
              </div>
            </>
          )}

          <button
            className={
              "w-full flex items-center gap-2 px-2.5 py-2 rounded-lg text-[13px] text-left " +
              (appMenuOpen ? "bg-chromeHover text-ink" : "hover:bg-chromeHover")
            }
            data-testid="account-row"
            onClick={() => {
              if (!appMenuOpen) refreshCloud();
              setAppMenuOpen((v) => !v);
            }}
            aria-haspopup="menu"
            aria-expanded={appMenuOpen}
            aria-label={cloud?.signed_in ? t("sidebar.account_aria", { email: accountEmail }) : t("sidebar.account_not_signed_in_aria")}
          >
            <span
              className={
                "w-6 h-6 rounded-full grid place-items-center text-[11px] font-semibold shrink-0 " +
                (cloud?.signed_in
                  ? "bg-accentSoft text-accent"
                  : "bg-panel text-faint border border-line")
              }
              aria-hidden
            >
              {cloud?.signed_in ? accountName.slice(0, 1).toUpperCase() : "?"}
            </span>
            <span className={"truncate " + (cloud?.signed_in ? "" : "text-muted")}>
              {cloud?.signed_in ? accountName : t("sidebar.not_signed_in_row")}
            </span>
            {cloud?.signed_in && (
              <span
                className="w-[7px] h-[7px] rounded-full bg-ok shrink-0"
                title={t("sidebar.signed_in_tooltip")}
                aria-hidden
              />
            )}
            <span className="flex-1" />
            {inboxUnlocked && (
              <span
                className={
                  "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[12px] shrink-0 cursor-pointer " +
                  (totalAttention > 0
                    ? "bg-accentSoft text-accent font-semibold"
                    : "text-faint hover:text-ink")
                }
                data-testid="inbox-chip"
                role="button"
                aria-label={
                  totalAttention > 0 ? t("sidebar.inbox_chip_pending", { n: totalAttention }) : t("nav.inbox")
                }
                title={totalAttention > 0 ? t("sidebar.inbox_chip_pending", { n: totalAttention }) : t("nav.inbox")}
                onClick={(e) => {
                  e.stopPropagation();
                  setAppMenuOpen(false);
                  props.onOpenInbox();
                }}
              >
                <Icon name="inbox" size={13} />
                {totalAttention > 0 ? totalAttention : null}
              </span>
            )}
            <Icon
              name="chevronDown"
              size={14}
              className={"text-faint shrink-0 transition-transform " + (appMenuOpen ? "" : "rotate-180")}
            />
          </button>
        </div>
      </div>

      {searchModalOpen && (
        <SearchModal
          sessions={props.sessions}
          personas={personas ?? undefined}
          projects={props.projects}
          onSelect={(id, ws, ag, pid) => {
            setSearchModalOpen(false);
            props.onSelectSession(id, ws, ag, pid);
          }}
          onClose={() => setSearchModalOpen(false)}
        />
      )}
    </div>
  );
}
