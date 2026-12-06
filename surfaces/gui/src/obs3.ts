// Observability: the pure helpers the Trace panel and the right rail's trace index share.
// Kept out of the components so the rules can be tested on their own (technical-design.md
// §7 to §12). Tokens only: nothing here ever turns a count into money. The Usage page's
// helpers (days, rollups, the turn footer) arrive with Phase 2.

// -- wake reasons (OB-17) ----------------------------------------------------------------------
/** The i18n key of a wake reason; a review wake that the 2 s window gathered is a "review batch". */
export function wakeKey(wake: { reason?: string; batched?: number | null } | null | undefined): string | null {
  const r = wake?.reason;
  if (!r) return null;
  if (r === "review" && wake?.batched) return "p3.wake.review_batch";
  return `p3.wake.${r}`;
}

// -- moving between turns in the Trace panel (T3-14) ------------------------------------------
/** A turn's part of the conversation the GUI already holds: what you asked, its answer, and
 * the tools and files its steps touched. Nothing here is fetched or sent anywhere. */
export interface TurnText {
  user: string;
  answer: string;
  tools: string[];
  files: string[];
}

type ConvItem = { kind: string; text?: string; mid?: string; name?: string; args?: any };

const FILE_KEYS = ["path", "file", "file_path", "filename", "paths", "files", "target", "dest", "source"];

function filesOf(args: any): string[] {
  if (!args || typeof args !== "object") return [];
  const out: string[] = [];
  for (const k of FILE_KEYS) {
    const v = args[k];
    if (typeof v === "string" && v) out.push(v);
    else if (Array.isArray(v)) for (const x of v) if (typeof x === "string" && x) out.push(x);
  }
  return out;
}

/** Splits the conversation at each turn's answer: a turn's part runs from just after the
 * previous turn's last message to its own (`last_message_id`, the answer's `mid`). A turn with
 * no answer yet (running, or cut off) gets what is left at the end when it is the last one. */
export function turnTexts(
  turns: { turn_id: string; first_message_id?: string | null; last_message_id?: string | null }[],
  items: ConvItem[],
): Map<string, TurnText> {
  const at = new Map<string, number>();
  items.forEach((it, i) => {
    if (it.mid) at.set(it.mid, i);
  });
  const out = new Map<string, TurnText>();
  const fill = (tid: string, from: number, to: number) => {
    const part: TurnText = { user: "", answer: "", tools: [], files: [] };
    for (const it of items.slice(from, to)) {
      if (it.kind === "user" && it.text) part.user += (part.user ? "\n" : "") + it.text;
      else if (it.kind === "assistant" && it.text) part.answer += (part.answer ? "\n" : "") + it.text;
      else if ((it.kind === "tool" || it.kind === "approval") && it.name) {
        part.tools.push(it.name);
        part.files.push(...filesOf(it.args));
      }
    }
    out.set(tid, part);
  };
  // UX-060: a turn knows the message that started it (`first_message_id`); when every turn
  // does, its part runs from there to the next turn's start. Splitting at answers (below)
  // mislabelled turns a minute apart, so it is only the fallback for older recordings.
  const starts = turns.map((tn) => (tn.first_message_id != null ? at.get(tn.first_message_id) : undefined));
  if (turns.length > 0 && starts.every((s) => s != null)) {
    turns.forEach((tn, k) => {
      const from = starts[k] as number;
      const to = k + 1 < turns.length ? (starts[k + 1] as number) : items.length;
      fill(tn.turn_id, from, Math.max(from, to));
    });
    return out;
  }
  let start = 0;
  turns.forEach((tn, k) => {
    const end = tn.last_message_id != null ? at.get(tn.last_message_id) : undefined;
    if (end != null && end >= start) {
      fill(tn.turn_id, start, end + 1);
      start = end + 1;
    } else if (k === turns.length - 1) {
      fill(tn.turn_id, start, items.length);
    }
  });
  return out;
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return "—";
  if (ms > 0 && ms < 100) return "<0.1s";
  if (ms < 10_000) return `${(ms / 1000).toFixed(1)}s`;
  if (ms < 60_000) return `${Math.round(ms / 1000)}s`;
  const m = Math.floor(ms / 60_000);
  const s = Math.round((ms % 60_000) / 1000);
  return s ? `${m}m ${s}s` : `${m}m`;
}

// -- the trace index (UX-060) -------------------------------------------------------------------
/** One row per message of yours, joined to the turn it started by the turn's
 * `first_message_id`. Rows come from the transcript alone, so a message whose turn was never
 * recorded still has one (greyed, no trace); the last one shows "Working…" while a turn runs. */
export interface TraceRow {
  n: number;
  mid?: string;
  words: string;
  turnId: string | null;
  durationMs: number | null;
  issues: number;
  working: boolean;
}

export function traceRows(
  items: { kind: string; text?: string; mid?: string }[],
  turns: { turn_id: string; first_message_id?: string | null; duration_ms: number | null; status?: string; issues?: number }[],
  running = false,
): TraceRow[] {
  const byFirst = new Map<string, (typeof turns)[number]>();
  for (const tn of turns) if (tn.first_message_id) byFirst.set(tn.first_message_id, tn);
  const users = items.filter((it) => it.kind === "user");
  // A message sent in this window has no id until the session is reopened; those pair
  // with the turns no id claimed, in order — one message, one turn.
  const claimed = new Set(users.map((it) => it.mid).filter((m): m is string => !!m && byFirst.has(m)));
  const spare = turns.filter((tn) => tn.first_message_id && !claimed.has(tn.first_message_id));
  return users.map((it, i) => {
    const tn = it.mid && byFirst.has(it.mid) ? byFirst.get(it.mid) : it.mid ? undefined : spare.shift();
    const last = i === users.length - 1;
    const working = tn ? tn.duration_ms == null && (tn.status === "running" || (last && running)) : last && running;
    return {
      n: i + 1,
      mid: it.mid,
      words: firstWords(it.text || "", 60),
      turnId: tn?.turn_id ?? null,
      durationMs: tn?.duration_ms ?? null,
      issues: tn?.issues ?? 0,
      working,
    };
  });
}

/** Whether a turn matches the list's search: its number, what you asked, the answer, tool
 * names, file names and its issues' titles, ignoring case. */
export function turnMatches(n: number, text: TurnText | undefined, issueTitles: string[], query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  if (/^\d+$/.test(q)) return String(n) === q;
  const hay = [text?.user, text?.answer, ...(text?.tools || []), ...(text?.files || []), ...issueTitles]
    .filter(Boolean).join("\n").toLowerCase();
  return hay.includes(q);
}

/** The first words of a message, on one line. */
export function firstWords(text: string, max = 70): string {
  const one = text.replace(/\s+/g, " ").trim();
  return one.length > max ? one.slice(0, max - 1).trimEnd() + "…" : one;
}
