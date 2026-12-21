export type EventType =
  | "ready"
  | "inbound"
  | "turn_start"
  | "assistant_delta"
  | "reasoning_delta"
  | "assistant_message"
  | "tool_proposed"
  | "permission_required"
  | "directory_requested"
  | "tool_requested"
  | "question_requested"
  | "plan_proposed"
  | "team_proposed"
  | "items_proposed"
  | "tool_started"
  | "tool_finished"
  | "iteration_end"
  | "turn_summary"
  | "turn_end"
  // The turn answered and completed, but the provider cut the answer off part-way — a
  // warning appended after the message, never a failure (engine.py `turn_truncated`).
  | "turn_truncated"
  // A model call that never landed is being re-run automatically (engine.py `turn_retry`);
  // the attempt it replaces is discarded, stream buffer included.
  | "turn_retry"
  | "error"
  | "input_rejected"
  | "interrupted"
  | "model_changed"
  // The chip-only echo of an applied mode (audit 2026-09-13): every accepted `set_mode` comes
  // back as one, draft or not, carrying only the canonical value. `mode_notice` stays the
  // TRANSCRIPT channel — the two are deliberately separate events.
  | "mode_changed"
  | "mode_notice"
  // A pending gate (approval / ask_user / directory / plan / tool install) was answered from
  // another surface — today the WeChat mirror of the same Inbox item. The agent is already
  // released server-side; this only tells an open view to stop asking.
  | "prompt_resolved"
  // An Inbox answer came in after the conversation had moved past its prompt, so the durable
  // resume ran nothing for it (manager `_note_superseded_answer`). Persisted as a notice too.
  | "answer_superseded"
  | "memory_saved"
  | "agent_task"
  | "step"
  | "workspace_changed"
  | "compacting"
  | "preflight"
  | "compacted"
  // OPE-171: a reply cut off at the output-token limit with no tool call; the engine
  // nudged the model to act and is going round again.
  | "continuation"
  | "turn_done";

export interface PlanStepView {
  kind: string;
  target: string;
  destination?: string;
  note?: string;
  risky: boolean;
}

export interface WsEvent {
  type: EventType;
  data: any;
}

// Re-exported for transcript items below. Lives in api.ts (the REST/WS contract source of truth);
// type-only import, so there's no runtime cycle with api.ts's `import type { ... } from "./types"`.
import type { MessageSource } from "./api";

// "always_task" persists to the owning automation's task record (standing scoped
// approval, UX-DECISIONS §25) — offered only on automation-run approval cards, in-app.
export type ApprovalDecision =
  | "once"
  | "deny"
  | "always_tool"
  | "always_command"
  | "always_domain"
  | "always_task"
  | "readonly_session";

export interface TodoItem {
  content: string;
  status: "pending" | "in_progress" | "done";
}

// Per-round-trip token counts, as attached by the server to assistant messages and
// the assistant_message event (`{model, input, output, cache_read, cache_write}`).
// Absent on older servers and on backends that don't report usage.
export interface TurnUsage {
  model?: string | null;
  input: number;
  output: number;
  cache_read: number;
  cache_write: number;
}

// Per-turn timing and decode-throughput summary persisted on final assistant messages
// (`timings` sidecar) and carried on `assistant_message` events.
export interface TurnTimings {
  elapsed_ms?: number;
  llm_ms?: number;
  tool_ms?: number;
  ttft_ms?: number;
  decode_ms?: number;
  tok_per_s?: number;
  thinking_ms?: number;
  turn_usage?: {
    input: number;
    output: number;
    cache_read: number;
    cache_write: number;
  };
}

// Per-session accumulation, keyed by model id (multiple models when the user
// switched mid-session). `context` = the latest round-trip's prompt-side total —
// what currently occupies the active model's context window.
export interface SessionUsage {
  byModel: Record<string, TurnUsage>;
  context: number;
}

// Window occupancy for the rail's Context section, from the `ready` event and each
// `assistant_message`. The category split is a server-side chars/4 estimate, so it is
// rendered as proportion of `used`, never as a ledger. `window` is null when the model
// isn't in the matrix ("window unknown", same contract as the composer ring).
export interface ContextInfo {
  window: number | null;
  used: number;
  estimated: boolean;
  breakdown: { system: number; tools: number; messages: number };
  compaction?: { created_at?: number; messages?: number; trimmed?: boolean };
}

export interface ProjectInfo {
  project_id: string;
  name: string;
  path: string;
  project_key: string;
  default_agent?: string | null;
  instructions?: string | null;
  pinned: boolean;
  archived: boolean;
  exists: boolean;
  is_git: boolean;
  session_count: number;
  created_at?: string | null;
  updated_at?: string | null;
  last_activity?: string | null;
}

export interface SessionInfo {
  session_id: string;
  title?: string;
  workspace: string;
  project_id?: string | null;
  agent: string;
  model: string;
  mode: string;
  updated_at: string | null;
  messages: number;
  pinned?: boolean;
  archived?: boolean;
  // Inbox items awaiting this session (the amber attention count that bubbles up the sidebar).
  attention?: number;
  // Warnings in recorded turns whose Issues you have not opened yet (observability P2, OB-3).
  issues_unseen?: number;
  // working = in-flight turn; sleeping = a self-wake is pending; idle = neither. A count-less dot.
  liveness?: "working" | "sleeping" | "idle";
  // When sleeping: the next timer fire (ISO) — drives the "sleeping until…" strip.
  sleeping_until?: string | null;
  // Channels this session listens to (inbound subscriptions).
  subscriptions?: string[];
  // §31: set when the session was spawned by a platform mention rather than the user —
  // machine key ("slack") + display label ("#general · T0ABCD"). Drives the sidebar's
  // "From Slack" group and the row's platform icon.
  origin?: string;
  origin_label?: string;
  // Agent teams: {} / absent for plain sessions. Workers carry role/lead_session
  // (+ a computed current-item line); leads carry role/team_id. Drives the sidebar's
  // ONE expandable team entry (workers nest under their lead; plain rows never expand).
  team?: {
    role?: "lead" | "worker" | string;
    team_id?: string;
    lead_session?: string;
    actor?: string;
    current_item?: string;
    status?: string;
    chat_enabled?: boolean;
    chat_unread?: number;
  };
}

// Attachments (images, PDFs, text files) sent with a user message.
export interface Attachment {
  kind: "image" | "text" | "pdf";
  name: string;
  mime?: string;
  data_url?: string; // images + PDFs
  text?: string; // text files
}

// How a tool step ended, as the server's `tool_finished` event reports it (engine.py).
// "…" is the local-only running state the GUI stamps while the step is in flight.
// "interrupted" = the call never ran, the user stopped first. "abandoned" = the turn
// stopped WAITING for a call that had already started: the tool very likely ran, and may
// still be running, but its result was discarded (engine.py `_abandoned_tool`).
export type ToolStatus =
  | "…"
  | "ok"
  | "error"
  | "denied"
  | "interrupted"
  | "abandoned";

// Transcript items
// `ts` = unix seconds (the server's canonical-message stamp; live items stamp locally).
// Optional: sessions saved before the server stamped timestamps have none.
export type Item =
  | { kind: "user"; text: string; attachments?: Attachment[]; ts?: number; mid?: string }
  // A connector-delivered inbound message (Slack/Salesforce/…), rendered as a structured card
  // (ConnectorMessageCard) instead of a plain user bubble. Generalizes to any connector via the
  // registry — no per-connector special-casing.
  | { kind: "connector"; source: MessageSource }
  | { kind: "assistant"; text: string; ts?: number; reasoning?: string; timings?: TurnTimings; mid?: string }
  // `hidden` = results the user's privacy filters removed before the agent saw them
  // (from the tool message's `_display` sidecar; the agent-visible content has no trace).
  // `standingRule` = the task-scoped rule that auto-allowed this call ("tool → target").
  // `reviewerReason` + `allowAnyway` = an Auto-Approve reviewer deny (spec 8.4): the full
  // reason is user-facing only (the agent got a terse refusal), and allowAnyway offers the
  // one-shot exact-action override.
  // `approvalOrigin` = why the call ran without a card: "reviewer" (auto-approved by the
  // Auto-Approve reviewer; `approvalNote` carries its one-line reason) or "bypass"
  // (bypass-approvals mode). Rendered as a quiet debugging chip, deliberately subtle.
  // `startedAt` = local browser clock (ms) stamped when the call was proposed — used only to
  // tick a running step's elapsed time (§ timeline); replayed history never carries it, so the
  // elapsed display simply doesn't render for past turns.
  | { kind: "tool"; id: string; name: string; args: any; status: ToolStatus; preview?: string; hidden?: number; standingRule?: string; reviewerReason?: string; allowAnyway?: boolean; approvalOrigin?: string; approvalNote?: string; approvalGrant?: string; startedAt?: number; callId?: string; effect?: string; tier?: string; exitCode?: number | null; timedOut?: boolean; background?: boolean }
  | {
      kind: "approval";
      name: string;
      args: any;
      reason: string;
      category?: string;
      // The exact target a standing rule could pin (server-computed) — with a run
      // context, the card offers "Allow every time" (§25).
      standingTarget?: string;
      // web_search only (§1.9): the LIVE configured provider name, resolved server-side
      // when the card was raised — the grant description names the actual destination.
      searchProvider?: string;
      // web_fetch only: the search service the page is read through, when Settings >
      // Customize sends fetches through it (it sees the page address). Absent = this
      // machine fetches the page.
      fetchProvider?: string;
      // OPE-114 §1: set when the action would run a file the agent itself created or
      // downloaded this session ("setup.py was created by the agent 3 steps ago"). The
      // one fact that cannot be read off the command text. Engine-authored, fixed
      // vocabulary — never file contents.
      provenance?: string;
      // The Auto-Approve reviewer answered `unsure` and raised this card: its one-line
      // reason, rendered quietly so "why am I being asked?" is answered in place.
      reviewerUnsure?: string;
      // Server-classified: this shell command only reads locally, so the card may offer
      // the session-wide "Allow read-only commands" grant.
      readonlyOk?: boolean;
      resolved?: ApprovalDecision;
    }
  | {
      kind: "dirreq";
      reason: string;
      path?: string;
      writable?: boolean;
      primary?: boolean; // root promotion: the folder becomes the session's workspace
      resolved?: "granted" | "denied";
    }
  | {
      kind: "toolreq";
      tool: string;
      reason: string;
      installable?: boolean;
      version?: string;
      summary?: string;
      source?: string;
      resolved?: "installed" | "skipped";
    }
  | {
      kind: "planreq";
      plan: string;
      // OPE-237: a plan proposed in auto-approve lists its steps; the card shows them,
      // marks the risky ones, and offers approve-all or send-back (no mode choice).
      steps?: PlanStepView[];
      autoApprove?: boolean;
      resolved?: "approved" | "rejected";
    }
  | {
      // The staffing gate (agent teams): a lead proposes its worker roster.
      kind: "teamreq";
      members: { persona: string; name?: string; model?: string; reason?: string }[];
      enable_chat?: boolean;
      note?: string;
      resolved?: "approved" | "rejected";
    }
  | {
      // The decomposition gate: a lead proposes work items; approval creates them.
      kind: "itemsreq";
      items: { title: string; criteria: string; description?: string }[];
      note?: string;
      resolved?: "approved" | "rejected";
    }
  | {
      // A live ask_user prompt (attended sessions answer inline; unattended ones route to the Inbox).
      kind: "question";
      question: string;
      options?: QuestionOption[];
      allow_text?: boolean;
      multi?: boolean;
      header?: string;
      questions?: GroupedQuestion[];
      // The engine's own 开工前核对 card (title + the skip button), never a model ask.
      preflight?: boolean;
      resolved?: string;
    }
  | {
      kind: "notice";
      tone: "info" | "warn";
      text: string;
      retriable?: boolean;
      // A warning that `retryAnchor` still looks through: bookkeeping written after a
      // failure that says nothing about the failed turn (the server's `answer_superseded`).
      // Must match the server's retry guard (engine `_RETRY_TRANSPARENT_NOTICE_KINDS`).
      retryTransparent?: boolean;
      // `title` switches the one-line status notice to a block: a heading plus
      // blank-line-separated paragraphs, left-aligned. Used for the Auto-Approve
      // banner, which is prose rather than a status line.
      title?: string;
      // mcp_error notices: the failing server's name + the full error, rendered as one
      // quiet line with the detail behind a disclosure and an Open-Connectors action.
      server?: string;
      detail?: string;
      // Mode banner/marker — records a SETTING, not conversation activity; a transcript
      // holding only bookkeeping is still a draft.
      bookkeeping?: boolean;
    }
  // MEMORY-SPEC §5.1: the save notice, inline in the conversation where the user is
  // already looking (a corner toast vanished before it could be read or undone —
  // owner-hit 2026-07-28). Stays put. `previous` is set when an existing memory was
  // EDITED rather than a new one added (the update-don't-duplicate rule sends many
  // saves that way) — Undo restores that text instead of deleting the memory.
  | { kind: "memory"; id: number; text: string; previous?: string; undone?: boolean };

// -- ask_user question metadata (OPE-51) --------------------------------------
// An option is a plain string (renders as today's pill) or a rich object: `label` is the answer
// value, `description` renders under it, `recommended` adds the green tag, `preview` is monospace
// text shown in the side pane (≥1 preview switches the card to the two-pane layout).
export type QuestionOption =
  | string
  | { label: string; description?: string; recommended?: boolean; preview?: string };

// One step of a grouped ask_user call (up to 4, rendered as a stepper). The answer map is keyed
// by `header` (falling back to `question`).
export interface GroupedQuestion {
  question: string;
  header?: string;
  options?: QuestionOption[];
  allow_text?: boolean;
  multi?: boolean;
}
