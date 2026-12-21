import type { ModelPrices, ModelTiers } from "./modelPrice";
import type { GroupedQuestion, ProjectInfo, QuestionOption, SessionInfo, WsEvent } from "./types";
import type { DayBoundary, FeedbackWhere, RollupGroup, TurnFeedback, TurnFooter } from "./obs3";

declare const __COWORKER_DEV_TOKEN__: string;

// Endpoint resolution order: runtime-injected globals (Tauri sets `window.__COWORKER_HTTP__`
// for its dynamically-chosen sidecar port) → Vite env → the 127.0.0.1:8765 dev default. This
// keeps a single codebase: browser `npm run dev` hits 8765; the desktop shell hits its sidecar.
const httpBase = (): string =>
  (globalThis as any).__COWORKER_HTTP__ ||
  (import.meta as any).env?.VITE_COWORKER_HTTP ||
  "http://127.0.0.1:8765";
const wsBase = (): string =>
  (globalThis as any).__COWORKER_WS__ ||
  (import.meta as any).env?.VITE_COWORKER_WS ||
  "ws://127.0.0.1:8765";
const apiToken = (): string =>
  (globalThis as any).__COWORKER_API_TOKEN__ ||
  (import.meta as any).env?.VITE_COWORKER_API_TOKEN ||
  (typeof __COWORKER_DEV_TOKEN__ === "string" ? __COWORKER_DEV_TOKEN__ : "");

// All local REST calls pass through this module, so a module-local wrapper applies launch
// authentication without asking every endpoint helper to remember the security header.
const fetch = (
  input: RequestInfo | URL,
  init: RequestInit = {},
): Promise<Response> => {
  const headers = new Headers(init.headers);
  const token = apiToken();
  if (token) headers.set("X-OpenWorker-Token", token);
  return globalThis.fetch(input, { ...init, headers });
};

const openWebSocket = (url: string): WebSocket => {
  const token = apiToken();
  return token
    ? new WebSocket(url, ["openworker", token])
    : new WebSocket(url);
};

export interface Health {
  status: string;
  /** Sidecar build version (coworker/_version.py); absent on pre-1.0.7 servers. */
  version?: string;
  default_workspace: string | null;
  model: string;
}

export interface RecentWorkspace {
  path: string;
  name: string;
  exists: boolean;
}

export interface WorkspaceCommandTrust {
  workspace: string;
  requested_commands: string[];
  trusted: boolean;
  required: boolean;
  exists?: boolean;
}

export async function getHealth(): Promise<Health> {
  const res = await fetch(`${httpBase()}/v1/health`);
  return res.json();
}

export async function getRecentWorkspaces(): Promise<RecentWorkspace[]> {
  const res = await fetch(`${httpBase()}/v1/workspaces/recent`);
  return (await res.json()).workspaces ?? [];
}

/** Ask the LOCAL sidecar to open the OS folder picker — the browser GUI can't obtain absolute
 * paths from web file dialogs. Blocks until the user picks or cancels; null on cancel/unavailable. */
export async function pickFolderViaServer(): Promise<string | null> {
  try {
    const res = await fetch(`${httpBase()}/v1/workspaces/pick`, { method: "POST" });
    const d = await res.json();
    return d.ok && d.path ? d.path : null;
  } catch {
    return null;
  }
}

export async function openWorkspace(
  path: string,
  create = false,
): Promise<{
  path: string;
  ok: boolean;
  error?: string;
  git_branch?: string | null;
  command_trust?: WorkspaceCommandTrust;
  ignore_file?: {
    path: string;
    status: "created" | "existing" | "disabled" | "unavailable";
    error?: string;
  };
}> {
  const res = await fetch(`${httpBase()}/v1/workspaces/open`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path, create }),
  });
  return res.json();
}

/** UX-029 "Start in a temporary folder": create the conversation's temp dir at send time
 * (git-init'd for code-family work). Idempotent. */
export async function createTempWorkspace(
  sessionId: string,
  git = true,
): Promise<{ ok: boolean; path?: string; git?: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/workspaces/temp`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, git }),
  });
  return res.json();
}

/** UX-029 "Save as project…": move a session's temporary folder to a real location and
 * bind it as a first-class project. Callers reconnect afterwards. */
export async function saveSessionAsProject(
  sessionId: string,
  pathOrPayload:
    | string
    | { path?: string; name?: string; mode?: "auto" | "existing"; parent_dir?: string },
): Promise<{ ok: boolean; path?: string; project?: ProjectInfo; error?: string }> {
  const payload =
    typeof pathOrPayload === "string" ? { path: pathOrPayload, mode: "existing" } : pathOrPayload;
  const res = await fetch(
    `${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/save-as-project`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  return res.json();
}

export const PROJECTS_CHANGED = "ocw:projects-changed";
export function announceProjectsChanged(): void {
  window.dispatchEvent(new CustomEvent(PROJECTS_CHANGED));
}

export async function getProjects(
  includeArchived = true,
): Promise<{ projects: ProjectInfo[]; default_parent_dir: string }> {
  const q = includeArchived ? "" : "?include_archived=false";
  const res = await fetch(`${httpBase()}/v1/projects${q}`);
  const data = await res.json();
  return {
    projects: data.projects ?? [],
    default_parent_dir: data.default_parent_dir ?? "",
  };
}

export async function createProject(payload: {
  name: string;
  mode: "auto" | "existing";
  path?: string;
  parent_dir?: string;
  create?: boolean;
  default_agent?: string | null;
  instructions?: string | null;
}): Promise<{
  ok: boolean;
  project?: ProjectInfo;
  code?: string;
  existing?: ProjectInfo;
  error?: string;
}> {
  const res = await fetch(`${httpBase()}/v1/projects`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return res.json();
}

export async function updateProject(
  projectId: string,
  patch: {
    name?: string;
    path?: string;
    default_agent?: string | null;
    instructions?: string | null;
    pinned?: boolean;
    archived?: boolean;
  },
): Promise<{
  ok: boolean;
  project?: ProjectInfo;
  code?: string;
  existing?: ProjectInfo;
  error?: string;
}> {
  const res = await fetch(`${httpBase()}/v1/projects/${encodeURIComponent(projectId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  return res.json();
}

export async function deleteProject(
  projectId: string,
  deleteSessions = false,
): Promise<{ ok: boolean; project_id?: string; sessions_affected?: number; error?: string }> {
  const q = deleteSessions ? "?delete_sessions=true" : "";
  const res = await fetch(`${httpBase()}/v1/projects/${encodeURIComponent(projectId)}${q}`, {
    method: "DELETE",
  });
  return res.json();
}

export async function revealProject(projectId: string): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/projects/${encodeURIComponent(projectId)}/reveal`, {
    method: "POST",
  });
  return res.json();
}

export async function moveSessionToProject(
  sessionId: string,
  projectId: string | null,
): Promise<{ ok: boolean; session_id?: string; project_id?: string | null; workspace?: string; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ project_id: projectId }),
  });
  return res.json();
}

export async function getTrustedWorkspaces(): Promise<WorkspaceCommandTrust[]> {
  const res = await fetch(`${httpBase()}/v1/workspaces/trusted`);
  return (await res.json()).workspaces ?? [];
}

export async function setWorkspaceTrusted(
  path: string,
  trusted: boolean,
): Promise<{ ok: boolean; error?: string } & WorkspaceCommandTrust> {
  const res = await fetch(`${httpBase()}/v1/workspaces/trust`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path, trusted }),
  });
  return res.json();
}

export async function getSessions(workspace?: string): Promise<SessionInfo[]> {
  const q = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
  const res = await fetch(`${httpBase()}/v1/sessions${q}`);
  return (await res.json()).sessions ?? [];
}

// A structured connector-delivered inbound message (§3.1). Attached to the user message it framed,
// for display only — the model still sees the framed `content`; this drives the ConnectorMessageCard.
export interface MessageSource {
  connector: string; // platform id, e.g. "slack"
  kind: "channel" | "dm";
  channel_id: string; // e.g. "C0BD7KZ1AH5"
  channel_name: string; // resolved; may equal the id (e.g. "#ocw-test")
  sender_id: string;
  sender_name: string; // resolved; may equal the id
  ts: number; // epoch seconds
  text: string; // the RAW message (what the card shows)
  // Board wakes only (connector === "board"): the digest as structured rows, so
  // the BoardWakeCard renders collapsed summaries instead of re-parsing prose.
  board?: { rows: BoardWakeRow[] };
  // Background-subagent report deliveries (connector === "subagent"): the run it came from.
  title?: string;
  task_id?: string;
  status?: string;
  icon_seed?: number;
}

// One digest event on a board wake. `note` is a UI-clamped excerpt of a hand-off
// comment (the full text lives on the board).
export interface BoardWakeRow {
  kind: "assigned" | "claimed" | "moved" | "filed" | "comment" | "chat" | string;
  item?: number | null;
  title?: string;
  actor?: string;
  to?: string;
  note?: string;
}

// A transcript message from GET /v1/sessions/{id}/messages. Kept permissive (open shape) because
// itemsFromMessages reads several role-specific fields; `source` is the optional connector sidecar.
export interface ConversationMessage {
  role: string;
  content?: any;
  tool_calls?: any[];
  tool_call_id?: string;
  source?: MessageSource;
  // Token counts for the round-trip that produced an assistant message
  // ({model, input, output, cache_read, cache_write}); absent on older servers.
  usage?: import("./types").TurnUsage;
  timings?: import("./types").TurnTimings;
  [key: string]: any;
}

export async function getSessionMessages(sessionId: string): Promise<ConversationMessage[]> {
  const res = await fetch(`${httpBase()}/v1/sessions/${sessionId}/messages`);
  return (await res.json()).messages ?? [];
}

export async function renameSession(sessionId: string, title: string): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title }),
  });
  return res.json();
}

export async function setSessionFlags(
  sessionId: string,
  flags: { pinned?: boolean; archived?: boolean },
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(flags),
  });
  return res.json();
}

export async function deleteSession(sessionId: string): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
  return res.json();
}

// Agent teams (OPE-96): the session's board — items on the workspace-keyed space.
export interface BoardItem {
  id: number;
  title: string;
  description: string;
  criteria: string;
  state: "open" | "in_progress" | "blocked" | "review" | "done" | "canceled" | string;
  assignee: string;
  creator: string;
  refs: string[];
  links: { kind: string; item: number }[];
  // Blocked rows only: the latest blocker comment, clamped ("need tfvars…").
  blocker?: string;
}

export interface Board {
  space: string | null;
  name: string;
  items: BoardItem[];
}

export interface JournalCase {
  case: string;
  entries: number;
  last_ts: string;
}

export async function getBoard(sessionId: string): Promise<Board> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/board`);
  return res.json();
}

// One event in an item's merged timeline (the detail pane renders the item's
// whole story: filed → assigned/claimed → moves → comments, with attachments).
export interface BoardTimelineEvent {
  seq: number;
  ts: string;
  actor: string;
  kind: "created" | "assigned" | "claimed" | "moved" | "comment" | string;
  to?: string;
  assignee?: string;
  body?: string;
  refs?: string[];
}

export type BoardItemDetail = BoardItem & { timeline?: BoardTimelineEvent[] };

export async function getBoardItem(
  sessionId: string,
  id: number,
): Promise<BoardItemDetail | { error: string }> {
  const res = await fetch(
    `${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/board/item?id=${id}`,
  );
  return res.json();
}

// Attachment bytes → an object URL for <img>. The module fetch wrapper carries
// the sidecar token, which a bare <img src> cannot.
export async function fetchBoardAttachment(
  sessionId: string,
  stored: string,
): Promise<string | null> {
  const res = await fetch(
    `${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/board/attachment?name=${encodeURIComponent(stored)}`,
  );
  if (!res.ok) return null;
  return URL.createObjectURL(await res.blob());
}

// A pure note on an item — never changes state; the assignee hears it via its feed.
export async function boardComment(
  sessionId: string,
  item: number,
  body: string,
): Promise<{ ok?: boolean; error?: string }> {
  const res = await fetch(
    `${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/board/comment`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ item, body }),
    },
  );
  return res.json();
}

export async function boardTransition(
  sessionId: string,
  item: number,
  to: string,
  comment = "",
): Promise<BoardItem | { error: string }> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/board/transition`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ item, to, comment }),
  });
  return res.json();
}

export interface ChatMessage {
  seq: number;
  ts: string;
  author: string;
  author_role: "user" | "lead" | "worker" | string;
  text: string;
  mentions: string[];
}

export interface TeamChat {
  enabled: boolean;
  team_id?: string;
  members: { name: string; persona: string; role: string }[];
  messages: ChatMessage[];
}

export async function getTeamChat(teamId: string): Promise<TeamChat> {
  const res = await fetch(`${httpBase()}/v1/teams/${encodeURIComponent(teamId)}/chat`);
  return res.json();
}

export async function postTeamChat(teamId: string, text: string): Promise<ChatMessage | { error: string }> {
  const res = await fetch(`${httpBase()}/v1/teams/${encodeURIComponent(teamId)}/chat`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
  });
  return res.json();
}

export async function getJournalCases(): Promise<JournalCase[]> {
  const res = await fetch(`${httpBase()}/v1/teams/journal`);
  return (await res.json()).cases ?? [];
}

export interface ArtifactInfo {
  path: string; // scratch-relative, or absolute (forward-slashed) for the other roots
  abs_path?: string; // absolute — what "Copy path" copies
  name: string;
  kind: "markdown" | "html" | "image" | "code" | "text" | string;
  size: number;
  modified_at: number;
  // Which of the session's roots the file sits in, by the same label the Files section
  // shows ("workspace", "scratch", a granted folder's name). Files outside scratch now
  // list too, and the row says where — relative paths resolve to the workspace, so most
  // of what the agent produces is not in scratch at all.
  root?: string;
  // Which rail surface opened it — drives the viewer's breadcrumb ("Artifacts" vs
  // "Files"). Absent = artifacts (UX-037).
  origin?: "artifacts" | "files";
}

export interface ArtifactContent {
  ok: boolean;
  error?: string;
  path: string;
  kind: string;
  content?: string;
  data_url?: string;
  truncated?: boolean;
  // kind === "folder": a directory listing (models sometimes link a whole package dir).
  entries?: { name: string; dir: boolean; size: number }[];
}

export async function getArtifacts(sessionId: string): Promise<ArtifactInfo[]> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/artifacts`);
  return (await res.json()).artifacts ?? [];
}

export async function readArtifact(sessionId: string, path: string): Promise<ArtifactContent> {
  const q = new URLSearchParams({ path });
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/artifacts/read?${q.toString()}`);
  return res.json();
}

/** Show the artifact in the OS file manager ("reveal") or open it with its default app ("open"). */
export async function revealArtifact(
  sessionId: string,
  path: string,
  mode: "reveal" | "open" = "reveal",
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/artifacts/reveal`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path, mode }),
  });
  return res.json();
}

// -- session roots (orphan Cowork: scratch + added folders) -------------------
export interface RootInfo {
  path: string;
  writable: boolean;
  label: string;
  primary: boolean;
  exists: boolean;
}

export async function getRoots(sessionId: string): Promise<RootInfo[]> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/roots`);
  return (await res.json()).roots ?? [];
}

// -- background subagents: the rail's Subagents section registry view ----------
export interface AgentTaskInfo {
  id: string;
  label: string;
  task: string;
  mode: string; // "read_only" | "inherit"
  status: string; // running | waiting | done | error | canceled
  note?: string;
  created: number;
  finished?: number | null;
  usage?: Record<string, { input: number; output: number; cache_read: number; cache_write: number; turns: number }>;
  icon_seed?: number;
}

export async function getAgentTasks(sessionId: string): Promise<AgentTaskInfo[]> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/tasks`);
  return (await res.json()).agents ?? [];
}

export async function addRoot(
  sessionId: string,
  path: string,
  writable: boolean,
): Promise<{ ok: boolean; error?: string; roots?: RootInfo[] }> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/roots`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path, writable }),
  });
  return res.json();
}

export async function removeRoot(
  sessionId: string,
  path: string,
): Promise<{ ok: boolean; error?: string; roots?: RootInfo[] }> {
  const q = new URLSearchParams({ path });
  const res = await fetch(
    `${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/roots?${q.toString()}`,
    { method: "DELETE" },
  );
  return res.json();
}

// -- MCP servers --------------------------------------------------------------
export interface McpServer {
  name: string;
  enabled: boolean;
  transport: string;
  requires_approval: boolean;
  // "connected" | "configured" | "disabled" | and for auth:"oauth" servers:
  // "needs_auth" (no tokens yet) | "authorizing" (browser sign-in in flight)
  status: string;
  auth?: "oauth" | null;
  // http server whose anonymous connect hit a 401/403 — offer OAuth sign-in.
  auth_hint?: boolean;
  // Epoch seconds of the last successful explicit Test (persisted server-side).
  last_test_at?: number | null;
  last_error?: string | null;
  tool_count: number | null;
  config: Record<string, any>;
}

export async function getMcpServers(): Promise<McpServer[]> {
  const res = await fetch(`${httpBase()}/v1/mcp`);
  return (await res.json()).servers ?? [];
}

/** What every MCP write answers with. A refusal is NOT a thrown error and not an
 * empty reply: the server writes nothing when `mcp.json` cannot be read (it would
 * otherwise rewrite the file from an empty base and drop the user's other servers),
 * and says so here. `code` is the stable machine reason the UI translates on, `error`
 * the English fallback — same contract as a refused persona write. Callers must check
 * `ok`; swallowing it here is what made the failure silent. */
export interface McpWriteResult {
  ok: boolean;
  name?: string;
  code?: string;
  error?: string;
  // Delete only: false when the server was already gone. Still `ok` — deleting is
  // idempotent, the user asked for it to be gone and it is.
  existed?: boolean;
}

export async function addMcpServer(
  name: string,
  config: Record<string, any>,
): Promise<McpWriteResult> {
  const res = await fetch(`${httpBase()}/v1/mcp`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, config }),
  });
  return res.json();
}

export async function patchMcpServer(
  name: string,
  changes: Record<string, any>,
): Promise<McpWriteResult> {
  const res = await fetch(`${httpBase()}/v1/mcp/${encodeURIComponent(name)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(changes),
  });
  return res.json();
}

export async function deleteMcpServer(name: string): Promise<McpWriteResult> {
  const res = await fetch(`${httpBase()}/v1/mcp/${encodeURIComponent(name)}`, { method: "DELETE" });
  return res.json();
}

export async function getMcpTools(
  name: string,
): Promise<{ ok: boolean; error?: string; tools: { name: string; description: string }[] }> {
  const res = await fetch(`${httpBase()}/v1/mcp/${encodeURIComponent(name)}/tools`);
  return res.json();
}

export async function reloadMcp() {
  const res = await fetch(`${httpBase()}/v1/mcp/reload`, { method: "POST" });
  return res.json();
}

/** Connect one MCP server now. For OAuth servers this opens the system browser;
 * poll getMcpServers() for the status flip (authorizing → connected / needs_auth). */
export async function connectMcp(name: string): Promise<{ ok: boolean; started?: boolean }> {
  const res = await fetch(`${httpBase()}/v1/mcp/${encodeURIComponent(name)}/connect`, {
    method: "POST",
  });
  return res.json();
}

/** Drop the connection and forget the stored OAuth tokens. */
export async function signoutMcp(name: string): Promise<{ ok: boolean }> {
  const res = await fetch(`${httpBase()}/v1/mcp/${encodeURIComponent(name)}/signout`, {
    method: "POST",
  });
  return res.json();
}

// -- connectors ---------------------------------------------------------------
export interface ConnectorField {
  key: string;
  label: string;
  secret: boolean;
  required: boolean;
  help: string;
  placeholder: string;
}

// A message from a sender not (yet) on the allow-list — parked instead of dropped (§19).
export interface ParkedMessage {
  id: string;
  platform: string;
  chat_id: string;
  chat_name: string | null;
  user_id: string;
  user_name: string | null;
  chat_type: string;
  text: string;
  ts: number;
  team_id?: string | null; // workspace (managed Slack relay); null on manual Socket Mode
}

// One connected Slack workspace (managed relay is multi-workspace; ids are workspace-scoped,
// so each workspace carries its OWN allow-list).
export interface SlackWorkspace {
  team_id: string;
  account: string;
  domain?: string; // slack.com subdomain — unique even when display names collide
  allowed_users: string[];
  allow_all: boolean;
  allowed_user_names?: Record<string, string | null>;
  approval_owner_ids?: string[];
  approval_owner_names?: Record<string, string | null>;
  // Who installed this workspace (authed_user) — pre-added to the allow-list on
  // connect (UX-027); the GUI marks their chip "you" and keys the setup card copy.
  installer_user_id?: string;
  installer_name?: string;
}

// One connected GitHub App installation (managed relay is multi-installation;
// sender logins are global but each installation keeps its OWN allow-list).
export interface GithubInstallation {
  installation_id: string;
  account_login: string; // the org/user the App is installed on
  account_type: string; // "Organization" | "User"
  repo_selection: string; // "all" | "selected"
  github_login: string; // the connecting user's own login
  allowed_users: string[]; // sender logins allowed to trigger work
  allow_all: boolean;
}

// One connected HubSpot portal (multi-portal: `hubspot:portal:<hub_id>` profiles).
export interface HubSpotPortal {
  hub_id: string;
  name: string;
  sandbox: boolean;
  default: boolean;
  managed: boolean;
  access: "read" | "write" | ""; // consent tier granted ("" = manual token, unknown)
}

// One connected Google account (multi-account: `gmail:account:<email>` /
// `google_calendar:account:<email>` profiles — same shape for both).
export interface GmailAccount {
  email: string;
  default: boolean;
  managed: boolean;
  scopes: string;
  needs_reauth: boolean;
}

// "Never show agents" — enforced locally in the tool layer; agents see silent
// omissions, the user sees counts on tool cards + Activity rows.
export interface GmailFilters {
  senders: string[];
  labels: string[];
}

// One account of a generic multi-account connector (`<name>:account:<id>`
// profiles — Notion workspaces, PostHog projects, …). Gmail/Calendar predate
// the generic layer and keep their email-keyed shape above.
export interface AccountRow {
  account_id: string;
  name: string; // display identity captured at connect (workspace name, email, …)
  default: boolean;
  managed: boolean;
}

export interface Connector {
  name: string;
  title: string;
  icon: string;
  blurb: string;
  // Pre-connect detail page copy (UX-DECISIONS §38): optional About paragraph
  // (empty → group omitted) + honest Access bullets.
  about?: string;
  access?: string[];
  auth: string;
  two_way: boolean;
  // Chat-platform capability, narrower than two_way: sessions can subscribe to channels.
  channels: boolean;
  available: boolean;
  fields: ConnectorField[];
  instructions: string[];
  connected: boolean;
  account: string | null;
  enabled: boolean;
  brand_color: string; // hex brand color, e.g. "#611f69" (fallback gray "#6b7280")
  logo: string; // stable logo id keyed into the frontend registry (empty → fallback glyph)
  aliases?: string[]; // extra typeahead terms ("calendar" surfaces Outlook)
  mcp?: boolean; // MCP-backed one-click (vendor-hosted MCP + local OAuth — no cloud sign-in)
  allowed_users: string[]; // the allow-list (managed inline in the Connectors tab)
  allowed_user_names?: Record<string, string | null>; // id → display name (people directory)
  approval_owner_ids?: string[]; // Manual Slack / Telegram: humans allowed to resolve approvals
  approval_owner_names?: Record<string, string | null>;
  recent?: RecentSender[]; // recently-seen senders on a connected two-way connector
  unauthorized?: ParkedMessage[]; // parked messages from unallowed senders (§19)
  tools: ConnectorTool[];
  managed: boolean; // one-click managed OAuth available (needs cloud sign-in)
  managed_paused?: boolean; // one-click temporarily off (e.g. Google CASA pending) — badge "Coming soon"
  managed_profile: boolean; // current profile came from managed OAuth (vs manual paste)
  mode?: string; // "relay" for the managed cloud path; "" for manual/token connect
  workspaces?: SlackWorkspace[]; // Slack only: connected workspaces (managed relay)
  // Gmail/Calendar: email-keyed rows; generic account connectors (notion,
  // attio, posthog, …): AccountRow. The detail pages narrow by connector.
  accounts?: GmailAccount[] | AccountRow[];
  filters?: GmailFilters; // Gmail only: "Never show agents" senders/labels
  portals?: HubSpotPortal[]; // HubSpot only: connected portals (multi-portal)
  hidden_fields?: string[]; // HubSpot only: properties stripped from agent reads
  installations?: GithubInstallation[]; // GitHub only: App installations (managed relay)
}

// --- OpenWorker Cloud (optional sign-in; manual token paste always works) ---

export interface CloudStatus {
  signed_in: boolean;
  account: string;
  user_id: string;
  telemetry_enabled?: boolean; // Phase 5 opt-out; signed-out users send nothing regardless
}

/** Flip the product-telemetry preference (local; only meaningful when signed in). */
export async function setCloudTelemetry(
  enabled: boolean,
): Promise<{ ok: boolean; telemetry_enabled?: boolean }> {
  const res = await fetch(`${httpBase()}/v1/cloud/telemetry`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
  return res.json();
}

export async function getCloudStatus(): Promise<CloudStatus> {
  const res = await fetch(`${httpBase()}/v1/cloud/status`);
  return res.json();
}

export async function cloudLogin(): Promise<{ ok: boolean }> {
  // The sidecar opens the system browser; the GUI just polls status after.
  const res = await fetch(`${httpBase()}/v1/cloud/login`, { method: "POST" });
  return res.json();
}

/** Poll cloud status until the browser sign-in lands (or the bound runs out).
 *
 * Fast 500ms polls for the first 20s — the moment the user finishes in the
 * browser they're staring at the app waiting for it to flip, and a 2s interval
 * reads as "sign-in is slow" (owner complaint, 2026-07-16) — then relaxes to 2s
 * for the long tail (~2min total). Calls `onDone` with the signed-in status, or
 * null when it timed out. Returns a cancel function (call on unmount). */
export function waitForCloudSignIn(
  onDone: (s: CloudStatus | null) => void,
): () => void {
  let cancelled = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let polls = 0;
  const tick = async () => {
    polls += 1;
    const s = await getCloudStatus().catch(() => null);
    if (cancelled) return;
    if (s?.signed_in) return onDone(s);
    if (polls >= 90) return onDone(null); // 40×500ms + 50×2s ≈ 2min
    timer = setTimeout(tick, polls < 40 ? 500 : 2000);
  };
  timer = setTimeout(tick, 500);
  return () => {
    cancelled = true;
    if (timer) clearTimeout(timer);
  };
}

export async function cloudLogout(): Promise<{ ok: boolean }> {
  const res = await fetch(`${httpBase()}/v1/cloud/logout`, { method: "POST" });
  return res.json();
}

/** Today's usage against today's ceilings, as the relay reports it.
 *  In every limit, -1 means unlimited and 0 means suspended. */
export interface RelayQuota {
  limits: { rpm: number; rpd: number; tpd: number };
  used: { minuteRequests: number; dayRequests: number; dayTokens: number };
  /** Seconds until the daily buckets reset (local midnight in Asia/Shanghai). */
  resets_in: number;
}

/** Sign-in state for the company Gemini relay (Cloudflare Access one-time PIN). */
export interface RelayStatus {
  signed_in: boolean;
  email: string;
  name: string;
  dept: string;
  role: string;
  expires_at: string;
  /** Relay base URL currently in effect. */
  relay: string;
  /** Signing in only says who you are — the relay still refuses a caller with no Gemini
   *  key of their own. False means setup is half-done. */
  has_api_key: boolean;
  /** The stored token was issued by a different relay than the one now configured. */
  stale_relay: boolean;
  /** Only present when `verify` reached the relay and it answered. */
  quota?: RelayQuota | null;
  /** Only set when `verify` asked the relay and the answer wasn't a clean yes. */
  verify_error?: string;
}

/** `verify` costs a round trip to the relay but is the only way to notice a revoked
 *  account — the token stays on disk either way. Use it on mount, not on every poll. */
export async function getRelayStatus(verify = false): Promise<RelayStatus> {
  const res = await fetch(`${httpBase()}/v1/relay/status${verify ? "?verify=1" : ""}`);
  return res.json();
}

export async function relayLogin(): Promise<{ ok: boolean; login_url?: string; error?: string }> {
  // The sidecar opens the system browser; the GUI just polls status after.
  const res = await fetch(`${httpBase()}/v1/relay/login`, { method: "POST" });
  return res.json();
}

/** Poll relay status until the browser sign-in lands (or the bound runs out).
 *
 * Same cadence as waitForCloudSignIn, and for the same reason: right after finishing in
 * the browser the user is staring at the app waiting for it to flip. Calls `onDone` with
 * the signed-in status, or null when it timed out. Returns a cancel function. */
export function waitForRelaySignIn(
  onDone: (s: RelayStatus | null) => void,
): () => void {
  let cancelled = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let polls = 0;
  const tick = async () => {
    polls += 1;
    const s = await getRelayStatus().catch(() => null);
    if (cancelled) return;
    if (s?.signed_in) return onDone(s);
    if (polls >= 90) return onDone(null); // 40×500ms + 50×2s ≈ 2min
    timer = setTimeout(tick, polls < 40 ? 500 : 2000);
  };
  timer = setTimeout(tick, 500);
  return () => {
    cancelled = true;
    if (timer) clearTimeout(timer);
  };
}

export async function relayLogout(): Promise<{ ok: boolean }> {
  const res = await fetch(`${httpBase()}/v1/relay/logout`, { method: "POST" });
  return res.json();
}

/** Cloudflare AI Gateway sign-in (Access Managed OAuth). Same shape as the relay above,
 *  minus the quota block — the gateway meters spend on Cloudflare's side, not ours. */
export interface GatewayStatus {
  signed_in: boolean;
  /** A browser sign-in is open right now. */
  pending: boolean;
  /** Unix seconds; 0 when the server did not state one. */
  expires_at: number;
  registered: boolean;
  error?: string;
  /** Still on the old `cloudflared` paste. Signed in is strictly better, but this stops
   *  the pane nagging someone who is, in fact, working. */
  pasted_session: boolean;
}

export async function getGatewayStatus(): Promise<GatewayStatus> {
  const res = await fetch(`${httpBase()}/v1/aigw/status`);
  return res.json();
}

export async function gatewayLogin(): Promise<{
  ok: boolean;
  login_url?: string;
  error?: string;
}> {
  // The sidecar opens the system browser; the GUI just polls status after. No address to
  // send — the company gateway is baked into the sidecar (DEFAULT_BASE_URL).
  const res = await fetch(`${httpBase()}/v1/aigw/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  return res.json();
}

/** Poll until the browser sign-in lands (or the bound runs out). Mirrors
 *  waitForRelaySignIn: fast at first, because the user is watching. */
export function waitForGatewaySignIn(
  onDone: (s: GatewayStatus | null) => void,
): () => void {
  let cancelled = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let polls = 0;
  const tick = async () => {
    polls += 1;
    const s = await getGatewayStatus().catch(() => null);
    if (cancelled) return;
    if (s?.signed_in) return onDone(s);
    if (polls >= 90) return onDone(null); // 40×500ms + 50×2s ≈ 2min
    timer = setTimeout(tick, polls < 40 ? 500 : 2000);
  };
  timer = setTimeout(tick, 500);
  return () => {
    cancelled = true;
    if (timer) clearTimeout(timer);
  };
}

export async function gatewayLogout(): Promise<{ ok: boolean }> {
  const res = await fetch(`${httpBase()}/v1/aigw/logout`, { method: "POST" });
  return res.json();
}

export async function connectManaged(
  name: string,
  options?: { access?: "read" | "write" },
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/${encodeURIComponent(name)}/connect-managed`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // `access` names a broker-defined consent tier (hubspot read | write).
      // GitHub needs no flow choice: the broker is authorize-first — one connect
      // links an existing App installation or redirects on to the install page.
      body: JSON.stringify({
        ...(options?.access ? { access: options.access } : {}),
      }),
    },
  );
  const out = (await res.json()) as { ok: boolean; error?: string };
  if (out?.ok) announceConnectStarted(name);
  return out;
}

// Fired when a managed (browser OAuth) connect has started: the consent finishes in the
// system browser, so the Connectors page watches that connector closely until its
// accounts change instead of waiting for its regular 5s poll.
export const CONNECT_STARTED = "coworker:connect-started";
export function announceConnectStarted(name: string) {
  window.dispatchEvent(new CustomEvent(CONNECT_STARTED, { detail: name }));
}

/** One-click connect for an MCP-backed connector (monday, asana, jira): the sidecar
 * opens the vendor's sign-in in the browser (local OAuth, no cloud account needed);
 * poll getConnectors until the card flips to connected. */
export async function connectMcpBacked(name: string): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/${encodeURIComponent(name)}/mcp-connect`,
    { method: "POST" },
  );
  return res.json();
}

export interface WeixinQrStatus {
  state: string;
  qr?: string | null;
  error?: string | null;
  account?: string | null;
  refreshes?: number;
}

/** Start (or restart) the personal-WeChat QR login session. Fully local: the
 * sidecar drives Tencent's iLink QR flow in a background task and renders the
 * QR server-side; poll getWeixinQrStatus for the image and progress. */
export async function weixinQrLogin(): Promise<{ ok: boolean; started?: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/connectors/weixin/qr-login`, {
    method: "POST",
  });
  return res.json();
}

export async function getWeixinQrStatus(): Promise<WeixinQrStatus> {
  const res = await fetch(`${httpBase()}/v1/connectors/weixin/qr-status`);
  return res.json();
}

export interface ConnectorTool {
  name: string;
  label: string;
  kind: "read" | "write" | string;
  description: string;
  enabled: boolean;
  requires_approval: boolean;
}

export async function getConnectors(): Promise<Connector[]> {
  const res = await fetch(`${httpBase()}/v1/connectors`);
  return (await res.json()).connectors ?? [];
}

export async function connectConnector(
  name: string,
  fields: Record<string, string>,
): Promise<{ ok: boolean; account?: string; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/connectors/${encodeURIComponent(name)}/connect`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ fields }),
  });
  return res.json();
}

export async function disconnectConnector(name: string): Promise<{ ok: boolean }> {
  const res = await fetch(`${httpBase()}/v1/connectors/${encodeURIComponent(name)}/disconnect`, {
    method: "POST",
  });
  return res.json();
}

export async function updateConnectorTools(
  name: string,
  enabled: Record<string, boolean>,
): Promise<{ ok: boolean; error?: string; tools?: Record<string, boolean> }> {
  const res = await fetch(`${httpBase()}/v1/connectors/${encodeURIComponent(name)}/tools`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
  return res.json();
}

export interface AuditEvent {
  id: number;
  timestamp: string;
  session_id: string;
  agent: string;
  workspace: string;
  connector: string;
  tool: string;
  stage: string;
  status: string;
  approval: string;
  args: Record<string, any>;
  result_preview: string;
  reason: string;
  resource: string;
  call_id?: string;
}

export async function getAudit(params: {
  limit?: number;
  session_id?: string;
  connector?: string;
  tool?: string;
  call_id?: string;
} = {}): Promise<AuditEvent[]> {
  const q = new URLSearchParams();
  if (params.limit) q.set("limit", String(params.limit));
  if (params.session_id) q.set("session_id", params.session_id);
  if (params.connector) q.set("connector", params.connector);
  if (params.tool) q.set("tool", params.tool);
  if (params.call_id) q.set("call_id", params.call_id);
  const res = await fetch(`${httpBase()}/v1/audit${q.toString() ? "?" + q.toString() : ""}`);
  return (await res.json()).events ?? [];
}

export interface BrowserState {
  open: boolean;
  url: string;
  title: string;
  status: string;
  last_action: string;
  last_result: string;
  last_error: string;
  screenshot_data_url: string;
  updated_at: string | null;
  controls: any[];
}

export async function getBrowserState(): Promise<BrowserState> {
  const res = await fetch(`${httpBase()}/v1/browser/state`);
  return res.json();
}

export async function takeBrowserScreenshot(): Promise<BrowserState & { ok?: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/browser/screenshot`, { method: "POST" });
  return res.json();
}

export async function closeBrowser(): Promise<{ ok?: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/browser/close`, { method: "POST" });
  return res.json();
}

// -- settings (model API key, default model, onboarding) ----------------------
export interface SurfaceVisibility {
  cowork: boolean; // always true
  chat: boolean;
  code: boolean;
}

export interface ModelSettings {
  provider: string;
  model: string;
  models: string[];
  has_key: boolean;
  model_ready: boolean; // can the default model's provider actually run (any provider)?
  // Why model_ready is false when it is not simply "no provider connected". A stable code
  // the GUI words itself; today only "default_model_gone": the default is a company-gateway
  // model that is no longer on this person's server list (nothing was substituted for it —
  // they are asked to choose again). null/absent otherwise, and on older backends.
  model_notice?: "default_model_gone" | null;
  source: "env" | "store" | null;
  onboarded: boolean;
  surfaces: SurfaceVisibility;
  scratch_base: string;
  // Feature worktrees (Code coworker): present on servers that ship them.
  worktree_location?: "in_repo" | "sibling" | "custom";
  worktree_custom_dir?: string;
  worktree_branch_prefix?: string;
  worktree_fetch_first?: boolean;
  worktree_cleanup_on_archive?: boolean;
  worktree_prune_days?: number;
  worktree_setup_command?: string;
  // Real, resolved absolute path Settings should display and every session actually
  // provisions under right now — may differ from `scratch_base` above when the configured
  // value is unwritable (auto-degraded to the default; see `scratch_base_error`). Optional
  // so the GUI is robust to an older backend that hasn't shipped item 6 yet.
  scratch_base_effective?: string;
  // Non-null when the configured (or even default) scratch base couldn't be created/written
  // to — a human-readable (Chinese) reason to show as a warning. Null/absent = healthy.
  scratch_base_error?: string | null;
  secrets_path: string;  // OS-native on-disk location the server reports (not hardcoded)
  // Sidebar layout preference (§7): "flat" = the persona accordions / today's list; "grouped" =
  // bounded per-persona cards. Defaults to "flat" (absent → flat) so the GUI is robust to an older
  // backend that hasn't shipped the field yet.
  nav_layout?: "flat" | "grouped";
  // Sidebar: sessions shown per group before "Show more" (default 5, 1–50).
  sessions_peek?: number;
  // Composer: show the context-window fill bar (default FALSE; absent → the chip shows
  // the session total). The usage popover keeps both numbers regardless.
  context_bar?: boolean;
  // Create a standard .ignore once when a project folder is opened (default true).
  auto_workspace_ignore?: boolean;
  // Auto-Approve mode (spec §1.5): the feature flag that offers the reviewer mode, and its
  // shadow-eval sibling. Both default FALSE and are absent on older backends — the composer
  // hides the Auto-Approve mode entry unless auto_approve is explicitly true.
  auto_approve?: boolean;
  auto_approve_shadow?: boolean;
  // Curated-matrix display names ({full id → "GLM-5.2 · via Together"}); custom models absent.
  model_labels?: Record<string, string>;
  // {full id → context window in tokens}, verified matrix entries only — drives the
  // composer's context-fill meter (absent id → the meter hides). Optional for older backends.
  model_context_windows?: Record<string, number>;
  // {full id → the display label of the same-tier model the AI Gateway falls back to when
  // the shared pool rate-limits this one}. Only gateway models with a Dynamic Route appear;
  // absent on older backends and while the rollback switch is off.
  model_fallbacks?: Record<string, string>;
  // Company AI Gateway only, as its guard lists them: {full id → price in USD per 1M
  // input / output tokens} — a side the guard did not price is missing, an unpriced model
  // is not in the map — and {full id → "limited"} for models the administrator opened to
  // the 总经理 / 管理员 roles only. The model lists show a price hint / "Restricted" tag
  // for exactly what is here; absent on older backends and empty off-gateway.
  model_prices?: ModelPrices;
  model_tiers?: ModelTiers;
  // Token savings (PDF attachments): fallback for models without native PDF support,
  // and attach-time thresholds. Optional so the GUI is robust to an older backend.
  pdf_fallback?: "text" | "images";
  pdf_max_pages?: number; // default 20, 1–100
  pdf_max_mb?: number; // default 10, 1–10
  // Auto-compaction of long histories: the trigger ratio is a FIXED industry default and
  // the context window is read from the model's own metadata, so the ratio is reported
  // read-only (no cap field anymore). `compaction_model` pins the summarizer ("" → the
  // session's own model). Optional so the GUI is robust to an older backend.
  compaction_threshold_pct?: number; // read-only display, e.g. 0.8
  compaction_model?: string;
  // 开工前核对 (coworker/guidance.py): on/off (default off) + the diagnosis-model pin
  // ("" → the session model's cheap sibling). Optional for an older backend.
  guidance_enabled?: boolean;
  guidance_model?: string;
  // Composer "Enhance prompt": the model pin ("" → the session's own model, which also
  // stays the fallback when the pinned model fails). Optional for an older backend.
  enhance_model?: string;
}

export interface PdfSettings {
  pdf_fallback: "text" | "images";
  pdf_max_pages: number;
  pdf_max_mb: number;
}

/** Persist the Token-savings PDF settings (fallback mode + attach thresholds). */
export async function setPdfSettings(
  patch: Partial<PdfSettings>,
): Promise<{ ok: boolean; error?: string } & Partial<PdfSettings>> {
  const res = await fetch(`${httpBase()}/v1/settings/pdf`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  return res.json();
}

export interface CompactionSettings {
  // The only remaining writable knob: the summarizer-model pin ("" → session's own model).
  // The trigger ratio is fixed and the token cap is a config.toml/env power-user setting,
  // so neither is sent from the GUI.
  compaction_model: string;
}

/** Pin the summarizer model ("" → the session's own model). */
export async function setCompactionSettings(
  patch: Partial<CompactionSettings>,
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/settings/compaction`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  return res.json();
}

export interface GuidanceSettings {
  guidance_enabled: boolean;
  guidance_model: string;
}

/** Persist the 开工前核对 (pre-flight) overrides: on/off + the diagnosis-model pin. */
export async function setGuidanceSettings(
  patch: Partial<GuidanceSettings>,
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/settings/guidance`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  return res.json();
}

/** Pin the model the composer's "Enhance prompt" button uses ("" → the session's own). */
export async function setEnhanceSettings(
  enhanceModel: string,
): Promise<{ ok: boolean; error?: string; model?: string }> {
  const res = await fetch(`${httpBase()}/v1/settings/enhance`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enhance_model: enhanceModel }),
  });
  return res.json();
}

/** Local page/size probe for a PDF data URL — the composer's attach-time threshold check. */
export async function inspectPdf(
  dataUrl: string,
): Promise<{ ok: boolean; pages?: number; bytes?: number; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/attachments/inspect-pdf`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ data_url: dataUrl }),
  });
  return res.json();
}

export interface EnhancePromptResult {
  ok: boolean;
  text?: string;
  error?: string;
  /** Which failure this was, when the backend can name it ("timeout" — the model did not
   * answer inside the one-shot budget). Lets the composer show copy that says what to do
   * next instead of the generic "try again"; `error` itself is server-side wording in one
   * language and is never rendered. */
  reason?: string;
}

/** Composer "Enhance prompt" button — one one-shot, session-agnostic rewrite (rides the same
 * provider-proxy channel as autotitle, so it works even on a still-unsaved draft session).
 * Deliberately NOT try/caught: an AbortError (the user cancelled) and network errors are left
 * to propagate to the caller, which is how it tells them apart from a backend `ok:false`
 * (still an HTTP 200 — see the caller's `!r.ok` check). */
export async function enhancePrompt(
  text: string,
  model?: string,
  signal?: AbortSignal,
): Promise<EnhancePromptResult> {
  const res = await fetch(`${httpBase()}/v1/prompt/enhance`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text, model }),
    signal,
  });
  return res.json();
}

// -- Settings > Customize > Web search -----------------------------------------------
// One provider is active; every provider keeps its own key in the machine's secret store
// (never returned here, only whether one exists and where it came from).
export type WebSearchProviderInfo = {
  name: string;
  display_name: string;
  key_mode: "none" | "optional" | "required";
  key_url: string;
  has_key: boolean;
  key_source: "store" | "env" | null;
  // The environment variable the key comes from, when key_source is "env".
  key_env: string;
  // Whether `web_fetch` can read pages through this provider (Tavily).
  supports_fetch: boolean;
};
export type WebSearchInfo = {
  provider: string;
  fetch_via_provider: boolean;
  providers: WebSearchProviderInfo[];
};
export type WebSearchResult = { ok: boolean; error?: string } & Partial<WebSearchInfo>;

const webSearchJson = (method: string, body?: unknown): RequestInit => ({
  method,
  ...(body === undefined
    ? {}
    : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
});

export async function getWebSearch(): Promise<WebSearchInfo> {
  const res = await fetch(`${httpBase()}/v1/web-search`);
  if (!res.ok) throw new Error(`web-search: ${res.status}`);
  return res.json();
}

/** Make `name` the active search service. A 400 (a keyed service with no key) comes back
 * as `{ok: false, error}` with the server's plain message. */
export async function setWebSearchProvider(name: string): Promise<WebSearchResult> {
  const res = await fetch(`${httpBase()}/v1/web-search`, webSearchJson("POST", { provider: name }));
  return res.json();
}

/** "Test and save": the server runs one search with the key before storing it. */
export async function setWebSearchKey(name: string, apiKey: string): Promise<WebSearchResult> {
  const res = await fetch(
    `${httpBase()}/v1/web-search/keys/${encodeURIComponent(name)}`,
    webSearchJson("PUT", { api_key: apiKey }),
  );
  return res.json();
}

export async function clearWebSearchKey(name: string): Promise<WebSearchResult> {
  const res = await fetch(
    `${httpBase()}/v1/web-search/keys/${encodeURIComponent(name)}`,
    webSearchJson("DELETE"),
  );
  return res.json();
}

/** "Fetch pages through the search service": honoured while the active provider offers it. */
export async function setFetchViaProvider(enabled: boolean): Promise<WebSearchResult> {
  const res = await fetch(`${httpBase()}/v1/web-search/fetch-via-provider`, webSearchJson("POST", { enabled }));
  return res.json();
}

/** Persist whether the composer shows the context-window fill bar. */
export async function setContextBar(
  shown: boolean,
): Promise<{ ok: boolean; context_bar?: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/settings/context-bar`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ context_bar: shown }),
  });
  return res.json();
}

export async function setAutoWorkspaceIgnore(
  enabled: boolean,
): Promise<{ ok: boolean; auto_workspace_ignore?: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/settings/workspace-ignore`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ auto_workspace_ignore: enabled }),
  });
  return res.json();
}

type AutoApproveResult = {
  ok: boolean;
  auto_approve?: boolean;
  auto_approve_shadow?: boolean;
  error?: string;
};

/** Toggle the Auto-Approve feature flag (spec §1.5); applies to the next session build. */
export async function setAutoApprove(on: boolean): Promise<AutoApproveResult> {
  const res = await fetch(`${httpBase()}/v1/settings/auto-approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ auto_approve: on }),
  });
  return res.json();
}

/** Toggle shadow evaluation (Part 6 step 3): the reviewer records but never decides. */
export async function setAutoApproveShadow(on: boolean): Promise<AutoApproveResult> {
  const res = await fetch(`${httpBase()}/v1/settings/auto-approve-shadow`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ auto_approve_shadow: on }),
  });
  return res.json();
}

/** Persist how many sessions a sidebar group shows before "Show more". */
export async function setSessionsPeek(
  n: number,
): Promise<{ ok: boolean; sessions_peek?: number; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/settings/sessions-peek`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sessions_peek: n }),
  });
  return res.json();
}

// Feature worktrees (Code coworker): where they go, how branches are named, fetch-first,
// cleanup, and the optional per-repo setup command.
export interface WorktreeSettings {
  worktree_location: "in_repo" | "sibling" | "custom";
  worktree_custom_dir: string;
  worktree_branch_prefix: string;
  worktree_fetch_first: boolean;
  worktree_cleanup_on_archive: boolean;
  worktree_prune_days: number;
  worktree_setup_command: string;
}

export async function setWorktreeSettings(
  changes: Partial<{
    location: string; custom_dir: string; branch_prefix: string; fetch_first: boolean;
    cleanup_on_archive: boolean; prune_days: number; setup_command: string;
  }>,
): Promise<{ ok: boolean; error?: string } & Partial<WorktreeSettings>> {
  const res = await fetch(`${httpBase()}/v1/settings/worktrees`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(changes),
  });
  return res.json();
}

export async function setScratchBase(
  path: string,
): Promise<{
  ok: boolean;
  error?: string;
  scratch_base?: string;
  scratch_base_effective?: string;
  scratch_base_error?: string | null;
}> {
  const res = await fetch(`${httpBase()}/v1/settings/scratch-base`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path }),
  });
  return res.json();
}

export async function setSurfaces(
  flags: { chat?: boolean; code?: boolean },
): Promise<{ ok: boolean; surfaces: SurfaceVisibility }> {
  const res = await fetch(`${httpBase()}/v1/settings/surfaces`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(flags),
  });
  return res.json();
}

/** Persist the sidebar layout preference (flat ↔ grouped-by-persona); read back from getSettings. */
export async function setNavLayout(
  layout: "flat" | "grouped",
): Promise<{ ok: boolean; nav_layout?: "flat" | "grouped"; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/settings/nav-layout`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ nav_layout: layout }),
  });
  return res.json();
}

// Fired after a cloud sign-in/out completes so the account row (§26) refreshes without
// waiting for the next window focus.
export const CLOUD_CHANGED = "coworker:cloud-changed";
export function announceCloudChanged() {
  window.dispatchEvent(new CustomEvent(CLOUD_CHANGED));
}

// Fired the first time Inbox machinery is engaged (an item parks, or a session goes
// Unattended) — the account row's inbox chip unlocks stickily on it (§26).
export const INBOX_UNLOCK = "coworker:inbox-unlock";
export function announceInboxUnlock() {
  window.dispatchEvent(new CustomEvent(INBOX_UNLOCK));
}

// -- Personas -----------------------------------------------------------------

// Fired after any persona mutation (enable/disable/install/delete) so always-mounted
// consumers (the sidebar's new-session picker) refetch instead of going stale.
export const PERSONAS_CHANGED = "coworker:personas-changed";
function announcePersonasChanged() {
  window.dispatchEvent(new CustomEvent(PERSONAS_CHANGED));
}

export interface Persona {
  id: string;
  name: string;
  icon: string;
  tagline: string;
  requires_folder: boolean; // folder gate — drives project-scoping
  builtin: boolean;
  tools: string[];
  enabled: boolean;
  surfaced: boolean;
  default: boolean;
  // Distribution flag (ships:false = internal builds only) + settings-page group.
  ships?: boolean;
  group?: string; // "general" | "operations" | "research" | "security"
  version?: string;
  installed_at?: string;
}

export interface PersonaConsent {
  id: string;
  name: string;
  description: string;
  tools: string[];
  risk: string[];
  // "all" (general builtins) or the declared allowlist — [] means no connector access.
  connectors: "all" | string[];
  mcp: string[];
  messaging: boolean;
  recommended_mode: string;
  recommended_models: string[];
  recommends?: { kind: string; ref: string; reason: string; tier: string }[];
  version?: string;
  replaces?: { version: string; installed_at: string; capabilities_grew: boolean } | null;
  source: string | null;
  builtin: boolean;
}

export async function getPersonas(): Promise<Persona[]> {
  const res = await fetch(`${httpBase()}/v1/personas`);
  return (await res.json()).personas;
}

/** Personas plus the build flag: `internal` builds may show unshipped coworkers + the Gallery. */
export async function getPersonasIndex(): Promise<{ personas: Persona[]; internal: boolean }> {
  const res = await fetch(`${httpBase()}/v1/personas`);
  const body = await res.json();
  return { personas: body.personas ?? [], internal: !!body.internal };
}

export async function updatePersona(
  id: string,
  body: { enabled?: boolean; surfaced?: boolean; default?: boolean },
  // `code` is the stable name a refusal carries so the UI can translate it; `error` is the
  // English fallback (see personaErrors.ts).
): Promise<{ ok: boolean; personas?: Persona[]; error?: string; code?: string }> {
  const res = await fetch(`${httpBase()}/v1/personas/${encodeURIComponent(id)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const out = await res.json();
  if (out.ok !== false) announcePersonasChanged();
  return out;
}

/** Uninstall a non-builtin persona (its snapshot + state). Local; works signed out. */
export async function deletePersona(
  id: string,
): Promise<{ ok: boolean; personas?: Persona[]; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/personas/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
  const out = await res.json();
  if (out.ok) announcePersonasChanged();
  return out;
}

// A curated persona card from the cloud gallery (metadata only — the manifest
// is fetched server-side at install and runs through the normal consent flow).
export interface GalleryPersona {
  slug: string;
  version: number;
  name: string;
  icon: string;
  tagline: string;
  description: string;
  family: string;
  workspace: string;
  publisher: string;
  recommended_connectors: string[];
  risk_summary: string;
  featured?: boolean; // publisher-flagged for the gallery's featured carousel
}

export async function getCloudGallery(): Promise<{
  ok: boolean;
  personas: GalleryPersona[];
  error?: string;
}> {
  const res = await fetch(`${httpBase()}/v1/cloud/gallery`);
  return res.json();
}

// Solo page for one gallery coworker. `capabilities` is the desktop's own
// consent summary derived from the manifest (same parser as install), so the
// page shows exactly what installing would ask the user to approve.
export interface GalleryDetail {
  ok: boolean;
  error?: string;
  card?: GalleryPersona & { pitch_markdown: string };
  capabilities?: {
    tools: string[];
    risk: string[];
    connectors: boolean;
    mcp: string[];
    messaging: boolean;
    recommended_mode: string;
    recommended_models: string[];
  };
  recommends?: { kind: string; ref: string; reason: string; tier: string }[];
}

export async function getCloudGalleryDetail(slug: string): Promise<GalleryDetail> {
  const res = await fetch(`${httpBase()}/v1/cloud/gallery/${encodeURIComponent(slug)}`);
  return res.json();
}

/** Sharing v1 (OPE-7): zip a coworker's bundle into `dir`; the zip is the import format. */
export async function exportPersona(
  id: string,
  dir: string,
): Promise<{ ok: boolean; path?: string; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/personas/${encodeURIComponent(id)}/export`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ dir }),
  });
  return res.json();
}

export async function installPersona(
  body: { dir?: string; git_url?: string; gallery_slug?: string; zip_b64?: string; filename?: string },
): Promise<{ ok: boolean; consent?: PersonaConsent[]; personas?: Persona[]; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/personas/install`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const out = await res.json();
  if (out.ok) announcePersonasChanged();
  return out;
}

// -- Persona detail + connection defaults (§5) --------------------------------
// A persona's declared recommendation (manifest `recommends`): a connector or MCP server it works
// best with, with a reason + tier (core/optional). `connected` is annotated server-side from the
// connector list so the detail page can show connect state without a second round-trip.
export interface PersonaRecommendation {
  kind: string; // "connector" | "mcp" | …
  ref: string; // connector id (e.g. "github") or mcp/server name
  reason: string;
  tier: string; // "core" | "optional"
  connected: boolean;
}

// A persona-default connection (the middle of the §4 hierarchy): for a connected connector, whether
// new sessions of this persona get it enabled by default.
export interface PersonaDefaultConnection {
  connector: string; // connector id
  enabled: boolean; // persona-default on/off
  connected: boolean; // is the account actually connected (else the toggle is disabled)
}

export interface PersonaDetail {
  id: string;
  name: string;
  icon: string;
  tagline: string;
  description: string;
  media: string[]; // bundle media/ screenshots, served via /v1/personas/{id}/media/{name}
  builtin: boolean;
  group: string;
  enabled: boolean; // persona on/off (shown in the picker)
  surfaced: boolean;
  default: boolean;
  tools: string[];
  recommended_models: string[];
  default_permission_mode: string;
  requires_folder: boolean; // folder gate (workspace-scratch-design.md)
  recommends: PersonaRecommendation[];
  default_connections: PersonaDefaultConnection[];
  /** The instructions the coworker runs on (manifest body, or the built-in agent's
   *  prompt). Read-only here; absent on older servers. */
  system_prompt?: string;
  /** Where a manifest-backed coworker's bundle lives on this machine ("" for built-ins). */
  source?: string;
}

/** Fetch one bundle screenshot with launch auth and hand back an object URL. */
export async function getPersonaMediaUrl(id: string, name: string): Promise<string> {
  const res = await fetch(
    `${httpBase()}/v1/personas/${encodeURIComponent(id)}/media/${encodeURIComponent(name)}`,
  );
  if (!res.ok) throw new Error(`media ${name}: ${res.status}`);
  return URL.createObjectURL(await res.blob());
}

export async function getPersonaDetail(id: string): Promise<PersonaDetail> {
  const res = await fetch(`${httpBase()}/v1/personas/${encodeURIComponent(id)}`);
  return res.json();
}

/** Set a persona-default connection (new sessions of this persona get it on/off by default). */
export async function setPersonaConnection(
  id: string,
  connector: string,
  enabled: boolean,
): Promise<{ ok: boolean; default_connections?: PersonaDefaultConnection[]; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/personas/${encodeURIComponent(id)}/connections`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ connector, enabled }),
  });
  return res.json();
}

/** Enable/disable the persona (whether it surfaces in the new-session picker). */
export async function setPersonaEnabled(
  id: string,
  enabled: boolean,
): Promise<{ ok: boolean; personas?: Persona[]; error?: string; code?: string }> {
  const res = await fetch(`${httpBase()}/v1/personas/${encodeURIComponent(id)}/enable`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
  const out = await res.json();
  if (out.ok) announcePersonasChanged();
  return out;
}

// -- Per-session connections (Sources bar + drawer, §6) -----------------------
// An effective-enabled connector for a session, with a short human detail (e.g. "#ocw-test · DMs").
// `enabled` reflects the session override/persona default so the drawer toggle shows correct state.
export interface SessionConnectedConnector {
  connector: string;
  enabled: boolean;
  detail: string;
}

// A persona-recommended connector not yet connected (drives the `⚠ N` attention count).
export interface SessionRecommendedConnector {
  connector: string;
  reason: string;
  tier: string;
  connected: boolean;
}

export interface SessionConnections {
  connected: SessionConnectedConnector[];
  recommended: SessionRecommendedConnector[];
  attention: number; // ⚠ count = recommended connectors not yet connected
}

/** `persona` = the active persona hint — required for brand-new sessions (no server-side
 * record yet), otherwise the view resolves to the default persona's defaults/recommends. */
export async function getSessionConnections(
  sessionId: string,
  persona?: string,
): Promise<SessionConnections> {
  const q = persona ? `?persona=${encodeURIComponent(persona)}` : "";
  const res = await fetch(
    `${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/connections${q}`,
  );
  return res.json();
}

/**
 * Set a per-session connection override (mute/unmute a connector for THIS session). Pass
 * `clear: true` to drop the override and inherit the persona default again.
 */
export async function setSessionConnection(
  sessionId: string,
  connector: string,
  enabled: boolean,
  clear = false,
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/connections`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ connector, enabled, ...(clear ? { clear: true } : {}) }),
  });
  return res.json();
}

// -- Skills (SKILLS-SPEC §4) ----------------------------------------------------
// Scope = folder location: "global" (every session) or "project" (one workspace).
// The session endpoints resolve the effective menu (Settings disables + session mutes).

/** 来源与升级 §5 — where a skill stands against its source. */
export type SkillUpdateStatus =
  | "up_to_date"
  | "available"
  | "modified"
  | "modified_and_available"
  | "untracked"
  | "unsupported"
  | "unchecked"
  | "error";

export interface SkillUpdateState {
  status: SkillUpdateStatus;
  origin?: "external" | "library";
  repo?: string;
  current?: string;
  latest?: string;
  changes?: string[];
  changes_count?: number;
  modified_unknown?: boolean;
  local_only_dirs?: string[];
  error?: string;
  reset_at?: number | null;
  checked_at?: number;
}

export type SkillOrigin = "own" | "library" | "external";

export interface SkillRow {
  name: string;
  description: string;
  instructions: string;
  scope: "global" | "project" | "external";
  source: string; // "local" | "uploaded" | "external"
  enabled: boolean;
  path: string;
  files?: number; // bundled resources beyond SKILL.md (§6 — rich skills are visible)
  // 来源与升级 §1–§5. Optional so an older backend (or a test fixture) still renders.
  origin?: SkillOrigin;
  source_id?: string;
  source_label?: string;
  read_only?: boolean;
  shadowed_by?: string; // "global" | "project" when an own skill of the same name wins
  also_in?: string[]; // other source ids holding the same skill
  invocation?: "auto" | "manual";
  invocation_locked?: boolean; // the author set disable-model-invocation
  update?: SkillUpdateState;
  can_rollback?: boolean;
}

export interface SessionSkillRow {
  name: string;
  description: string;
  scope: "global" | "project" | "coworker" | "external";
  enabled: boolean; // false = muted for this session only
  manual?: boolean; // runs only when picked with "/" (来源与升级 §3)
  source_id?: string;
  source_label?: string;
}

export interface SkillSource {
  id: string;
  label: string;
  path: string;
  exists: boolean;
  count: number;
  enabled: boolean;
  custom: boolean;
}

export interface SkillUpdatesView {
  ok: boolean;
  error?: string;
  checked_at?: number | null;
  stale?: boolean;
  available_count?: number;
  items?: { name: string; origin: SkillOrigin; update: SkillUpdateState; can_rollback: boolean }[];
}

export interface SkillApplyResult {
  name: string;
  origin: SkillOrigin;
  ok: boolean;
  error?: string;
  code?: string;
  unchanged?: boolean;
  skipped?: string[];
  copies?: string[];
  kept?: string[];
  warning?: string;
}

export interface SkillUploadPreview {
  ok: boolean;
  error?: string;
  token?: string;
  name?: string;
  description?: string;
  instructions?: string;
  files?: string[];
  /** Build junk the import dropped (`__pycache__/ (39 files)`, `.DS_Store`, …). Shown in
   *  the preview so the filter is never a silent one. Credential files don't appear here —
   *  those refuse the whole import and come back as `error`. */
  skipped?: string[];
}

const skillUrl = (path = "") => `${httpBase()}/v1/skills${path}`;
const jsonPost = (body: unknown, method = "POST") => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

export async function listSkills(workspace?: string): Promise<SkillRow[]> {
  const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
  const res = await fetch(skillUrl(qs));
  return (await res.json()).skills ?? [];
}

// Every skill mutation answers `{ok, error?}`. Anything else — a crashed handler (HTTP 500,
// whose body carries no `ok`), a body that is not JSON, a dropped connection — has to read
// as a failure too: the Settings screen only shows an error for `ok === false`, so a 500 on
// delete used to do nothing at all, with the row still sitting there (2026-10-13).
async function skillResult<T extends { ok: boolean; error?: string }>(
  request: Promise<Response>,
): Promise<T> {
  try {
    const res = await request;
    const body = await res.json().catch(() => null);
    if (res.ok === false || !body || typeof body !== "object") {
      const error = typeof body?.error === "string" && body.ok === false ? body.error : "";
      return { ok: false, error } as T;
    }
    return body as T;
  } catch {
    return { ok: false, error: "" } as T;
  }
}

export async function createSkill(body: {
  name: string;
  description: string;
  instructions: string;
  scope?: "global" | "project";
  workspace?: string;
}): Promise<{ ok: boolean; error?: string }> {
  return skillResult(fetch(skillUrl(), jsonPost(body)));
}

export async function updateSkill(
  name: string,
  patch: { description?: string; instructions?: string; enabled?: boolean; workspace?: string },
): Promise<{ ok: boolean; error?: string }> {
  return skillResult(fetch(skillUrl(`/${encodeURIComponent(name)}`), jsonPost(patch, "PATCH")));
}

// -- external sources + updates (来源与升级 §1, §6–§7) ---------------------------

export async function listSkillSources(): Promise<{
  ok: boolean;
  error?: string;
  sources?: SkillSource[];
}> {
  return skillResult(fetch(skillUrl("/sources")));
}

export async function setSkillSource(
  id: string,
  enabled: boolean,
): Promise<{ ok: boolean; error?: string; sources?: SkillSource[] }> {
  return skillResult(
    fetch(skillUrl(`/sources/${encodeURIComponent(id)}`), jsonPost({ enabled }, "PATCH")),
  );
}

export async function addSkillSource(
  path: string,
  label = "",
): Promise<{ ok: boolean; error?: string; sources?: SkillSource[] }> {
  return skillResult(fetch(skillUrl("/sources"), jsonPost({ path, label })));
}

export async function removeSkillSource(
  id: string,
): Promise<{ ok: boolean; error?: string; sources?: SkillSource[] }> {
  return skillResult(fetch(skillUrl(`/sources/${encodeURIComponent(id)}`), { method: "DELETE" }));
}

export async function setSkillInvocation(
  name: string,
  invocation: "auto" | "manual",
): Promise<{ ok: boolean; error?: string }> {
  return skillResult(
    fetch(skillUrl(`/${encodeURIComponent(name)}`), jsonPost({ invocation }, "PATCH")),
  );
}

export async function getSkillUpdates(): Promise<SkillUpdatesView> {
  return skillResult(fetch(skillUrl("/updates")));
}

export async function checkSkillUpdates(): Promise<SkillUpdatesView> {
  return skillResult(fetch(skillUrl("/updates/check"), jsonPost({})));
}

export async function applySkillUpdates(
  items: { name: string; origin: SkillOrigin; overwrite_modified?: boolean }[],
): Promise<{ ok: boolean; error?: string; results?: SkillApplyResult[] }> {
  return skillResult(fetch(skillUrl("/updates/apply"), jsonPost({ items })));
}

export interface SkillsGithubTokenStatus {
  ok: boolean;
  configured: boolean;
  source: "saved" | "env" | "none";
  error?: string;
}

export async function getSkillsGithubToken(): Promise<SkillsGithubTokenStatus> {
  return skillResult(fetch(skillUrl("/github-token")));
}

export async function setSkillsGithubToken(token: string): Promise<SkillsGithubTokenStatus> {
  return skillResult(
    fetch(skillUrl("/github-token"), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
    }),
  );
}

export async function clearSkillsGithubToken(): Promise<SkillsGithubTokenStatus> {
  return skillResult(fetch(skillUrl("/github-token"), { method: "DELETE" }));
}

export async function rollbackSkill(
  name: string,
  origin: SkillOrigin,
): Promise<{ ok: boolean; error?: string; warning?: string }> {
  return skillResult(fetch(skillUrl(`/${encodeURIComponent(name)}/rollback`), jsonPost({ origin })));
}

export async function revealSkill(name: string): Promise<{ ok: boolean; error?: string }> {
  // §6 "Show folder": the backend opens the skill's folder in the OS file manager.
  return skillResult(fetch(skillUrl(`/${encodeURIComponent(name)}/reveal`), jsonPost({})));
}

export async function deleteSkill(
  name: string,
  workspace?: string,
): Promise<{ ok: boolean; error?: string }> {
  const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
  return skillResult(fetch(skillUrl(`/${encodeURIComponent(name)}${qs}`), { method: "DELETE" }));
}

export async function moveSkill(
  name: string,
  scope: "global" | "project",
  workspace?: string,
): Promise<{ ok: boolean; error?: string }> {
  return skillResult(fetch(skillUrl(`/${encodeURIComponent(name)}/move`), jsonPost({ scope, workspace })));
}

export async function stageSkillUpload(
  dataB64: string,
  filename = "",
): Promise<SkillUploadPreview> {
  return skillResult(fetch(skillUrl("/upload"), jsonPost({ data_b64: dataB64, filename })));
}

/** Desktop-only: import a skill folder in place — no zip, so no chance to package junk. */
export async function importSkillFolder(path: string): Promise<SkillUploadPreview> {
  return skillResult(fetch(skillUrl("/import-folder"), jsonPost({ path })));
}

export async function confirmSkillUpload(
  token: string,
  scope: "global" | "project" = "global",
  workspace?: string,
): Promise<{ ok: boolean; error?: string }> {
  return skillResult(fetch(skillUrl("/upload/confirm"), jsonPost({ token, scope, workspace })));
}


export async function sessionSkills(
  sessionId: string,
  workspace?: string,
): Promise<SessionSkillRow[]> {
  const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
  const res = await fetch(
    `${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/skills${qs}`,
  );
  return (await res.json()).skills ?? [];
}

export async function setSessionSkill(
  sessionId: string,
  skill: string,
  enabled: boolean,
  opts: { clear?: boolean; workspace?: string } = {},
): Promise<{ skills?: SessionSkillRow[]; ok?: boolean; error?: string }> {
  const res = await fetch(
    `${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/skills`,
    jsonPost({
      skill,
      enabled,
      ...(opts.clear ? { clear: true } : {}),
      ...(opts.workspace ? { workspace: opts.workspace } : {}),
    }),
  );
  return res.json();
}

// -- Inbox + Unattended -------------------------------------------------------
// Resolution sentinel of the 开工前核对 card's 「跳过，按默认口径直接做」 button — mirrors
// coworker/tools/ask.py PREFLIGHT_SKIP; the engine reads it as "proceed on defaults".
export const PREFLIGHT_SKIP = "__preflight_skip__";
// The resolution a question card sends when the user declines to answer (OPE-153). Mirrors
// SKIP_SENTINEL in coworker/tools/ask.py, which turns it back into a null answer — keep the
// two constants in step. Distinct from PREFLIGHT_SKIP: that one means "proceed on defaults".
export const SKIP = "__ocw_skip__";

export interface InboxItem {
  id: string;
  session_id: string;
  kind: "approval" | "question" | "notification" | "directory" | "plan" | "tool";
  title: string;
  body: string;
  state: "pending" | "resolved";
  resolution: string | null;
  inbox: string;
  created_at: string;
  resolved_at: string | null;
  visibility?: "inline" | "inbox";
  // Question metadata (ask_user): quick-reply choices + a free-text escape. Options may be rich
  // {label, description, recommended, preview} objects (OPE-51); `questions` is the grouped form
  // (stepper), whose resolution is a JSON object string keyed by header-or-question.
  options?: QuestionOption[];
  allow_text?: boolean;
  multi?: boolean;
  header?: string;
  questions?: GroupedQuestion[];
  // Kind-specific payload (directory: {path, writable}; …).
  data?: Record<string, any>;
  // Originating-session context (server-joined) so the Inbox is self-contained.
  session_title?: string;
  session_agent?: string | null;
  session_workspace?: string | null;
  session_exists?: boolean;
}

export async function getInbox(sessionId?: string, state?: string): Promise<InboxItem[]> {
  const q = new URLSearchParams();
  if (sessionId) q.set("session_id", sessionId);
  if (state) q.set("state", state);
  const res = await fetch(`${httpBase()}/v1/inbox?${q.toString()}`);
  return (await res.json()).items;
}

export async function resolveInboxItem(
  id: string,
  resolution: string,
): Promise<{ ok: boolean }> {
  const res = await fetch(`${httpBase()}/v1/inbox/${encodeURIComponent(id)}/resolve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ resolution }),
  });
  return res.json();
}

// -- channel subscriptions (view-only) ----------------------------------------
export interface Subscription {
  session_id: string;
  session_title: string;
  agent: string;
  channel: string;
  channel_name?: string | null; // resolved display name ("ocw-test"); address stays the id
  routing_target: string | null;
  collision: boolean; // inbound subscription == outbound Inbox routing on the same channel
}

export interface RecentChannel {
  channel: string;
  name?: string | null; // resolved display name, e.g. "ocw-test" (falls back to the address)
  last_from: string | null;
  last_text: string | null;
}

export async function getSubscriptions(): Promise<Subscription[]> {
  const res = await fetch(`${httpBase()}/v1/subscriptions`);
  return (await res.json()).subscriptions ?? [];
}

// -- inbox routing (where Unattended approvals/questions get mirrored) ---------
export interface InboxBinding {
  name: string;
  channel: string | null; // platform, e.g. "slack" (null = in-app Inbox only)
  target: string; // chat_id, e.g. "C0BEJNCQQ8Y"
}

export async function getInboxRouting(): Promise<InboxBinding[]> {
  const res = await fetch(`${httpBase()}/v1/inbox/routing`);
  return (await res.json()).bindings ?? [];
}

export async function setInboxBinding(
  name: string,
  channel: string | null,
  target: string,
): Promise<{ ok: boolean; bindings?: InboxBinding[]; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/inbox/routing/binding`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, channel, target }),
  });
  return res.json();
}

export interface UnroutedItem {
  source: string;
  sender: string;
  text: string;
  reason: string;
  ts: number;
}

export async function getUnrouted(): Promise<UnroutedItem[]> {
  const res = await fetch(`${httpBase()}/v1/unrouted`);
  return (await res.json()).items ?? [];
}

export async function getRecentChannels(): Promise<RecentChannel[]> {
  const res = await fetch(`${httpBase()}/v1/channels/recent`);
  return (await res.json()).channels ?? [];
}

export async function subscribeChannel(
  sessionId: string,
  channel: string,
): Promise<{ ok: boolean; channel?: string; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/subscriptions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, channel }),
  });
  return res.json();
}

export async function unsubscribeChannel(
  sessionId: string,
  channel: string,
): Promise<{ ok: boolean; removed?: boolean }> {
  const res = await fetch(`${httpBase()}/v1/subscriptions/remove`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, channel }),
  });
  return res.json();
}

export async function getUnattended(sessionId: string): Promise<boolean> {
  const res = await fetch(
    `${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/unattended`,
  );
  return (await res.json()).unattended;
}

export async function setUnattended(
  sessionId: string,
  unattended: boolean,
): Promise<{ ok: boolean; unattended: boolean }> {
  const res = await fetch(
    `${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/unattended`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ unattended }),
    },
  );
  return res.json();
}

// Auto-Approve metering (§1.7): per-session reviewer counts from the durable audit rows.
export interface ReviewerBucket {
  checks: number;
  allow: number;
  deny: number;
  unsure: number;
  tokens_in: number;
  tokens_out: number;
  // Cached-prefix share of the input, billed at ~10%. Without it the badge only ever
  // showed the FRESH tokens — a fraction of what a check really processes.
  cache_read: number;
  cache_write: number;
}
export interface ReviewerStats {
  live: ReviewerBucket;   // the mode actually deciding (Mode.AUTO_APPROVE)
  shadow: ReviewerBucket; // shadow evaluation: recorded next to the human's own decisions
}

export async function getReviewerStats(sessionId: string): Promise<ReviewerStats> {
  const res = await fetch(`${httpBase()}/v1/sessions/${sessionId}/reviewer-stats`);
  return res.json();
}

export async function getSettings(): Promise<ModelSettings> {
  // 15s timeout so a hung sidecar fails fast into ModelsTab's retry UI instead of an
  // indefinite "Loading…" (owner-hit 2026-08-20).
  const res = await fetch(`${httpBase()}/v1/settings`, { signal: AbortSignal.timeout(15000) });
  return res.json();
}

export async function setModelKey(
  apiKey: string,
): Promise<{ ok: boolean; error?: string; has_key?: boolean; source?: string }> {
  const res = await fetch(`${httpBase()}/v1/settings/model-key`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ api_key: apiKey }),
  });
  return res.json();
}

export async function setDefaultModel(
  model: string,
): Promise<{ ok: boolean; error?: string; model?: string }> {
  const res = await fetch(`${httpBase()}/v1/settings/default-model`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model }),
  });
  return res.json();
}

export async function addModel(model: string): Promise<ModelSettings & { ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/settings/models/add`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model }),
  });
  return res.json();
}

export async function removeModel(model: string): Promise<ModelSettings & { ok: boolean }> {
  const res = await fetch(`${httpBase()}/v1/settings/models/remove`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model }),
  });
  return res.json();
}

export async function setOnboarded(value: boolean): Promise<{ ok: boolean; onboarded: boolean }> {
  const res = await fetch(`${httpBase()}/v1/settings/onboarded`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ value }),
  });
  return res.json();
}

// -- Memory (MEMORY-SPEC §5.3/§6: the memory screen, user rules, toast Undo) ----

export interface MemoryEntry {
  id: number;
  scope: string;
  content: string;
  summary: string;
  created_at: string;
}

export interface MemorySettings {
  enabled: boolean;
  user_rules: string;
}

// Fired whenever memory changes from OUTSIDE the memory screen — today the agent
// saving or editing one mid-conversation. The screen only loads its list on mount, so
// without this it sits there stale and the user reads "Nothing yet" seconds after a
// save actually landed (owner-hit 2026-07-28).
export const MEMORY_CHANGED = "coworker:memory-changed";
export function announceMemoryChanged() {
  window.dispatchEvent(new CustomEvent(MEMORY_CHANGED));
}

export async function getMemory(): Promise<MemoryEntry[]> {
  const res = await fetch(`${httpBase()}/v1/memory`);
  return (await res.json()).memory ?? [];
}

export async function updateMemory(
  id: number,
  content: string,
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/memory/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content }),
  });
  return res.json();
}

export async function deleteMemory(id: number): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/memory/${id}`, { method: "DELETE" });
  return res.json();
}

export async function deleteAllMemory(): Promise<{ ok: boolean; deleted: number }> {
  const res = await fetch(`${httpBase()}/v1/memory`, { method: "DELETE" });
  return res.json();
}

export async function getMemorySettings(): Promise<MemorySettings> {
  const res = await fetch(`${httpBase()}/v1/memory/settings`);
  return res.json();
}

export async function setMemorySettings(
  patch: Partial<MemorySettings>,
): Promise<MemorySettings> {
  const res = await fetch(`${httpBase()}/v1/memory/settings`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  return res.json();
}

// -- model providers (OpenAI, Ollama, …) --------------------------------------
export interface ProviderField {
  key: string;
  label: string;
  secret: boolean;
  required: boolean;
  help: string;
  placeholder: string;
  default?: string; // pre-filled editable value (e.g. an OpenAI-compatible vendor's endpoint)
  // Non-empty → segmented choice, not a text input. tag = tiny badge ("Easiest");
  // desc = one-liner atop the method panel; command = copyable terminal command.
  choices?: { value: string; label: string; tag?: string; desc?: string; command?: string }[];
  show_when?: Record<string, string> | null; // render only while these fields hold these values
}

// Live model-catalog status for a provider (absent on old servers — treat as "no catalog info").
export interface ProviderCatalog {
  supported: boolean; // false = this provider has no list-models API (ark, bedrock, vertex, openai-codex, ollama)
  fetched_at: string | null; // ISO timestamp of the last SUCCESSFUL fetch, if any
  error: string | null; // the latest fetch failure since then, if any (can coexist with live)
  failed_at?: string | null; // ISO timestamp of that failure (absent on older servers)
  live: boolean; // true = suggested_models came from the provider's real-time catalog
  count: number; // number of models in the catalog
  // true = a background fetch is running right now (the server kicks one on the providers
  // request itself when the cache is stale, so the first answer after an upgrade is this
  // rather than live/error) — the Models tab polls until it settles. Absent on older servers.
  pending?: boolean;
}

export interface ProviderInfo {
  name: string;
  title: string;
  needs_key: boolean;
  fields: ProviderField[];
  configured: boolean;
  values: Record<string, string>; // non-secret stored values (e.g. base_url), for prefilling
  suggested_models: string[]; // bare model-name suggestions for the "add model" datalist
  recommended_model: string | null; // pre-filled default for this provider (e.g. qwen3-coder:30b)
  blurb?: string; // one-line note under the title ("Uses X's OpenAI-compatible API…")
  key_set_at?: string | null; // ISO date the key was last (re)saved — absent for env-only config
  last_used_at?: number | null; // epoch secs the provider last served a completion
  // OAuth providers (auth === "oauth"): browser sign-in instead of a key form.
  auth?: string | null;
  signed_in?: boolean;
  account?: string | null; // signed-in account label (email or id)
  authorizing?: boolean;
  last_error?: string | null;
  catalog?: ProviderCatalog; // absent on old servers that predate the live-catalog feature
  /** Gemini only: a key is stored but the relay sign-in is missing/expired — the next
   *  request would fail "not signed in", so the card must not read "Connected". */
  needs_signin?: boolean;
}

// -- ChatGPT-subscription provider sign-in (OAuth; tokens never reach the GUI) ------
export interface CodexAuthStatus {
  signed_in: boolean;
  account?: string | null;
  authorizing: boolean;
  last_error?: string | null;
  authorize_url?: string | null;
}

export async function codexSignin(): Promise<{ ok: boolean }> {
  const res = await fetch(`${httpBase()}/v1/providers/openai-codex/signin`, { method: "POST" });
  return res.json();
}

export async function codexAuthStatus(): Promise<CodexAuthStatus> {
  const res = await fetch(`${httpBase()}/v1/providers/openai-codex/status`);
  return res.json();
}

export async function codexSignout(): Promise<{ ok: boolean }> {
  const res = await fetch(`${httpBase()}/v1/providers/openai-codex/signout`, { method: "POST" });
  return res.json();
}

export async function getProviders(): Promise<ProviderInfo[]> {
  // Same 15s timeout as getSettings — both feed ModelsTab's initial load/retry.
  const res = await fetch(`${httpBase()}/v1/providers`, { signal: AbortSignal.timeout(15000) });
  return res.json();
}

export async function setProvider(
  name: string,
  fields: Record<string, string>,
): Promise<{ ok: boolean; error?: string; provider?: string; recommended_model?: string | null }> {
  const res = await fetch(`${httpBase()}/v1/providers`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, fields }),
  });
  return res.json();
}

/** Forget a provider's stored config (Settings ▸ Models "Remove key…"). */
export async function removeProvider(name: string): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/providers/${encodeURIComponent(name)}`, {
    method: "DELETE",
  });
  return res.json();
}

/** Live read-only credential check (does NOT save the key). Triggered by the user's "Test" click. */
export async function verifyProvider(
  name: string,
  fields: Record<string, string>,
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/providers/verify`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, fields }),
  });
  return res.json();
}

/** Re-fetch a provider's live model catalog (Configure Models "Refresh" click). */
export async function refreshProviderModels(
  name: string,
): Promise<{ ok: boolean; provider?: string; catalog?: ProviderCatalog; suggested_models?: string[]; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/providers/${encodeURIComponent(name)}/models/refresh`, {
    method: "POST",
  });
  return res.json();
}

/** Client-side provider guess from an API key's shape (mirrors the server's detect_provider). */
export function detectProvider(apiKey: string): string | null {
  const key = (apiKey || "").trim();
  if (!key) return null;
  if (key.startsWith("sk-ant-")) return "anthropic";
  if (key.startsWith("sk-or-")) return "openrouter";
  if (key.startsWith("AIza")) return "gemini";
  if (key.startsWith("sk-") || key.startsWith("sk_")) return "openai";
  return null;
}

// -- super-agent --------------------------------------------------------------
export interface RecentSender {
  user_id: string;
  user_name: string | null;
  chat_id: string;
  chat_type: string;
  target: string;
  authorized: boolean;
  team_id?: string | null; // workspace (managed relay); null on manual Socket Mode
}

// -- direct-message routing ---------------------------------------------------
// DM routes are PER CONNECTOR: pass `platform` for one connector's own slot, omit it
// for the shared fallback every connector without its own route falls back to. One
// global slot used to mean a WeChat DM could land in a session opened for Slack.
export async function getDmRoute(platform?: string): Promise<string | null> {
  const q = platform ? `?platform=${encodeURIComponent(platform)}` : "";
  const res = await fetch(`${httpBase()}/v1/messaging/dm-route${q}`);
  return (await res.json()).dm_session ?? null;
}

export async function setDmRoute(
  sessionId: string,
  platform?: string,
): Promise<{ ok: boolean; dm_session: string | null }> {
  const res = await fetch(`${httpBase()}/v1/messaging/dm-route`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, platform }),
  });
  return res.json();
}

// -- automations (scheduled tasks) --------------------------------------------
export interface Automation {
  id: string;
  title: string;
  instructions: string;
  schedule: string;
  schedule_raw?: { kind: string; cron?: string | null; fire_at?: string | null; timezone?: string };
  workspace: string;
  // True when `workspace` is the automation's own private, empty folder (the default —
  // no `workspace` given at creation). False once a real folder was picked, in which case
  // `workspace` is that folder's absolute path.
  workspace_private: boolean;
  agent: string;
  enabled: boolean;
  next_run: number | null;
  last_run: number | null;
  last_status: string | null;
  run_count: number;
  notify_on_completion: boolean;
  // UX-023 sidebar badges: runs started since the user last opened this automation's
  // detail; `unseen_failed` = the newest unseen run errored (danger tint).
  unseen_runs?: number;
  unseen_failed?: boolean;
  seen_runs_at?: number;
  // Standing scoped approvals (§25): target-bound rules this automation may exercise
  // without asking. `entry` is the raw record entry — the revoke handle; `target` is
  // null for legacy name-only entries.
  always_allowed: { entry: string; tool: string; target: string | null }[];
}

export interface AutomationRun {
  run_id: string;
  task_id: string;
  session_id: string;
  started_at: number;
  finished_at: number | null;
  status: string;
  result_text: string | null;
  artifacts: string[];
  error: string | null;
  trigger: string;
  // OB-18 (Phase 3): from the run's own recorded turns. Absent on older engines.
  turns?: number;
  total?: number | null;
  at_least?: boolean;
  active_ms?: number | null;
  duration_ms?: number | null;
  warn?: number | null;
  checks?: string[];
  check_titles?: string[];
  health?: "ok" | "failed" | "skipped" | "did_not_finish" | "unknown";
  first_turn_id?: string | null;
  first_turn_seq?: number | null;
}

export interface FailedInARow {
  count: number;
  last_error: string | null;
  run_id?: string;
  session_id?: string;
  turn_id?: string | null;
}

export async function getAutomations(): Promise<Automation[]> {
  const res = await fetch(`${httpBase()}/v1/automations`);
  return (await res.json()).tasks ?? [];
}

// Fired after any automation mutation the sidebar should reflect immediately
// (mark-seen, create, delete) — its poll covers the rest.
export const AUTOMATIONS_CHANGED = "coworker:automations-changed";
export function announceAutomationsChanged() {
  window.dispatchEvent(new CustomEvent(AUTOMATIONS_CHANGED));
}

/** App-wide event stream (/ws/events): session-independent server pushes — today
 * automation_run_started (the UX-026 toast) and models_changed (the company gateway's
 * model list changed under a background refresh: re-read settings). Quietly reconnects
 * while the app is open; the returned cleanup stops it for good. */
// Session-socket reconnect backoff (status-display fix, 2026-10-26): a dropped session
// socket used to end the view for good — the transcript froze at its last snapshot and a
// still-running turn looked finished or deadlocked. The App now reconnects on any drop;
// this keeps the retries quiet (500 ms → up to 10 s) and jittered so a server restart that
// drops every window doesn't have them all retry at once.
export function wsReconnectDelay(tries: number): number {
  const base = Math.min(10000, 500 * 2 ** Math.max(0, tries));
  return base + Math.floor(Math.random() * 250);
}

export function connectEvents(
  onEvent: (msg: { type: string; data?: Record<string, unknown> }) => void
): () => void {
  let ws: WebSocket | null = null;
  let timer: number | null = null;
  let closed = false;
  const open = () => {
    if (closed) return;
    ws = openWebSocket(`${wsBase()}/ws/events`);
    ws.onmessage = (e) => {
      try {
        onEvent(JSON.parse(e.data));
      } catch {
        /* malformed frame — ignore */
      }
    };
    ws.onclose = () => {
      if (!closed) timer = window.setTimeout(open, 5000);
    };
  };
  open();
  return () => {
    closed = true;
    if (timer !== null) window.clearTimeout(timer);
    ws?.close();
  };
}

/** Advance the automation's seen mark — clears its unseen-runs badge (UX-023). */
export async function markAutomationSeen(id: string): Promise<{ ok: boolean }> {
  const res = await fetch(`${httpBase()}/v1/automations/${id}/seen`, { method: "POST" });
  return res.json();
}

export async function createAutomation(payload: {
  title: string;
  instructions: string;
  cron?: string;
  fire_at?: string;
  timezone?: string;
  // Absolute folder path the automation reads/writes on schedule. Omitted or "" → its own
  // private, empty folder (the historical default).
  workspace?: string;
  // §25 standing grants (the creating surface rendered them; submit IS the consent).
  // Only target-bound write entries survive server-side validation.
  permissions?: { tool: string; target: string; access: "read" | "write" }[];
}): Promise<{ ok: boolean; error?: string; task?: Automation }> {
  const res = await fetch(`${httpBase()}/v1/automations`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return res.json();
}

export async function getAutomation(id: string): Promise<{ task: Automation; runs: AutomationRun[]; failed_in_a_row?: FailedInARow | null }> {
  const res = await fetch(`${httpBase()}/v1/automations/${encodeURIComponent(id)}`);
  return res.json();
}

// `changes` is a loose PATCH bag: plain field overwrites (title, instructions, cron, enabled,
// workspace — "" resets it to the automation's private folder) plus two commands the server
// special-cases rather than assigning verbatim: `revoke` (a standing-rule entry string to drop)
// and `grant` ({tool, target, access} — symmetric to revoke, mints a new standing rule).
export async function updateAutomation(id: string, changes: Record<string, any>) {
  const res = await fetch(`${httpBase()}/v1/automations/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(changes),
  });
  return res.json();
}

export async function deleteAutomation(id: string) {
  const res = await fetch(`${httpBase()}/v1/automations/${encodeURIComponent(id)}`, { method: "DELETE" });
  return res.json();
}

export interface PreparedRun {
  ok: boolean;
  error?: string;
  run_id: string;
  session_id: string;
  workspace: string;
  agent: string;
  prompt: string;
}

/** Prepare a live manual run: returns the session to open + the opening prompt to send. */
export async function runAutomation(id: string): Promise<PreparedRun> {
  const res = await fetch(`${httpBase()}/v1/automations/${encodeURIComponent(id)}/run`, { method: "POST" });
  return res.json();
}

/** Mark a manual run complete after its first turn finished. */
export async function finalizeAutomationRun(id: string, runId: string) {
  const res = await fetch(
    `${httpBase()}/v1/automations/${encodeURIComponent(id)}/runs/${encodeURIComponent(runId)}/finalize`,
    { method: "POST" },
  );
  return res.json();
}

export async function allowUser(
  name: string,
  userId: string,
  teamId?: string | null,
  displayName?: string,
) {
  const res = await fetch(`${httpBase()}/v1/connectors/${encodeURIComponent(name)}/allow`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      user_id: userId,
      ...(teamId ? { team_id: teamId } : {}),
      // Directory picks carry the display name so the chip is readable at once.
      ...(displayName ? { name: displayName } : {}),
    }),
  });
  return res.json();
}

// One workspace member from the roster (people picker; users:read, cached locally).
export interface SlackMember {
  id: string;
  name: string;
  handle: string;
  guest: boolean;
}

// One channel from the workspace roster. Private channels appear only where the
// bot is a member (Slack API constraint); is_member=false → "invite @OpenWorker" hint.
export interface SlackChannelEntry {
  id: string;
  name: string;
  is_private: boolean;
  is_member: boolean;
}

/** Workspace member roster for the people picker (teamId "default" = manual Socket Mode). */
export async function getSlackDirectory(
  teamId: string,
  q = "",
): Promise<{ ok: boolean; error?: string; members?: SlackMember[] }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/slack/workspaces/${encodeURIComponent(teamId)}/directory?q=${encodeURIComponent(q)}`,
  );
  return res.json();
}

/** Channel roster for the channel typeahead (name → id resolution). */
export async function getSlackChannels(
  teamId: string,
  q = "",
): Promise<{ ok: boolean; error?: string; channels?: SlackChannelEntry[] }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/slack/workspaces/${encodeURIComponent(teamId)}/channels?q=${encodeURIComponent(q)}`,
  );
  return res.json();
}

/** Resolve a parked unauthorized message (§19): dismiss / allow / allow_deliver. */
export async function resolveUnauthorized(
  name: string,
  itemId: string,
  action: "dismiss" | "allow" | "allow_deliver",
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/${encodeURIComponent(name)}/unauthorized/${encodeURIComponent(itemId)}`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action }),
    },
  );
  return res.json();
}

export async function disallowUser(name: string, userId: string, teamId?: string | null) {
  const res = await fetch(`${httpBase()}/v1/connectors/${encodeURIComponent(name)}/disallow`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(teamId ? { user_id: userId, team_id: teamId } : { user_id: userId }),
  });
  return res.json();
}

export async function addSlackApprovalOwner(
  userId: string,
  displayName?: string,
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/connectors/slack/approval-owners/add`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      user_id: userId,
      ...(displayName ? { name: displayName } : {}),
    }),
  });
  return res.json();
}

export async function removeSlackApprovalOwner(
  userId: string,
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/connectors/slack/approval-owners/remove`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_id: userId }),
  });
  return res.json();
}

export async function addTelegramApprovalOwner(
  userId: string,
  displayName?: string,
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/connectors/telegram/approval-owners/add`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      user_id: userId,
      ...(displayName ? { name: displayName } : {}),
    }),
  });
  return res.json();
}

export async function removeTelegramApprovalOwner(
  userId: string,
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/connectors/telegram/approval-owners/remove`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_id: userId }),
  });
  return res.json();
}

/** Stop relaying one managed Slack workspace (the app stays installed in Slack). */
export async function disconnectSlackWorkspace(teamId: string): Promise<{ ok: boolean; error?: string; remaining_workspaces?: number }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/slack/workspaces/${encodeURIComponent(teamId)}/disconnect`,
    { method: "POST" },
  );
  return res.json();
}

/** Drop ONE Gmail mailbox; the default pointer moves to the next account. */
export async function disconnectGmailAccount(email: string): Promise<{ ok: boolean; error?: string; remaining_accounts?: number }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/gmail/accounts/${encodeURIComponent(email)}/disconnect`,
    { method: "POST" },
  );
  return res.json();
}

export async function setGmailDefaultAccount(email: string): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/gmail/accounts/${encodeURIComponent(email)}/default`,
    { method: "POST" },
  );
  return res.json();
}

/** Drop ONE Google Calendar account; the default pointer moves to the next one. */
export async function disconnectGcalAccount(email: string): Promise<{ ok: boolean; error?: string; remaining_accounts?: number }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/google_calendar/accounts/${encodeURIComponent(email)}/disconnect`,
    { method: "POST" },
  );
  return res.json();
}

export async function setGcalDefaultAccount(email: string): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/google_calendar/accounts/${encodeURIComponent(email)}/default`,
    { method: "POST" },
  );
  return res.json();
}

/** Drop ONE account of a generic multi-account connector (notion, attio,
 * posthog, …); the default pointer moves to the next account. */
export async function disconnectAccount(connector: string, accountId: string): Promise<{ ok: boolean; error?: string; remaining_accounts?: number }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/${encodeURIComponent(connector)}/accounts/${encodeURIComponent(accountId)}/disconnect`,
    { method: "POST" },
  );
  return res.json();
}

export async function setDefaultAccount(connector: string, accountId: string): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/${encodeURIComponent(connector)}/accounts/${encodeURIComponent(accountId)}/default`,
    { method: "POST" },
  );
  return res.json();
}

/** Replace the "Never show agents" lists (senders and/or labels; omit to keep). */
export async function setGmailFilters(filters: { senders?: string[]; labels?: string[] }): Promise<{ ok: boolean; filters?: GmailFilters; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/connectors/gmail/filters`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(filters),
  });
  return res.json();
}

// GitHub relay health, the Slack three-layer shape: shared relay socket /
// cloud sign-in / per-installation token health (+ missed-event counts).
export interface GithubStatus {
  ok: boolean;
  mode: string;
  relay: { state: string; reconnects: number; last_event_at: number | null; last_error: string };
  signed_in: boolean;
  installs: Record<string, { token_ok: boolean }>;
  missed: Record<string, number>;
}

export async function getGithubStatus(): Promise<GithubStatus> {
  const res = await fetch(`${httpBase()}/v1/connectors/github/status`);
  return res.json();
}

/** Stop relaying ONE GitHub App installation to this computer. */
export async function disconnectGithubInstallation(installationId: string): Promise<{ ok: boolean; error?: string; remaining_installs?: number }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/github/installations/${encodeURIComponent(installationId)}/disconnect`,
    { method: "POST" },
  );
  return res.json();
}

/** Drop ONE HubSpot portal; the default pointer moves to the next portal. */
export async function disconnectHubSpotPortal(hubId: string): Promise<{ ok: boolean; error?: string; remaining_portals?: number }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/hubspot/portals/${encodeURIComponent(hubId)}/disconnect`,
    { method: "POST" },
  );
  return res.json();
}

export async function setHubSpotDefaultPortal(hubId: string): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(
    `${httpBase()}/v1/connectors/hubspot/portals/${encodeURIComponent(hubId)}/default`,
    { method: "POST" },
  );
  return res.json();
}

/** Replace the hidden-fields denylist (properties stripped from agent reads). */
export async function setHubSpotHiddenFields(fields: string[]): Promise<{ ok: boolean; hidden_fields?: string[]; error?: string }> {
  const res = await fetch(`${httpBase()}/v1/connectors/hubspot/hidden-fields`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ hidden_fields: fields }),
  });
  return res.json();
}

/** Slack health, three honest layers: relay socket / cloud sign-in / per-team tokens. */
export interface SlackStatus {
  mode: string; // "relay" | "" (manual/off)
  relay: {
    state: "live" | "reconnecting" | "offline";
    reconnects: number;
    last_event_at: number | null;
    last_error: string;
  };
  signed_in: boolean;
  teams: Record<string, { token_ok: boolean }>;
}

export async function getSlackStatus(): Promise<SlackStatus> {
  const res = await fetch(`${httpBase()}/v1/connectors/slack/status`);
  return res.json();
}

export type Handlers = {
  onEvent: (event: WsEvent) => void;
  onOpen?: () => void;
  onClose?: () => void;
};

export class Session {
  private ws: WebSocket;
  // Payloads sent before the socket finished opening, replayed on `onopen`. Belt-and-suspenders
  // against the first message being dropped if the user sends in the connect window.
  private outbox: object[] = [];

  constructor(
    sessionId: string,
    workspace: string,
    agent: string,
    handlers: Handlers,
    projectId?: string | null,
  ) {
    const pid =
      projectId !== undefined ? `&project_id=${encodeURIComponent(projectId ?? "")}` : "";
    const q = `?workspace=${encodeURIComponent(workspace)}&agent=${encodeURIComponent(agent)}${pid}`;
    this.ws = openWebSocket(`${wsBase()}/ws/session/${sessionId}${q}`);
    this.ws.onmessage = (e) => {
      try {
        handlers.onEvent(JSON.parse(e.data));
      } catch {
        /* malformed frame — ignore */
      }
    };
    this.ws.onopen = () => {
      this.flush();
      handlers.onOpen?.();
    };
    this.ws.onclose = () => handlers.onClose?.();
  }

  private flush() {
    if (this.ws.readyState !== WebSocket.OPEN) return;
    const pending = this.outbox;
    this.outbox = [];
    for (const p of pending) this.ws.send(JSON.stringify(p));
  }

  private send(payload: object) {
    if (this.ws.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(payload));
    // Still connecting: queue and flush on open rather than silently dropping.
    else if (this.ws.readyState === WebSocket.CONNECTING) this.outbox.push(payload);
  }

  /** `model` = the composer's CURRENT selection, carried on every message so the turn uses
   * exactly what the user sees — immune to set_model races across reconnects (a new cowork
   * session always reconnects once to adopt its scratch dir, which could drop a queued
   * set_model and leave the engine on a stale/resumed model; found 2026-07-04). */
  userMessage(
    text: string,
    attachments?: unknown[],
    model?: string,
    skill?: string,
    preflight?: boolean,
  ) {
    this.send({
      type: "user_message",
      text,
      ...(model ? { model } : {}),
      ...(attachments?.length ? { attachments } : {}),
      // Force-run (SKILLS-SPEC §4.1): the composer's /skill pick rides as its own field;
      // the server validates it against the session's effective menu and frames the turn.
      ...(skill ? { skill } : {}),
      // 开工前核对: the composer's 核对 button forces the pre-flight check on this turn.
      ...(preflight ? { preflight: true } : {}),
    });
  }

  approve(decision: string) {
    this.send({ type: "approval", decision });
  }

  /** §8.4 "Allow anyway": register a ONE-SHOT exact-action approval for a reviewer-denied
   *  tool call. The caller follows up with a normal user message so the agent retries. */
  allowAnyway(name: string, args: any) {
    this.send({ type: "allow_anyway", name, arguments: args ?? {} });
  }

  // Reply to a `request_directory` prompt: grant a folder (with access level) or decline.
  respondDirectory(granted: boolean, path?: string, writable?: boolean) {
    this.send({ type: "directory_response", granted, ...(path ? { path } : {}), writable: !!writable });
  }

  // Reply to a `request_tool` prompt: install the pinned build, or skip the check.
  respondTool(approved: boolean) {
    this.send({ type: "tool_response", approved });
  }

  // Reply to a `propose_plan` prompt: approve (choosing the execution mode) or reject with feedback.
  respondPlan(approved: boolean, mode?: string, feedback?: string) {
    this.send({
      type: "plan_response",
      approved,
      ...(mode ? { mode } : {}),
      ...(feedback ? { feedback } : {}),
    });
  }

  respondTeam(approved: boolean, feedback?: string, enableChat?: boolean) {
    this.send({
      type: "team_response",
      approved,
      ...(feedback ? { feedback } : {}),
      ...(enableChat !== undefined ? { enable_chat: enableChat } : {}),
    });
  }

  respondItems(approved: boolean, feedback?: string) {
    this.send({
      type: "items_response",
      approved,
      ...(feedback ? { feedback } : {}),
    });
  }

  // Answer a live `ask_user` prompt (attended sessions; unattended ones answer via the Inbox).
  respondQuestion(answer: string) {
    this.send({ type: "question_response", answer });
  }

  interrupt() {
    this.send({ type: "interrupt" });
  }

  // Re-run a turn that ended in a provider error — no new user message; the server
  // guards on the history tail so a stray frame is a no-op.
  retry() {
    this.send({ type: "retry" });
  }

  setMode(mode: string) {
    this.send({ type: "set_mode", mode });
  }

  setModel(model: string) {
    this.send({ type: "set_model", model });
  }

  close() {
    // Detach before closing: this socket's async `close` event may land AFTER the
    // successor session's `open` (observed when switching into an automation-run
    // session), and a torn-down socket must not clobber the new one's connected state.
    this.ws.onopen = null;
    this.ws.onmessage = null;
    this.ws.onclose = null;
    this.ws.close();
  }
}

// -- Library (LIBRARY-SPEC P1) ---------------------------------------------------
// A read-only browse/search surface over the bundled expert-prompt + Skills pack.
// Every endpoint returns {ok:false, error} — never a thrown status — when the data
// pack isn't present on disk, matching /v1/skills's contract.

export interface LibraryExpert {
  id: string; // relative path within the library root, no extension, forward slashes
  category: string;
  categoryName: string;
  name: string;
  description: string;
  emoji: string;
  color: string; // CSS color keyword or hex — pass straight to a style prop
  pair: boolean; // same id also exists in the other-language library
  /** Written on this machine (id `local/…`) — the pack knows nothing of it (P4). */
  local?: boolean;
  /** A pack expert whose text was edited here; the pack original is one click away. */
  modified?: boolean;
  updated_at?: string;
}

/** The editable fields of an expert (pack override or local); the id/lib address it. */
export interface LibraryExpertMeta {
  name: string;
  description: string;
  emoji: string;
  color: string;
  category: string;
  categoryName: string;
}

export interface LibraryExpertPrompt {
  name: string;
  prompt: string;
  local?: boolean;
  modified?: boolean;
  /** The shipped text, present for pack experts (equal to `prompt` unless modified). */
  pack_prompt?: string;
  meta?: LibraryExpertMeta;
  updated_at?: string;
}

export interface LibrarySkill {
  name: string;
  description: string;
  /** 中文译文层（fork 生成，SKILL.zh.md / index.json description_zh）；缺省回退英文。 */
  description_zh?: string;
  category: string;
  categoryName: string;
  scripts: number;
  references: number;
  assets: number;
  files: number;
  compatibility?: string;
  license?: string;
  /** 来源标记：上游仓库（如 anthropics/knowledge-work-plugins）、作者，以及所属插件。 */
  source?: string;
  author?: string;
  plugin?: string;
}

const libraryUrl = (path = "") => `${httpBase()}/v1/library${path}`;

export async function libraryOverview(): Promise<{
  ok: boolean;
  version?: number;
  experts?: { zh: number; en: number };
  skills?: number;
  error?: string;
}> {
  const res = await fetch(libraryUrl());
  return res.json();
}

export async function libraryExperts(lib: "zh" | "en"): Promise<LibraryExpert[]> {
  const res = await fetch(libraryUrl(`/experts?lib=${encodeURIComponent(lib)}`));
  const data = await res.json();
  return data.ok ? data.experts ?? [] : [];
}

export async function libraryExpertPrompt(
  lib: "zh" | "en",
  id: string,
): Promise<LibraryExpertPrompt | null> {
  const res = await fetch(
    libraryUrl(`/expert-prompt?lib=${encodeURIComponent(lib)}&id=${encodeURIComponent(id)}`),
  );
  const data = await res.json();
  return data.ok
    ? {
        name: data.name,
        prompt: data.prompt,
        local: data.local === true,
        modified: data.modified === true,
        pack_prompt: data.pack_prompt,
        meta: data.meta,
        updated_at: data.updated_at,
      }
    : null;
}

// -- Library local layer (P4) -------------------------------------------------
// Edits never touch the pack: they live in the app's state dir on this machine. An
// expert that is already installed as a coworker is re-installed from the saved text
// (`reinstalled` names them), so the next session it hosts runs on the edit.

export async function librarySaveExpert(body: {
  lib: "zh" | "en";
  id?: string; // omit to create a new local expert
  name: string;
  description?: string;
  emoji?: string;
  color?: string;
  category?: string;
  categoryName?: string;
  prompt: string;
}): Promise<{
  ok: boolean;
  id?: string;
  created?: boolean;
  expert?: LibraryExpert;
  prompt?: string;
  path?: string;
  reinstalled?: string[];
  error?: string;
}> {
  const res = await fetch(libraryUrl("/expert"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const out = await res.json();
  if (out.ok && out.reinstalled?.length) announcePersonasChanged();
  return out;
}

/** Drop the local text: restores a pack expert's shipped original, deletes a local one. */
export async function libraryDeleteExpert(
  lib: "zh" | "en",
  id: string,
): Promise<{
  ok: boolean;
  deleted?: boolean;
  restored?: boolean;
  reinstalled?: string[];
  /** Coworkers this flow had installed for a deleted local expert — gone with it. */
  uninstalled?: string[];
  error?: string;
}> {
  const res = await fetch(
    libraryUrl(`/expert?lib=${encodeURIComponent(lib)}&id=${encodeURIComponent(id)}`),
    { method: "DELETE" },
  );
  const out = await res.json();
  if (out.ok && (out.reinstalled?.length || out.uninstalled?.length)) announcePersonasChanged();
  return out;
}

export async function librarySkills(): Promise<LibrarySkill[]> {
  const res = await fetch(libraryUrl("/skills"));
  const data = await res.json();
  return data.ok ? data.skills ?? [] : [];
}

export async function librarySkillDetail(
  name: string,
): Promise<{
  name: string;
  description: string;
  description_zh?: string;
  skill_md: string;
  skill_md_zh?: string;
  files: string[];
  license?: string;
  source?: string;
  author?: string;
  plugin?: string;
} | null> {
  const res = await fetch(libraryUrl(`/skill?name=${encodeURIComponent(name)}`));
  const data = await res.json();
  return data.ok
    ? {
        name: data.name,
        description: data.description,
        description_zh: data.description_zh,
        skill_md: data.skill_md,
        skill_md_zh: data.skill_md_zh,
        files: data.files ?? [],
        license: data.license,
        source: data.source,
        author: data.author,
        plugin: data.plugin,
      }
    : null;
}

// -- Library install (LIBRARY-SPEC P2) -----------------------------------------
// Turning a browsed library item into something the app actually runs: an expert
// becomes an installed+enabled persona (via PersonaRegistry, same consent shape as
// /v1/personas/install); a skill is copied verbatim into the global skills dir.

export interface LibraryExpertVariant {
  persona_id: string;
  enabled: boolean;
}

export async function libraryStatus(): Promise<{
  experts: Record<string, { solo?: LibraryExpertVariant; worker?: LibraryExpertVariant }>;
  skills: string[];
} | null> {
  const res = await fetch(libraryUrl("/status"));
  const data = await res.json();
  return data.ok ? { experts: data.experts ?? {}, skills: data.skills ?? [] } : null;
}

export async function libraryInstallExpert(
  lib: "zh" | "en",
  id: string,
  worker = false,
): Promise<{ ok: boolean; persona_id?: string; consent?: PersonaConsent[]; error?: string }> {
  const res = await fetch(libraryUrl("/install-expert"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ lib, id, worker }),
  });
  return res.json();
}

/** Enables the just-installed persona (surfaced:false — expert roles skip the picker). */
export async function libraryActivateExpert(
  personaId: string,
): Promise<{ ok: boolean; enabled?: boolean; error?: string }> {
  const res = await fetch(libraryUrl("/activate-expert"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ persona_id: personaId }),
  });
  const out = await res.json();
  if (out.ok) announcePersonasChanged();
  return out;
}

export async function libraryInstallSkills(
  names: string[],
  // replace=true re-copies the shipped original over an installed (possibly edited) copy.
  replace = false,
): Promise<{ ok: boolean; results?: { name: string; ok: boolean; error?: string }[]; error?: string }> {
  const res = await fetch(libraryUrl("/install-skills"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(replace ? { names, replace: true } : { names }),
  });
  return res.json();
}

// -- project bindings (pass 20 / UX-044) ---------------------------------------

export interface ProjectMenu {
  kind: "memory" | "board";
  bound: string | null;
  derived: { kind: "git" | "folder"; label: string; full: string; key: string } | null;
  named: { name: string; key: string }[];
}

export async function getProjectMenu(sessionId: string, kind: "memory" | "board"): Promise<ProjectMenu> {
  const r = await fetch(`${httpBase()}/v1/sessions/${sessionId}/project-menu?kind=${kind}`);
  return r.json();
}

export async function setProjectBinding(
  sessionId: string,
  kind: "memory" | "board",
  name: string | null,
): Promise<{ ok: boolean; error?: string }> {
  const r = await fetch(`${httpBase()}/v1/sessions/${sessionId}/bindings`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind, name }),
  });
  return r.json();
}

export async function nameCurrentProject(
  sessionId: string,
  kind: "memory" | "board",
  name: string,
): Promise<{ ok: boolean; error?: string }> {
  const r = await fetch(`${httpBase()}/v1/sessions/${sessionId}/project-name`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind, name }),
  });
  return r.json();
}

// -- Observability (Phase 1): recorded turns and steps of a session ----------------------------

export interface RecordedTurn {
  turn_id: string;
  seq: number;
  kind: string;
  trigger: string;
  status: string;
  started_at: number;
  duration_ms: number | null;
  stamp: Record<string, any>;
  buckets: Record<string, any>;
  usage: Record<string, any>;
  approval_mode?: string | null;
  attended?: boolean | null;
  reviewer?: { active?: boolean; shadow?: boolean; kind?: string | null; model?: string | null } | null;
  wake?: { reason?: string; kinds?: string[]; item_ids?: string[]; board_seq?: number | null; batched?: number | null;
    deferred?: { by: string; ms: number } | null; by?: string | null } | null;
  automation?: { task_id: string; run_id: string; trigger: string } | null;
  first_message_id?: string | null;
  last_message_id?: string | null;
  issues?: { warn: number; info: number };
  issue_checks?: string[];
}

// One turn's Issues (OB-3): what the checks in signals.yaml found, what was fine, what did not
// apply. `text` is the engine's English sentence; `facts` what it was built from.
export interface TurnIssue {
  check: string;
  severity: "warn" | "info";
  step_id: string | null;
  step_seq: number | null;
  text: string;
  facts: Record<string, any>;
}
export interface TurnIssues {
  turn_id: string;
  signals_version?: string;
  warn: number;
  info: number;
  seen?: boolean;
  issues: TurnIssue[];
  fine: { check: string; text: string; facts?: Record<string, any> }[];
  not_checked: { check: string; text: string; facts?: Record<string, any> }[];
}

export interface RecordedStep {
  step_id: string;
  turn_id: string | null;
  parent_step_id: string | null;
  seq: number | null;
  kind: string;
  name: string;
  started_at: number;
  duration_ms: number | null;
  status: string;
  call_id: string | null;
  message_id: string | null;
  shadow: boolean;
  after_turn: boolean;
  attrs: Record<string, any>;
  content?: Record<string, any>;
}

async function recordingGet(sessionId: string, path: string): Promise<any> {
  const res = await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}${path}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function getRecordedTurns(sessionId: string): Promise<RecordedTurn[]> {
  return (await recordingGet(sessionId, "/turns")).turns ?? [];
}

export async function getTurnSteps(sessionId: string, turnId: string): Promise<RecordedStep[]> {
  return (await recordingGet(sessionId, `/turns/${encodeURIComponent(turnId)}/steps`)).steps ?? [];
}

export async function getStepDetail(sessionId: string, stepId: string): Promise<any> {
  return (await recordingGet(sessionId, `/steps/${encodeURIComponent(stepId)}`)).step ?? null;
}

export async function getRecordedUsage(sessionId: string): Promise<any> {
  return recordingGet(sessionId, "/usage");
}

export async function getTurnIssues(sessionId: string, turnId: string): Promise<TurnIssues | null> {
  const r = await recordingGet(sessionId, `/turns/${encodeURIComponent(turnId)}/issues`);
  return r && Array.isArray(r.issues) ? (r as TurnIssues) : null;
}

/** Opening a session's Issues clears its amber ring in the sidebar (TD2-4). */
export async function markIssuesSeen(sessionId: string): Promise<void> {
  await fetch(`${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/issues/seen`, { method: "POST" });
}

// -- Observability Phase 3: rollups over many turns (technical-design.md §4) -------------------
// Every rollup goes to the machine that ran the work; the desktop sends its own local day
// boundaries (TD3-2). Tokens only.

export interface UsageRollup {
  groups: RollupGroup[];
  no_turn: { calls: number; total: number };
  not_checked: number;
  kept_from: number | null;
  turns?: number;
  deleted_session_turns?: number;
  names?: Record<string, string>;
  automations?: Record<string, string>;
  machine?: { kind?: string; id?: string | null; name?: string };
}

export async function getUsageRollup(
  q: { from: number; to: number; days?: DayBoundary[]; group?: string; persona_id?: string },
): Promise<UsageRollup> {
  const p = new URLSearchParams({ from: String(q.from), to: String(q.to), group: q.group || "all" });
  if (q.days?.length) p.set("days", JSON.stringify(q.days));
  if (q.persona_id) p.set("persona_id", q.persona_id);
  const res = await fetch(`${httpBase()}/v1/observability/rollup?${p}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export interface HeavyTurn {
  turn_id: string;
  session_id: string;
  title: string | null;
  seq: number | null;
  session_deleted: boolean;
  persona_id: string | null;
  model_ids: string[];
  total: number;
  at_least: boolean;
  active_ms: number | null;
  status: string;
  found_open: boolean;
  warn: number | null;
  checks: string[];
  started_at: number;
  run_id?: string | null;
  task_id?: string | null;
}

export async function getHeaviestTurns(from: number, to: number, limit = 20,
                                       personaId?: string | null): Promise<{ turns: HeavyTurn[]; names?: Record<string, string> }> {
  const p = new URLSearchParams({ from: String(from), to: String(to), order: "tokens", limit: String(limit) });
  if (personaId) p.set("persona_id", personaId);
  const res = await fetch(`${httpBase()}/v1/observability/turns?${p}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export interface ApproverCounts {
  checks: number;
  allowed: number;
  asked: number;
  blocked: number;
  could_not_run: number;
  median_ms: number | null;
}
export interface ApproverStrip extends ApproverCounts {
  overridden: number;
  tokens: number;
  shadow_checks: number;
  // T3-6: each reviewer's own overrides and model tokens (live checks only; the strip's
  // `tokens` total has the shadow checks too)
  by_reviewer: (ApproverCounts & { kind: string; overridden?: number; tokens?: number })[];
  shown: boolean;
}

// T3-10: the Ratings card on Usage (counts, reasons, and the turns rated 👎)
export interface RatedDownTurn {
  turn_id: string;
  session_id: string;
  title: string | null;
  seq: number | null;
  session_deleted: boolean;
  persona_id: string | null;
  started_at: number;
  reasons: string[];
  note: string | null;
  auto_approved: number;
}
export interface RatingsSummary {
  up: number;
  down: number;
  reasons: Record<string, number>;
  down_turns: RatedDownTurn[];
  more: number;
  names?: Record<string, string>;
}

export async function getRatings(from: number, to: number, personaId?: string | null): Promise<RatingsSummary> {
  const who = personaId ? `&persona_id=${encodeURIComponent(personaId)}` : "";
  const res = await fetch(`${httpBase()}/v1/observability/ratings?from=${from}&to=${to}${who}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function getApproverStrip(from: number, to: number, personaId?: string | null): Promise<ApproverStrip> {
  const who = personaId ? `&persona_id=${encodeURIComponent(personaId)}` : "";
  const res = await fetch(`${httpBase()}/v1/observability/approver?from=${from}&to=${to}${who}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

// OB-5: the numbers under each answer, and its rating.
export async function getSessionFooters(sessionId: string): Promise<{ turns: TurnFooter[]; recording: boolean; where?: FeedbackWhere }> {
  return recordingGet(sessionId, "/footers");
}

export async function putTurnFeedback(
  sessionId: string,
  turnId: string,
  body: { rating: "up" | "down" | null; reasons?: string[]; note?: string },
): Promise<{ feedback: TurnFeedback | null; where?: FeedbackWhere; error?: string }> {
  const res = await fetch(
    `${httpBase()}/v1/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}/feedback`,
    { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) },
  );
  const data = await res.json();
  if (!res.ok) throw new Error(data?.error || `HTTP ${res.status}`);
  return data;
}

// OB-6: Settings ▸ Observability — where recordings go and what they include, on
// this machine. Keys and header values are write-only: answers carry
// masked hints ("pk-lf-••••••••3a91"), never a value.
export type ObservabilityDestination =
  | { kind: "off" }
  | { kind: "langfuse"; host: string }
  | { kind: "otlp"; url: string; header_names: string[] };
export interface ObservabilityInclude {
  messages: boolean;
  tool_io: boolean;
  context: boolean;
  names: boolean;
}
export interface ObservabilitySettings {
  record: boolean;
  retention_days: 7 | 30 | 90;
  destination: ObservabilityDestination;
  include: ObservabilityInclude;
  secrets: { public_key?: string; secret_key?: string; headers?: Record<string, string> };
  managed: { by: string; name: string; at: string } | null;
  notice: string | null;
}
export interface ObservabilitySecretsIn {
  public_key?: string;
  secret_key?: string;
  headers?: Record<string, string>;
}
export interface ObservabilityStatus {
  state: "off" | "sending" | "retrying" | "failed" | "managed";
  last_sent_at: number | null; // seconds
  sent: number;
  sent_today: number;
  failed: number;
  dropped: number;
  last_error: string;
  // Model calls outside any session today (through this machine's model address; F-4).
  outside_today?: { calls: number; tokens: number };
}

export async function getObservabilitySettings(): Promise<ObservabilitySettings> {
  const res = await fetch(`${httpBase()}/v1/observability/settings`);
  return res.json();
}

export async function setObservabilitySettings(
  patch: Partial<Pick<ObservabilitySettings, "record" | "retention_days" | "destination">> & {
    include?: Partial<ObservabilityInclude>;
    secrets?: ObservabilitySecretsIn;
  },
): Promise<{ ok: boolean; error?: string } & Partial<ObservabilitySettings>> {
  const res = await fetch(`${httpBase()}/v1/observability/settings`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  return res.json();
}

export async function getObservabilityStatus(): Promise<ObservabilityStatus> {
  // "Today" is your day (Phase 3 TD3-2).
  const midnight = new Date();
  midnight.setHours(0, 0, 0, 0);
  const res = await fetch(`${httpBase()}/v1/observability/status?day_start_ms=${midnight.getTime()}`);
  return res.json();
}

export async function sendObservabilityTest(): Promise<{ ok: boolean; status: number; text: string; ms?: number }> {
  const res = await fetch(`${httpBase()}/v1/observability/test`, { method: "POST" });
  return res.json();
}

// OB-15: "How it's been doing", one row per coworker version, on the machine it lives on.
export interface VersionFileChange {
  path: string;
  kind: "added" | "removed" | "edited";
  lines?: number;
  skill?: string;
  from_version?: string | null;
  to_version?: string | null;
}
export interface DoingRow {
  fp: string | null;
  current: boolean;
  unknown_version: boolean;
  first_seen: number | null;
  last_seen: number | null;
  before_kept: boolean;
  runs: number;
  automation_runs: number;
  turns: number;
  checked: number;
  with_warn: number;
  not_checked: number;
  median_tokens: number | null;
  at_least: boolean;
  approvals_per_run: number | null;
  up: number;
  down: number;
  too_few: boolean;
  models: string[];
  changed: { from: string; files: VersionFileChange[] } | null;
  model_line?: { kind: "first" | "unchanged" | "changed" | "several"; models?: string[]; from?: string; to?: string };
  /** T3-15: the version's number, oldest first ("v1") */
  version_n?: number | null;
}
export interface PersonaDoing {
  persona_id: string;
  kept_from: number | null;
  min_runs: number;
  rows: DoingRow[];
  total: number;
  runs: number;
}

export async function getPersonaDoing(personaId: string, days = 30): Promise<PersonaDoing> {
  const res = await fetch(`${httpBase()}/v1/personas/${encodeURIComponent(personaId)}/doing?days=${days}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function getPersonaVersionDiff(
  personaId: string, from: string, to: string,
): Promise<{ files: (VersionFileChange & { diff: string })[]; error?: string }> {
  const p = new URLSearchParams({ from, to });
  const res = await fetch(`${httpBase()}/v1/personas/${encodeURIComponent(personaId)}/versions/diff?${p}`);
  return res.json();
}

