import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Sidebar } from "./Sidebar";
import type { SessionInfo } from "../types";

// Hermetic fetch stub routing by URL substring + method; records calls for POST assertions.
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
    { id: "secret", name: "Disabled One", icon: "cowork", tagline: "off", requires_folder: false, enabled: false, surfaced: false, default: false },
  ],
};

const SESSIONS: SessionInfo[] = [
  { session_id: "s-ops-1", title: "incident watch", workspace: "/w", agent: "ops", model: "m", mode: "interactive", updated_at: "2026-06-29", messages: 2 },
  { session_id: "s-cowork-1", title: "hi there", workspace: "", agent: "cowork", model: "m", mode: "interactive", updated_at: "2026-06-29", messages: 1 },
];

const baseProps = {
  agent: "cowork",
  workspace: "",
  surfaces: { cowork: true, chat: false, code: false },
  sessions: SESSIONS,
  projects: [],
  activeSession: "s-cowork-1",
  onSwitchAgent: vi.fn(),
  onNewSession: vi.fn(),
  onSelectSession: vi.fn(),
  onNewProject: vi.fn(),
  onRenameSession: vi.fn(),
  onDeleteSession: vi.fn(),
  onArchiveSession: vi.fn(),
  onTogglePin: vi.fn(),
  onManage: vi.fn(),
  onOpenPersona: vi.fn(),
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
});

describe("Sidebar group/filter control", () => {
  it("choosing Coworker persists via setNavLayout and switches to the per-persona accordion", async () => {
    const calls = stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: { nav_layout: "flat" } },
      { match: "/v1/settings/nav-layout", method: "POST", json: { ok: true, nav_layout: "grouped" } },
    ]);
    render(<Sidebar {...baseProps} />);

    // personas load drives the surfaces; the RECENT header's group/filter control is always present.
    const control = await screen.findByLabelText("Group & filter conversations");

    // Open the popover and choose "Group by → Coworker".
    fireEvent.click(control);
    fireEvent.click(await screen.findByText("Coworker"));

    // POSTs the new layout pref.
    await waitFor(() => {
      const post = calls.find((c) => c.method === "POST" && c.url.includes("/v1/settings/nav-layout"));
      expect(post).toBeTruthy();
      expect(post!.body).toMatchObject({ nav_layout: "grouped" });
    });

    // Close the popover (it stays open so you can group AND filter in one visit) before asserting
    // the accordion — otherwise "Ops" also matches the filter-by-coworker checkbox.
    fireEvent.click(control);

    // Grouped view = the per-persona accordion. The Ops header appears; expanding it lists its
    // session. (Persona configuration moved to Settings ▸ Personas, so there is no header gear.)
    const opsHeader = await screen.findByText("Ops");
    fireEvent.click(opsHeader);
    expect(screen.getByText("incident watch")).toBeTruthy();
    expect(screen.queryByTitle("About the Ops persona")).toBeNull();
  });
});

describe("Chronological list row actions (⋮ menu)", () => {
  // The Recent list sorts by updated_at desc with store order breaking ties, so index 0 = s-ops-1.
  const openOpsMenu = () => fireEvent.click(screen.getAllByTestId("row-menu")[0]);

  it("rename / pin / archive / two-step delete all live behind the row's single kebab", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: { nav_layout: "flat" } },
    ]);
    render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch"); // flat Recent list rendered

    // Rename: menu item → inline input → Enter commits.
    openOpsMenu();
    fireEvent.click(screen.getByTestId("row-menu-rename"));
    const input = screen.getByDisplayValue("incident watch");
    fireEvent.change(input, { target: { value: "war room" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(baseProps.onRenameSession).toHaveBeenCalledWith("s-ops-1", "war room");

    // Pin moved inside the menu (unpinned session → "Pin").
    openOpsMenu();
    fireEvent.click(screen.getByTestId("row-menu-pin"));
    expect(baseProps.onTogglePin).toHaveBeenCalledWith("s-ops-1", true);

    // Archive.
    openOpsMenu();
    fireEvent.click(screen.getByTestId("row-menu-archive"));
    expect(baseProps.onArchiveSession).toHaveBeenCalledWith("s-ops-1", true);

    // Delete is two-step: first click arms ("Delete?"), the second deletes.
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
      { match: "/v1/settings", method: "GET", json: { nav_layout: "flat" } },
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

describe("Archived band (chronological layout)", () => {
  // The default layout had no Archived section at all: archiving made a conversation vanish
  // with nowhere on screen to find it again (owner report 2026-10-13).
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
  const flat = () =>
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: { nav_layout: "flat" } },
    ]);

  it("lists archived conversations from every coworker under a collapsed disclosure", async () => {
    flat();
    render(<Sidebar {...baseProps} sessions={[...SESSIONS, ARCHIVED]} />);
    await screen.findByText("incident watch");

    // Collapsed: the count is visible, the row is not (and it is not in Recent).
    const toggle = screen.getByRole("button", { name: "Archived (1)" });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByText("last quarter numbers")).toBeNull();

    fireEvent.click(toggle);
    fireEvent.click(screen.getByText("last quarter numbers"));
    expect(baseProps.onSelectSession).toHaveBeenCalledWith("s-old-1", "", "ops");

    // Its ⋮ menu puts it back: the archive slot reads Unarchive.
    const band = screen.getByTestId("archived-band");
    fireEvent.click(band.querySelector('[data-testid="row-menu"]')!);
    expect(screen.getByTestId("row-menu-archive").textContent).toContain("Unarchive");
    fireEvent.click(screen.getByTestId("row-menu-archive"));
    expect(baseProps.onArchiveSession).toHaveBeenCalledWith("s-old-1", false);
  });

  it("no archived conversations → no band", async () => {
    flat();
    render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch");
    expect(screen.queryByTestId("archived-band")).toBeNull();
  });

  it("archiving names where the conversation went and offers Undo", async () => {
    flat();
    const view = render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch");
    fireEvent.click(screen.getAllByTestId("row-menu")[0]);
    fireEvent.click(screen.getByTestId("row-menu-archive"));
    expect(baseProps.onArchiveSession).toHaveBeenCalledWith("s-ops-1", true);

    // The app refetches; the session comes back archived.
    view.rerender(
      <Sidebar
        {...baseProps}
        sessions={SESSIONS.map((s) => (s.session_id === "s-ops-1" ? { ...s, archived: true } : s))}
      />,
    );
    expect(screen.getByRole("button", { name: "Archived (1)" })).toBeTruthy();
    expect(screen.getByTestId("archived-hint").textContent).toContain("incident watch");
    // Still put away: the band does not unfold itself.
    expect(screen.queryByTitle("incident watch")).toBeNull();

    fireEvent.click(screen.getByTestId("archived-undo"));
    expect(baseProps.onArchiveSession).toHaveBeenLastCalledWith("s-ops-1", false);
    expect(screen.queryByTestId("archived-hint")).toBeNull();
  });
});

describe("From Slack group (§31)", () => {
  const SLACK_SESSION: SessionInfo = {
    session_id: "s-slack-1",
    title: "#general — check the deploy?",
    workspace: "",
    agent: "cowork",
    model: "m",
    mode: "interactive",
    updated_at: "2026-07-13",
    messages: 2,
    origin: "slack",
    origin_label: "#general · T0AB",
  };

  it("mention-spawned sessions list chronologically in Recent with the platform icon (no band)", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: { nav_layout: "flat" } },
    ]);
    render(<Sidebar {...baseProps} sessions={[...SESSIONS, SLACK_SESSION]} />);
    await screen.findByText("incident watch"); // flat Recent rendered

    // No collapsed band — the session sits directly in the Recent list, exactly once…
    expect(screen.queryByTestId("from-slack-toggle")).toBeNull();
    const row = await screen.findByText("#general — check the deploy?");
    expect(screen.getAllByText("#general — check the deploy?")).toHaveLength(1);

    // …wearing the Slack logo in the row's indicator cluster.
    const cluster = row.closest(".group");
    expect(cluster?.querySelector('[data-logo="slack"]')).toBeTruthy();
  });
});

describe("New session button", () => {
  it("is a plain button (no \u25be picker \u2014 UX-029 moved the pick to the composer) starting the last-used coworker", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: { nav_layout: "flat" } },
    ]);
    render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch");

    expect(screen.queryByLabelText("Choose a persona")).toBeNull();
    fireEvent.click(screen.getByText("New session"));
    expect(baseProps.onNewSession).toHaveBeenCalledWith("cowork");
  });
});

describe("App version in the account menu", () => {
  // Placement is deliberate: the version lives in the account menu (the "about this app"
  // drawer alongside Settings / Activity / Help), NOT in the sidebar's brand lockup, which is
  // permanent chrome. vitest.config.ts pins __APP_VERSION__ to 9.9.9 so this is stable.
  it("is hidden until the account menu opens, then shows the build vite injected", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: { nav_layout: "flat" } },
    ]);
    render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch");

    expect(screen.queryByTestId("app-version")).toBeNull();
    fireEvent.click(screen.getByTestId("account-row"));

    const row = await screen.findByTestId("app-version");
    expect(row.textContent).toBe("Version 9.9.9");
    // Copyable for bug reports — a menu that sets user-select:none would defeat that.
    expect(row.className).toContain("select-text");
  });
});

// Observability P2 (OB-3): a session whose recorded turns have warnings you have not opened in
// the Trace panel's Issues tab carries a hollow amber ring; the server counts them
// (`issues_unseen` on the session list) and opening the Issues tab clears them.
describe("Sidebar unseen-issues ring", () => {
  it("shows the ring only on sessions with unseen issues, with the count in its title", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: { nav_layout: "flat" } },
    ]);
    const sessions = SESSIONS.map((s) => (s.session_id === "s-ops-1" ? { ...s, issues_unseen: 2 } : s));
    render(<Sidebar {...baseProps} sessions={sessions} />);
    await screen.findByText("incident watch");
    const rings = screen.getAllByTestId("issue-ring");
    expect(rings).toHaveLength(1);
    expect(rings[0].getAttribute("title")).toBe("2 issues in the trace you have not looked at");
    expect(rings[0].closest('[title="incident watch"], li, div')?.textContent).toContain("incident watch");
  });

  it("no unseen issues → no ring", async () => {
    stubFetch([
      { match: "/v1/personas", method: "GET", json: PERSONAS },
      { match: "/v1/settings", method: "GET", json: { nav_layout: "flat" } },
    ]);
    render(<Sidebar {...baseProps} />);
    await screen.findByText("incident watch");
    expect(screen.queryByTestId("issue-ring")).toBeNull();
  });
});
