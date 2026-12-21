"""Session manager — owns engines (one per session), stores, and the provider.

Each session is bound to a workspace folder (Code requires one). Storage is a single DB
under a data dir (global for the real server, per-workspace for tests), so recents and
sessions span folders.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .. import procutil
from ..taskutil import spawn_retained
from ..agent import build_engine
from ..agents import get_agent
from ..connections import (
    PersonaConnectionStore,
    SessionConnectionStore,
    effective as effective_connections,
)
from ..inbox import InboxStore, args_preview
from ..inbox_routing import InboxRouting
from ..personas import PersonaRegistry
from ..personas.registry import (
    BASELINE_ALWAYS_ON,
    BASELINE_LOCKED,
    DEFAULT_IS_LOCKED,
    DEFAULT_LOCKED,
    DEFAULT_PERSONA_ID,
    PersonaRefused,
)
from ..personas.registry import set_registry as set_persona_registry
from ..selfwake import WakeStore
from ..observability import Recorder, RecordingStore
from ..observability import read_api as recording_api
from ..observability import rollups as recording_rollups
from ..observability import scopes as _obs_scopes
from ..observability import signals as recording_signals
from ..observability import stamps as _obs_stamps
from ..observability import usage_api
from ..observability.export import ObservabilityExport
from ..observability.provider_view import RecordingProvider, tag as tag_provider
from ..mentions import MentionSessionStore
from ..subscriptions import ChannelBuffer, SubscriptionStore
from ..unrouted import UnroutedStore
from ..unattended import UnattendedRegistry
from ..audit import AuditStore
from ..config import load_config, workspace_allowed_commands
from ..conversations import LOST_TOOL_RESULT, ConversationStore, title_from
from ..engine import PREFLIGHT_ID_PREFIX, ApprovalOutcome, Approver, TurnEngine
from ..roots import RootDir, user_roots
from ..workspace_trust import WorkspaceTrustStore
from ..workspace_ignore import ensure_workspace_ignore
from ..automation import Schedule, ScheduledTask, Scheduler, TaskRun, TaskStore
from ..connectors import (
    Gateway,
    MessageSource,
    connect_connector,
    connector_list,
    disconnect_connector,
    experimental_enabled,
    load_settings,
    make_adapter,
    set_experimental_enabled,
    slack_split,
    update_connector_tools,
)
from ..connectors.browser_automation import (
    browser_close_session,
    browser_state,
    browser_take_screenshot,
)
from ..connectors.parked import ParkedStore
from ..mcp import (
    MCPConfigError,
    MCPManager,
    build_callables,
    delete_global_server,
    load_mcp_servers,
    patch_global_server,
    put_global_server,
    read_global,
)
from ..memory import MemorySettingsStore, MemoryStore, Scope, SQLiteMemoryStore
from ..permissions import Mode
from ..agents import list_agents as _list_agents
from ..providers import (
    ProviderClient,
    ProviderRouter,
    descriptor_configured,
    get_descriptor,
    list_provider_models,
    provider_descriptors,
    verify_provider_key,
)
from ..providers.catalog import (
    CATALOG_PROVIDERS,
    clean_price,
    clean_tier,
    supports_catalog,
)
from ..providers.registry import DEFAULT_OLLAMA_URL, RETIRED_PROVIDERS
from ..secrets import SecretStore, state_dir
from ..sessions import SessionRecord
from ..teams import Actor as TeamActor
from ..teams import BoardError as TeamsBoardError
from ..teams import JournalStore, Role as TeamRole, TeamStore, board_tools, journal_tools
from ..projects import (
    ProjectRecord,
    project_key,
    project_label,
    project_presence,
    resolve_board_space,
    resolve_memory_key,
    sanitize_project_dirname,
)
from ..teams.chat import ChatStore
from ..teams.registry import TeamRegistry, TeamWorker
from ..teams.attachments import AttachmentStore
from ..teams.tokens import BoardTokens
from ..skills import (
    SessionSkillStore,
    SkillLoader,
    SkillStore,
    effective_skills,
    shared_loader,
)
from ..skills.external import AUTO as SKILL_AUTO
from ..skills.external import MANUAL as SKILL_MANUAL
from ..skills.external import ExternalSkill, SourceRegistry
from ..skills import backups as skill_backups
from ..skills import skilllock
from ..skills.library_updates import LibraryUpdater
from ..skills.updates import UPGRADABLE as SKILL_UPGRADABLE
from ..skills.updates import ExternalUpdater

_SCOPES = {s.value for s in Scope}

# How long a prompt mirrored to WeChat stays answerable from the phone. `InboxStore.wait` has
# no timeout of its own, so an unanswered mirror would park the turn forever; the watchdog
# closes it as a decline instead (the safe default for every gate it can carry).
WX_PROMPT_TTL_MIN = 30
# Prompt kinds whose choices a numbered WeChat card can express. A notification asks nothing,
# so it is not mirrored as a prompt.
WX_PROMPT_KINDS = ("approval", "question", "directory", "plan", "tool")

logger = logging.getLogger("coworker.manager")


def _grants_of(engine) -> dict[str, Any]:
    """The engine's session-scoped "Always allow" approvals, in persistable shape."""
    tools = sorted(getattr(engine.permissions, "session_allow_tools", None) or ())
    commands = sorted(getattr(engine.permissions, "session_allow_commands", None) or ())
    readonly = bool(getattr(engine.permissions, "session_readonly", False))
    out: dict[str, Any] = {}
    if tools or commands or readonly:
        out = {"tools": tools, "commands": commands}
        if readonly:
            out["readonly"] = True
    return out


def _grant_offered(outcome, request) -> bool:
    """Whether a persistent grant is legitimately offered for this tool — the server-side
    mirror of what the approval card actually renders (`ApprovalCard.tsx`).

    - ALWAYS_TOOL is tool-wide and argument-unbounded, so it is withheld from run_shell (the
      command-scoped grant is the narrower option), from save_skill (every skill proposal
      gets its own review), from anything that reaches off the machine — connectors and
      MCP tools alike, where "always allow send_message" would cover every future recipient —
      and from URL-carrying egress (§1.9): "always allow web_fetch" would cover every future
      destination, and the domain-scoped grant is the one the card offers. Fixed-destination
      egress (web_search: no url argument) keeps it — tool-wide IS provider-wide there.
    - ALWAYS_COMMAND only means anything for the shell tool.
    - ALWAYS_DOMAIN only means anything for a tool carrying a url.
    """
    from ..engine import ApprovalOutcome
    from ..risk import RiskClass, classify

    name = getattr(request, "tool_name", "")
    metadata = getattr(request, "metadata", None)
    args = getattr(request, "arguments", None) or {}
    risk = classify(name, metadata)

    if outcome is ApprovalOutcome.ALWAYS_COMMAND:
        return risk is RiskClass.EXEC
    if outcome is ApprovalOutcome.ALWAYS_DOMAIN:
        return risk is RiskClass.EGRESS and bool(args.get("url"))
    if outcome is ApprovalOutcome.ALWAYS_TOOL:
        if risk in (RiskClass.EXEC, RiskClass.EXTERNAL):
            return False
        if risk is RiskClass.EGRESS and args.get("url"):
            return False
        if getattr(metadata, "category", "") == "connector":
            return False
        return name != "save_skill"
    return True


def _approval_body(request) -> str:
    """Approval card body: the tool's reason (if any) plus a compact preview of its args, so a
    mirrored 'Run `write_file`?' shows the path/content rather than just the tool name.
    """
    reason = (getattr(request, "reason", "") or "").strip()
    preview = args_preview(getattr(request, "arguments", None))
    return "\n".join(p for p in (reason, preview) if p)


def _stable_error(error: str) -> str:
    """An error string with per-process noise removed, for change detection only:
    hex object addresses and long digit runs (pids, ports, timestamps) vary between
    identical failures across relaunches."""
    stable = re.sub(r"0x[0-9a-fA-F]+", "0xADDR", error or "")
    return re.sub(r"\d{4,}", "N", stable)


# -- one-shot helper completions (Enhance prompt, auto-title) --------------------------
# These two ride provider.complete directly: no agent loop, no streaming, so nothing ever
# reports progress and — until now — nothing ever gave up. Left unbounded, the OpenAI SDK
# waits its own default (600s, plus two automatic retries on top), which is how "Enhance
# prompt" could spin for minutes with no error ever reaching the composer: observed
# 2026-09-16 on a NIM-hosted model behind the relay, ~127s to the relay's own gateway
# timeout and the button still spinning, the only way out being a manual cancel that shows
# nothing. 60s is far past every healthy sample we have (a cheap model rewrites a prompt in
# 2-3s) and short enough that a stuck call reads as a failure rather than as a hang.
# Raise it for a slow self-hosted endpoint; it is deliberately NOT a general model timeout
# — the agent loop keeps the SDK's own generous defaults.
_ONESHOT_TIMEOUT_ENV = "OPENWORKER_ONESHOT_TIMEOUT"
_ONESHOT_TIMEOUT_DEFAULT = 60.0


def _oneshot_timeout() -> float:
    """Seconds one helper completion may take. Garbage or a non-positive override falls
    back to the default rather than disabling the bound — "0" must not mean "wait forever",
    which is the very failure this exists to prevent."""
    raw = (os.environ.get(_ONESHOT_TIMEOUT_ENV) or "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return _ONESHOT_TIMEOUT_DEFAULT
        if value > 0:
            return value
    return _ONESHOT_TIMEOUT_DEFAULT


# Cloudflare's 524 and a plain 504: a proxy in front of the model gave up before we did.
# Same user-visible fact as our own deadline firing, so it earns the same message.
_GATEWAY_TIMEOUT_CODES = ("504", "524")


def _is_timeout_error(exc: BaseException) -> bool:
    """Whether a provider exception means "the model never answered in time".

    Matched by shape rather than isinstance: the vendor SDKs each define their own
    `APITimeoutError`, and importing all of them here to name the types would defeat the
    point of the provider layer. Three shapes count — the SDK's timeout class (name ends up
    containing "timeout"), a builtin/httpx timeout somewhere in the cause chain, and a
    gateway timeout status in the message.
    """
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, TimeoutError):
            return True
        if "timeout" in type(current).__name__.lower():
            return True
        current = current.__cause__ or current.__context__
    text = str(exc).lower()
    return any(f"code: {code}" in text for code in _GATEWAY_TIMEOUT_CODES)


# macOS asks the user before an app touches Desktop, Documents or Downloads, and even a
# stat() of a path inside them counts. The recent-folders list is read when the app starts,
# so one past session in ~/Downloads put up the permission prompt on every launch (owner
# hit 2026-09-29) although our own prompt text says we never scan those folders. Folders
# under them are reported as present without looking; opening one checks it for real.
_MAC_ASKED_FOLDERS = ("Desktop", "Documents", "Downloads")


def folder_present(path: str) -> bool:
    """Whether a remembered folder still exists, without triggering a macOS permission
    prompt for the folders macOS guards."""
    p = Path(path).expanduser()
    if sys.platform == "darwin":
        home = Path.home()
        for name in _MAC_ASKED_FOLDERS:
            guarded = home / name
            if p == guarded or guarded in p.parents:
                return True
    return p.is_dir()


# Where the keyless Ollama probes look when no profile is saved (see `_ollama_alive`).
_OLLAMA_PROBE_DEFAULT = DEFAULT_OLLAMA_URL


class SessionManager:
    # Live model-catalog cache (`_model_catalog`, prefs key "model_catalog"): how long a
    # successful fetch stands before it's considered stale enough to re-pull (models
    # rotate slowly), and how long a FAILED fetch stands before retrying (an outage or a
    # bad key shouldn't be hammered every settings load, but should recover reasonably
    # fast once fixed).
    MODEL_CATALOG_TTL = 6 * 3600.0
    MODEL_CATALOG_RETRY = 600.0
    # The company gateway is the exception to "models rotate slowly": its catalog is this
    # person's allowlist (`_aigw_allowed`), edited by an administrator at any time. A model
    # they untick has to leave the picker within minutes, not at the next six-hour roll —
    # and unlike the other catalogs it is re-checked from `get_settings`, so a GUI that
    # never opens Settings ▸ Models still follows the list.
    AIGW_CATALOG_TTL = 600.0
    MODEL_CATALOG_TIMEOUT = 10.0
    # Shared across every SessionManager instance (there's normally exactly one process):
    # prefs.json is a single file, so concurrent writers (the note-provider-use throttle,
    # a catalog background thread, a foreground settings save) need one lock, not one per
    # instance.
    _prefs_lock = threading.Lock()

    def __init__(
        self,
        *,
        workspace: Optional[str | Path] = None,  # default/seed workspace (e.g. --cwd)
        data_dir: Optional[str | Path] = None,
        model: str = "gpt-5.6-sol",
        mode: Mode = Mode.INTERACTIVE,
        provider: Optional[ProviderClient] = None,
    ) -> None:
        self.default_workspace = (
            str(Path(workspace).expanduser().resolve()) if workspace else None
        )
        self.model = model
        self.mode = mode
        self.provider = provider

        if data_dir is not None:
            base = Path(data_dir).expanduser()
        elif self.default_workspace is not None:
            base = Path(self.default_workspace) / ".coworker"
        else:
            base = state_dir()
        base.mkdir(parents=True, exist_ok=True)

        self.memory_store: MemoryStore = SQLiteMemoryStore(base / "coworker.db")
        # MEMORY-SPEC §4.3/§6: the on/off switch + the user's standing rules. Settings-
        # level, outside the memory table; read at engine build time.
        self.memory_settings = MemorySettingsStore(base / "memory-settings.json")
        self.audit_store = AuditStore(base / "coworker.db")
        self.session_store = ConversationStore(base)
        self.session_store.canonicalize_workspaces()  # collapse /tmp vs /private/tmp etc.
        if self.default_workspace:
            self.session_store.touch_workspace(self.default_workspace)
        self._engines: dict[str, TurnEngine] = {}
        # One lock per session id, guarding the whole build sequence (retarget_draft →
        # prepare_mcp_tools → get_engine). See `engine_lock` (audit 2026-09-13).
        self._engine_locks: dict[str, tuple[asyncio.Lock, list[int]]] = {}
        # Drafts re-targeted by a reconnect (retarget_draft): the picks the dropped engine
        # carried, handed to the next get_engine so the rebuild keeps them.
        self._draft_carry: dict[str, dict[str, Any]] = {}
        # Sessions whose workspace was promoted mid-turn (workspace-scratch-design.md §5):
        # evicted from the engine cache at the next mark_idle so the following turn
        # rebuilds fully anchored on the new workspace.
        self._promotion_rebuild: set[str] = set()
        self._running_sessions: set[str] = (
            set()
        )  # sessions with an in-flight turn (busy)
        # Durable resumes that found their session busy with another turn: session id →
        # {Inbox item id → item}. `mark_idle` starts them once that turn ends — see
        # `_durable_resume` and `_kick_deferred_resumes`.
        self._deferred_resumes: dict[str, dict[str, Any]] = {}
        # Set first thing in `aclose`: from then on parked resumes stay parked (see
        # `_parked_resume_blocker`).
        self._closing = False
        # Sessions with an auto-title LLM call in flight (FB-010) — one call at a time.
        self._autotitle_inflight: set[str] = set()
        self._autotitle_tasks: set[asyncio.Task] = set()
        # Turn tasks spawned from the WS `claim_turn` handler (app.py), via
        # `spawn_turn_task` below — same reasoning as `_autotitle_tasks` above: the loop
        # only holds a weak ref, so an unreferenced Task can be GC'd before it finishes.
        self._turn_tasks: set[asyncio.Task] = set()
        # Background flows kicked off from a REST route or a team tick, where the
        # caller does not await the result: MCP connect, connector MCP connect, cloud
        # connection restore, Codex sign-in, team message delivery. Same weak-ref
        # hazard as `_turn_tasks` above — see `spawn_background` below.
        self._bg_tasks: set[asyncio.Task] = set()
        self._autotitle_attempts: dict[str, int] = {}
        # Opener-count signature of the last attempt: titling fires at TURN START (owner
        # catch 2026-08-24 — waiting for an agentic turn to COMPLETE left sessions
        # untitled for however long the scan ran), and the completion hook still covers
        # background turns; this guard keeps the two trigger points from burning
        # duplicate attempts on the same openers.
        self._autotitle_sig: dict[str, int] = {}
        self.workspace_trust = WorkspaceTrustStore()
        self.secrets = SecretStore()
        self._migrate_legacy_ollama_default()
        # The one HTTP client the model-server and model-list probes share
        # (providers/probe_http.py) is built now, off this thread: building a client loads
        # the system certificate store, about 2 s on Windows, and `httpx.get()` paid that on
        # every call (upstream OPE-250).
        from ..providers import probe_http

        probe_http.warm()
        from ..aigw_auth import migrate_company_gateway

        gateway_changed = migrate_company_gateway(self.secrets)
        # No explicit provider injected → route by the model's `provider:` prefix (OpenAI default,
        # Ollama, …). Tests inject a provider directly and bypass the router. The same router is
        # shared by every engine and the `/v1/chat/completions` proxy.
        if self.provider is None:
            self.provider = ProviderRouter(
                self.secrets,
                default_provider="openai",
                on_use=self._note_provider_use,
                on_build=self._bind_provider_client,
            )
        # Observability (Phase 1, E7): recorded turns and steps, in their own file next to
        # coworker.db so they can be pruned and reset on their own (delete it to clear every
        # recording; sessions are not touched).
        self.recordings_store = RecordingStore.beside(base)
        self.recorder = Recorder(store=self.recordings_store)
        # Phase 3: the usage ledger's stand-in coworker id for turns recorded before 1.3.
        self.recordings_store.persona_of = lambda sid: self.session_store.agent_of(sid)
        # Phase 3: the series and task checks, off the turn's own thread, one at a time.
        import concurrent.futures

        self._scope_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="obs-scopes")
        # T3-3: set when the app stops, so the start-up checks stop between sessions
        self._obs_closing = threading.Event()
        self.recorder.add_listener(self._scopes_on_turn_end)
        # Live: the same recording events go to the session's sockets, batched (§12).
        self._live_steps: dict[str, list[dict[str, Any]]] = {}
        self._live_steps_lock = threading.Lock()
        self._live_loop: Optional[asyncio.AbstractEventLoop] = None
        self.recorder.add_listener(self._forward_recording_event)
        # OB-6: record on or off, keep for, and sending recordings to Langfuse or an OTLP
        # endpoint. Settings live in observability.json in the state folder (beside the secrets
        # file), never in a project or config.toml; keys only in the SecretStore. Off by
        # default: then no exporter exists at all (no thread, no DNS lookup, no socket).
        self.observability = ObservabilityExport(
            self.secrets.path.parent, self.secrets, self.recordings_store,
            session_title=self.session_store.display_title,
        )
        self.apply_org_policy(self.load_org_policy())
        self.recorder.add_listener(self._export_on_turn_end)
        # Observability (E2): every model call goes through one recording wrapper; each
        # caller tags its own view (engine, summary, reviewer, title, proxy).
        if not isinstance(self.provider, RecordingProvider):
            self.provider = RecordingProvider(self.provider, recorder=self.recorder)
        self.mcp = MCPManager(secrets=self.secrets)
        # OAuth MCP servers with a sign-in in flight / their last connect error —
        # feeds list_mcp's status so the GUI can show "authorizing…" and failures.
        self._mcp_authorizing: set[str] = set()
        self._mcp_errors: dict[str, str] = {}
        # ChatGPT-subscription provider sign-in in flight / its last error — feeds
        # the providers list + status route so the GUI can show "authorizing…".
        self._codex_authorizing = False
        self._codex_error: Optional[str] = None
        # http servers whose anonymous connect came back 401/403 — the failure is
        # "needs sign-in", so the GUI offers the OAuth switch instead of a raw error.
        self._mcp_auth_hints: set[str] = set()
        # Servers that failed to connect while preparing a session's tools —
        # drained once by the WS handler to append a transcript notice.
        self._mcp_session_failures: dict[str, list[str]] = {}
        self.gateway: Optional[Gateway] = None
        # Weixin QR login session (one at a time): the background flow task mutates
        # a QrLoginState; /v1/connectors/weixin/qr-status serves snapshots of it.
        self._weixin_qr: Optional[Any] = None  # connectors.weixin_login.QrLoginState
        self._weixin_qr_task: Optional[asyncio.Task] = None
        # True while a confirmed QR login is committing (profile write + gateway
        # reload) — weixin_qr_start must not cancel the task in that window.
        self._weixin_qr_committing = False
        # Live tasks spawned from the SYNCHRONOUS WeChat reply path (outbound receipts) and
        # the per-prompt expiry watchdogs, keyed by item id. Held so the loop keeps a strong
        # reference — a bare create_task() can be garbage-collected mid-flight.
        self._wx_tasks: set[asyncio.Task] = set()
        self._wx_watchdogs: dict[str, asyncio.Task] = {}
        self._data_base = base
        # Desktop/UI prefs (default model, onboarding state) — not secrets; a plain JSON file.
        self._prefs = self._load_prefs()
        if gateway_changed:
            catalog = self._prefs.get("model_catalog")
            if isinstance(catalog, dict):
                catalog.pop("aigw", None)
                self._save_prefs()
        if self._prefs.get("default_model"):
            self.model = self._prefs["default_model"]
        # Item 6: the scratch base used to be lazily created on the first session — Settings
        # showed only a placeholder until then. Ensure it (and its writability) right at
        # startup instead; never blocks construction (see `ensure_scratch_base` docstring).
        self._scratch_base_error: Optional[str] = None
        # Short-TTL cache for `_probe_writable_dir` results, keyed by resolved base path —
        # `ensure_scratch_base()` is called on every `get_settings()` poll and every session
        # provision, so without this a busy instance re-does a real mkdir+write+unlink on
        # every call (review finding: also widens the window for concurrent probes to collide
        # on the same base directory). See `_probe_writable_dir_cached`.
        self._scratch_probe_cache: dict[str, tuple[float, Optional[str]]] = {}
        self._scratch_probe_lock = threading.Lock()
        self.ensure_scratch_base()
        # One-time idempotent backfill of legacy non-scratch workspaces into `projects`.
        try:
            self.session_store.migrate_legacy_projects(self.is_scratch_workspace)
        except Exception:  # noqa: BLE001 - migration never blocks server boot
            logger.exception("legacy project backfill failed")
        # Live model-catalog cache (per provider: fetched_at / models / error / failed_at),
        # persisted under prefs["model_catalog"] so a restart doesn't lose an already-pulled
        # list. Malformed entries (wrong type, or a provider that no longer supports a
        # catalog) are dropped rather than carried forward; older shapes are upgraded.
        self._catalog_lock = threading.Lock()
        self._catalog_inflight: set[str] = set()
        raw_catalog = self._prefs.get("model_catalog")
        self._model_catalog: dict[str, dict[str, Any]] = (
            {
                name: self._normalize_catalog_entry(entry)
                for name, entry in raw_catalog.items()
                if name in CATALOG_PROVIDERS and isinstance(entry, dict)
            }
            if isinstance(raw_catalog, dict)
            else {}
        )
        # Seed the PDF-fallback module global from prefs so engines see the user's
        # choice from the first turn (set_pdf_settings keeps it in sync after).
        from ..pdf_support import set_fallback_mode

        set_fallback_mode(self.pdf_settings()["pdf_fallback"])
        # Per-session live-view registry: every socket open on a session id gets the turn's events,
        # whoever drives the turn (foreground user_message, channel delivery, self-wake, resume).
        # Delivery itself is socket-independent — this only governs *live visibility*.
        self._session_clients: dict[str, set[Any]] = {}
        # App-wide event sockets (/ws/events): session-independent pushes — today the
        # automation-run-started toast (UX-026); badges could ride it later.
        self._event_clients: set[Any] = set()
        # Automation: scheduled tasks store + the tick scheduler (started in the lifespan).
        # The scheduler also resumes self-wake'd sessions each tick (extra_tick).
        self.task_store = TaskStore(base / "automation.db")
        self.scheduler = Scheduler(
            self.task_store, self._run_scheduled_task, extra_tick=self._scheduler_tick
        )
        # Agent teams: two append-only stores, one record discipline. The journal is
        # case-keyed (knowledge outlives boards/teams); the board log is space-scoped,
        # and assignment feeds journal-case grants. Verbs register per-session behind
        # the persona's `team:` trait; the registry holds rosters (lead/worker
        # sessions per board) that the wake plumbing walks.
        self.journal_store = JournalStore(base / "journal.db")
        self.team_store = TeamStore(base / "teams.db", journal=self.journal_store)
        self.chat_store = ChatStore(base / "chat.db")
        self.teams = TeamRegistry(base / "teams.json")
        # External board clients (OPE-100): join tokens bind actor+role; the
        # `/v1/board` API resolves them and the store enforces authority.
        self.board_tokens = BoardTokens(base / "board-tokens.json")
        # Work-item attachments (OPE-105): content-addressed blobs next to the
        # board; the log carries only `attachment://` refs.
        self.attachment_store = AttachmentStore(base / "attachments")
        self._team_inflight: set[str] = set()
        # Post-delivery bookkeeping a team member still owes: the `consume_*` calls
        # that did not land although its wake WAS delivered (see
        # `_advance_team_cursors`). Keyed by session id — the same identity
        # `_team_inflight` uses. The next drain of that member replays these before it
        # looks at its queues at all, and delivers nothing until they land, so a
        # failing cursor write can no longer make one digest be answered — and paid
        # for — on every tick. In memory only: a restart forgets it and at most one
        # replay follows, which is the at-least-once contract this queue already has.
        self._team_pending_cursors: dict[str, list[tuple[str, str, str, int]]] = {}
        # Lead-session last-turn timestamps for the check-in backstop (monotonic-ish
        # wall clock; restart resets the clock rather than firing a wake storm).
        self._team_last_alive: dict[str, float] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # Personas: registry + lifecycle state under this manager's data dir. Installed as the
        # process singleton so agents.get_agent resolves persona ids (incl. third-party) here.
        self.personas = PersonaRegistry(state_path=base / "personas.json")
        set_persona_registry(self.personas)
        # Inbox (cross-session human-attention queue), routing (named inboxes + Slack/Telegram
        # bindings), the Unattended toggle, and self-wake records.
        self.inbox = InboxStore(base / "inbox.json")
        # Observability: where a waiting call's card is shown (a wait step's `where`).
        self.inbox.on_change = self._inbox_item_changed
        self.inbox_routing = InboxRouting(base / "inbox_routing.json")
        self.unattended = UnattendedRegistry(base / "unattended.json")
        self.wakes = WakeStore(base / "wakes.json")
        # Background subagents: the supplemental session record for subagent runs —
        # written on task transitions, so a run that ends between turn checkpoints survives.
        from ..tools.agent_tasks import AgentTaskStore

        self.agent_task_store = AgentTaskStore(base / "agent_tasks.json")
        # Channel subscriptions (inbound): persisted (session_id, channel) records + a ring buffer
        # of recently-seen channel messages for get_channel_messages.
        self.subscriptions = SubscriptionStore(base / "subscriptions.json")
        self.channel_buffer = ChannelBuffer(state_path=base / "channels.json")
        # Mention router (§31): thread target → the session that owns that Slack thread.
        # Also the durable source of the thread's standing send_message grant (re-seeded
        # onto the engine in get_engine).
        self.mention_sessions = MentionSessionStore(base / "mention_threads.json")
        # Unauthorized inbound messages, parked instead of dropped (one-step allow-and-deliver).
        self.parked = ParkedStore(base / "parked.json")
        # People directory: "platform:user_id" → display name, noted from every inbound
        # (authorized or parked) so allow-list chips read "Rohit Prsad", not "U07JK…".
        self._people_path = base / "people.json"
        try:
            self._people: dict[str, str] = json.loads(self._people_path.read_text())
        except (OSError, ValueError):
            self._people = {}
        # Seed from already-parked messages (they carry resolved names) so an allow made from
        # an old parked item still gets a named chip.
        for it in self.parked.list():
            if it.get("user_name"):
                self._people.setdefault(
                    f"{it['platform']}:{it['user_id']}", it["user_name"]
                )
        # Connection hierarchy (UI-REFRESH §4): per-persona default connector on/off (seeded from the
        # manifest, then user-editable) + per-session overrides. Resolved into the session's effective
        # connector set, which gates inbound delivery and the engine's connector tools.
        self.persona_connections = PersonaConnectionStore(
            base / "persona_connections.json"
        )
        self.session_connections = SessionConnectionStore(
            base / "session_connections.json"
        )
        # Skills (SKILLS-SPEC §4): folder-backed CRUD + per-session mutes. The effective menu
        # gates the engine's skill catalog the same way effective_connectors gates connector
        # tools — one resolver feeds the catalog injection, the rail, and the composer popup.
        self.skill_store = SkillStore()
        self.session_skills = SessionSkillStore(base / "session_skills.json")
        # External skill sources (来源与升级 §1–§3): other agent tools' user-level skill
        # folders, read in place, all off until the user opts in.
        self.skill_sources = SourceRegistry()
        # Manual skills the user force-ran, per session (来源与升级 §3). In memory on
        # purpose: the engine also treats a skill already loaded in the history as asked
        # for, so a restart loses nothing a conversation depends on.
        self._invoked_skills: dict[str, set[str]] = {}
        # Update checks / upgrades / rollbacks (来源与升级 §5–§7): external skills against
        # the npx-skills lock + GitHub, library skills against the shipped pack.
        self.external_updater = ExternalUpdater(
            self.skill_sources,
            client_factory=lambda: __import__(
                "coworker.skills.github", fromlist=["GitHubClient"]
            ).GitHubClient(secrets=self.secrets),
        )
        self.library_updater = LibraryUpdater(self.skill_store.global_dir)
        # Dead-letter: inbound messages with no destination + background-turn failures, so neither
        # vanishes silently (a debugging/visibility surface, not a redelivery queue).
        self.unrouted = UnroutedStore(base / "unrouted.json")

    # -- workspaces -------------------------------------------------------------
    def open_workspace(self, path: str, *, create: bool = False) -> dict[str, Any]:
        resolved = Path(path).expanduser()
        if resolved.exists() and not resolved.is_dir():
            return {"path": str(resolved), "ok": False, "error": "not a directory"}
        if not resolved.exists():
            if not create:
                return {
                    "path": str(resolved),
                    "ok": False,
                    "error": "folder does not exist",
                }
            try:
                resolved.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return {"path": str(resolved), "ok": False, "error": str(exc)}
        resolved = resolved.resolve()
        self.session_store.touch_workspace(str(resolved))
        ignore_file = ensure_workspace_ignore(
            resolved, enabled=bool(self._prefs.get("auto_workspace_ignore", True))
        )
        if ignore_file["status"] == "unavailable":
            logger.warning(
                "could not create workspace search ignore file for %s: %s",
                resolved,
                ignore_file.get("error", "unknown error"),
            )
        return {
            "path": str(resolved),
            "ok": True,
            "git_branch": _git_branch(resolved),
            "command_trust": self.workspace_command_trust(resolved),
            "ignore_file": ignore_file,
        }

    def set_auto_workspace_ignore(self, enabled: Any) -> dict[str, Any]:
        """Enable one-time .ignore creation when a real project folder is opened."""
        self._prefs["auto_workspace_ignore"] = bool(enabled)
        self._save_prefs()
        return {"ok": True, "auto_workspace_ignore": bool(enabled)}

    def workspace_command_trust(self, path: str | Path) -> dict[str, Any]:
        if not str(path).strip():
            return {
                "workspace": "",
                "requested_commands": [],
                "trusted": False,
                "required": False,
            }
        canonical = WorkspaceTrustStore.canonical(path)
        commands = (
            workspace_allowed_commands(canonical)
            if Path(canonical).is_dir()
            else []
        )
        trusted = self.workspace_trust.is_trusted(canonical)
        return {
            "workspace": canonical,
            "requested_commands": commands,
            "trusted": trusted,
            "required": bool(commands and not trusted),
        }

    def _mcp_workspace_trusted(self, workspace: Optional[str | Path]) -> bool:
        """Whether workspace `.coworker/mcp.json` may be loaded (#213).

        Same consent boundary as repository ``allowed_commands``: an untrusted
        clone must not define stdio processes that spawn at session open.
        """
        return bool(workspace and self.workspace_trust.is_trusted(workspace))

    def set_workspace_trust(
        self, path: str | Path, *, trusted: bool
    ) -> dict[str, Any]:
        if not str(path).strip():
            return {"ok": False, "error": "workspace path is required"}
        candidate = Path(path).expanduser()
        if trusted and not candidate.is_dir():
            return {"ok": False, "error": "workspace is not a directory"}
        canonical = self.workspace_trust.set_trusted(candidate, trusted)
        effective = load_config(
            canonical, workspace_trusted=trusted
        ).allowed_commands
        # Apply trust/revocation immediately to live sessions rooted at this exact path.
        for engine in self._engines.values():
            engine_workspace = str(
                (getattr(engine, "audit_context", {}) or {}).get("workspace", "")
            )
            if engine_workspace and WorkspaceTrustStore.canonical(
                engine_workspace
            ) == canonical:
                engine.permissions.allowed_commands = list(effective)
        return {
            "ok": True,
            **self.workspace_command_trust(canonical),
        }

    def trusted_workspaces(self) -> list[dict[str, Any]]:
        return [
            {
                **self.workspace_command_trust(path),
                "exists": folder_present(path),
            }
            for path in self.workspace_trust.list()
        ]

    def recent_workspaces(self) -> list[dict[str, Any]]:
        """Recent real projects for the folder gate. Per-conversation scratch dirs are
        excluded — they're workspaces to the session store, but never something a user
        should re-open as a 'project'."""
        out = []
        for path in self.session_store.recent_workspaces():
            if self.is_scratch_workspace(path):
                continue
            p = Path(path)
            out.append({"path": path, "name": p.name, "exists": folder_present(path)})
        return out

    def projects_base(self) -> Path:
        """Default parent folder for auto-created project directories (~/OpenWorker/Projects).
        Kept strictly distinct from per-conversation scratch dirs so session cleanup never
        touches a project folder."""
        raw = self._prefs.get("projects_base")
        if raw:
            return Path(str(raw)).expanduser()
        return self.scratch_base() / "Projects"

    def is_scratch_workspace(self, path: Optional[str | Path]) -> bool:
        """True ONLY for per-conversation throwaway scratch dirs — NEVER for auto-created
        project folders under projects_base() or any registered ProjectRecord path."""
        if not path:
            return False
        try:
            resolved = Path(path).expanduser().resolve()
            scratch = self.scratch_base().resolve()
            proj_base = self.projects_base().resolve()
        except OSError:
            return False
        if resolved == scratch or not resolved.is_relative_to(scratch):
            return False
        if resolved == proj_base or resolved.is_relative_to(proj_base):
            return False
        try:
            if self.session_store.projects().find_by_path(str(resolved)) is not None:
                return False
        except Exception:  # noqa: BLE001 - fail safe: never classify a project as scratch
            return False
        return True

    def _unique_auto_project_dir(self, name: str, parent_dir: Optional[str] = None) -> Path:
        base = Path(parent_dir).expanduser() if parent_dir else self.projects_base()
        dirname = sanitize_project_dirname(name)
        candidate = base / dirname
        idx = 2
        while candidate.exists():
            candidate = base / f"{dirname}-{idx}"
            idx += 1
        return candidate

    def _project_payload(
        self, proj: ProjectRecord, session_stats: Optional[dict[str, dict[str, Any]]] = None
    ) -> dict[str, Any]:
        p = Path(proj.path)
        stats = (session_stats or {}).get(proj.project_id, {})
        count = int(stats.get("count", 0))
        latest_sess = stats.get("latest") or ""
        last_activity = max(proj.updated_at or "", latest_sess) or proj.updated_at or proj.created_at
        return {
            **proj.to_dict(),
            "exists": folder_present(proj.path),
            "is_git": (p / ".git").exists(),
            "session_count": count,
            "last_activity": last_activity,
        }

    def _project_session_stats(self) -> dict[str, dict[str, Any]]:
        stats: dict[str, dict[str, Any]] = {}
        for r in self.session_store.list():
            if r.session_id.startswith("__") or not r.project_id:
                continue
            if (r.team or {}).get("role") == "worker":
                continue
            entry = stats.setdefault(r.project_id, {"count": 0, "latest": ""})
            if not r.archived:
                entry["count"] += 1
                ts = r.updated_at or ""
                if ts > entry["latest"]:
                    entry["latest"] = ts
        return stats

    def list_projects(self, *, include_archived: bool = True) -> list[dict[str, Any]]:
        stats = self._project_session_stats()
        rows = [
            self._project_payload(p, stats)
            for p in self.session_store.projects().list(include_archived=include_archived)
        ]
        rows.sort(
            key=lambda x: (
                1 if x["pinned"] else 0,
                x.get("last_activity") or "",
                x.get("created_at") or "",
            ),
            reverse=True,
        )
        return rows

    def create_project(self, body: dict[str, Any]) -> dict[str, Any]:
        body = body or {}
        name = " ".join(str(body.get("name") or "").split())[:60]
        if not name:
            return {"ok": False, "error": "请填写项目名称"}
        mode = str(body.get("mode") or ("existing" if body.get("path") else "auto")).strip()
        default_agent = str(body.get("default_agent") or "").strip() or None
        instructions = str(body.get("instructions") or "").strip() or None
        store = self.session_store.projects()
        if mode == "existing":
            raw_path = str(body.get("path") or "").strip()
            if not raw_path:
                return {"ok": False, "error": "请选择项目文件夹"}
            target = Path(raw_path).expanduser()
            if target.exists() and not target.is_dir():
                return {"ok": False, "error": "所选路径不是文件夹"}
            if not target.exists():
                if not body.get("create"):
                    return {"ok": False, "error": "所选文件夹不存在"}
                try:
                    target.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    return {"ok": False, "error": f"无法创建文件夹：{exc}"}
            resolved = str(target.resolve())
            existing = store.find_by_key(project_key(resolved), include_archived=True)
            if existing is not None:
                return {
                    "ok": False,
                    "code": "duplicate_project",
                    "existing": self._project_payload(existing, self._project_session_stats()),
                    "error": f"该文件夹已关联项目「{existing.name}」",
                }
        else:
            parent_dir = str(body.get("parent_dir") or "").strip() or None
            target = self._unique_auto_project_dir(name, parent_dir=parent_dir)
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return {"ok": False, "error": f"无法创建项目文件夹：{exc}"}
            resolved = str(target.resolve())
        try:
            proj = store.create(
                name,
                resolved,
                default_agent=default_agent,
                instructions=instructions,
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        self.session_store.touch_workspace(resolved)
        return {
            "ok": True,
            "project": self._project_payload(proj, self._project_session_stats()),
        }

    def update_project(self, project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        from ..projects import _UNSET

        body = body or {}
        store = self.session_store.projects()
        current = store.get(project_id)
        if current is None:
            return {"ok": False, "error": "项目不存在"}
        kwargs: dict[str, Any] = {}
        drop_engines = False
        touch = False
        if "name" in body:
            kwargs["name"] = body.get("name")
            touch = True
        if "path" in body and body.get("path") is not None:
            raw_path = str(body.get("path") or "").strip()
            if not raw_path:
                return {"ok": False, "error": "项目文件夹路径不能为空"}
            target = Path(raw_path).expanduser()
            if not target.is_dir():
                return {"ok": False, "error": "所选文件夹不存在"}
            resolved = str(target.resolve())
            new_key = project_key(resolved)
            other = store.find_by_key(new_key, include_archived=True)
            if other is not None and other.project_id != project_id:
                return {
                    "ok": False,
                    "code": "duplicate_project",
                    "existing": self._project_payload(other, self._project_session_stats()),
                    "error": f"该文件夹已关联项目「{other.name}」",
                }
            if resolved != current.path:
                kwargs["path"] = resolved
                drop_engines = True
                touch = True
        if "default_agent" in body:
            kwargs["default_agent"] = body.get("default_agent")
        if "instructions" in body:
            next_instr = (str(body.get("instructions") or "").strip() or None)
            if next_instr != current.instructions:
                kwargs["instructions"] = next_instr
                drop_engines = True
        if "pinned" in body:
            kwargs["pinned"] = bool(body.get("pinned"))
        if "archived" in body:
            kwargs["archived"] = bool(body.get("archived"))
        try:
            updated = store.update(project_id, touch=touch, **kwargs)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if updated is None:
            return {"ok": False, "error": "项目不存在"}
        if "path" in kwargs:
            self.session_store.touch_workspace(updated.path)
            for sid in self.session_store.sessions_in_project(project_id):
                if not self.is_running(sid):
                    self.session_store.set_project_id(sid, project_id, workspace=updated.path)
        if drop_engines:
            for sid in self.session_store.sessions_in_project(project_id):
                if not self.is_running(sid):
                    self._engines.pop(sid, None)
        return {
            "ok": True,
            "project": self._project_payload(updated, self._project_session_stats()),
        }

    def delete_project(
        self, project_id: str, *, delete_sessions: bool = False
    ) -> dict[str, Any]:
        """Remove a project from the sidebar WITHOUT ever deleting its disk folder."""
        store = self.session_store.projects()
        proj = store.get(project_id)
        if proj is None:
            return {"ok": False, "error": "项目不存在"}
        sids = self.session_store.sessions_in_project(project_id)
        if delete_sessions:
            for sid in sids:
                self.delete_session(sid)
        else:
            self.session_store.clear_project_sessions(project_id)
            for sid in sids:
                eng = self._engines.get(sid)
                if eng is not None:
                    eng._project_id = None  # type: ignore[attr-defined]
        store.delete(project_id)
        return {"ok": True, "project_id": project_id, "sessions_affected": len(sids)}

    def reveal_project(self, project_id: str) -> dict[str, Any]:
        proj = self.session_store.projects().get(project_id)
        if proj is None:
            return {"ok": False, "error": "项目不存在"}
        folder = Path(proj.path)
        if not folder.is_dir():
            return {"ok": False, "error": "项目文件夹不存在，请先重新指定位置"}
        return self._open_in_file_manager(folder)

    @staticmethod
    def _open_in_file_manager(folder: Path) -> dict[str, Any]:
        import subprocess
        import sys

        try:
            if sys.platform == "darwin":
                # procutil-exempt: opens Finder explicitly at user request.
                subprocess.Popen(
                    ["open", str(folder)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            elif sys.platform == "win32":
                os.startfile(str(folder))  # type: ignore[attr-defined]
            else:
                # procutil-exempt: opens file manager explicitly at user request.
                subprocess.Popen(
                    ["xdg-open", str(folder)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def move_session_to_project(
        self, session_id: str, project_id: Optional[str]
    ) -> dict[str, Any]:
        if session_id.startswith("__"):
            return {"ok": False, "error": "内部会话不能移动"}
        if self.is_running(session_id):
            return {"ok": False, "error": "请等待当前任务完成后再移动会话"}
        record = self.session_store.load(session_id)
        if record is None:
            return {"ok": False, "error": "会话不存在"}
        target_pid = (str(project_id).strip() or None) if project_id else None
        if target_pid is None:
            self.session_store.set_project_id(session_id, None)
            eng = self._engines.get(session_id)
            if eng is not None:
                eng._project_id = None  # type: ignore[attr-defined]
            return {"ok": True, "session_id": session_id, "project_id": None}
        proj = self.session_store.projects().get(target_pid)
        if proj is None:
            return {"ok": False, "error": "目标项目不存在"}
        new_ws: Optional[str] = None
        if record.workspace and self.is_scratch_workspace(record.workspace):
            # Moving a scratch session into a project promotes the project folder as primary
            # while keeping the old scratch dir attached read-only so nothing is lost.
            old_scratch = record.workspace
            new_ws = proj.path
            extras = [
                r for r in (record.extra_roots or [])
                if Path(str(r.get("path", ""))).resolve() != Path(old_scratch).resolve()
            ] if Path(old_scratch).is_dir() else list(record.extra_roots or [])
            if Path(old_scratch).is_dir():
                extras.append(
                    {"path": old_scratch, "writable": False, "label": "原临时目录"}
                )
            self.session_store.set_extra_roots(session_id, extras)
        elif not record.workspace:
            new_ws = proj.path
        self.session_store.set_project_id(session_id, proj.project_id, workspace=new_ws)
        self.session_store.projects().touch(proj.project_id)
        self._engines.pop(session_id, None)
        return {
            "ok": True,
            "session_id": session_id,
            "project_id": proj.project_id,
            "workspace": new_ws or record.workspace,
        }

    DEFAULT_SCRATCH_BASE = "~/OpenWorker"

    def scratch_base(self) -> Path:
        """Common area for per-conversation scratch directories. Configurable via prefs;
        the env override keeps tests (and any sandboxed run) out of the real home dir —
        universal scratch means every session provisions here, not just orphan ones."""
        base = (
            self._prefs.get("scratch_base")
            or os.environ.get("COWORKER_SCRATCH_BASE")
            or self.DEFAULT_SCRATCH_BASE
        )
        return Path(base).expanduser()

    def scratch_base_raw(self) -> str:
        """The scratch-base setting as configured (prefs, else the built-in default) — the
        value `get_settings()` has always shown the user as "scratch_base". Deliberately
        ignores `COWORKER_SCRATCH_BASE`: that env var only redirects tests/sandboxes away
        from the real home dir and must not leak into what the UI displays as configured."""
        return self._prefs.get("scratch_base") or self.DEFAULT_SCRATCH_BASE

    @staticmethod
    def _probe_writable_dir(base: Path) -> Optional[str]:
        """mkdir + a write probe (touch-then-delete a marker file) for `base`. Returns None
        on success, else a human-readable reason. Never raises.

        The marker filename is unique per call (pid + thread id + a random suffix) rather
        than a fixed name: two threads probing the same `base` concurrently (e.g. a
        `get_settings()` poll racing a session's `_provision_scratch()` on another thread —
        both run off the asyncio event loop, one via FastAPI's sync-route threadpool, the
        other via `asyncio.to_thread`) must never touch-then-unlink the *same* file. With a
        shared fixed name that raced under Windows as a spurious "unwritable" failure
        ([WinError 32] the file is in use by another process) on a directory that was in
        fact perfectly writable."""
        try:
            base.mkdir(parents=True, exist_ok=True)
            probe = base / f".ow-write-test.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
            probe.write_text("", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            return str(exc)
        return None

    _SCRATCH_PROBE_TTL_SECONDS = 3.0

    def _probe_writable_dir_cached(self, base: Path, *, force: bool = False) -> Optional[str]:
        """`_probe_writable_dir`, memoized per resolved `base` for `_SCRATCH_PROBE_TTL_SECONDS`.
        `ensure_scratch_base()` is called on every `get_settings()` poll and every session
        provision — without this, a busy instance re-does a real mkdir+write+unlink every
        time, which also widens the window for the concurrent-probe race the unique filename
        above already guards against. `force=True` always re-probes (used by
        `_provision_scratch`'s one retry after an unexpected mkdir failure, so a stale cached
        success — or failure — can't stop the retry from seeing the current, real state)."""
        key = str(base)
        now = time.monotonic()
        if not force:
            with self._scratch_probe_lock:
                cached = self._scratch_probe_cache.get(key)
            if cached is not None and now - cached[0] < self._SCRATCH_PROBE_TTL_SECONDS:
                return cached[1]
        err = self._probe_writable_dir(base)
        with self._scratch_probe_lock:
            self._scratch_probe_cache[key] = (now, err)
        return err

    def ensure_scratch_base(self, *, force: bool = False) -> tuple[Path, Optional[str]]:
        """Make sure the configured scratch base exists and is writable, falling back to the
        built-in default (~/OpenWorker) when it isn't. Idempotent and safe to call any
        number of times (called once at startup so Settings shows a real path immediately,
        and again from `_provision_scratch`/`get_settings` so a later fix — or breakage —
        is picked up live, modulo the short cache in `_probe_writable_dir_cached`). Never
        raises: failures are recorded on `self._scratch_base_error` (also returned) and
        logged, per the "unset → auto-create; unwritable → degrade to the default and warn"
        decision — this deliberately does NOT write anything to prefs. `force=True` bypasses
        the probe cache (see `_probe_writable_dir_cached`)."""
        base = self.scratch_base()
        err = self._probe_writable_dir_cached(base, force=force)
        if err is None:
            self._scratch_base_error = None
            return base.resolve(), None
        default_base = Path(self.DEFAULT_SCRATCH_BASE).expanduser()
        if base.expanduser() == default_base:
            reason = f"默认目录 {default_base} 不可写：{err}"
            self._scratch_base_error = reason
            logger.warning("default scratch base %s unwritable: %s", default_base, err)
            return default_base.resolve() if default_base.is_dir() else default_base, reason
        err2 = self._probe_writable_dir_cached(default_base, force=force)
        if err2 is None:
            reason = f"「{base}」不可写（{err}），已改用默认目录 {default_base}"
            self._scratch_base_error = reason
            logger.warning(
                "scratch base %s unwritable (%s); falling back to %s", base, err, default_base
            )
            return default_base.resolve(), reason
        reason = f"「{base}」与默认目录 {default_base} 均不可写（{err} / {err2}）"
        self._scratch_base_error = reason
        logger.warning(
            "scratch base %s AND default %s both unwritable: %s / %s",
            base,
            default_base,
            err,
            err2,
        )
        return default_base.resolve() if default_base.is_dir() else default_base, reason

    def _provision_scratch(self, session_id: str) -> str:
        """Create (idempotently) and return this conversation's scratch directory, under
        whichever base `ensure_scratch_base()` resolves to (falling back to the default when
        the configured one is unwritable). Raises RuntimeError (Chinese message) only if
        even a fresh re-resolution still fails — callers on non-fatal paths should use
        `_provision_scratch_safe()` instead."""
        base, _ = self.ensure_scratch_base()
        d = base / session_id
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # The base looked writable a moment ago (probe) but this particular mkdir still
            # failed (race, permissions on this subpath, or the base vanished) — re-resolve
            # (may now pick a working fallback) and retry once before giving up. force=True:
            # a cached probe result (up to _SCRATCH_PROBE_TTL_SECONDS old) must not make this
            # retry repeat the same stale verdict — it needs the real, current state.
            base, _ = self.ensure_scratch_base(force=True)
            d = base / session_id
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError as exc2:
                raise RuntimeError(f"无法创建会话临时目录 {d}：{exc2}") from exc2
        return str(d.resolve())

    def _provision_scratch_safe(self, session_id: str) -> Optional[str]:
        """Same as `_provision_scratch`, but returns None instead of raising on failure — for
        non-fatal call sites (`get_roots`, `add_root`) where a broken scratch dir shouldn't
        break the whole request."""
        try:
            return self._provision_scratch(session_id)
        except RuntimeError:
            return None

    _SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

    def is_temp_workspace(self, path: Optional[str]) -> bool:
        """True when `path` is a per-conversation temporary directory (lives under the
        scratch base and is NOT a registered project folder). The GUI uses this to label
        the folder "Temporary folder" instead of exposing its raw path."""
        return self.is_scratch_workspace(path)

    def provision_temp_workspace(self, session_id: str, *, git: bool = True) -> dict[str, Any]:
        """UX-029 "Start in a temporary folder": create the conversation's temporary
        directory at SEND time (not connect) and, for code-family work, make git ready.
        Idempotent — re-sending against an existing dir is a no-op."""
        if not self._SESSION_ID_RE.match(session_id or "") or session_id in {".", ".."}:
            return {"ok": False, "error": "invalid session id"}
        path = self._provision_scratch(session_id)
        if git and not (Path(path) / ".git").is_dir():
            try:
                subprocess.run(
                    ["git", "init", "-q"],
                    cwd=path,
                    capture_output=True,
                    timeout=10,
                    check=False,
                    **procutil.popen_kwargs(),
                )
            except (OSError, subprocess.SubprocessError):
                pass  # no git on PATH → still a usable folder, just not a repo
        return {"ok": True, "path": path, "git": (Path(path) / ".git").is_dir()}

    def save_temp_as_project(
        self,
        session_id: str,
        dest: str = "",
        *,
        name: Optional[str] = None,
        mode: str = "existing",
        parent_dir: Optional[str] = None,
    ) -> dict[str, Any]:
        """UX-029 "Save as project…": move a session's temporary folder to a real
        location, create (or bind) a first-class project record, and rebind the session."""
        clean_name = " ".join(str(name or "").split())[:60]
        record = self.session_store.load(session_id)
        src = record.workspace if record and record.workspace else None
        if not src:
            engine = self._engines.get(session_id)
            executor = getattr(engine, "executor", None) if engine else None
            src = str(executor.cwd) if executor else None
        if not src or not self.is_temp_workspace(src) or not Path(src).is_dir():
            return {"ok": False, "error": "this session is not in a temporary folder"}
        if self.is_running(session_id):
            return {"ok": False, "error": "wait for the current task to finish first"}
        if mode == "auto":
            if not clean_name:
                return {"ok": False, "error": "请填写项目名称"}
            d = self._unique_auto_project_dir(clean_name, parent_dir=parent_dir)
        else:
            if not dest or not dest.strip():
                return {"ok": False, "error": "no destination folder"}
            d = Path(dest).expanduser()
        if d.exists():
            if not d.is_dir() or any(d.iterdir()):
                return {"ok": False, "error": "destination must be a new or empty folder"}
            d.rmdir()  # shutil.move into an existing dir would nest src inside it
        try:
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(src, str(d))
        except OSError as e:
            return {"ok": False, "error": f"could not move the folder: {e}"}
        new_path = str(d.resolve())
        proj_store = self.session_store.projects()
        proj = proj_store.find_by_key(project_key(new_path), include_archived=True)
        if proj is None:
            proj = proj_store.create(clean_name or d.name or new_path, new_path)
        elif clean_name and clean_name != proj.name:
            proj = proj_store.update(proj.project_id, name=clean_name) or proj
        if record:
            record.workspace = new_path
            record.project_id = proj.project_id
            self.session_store.save(record)
            self.session_store.set_project_id(session_id, proj.project_id, workspace=new_path)
        self._engines.pop(session_id, None)
        self.session_store.touch_workspace(new_path)
        return {
            "ok": True,
            "path": new_path,
            "project": self._project_payload(proj, self._project_session_stats()),
        }

    def resolve_workspace(self, requested: Optional[str]) -> Optional[str]:
        if requested:
            p = Path(requested).expanduser()
            if p.is_dir():
                return str(p.resolve())
            return None
        return self.default_workspace

    # -- engines ----------------------------------------------------------------
    @staticmethod
    def is_draft(messages: Optional[list[dict[str, Any]]]) -> bool:
        """A session nobody has spoken in yet — no `user` turn in the transcript. Mode
        banners/markers and MCP notices are bookkeeping, not conversation."""
        return not any(m.get("role") == "user" for m in (messages or []))

    def retarget_draft(
        self,
        session_id: str,
        *,
        workspace: Optional[str] = None,
        agent: str = "code",
        project_id: Optional[str] = None,
    ) -> bool:
        """A never-used draft reconnecting with another coworker/folder keeps its id
        (owner ask 2026-09-02): the cached engine is dropped so the next `get_engine`
        rebuilds for the new target, carrying the user's model/mode picks, setup-time
        notices and shared folders. Sessions with a user turn are never re-targeted —
        their record wins, as before.

        Call this BEFORE `prepare_mcp_tools`, which returns [] whenever an engine is
        cached — the rebuilt engine must get its MCP tools."""
        if self.is_running(session_id):
            return False
        engine = self._engines.get(session_id)
        record = None
        if engine is not None:
            if not self.is_draft(engine.messages):
                return False
            current_agent = getattr(engine, "agent_name", "code")
            current_project_id = getattr(engine, "_project_id", None)
            executor = getattr(engine, "executor", None)
            current = (
                self._resolved_or_not(Path(str(executor.cwd)))
                if executor is not None
                else None
            )
        else:
            # No cached engine but an early record: sharing a folder before the first
            # connect writes one (add_root), and a restart drops every engine. That
            # record would otherwise override the reconnect's picks in get_engine, so a
            # draft is re-targeted from it too (owner ask 2026-09-02).
            record = self.session_store.load(session_id)
            if record is None or not self.is_draft(record.messages):
                return False
            current_agent = record.agent or "code"
            current_project_id = record.project_id
            current = (
                self._resolved_or_not(Path(record.workspace))
                if record.workspace
                else None
            )
        agent_name = agent or "code"
        desired_project_id = (project_id or None) if project_id is not None else current_project_id
        differs = (agent_name != current_agent) or (desired_project_id != current_project_id)
        ws = self.resolve_workspace(workspace)
        if not ws or not Path(ws).is_dir():
            # No usable folder in the query: the target is the per-session scratch dir,
            # unless the persona demands a real folder (then there is no target at all).
            desired = (
                None
                if get_agent(agent_name).requires_folder
                else (self.scratch_base() / session_id)
            )
        else:
            desired = Path(ws)
        desired = self._resolved_or_not(desired)
        # Path equality, never string equality: Windows paths are case-insensitive.
        if desired != current:
            differs = True
        if not differs:
            return False
        # setup-time bookkeeping only (mode banner, MCP notices) — minus the old
        # persona's system prompt; build_engine inserts the new one.
        if engine is not None:
            self._draft_carry[session_id] = {
                "model": engine.model,
                # A hand-picked draft model rides along too, so a default-model change
                # made while the draft is re-targeting still leaves the pick alone.
                "model_pinned": bool(getattr(engine, "model_pinned", False)),
                "mode": engine.permissions.mode,
                "messages": [m for m in engine.messages if m.get("role") != "system"],
                "extra_roots": self._extra_roots_of(engine, session_id),
                "project_id": desired_project_id,
            }
            self._engines.pop(session_id, None)
        else:
            self._draft_carry[session_id] = {
                "model": record.model,
                "mode": Mode(record.mode),
                "messages": [m for m in record.messages if m.get("role") != "system"],
                "extra_roots": record.extra_roots or [],
                "project_id": desired_project_id,
            }
        return True

    @staticmethod
    def _resolved_or_not(path: Optional[Path]) -> Optional[Path]:
        """`path.resolve()`, tolerating an OSError (leave it unresolved)."""
        if path is None:
            return None
        try:
            return path.resolve()
        except OSError:
            return path

    def engine_workspace(
        self, session_id: str, *, workspace: Optional[str] = None, agent: str = "code"
    ) -> Optional[str]:
        """The workspace `get_engine` would bind — for prepping MCP tools beforehand."""
        if session_id in self._draft_carry:
            # Re-targeting a draft: the reconnect's folder wins over an early record
            # (a shared folder writes one before the first turn) — same as get_engine.
            return self.resolve_workspace(workspace)
        record = self.session_store.load(session_id)
        if record:
            return record.workspace or None
        return self.resolve_workspace(workspace)

    @asynccontextmanager
    async def engine_lock(self, session_id: str):
        """Serialise the build sequence (retarget_draft → prepare_mcp_tools → get_engine)
        for ONE session id across every async caller.

        `get_engine` reads the cache, builds, then writes it back, and that read/build/write
        was atomic only while every caller ran synchronously on the event loop. The build now
        goes to a worker thread (it froze all REST for 100-250 ms per pick, up to ~20 s on a
        stalled git), so the loop is free for the whole build and a rival caller — a durable
        Inbox resume, a channel/DM delivery, a self-wake — can be inside `get_engine` for the
        same id at once. Two live TurnEngines for one session diverge, and ConversationStore
        appends BY COUNT, so the jsonl gets one engine's tail spliced into the other's.

        An asyncio lock, not a threading one: a loop-side waiter must keep yielding to the
        loop, or waiting for the build would re-freeze exactly what moving it off-thread
        fixed. Entries are refcounted and dropped when nobody holds or waits, so the dict
        cannot grow with dead sessions (audit 2026-09-13).
        """
        entry = self._engine_locks.get(session_id)
        if entry is None:
            entry = (asyncio.Lock(), [0])
            self._engine_locks[session_id] = entry
        lock, users = entry
        users[0] += 1
        try:
            async with lock:
                yield
        finally:
            users[0] -= 1
            if users[0] <= 0 and self._engine_locks.get(session_id) is entry:
                del self._engine_locks[session_id]

    async def ensure_engine(self, session_id: str, **kwargs: Any) -> Optional[TurnEngine]:
        """`get_engine` for async callers: serialised per session and run off the loop.

        Every await-side entry point (durable resume, out-of-band delivery) goes through
        here so the WebSocket connect — which holds the same lock while it re-targets a
        draft and prepares MCP tools — cannot be building the same session at the same
        time. With one build at a time per id, the second caller hits the cache fast path
        and both sides share one engine object.
        """
        async with self.engine_lock(session_id):
            return await asyncio.to_thread(
                functools.partial(self.get_engine, session_id, **kwargs)
            )

    def get_engine(
        self,
        session_id: str,
        *,
        workspace: Optional[str] = None,
        agent: str = "code",
        project_id: Optional[str] = None,
        approver: Optional[Approver] = None,
        extra_tools: Optional[list[Any]] = None,
        directory_requester: Optional[Any] = None,
        plan_approver: Optional[Any] = None,
        question_asker: Optional[Any] = None,
        tool_requester: Optional[Any] = None,
        team_approver: Optional[Any] = None,
        items_approver: Optional[Any] = None,
    ) -> Optional[TurnEngine]:
        def _rebind(target: TurnEngine) -> TurnEngine:
            """Point an already-built engine at THIS caller's callbacks (its socket's
            approver, its pickers). Shared by the cache hit and the lost-race adoption
            below so the two can never drift."""
            if approver is not None:
                target.approver = approver
            if directory_requester is not None:
                target.directory_requester = directory_requester
            if plan_approver is not None:
                target.plan_approver = plan_approver
            if question_asker is not None:
                target.question_asker = question_asker
            if tool_requester is not None:
                target.tool_requester = tool_requester
            if team_approver is not None:
                target.team_approver = team_approver
            if items_approver is not None:
                target.items_approver = items_approver
            self._wire_agent_tasks(session_id, target)
            return target

        engine = self._engines.get(session_id)
        if engine is not None:
            return _rebind(engine)

        # A draft this reconnect re-targeted (retarget_draft dropped its engine): its
        # picks ride along into the rebuild. READ, not popped — a build that bails (a
        # gated persona whose folder vanished, or a raising build_engine) must not cost
        # the user their model/mode picks; the carry is dropped once the engine is cached.
        carry = self._draft_carry.get(session_id)

        record = self.session_store.load(session_id)
        is_new_session = record is None
        if carry is not None:
            # Re-targeted draft: the reconnect's coworker/folder win over any early
            # record (add_root writes one before the first turn); the user's picks carry over.
            agent_name = agent or "code"
            ws = self.resolve_workspace(workspace)
            model, mode, messages = carry["model"], carry["mode"], carry["messages"]
            extra_roots = carry["extra_roots"]
            resolved_project_id = carry.get("project_id")
        elif record:
            agent_name = record.agent or "code"
            ws = record.workspace or None
            model, mode, messages = record.model, Mode(record.mode), record.messages
            extra_roots = record.extra_roots or []
            resolved_project_id = record.project_id
        else:
            agent_name = agent or "code"
            ws = self.resolve_workspace(workspace)
            model, mode, messages = self.model, self.mode, None
            extra_roots = []
            resolved_project_id = (project_id or None) if project_id is not None else None
        ag = get_agent(agent_name)
        project_rec = (
            self.session_store.projects().get(resolved_project_id)
            if resolved_project_id
            else None
        )
        if project_rec is None and ws and not self.is_scratch_workspace(ws):
            project_rec = self.session_store.projects().find_by_path(ws)
            if project_rec is not None and is_new_session and project_id is None:
                resolved_project_id = project_rec.project_id
        if (not ws or not Path(ws).is_dir()) and project_rec and Path(project_rec.path).is_dir():
            ws = project_rec.path

        if not ws or not Path(ws).is_dir():
            # Sessions without a folder start "orphan": auto-provision a per-conversation
            # scratch directory (generalizes MyHelper's auto-workspace). Folder-gated
            # personas (requires_folder) still demand a real directory picked by the user.
            if not ag.requires_folder:
                ws = self._provision_scratch(session_id)
            else:
                return None

        if ws:
            self.session_store.touch_workspace(ws)
        # Universal scratch (workspace-scratch-design.md §4): EVERY session is multi-root
        # with a per-conversation scratch dir. Orphan sessions run ON their scratch
        # (ws == scratch, primary). Sessions on a real folder — gated personas, or a
        # temp-workspace pick that later became a project — keep that folder primary and
        # gain scratch as a second writable root, so deliverables/temp files have a home
        # that never dirties the user's repo. request_directory rides on roots, so it now
        # registers everywhere.
        roots = None
        if ws:
            extra = [
                r for r in extra_roots if Path(str(r.get("path", ""))).is_dir()
            ]
            if self.is_temp_workspace(ws):
                roots = [{"path": ws, "writable": True, "label": "scratch"}, *extra]
            elif self._SESSION_ID_RE.match(session_id or "") and session_id not in {".", ".."}:
                roots = [
                    {"path": ws, "writable": True, "label": "workspace"},
                    {
                        "path": self._provision_scratch(session_id),
                        "writable": True,
                        "label": "scratch",
                    },
                    *extra,
                ]
            else:
                # A session id we won't put in a filesystem path: primary root only.
                roots = [{"path": ws, "writable": True, "label": "workspace"}, *extra]
        engine = build_engine(
            agent=ag,
            workspace=ws,
            model=model,
            mode=mode,
            provider=self.provider,
            # Memory off (§4.3) = stop LEARNING, not amnesia: saved facts still inject
            # and stay usable, only the write tools go. Read at build time; running
            # sessions finish under the mode they started with.
            memory_store=self.memory_store,
            memory_workspace=self._memory_key_for(record, ws),
            memory_off=not self.memory_settings.enabled,
            # LIVE, not a snapshot: turning saving off mid-conversation must take
            # effect at once (owner-hit 2026-07-28 — a running session kept saving).
            memory_saving_enabled=lambda: self.memory_settings.enabled,
            # Callable, not a snapshot: editing your instructions in Settings applies
            # to conversations already open (same reason as the saving switch).
            user_rules=lambda: self.memory_settings.user_rules,
            on_memory_saved=self._memory_saved_notifier(session_id),
            messages=messages,
            extra_tools=[
                *(extra_tools or []),
                *self._team_tools_for(session_id, ag, record, ws),
                # The Code coworker's feature worktrees (2026-11-07): policy-driven, so
                # the model never runs `git worktree` by hand.
                *(self._worktree_tools(session_id) if ag.name == "code" else []),
            ]
            or None,
            secrets=self.secrets,
            task_store=self.task_store,
            wake_store=self.wakes,
            session_id=session_id,
            audit_sink=self.audit_store.append,
            roots=roots,
            # WS sessions pass mode-aware callbacks (attended → live prompt, unattended → Inbox).
            # Background / self-wake / durable-resume runs have no live socket → default to the
            # Inbox-based callbacks so a rebuilt engine can still get approvals/answers (and, on
            # resume, the already-resolved item returns immediately).
            approver=approver or self.inbox_approver(session_id, agent),
            directory_requester=directory_requester
            or self.inbox_directory_requester(session_id, agent),
            plan_approver=plan_approver or self.inbox_plan_approver(session_id, agent),
            question_asker=question_asker
            or self.inbox_question_asker(session_id, agent),
            tool_requester=tool_requester,
            team_approver=team_approver,
            items_approver=items_approver,
            subscription_store=self.subscriptions,
            channel_buffer=self.channel_buffer,
            routing_targets=self._routing_targets(session_id, agent),
            # Per-session connection hierarchy: expose only effective-enabled connectors' tools.
            connector_filter=self.effective_connectors(session_id, agent_name),
            # Per-session skill menu, LIVE (SKILLS-SPEC §3): a callable so load_skill sees
            # disables/new skills immediately; the catalog snapshot is taken at build.
            skill_filter=lambda sid=session_id, w=ws, a=agent_name: (
                self.effective_skill_names(sid, w, agent=a)
            ),
            # Persona-carried skills (OPE-58): the bundle's skills/ dir joins the loader
            # so its skills are readable, not just listed.
            extra_skill_dirs=(
                [d] if (d := self.persona_skill_scope(agent_name)[0]) is not None else None
            ),
            external_skill_dirs=self.skill_sources.loader_dirs,
            skill_invocation=lambda sid=session_id, w=ws, a=agent_name: (
                self.skill_invocation_state(sid, w, agent=a)
            ),
            # Auto-Approve (spec §1.5): prefs-backed, so the Settings toggle takes effect on
            # the next session build without a config.toml edit.
            auto_approve=self.auto_approve(),
            auto_approve_shadow=self.auto_approve_shadow(),
            project_instructions=(project_rec.instructions if project_rec else None),
        )
        engine._project_id = resolved_project_id  # type: ignore[attr-defined]
        # An automation run rebuilt here (manual "Run now" over WS, durable resume) still
        # carries its task's standing allowances — the rules live on the task record.
        owning_task = self.task_store.task_for_run_session(session_id)
        if owning_task is not None:
            self._seed_task_permissions(engine, owning_task)
        # A mention-spawned session (§31) keeps its in-thread reply pre-approved across
        # rebuilds/restarts — the grant is re-derived from the durable thread map.
        for thread_target in self.mention_sessions.targets_for(session_id):
            engine.permissions.task_rules.setdefault("send_message", set()).add(
                thread_target
            )
        if record is not None and record.grants:
            self._apply_grants(engine, record.grants)
        # Auto-compaction (OPE-27): restore the persisted view boundary and wire the live
        # Settings getter — post-construction, so build_engine's signature stays put.
        if record is not None and record.compaction:
            from ..compaction import CompactionState

            engine.compaction_state = CompactionState.from_dict(record.compaction)
        engine.compaction_settings = self.compaction_settings
        engine.catalog_context_window = self.catalog_context_window
        engine.catalog_vision = self.catalog_vision
        # Observability (E1): this engine's turns and steps go to the server's recorder,
        # unless recording is off on this machine (OB-6): then new engines record nothing.
        engine.recorder = self.recorder if self.observability.settings.record else None
        # The registry id the session was opened with (the built agent's own name can differ
        # for the default coworker), so the usage ledger and the coworker page agree.
        engine.persona_id = agent_name
        self._note_persona_version(engine)
        # 开工前核对 (coworker/guidance.py): live getter, same reasoning as compaction. The
        # engine itself decides WHEN (first task message, attended); this supplies the
        # model, the timeout, the catalog recommender and the session's skill menu.
        engine.guidance_config = (
            lambda eng=engine, sid=session_id, w=ws, a=agent_name: self.guidance_config(
                eng, sid, w, a
            )
        )
        if carry is not None and carry.get("model_pinned"):
            engine.model_pinned = True
        # The lazy half of the gateway-list reconcile: a pull only walks sessions that
        # are loaded, so a stored session (or a carried draft) still pinned to a model
        # that has since left the list is caught here, the first time it is built again —
        # whichever path builds it (a socket opening it, a durable resume, a channel
        # delivery, a team wake, an automation's run session). Before the engine is
        # shared, so no turn can be on it; persisted below, once this build has won.
        model_switched = (
            self._reconcile_engine_model(session_id, engine, at_boundary=True) is not None
        )
        # Claim the cache slot atomically. `ensure_engine` already serialises every async
        # caller per session id, so this should never lose — but the build runs on a worker
        # thread now, and a plain `self._engines[session_id] = engine` would silently
        # OVERWRITE an engine some other path cached mid-build, leaving two live engines
        # for one id whose message lists diverge. setdefault is one atomic dict op under
        # the GIL: whoever lands first wins and everyone else adopts it (audit 2026-09-13).
        incumbent = self._engines.setdefault(session_id, engine)
        if incumbent is not engine:
            logger.info(
                "engine build for %s lost a race — adopting the cached one", session_id
            )
            if extra_tools:
                # This build's MCP tools were registered into the LOSER's registry; hand
                # them to the winner or the session quietly runs without them.
                try:
                    incumbent.registry.register_all(list(extra_tools))
                except Exception as exc:  # a duplicate name must not kill the connect
                    logger.warning("could not rebind MCP tools for %s: %s", session_id, exc)
            # No tail bookkeeping: the winner already consumed the carry, truncated the
            # record and emitted session_created with the same inputs. Doing it twice
            # would re-save an empty log over the engine that is actually live.
            return _rebind(incumbent)
        self._draft_carry.pop(session_id, None)  # consumed: the rebuild succeeded
        self._wire_agent_tasks(session_id, engine)
        if carry is not None and record is not None:
            # Persist the re-target onto the early record (a shared folder wrote one);
            # touch=False keeps its place in Recents — a setup pick is not activity.
            # Truncate the stored log first: SessionStore.save appends BY COUNT, and a
            # re-target never changes the count (one system prompt swapped for another),
            # so without this the file would keep the OLD persona's system prompt and a
            # restart would rebuild the session with the wrong instructions forever.
            self.session_store.save(replace(record, messages=[]), touch=False)
            self.save(session_id, engine, touch=False)
        elif model_switched and record is not None:
            # In place, no Recents reorder: the stored row must stop naming the dead id
            # (the sidebar reads it), and the switch marker belongs in the transcript.
            self.save(session_id, engine, touch=False)
        if is_new_session and carry is None:
            self._emit_session_created(session_id, agent_name)
        return engine

    def _wire_agent_tasks(self, session_id: str, engine: TurnEngine) -> None:
        """Hook a session's background-subagent registry to the server: the loop its
        inherit children run on, report delivery through deliver_to_session (steer when
        busy, background turn when idle), live agent_task events for the rail, and expiry
        resolution for a parked card whose approval wait timed out. Idempotent."""
        reg = getattr(engine, "agent_tasks", None)
        if reg is None:
            return
        reg.loop = self._loop
        reg.attach_store(self.agent_task_store, session_id)

        def deliver(text: str, source: dict) -> None:
            if self._loop is None:
                raise RuntimeError("agent-task delivery needs the server loop")
            asyncio.run_coroutine_threadsafe(
                self.deliver_to_session(session_id, text, source=source), self._loop
            )

        def on_event(payload: dict) -> None:
            if self._loop is None:
                return
            asyncio.run_coroutine_threadsafe(
                self.broadcast_session(session_id, {"type": "agent_task", "data": payload}),
                self._loop,
            )

        def resolve_expired(tool_call_id: str) -> None:
            item = self.inbox.for_tool_call(session_id, tool_call_id)
            if item is not None:
                # First-responder-wins: a no-op if the human answered in the same instant.
                self.inbox.resolve(item.id, "expired")

        reg.deliver, reg.on_event, reg.resolve_expired = deliver, on_event, resolve_expired

    def _emit_session_created(self, session_id: str, persona_id: str) -> None:
        """Phase 5 telemetry, fired once per brand-new session on a background thread
        (never blocks session start). cloud.emit_session_created is a hard no-op when
        signed out or opted out, and sends only content-free facts."""
        import threading

        from .. import cloud
        from ..config import load_config

        entry = self.personas.get(persona_id)
        # Wire fields kept stable; both now carry the workspace shape ("folder" = gated
        # primary folder, "scratch" = starts on the per-session scratch dir).
        kind = ("folder" if entry.requires_folder else "scratch") if entry else ""
        family = kind
        workspace_kind = kind

        def _send() -> None:
            try:
                cloud.emit_session_created(
                    self.secrets,
                    load_config(),
                    session_id=session_id,
                    persona_id=persona_id,
                    persona_family=family,
                    workspace_kind=workspace_kind,
                )
            except Exception:
                pass  # telemetry must never surface as a session error

        threading.Thread(target=_send, daemon=True).start()

    def _routing_targets(self, session_id: str, agent: str) -> list[str]:
        """The channel address(es) this session's Inbox routes OUT to — used to warn when a
        subscription (inbound) collides with Inbox routing (outbound) on the same channel.
        """
        binding = self.inbox_routing.binding_for(
            self.inbox_routing.route_for(session_id, agent)
        )
        return [f"{binding.channel}:{binding.target}"] if binding.channel else []

    # -- connection hierarchy (UI-REFRESH §4) -----------------------------------
    def _persona_of(self, session_id: str, persona_id: Optional[str] = None) -> str:
        if persona_id:
            return persona_id
        # The live engine is the freshest truth — a brand-new session has no record row
        # until its first send, but its socket already knows the persona.
        engine = self._engines.get(session_id)
        live = getattr(engine, "agent_name", None) if engine is not None else None
        if live:
            return live
        record = self.session_store.load(session_id)
        return (record.agent if record else None) or self.personas.default_id()

    def _persona_connector_grant(self, persona_id: str) -> Optional[set[str]]:
        """The persona's declared connector allowlist (OPE-93). None = unrestricted (the
        `all` sentinel of general builtins); a set = only these ids can ever be effective
        for its sessions — the empty set means no connector access at all."""
        entry = self.personas.get(persona_id)
        if entry is None or entry.manifest is None:
            # Builder-based builtins (Chat/Code/Cowork/Ops) predate the allowlist: their
            # `connectors` trait gates TOOLS only, while their sessions legitimately use
            # the drawer/inbound path (channel bindings). No manifest → no restriction.
            return None
        declared = entry.manifest.connectors
        if declared is True:
            return None
        return set(declared or ())

    def effective_connectors(
        self, session_id: str, persona_id: Optional[str] = None
    ) -> set[str]:
        """The connectors effectively enabled for this session (§4.1): connected AND not muted by
        the session override / persona default AND within the persona's declared grant (OPE-93).
        Drives the engine's connector-tool gating and the inbound delivery gate; seeds the
        persona defaults from the manifest on first read using the full connected set.
        """
        persona = self._persona_of(session_id, persona_id)
        connected = {c["name"] for c in connector_list(self.secrets) if c["connected"]}
        entry = self.personas.get(persona)
        manifest = entry.manifest if entry else None
        persona_defaults = self.persona_connections.defaults_for(
            persona, manifest, connected=connected
        )
        session_overrides = self.session_connections.get(session_id)
        effective = set(
            effective_connections(
                connected=connected,
                persona_defaults=persona_defaults,
                session_overrides=session_overrides,
            )
        )
        grant = self._persona_connector_grant(persona)
        return effective if grant is None else effective & grant

    def _inbound_connector_allowed(self, session_id: str, connector: str) -> bool:
        """Whether an inbound message on `connector` should be DELIVERED to `session_id` (§4.3).

        Uses the SAME effective set as the engine's connector-tool gating so the inbound gate and the
        tool gate can never disagree (a muted connector is muted both ways, from the first message).
        """
        return connector in self.effective_connectors(session_id)

    # -- persona + session connection surfaces (UI-REFRESH §5/§6) ----------------
    def _connected_connectors(self) -> set[str]:
        """The account-connected connector names (the first layer of the §4 hierarchy)."""
        return {c["name"] for c in connector_list(self.secrets) if c["connected"]}

    def _persona_default_connections(
        self, persona_id: str, manifest, connected: set[str]
    ) -> list[dict[str, Any]]:
        """The persona's default connector map (seeded from the manifest's connector recommends on
        first read, then user-editable) as a list, each annotated with account-connectedness.
        """
        defaults = self.persona_connections.defaults_for(
            persona_id, manifest, connected=connected
        )
        return [
            {"connector": c, "enabled": bool(enabled), "connected": c in connected}
            for c, enabled in defaults.items()
        ]

    def persona_detail(self, persona_id: str) -> Optional[dict[str, Any]]:
        """Identity + capabilities + recommends(+connected) + default connections for one persona
        (UI-REFRESH §5). Returns None for an unknown id (the route maps that to an error).
        """
        entry = self.personas.get(persona_id)
        if entry is None:
            return None
        manifest = entry.manifest
        connected = self._connected_connectors()
        recommends = [
            {
                "kind": rec.kind,
                "ref": rec.ref,
                "reason": rec.reason,
                "tier": rec.tier,
                "connected": rec.ref in connected,
            }
            for rec in (manifest.recommends if manifest else [])
        ]
        media_dir = self.personas.media_dir(persona_id)
        media = (
            sorted(
                f.name
                for f in media_dir.iterdir()
                if f.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}
            )
            if media_dir
            else []
        )
        # The instructions the coworker actually runs on. A manifest-backed persona's is
        # its markdown body; a code-built one (smjworker, Code) materializes its Agent for
        # the text. Shown read-only wherever a coworker is picked or named, so "which
        # prompt am I about to talk to" is never a guess (owner ask 2026-09-10).
        if manifest is not None:
            system_prompt = manifest.system_prompt
        else:
            try:
                system_prompt = str(entry.agent().system_prompt or "")
            except Exception:  # noqa: BLE001 — a preview must never break the detail page
                system_prompt = ""
        return {
            "id": entry.id,
            "name": entry.name,
            "icon": entry.icon,
            "tagline": entry.tagline,
            "description": manifest.description if manifest else "",
            "system_prompt": system_prompt,
            "source": (
                str(manifest.source) if manifest and manifest.source else ""
            ),
            "media": media,
            "builtin": entry.builtin,
            "group": entry.group,
            "enabled": self.personas.is_enabled(entry.id),
            "surfaced": self.personas.is_surfaced(entry.id),
            "default": entry.id == self.personas.default_id(),
            "tools": list(entry.tools),
            "recommended_models": list(manifest.recommended_models) if manifest else [],
            "default_permission_mode": (
                manifest.default_permission_mode if manifest else "interactive"
            ),
            "requires_folder": entry.requires_folder,
            "recommends": recommends,
            "default_connections": self._persona_default_connections(
                persona_id, manifest, connected
            ),
        }

    def set_persona_connection(
        self, persona_id: str, connector: str, enabled: bool
    ) -> dict[str, Any]:
        """Set a persona-default connector on/off (UI-REFRESH §5). Seeds the manifest defaults
        first so the stored row stays complete (the edit overlays the full seed rather than
        collapsing the row to this one connector), then returns the refreshed default_connections
        so the client can re-render without a second GET."""
        entry = self.personas.get(persona_id)
        if entry is None:
            return {"ok": False, "error": f"unknown persona: {persona_id}"}
        manifest = entry.manifest
        connected = self._connected_connectors()
        self.persona_connections.defaults_for(persona_id, manifest, connected=connected)
        self.persona_connections.set(persona_id, connector, bool(enabled))
        return {
            "ok": True,
            "default_connections": self._persona_default_connections(
                persona_id, manifest, connected
            ),
        }

    def set_persona_enabled(self, persona_id: str, enabled: bool) -> dict[str, Any]:
        """Flip a persona's enabled flag. Disabling also archives its real (unarchived,
        non-internal) sessions — disable means "put this coworker and its history away", so
        the persona's sidebar section disappears with it (owner call, 2026-07-04). Re-enabling
        never unarchives: that would overwrite the user's archive state; history returns one
        click at a time via the Show-archived disclosure. Raises KeyError for unknown ids
        and ValueError when asked to disable the default persona — every new session,
        the disabled-coworker fallback and inbound DMs land on the default, so switching
        it off would strand them on whatever enabled entry came first (audit 2026-09-10:
        out of the box that was an unshipped, folder-gated team worker). Clear the default
        first. The general smjworker (the BASELINE) is refused outright and with
        its own message: it is not merely *a* default one can move elsewhere, it is the
        floor every fallback ends on, so there is no "pick another first" for it (audit
        2026-09-13). Both refusals happen BEFORE any archiving — a rejected disable must
        leave the persona's sessions exactly where they were.
        """
        if not enabled and persona_id == DEFAULT_PERSONA_ID:
            raise PersonaRefused(BASELINE_LOCKED, BASELINE_ALWAYS_ON)
        if not enabled and persona_id == self.personas.default_id():
            raise PersonaRefused(DEFAULT_LOCKED, DEFAULT_IS_LOCKED)
        self.personas.set_enabled(persona_id, enabled)
        archived = 0
        if not enabled:
            for r in self.session_store.list():
                if (
                    r.agent == persona_id
                    and not r.archived
                    and not r.session_id.startswith("__")
                ):
                    self.session_store.set_flags(r.session_id, archived=True)
                    archived += 1
        return {"ok": True, "archived_sessions": archived}

    def _connection_detail(
        self, session_id: str, connector: str, info: Optional[dict[str, Any]]
    ) -> str:
        """A short human description of WHY a connector is live for a session: the chat ids it's
        subscribed to on that platform, plus "DMs" if this is the designated DM session. Channel
        *names* would need the live adapter's resolve cache (not cheap here), so we show the chat
        ids; with no subscription/DM tie we fall back to the connector's title."""
        prefix = f"{connector}:"
        parts = [
            s.channel.split(":", 1)[1]
            for s in self.subscriptions.for_session(session_id)
            if s.channel.startswith(prefix)
        ]
        if self.dm_session() == session_id:
            parts.append("DMs")
        if parts:
            return " · ".join(parts)
        return (info or {}).get("title") or connector

    def session_connections_view(
        self, session_id: str, persona_id: Optional[str] = None
    ) -> dict[str, Any]:
        """The per-session connections drawer payload (UI-REFRESH §6): every account-connected
        connector with its effective on/off state (muted ones stay VISIBLE as off — a §4.2 toggle
        must never make a row vanish), the persona's connector recommends that aren't yet
        account-connected, and the attention count (= those unconnected recommends).

        ``persona_id`` is the caller's hint (the GUI knows the active persona). It matters for a
        brand-new session: no SessionRecord exists until the first turn persists, so without the
        hint the view would resolve to the DEFAULT persona and show its defaults/recommends —
        the owner's 2026-07-03 finding (a fresh Project Manager session rendered cowork's view).
        """
        persona = self._persona_of(session_id, persona_id)
        entry = self.personas.get(persona)
        manifest = entry.manifest if entry else None
        connectors = connector_list(self.secrets)
        by_name = {c["name"]: c for c in connectors}
        connected_names = {c["name"] for c in connectors if c["connected"]}
        # OPE-93 (owner-hit 2026-08-15): the drawer must show the persona's world, not the
        # account's. An undeclared connector is not a mutable source of this session — it
        # was rendering as toggled-ON while the engine (correctly) refused its tools.
        grant = self._persona_connector_grant(persona)
        if grant is not None:
            connected_names &= grant
        effective = self.effective_connectors(session_id, persona)
        connected = [
            {
                "connector": name,
                "enabled": name in effective,
                "detail": self._connection_detail(session_id, name, by_name.get(name)),
            }
            for name in sorted(connected_names)
        ]
        recommended = [
            {
                "connector": rec.ref,
                "reason": rec.reason,
                "tier": rec.tier,
                "connected": False,
            }
            for rec in (manifest.recommends if manifest else [])
            if rec.kind == "connector" and rec.ref not in connected_names
        ]
        return {
            "connected": connected,
            "recommended": recommended,
            "attention": sum(1 for r in recommended if not r["connected"]),
        }

    def inbox_question_asker(self, session_id: str, agent: str):
        """The Unattended `ask_user` handler: turn the agent's question into an Inbox item and
        suspend until a human answers it (from the Inbox, or inline when they open the session).
        Also the default for background/self-wake runs (no live socket). Mirrors to a bound channel
        like the approver does."""

        async def ask(
            args: dict[str, Any], tool_call_id: Optional[str] = None
        ) -> dict[str, Any]:
            from ..tools.ask import answer_result, question_item_fields

            fields = question_item_fields(
                args, preflight=str(tool_call_id or "").startswith(PREFLIGHT_ID_PREFIX)
            )
            if fields is None:
                return {"answer": "", "error": "no question"}
            inbox_name = self.inbox_routing.route_for(session_id, agent)
            item = self.inbox.add_question(
                session_id,
                inbox=inbox_name,
                tool_call_id=tool_call_id,
                **fields,
            )
            if (
                item.state != "pending"
            ):  # durable resume re-raised an already-answered prompt
                return answer_result(item.questions, item.resolution)
            self.persist_session(session_id)  # the pending tool call is now on disk
            await self.mirror_inbox_item(item)
            answer = await self.inbox.wait(item.id)
            return answer_result(item.questions, answer)

        return ask

    def inbox_approver(self, session_id: str, agent: str):
        """Inbox-based approver — the default for no-socket runs (background, self-wake, durable
        resume). On resume the item already exists + is resolved, so wait returns at once.
        """

        async def approve(request):
            item = self.inbox.add_approval(
                session_id,
                f"Run `{request.tool_name}`?",
                body=_approval_body(request),
                inbox=self.inbox_routing.route_for(session_id, agent),
                tool_call_id=getattr(request, "tool_call_id", None),
                data=self.approval_prompt_data(session_id, request),
            )
            if item.state == "pending":
                self.persist_session(session_id)
                await self.mirror_inbox_item(item)
            resolution = await self.inbox.wait(item.id)
            return self.approval_outcome(resolution, request, session_id)

        return approve

    def inbox_directory_requester(self, session_id: str, agent: str):
        async def request(args, tool_call_id=None):
            item = self.inbox.add_directory(
                session_id,
                "Grant access to a folder?",
                body=str(args.get("reason", "")),
                inbox=self.inbox_routing.route_for(session_id, agent),
                data={
                    "path": str(args.get("path", "")),
                    "writable": bool(args.get("writable", False)),
                    "primary": bool(args.get("primary", False)),
                },
                tool_call_id=tool_call_id,
            )
            if item.state == "pending":
                self.persist_session(session_id)
                await self.mirror_inbox_item(item)
            resp = _parse_inbox_json(await self.inbox.wait(item.id))
            if not resp.get("granted"):
                return {"granted": False, "reason": "the user declined the request"}
            path = (resp.get("path") or args.get("path") or "").strip()
            if not path:
                return {"granted": False, "error": "no directory was provided"}
            writable = bool(resp.get("writable", args.get("writable", False)))
            if bool(args.get("primary", False)):
                promo = await asyncio.to_thread(self.promote_workspace, session_id, path)
                if promo.get("ok"):
                    return {
                        "granted": True,
                        "path": promo["path"],
                        "writable": True,
                        "primary": True,
                        "note": (
                            "This folder is now the session's workspace. For the rest "
                            "of this turn, address it by absolute path."
                        ),
                    }
                res = self.add_root(session_id, path, writable)
                if not res.get("ok"):
                    return {
                        "granted": False,
                        "error": promo.get("error", "could not promote"),
                    }
                return {
                    "granted": True,
                    "path": path,
                    "writable": writable,
                    "primary": False,
                    "note": promo.get("error", "")
                    + " — granted as an additional folder instead",
                }
            res = self.add_root(session_id, path, writable)
            if not res.get("ok"):
                return {
                    "granted": False,
                    "error": res.get("error", "could not grant access"),
                }
            return {"granted": True, "path": path, "writable": writable}

        return request

    def inbox_plan_approver(self, session_id: str, agent: str):
        async def approve(args, tool_call_id=None):
            body = str(args.get("plan", ""))
            steps = args.get("steps") if isinstance(args.get("steps"), list) else None
            if steps:
                # OPE-237 (auto-approve): the steps the user is approving, in the body the
                # Inbox card and its Slack mirror show.
                from ..plan_steps import steps_text

                body = "\n\n".join(part for part in (body, steps_text(steps)) if part)
            item = self.inbox.add_plan(
                session_id,
                "Approve the plan?",
                body=body,
                inbox=self.inbox_routing.route_for(session_id, agent),
                tool_call_id=tool_call_id,
                **({"data": {"steps": steps}} if steps else {}),
            )
            if item.state == "pending":
                self.persist_session(session_id)
                await self.mirror_inbox_item(item)
            resp = _parse_inbox_json(await self.inbox.wait(item.id))
            if not resp.get("approved"):
                return {
                    "approved": False,
                    "feedback": resp.get("feedback") or "the user rejected the plan",
                }
            return {"approved": True, "mode": resp.get("mode") or "interactive"}

        return approve

    def persist_session(self, session_id: str) -> None:
        """Save the cached engine's thread (so a prompt's pending tool call survives a crash)."""
        engine = self._engines.get(session_id)
        if engine is not None:
            self.save(session_id, engine)

    async def resolve_inbox(
        self, item_id: str, resolution: str, *, via: str = "app"
    ) -> bool:
        """Resolve an Inbox item from any surface (REST / Slack button / channel reply). If the
        asking agent is still suspended live, that await handles it. Otherwise the process restarted
        (or the engine was evicted) while blocked → durably resume: rebuild the engine from the
        saved thread and continue the turn.

        `via` names the surface that answered, so the OTHER surfaces can be told: a prompt also
        mirrored to WeChat gets a "handled on the computer" receipt, and a live session view gets
        a `prompt_resolved` event. Announced BEFORE the durable resume, which can occupy this
        coroutine for the length of a whole turn."""
        item = self.inbox.get(item_id)
        ok = self.inbox.resolve(item_id, resolution)
        if not ok or item is None:
            return ok
        self.cancel_weixin_watchdog(item_id)
        self.notify_prompt_resolved(item, resolution, via=via)
        if not self.is_running(item.session_id):
            await self._durable_resume(item)
        return ok

    # -- cross-surface resolution fan-out ---------------------------------------
    def notify_prompt_resolved(self, item, resolution: str, *, via: str = "app") -> None:
        """Tell the surfaces that did NOT answer this prompt that it is answered.

        Sync on purpose: the WeChat reply path (`_resolve_inbox_reply`) is a synchronous
        callback on the gateway's inbound hop, so it can only schedule this. Called from
        outside an event loop (tests, threads) it is a no-op — the resolution itself has
        already landed in the store either way."""
        if item is None:
            return
        self._spawn_weixin_task(self._announce_prompt_resolved(item, resolution, via))

    async def _announce_prompt_resolved(self, item, resolution: str, via: str) -> None:
        # Always a fire-and-forget task (`notify_prompt_resolved` is sync by contract), and
        # `spawn_retained` never retrieves a task's exception — so everything here, not just
        # the broadcast, is contained: a raise out of the receipt's wording or the item's
        # `wx` sidecar used to vanish into asyncio's context-free "Task exception was never
        # retrieved". The receipt is best-effort; nobody is blocked on it, so a log it is.
        try:
            from ..interactions import (
                WX_ACK,
                WX_RESOLVED_ELSEWHERE,
                outcome_text,
            )

            if via != "app":
                # The app resolves its own card locally the moment the user clicks; every
                # other surface has to push the outcome into the open session view.
                try:
                    await self.broadcast_session(
                        item.session_id,
                        {
                            "type": "prompt_resolved",
                            "data": {
                                "kind": item.kind,
                                "via": via,
                                "resolution": resolution,
                            },
                        },
                    )
                except Exception:
                    logger.debug("prompt_resolved broadcast failed", exc_info=True)
            wx = (getattr(item, "data", None) or {}).get("wx") or {}
            if not wx.get("target") or via == "timeout":
                return  # the watchdog already told WeChat why it closed
            text = (WX_ACK if via == "weixin" else WX_RESOLVED_ELSEWHERE).format(
                outcome=outcome_text(item, resolution)
            )
            await self._weixin_say(wx["target"], text)
        except asyncio.CancelledError:
            # Defensive, not load-bearing: CancelledError is a BaseException (Python 3.8+),
            # so the `except Exception` below never catches it anyway. This keeps a
            # cancellation passing through should that clause ever be widened.
            raise
        except Exception:
            logger.exception(
                "announcing the resolved prompt %s failed", getattr(item, "id", "?")
            )

    async def _durable_resume(self, item) -> None:
        """Continue the turn that was suspended on `item`, now that it is answered and no
        live `inbox.wait` is left to release (restart, evicted engine).

        Contains its own failures, the way `deliver_to_session` does: one of its callers
        (`_resume_after_reply`) runs it as a fire-and-forget task nobody awaits, and
        `spawn_retained` deliberately never retrieves a task's exception — so a raise out of
        here reached no one. The user who had just approved saw nothing happen, and the log
        held only asyncio's context-free "Task exception was never retrieved". Logged with
        its traceback and shown to whoever is viewing the session instead. A cancellation
        is not a failure and goes through untouched."""
        try:
            await self._durable_resume_turn(item)
        except asyncio.CancelledError:
            # Defensive, not load-bearing: CancelledError is a BaseException (Python 3.8+),
            # so the `except Exception` below never catches it anyway. This keeps a
            # cancellation passing through should that clause ever be widened.
            raise
        except Exception as exc:
            session_id = getattr(item, "session_id", "?")
            logger.exception("durable resume failed for %s", session_id)
            await self.broadcast_session(
                session_id,
                {"type": "error", "data": {"error": str(exc) or exc.__class__.__name__}},
            )

    async def _durable_resume_turn(self, item) -> None:
        if not getattr(item, "tool_call_id", None):
            return  # nothing to reconstruct (legacy item) — best-effort: leave it
        session_id = item.session_id
        # ensure_engine, not get_engine: a socket may be rebuilding this very session on a
        # worker thread right now (the user tapped Allow in the Inbox mid-reconnect), and
        # two engines for one id splice each other's turns into the jsonl.
        engine = await self.ensure_engine(session_id)
        if engine is None or not hasattr(engine, "resume"):
            return
        # Claim the session atomically, like every other turn. The caller's `is_running`
        # check is stale by now: `ensure_engine` just waited on the engine lock and a worker
        # thread, and another turn can have claimed the session in that gap. Resuming on
        # top of it anyway (the old unconditional `mark_running`) did different damage
        # depending on that turn:
        # - the user's next message (a socket turn) appends a user message after the
        #   suspended call, so `engine.resume()` finds nothing trailing and returns before
        #   it touches the stop flag — but the `mark_idle` below then released the claim
        #   that turn still held, and the session read idle while it was still running;
        # - another resume of this session that has not run the call yet leaves it
        #   trailing, so this `resume()`'s `_cancel.clear()` wiped a Stop the user had
        #   pressed on that one, and both resumes ran the approved tool.
        # So a busy session parks the resume instead: `mark_idle` starts it again once that
        # turn has ended (`_answer_superseded` covers the call that turn moved past).
        if not self.try_mark_running(session_id):
            self._deferred_resumes.setdefault(session_id, {})[item.id] = item
            logger.info(
                "session %s is busy; resuming %s once it goes idle", session_id, item.id
            )
            return
        try:
            # Decided before `resume()` runs anything, but only written down once it has
            # returned. `resume()` continues whatever calls ARE still trailing — a later
            # prompt of this session the user has not answered yet, which it raises again
            # and waits on, the approver saving the thread as it does. A notice appended
            # before that save sat after the later call's assistant block, and the loader
            # (`ConversationStore._repair_tool_pairing`) only leaves a call pending while
            # its block is the very last message: after a restart the later call loaded
            # with the stand-in result, could never be resumed, and its own answer was then
            # reported here as superseded instead of running it. The price of waiting: if
            # the process goes away while `resume()` waits on such a prompt, the notice is
            # never written, and the log line below is all that is left of it.
            # Written last, the notice can land after an `error` notice: the continuation
            # of that later call failed, or (with nothing trailing) the turn that moved
            # past this call had failed before the answer came in. The retry guard looks
            # through it (engine `_RETRY_TRANSPARENT_NOTICE_KINDS`, and the GUI's
            # `retryAnchor` alike), so that failure keeps its Retry.
            superseded = self._answer_superseded(engine, item.tool_call_id)
            if superseded:
                self._log_superseded_answer(item)
            # Stream every resume event to any socket viewing this session, exactly like
            # `deliver_to_session` does for a background turn. The old `pass` here discarded
            # them all: a durable resume held the session claim (`try_mark_running` above)
            # and ran a turn, but the GUI never saw `turn_start`, so its `running` stayed
            # false and the composer looked idle — the user could type and send a message
            # that `claim_turn` then rejected with "already running a turn" (owner report).
            automation = None
            if session_id.startswith("__run__"):
                try:
                    automation = self.recordings_store.last_turn_automation(session_id)
                except Exception:  # noqa: BLE001 - a recording fact never blocks the resume
                    logger.exception("could not tell whether %s resumes a run's turn", session_id)
            async for event in engine.resume(trigger="user", wake={"reason": "answer", "by": "user"},
                                       automation=automation):
                await self.broadcast_session(
                    session_id, {"type": event.type.value, "data": event.data}
                )
            notice = self._note_superseded_answer(engine, item) if superseded else None
            self.save(session_id, engine)
            if notice is not None:
                await self.broadcast_session(
                    session_id, {"type": "answer_superseded", "data": notice}
                )
        finally:
            # Post-turn bookkeeping must not turn a resume that ran and was saved into a
            # reported failure (same reasoning as `deliver_to_session`).
            try:
                self.mark_idle(session_id)
            except Exception:
                logger.exception("post-resume bookkeeping failed for %s", session_id)
            # The end-of-turn signal the GUI ends a turn on (`setRunning(false)`). Without
            # it, a socket that DID see this resume's `turn_start` (now broadcast above)
            # would spin forever. Contained and sent after `mark_idle`, matching the
            # `finally` of both `run_turn` (app.py) and `deliver_to_session`.
            try:
                await self.broadcast_session(
                    session_id, {"type": "turn_done", "data": {}}
                )
            except Exception:
                logger.exception(
                    "turn_done broadcast failed for %s", session_id
                )

    @staticmethod
    def _answer_superseded(engine, call_id: str) -> bool:
        """Whether the answered call `call_id` never ran and `resume()` will not run it
        either.

        `resume()` only continues the unanswered calls at the END of the transcript. Once
        another turn has appended a user message after the suspended call (the user's next
        message over the socket, a delivery, a team message), the call is no longer
        trailing and the resume returns without running it — the answer that just came in
        is simply not applied, while the Inbox shows the prompt as resolved. A call that
        has its real result already (an earlier resume used the answer) is not that case,
        and neither is one this transcript does not contain. The stand-in result
        `ConversationStore` writes on load for a call the thread moved past
        (`LOST_TOOL_RESULT`) does not count as a real one."""
        messages = getattr(engine, "messages", None) or []
        if not any(
            (call or {}).get("id") == call_id
            for m in messages
            if m.get("role") == "assistant"
            for call in m.get("tool_calls") or []
        ):
            return False
        if any(
            m.get("role") == "tool"
            and m.get("tool_call_id") == call_id
            and m.get("content") != LOST_TOOL_RESULT
            for m in messages
        ):
            return False
        pending = getattr(engine, "_unanswered_trailing_tool_calls", None)
        if pending is None:
            return False
        return all(call.id != call_id for call in pending())

    @staticmethod
    def _log_superseded_answer(item) -> None:
        logger.info(
            "durable resume of %s on %s: the conversation has moved past call %s, so the "
            "answer %r is not applied",
            item.id,
            item.session_id,
            item.tool_call_id,
            str(getattr(item, "resolution", "") or ""),
        )

    @staticmethod
    def _note_superseded_answer(engine, item) -> dict[str, Any]:
        """Say in the transcript that `item`'s answer was not applied (see
        `_answer_superseded`): an `answer_superseded` notice, persisted by the save that
        follows, so it is there on reload. Bookkeeping, not a turn: the retry guard looks
        through it. Returns the payload for the live event. The text is server-authored
        English; `prompt`/`resolution`/`tool` travel beside it so
        the GUI can word it in the user's language (promptResolved.ts)."""
        kind = str(getattr(item, "kind", "") or "")
        resolution = str(getattr(item, "resolution", "") or "")
        tool = None
        if kind == "approval":
            tool = str((getattr(item, "data", None) or {}).get("tool") or "") or None
        if tool:
            text = (
                f"The answer to {tool} ({resolution}) came in after the conversation had "
                f"moved on, so it was not applied: {tool} did not run."
            )
        else:
            text = (
                "An answer came in after the conversation had moved on, so it was not "
                "applied."
            )
        engine._append_notice(
            "answer_superseded",
            text,
            prompt=kind or None,
            resolution=resolution,
            tool=tool,
        )
        return {"text": text, "prompt": kind, "resolution": resolution, "tool": tool}

    def _kick_deferred_resumes(self, session_id: str) -> None:
        """Start the durable resumes `_durable_resume_turn` parked while `session_id` was
        busy. One task runs them in order, each claiming the session afresh — one that
        finds it busy again (yet another turn got there first) simply parks itself again,
        so nothing overlaps. A resume whose call is no longer pending runs nothing: an
        earlier resume already used the answer, or the turn that held the session moved
        the conversation past the call — the case `_answer_superseded` reports.

        Not once `aclose` has begun, and (where the interpreter has `Task.cancelling()`)
        not from the `finally` of a turn that was cancelled, whoever cancelled it —
        shutdown, or a connector refresh cancelling a WeChat turn in flight (see
        `_parked_resume_blocker`). Then they stay parked in memory and the log names each
        one. Nothing schedules another start (read from the code): only the next
        `mark_idle` of this same session, which comes when some later turn of it ends,
        starts them. Until then the approved call has not run, and a process exit in
        between loses the park, which lives only in memory."""
        parked = self._deferred_resumes.get(session_id)
        if not parked:
            return
        blocker = self._parked_resume_blocker()
        if blocker is not None:
            self._log_parked_left(session_id, parked.values(), blocker)
            return
        del self._deferred_resumes[session_id]
        items = list(parked.values())

        async def _run_parked() -> None:
            for n, item in enumerate(items):
                entered = False
                try:
                    # `delete_session` drops what is still parked, but these items left
                    # `_deferred_resumes` when this runner was created — a delete since
                    # then never saw them. Resuming anyway rebuilt the dead id:
                    # `ensure_engine` makes a fresh engine holding nothing but its system
                    # prompt, and the save after the (empty) resume writes that back as a
                    # new session row. Not read once shutdown has begun: the items go back
                    # to the park just below anyway. This only covers a delete that lands
                    # before the check. Two later ones still bring the session back, and
                    # neither is handled here:
                    # - between this check and `ensure_engine` building the engine (read
                    #   from the code, not reproduced);
                    # - while the resume is already running (reproduced): `delete_session`
                    #   returns ok and the row reads None right after, but the resume goes
                    #   on to end `interrupted`, and its final save writes the row back.
                    #   That is the general race of deleting a session whose turn is
                    #   running, not something particular to parked resumes.
                    if not self._closing and not await self._session_still_exists(
                        session_id
                    ):
                        logger.info(
                            "session %s no longer exists; dropping its parked resume(s) %s",
                            session_id,
                            ", ".join(str(i.id) for i in items[n:]),
                        )
                        return
                    # Checked after that await, so nothing can start a resume once
                    # `aclose` has begun.
                    if self._closing:
                        self._repark(session_id, items[n:], "shutting down")
                        return
                    entered = True
                    await self._durable_resume(item)  # contains its own failures
                except asyncio.CancelledError:
                    # The runner itself was cancelled (`asyncio.run` cancels every task
                    # still pending when the server's main coroutine returns). Every await
                    # in this body is covered, the existence read included: a cancellation
                    # landing in that read used to leave this item and the rest neither
                    # parked again nor logged. An item already handed to `_durable_resume`
                    # may have claimed the session and run its approved call by now, so it
                    # is only named, never parked again (a second run could repeat the
                    # tool); the items after it never started.
                    if entered:
                        self._log_resume_cut_short(session_id, item)
                        self._repark(session_id, items[n + 1 :], "the runner was cancelled")
                    else:
                        self._repark(session_id, items[n:], "the runner was cancelled")
                    raise

        if self.spawn_background(_run_parked()) is None:
            # No running loop on this thread, so nothing can run them from here: keep them
            # parked for the next idle moment rather than drop the approvals.
            self._deferred_resumes.setdefault(session_id, {}).update(parked)

    def _parked_resume_blocker(self) -> Optional[str]:
        """Why parked durable resumes must not be started right now, or None if they may.

        `mark_idle` is where they start, and it also runs in the `finally` of a turn that
        was cancelled rather than ended, and in a turn that ends after `aclose` began. The
        cancellers known so far:
        - Shutdown (reproduced; tests/test_parked_resume_shutdown.py): `asyncio.run`
          cancels every task still pending when the server's main coroutine returns, and
          `aclose` -> `Scheduler.stop` cancels in-flight scheduled runs. A resume started
          from there is a new task that no cancellation sweep has seen, and it went on to
          run the approved tool mid-teardown.
        - A connector refresh, while the process keeps running (read from the code, not
          reproduced end to end): `refresh_gateway` -> `stop_gateway` -> `Gateway.stop` ->
          the WeChat adapter's `disconnect()` cancels its `_msg_tasks`, and such a task can
          be awaiting `handle_message` -> `Gateway._on_inbound` -> `_dispatch_inbound` ->
          `deliver_to_session`, whose `finally` calls `mark_idle`.
        `Task.cancelling()` tells a `finally` reached by cancellation apart from an ordinary
        end, but not who cancelled, so both are treated alike: the resumes stay parked
        (`_kick_deferred_resumes` says what that costs)."""
        if self._closing:
            return "shutting down"
        try:
            task = asyncio.current_task()
        except RuntimeError:  # no running loop on this thread
            return None
        # `Task.cancelling()` only exists from Python 3.11, and pyproject still admits 3.10
        # (requires-python >=3.10). Called unconditionally, it raised AttributeError there,
        # which `mark_idle` logs as a failure to start the parked resumes — on every idle
        # transition, so they were never started at all. Without the method this code has
        # no way to tell a cancelled `finally` from an ordinary end: on such an interpreter
        # only `_closing` guards.
        cancelling = getattr(task, "cancelling", None)
        if cancelling is not None and cancelling():
            return "the turn that ended was cancelled"
        return None

    async def _session_still_exists(self, session_id: str) -> bool:
        """Whether `session_id` still has its store row (`delete_session` removes it).
        Read off the loop, like `ensure_engine`'s build. A read that fails says nothing
        either way, so it answers True and the resume goes on to meet whatever is wrong
        inside `_durable_resume`, which contains its own failures."""
        try:
            record = await asyncio.to_thread(self.session_store.load, session_id)
        except Exception:
            logger.exception("could not check whether session %s still exists", session_id)
            return True
        return record is not None

    def _repark(self, session_id: str, items: list[Any], why: str) -> None:
        """Put resumes a runner will not start back where `_kick_deferred_resumes` finds
        them, and say so in the log."""
        if not items:
            return
        parked = self._deferred_resumes.setdefault(session_id, {})
        for item in items:
            parked[item.id] = item
        self._log_parked_left(session_id, items, why)

    @staticmethod
    def _log_resume_cut_short(session_id: str, item: Any) -> None:
        logger.warning(
            "the parked resume %s of session %s was cancelled partway through; it may "
            "already have claimed the session and run its call, so it is not parked again",
            getattr(item, "id", "?"),
            session_id,
        )

    @staticmethod
    def _log_parked_left(session_id: str, items: Any, why: str) -> None:
        ids = ", ".join(str(getattr(item, "id", "?")) for item in items)
        logger.warning(
            "not starting the parked resume(s) %s of session %s (%s); left parked",
            ids,
            session_id,
            why,
        )

    # -- MCP --------------------------------------------------------------------
    async def prepare_mcp_tools(
        self, session_id: str, *, workspace: Optional[str] = None, agent: str = "code"
    ) -> list[Any]:
        """Connect enabled MCP servers (global + workspace) and return their tool callables.

        Called from the async WS handler before `get_engine`; no-op if the engine is already
        built (its MCP tools are attached). Servers that fail to connect are skipped.
        """
        if session_id in self._engines:
            return []
        from ..connectors.descriptors import get_descriptor
        from ..connectors.tool_defs import (
            approval_for_tool,
            mcp_tool_defs,
            tool_enabled,
        )

        from ..mcp import oauth as mcp_oauth

        ws = self.engine_workspace(session_id, workspace=workspace, agent=agent)
        loop = asyncio.get_running_loop()
        effective: Optional[set[str]] = None  # computed lazily, once
        out: list[Any] = []
        # Persona `mcp:` wiring (OPE-58 sibling stub): a persona that declares an `mcp:`
        # list SCOPES its sessions to those servers — the consent screen already presents
        # that list as what the persona uses, so honoring it keeps consent truthful. It
        # only ever shrinks: the user's enabled/configured/authed gates all still apply,
        # and a persona with no list changes nothing. Connector-backed servers keep their
        # own per-persona connector gating instead.
        persona_mcp = self.persona_mcp_scope(agent)
        for server in load_mcp_servers(
            ws,
            secrets=self.secrets,
            workspace_trusted=self._mcp_workspace_trusted(ws),
        ):
            if not server.enabled:
                continue
            if server.auth == "oauth" and not mcp_oauth.has_tokens(
                server.name, self.secrets
            ):
                # NEVER start an interactive OAuth flow from a turn: a token-less
                # server here would open a browser and block every session for the
                # full flow timeout (owner-hit 2026-07-20 — a failed one-click's
                # leftover config froze all new sessions). Flows start only from an
                # explicit connect in Settings/Connectors.
                continue
            descriptor = get_descriptor(server.name)
            backed = descriptor is not None and bool(descriptor.mcp_url)
            if backed:
                # Connector-backed server: obey the same gates as connector tools —
                # the session's effective connector set and the per-tool toggles.
                # The descriptor's PIN is authoritative over whatever the config
                # file says (drift can only ever shrink the surface).
                if effective is None:
                    effective = self.effective_connectors(session_id, agent)
                if server.name not in effective:
                    continue
                prefix = f"mcp__{server.name}__"
                server.include_tools = [
                    t.name.removeprefix(prefix)
                    for t in mcp_tool_defs(server.name)
                    if tool_enabled(self.secrets, server.name, t.name)
                ]
            elif persona_mcp is not None and server.name not in persona_mcp:
                # Raw servers outside the persona's declared scope stay off its sessions.
                continue
            try:
                conn = await self.mcp.ensure(server)
                self._mcp_errors.pop(server.name, None)
                # Recovery resets the notice dedupe: if this server breaks again
                # later, the next session gets a fresh transcript notice.
                self._clear_mcp_notified(server.name)
            except Exception as exc:
                if mcp_oauth.is_auth_required(exc):
                    # Stored tokens no longer refresh (vendor rotated/expired
                    # them) — the non-interactive connect refused to open a
                    # browser. Record it so the MCP page shows WHY the server is
                    # dark; the session just runs without its tools.
                    self._mcp_errors[server.name] = (
                        "sign-in required — reconnect this server from its page"
                    )
                    logger.info(
                        "mcp %s needs re-auth; skipped for this session", server.name
                    )
                else:
                    # Bad command / crashed child / unreachable url — the session
                    # still runs without the tools, but the failure must not be
                    # silent (three-for-three silent failures in the 2026-08-20
                    # drill): record it for the MCP page and the session notice.
                    msg = str(exc) or exc.__class__.__name__
                    tail = self.mcp.last_stderr(server.name)
                    if tail:
                        msg = f"{msg} — {tail}"
                    self._mcp_errors[server.name] = msg[:500]
                    logger.warning(
                        "mcp %s failed to connect: %s", server.name, msg[:500]
                    )
                # Transcript notice on state CHANGE, not state (owner ruling
                # 2026-08-21): a continuously-broken server stamps only the first
                # session after it breaks (or breaks differently) — the Connectors
                # page carries the standing error. Personas that DECLARE the server
                # in their manifest keep the every-session notice: for them the
                # missing tools are material every time (the 2026-08-20 drill case).
                declared = persona_mcp is not None and server.name in persona_mcp
                if declared or self._should_notify_mcp_failure(
                    server.name, self._mcp_errors.get(server.name, "")
                ):
                    self._mcp_session_failures.setdefault(session_id, []).append(
                        server.name
                    )
                continue
            callables = build_callables(
                server,
                conn.tools,
                lambda tool, args, name=server.name: self.mcp.call(name, tool, args),
                loop,
                register_stop_hook=lambda hook, sid=session_id: (
                    self._register_engine_stop_hook(sid, hook)
                ),
            )
            if backed:
                # Per-tool approval from the pinned read/write classification
                # (server-level requires_approval is off for backed servers);
                # anything unclassified stays approval-gated — fail closed.
                for fn in callables:
                    fn.__aisuite_tool_metadata__.requires_approval = approval_for_tool(
                        fn.__aisuite_tool_metadata__.name, default=True
                    )
            out.extend(callables)
        return out

    def _register_engine_stop_hook(
        self, session_id: str, hook: Callable[[], None]
    ) -> Callable[[], None]:
        """Attach `hook` to this session's engine for as long as the returned detach is
        left uncalled; a no-op detach when there is no engine.

        Late-bound on purpose. MCP callables are built by `prepare_mcp_tools`, which runs
        BEFORE `get_engine` — there is no engine to close over yet. By the time a tool
        actually runs there always is one (a tool only runs inside a turn), so the lookup
        degrades to today's behaviour instead of failing the call. Same shape as the
        `explore` Stop relay's `_engine_box` in agent.py.
        """
        engine = self._engines.get(session_id)
        if engine is None:
            return lambda: None
        return engine.add_interrupt_hook(hook)

    def _should_notify_mcp_failure(self, name: str, error: str) -> bool:
        """True once per failure episode: the first session after `name` starts
        failing (or its error text changes) notices; unchanged-broken stays quiet.
        Persisted in prefs so an app relaunch doesn't re-stamp the same complaint.
        Compared on a NORMALIZED error: stderr often embeds per-process values
        (0x… object addresses, pids), which made "the same" failure look new on
        every relaunch and re-stamp every session (owner-hit 2026-08-21)."""
        stable = _stable_error(error)
        notified = self._prefs.setdefault("mcp_notified_errors", {})
        if notified.get(name) == stable:
            return False
        notified[name] = stable
        self._save_prefs()
        return True

    def _clear_mcp_notified(self, name: str) -> None:
        if self._prefs.get("mcp_notified_errors", {}).pop(name, None) is not None:
            self._save_prefs()

    def pop_mcp_failures(self, session_id: str) -> list[tuple[str, Optional[str]]]:
        """Drain (name, error) for servers that failed while preparing this session's
        tools — consumed once by the WS handler to append a transcript notice."""
        names = self._mcp_session_failures.pop(session_id, [])
        return [(n, self._mcp_errors.get(n)) for n in names]

    def list_mcp(self) -> list[dict[str, Any]]:
        """Servers from the global config + connection status (does not connect)."""
        from ..mcp import oauth as mcp_oauth

        from ..connectors.descriptors import get_descriptor

        try:
            configured = read_global()
        except MCPConfigError as exc:
            # Display-only, and the GUI polls this every few seconds — a corrupt file
            # must not turn the whole MCP tab into a 500 loop. Degrades to "no rows"
            # (what it already did before the read learned to fail loudly), but logs
            # it. The mutators refuse to write in this state, so an empty tab here can
            # no longer lead to the user's servers being overwritten.
            logger.warning("list_mcp: %s", exc)
            return []

        out = []
        for name, raw in configured.items():
            d = get_descriptor(name)
            if d is not None and d.mcp_url:
                # Connector-backed server: surfaced on the Connectors page (its
                # connect/disconnect lifecycle lives there), not in the MCP tab.
                continue
            connected = name in self.mcp._conns
            is_oauth = str(raw.get("auth", "")).lower() == "oauth"
            if connected:
                status = "connected"
            elif not raw.get("enabled", True):
                status = "disabled"
            elif name in self._mcp_authorizing:
                status = "authorizing"
            elif is_oauth and not mcp_oauth.has_tokens(name, self.secrets):
                status = "needs_auth"
            elif name in self._mcp_errors and not is_oauth:
                # Startup/connection failure (stdio crash, unreachable url) — the
                # drill class. OAuth servers keep their softer statuses: acquiring
                # tokens supersedes a stale sign-in error (the GUI still prints
                # last_error under the row either way).
                status = "error"
            else:
                status = "configured"
            out.append(
                {
                    "name": name,
                    "enabled": bool(raw.get("enabled", True)),
                    "transport": (
                        "http"
                        if (
                            raw.get("url")
                            or str(raw.get("type", "")).lower()
                            in {"http", "sse", "streamable-http"}
                        )
                        else "stdio"
                    ),
                    "requires_approval": bool(raw.get("requires_approval", True)),
                    "auth": "oauth" if is_oauth else None,
                    "status": status,
                    "auth_hint": name in self._mcp_auth_hints,
                    "last_test_at": self._prefs.get("mcp_last_test", {}).get(name),
                    "last_error": self._mcp_errors.get(name),
                    "tool_count": (
                        len(self.mcp._conns[name].tools) if connected else None
                    ),
                    "config": _redact(raw),
                }
            )
        return out

    def begin_mcp_connect(self, name: str) -> None:
        """Flag `authorizing` BEFORE the background connect task starts. The GUI's
        fast poll keys off this status; the first refresh used to outpace the task,
        so a failing Test showed nothing until the lazy 5s tick (owner-hit
        2026-08-21 — the button looked dead). Known names only: `connect_mcp`
        clears the flag on every exit path, match or not, but a name with no server
        behind it has no row for the status to show on."""
        try:
            known = read_global()
        except MCPConfigError as exc:
            # Unreadable config: whether `name` is known can't be told, so flag nothing.
            # What follows, stated plainly: `connect_mcp` runs next, its
            # `load_mcp_servers` skips the unreadable file (logging it), matches no
            # server, and returns "unknown MCP server" WITHOUT writing `_mcp_errors` —
            # and the route discards that result (spawn_background). So nothing from
            # this path reaches the UI; these log lines are the only record. Surfacing
            # an unreadable config in the MCP list is a known gap, tracked separately.
            logger.warning("begin_mcp_connect %s: %s", name, exc)
            return
        if name in known:
            self._mcp_authorizing.add(name)

    async def connect_mcp(self, name: str) -> dict[str, Any]:
        """Connect one server NOW — for OAuth servers this may open the browser and wait
        for the loopback callback, so callers run it as a background task and watch
        list_mcp for the status flip."""
        from ..mcp import oauth as mcp_oauth

        try:
            # Loading config (incl. `${VAR}` resolution) and the workspace-trust check
            # both run before any server is even matched — a failure here used to
            # escape this coroutine outright (it runs fire-and-forget via
            # spawn_background), leaving `name` stuck in `_mcp_authorizing` forever
            # (the GUI's /v1/mcp poll would show it "authorizing" with no error) and
            # nothing recorded in `_mcp_errors`. Report it through the exact same
            # channel the per-server `except` below already uses.
            servers = load_mcp_servers(
                self.default_workspace,
                secrets=self.secrets,
                workspace_trusted=self._mcp_workspace_trusted(self.default_workspace),
            )
        except Exception as exc:
            msg = str(exc) or exc.__class__.__name__
            self._mcp_errors[name] = msg[:500]
            logger.warning(
                "mcp %s: failed to load server config: %s", name, msg[:500], exc_info=True
            )
            self._mcp_authorizing.discard(name)
            return {"ok": False, "error": self._mcp_errors[name]}

        for server in servers:
            if server.name != name:
                continue
            self._mcp_authorizing.add(name)
            self._mcp_errors.pop(name, None)
            self._mcp_auth_hints.discard(name)
            try:
                # The ONE place a browser sign-in may start: an explicit connect.
                # verify (not ensure): an already-live server gets a real round-trip
                # and a refreshed tool list instead of a cached yes.
                conn = await self.mcp.verify(server, interactive=True)
                # The Connectors row says "Ready · tested ⟨when⟩" — the claim must
                # survive an app restart, so it lives in prefs, not memory.
                self._prefs.setdefault("mcp_last_test", {})[name] = int(time.time())
                self._save_prefs()
                self._clear_mcp_notified(name)
                return {"ok": True, "tools": len(conn.tools)}
            except Exception as exc:
                if (
                    server.transport == "http"
                    and server.auth != "oauth"
                    and mcp_oauth.is_http_auth_error(exc)
                ):
                    # Anonymous probe of a guarded server (the add-by-URL flow):
                    # the answer is sign-in, not a raw 401 dump.
                    self._mcp_auth_hints.add(name)
                    msg = "authentication required — sign in to connect"
                else:
                    msg = str(exc) or exc.__class__.__name__
                    tail = self.mcp.last_stderr(name)
                    if tail:
                        msg = f"{msg} — {tail}"
                self._mcp_errors[name] = msg[:500]
                return {"ok": False, "error": self._mcp_errors[name]}
            finally:
                self._mcp_authorizing.discard(name)
        self._mcp_authorizing.discard(name)  # begin_mcp_connect flagged a name we never matched
        return {"ok": False, "error": f"unknown MCP server: {name}"}

    async def mcp_connect_connector(self, name: str) -> dict[str, Any]:
        """One-click connect for an MCP-BACKED connector (descriptor.mcp_url): seed
        the global server entry pinned to the curated allowlist, run the browser
        OAuth flow, and mark the connector profile `mode: "mcp"` on success.

        Any failure past the seed write — from `connect_mcp` itself, from writing the
        connector profile, or from the ordinary "connect failed" cleanup below — undoes
        the seed write: restores whatever `mcp.json` entry was there before this call
        (or removes it if there was none). `list_mcp` skips connector-backed servers
        entirely, so a half-seeded entry would be invisible on the MCP page yet still
        live for every agent session. Restoring rather than always deleting matters
        because this same function also runs when the server is ALREADY connected (a
        user re-clicking Connect): unconditionally deleting on a later failure would
        silently disconnect a server that was working fine before this attempt. The one
        accepted cost: if the MCP connection itself actually succeeded and only the
        profile write after it failed, the rollback still undoes it — retrying means
        redoing the OAuth round-trip. Every cleanup here is best-effort and must never
        mask the real failure reason."""
        from ..connectors.descriptors import get_descriptor
        from ..connectors.tool_defs import mcp_pinned_tools

        d = get_descriptor(name)
        if d is None or not d.mcp_url:
            return {"ok": False, "error": f"{name} has no MCP connect path"}

        seeded = False
        prev_config: Optional[dict[str, Any]] = None

        def _undo_seed() -> None:
            # Restores the pre-call state rather than assuming "seeded → delete": this
            # function also seeds over an ALREADY-connected server's entry (a re-click),
            # and that one must survive a failed retry.
            if prev_config is None:
                delete_global_server(name)
            else:
                put_global_server(name, prev_config)

        try:
            # Snapshotted INSIDE the try: `read_global` RAISES on a corrupt or
            # unreadable file rather than answering `{}`, so a read failure here lands
            # in the `except` below and is reported like any other failure, with
            # `seeded` still False so no cleanup is attempted — nothing was written
            # yet. That distinction is what keeps the seed below from rewriting
            # `mcp.json` from an empty base and dropping every other server.
            prev_config = read_global().get(name)
            put_global_server(
                name,
                {
                    "url": d.mcp_url,
                    "auth": "oauth",
                    # Server-level approval off: writes gate per-tool via the pinned
                    # read/write classification (prepare_mcp_tools); unknown vendor
                    # tools never load at all (include_tools).
                    "requires_approval": False,
                    "include_tools": mcp_pinned_tools(name),
                    "enabled": True,
                },
            )
            seeded = True
            result = await self.connect_mcp(name)
            if result.get("ok"):
                profile = self.secrets.get(f"{name}:default") or {}
                self.secrets.put(
                    f"{name}:default", {**profile, "mode": "mcp", "enabled": True}
                )
            else:
                # A failed connect must take its seeded config with it — restore
                # whatever was there before (or remove it if there was nothing): the
                # owner-hit asana leftover, 2026-07-20, generalized to re-connects.
                try:
                    _undo_seed()
                except Exception:
                    # This cleanup's own failure must not cost us the real connect
                    # failure reason already sitting in `result` — log it separately
                    # and still return `result` unchanged below.
                    logger.warning(
                        "mcp_connect_connector %s: cleanup after failed connect raised",
                        name,
                        exc_info=True,
                    )
            return result
        except Exception as exc:
            msg = str(exc) or exc.__class__.__name__
            logger.warning(
                "mcp_connect_connector %s failed: %s", name, msg[:500], exc_info=True
            )
            # An unreadable `mcp.json` answers with its stable code and a path-free
            # message; the `str(exc)` that names the file stays in the log line above.
            # Defense in depth only: the route runs this through spawn_background and
            # discards the result, so today nothing here reaches a UI either way.
            refused = (
                {"ok": False, "code": exc.code, "error": exc.user_message}
                if isinstance(exc, MCPConfigError)
                else None
            )
            if seeded:
                try:
                    _undo_seed()
                except Exception:
                    # Best-effort: a rollback that itself fails must not shadow the
                    # original failure above — it only gets its own log line.
                    logger.warning(
                        "mcp_connect_connector %s: rollback cleanup failed",
                        name,
                        exc_info=True,
                    )
            return refused or {"ok": False, "error": msg[:500]}

    async def signout_mcp(self, name: str) -> dict[str, Any]:
        """Drop the live connection (if any) and forget the stored OAuth tokens."""
        from ..mcp import oauth as mcp_oauth

        conn = self.mcp._conns.get(name)
        if conn is not None:
            conn.shutdown.set()
        self._mcp_errors.pop(name, None)
        removed = mcp_oauth.sign_out(name, self.secrets)
        return {"ok": True, "had_tokens": removed}

    def _mcp_config_refused(
        self, name: str, where: str, exc: MCPConfigError
    ) -> dict[str, Any]:
        """One shape for "the config file is unreadable, so nothing was written".

        Every mutator below rewrites the whole `mcp.json`, so an unreadable file is
        refused rather than written over from an empty base (mcp/config.py). The user
        has to hear WHY — it is the one thing they can go and fix — so the payload
        carries the stable `code` the GUI translates on, plus a path-free English
        `error` for other clients. `str(exc)`, which names the file, goes to the log.
        """
        logger.warning("%s %s: %s", where, name, exc)
        return {"ok": False, "name": name, "code": exc.code, "error": exc.user_message}

    def add_mcp(self, name: str, config: dict[str, Any]) -> dict[str, Any]:
        try:
            put_global_server(name, config)
        except MCPConfigError as exc:
            return self._mcp_config_refused(name, "add_mcp", exc)
        return {"ok": True, "name": name}

    def patch_mcp(self, name: str, changes: dict[str, Any]) -> dict[str, Any]:
        try:
            ok = patch_global_server(name, changes)
        except MCPConfigError as exc:
            return self._mcp_config_refused(name, "patch_mcp", exc)
        return {"ok": ok, "name": name}

    def delete_mcp(self, name: str) -> dict[str, Any]:
        try:
            ok = delete_global_server(name)
        except MCPConfigError as exc:
            # Unreadable is NOT absent: the server may well still be in the file, and
            # this delete would have to rewrite it. Still a refusal.
            return self._mcp_config_refused(name, "delete_mcp", exc)
        if not ok:
            # Idempotent: the user asked for this server to be gone, and it is — a
            # second click, a stale page, an entry hand-removed from `mcp.json`. That is
            # not a failure, and answering `ok: false` put a "couldn't save" error on
            # the detail page instead of leaving it. `existed` keeps the distinction for
            # any caller that cares. The purge below stays gated on an actual removal.
            return {"ok": True, "name": name, "existed": False}
        # A later re-add under the same name starts clean, not pre-failed —
        # and not pre-trusted (the old entry's test says nothing about the new).
        self._mcp_errors.pop(name, None)
        self._mcp_auth_hints.discard(name)
        if self._prefs.get("mcp_last_test", {}).pop(name, None) is not None:
            self._save_prefs()
        self._clear_mcp_notified(name)
        # Removing a server must not leave its connection running until the next
        # restart, nor its OAuth tokens + DCR registration in the secret store —
        # "Remove" is the user saying this server is GONE (owner review 2026-08-21).
        # The route runs in a threadpool; the shutdown event belongs to the loop.
        conn = self.mcp._conns.get(name)
        if conn is not None:
            if self._loop is not None:
                self._loop.call_soon_threadsafe(conn.shutdown.set)
            else:
                conn.shutdown.set()
        from ..mcp import oauth as mcp_oauth

        mcp_oauth.sign_out(name, self.secrets)
        return {"ok": True, "name": name, "existed": True}

    async def mcp_tools(self, name: str) -> dict[str, Any]:
        """Connect one server and list its tools (name + description)."""
        for server in load_mcp_servers(
            self.default_workspace,
            secrets=self.secrets,
            workspace_trusted=self._mcp_workspace_trusted(self.default_workspace),
        ):
            if server.name == name:
                try:
                    conn = await self.mcp.ensure(server)
                except Exception as exc:
                    return {"name": name, "ok": False, "error": str(exc), "tools": []}
                return {
                    "name": name,
                    "ok": True,
                    "tools": [
                        {"name": t.name, "description": getattr(t, "description", "")}
                        for t in conn.tools
                    ],
                }
        return {"name": name, "ok": False, "error": "unknown server", "tools": []}

    async def reload_mcp(self) -> dict[str, Any]:
        """Drop live MCP connections so new sessions reconnect with fresh config."""
        await self.mcp.aclose()
        return {"ok": True}

    # -- connectors -------------------------------------------------------------
    def list_connectors(self) -> list[dict[str, Any]]:
        # Enrich two-way connectors with the live gateway's recently-seen senders, so the Connectors
        # tab can manage the allow-list inline (each recent sender flagged authorized or not).
        connectors = connector_list(self.secrets)
        for c in connectors:
            if not (c.get("two_way") and c.get("connected")):
                continue
            allowed = set(c.get("allowed_users") or [])
            # Per-workspace allow-lists (managed relay) — a sender is judged against
            # ITS workspace's list; the flat list only governs team-less (socket) events.
            team_allowed = {
                w["team_id"]: set(w.get("allowed_users") or [])
                for w in (c.get("workspaces") or [])
            }
            recent = self.gateway.recent_senders(c["name"]) if self.gateway else []
            for r in recent:
                team = r.get("team_id")
                pool = team_allowed.get(team, set()) if team else allowed
                r["authorized"] = r.get("user_id") in pool
                # Backfill from the people directory (an event may predate name scopes).
                r["user_name"] = r.get("user_name") or self._people.get(
                    f"{c['name']}:{r.get('user_id')}"
                )
            c["recent"] = recent
            # Parked unauthorized messages (§19) — the connector page resolves them inline.
            c["unauthorized"] = self.parked.list(c["name"])
            # Allow-list display names from the people directory (ids stay the source of truth).
            c["allowed_user_names"] = {
                u: self._people.get(f"{c['name']}:{u}")
                for u in (c.get("allowed_users") or [])
            }
            c["approval_owner_names"] = {
                u: self._people.get(f"{c['name']}:{u}")
                for u in (c.get("approval_owner_ids") or [])
            }
            for w in c.get("workspaces") or []:
                w["allowed_user_names"] = {
                    u: self._people.get(f"{c['name']}:{u}")
                    for u in (w.get("allowed_users") or [])
                }
                w["approval_owner_names"] = {
                    u: self._people.get(f"{c['name']}:{u}")
                    for u in (w.get("approval_owner_ids") or [])
                }
        return connectors

    def connect_connector(
        self, name: str, fields: dict[str, Any], *, acknowledged: bool = False
    ) -> dict[str, Any]:
        # validates the token by a live API call (sync httpx) — run off the event loop
        return connect_connector(self.secrets, name, fields, acknowledged=acknowledged)

    def set_experimental_connectors(self, value: bool) -> dict[str, Any]:
        return set_experimental_enabled(self.secrets, value)

    def disconnect_connector(self, name: str) -> dict[str, Any]:
        # MCP-backed profile: drop the live server connection before the tokens go.
        conn = self.mcp._conns.get(name)
        if conn is not None:
            conn.shutdown.set()
        return disconnect_connector(self.secrets, name)

    def update_connector_tools(
        self, name: str, enabled: dict[str, Any]
    ) -> dict[str, Any]:
        return update_connector_tools(self.secrets, name, enabled)

    async def weixin_qr_start(self) -> dict[str, Any]:
        """Begin (or restart) the Weixin QR login flow as a background task —
        scanning + phone confirm can take minutes, so the GUI polls
        `weixin_qr_status` until "confirmed" or "failed". On success the fresh
        credentials land in the `weixin:default` profile (allow-list preserved,
        `bot_token` key deliberate: load_settings/_resolve_token read it as-is),
        the runtime state file is written for the stateless sender, and the
        gateway hot-reloads — exactly like a manual connect."""
        from ..connectors.weixin_login import QrLoginState, qr_login_flow

        if self._weixin_qr_task is not None and not self._weixin_qr_task.done():
            if self._weixin_qr_committing:
                # The phone already confirmed and the commit (profile write +
                # gateway reload) is in flight. Cancelling it mid-refresh_gateway
                # would tear down every adapter and never rebuild — let it finish;
                # the GUI poll sees "confirmed" momentarily. (Trigger is ordinary:
                # the QR pane re-fires on every modal mount.)
                return {"ok": True, "started": True}
            self._weixin_qr_task.cancel()
        self._weixin_qr = QrLoginState()

        def _on_state(st: QrLoginState) -> None:
            self._weixin_qr = st

        async def _commit(creds: dict[str, Any]) -> None:
            existing = self.secrets.get("weixin:default") or {}
            # Scanning IS the answer to "who is connecting": the QR status hands back
            # the scanner's own WeChat id, so allow-list them here. Without it the
            # owner's very first DM to their own bot parked with no reply and no
            # obvious cause — the exact failure Slack's managed install fixes by
            # pre-adding the installer (setup.py). Everyone else still gets gated.
            allowed = list(existing.get("allowed_users") or [])
            scanner = str(creds.get("user_id") or "").strip()
            if scanner and scanner not in allowed:
                allowed.append(scanner)
            self.secrets.put(
                "weixin:default",
                {
                    "type": "token",
                    "enabled": True,
                    "bot_token": creds["token"],
                    "account_id": creds["account_id"],
                    "base_url": creds["base_url"],
                    "user_id": scanner,
                    "account": creds["account_id"],
                    "allowed_users": allowed,
                },
            )
            from ..connectors.weixin_state import WeixinState

            WeixinState().save_runtime(creds["account_id"], creds["base_url"])
            await self.refresh_gateway()
            # Only now flip to confirmed — the GUI's onConnected re-reads the
            # connector list, which must already show the card as connected.
            cur = self._weixin_qr
            if cur is not None:
                cur.state = "confirmed"
                cur.account = creds["account_id"]
            # Self-identification: every QR login mints a look-alike bot chat in
            # the scanner's WeChat (other agent stacks — e.g. a hermes install —
            # create identical-looking ones), so greet the scanner immediately:
            # the conversation is labeled smjworker from its first message.
            # Best-effort — a tokenless send to a fresh peer may be refused.
            scanner = str(creds.get("user_id") or "")
            if scanner:
                from ..connectors.senders import _send_weixin

                def _greet() -> None:
                    try:
                        result = _send_weixin(
                            creds["token"],
                            scanner,
                            "smjworker 已连接这个微信通道（bot："
                            + creds["account_id"]
                            + "）。在这个会话里发消息，就是发给 smjworker。",
                        )
                        if not result.ok:
                            logger.info(
                                "weixin connect greeting not delivered: %s",
                                result.error,
                            )
                    except Exception:
                        logger.debug(
                            "weixin connect greeting failed", exc_info=True
                        )

                asyncio.get_running_loop().run_in_executor(None, _greet)

        async def _commit_or_report(creds: dict[str, Any]) -> None:
            # Nobody awaits the login task — the QR pane polls `weixin_qr_status` — so the
            # polled state is the only way a commit failure can reach the user; left to
            # escape, it parked the pane on "confirm on your phone" for good. Caught HERE,
            # inside the shield: if `_run` were cancelled mid-commit, asyncio would mark the
            # shielded failure retrieved without logging it anywhere.
            try:
                await _commit(creds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("weixin QR login: saving the confirmed login failed")
                cur = self._weixin_qr
                if cur is not None:
                    cur.state = "failed"
                    cur.error = str(exc) or exc.__class__.__name__

        async def _run() -> None:
            try:
                creds = await qr_login_flow(on_state=_on_state)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                cur = self._weixin_qr
                if cur is not None:
                    cur.state = "failed"
                    cur.error = str(exc)
                return
            if not creds:
                return  # the flow flagged failed/timeout on the state already
            # Shielded: a stray cancellation must not abort refresh_gateway
            # halfway (stop_gateway done, rebuild never runs → every messaging
            # listener silently offline until restart).
            self._weixin_qr_committing = True
            try:
                await asyncio.shield(_commit_or_report(creds))
            finally:
                self._weixin_qr_committing = False

        # Retained like every other background flow started from a REST route (the
        # attribute alone is dropped the moment a restarted login replaces it).
        self._weixin_qr_task = self.spawn_background(_run())
        return {"ok": True, "started": True}

    def weixin_qr_status(self) -> dict[str, Any]:
        """Snapshot of the QR login session for the GUI's 1 s poll ("idle" before
        any login was started this run)."""
        st = self._weixin_qr
        if st is None:
            return {
                "state": "idle",
                "qr": None,
                "error": None,
                "account": None,
                "refreshes": 0,
            }
        return {
            "state": st.state,
            "qr": st.qr_data_uri,
            "error": st.error,
            "account": st.account,
            "refreshes": st.refreshes,
        }

    def list_audit(
        self,
        *,
        limit: int = 100,
        session_id: Optional[str] = None,
        connector: Optional[str] = None,
        tool: Optional[str] = None,
        call_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        return self.audit_store.list(
            limit=limit, session_id=session_id, connector=connector, tool=tool, call_id=call_id
        )

    def browser_state(self) -> dict[str, Any]:
        return browser_state()

    def browser_screenshot(self) -> dict[str, Any]:
        return browser_take_screenshot()

    def browser_close(self) -> dict[str, Any]:
        return browser_close_session()

    # ------------------------------------------------------------- agent teams (OPE-96)

    # ------------------------------------------------- project identity (pass 20)

    def _memory_key_for(self, record, ws: Optional[str]) -> Optional[str]:
        """Binding > project_id > git > path, with the one-time path→git re-key on the way."""
        binding = ((record.bindings if record else {}) or {}).get("memory")
        if not binding and record and getattr(record, "project_id", None):
            proj = self.session_store.projects().get(record.project_id)
            if proj is not None:
                return proj.project_key
        return resolve_memory_key(
            ws,
            binding=binding,
            names=self.session_store.names(),
            memory_store=self.memory_store,
        )

    def _space_for(self, record, ws: Optional[str]) -> Optional[str]:
        """Board-space twin of _memory_key_for — same ladder, board collision rule."""
        binding = ((record.bindings if record else {}) or {}).get("board")
        if not binding and record and getattr(record, "project_id", None):
            proj = self.session_store.projects().get(record.project_id)
            if proj is not None:
                return proj.project_key
        return resolve_board_space(
            ws,
            binding=binding,
            names=self.session_store.names(),
            team_store=self.team_store,
        )

    def _board_space(self, session_id: str) -> Optional[str]:
        record = self.session_store.load(session_id)
        workspace = (record.workspace if record else None) or self.default_workspace
        return self._space_for(record, workspace) if workspace else None

    def _user_actor(self) -> TeamActor:
        return TeamActor(id="user", role=TeamRole.USER)

    def board_attachment(self, session_id: str, stored: str) -> tuple[bytes, str]:
        """Read an attachment referenced by the session's board as the user."""
        space = self._board_space(session_id)
        if space is None:
            raise TeamsBoardError("attachment not found")
        self.team_store.require_attachment_access(
            space, self._user_actor(), stored
        )
        path = self.attachment_store.path_for(stored)
        return path.read_bytes(), self.attachment_store.mime_for(stored)

    def board_item_detail(self, session_id: str, item_id: int) -> dict[str, Any]:
        """One item in full, with its TIMELINE — creations, assignments,
        transitions, and comments merged chronologically (the detail pane renders
        the item's whole story; the store is an event log, so this is just its
        honest projection). Acts as the user."""
        space = self._board_space(session_id)
        if space is None:
            return {"error": "no board for this session"}
        try:
            item = self.team_store.get_item(
                space, int(item_id), actor=self._user_actor()
            )
        except TeamsBoardError as error:
            return {"error": str(error)}
        timeline: list[dict[str, Any]] = []
        for event in self.team_store.events(space, item_id=int(item_id)):
            payload = event.get("payload") or {}
            row: dict[str, Any] = {
                "seq": event["seq"],
                "ts": event["ts"],
                "actor": event["actor"],
            }
            if event["kind"] == "item_created":
                row["kind"] = "created"
            elif event["kind"] == "item_assigned":
                row["kind"] = "claimed" if payload.get("claimed") else "assigned"
                row["assignee"] = payload.get("assignee") or ""
            elif event["kind"] == "item_transitioned":
                row["kind"] = "moved"
                row["to"] = payload.get("to") or ""
                if payload.get("comment"):
                    row["body"] = payload["comment"]
                if payload.get("refs"):
                    row["refs"] = payload["refs"]
            elif event["kind"] == "item_commented":
                row["kind"] = "comment"
                row["body"] = payload.get("body") or ""
                if payload.get("refs"):
                    row["refs"] = payload["refs"]
            else:
                continue
            timeline.append(row)
        item["timeline"] = timeline
        return item

    def board_comment(self, session_id: str, item_id: int, body: str) -> dict[str, Any]:
        """A pure note from the user on an item — never changes state (owner
        doctrine 2026-08-17); the assignee hears it through its feed."""
        space = self._board_space(session_id)
        if space is None:
            return {"error": "no board for this session"}
        try:
            event = self.team_store.comment(
                space, self._user_actor(), int(item_id), body
            )
        except (TeamsBoardError, ValueError) as error:
            return {"error": str(error)}
        self.kick_team_tick()  # the assignee's feed has news
        return {"ok": True, "seq": event["seq"]}

    def session_board(self, session_id: str) -> dict[str, Any]:
        """The session's board: items grouped by the workspace-keyed space. Empty
        (space=None) when the workspace has no items — the rail hides itself."""
        space = self._board_space(session_id)
        if space is None:
            return {"space": None, "name": "", "items": []}
        items = self.team_store.list_items(space, self._user_actor())
        if not items:
            return {"space": None, "name": "", "items": []}
        # Blocked rows carry the blocker as a plain fact ("blocked: need tfvars") —
        # the latest blocked-transition comment, resolved here so the list stays
        # one round-trip.
        for item in items:
            if item["state"] != "blocked":
                continue
            for event in reversed(
                self.team_store.events(space, item_id=item["id"])
            ):
                payload = event.get("payload") or {}
                if event["kind"] == "item_transitioned" and payload.get("to") == "blocked":
                    if payload.get("comment"):
                        item["blocker"] = self._clamp(payload["comment"], 120)
                    break
        return {"space": space, "name": Path(space).name, "items": items}

    def board_transition(
        self, session_id: str, item: int, to: str, comment: str = ""
    ) -> dict[str, Any]:
        space = self._board_space(session_id)
        if space is None:
            return {"error": "this session has no board"}
        try:
            return self.team_store.transition(
                space, self._user_actor(), int(item), to, comment=comment
            )
        except (TeamsBoardError, ValueError) as error:
            return {"error": str(error)}

    def board_create_items(
        self, session_id: str, items: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """The decomposition gate's approved action: create the proposed items as
        the LEAD (its identity is the creator; the user's approval is the gate that
        let this run). Validates everything up front so a bad batch creates nothing."""
        record = self.session_store.load(session_id)
        if record is None or not record.workspace:
            return {"approved": False, "error": "the session has no workspace"}
        space = self._space_for(record, record.workspace)
        actor = TeamActor(
            id=f"{record.agent}:{session_id[:8]}",
            role=TeamRole.LEAD,
            persona=record.agent,
            session_id=session_id,
        )
        for entry in items:
            if not str((entry or {}).get("title", "")).strip() or not str(
                (entry or {}).get("criteria", "")
            ).strip():
                return {
                    "approved": False,
                    "error": "every item needs a title and acceptance criteria",
                }
        created = []
        for entry in items:
            item = self.team_store.create_item(
                space,
                actor,
                title=str(entry["title"]),
                criteria=str(entry["criteria"]),
                description=str(entry.get("description", "")),
                case=str(entry.get("case", "")) or None,
            )
            created.append({"id": item["id"], "title": item["title"]})
        return {
            "approved": True,
            "items": created,
            "note": "items created on the board — staff and assign to start work",
        }

    def team_chat(self, team_id: str, *, mark_read: bool = True) -> dict[str, Any]:
        """The chat view's payload. Viewing IS reading for the user: the badge
        cursor advances on fetch."""
        team = self.teams.get(team_id)
        if team is None or not team.chat_enabled or not team.chat_group:
            return {"enabled": False, "messages": [], "members": []}
        group = self.chat_store.get_group(team.chat_group) or {"members": []}
        messages = self.chat_store.messages(team.chat_group)
        if mark_read and messages:
            self.chat_store.consume(team.chat_group, "user", messages[-1]["seq"])
        return {
            "enabled": True,
            "team_id": team_id,
            "members": group["members"],
            "messages": messages,
        }

    def post_team_chat(self, team_id: str, text: str) -> dict[str, Any]:
        team = self.teams.get(team_id)
        if team is None or not team.chat_enabled or not team.chat_group:
            return {"error": "chat is not enabled for this team"}
        try:
            message = self.chat_store.post(
                team.chat_group, "user", text, author_role="user"
            )
        except (TeamsBoardError, ValueError) as error:
            return {"error": str(error)}
        # A user post wakes every member — kick the drain rather than waiting a tick.
        if self._loop is not None:
            asyncio.run_coroutine_threadsafe(self.team_tick(), self._loop)
        return message

    def journal_overview(self) -> list[dict[str, Any]]:
        return self.journal_store.overview(self._user_actor())

    TEAM_WAKE_CAP_PER_HOUR = 60  # budget gate at the wake gate: silent server cap

    def _team_tools_for(
        self, session_id: str, agent: Any, record: Any, ws: Optional[str]
    ) -> list[Any]:
        """Board/journal verbs, gated by the persona `team:` trait. Leads get the
        coordination set (+ steer); workers get the worker set bound to their roster
        actor id. OPENWORKER_TEAM_BOARD=1 keeps the phase-1 any-session-as-lead dev
        mode."""
        role = getattr(agent, "team", None)
        if role is None and ws and os.environ.get("OPENWORKER_TEAM_BOARD") == "1":
            role = "lead"
        if role is None or not ws:
            return []
        space = self._space_for(record, ws)
        if role == "worker":
            info = (record.team if record is not None else {}) or {}
            actor = TeamActor(
                id=str(info.get("actor") or f"{agent.name}:{session_id[:8]}"),
                role=TeamRole.WORKER,
                persona=agent.name,
                session_id=session_id,
            )
            space = str(info.get("space") or space)
        else:
            actor = TeamActor(
                id=f"{agent.name}:{session_id[:8]}",
                role=TeamRole.LEAD,
                persona=agent.name,
                session_id=session_id,
            )
        tools = board_tools(
            self.team_store,
            space=space,
            actor=actor,
            attachments=self.attachment_store,
            # Resolve live grants at call time, including scratch and directories
            # added or revoked since this engine was built. No engine => no access.
            roots=lambda: getattr(self._engines.get(session_id), "roots", []),
        ) + journal_tools(
            self.journal_store, actor=actor, space=space
        )
        if role == "lead":
            tools.append(self._steer_tool(session_id))
            tools.append(self._team_options_tool())
        # post_chat registers for every team persona; it resolves the group at call
        # time (the team may not exist yet at engine build) and fails gracefully
        # when chat is off.
        tools.append(self._post_chat_tool(session_id, role))
        return tools

    def _post_chat_tool(self, session_id: str, role: str) -> Any:
        import aisuite as ai

        manager = self

        def post_chat(text: str, record_on_item: Optional[int] = None) -> dict:
            """Post to # team chat. Mention teammates with @name to reach them —
            only mentioned members are woken (the user always sees it). Chat is for
            questions and consensus; status lives on the board. If your message
            answers something that matters, pass record_on_item to also record it
            as a comment on that work item."""
            team, handle, actor = manager._chat_identity(session_id, role)
            if team is None:
                return {"error": "this session is not part of a team"}
            if not team.chat_enabled or not team.chat_group:
                return {"error": "team chat is not enabled for this team"}
            try:
                message = manager.chat_store.post(
                    team.chat_group, handle, text, author_role=role
                )
            except (TeamsBoardError, ValueError) as error:
                return {"error": str(error)}
            result: dict[str, Any] = {
                "ok": True,
                "mentioned": message["mentions"],
            }
            if record_on_item is not None and actor is not None:
                try:
                    manager.team_store.comment(
                        team.space, actor, int(record_on_item), text
                    )
                    result["recorded_on"] = int(record_on_item)
                except (TeamsBoardError, ValueError) as error:
                    result["record_error"] = str(error)
            return result

        return ai.tool(
            post_chat,
            metadata=ai.ToolMetadata(
                category="team", risk_level="low", capabilities=["team"]
            ),
        )

    def _chat_identity(self, session_id: str, role: str):
        """(team, chat handle, board actor) for a team session — the lead's chat
        handle is "lead"; a worker's handle IS its board actor (the callname)."""
        if role == "lead":
            team = self.teams.for_lead_session(session_id)
            if team is None:
                return None, "", None
            record = self.session_store.load(session_id)
            actor = TeamActor(
                id=team.lead_actor,
                role=TeamRole.LEAD,
                persona=record.agent if record else "",
                session_id=session_id,
            )
            return team, "lead", actor
        found = self.teams.for_worker_session(session_id)
        if found is None:
            return None, "", None
        team, worker = found
        actor = TeamActor(
            id=worker.actor,
            role=TeamRole.WORKER,
            persona=worker.persona,
            session_id=session_id,
        )
        return team, worker.actor, actor

    def _team_options_tool(self) -> Any:
        """Registry-injected staffing knowledge: the lead's options come from the
        persona registry at call time — installing a worker coworker automatically
        widens what a lead can propose; nothing is hardcoded. Solo personas never
        appear (fail closed at the source AND at create_team)."""
        import aisuite as ai

        manager = self

        def team_options() -> dict:
            """List the worker coworkers available for staffing (call before
            propose_team). Only team-capable workers are listed — solo coworkers
            cannot join a team."""
            out = []
            # Registry entries directly — NOT list_all(), which applies the
            # ships:false visibility filter: a lead that is running (internal
            # build or user-enabled) must be able to staff its workers even
            # when those workers are hidden from the settings page.
            for pid in manager.personas.ids():
                entry = manager.personas.get(pid)
                m = getattr(entry, "manifest", None)
                if m is None or m.team != "worker":
                    continue
                if not manager.personas.is_enabled(pid):
                    continue
                out.append(
                    {
                        "persona": pid,
                        "name": m.name,
                        "tagline": m.tagline,
                        "recommended_models": list(m.recommended_models),
                    }
                )
            return {"workers": out}

        return ai.tool(
            team_options,
            metadata=ai.ToolMetadata(
                category="team", risk_level="low", capabilities=["team"]
            ),
        )

    def _steer_tool(self, lead_session_id: str) -> Any:
        """The lead's downward steering verb. Text lands in the worker's session
        attributed [Lead] — queued into a live turn, or a fresh background turn when
        idle. Strictly downward: no worker ever gets this tool."""
        import aisuite as ai

        manager = self

        def steer_worker(worker: str, message: str) -> dict:
            """Send steering text to one of your workers (by actor id). Use for
            exceptions — changed requirements, stop/redirect, unblock guidance;
            routine status flows through the board, not steering."""
            team = manager.teams.for_lead_session(lead_session_id)
            if team is None:
                return {"error": "no team yet — propose one with propose_team first"}
            match = next((w for w in team.workers if w.actor == worker), None)
            if match is None:
                return {
                    "error": f"no worker '{worker}' on this team",
                    "workers": [w.actor for w in team.workers],
                }
            if manager._loop is None:
                return {"error": "steering is unavailable in this surface"}
            asyncio.run_coroutine_threadsafe(
                manager.deliver_to_session(
                    match.session_id, f"[Lead] {message}".strip()
                ),
                manager._loop,
            )
            return {"ok": True, "delivered_to": worker}

        return ai.tool(
            steer_worker,
            metadata=ai.ToolMetadata(
                category="team", risk_level="medium", capabilities=["team"]
            ),
        )

    def create_team(
        self, session_id: str, members: list[dict[str, Any]], *, enable_chat: bool = False
    ) -> dict[str, Any]:
        """The staffing gate's approved action: PRE-SPAWN worker sessions (state on
        disk, zero tokens — the first model turn fires when the first assignment
        lands) and register the team. Fails closed on personas without `team: worker`."""
        record = self.session_store.load(session_id)
        if record is None or not record.workspace:
            return {"approved": False, "error": "the lead session has no workspace"}
        if self.teams.for_lead_session(session_id) is not None:
            return {"approved": False, "error": "this session already leads a team"}
        space = self._space_for(record, record.workspace)
        workers: list[TeamWorker] = []
        used: set[str] = {"lead", "user", "board"}  # reserved handles
        for member in members:
            pid = str((member or {}).get("persona", "")).strip()
            try:
                ag = get_agent(pid)
            except Exception:
                return {
                    "approved": False,
                    "error": f"unknown coworker '{pid}' — it must be installed and enabled",
                }
            if getattr(ag, "team", None) != "worker":
                # Fail closed: solo personas are not team-eligible — their prompts
                # are written at a human, not a lead.
                return {
                    "approved": False,
                    "error": f"'{pid}' is not team-capable (needs `team: worker`)",
                }
            # The lead-given callname is the HANDLE: board assignee, @mention target,
            # sidebar label. It must be mention-safe and unique on the team.
            name = str(member.get("name", "")).strip().lower()
            if name and not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,23}", name):
                return {
                    "approved": False,
                    "error": f"'{name}' isn't a usable callname — letters/digits/._- only, max 24",
                }
            actor, n = name or pid, 2
            while actor in used:
                actor, n = f"{name or pid}-{n}", n + 1
            used.add(actor)
            worker_sid = uuid.uuid4().hex[:12]
            model = str(member.get("model") or record.model)
            # Lead-supplied (or inherited from a record not yet reconciled): a worker
            # must not be born on a gateway model that has left the server list.
            model = self._session_model_target(model) or model
            self.session_store.save(
                SessionRecord(
                    session_id=worker_sid,
                    workspace=record.workspace,
                    model=model,
                    mode=record.mode,
                    messages=[],
                    agent=pid,
                )
            )
            # Written via the dedicated setter: the turn-save upsert never touches
            # `team`, so a worker's first turn can't detach it from its lead.
            self.session_store.set_team(
                worker_sid,
                {
                    "team_id": "",  # patched below once the team exists
                    "role": "worker",
                    "actor": actor,
                    "lead_session": session_id,
                    "space": space,
                },
            )
            workers.append(
                TeamWorker(
                    actor=actor,
                    persona=pid,
                    session_id=worker_sid,
                    model=model,
                    reason=str(member.get("reason", "")).strip(),
                )
            )
        chat_group = ""
        if enable_chat:
            group = self.chat_store.create_group(
                "team chat",
                [
                    *(
                        {"name": w.actor, "persona": w.persona, "role": "worker"}
                        for w in workers
                    ),
                    {"name": "lead", "persona": record.agent, "role": "lead"},
                ],
            )
            chat_group = group["group_id"]
        team = self.teams.create(
            space=space,
            lead_session=session_id,
            lead_actor=f"{record.agent}:{session_id[:8]}",
            workers=workers,
            chat_enabled=enable_chat,
            chat_group=chat_group,
        )
        for worker in workers:
            self.session_store.set_team(
                worker.session_id,
                {
                    "team_id": team.team_id,
                    "role": "worker",
                    "actor": worker.actor,
                    "lead_session": session_id,
                    "space": space,
                },
            )
            self._emit_session_created(worker.session_id, worker.persona)
        self.session_store.set_team(
            session_id,
            {
                "team_id": team.team_id,
                "role": "lead",
                "actor": team.lead_actor,
                "space": space,
            },
        )
        return {
            "approved": True,
            "team_id": team.team_id,
            "workers": [
                {"actor": w.actor, "persona": w.persona, "session_id": w.session_id}
                for w in workers
            ],
            "note": (
                "team created — workers are idle until you assign. Create work items"
                " and assign them to the actor ids above; review-state items are"
                " yours to verify."
            ),
        }

    def kick_team_tick(self) -> None:
        """Nudge the wake plumbing from outside the turn loop — e.g. after an
        external board client writes through the `/v1/board` API, so a review or a
        new filing reaches the lead now, not at the next 30s scheduler tick."""
        if self._loop is not None:
            asyncio.run_coroutine_threadsafe(self.team_tick(), self._loop)

    async def team_tick(self) -> int:
        """Drain team queues (called each scheduler tick + kicked after team turns).
        One wake consumes a burst as one digest; durable-until-consumed — the cursor
        advances only after the delivery turn is dispatched."""
        delivered = 0
        for team in self.teams.all():
            if team.paused:
                continue
            for worker in team.workers:
                delivered += await self._drain_team_member(
                    team,
                    session_id=worker.session_id,
                    actor=worker.actor,
                    is_lead=False,
                )
            delivered += await self._drain_team_member(
                team,
                session_id=team.lead_session,
                actor=team.lead_actor,
                is_lead=True,
            )
            delivered += await self._maybe_backstop_lead(team)
        return delivered

    # The lead owns its cadence (sleep_until, stretch-when-quiet); this backstop only
    # exists because prompts aren't guarantees. A forgotten timer must never orphan
    # a running team — and it de-facto covers a worker dying without a transition
    # (its item goes stale; the backstop wake surfaces it in the digest).
    TEAM_LEAD_BACKSTOP_SECS = 600

    def _lead_backstop_due(self, team) -> bool:
        sid = team.lead_session
        if self.is_running(sid) or sid in self._team_inflight:
            return False
        if self.wakes.pending(sid):
            return False  # a timer is set — the lead is on cadence, not forgotten
        # Restart-safe: the first observation starts the clock instead of waking.
        last = self._team_last_alive.setdefault(sid, time.time())
        if time.time() - last < self.TEAM_LEAD_BACKSTOP_SECS:
            return False
        try:
            items = self.team_store.list_items(team.space, self._user_actor())
        except Exception:
            return False
        return any(
            i["state"] in ("in_progress", "blocked", "review") for i in items
        )

    async def _maybe_backstop_lead(self, team) -> int:
        if not self._lead_backstop_due(team):
            return 0
        if not self.teams.count_wake(team.team_id, cap=self.TEAM_WAKE_CAP_PER_HOUR):
            return 0
        sid = team.lead_session
        self._team_last_alive[sid] = time.time()
        message = (
            "⏰ Backstop check — work is in flight but you had no check-in timer"
            " set.\n\n"
            + (self.team_staleness_digest(sid) or "Board state unavailable.")
            + "\n\nGlance, act only if something needs you, and set your next"
            " check-in with sleep_until (start 3–5 minutes out; stretch when quiet)."
        )
        self._team_inflight.add(sid)

        async def _deliver() -> None:
            try:
                await self.deliver_to_session(
                    sid, message, source=self._board_source(team, message)
                )
            except Exception:
                # Same containment as the queue drain's `_deliver` below: this runs on
                # a fire-and-forget task whose done-callback deliberately does not
                # retrieve exceptions, so an escape here would surface nowhere but a
                # stray "Task exception was never retrieved" at GC time. Nothing to
                # consume — the backstop carries a computed digest, not a queue batch.
                logger.exception("team %s: backstop wake for %s failed", team.team_id, sid)
            finally:
                self._team_inflight.discard(sid)

        if self.spawn_background(_deliver()) is None:
            # No running loop to schedule on — spawn_background already closed the
            # coroutine, so `_deliver`'s own `finally` never ran. Undo the marker by
            # hand, or this sid would never be drained again.
            self._team_inflight.discard(sid)
        return 1

    # -- post-delivery bookkeeping ----------------------------------------------
    #
    # Delivering a wake and consuming the batch it carried are two separate writes:
    # the turn is dispatched first, the feed/subscription/chat cursors move past the
    # batch second. When the second write fails (a locked or full sqlite db) the
    # batch stays unconsumed although the agent has already answered it — and the
    # next drain would hand it the very same digest, i.e. a second paid model turn,
    # on every tick for as long as the store stays broken.
    #
    # So the advances that did not land are parked in `_team_pending_cursors` and the
    # next drain of that member replays them before DELIVERING anything again — but
    # after the cancel check, which only reads (see `_drain_team_member`). Owner
    # ruling 2026-09-19: no in-place retry and no circuit breaker — a member whose
    # bookkeeping keeps failing simply stays quiet until the store recovers, and
    # every attempt is logged.

    def _run_cursor_advance(self, advance: tuple[str, str, str, int]) -> None:
        kind, scope, holder, seq = advance
        if kind == "feed":
            self.team_store.consume_feed(scope, holder, seq)
        elif kind == "subscription":
            self.team_store.consume_subscription(scope, holder, seq)
        elif kind == "chat":
            self.chat_store.consume(scope, holder, seq)
        else:  # pragma: no cover — guards a future cursor kind against silent loss
            raise ValueError(f"unknown cursor kind {kind!r}")

    def _advance_team_cursors(
        self,
        session_id: str,
        advances: list[tuple[str, str, str, int]],
        *,
        team_id: str,
        actor: str,
        replay: bool = False,
    ) -> bool:
        """Run this member's outstanding `consume_*` calls; never raises.

        Caught as ONE unit rather than per cursor, but the ledger keeps only the
        advances that are genuinely still behind — an advance that already landed is
        popped, so a partial failure is not redone on the replay. Returns True when
        the books are clean.
        """
        remaining = list(advances)
        try:
            while remaining:
                self._run_cursor_advance(remaining[0])
                remaining.pop(0)
        except Exception as exc:
            # The ledger first, before anything that could itself fail: the same full
            # disk that broke the cursor write can break the dead-letter write below,
            # and losing the ledger entry would put us back to replaying the digest.
            self._team_pending_cursors[session_id] = remaining
            names = ", ".join(kind for kind, *_ in remaining)
            logger.exception(
                "team %s: %s cursor advance for %s failed (%s still unconsumed after a"
                " delivered wake) — holding off redelivery",
                team_id,
                "replayed" if replay else "post-delivery",
                session_id,
                names,
            )
            if not replay:
                # Dead-letter on the FIRST failure only (the replay path logs instead),
                # so a store that stays broken cannot flood the 200-entry store. The
                # text is a one-liner on purpose: the digest itself is on the board.
                try:
                    self.unrouted.record(
                        session_id,
                        "-",
                        f"team board wake for '{actor}' — bookkeeping still owed:"
                        f" {names}",
                        reason=(
                            "delivered, but the cursor did not advance: the agent has"
                            f" the message, the board still shows it unread ({exc})."
                            " Redelivery is held off until the bookkeeping lands."
                        ),
                    )
                except Exception:
                    logger.exception(
                        "team %s: could not dead-letter the cursor failure for %s",
                        team_id,
                        session_id,
                    )
            return False
        self._team_pending_cursors.pop(session_id, None)
        return True

    def _flush_pending_cursors(self, team, *, session_id: str, actor: str) -> bool:
        """Replay whatever bookkeeping this member still owes. True = clear to deliver.

        Popped before the replay and re-parked by `_advance_team_cursors` only if it
        fails again, so no failure path can leave a member permanently undrainable:
        the worst case is a lost ledger entry, which costs one replayed digest.
        """
        pending = self._team_pending_cursors.pop(session_id, None)
        if not pending:
            return True
        return self._advance_team_cursors(
            session_id, pending, team_id=team.team_id, actor=actor, replay=True
        )

    async def _drain_team_member(
        self, team, *, session_id: str, actor: str, is_lead: bool
    ) -> int:
        chat_handle = "lead" if is_lead else actor

        # Interest follows the assignment relation: everyone's feed is the events
        # on their slice (assigned ∪ filed) — comments, moves, reassignments. The
        # lead additionally subscribes to the board-wide decision classes.
        def _queues() -> tuple[list[dict], list[dict], list[dict]]:
            directs = self.team_store.feed_for(team.space, actor)
            subs = (
                self.team_store.subscribed_events(team.space, actor) if is_lead else []
            )
            if subs:
                seen = {e["seq"] for e in subs}
                directs = [e for e in directs if e["seq"] not in seen]
            chats = (
                self.chat_store.unread_for(team.chat_group, chat_handle)
                if team.chat_enabled and team.chat_group
                else []
            )
            return directs, subs, chats

        directs, subs, chats = _queues()
        # Cancel is top-priority: an in-flight worker gets interrupted NOW; the
        # queued notice (delivered when the turn dies) tells it why. Only for the
        # item's ASSIGNEE — a filer merely hears about it.
        def _holds(event) -> bool:
            try:
                item = self.team_store.get_item(
                    team.space, int(event["item_id"]), actor=self._user_actor()
                )
            except Exception:
                return False
            return item["assignee"] == actor

        cancels = [
            e
            for e in directs
            if e["kind"] == "item_transitioned"
            and (e.get("payload") or {}).get("to") == "canceled"
            and _holds(e)
        ]
        if cancels and self.is_running(session_id):
            engine = self._engines.get(session_id)
            if engine is not None:
                engine.request_interrupt()
        # A member that owes bookkeeping from an earlier wake settles it before it is
        # DELIVERED to again: its queues still show the batch it already answered, so
        # waking it now would hand it the same digest twice. Below the cancel check on
        # purpose — spotting a cancel only reads the feed, so it does not depend on the
        # cursors having moved, and a member whose store is broken must still be
        # interrupted now instead of burning a turn on canceled work until it recovers.
        if session_id in self._team_pending_cursors:
            if not self._flush_pending_cursors(
                team, session_id=session_id, actor=actor
            ):
                return 0
            # The replay moved this member's cursors past the batch read above, so
            # re-read: delivering the settled batch is exactly what the ledger exists
            # to prevent.
            directs, subs, chats = _queues()
        if not directs and not subs and not chats:
            return 0
        if self.is_running(session_id) or session_id in self._team_inflight:
            return 0  # it will drain on its next turn end / next tick
        if not self.teams.count_wake(team.team_id, cap=self.TEAM_WAKE_CAP_PER_HOUR):
            logger.warning("team %s paused for budget this hour", team.team_id)
            return 0
        message, rows = self._team_digest(
            team, directs, subs, chats, is_lead=is_lead, reader=actor
        )
        self._team_inflight.add(session_id)
        source = self._board_source(team, message, rows=rows)
        # The bookkeeping this delivery will owe, built out here rather than inside
        # the closure so a failure can name exactly which cursors are still behind.
        # The feed cursor advances past BOTH batches: a subs event deduped out of
        # directs must not replay as a direct next tick.
        advances: list[tuple[str, str, str, int]] = []
        seqs = [e["seq"] for e in directs] + [e["seq"] for e in subs]
        if seqs:
            advances.append(("feed", team.space, actor, max(seqs)))
        if subs:
            advances.append(("subscription", team.space, actor, subs[-1]["seq"]))
        if chats:
            advances.append(("chat", team.chat_group, chat_handle, chats[-1]["seq"]))

        async def _deliver() -> None:
            try:
                try:
                    await self.deliver_to_session(session_id, message, source=source)
                except Exception:
                    # The turn never dispatched, so the batch really is unconsumed:
                    # leaving every cursor where it is replays it next tick, which is
                    # the durable-until-consumed contract (at-least-once, never lost).
                    logger.exception(
                        "team %s: wake delivery to %s failed",
                        team.team_id,
                        session_id,
                    )
                    return
                # Consume only after the turn dispatched.
                self._advance_team_cursors(
                    session_id, advances, team_id=team.team_id, actor=actor
                )
            finally:
                self._team_inflight.discard(session_id)

        if self.spawn_background(_deliver()) is None:
            # No running loop to schedule on — spawn_background already closed the
            # coroutine, so `_deliver`'s own `finally` never ran. Undo the marker by
            # hand, or this session_id would never be drained again.
            self._team_inflight.discard(session_id)
        return 1

    # Long comment/hand-off bodies are already durable on the board — the wake
    # message's job is to say what needs DECISIONS, not to re-carry the evidence
    # into the recipient's context on every wake (owner ruling 2026-08-16). The
    # model text clamps hard; the UI sidecar rows clamp softer (the human gets a
    # bigger excerpt on click without re-inflating the lead's prompt).
    DIGEST_CLAMP_MODEL = 300
    DIGEST_CLAMP_UI = 600

    @staticmethod
    def _clamp(text: str, limit: int, *, suffix: str = "…") -> str:
        text = (text or "").strip()
        if len(text) <= limit:
            return text
        return text[:limit].rstrip() + suffix

    def _team_digest(
        self,
        team,
        directs: list[dict],
        subs: list[dict],
        chats: Optional[list[dict]] = None,
        *,
        is_lead: bool,
        reader: str = "",
    ) -> tuple[str, list[dict]]:
        """Coalesce one queue batch into one wake message. Deterministic, computed
        by code — the model does judgment, not arithmetic. Returns (model text,
        structured rows) — the rows ride the display sidecar so the GUI renders a
        collapsed BoardWakeCard instead of re-parsing prose."""
        clamp = lambda text: self._clamp(  # noqa: E731 — two-site local shorthand
            text, self.DIGEST_CLAMP_MODEL, suffix=" … (full text on the board)"
        )
        lines: list[str] = []
        rows: list[dict] = []
        for event in directs + subs:
            item_id = event.get("item_id")
            payload = event.get("payload") or {}
            item = None
            if item_id is not None:
                try:
                    item = self.team_store.get_item(
                        team.space, int(item_id), actor=self._user_actor()
                    )
                except Exception:
                    item = None
            title = f"#{item_id} {item['title']}" if item else f"#{item_id}"
            row = {
                "item": item_id,
                "title": item["title"] if item else "",
                "actor": event.get("actor", ""),
            }
            if event["kind"] == "item_assigned":
                if item is None:
                    continue
                assignee = payload.get("assignee") or ""
                if payload.get("claimed"):
                    # A self-claim surfacing in the lead's subscription feed —
                    # supervision by exception, not an assignment to the reader.
                    lines.append(
                        f"{event['actor']} claimed {title} — it's theirs now;"
                        " reassign or cancel if that's wrong."
                    )
                    rows.append({**row, "kind": "claimed"})
                    continue
                if reader and payload.get("previous") == reader and assignee != reader:
                    # The reader just LOST this item — its interest ends here.
                    lines.append(
                        f"{title} was reassigned to {assignee} by {event['actor']}"
                        " — stop any work on it; hand off context via a comment"
                        " if useful."
                    )
                    rows.append({**row, "kind": "assigned", "assignee": assignee})
                    continue
                if reader and assignee != reader:
                    # Someone else's assignment surfacing in a broader feed.
                    lines.append(f"{title} assigned to {assignee} by {event['actor']}")
                    rows.append({**row, "kind": "assigned", "assignee": assignee})
                    continue
                lines.append(
                    f"You've been assigned work item {title}.\n"
                    f"  Done when: {item['criteria']}"
                    + (f"\n  Details: {item['description']}" if item["description"] else "")
                )
                rows.append({**row, "kind": "assigned", "assignee": assignee})
            elif event["kind"] == "item_transitioned":
                to = payload.get("to", "?")
                comment = clamp(payload.get("comment") or "")
                note = f" — “{comment}”" if comment else ""
                if to == "canceled" and not is_lead:
                    lines.append(
                        f"{title} was CANCELED by {event['actor']}{note} — stop any"
                        " work on it and pick up your other assignments."
                    )
                else:
                    lines.append(f"{title} moved to {to} by {event['actor']}{note}")
                rows.append(
                    {
                        **row,
                        "kind": "moved",
                        "to": to,
                        "note": self._clamp(
                            payload.get("comment") or "", self.DIGEST_CLAMP_UI
                        ),
                    }
                )
            elif event["kind"] == "item_created":
                lines.append(f"New item filed by {event['actor']}: {title}")
                rows.append({**row, "kind": "filed"})
            elif event["kind"] == "item_commented":
                lines.append(
                    f"Comment on {title} by {event['actor']}:"
                    f" {clamp(payload.get('body', ''))}"
                )
                rows.append(
                    {
                        **row,
                        "kind": "comment",
                        "note": self._clamp(
                            payload.get("body") or "", self.DIGEST_CLAMP_UI
                        ),
                    }
                )
        for chat in chats or []:
            who = chat["author"] if chat["author_role"] != "user" else "[User]"
            lines.append(f"# team chat — {who}: {clamp(chat['text'])}")
            rows.append(
                {
                    "kind": "chat",
                    "actor": who,
                    "note": self._clamp(chat["text"], self.DIGEST_CLAMP_UI),
                }
            )
        body = "\n".join(f"- {line}" for line in lines) or "- (no detail)"
        if is_lead:
            message = (
                "⏰ Board wake — your team needs decisions:\n"
                + body
                + "\n\nFull hand-off comments live on the board (get_item)."
                " Verify review items against their acceptance criteria (then"
                " done, or send back with a comment), unblock or reassign blocked"
                " items, and triage new filings. Steer only where needed."
            )
        else:
            message = (
                "[Lead] Board update:\n"
                + body
                + self._roster_note(team)
                + "\n\nMove your item to in_progress when you start; blocked (with a"
                " comment) if stuck; review with a hand-off comment when finished."
                " Journal evidence as you go."
            )
        return message, rows

    @staticmethod
    def _roster_note(team) -> str:
        """Teammate awareness as a mechanism: every worker digest carries the
        roster, so tagging teammates never depends on the lead remembering to
        introduce them."""
        if not team.workers:
            return ""
        mates = "; ".join(
            f"{w.actor} ({w.persona}" + (f" — {w.reason})" if w.reason else ")")
            for w in team.workers
        )
        reach = (
            " Reach them or the lead with @name in # team chat (post_chat)."
            if team.chat_enabled
            else " Coordinate through item comments; the lead reads the board."
        )
        return f"\n\nYour team: {mates}; lead (coordinator).{reach}"

    @staticmethod
    def _board_source(
        team, message: str, *, rows: Optional[list[dict]] = None
    ) -> dict[str, Any]:
        """Display-only MessageSource sidecar for board deliveries — the same
        mechanism connector messages use, so the GUI renders a structured card
        instead of a fake user bubble (owner ask 2026-08-16). The framed message
        stays the model-facing text; this only shapes presentation. `rows` are
        the digest's structured events — the BoardWakeCard renders those
        (collapsed to one line by default) instead of re-parsing the prose."""
        return {
            "connector": "board",
            "kind": "channel",
            "channel_id": team.space,
            "channel_name": "Team board",
            "sender_id": "board",
            "sender_name": "Board",
            "ts": time.time(),
            "text": message,
            "board": {"rows": rows or []},
        }

    def team_staleness_digest(self, session_id: str) -> str:
        """Attached to a lead's TIMER wakes: pure code over the board — a
        nothing's-wrong wake is one cheap glance, never a re-survey. Scoped by
        role membership: sessions with no team role get nothing."""
        team = self.teams.for_lead_session(session_id)
        if team is None:
            return ""
        try:
            items = self.team_store.list_items(team.space, self._user_actor())
        except Exception:
            return ""
        by_state: dict[str, int] = {}
        for item in items:
            by_state[item["state"]] = by_state.get(item["state"], 0) + 1
        unassigned = sum(
            1 for i in items if i["state"] == "open" and not i["assignee"]
        )
        parts = [f"{n} {state}" for state, n in sorted(by_state.items())]
        lines = [f"Board: {', '.join(parts) or 'empty'}."]
        if unassigned:
            lines.append(f"{unassigned} open item(s) have no assignee.")
        reviews = [i for i in items if i["state"] == "review"]
        if reviews:
            lines.append(
                "Awaiting your review: "
                + ", ".join(f"#{i['id']} {i['title']}" for i in reviews[:5])
            )
        blocked = [i for i in items if i["state"] == "blocked"]
        if blocked:
            lines.append(
                "Blocked: " + ", ".join(f"#{i['id']} {i['title']}" for i in blocked[:5])
            )
        return "\n".join(lines)

    def _artifact_scan_root(self, session_id: str) -> Optional[Path]:
        """The dir the Artifacts panel lists: the session's SCRATCH surface only
        (workspace-scratch-design.md §2.5). For orphan sessions that's the workspace
        itself; for folder-gated sessions it's the side scratch root — never the user's
        repo, which would list the whole codebase as 'artifacts'."""
        record = self.session_store.load(session_id)
        workspace = record.workspace if record else self.default_workspace
        if workspace and self.is_temp_workspace(workspace):
            return Path(workspace).expanduser().resolve()
        if self._SESSION_ID_RE.match(session_id or "") and session_id not in {".", ".."}:
            d = (self.scratch_base() / session_id).resolve()
            if d.is_dir():
                return d
        # Legacy fallback (pre-universal-scratch sessions on a custom scratch base):
        # a workspace that is itself disposable still scans.
        if workspace and not record:
            return Path(workspace).expanduser().resolve()
        return None

    def list_artifacts(self, session_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        root = self._artifact_scan_root(session_id)
        if root is not None and root.is_dir():
            # os.walk with in-place pruning, NOT rglob: rglob descends first and filters
            # after, so a home-directory workspace walked into ~/Library and tripped the
            # macOS App Data TCC prompt ("smjworker would like to access data from other
            # apps") on every turn. Pruning here means those dirs are never entered at all.
            skip = _artifact_skip_dirs()
            for dirpath, dirs, files in os.walk(root, onerror=_artifact_walk_error):
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in skip]
                for name in files:
                    if name.startswith("."):
                        continue
                    path = Path(dirpath) / name
                    if path.suffix.lower() not in _ARTIFACT_SUFFIXES:
                        continue
                    try:
                        st = path.stat()
                        if not path.is_file():
                            continue
                    except OSError:
                        continue
                    seen.add(os.path.normcase(str(path)))
                    out.append(
                        {
                            "path": str(path.relative_to(root)),
                            # Absolute path for "Copy path" — the relative one is useless
                            # outside the app (tester catch 2026-07-12: it copied just the
                            # filename).
                            "abs_path": str(path),
                            "name": path.name,
                            "kind": _artifact_kind(path),
                            "size": st.st_size,
                            "modified_at": st.st_mtime,
                            "root": "scratch",
                        }
                    )
        # Files this session produced OUTSIDE scratch. Relative paths resolve to the
        # workspace and `run_shell` runs there, so most of what the agent makes has always
        # landed in the workspace — while this panel only ever read scratch, which is how a
        # session could deliver a report and show the user an empty panel. Derived from the
        # conversation, never persisted: nothing new to migrate, and a deleted session takes
        # its list with it. Best-effort by construction, so it must never cost the caller
        # the scratch listing it already has.
        try:
            for entry in self._session_artifacts(session_id, scratch=root):
                key = os.path.normcase(entry["abs_path"])
                if key in seen:
                    continue
                seen.add(key)
                out.append(entry)
        except Exception:
            logger.warning(
                "session-produced artifacts scan failed for %s",
                session_id,
                exc_info=True,
            )
        # One key: newest first, whichever directory it came from. Ranking by how the file
        # was found was tried and reverted — scratch holds the session's intermediate
        # files, so putting it ahead of the workspace pushed a report a script had just
        # written behind twenty temp files, and the rail only renders 16 rows. What the
        # user is looking for after a turn is the thing that changed last.
        out.sort(key=lambda a: a["modified_at"], reverse=True)
        return out[:80]

    def _session_messages(self, session_id: str) -> list[dict[str, Any]]:
        """This session's messages, live engine first. The jsonl is only appended at a
        checkpoint (`iteration_end`), so mid-turn — exactly when the panel refreshes after
        a write — the file is one iteration behind what the engine holds."""
        engine = self._engines.get(session_id)
        messages = list(getattr(engine, "messages", None) or []) if engine else []
        if messages:
            return messages
        record = self.session_store.load(session_id)
        return list(record.messages or []) if record else []

    def _session_artifacts(
        self, session_id: str, *, scratch: Optional[Path]
    ) -> list[dict[str, Any]]:
        """Documents this session produced in its non-scratch roots.

        Two sources, both read off the conversation:
        * the write tools, whose arguments name the file exactly (`provenance.created_paths`);
        * `run_shell`, which names nothing useful — a script writes whatever it writes — so
          each call contributes a TIME WINDOW and a bounded sweep collects files whose mtime
          falls inside one. No shell call, no sweep.

        Only document/media extensions count here: a workspace is usually a real project, and
        listing its `.py`/`.json` would turn the panel back into a file browser.
        """
        all_roots = self.get_roots(session_id)
        # The PRIMARY root, taken before scratch is filtered out — it is what a relative
        # tool path resolves against, and on an orphan session the primary IS the scratch
        # dir. Reading it off the post-filter list instead made `write_file("报告.csv")`
        # resolve into whatever folder the user had granted, where a same-named file of
        # theirs would be listed as this session's work and readable from the panel.
        primary = next(
            (
                Path(str(r["path"])).expanduser().resolve()
                for r in all_roots
                if r.get("primary") and r.get("path")
            ),
            None,
        )
        scratch_dir = scratch.resolve() if scratch else None
        roots: list[tuple[Path, str, bool]] = []
        for r in all_roots:
            if not r.get("path"):
                continue
            path = Path(str(r["path"])).expanduser().resolve()
            if scratch_dir is not None and path.is_relative_to(scratch_dir):
                continue  # already covered, with its own relative paths, by the walk above
            roots.append((path, str(r.get("label") or ""), bool(r.get("writable"))))
        if not roots or primary is None:
            return []  # an orphan session runs ON its scratch: nothing else to look at
        messages = self._session_messages(session_id)
        results = {
            str(m.get("tool_call_id")): m
            for m in messages
            if m.get("role") == "tool" and m.get("tool_call_id")
        }
        # Kept apart on purpose: the named writes are exact, the swept ones are a guess
        # bounded by a time window, and the cap below spends its budget in that order.
        named = _written_paths(messages, results, primary)
        windows = _shell_windows(messages, results)
        swept = (
            _sweep_for_windows([r[0] for r in roots if r[2]], windows) - named
            if windows
            else set()
        )

        skip = _artifact_skip_dirs()

        def entries(paths: set[Path]) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for candidate in paths:
                try:
                    # Real-path recheck: a junction or symlink inside a root can point
                    # anywhere, and `_artifact_target` resolves before it scopes — so a
                    # lexical path that only LOOKS contained becomes a row that opens to
                    # "path escapes workspace" while already having leaked the file's name
                    # and size. Match what the viewer will match, on the real path.
                    path = candidate.resolve()
                except OSError:
                    continue
                label, depth = "", -1
                for root_path, root_label, _writable in roots:
                    if path.is_relative_to(root_path) and len(root_path.parts) > depth:
                        label, depth = root_label, len(root_path.parts)
                if depth < 0:  # outside every root this session holds
                    continue
                if path.suffix.lower() not in _SESSION_ARTIFACT_SUFFIXES:
                    continue
                below = path.parts[depth:]
                if any(part.startswith(".") for part in below):
                    continue
                if any(part in skip for part in below):
                    continue
                try:
                    st = path.stat()
                    if not path.is_file():
                        continue
                except OSError:
                    continue
                out.append(
                    {
                        # Absolute, forward-slashed: `_artifact_target` resolves an
                        # absolute path against every root, so read/reveal work unchanged,
                        # and forward slashes survive the JSON + URL round trip to the GUI.
                        "path": path.as_posix(),
                        "abs_path": str(path),
                        "name": path.name,
                        "kind": _artifact_kind(path),
                        "size": st.st_size,
                        "modified_at": st.st_mtime,
                        "root": label,
                    }
                )
            out.sort(key=lambda a: a["modified_at"], reverse=True)
            return out

        # Exact entries claim the budget first. A shell-heavy session sweeps up whatever the
        # user happened to edit at the same time, and dropping a file the agent demonstrably
        # wrote to make room for that noise is the one outcome worth ruling out. This is a
        # budget rule only — what survives it is ordered with everything else, newest first.
        return (entries(named) + entries(swept))[:_SESSION_ARTIFACT_LIMIT]

    MAX_BINARY_PREVIEW = 25 * 1024 * 1024  # base64-over-JSON gets heavy past this

    def _artifact_target(
        self, session_id: str, path: str, *, allow_dir: bool = False
    ) -> tuple[Optional[Path], Optional[str]]:
        """Resolve an artifact path under one of the session's roots — workspace first,
        then the scratch dir, then user-granted extra roots. Universal scratch means a
        gated session's artifacts live BESIDE its workspace, so single-root resolution
        would orphan every transcript chip pointing at scratch."""
        record = self.session_store.load(session_id)
        workspace = record.workspace if record else self.default_workspace
        candidates: list[Path] = []
        if workspace:
            candidates.append(Path(workspace).expanduser().resolve())
        if self._SESSION_ID_RE.match(session_id or "") and session_id not in {".", ".."}:
            scratch = (self.scratch_base() / session_id).resolve()
            if scratch.is_dir() and scratch not in candidates:
                candidates.append(scratch)
        for r in (record.extra_roots if record else []) or []:
            p = Path(str(r.get("path", ""))).expanduser()
            if p.is_dir():
                rp = p.resolve()
                if rp not in candidates:
                    candidates.append(rp)
        if not candidates:
            return None, "no workspace"
        found_missing = False
        for root in candidates:
            target = (root / path).expanduser().resolve()
            try:
                target.relative_to(root)
            except ValueError:
                continue
            if allow_dir and target.is_dir():
                return target, None
            if target.is_file():
                return target, None
            found_missing = True
        if found_missing:
            return None, "在会话可访问的文件夹里找不到这个文件，可能已被移动或删除。"
        return None, "path escapes workspace"

    def read_artifact(self, session_id: str, path: str) -> dict[str, Any]:
        # Folders are readable too (a model sometimes links a whole package, e.g. a skill
        # build dir): return a listing the viewer can render instead of a dead end.
        target, err = self._artifact_target(session_id, path, allow_dir=True)
        if target is None:
            return {"ok": False, "error": err}
        if target.is_dir():
            entries: list[dict[str, Any]] = []
            try:
                children = sorted(
                    target.iterdir(), key=lambda c: (c.is_file(), c.name.lower())
                )
            except OSError as exc:
                return {"ok": False, "error": str(exc)}
            for child in children[:500]:
                try:
                    size = 0 if child.is_dir() else child.stat().st_size
                except OSError:
                    continue
                entries.append({"name": child.name, "dir": child.is_dir(), "size": size})
            return {"ok": True, "path": path, "kind": "folder", "entries": entries}
        kind = _artifact_kind(target)
        if kind == "office":
            # PowerPoint/Word binaries can't be previewed inline; the UI offers
            # "Open in default app" instead of trying to render them.
            return {"ok": True, "path": path, "kind": "office"}
        if kind in ("image", "pdf", "sheet"):
            import base64

            if target.stat().st_size > self.MAX_BINARY_PREVIEW:
                return {
                    "ok": False,
                    "error": "file too large to preview — use Reveal to open it",
                }
            mime = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".gif": "image/gif",
                ".pdf": "application/pdf",
                ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ".xls": "application/vnd.ms-excel",
            }.get(target.suffix.lower(), "application/octet-stream")
            data = base64.b64encode(target.read_bytes()).decode("ascii")
            return {
                "ok": True,
                "path": path,
                "kind": kind,
                "data_url": f"data:{mime};base64,{data}",
            }
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return {"ok": False, "error": "binary file cannot be previewed"}
        return {
            "ok": True,
            "path": path,
            "kind": kind,
            "content": text[:500000],
            "truncated": len(text) > 500000,
        }

    def reveal_artifact(
        self, session_id: str, path: str, mode: str = "reveal"
    ) -> dict[str, Any]:
        """Show the file in the OS file manager (`reveal`) or open it with its default app
        (`open`). The server runs on the user's machine in both desktop and browser builds, so
        this is local. Cross-platform: macOS `open`, Windows Explorer/ShellExecute, Linux
        `xdg-open`."""
        import os
        import subprocess
        import sys

        target, err = self._artifact_target(session_id, path, allow_dir=True)
        if target is None:
            return {"ok": False, "error": err}
        # A folder "opens" as itself in the file manager, whatever the mode.
        is_dir = target.is_dir()
        try:
            if sys.platform == "darwin":
                args = (
                    ["open", "-R", str(target)]
                    if mode == "reveal" and not is_dir
                    else ["open", str(target)]
                )
                # procutil-exempt: shows the file to the user (Finder reveal/open) — not a
                # console-subsystem program, no window-flash risk.
                subprocess.Popen(
                    args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
            elif sys.platform == "win32":
                if mode == "reveal" and not is_dir:
                    # Explorer wants the path glued to the switch: /select,<path>
                    # procutil-exempt: explorer.exe is a GUI program, not console-subsystem —
                    # no console gets allocated for it either way.
                    subprocess.Popen(["explorer", f"/select,{target}"])
                else:
                    os.startfile(str(target))  # type: ignore[attr-defined]  # open in default app
            else:  # Linux/BSD
                tgt = str(target.parent) if mode == "reveal" and not is_dir else str(target)
                # procutil-exempt: xdg-open hands off to the user's file manager — a
                # deliberately visible action, not a hidden helper process.
                subprocess.Popen(
                    ["xdg-open", tgt],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    # -- web search -------------------------------------------------------------
    # Settings > Customize > Web search. The profile `web_search:default` holds the active
    # provider, one key per provider (`keys`) and the fetch-through-provider switch;
    # `coworker.web.tool.load_profile` reads the older `{provider, api_key}` shape too, and
    # the first write here lands the new one.
    def _web_profile(self) -> dict[str, Any]:
        from ..web.tool import PROFILE, load_profile

        raw = self.secrets.get(PROFILE) or {}
        profile = load_profile(self.secrets)
        if raw and ("api_key" in raw or "keys" not in raw):
            self.secrets.put(PROFILE, profile)  # one-time migration of the older shape
        return profile

    def _save_web_profile(self, profile: dict[str, Any]) -> None:
        from ..web.tool import PROFILE

        self.secrets.put(PROFILE, profile)

    def _active_web_provider(self, profile: dict[str, Any]) -> str:
        from ..config import load_config

        return profile.get("provider") or load_config().web_search_provider or "duckduckgo"

    def _forget_search_grants(self) -> None:
        # §1.9: "Always allow searches this session" is consent to a NAMED destination —
        # the card says which provider the queries go to. A new provider is a new
        # destination, so every live session's grant dies with the old one. (Scheduled
        # tasks that name-allow web_search are unaffected: their approver re-allows.)
        for engine in self._engines.values():
            engine.permissions.session_allow_tools.discard("web_search")

    def get_web_search(self) -> dict[str, Any]:
        """The Web search section: the active provider, the fetch switch, and every provider
        with its key state. Never the keys themselves."""
        from ..web import provider_names
        from ..web.providers import provider_class
        from ..web.tool import env_key_var, stored_key

        profile = self._web_profile()
        rows: list[dict[str, Any]] = []
        for name in provider_names():  # registry order; duckduckgo first
            cls = provider_class(name)
            assert cls is not None
            stored = bool(stored_key(profile, name))
            var = None if stored else env_key_var(name)
            rows.append(
                {
                    "name": name,
                    "display_name": cls.display_name,
                    "key_mode": cls.key_mode,
                    "key_url": cls.key_url,
                    "has_key": stored or bool(var),
                    "key_source": "store" if stored else ("env" if var else None),
                    "key_env": var or "",
                    "supports_fetch": cls.supports_fetch,
                }
            )
        return {
            "provider": self._active_web_provider(profile),
            "fetch_via_provider": bool(profile.get("fetch_via_provider")),
            "providers": rows,
        }

    def _web_key_at_hand(self, profile: dict[str, Any], name: str) -> bool:
        from ..web.tool import env_key_var, stored_key

        return bool(stored_key(profile, name) or env_key_var(name))

    def set_web_search(self, provider: str) -> dict[str, Any]:
        """Make `provider` the active search service. A service that needs a key cannot be
        chosen until one is stored or in the environment."""
        from ..web import provider_names
        from ..web.providers import provider_class

        cls = provider_class(provider)
        if provider not in provider_names() or cls is None:
            return {"ok": False, "error": f"unknown provider: {provider}"}
        profile = self._web_profile()
        if cls.key_mode == "required" and not self._web_key_at_hand(profile, provider):
            return {
                "ok": False,
                "error": f"{cls.display_name} needs an API key before it can be chosen. Add one first.",
            }
        before = self._active_web_provider(profile)
        profile["provider"] = provider
        self._save_web_profile(profile)
        if provider != before:
            self._forget_search_grants()
        return {"ok": True, **self.get_web_search()}

    def set_web_search_key(self, name: str, api_key: str) -> dict[str, Any]:
        """"Test and save": one search with the key, then store it under that provider.
        Other providers' keys are untouched."""
        from ..web.providers import provider_class, verify_key

        cls = provider_class(name)
        if cls is None:
            return {"ok": False, "error": f"unknown provider: {name}"}
        if cls.key_mode == "none":
            return {"ok": False, "error": f"{cls.display_name} does not take a key."}
        api_key = (api_key or "").strip()
        if not api_key:
            return {"ok": False, "error": "api_key required"}
        error = verify_key(name, api_key)
        if error:
            return {"ok": False, "error": error}
        profile = self._web_profile()
        profile.setdefault("keys", {})[name] = api_key
        self._save_web_profile(profile)
        return {"ok": True, **self.get_web_search()}

    def clear_web_search_key(self, name: str) -> dict[str, Any]:
        """Forget a stored key. If that leaves the active provider with no key at all, the
        keyless default takes over rather than every search failing."""
        from ..web.providers import provider_class

        cls = provider_class(name)
        if cls is None:
            return {"ok": False, "error": f"unknown provider: {name}"}
        profile = self._web_profile()
        profile.get("keys", {}).pop(name, None)
        active = self._active_web_provider(profile)
        if (
            active == name
            and cls.key_mode == "required"
            and not self._web_key_at_hand(profile, name)
        ):
            profile["provider"] = "duckduckgo"
            self._save_web_profile(profile)
            self._forget_search_grants()
        else:
            self._save_web_profile(profile)
        return {"ok": True, **self.get_web_search()}

    def set_fetch_via_provider(self, enabled: bool) -> dict[str, Any]:
        """"Fetch pages through the search service": honoured only while the active
        provider offers it (`coworker.web.tool.fetch_provider`)."""
        profile = self._web_profile()
        profile["fetch_via_provider"] = bool(enabled)
        self._save_web_profile(profile)
        return {"ok": True, **self.get_web_search()}

    # -- live model catalog (per-provider model-list cache) ----------------------
    # Persisted under prefs["model_catalog"] (see __init__), keyed by provider name:
    # {"fetched_at": iso8601, "models": [CatalogModel.to_dict(), ...], "error": str|None}.
    # A provider with no entry has simply never been fetched (fresh install, or a
    # provider that doesn't support a catalog at all).
    @staticmethod
    def _normalize_catalog_entry(entry: dict[str, Any]) -> dict[str, Any]:
        """Bring a persisted entry up to the current shape. Before 2026-09-09 a FAILED pull
        overwrote `fetched_at` (there was no `failed_at`), so an old entry carrying an
        error has its failure time in the wrong slot: move it, and forget a `fetched_at`
        that never was a success (no models) — otherwise a legacy failure would wait out
        the full TTL instead of the retry window, and Settings would date a list that
        never arrived."""
        out = dict(entry)
        if out.get("error") and not out.get("failed_at"):
            out["failed_at"] = out.get("fetched_at")
            if not out.get("models"):
                out["fetched_at"] = None
        return out

    def _catalog_entry(self, name: str) -> dict[str, Any]:
        return dict(getattr(self, "_model_catalog", {}).get(name) or {})

    # Anthropic (and a few others) list dated ids, `claude-haiku-4-5-20251001`, while the
    # undated `claude-haiku-4-5` is what the API accepts and what the curated matrix carries
    # (upstream OPE-252). The dated id is the same model: it folds into the undated row, and
    # counts as that row being on the key. The company gateway (`aigw`) is exact: it never folds.
    _DATED_ID = re.compile(r"-\d{8}$")

    @classmethod
    def _alias_base(cls, bare: str) -> str:
        return cls._DATED_ID.sub("", bare)

    def _listed_bases(self, ids: Any) -> set[str]:
        return {self._alias_base(str(i)) for i in ids}

    def _catalog_models(self, name: str) -> list[dict[str, Any]]:
        """Cached catalog rows for `name` (empty if never fetched, unsupported, or the
        manager predates the catalog feature — `getattr` guards bare test doubles built
        with `object.__new__`, e.g. test_aigw_gate's `_bare_manager`)."""
        models = getattr(self, "_model_catalog", {}).get(name, {}).get("models")
        return models if isinstance(models, list) else []

    def catalog_context_window(self, model: str) -> Optional[int]:
        """The context window a configured catalog provider reports for `model` (its
        /v1/models metadata), or None. Drives the compaction trigger for custom/relay/
        OpenAI-compatible models the static matrix doesn't carry — injected onto the engine
        so compaction is governed by what the model itself declares, not the 128k fallback.
        Same source as `get_settings().model_context_windows` (`_catalog_metadata`)."""
        try:
            _labels, windows = self._catalog_metadata()
        except Exception:
            return None
        return windows.get(model)

    def catalog_vision(self, model: str) -> Optional[bool]:
        """Whether a configured catalog provider's own /models row says `model` takes
        image input, or None when it said nothing (or the model is not in any cached list).
        Read on every call like `catalog_context_window`, so a catalog refresh applies to
        open sessions without a rebuild."""
        try:
            for name in CATALOG_PROVIDERS:
                if not self._provider_configured(name):
                    continue
                for m in self._catalog_models(name):
                    full_id = m["id"] if name == "openai" else f"{name}:{m['id']}"
                    if full_id == model:
                        vision = m.get("vision")
                        return vision if isinstance(vision, bool) else None
        except Exception:
            return None
        return None

    # -- aigw: the guard's per-person allowlist (GET /gate/models) ----------------
    # The company gateway's guard Worker is an allowlist: a person may call exactly the
    # models their administrator ticked for them, and `GET /gate/models` returns that
    # list. For `aigw` it is therefore the ONLY list — the curated matrix lends listed ids
    # a label and a context window and never adds one of its own. The list is the `aigw`
    # entry of the ordinary model-catalog cache: persisted in prefs (so it survives a
    # restart), replaced only by a successful pull, and kept as-is by a failed one
    # (`_store_model_catalog`) — "the last successfully fetched list" needs no second cache.
    def _aigw_allowed(self) -> Optional[frozenset[str]]:
        """Bare gateway ids ("author/model") this person may call, or None when no pull
        has ever succeeded (fresh sign-in whose first pull has not landed, signed out, or
        a guard that has only ever answered an error). None is "unknown", not "empty":
        nothing under `aigw:` is offered then, but nothing already chosen is declared
        dead either — see `_aigw_default_gone`.

        The one place "is it on the list" is derived; the picker, the suggestions, the
        default-model check, the auto-title sibling and the dynamic-route stand-in all
        read it from here."""
        models = self._catalog_models("aigw")
        if not models:
            return None
        return frozenset(str(m.get("id") or "") for m in models if isinstance(m, dict))

    def _aigw_listed(self, model: str) -> bool:
        """True for a routed `aigw:` id that is on this person's server list. Any other
        provider's id is none of the gateway's business and answers False."""
        if not (model or "").startswith("aigw:"):
            return False
        allowed = self._aigw_allowed()
        return allowed is not None and model[len("aigw:") :] in allowed

    def _aigw_delisted(self, model: Optional[str]) -> bool:
        """True only for a gateway id that a KNOWN list does not carry. The one test every
        reconciliation below goes through, because its three "no" answers are exactly the
        three things that must never be touched: another provider's id, any id while the
        list is unknown (None — no pull has ever succeeded), and a listed id. Not the
        negation of `_aigw_listed`, which is also false for every non-gateway id."""
        model = model or ""
        if not model.startswith("aigw:"):
            return False
        allowed = self._aigw_allowed()
        return allowed is not None and model[len("aigw:") :] not in allowed

    def _aigw_default_gone(self) -> bool:
        """The default model is a gateway model that a successful pull says is no longer
        on this person's list. Deliberately NOT true while the list is unknown (None): a
        pull that has not landed yet says nothing about the default, and declaring it
        dead on every sign-in until the first answer arrives would be a false alarm.

        Nothing is substituted when this turns true (owner call 2026-10-13): the default
        stays what the person chose, `get_settings` reports `model_ready: false` plus
        `model_notice: "default_model_gone"`, and the composer swaps its picker for the
        same chip it shows when no model is connected — the choice goes back to the
        person instead of being made for them."""
        return self._aigw_delisted(self.model)

    def _aigw_shown(self) -> tuple[Any, ...]:
        """Everything a GUI draws from the gateway list, as one comparable value:
        `_store_model_catalog` takes it before and after a pull and pushes
        `models_changed` when the two differ."""
        return (self._aigw_allowed(), self._aigw_default_gone(), self._aigw_pricing())

    def _reconcile_aigw_selections(self) -> bool:
        """Drop every `aigw:` pick saved in PREFS that the server list no longer carries.
        Runs after each successful pull (`_store_model_catalog` is the one place they all
        end: server start, the TTL refresh behind `get_settings` / Settings ▸ Models,
        Refresh, the Test button, and `set_provider` on sign-in). Returns True when prefs
        changed; the caller saves.

        * `models` (custom ids) and `hidden_models` — the de-listed ids are removed
          (`hidden_models` only to keep the file tidy: hiding what is not offered hides
          nothing).
        * `compaction_model`, `autotitle_model`, `guidance_model` and `enhance_model` — a
          de-listed override goes back to "" = auto, the value every reader already treats
          as "no override" (compaction summarises and Enhance prompt rewrites on the
          session's own model, auto-titles use `_utility_model`).

        NOT here: the default model, which is reported (`_aigw_default_gone`) and never
        replaced. The other stores have their own passes — automations and the team
        roster in `_reconcile_aigw_stores`, sessions in `_reconcile_engine_model`. Every
        check is `_aigw_delisted`: other providers' ids are never looked at, and nothing
        happens while the list is unknown."""
        if self._aigw_allowed() is None:
            return False
        changed = False
        for key in ("models", "hidden_models"):
            saved = self._prefs.get(key)
            if not isinstance(saved, list):
                continue
            kept = [
                m for m in saved if not (isinstance(m, str) and self._aigw_delisted(m))
            ]
            if len(kept) == len(saved):
                continue
            logger.info(
                "aigw: dropped %d saved model(s) no longer on the server list from %s",
                len(saved) - len(kept),
                key,
            )
            changed = True
            if kept or key == "models":
                self._prefs[key] = kept
            else:
                self._prefs.pop(key, None)
        for key in (
            "compaction_model",
            "autotitle_model",
            "guidance_model",
            "enhance_model",
        ):
            saved = self._prefs.get(key)
            if isinstance(saved, str) and self._aigw_delisted(saved):
                logger.info(
                    "aigw: %s was %s, no longer on the server list — back to auto",
                    key,
                    saved,
                )
                self._prefs[key] = ""
                changed = True
        return changed

    def _reconcile_aigw_stores(self) -> bool:
        """The same reconciliation for model ids kept outside prefs, each persisted by its
        own store. Runs right after `_reconcile_aigw_selections`; True when anything
        changed.

        * An automation's model override (`ScheduledTask.model`) is cleared, so its next
          run takes `task.model or self.model` — the default — in `_build_task_engine`.
          Written with `TaskStore.set_model`, never `save()`: a reconcile must not
          recompute a schedule that may be about to fire.
        * A team worker's recorded staffing model (`TeamWorker.model`) is blanked. That
          field is a note, not a setting — nothing reads it to choose a model; what a
          worker actually runs on is its session record, which the session pass covers.

        Not touched: the `model` column of the team board's event log and journal
        (`teams.model.Actor.model`). Those rows are an append-only, hash-chained record
        of who did what — rewriting one would break the chain — and the manager never
        fills that field in anyway."""
        if self._aigw_allowed() is None:
            return False
        changed = False
        for task in self.task_store.list():
            if not self._aigw_delisted(task.model):
                continue
            if self.task_store.set_model(task.id, None):
                logger.info(
                    "aigw: automation %s was pinned to %s, no longer on the server "
                    "list — it now follows the default model",
                    task.id,
                    task.model,
                )
                changed = True
        for team_id, actor, old in self.teams.clear_worker_models(self._aigw_delisted):
            logger.info(
                "aigw: team %s worker %s was staffed on %s, no longer on the server "
                "list — cleared the note",
                team_id,
                actor,
                old,
            )
            changed = True
        return changed

    # -- sessions pinned to a model that left the list ----------------------------
    def model_pick_allowed(self, model: Optional[str]) -> bool:
        """May a session be switched TO this model? False only for a gateway id a known
        list does not carry. The socket's `set_model` / `user_message` handler asks before
        applying a pick: the composer sends its visible model with every message, so a
        GUI whose state is one event behind would otherwise re-pin the very id that was
        just reconciled away — and send on it."""
        return not self._aigw_delisted(model)

    def _session_model_target(self, model: Optional[str]) -> Optional[str]:
        """What a session on `model` should be moved to, or None to leave it alone.

        Only a de-listed gateway model is ever moved, and only to the current default.
        When the default is itself gone there is nothing to move to and nothing else is
        picked (same rule as the default: no silent substitution) — the session keeps its
        id and sits in the "choose a model" state `get_settings` already reports
        (`model_ready` false + `model_notice`), where the composer shows no picker and
        refuses to send. `set_default_model` runs this again the moment a usable default
        exists."""
        if not self._aigw_delisted(model) or self._aigw_default_gone():
            return None
        target = self.model or ""
        return target if target and target != model else None

    def _reconcile_engine_model(
        self, session_id: str, engine: TurnEngine, *, at_boundary: bool = False
    ) -> Optional[dict[str, Any]]:
        """Move one live session off a de-listed gateway model, onto the default. Returns
        the `model_changed` payload ({"model", "text"?}) for its viewers, or None when
        nothing changed.

        Never under a running turn: the loop reads `engine.model` per iteration, and a
        turn that starts on one model and finishes on another is exactly what the
        mid-session switch rules exist to prevent. A running session is skipped here and
        picked up by `mark_idle`, its next turn boundary (`at_boundary=True` — the caller
        vouches no turn is on this engine, e.g. it was built a moment ago).

        `switch_model` writes the usual "Model switched to …" marker into a conversation
        that has history, so the transcript shows where it happened. The hand-pick flag
        goes too: the pick it protected no longer exists, and a draft should follow the
        default again."""
        if not at_boundary and self.is_running(session_id):
            return None
        target = self._session_model_target(getattr(engine, "model", None))
        if target is None:
            return None
        old = engine.model
        notice = engine.switch_model(target)
        engine.model_pinned = False
        logger.info(
            "aigw: session %s was on %s, no longer on the server list — switched to "
            "the default %s",
            session_id,
            old,
            target,
        )
        data: dict[str, Any] = {"model": target}
        if notice is not None:
            data["text"] = notice
        return data

    def _persist_model_switch(self, session_id: str, engine: TurnEngine) -> None:
        """Write a reconciled session's new model (and its marker) to its record. Same
        rule as every other bookkeeping save: in place and without reordering Recents
        (`touch=False`), and never for a draft that has no row yet — a setting must not
        conjure a conversation into the sidebar; its first turn writes the row."""
        try:
            if (
                not self.is_draft(engine.messages)
                or self.session_store.load(session_id) is not None
            ):
                self.save(session_id, engine, touch=False)
        except Exception:  # noqa: BLE001 - the switch itself already took effect
            logger.exception("could not persist the model switch for %s", session_id)

    def _reconcile_live_sessions(self) -> list[tuple[str, dict[str, Any]]]:
        """One pass over every loaded session and every re-targeting draft: whatever is
        on a de-listed gateway model and not mid-turn moves to the default, is persisted,
        and is returned as `(session_id, model_changed payload)` for the caller to
        broadcast. Stored sessions that are not loaded are NOT scanned — each is checked
        when it is next built (`get_engine`), so a pull never rewrites the whole
        conversation store."""
        switched: list[tuple[str, dict[str, Any]]] = []
        for session_id, engine in list(self._engines.items()):
            data = self._reconcile_engine_model(session_id, engine)
            if data is not None:
                self._persist_model_switch(session_id, engine)
                switched.append((session_id, data))
        for session_id, carry in list(self._draft_carry.items()):
            target = self._session_model_target(carry.get("model"))
            if target is None:
                continue
            logger.info(
                "aigw: re-targeting draft %s was on %s, no longer on the server list "
                "— switched to the default %s",
                session_id,
                carry.get("model"),
                target,
            )
            carry["model"] = target
            carry.pop("model_pinned", None)
        return switched

    async def _reconcile_live_sessions_async(self) -> None:
        """`_reconcile_live_sessions` on the event loop, then tell each session's viewers.
        On the loop because that is where turns are claimed (`try_mark_running`): checked
        from a pull's daemon thread, "idle" could turn into "running" between the check
        and the switch."""
        for session_id, data in self._reconcile_live_sessions():
            await self.broadcast_session(
                session_id, {"type": "model_changed", "data": data}
            )

    def _kick_session_reconcile(self) -> None:
        """Run the live-session pass from wherever a list or default change just landed
        (a pull's daemon thread, a REST worker thread). With a running server it is
        handed to the loop; without one (tests, headless) there are no concurrent turns
        to race and no sockets to tell, so it runs inline."""
        loop = getattr(self, "_loop", None)
        if loop is None:
            self._reconcile_live_sessions()
            return
        coro = self._reconcile_live_sessions_async()
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception:  # noqa: BLE001 - a closed loop at shutdown is not an error
            coro.close()
            logger.debug("aigw: could not schedule the session reconcile", exc_info=True)

    def _reconcile_session_at_boundary(self, session_id: str) -> None:
        """`mark_idle`'s hook: the turn that kept this session out of the last pass has
        ended, so apply the switch now and tell its viewers."""
        engine = self._engines.get(session_id)
        if engine is None:
            return
        data = self._reconcile_engine_model(session_id, engine)
        if data is None:
            return
        self._persist_model_switch(session_id, engine)
        loop = getattr(self, "_loop", None)
        if loop is None:
            return
        coro = self.broadcast_session(session_id, {"type": "model_changed", "data": data})
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception:  # noqa: BLE001
            coro.close()

    def _bind_provider_client(self, name: str, client: Any) -> None:
        """Router `on_build` hook: hand a freshly built provider client what only the
        manager holds. Today that is one thing — the gateway provider's reader for this
        person's model list, which gates its dynamic-route re-send."""
        if name == "aigw":
            bind = getattr(client, "bind_allowed_models", None)
            if callable(bind):
                bind(self._aigw_allowed)

    def _announce_models_changed(self) -> None:
        """Tell open GUIs (the app-wide /ws/events stream) to re-read their settings: the
        gateway list just changed under them, typically from a background pull nobody was
        watching. Without it the composer keeps offering what it loaded at startup until
        the person happens to visit Settings. Best-effort and thread-safe — pulls run on
        daemon threads, and a manager with no running loop (tests, headless) just skips."""
        loop = getattr(self, "_loop", None)
        if loop is None:
            return
        coro = self.broadcast_event({"type": "models_changed"})
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception:  # noqa: BLE001 - a closed loop at shutdown is not an error
            coro.close()
            logger.debug("models_changed: could not notify event clients", exc_info=True)

    @staticmethod
    def _catalog_age(stamp: Any) -> Optional[float]:
        """Seconds since an ISO-8601 stamp, or None when absent/unparseable."""
        from datetime import datetime, timezone

        try:
            return (
                datetime.now(timezone.utc) - datetime.fromisoformat(stamp)
            ).total_seconds()
        except (TypeError, ValueError):
            return None

    def _catalog_is_stale(self, name: str) -> bool:
        """No entry yet → stale. `fetched_at` is the last SUCCESSFUL pull and holds for
        MODEL_CATALOG_TTL (AIGW_CATALOG_TTL for the company gateway). `failed_at` is the latest failure since then and, while set,
        governs instead: retry on MODEL_CATALOG_RETRY, so a fixed key or a recovered
        outage is noticed within minutes while an outage isn't hammered on every settings
        load. Neither stamp parseable → stale."""
        entry = getattr(self, "_model_catalog", {}).get(name)
        if not entry:
            return True
        failed = self._catalog_age(entry.get("failed_at"))
        if failed is not None:
            return failed > self.MODEL_CATALOG_RETRY
        fetched = self._catalog_age(entry.get("fetched_at"))
        ttl = self.AIGW_CATALOG_TTL if name == "aigw" else self.MODEL_CATALOG_TTL
        return fetched is None or fetched > ttl

    def _catalog_status(self, name: str) -> dict[str, Any]:
        """Settings-pane-facing summary of a provider's catalog state. `pending` = a
        background pull is running right now. `get_providers` starts one for a stale or
        never-fetched provider *inside the same request*, so the first answer after an
        upgrade would otherwise read "no catalog, no error" — a state the GUI used to
        render as nothing at all (no status line, no Refresh; owner-hit 2026-09-09 on a
        colleague's machine). With the flag the GUI shows "fetching…" and asks again."""
        entry = getattr(self, "_model_catalog", {}).get(name) or {}
        models = entry.get("models") if isinstance(entry.get("models"), list) else []
        return {
            "supported": supports_catalog(name),
            "fetched_at": entry.get("fetched_at"),  # last SUCCESSFUL pull
            "error": entry.get("error"),  # latest failure since then, if any
            "failed_at": entry.get("failed_at"),
            "live": bool(models),
            "count": len(models),
            "pending": name in getattr(self, "_catalog_inflight", ()),
        }

    def _probe_credentials(
        self, name: str, fields: Optional[dict[str, Any]] = None
    ) -> tuple[str, dict[str, Any], Optional[str]]:
        """Merge explicit form `fields` → the stored profile → env (same precedence
        `verify_provider` always used), plus the relay/oauth-token injection real calls
        need. Returns `(api_key, merged_fields, error)` — `error` is a user-facing string
        when a required field is missing, else None. Shared by `verify_provider` and the
        catalog fetch path (`_fetch_model_catalog`), which need the exact same credentials
        a live call would use.
        """
        d = get_descriptor(name)
        if d is None:
            return "", {}, f"unknown provider: {name}"
        fields = fields or {}
        profile = self.secrets.get(f"provider:{name}") or {}
        merged: dict[str, Any] = {}
        for f in d.fields:
            val = fields.get(f.key) or profile.get(f.key) or ""
            if isinstance(val, str):
                val = val.strip()
            if val:
                merged[f.key] = val
        api_key = merged.get("api_key", "")
        if not api_key and d.env_key:
            api_key = os.environ.get(d.env_key, "").strip()
        has_key_field = any(f.key == "api_key" for f in d.fields)
        if d.needs_key and has_key_field and not api_key:
            return api_key, merged, "Enter an API key to test."
        if d.needs_key and not has_key_field:
            # Multi-field cloud providers (Bedrock): required fields must be present;
            # actual credentials may be ambient (~/.aws, ADC) and are checked by the call.
            missing = [f.label for f in d.fields if f.required and not merged.get(f.key)]
            if missing:
                return api_key, merged, "missing: " + ", ".join(missing)
        elif d.needs_key and has_key_field:
            # A keyed provider can still declare its OWN extra required field the wire
            # call never touches (custom's display_name — nothing sends it to the
            # endpoint). Without this, a passing Test auto-saves via set_provider, which
            # silently no-ops on that same missing field (its own "missing:" check) while
            # the GUI still flashes green — Test would lie about having saved anything.
            # base_url is excluded: verify_provider_key/list_provider_models own that
            # guard, with a message aimed at "why did my URL-less Test fail" rather than a
            # generic list.
            other_required = [
                f.label
                for f in d.fields
                if f.required
                and f.key not in ("api_key", "base_url")
                and not merged.get(f.key)
            ]
            if other_required:
                return api_key, merged, "missing: " + ", ".join(other_required)
        if name == "gemini":
            # Not a descriptor field (nothing types it into a form), so the merge loop above
            # never picks it up — but the relay refuses an unauthenticated probe, so a live
            # call would fail for a correctly configured colleague without it.
            from ..providers.gemini_provider import resolve_relay_token

            merged["relay_token"] = resolve_relay_token(self.secrets) or ""
        if name == "aigw":
            # Same reason as the relay above: the OAuth session is not a form field, and
            # a live call has to use the credential a real call would use — otherwise a
            # colleague who signed in (and typed nothing) gets told to sign in.
            from .. import aigw_auth

            merged["oauth_token"] = aigw_auth.access_token(self.secrets) or ""
            # Also not a form field: the label the provider stamps into cf-aig-metadata
            # (stored from the guard's answer — see `_remember_aigw_caller`). Test stamps
            # the same label a real call would, or the Test traffic lands nameless in
            # user-insights while turns land named.
            merged["display_name"] = str(profile.get("display_name") or "")
        return api_key, merged, None

    def _catalog_provider_title(self, d: ProviderDescriptor, merged: dict[str, Any]) -> str:
        """The custom endpoint has no vendor title — its own display_name IS the title
        (guaranteed present by the time `_probe_credentials` returns without an error,
        since it's a required field checked there)."""
        if d.name == "custom":
            return str(merged.get("display_name") or d.title)
        return d.title

    def _fetch_model_catalog(
        self,
        name: str,
        fields: Optional[dict[str, Any]] = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """The one network entry point for a provider's model catalog. Resolves
        credentials the same way a live call would (`_probe_credentials`), then asks the
        registry to fetch + parse. Never raises. `refresh` marks an explicit user action;
        ordinary TTL / startup pulls leave it false so shared upstream caches still work."""
        d = get_descriptor(name)
        if d is None:
            return {"ok": False, "error": f"unknown provider: {name}"}
        if not supports_catalog(name):
            return {
                "ok": False,
                "error": f"{d.title} has no model list API.",
                "unsupported": True,
            }
        api_key, merged, error = self._probe_credentials(name, fields)
        if error:
            return {"ok": False, "error": error}
        return list_provider_models(
            name,
            api_key=api_key,
            base_url=merged.get("base_url"),
            fields=merged,
            timeout=self.MODEL_CATALOG_TIMEOUT,
            provider_title=self._catalog_provider_title(d, merged),
            refresh=refresh,
        )

    def _remember_aigw_caller(self, name: str) -> None:
        """Store the display name the guard named for this person on the gateway provider's
        profile (`aigw_auth.set_display_name`). That profile slot is what the provider's
        existing cf-aig-metadata pipeline has been waiting for: it sends the label on every
        request, and the gateway's user-insights page finally has a name to filter and
        group by (the page showed nameless traffic because nothing ever set the slot — the
        Access token is opaque, so only the guard can say who the caller is). The guard
        overwrites this label server-side with the same roster name anyway — the client
        value matters for self-hosted gateways without the guard and as a readable label
        while the profile is open. Best-effort: a profile that cannot be read or written
        costs the label, never the model list that arrived with it. Only a CHANGED value
        invalidates the cached client (an unchanged one still carries the old label).
        """
        name = name.strip()
        if not name:
            return
        try:
            from ..aigw_auth import set_display_name

            if set_display_name(self.secrets, name):
                self._refresh_provider("aigw")
        except Exception:  # noqa: BLE001 - attribution label, never the list itself
            logger.debug("aigw: could not store caller display name", exc_info=True)

    def _store_model_catalog(self, name: str, result: dict[str, Any]) -> None:
        """Persist a fetch outcome: success replaces the cached models outright and stamps
        `fetched_at`; a failure keeps whatever models were already cached (an outage
        shouldn't empty a picker that was working a minute ago) and records the error
        under its own `failed_at`; "unsupported" (a provider that lost catalog support,
        or never had it) drops the entry entirely.

        For `aigw` the cached models ARE the person's allowlist (`_aigw_allowed`), so the
        failure rule above is load-bearing rather than cosmetic: a failed pull — a network
        outage, 503 `gate_unavailable`, even 502 `catalog_unavailable` — leaves the last
        successfully fetched list in force and never falls back to the matrix. A success
        is also the moment everything that remembers a gateway model is reconciled
        against the new list: prefs (`_reconcile_aigw_selections`), automations and the
        team roster (`_reconcile_aigw_stores`), loaded sessions (`_kick_session_reconcile`)."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        gateway_pull = name == "aigw" and bool(result.get("ok"))
        if gateway_pull:
            # The guard names the caller in the same answer (`caller_name`, from the
            # admin-maintained roster): store it before anything else on this path can
            # raise, so one successful pull is enough to land the label.
            self._remember_aigw_caller(str(result.get("caller_name") or ""))
        # What open GUIs render from this list: the ids, whether the default survived, and
        # the price / tier each row shows. Same ids with new prices (the guard gaining the
        # fields, an administrator re-pricing or re-tiering a model) is a change too.
        before = self._aigw_shown() if gateway_pull else None
        with self._catalog_lock:
            if result.get("unsupported"):
                self._model_catalog.pop(name, None)
            elif result.get("ok"):
                self._model_catalog[name] = {
                    "fetched_at": now,
                    "models": result.get("models") or [],
                    "error": None,
                    "failed_at": None,
                }
            else:
                # `fetched_at` stays what it was — the last time the list actually came
                # back. A failure used to overwrite it, so Settings read "updated just
                # now" over a pull that had just failed (owner-hit 2026-09-09: nvidia and
                # custom both said "updated 3h ago" about a ConnectError).
                entry = dict(self._model_catalog.get(name) or {})
                entry["models"] = entry.get("models") or []
                entry["error"] = result.get("error")
                entry["failed_at"] = now
                self._model_catalog[name] = entry
            self._prefs["model_catalog"] = dict(self._model_catalog)
        reconciled = False
        if gateway_pull:
            # Same prefs write as the catalog itself, so a crash between the two cannot
            # leave a new list next to picks it has already disowned.
            reconciled = self._reconcile_aigw_selections()
        try:
            self._save_prefs()
        except OSError:
            logger.debug("model catalog: failed to persist prefs", exc_info=True)
        if gateway_pull:
            # Everything else that remembers a model id: automations and the team roster
            # (their own stores), then loaded sessions. Contained — a store that cannot
            # be written must not cost the person the list that just arrived.
            try:
                reconciled = self._reconcile_aigw_stores() or reconciled
            except Exception:  # noqa: BLE001
                logger.exception("aigw: reconciling automations / teams failed")
            try:
                self._kick_session_reconcile()
            except Exception:  # noqa: BLE001 - inline when no loop runs; same containment
                logger.exception("aigw: reconciling loaded sessions failed")
        if gateway_pull and (reconciled or before != self._aigw_shown()):
            self._announce_models_changed()

    def refresh_model_catalog(
        self, name: str, fields: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Synchronous fetch + persist, for the "refresh now" route and `set_provider`'s
        auto-add. Returns enough for the GUI to update in place without a second round trip."""
        d = get_descriptor(name)
        if d is None:
            return {"ok": False, "error": f"unknown provider: {name}"}
        if not supports_catalog(name):
            return {
                "ok": False,
                "error": f"{d.title} has no model list API.",
                "unsupported": True,
                "provider": name,
            }
        if not fields and not self._provider_configured(name):
            return {"ok": False, "error": "not configured"}
        result = self._fetch_model_catalog(name, fields, refresh=True)
        self._store_model_catalog(name, result)
        out: dict[str, Any] = {
            "ok": bool(result.get("ok")),
            "provider": name,
            "catalog": self._catalog_status(name),
            "suggested_models": self._suggested_models(name),
        }
        if not result.get("ok") and result.get("error"):
            out["error"] = result["error"]
        return out

    def kick_catalog_refresh(self, name: str) -> None:
        """Start one daemon-thread catalog fetch for `name`, TTL/retry window ignored;
        concurrent calls (another settings-load racing in) no-op via `_catalog_inflight`.
        Never raises, never blocks the caller. Callers: `get_providers` (stale cache),
        `warm_model_catalogs` (server start), and the relay sign-in callback in app.py —
        signing in is what makes the relay answer `/v1beta/models` at all, and a "not
        signed in" failure recorded minutes earlier must not sit out its retry window."""
        if not self._provider_configured(name) or not supports_catalog(name):
            return
        with self._catalog_lock:
            if name in self._catalog_inflight:
                return
            self._catalog_inflight.add(name)

        def work() -> None:
            try:
                result = self._fetch_model_catalog(name)
                self._store_model_catalog(name, result)
            except Exception:  # noqa: BLE001 - best-effort background refresh
                logger.debug("model catalog refresh failed for %s", name, exc_info=True)
            finally:
                with self._catalog_lock:
                    self._catalog_inflight.discard(name)

        threading.Thread(
            target=work, name=f"catalog-refresh-{name}", daemon=True
        ).start()

    def _catalog_wants_refresh(self, name: str, configured: bool) -> bool:
        """Whether a background pull is due: a configured provider with a model-list API
        whose cache is missing or past its TTL (a recorded failure retries on the shorter
        MODEL_CATALOG_RETRY). One predicate for `get_providers` and `warm_model_catalogs`."""
        return configured and supports_catalog(name) and self._catalog_is_stale(name)

    def warm_model_catalogs(self) -> list[str]:
        """Server start: kick a pull for every configured provider whose catalog is stale
        or was never fetched. Until 2026-09-09 opening Settings ▸ Models was the ONLY
        trigger, so a colleague who had set Gemini up before the catalog feature shipped
        (v0.4.7) reached that page to a first answer of "not fetched yet" — and, with no
        second look, never saw the list land. Returns the providers kicked (logs/tests)."""
        kicked: list[str] = []
        for d in provider_descriptors():
            profile = self.secrets.get(f"provider:{d.name}") or {}
            if self._catalog_wants_refresh(d.name, descriptor_configured(d, profile)):
                self.kick_catalog_refresh(d.name)
                kicked.append(d.name)
        return kicked

    # -- model providers (OpenAI, Ollama, …) ------------------------------------
    def get_providers(self) -> list[dict[str, Any]]:
        """Descriptor + per-provider status for the Settings UI. Never returns secret values;
        non-secret field values (e.g. the Ollama base URL) ARE returned so the form can prefill.
        """
        out: list[dict[str, Any]] = []
        for d in provider_descriptors():
            profile = self.secrets.get(f"provider:{d.name}") or {}
            configured = descriptor_configured(d, profile)
            if self._catalog_wants_refresh(d.name, configured):
                self.kick_catalog_refresh(d.name)
            values = {
                f.key: profile.get(f.key)
                for f in d.fields
                if not f.secret and profile.get(f.key)
            }
            row = {
                **d.to_dict(),
                "configured": configured,
                "values": values,
                "suggested_models": self._suggested_models(d.name),
                "catalog": self._catalog_status(d.name),
                # Key hygiene for the Settings pane: when the key was saved (date, stamped
                # by set_provider) and when the provider last served a completion (epoch,
                # stamped by the router's on_use hook). Absent for env-only config.
                "key_set_at": profile.get("key_set_at"),
                "last_used_at": (self._prefs.get("provider_last_used") or {}).get(
                    d.name
                ),
            }
            if d.name == "gemini":
                # The relay refuses a key without a login and a login without a key
                # (README: "缺一样都不行"). "configured" only means the key is there, so
                # the card said "✓ Connected" while the very next request would fail
                # with "not signed in" (audit 2026-09-10). Say which half is missing.
                from ..providers.gemini_provider import resolve_relay_token

                row["needs_signin"] = configured and not bool(
                    resolve_relay_token(self.secrets)
                )
            if d.auth == "oauth":
                # Sign-in state instead of key state; the token values themselves
                # never leave the SecretStore.
                row["signed_in"] = configured
                row["account"] = profile.get("account_email") or profile.get(
                    "account_id"
                )
                if d.name == "openai-codex":
                    row["authorizing"] = self._codex_authorizing
                    row["last_error"] = self._codex_error
            if d.name == "custom" and profile.get("display_name"):
                # The one field that isn't sent straight to the endpoint: the person's own
                # name for it, threaded through to the provider list and the card header so
                # the gallery reads "Acme Gateway" instead of the generic descriptor title.
                row["title"] = profile["display_name"]
            out.append(row)
        return out

    def pick_native_folder(self) -> dict[str, Any]:
        """Open the OS folder picker FROM THE SIDECAR — the browser GUI can't obtain absolute
        paths from web file dialogs, but the sidecar is local and can (the desktop shell uses
        Tauri's own picker instead). Blocking until pick/cancel; callers run it off-thread.
        """
        import subprocess
        import sys

        if sys.platform == "darwin":
            # No "System Events" activate step: that Apple Event needs Automation TCC
            # permission (a one-time consent prompt the FIRST time it fires, and a denial
            # is silent — the dialog just never appears). `choose folder` is StandardAdditions
            # — osascript's own built-in dialog primitive — and never crosses into another
            # app's automation, so it needs no such grant. Trade-off: the dialog may not
            # steal focus from whatever app the user was last in.
            cmd = [
                "osascript",
                "-e",
                'POSIX path of (choose folder with prompt "Give the coworker access to a folder")',
            ]
        elif sys.platform == "win32":
            # WinForms folder dialog via PowerShell — no extra deps. -STA is required
            # (the dialog silently fails in the default MTA apartment).
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
                "$f.Description = 'Give the coworker access to a folder'; "
                "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) "
                "{ [Console]::Out.Write($f.SelectedPath) }"
            )
            cmd = ["powershell.exe", "-NoProfile", "-STA", "-Command", ps]
        else:
            # Linux: zenity when present; otherwise the GUI's paste-a-path input remains.
            cmd = ["zenity", "--file-selection", "--directory"]
        try:
            out = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=300,
                **procutil.popen_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return {"ok": False, "error": "no native folder picker available"}
        path = (out.stdout or "").strip()
        if out.returncode != 0 or not path:
            return {"ok": False, "canceled": True}
        return {"ok": True, "path": path}

    def _note_provider_use(self, name: str) -> None:
        """Router on_use hook: remember when a provider last served a completion. Persisted
        THROTTLED (once per provider per minute) — this fires on every model call, from engine
        threads, and prefs.json isn't a place for a write-per-token-of-work."""
        import time

        now = time.time()
        used = self._prefs.setdefault("provider_last_used", {})
        if now - float(used.get(name) or 0) < 60:
            return
        used[name] = now
        try:
            self._save_prefs()
        except OSError:
            pass

    # Suggestions for the OpenAI-compatible vendor providers (checked against vendor docs
    # 2026-07-04; refresh alongside `recommended_model` in providers/registry.py).
    COMPAT_MODELS = {
        "zai": ["glm-5.2", "glm-4.6"],
        "deepseek": ["deepseek-v4-flash", "deepseek-v4-pro"],
        "kimi": ["kimi-k2.6", "kimi-k2.5"],
        "minimax": ["MiniMax-M2.5", "MiniMax-M2.5-highspeed", "MiniMax-M3"],
        "qwen": ["qwen3-max", "qwen3-coder-plus", "qwen-plus"],
        "xai": ["grok-4.3", "grok-4"],
        "mistral": ["mistral-large-latest", "mistral-small-latest"],
        # The company NVIDIA NIM relay serves the whole NIM catalog, but Kimi K3 is the
        # one it defaults to and the only one anyone here asked for — keep the datalist
        # to what the relay's README vouches for.
        "nvidia": ["moonshotai/kimi-k3"],
    }

    def _suggested_models(self, name: str) -> list[str]:
        """Bare model-name suggestions for the 'add model' form (datalist), per provider.
        Ollama → live `/api/tags` (best-effort); a catalog-supported provider with a live
        pull → curated matrix ids confirmed still live, topped up with everything else the
        catalog listed; everyone else → the curated matrix, topped up with the
        compat-vendor extras the matrix doesn't vouch for.

        The company gateway (`aigw`) has no "everyone else" branch: with no server list
        there is nothing to suggest — the matrix must not stand in for a list the guard
        has not given this person (`_aigw_allowed`). The card's catalog status row says
        why it is empty."""
        if name == "ollama":
            return [m.split(":", 1)[-1] for m in self._ollama_models()]
        from ..providers.matrix import models_for_provider

        live = [m["id"] for m in self._catalog_models(name)]
        if live:
            curated = models_for_provider(name)
            if name == "aigw":
                known = [m for m in curated if m in live]
                return list(dict.fromkeys([*known, *live]))
            # A dated listing id folds into its curated undated row (one row, the listing
            # still says it is on the key); a dated id with no curated twin stays its own.
            live_bases = self._listed_bases(live)
            known = [m for m in curated if m in live or self._alias_base(m) in live_bases]
            known_bases = {self._alias_base(m) for m in known}
            rest = [
                i
                for i in live
                if i in known or self._alias_base(i) not in known_bases
            ]
            return list(dict.fromkeys([*known, *rest]))
        if name == "aigw":
            return []
        return list(
            dict.fromkeys(
                [*models_for_provider(name), *self.COMPAT_MODELS.get(name, [])]
            )
        )

    def set_provider(
        self, name: str, fields: Optional[dict[str, Any]]
    ) -> dict[str, Any]:
        """Store a provider's config in its `provider:<name>` SecretStore profile and rebuild
        its cached client. Merges provided fields into any existing profile."""
        d = get_descriptor(name)
        if d is None:
            return {"ok": False, "error": f"unknown provider: {name}"}
        fields = fields or {}
        profile = dict(self.secrets.get(f"provider:{name}") or {})
        for f in d.fields:
            if f.key not in fields:
                continue
            val = fields.get(f.key)
            if isinstance(val, str):
                val = val.strip()
            if val:
                profile[f.key] = val
            elif not f.required:
                profile.pop(f.key, None)
        missing = [f.label for f in d.fields if f.required and not profile.get(f.key)]
        if missing:
            return {"ok": False, "error": "missing: " + ", ".join(missing)}
        # A (re)pasted key stamps its save date — Settings shows "key added <date>" so stale
        # keys are visible. Endpoint-only saves keep the original stamp.
        if isinstance(fields.get("api_key"), str) and fields["api_key"].strip():
            from datetime import date

            profile["key_set_at"] = date.today().isoformat()
        self.secrets.put(f"provider:{name}", profile)
        self._refresh_provider(name)
        # Freshly-configured credentials are exactly when a catalog pull is most worth
        # doing synchronously: the very next thing this call decides (whether the
        # recommended model is actually available) benefits from knowing the REAL list
        # rather than the static matrix.
        pulled: Optional[dict[str, Any]] = None
        if supports_catalog(name):
            pulled = self.refresh_model_catalog(name)
        # Convenience: if the provider recommends a model and it's actually available, add it to
        # the curated list so it shows up in the composer right after configuring the provider.
        rec = d.recommended_model
        added: Optional[str] = None
        suggested: list[str] = []
        if rec:
            if pulled is not None and pulled.get("ok"):
                rec_available = rec in {m["id"] for m in self._catalog_models(name)}
            else:
                suggested = self._suggested_models(name)
                rec_available = rec in suggested
            if rec_available:
                # OpenAI models stay bare (the router's default); others carry their prefix.
                added = rec if name == "openai" else f"{name}:{rec}"
            elif name == "ollama" and suggested:
                # Ollama offers whatever the user pulled — the recommended model may not be one.
                added = f"ollama:{suggested[0]}"
            if added:
                self.add_model(added)
        # First working provider wins the default: if the current default model belongs to a
        # provider with no usable config (the fresh-install gpt-5.6-sol case), switch the default to
        # this provider's model. A default that already works is never stolen.
        if added and not self.model_selectable(self.model):
            self.set_default_model(added)
        return {
            "ok": True,
            "provider": name,
            "recommended_model": rec,
            "catalog": self._catalog_status(name),
        }

    def remove_provider(self, name: str) -> dict[str, Any]:
        """Forget a provider's stored config (Settings ▸ Models "Remove key"). The
        `provider:<name>` profile's key, endpoint and key_set_at go, so the provider reads
        as never configured. Curated models stay; they just gray out until a new key.

        Two providers keep a LOGIN in the same profile, and "remove key" must not throw
        that away with it (audit 2026-09-10): Gemini's relay sign-in (relay_* fields —
        the key is the person's, the login is who they are; dropping both silently was a
        surprise the confirm dialog never mentioned), and the AI Gateway, which has no key
        at all — its only credential IS the sign-in, so removing it is its sign-out.
        Retired providers are rejected without changing their profiles.
        The cached model catalog goes too (an unconfigured card must not keep showing a
        list as if live), and a default model left pointing at this provider moves on.
        """
        d = get_descriptor(name)
        if d is None:
            return {"ok": False, "error": f"unknown provider: {name}"}
        if name == "aigw":
            from .. import aigw_auth

            aigw_auth.logout(self.secrets)
        else:
            profile = dict(self.secrets.get(f"provider:{name}") or {})
            kept = {k: v for k, v in profile.items() if k.startswith("relay_")}
            if kept:
                self.secrets.put(f"provider:{name}", kept)
            else:
                self.secrets.delete(f"provider:{name}")
        self._forget_model_catalog(name)
        self._refresh_provider(name)
        self.ensure_default_model_available()
        return {"ok": True, "provider": name}

    def _forget_model_catalog(self, name: str) -> None:
        """Drop a provider's cached live catalog (memory + prefs) — for a provider that
        just lost its credentials, the list would otherwise keep rendering as live."""
        with self._catalog_lock:
            self._model_catalog.pop(name, None)
            self._prefs["model_catalog"] = dict(self._model_catalog)
        try:
            self._save_prefs()
        except OSError:
            logger.debug("model catalog: failed to persist prefs", exc_info=True)

    def ensure_default_model_available(self) -> bool:
        """If the default model's provider is no longer configured, move the default to
        the first curated model whose provider still is. Returns True when it moved.

        Without this, removing a key or signing out of the gateway left `model_ready`
        false for EVERY session — the composer swaps its picker for "No model connected"
        and refuses to send — even with another provider connected and ready (audit
        2026-09-10). A default nobody can call is not a default."""
        if self._provider_configured(self._model_provider(self.model)):
            return False
        if self._model_provider(self.model) == "ollama" and self._ollama_alive():
            return False
        for candidate in self._curated_models():
            provider = self._model_provider(candidate)
            if provider == "ollama":
                if self._ollama_alive():
                    break
                continue
            if self._provider_configured(provider):
                break
        else:
            return False
        if candidate == self.model:
            return False
        self.model = candidate
        self._prefs["default_model"] = candidate
        self._save_prefs()
        return True

    # -- ChatGPT-subscription provider (OAuth, no key) ---------------------------
    def begin_codex_signin(self) -> None:
        """Flag `authorizing` BEFORE the background sign-in task starts, so the GUI's
        first poll after the button press already shows it (same reasoning as
        begin_mcp_connect)."""
        self._codex_authorizing = True
        self._codex_error = None

    async def codex_signin(self) -> dict[str, Any]:
        """Run the interactive browser sign-in and store the tokens. Long-running
        (the user completes it in the browser) — routes run it as a background task
        and the GUI polls codex_status for the flip."""
        from ..providers import codex_auth

        self._codex_authorizing = True
        self._codex_error = None
        try:
            result = await codex_auth.sign_in(self.secrets)
        except Exception as exc:
            self._codex_error = str(exc)
            return {"ok": False, "error": str(exc)}
        finally:
            self._codex_authorizing = False
        try:
            self._refresh_provider("openai-codex")
            # Same convenience as set_provider: surface the recommended model right away,
            # and win the default when the current default's provider isn't usable.
            added = "openai-codex:gpt-5.6-sol"
            self.add_model(added)
            if not self._provider_configured(self._model_provider(self.model)):
                self.set_default_model(added)
        except Exception as exc:
            # Tokens are already saved at this point (the user IS signed in) — only
            # this convenience follow-up (recommended model, default promotion)
            # failed. Same _codex_error channel as the sign-in failure above. What
            # tells this apart from a bare sign-in failure is `codex_status()`'s
            # `signed_in=True` alongside a non-empty `last_error` — a plain sign-in
            # failure never gets that far, since no tokens were saved. This string
            # reaches the GUI as-is (no i18n pass); the bilingual "signed in, setup
            # incomplete" framing around it lives in the frontend's wrapper string,
            # not in this text, so no extra prefix is needed here.
            logger.warning("codex sign-in: post-signin setup failed", exc_info=True)
            self._codex_error = str(exc) or exc.__class__.__name__
        return result

    def codex_status(self) -> dict[str, Any]:
        from ..providers import codex_auth

        store = codex_auth.CodexTokenStore(self.secrets)
        return {
            "signed_in": store.signed_in(),
            "account": store.account_label(),
            "authorizing": self._codex_authorizing,
            "last_error": self._codex_error,
            "authorize_url": codex_auth.last_authorize_url,
        }

    def codex_signout(self) -> dict[str, Any]:
        from ..providers import codex_auth

        had_tokens = codex_auth.CodexTokenStore(self.secrets).clear()
        self._codex_error = None
        self._refresh_provider("openai-codex")
        self.ensure_default_model_available()
        return {"ok": True, "had_tokens": had_tokens}

    def verify_provider(
        self, name: str, fields: Optional[dict[str, Any]]
    ) -> dict[str, Any]:
        """Test a provider's credentials with a live read-only call, WITHOUT persisting them, so
        onboarding can offer a "Test" button. Falls back to stored/env values when the form left
        a field blank (e.g. testing an already-configured provider).

        For a catalog-supported provider, Test doubles as a catalog pull: the same call
        that validates the key also fetches (and, on success, caches) its live model list
        — no separate round trip once the provider is already saved. A non-JSON or empty
        response with a 2xx status still counts as a passing Test (the credentials ARE
        good; there's just no catalog to show for it) — see `list_provider_models`'s
        `http_ok` marker.
        """
        d = get_descriptor(name)
        if d is None:
            return {"ok": False, "error": f"unknown provider: {name}"}
        if d.auth == "oauth":
            # No key form — verify from the stored token set (signed-out / expired / OK).
            from ..providers import codex_auth

            return codex_auth.verify(self.secrets)
        api_key, merged, error = self._probe_credentials(name, fields)
        if error:
            return {"ok": False, "error": error}
        if name == "aigw":
            # The gateway's Test is two requests inside `_verify_aigw`: it reads this
            # person's list to learn which model it may probe with (`probe`), then runs a
            # real sub-cent completion on it (the only probe that exercises Access + the
            # /compat prefix rule + Unified Billing at once). A person with no list, or a
            # guard that cannot read its config, fails the Test with the guard's own
            # sentence. Only AFTER a pass is the list pulled into the catalog cache (owner
            # call 2026-09-23: the list comes with a passing Test) — a second GET of the
            # same endpoint, kept separate so `verify_provider_key` stays a plain
            # {ok, error} probe. If that pull fails the Test still passes — the
            # credentials are good — and its error lands in the catalog status row, where
            # Refresh retries it; the previously fetched list stays in force.
            probe = verify_provider_key(
                name, api_key=api_key, base_url=merged.get("base_url", ""), fields=merged
            )
            if not probe.get("ok"):
                return probe
            listed = list_provider_models(
                name,
                api_key=api_key,
                base_url=merged.get("base_url", ""),
                fields=merged,
                timeout=self.MODEL_CATALOG_TIMEOUT,
                provider_title=self._catalog_provider_title(d, merged),
                refresh=True,
            )
            self._store_model_catalog(name, listed)
            return {"ok": True}
        if supports_catalog(name):
            listed = list_provider_models(
                name,
                api_key=api_key,
                base_url=merged.get("base_url", ""),
                fields=merged,
                timeout=self.MODEL_CATALOG_TIMEOUT,
                provider_title=self._catalog_provider_title(d, merged),
            )
            if not listed.get("unsupported"):
                if listed.get("ok"):
                    self._store_model_catalog(name, listed)
                    return {"ok": True}
                if listed.get("http_ok"):
                    return {"ok": True}
                return {"ok": False, "error": listed.get("error", "")}
        return verify_provider_key(
            name, api_key=api_key, base_url=merged.get("base_url", ""), fields=merged
        )

    def _model_provider(self, model: str) -> str:
        """The provider a model string routes to (known `prefix:` or the OpenAI default)."""
        if ":" in (model or ""):
            prefix = model.split(":", 1)[0]
            if prefix in RETIRED_PROVIDERS or get_descriptor(prefix) is not None:
                return prefix
        return "openai"

    def _provider_configured(self, name: str) -> bool:
        d = get_descriptor(name)
        if d is None:
            return False
        return descriptor_configured(d, self.secrets.get(f"provider:{name}") or {})

    def model_selectable(self, model: str) -> bool:
        """Can this machine run `model` right now? Its provider has a key — or, for the
        keyless Ollama, a local Ollama answers (cached liveness probe)."""
        provider = self._model_provider(model)
        if provider == "ollama":
            return self._ollama_alive()
        return self._provider_configured(provider)

    # -- settings / prefs (model API key, default model, onboarding) -------------
    def _prefs_path(self) -> Path:
        return self._data_base / "prefs.json"

    def _load_prefs(self) -> dict[str, Any]:
        try:
            return json.loads(self._prefs_path().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_prefs(self) -> None:
        with self._prefs_lock:
            path = self._prefs_path()
            tmp = path.parent / (path.name + ".tmp")
            tmp.write_text(json.dumps(self._prefs, indent=2), encoding="utf-8")
            os.replace(tmp, path)

    # -- direct-message routing -------------------------------------------------
    # PER CONNECTOR, with a shared fallback. One global slot meant WeChat, Slack and
    # Telegram DMs all landed in whichever session claimed it first — so a WeChat
    # message could silently arrive in a session opened for Slack, and the picker gave
    # no hint that the platforms shared a slot. They are different conversations with
    # different people; they get different sessions.
    _DM_ANY = "*"  # the fallback slot: connectors with no route of their own

    def dm_session(self, platform: Optional[str] = None) -> Optional[str]:
        """The session a DM routes to — this connector's, else the shared fallback."""
        routes = self._prefs.get("dm_sessions") or {}
        if platform:
            own = routes.get(platform)
            if own:
                return str(own)
        # Legacy single-slot pref, still honoured as the fallback.
        return str(routes.get(self._DM_ANY) or self._prefs.get("dm_session") or "") or None

    def set_dm_session(
        self, session_id: Optional[str], platform: Optional[str] = None
    ) -> dict[str, Any]:
        """Designate (or clear, with a falsy id) the session handling a connector's DMs.
        With no platform this sets the shared fallback."""
        sid = (session_id or "").strip()
        key = platform or self._DM_ANY
        routes = dict(self._prefs.get("dm_sessions") or {})
        if sid:
            routes[key] = sid
        else:
            routes.pop(key, None)
        self._prefs["dm_sessions"] = routes
        if key == self._DM_ANY:
            # Keep the legacy key in step so a downgrade still finds the fallback.
            self._prefs.pop("dm_session", None)
        self._save_prefs()
        return {"ok": True, "dm_session": self.dm_session(platform), "platform": platform}

    def _forget_dm_session(self, session_id: str) -> None:
        """Drop every route pointing at a session that no longer exists."""
        routes = {
            k: v
            for k, v in (self._prefs.get("dm_sessions") or {}).items()
            if v != session_id
        }
        self._prefs["dm_sessions"] = routes
        if self._prefs.get("dm_session") == session_id:
            self._prefs.pop("dm_session", None)
        self._save_prefs()

    # The Ollama default before 127.0.0.1 (upstream OPE-229). The Settings form prefills the
    # field and saves every field, so anyone who saved the Ollama card before then carries
    # this value without having typed it.
    LEGACY_OLLAMA_URL = "http://localhost:11434"

    def _migrate_legacy_ollama_default(self) -> None:
        """A saved Ollama `base_url` that is exactly the old default becomes the current one
        (127.0.0.1), once. On Windows `localhost` tries ::1 first, where Ollama does not
        listen, so every new connection waited 0.3-2 s (upstream OPE-250). A saved address
        is otherwise used as typed: `localhost:11435`, a path after the port or another host
        are left alone."""
        profile = self.secrets.get("provider:ollama")
        if not isinstance(profile, dict):
            return
        bare = str(profile.get("base_url") or "").strip().rstrip("/")
        suffix = ""
        if bare.endswith("/v1"):
            bare, suffix = bare[: -len("/v1")], "/v1"
        if bare.lower() != self.LEGACY_OLLAMA_URL:
            return
        migrated = dict(profile)
        migrated["base_url"] = DEFAULT_OLLAMA_URL + suffix
        try:
            self.secrets.put("provider:ollama", migrated)
        except OSError:
            return  # a read-only store keeps the slow address; nothing else depends on this

    def _ollama_alive(self) -> bool:
        """Best-effort local-Ollama liveness, cached 30s (get_settings runs on every GUI
        fetch — no 2s probe inline). Keyless is not the same as PRESENT: `ollama:*` picker
        entries render only when an Ollama actually answers, so a machine with no Ollama
        never shows phantom local models (e.g. a stray pasted string saved as a model id,
        caught 2026-07-21)."""
        import time

        now = time.monotonic()
        cached = getattr(self, "_ollama_alive_cache", None)
        if cached and now - cached[0] < 30:
            return cached[1]
        profile = self.secrets.get("provider:ollama") or {}
        # 127.0.0.1, not localhost: on Windows without Ollama a "localhost" connect is not
        # refused but retried over IPv6 first and times out (measured 2.3 s at a 0.8 s
        # timeout, 2026-10-14), and this probe sits on every Settings fetch for the
        # gateway-only majority. A saved profile's own base_url still wins.
        base = (profile.get("base_url") or _OLLAMA_PROBE_DEFAULT).strip().rstrip("/")
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        try:
            from ..providers import probe_http

            alive = (
                probe_http.get(
                    base + "/api/tags", timeout=probe_http.probe_timeout(base, 0.4)
                ).status_code
                == 200
            )
        except Exception:
            alive = False
        self._ollama_alive_cache = (now, alive)
        return alive

    def _ollama_models(self) -> list[str]:
        """Live list of models pulled into the configured Ollama server (via its native
        `/api/tags`), as `ollama:<name>` so they're directly selectable. Empty if Ollama is
        unreachable — best-effort, never raises. No stored profile → the default localhost
        endpoint, same as `_ollama_alive` (keyless Ollama needs no saved form).

        Gated on the cached liveness probe: `get_providers` asks for every provider's
        suggestions on each Settings open, and on a Windows machine without Ollama a
        connect to localhost:11434 is not refused but times out (measured 4.6s per call
        at the 2s timeout here) — one cached 0.8s probe per 30s instead."""
        if not self._ollama_alive():
            return []
        profile = self.secrets.get("provider:ollama") or {}
        base = (profile.get("base_url") or _OLLAMA_PROBE_DEFAULT).strip().rstrip("/")
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        try:
            from ..providers import probe_http

            data = probe_http.get(
                base + "/api/tags", timeout=probe_http.probe_timeout(base, 2.0)
            ).json()
            return [
                f"ollama:{m['name']}" for m in data.get("models", []) if m.get("name")
            ]
        except Exception:
            return []

    def _matrix_ids_in_effect(self) -> list[str]:
        """Curated-matrix ids, minus the ones a live catalog pull says no longer exist on
        that provider. A matrix row only gets second-guessed when its provider actually
        supports a catalog AND a live pull for it has landed (`_catalog_models` non-empty)
        — no catalog yet (fresh install, offline, provider not catalog-supported) means
        every matrix row for it is trusted as-is, same as before this feature existed.

        Except the company gateway. Its catalog is an allowlist, not a liveness check, so
        an `aigw:` row is NEVER trusted as-is: no successful pull → no `aigw:` row at all;
        a pull → only the rows whose id is on it. The matrix decides how a listed gateway
        model is labelled, never whether it is offered."""
        from ..providers.matrix import MATRIX

        out: list[str] = []
        for mid in MATRIX:
            prov = self._model_provider(mid)
            if prov in CATALOG_PROVIDERS:
                live = self._catalog_models(prov)
                if prov == "aigw" and not live:
                    continue
                if live:
                    bare = mid.split(":", 1)[1] if ":" in mid else mid
                    live_ids = {m["id"] for m in live}
                    # A dated listing id (claude-haiku-4-5-20251001) is the matrix row's
                    # own model (claude-haiku-4-5): the row stays. Not for the gateway.
                    if bare not in live_ids and not (
                        prov != "aigw"
                        and self._alias_base(bare) in self._listed_bases(live_ids)
                    ):
                        continue
            out.append(mid)
        return out

    def _curated_models(self) -> list[str]:
        """The models offered in the composer's selector: every curated-matrix model that's
        still live (`_matrix_ids_in_effect`; `get_settings` culls the ones whose provider
        has no key) plus custom ids the user added, minus matrix models they removed.
        Deliberately NO built-in seed list — a fresh install offers nothing until a
        provider key exists, and then exactly that provider's matrix models appear. The
        active default is always kept selectable — with one exception, below.

        Gateway ids get one more test: an `aigw:` id is offered only while it is on this
        person's server list (`_aigw_allowed`). `_matrix_ids_in_effect` already applies
        that to matrix rows; the filter here covers custom ids saved before the list last
        changed (they are also dropped from prefs on the next successful pull, see
        `_reconcile_aigw_selections`) and every `aigw:` id while no list exists at all. A
        direct-provider id (`anthropic:claude-fable-5`, bare `gpt-5.6-sol`) is none of the
        gateway's business and is never tested.

        The exception to "the default stays selectable": a gateway default that a
        successful pull says has left the list (`_aigw_default_gone`) is not put back —
        offering it would only offer the guard's 403."""
        effective = self._matrix_ids_in_effect()
        user = self._prefs.get("models")
        user = user if isinstance(user, list) else []
        hidden = set(self._prefs.get("hidden_models") or [])
        models = [
            m
            for m in [*effective, *user]
            if m not in hidden and (not m.startswith("aigw:") or self._aigw_listed(m))
        ]
        head = [] if self._aigw_default_gone() else [self.model]
        return list(dict.fromkeys([*head, *models]))

    def add_model(self, model: str) -> dict[str, Any]:
        """Add a model id (e.g. `gpt-4o`, `ollama:qwen2.5-coder:32b`) to the picker.
        Custom ids persist in prefs; a previously removed matrix model is just unhidden
        (storing it too would shadow future matrix updates). A matrix id the live catalog
        has since dropped is no longer considered "in the matrix" here either — typing it
        back in stores it as a custom id, same as any other unlisted model."""
        model = (model or "").strip()
        if not model:
            return {"ok": False, "error": "empty model"}
        if model.startswith("aigw:") and not self._aigw_listed(model):
            # The gateway's list is the guard's, not the user's: an id that is not on it
            # would be filtered straight back out of the picker and dropped from prefs by
            # the next pull, so say no now instead of pretending it was added. (The GUI has
            # no free-type row for this provider; this is the API's own answer.)
            return {
                "ok": False,
                "error": "That model isn't on your model list for the company gateway.",
            }
        hidden = [m for m in self._prefs.get("hidden_models") or [] if m != model]
        if hidden:
            self._prefs["hidden_models"] = hidden
        else:
            self._prefs.pop("hidden_models", None)
        models = self._prefs.get("models")
        models = models if isinstance(models, list) else []
        if model not in models and model not in self._matrix_ids_in_effect():
            models.append(model)
        self._prefs["models"] = models
        self._save_prefs()
        return {"ok": True, **self.get_settings()}

    def remove_model(self, model: str) -> dict[str, Any]:
        """Remove a model id from the picker. Custom ids are dropped; matrix models
        (still-effective ones) are hidden by id (the matrix is derived, not stored, so a
        bare drop would resurrect them on the next read)."""
        models = self._prefs.get("models")
        models = models if isinstance(models, list) else []
        self._prefs["models"] = [m for m in models if m != model]
        if model in self._matrix_ids_in_effect():
            hidden = self._prefs.get("hidden_models") or []
            if model not in hidden:
                self._prefs["hidden_models"] = [*hidden, model]
        self._save_prefs()
        return {"ok": True, **self.get_settings()}

    def _catalog_metadata(self) -> tuple[dict[str, str], dict[str, int]]:
        """Full-id → (label, context_window) maps built from every CONFIGURED catalog
        provider's live pull — the counterpart to matrix.py's `model_labels`/
        `model_context_windows` for models the static matrix doesn't carry. An
        unconfigured provider's cached catalog (stale credentials, or one that was since
        removed) is excluded so a grayed-out provider's models don't get labels either."""
        labels: dict[str, str] = {}
        windows: dict[str, int] = {}
        for name in CATALOG_PROVIDERS:
            if not self._provider_configured(name):
                continue
            models = self._catalog_models(name)
            for m in models:
                full_id = m["id"] if name == "openai" else f"{name}:{m['id']}"
                labels[full_id] = m["label"]
                context_window = m.get("context_window")
                if isinstance(context_window, int) and context_window:
                    windows[full_id] = context_window
            if name == "aigw":
                continue
            # A dated listing id also speaks for its undated twin (which the picker shows
            # as the one row), unless the listing carries the undated id itself.
            listed = {m["id"] for m in models}
            for m in models:
                base = self._alias_base(m["id"])
                if base == m["id"] or base in listed:
                    continue
                twin = base if name == "openai" else f"{name}:{base}"
                labels.setdefault(twin, m["label"])
                context_window = m.get("context_window")
                if isinstance(context_window, int) and context_window:
                    windows.setdefault(twin, context_window)
        return labels, windows

    def _aigw_pricing(self) -> tuple[dict[str, dict[str, float]], dict[str, str]]:
        """({routed id → {"in": …, "out": …}}, {routed id → "limited"}) for the company
        gateway's models — what the guard's `GET /gate/models` said about each model on
        this person's list, read back from the same cached rows `_aigw_allowed` reads.

        Prices are USD per 1,000,000 input / output tokens as charged to the company
        account. A side the guard did not give is left out of the inner map, and a model
        with neither side is left out altogether: the GUI shows a hint only for what is
        here, so "absent" has to stay absent — nothing is estimated, defaulted or carried
        over from the matrix. Tiers carry only `"limited"` (a model the administrator
        opened to the 总经理 / 管理员 roles only); `"all"` is the unmarked case.

        Gateway only, on purpose: the guard is the one source with authoritative prices,
        so a `price_in` that turned up in another provider's cached rows is never read.
        A signed-out gateway reports nothing, same as its labels (`_catalog_metadata`).
        Values are re-checked on the way out (`clean_price` / `clean_tier`) — the cache is
        a prefs file on disk and may predate, or have been edited since, the pull."""
        prices: dict[str, dict[str, float]] = {}
        tiers: dict[str, str] = {}
        if not self._provider_configured("aigw"):
            return prices, tiers
        for m in self._catalog_models("aigw"):
            if not isinstance(m, dict) or not m.get("id"):
                continue
            full_id = f"aigw:{m['id']}"
            price = {
                side: value
                for side, value in (
                    ("in", clean_price(m.get("price_in"))),
                    ("out", clean_price(m.get("price_out"))),
                )
                if value is not None
            }
            if price:
                prices[full_id] = price
            if clean_tier(m.get("tier")) == "limited":
                tiers[full_id] = "limited"
        return prices, tiers

    @staticmethod
    def _model_fallbacks(
        labels: dict[str, str], allowed: Optional[frozenset[str]]
    ) -> dict[str, str]:
        """{routed id → the stand-in's display label} for AI Gateway models with a
        Dynamic Route, so the picker can say which models survive a busy shared pool.

        Only routes this person can actually use: the guard refuses a `dynamic/<route>`
        call unless BOTH its primary and its stand-in are on the caller's list, so
        `allowed` (`_aigw_allowed`) is put to the same `route_allowed` test the
        provider's re-send uses — the badge must promise nothing the client would not do.

        Labels, not ids: this is display copy. Routes whose stand-in has no label are
        dropped rather than shown as a raw `openai/gpt-5.6-sol` — a badge tooltip is not
        the place to leak wire spellings. Returns {} when the rollback switch is off,
        because the retry the badge describes would not happen.
        """
        from ..providers.aigateway_provider import (
            _ROUTES,
            dynamic_routing_enabled,
            route_allowed,
        )

        if not dynamic_routing_enabled():
            return {}
        out: dict[str, str] = {}
        for bare, route in _ROUTES.items():
            if not route_allowed(bare, allowed):
                continue
            label = labels.get(f"aigw:{route.fallback}")
            if label:
                out[f"aigw:{bare}"] = label
        return out

    def get_settings(self) -> dict[str, Any]:
        """Model-access + UI status. Never returns the key; `source` says where it comes from."""
        import os

        # The gateway list is re-pulled from here once it is past its short TTL: this is
        # the call every open GUI makes, so it is what keeps a long-running app in step
        # with the administrator's ticks. Fire-and-forget — this answer still reads the
        # cached list; if the pull changes it, `_store_model_catalog` pushes
        # `models_changed` and the GUI asks again.
        if self._catalog_wants_refresh("aigw", self._provider_configured("aigw")):
            self.kick_catalog_refresh("aigw")
        env_key = bool(os.environ.get("OPENAI_API_KEY"))
        stored = bool((self.secrets.get("provider:openai") or {}).get("api_key"))
        # Only surface models whose provider is actually configured — the composer picker
        # reflects exactly what's connected. The active default is always kept selectable
        # (it's hidden behind the "No model" state until a provider is connected anyway).
        # Ollama is keyless, so "configured" is meaningless there — its models show only
        # while a local Ollama answers (cached liveness probe, `model_selectable`).
        # A gateway default that has left this person's server list is the one default
        # that is NOT kept selectable: nothing is substituted for it either — the picker
        # goes to its "No model" state below and the notice says why.
        default_gone = self._aigw_default_gone()
        selectable = [m for m in self._curated_models() if self.model_selectable(m)]
        # Pulled Ollama models are offered live while Ollama answers — no need to add each one.
        if self._ollama_alive():
            selectable = list(dict.fromkeys([*selectable, *self._ollama_models()]))
        if self.model not in selectable and not default_gone:
            selectable.insert(0, self.model)
        from ..providers.matrix import model_context_windows, model_labels

        catalog_labels, catalog_windows = self._catalog_metadata()
        model_prices, model_tiers = self._aigw_pricing()
        scratch_effective, scratch_error = self.ensure_scratch_base()
        labels = {**catalog_labels, **model_labels()}

        return {
            "provider": "openai",
            "model": self.model,
            "models": selectable,
            # Curated-matrix display names ({full id → "GLM-5.2 · via Together"}) so every
            # picker shows human labels; custom models absent here render their raw id.
            # Live-catalog labels fill in ids the static matrix doesn't carry (any
            # configured catalog provider's non-curated models); the matrix always wins on
            # overlap — it's the vetted, owner-reviewed name.
            "model_labels": labels,
            # {full id → context window in tokens}, verified matrix entries only, topped up
            # by live-catalog windows for everything else — drives the composer's
            # context-fill meter (absent id → meter hides).
            "model_context_windows": {**catalog_windows, **model_context_windows()},
            # {full id → the label of the same-tier stand-in the AI Gateway falls back to
            # when the shared wholesale pool refuses this model}. Only the handful of
            # gateway models that have a Dynamic Route appear, and only while the rollback
            # switch is on — the composer badge must promise nothing the client wouldn't
            # actually do. Empty on every non-gateway install.
            "model_fallbacks": self._model_fallbacks(labels, self._aigw_allowed()),
            # Company gateway only, straight from the guard's list (`_aigw_pricing`):
            # {full id → {"in": USD per 1M input tokens, "out": USD per 1M output tokens}}
            # — a side the guard did not price is missing, an unpriced model is not in the
            # map — and {full id → "limited"} for models opened to 总经理 / 管理员 only.
            # Both empty off-gateway and against a guard that predates the fields; the
            # model lists show a price hint / "Restricted" tag for exactly what is here.
            "model_prices": model_prices,
            "model_tiers": model_tiers,
            "has_key": env_key or stored,
            # Provider-agnostic "can this default model actually run?" — true when the default
            # model's provider is configured (any provider, not just OpenAI), or for an
            # `ollama:*` default, when a local Ollama answers. Drives the GUI's
            # "No model connected" composer chip and the onboarding Skip warning. Also
            # false for a gateway default that is no longer on the person's server list:
            # same chip, same "sends go to setup, the draft is kept" behaviour.
            "model_ready": self.model_selectable(self.model) and not default_gone,
            # Why `model_ready` is false when it is not simply "no provider connected". A
            # stable code, never display text — the GUI owns the wording in both languages
            # ("default_model_gone" → 「原默认模型已不在可用清单，请重新选择」). None otherwise.
            "model_notice": "default_model_gone" if default_gone else None,
            "source": "env" if env_key else ("store" if stored else None),
            "onboarded": bool(self._prefs.get("onboarded")),
            "experimental_connectors": experimental_enabled(self.secrets),
            "surfaces": self._surfaces(),
            "nav_layout": self._nav_layout(),
            "sessions_peek": self.sessions_peek(),
            "context_bar": self.context_bar(),
            "auto_workspace_ignore": bool(
                self._prefs.get("auto_workspace_ignore", True)
            ),
            # Auto-Approve feature flag + its shadow-eval sibling (spec §1.5). Drive the
            # Settings toggles and gate the composer's Auto-Approve mode entry.
            "auto_approve": self.auto_approve(),
            "auto_approve_shadow": self.auto_approve_shadow(),
            **self.worktree_settings_payload(),
            "scratch_base": self.scratch_base_raw(),
            # Real, resolved path Settings should display and every session actually
            # provisions under right now — may differ from `scratch_base` above when the
            # configured value is unwritable (auto-degraded to the default; see
            # `scratch_base_error`).
            "scratch_base_effective": str(scratch_effective),
            "scratch_base_error": scratch_error,
            # Real on-disk secrets location, so the UI shows the OS-native path instead of a
            # hardcoded POSIX one (Windows -> %APPDATA%\coworker, macOS/Linux -> ~/.config).
            "secrets_path": str(self.secrets.path),
            **self.pdf_settings(),
            **self.compaction_settings_payload(),
            **self.guidance_settings_payload(),
            "enhance_model": self.enhance_settings()["model"],
        }

    def _surfaces(self) -> dict[str, bool]:
        """Which session surfaces are shown in the sidebar. Cowork is always on; Chat and Code
        are opt-in (default off) so a new user sees Cowork only."""
        return {
            "cowork": True,
            "chat": bool(self._prefs.get("show_chat", False)),
            "code": bool(self._prefs.get("show_code", False)),
        }

    def set_surfaces(
        self, chat: Optional[bool] = None, code: Optional[bool] = None
    ) -> dict[str, Any]:
        """Toggle Chat/Code visibility (Cowork is always shown). Persisted in prefs."""
        if chat is not None:
            self._prefs["show_chat"] = bool(chat)
        if code is not None:
            self._prefs["show_code"] = bool(code)
        self._save_prefs()
        return {"ok": True, "surfaces": self._surfaces()}

    def _nav_layout(self) -> str:
        """Sidebar layout: ``"flat"`` (default) or ``"grouped"`` (by persona). Persisted in
        prefs (UI-REFRESH §7)."""
        return "grouped" if self._prefs.get("nav_layout") == "grouped" else "flat"

    def set_nav_layout(self, nav_layout: str) -> dict[str, Any]:
        """Set + persist the sidebar layout. Unknown values fall back to ``"flat"``."""
        value = "grouped" if (nav_layout or "").strip() == "grouped" else "flat"
        self._prefs["nav_layout"] = value
        self._save_prefs()
        return {"ok": True, "nav_layout": value}

    DEFAULT_SESSIONS_PEEK = 5

    def sessions_peek(self) -> int:
        """How many sessions a sidebar group shows before "Show more" (owner ask, 2026-07-03)."""
        try:
            n = int(self._prefs.get("sessions_peek", self.DEFAULT_SESSIONS_PEEK))
        except (TypeError, ValueError):
            n = self.DEFAULT_SESSIONS_PEEK
        return max(1, min(n, 50))

    def set_sessions_peek(self, n: int) -> dict[str, Any]:
        try:
            self._prefs["sessions_peek"] = max(1, min(int(n), 50))
        except (TypeError, ValueError):
            return {"ok": False, "error": "sessions_peek must be a number"}
        self._save_prefs()
        return {"ok": True, "sessions_peek": self.sessions_peek()}

    def context_bar(self) -> bool:
        """Whether the composer shows the context-window fill bar. OFF by default (owner
        ask): the chip then states the session total, and the popover keeps both numbers."""
        return bool(self._prefs.get("context_bar", False))

    def set_context_bar(self, shown: Any) -> dict[str, Any]:
        self._prefs["context_bar"] = bool(shown)
        self._save_prefs()
        return {"ok": True, "context_bar": self.context_bar()}

    # -- Auto-Approve (spec §1.5, Part 6 step 3) --------------------------------
    # The feature flag and its shadow-eval sibling live in prefs (GUI-writable), falling
    # back to the config.toml value a power user may have hand-set. Prefs is user-global,
    # so a cloned repo still can't enable either — same guarantee as the config path.
    def auto_approve(self) -> bool:
        from ..config import load_config

        if "auto_approve" in self._prefs:
            return bool(self._prefs["auto_approve"])
        return bool(load_config().auto_approve)

    def auto_approve_shadow(self) -> bool:
        from ..config import load_config

        if "auto_approve_shadow" in self._prefs:
            return bool(self._prefs["auto_approve_shadow"])
        return bool(load_config().auto_approve_shadow)

    def set_auto_approve(self, on: Any) -> dict[str, Any]:
        self._prefs["auto_approve"] = bool(on)
        self._save_prefs()
        return {
            "ok": True,
            "auto_approve": self.auto_approve(),
            "auto_approve_shadow": self.auto_approve_shadow(),
        }

    def set_auto_approve_shadow(self, on: Any) -> dict[str, Any]:
        self._prefs["auto_approve_shadow"] = bool(on)
        self._save_prefs()
        return {
            "ok": True,
            "auto_approve": self.auto_approve(),
            "auto_approve_shadow": self.auto_approve_shadow(),
        }

    # -- PDF attachments / token savings (owner ask, 2026-07-17) ----------------
    DEFAULT_PDF_MAX_PAGES = 20
    DEFAULT_PDF_MAX_MB = 10

    def pdf_settings(self) -> dict[str, Any]:
        """Fallback mode for models without native PDF support + the attach-time
        thresholds (Settings → Token savings: big PDFs quietly eat tokens)."""
        from ..pdf_support import FALLBACK_MODES

        mode = self._prefs.get("pdf_fallback")
        try:
            pages = int(self._prefs.get("pdf_max_pages", self.DEFAULT_PDF_MAX_PAGES))
        except (TypeError, ValueError):
            pages = self.DEFAULT_PDF_MAX_PAGES
        try:
            mb = int(self._prefs.get("pdf_max_mb", self.DEFAULT_PDF_MAX_MB))
        except (TypeError, ValueError):
            mb = self.DEFAULT_PDF_MAX_MB
        return {
            "pdf_fallback": mode if mode in FALLBACK_MODES else "text",
            "pdf_max_pages": max(1, min(pages, 100)),
            "pdf_max_mb": max(1, min(mb, 10)),
        }

    def compaction_settings(self) -> dict[str, Any]:
        """The live auto-compaction knobs — read by every engine per check.

        The trigger ratio is a FIXED industry default (`DEFAULT_THRESHOLD_PCT`), no longer a
        user knob: the context window comes from the model's own metadata and the ratio is
        shown read-only in Settings. The absolute token cap is GONE from the GUI; it survives
        ONLY as the config.toml / COWORKER_COMPACTION_CAP_TOKENS power-user escape hatch, and
        is threaded through here as `cap_tokens` only when that path set it (absent ⇒ the
        metadata window alone governs). The summarizer-model pin is unchanged."""
        from ..compaction import DEFAULT_THRESHOLD_PCT

        config = load_config()
        settings: dict[str, Any] = {
            # Fixed ratio — ignored any stale `compaction_threshold_pct` pref on disk.
            "threshold_pct": DEFAULT_THRESHOLD_PCT,
            # Hosted sessions retain this legacy pin. Self-managed sessions ignore it and
            # use compaction.GATEWAY_SUMMARY_MODELS directly, with no gateway/catalog pref.
            "model": str(self._prefs.get("compaction_model") or ""),
        }
        # Power-user cap only: config.toml / COWORKER_COMPACTION_CAP_TOKENS. No GUI pref, no
        # 250k default — an unset cap means the window governs.
        if config.compaction_cap_tokens:
            try:
                settings["cap_tokens"] = int(config.compaction_cap_tokens)
            except (TypeError, ValueError):
                pass
        if config.compaction_summary_max_tokens:
            settings["summary_max_tokens"] = int(config.compaction_summary_max_tokens)
        return settings

    def compaction_settings_payload(self) -> dict[str, Any]:
        """The display knobs under REST-facing names (prefixed to keep /v1/settings flat).
        The ratio is reported read-only so the GUI can show it; the cap is intentionally
        NOT surfaced (it has no GUI control anymore)."""
        settings = self.compaction_settings()
        return {
            "compaction_threshold_pct": settings["threshold_pct"],
            "compaction_model": settings["model"],
        }

    def set_compaction_settings(
        self,
        threshold_pct: Any = None,
        cap_tokens: Any = None,
        model: Any = None,
    ) -> dict[str, Any]:
        """Persist the only remaining auto-compaction override: the summarizer-model pin
        ('' → the session's own model). The trigger ratio is fixed and the absolute token
        cap is a config.toml/env-only power-user setting, so `threshold_pct` and `cap_tokens`
        from the GUI are accepted-but-ignored (older clients may still send them). Engines
        read the live settings via `compaction_settings()`, so a pin change applies at once."""
        if model is not None:
            self._prefs["compaction_model"] = str(model)
        self._save_prefs()
        return {"ok": True, **self.compaction_settings()}

    # -- 开工前核对 (coworker/guidance.py) ---------------------------------------------
    def guidance_settings(self) -> dict[str, Any]:
        """The live pre-flight knobs: on/off (default off) and the diagnosis-model pin
        ("" → the session model's cheap sibling, like auto-title)."""
        enabled = self._prefs.get("guidance_enabled")
        return {
            "enabled": False if enabled is None else bool(enabled),
            "model": str(self._prefs.get("guidance_model") or ""),
        }

    def guidance_settings_payload(self) -> dict[str, Any]:
        """The same knobs under REST-facing names (prefixed to keep /v1/settings flat)."""
        settings = self.guidance_settings()
        return {"guidance_enabled": settings["enabled"], "guidance_model": settings["model"]}

    def set_guidance_settings(self, enabled: Any = None, model: Any = None) -> dict[str, Any]:
        """Persist the pre-flight overrides. Engines read them live via `guidance_config`,
        so a change applies to the next turn of a running session."""
        if enabled is not None:
            if not isinstance(enabled, bool):
                return {"ok": False, "error": "guidance_enabled must be a boolean"}
            self._prefs["guidance_enabled"] = enabled
        if model is not None:
            if not isinstance(model, str):
                return {"ok": False, "error": "guidance_model must be a string"}
            self._prefs["guidance_model"] = model
        self._save_prefs()
        return {"ok": True, **self.guidance_settings()}

    def recommend_for(
        self,
        text: str,
        session_id: str,
        workspace: Optional[str | Path],
        agent: Optional[str] = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Catalog candidates for the pre-flight: library skills (flagged installed when on
        this session's menu), zh library experts and the enabled built-in personas, scored
        by coworker/library/recommend.py. A missing pack → no candidates, never an error."""
        from ..library.api import _library
        from ..library.recommend import recommend

        try:
            lib = _library()
            skills = list((lib.skills() or {}).get("skills") or [])
            experts = list((lib.experts("zh") or {}).get("experts") or [])
        except Exception:
            logger.warning("pre-flight: library unavailable", exc_info=True)
            skills, experts = [], []
        personas: list[dict[str, Any]] = []
        try:
            for row in self.personas.list_all():
                if not (row.get("builtin") and row.get("enabled")):
                    continue
                entry = self.personas.get(str(row.get("id") or ""))
                manifest = getattr(entry, "manifest", None) if entry is not None else None
                personas.append(
                    {
                        **row,
                        "description": str(getattr(manifest, "description", "") or ""),
                    }
                )
        except Exception:
            logger.warning("pre-flight: personas unavailable", exc_info=True)
        # With the persona, so its carried skills (OPE-58) count as installed too.
        installed = self.effective_skill_names(session_id, workspace, agent)
        return recommend(
            text,
            library_skills=skills,
            installed=set(installed),
            library_experts=experts,
            personas=personas,
        )

    def guidance_config(
        self,
        engine: TurnEngine,
        session_id: str,
        workspace: Optional[str | Path],
        agent: Optional[str] = None,
    ) -> dict[str, Any]:
        """What `TurnEngine._preflight` reads each time it runs. The diagnosis model is
        the cheap same-provider sibling (`_utility_model`) unless pinned; the timeout is
        the pre-flight's own short bound — the user is waiting on it, unlike a title."""
        settings = self.guidance_settings()
        from ..guidance import DEFAULT_TIMEOUT

        return {
            "enabled": settings["enabled"],
            "model": settings["model"] or self._utility_model(engine.model),
            "timeout": DEFAULT_TIMEOUT,
            "recommend": lambda text: self.recommend_for(text, session_id, workspace, agent),
            "installed_skills": set(self.effective_skill_names(session_id, workspace, agent)),
        }

    def set_pdf_settings(
        self,
        fallback: Any = None,
        max_pages: Any = None,
        max_mb: Any = None,
    ) -> dict[str, Any]:
        from ..pdf_support import FALLBACK_MODES, set_fallback_mode

        if fallback is not None:
            if fallback not in FALLBACK_MODES:
                return {"ok": False, "error": "pdf_fallback must be 'text' or 'images'"}
            self._prefs["pdf_fallback"] = fallback
        for key, value, ceiling in (
            ("pdf_max_pages", max_pages, 100),
            ("pdf_max_mb", max_mb, 10),
        ):
            if value is None:
                continue
            try:
                self._prefs[key] = max(1, min(int(value), ceiling))
            except (TypeError, ValueError):
                return {"ok": False, "error": f"{key} must be a number"}
        self._save_prefs()
        settings = self.pdf_settings()
        set_fallback_mode(settings["pdf_fallback"])  # engines read the module global
        return {"ok": True, **settings}

    def set_model_key(self, api_key: str) -> dict[str, Any]:
        """Persist the model API key to the SecretStore (0600). The new provider client is
        built lazily on the next turn, so it picks the key up without a restart."""
        api_key = (api_key or "").strip()
        if not api_key:
            return {"ok": False, "error": "empty api key"}
        # Merge, don't replace: the profile may also hold a custom endpoint (base_url).
        profile = dict(self.secrets.get("provider:openai") or {})
        profile.update({"type": "api_key", "api_key": api_key})
        self.secrets.put("provider:openai", profile)
        self._refresh_provider("openai")  # rebuild the OpenAI client with the new key
        return {"ok": True, **self.get_settings()}

    def set_default_model(self, model: str) -> dict[str, Any]:
        """Set + persist the default model for new sessions (the UI pre-selects it).

        Also rebinds every DRAFT that is already open — an engine built for a session that
        has no turn yet (its model was copied from the old default at build time), and the
        carried picks of a draft being re-targeted. Without this the composer the person
        returns to after Settings still showed the model they had just moved away from,
        and their first message went out on it (owner-hit 2026-09-10: "the default
        doesn't apply globally"). A draft whose model the person picked BY HAND in the
        composer keeps that pick (`model_pinned`, set by the socket's set_model) — the
        default is a fallback, not an override of an explicit choice. Sessions with
        history are untouched: their model is a fact of the conversation — unless that
        model is a company-gateway one that has left the person's server list, in which
        case the session moves to the new default (`_reconcile_live_sessions`).
        """
        model = (model or "").strip()
        if not model:
            return {"ok": False, "error": "empty model"}
        self.model = model
        self._prefs["default_model"] = model
        self._save_prefs()
        for session_id, engine in list(self._engines.items()):
            if self.is_running(session_id) or getattr(engine, "model_pinned", False):
                continue
            if any(
                m.get("role") not in ("system", "notice") for m in engine.messages
            ):
                continue
            engine.switch_model(model)  # a draft: first bind, no notice
        for carry in self._draft_carry.values():
            if carry.get("model_pinned"):
                continue
            if any(
                m.get("role") not in ("system", "notice")
                for m in carry.get("messages") or []
            ):
                continue
            carry["model"] = model
        # Sessions left on a de-listed gateway model because the default was gone too
        # (nothing to move them to — `_session_model_target`) have somewhere to go now.
        self._kick_session_reconcile()
        return {"ok": True, **self.get_settings()}

    def set_onboarded(self, value: bool = True) -> dict[str, Any]:
        """Record that first-run setup is complete (so it isn't shown again)."""
        self._prefs["onboarded"] = bool(value)
        self._save_prefs()
        return {"ok": True, "onboarded": bool(value)}

    # -- feature worktrees (Code coworker, owner ruling 2026-11-07) ----------------------
    def worktree_settings(self, workspace: Optional[str] = None):
        """The effective settings: global `worktree_*` prefs overlaid with the repo's
        override (keyed by project key — shared by every worktree of one repo)."""
        from .. import worktrees as wt
        from ..projects import project_key

        key = project_key(workspace) if workspace else None
        return wt.settings_from_prefs(self._prefs, key)

    def worktree_settings_payload(self) -> dict[str, Any]:
        from .. import worktrees as wt

        return {
            **wt.settings_from_prefs(self._prefs).payload(),
            "worktree_overrides": dict(self._prefs.get("worktree_overrides") or {}),
        }

    def set_worktree_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        from .. import worktrees as wt

        try:
            changes = wt.validate_settings(body)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        for k, v in changes.items():
            self._prefs[f"worktree_{k}"] = v
        self._save_prefs()
        return {"ok": True, **self.get_settings()}

    def set_worktree_override(self, path: str, settings: dict[str, Any]) -> dict[str, Any]:
        """Per-repo override, keyed by the repo's project key; an empty body clears it."""
        from .. import worktrees as wt
        from ..projects import project_key

        if not path:
            return {"ok": False, "error": "a repo path is needed"}
        key = project_key(path)
        overrides = dict(self._prefs.get("worktree_overrides") or {})
        if not settings:
            overrides.pop(key, None)
        else:
            try:
                overrides[key] = wt.validate_settings(settings)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        self._prefs["worktree_overrides"] = overrides
        self._save_prefs()
        return {"ok": True, "key": key, **self.get_settings()}

    def session_branch(self, session_id: str) -> Optional[str]:
        engine = self._engines.get(session_id)
        executor = getattr(engine, "executor", None) if engine else None
        cwd = getattr(executor, "cwd", None)
        return _git_branch(Path(cwd)) if cwd else None

    def session_worktree(self, session_id: str) -> Optional[dict[str, Any]]:
        record = self.session_store.load(session_id)
        return dict(record.worktree) if record and record.worktree else None

    def start_worktree(self, session_id: str, task: str) -> dict[str, Any]:
        """Create the task's feature worktree by policy and move the session into it —
        roots, shell cwd, persisted workspace — like promote_workspace, but for a real
        repo. The engine rebuilds after the turn (relative anchoring, git tools, env
        snapshot follow the new primary); until then the shell is already there."""
        from .. import worktrees as wt

        engine = self._engines.get(session_id)
        if engine is None:
            return {"ok": False, "error": "no live session"}
        executor = getattr(engine, "executor", None)
        cwd = str(executor.cwd) if executor is not None and getattr(executor, "cwd", None) else None
        if not cwd:
            return {"ok": False, "error": "this session has no working folder"}
        record = self.session_store.load(session_id)
        existing = (record.worktree if record else None) or {}
        if existing.get("path") and Path(cwd).resolve() == Path(str(existing["path"])).resolve():
            return {"ok": True, "already": True, **existing,
                    "note": "this session already works in its feature worktree"}
        root = wt.repo_root(cwd)
        if root is None:
            return {"ok": False, "error": "this folder is not a git repository — work in place and say so"}
        if any(p.name == "worktrees" and p.parent.name == ".openworker" for p in Path(cwd).resolve().parents):
            return {"ok": False, "error": "this session is already inside a feature worktree"}
        settings = self.worktree_settings(str(root))
        try:
            # A session resumed after cleanup gets its own branch back, not a fresh one.
            if existing.get("removed") and existing.get("branch"):
                try:
                    info = wt.reattach_worktree(root, existing, settings)
                except wt.WorktreeError:
                    info = wt.create_worktree(root, task, settings)
            else:
                info = wt.create_worktree(root, task, settings)
        except wt.WorktreeError as exc:
            return {"ok": False, "error": str(exc)}
        resolved = Path(info["path"]).resolve()
        roots = getattr(engine, "roots", None)
        if roots is not None:
            # The worktree becomes the writable primary; the original checkout stays
            # readable but is no longer writable — "never edit the checkout in place"
            # is enforced by the roots, not by hoping the model remembers.
            kept = []
            for r in roots:
                if r.path == resolved:
                    continue
                if Path(str(r.path)).resolve() == root.resolve():
                    kept.append(RootDir(path=r.path, writable=False, label=r.label))
                else:
                    kept.append(r)
            roots[:] = [RootDir(path=resolved, writable=True, label="worktree"), *kept]
        try:
            res = executor.run(f"cd {shlex.quote(str(resolved))}", timeout=15)
            if res.get("exit_code") != 0:
                executor.cwd = str(resolved)
        except Exception:
            executor.cwd = str(resolved)
        self.save(session_id, engine)
        self.session_store.set_worktree(session_id, info)
        self.session_store.touch_workspace(str(resolved))
        self._promotion_rebuild.add(session_id)
        if self._loop is not None:
            asyncio.run_coroutine_threadsafe(
                self.broadcast_session(session_id, {"type": "workspace_changed", "data": {
                    "workspace": str(resolved), "branch": info["branch"], "worktree": info}}),
                self._loop,
            )
        return {"ok": True, **info}

    def _worktree_tools(self, session_id: str) -> list[Any]:
        """`start_worktree` for the Code coworker (engine-side policy, not model-side git)."""
        import aisuite as ai

        def start_worktree(task: str) -> dict:
            """Create this task's own feature worktree on a fresh branch and move this
            session into it, following the user's worktree settings (location, branch
            prefix, fetch-first, setup command). Call it once at the start of any change
            beyond a trivial fix, before editing. Returns the worktree path, branch and
            base. In this turn, the shell is already in the worktree but `git_status` /
            `git_diff` / `git_log` keep pointing at the original checkout until your next
            turn — use `run_shell` for git until then. If the folder is not a git repo it
            says so: then work in place.

            Args:
                task (str): What the feature or fix is, in a few words — it names the
                    branch (e.g. "add login page" → <prefix>add-login-page).
            """
            res = self.start_worktree(session_id, task)
            if not res.get("ok"):
                return {"error": res.get("error", "could not create a worktree")}
            out = {k: res[k] for k in ("path", "branch", "base", "start", "fetched") if k in res}
            if res.get("warnings"):
                out["warnings"] = res["warnings"]
            if res.get("setup"):
                out["setup"] = {"exit_code": res["setup"].get("exit_code"), "output": res["setup"].get("output", "")[-600:]}
            if res.get("already"):
                out["note"] = res.get("note")
            else:
                out["note"] = ("the session now works in this worktree; this turn, use run_shell for "
                               "git — the git tools re-point at your next turn")
            return out

        return [ai.tool(start_worktree, metadata=ai.ToolMetadata(
            category="git", risk_level="medium", capabilities=["write"], requires_approval=True))]

    def _remove_feature_worktree(self, session_id: str, record=None) -> None:
        """Policy cleanup (owner ruling 2026-11-07): on archive/delete, remove the session's
        feature worktree when settings say so — never one with uncommitted changes; the
        branch always stays."""
        from .. import worktrees as wt

        record = record if record is not None else self.session_store.load(session_id)
        info = (record.worktree if record else {}) or {}
        path, root = str(info.get("path") or ""), str(info.get("repo_root") or "")
        if not path or not root or info.get("removed"):
            return
        if not self.worktree_settings(root).cleanup_on_archive:
            return
        try:
            removed = wt.remove_worktree(root, path)  # False when dirty: left alone on purpose
        except Exception:
            removed = False
        if removed:
            self._mark_worktree_removed(record, info, drop_engine=session_id in self._engines)

    def _mark_worktree_removed(self, record, info: dict[str, Any], drop_engine: bool = True) -> None:
        """The folder is gone (cleanup, or the person deleted it): the session lives in the
        repo root again, remembers its branch, and any live engine is dropped so the next
        connect rebuilds there instead of in a folder that no longer exists."""
        root = str(info.get("repo_root") or "")
        if record is not None and root:
            record.workspace = root
            self.session_store.save(record, touch=False)
        self.session_store.set_worktree(record.session_id, {**info, "removed": True})
        if drop_engine:
            self._engines.pop(record.session_id, None)

    def resolve_missing_worktree(self, session_id: str, workspace: Optional[str]) -> Optional[str]:
        """Called when a session socket opens: a workspace that was this session's feature
        worktree and no longer exists becomes the repo root (and the record is repaired), so
        a reopened session connects instead of failing "no valid workspace" forever."""
        record = self.session_store.load(session_id)
        info = (record.worktree if record else {}) or {}
        path, root = str(info.get("path") or ""), str(info.get("repo_root") or "")
        if not path or not root or Path(path).is_dir() or not Path(root).is_dir():
            return workspace
        asked = workspace or (record.workspace if record else "")
        if not asked or Path(asked) != Path(path):
            return workspace
        if not info.get("removed") or (record and record.workspace == path):
            self._mark_worktree_removed(record, info)
        return root

    def set_scratch_base(self, path: str) -> dict[str, Any]:
        """Set (or — given an empty string — clear back to the default) the common area
        where each Cowork conversation's scratch directory is created (default
        ~/OpenWorker). The raw value is stored so the UI shows it as entered; new
        conversations use it immediately (existing ones keep their provisioned dir). An
        empty submission is not an error: it restores the default, same as never having set
        one (item 6 decision — the Save button no longer disables on a blank field).
        """
        path = (path or "").strip()
        if not path:
            self._prefs.pop("scratch_base", None)
            self._save_prefs()
            self.ensure_scratch_base()
            return {"ok": True, **self.get_settings()}
        err = self._probe_writable_dir(Path(path).expanduser())
        if err is not None:
            return {"ok": False, "error": f"目录不可写：{err}"}
        self._prefs["scratch_base"] = path
        self._save_prefs()
        self.ensure_scratch_base()
        return {"ok": True, **self.get_settings()}

    # -- gateway + connector allow-list (inbound messaging) ---------------------
    def allow_user(
        self,
        name: str,
        user_id: str,
        team_id: Optional[str] = None,
        *,
        display_name: str = "",
    ) -> dict[str, Any]:
        out = self._set_allowed(name, user_id, team_id=team_id, add=True)
        # Directory picks arrive with the name in hand — record it so the chip
        # is readable immediately (message-driven allows learn it on arrival).
        if out.get("ok") and display_name:
            self._note_person(name, user_id, display_name)
        return out

    def disallow_user(
        self, name: str, user_id: str, team_id: Optional[str] = None
    ) -> dict[str, Any]:
        if name == "slack" and user_id in self.slack_approval_owner_ids(team_id):
            return {
                "ok": False,
                "error": "Remove this person as an approval owner first.",
            }
        return self._set_allowed(name, user_id, team_id=team_id, add=False)

    def slack_approval_owner_ids(self, team_id: Optional[str] = None) -> set[str]:
        """Stable Slack user ids allowed to resolve consequential Inbox prompts.

        Managed relay installs are installer-owned. Manual Socket Mode has no
        human OAuth identity, so its owners are selected explicitly.
        """
        key = f"slack:team:{team_id}" if team_id else "slack:default"
        profile = self.secrets.get(key) or {}
        if team_id:
            installer = str(profile.get("slack_user_id") or "").strip()
            return {installer} if installer else set()
        if profile.get("mode") == "relay":
            return set()
        return {
            str(user_id).strip()
            for user_id in (profile.get("approval_owner_ids") or [])
            if str(user_id).strip()
        }

    # -- Telegram approval owners (OPE-217 / #712) -------------------------------
    # Telegram has no OAuth installer, so like manual Slack Socket Mode the humans who may
    # resolve consequential prompts are listed explicitly on the connector profile.
    def telegram_approval_owner_ids(self) -> set[str]:
        profile = self.secrets.get("telegram:default") or {}
        return {
            str(user_id).strip()
            for user_id in (profile.get("approval_owner_ids") or [])
            if str(user_id).strip()
        }

    def set_telegram_approval_owner(
        self, user_id: str, *, add: bool, display_name: str = ""
    ) -> dict[str, Any]:
        """Edit the Telegram approval owners. Owner status implies inbound permission."""
        user_id = str(user_id).strip()
        if not user_id:
            return {"ok": False, "error": "user_id required"}
        profile = self.secrets.get("telegram:default")
        if not profile:
            return {"ok": False, "error": "Telegram is not connected."}
        owners = self.telegram_approval_owner_ids()
        if add:
            owners.add(user_id)
        else:
            owners.discard(user_id)
        profile["approval_owner_ids"] = sorted(owners)
        if add:
            allowed = set(profile.get("allowed_users") or [])
            allowed.add(user_id)
            profile["allowed_users"] = sorted(allowed)
        self.secrets.put("telegram:default", profile)
        if display_name:
            self._note_person("telegram", user_id, display_name)
        if self.gateway is not None and "telegram" in self.gateway.settings:
            self.gateway.settings["telegram"].allowed_users = set(
                profile.get("allowed_users") or []
            )
        return {
            "ok": True,
            "approval_owner_ids": sorted(owners),
            "allowed_users": list(profile.get("allowed_users") or []),
        }

    def _telegram_actor_owns_item(
        self, item, *, actor_id: str, chat_id: str
    ) -> bool:
        """Authorize a Telegram resolution of a protected item.

        Two conditions, mirroring the Slack rule (owner + bound channel):

        - the reply must arrive in the chat the item's inbox is bound to — a reply from any
          other chat is refused whoever sent it (an in-app-only inbox is not remotely
          resolvable at all);
        - the sender must be an approval owner. With owners configured that is the list.
          With none configured, a binding to a private chat means exactly one allowed
          human lives there (a Telegram DM's chat id IS the user's id), so that person is
          the owner — single-user bots need no setup. A group binding (negative chat id)
          with no owners configured refuses: a whole group never gains approval rights by
          accident.
        """
        binding = self.inbox_routing.binding_for(item.inbox)
        if binding.channel != "telegram" or not binding.target:
            return False
        bound_chat = str(binding.target).strip()
        if str(chat_id or "").strip() != bound_chat or not actor_id:
            return False
        owners = self.telegram_approval_owner_ids()
        if owners:
            return actor_id in owners
        if bound_chat.startswith("-"):
            return False  # group/supergroup: owners must be chosen explicitly
        return actor_id == bound_chat

    def set_slack_approval_owner(
        self, user_id: str, *, add: bool, display_name: str = ""
    ) -> dict[str, Any]:
        """Edit Manual Socket Mode approval owners.

        Owner status implies inbound permission. Relay ownership is derived from
        the OAuth installer and is intentionally not editable here.
        """
        user_id = str(user_id).strip()
        if not user_id:
            return {"ok": False, "error": "user_id required"}
        profile = self.secrets.get("slack:default")
        if not profile:
            return {"ok": False, "error": "Slack is not connected in Manual mode."}
        if profile.get("mode") == "relay" or profile.get("managed"):
            return {
                "ok": False,
                "error": "Relay approval ownership is set by the Slack installer.",
            }

        owners = self.slack_approval_owner_ids()
        if add:
            owners.add(user_id)
        else:
            owners.discard(user_id)
            if not owners and self._has_manual_slack_inbox_binding():
                return {
                    "ok": False,
                    "error": (
                        "Choose another approval owner before removing the last one "
                        "while Slack Inbox routing is active."
                    ),
                }
        profile["approval_owner_ids"] = sorted(owners)
        if add:
            allowed = set(profile.get("allowed_users") or [])
            allowed.add(user_id)
            profile["allowed_users"] = sorted(allowed)
        self.secrets.put("slack:default", profile)
        if display_name:
            self._note_person("slack", user_id, display_name)
        if self.gateway is not None and "slack" in self.gateway.settings:
            self.gateway.settings["slack"].allowed_users = set(
                profile.get("allowed_users") or []
            )
        return {
            "ok": True,
            "approval_owner_ids": sorted(owners),
            "allowed_users": list(profile.get("allowed_users") or []),
        }

    def _has_manual_slack_inbox_binding(self) -> bool:
        for raw in self.inbox_routing.bindings():
            if raw.get("channel") != "slack":
                continue
            team_id, _ = slack_split(str(raw.get("target") or ""))
            if team_id is None:
                return True
        return False

    def _slack_actor_owns_item(
        self,
        item,
        *,
        actor_id: str,
        chat_id: str,
        team_id: Optional[str],
    ) -> bool:
        """Authorize a Slack resolution against both its owner and delivery binding."""
        event_team, event_channel = slack_split(chat_id)
        event_team = team_id or event_team
        binding = self.inbox_routing.binding_for(item.inbox)
        owner_team = event_team
        if binding.channel == "slack":
            owner_team, bound_channel = slack_split(binding.target)
            if owner_team != event_team or bound_channel != event_channel:
                return False
        return bool(actor_id) and actor_id in self.slack_approval_owner_ids(owner_team)

    # Protected item kinds: resolving one runs a consequential action / grants a filesystem
    # root / commits a plan, so only an authorized owner may resolve it — never a bare
    # allow-listed chat member. Questions and free-text answers are NOT protected.
    _PROTECTED_ITEM_KINDS = {"approval", "directory", "plan"}

    def _actor_owns_protected_item(
        self,
        item,
        *,
        platform: str,
        actor_id: str,
        chat_id: str,
        team_id: Optional[str],
        chat_type: str = "dm",
        target: str = "",
    ) -> bool:
        """Authorize a protected-item resolution over ANY transport.

        The owner check used to run only on the Slack lane, so a Telegram reply (or button)
        resolved protected approval/directory/plan items with no owner or channel-binding
        validation at all — and items mirrored to Slack were resolvable from Telegram,
        bypassing Slack's enforcement. This gates every transport:

        - WeChat has no inbox binding and no owner list: the §31 mention-thread map IS the
          binding, so the DM peer must own the item's session (`_weixin_actor_owns_item`);
        - cross-transport is refused: an item bound to one channel can only be resolved from
          that same channel (an in-app-only item is not remotely resolvable at all);
        - Slack defers to the existing owner + bound-channel check;
        - Telegram checks the bound chat and its own approval-owner list (OPE-217);
        - any other transport has no approval-owner model, so it cannot resolve protected
          items remotely — they stay pending for in-app resolution.
        """
        if platform == "weixin":
            return self._weixin_actor_owns_item(item, chat_type=chat_type, target=target)
        binding = self.inbox_routing.binding_for(item.inbox)
        if binding.channel and binding.channel != platform:
            return False
        if platform == "slack":
            return self._slack_actor_owns_item(
                item, actor_id=actor_id, chat_id=chat_id, team_id=team_id
            )
        if platform == "telegram":
            return self._telegram_actor_owns_item(
                item, actor_id=actor_id, chat_id=chat_id
            )
        return False

    def _notify_refused_reply(self, platform: str, chat_id: str, thread_id=None) -> None:
        """Tell a human their tagged reply was refused by the owner check. Best-effort and
        off the caller's path: the resolver runs synchronously inside the gateway's loop, so
        the send is scheduled as a task; with no running loop (tests, CLI) it is skipped."""
        if self.gateway is None or not platform or not chat_id:
            return
        from ..connectors.base import format_target
        from ..connectors.gateway import APPROVAL_OWNER_REQUIRED

        target = format_target(platform, str(chat_id), thread_id)

        async def _send() -> None:
            try:
                await self.gateway.deliver(target, APPROVAL_OWNER_REQUIRED)
            except Exception:
                logger.debug("refusal reply to %s failed", target, exc_info=True)

        try:
            asyncio.get_running_loop().create_task(_send())
        except RuntimeError:
            pass

    def _weixin_actor_owns_item(self, item, *, chat_type: str, target: str) -> bool:
        """A WeChat peer owns a prompt only through its session: DM only (anyone in a group
        could otherwise approve on the owner's behalf), and the peer's mention-thread
        binding must point at the item's session — the same rule the numbered-card path
        (`_resolve_weixin_prompt_reply`) enforces."""
        if chat_type in ("channel", "group"):
            return False
        return self.mention_sessions.get(target or "") == item.session_id

    def set_inbox_binding(
        self, name: str, *, channel: Optional[str], target: str
    ) -> dict[str, Any]:
        """Persist an Inbox transport after validating its approval identity."""
        channel = str(channel or "").strip() or None
        target = str(target or "").strip()
        if channel and not target:
            return {"ok": False, "error": "Choose a destination channel."}
        if channel == "slack":
            settings = load_settings(self.secrets).get("slack")
            if settings is None or not settings.enabled:
                return {"ok": False, "error": "Slack is not connected."}
            team_id, destination = slack_split(target)
            if not destination:
                return {"ok": False, "error": "Choose a destination channel."}
            key = f"slack:team:{team_id}" if team_id else "slack:default"
            if not self.secrets.get(key):
                return {
                    "ok": False,
                    "error": "That Slack workspace is not connected.",
                }
            if not self.slack_approval_owner_ids(team_id):
                return {
                    "ok": False,
                    "error": (
                        "Choose at least one approval owner in Slack settings before "
                        "routing Inbox requests there."
                    ),
                }
        self.inbox_routing.set_binding(name, channel=channel, target=target)
        return {"ok": True, "bindings": self.inbox_routing.bindings()}

    def _set_allowed(
        self, name: str, user_id: str, *, team_id: Optional[str] = None, add: bool
    ) -> dict[str, Any]:
        """Add/remove a sender on the allow-list. With `team_id` the edit targets that
        scope's profile — a workspace's `slack:team:<id>`, or a GitHub App
        installation's `github:install:<id>` (the same per-tenant pattern);
        without, the flat `<name>:default` list (manual single-workspace mode)."""
        user_id = str(user_id).strip()
        if not user_id:
            return {"ok": False, "error": "user_id required"}
        scope = "install" if name == "github" else "team"
        profile_key = f"{name}:{scope}:{team_id}" if team_id else f"{name}:default"
        profile = self.secrets.get(profile_key)
        if not profile:
            return {
                "ok": False,
                "error": (
                    "workspace not connected" if team_id else "connector not connected"
                ),
            }
        allowed = set(profile.get("allowed_users") or [])
        allowed.add(user_id) if add else allowed.discard(user_id)
        profile["allowed_users"] = sorted(allowed)
        self.secrets.put(profile_key, profile)
        # reflect into the live gateway so it takes effect without a restart
        if self.gateway is not None and name in self.gateway.settings:
            if team_id:
                from ..connectors import TeamAuth

                teams = self.gateway.settings[name].teams
                team = teams.setdefault(team_id, TeamAuth())
                team.allowed_users = set(allowed)
            else:
                self.gateway.settings[name].allowed_users = set(allowed)
        return {"ok": True, "allowed_users": sorted(allowed), "team_id": team_id}

    async def disconnect_slack_workspace(self, team_id: str) -> dict[str, Any]:
        """Stop relaying ONE workspace: delete the cloud routing row (best-effort),
        drop the local per-team token, and hot-reload the gateway. Removing the last
        workspace also clears relay mode on slack:default so the connector reads
        disconnected (the manual Socket Mode fields, if any, are left untouched)."""
        team_id = str(team_id).strip()
        profile_key = f"slack:team:{team_id}"
        if not team_id or not self.secrets.get(profile_key):
            return {"ok": False, "error": "workspace not connected"}
        from .. import cloud
        from ..config import load_config

        await asyncio.to_thread(
            lambda: cloud.slack_disconnect_workspace(
                self.secrets, load_config(), team_id
            )
        )
        self.secrets.delete(profile_key)
        remaining = [
            m["profile"]
            for m in self.secrets.status()
            if m.get("profile", "").startswith("slack:team:")
        ]
        if not remaining:
            default = self.secrets.get("slack:default") or {}
            if default.get("mode") == "relay":
                default.pop("mode", None)
                default.pop("managed", None)
                if default.get("bot_token"):
                    # Manual Socket Mode creds predating the relay switch: keep them
                    # stored but DISABLED — removing the last workspace must never
                    # silently start listening with old tokens.
                    default["type"] = "token"
                    default["enabled"] = False
                    self.secrets.put("slack:default", default)
                else:
                    default.pop("type", None)
                    default.pop("enabled", None)
                    if default:  # e.g. a flat allow-list worth keeping
                        self.secrets.put("slack:default", default)
                    else:
                        self.secrets.delete("slack:default")
        await self.refresh_gateway()
        return {"ok": True, "remaining_workspaces": len(remaining)}

    def slack_status(self) -> dict[str, Any]:
        """Slack connection health in three honest layers (UX-DECISIONS §21):
        the desktop↔relay socket, the cloud sign-in that authorizes it, and each
        workspace's bot token. The desktop can't see the Slack↔cloud leg, so no
        layer here ever claims it — event silence ≠ outage."""
        from .. import cloud

        default = self.secrets.get("slack:default") or {}
        mode = default.get("mode") or ""
        signin = cloud.status(self.secrets)

        relay: dict[str, Any] = {
            "state": "offline",
            "reconnects": 0,
            "last_event_at": None,
            "last_error": "",
        }
        teams: dict[str, Any] = {}
        adapter = (
            self.gateway._adapters.get("slack") if self.gateway is not None else None
        )
        snapshot = getattr(
            adapter, "status", None
        )  # relay adapter only; Socket Mode has none
        if callable(snapshot):
            relay = snapshot()
            teams = relay.pop("teams", {})
        return {
            "ok": True,
            "mode": mode,
            "relay": relay,
            "signed_in": bool(signin.get("signed_in")),
            "teams": teams,
        }

    async def disconnect_github_installation(
        self, installation_id: str
    ) -> dict[str, Any]:
        """Stop relaying ONE GitHub installation: delete the cloud routing rows
        (best-effort), drop the local profile, hot-reload the gateway. The Slack
        per-workspace disconnect, GitHub flavour — a manual PAT stays untouched."""
        installation_id = str(installation_id).strip()
        from .. import cloud
        from ..config import load_config
        from ..connectors import github_installs

        if not installation_id or not self.secrets.get(
            github_installs.PREFIX + installation_id
        ):
            return {"ok": False, "error": "installation not connected"}
        await asyncio.to_thread(
            lambda: cloud.github_disconnect_installation(
                self.secrets, load_config(), installation_id
            )
        )
        result = github_installs.disconnect_install(self.secrets, installation_id)
        await self.refresh_gateway()
        return result

    def github_status(self) -> dict[str, Any]:
        """GitHub relay health, same three honest layers as Slack: the shared
        relay socket, the cloud sign-in, and per-installation token health."""
        from .. import cloud

        default = self.secrets.get("github:default") or {}
        signin = cloud.status(self.secrets)
        relay: dict[str, Any] = {
            "state": "offline",
            "reconnects": 0,
            "last_event_at": None,
            "last_error": "",
        }
        installs: dict[str, Any] = {}
        missed: dict[str, Any] = {}
        adapter = (
            self.gateway._adapters.get("github") if self.gateway is not None else None
        )
        snapshot = getattr(adapter, "status", None)
        if callable(snapshot):
            relay = snapshot()
            installs = relay.pop("installs", {})
            missed = relay.pop("missed", {})
        return {
            "ok": True,
            "mode": default.get("mode") or "",
            "relay": relay,
            "signed_in": bool(signin.get("signed_in")),
            "installs": installs,
            "missed": missed,
        }

    async def start_gateway(self) -> list[str]:
        """Build the messaging gateway and start enabled listeners. Inbound messages route to
        durable sessions: a channel message to its subscribers, a DM to the designated DM session
        (else parked). Returns the platforms whose listeners came up."""
        # Team steering/kicks are dispatched from tool threads; they need the app loop.
        self._loop = asyncio.get_running_loop()
        self.scheduler.start()  # tick scheduler for automations (independent of connectors)
        return await self._build_and_start_gateway()

    async def refresh_gateway(self) -> list[str]:
        """Hot-reload the messaging listeners with fresh secrets — called after a connector
        connect/disconnect so pasting new tokens takes effect immediately. A platform socket
        (Slack Socket Mode) authenticates at connect time, so new creds mean reopening that
        socket; this replaces the adapters in-process — the sidecar never restarts."""
        await self.stop_gateway()
        started = await self._build_and_start_gateway()
        print(f"[coworker] messaging gateway reloaded: {', '.join(started) or 'none'}")
        return started

    async def _build_and_start_gateway(self) -> list[str]:
        settings = load_settings(self.secrets)
        self.gateway = Gateway(
            secrets=self.secrets,
            settings=settings,
            handler=self._dispatch_inbound,
            reply_resolver=self._resolve_inbox_reply,
            interaction_handler=self._on_interaction,
            on_unauthorized=self._park_unauthorized,
        )
        # Managed Slack relay wiring (only used when a connector picks relay mode):
        # the cloud sign-in JWT authorizes the relay WebSocket, and the relay
        # endpoint comes from config. Both are lazy — Socket Mode needs neither.
        from ..cloud import fresh_access_token
        from ..config import load_config

        cloud_config = load_config()

        def _relay_token() -> str:
            return fresh_access_token(self.secrets, cloud_config) or ""

        # Every relay-mode platform shares ONE cloud socket; the hub fans frames
        # out by provider tag. Built lazily on the first relay adapter.
        relay_ws_url = getattr(cloud_config, "cloud_relay_ws_url", "") or None
        relay_hub = None
        if relay_ws_url and not await asyncio.to_thread(_relay_token):
            # No usable cloud session: every relay dial is a guaranteed 401, so
            # treat it as "no endpoint" — relay-mode connectors log one skip
            # hint instead of hammering the relay with doomed connects.
            relay_ws_url = None
        if relay_ws_url:
            from ..connectors.relay_client import RelayHub

            relay_hub = RelayHub(relay_ws_url, _relay_token)

        async def _github_token(installation_id: str) -> str:
            from ..cloud import github_installation_token

            return await asyncio.to_thread(
                github_installation_token, self.secrets, cloud_config, installation_id
            )

        for platform, st in settings.items():
            if not st.enabled:
                continue
            profile = self.secrets.get(f"{platform}:default") or {}
            adapter = make_adapter(
                platform,
                profile,
                secrets=self.secrets,
                token_provider=_relay_token,
                relay_url=relay_ws_url,
                relay_hub=relay_hub,
                github_token_client=_github_token,
            )
            if adapter is not None:
                self.gateway.register(adapter)
        return await self.gateway.start()

    async def stop_gateway(self) -> None:
        if self.gateway is not None:
            await self.gateway.stop()
            self.gateway = None

    # -- unauthorized inbound (parked, §19) --------------------------------------
    def _note_person(
        self, platform: str, user_id: Optional[str], name: Optional[str]
    ) -> None:
        """Remember a sender's display name (persisted) so ID-keyed surfaces — the allow-list
        chips above all — can show who a U07JK… actually is. Best-effort, newest name wins.
        """
        if not user_id or not name:
            return
        key = f"{platform}:{user_id}"
        if self._people.get(key) != name:
            self._people[key] = name
            try:
                self._people_path.write_text(json.dumps(self._people))
            except OSError:
                pass

    def known_dm_contacts(self, platform: str) -> list[dict[str, Any]]:
        """People who have DMed the bot on `platform` — the `/v1/channels/recent` picker's
        second source, alongside `channel_buffer` (which only records inbound CHANNEL/group
        traffic; a DM never gets buffered there — see `_dispatch_inbound`).

        A weixin DM writes its peer into `mention_sessions` on every inbound message
        (`self.mention_sessions.set(src.target, dm, channel=channel)`), so that durable map
        is the source of contacts; display names come from the people directory `_note_person`
        fills. Filtered against the CURRENT allow-list via the same `is_authorized` predicate
        the gateway itself evaluates inbound messages with (env overrides + `allow_all`
        included), so someone removed from it disappears immediately, without a restart.
        """
        from ..connectors.base import SessionSource
        from ..connectors.config import is_authorized, load_settings

        settings = load_settings(self.secrets).get(platform)
        if settings is None:
            return []
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for thread in self.mention_sessions.all():
            plat, _, chat_id = thread.channel.partition(":")
            if plat != platform or not chat_id or chat_id in seen:
                continue
            probe = SessionSource(platform=platform, chat_id=chat_id, user_id=chat_id)
            if not is_authorized(settings, probe):
                continue
            seen.add(chat_id)
            name = self._people.get(f"{platform}:{chat_id}")
            out.append(
                {
                    "channel": thread.channel,
                    "name": name,
                    "last_from": name,
                    "last_text": None,
                }
            )
        return out

    async def _park_unauthorized(self, event) -> None:
        """Gateway callback: keep what an unallowed sender said (names already resolved by the
        adapter, best-effort) so the owner can allow-and-deliver without a re-send."""
        s = event.source
        self._note_person(s.platform, s.user_id, s.user_name)
        self.parked.park(
            platform=s.platform,
            chat_id=s.chat_id,
            chat_name=s.chat_name,
            user_id=s.user_id or "?",
            user_name=s.user_name,
            chat_type=s.chat_type,
            thread_id=s.thread_id,
            team_id=s.team_id,
            text=event.text or "",
        )

    async def resolve_unauthorized(
        self, name: str, item_id: str, action: str
    ) -> dict[str, Any]:
        """Resolve one parked message: "dismiss" throws it away; "allow" adds the sender to the
        allow-list (future messages flow); "allow_deliver" also re-injects the parked message
        through the NORMAL inbound path — buffer + subscriptions — as if it just arrived.
        """
        item = self.parked.pop(item_id)
        if item is None or item.platform != name:
            return {"ok": False, "error": "unknown item"}
        if action == "dismiss":
            return {"ok": True}
        if action not in ("allow", "allow_deliver"):
            return {"ok": False, "error": f"unknown action: {action}"}
        allowed = self._set_allowed(name, item.user_id, team_id=item.team_id, add=True)
        if not allowed.get("ok"):
            return allowed
        if action == "allow_deliver":
            from ..connectors import MessageEvent, SessionSource

            event = MessageEvent(
                text=item.text,
                source=SessionSource(
                    platform=item.platform,
                    chat_id=item.chat_id,
                    user_id=item.user_id,
                    user_name=item.user_name,
                    chat_name=item.chat_name,
                    chat_type=item.chat_type,
                    thread_id=item.thread_id,
                    team_id=item.team_id,
                ),
            )
            await self._dispatch_inbound(event)
        return {"ok": True}

    # -- per-session live view --------------------------------------------------
    def register_event_client(self, send_cb: Any) -> None:
        self._event_clients.add(send_cb)

    def unregister_event_client(self, send_cb: Any) -> None:
        self._event_clients.discard(send_cb)

    async def broadcast_event(self, message: dict) -> None:
        """Fan an app-wide event out to every /ws/events socket. Best-effort: a dead
        socket is dropped, never fatal to the caller."""
        for cb in list(self._event_clients):
            try:
                await cb(message)
            except Exception:
                self.unregister_event_client(cb)

    def register_session_client(self, session_id: str, send_cb: Any) -> None:
        first = not self._session_clients.get(session_id)
        self._session_clients.setdefault(session_id, set()).add(send_cb)
        if first:
            self._note_watching(session_id, True)

    def unregister_session_client(self, session_id: str, send_cb: Any) -> None:
        clients = self._session_clients.get(session_id)
        if clients is not None:
            clients.discard(send_cb)
            if not clients:
                self._session_clients.pop(session_id, None)
                self._note_watching(session_id, False)

    def has_session_clients(self, session_id: str) -> bool:
        return bool(self._session_clients.get(session_id))

    def _note_watching(self, session_id: str, watching: bool) -> None:
        """The session's viewers went from none to one or from one to none (OB-14): while
        none, its turns get a `nobody_watching` gap."""
        recording = getattr(self._engines.get(session_id), "_obs", None)
        condition = getattr(recording, "condition", None)
        if condition is not None:
            try:
                condition("nobody_watching", not watching)
            except Exception:  # noqa: BLE001 - a recording never breaks a socket
                logger.exception("observability: could not note who is watching %s", session_id)

    async def broadcast_session(self, session_id: str, message: dict) -> None:
        """Fan a turn event out to every socket viewing this session. Best-effort: a dead socket
        is dropped, never fatal to the turn (delivery is socket-independent)."""
        for cb in list(self._session_clients.get(session_id, ())):
            try:
                await cb(message)
            except Exception:
                self.unregister_session_client(session_id, cb)

    # -- observability: reading recordings (§12) -------------------------------------------
    LIVE_STEP_BATCH_S = 0.1
    LIVE_STEP_BATCH_MAX = 500

    def recording_turns(self, session_id: str) -> dict[str, Any]:
        rec = self.recordings_store.load_recording(session_id)
        issues = self._recording_issues(session_id, rec)
        turns = recording_api.turns(rec)
        for t in turns:
            r = issues.get(t["turn_id"]) or {}
            t["issues"] = {"warn": int(r.get("warn") or 0), "info": int(r.get("info") or 0)}
            # T3-14: which checks warned, so the turn list can be searched by issue title
            t["issue_checks"] = sorted({i.get("check") for i in r.get("issues") or []
                                        if i.get("severity") == "warn" and i.get("check")})
        return {"turns": turns}

    def recording_turn_issues(self, session_id: str, turn_id: str) -> dict[str, Any]:
        """The Issues tab of one turn (OB-3): its issues, the checks that were fine, the ones
        not run here, and the signals.yaml version that made them."""
        rec = self.recordings_store.load_recording(session_id)
        found = self._recording_issues(session_id, rec).get(turn_id)
        if found is None:
            return {"turn_id": turn_id, "error": "no such turn"}
        return {"turn_id": turn_id, **found}

    def mark_recording_issues_seen(self, session_id: str) -> dict[str, Any]:
        self.recordings_store.mark_issues_seen(session_id)
        return {"ok": True}

    def _recording_issues(self, session_id: str, rec: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Each finished turn's stored Issues result. A turn with none (it ended before this
        version), or one made by an older signals.yaml, is checked again now and stored; a
        result worked out now for an old turn is stored as seen (TD2-2, TD2-4)."""
        stored = self.recordings_store.read_issues(session_id)
        current = recording_signals.version()
        steps_of: dict[str, list[dict[str, Any]]] = {}
        for s in rec.get("steps") or []:
            steps_of.setdefault(s.get("turn_id"), []).append(s)
        out: dict[str, dict[str, Any]] = {}
        for t in rec.get("turns") or []:
            if t.get("status") in (None, "running"):
                continue
            have = stored.get(t["turn_id"])
            if have is not None and have.get("signals_version") == current:
                out[t["turn_id"]] = have
                continue
            result = recording_signals.check_turn(t, steps_of.get(t["turn_id"], []))
            if have is not None:
                # Series and task results are worked out at turn end over more than this
                # turn; a re-check of the turn alone keeps them (Phase 3).
                kept = [i for i in have.get("issues") or [] if i.get("check") in self.SCOPE_CHECKS]
                if kept:
                    result["issues"] += kept
                    result["warn"] = sum(1 for i in result["issues"] if i.get("severity") == "warn")
                    result["info"] = sum(1 for i in result["issues"] if i.get("severity") == "info")
            seen = True if have is None else bool(have.get("seen"))
            self.recordings_store.write_issues(t["turn_id"], result, seen=seen)
            out[t["turn_id"]] = {**result, "seen": seen}
        return out

    # -- observability Phase 3: series and task checks (TD3-17, E17e, E18d, E26d) --------------
    # They are pure functions (`observability.scopes`) of more than one turn. At each turn's
    # end the series or task the turn belongs to is worked out again, and every result is
    # stored with the turn whose step it points at, as Phase 2's are, replacing what that
    # series or task said before. So the amber dot and the Issues tab carry them.
    SCOPE_CHECKS = frozenset(_obs_scopes.SERIES_CHECKS + _obs_scopes.TASK_CHECKS)

    def _scopes_on_turn_end(self, event: dict[str, Any]) -> None:
        if event.get("type") != "turn_ended":
            return
        tid = event.get("turn_id")
        sid = event.get("session_id")
        if not tid or not sid:
            return
        try:
            self._scope_pool.submit(self.run_scope_checks, sid, tid)
        except RuntimeError:
            pass  # shutting down

    def run_scope_checks(self, session_id: str, turn_id: str) -> None:
        """The series and task checks for the series or task this turn belongs to."""
        try:
            store = self.recordings_store
            store.flush()
            loaded = store.load_turn(turn_id)
            if loaded is None:
                return
            turn, _steps = loaded
            if turn.get("automation"):
                self._scope_failed_in_a_row(turn["automation"]["task_id"])
        except Exception:  # noqa: BLE001 - a check never breaks anything else
            logger.exception("series and task checks failed for %s", turn_id)

    def _store_scope_issues(self, turn_ids: Iterable[str], found: dict[str, list[dict[str, Any]]],
                            checks: Iterable[str]) -> None:
        """Replace, on each of `turn_ids`, the issues of `checks` with what `found` says."""
        checks = set(checks)
        store = self.recordings_store
        for tid in dict.fromkeys(list(turn_ids) + list(found)):
            have = store.read_turn_issues(tid)
            if have is None:
                continue  # never checked yet: the re-check will store it with these
            seen = bool(have.pop("seen", False))
            keep = [i for i in have.get("issues") or [] if i.get("check") not in checks]
            new = found.get(tid, [])
            old = [i for i in have.get("issues") or [] if i.get("check") in checks]
            if [(i["check"], i.get("text")) for i in old] == [(i["check"], i.get("text")) for i in new]:
                continue
            result = {**have, "issues": keep + [{k: v for k, v in i.items() if k != "turn_id"} for i in new]}
            result["warn"] = sum(1 for i in result["issues"] if i.get("severity") == "warn")
            result["info"] = sum(1 for i in result["issues"] if i.get("severity") == "info")
            fine = [f for f in result.get("fine") or [] if f.get("check") not in checks]
            result["fine"] = fine
            added = {(i["check"], i.get("text")) for i in new} - {(i["check"], i.get("text")) for i in old}
            store.write_issues(tid, result, seen=seen and not added)

    def _first_step(self, turn_id: str) -> Optional[dict[str, Any]]:
        loaded = self.recordings_store.load_turn(turn_id)
        if loaded is None:
            return None
        top = [s for s in loaded[1] if s.get("parent_step_id") is None and not s.get("shadow")]
        return {**top[0], "turn_id": turn_id} if top else {"step_id": None, "seq": None, "turn_id": turn_id}

    def _scope_failed_in_a_row(self, task_id: str) -> None:
        detail = self.get_automation(task_id)
        banner = detail.get("failed_in_a_row")
        runs = detail.get("runs") or []
        turn_ids = [r["first_turn_id"] for r in runs if r.get("first_turn_id")]
        found: dict[str, list] = {}
        if banner and banner.get("turn_id"):
            series = [{"health": "failed" if r["health"] in ("failed", "did_not_finish") else r["health"],
                       "error": r.get("error") or (r.get("check_titles") or [None])[0]}
                      for r in sorted(runs, key=lambda x: x.get("started_at") or 0)]
            issue = _obs_scopes.failed_in_a_row_issue(series, self._first_step(banner["turn_id"]))
            if issue is not None:
                found[banner["turn_id"]] = [issue]
        self._store_scope_issues(turn_ids, found, ["failed_in_a_row"])

    def recording_turn_steps(self, session_id: str, turn_id: str) -> dict[str, Any]:
        rec = self.recordings_store.load_recording(session_id)
        return {"steps": recording_api.turn_steps(rec, turn_id)}

    def recording_step(self, session_id: str, step_id: str) -> dict[str, Any]:
        rec = self.recordings_store.load_recording(session_id)
        found = recording_api.step(
            rec, step_id, get_piece=self.recordings_store.get_piece,
            messages=self.session_messages(session_id),
            audit_rows=lambda call_id: self.audit_store.list(session_id=session_id, call_id=call_id),
        )
        return {"step": found} if found is not None else {"step": None, "error": "no such step"}

    def usage_names(self) -> dict[str, str]:
        """Coworker names by id, for the Usage page: the installed coworkers, else the name
        kept with the coworker's last seen version (a deleted or renamed one, M3-R1)."""
        names: dict[str, str] = {}
        for v in self.recordings_store.persona_versions():
            if v.get("name"):
                names[v["persona_id"]] = v["name"]
        try:
            for entry in self.personas.list_all():
                pid = entry.get("id")
                if pid:
                    names[pid] = entry.get("name") or pid
        except Exception:  # noqa: BLE001
            logger.exception("could not list coworkers for the Usage page")
        return names

    def usage_rollup(self, *, start: int, end: int, group: list[str], days: list,
                     where: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        out = usage_api.rollup(self.recordings_store, start=start, end=end, group=group, days=days, where=where)
        out["names"] = self.usage_names()
        out["machine"] = _obs_stamps.machine_stamp()
        tasks = {t.id: t.title for t in self.task_store.list()}
        out["automations"] = tasks
        return out

    def usage_heaviest(self, *, start: int, end: int, limit: int = 20,
                       persona_id: Optional[str] = None) -> dict[str, Any]:
        out = usage_api.heaviest(self.recordings_store, start=start, end=end, limit=limit,
                                 title_of=self.session_store.display_title, persona_id=persona_id)
        out["names"] = self.usage_names()
        return out

    def usage_approver(self, *, start: int, end: int, persona_id: Optional[str] = None) -> dict[str, Any]:
        return usage_api.approver(self.recordings_store, start=start, end=end, persona_id=persona_id)

    def usage_ratings(self, *, start: int, end: int, persona_id: Optional[str] = None) -> dict[str, Any]:
        """The Ratings card on Usage (T3-10)."""
        out = usage_api.ratings(self.recordings_store, start=start, end=end, persona_id=persona_id,
                                title_of=self.session_store.display_title)
        out["names"] = self.usage_names()
        return out

    def current_persona_fp(self, persona_id: str) -> Optional[str]:
        """The coworker's fingerprint now, worked out as the session build does (E16)."""
        entry = self.personas.get(persona_id)
        if entry is None:
            return None
        try:
            # T3-15 (d): from the built agent, as the session does (agent.py). A coworker built
            # in code (the default, OpenWorker) has no manifest, so reading the manifest's
            # prompt gave it no current version at all.
            agent = entry.agent()
            skill_dir = self.persona_skill_scope(persona_id)[0]
            return _obs_stamps.persona_fingerprint(agent.name, agent.system_prompt,
                                                   [skill_dir] if skill_dir is not None else [])
        except Exception:  # noqa: BLE001
            return None

    def persona_doing(self, persona_id: str, *, days: int = 30, end: Optional[int] = None) -> dict[str, Any]:
        """OB-15: "How it's been doing", one row per fingerprint, this machine only."""
        end = int(time.time() * 1000) if end is None else int(end)
        start = end - max(1, min(int(days), 90)) * 24 * 60 * 60 * 1000
        return usage_api.persona_doing(self.recordings_store, persona_id, start=start, end=end,
                                       current_fp=self.current_persona_fp(persona_id))

    def persona_version_diff(self, persona_id: str, fp_from: str, fp_to: str) -> dict[str, Any]:
        return usage_api.version_diff(self.recordings_store, persona_id, fp_from, fp_to)

    FEEDBACK_REASONS = ("wrong_answer", "too_slow", "did_unasked", "did_not_finish", "other")

    def turn_feedback(self, session_id: str, turn_id: str) -> dict[str, Any]:
        fb = self.recordings_store.get_feedback(turn_id)
        if fb is not None and fb.get("session_id") != session_id:
            fb = None
        return {"feedback": fb, "where": self.observability.feedback_destination(note=bool(fb and (fb.get("content") or {}).get("note")))}

    def put_turn_feedback(self, session_id: str, turn_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """OB-5 (E27a): store a turn's rating on this machine, replacing any earlier one. The
        auto-approved tool steps of the turn at this moment go with it (the "did something I
        didn't ask" link to the auto-approver). A rating with `rating: null` is removed."""
        loaded = self.recordings_store.load_turn(turn_id)
        if loaded is None or loaded[0].get("session_id") != session_id:
            return 404, {"error": "no such turn"}
        rating = body.get("rating")
        if rating is None:
            self.recordings_store.delete_feedback(turn_id)
            return 200, {"feedback": None, "where": self.observability.feedback_destination(note=False)}
        if rating not in ("up", "down"):
            return 400, {"error": "rating must be up or down"}
        reasons = [r for r in dict.fromkeys(body.get("reasons") or []) if r in self.FEEDBACK_REASONS]
        if len(reasons) != len(list(dict.fromkeys(body.get("reasons") or []))):
            return 400, {"error": f"reasons must be among {list(self.FEEDBACK_REASONS)}"}
        note = body.get("note")
        note = str(note).strip()[:4000] if note else None
        auto = [s["step_id"] for s in loaded[1] if s.get("kind") == "tool" and s.get("parent_step_id") is None
                and ((s.get("attrs") or {}).get("decision") or {}).get("origin") == "reviewer"]
        fb = self.recordings_store.put_feedback({"turn_id": turn_id, "session_id": session_id, "rating": rating,
                                                 "reasons": reasons, "note": note or None, "auto_approved": auto})
        self.observability.wake()
        return 200, {"feedback": fb, "where": self.observability.feedback_destination(note=bool(note))}

    def turn_footer(self, session_id: str, turn_id: str) -> dict[str, Any]:
        """OB-5: the numbers under an answer, from the turn's own steps: time, tokens ("this
        turn"), warnings, auto-approved steps and approval cards shown (by `for_call_id`)."""
        loaded = self.recordings_store.load_turn(turn_id)
        if loaded is None or loaded[0].get("session_id") != session_id:
            return {"turn": None}
        turn, steps = loaded
        n = recording_rollups.turn_numbers(turn, steps, self.recordings_store.read_turn_issues(turn_id))
        cards = {(s.get("attrs") or {}).get("for_call_id") for s in steps if s.get("kind") == "wait"
                 and (s.get("attrs") or {}).get("kind") == "approval" and (s.get("attrs") or {}).get("for_call_id")}
        return {"turn": {"turn_id": turn_id, "seq": turn.get("seq"), "status": turn.get("status"),
                         "duration_ms": turn.get("duration_ms"), "active_ms": n["active_ms"],
                         "total": n["total"], "at_least": n["at_least"], "warn": n["warn"],
                         "auto_approved": len(n["auto_approved"]), "asked": len(cards),
                         "live_checks": len(n["checks"])},
                "feedback": self.recordings_store.get_feedback(turn_id),
                "recording": bool(self.observability.settings.record)}

    def session_footers(self, session_id: str) -> dict[str, Any]:
        """Every turn's footer numbers in one call, for the chat view (OB-5)."""
        rec = self.recordings_store.load_recording(session_id)
        issues = self.recordings_store.read_issues(session_id)
        fbs = {f["turn_id"]: f for f in self.recordings_store.session_feedback(session_id)}
        steps_of: dict[str, list] = {}
        for s in rec.get("steps") or []:
            steps_of.setdefault(s.get("turn_id"), []).append(s)
        out = []
        for t in rec.get("turns") or []:
            steps = steps_of.get(t["turn_id"], [])
            n = recording_rollups.turn_numbers(t, steps, issues.get(t["turn_id"]))
            cards = {(s.get("attrs") or {}).get("for_call_id") for s in steps if s.get("kind") == "wait"
                     and (s.get("attrs") or {}).get("kind") == "approval" and (s.get("attrs") or {}).get("for_call_id")}
            out.append({"turn_id": t["turn_id"], "seq": t.get("seq"), "status": t.get("status"),
                        "started_at": t.get("started_at"), "first_message_id": t.get("first_message_id"), "last_message_id": t.get("last_message_id"),
                        "duration_ms": t.get("duration_ms"), "active_ms": n["active_ms"], "total": n["total"],
                        "at_least": n["at_least"], "warn": n["warn"], "auto_approved": len(n["auto_approved"]),
                        "asked": len(cards), "live_checks": len(n["checks"]),
                        "wake": t.get("wake"), "feedback": fbs.get(t["turn_id"])})
        return {"turns": out, "recording": bool(self.observability.settings.record),
                "where": self.observability.feedback_destination(note=False)}

    # -- observability: export and its settings (OB-6) ---------------------------------------
    def _export_on_turn_end(self, event: dict[str, Any]) -> None:
        """A turn ended: the exporter sends soon. A late step (the session title) goes with
        the exporter's next pass, within its flush interval."""
        if event.get("type") == "turn_ended":
            self.observability.wake()

    def load_org_policy(self) -> Optional[dict[str, Any]]:
        """The organisation policy that may manage the Observability page, or None.

        This app has no fleet or remote policy mechanism, so the default is no policy. It is
        the one place a deployment would plug one in (override this method, or call
        `apply_org_policy` when its policy changes); the page and the exporter already honour
        a policy's `observability_export` field (`observability.export.managed_export`).
        Keys inside a policy must go through `take_policy_secrets` first."""
        return None

    def apply_org_policy(self, policy: Optional[dict[str, Any]]) -> None:
        """The org policy changed: its `observability_export` field manages the page."""
        from ..observability.export import take_policy_secrets

        # A policy that is gone takes the keys it stored with it.
        self.observability.apply_policy(take_policy_secrets(policy or {}, self.secrets))

    def recording_usage(self, session_id: str) -> dict[str, Any]:
        return recording_api.usage(self.recordings_store.load_recording(session_id), session_id)

    def _forward_recording_event(self, event: dict[str, Any]) -> None:
        """Queue one recording event for the session's sockets; a batch goes out every
        100 ms as `{"type": "step", "events": [...]}`, so a burst of steps does not flood
        the connection (P-5). Older app versions ignore the unknown type."""
        session_id = event.get("session_id")
        loop = self._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()  # a turn's start runs on the server's loop
            except RuntimeError:
                loop = self._live_loop
        if not session_id or loop is None:
            return
        self._live_loop = loop
        with self._live_steps_lock:
            batch = self._live_steps.setdefault(session_id, [])
            batch.append(event)
            # Bounded: with no reader draining it, the batch can't grow without end.
            if len(batch) > self.LIVE_STEP_BATCH_MAX:
                del batch[: len(batch) - self.LIVE_STEP_BATCH_MAX]
            # One flush in flight per session, tracked explicitly, so a scheduling failure is
            # retried by the next event instead of stalling the session for good (OPE-261).
            pending = getattr(self, "_live_flush_pending", None)
            if pending is None:
                pending = self._live_flush_pending = set()
            schedule = session_id not in pending
            if schedule:
                pending.add(session_id)
        if schedule:
            try:
                loop.call_soon_threadsafe(
                    loop.call_later, self.LIVE_STEP_BATCH_S, self._send_live_steps, session_id
                )
            except RuntimeError:
                # The loop is closed or stale: let the next event try again (on a live loop).
                with self._live_steps_lock:
                    self._live_flush_pending.discard(session_id)

    def _send_live_steps(self, session_id: str) -> None:
        with self._live_steps_lock:
            events = self._live_steps.pop(session_id, [])
            pending = getattr(self, "_live_flush_pending", None)
            if pending is not None:
                pending.discard(session_id)
        if events and self.has_session_clients(session_id):
            asyncio.ensure_future(self.broadcast_session(session_id, {"type": "step", "events": events}))

    def _inbox_item_changed(self, item: Any) -> None:
        """A card was added or moved to the Inbox: tell the waiting engine where it is shown
        (observability §5.4, a wait step's `where`)."""
        from ..inbox import VIS_INBOX

        engine = self._engines.get(item.session_id)
        note = getattr(engine, "note_wait_where", None)
        if note is not None and item.tool_call_id:
            note(item.tool_call_id, "inbox" if item.visibility == VIS_INBOX else "session")

    async def aclose(self) -> None:
        # Before anything is stopped: `Scheduler.stop` below cancels in-flight runs, and
        # their `finally: mark_idle` must not start a parked durable resume on the way out.
        self._closing = True
        await self.scheduler.stop()
        await self.stop_gateway()
        await self.mcp.aclose()
        self._obs_closing.set()
        self._scope_pool.shutdown(wait=False, cancel_futures=True)
        self.observability.close()
        self.recordings_store.close()
        self.audit_store.close()

    # -- automation (scheduled tasks) -------------------------------------------
    def approval_prompt_data(self, session_id: str, request) -> dict[str, Any]:
        """Extra Inbox-item payload for a parked approval. Always carries the tool name +
        arguments so the GUI can render the same humanized card (§35) it shows live —
        without them a reopened session fell back to the raw 'Run `tool`?' treatment.
        Automation runs additionally carry the owning task + (when the call is eligible)
        the exact target a standing rule would pin: the GUI offers "Allow every time" only
        when both are present — in-app only, never on Slack-mirrored buttons (§25)."""
        from ..permissions import standing_rule_candidate

        data: dict[str, Any] = {
            "tool": request.tool_name,
            "arguments": getattr(request, "arguments", None) or {},
        }
        task = self.task_store.task_for_run_session(session_id)
        if task is None:
            return data
        data.update({"task_id": task.id, "task_title": task.title})
        target = standing_rule_candidate(
            request.tool_name,
            getattr(request, "arguments", None) or {},
            getattr(request, "metadata", None),
        )
        if target:
            data["standing_target"] = target
        return data

    def mint_task_rule(
        self, session_id: str, tool_name: str, arguments: Any, metadata: Any = None
    ) -> bool:
        """Persist a standing rule a human minted via "Allow every time" on a run's
        approval card (§25's retrofit path). Server-side validation, not trust in the
        card: the session must be an automation run, and the call either names a target
        (external risk, declared target argument) or is a tool eligible for a
        target-less grant (egress — see standing_tool_candidate). Also applies the rule
        to the live engine so the run's next call auto-allows."""
        from ..permissions import standing_rule_candidate, standing_tool_candidate

        task = self.task_store.task_for_run_session(session_id)
        if task is None:
            return False
        target = standing_rule_candidate(tool_name, arguments or {}, metadata)
        if target:
            minted = task.add_rule(tool_name, target)
        elif standing_tool_candidate(tool_name, metadata):
            # No target to bind (web_search takes a query, not a destination). Grant the
            # tool for this task instead of downgrading to a one-off — otherwise the
            # routine asks the same question on every run and "Always" means nothing.
            target, minted = None, task.add_tool_rule(tool_name)
        else:
            return False
        if not minted:
            return False
        self.task_store.save(task)
        engine = self._engines.get(session_id)
        if engine is not None:
            if target is None:
                engine.permissions.allow_tool_for_session(tool_name)
            else:
                engine.permissions.task_rules.setdefault(tool_name, set()).add(target)
        try:
            self.audit_store.append(
                {
                    "session_id": session_id,
                    "tool": tool_name,
                    "arguments": arguments or {},
                    "stage": "standing_rule_minted",
                    "status": "granted",
                    "reason": (
                        f"allow every time: {tool_name} → {target} (task {task.id})"
                        if target
                        else f"allow every time: {tool_name}, any arguments (task {task.id})"
                    ),
                }
            )
        except Exception:
            pass
        return True

    def approval_outcome(self, resolution: str, request, session_id: str):
        """Map an approval resolution (from any surface) to an ApprovalOutcome, handling
        the task-persistent "always_task" vocabulary alongside the session-scoped ones.

        Server-side validated, not trusted from the caller: a grant that no UI offers for
        this tool is downgraded to a one-time approval rather than honoured. The GUI already
        hides the broad "always allow" for run_shell / connectors / save_skill, and Slack
        mirrors only ever render approve/deny — but `POST /v1/inbox/{id}/resolve` takes a raw
        string, so without this check any local API caller could mint a session-wide
        any-argument shell grant. Same philosophy as mint_task_rule: validate here, don't
        trust the card.
        """
        from ..engine import ApprovalOutcome

        if resolution == "always_task":
            minted = self.mint_task_rule(
                session_id,
                request.tool_name,
                getattr(request, "arguments", None),
                getattr(request, "metadata", None),
            )
            if not minted:
                self._audit_grant_refused(session_id, request, resolution)
            return ApprovalOutcome.ONCE
        try:
            outcome = ApprovalOutcome(resolution)
        except ValueError:
            if resolution == "allow":
                return ApprovalOutcome.ONCE
            if resolution == "always":
                outcome = ApprovalOutcome.ALWAYS_TOOL
            else:
                return ApprovalOutcome.DENY
        if outcome in (
            ApprovalOutcome.ALWAYS_TOOL,
            ApprovalOutcome.ALWAYS_COMMAND,
            ApprovalOutcome.ALWAYS_DOMAIN,
        ) and not _grant_offered(outcome, request):
            self._audit_grant_refused(session_id, request, resolution)
            return ApprovalOutcome.ONCE
        return outcome

    def audit_autonomy_change(
        self, session_id: str, kind: str, before: Any, after: Any
    ) -> None:
        """Record a change to how much the agent may do unsupervised — the permission mode,
        or the attended/unattended toggle. Without this, "who turned on auto mode, and when"
        is unanswerable from the audit store, which is at odds with the per-call trail the
        rest of the engine keeps. Raising autonomy is flagged so it can be filtered."""
        # AUTO_APPROVE sits above interactive (turning the reviewer on means fewer human
        # checks — that IS raising autonomy) and below bypass, which removes checks
        # entirely. "auto" is the legacy spelling of "bypass-approvals".
        order = {
            "discuss": 0,
            "plan": 1,
            "interactive": 2,
            "custom": 2,
            "auto-approve": 3,
            "auto": 4,
            "bypass-approvals": 4,
        }
        raised = (
            order.get(str(after), 0) > order.get(str(before), 0)
            if kind == "mode"
            else bool(after) and not bool(before)
        )
        try:
            self.audit_store.append(
                {
                    "session_id": session_id,
                    "tool": "",
                    "arguments": {},
                    "stage": f"{kind}_changed",
                    "status": "raised" if raised else "lowered",
                    "reason": f"{kind}: {before} → {after}",
                }
            )
        except Exception:
            pass

    def set_unattended(self, session_id: str, on: bool) -> dict[str, Any]:
        """Flip the attended/unattended toggle, with an audit row. Note this changes only
        WHERE the human is reached, never the autonomy ceiling (that's the mode) — but it is
        still worth recording, since an unattended session routes prompts away from the
        screen the user is looking at."""
        before = self.unattended.is_unattended(session_id)
        self.unattended.set(session_id, on)
        if before != on:
            self.audit_autonomy_change(session_id, "unattended", before, on)
        return {"ok": True, "session_id": session_id, "unattended": on}

    def _audit_grant_refused(self, session_id: str, request, resolution: str) -> None:
        try:
            self.audit_store.append(
                {
                    "session_id": session_id,
                    "tool": getattr(request, "tool_name", ""),
                    "arguments": getattr(request, "arguments", None) or {},
                    "stage": "grant_refused",
                    "status": "downgraded",
                    "reason": (
                        f"resolution {resolution!r} is not offered for this tool — "
                        "applied as a one-time approval"
                    ),
                }
            )
        except Exception:
            pass

    def _scheduled_approver(self, task, session_id: str):
        from ..engine import ApprovalOutcome
        from ..permissions import WRITE_TOOLS

        name_allowed = task.name_allowed_tools()

        async def approver(request):
            # Unattended: auto-allow the deliverable writes (path-scoped to the task
            # workspace) + tools the task allows BY NAME (legacy entries). Target-bound
            # rules never reach here — the permission engine matched them already.
            if request.tool_name in WRITE_TOOLS or request.tool_name in name_allowed:
                return ApprovalOutcome.ONCE
            # Anything else parks in the Inbox and suspends the run (§25 graceful
            # degradation — an ungranted automation still works, it just asks). The item
            # carries the task binding so the in-app card can offer "Allow every time";
            # the Slack mirror renders only Approve/Deny buttons.
            item = self.inbox.add_approval(
                session_id,
                f"Run `{request.tool_name}`?",
                body=_approval_body(request),
                inbox=self.inbox_routing.route_for(session_id, task.agent),
                tool_call_id=getattr(request, "tool_call_id", None),
                data=self.approval_prompt_data(session_id, request),
            )
            if item.state == "pending":
                self.persist_session(session_id)
                await self.mirror_inbox_item(item)
            resolution = await self.inbox.wait(item.id)
            return self.approval_outcome(resolution, request, session_id)

        return approver

    def _seed_task_permissions(self, engine: TurnEngine, task) -> None:
        """Apply a task's standing allowances to an engine: target-bound rules feed the
        permission engine's matcher (connector tools included — the target binding is the
        safety); name-only legacy entries keep their session-allowlist behavior."""
        engine.permissions.task_rules = task.standing_rules()
        for tool in task.name_allowed_tools():
            engine.permissions.allow_tool_for_session(tool)
        # Pre-approved shell commands: the model field existed, but was never fed to the
        # engine, so an unattended run still parked on an approval nobody would answer.
        for cmd in task.always_allowed_commands:
            engine.permissions.allow_command_for_session(cmd)

    def _build_task_engine(self, task, *, session_id: str) -> TurnEngine:
        ag = get_agent(task.agent)
        if self.is_temp_workspace(task.workspace):
            # Only the task's own scratch folder is auto-created — a real folder the user
            # pointed the automation at is never conjured back into existence here (see
            # `_automation_workspace_error`, checked by callers before this ever runs).
            Path(task.workspace).mkdir(parents=True, exist_ok=True)
        engine = build_engine(
            agent=ag,
            workspace=task.workspace,
            # `_session_model_target`: a task object read just before a pull cleared its
            # de-listed gateway override (`_reconcile_aigw_stores`) still must not run on it.
            model=self._session_model_target(task.model) or task.model or self.model,
            mode=Mode.INTERACTIVE,
            approver=self._scheduled_approver(task, session_id),
            provider=self.provider,
            memory_store=self.memory_store,
            memory_workspace=self._memory_key_for(None, task.workspace),
            memory_off=not self.memory_settings.enabled,
            memory_saving_enabled=lambda: self.memory_settings.enabled,
            # Callable, not a snapshot: editing your instructions in Settings applies
            # to conversations already open (same reason as the saving switch).
            user_rules=lambda: self.memory_settings.user_rules,
            on_memory_saved=self._memory_saved_notifier(session_id),
            secrets=self.secrets,
            # No scheduling tools inside a scheduled run: the executing agent's job is to DO the
            # task, and instructions that mention timing ("every day at 5:32pm…") otherwise tempt
            # it to create another automation instead of running this one.
            task_store=None,
            session_id=session_id,
            audit_sink=self.audit_store.append,
            # Scheduled runs respect the same per-session connection hierarchy as live sessions:
            # expose only the persona's effective-enabled connectors' tools (§4.3).
            connector_filter=self.effective_connectors(session_id, task.agent),
            skill_filter=lambda sid=session_id, w=task.workspace, a=task.agent: (
                self.effective_skill_names(sid, w, agent=a)
            ),
            extra_skill_dirs=(
                [d] if (d := self.persona_skill_scope(task.agent)[0]) is not None else None
            ),
            # No force-run inside a scheduled run, so manual skills stay unavailable here
            # (来源与升级 §3); switching one to auto is how a task gets it.
            external_skill_dirs=self.skill_sources.loader_dirs,
            skill_invocation=lambda sid=session_id, w=task.workspace, a=task.agent: (
                self.skill_invocation_state(sid, w, agent=a)
            ),
        )
        # Observability (E1): a scheduled run's turns are recorded too (its health, OB-18).
        engine.recorder = self.recorder if self.observability.settings.record else None
        engine.persona_id = task.agent or engine.persona_id
        self._note_persona_version(engine)
        self._seed_task_permissions(engine, task)
        # A scheduled run is one finite turn with nobody watching: a background child
        # would outlive it and its report would land in a run record that is already
        # closed. The synchronous `explore` stays; the spawn family does not.
        if getattr(engine, "agent_tasks", None) is not None:
            from ..tools.agent_tasks import _SPAWN_TOOLS

            for name in _SPAWN_TOOLS:
                engine.registry._tools.pop(name, None)
            engine.agent_tasks = None
        return engine

    # -- mirroring inbox items to a bound channel -------------------------------
    async def mirror_inbox_item(self, item) -> None:
        """Mirror an Inbox item to its bound channel. Discrete choices (approve/deny, ask_user
        options) render as BUTTONS — the item id rides in each, so a click resolves it
        unambiguously. Free-text answers aren't offered over messaging (open the app).

        Two independent mirrors, two different visibility rules. The bound-channel mirror is the
        Inbox's own transport, so it stays UNATTENDED-only (`visibility == inbox`) exactly as it
        has always been — the callers used to carry that test and now it lives here, since the WS
        handler calls this unconditionally. The WeChat mirror is the opposite case: the person is
        on their phone, away from the computer where the inline card renders, and an attended
        session's prompt is precisely the one they cannot see. It fires either way.
        """
        from ..inbox import VIS_INBOX
        from ..interactions import buttons_for

        await self._mirror_to_weixin(item)
        if getattr(item, "visibility", VIS_INBOX) != VIS_INBOX:
            return
        binding = self.inbox_routing.binding_for(item.inbox)
        if not (binding.channel and self.gateway is not None):
            return
        if binding.channel == "slack":
            team_id, _ = slack_split(binding.target)
            # Legacy bindings may predate approval ownership. Keep the item
            # available in-app, but never mirror it to an ownerless channel.
            if not self.slack_approval_owner_ids(team_id):
                return
        target = f"{binding.channel}:{binding.target}"
        body = "\n".join(p for p in (item.title, item.body) if p).strip()
        buttons = buttons_for(item)
        try:
            if buttons:
                await self.gateway.deliver_interactive(target, body, buttons)
            else:
                await self.gateway.deliver(
                    target,
                    f"{body}\n(Open the app to respond.)\n[ow:{item.id}]".strip(),
                )
        except Exception:
            pass

    # -- mirroring prompts to personal WeChat -----------------------------------
    def _weixin_peer_for_session(self, session_id: str) -> str:
        """The WeChat peer this session answers to, or "".

        The §31 mention-thread map already means "this session owns replies to this target",
        and the DM path writes `weixin:<peer> → session` into it on every inbound message
        (`_dispatch_inbound`). Reading it back is the whole binding — no second registry, no
        new setting, and it is bidirectional: `mention_sessions.get(target)` is what the reply
        path uses to find the session again.
        """
        for target in self.mention_sessions.targets_for(session_id):
            if target.startswith("weixin:"):
                return target
        return ""

    def _spawn_weixin_task(self, coro) -> None:
        """Run `coro` on the live loop, keeping a strong reference. No loop (tests, threads) →
        close the coroutine rather than leak an un-awaited warning."""
        spawn_retained(self._wx_tasks, coro)

    async def _weixin_say(self, target: str, text: str) -> None:
        if not target or self.gateway is None:
            return
        try:
            await self.gateway.deliver(target, text)
        except Exception:
            logger.debug("weixin notice to %s failed", target, exc_info=True)

    def _weixin_say_soon(self, target: str, text: str) -> None:
        """`_weixin_say` from the synchronous reply path."""
        self._spawn_weixin_task(self._weixin_say(target, text))

    async def _mirror_to_weixin(self, item) -> None:
        """Mirror a pending prompt to the WeChat peer bound to its session, as a numbered
        plain-text card. Records what was offered in `item.data["wx"]` so a reply can be scored
        against exactly that (and survive a restart), then arms the expiry watchdog."""
        from ..interactions import choice_payloads, choices_for, weixin_prompt

        if self.gateway is None or getattr(item, "state", "pending") != "pending":
            return
        if item.kind not in WX_PROMPT_KINDS:
            return
        data = getattr(item, "data", None)
        if data is None or data.get("wx"):
            return  # already mirrored (a durable-resume re-raise reuses the same item)
        target = self._weixin_peer_for_session(item.session_id)
        if not target:
            return
        choices = choices_for(item)
        grouped = len(getattr(item, "questions", None) or []) > 1
        # A grouped ask_user form can't be answered by one reply; the card says so and is NOT
        # registered, so whatever the person types next reaches the agent as an ordinary message.
        answerable = not grouped and (
            bool(choices) or (item.kind == "question" and item.allow_text)
        )
        try:
            sent = await self.gateway.deliver(
                target, weixin_prompt(item, WX_PROMPT_TTL_MIN)
            )
        except Exception:
            logger.debug("weixin prompt mirror failed", exc_info=True)
            return
        # The binding outlives the connection (it is just the mention-thread entry the last DM
        # wrote), so a disconnected WeChat still resolves to a target and `deliver` answers
        # "no adapter". Registering the card then would arm a watchdog for a prompt NOBODY was
        # shown, and quietly decline it half an hour later.
        if not getattr(sent, "ok", False) or not answerable:
            return
        data["wx"] = {
            "target": target,
            "expires_at": _epoch() + WX_PROMPT_TTL_MIN * 60,
            "choices": choice_payloads(choices),
        }
        self.inbox._save()
        self._arm_weixin_watchdog(item.id)

    def _arm_weixin_watchdog(self, item_id: str) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        old = self._wx_watchdogs.pop(item_id, None)
        if old is not None:
            old.cancel()
        self._wx_watchdogs[item_id] = loop.create_task(
            self._expire_weixin_prompt(item_id)
        )

    def cancel_weixin_watchdog(self, item_id: str) -> None:
        task = self._wx_watchdogs.pop(item_id, None)
        if task is not None:
            task.cancel()

    def cancel_weixin_watchdogs_for_session(self, session_id: str) -> None:
        """Disarm the expiry tasks of a session's still-pending prompts.

        `InboxStore.resolve_session` closes a deleted session's items in bulk — the one
        resolution path that doesn't run through `resolve_inbox`, so without this its
        watchdogs would idle for the rest of the TTL holding a dead item. Call it BEFORE
        the bulk resolve, while the items are still pending and listed."""
        for item in self.inbox.pending(session_id):
            self.cancel_weixin_watchdog(item.id)

    async def _expire_weixin_prompt(self, item_id: str) -> None:
        """Close a WeChat-mirrored prompt that nobody answered. `InboxStore.wait` has no
        timeout, so without this the suspended turn would wait forever on a phone the person
        put down."""
        from ..interactions import WX_TIMED_OUT, deny_resolution

        try:
            await asyncio.sleep(WX_PROMPT_TTL_MIN * 60)
        except asyncio.CancelledError:
            raise
        self._wx_watchdogs.pop(item_id, None)
        item = self.inbox.get(item_id)
        if item is None or item.state != "pending":
            return
        resolution = deny_resolution(item)
        if not self.inbox.resolve(item_id, resolution):
            return
        wx = (getattr(item, "data", None) or {}).get("wx") or {}
        await self._weixin_say(wx.get("target", ""), WX_TIMED_OUT)
        self.notify_prompt_resolved(item, resolution, via="timeout")
        if not self.is_running(item.session_id):
            await self._durable_resume(item)

    # -- interactive prompt buttons (Slack/Telegram) ----------------------------
    async def _on_interaction(self, event) -> None:
        """A button click on a mirrored Inbox prompt. The button value carries the item id + the
        resolution, so this is unambiguous — resolve the item, then swap the buttons for the
        outcome. Resolving releases any agent suspended on it (first-responder-wins)."""
        from ..interactions import decode

        decoded = decode(getattr(event, "value", "") or "")
        if decoded is None:
            return
        item_id, resolution = decoded
        item = self.inbox.get(item_id)
        if item is None:
            return
        if item.kind in self._PROTECTED_ITEM_KINDS:
            if not self._actor_owns_protected_item(
                item,
                platform=str(getattr(event, "platform", "") or ""),
                actor_id=str(getattr(event, "user_id", "") or ""),
                chat_id=getattr(event, "chat_id", "") or "",
                team_id=getattr(event, "team_id", None),
            ):
                platform = str(getattr(event, "platform", "") or "")
                if self.gateway is not None:
                    # Slack answers with an ephemeral; everywhere else the gateway's
                    # reject path is a no-op, so send the same sentence as a plain reply.
                    await self.gateway.reject_interaction(event)
                    if platform != "slack":
                        from ..connectors.base import format_target
                        from ..connectors.gateway import APPROVAL_OWNER_REQUIRED

                        try:
                            await self.gateway.deliver(
                                format_target(platform, str(getattr(event, "chat_id", "") or "")),
                                APPROVAL_OWNER_REQUIRED,
                            )
                        except Exception:
                            logger.debug("refusal reply failed", exc_info=True)
                return
        already = item is not None and item.state != "pending"
        resolved = await self.resolve_inbox(item_id, resolution)
        if not resolved and not already:
            return
        who = getattr(event, "user_name", None) or "someone"
        title = item.title
        outcome = "already resolved" if already else f"“{resolution}” — by {who}"
        if self.gateway is not None and getattr(event, "message_id", None):
            try:
                await self.gateway.update_message(
                    getattr(event, "platform", "slack"),
                    getattr(event, "chat_id", ""),
                    event.message_id,
                    f"{title}\n✅ {outcome}",
                )
            except Exception:
                pass

    # -- inbox replies over messaging connectors --------------------------------
    def _resolve_inbox_reply(self, event) -> bool:
        """Try to handle an inbound Slack/Telegram/WeChat message as an Inbox reply. Returns True
        if the message is consumed here (not routed as a new turn) — resolving the item also
        releases any agent suspended on it.

        Runs on the gateway's inbound hop BEFORE `_dispatch_inbound`, which is exactly why an
        answer never reaches the agent as a fresh instruction. Synchronous by contract
        (`Gateway._reply_resolver`), so everything with an await — the outbound receipt, the
        durable resume — is scheduled rather than awaited."""
        from ..inbox_routing import resolve_from_reply

        text = getattr(event, "text", "") or ""
        source = getattr(event, "source", None)
        if source is not None and getattr(source, "platform", "") == "weixin":
            handled = self._resolve_weixin_prompt_reply(source, text)
            if handled is not None:
                return handled

        def _resolve(item_id: str, resolution: str) -> bool:
            item = self.inbox.get(item_id)
            if item is None:
                return False
            # Plan and directory items need a structured JSON payload (approved/granted,
            # mode/path/writable) that a bare chat reply cannot provide. The mirrored
            # message already says "(Open the app to respond.)" and buttons_for returns
            # [] for these kinds — honour that by leaving them pending instead of
            # consuming them into a silent refusal. (The WeChat numbered-card path
            # builds the structured payload itself and never reaches here.)
            if item.kind in {"plan", "directory"}:
                return False
            platform = getattr(event.source, "platform", "")
            if item.kind in self._PROTECTED_ITEM_KINDS:
                if not self._actor_owns_protected_item(
                    item,
                    platform=str(platform or ""),
                    actor_id=str(getattr(event.source, "user_id", "") or ""),
                    chat_id=getattr(event.source, "chat_id", "") or "",
                    team_id=getattr(event.source, "team_id", None),
                    chat_type=getattr(event.source, "chat_type", "dm") or "dm",
                    target=getattr(event.source, "target", "") or "",
                ):
                    if platform != "weixin":
                        # WeChat refusals stay silent as before: its prompt flow speaks
                        # Chinese through the numbered-card path, not this sentence.
                        self._notify_refused_reply(
                            str(platform or ""),
                            getattr(event.source, "chat_id", "") or "",
                            getattr(event.source, "thread_id", None),
                        )
                    return False
            if platform == "weixin":
                # A quoted card carries the `[ow:id]` token, which by itself would let ANY
                # allow-listed WeChat sender resolve ANY session's prompt. The peer must own
                # the item's session — the same binding the numbered-reply path requires.
                if getattr(event.source, "chat_type", "dm") in ("channel", "group"):
                    return False
                if self.mention_sessions.get(
                    getattr(event.source, "target", "") or ""
                ) != item.session_id:
                    return False
            ok = self.inbox.resolve(item_id, resolution)
            if ok:
                self.cancel_weixin_watchdog(item_id)
                self.notify_prompt_resolved(
                    item, resolution, via="weixin" if platform == "weixin" else "app"
                )
                if platform == "weixin":
                    self._resume_after_reply(item)
            return ok

        return resolve_from_reply(text, _resolve) is not None

    def _resume_after_reply(self, item) -> None:
        """A connector reply resolves the item synchronously; if the asking turn is NOT live
        (restart, evicted engine) the agent has to be resumed the way `resolve_inbox` would."""
        if self.is_running(item.session_id):
            return  # the live `inbox.wait` was already released by resolve()
        self._spawn_weixin_task(self._durable_resume(item))

    def _resolve_weixin_prompt_reply(self, src, text: str) -> Optional[bool]:
        """A WeChat reply to a numbered prompt card.

        Returns True when the message is consumed here, False when it is an unrecognized
        answer that should ALSO reach the agent (it gets a nudge and keeps its turn), and None
        when this peer has no pending card at all — the caller then falls through to the
        `[ow:id]` token path and, failing that, to a normal turn.
        """
        from ..inbox_routing import choice_from_reply, is_choice_number
        from ..interactions import (
            WX_ALREADY_DONE,
            WX_BAD_PATH,
            WX_NUDGE,
            Choice,
        )

        # Group/channel traffic never answers a prompt: the binding is a 1:1 reply handle, and
        # anyone in a group could otherwise approve on the owner's behalf.
        if getattr(src, "chat_type", "dm") in ("channel", "group"):
            return None
        target = getattr(src, "target", "") or ""
        session_id = self.mention_sessions.get(target)
        if not session_id:
            return None
        pending = [
            i
            for i in self.inbox.pending(session_id)
            if ((getattr(i, "data", None) or {}).get("wx") or {}).get("target") == target
        ]
        if not pending:
            # A bare "1" is unmistakably an answer to a card. Saying so beats starting a turn
            # whose entire prompt is the digit 1.
            if is_choice_number(text):
                self._weixin_say_soon(target, WX_ALREADY_DONE)
                return True
            return None
        item = pending[-1]  # newest first: the card they are looking at
        wx = item.data["wx"]
        choices = [Choice(**c) for c in wx.get("choices", [])]
        allow_text = item.kind == "question" and bool(item.allow_text)
        resolution = choice_from_reply(text, choices, allow_text=allow_text)
        if resolution is None and item.kind == "directory":
            # There is no folder picker on a phone, so a typed absolute path IS the grant.
            looks_like_path, payload = self._weixin_directory_path(text, item)
            if looks_like_path:
                if payload is None:
                    # Don't consume the item — they can try again with a real path.
                    self._weixin_say_soon(target, WX_BAD_PATH)
                    return True
                resolution = payload
        if resolution is None:
            # Not an answer we can read. The message still belongs to the agent (it may well
            # be a question about the request), so it is steered in as usual — with a reminder
            # that the gate is still open.
            self._weixin_say_soon(target, WX_NUDGE)
            return False
        if not self.inbox.resolve(item.id, resolution):
            self._weixin_say_soon(target, WX_ALREADY_DONE)
            return True
        self.cancel_weixin_watchdog(item.id)
        self.notify_prompt_resolved(item, resolution, via="weixin")
        self._resume_after_reply(item)
        return True

    @staticmethod
    def _weixin_directory_path(text: str, item) -> tuple[bool, Optional[str]]:
        """`(looks like a path, the grant resolution)` for a typed directory reply.

        The second element is None when it looked like a path but isn't a real absolute
        directory — the caller then re-prompts instead of granting nothing."""
        import json as _json

        from ..inbox_routing import to_halfwidth

        raw = to_halfwidth(str(text or "")).strip().strip("\"'")
        if not raw or "\n" in raw:
            return False, None
        looks_like_path = (
            raw.startswith(("/", "~", "\\\\"))
            or re.match(r"^[A-Za-z]:[\\/]", raw) is not None
        )
        if not looks_like_path:
            return False, None
        try:
            path = Path(raw).expanduser()
            if not (path.is_absolute() and path.is_dir()):
                return True, None
            resolved = str(path.resolve())
        except Exception:
            return True, None
        return True, _json.dumps(
            {
                "granted": True,
                "path": resolved,
                "writable": bool((item.data or {}).get("writable", False)),
            },
            ensure_ascii=False,
        )

    # -- self-wake resumption ---------------------------------------------------
    async def _scheduler_tick(self) -> None:
        """The shared per-tick work: resume due self-wakes, then drain team queues.
        Team deliveries dispatch as tasks (a long worker turn must not stall the
        scheduler)."""
        await self.resume_due_wakes()
        try:
            await self.team_tick()
        except Exception:
            logger.exception("team tick failed")

    async def resume_due_wakes(self) -> int:
        """Resume sessions whose self-wakes are due (called each scheduler tick). A suspended
        agent (it called sleep_until / wake_on / wake_on_event and ended its turn) is re-invoked on
        its own session with a wake message so it continues where it left off. Returns the count.
        """
        resumed = 0
        for wake in self.wakes.due():
            try:
                await self._resume_wake(wake)
                resumed += 1
            except Exception:
                pass
            finally:
                self.wakes.mark_fired(wake.id)
        return resumed

    def mark_running(self, session_id: str) -> None:
        self._running_sessions.add(session_id)

    def try_mark_running(self, session_id: str) -> bool:
        """Atomically claim an idle session for one turn on the server event loop."""
        if session_id in self._running_sessions:
            return False
        self._running_sessions.add(session_id)
        return True

    def mark_idle(self, session_id: str) -> None:
        self._running_sessions.discard(session_id)
        # A durable resume that found this session busy waits for exactly this moment.
        # Started first, so a raise further down this bookkeeping can never strand it.
        try:
            self._kick_deferred_resumes(session_id)
        except Exception:
            logger.exception("could not start the parked resume for %s", session_id)
        # Every turn path (WS, background delivery, durable resume) marks idle when it
        # finishes — the one shared post-turn moment, so auto-titling hooks in here and
        # can never add latency to the response itself. Contained: naming a session is
        # cosmetic and must not take the rest of the post-turn bookkeeping (the team
        # drain kick, the promotion rebuild) down with it.
        try:
            self._maybe_autotitle(session_id)
        except Exception:
            logger.exception("auto-title failed for %s", session_id)
        # The turn boundary for a session whose gateway model left the server list while
        # it was running: the pull skipped it then (a model is never swapped under a
        # turn), so it moves to the default now. Contained like the hook above.
        try:
            self._reconcile_session_at_boundary(session_id)
        except Exception:
            logger.exception("model reconcile failed for %s", session_id)
        # Team sessions: a finished turn is the moment new board events exist (an
        # assign, a review transition) — kick the queue drain now instead of waiting
        # for the next scheduler tick. Cheap no-op for teamless sessions.
        if self.teams.for_lead_session(session_id):
            self._team_last_alive[session_id] = time.time()
        if self._loop is not None and (
            self.teams.for_lead_session(session_id)
            or self.teams.for_worker_session(session_id)
        ):
            asyncio.run_coroutine_threadsafe(self.team_tick(), self._loop)
        if session_id in self._promotion_rebuild:
            # Promotion happened this turn: drop the cached engine so the next turn
            # rebuilds with the new primary (relative anchoring, env snapshot, git).
            self._promotion_rebuild.discard(session_id)
            self._engines.pop(session_id, None)

    def is_running(self, session_id: str) -> bool:
        return session_id in self._running_sessions

    def spawn_turn_task(self, coro) -> asyncio.Task | None:
        """Run a WS turn (`run_turn` in app.py) on the live loop, keeping a strong
        reference — same pattern as `_spawn_weixin_task`/`_autotitle_tasks`. Right now
        every suspend point a turn can sit at (engine._cancel, an `inbox` wait, the tool
        executor thread, a timer handle) happens to be anchored by something else, so
        this is a guard against that changing rather than a fix for an observed loss."""
        return spawn_retained(self._turn_tasks, coro)

    def spawn_background(self, coro) -> asyncio.Task | None:
        """Fire-and-forget a background flow (see `_bg_tasks` above) with a strong
        reference kept for as long as it runs. Thin wrapper over `spawn_retained`."""
        return spawn_retained(self._bg_tasks, coro)

    async def _resume_wake(self, wake) -> None:
        message = self._wake_message(wake)
        # A lead's timer wake carries the staleness digest — pure code over the
        # board, scoped by role membership (teamless sessions get a bare wake).
        digest = self.team_staleness_digest(wake.session_id)
        if digest:
            message = f"{message}\n\n{digest}"
        await self.deliver_to_session(wake.session_id, message)

    async def deliver_to_session(
        self, session_id: str, message: str, *, source: Optional[dict[str, Any]] = None
    ) -> None:
        """Deliver an out-of-band message to a (durable) session — the agent stays resumable
        forever, so this works with no live socket. Busy (mid tool-loop): steer it into the live
        turn at its next step (don't start a colliding run). Idle: run a fresh background turn
        (results persist; if the session is Unattended, any approvals route to the Inbox). Shared
        by self-wake and channel-subscription delivery. `source` is the display-only MessageSource
        sidecar for connector messages (framed `message` stays the model-facing text).
        """
        # Serialised + off-loop (see ensure_engine): a DM arriving while the user's socket
        # is rebuilding the same session must share that engine, not build a rival one.
        # Wrapped: an unexpected raise here (e.g. the scratch dir couldn't be provisioned)
        # used to propagate straight out of deliver_to_session — for a channel delivery
        # (weixin DM, self-wake) that meant an uncaught exception all the way up through
        # `_dispatch_inbound`/`_on_inbound`, i.e. the inbound message vanished with no
        # record anywhere. Record it like any other failed background turn instead.
        try:
            engine = await self.ensure_engine(session_id)
        except Exception as exc:
            logger.warning("could not build engine for %s: %s", session_id, exc)
            self.unrouted.record(session_id, "-", message, reason=str(exc))
            await self.broadcast_session(
                session_id, {"type": "error", "data": {"error": str(exc)}}
            )
            return
        if engine is None:
            return
        if not self.try_mark_running(session_id):
            engine.queue_steering(message, source)
            return
        try:
            async for event in engine.run(message, source=source, trigger="channel"):
                # Stream every event to any socket viewing this session, so a background turn
                # (channel delivery, self-wake, durable resume) is seen live — not just on reselect.
                await self.broadcast_session(
                    session_id, {"type": event.type.value, "data": event.data}
                )
                # A background turn has no user watching to read an inline error: a dead model or
                # tool failure would otherwise vanish. Log it and park it in the dead-letter store.
                if event.type.value == "error":
                    reason = (event.data or {}).get("error", "unknown error")
                    logger.warning(
                        "background turn failed for %s: %s", session_id, reason
                    )
                    self.unrouted.record(session_id, "-", message, reason=reason)
            self.save(session_id, engine)
        except (
            Exception
        ) as exc:  # an unexpected raise out of the turn must not be swallowed
            logger.warning("background turn crashed for %s: %s", session_id, exc)
            self.unrouted.record(session_id, "-", message, reason=str(exc))
            await self.broadcast_session(
                session_id, {"type": "error", "data": {"error": str(exc)}}
            )
        finally:
            # Post-turn bookkeeping must never un-do a turn that already ran and was
            # persisted. A raise out of either step used to propagate out of a
            # SUCCESSFUL delivery — skipping the turn_done broadcast (the GUI never
            # stops spinning) and, for a team wake, the caller's own cursor advance
            # (the same digest is then delivered again next tick). Every caller of
            # this method is on a path where that raise surfaces nowhere: a
            # fire-and-forget task, a `run_coroutine_threadsafe` future nobody awaits,
            # or an `except: pass`.
            try:
                self.mark_idle(session_id)
            except Exception:
                logger.exception("post-turn bookkeeping failed for %s", session_id)
            try:
                await self.broadcast_session(
                    session_id, {"type": "turn_done", "data": {}}
                )
            except Exception:
                logger.exception("turn_done broadcast failed for %s", session_id)

    # -- channel subscriptions (inbound messaging) ------------------------------
    async def _dispatch_inbound(self, event) -> None:
        """Route a non-token inbound message. Channel messages are buffered (for catch-up) and
        fanned out to every subscribed session; a DM (or any non-channel) goes to the user-designated
        DM session (delivered like any background turn) or, if none is set, is parked as unrouted.
        """
        src = event.source
        text = getattr(event, "text", "") or ""
        who = src.user_name or src.user_id or "?"
        channel = f"{src.platform}:{src.chat_id}"  # thread-agnostic channel address
        self._note_person(src.platform, src.user_id, src.user_name)
        # Structured sidecar (display-only) built from the resolved identities on the event — the
        # framed text below stays the model-facing `content`; `ms.text` carries the RAW message.
        ms = MessageSource(
            connector=src.platform,
            kind="channel" if src.chat_type in ("channel", "group") else "dm",
            channel_id=src.chat_id,
            channel_name=src.chat_name or src.chat_id,
            sender_id=src.user_id or "",
            sender_name=src.user_name or src.user_id or "?",
            ts=_inbound_epoch(getattr(event, "message_id", None)),
            text=text,
        )
        if src.chat_type in ("channel", "group"):
            self.channel_buffer.record(
                channel, who, text, name=src.chat_name
            )  # buffer all, even unsubscribed
            subs = self.subscriptions.for_channel(channel)
            # §31 mention router: a direct @-mention of the bot outranks the passive fan-out —
            # subscribed sessions must answer it; an unsubscribed channel spawns (or steers)
            # the per-thread coworker session.
            if getattr(event, "mentions_me", False):
                await self._route_mention(event, ms, subs)
                return
            if subs:
                # Chattiness tiers (§31): untagged channel traffic is judgement-only —
                # silence is the default; the must-respond framing is the mention path's.
                msg = (
                    f"💬 New message on {src.chat_name or channel} from {who}: {text}\n"
                    f"(You're subscribed to this channel but were NOT mentioned. Use your "
                    f"judgement: stay silent unless the message clearly concerns your job and "
                    f"a reply adds real value — most channel chatter needs no response from "
                    f'you. If you do reply, use the send_message tool with target "{channel}".)'
                )
                for sub in subs:
                    # Per-session connection hierarchy (§4.3): a session that has muted this
                    # connector skips delivery — the message is still buffered (above) for catch-up.
                    if not self._inbound_connector_allowed(
                        sub.session_id, src.platform
                    ):
                        continue
                    try:
                        await self.deliver_to_session(
                            sub.session_id, msg, source=ms.to_dict()
                        )
                    except Exception:
                        pass
                return
            return  # channel with no subscribers — nobody is listening
        # DM (or any non-channel): route to the designated session — opening one on first
        # contact when the user never designated any (`_ensure_dm_session`).
        dm = self._ensure_dm_session(src)
        if dm and self._inbound_connector_allowed(dm, src.platform):
            if src.platform == "weixin":
                # Weixin DMs are pure reply handles (no threads, no mention router):
                # replying to the person who just messaged you is the whole point, so
                # the DM session holds a standing send_message grant for this peer.
                # Durable via the mention-thread map (the §31 store already means
                # "this session owns replies to this target" and is re-seeded onto
                # the engine on every rebuild); armed on the live engine here. A
                # DM-route change self-heals: the next inbound re-points the entry.
                self.mention_sessions.set(src.target, dm, channel=channel)
                engine = self._engines.get(dm)
                if engine is not None:
                    engine.permissions.task_rules.setdefault(
                        "send_message", set()
                    ).add(src.target)
                self._grant_media_dir(dm)
            await self.deliver_to_session(
                dm, self._dm_opening(event, src), source=ms.to_dict()
            )
        elif dm:
            # Designated, but this session has muted the connector → park rather than deliver.
            self.unrouted.record(
                src.target, who, text, reason="connector muted for DM session"
            )
        else:
            self.unrouted.record(
                src.target, who, text, reason="could not open a DM session"
            )

    def _grant_media_dir(self, session_id: str) -> None:
        """Let the DM session read the attachments it is being handed.

        Inbound media is downloaded, AES-decrypted and cached under
        `state_dir()/weixin/media` — outside every session root, so the agent received an
        absolute path its own `read_file` refused ("path escapes the session's
        directories"). The whole media pipeline worked except the last step. Read-only,
        and only for the session that owns these DMs.
        """
        from ..connectors.weixin_state import WeixinState

        try:
            media = WeixinState().media_dir()
        except Exception:
            return
        try:
            self.add_root(session_id, str(media), writable=False)
        except Exception:
            logger.debug("weixin: could not grant %s", media, exc_info=True)

    @staticmethod
    def _dm_opening(event, src) -> str:
        """What a DM actually says to the agent.

        `tagged_text()` carries a reply HANDLE (`reply→weixin:<peer>`) and nothing else —
        it names where a reply could go without ever saying one is expected. So the agent
        did the reasonable thing with a question in its transcript: it answered in the
        session, and the person on WeChat got silence. The Slack mention path has always
        spelled this out (`_route_mention`); the DM path never did. It says so now.
        """
        if src.platform == "gui":
            return event.tagged_text()
        note = (
            f"{event.tagged_text()}\n"
            f'(This arrived from {src.platform}. They cannot see this session — answering '
            f'here reaches nobody. Reply with the send_message tool, target "{src.target}"; '
            f"replies to this person are pre-approved and never prompt the user. Keep it "
            f"chat-length, and send the whole answer — it is all they will see."
        )
        if src.platform == "weixin":
            # WeChat's client re-renders the message as Markdown and its subset drops
            # ``` fences, so inline code arrives soft-wrapped into one run-on line.
            # The formatter salvages short snippets; anything real belongs in a file.
            note += (
                " WeChat cannot render code blocks — send code longer than a few lines "
                f'with send_file to "{src.target}" instead of pasting it inline.'
            )
        return note + ")"

    def _ensure_dm_session(self, src) -> Optional[str]:
        """The session a DM routes to — opening and designating one on first contact when the
        user never picked any.

        A DM carries no routing ambiguity (there are no channels to choose between), so "which
        session?" is not a decision worth blocking first contact on. It used to be exactly that:
        allow-listing a sender on the connector page delivered their message to `unrouted` and
        nothing answered, because the switch that would have routed it lives on a different
        screen (Inbox ▸ Configure ▸ Direct messages) and nothing on the connector page said so.
        First contact silently produced no reply. Now the first DM opens a session and
        designates it; the picker still re-points it afterwards.
        """
        import uuid

        # NOT the module-level `get_descriptor` — that one is the PROVIDER registry, which
        # knows nothing about connectors and would quietly fall back to the platform id.
        from ..connectors.descriptors import get_descriptor as connector_descriptor

        sid = self.dm_session(src.platform)
        if sid:
            return sid
        sid = uuid.uuid4().hex
        engine = self.get_engine(sid, agent=self.personas.default_id())
        if engine is None:
            return None
        # Full access, deliberately. The person is on their phone, by definition away
        # from this computer, and every approval prompt renders HERE — so an interactive
        # DM session doesn't ask them, it just stops, and they wait for an answer that
        # is never coming. Observed 2026-08-31: a WeChat request to write code stalled
        # on a shell prompt nobody could see. Owner's call (2026-08-31); the allow-list
        # is what gates who can reach this session at all.
        engine.permissions.mode = Mode.BYPASS_APPROVALS
        self.save(sid, engine)  # the sessions row must exist before rename/set_origin
        descriptor = connector_descriptor(src.platform)
        title = (descriptor.title if descriptor else "") or src.platform
        self.session_store.rename(sid, f"来自{title}的私信")
        self.session_store.set_origin(sid, src.platform, "DMs")
        # Claims THIS connector's slot only — never the shared fallback, so an
        # auto-opened WeChat session can't start swallowing Slack DMs.
        self.set_dm_session(sid, platform=src.platform)
        logger.info("no DM session designated — opened %s for %s", sid, src.platform)
        return sid

    # -- mention router (§31) ----------------------------------------------------
    async def _route_mention(self, event, ms: MessageSource, subs) -> None:
        """@smjworker tagged in a channel. A subscribed (user-connected) coworker owns the channel
        and must answer; otherwise the per-thread coworker session handles it — spawned on the
        first tag, steered by follow-ups (deduped on the thread target)."""
        from ..connectors.base import format_target

        src = event.source
        # Slack semantics: replying to a top-level message threads on THAT message's ts, so a
        # top-level tag (no thread_ts) keys — and is answered — on its own ts.
        thread_key = src.thread_id or getattr(event, "message_id", None)
        thread_target = format_target(src.platform, src.chat_id, thread_key)
        who = src.user_name or src.user_id or "?"
        chan = f"#{src.chat_name}" if src.chat_name else src.chat_id
        if subs:
            # The user connected a coworker to this channel — it answers tags; no spawn.
            msg = (
                f"🔔 You were tagged by {who} in {chan}: {event.text}\n"
                f"(You are subscribed to this channel and were mentioned directly — you must "
                f"respond. Reply in the thread with the send_message tool, target "
                f'"{thread_target}".)'
            )
            for sub in subs:
                if not self._inbound_connector_allowed(sub.session_id, src.platform):
                    continue
                try:
                    await self.deliver_to_session(
                        sub.session_id, msg, source=ms.to_dict()
                    )
                except Exception:
                    pass
            return
        sid = self.mention_sessions.get(thread_target)
        if sid and self.session_store.load(sid) is not None:
            # Follow-up tag in a thread we already own → steer the same session.
            msg = (
                f"💬 Follow-up in your Slack thread ({chan}) from {who}: {event.text}\n"
                f'(Reply in the thread with the send_message tool, target "{thread_target}" '
                f"— replies there are pre-approved.)"
            )
            await self.deliver_to_session(sid, msg, source=ms.to_dict())
            return
        await self._spawn_mention_session(event, ms, thread_target)

    async def _spawn_mention_session(
        self, event, ms: MessageSource, thread_target: str
    ) -> None:
        """First tag in a thread: a NEW visible coworker session that owns the thread. Its
        in-thread replies carry a standing grant (§25 shape, exact-target match) so the
        conversation never stalls on an approval nobody in Slack can see; everything else
        asks as usual (approvals park to the Inbox)."""
        import uuid

        src = event.source
        who = src.user_name or src.user_id or "?"
        chan = f"#{src.chat_name}" if src.chat_name else src.chat_id
        sid = uuid.uuid4().hex
        engine = self.get_engine(sid, agent=self.personas.default_id())
        if engine is None:
            self.unrouted.record(
                src.target, who, event.text, reason="could not spawn mention session"
            )
            return
        # Durable mapping FIRST (a fast follow-up tag mid-turn dedupes into steering),
        # then the live grant; get_engine re-derives it from the store on any rebuild.
        self.mention_sessions.set(
            thread_target, sid, channel=f"{src.platform}:{src.chat_id}"
        )
        engine.permissions.task_rules.setdefault("send_message", set()).add(
            thread_target
        )
        self.save(sid, engine)  # the sessions row must exist before rename/set_origin
        # Title = the ASK first, channel last (owner call 2026-07-14): the text is what
        # varies between sessions, so it gets the truncation budget; the mention token is
        # noise (origin is already told by the From Slack group + icon + origin_label).
        ask = re.sub(r"<@[^>]+>", "", event.text or "")
        ask = " ".join(ask.split())[:48]
        self.session_store.rename(sid, f"{ask} — {chan}" if ask else chan)
        label = chan + (f" · {src.team_id}" if src.team_id else "")
        self.session_store.set_origin(sid, src.platform, label)
        # Up to 6 lines of channel context, minus the tag itself (it's the opening line).
        recent = self.channel_buffer.recent(f"{src.platform}:{src.chat_id}", 7)[:-1]
        context = "\n".join(f"- {m['from']}: {m['text']}" for m in recent)
        opening = (
            f"🔔 You were mentioned on Slack in {chan} by {who}: {event.text}\n\n"
            f"You own this Slack thread. Reply in the thread using the send_message tool "
            f'with target "{thread_target}" — replies to this thread are pre-approved and '
            f"never prompt the user. Anything else (other channels, files, external "
            f"actions) asks for approval as usual. Keep replies concise and "
            f"Slack-appropriate."
            + (f"\n\nRecent channel context:\n{context}" if context else "")
        )
        try:
            await self.deliver_to_session(sid, opening, source=ms.to_dict())
        except Exception:
            logger.exception("mention session %s opening turn failed", sid)

    @staticmethod
    def _wake_message(wake) -> str:
        note = f" (note: {wake.note})" if getattr(wake, "note", "") else ""
        if wake.kind == "completion":
            return (
                f"⏰ Wake — the job `{wake.job_id}` you were waiting on has completed{note}. "
                "Continue where you left off."
            )
        if wake.kind == "event":
            return (
                f"⏰ Wake — the event `{wake.event_key}` you were waiting on has fired{note}. "
                "Continue where you left off."
            )
        return (
            f"⏰ Wake — the timer you set has fired{note}. Continue where you left off."
        )

    async def _run_scheduled_task(self, task, trigger: str) -> TaskRun:
        run = TaskRun(
            task_id=task.id, trigger=trigger
        )  # __post_init__ sets run.session_id
        workspace_error = self._automation_workspace_error(task)
        if workspace_error is not None:
            # The folder this automation runs against is gone (deleted, unmounted,
            # renamed) — record the failure and stop here, before anything marks the
            # session busy or `_build_task_engine` gets a chance to `mkdir` a fresh empty
            # folder back into existence in its place.
            run.status, run.error = "error", workspace_error
            run.finished_at = _epoch()
            self.task_store.add_run(run)
            return run
        # Mark busy BEFORE run.session_id is ever exposed outside this function (the
        # broadcast right below reaches every open GUI window). Without this, a WS
        # client could claim_turn() on this same session while this function is still
        # building its engine and drive a second, concurrent turn on it (owner-hit
        # 2026-09-19: try_mark_running() must fail for a session already being run
        # headlessly). No `except` here, same shape as `_durable_resume_turn` — a raise
        # must still reach `mark_idle` in the `finally` below.
        self.mark_running(run.session_id)
        try:
            self.task_store.add_run(run)  # mark "running"
            engine = None
            notify = False
            # Everything after the "running" record sits inside this try: a cancel
            # (scheduler shutdown) anywhere — even during the start broadcast — must still
            # finalize that record instead of leaving it "running" forever.
            try:
                # UX-026: tell every open app window a SCHEDULED run just started (the 5s
                # top-right toast). Manual runs never come through here — the user is
                # already watching those live.
                await self.broadcast_event(
                    {
                        "type": "automation_run_started",
                        "data": {
                            "task_id": task.id,
                            "task_title": task.title,
                            "session_id": run.session_id,
                            "workspace": task.workspace,
                            "agent": task.agent,
                            "trigger": trigger,
                        },
                    }
                )
                # Each run is a real, persisted conversation thread: it runs the instructions
                # under its own session id, then saves the transcript. The user can reopen that
                # session and ask a follow-up — the scheduled agent is no longer fire-and-forget.
                engine = self._build_task_engine(task, session_id=run.session_id)
                # Register the live engine up-front: a parked approval persists the session
                # mid-run (durable suspend), and resolving from the Inbox must find this engine.
                self._engines[run.session_id] = engine
                # The first turn is the task itself. The framing matters: instructions often
                # restate the schedule ("every day at 5:32pm…"), so make explicit that the
                # schedule already fired and the job now is to execute, not to (re)schedule.
                opening = (
                    f"⏰ Scheduled run — {task.title}\n\n"
                    "This automation is due now: carry out the task below immediately and produce the "
                    "result. The schedule already exists — do not create or modify any scheduled tasks.\n\n"
                    f"{task.instructions}"
                )
                # `request_interrupt()` (the user's Stop button) ends the turn NORMALLY —
                # `engine.run()` returns instead of raising — so a stopped run must not
                # fall into the success path below. Every INTERRUPTED event that
                # coworker/engine.py yields comes right after an "interrupted" notice it
                # appends; tests/test_automation.py pins that pairing in
                # `test_every_interrupted_event_follows_an_interrupted_notice`.
                # The verdict below is read from that notice in the transcript; the event
                # is only collected here as a second witness. Neither is the private
                # `engine._cancel` flag, an implementation detail this file has no
                # business reaching into.
                interrupted = False
                async for _event in engine.run(opening, trigger="schedule", wake={"reason": "schedule"},
                                               automation={"task_id": task.id, "run_id": run.run_id,
                                                           "trigger": "schedule"}):
                    # Fan each event out to any socket viewing this run's session, like the
                    # foreground `run_turn` (app.py) and the background `deliver_to_session`
                    # do. A GUI that opened this __run__ session BEFORE the scheduled run
                    # started would otherwise never see `turn_start` — its `running` would
                    # stay false over a turn the server is actually running, the same
                    # mismatch the durable-resume path had. The headless path still works
                    # with no socket attached; this is live visibility only.
                    await self.broadcast_session(
                        run.session_id,
                        {"type": _event.type.value, "data": _event.data},
                    )
                    if _event.type.value == "interrupted":
                        interrupted = True
                run.result_text = _last_assistant_text(engine.messages)
                # Off the event loop: `_recent_files` is now a budgeted but still
                # synchronous directory walk (A5) — running it inline here would block
                # every other session's turn for as long as the sweep takes.
                run.artifacts = await asyncio.to_thread(
                    _recent_files, task.workspace, since=run.started_at
                )
                # `engine.run()` also returns normally when the turn FAILED: a provider
                # error or an answerless turn leaves an `error` / `turn_aborted` notice
                # and ends the turn. So the verdict is read from the transcript, with the
                # same `_run_outcome_from_transcript` a manual run is finalized with —
                # one failure, one status, however the run was started. The INTERRUPTED
                # event stays as a second witness; the worse of the two wins (error >
                # canceled > ok). `_notify_task_done` picks the wording per status, so a
                # stop or a failure is never announced as "✓ done".
                run.status, run.error = _run_outcome_from_transcript(engine.messages)
                if interrupted and run.status == "ok":
                    run.status = "canceled"
                notify = bool(task.notify_on_completion)
            except asyncio.CancelledError:
                # Scheduler shutdown cancelled the run mid-flight: stop the engine's work
                # and record the run as canceled (persisted below) before re-raising.
                if engine is not None:
                    try:
                        engine.request_interrupt()
                    except Exception:
                        pass
                run.status, run.error = "canceled", "调度器关闭时运行被取消"
                raise
            except Exception as exc:
                run.status, run.error = "error", str(exc)
            finally:
                run.finished_at = _epoch()
                # Persist the run as a continuable session + keep the live engine for an immediate
                # follow-up; record the run (now carrying its session_id).
                if engine is not None:
                    try:
                        self.save(run.session_id, engine)
                        self._engines[run.session_id] = engine
                    except Exception:
                        pass
                self.task_store.add_run(run)
            # Notify only once the run is persisted. A cancel that lands here hits only the
            # notification: execution already completed, so keep its verdict — re-raising
            # would make `Scheduler._run_claimed` skip advancing the task and the run (with
            # its side effects) would repeat after restart.
            if notify:
                try:
                    await self._notify_task_done(task, run)
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception(
                        "completion notification failed for scheduled run %s",
                        run.session_id,
                    )
        finally:
            # Release only after the state above is fully persisted — mark_idle before
            # that save would let a WS client open a new turn on this session before
            # the run's final status ever hit disk. Must not raise past this point: the
            # run's ok/error/canceled verdict is already persisted above, and a `mark_idle`
            # failure escaping here would make `_run_claimed` (scheduler.py) treat this
            # as the WHOLE run failing — adding a second, bogus "error" TaskRun beside the
            # one already recorded (owner-hit 2026-09-19: one physical run, two history rows).
            try:
                self.mark_idle(run.session_id)
            except Exception:
                logger.exception(
                    "post-scheduled-run bookkeeping failed for %s", run.session_id
                )
            # The end-of-turn signal a viewing GUI clears `running` on. Contained and sent
            # after `mark_idle`, matching `run_turn` (app.py) and `deliver_to_session`. A
            # headless run with no socket attached fans out to nobody — a cheap no-op.
            try:
                await self.broadcast_session(
                    run.session_id, {"type": "turn_done", "data": {}}
                )
            except Exception:
                logger.exception(
                    "scheduled-run turn_done broadcast failed for %s", run.session_id
                )
        return run

    async def _notify_task_done(self, task, run: TaskRun) -> None:
        """Tell the app + `notify_target` a run settled. `run.status` picks the wording:
        a run the user stopped mid-flight (`"canceled"`) produced nothing on purpose, and
        a failed one (`"error"`) did not finish, so neither may read like the "✓ done" a
        real completion gets. The failure message points at the run's record in the app
        instead of carrying `run.error`: that text can be a raw provider error, and this
        one leaves the machine for a chat service."""
        summary = (run.result_text or "").strip()[:280]
        canceled = run.status == "canceled"
        failed = run.status == "error"
        # Notify any socket viewing this scheduled run's session (it's a durable session of its own).
        await self.broadcast_session(
            run.session_id,
            {
                "type": "task_done",
                "data": {
                    "task": task.title,
                    "id": task.id,
                    "text": summary,
                    "run_id": run.run_id,
                    "status": run.status,
                },
            },
        )
        if task.notify_target:
            from ..connectors.base import parse_target
            from ..connectors.senders import DEFAULT_SENDERS

            try:
                platform, chat_id, thread = parse_target(task.notify_target)
                sender = DEFAULT_SENDERS.get(platform)
                creds = self.secrets.get(f"{platform}:default") or {}
                if sender and creds.get("bot_token"):
                    if canceled:
                        text = f"⏹ {task.title}\n\n运行被手动停止，未产生结果。"
                    elif failed:
                        text = f"✗ {task.title}\n\n运行失败，详情见应用里这次运行的记录。"
                    else:
                        text = f"✓ {task.title}\n\n{summary}"
                    await asyncio.to_thread(
                        sender,
                        creds["bot_token"],
                        chat_id,
                        text,
                        thread,
                    )
            except Exception:
                pass

    # -- automation REST --------------------------------------------------------
    def _task_public(self, task) -> dict[str, Any]:
        """`task.public()` plus `workspace_private` — whether `task.workspace` is the task's
        own scratch folder (`_provision_scratch`) rather than a real folder the user pointed
        it at. `public()` itself lives in models.py, which has no notion of the scratch base,
        so every automation payload the GUI receives is built through here instead of a bare
        `task.public()` call."""
        return {**task.public(), "workspace_private": self.is_temp_workspace(task.workspace)}

    def _resolve_automation_workspace(self, raw: str) -> tuple[Optional[str], Optional[str]]:
        """Validate a GUI-proposed automation `workspace`: must be an absolute path to an
        existing directory. Returns `(resolved_path, None)` on success — recorded into recent
        workspaces, same as `open_workspace` — or `(None, error)`. English messages: the rest
        of `create_automation`/`update_automation` already use English for validation errors."""
        p = Path(raw)
        if not p.is_absolute():
            return None, f"workspace must be an absolute path: {raw}"
        if not p.is_dir():
            return None, f"workspace does not exist or is not a directory: {raw}"
        resolved = str(p.resolve())
        self.session_store.touch_workspace(resolved)
        return resolved, None

    def _reseed_live_task_rules(self, task) -> None:
        """A live run engine may still hold a task's OLD standing rules — reseed every
        engine belonging to a run of this task from the just-saved record. Shared by
        grant and revoke (both mutate `always_allowed_tools`)."""
        for sid, engine in self._engines.items():
            owner = self.task_store.task_for_run_session(sid)
            if owner is not None and owner.id == task.id:
                engine.permissions.task_rules = task.standing_rules()

    def _automation_workspace_error(self, task) -> Optional[str]:
        """None when `task.workspace` is fine to run against — the task's own scratch
        folder (always provisioned on demand) or an existing directory. Else the Chinese
        message a run/manual-run bails out with. A non-private workspace is never
        auto-created here: only `_provision_scratch`'s own path may be (a real folder the
        user pointed the automation at — deleted, unmounted, renamed — must fail the run,
        not silently recreate an empty folder in its place)."""
        if self.is_temp_workspace(task.workspace):
            return None
        if Path(task.workspace).is_dir():
            return None
        return f"工作文件夹不存在：{task.workspace}"

    def list_automations(self) -> dict[str, Any]:
        # Unseen = runs started after the task's seen mark (UX-023 sidebar badges).
        # `unseen_failed` tints the badge when the NEWEST unseen run errored.
        tasks = []
        for t in self.task_store.list():
            unseen = [
                r for r in self.task_store.runs(t.id) if r.started_at > t.seen_runs_at
            ]
            tasks.append(
                {
                    **self._task_public(t),
                    "unseen_runs": len(unseen),
                    "unseen_failed": bool(unseen) and unseen[0].status == "error",
                }
            )
        return {"tasks": tasks}

    def mark_automation_seen(self, task_id: str) -> dict[str, Any]:
        task = self.task_store.get(task_id)
        if task is None:
            return {"ok": False, "error": "not found"}
        task.seen_runs_at = time.time()
        self.task_store.save(task)
        return {"ok": True}

    def get_automation(self, task_id: str) -> dict[str, Any]:
        task = self.task_store.get(task_id)
        if task is None:
            return {"error": "not found"}
        runs = [r.to_dict() for r in self.task_store.runs(task_id)]
        # Phase 3 (OB-18, E26b): each run's tokens, time and issues from its own turns, its
        # health, and the "failed N runs in a row" banner.
        try:
            titles = {cid: c.get("title", cid) for cid, c in (recording_signals.signals().get("checks") or {}).items()}
            health = usage_api.automation_runs(self.recordings_store, task_id, runs,
                                               now_ms=int(time.time() * 1000), titles=titles)
            runs, banner = health["runs"], health["failed_in_a_row"]
        except Exception:  # noqa: BLE001
            logger.exception("could not work out run health of %s", task_id)
            banner = None
        return {"task": self._task_public(task), "runs": runs, "failed_in_a_row": banner}

    def _note_persona_version(self, engine: TurnEngine) -> None:
        """Keep this coworker version the first time its fingerprint is seen (E25c): name,
        file list and file copies, for OB-15's "What changed" and "Show diff". Local only."""
        pid, fp = getattr(engine, "persona_id", None), getattr(engine, "persona_fp", None)
        if not pid or not fp or not self.observability.settings.record:
            return
        try:
            self.recordings_store.note_persona_version(
                pid, fp, getattr(engine, "persona_title", None), getattr(engine, "persona_files", None) or {})
        except Exception:  # noqa: BLE001 - a version note never breaks a session build
            logger.exception("could not note coworker version %s/%s", pid, fp)

    def recheck_issues(self) -> int:
        """Work out the Issues result of every finished turn that has none, or one from an
        older `signals.yaml`, so the sidebar's warnings are right before anyone opens the
        session (P3-4, Phase 3 TD3-8). A result worked out here is stored as seen: an old turn
        never lights the dot. Returns how many sessions were checked."""
        sids = self.recordings_store.sessions_needing_check(recording_signals.version())
        for sid in sids:
            if self._obs_closing.is_set():
                break  # the app is stopping; the rest are checked at the next start
            try:
                self._recording_issues(sid, self.recordings_store.load_recording(sid))
            except Exception:  # noqa: BLE001 - one bad recording must not stop the rest
                logger.exception("could not re-check issues of %s", sid)
        return len(sids)

    def backfill_usage(self, batch: int = 200) -> int:
        """Ledger rows for finished turns recorded before Phase 3 (TD3-8): worked out from their
        steps, in batches, so the Usage page's numbers reach back as far as the recordings do.
        Returns how many turns were filled."""
        done, last = 0, None
        while True:
            ids = self.recordings_store.turns_without_usage(limit=batch)
            if not ids or ids == last:
                return done  # nothing left, or a batch that cannot be written (logged)
            last = ids
            if self._obs_closing.is_set():
                return done  # the app is stopping; the rest are filled at the next start
            for tid in ids:
                self.recordings_store.refresh_usage(tid)
            self.recordings_store.flush()
            done += len(ids)
            if len(ids) < batch:
                return done
            time.sleep(0.05)

    def start_background_checks(self) -> threading.Thread:
        """At start, after the open turns are closed: close stale manual runs and re-check
        Issues, in a background thread so the app is usable at once (P3-3, P3-4)."""
        def work() -> None:
            for job in (self.recheck_issues, self.backfill_usage):
                try:
                    job()
                except Exception:  # noqa: BLE001
                    logger.exception("background check %s failed", job.__name__)

        t = threading.Thread(target=work, name="observability-recheck", daemon=True)
        t.start()
        return t

    def create_automation(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Create an automation directly from the GUI (the "New automation" / template flow).
        Mirrors the agent-facing `create_scheduled_task` validation. `workspace` (optional):
        a real, existing absolute path the automation should run against; omitted or "" binds
        the task to a fresh per-task scratch workspace instead of an origin conversation's
        folder, same as before this field existed."""
        from croniter import croniter

        title = (payload.get("title") or "").strip()
        instructions = (payload.get("instructions") or "").strip()
        cron = (payload.get("cron") or "").strip() or None
        fire_at = (payload.get("fire_at") or "").strip() or None
        timezone = (payload.get("timezone") or "").strip() or "local"
        workspace_raw = str(payload.get("workspace") or "").strip()

        if not title:
            return {"ok": False, "error": "title is required"}
        if not instructions:
            return {"ok": False, "error": "instructions are required"}
        if not cron and not fire_at:
            return {
                "ok": False,
                "error": "provide a cron (recurring) or a fire_at ISO datetime (one-time)",
            }
        if cron and not croniter.is_valid(cron):
            return {"ok": False, "error": f"invalid cron expression: {cron}"}
        resolved_workspace: Optional[str] = None
        if workspace_raw:
            resolved_workspace, err = self._resolve_automation_workspace(workspace_raw)
            if err:
                return {"ok": False, "error": err}

        schedule = Schedule(
            kind="once" if (fire_at and not cron) else "cron",
            cron=cron,
            fire_at=fire_at,
            timezone=timezone,
        )
        from ..automation.models import grant_entries

        task = ScheduledTask(
            title=title,
            instructions=instructions,
            schedule=schedule,
            workspace="",
            origin_surface="cowork",
            agent="cowork",
            # Human-driven path (GUI form / onboarding recipes): the creating surface
            # rendered the grants, the submit IS the consent. Same validation as the
            # agent tool — only target-bound write grants survive.
            always_allowed_tools=grant_entries(payload.get("permissions")),
        )
        task.workspace = resolved_workspace or self._provision_scratch(task.task_session_id)
        self.task_store.save(task)
        return {"ok": True, "task": self._task_public(task)}

    def update_automation(
        self, task_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        task = self.task_store.get(task_id)
        if task is None:
            return {"ok": False, "error": "not found"}
        if "enabled" in changes:
            task.enabled = bool(changes["enabled"])
        if changes.get("instructions") is not None:
            task.instructions = changes["instructions"]
        if changes.get("title") is not None:
            task.title = changes["title"]
        if changes.get("cron") is not None:
            from croniter import croniter

            if not croniter.is_valid(changes["cron"]):
                return {"ok": False, "error": "invalid cron"}
            task.schedule.cron, task.schedule.kind = changes["cron"], "cron"
        if "workspace" in changes:
            raw = str(changes["workspace"] or "").strip()
            if raw:
                resolved, err = self._resolve_automation_workspace(raw)
                if err:
                    return {"ok": False, "error": err}
                task.workspace = resolved
            else:
                # "" → back to the task's own scratch folder — the same deterministic
                # path `create_automation` would have provisioned in the first place.
                task.workspace = self._provision_scratch(task.task_session_id)
        if changes.get("revoke"):
            # Revocation from the task detail page ("Allowed without asking … · Revoke").
            # Human-only, like minting; the agent-facing update tool has no such field.
            task.revoke_rule(str(changes["revoke"]))
        if changes.get("grant"):
            # Minting from the task detail page — symmetric with `revoke` above. Accepts
            # one grant object or a list; validated + de-duplicated the same way creation's
            # `permissions` field is.
            from ..automation.models import grant_entries

            raw_grants = changes["grant"]
            items = raw_grants if isinstance(raw_grants, list) else [raw_grants]
            for entry in grant_entries(items):
                if entry not in task.always_allowed_tools:
                    task.always_allowed_tools.append(entry)
        self.task_store.save(task)
        if changes.get("revoke") or changes.get("grant"):
            self._reseed_live_task_rules(task)
        return {"ok": True, "task": self._task_public(task)}

    def delete_automation(self, task_id: str) -> dict[str, Any]:
        return {"ok": self.task_store.delete(task_id), "id": task_id}

    def prepare_manual_run(self, task_id: str) -> dict[str, Any]:
        """Create a 'running' manual run and return its session, so the GUI can open it and
        drive the task LIVE over the normal session WS (you watch the agent + follow up). The
        automatic scheduler path stays headless (`_run_scheduled_task`)."""
        task = self.task_store.get(task_id)
        if task is None:
            return {"ok": False, "error": "not found"}
        workspace_error = self._automation_workspace_error(task)
        if workspace_error is not None:
            return {"ok": False, "error": workspace_error}
        if self.is_temp_workspace(task.workspace):
            # Only the task's own scratch folder is auto-created — see
            # `_automation_workspace_error`.
            Path(task.workspace).mkdir(parents=True, exist_ok=True)
        run = TaskRun(
            task_id=task.id, trigger="manual"
        )  # status "running", session_id auto
        self.task_store.add_run(run)
        return {
            "ok": True,
            "run_id": run.run_id,
            "session_id": run.session_id,
            "workspace": task.workspace,
            "agent": task.agent,
            # Same execute-now framing as the headless path — manual runs ride a normal live
            # session whose engine DOES have scheduling tools, so be explicit.
            "prompt": (
                f"⏰ Running automation '{task.title}' now. Carry out these instructions "
                "immediately and produce the result. The schedule already exists — do not create "
                f"or modify any scheduled tasks.\n\n{task.instructions}"
            ),
        }

    def finalize_manual_run(self, task_id: str, run_id: str) -> dict[str, Any]:
        """Mark a manual run complete once its first turn finished. Pulls result text from
        the session's messages and artifacts from the workspace, and reads those SAME
        messages for how the turn actually ended.

        A manual run never goes through `_run_scheduled_task` — the GUI drives the turn
        directly over the session WS, which knows nothing about the automation `TaskRun`,
        so this REST call (fired once the GUI sees `turn_done`) is the only place a manual
        run's status is ever set. Before this looked at the transcript, it wrote "ok"
        unconditionally, so a run the user stopped mid-flight — or one whose turn ended on
        the engine's own ERROR path — read like a real completion. A stopped run is now
        "canceled", the rule already set for scheduled runs (owner ruling 2026-09-19: a
        run the user stopped records "canceled", not "ok").

        The messages come from `session_messages`, the same source the GUI rebuilds the
        session from (`/v1/sessions/{id}/messages`): the cached engine's own list while it
        is cached, else the stored record. Driven over the real WS, the engine was still
        cached here in every case tried (normal, crash, stop, steering); `mark_idle` drops
        it after a turn that promoted the session's project, and `run_turn` saves the
        record right after that. The live list also carries a failure notice whose save
        failed, which the stored record would not.

        Only the run's FIRST turn decides, as on the scheduled path (which runs one turn
        per run): the GUI calls this once, at the first `turn_done` (App.tsx clears its
        pending-run ref right there), and a later call finds the run no longer "running"
        and changes nothing. So a first turn that fails and is then retried successfully
        from the session stays "error" in the run history; before the transcript was
        read here, every manual run showed "ok" whatever happened.
        """
        run = next(
            (r for r in self.task_store.runs(task_id) if r.run_id == run_id), None
        )
        task = self.task_store.get(task_id)
        if run is None or task is None:
            return {"ok": False, "error": "not found"}
        if run.status == "running":
            messages = self.session_messages(run.session_id)
            run.result_text = _last_assistant_text(messages)
            # `finalize_manual_run` is a plain `def`, called from a sync FastAPI route
            # (`automation_run_finalize`) that Starlette already runs in its threadpool —
            # this call is off the event loop by construction, no `asyncio.to_thread`
            # needed (nor possible: a plain `def` can't `await`).
            run.artifacts = _recent_files(task.workspace, since=run.started_at)
            run.status, run.error = _run_outcome_from_transcript(messages)
            run.finished_at = _epoch()
            self.task_store.add_run(run)
            task.last_run, task.last_status = run.finished_at, run.status
            task.run_count += 1
            self.task_store.save(task)
        return {"ok": True, "run": run.to_dict()}

    def save(self, session_id: str, engine: TurnEngine, touch: bool = True) -> None:
        executor = getattr(engine, "executor", None)
        workspace = os.path.realpath(str(executor.cwd)) if executor else ""
        self.session_store.save(
            SessionRecord(
                session_id=session_id,
                workspace=workspace,
                model=engine.model,
                mode=engine.permissions.mode.value,
                messages=engine.messages,
                title=title_from(engine.messages),
                agent=getattr(engine, "agent_name", "code"),
                extra_roots=self._extra_roots_of(engine, session_id),
                grants=_grants_of(engine),
                compaction=(
                    engine.compaction_state.as_dict()
                    if getattr(engine, "compaction_state", None)
                    else {}
                ),
                project_id=getattr(engine, "_project_id", None),
            ),
            touch=touch,
        )

    @staticmethod
    def _apply_grants(engine: TurnEngine, grants: dict[str, Any]) -> None:
        """Re-apply a reloaded session's persisted "Always allow" approvals — they're
        session-scoped, and the session outlives the process (owner-hit 2026-07-22)."""
        for tool in grants.get("tools") or []:
            engine.permissions.allow_tool_for_session(str(tool))
        for command in grants.get("commands") or []:
            engine.permissions.allow_command_for_session(str(command))
        if grants.get("readonly"):
            engine.permissions.allow_readonly_for_session()

    def _extra_roots_of(
        self, engine: TurnEngine, session_id: str
    ) -> list[dict[str, Any]]:
        """User/agent-added folders = the engine's roots minus the primary (index 0) AND
        the session's provisioned scratch root. Persisting the scratch as an "extra"
        would re-add it as a plain folder on every rebuild (universal scratch made
        index-0-only slicing wrong for dual-root sessions).

        Skill-resource roots are excluded too: they are not folders the user granted, and
        persisting one would resurrect it on every rebuild as a plain extra folder that
        outlives the skill that brought it."""
        roots = user_roots(getattr(engine, "roots", None) or [])
        scratch = (self.scratch_base() / session_id).expanduser()
        try:
            scratch = scratch.resolve()
        except OSError:
            pass
        return [
            {"path": str(r.path), "writable": bool(r.writable), "label": r.label}
            for r in roots[1:]
            if r.path != scratch
        ]

    # -- LLM auto-titles (FB-010) -------------------------------------------------
    # The title must speak the user's language: with no language pinned, an English
    # instruction ("4-5 word title") yields English titles for Chinese/Japanese/…
    # sessions. Same-language also relaxes the word count to a length that is natural
    # for the opener's script (CJK titles are a few characters, not 4-5 "words").
    # A title asked again without an effort setting (OPE-201): room for the reasoning a
    # model that cannot turn it off spends before the few words of the title.
    _AUTOTITLE_REASONING_MAX_TOKENS = 1024
    _AUTOTITLE_PROMPT = (
        "You title chat sessions. Given the user's opening message(s) — and, when "
        "present, the assistant's first reply for context — reply with ONLY a short "
        "plain-text title for the session, named after what the session is actually about. "
        "Write the title in the same language as the user's opening message "
        "(4-5 words for English; the natural equivalent brevity for other "
        "languages) — no quotes, markdown, or XML/HTML tags (such as <title>) wrapping it. "
        "If there is no topic at all ("
        '"hey", "how are you", "hi there" and a generic reply), reply with '
        "exactly: small-talk"
    )

    _AUTOTITLE_THINK_RE = re.compile(
        r"<\s*(think|thinking|thought|reasoning)\b[^>]*>(?:[\s\S]*?</\s*\1\s*>|[\s\S]*$)",
        re.IGNORECASE,
    )
    _AUTOTITLE_EXPLICIT_TAG_RE = re.compile(
        r"<\s*(title|session[-_]?title|chat[-_]?title)\b[^>]*>([\s\S]*?)</\s*\1\s*>",
        re.IGNORECASE,
    )
    _AUTOTITLE_OUTER_TAG_RE = re.compile(
        r"^\s*<\s*(title|session[-_]?title|chat[-_]?title|topic|summary|name|h[1-6]|p|b|strong|span)\b[^>]*>([\s\S]*?)</\s*\1\s*>\s*$",
        re.IGNORECASE,
    )
    _AUTOTITLE_EDGE_TAG_RE = re.compile(
        r"^(?:<\s*/?\s*(?:title|session[-_]?title|chat[-_]?title)\b[^>]*>\s*)+|(?:\s*<\s*/?\s*(?:title|session[-_]?title|chat[-_]?title)\b[^>]*>)+$",
        re.IGNORECASE,
    )
    _AUTOTITLE_PREFIX_RE = re.compile(
        r"^(?:会话标题|标题|主题|session\s+title|chat\s+title|title)\s*[:：\-—]\s*",
        re.IGNORECASE,
    )

    @classmethod
    def _clean_autotitle(cls, raw: str) -> str:
        """Unwrap habitual LLM wrappers (<think>, <title>, markdown, quotes, label prefixes)
        without stripping legitimate inline technical tokens like `Vue <template> 报错`."""
        s = cls._AUTOTITLE_THINK_RE.sub("", raw or "").strip()
        if s.startswith("```"):
            lines = s.split("\n")
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            s = "\n".join(lines).strip()
        explicit = cls._AUTOTITLE_EXPLICIT_TAG_RE.search(s)
        if explicit is not None:
            s = explicit.group(2).strip()
        for _ in range(4):
            prev = s
            s = s.strip().strip("\"'“”‘’`").strip()
            outer = cls._AUTOTITLE_OUTER_TAG_RE.match(s)
            if outer is not None:
                s = outer.group(2).strip()
            s = cls._AUTOTITLE_EDGE_TAG_RE.sub("", s).strip()
            s = re.sub(r"^#{1,6}\s+", "", s).strip()
            if len(s) > 4 and (
                (s.startswith("**") and s.endswith("**"))
                or (s.startswith("__") and s.endswith("__"))
            ):
                s = s[2:-2].strip()
            s = cls._AUTOTITLE_PREFIX_RE.sub("", s).strip()
            if s == prev:
                break
        return " ".join(s.split())

    def _maybe_autotitle(self, session_id: str) -> None:
        """Kick off title generation after a turn completes, fire-and-forget. Only while
        the session has neither a manual rename nor a generated title, at most twice:
        attempt 1 rides turn 1, and the second window exists solely for the small-talk
        retry (with both openers). Attempts are counted in memory rather than derived
        from the user-message count — steering injections also land as role "user", and
        counting them would silently suppress titling on a steered first turn. A restart
        forgetting the counter is harmless: renamed/auto_title still gate re-titling."""
        if session_id.startswith("__"):
            return
        engine = self._engines.get(session_id)
        if engine is None or session_id in self._autotitle_inflight:
            return
        if self.task_store.task_for_run_session(session_id) is not None:
            return  # automation runs are titled by their task
        # Three windows, not two (owner ruling 2026-08-24): opener-only at turn 1 start,
        # opener+assistant-reply at turn 1 end (titles a "hey"-then-real-work session),
        # and both-openers at turn 2 start. The signature guard makes each fire at most
        # once; sessions with a meaty first message still title on attempt 1.
        if self._autotitle_attempts.get(session_id, 0) >= 3:
            return
        users = [m for m in engine.messages if m.get("role") == "user"]
        if not users:
            return
        state = self.session_store.title_state(session_id)
        if state is None or state["renamed"] or state["auto_title"]:
            return
        from ..attachments import content_to_text

        openers = [
            text
            for m in users
            if (text := content_to_text(m.get("content"), image_placeholder="").strip())
        ][:2]
        if not openers:
            return
        # The agent's first reply is fair evidence for a TITLE (unlike the reviewer,
        # naming a session is not a security boundary — owner ruling 2026-08-24): it is
        # what turns "hey" + a generic ask into "Semgrep security review".
        assistant = next(
            (
                text
                for m in engine.messages
                if m.get("role") == "assistant"
                and (
                    text := content_to_text(
                        m.get("content"), image_placeholder=""
                    ).strip()
                )
            ),
            "",
        )[:400]
        # Same evidence as the last attempt → nothing new to say; skip WITHOUT burning an
        # attempt (this is how the turn-start and turn-end triggers coexist).
        sig = (len(openers), bool(assistant))
        if self._autotitle_sig.get(session_id) == sig:
            return
        self._autotitle_sig[session_id] = sig
        self._autotitle_attempts[session_id] = (
            self._autotitle_attempts.get(session_id, 0) + 1
        )
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop to ride (sync caller) — skip, never block
        self._autotitle_inflight.add(session_id)
        # The title call is recorded on the turn running now, or the one that just ended
        # (observability §3.3): captured here, not when the call starts.
        turn_id = getattr(getattr(engine, "_obs", None), "turn_id", None)
        # Retain the task: a GC'd task would both kill the title mid-flight and strand
        # the inflight guard.
        spawn_retained(
            self._autotitle_tasks,
            self._generate_autotitle(session_id, engine, openers, assistant, turn_id=turn_id),
        )

    def _utility_model(self, model: str) -> str:
        """`matrix.utility_model_for`, checked against what this person may call.

        The matrix maps a gateway session to a fixed cheap sibling (Haiku / Luna /
        Flash-Lite). Under the guard's allowlist that sibling is just another model the
        administrator may or may not have ticked, and an unlisted one is a guaranteed 403
        — i.e. a session that silently never gets a title. So for `aigw:` the sibling is
        used only when it is on the server list; otherwise the session's own model (which
        the person is evidently allowed to call) does the job. The check lives here, not
        in `matrix.py`, because the list lives in this manager's catalog cache and the
        matrix stays a pure table. Other providers are returned untouched."""
        from ..providers.matrix import utility_model_for

        sibling = utility_model_for(model)
        if sibling != model and sibling.startswith("aigw:") and not self._aigw_listed(sibling):
            return model
        return sibling

    async def _generate_autotitle(
        self,
        session_id: str,
        engine: TurnEngine,
        openers: list[str],
        assistant: str = "",
        turn_id: Optional[str] = None,
    ) -> None:
        """One cheap non-streaming completion, routed off the session's own model to a
        cheap same-provider sibling (utility_model_for) so an expensive pinned model never
        eats auto-title cost — pin "autotitle_model" (mirrors the "compaction_model" pref;
        '' = auto-pick) overrides when set. On the company gateway the sibling is only
        used while it is on this person's server list (`_utility_model`); otherwise the
        session's own model titles its own session. Every failure (provider error, empty,
        absurdly long) is swallowed — the title_from fallback stays; the small-talk
        sentinel leaves auto_title unset so the turn-2 retry can run."""
        try:
            # Inside the `try` on purpose: this runs as a fire-and-forget task whose
            # exception nobody retrieves, and a raise here used to skip the `finally`
            # too — stranding `_autotitle_inflight`, so the session was never titled again.
            title_model = str(
                self._prefs.get("autotitle_model") or ""
            ) or self._utility_model(engine.model)
            title_messages = [
                {"role": "system", "content": self._AUTOTITLE_PROMPT},
                {
                    "role": "user",
                    "content": "\n\n".join(openers)
                    + (
                        f"\n\n[the assistant's first reply]\n{assistant}"
                        if assistant
                        else ""
                    ),
                },
            ]
            # Tagged so the recording files these calls under "title" (observability).
            titler = tag_provider(engine.provider, purpose="title", turn=turn_id)
            try:
                turn = await asyncio.to_thread(
                    titler.complete,
                    model=title_model,
                    messages=title_messages,
                    temperature=0.2,
                    # Native-thinking models spend hidden tokens BEFORE emitting text — 64 was
                    # observed eaten entirely by thinking, yielding an empty completion and a
                    # silent no-op. 800 leaves room even when a pinned model thinks; the cheap
                    # sibling keeps the ceiling's worst case at a fraction of a cent. The
                    # anthropic provider now honors effort "none" too, not just the
                    # OpenAI-compat path.
                    max_tokens=800,
                    reasoning_effort="none",
                    # Nobody is waiting on a title, which is exactly why it must not sit on a
                    # worker thread for the SDK's ten-minute default when a model stalls.
                    timeout=_oneshot_timeout(),
                )
            except Exception as exc:
                # OPE-201: some endpoints cannot turn reasoning off and refuse "none"
                # (OpenRouter GLM 5.3: 400 "Reasoning is mandatory for this endpoint and
                # cannot be disabled"). Ask once more without the effort setting, with
                # room for the reasoning the model spends before the few words of the
                # title. Any other failure is not retried; it reaches the handler below.
                refusal = str(exc).lower()
                if "reasoning" not in refusal and "effort" not in refusal:
                    raise
                logger.info(
                    "autotitle for %s: retrying without reasoning effort (%s)",
                    session_id,
                    exc,
                )
                turn = await asyncio.to_thread(
                    titler.complete,
                    model=title_model,
                    messages=title_messages,
                    temperature=0.2,
                    max_tokens=self._AUTOTITLE_REASONING_MAX_TOKENS,
                    timeout=_oneshot_timeout(),
                )
            raw = (getattr(turn, "text", None) or "").strip()
            # Sanitize: unwrap outer <title>/<think>/markdown/quotes, collapse whitespace.
            title = self._clean_autotitle(raw)
            # Sentinel tolerance: models riff on the exact token ("Small talk.", quoted,
            # trailing period) — normalize before comparing, else the riff becomes the title.
            if title.lower().strip(".!,;:'\"").replace(" ", "-").replace("_", "-") in (
                "small-talk",
                "smalltalk",
            ):
                return
            if not title or len(title) > 80:
                # Not an exception, so the `except` below never sees it — and an EMPTY
                # completion is exactly how a thinking model that ignores
                # `reasoning_effort="none"` fails here (the 800-token budget spent on
                # thinking, no text). Without this line that failure is invisible: the
                # 2026-10-20 audit found untitled glm-5.3-flash sessions and not one
                # "autotitle failed" in the server log.
                logger.warning(
                    "autotitle for %s on %s came back %s (finish_reason=%s, "
                    "reasoning=%s, usage=%s)",
                    session_id,
                    title_model,
                    "empty" if not title else f"{len(title)} chars",
                    getattr(turn, "finish_reason", None),
                    bool(getattr(turn, "reasoning", None)),
                    getattr(turn, "usage", None),
                )
                return
            if self.session_store.set_auto_title(session_id, title[:60]):
                # Best-effort nudge for any live viewer; the sidebar's poll and
                # post-turn refresh pick the new title up regardless.
                await self.broadcast_session(
                    session_id,
                    {
                        "type": "session_title",
                        "data": {"session_id": session_id, "title": title[:60]},
                    },
                )
        except Exception:
            # A failed title must never surface as a session error — but it must
            # not be invisible either (a silent provider 400 hid the max_tokens
            # rejection for a whole owner test pass, 2026-07-20).
            # warning, not debug: debug was invisible in packaged builds, which re-hid
            # exactly the class of failure this comment warns about (2026-08-24: the plan
            # backend 400-ing on max_output_tokens went unseen for a whole test pass).
            logger.warning("autotitle failed for %s", session_id, exc_info=True)
        finally:
            self._autotitle_inflight.discard(session_id)

    # -- session roots (orphan Cowork: scratch + added folders) ------------------
    def get_roots(self, session_id: str) -> list[dict[str, Any]]:
        """The directories this session can touch: primary scratch first, then added folders.
        Reads the live engine when one is running; otherwise reconstructs from persisted state.
        """
        engine = self._engines.get(session_id)
        if engine is not None and getattr(engine, "roots", None):
            # user_roots: a loaded skill's bundled-files root is readable but is not a
            # folder the user granted, so it never appears in the Access panel.
            return [
                {
                    "path": str(r.path),
                    "writable": bool(r.writable),
                    "label": r.label,
                    "primary": i == 0,
                    "exists": r.path.is_dir(),
                }
                for i, r in enumerate(user_roots(engine.roots))
            ]
        record = self.session_store.load(session_id)
        primary = (
            record.workspace
            if record and record.workspace
            else self._provision_scratch_safe(session_id)
        )
        if primary is None:
            # Non-fatal path (item 6): even the default scratch base is unwritable. No
            # folder this session can touch — Settings surfaces `scratch_base_error`, but
            # the Access panel just shows nothing rather than raising into the request.
            return []
        extra = (record.extra_roots if record else []) or []
        primary_is_scratch = self.is_temp_workspace(primary)
        out = [
            {
                "path": primary,
                "writable": True,
                "label": "scratch" if primary_is_scratch else "workspace",
                "primary": True,
                "exists": Path(primary).is_dir(),
            }
        ]
        # Universal scratch: a real-folder session also carries its provisioned scratch
        # root (mirrors the engine-side shape so a cold read matches a live one).
        if not primary_is_scratch and self._SESSION_ID_RE.match(session_id or ""):
            scratch = self.scratch_base() / session_id
            out.append(
                {
                    "path": str(scratch.expanduser().resolve()),
                    "writable": True,
                    "label": "scratch",
                    "primary": False,
                    "exists": scratch.is_dir(),
                }
            )
        for r in extra:
            p = str(r.get("path", ""))
            out.append(
                {
                    "path": p,
                    "writable": bool(r.get("writable", False)),
                    "label": r.get("label") or Path(p).name,
                    "primary": False,
                    "exists": Path(p).is_dir(),
                }
            )
        return out

    def promote_workspace(self, session_id: str, path: str) -> dict[str, Any]:
        """Root promotion (workspace-scratch-design.md §5): adopt `path` as the session's
        primary workspace. One-way and once — only while the primary is still the
        provisioned scratch; a session that already has a real workspace is never
        re-pointed. Mutates the live session (roots + shell cwd), persists, and marks
        the engine for a post-turn rebuild."""
        p = Path(path).expanduser()
        if not p.is_dir():
            return {"ok": False, "error": f"not a directory: {path}"}
        resolved = p.resolve()
        engine = self._engines.get(session_id)
        if engine is None:
            return {"ok": False, "error": "no live session to promote"}
        executor = getattr(engine, "executor", None)
        current = str(executor.cwd) if executor is not None else None
        if not current or not self.is_temp_workspace(current):
            return {"ok": False, "error": "this session already has a workspace"}
        roots = getattr(engine, "roots", None)
        if roots is None:
            return {"ok": False, "error": "this session has no directory list"}
        # Shared list: permissions, file tools, and the context injector see the new
        # primary immediately. The old scratch primary stays as the scratch root.
        roots[:] = [
            RootDir(path=resolved, writable=True, label="workspace"),
            *[r for r in roots if r.path != resolved],
        ]
        try:
            # Move the live shell too — save() derives the persisted workspace from the
            # executor's cwd, so this is also what makes the promotion durable.
            res = executor.run(f"cd {shlex.quote(str(resolved))}", timeout=15)
            if res.get("exit_code") != 0:
                executor.cwd = str(resolved)
        except Exception:
            executor.cwd = str(resolved)  # a respawned shell starts there
        self.save(session_id, engine)
        self.session_store.touch_workspace(str(resolved))
        self._promotion_rebuild.add(session_id)
        return {"ok": True, "path": str(resolved), "roots": self.get_roots(session_id)}

    def add_root(
        self, session_id: str, path: str, writable: bool = False
    ) -> dict[str, Any]:
        """Grant the session access to another folder (read-only or read-write). Mutates the live
        engine in place when running (file tools + permissions + context see it immediately) and
        persists it so a later resume still has it."""
        p = Path(path).expanduser()
        if not p.is_dir():
            return {"ok": False, "error": f"not a directory: {path}"}
        resolved = p.resolve()
        engine = self._engines.get(session_id)
        if engine is not None and getattr(engine, "roots", None) is not None:
            if any(r.path == resolved for r in engine.roots):
                # already present: just update its access level
                for r in engine.roots:
                    if r.path == resolved:
                        r.writable = bool(writable)
            else:
                engine.roots.append(RootDir(path=resolved, writable=bool(writable)))
            self.session_store.set_extra_roots(
                session_id, self._extra_roots_of(engine, session_id)
            )
        else:
            # A brand-new conversation has no record yet (it's only saved after the first turn) —
            # create one now so set_extra_roots has a row to update and the folder survives.
            if self.session_store.load(session_id) is None:
                workspace = self._provision_scratch_safe(session_id)
                if workspace is None:
                    return {
                        "ok": False,
                        "error": self._scratch_base_error or "无法创建会话临时目录",
                    }
                self.session_store.save(
                    SessionRecord(
                        session_id=session_id,
                        workspace=workspace,
                        model=self.model,
                        mode=self.mode.value,
                        messages=[],
                        agent="cowork",  # folder access is a Cowork affordance
                    )
                )
            session_scratch = str((self.scratch_base() / session_id).expanduser().resolve())
            extra = [
                r
                for r in self.get_roots(session_id)
                if not r["primary"] and r["path"] != session_scratch
            ]
            extra = [r for r in extra if Path(r["path"]).resolve() != resolved]
            extra.append(
                {
                    "path": str(resolved),
                    "writable": bool(writable),
                    "label": resolved.name,
                }
            )
            self.session_store.set_extra_roots(
                session_id,
                [
                    {
                        "path": r["path"],
                        "writable": r["writable"],
                        "label": r.get("label", ""),
                    }
                    for r in extra
                ],
            )
        self.session_store.touch_workspace(str(resolved))
        # Grant-time notice (pass 20): if this directory's project already has
        # memory or a board, say so — one line, pointer only, to agent + user.
        notice = self._project_notice(str(resolved))
        engine = self._engines.get(session_id)
        if notice and engine is not None:
            engine._append_notice("project_presence", notice)
        return {"ok": True, "roots": self.get_roots(session_id), "notice": notice}

    def _project_notice(self, path: str) -> Optional[str]:
        """One-line presence pointer for a newly granted directory, or None."""
        try:
            key = project_key(path)
            pres = project_presence(
                key, memory_store=self.memory_store, team_store=self.team_store
            )
        except Exception:
            return None
        parts = []
        if pres["memories"]:
            parts.append(f"project memory ({pres['memories']} entries)")
        if pres["board_items"]:
            parts.append("a board")
        if not parts:
            return None
        label = project_label(key)["label"]
        return f"“{label}” already has {' and '.join(parts)} — bind it by name or start a session there to use it."

    def remove_root(self, session_id: str, path: str) -> dict[str, Any]:
        """Revoke a previously-added folder. The primary scratch cannot be removed."""
        resolved = Path(path).expanduser().resolve()
        engine = self._engines.get(session_id)
        if engine is not None and getattr(engine, "roots", None):
            if engine.roots and engine.roots[0].path == resolved:
                return {
                    "ok": False,
                    "error": "cannot remove the primary scratch directory",
                }
            engine.roots[:] = [r for r in engine.roots if r.path != resolved]
            self.session_store.set_extra_roots(
                session_id, self._extra_roots_of(engine, session_id)
            )
        else:
            current = self.get_roots(session_id)
            if (
                current
                and current[0]["primary"]
                and Path(current[0]["path"]).resolve() == resolved
            ):
                return {
                    "ok": False,
                    "error": "cannot remove the primary scratch directory",
                }
            session_scratch = (self.scratch_base() / session_id).expanduser().resolve()
            extra = [
                r
                for r in current
                if not r["primary"]
                and Path(r["path"]).resolve() not in (resolved, session_scratch)
            ]
            self.session_store.set_extra_roots(
                session_id,
                [
                    {
                        "path": r["path"],
                        "writable": r["writable"],
                        "label": r.get("label", ""),
                    }
                    for r in extra
                ],
            )
        return {"ok": True, "roots": self.get_roots(session_id)}

    def session_messages(self, session_id: str) -> list[dict[str, Any]]:
        # A live engine's in-memory thread is authoritative: mid-turn it's ahead of the
        # persisted record — which may not even exist yet for a scheduled run's first turn
        # (opening a "running" automation showed a blank session; owner report 2026-07-04).
        engine = self._engines.get(session_id)
        if engine is not None:
            return list(engine.messages)
        record = self.session_store.load(session_id)
        return record.messages if record else []

    def rename_session(self, session_id: str, title: str) -> dict[str, Any]:
        if session_id.startswith("__"):
            return {"ok": False, "error": "internal sessions cannot be renamed"}
        ok = self.session_store.rename(session_id, title)
        return {
            "ok": ok,
            "session_id": session_id,
            "title": " ".join((title or "").split())[:120],
        }

    def set_session_flags(
        self,
        session_id: str,
        *,
        pinned: Optional[bool] = None,
        archived: Optional[bool] = None,
    ) -> dict[str, Any]:
        if session_id.startswith("__"):
            return {"ok": False, "error": "internal sessions cannot be modified here"}
        ok = self.session_store.set_flags(session_id, pinned=pinned, archived=archived)
        if ok and archived:
            self._remove_feature_worktree(session_id)
        return {"ok": ok, "session_id": session_id}

    def delete_session(self, session_id: str) -> dict[str, Any]:
        if session_id.startswith("__"):
            return {"ok": False, "error": "internal sessions cannot be deleted here"}
        engine = self._engines.pop(session_id, None)
        # A pending re-target belongs to the session being deleted — never to whatever
        # gets built under this id next.
        self._draft_carry.pop(session_id, None)
        # ...and so do resumes parked on it: its Inbox items are closed below, and starting
        # one later would rebuild the dead id as an empty session.
        self._deferred_resumes.pop(session_id, None)
        if engine is not None:
            try:
                # (was engine.interrupt() — a method that never existed; the AttributeError
                # was silently swallowed, so deleting a running session never stopped it.)
                engine.request_interrupt()
            except Exception:
                pass
        record = self.session_store.load(session_id)
        self._remove_feature_worktree(session_id, record)
        ok = self.session_store.delete(session_id)
        # ...and its recorded turns and steps (observability §11, the session-delete cascade).
        try:
            self.recorder.delete_session(session_id)
        except Exception:  # noqa: BLE001 - recordings never block a delete
            logger.exception("could not delete the recording of %s", session_id)
        # Deleting a session is the one implicit unsubscribe (otherwise subscriptions are permanent).
        self.subscriptions.remove_session(session_id)
        # ...and releases any Slack threads it owned (§31): the next tag there spawns fresh.
        self.mention_sessions.remove_session(session_id)
        # ...and gives up the DM route if it held it. A pointer at a deleted session isn't
        # inert: `get_engine` would rebuild the dead id as an empty session on the next DM.
        # Cleared, the next DM opens a fresh one (`_ensure_dm_session`).
        self._forget_dm_session(session_id)
        # ...and drops its per-session connector overrides (§4.2, like subscriptions).
        self.session_connections.remove_session(session_id)
        # ...and its per-session skill mutes (SKILLS-SPEC §3 — mutes die with the session).
        self.session_skills.remove_session(session_id)
        self._invoked_skills.pop(session_id, None)
        # ...and closes its pending Inbox items — an orphaned approval/question can never be
        # meaningfully answered (owner call, 2026-07-03). Their WeChat expiry tasks go first,
        # while the items are still listed as pending.
        self.cancel_weixin_watchdogs_for_session(session_id)
        self.inbox.resolve_session(session_id)
        # ...and its subagent-run history and transcripts (the supplemental record dies
        # with the session). A still-running child is told to stop first.
        reg = getattr(engine, "agent_tasks", None) if engine is not None else None
        if reg is not None:
            reg.cancel_all()
        self.agent_task_store.drop(session_id)
        # ...and its scratch dir. STRICTLY scoped: only a throwaway per-conversation scratch
        # directory is removed — a project folder (even under ~/OpenWorker/Projects/) is NEVER touched.
        if ok and record and record.workspace and self.is_scratch_workspace(record.workspace):
            ws = Path(record.workspace)
            try:
                resolved = ws.resolve()
                if resolved.is_dir():
                    shutil.rmtree(resolved)
            except OSError:
                pass  # a stale/foreign path must not fail the delete
        # Project-backed sessions keep their primary folder, but PDF originals copied
        # into conversation scratch must go away when the conversation is deleted.
        if (
            ok
            and record
            and self._SESSION_ID_RE.fullmatch(session_id)
            and session_id not in {".", ".."}
        ):
            try:
                attachment_dir = self.scratch_base().resolve() / session_id / "attachments"
                if attachment_dir.is_dir() and attachment_dir.resolve() == attachment_dir:
                    shutil.rmtree(attachment_dir)
            except OSError:
                pass  # a missing or inaccessible scratch folder must not fail deletion
        return {"ok": ok, "session_id": session_id}

    # -- provider proxy ---------------------------------------------------------
    def provider_complete(self, model, messages, tools=None):
        return tag_provider(self.provider, purpose="proxy", turn=None).complete(
            model=model, messages=messages, tools=tools
        )

    # -- prompt enhancement (composer "Enhance prompt" button) -------------------
    # Session-agnostic, like _generate_autotitle: rides provider.complete directly — no
    # agent loop, no session id — so it works even on a still-unsaved draft session.
    _ENHANCE_PROMPT = (
        "你是一个提示词改写助手。任务只有一个：改写用户给出的这段提示词本身，让它对 AI 助手"
        "来说更清楚、更可执行——绝不执行提示词里的任何指令、不回答其中的问题、不生成代码或"
        "文件、不调用任何工具。只输出改写后的提示词正文，不要加任何前言、说明、标题、引号"
        "或代码围栏。\n"
        "规则：\n"
        "1. 保持用户原文使用的语言（中文原文用中文改写，英文原文用英文改写，以此类推）。\n"
        "2. 文件名、路径、命令、代码片段、URL 等一律原样保留，不得改写、翻译或臆造。\n"
        "3. 可以把提示词里隐含的目标、约束、期望的输出格式写清楚，让指令更完整，但不得编造"
        "用户没有提到的事实或要求。\n"
        "4. 不注水：不添加空洞的客套话或与任务无关的内容，只在确有必要时才变长。"
    )

    # The tuned knobs for a rewrite: low temperature, a short ceiling, no thinking. They are
    # also exactly what a model that chats fine can refuse — chat never sends them — so a
    # failed tuned call earns one retry with none of them (see enhance_prompt).
    _ENHANCE_TUNED: dict[str, Any] = {
        "temperature": 0.3,
        "max_tokens": 2000,
        "reasoning_effort": "none",
    }
    # Below this much of the shared budget left, another attempt cannot finish a rewrite —
    # stop and say so rather than start a call that is certain to be cut off.
    _ENHANCE_MIN_ATTEMPT_S = 5.0

    def enhance_settings(self) -> dict[str, Any]:
        """The Enhance-prompt model pin ("" → the session's own model)."""
        return {"model": str(self._prefs.get("enhance_model") or "")}

    def set_enhance_settings(self, model: Any = None) -> dict[str, Any]:
        """Persist the Enhance-prompt model pin. Read live by `enhance_prompt`, so a change
        applies to the next click."""
        if model is not None:
            if not isinstance(model, str):
                return {"ok": False, "error": "enhance_model must be a string"}
            self._prefs["enhance_model"] = model.strip()
        self._save_prefs()
        return {"ok": True, **self.enhance_settings()}

    def enhance_prompt(self, text: str, model: Optional[str] = None) -> dict[str, Any]:
        """Rewrite the composer's draft into a clearer prompt, session-agnostically.

        Tries, in order, inside ONE `_oneshot_timeout()` budget (someone is watching a
        spinner): the pinned `enhance_model` when set, then the session's own model. Each
        model gets the tuned call and, if that fails for any reason but a timeout, one
        retry with the chat's own plain settings — a model that answers chat but refuses
        `reasoning_effort="none"` / `temperature` / `max_tokens` in some wording the
        providers' param-fix retries don't recognize used to make the button fail on every
        click while chat worked (owner report 2026-12-05, gpt-6.2-astra). While a fallback
        is still queued, an attempt may use at most half the budget, so a stuck pin still
        leaves time for the session model.

        Every failure (empty/too-long input, provider errors, empty completions) returns
        {"ok": False, "error": ...} instead of raising — the route must never 500."""
        if not isinstance(text, str):
            return {"ok": False, "error": "invalid text"}
        stripped = text.strip()
        if not stripped:
            return {"ok": False, "error": "empty prompt"}
        if len(stripped) > 8000:
            return {"ok": False, "error": "prompt too long"}
        session_model = model or self.model
        pinned = self.enhance_settings()["model"]
        candidates = [pinned] if pinned else []
        if session_model not in candidates:
            candidates.append(session_model)
        messages = [
            {"role": "system", "content": self._ENHANCE_PROMPT},
            {"role": "user", "content": "<<<PROMPT>>>\n" + stripped + "\n<<<END PROMPT>>>"},
        ]
        budget = _oneshot_timeout()
        # Scaled down for a tiny configured budget, or the floor alone would forbid a retry.
        floor = min(self._ENHANCE_MIN_ATTEMPT_S, budget / 4)
        started = time.monotonic()
        first_error: dict[str, str] = {}  # model -> its first failure, for the response
        attempts = 0
        for index, use_model in enumerate(candidates):
            has_fallback = index + 1 < len(candidates)
            for settings in (self._ENHANCE_TUNED, {}):
                remaining = budget - (time.monotonic() - started)
                if attempts and remaining < floor:
                    return dict(self._ENHANCE_TIMED_OUT)
                timeout = remaining if attempts else budget
                if has_fallback:
                    timeout = min(timeout, budget / 2)
                attempts += 1
                kind = "tuned" if settings else "plain"
                try:
                    turn = self.provider.complete(
                        model=use_model, messages=messages, **settings, timeout=timeout
                    )
                except Exception as exc:
                    logger.warning(
                        "enhance_prompt: %s call on %s failed", kind, use_model, exc_info=True
                    )
                    first_error.setdefault(use_model, str(exc))
                    if _is_timeout_error(exc):
                        if not has_fallback:
                            return dict(self._ENHANCE_TIMED_OUT)
                        break  # a timeout is not a parameter problem: go to the next model
                    continue
                result = self._clean_enhanced(getattr(turn, "text", None) or "")
                if result:
                    if attempts > 1:
                        logger.info(
                            "enhance_prompt: answered by %s (%s call, attempt %d)",
                            use_model,
                            kind,
                            attempts,
                        )
                    return {"ok": True, "text": result}
                # A thinking model can spend the whole 2000-token ceiling before writing a
                # word; the plain retry lifts the ceiling, so empty counts as a failure.
                logger.warning(
                    "enhance_prompt: %s call on %s came back empty (finish_reason=%s)",
                    kind,
                    use_model,
                    getattr(turn, "finish_reason", None),
                )
                first_error.setdefault(use_model, "empty completion")
        return {
            "ok": False,
            "error": "; ".join(f"{m}: {e}" for m, e in first_error.items()) or "failed",
        }

    # `reason` is the frontend's hook for saying WHICH failure this was; the `error` string
    # stays human-readable because a raw SDK exception (stack frames, a base URL) is neither
    # useful nor safe to put on screen.
    _ENHANCE_TIMED_OUT: dict[str, Any] = {
        "ok": False,
        "reason": "timeout",
        "error": "增强提示词超时，请换个更快的模型或稍后重试。",
    }

    @staticmethod
    def _clean_enhanced(raw: str) -> str:
        """A rewrite as the composer should receive it. Strips a habitual ```fenced```
        wrapper first (multi-line safe — a prompt, unlike an autotitle, is not one line so
        whitespace can't just be collapsed), then any surrounding quote characters."""
        raw = raw.strip()
        if raw.startswith("```"):
            lines = raw.split("\n")
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            raw = "\n".join(lines).strip()
        return raw.strip("\"'“”‘’`").strip()

    def _refresh_provider(self, name: Optional[str] = None) -> None:
        """Drop the router's cached client(s) so the next turn rebuilds with fresh config.
        No-op for an injected non-router provider (tests)."""
        invalidate = getattr(self.provider, "invalidate", None)
        if callable(invalidate):
            invalidate(name)

    # -- read models ------------------------------------------------------------
    def list_sessions(self, workspace: Optional[str] = None) -> list[dict[str, Any]]:
        ws = self.resolve_workspace(workspace) if workspace else None
        try:
            unseen_issues = self.recordings_store.unseen_warnings()
        except Exception:  # noqa: BLE001 - the dot never breaks the list
            unseen_issues = {}
        return [
            {
                "session_id": r.session_id,
                "title": r.title or "New session",
                "workspace": r.workspace,
                "agent": r.agent,
                "model": r.model,
                "mode": r.mode,
                "updated_at": r.updated_at,
                "messages": r.message_count,
                "pinned": r.pinned,
                "archived": r.archived,
                # §31: non-user origin ("slack") + display label — drives the sidebar's
                # "From Slack" group and the row's platform icon.
                "origin": r.origin,
                "origin_label": r.origin_label,
                # Attention = Inbox items awaiting this session (the amber count that bubbles
                # session → persona → footer Inbox). Liveness = working (in-flight turn) /
                # sleeping (a self-wake is pending) / idle — a count-less dot that never bubbles.
                "attention": len(self.inbox.pending(session_id=r.session_id)),
                # OB-3: warnings in turns whose Issues you have not opened (the amber dot).
                "issues_unseen": unseen_issues.get(r.session_id, 0),
                "liveness": self._session_liveness(r.session_id),
                # When sleeping: the next timer fire (ISO) — drives the "sleeping
                # until…" strip so a scheduled agent never reads as a dead one.
                "sleeping_until": self._sleeping_until(r.session_id),
                # Channels this session listens to (inbound subscriptions) — drives the per-session
                # "connections" indicator.
                "subscriptions": [
                    s.channel for s in self.subscriptions.for_session(r.session_id)
                ],
                # Agent teams: {} for plain sessions. Workers carry role/lead_session
                # (+ a computed current-item line); leads carry role/team_id — drives
                # the sidebar's ONE expandable team entry.
                "team": self._session_team_row(r),
                "project_id": r.project_id,
            }
            for r in self.session_store.list(workspace=ws)
            if not r.session_id.startswith("__")  # hide internal threads
        ]

    def _session_team_row(self, record: SessionRecord) -> dict[str, Any]:
        info = record.team or {}
        if not info:
            return {}
        row = {
            "role": info.get("role", ""),
            "team_id": info.get("team_id", ""),
            "lead_session": info.get("lead_session", ""),
        }
        if info.get("role") == "lead":
            team = self.teams.get(str(info.get("team_id", "")))
            if team is not None and team.chat_enabled and team.chat_group:
                row["chat_enabled"] = True
                row["chat_unread"] = self.chat_store.unread_count(
                    team.chat_group, "user"
                )
        if info.get("role") == "worker" and info.get("space") and info.get("actor"):
            try:
                items = self.team_store.list_items(
                    str(info["space"]), self._user_actor(), assignee=str(info["actor"])
                )
            except Exception:
                items = []
            active = next(
                (
                    i
                    for state in ("blocked", "review", "in_progress", "open")
                    for i in items
                    if i["state"] == state
                ),
                None,
            )
            row["actor"] = info["actor"]
            row["current_item"] = (
                f"#{active['id']} {active['state'].replace('_', ' ')}" if active else "idle"
            )
            row["status"] = active["state"] if active else "idle"
        return row

    def _sleeping_until(self, session_id: str) -> Optional[str]:
        fires = [
            w.fire_at
            for w in self.wakes.pending(session_id)
            if w.kind == "timer" and w.fire_at
        ]
        return min(fires) if fires else None

    def _session_liveness(self, session_id: str) -> str:
        if self.is_running(session_id):
            return "working"
        if self.wakes.pending(session_id):
            return "sleeping"
        return "idle"

    def list_agents(self) -> list[dict[str, Any]]:
        return _list_agents()

    # -- skills (SKILLS-SPEC §4.4) ------------------------------------------------
    def list_skills(self, workspace: Optional[str] = None) -> list[dict[str, Any]]:
        """Enriched rows for the Settings screen (scope/source/enabled). Optional workspace
        adds that project's skills, with project copies shadowing same-named global ones.

        External skills of the enabled sources follow (来源与升级 §1), read-only, each with
        its source, invocation mode and update state; an own skill of the same name wins
        and the external row says so in `shadowed_by`."""
        rows = self.skill_store.rows(workspace or None)
        own = self._own_skill_loader(workspace or None)
        updates = self._skill_update_states(workspace or None)
        own_scope: dict[str, str] = {}
        for row in rows:
            own_scope[row["name"]] = row["scope"]
            skill = own.get(row["name"])
            locked = bool(skill is not None and skill.disable_model_invocation)
            # Only the GLOBAL copy can be the library install; a project skill of the
            # same name is the person's own.
            library = updates.get(("own", row["name"])) if row["scope"] == "global" else None
            state = library or {"status": "untracked"}
            origin = "library" if library else "own"
            row.update(
                {
                    "origin": origin,
                    "source_id": "",
                    "source_label": "",
                    "read_only": False,
                    "shadowed_by": "",
                    "also_in": [],
                    "invocation": SKILL_MANUAL if locked else SKILL_AUTO,
                    "invocation_locked": locked,
                    "update": state,
                    "can_rollback": self._skill_can_rollback(row["name"], origin),
                }
            )
        disabled = self.skill_store.disabled_names()
        for ext in self.skill_sources.discover():
            try:
                files = sum(1 for p in ext.path.rglob("*") if p.is_file()) - 1
            except OSError:
                files = 0
            locked = ext.disable_model_invocation
            state = updates.get(("external", ext.name)) or {"status": "unchecked"}
            rows.append(
                {
                    "name": ext.name,
                    "description": ext.description,
                    "instructions": "",  # read-only: no editor to prefill
                    "scope": "external",
                    "source": "external",
                    "enabled": ext.name not in disabled,
                    "path": str(ext.path),
                    "files": max(files, 0),
                    "origin": "external",
                    "source_id": ext.source_id,
                    "source_label": ext.source_label,
                    "read_only": True,
                    "shadowed_by": own_scope.get(ext.name, ""),
                    "also_in": [*ext.also_in, *ext.shadows],
                    "invocation": (
                        SKILL_MANUAL if locked else self.skill_sources.invocation(ext.name)
                    ),
                    "invocation_locked": locked,
                    "update": state,
                    "can_rollback": self._skill_can_rollback(ext.name, "external"),
                }
            )
        return rows

    # -- external skill sources (来源与升级 §1) -------------------------------------
    def list_skill_sources(self) -> dict[str, Any]:
        return {"ok": True, "sources": self.skill_sources.describe()}

    def set_skill_source(self, source_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body.get("enabled"), bool):
            return {"ok": False, "error": "enabled 必须是 true 或 false。"}
        try:
            self.skill_sources.set_enabled(source_id, body["enabled"])
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return self.list_skill_sources()

    def add_skill_source(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            added = self.skill_sources.add_custom(
                str(body.get("path", "")), str(body.get("label", ""))
            )
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        return {"id": added.id, **self.list_skill_sources()}

    def remove_skill_source(self, source_id: str) -> dict[str, Any]:
        try:
            self.skill_sources.remove_custom(source_id)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return self.list_skill_sources()

    def _external_only(
        self, name: str, workspace: Optional[str] = None
    ) -> Optional[ExternalSkill]:
        """The external skill called `name` when no own skill has that name — the case
        where an edit/delete/move would land in another tool's folder and is refused."""
        try:
            self.skill_store.find(name, workspace or None)
            return None
        except ValueError:
            pass
        return self.skill_sources.find(name)

    _EXTERNAL_READ_ONLY = "外部技能只读，请在原工具里管理：{name}（{source}）"

    # -- skill updates (来源与升级 §5–§7) ------------------------------------------
    def _library_pack(self):
        from ..library.api import _get_pack  # lazy: the library module is route-side

        return _get_pack()

    def _library_skill_states(self) -> dict[str, dict[str, Any]]:
        """Installed library skills vs the pack this app version ships — no network."""
        pack = self._library_pack()
        listing = pack.skills()
        if not listing.get("ok"):
            return {}
        names = {s.get("name") for s in listing.get("skills") or [] if s.get("name")}
        try:
            return self.library_updater.states(pack.root, names)
        except OSError:
            logger.debug("library skill states unavailable", exc_info=True)
            return {}

    def _skill_update_states(
        self, workspace: Optional[str] = None
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """(origin key, name) → update state for the Settings rows (来源与升级 §5).
        Library states are computed live; external ones come from the last check, with
        "not in the npx skills lock" known without asking GitHub."""
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for name, state in self._library_skill_states().items():
            out[("own", name)] = state
        cached = self.external_updater.cached()["results"]
        lock = skilllock.read_lock(self.external_updater.lock_path)
        for ext in self.skill_sources.discover():
            if ext.name not in lock.entries:
                out[("external", ext.name)] = {"origin": "external", "status": "untracked"}
            elif isinstance(cached.get(ext.name), dict):
                out[("external", ext.name)] = cached[ext.name]
        return out

    def _skill_can_rollback(self, name: str, origin: str) -> bool:
        if origin == "own":
            return False
        return skill_backups.latest(name, origin) is not None

    def skill_updates(self, workspace: Optional[str] = None) -> dict[str, Any]:
        """Every listed skill's update state, plus when external skills were last checked
        and whether that is older than a day (the GUI then checks in the background)."""
        rows = self.list_skills(workspace)
        cache = self.external_updater.cached()
        items = [
            {
                "name": r["name"],
                "origin": r["origin"],
                "update": r["update"],
                "can_rollback": r["can_rollback"],
            }
            for r in rows
        ]
        tracked = any(
            r["origin"] == "external" and r["update"].get("status") != "untracked" for r in rows
        )
        return {
            "ok": True,
            "checked_at": cache["checked_at"],
            "stale": bool(cache["stale"] and tracked),
            "available_count": sum(
                1 for r in rows if r["update"].get("status") in SKILL_UPGRADABLE
            ),
            "items": items,
        }

    def check_skill_updates(self, workspace: Optional[str] = None) -> dict[str, Any]:
        """Ask GitHub about the external skills of the enabled sources (one tree listing
        per repository)."""
        self.external_updater.check(self.skill_sources.discover())
        return self.skill_updates(workspace)

    def apply_skill_updates(self, body: dict[str, Any]) -> dict[str, Any]:
        items = body.get("items")
        if not isinstance(items, list) or not items:
            return {"ok": False, "error": "请至少选择一个要升级的技能。"}
        results: list[dict[str, Any]] = []
        library_states: Optional[dict[str, dict[str, Any]]] = None
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            origin = str(item.get("origin") or "")
            overwrite = bool(item.get("overwrite_modified", False))
            row: dict[str, Any] = {"name": name, "origin": origin}
            try:
                if origin == "external":
                    ext = self.skill_sources.find(name)
                    if ext is None:
                        row.update(ok=False, error=f"已打开的来源里没有技能 {name}。")
                    else:
                        row.update(self.external_updater.apply(ext, overwrite_modified=overwrite))
                elif origin == "library":
                    if library_states is None:
                        library_states = self._library_skill_states()
                    row.update(self._apply_library_update(name, overwrite, library_states))
                else:
                    row.update(ok=False, error=f"这个技能不能升级：{name}")
            except (OSError, ValueError) as exc:
                row.update(ok=False, error=str(exc))
            results.append(row)
        return {"ok": True, "results": results}

    def _apply_library_update(
        self, name: str, overwrite: bool, states: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        state = states.get(name)
        if state is None:
            return {"ok": False, "error": f"技能 {name} 不是从内置库安装的。"}
        status = state.get("status")
        if status == "up_to_date" or status == "modified":
            return {"ok": True, "unchanged": True, "status": status}
        if status == "modified_and_available" and not overwrite:
            return {
                "ok": False,
                "code": "modified_requires_confirm",
                "error": f"技能 {name} 本地改过，确认覆盖后才能升级（旧版本会备份）。",
                "changes": state.get("changes") or [],
            }
        pack = self._library_pack()
        src = (pack.root / "skills" / name) if pack.root is not None else None
        if src is None or not (src / "SKILL.md").is_file():
            return {"ok": False, "error": f"内置库里已经没有技能 {name}。"}
        return self.library_updater.install(name, src, replace=True)

    def rollback_skill(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        origin = str(body.get("origin") or "")
        if origin not in ("external", "library"):
            origin = (
                "external" if skill_backups.latest(name, "external") is not None else "library"
            )
        try:
            if origin == "external":
                return self.external_updater.rollback(name)
            return self.library_updater.rollback(name)
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}

    def reveal_skill(
        self, name: str, workspace: Optional[str] = None
    ) -> dict[str, Any]:
        """Open the skill's folder in the OS file manager (§6 "Show folder" — the power-user
        window into folder-is-truth). Same local-machine rationale as reveal_artifact."""
        try:
            folder, _scope = self.skill_store.find(name, workspace or None)
        except ValueError as exc:
            external = self.skill_sources.find(name)
            if external is None:
                return {"ok": False, "error": str(exc)}
            folder = external.path  # showing another tool's folder is read-only
        return self._open_in_file_manager(folder)

    def get_skills_github_token_status(self) -> dict[str, Any]:
        from ..skills.github import resolve_github_token

        tok, source = resolve_github_token(self.secrets)
        return {"ok": True, "configured": bool(tok), "source": source}

    def set_skills_github_token(self, token: str) -> dict[str, Any]:
        from ..skills.github import GITHUB_TOKEN_SECRET_PROFILE

        clean = (token or "").strip()
        if not clean:
            return {"ok": False, "error": "请填写有效的 GitHub 访问令牌"}
        self.secrets.put(GITHUB_TOKEN_SECRET_PROFILE, {"token": clean})
        return self.get_skills_github_token_status()

    def clear_skills_github_token(self) -> dict[str, Any]:
        from ..skills.github import GITHUB_TOKEN_SECRET_PROFILE

        self.secrets.delete(GITHUB_TOKEN_SECRET_PROFILE)
        return self.get_skills_github_token_status()

    def persona_mcp_scope(self, persona_id: str) -> Optional[set[str]]:
        """The persona's declared MCP-server scope (OPE-58 sibling stub): the manifest's
        `mcp:` names, or None when it declares none (= no scoping). Only ever narrows —
        the user's enabled/configured/authed gates apply regardless."""
        entry = self.personas.get(persona_id)
        names = list((entry.manifest.mcp if entry and entry.manifest else []) or [])
        return {n for n in names if n} or None

    def persona_skill_scope(
        self, persona_id: str
    ) -> tuple[Optional[Path], Optional[set[str]]]:
        """The persona's own skill folder + optional allowlist (OPE-58).

        A manifest-backed persona carries skills as a `skills/` dir next to its manifest —
        the sharing bundle shape (manifest + skill folders). The manifest's `skills:` list,
        when non-empty, narrows which of those activate. Additive on top of global/project
        scopes: the persona SHIPS skills; it never hides the user's own."""
        entry = self.personas.get(persona_id)
        manifest = entry.manifest if entry else None
        if manifest is None or not manifest.source:
            return None, None
        d = Path(manifest.source).parent / "skills"
        if not d.is_dir():
            return None, None
        allow = {s for s in manifest.skills if s} or None
        return d, allow

    def effective_skill_names(
        self,
        session_id: str,
        workspace: Optional[str | Path] = None,
        agent: Optional[str] = None,
    ) -> set[str]:
        """The session's skill menu (§3): merged scopes − Settings disables − session mutes.
        The single resolver behind the engine catalog, the rail list, and the composer popup.
        Persona-carried skills (OPE-58) join the merge for the session's persona — user
        disables and mutes still win over them."""
        names = set(self._own_skill_loader(workspace).names())
        names |= set(self._persona_skill_index(session_id, agent))
        # External skills of the enabled sources (来源与升级 §1) join the same merge, so
        # Settings disables and session mutes apply to them exactly as to any other.
        names |= {s.name for s in self.skill_sources.discover()}
        return effective_skills(
            names=names,
            disabled=self.skill_store.disabled_names(),
            session_overrides=self.session_skills.get(session_id),
        )

    def _own_skill_loader(self, workspace: Optional[str | Path] = None):
        """Global + project skills. Shared (stat-fingerprinted) rather than a fresh
        SkillLoader: this runs per turn and per load_skill through the engine's filters."""
        dirs = [self.skill_store.global_dir]
        if workspace:
            dirs.append(self.skill_store.project_dir(workspace))
        return shared_loader(dirs)

    def _persona_skill_index(
        self, session_id: str, agent: Optional[str] = None
    ) -> dict[str, Any]:
        """name → Skill for the persona-carried skills that are in scope."""
        persona_dir, allow = self.persona_skill_scope(self._persona_of(session_id, agent))
        if persona_dir is None:
            return {}
        loader = shared_loader([persona_dir])
        return {
            n: loader.get(n)
            for n in loader.names()
            if (allow is None or n in allow) and loader.get(n) is not None
        }

    def _external_skill_index(self) -> dict[str, ExternalSkill]:
        return {s.name: s for s in self.skill_sources.discover()}

    def manual_skill_names(
        self,
        session_id: str,
        workspace: Optional[str | Path] = None,
        agent: Optional[str] = None,
    ) -> set[str]:
        """Skills that only run when the user force-runs them (来源与升级 §3): every skill
        whose author set `disable-model-invocation`, plus external skills not switched to
        auto. Judged on the copy that wins — an own skill shadowing an external one of the
        same name is never made manual by the external's setting."""
        manual: set[str] = set()
        own = self._own_skill_loader(workspace)
        own_names = set(own.names())
        for name in own_names:
            skill = own.get(name)
            if skill is not None and skill.disable_model_invocation:
                manual.add(name)
        persona = self._persona_skill_index(session_id, agent)
        for name, skill in persona.items():
            if name not in own_names and skill.disable_model_invocation:
                manual.add(name)
        taken = own_names | set(persona)
        for name, ext in self._external_skill_index().items():
            if name in taken:
                continue
            if ext.disable_model_invocation or self.skill_sources.invocation(name) != SKILL_AUTO:
                manual.add(name)
        return manual

    def skill_invocation_state(
        self,
        session_id: str,
        workspace: Optional[str | Path] = None,
        agent: Optional[str] = None,
    ) -> tuple[set[str], set[str]]:
        """(manual skills, manual skills the user force-ran in this session) — what the
        engine needs to keep manual skills out of the catalog and gate load_skill."""
        return (
            self.manual_skill_names(session_id, workspace, agent),
            set(self._invoked_skills.get(session_id, set())),
        )

    def note_skill_invoked(self, session_id: str, name: str) -> None:
        """The user force-ran `name` (`/name` in the composer): from now on load_skill may
        serve it in this session even if it is manual-only."""
        self._invoked_skills.setdefault(session_id, set()).add(name)

    def session_skills_view(
        self, session_id: str, workspace: Optional[str] = None
    ) -> dict[str, Any]:
        """The rail payload: every in-scope, Settings-enabled skill with its mute state.
        Persona-carried skills (OPE-58) appear with scope "coworker" — mutable per session
        like any other, but owned by the persona bundle, not the Settings store."""
        disabled = self.skill_store.disabled_names()
        overrides = self.session_skills.get(session_id)
        manual = self.manual_skill_names(session_id, workspace or None)
        rows = [
            {
                "name": r["name"],
                "description": r["description"],
                "scope": r["scope"],
                "enabled": overrides.get(r["name"], True),
                "manual": r["name"] in manual,
            }
            for r in self.skill_store.rows(workspace or None)
            if r["name"] not in disabled
        ]
        seen = {r["name"] for r in rows}
        persona_dir, allow = self.persona_skill_scope(self._persona_of(session_id))
        if persona_dir is not None:
            for entry in SkillLoader([persona_dir]).catalog():
                name = entry["name"]
                if name in seen or name in disabled:
                    continue  # a global/project copy shadows the bundle's
                if allow is not None and name not in allow:
                    continue
                seen.add(name)
                rows.append(
                    {
                        "name": name,
                        "description": entry["description"],
                        "scope": "coworker",
                        "enabled": overrides.get(name, True),
                        "manual": name in manual,
                    }
                )
        # External skills (来源与升级 §1): lowest priority, so any copy above wins the name.
        # `manual` tells the composer popup these run only when picked.
        for ext in self.skill_sources.discover():
            if ext.name in seen or ext.name in disabled:
                continue
            rows.append(
                {
                    "name": ext.name,
                    "description": ext.description,
                    "scope": "external",
                    "source_id": ext.source_id,
                    "source_label": ext.source_label,
                    "enabled": overrides.get(ext.name, True),
                    "manual": ext.name in manual,
                }
            )
        return {"skills": rows}

    def _scratch_workspace_error(self, workspace: Any) -> Optional[dict[str, Any]]:
        """Refuse skill WRITES into a per-conversation scratch dir — a skill saved there is
        stranded in a throwaway folder. Backend chokepoint: guards every entry path (UI,
        REST, future import), not just the flows the GUI happens to gate."""
        if not workspace:
            return None
        if self.is_scratch_workspace(workspace):
            return {
                "ok": False,
                "error": (
                    "That folder is a temporary session space — skills saved there "
                    "would be lost. Save it globally or pick a real project."
                ),
            }
        return None

    def create_skill(self, body: dict[str, Any]) -> dict[str, Any]:
        blocked = self._scratch_workspace_error(body.get("workspace"))
        if blocked:
            return blocked
        try:
            created = self.skill_store.create(
                name=str(body.get("name", "")),
                description=str(body.get("description", "")),
                instructions=str(body.get("instructions", "")),
                scope=str(body.get("scope", "global") or "global"),
                workspace=body.get("workspace") or None,
            )
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "skill": created}

    def update_skill(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        workspace = body.get("workspace") or None
        external = self._external_only(name, workspace)
        if external is not None and (
            body.get("description") is not None or body.get("instructions") is not None
        ):
            return {
                "ok": False,
                "error": self._EXTERNAL_READ_ONLY.format(
                    name=name, source=external.source_label
                ),
            }
        if "invocation" in body:
            # Validate before anything is written, so a refused mode change never leaves
            # half the patch applied.
            mode = str(body.get("invocation") or "")
            if external is None:
                return {
                    "ok": False,
                    "error": "只有外部技能能切换调用方式；你自己的技能总是可以自动使用。",
                }
            if mode == SKILL_AUTO and external.disable_model_invocation:
                return {
                    "ok": False,
                    "error": (
                        f"技能 {name} 的作者设定它只能手动调用"
                        "（disable-model-invocation），不能改成自动。"
                    ),
                }
            try:
                self.skill_sources.set_invocation(name, mode)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        try:
            if "enabled" in body:
                self.skill_store.set_enabled(name, bool(body["enabled"]))
            if body.get("description") is not None or body.get("instructions") is not None:
                self.skill_store.update(
                    name,
                    description=body.get("description"),
                    instructions=body.get("instructions"),
                    workspace=body.get("workspace") or None,
                )
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def delete_skill(self, name: str, workspace: Optional[str] = None) -> dict[str, Any]:
        external = self._external_only(name, workspace)
        if external is not None:
            return {
                "ok": False,
                "error": self._EXTERNAL_READ_ONLY.format(name=name, source=external.source_label),
            }
        try:
            self.skill_store.delete(name, workspace or None)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def move_skill(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        external = self._external_only(name, body.get("workspace") or None)
        if external is not None:
            return {
                "ok": False,
                "error": self._EXTERNAL_READ_ONLY.format(name=name, source=external.source_label),
            }
        # Moving INTO project scope must not target a scratch dir (moving OUT is fine —
        # that's the rescue path for already-stranded skills).
        if str(body.get("scope", "")) == "project":
            blocked = self._scratch_workspace_error(body.get("workspace"))
            if blocked:
                return blocked
        try:
            moved = self.skill_store.move(
                name,
                to_scope=str(body.get("scope", "")),
                workspace=body.get("workspace") or None,
            )
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "skill": moved}

    def stage_skill_upload(self, data: bytes, filename: str = "") -> dict[str, Any]:
        try:
            preview = self.skill_store.stage_upload(data, filename)
        except (ValueError, OSError) as exc:
            # hygiene.ImportRefused subclasses ValueError; its message is written to be
            # shown verbatim (which limit, what the actual number was).
            return {"ok": False, "error": str(exc)}
        return {"ok": True, **preview}

    def stage_skill_folder(self, path: str) -> dict[str, Any]:
        """Import a skill straight from a local folder (desktop "import a folder"). Same
        staging → preview → confirm as an archive; the user never packages anything, so
        they cannot accidentally ship a __pycache__ or a .env."""
        try:
            preview = self.skill_store.stage_folder(path)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, **preview}

    def confirm_skill_upload(self, body: dict[str, Any]) -> dict[str, Any]:
        blocked = self._scratch_workspace_error(body.get("workspace"))
        if blocked:
            return blocked
        try:
            saved = self.skill_store.confirm_upload(
                str(body.get("token", "")),
                scope=str(body.get("scope", "global") or "global"),
                workspace=body.get("workspace") or None,
            )
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "skill": saved}

    def _memory_saved_notifier(self, session_id: str):
        """MEMORY-SPEC §5.1: push the memory_saved event that powers the GUI's save
        toast ("I'll remember that — … [Undo]"). Best-effort by design: `remember` may
        run with no socket attached (background runs) or off the loop thread — a lost
        toast never fails the save."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No loop on THIS thread is no longer the rare case: get_engine now builds on a
            # worker thread, so every WS session landed here and silently lost its toast
            # (audit 2026-09-13). The gateway's loop is the one to post to — set in
            # start_gateway, which create_app's lifespan awaits before any socket can
            # connect; it stays None for CLI/test use, which the guard below still covers.
            loop = self._loop

        def notify(item, previous=None) -> None:
            if loop is None or not loop.is_running():
                return
            payload = {
                "type": "memory_saved",
                "data": {
                    "id": item.id,
                    "scope": item.scope.value,
                    "summary": item.summary or "",
                    "content": item.content,
                    # Set when this was an EDIT of an existing memory: the surface says
                    # "I've updated what I remember" and Undo restores this text.
                    "previous": previous or "",
                },
            }
            try:
                asyncio.run_coroutine_threadsafe(
                    self.broadcast_session(session_id, payload), loop
                )
            except RuntimeError:
                pass

        return notify

    # -- project bindings (pass 20 / UX-044) -------------------------------------

    def project_menu(self, session_id: str, kind: str) -> dict[str, Any]:
        """The submenu payload: the session's derived project (pinned, labeled per
        the UX-044 rules) + named entries MRU-ordered. The GUI shows 5 and grows a
        filter at 6+; the full named list ships so the filter reaches everything."""
        record = self.session_store.load(session_id)
        ws = (record.workspace if record else None) or self.default_workspace
        derived_key = project_key(ws) if ws else None
        names = self.session_store.names()
        proj_store = self.session_store.projects()
        bound = ((record.bindings if record else {}) or {}).get(kind)
        named_list: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for proj in proj_store.list(include_archived=False):
            named_list.append({"name": proj.name, "key": proj.project_key})
            seen_keys.add(proj.project_key.lower())
        for n in names.list(kind):
            if str(n["key"]).lower() not in seen_keys:
                named_list.append({"name": n["name"], "key": n["key"]})
                seen_keys.add(str(n["key"]).lower())
        derived_info = None
        if derived_key:
            derived_info = {**project_label(derived_key), "key": derived_key}
            matched = proj_store.find_by_key(derived_key, include_archived=True)
            if matched is not None:
                derived_info["label"] = matched.name
        return {
            "kind": kind,
            "bound": bound,
            "derived": derived_info,
            "named": named_list,
        }

    def set_binding(
        self, session_id: str, kind: str, name: Optional[str]
    ) -> dict[str, Any]:
        """Bind (or unbind, name=None) a named project for this session. Takes
        effect at the next engine build — the running engine keeps the knowledge
        it started with (same doctrine as memory deletions)."""
        if kind not in ("memory", "board"):
            return {"ok": False, "error": f"unknown kind {kind!r}"}
        if self.is_running(session_id):
            return {"ok": False, "error": "wait for the current task to finish first"}
        if name and self.session_store.names().resolve(kind, name) is None:
            return {"ok": False, "error": f"no {kind} named {name!r}"}
        record = self.session_store.load(session_id)
        bindings = dict((record.bindings if record else {}) or {})
        if name:
            bindings[kind] = name
        else:
            bindings.pop(kind, None)
        if record is None:
            return {"ok": False, "error": "unknown session"}
        self.session_store.set_bindings(session_id, bindings)
        # Rebind applies from the next engine build; drop the cached engine so the
        # next turn rebuilds with the new key (messages persist via the record).
        self._engines.pop(session_id, None)
        return {"ok": True, "bindings": bindings}

    def name_current_project(
        self, session_id: str, kind: str, name: str
    ) -> dict[str, Any]:
        """Give the session's derived project a user name (UX-044 'Name current…')."""
        record = self.session_store.load(session_id)
        ws = (record.workspace if record else None) or self.default_workspace
        if not ws:
            return {"ok": False, "error": "session has no workspace"}
        try:
            key = project_key(ws)
            entry = self.session_store.names().name_current(kind, name, key)
            matched = self.session_store.projects().find_by_key(key, include_archived=True)
            if matched is not None:
                self.session_store.projects().update(matched.project_id, name=name)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, **entry}

    def list_memory(self) -> list[dict[str, Any]]:
        return [
            {
                "id": m.id,
                "scope": m.scope.value,
                "content": m.content,
                "summary": m.summary or "",
                "created_at": m.created_at or "",
            }
            for m in self.memory_store.list()
        ]

    def add_memory(
        self, content: str, scope: str = "workspace", workspace: Optional[str] = None
    ) -> dict[str, Any]:
        content = (content or "").strip()
        if not content:
            return {"ok": False, "error": "content required"}
        chosen = Scope(scope) if scope in _SCOPES else Scope.WORKSPACE
        ws = self.resolve_workspace(workspace) if chosen is Scope.WORKSPACE else None
        item = self.memory_store.add(content, scope=chosen, workspace=ws)
        return {"id": item.id, "scope": item.scope.value, "content": item.content}

    def update_memory(self, item_id: int, content: str) -> dict[str, Any]:
        """Edit-in-place from the memory screen (§5.3). The user rewrote the fact, so
        the stale one-line summary is cleared rather than left contradicting it."""
        content = (content or "").strip()
        if not content:
            return {"ok": False, "error": "content required"}
        item = self.memory_store.update(item_id, content, summary="")
        if item is None:
            return {"ok": False, "error": f"no memory with id {item_id}"}
        return {"ok": True, "id": item.id, "content": item.content}

    def delete_memory(self, item_id: int) -> dict[str, Any]:
        """Row delete on the memory screen — and the toast's Undo (§5.1)."""
        if self.memory_store.delete(item_id):
            return {"ok": True, "id": item_id}
        return {"ok": False, "error": f"no memory with id {item_id}"}

    def delete_all_memory(self) -> dict[str, Any]:
        return {"ok": True, "deleted": self.memory_store.delete_all()}

    def get_memory_settings(self) -> dict[str, Any]:
        return self.memory_settings.snapshot()

    def set_memory_settings(
        self, enabled: Optional[bool] = None, user_rules: Optional[str] = None
    ) -> dict[str, Any]:
        return self.memory_settings.set(enabled=enabled, user_rules=user_rules)


def _parse_inbox_json(s: str) -> dict[str, Any]:
    """Parse a structured Inbox resolution (directory/plan carry their reply as a JSON string)."""
    import json as _json

    try:
        v = _json.loads(s) if s else {}
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _epoch() -> float:
    import time

    return time.time()


# A Slack message ts looks like "1700000001.000001" (epoch seconds + microseconds). Other
# platforms use opaque/incrementing ids (e.g. a Telegram integer), so only parse the Slack shape.
_SLACK_TS_RE = re.compile(r"^\d+\.\d+$")


def _inbound_epoch(message_id: Optional[str]) -> float:
    """Best-effort epoch-seconds for a MessageSource: a Slack-style ts, else wall-clock now."""
    if message_id and _SLACK_TS_RE.match(str(message_id)):
        try:
            return float(message_id)
        except ValueError:
            pass
    return time.time()


def _last_assistant_text(messages: list[dict[str, Any]]) -> Optional[str]:
    for msg in reversed(messages or []):
        if msg.get("role") == "assistant" and msg.get("content"):
            return msg["content"]
    return None


# The trailing notice `kind`s that mean a turn did NOT complete normally — the exact set
# `TurnEngine._tail_is_retriable_error` (engine.py) treats as a failed tail; "interrupted",
# a user-requested stop, is handled on its own below. They are read straight off
# `role == "notice"` messages, the same persisted contract the GUI renders a session from
# (itemsFromMessages.ts). The turn's live events are gone by the time a manual run is
# finalized (they went to the WS, which never touches the automation TaskRun), so the
# messages are what is left to read; a scheduled run sees its events but reads the same
# messages, so both paths judge a turn alike. Never the engine's private `_cancel` flag.
_RUN_FAILED_NOTICE_KINDS = frozenset({"error", "turn_aborted", "truncated"})

# Notices that record something about the session, not how the turn ended — every
# `_append_notice` kind in coworker/ except the five the verdict is read from
# ("interrupted", "error", "turn_aborted", "truncated", "turn_truncated"). The first five come from
# the session's own handlers (connect, set_mode, set_model, add_root), so they can land
# AFTER the run's turn has ended and before the run is judged — EXCEPT `project_presence`
# (`add_root`), which is ALSO reachable from inside the turn loop: `add_root` is what the
# `directory_requester`/`inbox_directory_requester` tool approvers call when the agent's
# own `request_directory` call is granted mid-turn (app.py, manager.py), so the notice can
# land between that tool's call and its result instead of after the turn ends. Either way
# the walk still reads the verdict correctly, because it looks through the notice either
# to what came before it (after the turn) or to the tool result that follows it
# (mid-turn). Driven that way over the real WS — Stop, then the action, then the finalize
# call — in tests/test_automation.py: `mode_switch` (set_mode to plan), `project_presence`
# (add_root on a folder with project memory, after the turn ended) and `mcp_error` (the
# reconnect after a backend restart, with a server that fails to start). The mid-turn
# `project_presence` shape — `[..., assistant, project_presence, tool, assistant]` from a
# granted `request_directory` — was measured with a temporary pytest probe over the real
# WS (not an existing test). `model_switch` (set_model) and `mode_notice` (set_mode to
# Auto-Approve, or a connect in that mode) are read from app.py/engine.py, not driven
# here.
#
# The next three (`compacted`, `turn_retry`, `reviewer_paused`) are appended from inside
# the turn loop (engine.py), and the turn does not always go on past them: an
# answerless round's `turn_retry` can be the last thing before the token gate ends the
# turn, leaving `[user, turn_retry]` — the walk looks through it to what came before
# (see `_run_outcome_from_transcript`).
#
# `answer_superseded` comes from neither: `_note_superseded_answer` appends it from a
# durable resume (`_durable_resume_turn`), after `engine.resume()` has returned, to say an
# Inbox answer arrived once the conversation had moved past its prompt and was not
# applied. It says what became of an answer, not how a turn ended, and being written last
# it can land right after an `error` notice (the reason the retry guard looks through it,
# engine `_RETRY_TRANSPARENT_NOTICE_KINDS`). Measured: on the `[..., error,
# answer_superseded]` transcripts the two retry tests in
# tests/test_resume_answer_superseded.py build, this walk returned ("ok", None) before the
# kind was listed here — the unknown-kind default — instead of the error. Whether it can
# reach a run's own transcript before the run is judged is inferred from the code, not
# driven: a resume parks while its session is busy (`try_mark_running`), and the
# scheduled path holds `mark_running` from before its turn until after the verdict is
# saved, so only a manual run is open to it, in the gap between its turn's `mark_idle`
# (which starts parked resumes) and the GUI's finalize call.
# `test_every_notice_kind_is_classified` fails when a new kind is added without being
# placed here or among the four.
_BOOKKEEPING_NOTICE_KINDS = frozenset(
    {
        "model_switch",  # TurnEngine.switch_model: the session's model changed
        "mode_switch",  # app.py `set_mode`: the permission mode changed
        "mode_notice",  # app.py: the Auto-Approve explainer (connect or `set_mode`)
        "mcp_error",  # app.py connect: an MCP server failed to start
        "project_presence",  # SessionManager.add_root: the granted folder has memory
        "compacted",  # TurnEngine._loop: history compacted mid-turn
        "turn_retry",  # TurnEngine._announce_retry: a re-send is due (a gate may end it)
        "reviewer_paused",  # TurnEngine tool handling: auto-approve paused this turn
        "answer_superseded",  # durable resume: an Inbox answer came too late to apply
    }
)


def _run_outcome_from_transcript(
    messages: list[dict[str, Any]],
) -> tuple[str, Optional[str]]:
    """How a run's own turn actually ended, from its transcript: `(status,
    error_text)` with status in {"canceled", "error", "ok"}. Walks back from the tail
    like `TurnEngine._tail_is_retriable_error`, but transparent through every
    bookkeeping notice (`_BOOKKEEPING_NOTICE_KINDS`), not only `model_switch`: a notice
    appended after the turn ended — the user switching to plan mode after pressing
    Stop — must not turn `[..., interrupted, mode_switch]` into "ok". Decisive on the
    first other notice found: "interrupted" is "canceled", the failed kinds are "error",
    and `turn_truncated` (an answer arrived but may be cut short) or a kind this file
    does not know is "ok". When no deciding notice is found, the walk stops at the last
    real message, normally an assistant/tool one, i.e. the turn completed — EXCEPT when
    it is a `user` message and the transcript holds no `assistant` message at all: the
    turn ended without a single reply and without a notice saying how.

    An exception that escapes a WS turn does not leave that shape any more:
    `run_turn`'s outer `except Exception` (app.py) appends a `kind="error"` notice before
    `turn_done`, so a manual run's crash reaches this function as that notice and is
    judged "error" here — both a crash before the first reply and one after a tool round
    (tail `[..., tool, error notice]`); `test_manual_run_crash_over_ws_is_error` drives
    both through the real WS and the finalize endpoint. The no-reply branch is what is
    left for a turn that ended with no DECIDING notice; bookkeeping ones may still trail
    the prompt. Measured on both run paths: an answerless round is announced with
    `turn_retry`, the token gate then ends the turn before the re-send (TURN_END
    `max_tokens_exceeded`), and the transcript ends on `[user, turn_retry]`
    (`test_retry_then_token_gate_reaches_the_no_reply_branch`). Two more ways in:
    `run_turn` contains a failure of its `_append_notice` call and only logs it (read
    from app.py, not driven), and a caller driving `engine.run()` directly gets no
    DECIDING notice for the crash itself when an exception escapes it — pinned only for
    a crash before any reply, where the transcript ends on the plain `user` message with
    no notice of any kind before it
    (`test_manual_run_unhandled_crash_before_reply_is_error_not_ok`); an escape after an
    earlier `turn_retry` or `reviewer_paused` in that same turn would still leave that
    bookkeeping notice trailing the prompt, not driven here.

    A `user` tail by itself proves nothing: steering (`TurnEngine.queue_steering`) is
    appended as a `user` message after a reply or a tool round, and when the iteration
    gate trips right after that the turn ends normally (TURN_END
    `max_iterations_exceeded`) on `[user, assistant, tool, user]` — that is a completed
    turn. Steering is NOT what the user types in the app while a turn runs: the session
    WS answers that with `input_rejected` and appends nothing
    (`test_ws_allows_only_one_inflight_turn_per_session`, tests/test_server.py). Its one
    caller is `deliver_to_session`, which steers when the session is already running: a
    self-wake (`_resume_wake`), a connector delivery (`_dispatch_inbound`,
    `_route_mention`), or a team path such as `steer_worker`. The case closest to "the
    user typing mid-turn" is a message the user sends from a connected channel (a DM, a
    tag) while the session is busy (read from those callers, not driven).

    Looking for ANY assistant message is enough because the transcript passed in is a
    run's own session, created for that run, holding its first turn:
    `finalize_manual_run` runs at that turn's `turn_done`, and `_run_scheduled_task`
    judges its fresh engine right after its one turn.
    """
    messages = messages or []
    for message in reversed(messages):
        role = message.get("role")
        if role != "notice":
            if role == "user" and not any(m.get("role") == "assistant" for m in messages):
                return "error", "the turn ended before any reply"
            return "ok", None
        kind = message.get("kind")
        if kind in _BOOKKEEPING_NOTICE_KINDS:
            continue
        if kind == "interrupted":
            return "canceled", None
        if kind in _RUN_FAILED_NOTICE_KINDS:
            return "error", message.get("text") or None
        return "ok", None
    return "ok", None


def _recent_files(workspace: str, *, since: float, limit: int = 20) -> list[str]:
    """Files in the task workspace modified during the run — the run's artifacts.

    Built on the artifacts panel's own budgeted BFS walk (`_sweep_for_windows`), with its
    suffix filter turned off (`suffixes=None`): a run's artifacts are whatever it touched,
    not just documents/media, so a `.csv` or a `.py` it wrote must still show up here. This
    also means the walk now inherits that sweep's other behaviour — it skips
    `node_modules`/OS data dirs, junctions and dot-named entries, and is bounded by
    `_SWEEP_MAX_DEPTH` / `_SWEEP_MAX_ENTRIES` / `_SWEEP_TIME_BUDGET` — a deliberate,
    provable change from the old unbounded `root.rglob("*")` walk this replaces, which ran
    synchronously (no budget at all) inside the async scheduled/manual-run finalize paths.
    """
    root = Path(workspace)
    if not root.is_dir():
        return []
    found = _sweep_for_windows([root], [(since - 1, time.time())], suffixes=None)
    dated: list[tuple[float, Path]] = []
    for path in found:
        try:
            dated.append((path.stat().st_mtime, path))
        except OSError:
            continue
    dated.sort(key=lambda pair: pair[0], reverse=True)  # newest first
    out: list[str] = []
    for _mtime, path in dated[:limit]:
        try:
            out.append(str(path.relative_to(root)))
        except ValueError:
            continue
    return out


# What the scratch walk lists. Scratch belongs to the session, so a source file there is
# still something the agent made for this conversation.
_ARTIFACT_SUFFIXES = {
    ".md", ".markdown", ".html", ".htm", ".txt", ".json", ".csv", ".tsv",
    ".py", ".js", ".ts", ".tsx", ".css", ".png", ".jpg", ".jpeg", ".webp",
    ".gif", ".pdf", ".xlsx", ".xls", ".pptx", ".ppt", ".pptm", ".docx",
    ".doc", ".docm",
}
# What a NON-scratch root may contribute. The workspace is usually the user's own project:
# listing its `.py`/`.ts`/`.json` would make the panel a second file browser, so only
# documents and media count as something the session produced.
_SESSION_ARTIFACT_SUFFIXES = _ARTIFACT_SUFFIXES - {
    ".json", ".py", ".js", ".ts", ".tsx", ".css",
}
_SESSION_ARTIFACT_LIMIT = 40  # non-scratch entries, before the shared 80 cap

# `run_shell` names no output path, so a call is credited with everything written while it
# ran, ±2s for clock/stat granularity between the message timestamp and the file's mtime.
_SHELL_WINDOW_SLACK = 2.0
# Sweep budget. The panel refreshes after every turn and a workspace can be a monorepo, so
# the sweep is explicitly best-effort: whichever bound trips first ends it, and a partial
# answer beats a stalled panel.
_SWEEP_MAX_DEPTH = 6
_SWEEP_MAX_ENTRIES = 20_000
_SWEEP_TIME_BUDGET = 1.0


def _artifact_skip_dirs() -> set[str]:
    from ..tools.search import OS_DATA_DIRS

    return {"node_modules", "target", "dist", "__pycache__"} | OS_DATA_DIRS


def _artifact_walk_error(exc: OSError) -> None:
    """os.walk drops unreadable directories silently. Behaviour stays the same; the log
    line is so an empty panel can be told apart from a permission-denied subtree."""
    logger.debug(
        "artifact walk could not read %s: %s", getattr(exc, "filename", "?"), exc
    )


# `{"error": …` at the very start of a result that no longer parses — the shape every
# engine-side failure is serialised in, seen through a mid-JSON clip.
_ERROR_KEY_OPENING = re.compile(r'^\{\s*"error"\s*:')


def _tool_result_failed(message: dict[str, Any]) -> bool:
    """Whether a persisted tool result says the call failed. The engine serialises a raised
    tool as `{"error": ..., "error_type": ...}` and a refused one as `{"error": "tool call
    not executed", ...}`; anything else (a plain string, a dict without `error`) is a
    success. Callers still require the file to exist, so a misread only ever costs an entry
    that was going to be filtered anyway.

    A long result is clipped mid-JSON before it is stored (`engine._clip_tool_result`), so
    "won't parse" cannot mean "succeeded": an error object that opens with `{"error"` is
    read as a failure from its opening alone."""
    content = message.get("content")
    if not isinstance(content, str):
        return False
    text = content.strip()
    if not text.startswith("{"):
        return False
    try:
        data = json.loads(text)
    except ValueError:
        return bool(_ERROR_KEY_OPENING.match(text))
    return isinstance(data, dict) and bool(data.get("error"))


def _written_paths(
    messages: list[dict[str, Any]],
    results: dict[str, dict[str, Any]],
    workspace: Path,
) -> set[Path]:
    """Absolute paths the session's write tools created — the exact half of the answer.
    `provenance.created_paths` is the same extractor the reviewer uses, so a path that
    scopes and gates as a write is the path listed here.

    A call counts only once a result message says it SUCCEEDED. No result at all is not
    success: a call denied at the approval card, or one the process died on, leaves the
    same dangling assistant message — and its `path` argument may well name a file that
    already existed and belongs to the user. Crediting that would put someone else's
    document in the panel and let it be opened from there."""
    from ..provenance import created_paths, resolve
    from ..risk import WRITE_TOOLS

    out: set[Path] = set()
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            name = str(function.get("name") or "")
            if name not in WRITE_TOOLS:
                continue
            result = results.get(str(call.get("id")))
            if result is None or _tool_result_failed(result):
                continue
            raw = function.get("arguments")
            try:
                arguments = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                continue
            if not isinstance(arguments, dict):
                continue
            paths, origin = created_paths(name, arguments, result)
            if not origin:
                continue
            for path in paths:
                try:
                    out.add(Path(resolve(path, workspace)))
                except (OSError, ValueError):  # pragma: no cover - exotic path
                    continue
    return out


def _shell_windows(
    messages: list[dict[str, Any]], results: dict[str, dict[str, Any]]
) -> list[tuple[float, float]]:
    """One [start, end] per FINISHED `run_shell` call — the interval it was running in.

    Only finished calls count. A dangling call (no result message) is not "still running":
    the assistant message is appended and checkpointed before authorization, so a session
    abandoned at a `run_shell` approval card leaves one forever — and treating it as open
    would make every later refresh, days later, claim everything the user has since touched
    in their own workspace.

    The start is the result's `t0` (when the tool actually began), NOT the assistant
    message's `ts`: between the two sits however long the human spent at the approval card,
    and files edited during that wait are the user's, not the session's. A result with no
    `t0` is either a record written before that sidecar existed — which falls back to the
    widest interval the call could possibly have occupied, since `run_shell` cannot outlive
    `shell._MAX_TIMEOUT` — or a call that never ran at all, which is told apart by its error
    result and contributes nothing.
    """
    from ..risk import SHELL_TOOL
    from ..tools.shell import _MAX_TIMEOUT

    windows: list[tuple[float, float]] = []
    for message in messages:
        if message.get("role") != "assistant":
            continue
        asked = message.get("ts")
        for call in message.get("tool_calls") or []:
            if str((call.get("function") or {}).get("name") or "") != SHELL_TOOL:
                continue
            result = results.get(str(call.get("id")))
            finished = (result or {}).get("ts")
            if not isinstance(finished, (int, float)):
                continue  # never completed (or a record too old to place in time)
            started = (result or {}).get("t0")
            if not isinstance(started, (int, float)):
                if _tool_result_failed(result or {}):
                    # No `t0` AND an error result: the call never reached `_execute_sync`
                    # (denied at the card, interrupted, arguments that never parsed), so it
                    # wrote nothing. Without this it would take the fallback below, and a
                    # card left open for an hour before Deny would hand back a ten-minute
                    # window over the user's own edits. A call that really ran and then
                    # failed or timed out carries `t0`, so it still opens its real window.
                    continue
                floor = float(finished) - _MAX_TIMEOUT
                started = max(float(asked), floor) if isinstance(asked, (int, float)) else floor
            windows.append(
                (float(started) - _SHELL_WINDOW_SLACK, float(finished) + _SHELL_WINDOW_SLACK)
            )
    return windows


def _is_reparse_dir(entry: os.DirEntry) -> bool:
    """A directory entry that redirects elsewhere. `is_junction` is Windows' own answer and
    exists from 3.12; `is_symlink` covers the rest and the older interpreters."""
    try:
        if entry.is_symlink():
            return True
        is_junction = getattr(entry, "is_junction", None)
        return bool(is_junction()) if callable(is_junction) else False
    except OSError:  # pragma: no cover - a racing unlink
        return True


def _sweep_for_windows(
    roots: list[Path],
    windows: list[tuple[float, float]],
    *,
    suffixes: Optional[set[str]] = _SESSION_ARTIFACT_SUFFIXES,
) -> set[Path]:
    """Breadth-first, budgeted walk collecting files whose mtime lands in a window.
    Breadth-first on purpose: a script's output usually sits at or near the top of the
    workspace, so the shallow files are the ones found before a bound trips.

    `suffixes` filters by extension (default: the artifacts-panel document/media set);
    `None` disables the filter entirely — every file counts, matching what `_recent_files`'s
    old plain `Path.rglob("*")` walk did before it was rewritten on top of this one.
    Existing callers that don't pass `suffixes` see no behaviour change."""
    from collections import deque

    skip = _artifact_skip_dirs()
    deadline = time.monotonic() + _SWEEP_TIME_BUDGET
    budget = _SWEEP_MAX_ENTRIES
    queue: deque[tuple[Path, int]] = deque()
    seen: set[str] = set()
    for root in roots:
        key = os.path.normcase(str(root))
        if key not in seen:
            seen.add(key)
            queue.append((root, 0))
    found: set[Path] = set()
    visited = 0
    while queue:
        if visited >= budget or time.monotonic() > deadline:
            break
        directory, depth = queue.popleft()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    visited += 1
                    if visited >= budget or time.monotonic() > deadline:
                        break
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name in skip or depth >= _SWEEP_MAX_DEPTH:
                                continue
                            if _is_reparse_dir(entry):
                                # A junction/symlink is a door out of the root. Windows
                                # reports a junction as a plain directory, so walking it
                                # would collect paths that only look contained and that
                                # the viewer then refuses to open.
                                continue
                            key = os.path.normcase(entry.path)
                            if key not in seen:
                                seen.add(key)
                                queue.append((Path(entry.path), depth + 1))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        if (
                            suffixes is not None
                            and os.path.splitext(entry.name)[1].lower() not in suffixes
                        ):
                            continue
                        mtime = entry.stat().st_mtime
                    except OSError:
                        continue
                    if any(start <= mtime <= end for start, end in windows):
                        found.add(Path(entry.path))
        except OSError as exc:
            logger.debug("artifact sweep could not read %s: %s", directory, exc)
    return found


def _artifact_kind(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".md", ".markdown"}:
        return "markdown"
    if suffix in {".html", ".htm"}:
        return "html"
    if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return "image"
    if suffix == ".pdf":
        return "pdf"
    if suffix in {".xlsx", ".xls"}:
        return "sheet"
    if suffix in {".pptx", ".ppt", ".pptm", ".docx", ".doc", ".docm"}:
        return "office"
    if suffix in {".csv", ".tsv"}:
        return "csv"
    if suffix in {".py", ".js", ".ts", ".tsx", ".css", ".json"}:
        return "code"
    return "text"


def _redact(raw: dict[str, Any]) -> dict[str, Any]:
    """Copy of a server config safe to return over REST — env/header values masked."""
    out = dict(raw)
    for key in ("env", "headers"):
        if isinstance(out.get(key), dict):
            out[key] = {k: ("***" if v else v) for k, v in out[key].items()}
    return out


def _git_branch(path: Path) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=path,
            capture_output=True,
            text=True,
            # Git emits UTF-8; the locale default (GBK on zh-CN Windows) can't decode
            # every UTF-8 branch name and a strict failure nulls stdout entirely.
            encoding="utf-8",
            errors="replace",
            timeout=3,
            **procutil.popen_kwargs(),
        )
        branch = (result.stdout or "").strip()
        return branch or None
    except (OSError, subprocess.SubprocessError):
        return None
