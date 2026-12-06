import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { isComposing } from "../ime";
import { useTranslation } from "react-i18next";
import type { Attachment, SessionUsage } from "../types";
import { isPdfFile, readFile, splitDataTransfer } from "../attach";
import { ProjectBindMenu } from "./ProjectBindMenu";
import { enhancePrompt, getSettings, inspectPdf, sessionSkills, type SessionSkillRow } from "../api";
import { formatTokens, totalTokens } from "../usage";
import { Dropdown, type Option } from "./Dropdown";
import { isFreeModel } from "../providers/logos";
import { isRestrictedTier, priceHint, type ModelPrices, type ModelTiers } from "../modelPrice";
import { sortModelIds } from "../modelOrder";
import { Icon } from "./Icon";
import { IconButton } from "./IconButton";
import { Toggle } from "./Toggle";
import { BTN_OUTLINE } from "./buttons";
import { MODE_KEYS, modeLabel, normalizeMode } from "../modes";
import {
  cancelDictation,
  getDictationLevel,
  getDictationStatus,
  isTauri,
  listenDictationPartialTranscript,
  startDictation,
  stopDictation,
  type DictationStatus,
} from "../tauri";
import {
  applyPartial,
  beginSpan,
  cancelSpan,
  finalizeSpan,
  reconcileUserEdit,
  spanCaret,
  spanValue,
  type DictationSpan,
} from "../dictationSpan";

// Plan + Custom hidden for this release (owner ask 2026-07-22): Plan's approval flow isn't
// polished enough to ship, and Custom (config.toml auto-allow rules) is a power-user mode
// with no in-app explanation. The server still honors both — a session already in one of
// those modes keeps working, and ModeMenu synthesises a row for whichever one it is so the
// current mode is still legible; the picker just doesn't offer them as choices.
// Mode values on the wire are the server's canonical ones; the legacy "auto" is folded into
// "bypass-approvals" by modes.ts. Auto-Approve ("auto-approve") is the
// reviewer mode (spec: reviewed-auto-mode.md); it appears only when the server says the
// feature flag is on, wired in the settings pass — until then the picker omits it.
// `caution` prefixes the label with a warning triangle; `gated` hides the entry unless the
// server's auto_approve flag is on. Picker-local extensions of Dropdown's Option.
type ModeOption = Option & { caution?: boolean; gated?: boolean };

// Values are the server's canonical Mode values (audit 2026-09-13): the picker used to carry
// the legacy "auto" here, so every session that reported "bypass-approvals" — which is what
// the server actually emits — matched no row and lost its label, ✓ and highlight. The legacy
// spelling is still understood on the way IN, via modes.ts `normalizeMode`.
// Auto-approve is `gated`: shown only when getSettings().auto_approve is true (the feature
// flag, off by default).
// Labels/descriptions are i18n keys (resolved at render via t()); kept as keys here so the
// module-level constant stays outside the component without losing translation.
const PERMISSION_OPTIONS: ModeOption[] = [
  { value: "discuss", label: "composer.mode.discuss", description: "composer.mode.discuss_desc" },
  { value: "interactive", label: "composer.mode.interactive", description: "composer.mode.interactive_desc" },
  {
    value: "auto-approve",
    label: "composer.mode.auto_approve",
    description: "composer.mode.auto_approve_desc",
    gated: true,
  },
  {
    value: "bypass-approvals",
    label: "composer.mode.auto",
    description: "composer.mode.auto_desc",
    caution: true,
  },
];

// Descriptions for the modes the picker doesn't offer but can still have to DISPLAY (see the
// synthesised row in ModeMenu). Only Custom has one to say; Plan's name speaks for itself and
// the catalogs carry no plan_desc.
const MODE_DESCRIPTIONS: Record<string, string> = {
  custom: "composer.mode.custom_desc",
};

// No hardcoded model fallback: until the server supplies the list (a few seconds after a
// cold app boot), the picker renders a disabled "Loading models…" chip. A baked-in list
// goes stale and silently offers ids the backend never confirmed (caught 2026-07-21).

// Drop the provider prefix for display (anthropic:claude-opus-4-8 → claude-opus-4-8); full id on hover.
const shortModel = (m: string) => (m.includes(":") ? m.split(":").slice(1).join(":") : m);

// Identify an attachment by name + payload size so duplicates (e.g. the same file picked twice,
// or a prefill applied twice) collapse to one chip.
const attKey = (a: Attachment) =>
  a.kind === "text"
    ? `t:${a.name}:${a.text?.length ?? 0}`
    : `${a.kind[0]}:${a.name}:${a.data_url?.length ?? 0}`;
const mergeAttachments = (cur: Attachment[], add: Attachment[]): Attachment[] => {
  const seen = new Set(cur.map(attKey));
  return [...cur, ...add.filter((a) => !seen.has(attKey(a)))].slice(0, 8);
};

// The unsent draft, lifted so it survives a surface switch (Settings/Inbox/Library unmount
// the composer). Reported on every change and handed back on the next mount.
export type ComposerDraft = {
  text: string;
  attachments: Attachment[];
  skill: SessionSkillRow | null;
};

interface Props {
  mode: string;
  model: string;
  models?: string[];
  modelLabels?: Record<string, string>; // curated display names (raw id when absent)
  // {model id → the display label of the same-tier model the AI Gateway falls back to when
  // the shared pool rate-limits this one}. Absent off-gateway and on older backends.
  modelFallbacks?: Record<string, string>;
  // Company-gateway list prices ({model id → USD per 1M input / output tokens}) and tiers
  // ({model id → "limited"}): the picker's price note and "Restricted" tag. A model without
  // an entry shows neither — every non-gateway model, and all of them on older backends.
  modelPrices?: ModelPrices;
  modelTiers?: ModelTiers;
  // The model is FIXED once the session has history (§17): the picker renders ONLY on a fresh
  // session; after the first turn the fact lives in the topbar subtitle (§22) — no
  // interactive-then-disabled control.
  running: boolean;
  // A proposal gate (team/items) is awaiting the user: the engine is suspended,
  // so `running` is true — but typing must stay possible, because a typed reply
  // IS an answer (decline-with-feedback). Unblocks Send while the gate is up.
  gateOpen?: boolean;
  // What the open gate is, for the placeholder: a proposal to adjust, or a question
  // whose answer the composer sends.
  gateKind?: "proposal" | "question";
  connected: boolean;
  // False when the default model's provider has no key — the composer shows a "connect a model"
  // banner and routes sends to setup (preserving the draft) instead of dropping them.
  modelReady?: boolean;
  // Set alongside modelReady === false when the reason is more specific than "nothing is
  // connected": "default_model_gone" = the default was a company-gateway model that has
  // left this person's list. Same chip, same routing to Settings ▸ Models — but it says
  // "choose a model" and why, instead of "connect a model".
  modelNotice?: string | null;
  onConnectModel?: () => void;
  onConfigureVoiceInput?: () => void;
  // `opts.preflight` = the 核对 button: the server forces the 开工前核对 check on this turn.
  onSend: (
    text: string,
    attachments?: Attachment[],
    skill?: string,
    opts?: { preflight?: boolean },
  ) => void;
  // Feeds the "/" force-run popup (SKILLS-SPEC §4.1 #3): the popup lists this session's
  // effective skill menu. Absent (e.g. tests without sessions) → the popup never opens.
  sessionId?: string;
  // Session-connection phase (status-display fix, 2026-10-26): "connecting" covers the
  // window between the socket opening and the server's `ready` (engine rebuild + MCP
  // prepare) — during it the view holds no snapshot and no events can reach it;
  // "offline" is a dropped socket. The send/stop button must never look idle in either:
  // a turn the server is still running would be indistinguishable from one that ended
  // (the owner's 2026-10-25 report). Callers that never gate omit it → treated "live".
  phase?: "connecting" | "live" | "offline";
  onInterrupt: () => void;
  onModeChange: (mode: string) => void;
  onModelChange: (model: string) => void;
  // When set (Code/Cowork), the Mode menu is shown. The folder/roots + branch controls left the
  // composer for the Session settings drawer (§22) — folder access is standing session config.
  workspace?: string;
  // Unattended / send-approvals-to-Inbox — folded into the Mode menu (§22): "who approves, and
  // when" is one mental model. Absent handler = no toggle (e.g. Chat).
  unattended?: boolean;
  onUnattendedChange?: (on: boolean) => void;
  // The pending-approval card rendered above the input (plan / work-items / team / tool /
  // folder requests). Attended sessions only — Unattended parks the prompt in the Inbox.
  approvalSlot?: ReactNode;
  // The plan dock: rendered fused to the input box top edge (flattens its corners).
  planSlot?: ReactNode;
  // UX-044: "View & edit…" in the Project memory submenu routes to the memory panel.
  onOpenMemory?: () => void;
  // Push text + attachments into the composer (e.g. a start-panel task card). The `nonce` makes
  // repeated identical prefills re-apply; the user can still edit before sending.
  prefill?: { text: string; attachments?: Attachment[]; nonce: number };
  // Changes when the active conversation changes; clears any unsent draft.
  resetKey?: string;
  // The draft this composer mounts with (restored after a surface switch unmounted it) and
  // the report back to the owner on every change. A restored draft belongs to THIS
  // conversation, so a mount never clears — only a later resetKey change does.
  draft?: ComposerDraft;
  onDraftChange?: (d: ComposerDraft) => void;
  // Surface-specific hint shown in the empty textarea.
  placeholder?: string;
  // Per-session token usage (OPE-42) — absent/empty hides the usage chip entirely
  // (older servers, backends that don't report usage, fresh sessions).
  usage?: SessionUsage;
  // Context-window size (tokens) of the ACTIVE model, from the curated matrix;
  // undefined hides the fill meter (unverified/custom models) but keeps the counts.
  contextWindow?: number;
  // Settings toggle (default off): true shows the fill bar instead of the in-context count.
  contextBar?: boolean;
  // §8.4 breaker tripped this turn: the mode chip says so quietly until the turn ends
  // or an ask_user answer resets the streak.
  reviewerPaused?: boolean;
}

export function Composer(props: Props) {
  const { t } = useTranslation();
  const phase = props.phase ?? "live";
  const notLive = phase !== "live";
  // A fast connect should not blink a status chip: only a slow prepare or a real drop
  // earns visible text. The send button gates immediately regardless.
  const [slowPrepare, setSlowPrepare] = useState(false);
  useEffect(() => {
    if (phase !== "connecting") {
      setSlowPrepare(false);
      return;
    }
    const timer = window.setTimeout(() => setSlowPrepare(true), 800);
    return () => window.clearTimeout(timer);
  }, [phase]);
  const [text, setText] = useState(() => props.draft?.text ?? "");
  const [attachments, setAttachments] = useState<Attachment[]>(() => props.draft?.attachments ?? []);
  // "/" force-run (SKILLS-SPEC §4.1 #3). The popup derives from the draft: it is open while
  // the text is a bare "/query" (no whitespace yet) and no skill is picked. Selecting a row
  // inserts "/name " INLINE in the box (Claude-Code style — the slash text IS the state);
  // the user keeps typing after it, and on send the prefix is stripped while the skill name
  // rides the user_message as its own field. Editing the prefix away un-picks the skill.
  const [pendingSkill, setPendingSkill] = useState<SessionSkillRow | null>(
    () => props.draft?.skill ?? null,
  );
  const [slashSkills, setSlashSkills] = useState<SessionSkillRow[] | null>(null);
  // A failed fetch is distinct from both null (loading) and [] (genuinely no skills) — it
  // gets its own failure copy instead of the misleading "No matching skills.".
  const [slashSkillsFailed, setSlashSkillsFailed] = useState(false);
  const [slashIndex, setSlashIndex] = useState(0);
  const prefixIntact =
    pendingSkill !== null &&
    (text === `/${pendingSkill.name}` || text.startsWith(`/${pendingSkill.name} `));
  useEffect(() => {
    if (pendingSkill && !prefixIntact) setPendingSkill(null);
  }, [pendingSkill, prefixIntact]);
  const slashQuery =
    !prefixIntact && props.sessionId && text.startsWith("/") && !/\s/.test(text.slice(1))
      ? text.slice(1).toLowerCase()
      : null;
  const slashMatches = (slashSkills ?? []).filter((s) =>
    s.name.toLowerCase().includes(slashQuery ?? ""),
  );
  const fetchSlashSkills = () => {
    if (!props.sessionId) return;
    setSlashSkillsFailed(false);
    sessionSkills(props.sessionId, props.workspace)
      .then((all) => setSlashSkills(all.filter((s) => s.enabled)))
      .catch(() => setSlashSkillsFailed(true));
  };
  useEffect(() => {
    // Fetch on each popup open (fresh menu); drop when closed.
    if (slashQuery === null) {
      setSlashSkills(null);
      setSlashSkillsFailed(false);
      setSlashIndex(0);
      return;
    }
    if (slashSkills === null && !slashSkillsFailed && props.sessionId) fetchSlashSkills();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slashQuery === null]);
  const pickSkill = (s: SessionSkillRow) => {
    setPendingSkill(s);
    setText(`/${s.name} `);
    textareaRef.current?.focus();
  };
  const [dragging, setDragging] = useState(false);
  const [attachMenuOpen, setAttachMenuOpen] = useState(false);
  // UX-044: which "This session" submenu is open (bindings live server-side).
  const [bindMenu, setBindMenu] = useState<"memory" | "board" | null>(null);
  // Bindings need a session and a workspace surface (Chat has neither).
  const sessionRows = Boolean(props.sessionId && props.workspace !== undefined);
  const bindRow = (icon: "book" | "table", label: string, kind: "memory" | "board") => (
    <button
      className={
        "w-full flex items-center gap-2.5 px-3 py-1.5 text-[13px] text-left hover:bg-paper" +
        (bindMenu === kind ? " bg-paper" : "")
      }
      onClick={() => setBindMenu(bindMenu === kind ? null : kind)}
    >
      <Icon name={icon} size={15} className="shrink-0 text-muted" />
      <span className="flex-1">{label}</span>
      <Icon name="chevronRight" size={12} className="shrink-0 text-faint" />
    </button>
  );
  const [dictation, setDictation] = useState<DictationStatus | null>(null);
  const [dictationBusy, setDictationBusy] = useState<string | null>(null);
  const [dictationError, setDictationError] = useState<string | null>(null);
  // Live-dictation bookkeeping, all in refs: none of it should re-render on its own, and the
  // partial listener has to read the CURRENT values rather than the ones its closure captured.
  // `span` is the stretch of the draft dictation owns (see dictationSpan.ts); `seq` drops
  // out-of-order updates; `pendingPartial` parks an update that arrived while an input method
  // was mid-composition; `degradedNotified` keeps the "live text gave up" line to one showing.
  const dictationSpanRef = useRef<DictationSpan | null>(null);
  const partialSeqRef = useRef(0);
  const pendingPartialRef = useRef<string | null>(null);
  const degradedNotifiedRef = useRef(false);
  // Where the caret should land after the NEXT programmatic setText. Assigning textarea.value
  // through React drops the selection to the end, which would drag the view away from a
  // mid-draft dictation on every update.
  const caretRef = useRef<number | null>(null);
  const [dictationNotice, setDictationNotice] = useState<string | null>(null);
  const [recordingSeconds, setRecordingSeconds] = useState(0);
  // "Enhance prompt" (composer toolbar, idle → busy → enhanced): busy while the one-shot
  // rewrite is in flight (click again to cancel); enhanced (enhanceOriginal set) once the
  // draft has been replaced, offering "restore" back to the pre-enhance text.
  const [enhanceBusy, setEnhanceBusy] = useState(false);
  const [enhanceOriginal, setEnhanceOriginal] = useState<string | null>(null);
  const [enhanceError, setEnhanceError] = useState<string | null>(null);
  const enhanceAbortRef = useRef<AbortController | null>(null);
  const [attachNotice, setAttachNotice] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const noticeTimer = useRef<number | null>(null);

  // Rejected-attachment notice: visible ~8s, then clears (or on ✕).
  const showAttachNotice = (message: string) => {
    setAttachNotice(message);
    if (noticeTimer.current) window.clearTimeout(noticeTimer.current);
    noticeTimer.current = window.setTimeout(() => setAttachNotice(null), 8000);
  };

  useLayoutEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    // The cap must include the vertical PADDING: scrollHeight does, so a
    // padding-blind cap left the box ~20px short and scrolled the top padding
    // (plus the first line) out of the clip while typing (OPE-106). Six lines —
    // team briefs outgrew four.
    const cs = getComputedStyle(el);
    const pad =
      (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
    const max = (parseFloat(cs.lineHeight) || 22) * 6 + pad;
    const next = Math.min(el.scrollHeight, max);
    el.style.height = `${Math.max(next, 24)}px`;
    el.style.overflowY = el.scrollHeight > max ? "auto" : "hidden";
  }, [text]);

  // Put the caret back where dictation wants it after a programmatic rewrite. Only a value the
  // dictation path set is honoured (caretRef is cleared on use), so ordinary typing is untouched.
  useLayoutEffect(() => {
    const at = caretRef.current;
    if (at === null) return;
    caretRef.current = null;
    const el = textareaRef.current;
    if (!el) return;
    const position = Math.max(0, Math.min(at, el.value.length));
    el.setSelectionRange(position, position);
  }, [text]);

  // Clear the draft when the conversation changes, so a half-typed message / picked file doesn't
  // bleed from one session into another. Declared BEFORE the prefill effect: when both fire in
  // the same render (a doorway starts a new session AND prefills it), effects run in declaration
  // order — clear first, then the prefill lands on the fresh session. Cleared at most once per
  // resetKey (same ref guard as the prefill's nonce): StrictMode replays the whole effect list,
  // and an unguarded second clear would wipe the prefill, whose own guard stops it reapplying.
  // Seeded with the CURRENT resetKey so a mount never clears: a restored draft (§ surface
  // switch) belongs to this very conversation — only a LATER resetKey change wipes it.
  // "Wipes" means: the box becomes whatever the owner hands in for the INCOMING conversation
  // (its own saved draft — App keeps the text per session in localStorage so a reload, which
  // boots on a throwaway id and then switches to the resumed session, gets it back), else
  // empty. Nothing bleeds: the previous conversation's text is never carried over.
  const clearedFor = useRef<string | undefined>(props.resetKey);
  useEffect(() => {
    if (clearedFor.current === props.resetKey) return;
    clearedFor.current = props.resetKey;
    const incoming = props.draft;
    setText(incoming?.text ?? "");
    setAttachments(incoming?.attachments ?? []);
    setPendingSkill(incoming?.skill ?? null);
    resetEnhance();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.resetKey]);

  // Abort any in-flight enhance call when the composer itself unmounts (surface switch).
  useEffect(() => {
    return () => {
      enhanceAbortRef.current?.abort();
    };
  }, []);

  // A manual edit doesn't clear the "restore" backup (you can keep tweaking the enhanced
  // text and still get the original back) — EXCEPT emptying the box entirely, which drops
  // whatever enhance state was in progress rather than leaving a stale busy/restore control
  // pointed at nothing.
  useEffect(() => {
    if (!text.trim() && (enhanceBusy || enhanceOriginal !== null)) resetEnhance();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [text]);

  // Report the unsent draft up so it survives an unmount (Settings and friends are other
  // surfaces). Through a ref: the handler identity changes every render, and the draft is
  // what should drive this, not the callback.
  const onDraftChangeRef = useRef(props.onDraftChange);
  onDraftChangeRef.current = props.onDraftChange;
  useEffect(() => {
    onDraftChangeRef.current?.({ text, attachments, skill: pendingSkill });
  }, [text, attachments, pendingSkill]);

  // Apply a prefill (text + attachments) pushed from outside, then focus the composer. Applied at
  // most once per nonce (a ref guards against StrictMode/re-render double-fires), and attachments
  // are de-duplicated so the same file never lands twice.
  // Seeded from the prefill this mount ALREADY carries whenever it also restores a draft: a
  // remount (the Settings round-trip) must not re-apply a prefill the previous instance already
  // consumed and the user has since edited over. With no draft to restore there is nothing to
  // protect and a mount-time prefill still lands — that's the Skills/Library doorway, which
  // starts a new session and prefills it in the same render.
  const appliedNonce = useRef<number>(props.draft ? (props.prefill?.nonce ?? -1) : -1);
  useEffect(() => {
    const p = props.prefill;
    if (!p || p.nonce === appliedNonce.current) return;
    appliedNonce.current = p.nonce;
    setText(p.text);
    if (p.attachments?.length) setAttachments((cur) => mergeAttachments(cur, p.attachments!));
    textareaRef.current?.focus();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.prefill?.nonce]);

  // Dictation is intentionally native-only: the browser/dev build remains a local server client
  // and never turns on the browser microphone or ships audio anywhere.
  useEffect(() => {
    if (!isTauri()) return;
    const refresh = (event?: Event) => {
      const supplied = (event as CustomEvent<DictationStatus> | undefined)?.detail;
      if (supplied) {
        setDictation(supplied);
        return;
      }
      void getDictationStatus().then((status) => status && setDictation(status));
    };
    refresh();
    window.addEventListener("coworker:voice-input-changed", refresh);
    return () => window.removeEventListener("coworker:voice-input-changed", refresh);
  }, []);

  useEffect(() => {
    if (!dictation?.recording) {
      setRecordingSeconds(0);
      return;
    }
    const started = Date.now();
    const timer = window.setInterval(() => {
      setRecordingSeconds(Math.floor((Date.now() - started) / 1000));
    }, 250);
    return () => window.clearInterval(timer);
  }, [dictation?.recording]);

  // Live waveform: poll mic loudness at ~10Hz while recording; the bars scroll left so the
  // trace reads as a real input meter (owner catch on DMG #28 — the first cut's bars were
  // decorative constants and read as fake).
  const [levels, setLevels] = useState<number[]>([]);
  useEffect(() => {
    if (!dictation?.recording) {
      setLevels([]);
      return;
    }
    const timer = window.setInterval(() => {
      getDictationLevel().then((level) => {
        if (typeof level === "number") setLevels((cur) => [...cur.slice(-13), level]);
      });
    }, 100);
    return () => window.clearInterval(timer);
  }, [dictation?.recording]);

  // Rewrite the dictation span and move the caret with it. Used by every live update.
  const writeSpan = (next: DictationSpan) => {
    dictationSpanRef.current = next;
    caretRef.current = spanCaret(next);
    setText(spanValue(next));
  };

  // Live transcript. Every update carries the WHOLE transcript so far, so the span is replaced
  // rather than extended, and a lower `seq` than the last one seen is a straggler to drop.
  useEffect(() => {
    if (!dictation?.recording) return;
    let active = true;
    let unlisten = () => {};
    const apply = (live: string) => {
      const span = dictationSpanRef.current;
      // A detached span is the user's text now: writing to it would both revert their edit and
      // yank the caret to the end of the draft on every update.
      if (!span || span.detached) return;
      writeSpan(applyPartial(span, live));
    };
    // An update that lands mid-composition would rewrite the textarea under the candidate list
    // and cancel the word being typed. Park it and write it once the input method is done.
    const flushPending = () => {
      const pending = pendingPartialRef.current;
      if (pending === null) return;
      pendingPartialRef.current = null;
      apply(pending);
    };
    void listenDictationPartialTranscript((partial) => {
      if (!active) return;
      if (partial.seq <= partialSeqRef.current) return;
      partialSeqRef.current = partial.seq;
      if (partial.degraded && !degradedNotifiedRef.current) {
        degradedNotifiedRef.current = true;
        setDictationNotice(t("composer.voice.realtime_degraded"));
      }
      if (isComposing()) {
        pendingPartialRef.current = partial.text;
        return;
      }
      // Drop any parked update before writing this one. Partials are whole transcripts, so a
      // newer one supersedes a parked older one outright — and a parked one left behind would be
      // flushed by the NEXT compositionend and rewind the live text to where it was two updates
      // ago. (Reachable without composing at all: `isComposing()` also guards the 50 ms after
      // compositionend, so an update can be parked with no compositionend left to flush it.)
      pendingPartialRef.current = null;
      apply(partial.text);
    }).then((stop) => {
      if (active) unlisten = stop;
      else stop();
    });
    document.addEventListener("compositionend", flushPending);
    return () => {
      active = false;
      unlisten();
      document.removeEventListener("compositionend", flushPending);
      pendingPartialRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dictation?.recording]);

  useEffect(() => {
    if (!dictation?.recording) return;
    const cancelOnEscape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      // Escape is also how an input method cancels its candidate list. Without this guard,
      // backing out of a half-typed Chinese word threw away the whole recording with it.
      if (isComposing(event)) return;
      event.preventDefault();
      const span = dictationSpanRef.current;
      if (span) {
        const restored = cancelSpan(span);
        caretRef.current = restored.caret;
        setText(restored.value);
      }
      dictationSpanRef.current = null;
      setDictationNotice(null);
      void cancelDictation()
        .catch(() => undefined)
        .finally(() => {
          void getDictationStatus().then((status) => status && setDictation(status));
        });
    };
    window.addEventListener("keydown", cancelOnEscape);
    return () => window.removeEventListener("keydown", cancelOnEscape);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dictation?.recording]);

  const voiceReady = !!dictation?.supported && !!dictation?.model_verified && !!dictation?.test_passed;
  const recordingTime = `${Math.floor(recordingSeconds / 60)}:${String(recordingSeconds % 60).padStart(2, "0")}`;

  // Attach-time PDF thresholds (Settings → Token savings): a PDF over the user's page or
  // size limit is REJECTED with a visible notice — never attached, never silently dropped.
  // The rationale is token cost: a big PDF re-rides every turn of the conversation.
  // Everything one add has to say is collected and shown as ONE notice at the end:
  // showAttachNotice() replaces, so per-file calls would leave only the last complaint
  // standing (a folder notice vanished behind the skip notice of the file dropped with it).
  const addFiles = async (files: FileList | File[], opts: { folders?: number } = {}) => {
    const list = Array.from(files);
    const notices: string[] = [];
    if (opts.folders) notices.push(t("composer.folder_drop_unsupported"));
    let maxPages = 20;
    let maxMb = 10;
    if (list.some(isPdfFile)) {
      try {
        const s = await getSettings();
        if (s.pdf_max_pages) maxPages = s.pdf_max_pages;
        if (s.pdf_max_mb) maxMb = s.pdf_max_mb;
      } catch {
        /* offline settings fetch — fall back to defaults */
      }
    }
    // One figure for both PDF byte gates — this pre-check and readFile()'s cap below. If they
    // drift apart, a PDF under the user's limit gets eaten by the generic "skipped" notice.
    const pdfMaxBytes = maxMb * 1024 * 1024;
    const accepted: File[] = [];
    for (const file of list) {
      if (isPdfFile(file) && file.size > pdfMaxBytes) {
        notices.push(
          t("composer.pdf_too_big", { name: file.name, mb: (file.size / 1024 / 1024).toFixed(1), limit: maxMb }),
        );
        continue;
      }
      accepted.push(file);
    }
    const results = await Promise.all(
      accepted.map((f) => readFile(f, isPdfFile(f) ? { maxBytes: pdfMaxBytes } : {})),
    );
    // readFile() nulls out unsupported types, oversized files, and read errors (a folder
    // that slipped past the drop-time split lands here too) — name them, don't eat them.
    const skipped = accepted.filter((_, i) => !results[i]).map((f) => f.name || "?");
    if (skipped.length) notices.push(t("composer.attach_skipped", { names: skipped.join(", ") }));
    const read = results.filter(Boolean) as Attachment[];
    const next: Attachment[] = [];
    for (const a of read) {
      if (a.kind === "pdf" && a.data_url) {
        const info = await inspectPdf(a.data_url).catch(() => null);
        if (info?.ok && (info.pages ?? 0) > maxPages) {
          notices.push(
            t("composer.pdf_too_many_pages", { name: a.name, pages: info.pages, limit: maxPages }),
          );
          continue;
        }
        if (info && !info.ok) {
          notices.push(t("composer.pdf_unreadable", { name: a.name, error: info.error || t("composer.pdf_could_not_read") }));
          continue;
        }
      }
      next.push(a);
    }
    if (next.length) setAttachments((a) => mergeAttachments(a, next));
    if (notices.length) showAttachNotice(notices.join("\n"));
  };

  // The "+" menu offers typed shortcuts; each just narrows the OS picker's filter.
  const pickFiles = (accept: string) => {
    setAttachMenuOpen(false);
    if (fileInput.current) {
      fileInput.current.accept = accept;
      fileInput.current.click();
    }
  };

  const needsModel = props.modelReady === false;
  // The default left the gateway's list: nothing to connect, something to choose.
  const defaultGone = needsModel && props.modelNotice === "default_model_gone";

  const submitWith = (opts?: { preflight?: boolean }) => {
    // While the "/" popup is open the draft is a query, not a message — never send it.
    if (slashQuery !== null) return;
    // The visible "/name " prefix is UI state, not message text — strip it for the send;
    // the skill rides as its own field. (Named `body`, not `t`, so it can't shadow i18n's t.)
    const skill = prefixIntact ? pendingSkill!.name : undefined;
    const body = (skill ? text.slice(skill.length + 1) : text).trim();
    if (
      (!body && attachments.length === 0 && !skill) ||
      (props.running && !props.gateOpen) ||
      dictation?.recording ||
      // Enter follows the same connection gate as the waiting send button
      // (status-display fix, 2026-10-26).
      notLive ||
      dictationBusy
    )
      return;
    // No model connected: keep the draft (don't drop it) and send the user to setup instead.
    if (needsModel) {
      props.onConnectModel?.();
      return;
    }
    // Three-arg call when nothing is forced, so existing callers/tests see no extra arg.
    if (opts) props.onSend(body, attachments, skill, opts);
    else props.onSend(body, attachments, skill);
    setText("");
    setAttachments([]);
    setPendingSkill(null);
    resetEnhance();
  };
  // Param-less so it can sit on onClick/onKeyDown without receiving the event as `opts`.
  const submit = () => submitWith();
  const canSubmit =
    !!text.trim() && !(props.running && !props.gateOpen) && !dictation?.recording && !dictationBusy;

  // Composer "Enhance prompt" button — idle → busy → enhanced, per props.model, without
  // touching a session (POST /v1/prompt/enhance is session-agnostic, so it works on a draft
  // session too). Cancelling the AbortController is also how a stale response is discarded:
  // the catch below treats an aborted signal as "nothing to report", never as a failure.
  const resetEnhance = () => {
    enhanceAbortRef.current?.abort();
    enhanceAbortRef.current = null;
    setEnhanceBusy(false);
    setEnhanceOriginal(null);
    setEnhanceError(null);
  };

  const toggleEnhance = async () => {
    if (enhanceBusy) {
      // Busy → click cancels: abort only, the finally below resets enhanceBusy.
      enhanceAbortRef.current?.abort();
      return;
    }
    if (enhanceOriginal !== null) {
      // Enhanced → click restores the pre-enhance text and drops back to idle.
      setText(enhanceOriginal);
      setEnhanceOriginal(null);
      setEnhanceError(null);
      return;
    }
    if (!text.trim()) return;
    setEnhanceError(null);
    setEnhanceBusy(true);
    const controller = new AbortController();
    enhanceAbortRef.current = controller;
    try {
      const r = await enhancePrompt(text, props.model, controller.signal);
      if (controller.signal.aborted) return; // cancelled while the request was in flight
      // ok:false still arrives as an HTTP 200 (never a thrown error) — the empty-text guard
      // above catches most, but a provider failure or an empty completion still needs this
      // check, or `undefined` would land in the textarea.
      if (!r.ok || !r.text?.trim()) {
        // A model too slow to finish inside the backend's one-shot budget is the one
        // failure the user can actually act on (pick a faster model), so it gets its own
        // line instead of the generic "try again" — which, retried on the same model,
        // just spends another minute arriving at the same place.
        setEnhanceError(
          t(r.reason === "timeout" ? "composer.enhance.timed_out" : "composer.enhance.failed"),
        );
        return;
      }
      setEnhanceOriginal(text);
      setText(r.text);
    } catch {
      if (controller.signal.aborted) return; // AbortError from the cancel above — not a failure
      setEnhanceError(t("composer.enhance.failed"));
    } finally {
      if (enhanceAbortRef.current === controller) enhanceAbortRef.current = null;
      setEnhanceBusy(false);
    }
  };

  const onKey = (e: React.KeyboardEvent) => {
    // Mid-composition every key below belongs to the input method, not to us: Enter commits
    // the candidate, the arrows move through it, Escape cancels it. Bail before any of them.
    if (isComposing(e)) return;
    if (slashQuery !== null) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setSlashIndex((i) => Math.min(i + 1, Math.max(slashMatches.length - 1, 0)));
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setSlashIndex((i) => Math.max(i - 1, 0));
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setText("");
        return;
      }
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const chosen = slashMatches[slashIndex];
        if (chosen) pickSkill(chosen);
        return;
      }
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submit();
    }
  };

  const onPaste = (e: React.ClipboardEvent) => {
    const imgs = Array.from(e.clipboardData.items)
      .filter((it) => it.kind === "file" && it.type.startsWith("image/"))
      .map((it) => it.getAsFile())
      .filter(Boolean) as File[];
    if (imgs.length) {
      e.preventDefault();
      addFiles(imgs);
    }
  };

  const toggleDictation = async () => {
    if (!isTauri() || dictationBusy) return;
    setDictationError(null);
    try {
      if (dictation?.recording) {
        setDictationBusy(t("composer.starting_transcribe"));
        let transcript: string;
        try {
          transcript = await stopDictation();
        } catch (stopError) {
          // The live text is the only record of what was said — leave it in the draft and let
          // the user keep or edit it. Only the span bookkeeping is torn down.
          dictationSpanRef.current = null;
          throw stopError;
        }
        if (transcript === null) throw new Error(t("composer.err_transcribe"));
        // Read the span only now: transcribing a long recording takes seconds, and the user can
        // keep typing through it. A snapshot taken before the await would write their edits away.
        const span = dictationSpanRef.current;
        // The final transcript is a fresh pass over the whole recording, not a continuation of
        // the live text: it REPLACES the span. An empty one leaves the live text standing.
        if (span) {
          const done = finalizeSpan(span, transcript);
          caretRef.current = done.caret;
          setText(done.value);
        } else if (transcript.trim()) {
          setText((draft) => (draft.trim() ? `${draft.trimEnd()} ${transcript.trim()}` : transcript.trim()));
        }
        dictationSpanRef.current = null;
        // "Live text gave up" describes a recording that is now over and whose final transcript is
        // already in the box — leaving the notice up would have it outlive what it talks about.
        setDictationNotice(null);
        setDictation(await getDictationStatus());
        textareaRef.current?.focus();
        return;
      }

      const status = dictation || (await getDictationStatus());
      if (!status) throw new Error(t("composer.err_dictation_unavailable"));
      if (!status.supported || !status.model_verified || !status.test_passed) {
        props.onConfigureVoiceInput?.();
        return;
      }
      // Coordination with "Enhance prompt": a "restore" landing mid-dictation would wipe
      // whatever the mic has since transcribed into the box, so starting a recording drops
      // any enhance state first (2nd item's design owes the 1st item this call).
      resetEnhance();
      // Read the caret BEFORE the await: opening the microphone can take a moment, and the
      // textarea may lose focus (and with it selectionStart) while the permission prompt is up.
      const box = textareaRef.current;
      const caret = box ? (box.selectionStart ?? box.value.length) : text.length;
      setDictationBusy(t("composer.starting_mic"));
      const recording = await startDictation();
      if (!recording?.recording) throw new Error(t("composer.err_mic_start"));
      partialSeqRef.current = 0;
      pendingPartialRef.current = null;
      degradedNotifiedRef.current = false;
      setDictationNotice(null);
      // Reserve the span before the recording flag flips: the partial listener starts with it.
      dictationSpanRef.current = beginSpan(text, caret);
      setDictation(recording);
    } catch (error) {
      const message =
        error instanceof Error ? error.message.trim() : typeof error === "string" ? error.trim() : "";
      // No readable message means the native side failed before it had anything to say — almost
      // always the recogniser refusing to load, which is a "re-verify the model packs" problem.
      setDictationError(message || t("composer.err_dictation_engine"));
      const status = await getDictationStatus();
      if (status) setDictation(status);
    } finally {
      setDictationBusy(null);
    }
  };

  const modelsLoaded = !!(props.models && props.models.length);
  // A click on the "Loading models…" placeholder is a real intent to open the picker: remember
  // it and mount the Dropdown already open once the list lands. On a cold packaged-app boot
  // the list can trail the UI reveal by a beat, and the placeholder looked exactly like the
  // live chip — so the first click "did nothing" and only the second opened (owner-hit
  // 2026-09-03). Cleared once consumed so a later remount doesn't reopen on its own.
  const [openOnLoad, setOpenOnLoad] = useState(false);
  useEffect(() => {
    if (modelsLoaded && openOnLoad) setOpenOnLoad(false);
  }, [modelsLoaded, openOnLoad]);
  // Same order as every other model list: by id, newest first (modelOrder.ts).
  const modelOptions: Option[] = sortModelIds(
    Array.from(new Set([props.model, ...(props.models || [])])),
  ).map((m) => {
    // An Option carries ONE badge slot, and two facts compete for it: "free" and "has a
    // same-tier stand-in when the shared gateway pool is busy". Free wins the slot —
    // it's the one that changes what a turn costs — and the stand-in, which only ever
    // matters on a paid gateway model, joins the tooltip instead of inventing a second
    // chip the dropdown has no room for.
    const free = isFreeModel(m);
    // "GPT-5.6 Sol · via Cloudflare" → "GPT-5.6 Sol": inside a sentence about a fallback,
    // the routing suffix is noise (same trim the topbar subtitle does).
    const standIn = props.modelFallbacks?.[m]?.split(" · ")[0];
    const standInTip = standIn ? t("composer.fallback_badge_tip", { model: standIn }) : "";
    const freeTip = t("Runs on your own machine — no model bill");
    const badge = free
      ? { badge: t("Free"), badgeTitle: [freeTip, standInTip].filter(Boolean).join(" · ") }
      : standIn
        ? { badge: t("composer.fallback_badge"), badgeTitle: standInTip }
        : {};
    // Price and tier are NOT badges: the price is a muted note at the row's right edge
    // (numbers only — the tooltip carries the unit), and "Restricted" is a quiet outlined
    // tag by the name. Neither takes the pill above, and neither renders without data.
    const price = priceHint(props.modelPrices?.[m], t);
    const restricted = isRestrictedTier(props.modelTiers?.[m]);
    return {
      value: m,
      label: props.modelLabels?.[m] || shortModel(m),
      ...badge,
      ...(restricted ? { tag: t("models.restricted"), tagTitle: t("models.restricted_tip") } : {}),
      ...(price ? { meta: price.short, metaTitle: price.title } : {}),
    };
  });

  // The send button is accent only when there's something to send — subtle grey otherwise, so the
  // composer isn't carrying a constant blue dot.
  // A pinned /skill is sendable content on its own (tester catch 2026-07-26: the arrow
  // stayed grey after picking a skill, reading as "stuck").
  const hasContent = text.trim().length > 0 || attachments.length > 0 || !!pendingSkill;

  return (
    <div className="composer-wrap px-6 pb-5 pt-4" data-tour="composer">
      {props.approvalSlot}

      {defaultGone && (
        <div
          className="max-w-3xl mx-auto mb-2 px-1 text-[12px] text-warnInk"
          role="alert"
          data-testid="model-default-gone"
        >
          {t("models.default_gone")}
        </div>
      )}

      {dictationError && (
        <div className="max-w-3xl mx-auto mb-2 px-1 text-[12px] text-red-600" role="alert">
          {dictationError}
        </div>
      )}

      {enhanceError && (
        <div className="max-w-3xl mx-auto mb-2 px-1 text-[12px] text-red-600" role="alert">
          {enhanceError}
        </div>
      )}

      {/* Live text gave up (weak machine, or the streaming model would not load). Not an error:
          the recording and the final transcript are unaffected, so this stays quiet. */}
      {dictationNotice && (
        <div className="max-w-3xl mx-auto mb-2 px-1 text-[12px] text-muted" role="status">
          {dictationNotice}
        </div>
      )}


      {/* Rejected-attachment notice (PDF over the user's Token-savings thresholds). */}
      {attachNotice && (
        <div
          data-testid="attach-notice"
          className="max-w-3xl mx-auto mb-1.5 flex items-center gap-2 rounded-lg border border-warnInk/30 bg-warnSoft px-3 py-1.5 text-[13px] text-warnInk"
        >
          <span className="flex-1 whitespace-pre-line">{attachNotice}</span>
          <IconButton
            variant="inline"
            icon="x"
            size={12}
            className="opacity-60 hover:opacity-100"
            label={t("common.dismiss")}
            onClick={() => setAttachNotice(null)}
          />
        </div>
      )}

      {/* Attachments preview — a strip ABOVE the input box (mock/Claude-style). */}
      {attachments.length > 0 && (
        <div className="max-w-3xl mx-auto mb-1.5 flex flex-wrap gap-2">
          {attachments.map((a, i) => (
            <AttachChip key={i} a={a} onRemove={() => setAttachments((all) => all.filter((_, j) => j !== i))} />
          ))}
        </div>
      )}

      {props.planSlot}
      <div
        className={
          "composer max-w-3xl mx-auto rounded-2xl border border-line bg-panel shadow-sm" +
          (props.planSlot ? " rounded-t-none" : "") +
          (dragging ? " dragging" : "")
        }
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          // Folders can't ride HTML5 drops (no absolute path reaches the webview), so a
          // whole-folder drag must say so instead of silently attaching nothing.
          const { files, folders } = splitDataTransfer(e.dataTransfer);
          if (files.length || folders) addFiles(files, { folders });
        }}
      >
        {/* "/" force-run popup — in-flow above the textarea; rows are the session's
            effective menu only (muted/disabled skills never appear). */}
        {slashQuery !== null && (
          <div className="px-2 pt-2" data-testid="skill-popup" role="listbox" aria-label={t("Skills")}>
            {slashSkillsFailed ? (
              <div className="px-2 py-1.5 flex items-center gap-2 text-[12px] text-faint">
                <span className="flex-1">{t("composer.skills_load_failed")}</span>
                <button
                  type="button"
                  className="text-accent font-medium shrink-0"
                  data-testid="composer-skills-retry"
                  onClick={fetchSlashSkills}
                >
                  {t("common.retry")}
                </button>
              </div>
            ) : slashSkills === null ? (
              <div className="px-2 py-1.5 text-[12px] text-faint">{t("Loading skills…")}</div>
            ) : slashMatches.length === 0 ? (
              <div className="px-2 py-1.5 text-[12px] text-faint">{t("No matching skills.")}</div>
            ) : (
              slashMatches.map((s, i) => (
                <button
                  key={s.name}
                  role="option"
                  aria-selected={i === slashIndex}
                  className={
                    "w-full text-left flex items-center gap-2 px-2 py-1.5 rounded-lg " +
                    (i === slashIndex ? "bg-paper" : "hover:bg-paper")
                  }
                  onMouseEnter={() => setSlashIndex(i)}
                  onClick={() => pickSkill(s)}
                >
                  <span className="text-[13px] font-medium text-accent shrink-0">/{s.name}</span>
                  <span className="text-[12px] text-faint truncate flex-1">{s.description}</span>
                  {/* 来源与升级 §3: a manual skill runs only when picked here — say so,
                      since this popup is the one place it can be started. */}
                  {s.manual ? (
                    <span
                      className="text-[11px] px-1.5 py-0.5 rounded-full border border-line text-faint shrink-0"
                      title={t("skills.manual_tip")}
                    >
                      {t("skills.manual_badge")}
                    </span>
                  ) : null}
                  <span className="text-[11px] px-1.5 py-0.5 rounded-full border border-line text-faint shrink-0">
                    {s.scope === "external"
                      ? s.source_id
                        ? t(`skills.source_name.${s.source_id}`, {
                            defaultValue: s.source_label || t("skills.scope_external"),
                          })
                        : s.source_label || t("skills.scope_external")
                      : s.scope}
                  </span>
                </button>
              ))
            )}
          </div>
        )}
        <textarea
          ref={textareaRef}
          className="w-full block px-3.5 pt-3.5 pb-1.5 text-[14px]"
          placeholder={
            props.gateOpen
              ? t(props.gateKind === "question" ? "composer.placeholder_question" : "composer.placeholder_gate")
              : props.placeholder || t("composer.placeholder")
          }
          value={text}
          onChange={(e) => {
            const next = e.target.value;
            setText(next);
            // Keep the dictation span pointed at the right stretch of the draft: an edit beside
            // it moves the boundary, an edit inside it detaches the span for good.
            const span = dictationSpanRef.current;
            if (span) dictationSpanRef.current = reconcileUserEdit(span, next);
          }}
          onKeyDown={onKey}
          onPaste={onPaste}
          rows={1}
        />

        {/* Three-control row (§22): + attach · Mode ⌄ …(right)… model (fresh only) · send */}
        <div className="px-2.5 pb-2.5 pt-1 flex min-w-0 items-center gap-1.5">
          {/* + attach menu */}
          <div className="relative">
            <IconButton
              small
              icon="plus"
              size={17}
              label={t("composer.attach")}
              active={attachMenuOpen}
              onClick={() => setAttachMenuOpen((v) => !v)}
            />
            {attachMenuOpen && (
              <>
                <div
                  className="fixed inset-0 z-30"
                  onClick={() => {
                    setAttachMenuOpen(false);
                    setBindMenu(null);
                  }}
                />
                <div className="absolute z-40 bottom-full mb-1 left-0 min-w-[200px] rounded-xl border border-line bg-panel shadow-2xl py-1.5">
                  {sessionRows && (
                    <div className="px-3 pt-1 pb-0.5 text-[10.5px] font-semibold tracking-wide uppercase text-faint">
                      {t("composer.attach_this_message")}
                    </div>
                  )}
                  {attachItem("image", t("composer.attach_image"), () => pickFiles("image/*"))}
                  {attachItem("file", "PDF", () => pickFiles("application/pdf,.pdf"))}
                  {attachItem(
                    "fileCode",
                    t("composer.attach_other"),
                    () => pickFiles("text/*,.md,.csv,.json,.yaml,.yml,.log,.py,.ts,.tsx,.js,.rs,.go,.toml"),
                  )}
                  {sessionRows && (
                    <>
                      <div className="my-1 border-t border-line" />
                      <div className="px-3 pt-0.5 pb-0.5 text-[10.5px] font-semibold tracking-wide uppercase text-faint">
                        {t("composer.attach_this_session")}
                      </div>
                      {bindRow("book", t("composer.bind_memory"), "memory")}
                      {bindRow("table", t("composer.bind_board"), "board")}
                    </>
                  )}
                </div>
                {bindMenu && props.sessionId && (
                  <ProjectBindMenu
                    sessionId={props.sessionId}
                    kind={bindMenu}
                    onClose={() => {
                      setBindMenu(null);
                      setAttachMenuOpen(false);
                    }}
                    onOpenMemory={props.onOpenMemory}
                  />
                )}
              </>
            )}
          </div>
          <input
            ref={fileInput}
            type="file"
            multiple
            style={{ display: "none" }}
            onChange={(e) => {
              if (e.target.files) addFiles(e.target.files);
              e.target.value = "";
            }}
          />

          {/* Listening replaces the quiet middle controls with a LIVE waveform (mic RMS,
              polled ~10Hz, scrolling left) + elapsed time (§37). */}
          {dictation?.recording ? (
            <div className="voice-wave-row flex-1 flex items-center gap-2 ml-1" aria-hidden="true">
              <span className="voice-wave-line" />
              <span className="voice-wave-bars">
                {Array.from({ length: 14 }, (_, index) => {
                  const level = levels[levels.length - 14 + index] ?? 0;
                  return <i key={index} style={{ height: Math.round(4 + level * 24) }} />;
                })}
              </span>
              <span className="text-[12px] text-muted tabular-nums">{recordingTime}</span>
              {/* Live text is a preview from the streaming model; the final pass is more
                  accurate and replaces it wholesale, which the user should know BEFORE they
                  start correcting words that are about to be rewritten. It also runs BEHIND the
                  speaker by design — this model will not give up a word until silence has
                  followed it, so at the moment Stop is pressed the last few characters are
                  still missing (measured: three, on an eight-second sentence) and the stop is
                  what fetches them. Saying so is the difference between "it cut off my ending"
                  and "the ending is on its way". */}
              <span className="text-[11px] text-faint truncate hidden sm:inline">
                {t("composer.voice.live_status")}
              </span>
            </div>
          ) : props.workspace !== undefined ? (
            <ModeMenu
              reviewerPaused={props.reviewerPaused}
              mode={props.mode}
              onModeChange={props.onModeChange}
              unattended={props.unattended}
              onUnattendedChange={props.onUnattendedChange}
            />
          ) : null}

          {dictationBusy === t("composer.starting_transcribe") && <span className="text-[12px] text-accent">{dictationBusy}</span>}

          <span className="ml-auto" />

          {/* "Enhance prompt" — idle (sparkle) → busy (stop, click cancels) → enhanced
              (refresh, active — click restores the pre-enhance text). Session-agnostic
              (works on a draft), so it lives beside the model picker rather than gated on
              props.sessionId. Same size config as the mic button below (small hit area +
              explicit 16px glyph) — owner report 2026-09-16 read the sparkle as noticeably
              smaller than mic even though both used IconButton's `small` default; pinning
              the glyph size explicitly on both keeps them locked together instead of two call
              sites quietly relying on the same implicit default. */}
          {!dictation?.recording && (
            <IconButton
              small
              size={16}
              icon={enhanceBusy ? "stop" : enhanceOriginal !== null ? "refresh" : "sparkle"}
              className={enhanceBusy ? "animate-pulse" : undefined}
              active={enhanceOriginal !== null}
              disabled={!enhanceBusy && !text.trim()}
              label={
                enhanceBusy
                  ? t("composer.enhance.busy")
                  : enhanceOriginal !== null
                    ? t("composer.enhance.restore")
                    : t("composer.enhance.enhance")
              }
              onClick={() => void toggleEnhance()}
            />
          )}

          {/* 开工前核对 — sends the draft with the pre-flight check forced for this turn
              (coworker/guidance.py). The automatic check only runs on a session's first
              task message; this button is how the user asks for it on any later message
              (or when the automatic one is off in Settings). Same size config as the
              enhance button beside it. */}
          {!dictation?.recording && (
            <IconButton
              small
              size={16}
              icon="checklist"
              disabled={!canSubmit || needsModel}
              label={t("composer.preflight_send")}
              data-testid="composer-preflight"
              onClick={() => submitWith({ preflight: true })}
            />
          )}

          {/* token usage (OPE-42) — a quiet chip; hidden until the server reports usage.
              Shows the context-window fill bar alone (the session total lives in the
              popover), or the session total when there's no window / the bar is off. */}
          {!dictation?.recording && props.usage && totalTokens(props.usage) > 0 && (
            <UsageChip
              usage={props.usage}
              contextWindow={props.contextWindow}
              contextBar={props.contextBar}
              model={props.model}
              modelLabels={props.modelLabels}
            />
          )}

          {/* model — a quiet chip, now for the session's whole life (§17 rev 2026-07-22:
              mid-session switching shipped, so the picker stays actionable; the topbar
              subtitle still states the current model). */}
          {/* data-tour wrapper: the guided tour spotlights whichever model control is live.
              Fork-only — upstream has no tour, so a merge that rewrites this block drops the
              wrapper silently and the tour skips its "Pick a model" step (2026-09-01). */}
          {/* min-w-0: this is the one control allowed to give way. Every other item on the row
              is flex:none, so when a narrow session column (artifact panel open, small window)
              runs out of room the model label truncates instead of pushing Send/Stop out of the
              composer (upstream #208, 4178d680; see `.composer [data-tour="model"]` in styles.css). */}
          {!dictation?.recording && (
            <span className="inline-flex min-w-0" data-tour="model">
              {needsModel ? (
                <button
                  className="pill model-warn chip"
                  onClick={() => props.onConnectModel?.()}
                  title={defaultGone ? t("models.default_gone") : t("composer.model.connect")}
                  aria-label={defaultGone ? t("models.default_gone") : t("composer.model.none_aria")}
                >
                  <span className="pill-label">
                    {defaultGone ? t("composer.model.choose") : t("composer.model.none")}
                  </span>
                  <span className="model-warn-ico" aria-hidden>⚠</span>
                </button>
              ) : modelsLoaded ? (
                <Dropdown
                  value={props.model}
                  options={modelOptions}
                  onChange={props.onModelChange}
                  align="right"
                  defaultOpen={openOnLoad}
                />
              ) : (
                // Not `disabled`: a disabled button swallows the click, and the user who
                // clicked here wanted the picker — keep the click and open on arrival. The
                // spinner is what tells it apart from the live chip (the text alone didn't).
                <button
                  type="button"
                  className="pill chip text-faint cursor-progress"
                  aria-busy="true"
                  data-testid="models-loading"
                  title={t("composer.model.loading_title")}
                  onClick={() => setOpenOnLoad(true)}
                >
                  <span className="spinner mr-1" aria-hidden="true" />
                  <span className="pill-label">{t("composer.model.loading")}</span>
                </button>
              )}
            </span>
          )}

          {notLive && (slowPrepare || phase === "offline") && (
            // Plain-language connection state (800 ms grace on a fast connect; a drop
            // always shows). The waiting send button above covers the same fact for
            // clicking; this line covers just *looking* at the window.
            <span className="pill chip text-faint" style={{ whiteSpace: "nowrap" }} data-testid="composer-phase">
              <span className="spinner mr-1" aria-hidden="true" />
              <span className="pill-label">
                {t(
                  phase === "offline"
                    ? "composer.status.reconnecting"
                    : "composer.status.connecting",
                )}
              </span>
            </span>
          )}

          {/* mic — immediately before send (owner call, DMG #28 walkthrough). Same size config
              as the "Enhance prompt" button above (small hit area + explicit 16px glyph) —
              keep the two pinned together, see the comment there. */}
          {isTauri() && (
            <IconButton
              small
              size={16}
              icon={dictation?.recording ? "stop" : "mic"}
              className={
                (dictation?.recording ? "recording" : "") +
                (dictationBusy ? " opacity-60" : "") +
                (!voiceReady && !dictation?.recording ? " opacity-40" : "")
              }
              onClick={() => void toggleDictation()}
              disabled={!!dictationBusy}
              label={
                (dictationBusy && t(dictationBusy)) ||
                (dictation?.recording
                  ? t("composer.voice.stop_dictation")
                  : voiceReady
                    ? t("composer.voice.start_dictation_btn")
                    : t("composer.voice.configure"))
              }
              aria-disabled={!voiceReady && !dictation?.recording}
            />
          )}

          {/* send / stop — a pending gate re-opens Send: the reply resolves it */}
          {props.running && !props.gateOpen ? (
            <button className={BTN_OUTLINE} onClick={props.onInterrupt}>
              {t("composer.stop")}
            </button>
          ) : notLive ? (
            // The gate is real but the connection is not. A plain send arrow here reads
            // as "idle, ready to go" — which is exactly what made a turn the server was
            // still running look finished/dead (owner report 2026-10-25). Show a waiting
            // state whenever the socket has not delivered `ready` or has dropped.
            <button
              type="button"
              disabled
              className="w-7 h-7 rounded-full grid place-items-center shrink-0 bg-paper border border-line text-faint cursor-progress"
              title={t(
                phase === "offline" ? "composer.status.reconnecting" : "composer.status.connecting",
              )}
              aria-label={t("composer.status.waiting")}
              data-testid="composer-waiting"
            >
              <span className="spinner" aria-hidden="true" />
            </button>
          ) : (
            <button
              className={
                "w-7 h-7 rounded-full grid place-items-center shrink-0 transition-colors " +
                (hasContent && props.connected && !dictation?.recording && !dictationBusy
                  ? "bg-accent text-white hover:brightness-105"
                  : "bg-paper border border-line text-faint")
              }
              onClick={submit}
              disabled={!props.connected || !!dictation?.recording || !!dictationBusy}
              title={
                defaultGone
                  ? t("models.default_gone")
                  : needsModel
                    ? t("composer.connect_to_send")
                    : undefined
              }
              aria-label={t("common.send")}
            >
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M12 19V5M5 12l7-7 7 7" />
              </svg>
            </button>
          )}
        </div>
      </div>
      <span className="sr-only" role="status" aria-live="polite">
        {dictation?.recording
          ? t("composer.listening_sr", { time: recordingTime })
          : dictationBusy || (enhanceBusy ? t("composer.enhance.busy") : "")}
      </span>
    </div>
  );
}

// Token-usage chip + popover (OPE-42). Trigger: a tiny context-fill meter (only when the
// active model's window is known) + the session's total token count. Click → per-model
// breakdown. Tokens only, never dollars (true cost is unknowable client-side — discounted
// pricing, per-provider cache billing).
function UsageChip({
  usage,
  contextWindow,
  contextBar,
  model,
  modelLabels,
}: {
  usage: SessionUsage;
  contextWindow?: number;
  contextBar?: boolean;
  model: string;
  modelLabels?: Record<string, string>;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const total = totalTokens(usage);
  const pct = contextWindow
    ? Math.min(100, Math.round((usage.context / contextWindow) * 100))
    : null;
  // Settings can hide the bar; without a known window there is nothing to fill either.
  const showBar = pct !== null && contextBar === true;
  // Release hold (owner call 2026-08-24): cumulative session totals need more vetting
  // before they ship — cache-read sums across turns read like a bill. Until then the
  // chip and popover speak context-window only. Flip this to restore the breakdown.
  const SHOW_SESSION_TOTALS = false;
  const labelFor = (id: string) =>
    id === "unknown" ? t("Unknown model") : modelLabels?.[id] || shortModel(id);
  // One field per line, session-summed (owner ask 2026-07-28). Values are cumulative
  // across the whole session, never just the last turn; "Input" is the fresh
  // (uncached) share — the cached share sits in the cache rows at its own price.
  const stat = (label: string, value: number) => (
    <div className="flex items-baseline justify-between text-[12px] leading-snug">
      <span className="text-faint">{label}</span>
      <span className="text-ink tabular-nums">{formatTokens(value)}</span>
    </div>
  );
  return (
    <div className="relative">
      <button
        className="inline-flex items-center gap-1.5 px-2 py-1 rounded-lg text-[12px] text-muted hover:text-ink hover:bg-paper shrink-0"
        onClick={() => setOpen((v) => !v)}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={t("Token usage")}
        title={
          pct !== null
            ? t("Context window {{pct}}% full — {{used}} of {{window}}", {
                pct,
                used: formatTokens(usage.context),
                window: formatTokens(contextWindow as number),
              })
            : t("In context now: {{tokens}} tokens", { tokens: formatTokens(usage.context) })
        }
        data-testid="usage-chip"
      >
        {/* The bar is the context-window fill. With totals on release hold, the numeric
            fallback is the in-context size — the one figure we trust — never the
            cumulative session total. */}
        {showBar ? (
          <span className="w-12 h-1.5 rounded-full bg-line overflow-hidden" aria-hidden="true">
            <span
              className="block h-full bg-accent transition-all"
              style={{ width: `${Math.max(pct as number, 4)}%` }}
            />
          </span>
        ) : (
          <span className="tabular-nums">
            {SHOW_SESSION_TOTALS ? formatTokens(total) : formatTokens(usage.context)}
          </span>
        )}
      </button>
      {open && (
        <>
          <div className="fixed inset-0 z-30" onClick={() => setOpen(false)} />
          <div
            className="absolute z-40 bottom-full mb-1 right-0 w-[280px] rounded-xl border border-line bg-panel shadow-2xl p-3"
            role="menu"
            data-testid="usage-popover"
          >
            {contextWindow ? (
              <div className="mb-2.5">
                <div className="text-[11px] uppercase tracking-[0.06em] text-faint font-semibold mb-1">
                  {t("Context window")}
                </div>
                <div className="h-1.5 rounded-full bg-line overflow-hidden">
                  <div
                    className="h-full bg-accent transition-all"
                    style={{ width: `${pct}%` }}
                  />
                </div>
                <div className="mt-1 text-[12px] text-muted tabular-nums">
                  {t("{{used}} of {{window}} · {{pct}}%", {
                    used: formatTokens(usage.context),
                    window: formatTokens(contextWindow),
                    pct,
                  })}
                </div>
              </div>
            ) : usage.context > 0 ? (
              <div className="mb-2.5 text-[12px] text-muted tabular-nums">
                {t("In context now: {{tokens}} tokens", { tokens: formatTokens(usage.context) })}
              </div>
            ) : null}
            {SHOW_SESSION_TOTALS && (<>
            <div className="text-[11px] uppercase tracking-[0.06em] text-faint font-semibold mb-1">
              {t("Session totals")}
            </div>
            <div className="flex flex-col gap-1.5">
              {Object.entries(usage.byModel).map(([id, u]) => (
                <div key={id}>
                  <div className="text-[12px] text-ink font-medium truncate" title={id}>
                    {labelFor(id)}
                  </div>
                  {/* Every row is a session sum. With a cache split, the input rows are
                      the three BILLING CLASSES of input (each priced differently) and
                      read as components: uncached + cache reads + cache writes = total.
                      Without one (Ollama, compat vendors), plain "Input" says it all. */}
                  <div className="mt-0.5 flex flex-col gap-0.5">
                    {u.cache_read + u.cache_write > 0 ? (
                      <>
                        {stat(t("Uncached input"), u.input)}
                        {stat(t("Cache reads"), u.cache_read)}
                        {stat(t("Cache writes"), u.cache_write)}
                        {stat(t("Total input"), u.input + u.cache_read + u.cache_write)}
                      </>
                    ) : (
                      stat(t("Input"), u.input)
                    )}
                    {stat(t("Output"), u.output)}
                  </div>
                </div>
              ))}
            </div>
            <div className="mt-2 pt-2 border-t border-line flex items-baseline justify-between text-[12px]">
              <span className="text-faint">{t("Total")}</span>
              <span className="text-ink tabular-nums">{t("{{tokens}} tokens", { tokens: formatTokens(total) })}</span>
            </div>
            </>)}
            {model && !modelLabels?.[model] && contextWindow === undefined && (
              <div className="mt-1 text-[11px] text-faint leading-snug">
                {t("Context meter unavailable for custom models.")}
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}

// The composer's Mode menu (§22): a quiet "Mode ⌄" chip opening the five permission options with
// the current one marked, plus — when the session supports it — the "Send approvals to Inbox"
// toggle at the bottom (the old standalone InboxControl, folded in).
function ModeMenu({
  mode,
  onModeChange,
  unattended,
  onUnattendedChange,
  reviewerPaused,
}: {
  mode: string;
  onModeChange: (mode: string) => void;
  unattended?: boolean;
  onUnattendedChange?: (on: boolean) => void;
  reviewerPaused?: boolean;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  // The Auto-Approve entry is gated on the server flag. Fetch once on first open; a session
  // already IN auto-approve mode always shows its own entry so the current mode is legible
  // even if the flag was later turned off.
  const [autoApproveEnabled, setAutoApproveEnabled] = useState(false);
  useEffect(() => {
    if (!open) return;
    getSettings()
      .then((s) => setAutoApproveEnabled(s.auto_approve === true))
      .catch(() => {});
  }, [open]);
  // Normalise ONCE, here: `mode` comes straight off the wire (the server's "ready", a
  // mode_changed echo, a persisted session) and may still carry the legacy "auto" spelling.
  // Everything below compares against `value`, and `onModeChange` only ever emits canonical
  // option values — so no legacy spelling leaves this component (audit 2026-09-13).
  const value = normalizeMode(mode);
  const offered = PERMISSION_OPTIONS.filter(
    (o) => !o.gated || autoApproveEnabled || o.value === value,
  );
  // Plan and Custom aren't offered in the picker (see PERMISSION_OPTIONS above), but a session
  // started from the CLI/TUI — or an older config — can already BE in one. Synthesise a row
  // for the current mode so the ✓ and the selected-row highlight always have a home instead of
  // an open menu where nothing looks chosen (audit 2026-09-13).
  const options: ModeOption[] = offered.some((o) => o.value === value)
    ? offered
    : [
        ...offered,
        { value, label: MODE_KEYS[value] ?? value, description: MODE_DESCRIPTIONS[value] },
      ];
  return (
    <div className="relative">
      {/* Borderless, and it names the CHOSEN mode (owner ask 2026-07-11, competitor composer
          comparison): "Ask for approval ⌄" not a generic "Mode ⌄" pill. aria-label stays
          "Mode" so the accessible name is stable across mode changes. */}
      <button
        className="inline-flex items-center gap-1 px-2 py-1 rounded-lg text-[12px] text-muted hover:text-ink hover:bg-paper shrink-0"
        onClick={() => setOpen((v) => !v)}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={t("composer.mode_label")}
        title={
          `${t("composer.mode_label")}: ${modeLabel(t, value)}` +
          (reviewerPaused && value === "auto-approve" ? " · " + t("composer.reviewer_paused_tip") : "") +
          (unattended ? " · " + t("composer.approvals_to_inbox") : "")
        }
      >
        {modeLabel(t, value)}
        {reviewerPaused && value === "auto-approve" && (
          <span className="text-[11px] text-warnInk" data-testid="mode-paused">· {t("composer.paused")}</span>
        )}
        <Icon name="chevronDown" size={11} className="text-faint" />
      </button>
      {open && (
        <>
          <div className="fixed inset-0 z-30" onClick={() => setOpen(false)} />
          <div
            className="absolute z-40 bottom-full mb-1 left-0 w-[260px] rounded-xl border border-line bg-panel shadow-2xl p-1.5"
            role="menu"
            data-testid="mode-menu"
          >
            {options.map((o) => (
              <button
                key={o.value}
                className="w-full flex flex-col items-start px-2.5 py-1.5 rounded-lg text-left hover:bg-paper"
                onClick={() => {
                  onModeChange(o.value);
                  setOpen(false);
                }}
              >
                <span
                  className={
                    "flex items-center text-[13px] " +
                    (o.value === value ? "font-medium text-accent" : "text-ink")
                  }
                >
                  {o.caution && (
                    <Icon name="warning" size={13} className="mr-1.5 shrink-0 text-warnInk" />
                  )}
                  {t(o.label)}
                  {o.value === value && <span className="ml-1.5">✓</span>}
                </span>
                <span className="text-[11px] text-faint leading-snug">{t(o.description ?? "")}</span>
              </button>
            ))}
            {onUnattendedChange && (
              <>
                <div className="my-1 border-t border-line" />
                <div className="flex items-center gap-2 px-2.5 py-1.5">
                  <span className="flex-1 min-w-0">
                    <span className="block text-[13px] text-ink">{t("composer.approvals_to_inbox")}</span>
                    <span className="block text-[11px] text-faint leading-snug">
                      {t("composer.approvals_to_inbox_help")}
                    </span>
                  </span>
                  <Toggle
                    checked={!!unattended}
                    onChange={onUnattendedChange}
                    title={t("composer.send_approvals_to_inbox")}
                  />
                </div>
              </>
            )}
          </div>
        </>
      )}
    </div>
  );
}

// A row in the "+" attach menu.
function attachItem(icon: "image" | "file" | "fileCode", label: string, onClick: () => void) {
  return (
    <button
      className="w-full flex items-center gap-2.5 px-3 py-1.5 text-[13px] text-left hover:bg-paper"
      onClick={onClick}
    >
      <Icon name={icon} size={15} className="shrink-0 text-muted" /> {label}
    </button>
  );
}

function AttachChip({ a, onRemove }: { a: Attachment; onRemove: () => void }) {
  const { t } = useTranslation();
  return (
    <div className={"attach-chip" + (a.kind === "image" ? " img" : "")}>
      {a.kind === "image" ? (
        <img src={a.data_url} alt={a.name} />
      ) : (
        <>
          <Icon name="file" size={13} />
          <span className="attach-name">{a.name}</span>
        </>
      )}
      <IconButton
        variant="inline"
        icon="x"
        size={11}
        className="attach-x"
        label={t("common.remove")}
        onClick={onRemove}
      />
    </div>
  );
}
