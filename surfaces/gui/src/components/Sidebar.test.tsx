import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Sidebar } from "./Sidebar";
import type { ProjectInfo, SessionInfo } from "../types";

type Call = { url: string; method: string; body: any };

function stubFetch(routes: { match: string; method?: string; json: any }[]) {
  const calls: Call[] = [];
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const method = (init?.method || "GET").toUpperCase();
    calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    for (const r of routes) {
      if (url.includes(r.match) && (!r.method || r.method === method)) {
        return { ok: true, json: async () => r.json } as Response;
      }
    }
    return { ok: true, json: async () => ({}) } as Response;
  });
  vi.stubGlobal("fetch", fn);
  return calls;
}

const PERSONAS = {
  personas: [
    { id: "cowork", name: "OpenWorker", icon: "cowork", tagline: "general assistant", requires_folder: false, enabled: true, surfaced: true, default: true },
    { id: "ops", name: "Ops", icon: "ops", tagline: "incidents, runbooks", requires_folder: true, enabled: true, surfaced: true, default: false },
    { id: "code", name: "Code", icon: "code", tagline: "repository work", requires_folder: true, enabled: true, surfaced: true, default: false },
  ],
};

const PROJECTS: ProjectInfo[] = [
  {
    project_id: "proj_alpha",
    name: "Q4 Quality Report",
    path: "D:/work/q4-quality",
    project_key: "D:/work/q4-quality",
    pinned: false,
    archived: false,
    exists: true,
    is_git: false,
    session_count: 1,
    updated_at: "2026-12-20",
    last_activity: "2026-12-20",
  },
  {
    project_id: "proj_beta",
    name: "Empty Project",
    path: "D:/work/empty",
    project_key: "D:/work/empty",
    pinned: false,
    archived: false,
    exists: true,
    is_git: true,
    session_count: 0,
    updated_at: "2026-12-19",
    last_activity: "2026-12-19",
  },
];

const SESSIONS: SessionInfo[] = [
  { session_id: "s-ops-1", title: "incident watch", workspace: "/w", agent: "ops", model: "m", mode: "interactive", updated_at: "2026-06-29", messages: 2 },
  { session_id: "s-cowork-1", title: "hi there", workspace: "", agent: "cowork", model: "m", mode: "interactive", updated_at: "2026-06-28", messages: 1 },
  { session_id: "s-proj-1", title: "weekly draft", workspace: "D:/work/q4-quality", project_id: "proj_alpha", agent: "cowork", model: "m", mode: "interactive", updated_at: "2026-12-20", messages: 3 },
];

const baseProps = {
  agent: "cowork",
  workspace: "",
  activeProjectId: null,
  sessions: SESSIONS,
  projects: PROJECTS,
  activeSession: "s-cowork-1",
  onNewSession: vi.fn(),
  onNewSessionInProject: vi.fn(),
  onSelectSession: vi.fn(),
  onNewProject: vi.fn(),
  onRenameProject: vi.fn(),
  onEditProject: vi.fn(),
  onTogglePinProject: vi.fn(),
  onArchiveProject: vi.fn(),
  onRequestRemoveProject: vi.fn(),
  onRevealProject: vi.fn(),
  onMoveSessionToProject: vi.fn(),
  onRenameSession: vi.fn(),
  onDeleteSession: vi.fn(),
  onArchiveSession: vi.fn(),
  onTogglePin: vi.fn(),
  onManage: vi.fn(),
  onOpenScheduled: vi.fn(),
  onOpenAutomation: vi.fn(),
  onOpenIntegrations: vi.fn(),
  onOpenAudit: vi.fn(),
  onOpenInbox: vi.fn(),
  onOpenLibrary: vi.fn(),
  onOpenHelp: vi.fn(),
  onStartTour: vi.fn(),
  scheduledActive: false,
  integrationsActive: false,
  auditActive: false,
  inboxActive: false,
  libraryActive: false,
  helpActive: false,
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  if (typeof localStorage !== "undefined") localStorage?.clear?.();
});

describe("Sidebar permanent Projects + Recent architecture", () => {
  it("always renders Projects (including empty ones) above Recent unassigned sessions", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: {} },
    ]);
    render(<Sidebar {...baseProps} />);
    await screen.findByText("Q4 Quality Report");
    expect(screen.getByTestId("projects-section")).toBeTruthy();
    expect(screen.getByText("Empty Project")).toBeTruthy();
    expect(screen.getByText("weekly draft")).toBeTruthy();
    expect(screen.getByText("incident watch")).toBeTruthy();
    // Clicking + on the project header opens Create Project modal.
    fireEvent.click(screen.getByTestId("new-project-btn"));
    expect(baseProps.onNewProject).toHaveBeenCalled();
  });

  it("supports inline project rename (with IME guard) and project menu actions", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: {} },
    ]);
    render(<Sidebar {...baseProps} />);
    await screen.findByText("Q4 Quality Report");

    fireEvent.click(screen.getByTestId("project-menu-proj_alpha"));
    fireEvent.click(screen.getByTestId("proj-menu-rename"));
    const input = screen.getByTestId("project-rename-input-proj_alpha");
    fireEvent.change(input, { target: { value: "2026 Q4 Report" } });
    // IME composition Enter must not commit prematurely.
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    expect(baseProps.onRenameProject).not.toHaveBeenCalled();
    // Real Enter commits display-name rename.
    fireEvent.keyDown(input, { key: "Enter" });
    expect(baseProps.onRenameProject).toHaveBeenCalledWith("proj_alpha", "2026 Q4 Report");

    // Archive / pin / remove actions.
    fireEvent.click(screen.getByTestId("project-menu-proj_alpha"));
    fireEvent.click(screen.getByTestId("proj-menu-pin"));
    expect(baseProps.onTogglePinProject).toHaveBeenCalledWith("proj_alpha", true);

    fireEvent.click(screen.getByTestId("project-menu-proj_alpha"));
    fireEvent.click(screen.getByTestId("proj-menu-archive"));
    expect(baseProps.onArchiveProject).toHaveBeenCalledWith("proj_alpha", true);

    fireEvent.click(screen.getByTestId("project-menu-proj_alpha"));
    fireEvent.click(screen.getByTestId("proj-menu-remove"));
    expect(baseProps.onRequestRemoveProject).toHaveBeenCalledWith(PROJECTS[0]);
  });

  it("filters sessions by coworker across Projects and Recent without Group-by drawer toggle", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: {} },
    ]);
    render(<Sidebar {...baseProps} />);
    const filterBtn = await screen.findByLabelText("Filter by coworker");
    fireEvent.click(filterBtn);
    expect(screen.queryByText("Group by")).toBeNull();
    const menu = screen.getByTestId("group-filter-menu");
    fireEvent.click(within(menu).getByText("Ops"));
    await waitFor(() => {
      expect(screen.getByText("incident watch")).toBeTruthy();
      expect(screen.queryByText("weekly draft")).toBeNull();
    });
  });

  it("moves sessions into a project and back out to Recent", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: {} },
    ]);
    render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch");

    // Move unassigned "incident watch" (s-ops-1) into proj_alpha.
    const opsRow = screen.getByTitle(/incident watch/);
    fireEvent.click(opsRow.querySelector('[data-testid="row-menu"]')!);
    fireEvent.click(screen.getByTestId("row-menu-move"));
    fireEvent.click(screen.getByTestId("row-move-target-proj_alpha"));
    expect(baseProps.onMoveSessionToProject).toHaveBeenCalledWith("s-ops-1", "proj_alpha");

    // Move project session "weekly draft" (s-proj-1) back to Recent.
    const projRow = screen.getByTitle(/weekly draft/);
    fireEvent.click(projRow.querySelector('[data-testid="row-menu"]')!);
    fireEvent.click(screen.getByTestId("row-menu-remove-project"));
    expect(baseProps.onMoveSessionToProject).toHaveBeenCalledWith("s-proj-1", null);
  });
});

describe("Session row actions (⋮ menu)", () => {
  const openOpsMenu = () => {
    const opsRow = screen.getByTitle(/incident watch/);
    fireEvent.click(opsRow.querySelector('[data-testid="row-menu"]')!);
  };

  it("rename / pin / archive / two-step delete all live behind the row's single kebab", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: {} },
    ]);
    render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch");

    openOpsMenu();
    fireEvent.click(screen.getByTestId("row-menu-rename"));
    const input = screen.getByDisplayValue("incident watch");
    fireEvent.change(input, { target: { value: "war room" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(baseProps.onRenameSession).toHaveBeenCalledWith("s-ops-1", "war room");

    openOpsMenu();
    fireEvent.click(screen.getByTestId("row-menu-pin"));
    expect(baseProps.onTogglePin).toHaveBeenCalledWith("s-ops-1", true);

    openOpsMenu();
    fireEvent.click(screen.getByTestId("row-menu-archive"));
    expect(baseProps.onArchiveSession).toHaveBeenCalledWith("s-ops-1", true);

    openOpsMenu();
    fireEvent.click(screen.getByTestId("row-menu-delete"));
    expect(baseProps.onDeleteSession).not.toHaveBeenCalled();
    expect(screen.getByTestId("row-menu-delete").textContent).toContain("Delete?");
    fireEvent.click(screen.getByTestId("row-menu-delete"));
    expect(baseProps.onDeleteSession).toHaveBeenCalledWith("s-ops-1");
  });

  it("the kebab and its menu never select the row; Escape closes the menu", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: {} },
    ]);
    render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch");

    openOpsMenu();
    fireEvent.click(screen.getByTestId("row-menu-pin"));
    expect(baseProps.onSelectSession).not.toHaveBeenCalled();

    openOpsMenu();
    expect(screen.getByTestId("row-menu-rename")).toBeTruthy();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("row-menu-rename")).toBeNull();
  });
});

describe("Archived band (projects and sessions)", () => {
  const ARCHIVED: SessionInfo = {
    session_id: "s-old-1",
    title: "last quarter numbers",
    workspace: "",
    agent: "ops",
    model: "m",
    mode: "interactive",
    updated_at: "2026-05-01",
    messages: 4,
    archived: true,
  };
  const ARCHIVED_PROJ: ProjectInfo = {
    project_id: "proj_arch",
    name: "Old Archived Project",
    path: "D:/work/old",
    project_key: "D:/work/old",
    pinned: false,
    archived: true,
    exists: true,
    is_git: false,
    session_count: 0,
  };

  it("lists archived projects and sessions under a collapsed disclosure", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: {} },
    ]);
    render(
      <Sidebar
        {...baseProps}
        projects={[...PROJECTS, ARCHIVED_PROJ]}
        sessions={[...SESSIONS, ARCHIVED]}
      />,
    );
    await screen.findByText("incident watch");

    const toggle = screen.getByRole("button", { name: "Archived (2)" });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByText("last quarter numbers")).toBeNull();
    expect(screen.queryByText("Old Archived Project")).toBeNull();

    fireEvent.click(toggle);
    expect(screen.getByText("Old Archived Project")).toBeTruthy();
    fireEvent.click(screen.getByText("last quarter numbers"));
    expect(baseProps.onSelectSession).toHaveBeenCalledWith("s-old-1", "", "ops", null);

    // Unarchive project directly.
    const archProj = screen.getByTestId("archived-project-proj_arch");
    fireEvent.click(archProj.querySelector("button.text-accent")!);
    expect(baseProps.onArchiveProject).toHaveBeenCalledWith("proj_arch", false);
  });

  it("no archived items → no band", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: {} },
    ]);
    render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch");
    expect(screen.queryByTestId("archived-band")).toBeNull();
  });

  it("archiving names where the conversation went and offers Undo", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: {} },
    ]);
    const view = render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch");
    const opsRow = screen.getByTitle(/incident watch/);
    fireEvent.click(opsRow.querySelector('[data-testid="row-menu"]')!);
    fireEvent.click(screen.getByTestId("row-menu-archive"));
    expect(baseProps.onArchiveSession).toHaveBeenCalledWith("s-ops-1", true);

    view.rerender(
      <Sidebar
        {...baseProps}
        sessions={SESSIONS.map((s) => (s.session_id === "s-ops-1" ? { ...s, archived: true } : s))}
      />,
    );
    expect(screen.getByRole("button", { name: "Archived (1)" })).toBeTruthy();
    expect(screen.getByTestId("archived-hint").textContent).toContain("incident watch");
    expect(screen.queryByTitle(/incident watch/)).toBeNull();

    fireEvent.click(screen.getByTestId("archived-undo"));
    expect(baseProps.onArchiveSession).toHaveBeenLastCalledWith("s-ops-1", false);
    expect(screen.queryByTestId("archived-hint")).toBeNull();
  });
});

describe("New session button", () => {
  it("calls onNewSession cleanly without args (unassigned session under Recent)", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: {} },
    ]);
    render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch");
    fireEvent.click(screen.getByText("New session"));
    expect(baseProps.onNewSession).toHaveBeenCalledWith();
  });
});

describe("App version & unseen-issues ring", () => {
  it("shows app version in account menu and unseen issue ring on session", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: {} },
    ]);
    const sessions = SESSIONS.map((s) => (s.session_id === "s-ops-1" ? { ...s, issues_unseen: 2 } : s));
    render(<Sidebar {...baseProps} sessions={sessions} />);
    await screen.findByText("incident watch");

    const rings = screen.getAllByTestId("issue-ring");
    expect(rings).toHaveLength(1);
    expect(rings[0].getAttribute("title")).toBe("2 issues in the trace you have not looked at");

    fireEvent.click(screen.getByTestId("account-row"));
    const row = await screen.findByTestId("app-version");
    expect(row.textContent).toBe("Version 9.9.9");
  });
});
