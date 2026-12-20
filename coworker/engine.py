"""TurnEngine — the owned agent loop.

Async, but with blocking provider/tool calls wrapped in `asyncio.to_thread` so the loop
(and any UI consuming its events) stays responsive. One user turn spans many model↔tool
iterations until the model stops requesting tools, a rail trips, or it's interrupted.
When the model requests several tool calls in one turn, low-risk ones (reads, searches)
execute concurrently; writes/shell stay strictly ordered.

Approvals are handled out-of-band via an injected async `approver`: when the permission
engine says `needs_user`, the engine emits `PERMISSION_REQUIRED` and awaits the approver.
"""

from __future__ import annotations

import asyncio
import inspect
import functools
import hashlib
import json
import logging
import os
import random
import threading
import time
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

from . import compaction as _compaction
from . import guidance as _guidance
from . import plan_steps
from . import provenance
from . import review_facts
from . import session_facts
from . import toolchain as _toolchain
from .events import Event, EventType
from .observability.decision import DecisionPath
from .observability.engine_hooks import ToolRun, TurnRecording, set_tool_run
from .observability.recorder import short_hash as _short_hash
from .observability import stamps as _stamps
from .observability.canonical import short_hash as _args_hash, text_hash as _text_hash
from .observability.scopes import recorded_scanner as _recorded_scanner
from .observability.provider_view import tag as _tag_provider, view_for_engine
from .observability.ids import new_ulid

# §8.4 retry guard: the reviewer pauses for the rest of the turn after this many denials
# IN A ROW (2→5 + streak semantics, owner ruling 2026-08-24 — a cumulative 2 silently
# downgraded long agentic turns to hand-approval after one over-strict pair).
_REVIEWER_TRIP = 5
_REVIEWER_PAUSED_TEXT = (
    "Auto-approve is paused for the rest of this turn — the reviewer blocked "
    f"{_REVIEWER_TRIP} actions in a row, so approvals now come to you."
)
from .permissions import Mode, PermissionEngine
from .providers import AssistantTurn, ProviderClient, ToolCall
from .risk import RiskClass, classify as _classify_risk
from .providers.base import SYSTEM_CONTEXT_OPEN
from .providers.errors import (
    friendly_model_error,
    is_transient_model_error,
    retry_after_seconds,
)
from .providers.openai_provider import looks_like_unparsed_tool_call, strip_dangling_tool_tag
from .risk import RiskClass, classify
from .taskutil import spawn_retained
from .tools import ToolRegistry

logger = logging.getLogger("coworker.engine")

# Finish/stop reasons that mean "the model ran out of output budget". Every provider
# normalizes to the OpenAI vocabulary before the turn reaches here (anthropic/bedrock
# `max_tokens`, gemini `MAX_TOKENS`, responses `max_output_tokens` all map to "length"),
# so "length" is the value in practice; the raw spellings stay in the set as a guard for
# compat endpoints whose own value passes through unmapped.
_LENGTH_FINISH_REASONS = frozenset(
    {"length", "max_tokens", "max_output_tokens", "model_length"}
)
# Finish reasons that mean "something refused to let this through" — a safety filter, a
# guardrail, a recitation/blocklist hit. Every provider normalizes its own spelling to
# `content_filter` (anthropic `refusal`, bedrock `guardrail_intervened`/`content_filtered`,
# gemini `SAFETY`/`RECITATION`/…, responses `incomplete_details.reason`), because the
# engine has to tell this apart from a plain empty answer: one is worth re-running and the
# other returns the identical block however many times it is asked.
_FILTERED_FINISH_REASONS = frozenset({"content_filter", "content_filtered", "safety"})

# Why a turn ended with nothing to show, in the order the checks run. Server-authored
# English, persisted verbatim on the notice (like every other marker) and localized at
# display time from the structured `reason` — see surfaces/gui/src/modeNotice.ts.
_TURN_ABORTED_TEXT = {
    "no_finish": (
        "The model's response was cut off before it finished (no end-of-stream from the "
        "provider). Nothing was answered or done."
    ),
    "length": "The model hit its output length limit before producing an answer.",
    # Deliberately wider than "safety": the same class carries recitation and blocklist
    # hits, which are content policy but not safety.
    "filtered": "The provider blocked this response under its content policy.",
    "empty": "The model returned an empty response.",
}
# Same, for a turn that DID answer but was cut off part-way: the text is already on
# screen, so this is a warning appended after it, not a failure.
_TURN_TRUNCATED_TEXT = {
    "no_finish": (
        "The response may be incomplete: it was cut off before the provider signalled the "
        "end of the stream."
    ),
    "length": "The response may be incomplete: the model hit its output length limit.",
}
# OPE-171: a reply cut off at the output-token limit (finish_reason "length") that
# carries no tool call is not an answer — typically thinking consumed the whole budget
# and nothing else came back. The engine nudges the model to act instead of ending the
# turn as "completed" (or, with no text at all, aborting it), at most this many times in
# a row; then the turn ends as "truncated" so callers can tell "finished" from "gave up".
MAX_TRUNCATION_CONTINUATIONS = 2
TRUNCATION_NUDGE = (
    "Your previous reply hit the output-token limit before you took an action or "
    "finished. Do not repeat the long reasoning. Decide the next concrete step and "
    "call a tool now, or give the final answer briefly."
)
# What the provider sees in place of the cut-off reply: its partial thinking block has
# no signature (Anthropic rejects it on replay) and its content is empty or a fragment;
# the transcript keeps the original, the outbound view sends this.
TRUNCATION_STUB = "(reply cut off at the output-token limit before any action)"
# Notice kinds `retry()` will re-run. An aborted turn is exactly as retriable as a
# provider failure — nothing was answered and nothing was done; a turn that gave up
# after repeated cut-offs (`truncated`) likewise — a fresh attempt usually acts.
_RETRIABLE_NOTICE_KINDS = frozenset({"error", "turn_aborted", "truncated"})
# Notice kinds the retry guard looks THROUGH when it searches for that tail: bookkeeping
# written after a turn failed that says nothing about the failed turn itself.
# - `model_switch`: switching models and THEN retrying is the intended recovery path.
# - `answer_superseded` (manager `_note_superseded_answer`): an Inbox answer came in after
#   the conversation had moved past its prompt, so nothing ran for it. It is appended
#   whenever that answer arrives, which can be right after an error notice (the turn that
#   moved past the prompt failed, or the resume's own continuation did); counted as a
#   tail, it took the Retry away from that failure.
# The GUI's `retryAnchor` (Transcript.tsx) must agree, or the Retry button and this guard
# disagree about the same transcript: it looks through `retryTransparent` items, which
# `answerSupersededNotice` sets, and through `info` notices, which model switches are.
_RETRY_TRANSPARENT_NOTICE_KINDS = frozenset({"model_switch", "answer_superseded"})

# -- automatic retry of a model call that delivered nothing --------------------------
#
# A severed stream is not a decision the model made, it is a call that never landed, and
# making the user click Retry for it is making them do the machine's job. Bounded, and
# only for round-trips that delivered NOTHING: a turn with text in it is never re-run,
# because the user has already read that text and a second answer would duplicate it.
_MODEL_RETRIES_ENV = "OPENWORKER_MODEL_RETRIES"
_MODEL_RETRIES_DEFAULT = 2
# An attempt that ran this long before dying is expensive to repeat — the 2026-09-18
# incident thought for 232 seconds and then dropped, so the default budget would have
# spent twelve more minutes and three times the tokens to reach the same sentence. Past
# this mark one retry is all it gets.
_LONG_ATTEMPT_ENV = "OPENWORKER_MODEL_RETRY_LONG_ATTEMPT_SECONDS"
_LONG_ATTEMPT_DEFAULT = 90.0
_LONG_ATTEMPT_RETRIES = 1
# Waits before attempt 2 and attempt 3, in seconds, each ±_RETRY_JITTER. Long enough for a
# busy backend to drain, short enough that the user reads it as "retrying" and not a hang.
_RETRY_BACKOFF = (2.0, 6.0)
_RETRY_JITTER = 0.25
# A vendor's own Retry-After is honoured, but never past this: a five-minute hint would
# strand the user in front of a spinner with no way to tell it from a hang.
_RETRY_AFTER_CAP = 30.0
# Automatic retries allowed across the WHOLE user turn, every round together. Without it a
# tool-heavy turn could pay the per-call budget again on each of fifty rounds.
_TURN_RETRY_CAP = 4
# Which failures earn a re-run. "length" does not (the same prompt meets the same ceiling)
# and neither does "filtered" (a block is a decision, not an accident) — retrying either
# only spends the budget to arrive at the identical sentence.
_RETRIABLE_ABORT_REASONS = frozenset({"no_finish", "empty"})
# Per-reason ceilings ON TOP of the configured budget. A bare empty answer is the weakest
# evidence of a transport problem there is — it can just as easily be a model that had
# nothing to say — so it gets one courtesy re-run, not the full budget.
_REASON_RETRY_CAP = {"empty": 1}
# Server-authored English, persisted on the `turn_retry` marker and localized at display
# time from the structured reason/attempt/max (surfaces/gui/src/modeNotice.ts).
_TURN_RETRY_TEXT = {
    "no_finish": "The model's response was cut off; retrying ({attempt}/{max})…",
    "empty": "The model returned an empty response; retrying ({attempt}/{max})…",
    "transient": "The model call failed; retrying ({attempt}/{max})…",
}
# Appended to the give-up sentence so the user knows the machine already tried.
_TURN_ABORTED_RETRIED = " Automatic retry didn't help ({n} retries)."

# -- the first-chunk deadline --------------------------------------------------------
#
# A provider that ACCEPTS the request and then sends nothing is the one stall the bridge
# had no answer for: the Stop race below covers the user changing their mind, but nothing
# covered the user simply waiting. The agent loop deliberately passes no `timeout`, so
# each vendor SDK's own defaults are what ends such a call (`base.bounded_client` says as
# much: "the agent loop wants the SDK's own resilience"). What those defaults are
# was READ OFF THE SDKs installed in this repo's venv on 2026-09-22 — no live provider was
# stalled, and none of this comes from a production incident:
#
#   * OpenAI and Anthropic: `openai._constants.DEFAULT_TIMEOUT` and the anthropic
#     equivalent are both `Timeout(connect=5.0, read=600, write=600, pool=600)`, with
#     `DEFAULT_MAX_RETRIES = 2` and a timed-out request counted as retryable — by
#     different routes: openai's `_base_client.request` catches `timeout_exceptions()`
#     and retries while retries remain, anthropic's raises `APITimeoutError` and its
#     `_should_retry_exception` names that type as retryable. ~1800s worst case, by the
#     same multiplier `bounded_client` exists to defeat. (openai 3.3.1, anthropic 1.2.0.)
#   * Bedrock: `bedrock_provider._ensure_client` builds the boto3 client with no
#     `botocore.config.Config`, so botocore's default `read_timeout` — 60s, read off
#     `botocore.config.Config().read_timeout` — bounds each socket READ. That is not the
#     bound on the whole call, and the two halves of a `converse_stream` differ:
#     until the response comes back, the request sits in botocore's retry loop
#     (`endpoint.Endpoint._send_request`) and a read timeout there is retried — default
#     `retry_mode` is `legacy` (`args.ClientArgsCreator._compute_retry_mode`),
#     `_retry.json`'s `__default__.max_attempts` is 5, and `retryhandler.EXCEPTION_MAP`'s
#     `GENERAL_CONNECTION_ERROR` lists `ReadTimeoutError` — so up to ~5 × 60s, plus
#     backoff. Once it HAS come back, iterating `response["stream"]`
#     (`bedrock_provider.stream`, ~line 427) is outside that loop: for an event-stream
#     output botocore hands back the raw HTTP response and reads it lazily
#     (`endpoint.convert_to_response_dict`), so there 60s is the whole bound.
#     (botocore 1.43.75.)
#   * Gemini: `gemini_provider._ensure_client` sets `HttpOptions.timeout=600_000` (ms) on
#     the client it builds for its own API-key path, and `vertex_provider._family_client`
#     sets the same on the client it injects for `vertex:gemini/*` models. What reaches
#     the wire on both routes is one 600s scalar covering connect as well as
#     read/write/pool: `HttpOptions.timeout` becomes the per-request `timeout=`
#     (google-genai 2.19.0 `_api_client.py:1438`, `:1450`, `:1499`), while the
#     `httpx.Timeout(600.0, connect=10.0)` those two call sites also pass via
#     `client_args` is a client-level default these calls never consult — see the long
#     comment at `gemini_provider._ensure_client`. NOTE: this is a
#     resource-exhaustion backstop on the SOCKET, not a bound on this deadline or on the
#     turn — see `FirstChunkTimeout`'s docstring below for what it does and does not free.
#     (Corrects a claim this comment made before this branch, inherited from d57a665/
#     1234196, that Gemini's stream path had no read timeout anywhere in this tree.)
#
# So "eventually" ranges from Bedrock's 60s per socket read to OpenAI/Anthropic's ~1800s
# worst case to Gemini's 600s socket backstop — and until whichever of those fires, the
# turn shows a spinner and the server log shows nothing at all.
#
# This bounds the WAIT, not the resources. When it fires the producer thread is still
# parked in the provider's read and the socket is still open; both are let go only when
# that read finally returns on the numbers above (Gemini's 600s bound included — it frees
# the *socket*, not this deadline). Of the paths listed above, at the
# `_FIRST_CHUNK_TIMEOUT_DEFAULT` of 120s this deadline gets there first everywhere except
# one: a Bedrock call already stalled INSIDE its event stream, where the un-retried 60s
# read timeout is below 120s. Nothing in `coworker/providers/` shortens a stream's socket
# wait below these numbers — the only per-request timeout any provider sets is
# `anthropic_provider._nonstreaming_timeout`, and it is applied to `complete` only.
# The gain this deadline provides is exactly one thing: the user (and the automatic
# retry) stops waiting on a wedged call, instead of waiting out whichever of the
# per-provider figures above the SDK actually enforces.
_FIRST_CHUNK_TIMEOUT_ENV = "OPENWORKER_FIRST_CHUNK_TIMEOUT"
_FIRST_CHUNK_TIMEOUT_DEFAULT = 120.0
# Spellings that mean "no deadline at all" — for a self-hosted endpoint whose queue really
# can hold a request for many minutes before the first token.
_FIRST_CHUNK_TIMEOUT_OFF = frozenset({"off", "none", "never"})
# Logged when a first chunk DID arrive, but took more than this share of the deadline.
# Data for a later decision about a between-chunks deadline; it changes no behaviour.
_SLOW_FIRST_CHUNK_FRACTION = 0.5


# -- Stop that does not wait for the tool --------------------------------------------
#
# Stop cannot reach into a running tool thread: `asyncio.to_thread` has no cancellation
# and `task.cancel()` only frees the awaiter. Measured on this repo 2026-09-22 (scratchpad
# probes, since deleted) with a tool that sleeps 3s: pressing Stop ended the turn 2.695s
# later on the serial path and 2.693s later on the parallel path — i.e. after exactly the
# tool's remaining runtime. Where the discarded result is the entire loss (see
# `TurnEngine._abandonable`) the turn stops WAITING instead, and the thread finishes into
# a log line.
#
# `auto` (the default) abandons the classified-safe set, `all` abandons every tool, `none`
# restores the pre-2026-09-22 behaviour of always waiting. Anything else reads as `auto`.
#
# `all` means ALL: `write_file`, `replace_in_file`, `run_shell`, `send_message` and every
# connector write are abandoned too. Abandoning does not stop them — the thread runs on —
# so what `all` gives up is knowing what happened: the file is still written, the message
# is still sent, and the turn ends telling the model "tool result unavailable". Nothing in
# this file narrows it, and nothing should pick it on the user's behalf: it exists for
# someone who has decided that a Stop which returns immediately is worth that, and it is
# reached only by setting the variable by hand.
_ABANDON_ENV = "OPENWORKER_STOP_ABANDONS_TOOLS"
_ABANDON_MODES = frozenset({"auto", "all", "none"})
_ABANDON_DEFAULT = "auto"
# Read-only network tools. They classify EGRESS because the MODEL picks the destination
# and the URL/query can carry data off-machine — that is the permission gate's concern,
# not this one. Neither changes anything at the far end, so discarding the response loses
# the response and nothing else.
_ABANDONABLE_EGRESS_TOOLS = frozenset({"web_fetch", "web_search"})
# Tools that already stop themselves, and come back with a truthful result when they do.
# Abandoning one would win the race against its own stop path and replace that result with
# "unavailable". `explore` relays the parent's Stop into its child engine (tools/subagent.py
# + agent.py, landed 2026-09-19) and returns its partial report; MCP calls are cancelled by
# the hook in coworker/mcp/tools.py — those are matched by category, not by name.
# `run_shell` belongs to the same family (agent.py's standing `executor.interrupt_now`
# hook) but needs no entry here: it classifies EXEC and never reaches this set.
_SELF_INTERRUPTING_TOOLS = frozenset({"explore"})
# READ-classified tools that nevertheless change state outliving the turn. `RiskClass.READ`
# is a FALLBACK in risk.py — not in the by-name table and no `requires_approval` means READ
# — so it is not a proof of purity and the abandon set cannot be left to it alone. These
# were found by classifying every tool the `cowork` persona registers, deferred sets
# materialised (2026-09-22, scratchpad probe, since deleted):
#   load_skill       mounts the skill's own folder as a read-only root on the session's
#                    SHARED roots list (skills/base.py `_mount`), widening what the session
#                    may read — and unlike the other two it can genuinely be slow enough to
#                    be abandoned, because a catalog miss walks the disk
#                    (`loader.rescan(force=True)` plus `_bundled_files`).
#   shell_task_output  a DESTRUCTIVE read: `_BackgroundTask.read_new` returns the lines
#                    since the last call and advances the cursor past them
#                    (tools/shell.py), so abandoning does not merely discard the result —
#                    that slice of the background task's output is gone for good and no
#                    later call can fetch it. The one member for which discarding the
#                    result is demonstrably NOT the whole loss.
#   todo_write       rewrites the session's todo list.
#   spawn_agent / agent_send / agent_task_cancel
#                    start, steer or stop a background subagent: the child outlives the
#                    call, so an abandoned spawn would leave a running child whose task id
#                    the model never received. All three return in microseconds.
#   shell_task_kill  kills a background shell task.
#   browser_wait     )  both run through `_BrowserController.call`
#   browser_read_page)  (connectors/browser_automation.py), which is three separate
#                    problems at once. Its `_submit` is `self._executor.submit(fn).result()`
#                    on a module-level `ThreadPoolExecutor(max_workers=1)` shared by every
#                    session in the process, so an abandoned call keeps the ONE browser
#                    worker until it ends — the next turn's browser tools and the GUI's
#                    `GET /v1/browser/state` (app.py → `manager.browser_state` →
#                    `_BROWSER.state()`, which uses the same `_submit`) queue behind it.
#                    Its success path then calls `_refresh_page_state()` and
#                    `_touch(last_action=…, last_result="ok")`, i.e. writes the
#                    user-visible `_state` dict AFTER the stop, where the model cannot see
#                    it. And `browser_wait` has no cap on how long that lasts: only the
#                    no-`target` branch clamps to 30 s (`page.wait_for_timeout(max(1,
#                    min(ms, 30000)))`); with a `target` it is
#                    `_target_locator(page, target).wait_for(timeout=max(1, int(ms)))`,
#                    a timeout the MODEL chooses. These two were listed in 2497f66's
#                    "actual set" but not examined; read 2026-09-22.
# Everything else here is microseconds-to-milliseconds (`load_skill` on a cold catalog is
# the exception), so waiting it out costs Stop essentially nothing. The two browser tools
# are the case where the exclusion does cost Stop real time — and taking that cost is the
# point: a ten-minute `browser_wait(target=…)` is exactly the call that must not be left
# holding the shared worker with the turn already reported as over.
_SIDE_EFFECTING_READS = frozenset(
    {
        "load_skill",
        "shell_task_output",
        "todo_write",
        "spawn_agent",
        "agent_send",
        "agent_task_cancel",
        "shell_task_kill",
        "browser_wait",
        "browser_read_page",
    }
)
# Two whole CATEGORIES are the same case. They are matched by category rather than by
# name because their membership depends on which connectors are configured, so no name
# list read off one machine's registry would be right on another's:
#
#   meta       the on-demand tool loaders (`load_github_tools`, …). Each mutates
#              `ToolRegistry._tools` (tools/deferred.py `_load` → `register_all`), which
#              the loop reads unlocked every round trip in `registry.schemas()`; before
#              this change no tool thread could outlive its turn, so the two could not
#              overlap, and abandoning is precisely what would remove that guarantee.
#   connector  every connector read that calls a REMOTE API reaches it through a
#              credential path that WRITES.
#              The account-patterned ones (`outlook_search_messages`,
#              `outlook_list_events`, …) start at
#              `integration_tools._account_profile`, which calls
#              `cloud.ensure_fresh_connector_token` for a managed profile; the GitHub ones
#              start at `_github_call` → `_github_auth` → `cloud.github_installation_token`,
#              which fills the process-global `_GITHUB_TOKEN_CACHE` and, underneath it,
#              `fresh_access_token` → `_store_cloud_tokens`. Those land in `SecretStore`,
#              whose `put` is a read-modify-write of the whole secret FILE under an
#              INSTANCE lock (secrets.py). So an abandoned connector read can rotate a
#              refresh token on disk after the turn ended — state that outlives the turn
#              and that the model never sees, the `load_skill` shape again. The browser
#              tools above are in this category too, but for a different and sharper
#              reason (a local Playwright page, no credentials); they are named above as
#              well, so that reason and its test stay attached to the names even if the
#              category rule ever moves.
#              (Read 2026-09-22. Not observed in a running session: reading the code is
#              the whole evidence, which is enough to retire a claimed invariant but is
#              not a measurement.)
#
# The cost is real and is accepted: Stop now waits out a connector read, bounded by that
# path's own HTTP timeouts — 30 s in `integration_tools._request`, plus up to 20 s minting
# an installation token and 15 s refreshing the cloud session. Typical calls return in
# well under a second. The alternative was to keep them and stop claiming the invariant,
# which would leave the one thing this set exists to state no longer true of it.
_SIDE_EFFECTING_READ_CATEGORIES = frozenset({"meta", "connector"})
# Process-wide, because the thread pool they occupy is process-wide.
_abandoned_lock = threading.Lock()
_abandoned_live = 0
_abandoned_warned = False


def _abandon_mode() -> str:
    raw = (os.environ.get(_ABANDON_ENV) or "").strip().lower()
    return raw if raw in _ABANDON_MODES else _ABANDON_DEFAULT


def _abandoned_outcome(fut: "asyncio.Future") -> str:
    """One short phrase saying how an abandoned tool thread ended, for the log line and
    the audit record — never its result, which is thrown away unread.

    A tool that blows up after the stop does NOT surface here as an exception:
    `_execute_sync` catches every `Exception` and turns it into an `(error dict, "error")`
    outcome, so the phrase names the status and the `error_type` it carried. The raised
    branch is for what `_execute_sync` does not catch — a `BaseException` out of the
    thread.

    "cancelled" is the one answer that does not describe the thread at all: it means the
    loop was torn down under a task that was still pending, so the thread is very likely
    still running. `_abandon_tool_wait` therefore does not put this phrase in its log line
    on that path — it says so outright instead.
    """
    if fut.cancelled():
        return "cancelled"
    exc = fut.exception()
    if exc is not None:
        return f"raised {type(exc).__name__}: {exc}"
    try:
        result, status = fut.result()
    except Exception as unpack:  # pragma: no cover - `_execute_sync` always returns a pair
        return f"unreadable outcome: {type(unpack).__name__}"
    kind = result.get("error_type") if isinstance(result, dict) else None
    return f"status={status}" + (f", {kind}" if kind else "")


def _default_thread_pool_size() -> int:
    """How many threads `asyncio.to_thread` can use at once — CPython's default
    `ThreadPoolExecutor` sizing, which the loop's default executor takes. Only used to
    size the "too many abandoned threads" warning, so an inexact answer is harmless."""
    return min(32, (os.cpu_count() or 1) + 4)


def _model_retries() -> int:
    """How many times one dead model call is re-run automatically. Garbage falls back to
    the default; an explicit 0 IS honoured — unlike a timeout, "none" is a sane setting
    here, it just means "ask me". Clamped to the per-turn cap, because a budget bigger
    than the turn's total can never be spent and would only lie in the "(1/9)" counter."""
    raw = (os.environ.get(_MODEL_RETRIES_ENV) or "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return _MODEL_RETRIES_DEFAULT
        if value >= 0:
            return min(value, _TURN_RETRY_CAP)
    return _MODEL_RETRIES_DEFAULT


def _long_attempt_seconds() -> float:
    """How long a dying attempt has to run before it's only worth repeating once."""
    raw = (os.environ.get(_LONG_ATTEMPT_ENV) or "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return _LONG_ATTEMPT_DEFAULT
        if value > 0:
            return value
    return _LONG_ATTEMPT_DEFAULT


def _first_chunk_timeout() -> Optional[float]:
    """Seconds a stream may deliver nothing at all before it counts as wedged, or None
    for no deadline.

    Garbage, 0 and negatives fall back to the default — the same rule `_oneshot_timeout`
    uses (server/manager.py) and deliberately NOT the rule `_model_retries` uses: there,
    "0" is a meaningful answer ("ask me instead of retrying"), here "wait forever" is the
    failure this exists to prevent, so it has to be spelled out rather than fallen into.
    `off`/`none`/`never` (any case) is that explicit spelling.
    """
    raw = (os.environ.get(_FIRST_CHUNK_TIMEOUT_ENV) or "").strip()
    if not raw:
        return _FIRST_CHUNK_TIMEOUT_DEFAULT
    if raw.lower() in _FIRST_CHUNK_TIMEOUT_OFF:
        return None
    try:
        value = float(raw)
    except ValueError:
        return _FIRST_CHUNK_TIMEOUT_DEFAULT
    if value > 0:
        return value
    return _FIRST_CHUNK_TIMEOUT_DEFAULT


def _retry_delay(attempt: int, retry_after: Optional[float] = None) -> float:
    """Seconds to wait before the 1-based `attempt`. A vendor's own Retry-After wins over
    the schedule (it knows when its queue drains), capped; otherwise fixed backoff with a
    little jitter so several sessions recovering at once don't re-collide. A non-positive
    hint is NOT honoured — "retry immediately" against a backend that just refused us is
    how a bounded retry turns into a hot loop — so it falls back to the schedule too."""
    if retry_after is not None and retry_after > 0:
        return min(retry_after, _RETRY_AFTER_CAP)
    base = _RETRY_BACKOFF[min(attempt, len(_RETRY_BACKOFF)) - 1]
    return base * (1.0 + random.uniform(-_RETRY_JITTER, _RETRY_JITTER))


def _is_length_finish(finish_reason: Optional[str]) -> bool:
    return (finish_reason or "").strip().lower() in _LENGTH_FINISH_REASONS


def _is_filtered_finish(finish_reason: Optional[str]) -> bool:
    return (finish_reason or "").strip().lower() in _FILTERED_FINISH_REASONS


def _is_within(path: Any, root: Any) -> bool:
    try:
        Path(str(path)).resolve().relative_to(Path(str(root)).resolve())
        return True
    except (ValueError, OSError):
        return False


def _abort_reason(turn: AssistantTurn, *, trust_truncated: bool) -> str:
    """Why an answerless turn produced nothing — `_TURN_ABORTED_TEXT`'s key.

    The explicit signals win, most specific first: a block is a decision, a length limit
    names its own cause. `no_finish` comes last and is doubly gated — on `turn.truncated`
    (only a provider that can tell a severed stream from a clean one sets it, see
    providers/base.py) AND on `trust_truncated`, the engine's own observation that THIS
    model has actually been seen reporting a finish reason in this session. Without the
    second gate, a compat endpoint that never sends the field would have every one of its
    perfectly good replies accused of being cut short."""
    if _is_filtered_finish(turn.finish_reason):
        return "filtered"
    if _is_length_finish(turn.finish_reason):
        return "length"
    if turn.truncated and trust_truncated:
        return "no_finish"
    return "empty"


class ApprovalOutcome(str, Enum):
    ONCE = "once"
    ALWAYS_TOOL = "always_tool"
    ALWAYS_COMMAND = "always_command"
    ALWAYS_DOMAIN = "always_domain"
    # Session-wide grant for classifier-approved read-only shell commands (readonly.py).
    READONLY_SESSION = "readonly_session"
    DENY = "deny"


def _readonly_ok(arguments: dict, shell: Optional[str] = "bash") -> bool:
    command = str((arguments or {}).get("command", "") or "")
    if not command:
        return False
    from .readonly import is_readonly_command

    return is_readonly_command(command, shell=shell or "bash")


@dataclass
class PermissionRequest:
    tool_name: str
    arguments: dict[str, Any]
    metadata: Any
    reason: str
    tool_call_id: Optional[str] = None  # for durable resume (idempotent inbox item)


Approver = Callable[[PermissionRequest], Awaitable[ApprovalOutcome]]


async def _deny_all(_request: PermissionRequest) -> ApprovalOutcome:
    return ApprovalOutcome.DENY


class StreamBridgeError(RuntimeError):
    """The provider stream's thread bridge ended for a reason that isn't an answer.

    `_astream` raises it on exactly one outcome, and the wording is deliberate about which:
    the Stop wait WOKE — so the flag had been set — the queue delivered nothing, and by
    the time the bridge reads the flag back it is clear again. Nothing but `clear()` can do
    that, and only `run`/`retry`/`resume` call it, each as the first act of a turn. So this
    is what "a second turn was started on this engine while an older stream was still live"
    looks like from inside the bridge: the new turn wipes the Stop the user pressed, and the
    older stream is left holding a wake-up that no longer stands for anything. Not "never
    expected", then — expected precisely when the one-turn-per-engine claim leaks. The
    WebSocket receive loop claims the session before it schedules a turn, and every
    background turn (scheduled tasks, team delivery, self-wake, durable resume) has to
    claim it too; one of those was found not doing so on 2026-09-18/19.

    What it is NOT is the ordinary Stop, which leaves the flag set and returns quietly two
    lines above. And it exists at all so the bridge can never again end a stream QUIETLY
    for a reason it cannot name: a silent return there reaches the user as an assistant
    turn that simply came back empty, with nothing in the events or the log to say why
    (2026-09-18).

    Upstream it is handled as an ordinary provider failure — `_loop`'s `except Exception`
    around `_astream` reads it as neither a context overflow nor transient, so whatever text
    had already streamed is persisted, an `error` notice is appended (which keeps Retry on
    offer) and the turn ends on `EventType.ERROR` carrying `error_type="StreamBridgeError"`
    and this message as its text.
    """


class FirstChunkTimeout(TimeoutError):
    """The provider accepted the request and then sent nothing for `first_chunk_timeout`.

    Raised by `_astream` only while the stream is still empty. The clock starts when the
    producer thread gets its slot in the executor (not when `_astream` does, which would
    time the pool's own backlog) and stops at the first chunk of any kind, thinking text
    included. Nothing bounds the gaps BETWEEN chunks; a stream that has started and then
    stalls still hangs exactly as before.

    It subclasses `TimeoutError` on purpose, and that is the whole integration: the
    isinstance arm of `providers/errors.is_transient_model_error` matches `TimeoutError`,
    so the bounded automatic retry added in v0.6.5 picks this up with no change to the
    retry code, to the `turn_retry` reasons, or to the GUI's localized sentences — it
    arrives as an ordinary `reason="transient"` failure. (Verified by test, not assumed:
    `test_a_first_chunk_timeout_is_transient_to_the_retry_gate`.)

    What it is NOT is a resource bound. When it is raised the producer thread is still
    inside the provider's read and the socket is still open; both are released only when
    that read returns on the HTTP layer's own schedule (see `_FIRST_CHUNK_TIMEOUT_ENV`).
    So an engine that gives up here and retries can be holding two sockets, and a turn
    that fails here leaves one behind for as long as the vendor SDK takes — or, for a
    Gemini model, up to the 600s bound `HttpOptions.timeout=600_000` sets (NOT
    `client_args["timeout"]`, which google-genai 2.19.0 never consults for a real
    request — see the long comment at `gemini_provider._ensure_client` for why, verified
    there against the installed SDK with a MockTransport probe). That bound is set on
    TWO separate clients, both covering `stream()`: `gemini_provider._ensure_client`
    sets it on the client it builds itself for the plain `gemini/…` (API-key) route, and
    `vertex_provider._family_client` sets the identical bound on the client it injects
    for `vertex:gemini/…` models — a model routed the second way does NOT go through
    `_ensure_client`'s own client-building branch at all (that branch only runs when
    `self._client is None`), so before `vertex_provider` set this explicitly there was
    no such bound on that route; fixed together with this comment. Either way it is a
    resource-exhaustion backstop, not a turn-time limit tuned to this timeout, so a
    wedged Gemini stream still holds its socket and executor slot for up to 600s after
    this timeout gives up on it. It is also a single scalar covering connect as well as
    read/write/pool — there is no separate short connect timeout on this path, unlike
    the client-level default `client_args` sets (which a real request never uses).
    Gemini is not the only provider whose STREAM path has a read bound — openai and
    anthropic's SDKs default to `Timeout(read=600, …)` and bedrock's botocore client
    defaults to a 60s `read_timeout` per read (see the bullet list at
    `_FIRST_CHUNK_TIMEOUT_ENV` above, ~line 163, which this docstring does not re-derive)
    — of those four, Gemini is the only one where this repo sets the bound in its OWN
    code, because google-genai's default for an unconfigured client is unbounded
    (`timeout=None`) rather than a built-in figure like those three SDKs ship. The one
    per-request timeout any
    provider's code sets outside of this (`anthropic_provider._nonstreaming_timeout`) is
    applied to `complete` only and says so itself.

    And it is not only a socket. A parked producer also holds one worker of the loop's
    DEFAULT executor, which is what `asyncio.to_thread` uses too — so the same pool
    `_handle_tool_calls` and every `to_thread` under `server/` draw from, sized
    `min(32, cpu_count + 4)` (read off CPython 3.13's `ThreadPoolExecutor.__init__`,
    `BaseEventLoop.run_in_executor` and `asyncio.to_thread`). The automatic retry doubles
    that hold per wedged turn. Enough wedged turns at once would therefore starve thread
    work elsewhere in the process, not just this engine — that consequence is INFERRED
    from those three sources, not measured.

    One inherited behaviour, unchanged and worth knowing: `explore` builds a subagent
    TurnEngine of its own (tools/subagent.py), which picks this up along with its own
    `model_retries`. A wedged subagent call is therefore retried inside that engine first,
    and the parent turn waits for the whole of it. That is what every other transient
    failure already does there; this adds a new way in, not a new rule.
    """


def _wake(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(True)


class _StopSignal:
    """The turn's Stop flag: `asyncio.Event`'s surface without its event-loop binding.

    `asyncio.Event` binds itself to the first loop that awaits it and raises on every loop
    after that (`asyncio.mixins._LoopBoundMixin`). No production path drives one engine
    across two event loops today — `explore` builds a fresh subagent engine per call and
    runs it on exactly one event loop of its own (tools/subagent.py) — but staying
    loop-agnostic here is defensive: it's what keeps tests, the CLI, and any future code
    that reuses one engine across separate `asyncio.run` calls from ever landing on
    "bound to a different loop", and it lets `set()` be called safely from any thread —
    which matters because Stop is also set from threads that have no loop at all (the
    manager cancelling a team run, deleting a session). So the flag keeps its own
    registry of waiters, one per loop, instead of belonging to one of them. A Stop also
    travels from a thread running a DIFFERENT loop: the session's Stop is relayed into the
    `explore` subagent's engine, which waits on its own loop in a worker thread.

    Supports exactly what the engine uses: `set`, `clear`, `is_set`, and an awaitable
    `wait`. `is_set` is a plain attribute read, which is what makes it safe to poll from
    the producer thread.
    """

    def __init__(self) -> None:
        self._flag = False
        # Guards "check the flag, then register" against "set the flag, then take the
        # waiters", which is the only ordering that can drop a wake-up.
        self._lock = threading.Lock()
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future]] = []

    def is_set(self) -> bool:
        return self._flag

    def clear(self) -> None:
        self._flag = False

    def set(self) -> None:
        with self._lock:
            if self._flag:
                return
            self._flag = True
            waiters, self._waiters = self._waiters, []
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None  # called from a thread with no loop of its own
        # Resolved outside the lock: a waiter's own `finally` re-enters to deregister.
        for loop, future in waiters:
            if loop is running:
                # Same loop, same thread — resolve inline, exactly as `asyncio.Event.set()`
                # does, so a Stop doesn't arrive an event-loop turn later than it used to.
                _wake(future)
                continue
            try:
                loop.call_soon_threadsafe(_wake, future)
            except RuntimeError:
                pass  # that loop is closed; nobody is left there to wake

    async def wait(self) -> bool:
        if self._flag:
            return True
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        with self._lock:
            if self._flag:  # set() landed between the read above and the lock
                return True
            self._waiters.append((loop, future))
        try:
            return await future
        finally:
            # Cancelled, failed or woken, the registration goes: the bridge starts a fresh
            # wait for every chunk, so a waiter that outlived its own task would pile up
            # for the length of the answer.
            with self._lock:
                for index, (_loop, registered) in enumerate(self._waiters):
                    if registered is future:
                        del self._waiters[index]
                        break


# OPE-238: the approval origins that mean "ran without asking": auto-approve let the
# action through with no card. A card the user answered, a standing rule or trust the
# user set up, and the bypass modes are the user's own choice and are not listed. A
# read-only command the OPE-234 tier cleared ("readonly_tier") changes nothing: not listed.
_UNASKED_ORIGINS = frozenset({"gate_tier", "reviewer"})
# Every turn ends with exactly one of these; the summary goes just before it.
_TURN_ENDINGS = frozenset({EventType.TURN_END, EventType.INTERRUPTED, EventType.ERROR})


def _summarizes_turn(gen_fn: Callable[..., AsyncIterator[Event]]) -> Callable[..., AsyncIterator[Event]]:
    """Wrap a turn generator (run / retry / resume) so that, when any action ran without
    asking, one TURN_SUMMARY event lists them just before the turn ends.

    An index, not a copy: tool call id, tool name, origin, status and the reviewer's
    one-line reason. The arguments and results are already in the tool events and the
    audit log, which can be filtered by the same call id."""

    @functools.wraps(gen_fn)
    async def wrapper(self: "TurnEngine", *args: Any, **kwargs: Any) -> AsyncIterator[Event]:
        inner = gen_fn(self, *args, **kwargs)
        unasked: list[dict[str, Any]] = []
        try:
            async for event in inner:
                if event.type is EventType.TOOL_FINISHED:
                    origin = event.data.get("approval_origin")
                    if origin in _UNASKED_ORIGINS:
                        unasked.append(
                            {
                                "tool_call_id": str(event.data.get("tool_call_id") or ""),
                                "name": str(event.data.get("name") or ""),
                                "origin": origin,
                                # "change" or "read": only changes count as changes.
                                "effect": str(event.data.get("approval_effect") or "change"),
                                "status": str(event.data.get("status") or ""),
                                **(
                                    {"tier": str(event.data["approval_tier"])}
                                    if event.data.get("approval_tier")
                                    else {}
                                ),
                                **(
                                    {"note": str(event.data["approval_note"])}
                                    if event.data.get("approval_note")
                                    else {}
                                ),
                                **(
                                    {"exit_code": event.data["exit_code"]}
                                    if "exit_code" in event.data
                                    else {}
                                ),
                                **({"timed_out": True} if event.data.get("timed_out") else {}),
                                **({"background": True} if event.data.get("background") else {}),
                            }
                        )
                elif event.type in _TURN_ENDINGS and unasked:
                    yield Event(EventType.TURN_SUMMARY, _summary_payload(unasked))
                    unasked = []
                yield event
        finally:
            # A surface that stops reading mid-turn closes this wrapper; close the turn
            # itself too, at once, so its own cleanup runs as before.
            await inner.aclose()

    return wrapper




def _records_turn(kind: str) -> Callable[[Callable[..., AsyncIterator[Event]]], Callable[..., AsyncIterator[Event]]]:
    """Record a turn entry point (run / retry / resume) for observability (E1).

    `turn_started` goes out when the entry point emits TURN_START, `turn_ended` at its
    TURN_END, INTERRUPTED or ERROR, and, for the paths that end with none of these (a
    resume stopped mid-tools, a generator the surface abandoned), in the `finally`: then the
    status is `interrupted` if Stop was pressed, else `unknown`. The caller says who started
    the turn with `trigger=` (user, channel, schedule, team_wake; `unknown` if it does not
    say), and a team worker's caller who woke it with `woken_by=` (1.2). Format 1.3: the
    caller says why the turn started with `wake=` (`turn.wake`), an automation run's own
    turn with `automation=`, and a team member's `team=` (`stamp.team`); with no `wake=`, the
    reason follows the trigger (user, channel, schedule). While recording, UI events also
    carry `turn_id`, `ts_ms`, and a tool's `step_id`."""

    def deco(gen_fn: Callable[..., AsyncIterator[Event]]) -> Callable[..., AsyncIterator[Event]]:
        @functools.wraps(gen_fn)
        async def wrapper(self: "TurnEngine", *args: Any, trigger: str = "unknown",
                          woken_by: Optional[dict[str, Any]] = None, wake: Optional[dict[str, Any]] = None,
                          automation: Optional[dict[str, Any]] = None,
                          **kwargs: Any) -> AsyncIterator[Event]:
            inner = gen_fn(self, *args, **kwargs)
            obs = getattr(self, "_obs", None)
            if obs is None or not obs.enabled:
                try:
                    async for event in inner:
                        yield event
                finally:
                    await inner.aclose()
                return
            started = False
            try:
                async for event in inner:
                    if event.type is EventType.TURN_START and not started:
                        started = True
                        self._begin_recorded_turn(kind, trigger, woken_by, wake=wake,
                                                  automation=automation)
                    if started and obs.in_turn:
                        self._observe_event(event)
                    yield event
            finally:
                await inner.aclose()
                if started:
                    self._end_recorded_turn("interrupted" if self._cancel.is_set() else "unknown")

        return wrapper

    return deco


# `_wait_tool` kind by tool (observability §5.4); any other wait is an approval card.
_WAIT_KINDS = {
    "ask_user": "question",
    "propose_plan": "plan",
    "propose_team": "team",
    "propose_work_items": "items",
    "request_connector": "connector",
    "grant_connector": "connector",
    "request_tool": "tool_install",
    "request_directory": "directory",
}


def _result_sha256(result: Any) -> Optional[str]:
    """SHA-256 of a tool's raw result, as the bytes `result_bytes` counts (1.3)."""
    try:
        data = (result.encode("utf-8") if isinstance(result, str)
                else json.dumps(result, default=str, ensure_ascii=False).encode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    return hashlib.sha256(data).hexdigest()


def _accepts_view(reviewer: Any) -> bool:
    """Whether this reviewer's `review` takes the provider view for its check (E23)."""
    try:
        import inspect

        return "view" in inspect.signature(reviewer.review).parameters
    except (TypeError, ValueError):
        return False


def _verdict_matches(result: str, approved: bool) -> bool:
    """A shadow check matched you when it would have allowed what you approved, or denied
    what you denied; an unsure never matches."""
    return (result == "allow" and approved) or (result == "deny" and not approved)


def _reviewer_skip(engine: "TurnEngine", decision: Any) -> str:
    """Why the auto-approver was not consulted on a call that needed a person (§8.2)."""
    if decision.human_only:
        return "skipped_human_only"
    if engine.reviewer is not None and engine._reviewer_denials >= _REVIEWER_TRIP:
        return "skipped_paused"
    try:
        attended = bool(engine.is_attended and engine.is_attended())
    except Exception:  # noqa: BLE001
        attended = False
    if engine.reviewer is not None and getattr(engine.permissions.mode, "value", None) == "auto-approve" and not attended:
        return "skipped_unattended"
    return "skipped_off"


def _wait_outcome(result: Any, interrupted: Any, kind: str, *, stopped: bool) -> str:
    """A wait step's `outcome`: approved, denied, answered or interrupted (§5.4). An approval
    card's "interrupted" value is the same DENY a person can click, so Stop is told apart by
    whether it was pressed."""
    if result is interrupted and stopped:
        return "interrupted"
    if isinstance(result, ApprovalOutcome):
        if result is ApprovalOutcome.DENY:
            return "denied"
        return "approved"
    if isinstance(result, dict):
        if result.get("error") == "interrupted by user":
            return "interrupted"
        if kind == "question":
            return "answered" if result.get("answer") or result.get("answers") else "denied"
        ok = result.get("approved") or result.get("granted") or result.get("installed")
        return "approved" if ok else "denied"
    return "answered" if result else "denied"


def _action_failed(action: dict[str, Any]) -> bool:
    """A listed action that changed nothing: the call errored, the command exited
    non-zero, or it timed out. A background start is neither done nor failed."""
    if action.get("status") != "ok":
        return True
    if action.get("timed_out"):
        return True
    code = action.get("exit_code")
    return isinstance(code, int) and code != 0


def _summary_payload(actions: list[dict[str, Any]]) -> dict[str, Any]:
    """`count` is what the header says: changes that ran without asking and worked.
    Failed attempts and read-only actions are listed, and counted apart, so the
    number means "things that changed state and that you did not approve"."""
    changes = [a for a in actions if a.get("effect") != "read"]
    failed = [a for a in changes if _action_failed(a)]
    reads = [a for a in actions if a.get("effect") == "read"]
    return {
        "count": len(changes) - len(failed),
        "failed": len(failed),
        "reads": len(reads),
        "actions": actions,
    }


def _args_fit(spec: Any, arguments: Any) -> bool:
    """Whether the arguments fit the tool's own parameters: no name it lacks, no required
    one missing. True when that cannot be told (no function, or one taking anything)."""
    func = getattr(spec, "func", None)
    if func is None or not isinstance(arguments, dict):
        return True
    try:
        inspect.signature(func).bind(**arguments)
    except TypeError:
        return False
    except ValueError:  # no signature to read
        return True
    return True


class TurnEngine:
    def __init__(
        self,
        *,
        provider: ProviderClient,
        registry: ToolRegistry,
        permissions: PermissionEngine,
        model: str,
        instructions: Optional[str] = None,
        approver: Optional[Approver] = None,
        max_iterations: int = 12,
        # Second gate on a runaway turn, in the unit the bill is actually denominated in.
        # `max_iterations` counts ROUNDS: it cannot tell a turn that read four small files
        # from one that read four 40k-line logs, so it stops the cheap turn and the
        # expensive one at the same place. 0 disables. See `_loop`.
        max_turn_tokens: int = 0,
        model_settings: Optional[dict[str, Any]] = None,
        messages: Optional[list[dict[str, Any]]] = None,
        audit_sink: Optional[Callable[[dict[str, Any]], None]] = None,
        context_provider: Optional[Callable[[], str]] = None,
        directory_requester: Optional[
            Callable[[dict[str, Any]], "Awaitable[dict[str, Any]]"]
        ] = None,
        plan_approver: Optional[
            Callable[[dict[str, Any]], "Awaitable[dict[str, Any]]"]
        ] = None,
        question_asker: Optional[
            Callable[[dict[str, Any]], "Awaitable[dict[str, Any]]"]
        ] = None,
        tool_requester: Optional[
            Callable[[dict[str, Any]], "Awaitable[dict[str, Any]]"]
        ] = None,
        team_approver: Optional[
            Callable[[dict[str, Any]], "Awaitable[dict[str, Any]]"]
        ] = None,
        items_approver: Optional[
            Callable[[dict[str, Any]], "Awaitable[dict[str, Any]]"]
        ] = None,
        # Called (thread-safe, best-effort) when the user stops the turn — e.g. the
        # executor's kill for a running shell command.
        interrupt_hooks: Optional[list[Callable[[], None]]] = None,
        # OPE-186 change 3: where each compaction writes the verbatim transcript of the
        # compacted turns (None = nowhere; the compacted block then names no file). Named
        # as upstream names it — there the same folder also holds bounded tool results,
        # which this fork does not port (it keeps `_clip_tool_result`).
        tool_result_spill_dir: Optional[Path] = None,
    ) -> None:
        self.provider = provider
        self.registry = registry
        self.permissions = permissions
        self.model = model
        self.approver = approver or _deny_all
        self._tool_result_spill_dir = (
            Path(tool_result_spill_dir) if tool_result_spill_dir is not None else None
        )
        self.max_iterations = max_iterations
        self.max_turn_tokens = max_turn_tokens
        self.model_settings = dict(model_settings or {})
        self.messages: list[dict[str, Any]] = list(messages or [])
        self.audit_sink = audit_sink
        # Returns an ephemeral `<system-context>` block appended as an INDEPENDENT trailing
        # user message at send-time only (never persisted). We can't reliably inject system
        # messages mid-thread across providers, so dynamic per-turn context (e.g. the live
        # directory list) rides as its own tail message rather than being glued onto the
        # latest user turn — gluing it on would change that message's bytes every turn and
        # invalidate provider-side prompt caching of the conversation prefix. Returns "" when
        # there's nothing to add.
        self.context_provider = context_provider
        # Handles the `request_directory` tool: emits a DIRECTORY_REQUESTED prompt, waits for the
        # user to grant/decline a folder out-of-band, applies the grant to this live session, and
        # returns the outcome. None on surfaces that can't prompt (the tool then no-ops).
        self.directory_requester = directory_requester
        # Handles the `request_tool` tool: emits TOOL_REQUESTED, waits for the user to install
        # the pinned build or decline. None on surfaces that can't prompt (the tool then
        # no-ops, and the agent is told so it can fall back openly rather than skip silently).
        self.tool_requester = tool_requester
        # Handles the `propose_plan` tool: emits PLAN_PROPOSED, waits for the user's decision.
        # An approving result flips the live PermissionEngine out of plan mode (same session,
        # context kept). None on surfaces that can't prompt (the tool then no-ops).
        self.plan_approver = plan_approver
        # Handles the `propose_team` tool (the staffing gate): emits TEAM_PROPOSED, waits
        # for the user's decision; approval pre-spawns the worker sessions and the result
        # carries the roster (actor ids). None on surfaces that can't prompt.
        self.team_approver = team_approver
        # Handles `propose_work_items` (the decomposition gate): emits ITEMS_PROPOSED,
        # waits; approval creates the items on the board. Mode-independent by design —
        # unlike propose_plan it carries no permission-mode semantics: propose_plan is
        # an IMPLEMENTATION plan (steps/files, plan-mode exit); this is a team
        # decomposition onto the board.
        self.items_approver = items_approver
        # Handles the `ask_user` tool: turns a question into an Inbox item and waits for the answer
        # (answerable inline in a live session or from the Inbox when unattended). None on surfaces
        # that can't ask (the tool then no-ops).
        self.question_asker = question_asker
        # Auto-compaction (OPE-27) — set post-construction by the surface/manager so the
        # constructor footprint stays put. `compaction_settings` is a live getter (Settings
        # changes apply without a rebuild); `is_attended` gates the failure prompt (None →
        # treat as unattended: never park a background run on internal bookkeeping).
        self.compaction_state: Optional[_compaction.CompactionState] = None
        self.compaction_settings: Optional[Callable[[], dict[str, Any]]] = None
        # The live-catalog context window for a model id (custom/relay/OpenAI-compatible
        # endpoints the static matrix doesn't carry) — injected by the manager so the
        # compaction trigger is driven by the model's own metadata, not the 128k fallback.
        self.catalog_context_window: Optional[Callable[[str], Optional[int]]] = None
        # Same idea for image input: what the endpoint's /models row declares (None = it
        # said nothing). Consulted by `_model_capabilities` for models the matrix lacks.
        self.catalog_vision: Optional[Callable[[str], Optional[bool]]] = None
        self.is_attended: Optional[Callable[[], bool]] = None
        # 开工前核对 (coworker/guidance.py) — both set post-construction by the manager, same
        # as compaction. `guidance_config` is a live getter ({enabled, model, timeout,
        # recommend, installed_skills}; Settings changes apply without a rebuild);
        # `guidance_context` returns the prompt-side knowledge the diagnosis reads
        # (memories, user rules, roots, skills catalog). Either None ⇒ no pre-flight.
        self.guidance_config: Optional[Callable[[], dict[str, Any]]] = None
        self.guidance_context: Optional[Callable[[], dict[str, Any]]] = None
        # Session facts (spec Part 0 / §2.4) — the known world frozen at session start, plus
        # the per-turn ingestion record. Set post-construction by the surface, same as
        # compaction above, so the constructor footprint stays put. None ⇒ nothing recorded
        # and behaviour is byte-identical; NOTHING consumes it in v1 either way.
        self.session_facts: Optional[session_facts.SessionFacts] = None
        # Auto-Approve reviewer (spec Part 8). Set post-construction; None ⇒ Mode.AUTO_APPROVE
        # behaves exactly like INTERACTIVE. Consulted only on decisions the gate marked
        # needs_user, only in AUTO_APPROVE mode, only when the session is attended (an
        # unset is_attended counts as NOT attended here — automations never set it), and
        # only until _REVIEWER_TRIP denials IN A ROW (§8.4 retry guard). Consecutive, not
        # cumulative: an allow/unsure verdict or an ask_user answer resets the streak —
        # the owner-hit 2026-08-24 was a 2-denial cumulative trip silently downgrading a
        # long agentic turn to hand-approval for everything after one over-strict pair.
        self.reviewer: Optional[Any] = None
        self._reviewer_denials = 0
        self._reviewer_verdicts: dict[str, Any] = {}
        # (c) How each consequential call got cleared, keyed by tool_call id:
        # {"origin": "reviewer"|"bypass"|"user", "note": <reviewer reasoning>, "grant":
        # <user outcome>}. Consumed by _record_result into the TOOL_FINISHED event AND
        # into the tool message's `_display` sidecar, so the quiet provenance chips
        # survive reload (owner ruling 2026-08-24) — display-only, never provider-visible.
        self._approval_origins: dict[str, dict[str, str]] = {}
        # Per-call override for the denied-tool-result text, keyed by tool_call id. An
        # approver that resolves a request itself (a background subagent's expired
        # approval wait) sets this before returning DENY, so the model reads WHY
        # instead of the generic "denied by user".
        self._deny_notes: dict[str, str] = {}
        # When each call actually STARTED running, keyed by tool_call id — not when the
        # model asked for it. The assistant message is appended (and checkpointed) before
        # authorization, so its `ts` can precede execution by however long the human took
        # at the approval card. Consumed by `_record_result` into the result message's `t0`
        # sidecar, which is what tells the Artifacts panel which files a shell command
        # could plausibly have written (SessionManager._shell_windows).
        self._tool_started_at: dict[str, float] = {}
        # OPE-232: set once a shell command has been cleared in the batch being authorized.
        # The batch runs only after every call is cleared, and the shell persists, so a
        # later command's folder is unknown from then on (see `current_shell_cwd`).
        self._shell_cleared_in_batch = False
        # OPE-237 (flag `auto_approve_plan_approval`): in auto-approve, `propose_plan` takes
        # a list of steps, and the steps the user approved are evidence for exactly those
        # actions until the request ends (cleared with the run grants in `run`).
        self.plan_approval: bool = False
        self._approved_plan: list[plan_steps.PlanStep] = []
        # Shadow evaluation (spec Part 6 step 3): when True and a reviewer is attached, the
        # reviewer records what it WOULD have decided on each approval card while the human
        # still decides. Fire-and-forget — the card is never delayed, no decision is ever
        # touched, and the verdict lands in the audit log (stage="reviewer_shadow", joined
        # to the human's approval_resolved row by call_id).
        self.reviewer_shadow = False
        self._shadow_tasks: set[asyncio.Task] = set()
        # One-shot "Allow anyway" grants (§8.4): minted ONLY by a human clicking the deny
        # card, keyed on the exact tool + canonical arguments, consumed on first match. A
        # re-proposal with even slightly different arguments does not match and goes back
        # through the reviewer/card — deliberately narrow, deliberately not standing.
        self._allow_anyway: set[tuple[str, str]] = set()
        # ask_user answers for the reviewer's history (§8.2 — the missing third of the
        # reply-tag feature: render_history prints the tag and the §8.3 instructions say to
        # weigh it lower; this is the extractor that finally delivers the data). Captured at
        # the moment the asker returns — the one point where the engine KNOWS the text came
        # from the human, whichever authenticated surface answered (inline card, Inbox, or a
        # bound channel; the same trust approval clicks already carry). ANSWERS ONLY, never
        # the agent's question: agent-authored text stays out of the judge's view — showing
        # the question too is step 2, evidence-gated on shadow data. Each entry is
        # (anchor, text) where anchor = how many user messages existed at capture, so the
        # merge in `_user_history` stays chronological. Runtime-only on purpose: a restart
        # costs the reviewer context (more cards), never correctness.
        self._ask_replies: list[tuple[int, str, str]] = []  # (anchor, answer, question)
        # Extra user-facing fields for a tool's approval card, merged into the
        # PERMISSION_REQUIRED payload — e.g. web_search's live provider name, so the card
        # can say where queries actually go (§1.9). Set post-construction by the surface
        # (the engine itself knows nothing about providers); None ⇒ no extras. Called at
        # card time, not session start, so a mid-session Settings change shows through.
        self.approval_extras: Optional[
            Callable[[str, dict[str, Any]], dict[str, Any]]
        ] = None
        # What the agent itself created this session (OPE-114 §1). The reviewer never sees
        # file contents, so `python scripts/setup.py` is unjudgeable from its text — but the
        # engine knows whether it wrote or downloaded that file moments ago, and says so on
        # the card and in the reviewer's request. Runtime-only, like `_ask_replies`: a
        # restart costs context (more cards), never correctness.
        self._agent_files = provenance.SessionFiles(permissions.workspace_root)
        # The inert-writes tier (OPE-233) may rewrite a file the agent itself wrote: only
        # the agent's own bytes are lost. An injected lookup (tests) is left alone.
        if getattr(permissions, "agent_wrote", None) is None:
            permissions.agent_wrote = self._agent_files.wrote
        # OPE-235: what each shell command is about to bring in from outside, keyed by tool
        # call id from just before it runs until its result is recorded.
        self._intake_plans: dict[str, Any] = {}
        # The secrets floor (OPE-236) asks the same record whether the agent put a
        # secret-looking value into a file it is now sending.
        if getattr(permissions, "agent_file_has_secret", None) is None:
            permissions.agent_file_has_secret = self._agent_files.carries_secret
        # Round-2 F-5: an upload the user approved as a plan step is a granted destination.
        if getattr(permissions, "approved_plan_step", None) is None:
            permissions.approved_plan_step = self._is_approved_plan_step
        # Completed tool calls so far, so a fact can say how many steps back the write was.
        self._step = 0
        self._last_context_tokens: Optional[int] = None
        self.audit_context: dict[str, Any] = {}
        # Observability (E1): the turn and step events this engine sends to its recorder.
        # Off until a recorder is set (`engine.recorder = ...`), like the other surface hooks.
        self._obs = TurnRecording(None, lambda: str(self.audit_context.get("session_id") or ""))
        # The engine's own tagged view of its provider (observability E2, §3.3): every call
        # it makes is recorded as a model step of the current turn, purpose `main`.
        self.provider = view_for_engine(self.provider, self._obs)
        self._call_index: dict[str, int] = {}
        # Each proposed call's arguments, for the 1.2 tool fields of calls that never ran.
        self._call_args: dict[str, Any] = {}
        # Who answered a waiting call's card (observability §5.4): set by the server, which
        # reads it from the Inbox.
        self.resolver_of: Optional[Callable[[str], str]] = None
        # Each tool call's decision path, built in `_authorize`, attached to its tool step
        # (observability E4, §8.3); and where its card was shown.
        self._decisions: dict[str, DecisionPath] = {}
        self._card_where: dict[str, str] = {}
        # Auto-approver check steps by tool call (E12), and shadow checks waiting to be
        # compared with your answer: call id -> (step id, verdict or None).
        self._review_steps: dict[str, str] = {}
        self._turn_end_tasks: set[asyncio.Task] = set()
        # The coworker fingerprint and the session-start context facts, set by the session
        # build (observability E16, E5); and this turn's context block, to spot a change.
        self.persona_fp: Optional[str] = None
        # 1.3: which coworker ran (E25a) and the scan areas its manifest promises (E17c).
        self.persona_id: Optional[str] = None
        self.persona_coverage: list[str] = []
        self.context_facts: dict[str, Any] = {}
        self._last_context_block = ""
        self._turn_context_hash: Optional[str] = None
        self._context_turn: Optional[str] = None
        self._stamp_seen: dict[str, Any] = {}
        self._shadow_checks: dict[str, tuple[Optional[str], Any]] = {}
        self._user_answers: dict[str, bool] = {}
        if instructions and not (
            self.messages and self.messages[0].get("role") == "system"
        ):
            self._add_message({"role": "system", "content": instructions}, at=0)
        self._cancel = _StopSignal()
        # Whether the latest assistant turn hit the output-token limit — decides which
        # diagnosis a mangled (unparseable-args) tool call gets answered with.
        self._turn_truncated = False
        # Consecutive length-truncated, action-free replies nudged this turn (OPE-171).
        self._continuations = 0
        # Automatic retry of a model call that delivered nothing. `retry_sleep` is the
        # seam tests replace so a backoff never really waits; the default IS a wait on the
        # cancel event, which is what makes Stop bite DURING the pause and not after it.
        # `clock` is the matching seam for "how long did the dead attempt run".
        self.model_retries = _model_retries()
        # How long `_astream` waits for the FIRST chunk before calling the connection
        # wedged (None = no deadline). Read once here so a test can set the attribute
        # instead of the environment; see `FirstChunkTimeout`.
        self.first_chunk_timeout: Optional[float] = _first_chunk_timeout()
        self.retry_sleep: Callable[[float], Awaitable[bool]] = self._sleep_unless_stopped
        self.clock: Callable[[], float] = time.perf_counter
        # Model ids seen reporting a finish reason at least once. A backend that simply
        # never sends the field must not have its ordinary replies read as severed
        # streams, and the only honest way to know which kind it is, is to watch it —
        # keyed by model id so a mid-session switch starts the observation over. Re-seeded
        # from the loaded history below: the `finish_reason` sidecar is persisted, so a
        # resumed session (or a restart, or an evicted-and-rebuilt engine) knows what it
        # already learned instead of spending its first real cut-off saying "empty".
        self._finish_reason_seen: set[str] = _models_that_report_finish(
            self.messages, self.model
        )
        # Each pending steering message: (text, optional MessageSource sidecar dict).
        self._steering: list[tuple[str, Optional[dict[str, Any]]]] = []
        # tool_call.id → the standing rule that auto-allowed it ("tool → target"), so the
        # TOOL_FINISHED event can carry the note to the tool card (§25).
        self._standing_notes: dict[str, str] = {}
        self._interrupt_hooks: list[Callable[[], None]] = list(interrupt_hooks or [])
        # Guards the hook list: `request_interrupt` takes its snapshot under it and calls
        # the hooks outside it, so a hook that attaches or detaches another one (or simply
        # takes its time) can never corrupt the walk or deadlock against it.
        self._hooks_lock = threading.Lock()

    # -- external controls ------------------------------------------------------
    def request_interrupt(self) -> None:
        """Stop the turn as soon as possible, from ANY state: mid-stream (the producer
        thread drops the stream between chunks), mid-tool (interrupt hooks kill the
        running command), awaiting an approval/question/plan (the await resolves as
        interrupted), or between iterations (the loop checkpoint). Every pending
        tool_call still gets a tool-error result so the history never carries orphans
        (hosted templates reject them, and durable-resume would re-prompt them)."""
        self._cancel.set()
        with self._hooks_lock:
            hooks = list(self._interrupt_hooks)
        for hook in hooks:
            try:
                hook()
            except Exception:
                pass  # best-effort: a dead executor must not block the stop

    def add_interrupt_hook(self, hook: Callable[[], None]) -> Callable[[], None]:
        """Attach `hook` for as long as the returned "remove" callable is left uncalled.

        For whatever is stoppable only WHILE one call runs, as opposed to the things the
        session owns for its whole life (those go in the constructor's `interrupt_hooks`):
        `explore` relays Stop into the subagent engine it just built, and only for the
        length of that one call (tools/subagent.py).

        If Stop is already pending, `hook` is called here, before this returns — that is
        what closes the window between "the work started" and "its hook got attached".
        A hook can therefore be called twice, once from here and once from
        `request_interrupt`, so it must be idempotent and safe to call from any thread
        (`request_interrupt` itself is both). Exceptions are swallowed, as they are there.

        Attach it from INSIDE the turn: `run`/`retry`/`resume` clear the stop flag as their
        first act, so the flag this reads only means anything once the turn is under way.

        The returned callable is idempotent and detaches exactly this registration.
        """
        with self._hooks_lock:
            self._interrupt_hooks.append(hook)
        removed = False

        def remove() -> None:
            nonlocal removed
            with self._hooks_lock:
                if removed:
                    return
                removed = True
                for index, registered in enumerate(self._interrupt_hooks):
                    if registered is hook:
                        del self._interrupt_hooks[index]
                        break

        # Read AFTER the append, which is what makes "called at least once" hold whichever
        # side wins the race: appended before `request_interrupt` took its snapshot ⇒ it
        # calls the hook; appended after ⇒ the flag it had already set is visible here.
        if self._cancel.is_set():
            try:
                hook()
            except Exception:
                pass
        return remove

    async def _interruptible(self, coro: Any, interrupted: Any) -> Any:
        """Await `coro`, but resolve early with `interrupted` if the user stops the
        turn. The pending task is cancelled so an answered-later Inbox card no-ops."""
        task = asyncio.ensure_future(coro)
        cancel_wait = asyncio.ensure_future(self._cancel.wait())
        try:
            done, _ = await asyncio.wait(
                {task, cancel_wait}, return_when=asyncio.FIRST_COMPLETED
            )
            # The Stop wait FAILING is not the user pressing Stop. Read as one, it answers
            # a pending approval with "interrupted" and nothing says otherwise — the same
            # silence `_astream` used to hand the turn (2026-09-18).
            if cancel_wait in done and not cancel_wait.cancelled():
                failure = cancel_wait.exception()
                if failure is not None:
                    task.cancel()
                    raise failure
            if task in done:
                return task.result()
            task.cancel()
            return interrupted
        finally:
            cancel_wait.cancel()

    async def _wait_tool(self, tool_call, coro, interrupted, kind: Optional[str] = None):
        started = time.time()
        # Observability E20: a wait step from the moment the card is shown to the answer, so
        # a slow answer is never mistaken for a slow agent (§5.4).
        kind = kind or _WAIT_KINDS.get(tool_call.name, "approval")
        try:
            attended = bool(self.is_attended and self.is_attended())
        except Exception:  # noqa: BLE001 - a broken getter must not break the wait
            attended = False
        step_id = self._obs.start_step(
            kind="wait", name=kind, call_id=tool_call.id,
            attrs={"for_call_id": tool_call.id, "kind": kind, "attended": attended,
                   "where": "session" if attended else "inbox",
                   "inbox_at": None if attended else int(started * 1000)},
        )
        self._obs.track_wait(tool_call.id, step_id)
        result: Any = interrupted
        failed = False
        try:
            result = await self._interruptible(coro, interrupted)
            return result
        except BaseException:
            failed = True
            raise
        finally:
            self._obs.end_wait(tool_call.id)
            if step_id is not None:
                who = ""
                if self.resolver_of is not None:
                    try:
                        who = str(self.resolver_of(tool_call.id) or "")
                    except Exception:  # noqa: BLE001
                        who = ""
                self._obs.end_step(
                    step_id, status="error" if failed else "ok",
                    attrs={"outcome": "interrupted" if failed else _wait_outcome(
                        result, interrupted, kind, stopped=self._cancel.is_set())},
                    content={"resolved_by": who} if who else {},
                )

    def note_wait_where(self, call_id: Optional[str], where: str) -> None:
        """Where a waiting call's card is shown, `session` or `inbox` (observability §5.4)."""
        if call_id:
            self._card_where[call_id] = where
        self._obs.wait_where(call_id, where)

    @property
    def recorder(self) -> Any:
        return self._obs.recorder

    @recorder.setter
    def recorder(self, value: Any) -> None:
        self._obs.recorder = value

    def _begin_recorded_turn(self, kind: str, trigger: str,
                             woken_by: Optional[dict[str, Any]] = None, *,
                             wake: Optional[dict[str, Any]] = None,
                             automation: Optional[dict[str, Any]] = None) -> None:
        """`turn_started` (E1, technical design §4). For `run` the turn opens with your
        message; for `resume`, with the assistant message whose calls are resumed; a `retry`
        opens with the first message it adds, so its start waits for that."""
        first: Optional[str] = None
        if kind == "run":
            first = next((m.get("mid") for m in reversed(self.messages) if m.get("role") == "user"), None)
        elif kind == "resume":
            first = next(
                (m.get("mid") for m in reversed(self.messages)
                 if m.get("role") == "assistant" and m.get("tool_calls")),
                None,
            )
        attended, reviewer = self._attended_now(), self._reviewer_facts()
        stamp = self._turn_stamp()
        if wake is None:
            # 1.3 (E18a): with no word from the caller, the reason follows the trigger.
            wake = {"reason": {"user": "user", "channel": "channel", "schedule": "schedule"}.get(trigger, "unknown")}
        turn_id = self._obs.begin_turn(
            kind=kind,
            trigger=trigger,
            attrs={
                "approval_mode": self.permissions.mode.value,
                "attended": attended,
                "reviewer": reviewer,
                "max_iterations": self.max_iterations,
                "woken_by": woken_by,
                "wake": wake,
                "automation": automation,
            },
            stamp=stamp,
            first_message_id=first,
            wait_for_first_message=kind == "retry",
        )
        # What `stamp_changed` compares against for the rest of the turn (V2-27).
        self._stamp_seen = {"turn": turn_id, "attended": attended, "reviewer": reviewer}

    def _attended_now(self) -> bool:
        try:
            return bool(self.is_attended and self.is_attended())
        except Exception:  # noqa: BLE001 - a broken getter must not break the turn
            return False

    def _reviewer_facts(self) -> dict[str, Any]:
        """The turn's `reviewer` (observability §4): as at turn start, or now."""
        reviewer_kind = "session_model" if self.reviewer is not None else None
        return {
            "active": self._reviewer_active() if self.reviewer is not None else False,
            "shadow": bool(self.reviewer_shadow),
            "kind": reviewer_kind,
            "model": getattr(self.reviewer, "model", None) if reviewer_kind == "session_model" else None,
        }

    def _note_stamp(self) -> None:
        """A `stamp_changed` notice when attendance, the reviewer or the sandbox differ from
        the turn's start or the last notice (observability §9, V2-27). The Unattended toggle
        and the reviewer settings apply mid-turn, and the first turn makes the sandbox after
        its stamp was taken, so the runner version arrives here. Only the keys that changed,
        with their new values."""
        obs = self._obs
        seen = getattr(self, "_stamp_seen", None) or {}
        if (not obs.enabled or not obs.in_turn or not getattr(obs, "records_context", True)
                or seen.get("turn") != obs.turn_id):
            return
        changed: dict[str, Any] = {}
        attended, reviewer = self._attended_now(), self._reviewer_facts()
        if attended != seen.get("attended"):
            changed["attended"] = seen["attended"] = attended
        if reviewer != seen.get("reviewer"):
            changed["reviewer"] = seen["reviewer"] = reviewer
        if changed:
            obs.instant_step(kind="notice", name="stamp_changed", status="ok", attrs=changed)

    def _turn_stamp(self) -> dict[str, Any]:
        """Facts saved with the turn (observability §9): machine, model, sandbox, coworker."""
        stamp: dict[str, Any] = {}
        try:
            stamp["machine"] = _stamps.machine_stamp()
            stamp["model"] = _stamps.model_stamp(self.model)
            if self.persona_fp:
                stamp["persona_fp"] = self.persona_fp
            if self.persona_id:
                stamp["persona_id"] = self.persona_id  # 1.3, E25a
            if self.persona_coverage:
                stamp["persona_coverage"] = list(self.persona_coverage)  # 1.3, E17c
        except Exception:  # noqa: BLE001 - a stamp never breaks a turn
            logger.exception("observability: could not stamp the turn")
        return stamp

    def _note_context(self) -> None:
        """The context step at the turn's first model call, and a `context_changed` notice
        when the per-turn block changes later in the turn (observability E5, §5.6)."""
        obs = self._obs
        if not obs.enabled or not obs.in_turn or not getattr(obs, "records_context", True):
            return
        block = self._last_context_block or ""
        block_hash = _short_hash(block) if block else None
        # The menu this turn's block offered (set by the agent's context provider, which
        # leaves out skills disabled for the session); else every skill the loader found.
        offered = getattr(self, "skills_offered", None)
        skills = sorted(offered if offered is not None
                        else getattr(getattr(self, "skill_loader", None), "_skills", None) or {})
        per_turn = {
            "mode_note": self.permissions.mode.value if self.permissions.mode in (Mode.PLAN, Mode.DISCUSS) else None,
            "folders": len(getattr(self.permissions, "roots", None) or []),
            "sandbox_note": False,
            "skills_menu": len(skills),
            "skills_hash": _short_hash(",".join(skills)) if skills else None,
        }
        if self._context_turn != obs.turn_id:
            self._context_turn, self._turn_context_hash = obs.turn_id, block_hash
            system = self.messages[0].get("content") if self.messages and self.messages[0].get("role") == "system" else None
            attrs: dict[str, Any] = {
                "session_prompt_hash": _short_hash(system) if isinstance(system, str) else None,
                "per_turn": per_turn,
                "size_chars": len(block),
                "block_hash": block_hash,
            }
            if self.context_facts and not getattr(self, "_context_session_told", False):
                attrs["session_start"] = dict(self.context_facts)
                self._context_session_told = True
            obs.instant_step(kind="context", name="context", status="ok", attrs=attrs)
        elif block_hash != self._turn_context_hash:
            self._turn_context_hash = block_hash
            obs.instant_step(kind="notice", name="context_changed", status="ok",
                             attrs={"per_turn": per_turn, "size_chars": len(block), "block_hash": block_hash})

    def _observe_event(self, event: Event) -> None:
        """Ids on a UI event, a call that never ran as a zero-length tool step, and the turn's
        end (E1). The app ignores fields it does not know, so older screens keep working."""
        obs = self._obs
        event.data.setdefault("turn_id", obs.turn_id)
        event.data.setdefault("ts_ms", time.time_ns() // 1_000_000)
        if event.type is EventType.TOOL_PROPOSED and event.data.get("tool_call_id"):
            self._call_args[str(event.data["tool_call_id"])] = event.data.get("arguments")
        if event.type in (EventType.TOOL_STARTED, EventType.TOOL_FINISHED):
            call_id = str(event.data.get("tool_call_id") or "")
            if event.type is EventType.TOOL_FINISHED and call_id:
                mid = next(
                    (m.get("mid") for m in reversed(self.messages)
                     if m.get("role") == "tool" and m.get("tool_call_id") == call_id),
                    None,
                )
                attrs: dict[str, Any] = {"risk_class": self._risk_class(str(event.data.get("name") or ""))}
                path = self._decisions.pop(call_id, None)
                if path is not None and obs.step_for_call(call_id) is None:
                    attrs["decision"] = path.finish(ran=event.data.get("status") == "ok")
                elif path is None:
                    # An interactive tool (question, plan, folder…) skips the permission
                    # flow: no stage decided it (recording-format: origin null).
                    attrs["decision"] = {"path": [], "origin": None}
                data = event.data
                if obs.step_for_call(call_id) is None:
                    attrs.update(self._call_facts(
                        str(data.get("name") or ""), self._call_args.get(call_id), ran=False,
                        status=str(data.get("status") or ""), reason=str(data.get("reason") or ""),
                    ))
                answered_by_stop = path is not None and (path.stage("resolved") or {}).get("outcome") == "interrupted"
                if (data.get("status") == "denied" and self._cancel.is_set()
                        and (data.get("name") in _WAIT_KINDS or answered_by_stop)):
                    # A Stop while a card waited (approval, question, plan, folder) is not a
                    # refusal: the handler answers "denied", the step says interrupted (§5.3).
                    data = {**data, "status": "interrupted"}
                obs.tool_finished(
                    data, message_id=mid, call_index=self._call_index.get(call_id),
                    attrs=attrs,
                )
            step_id = obs.step_for_call(call_id)
            if step_id:
                event.data.setdefault("step_id", step_id)
        if event.type is EventType.TURN_END:
            status = str(event.data.get("status") or "completed")
            if status in ("max_iterations_exceeded", "truncated"):
                obs.instant_step(kind="notice", name="step_limit" if status == "max_iterations_exceeded" else "truncated",
                                 status="ok", attrs={})
            self._end_recorded_turn(status)
        elif event.type is EventType.INTERRUPTED:
            self._end_recorded_turn("interrupted")
        elif event.type is EventType.ERROR:
            self._end_recorded_turn("error")

    def _end_recorded_turn(self, status: str) -> None:
        """`turn_ended` with this moment's time. If shadow checks are still running in the
        background, it is sent once they end (at most 30 s later), so their steps are not
        closed as interrupted while they run; the turn's recorded end stays this moment."""
        pending = self._obs.close_turn(status)
        if pending is None:
            return
        running = [t for t in self._shadow_tasks if not t.done()]
        if not running:
            self._obs.emit_turn_ended(pending)
            return

        async def after_shadows() -> None:
            try:
                await asyncio.wait_for(asyncio.gather(*running, return_exceptions=True), 30)
            except Exception:  # noqa: BLE001 - a slow shadow check must not lose the turn's end
                pass
            self._obs.emit_turn_ended(pending)

        task = asyncio.ensure_future(after_shadows())
        self._turn_end_tasks.add(task)
        task.add_done_callback(self._turn_end_tasks.discard)

    def _risk_class(self, tool_name: str) -> Optional[str]:
        try:
            spec = self.registry.get(tool_name)
            return _classify_risk(
                tool_name, spec.metadata if spec else None, self.permissions.risk_overrides
            ).value
        except Exception:  # noqa: BLE001 - a fact, never a reason to fail a call
            return None

    def _add_message(self, message: dict[str, Any], *, at: Optional[int] = None) -> None:
        """Append (or, with `at`, insert) one message into the history, stamping its `mid`.

        `mid` is a ULID that never changes, so a recorded step can point at the message it
        produced even after a stub is inserted mid-history or the file is rewritten
        (observability E21). It is a sidecar like `ts`: stripped before any provider sees it.
        """
        message.setdefault("mid", new_ulid())
        if at is None:
            self.messages.append(message)
        else:
            self.messages.insert(at, message)
        obs = getattr(self, "_obs", None)
        if obs is not None:
            obs.note_message(message)

    def queue_steering(
        self, text: str, source: Optional[dict[str, Any]] = None
    ) -> None:
        self._steering.append((text, source))

    # -- main loop --------------------------------------------------------------
    @_records_turn("run")
    @_summarizes_turn
    async def run(
        self,
        user_input: "str | list",
        *,
        source: Optional[dict[str, Any]] = None,
        display: Optional[str] = None,
        preflight: Optional[bool] = None,
    ) -> AsyncIterator[Event]:
        # `user_input` is a string, or OpenAI content-parts (text + image_url) for attachments.
        # `preflight`: None = the automatic 开工前核对 gate (first task message of an attended
        # session); True = the composer's 核对 button forced it for this turn; False = off.
        # `source` (a MessageSource dict) is a display-only sidecar for connector messages: it
        # rides on the persisted user message + the TURN_START event, but is stripped before the
        # message reaches a provider (see `_outbound_messages`). `content` stays the framed text.
        # `display` is the same split for force-run skills (SKILLS-SPEC §4.1 #3): the user's
        # literal "/skill …" line for the transcript, while `content` carries the model-facing
        # framing. `ts` (unix seconds, stamped on every appended message) is the same kind of
        # sidecar.
        message: dict[str, Any] = {
            "role": "user",
            "content": user_input,
            "ts": time.time(),
        }
        if source is not None:
            message["source"] = source
        if display is not None:
            message["_display"] = display
        self._add_message(message)
        self._cancel.clear()
        if self.session_facts is not None:
            self.session_facts.begin_turn()
        # §8.4 retry guard resets per user turn: two reviewer denials in one turn route
        # everything else that turn to the human. A fresh user message is a fresh brief.
        self._reviewer_denials = 0
        self._reviewer_verdicts.clear()
        data: dict[str, Any] = {"input": user_input}
        if source is not None:
            data["source"] = source
        if display is not None:
            data["display"] = display
        yield Event(EventType.TURN_START, data)
        # OPE-237: an approved plan lives for this request only. The finally is the braces:
        # normal finish, Stop and generator teardown all land here.
        self._approved_plan = []
        try:
            async for event in self._preflight(
                user_input, message, source=source, display=display, forced=preflight
            ):
                yield event
            async for event in self._loop():
                yield event
        finally:
            self._approved_plan = []

    # -- 开工前核对 (pre-flight) --------------------------------------------------------
    # How many user messages into a session the automatic check may still run: a session
    # that opened with a greeting gets its check on the first real task, but a long chat
    # that never looked like a task stops paying for the diagnosis call.
    PREFLIGHT_MAX_USER_MESSAGES = 3

    def _preflight_due(self, *, source, display, forced, text: str) -> bool:
        if forced is False:
            return False
        if self.guidance_config is None or self.guidance_context is None:
            return False
        if self.question_asker is None:
            return False
        # Attended only (the compaction-failure prompt's rule): automations, channel turns
        # and durable-resume rebuilds never set `is_attended`, and a grouped card can't be
        # answered from a messaging channel anyway (interactions.py).
        if not (self.is_attended and self.is_attended()):
            return False
        if source is not None or not text.strip() or self._cancel.is_set():
            return False
        if forced:
            return True
        # Automatic gate: not a /skill force-run (the skill's own 「需要的输入」 section
        # governs those), once per session, and only early in it.
        if display is not None:
            return False
        users = [m for m in self.messages if m.get("role") == "user"]
        if len(users) > self.PREFLIGHT_MAX_USER_MESSAGES:
            return False
        return not any(
            isinstance(m.get("_preflight"), dict) and m["_preflight"].get("state") == "done"
            for m in users
        )

    async def _preflight(
        self,
        user_input: Any,
        message: dict[str, Any],
        *,
        source: Optional[dict[str, Any]],
        display: Optional[str],
        forced: Optional[bool],
    ) -> AsyncIterator[Event]:
        """One cheap diagnosis call, then — if the brief is incomplete — a synthetic
        `ask_user` round-trip persisted exactly like a model-authored one (assistant
        tool_call + tool result), so the transcript, a durable resume and the model's own
        view all agree. Any failure means no guidance: the turn proceeds untouched."""
        text = _user_text(user_input)
        if not self._preflight_due(source=source, display=display, forced=forced, text=text):
            return
        try:
            cfg = (self.guidance_config() if self.guidance_config else None) or {}
        except Exception:
            logger.warning("pre-flight skipped: config unavailable", exc_info=True)
            return
        if not forced and not cfg.get("enabled", False):
            return
        yield Event(EventType.PREFLIGHT, {"forced": bool(forced)})
        users = [m for m in self.messages if m.get("role") == "user"]
        try:
            ctx = (self.guidance_context() if self.guidance_context else None) or {}
            recommend = cfg.get("recommend")
            candidates = recommend(text) if callable(recommend) else {}
            installed = {str(n) for n in (cfg.get("installed_skills") or ())}
            inputs = _guidance.build_inputs(
                user_text=text,
                prior_user_texts=[_user_text(m.get("content")) for m in users[:-1]][-3:],
                attachment_names=_attachment_names(user_input),
                memories=str(ctx.get("memories") or ""),
                rules=str(ctx.get("rules") or ""),
                roots=list(ctx.get("roots") or []),
                skills_catalog=str(ctx.get("skills_catalog") or ""),
                candidates=candidates,
            )
            timeout = float(cfg.get("timeout") or _guidance.DEFAULT_TIMEOUT)
            model = str(cfg.get("model") or self.model)
            diagnosis = await self._interruptible(
                asyncio.wait_for(
                    asyncio.to_thread(
                        _guidance.diagnose, self.provider, model, inputs, timeout=timeout
                    ),
                    timeout + 5,
                ),
                interrupted=None,
            )
        except Exception:
            logger.warning("pre-flight skipped: diagnosis failed", exc_info=True)
            return
        if diagnosis is None:  # interrupted, timed out, or an unusable reply
            return
        if not diagnosis.get("is_task"):
            message["_preflight"] = {"state": "not-task"}
            return
        by_id = {
            str(s.get("id") or s.get("name")): s for s in candidates.get("skills") or []
        }
        installed_matches = [
            {"name": n, "description": str(by_id.get(n, {}).get("description") or "")}
            for n in diagnosis.get("matched_skills") or []
            if n in installed or by_id.get(n, {}).get("installed")
        ]
        questions = _guidance.decide(diagnosis, installed_matches=installed_matches)
        meta = _guidance.brief_meta(diagnosis, candidates, installed=installed)
        if not questions:
            # Nothing to ask; the recommendations still ride into THIS turn's
            # <system-context> through the sidecar (`_preflight_brief`).
            message["_preflight"] = {
                "state": "done",
                "brief": _guidance.render_brief(meta, {"answers": {}}),
            }
            return
        message["_preflight"] = {"state": "done"}
        call_id = f"{PREFLIGHT_ID_PREFIX}{len(users)}"
        args = _guidance.ask_args(questions, meta)
        self._add_message(
            {
                "role": "assistant",
                "content": "",
                "ts": time.time(),
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": "ask_user",
                            "arguments": json.dumps(args, ensure_ascii=False),
                        },
                    }
                ],
            }
        )
        # Through the regular dispatcher so TOOL_PROPOSED/TOOL_FINISHED fire (the GUI
        # builds its tool row on tool_proposed) and the asker persists the pending call —
        # a crash here resumes like any other suspended ask_user.
        async for event in self._handle_tool_calls(
            [ToolCall(id=call_id, name="ask_user", arguments=args)]
        ):
            yield event

    def _preflight_brief(self) -> str:
        """The brief a question-less pre-flight left on the LATEST user message, for this
        turn's <system-context>; gone the moment the next user message arrives."""
        for msg in reversed(self.messages):
            if msg.get("role") != "user":
                continue
            marker = msg.get("_preflight")
            if isinstance(marker, dict) and marker.get("brief"):
                return str(marker["brief"])
            return ""
        return ""

    def switch_model(self, model: str) -> Optional[str]:
        """Rebind the session's model mid-conversation (roadmap item 3). History is
        canonical OpenAI shape and every provider converts per call, so the switch is just
        the field write — plus a persisted notice marking WHERE it happened, with a
        degradation warning when history carries images the new model can't see (those are
        sent as placeholders — see `_outbound_messages`). Returns the notice text, or None
        when nothing changed (same model, or first bind on a fresh session)."""
        if not model or model == self.model:
            return None
        # Notices (mode banner, MCP failures) are bookkeeping, not history: a model picked on
        # a draft is still its first bind — no marker, nothing to persist (owner ask 2026-09-02).
        had_history = any(m.get("role") not in ("system", "notice") for m in self.messages)
        self.model = model
        # The reviewer judges with the session's own model (§1.5: "if it's trusted to
        # drive the agent, it's strong enough to review it"). Bound once at session build,
        # it would otherwise keep the OLD model for the rest of the session after a
        # switch — silently reviewing with a model the user moved away from.
        if self.reviewer is not None:
            self.reviewer.model = model
        if not had_history:
            return None
        from .providers.matrix import model_labels

        text = f"Model switched to {model_labels().get(model, model)}"
        try:
            caps = self._model_capabilities(model)
        except Exception:
            caps = None
        if (
            caps is not None
            and not getattr(caps, "vision", False)
            and self._history_has_images()
        ):
            text += " — earlier images can't be read by this model"
        self._append_notice("model_switch", text)
        return text

    def _model_capabilities(self, model: str):
        """`provider.capabilities(model)`, except that for a model the curated matrix does
        not carry, image input follows what the endpoint's own /models row declares
        (`catalog_vision`). Custom and self-hosted ids (`custom:localai`) otherwise fall
        to the conservative default, and every image is replaced by a placeholder before
        it is sent — even to a model that reads images fine. Curated models keep their
        vetted answer; an endpoint that declares nothing changes nothing."""
        caps = self.provider.capabilities(model)
        getter = getattr(self, "catalog_vision", None)
        if caps is None or getter is None:
            return caps
        from .providers.matrix import entry_for

        if entry_for(model) is not None:
            return caps
        try:
            declared = getter(model)
        except Exception:
            return caps
        if not isinstance(declared, bool) or declared == bool(getattr(caps, "vision", False)):
            return caps
        try:
            return replace(caps, vision=declared)
        except TypeError:  # a test double that is not a dataclass
            return caps

    def _history_has_images(self) -> bool:
        return any(
            isinstance(p, dict) and p.get("type") == "image_url"
            for msg in self.messages
            if isinstance(msg.get("content"), list)
            for p in msg["content"]
        )

    def _tail_is_retriable_error(self) -> bool:
        """True when the history tail is an error notice, looking through the bookkeeping
        notices appended after it (`_RETRY_TRANSPARENT_NOTICE_KINDS`: a model switch, a
        superseded Inbox answer — neither must consume the retry). `turn_aborted` counts:
        a turn the provider cut short answered nothing and did nothing, so it is exactly
        as re-runnable as a provider failure."""
        for message in reversed(self.messages):
            if message.get("role") != "notice":
                return False
            if message.get("kind") in _RETRY_TRANSPARENT_NOTICE_KINDS:
                continue
            return message.get("kind") in _RETRIABLE_NOTICE_KINDS
        return False

    def _append_notice(self, kind: str, text: Optional[str] = None, **fields: Any) -> None:
        """Persist a turn-ending marker (error/interrupted) as a display-only `notice`
        message: it survives reload like the transcript does, but `_outbound_messages`
        drops the role so no provider ever sees it. Extra `fields` (e.g. the failing
        MCP server's name) persist on the message for structured rendering."""
        notice: dict[str, Any] = {"role": "notice", "kind": kind, "ts": time.time()}
        if text:
            notice["text"] = text
        notice.update({k: v for k, v in fields.items() if v is not None})
        self._add_message(notice)
        if kind in ("interrupted", "error", "reviewer_paused"):
            # A zero-length marker on the timeline (observability §5.8).
            self._obs.instant_step(kind="notice", name=kind, status="ok", attrs={})

    async def _sleep_unless_stopped(self, delay: float) -> bool:
        """Wait out one retry backoff; False when the user pressed Stop during it. The
        wait IS the cancel event's wait, so a Stop lands immediately instead of six
        seconds later — the default `retry_sleep`, replaced wholesale in tests."""
        if delay <= 0:
            return not self._cancel.is_set()
        try:
            await asyncio.wait_for(self._cancel.wait(), timeout=delay)
        except (asyncio.TimeoutError, TimeoutError):
            return not self._cancel.is_set()
        return False

    def _trusts_truncation(self) -> bool:
        """Whether `turn.truncated` means anything for the model in play — see
        `_abort_reason`. True once this model has been watched reporting a finish reason.
        """
        return self.model in self._finish_reason_seen

    def _retry_budget(
        self, reason: str, elapsed: float, *, long_attempt: bool = False
    ) -> int:
        """How many automatic retries THIS failure is worth, before the turn-wide cap.

        Three ceilings stack: the configured budget, the reason's own (a bare empty answer
        is weak evidence of a transport fault), and the cost of the attempt that just
        died — repeating a four-minute call twice more spends twelve minutes and three
        times the tokens to reach the same sentence.

        `long_attempt` forces that third ceiling on regardless of the clock. A first-chunk
        timeout passes it because the two knobs are independent: the deadline defaults to
        120s and so lands past `_LONG_ATTEMPT_DEFAULT` (90s) on its own, but
        `_LONG_ATTEMPT_ENV` can be raised above it, and then the worst case would be the
        full budget times a full deadline each — three two-minute waits before the user
        hears anything. The caller knows which failure this is, so it says so instead of
        leaving the bound to a coincidence between two defaults.
        """
        if reason not in _RETRIABLE_ABORT_REASONS and reason != "transient":
            return 0
        budget = self.model_retries
        budget = min(budget, _REASON_RETRY_CAP.get(reason, budget))
        if long_attempt or elapsed >= _long_attempt_seconds():
            budget = min(budget, _LONG_ATTEMPT_RETRIES)
        return budget

    def _may_retry(
        self,
        reason: str,
        attempt: int,
        used: int,
        elapsed: float,
        *,
        long_attempt: bool = False,
    ) -> bool:
        """Whether one more automatic attempt is allowed: this failure's budget, the
        turn-wide cap, and nobody having pressed Stop."""
        return (
            attempt < self._retry_budget(reason, elapsed, long_attempt=long_attempt)
            and used < _TURN_RETRY_CAP
            and not self._cancel.is_set()
        )

    def _announce_retry(
        self, reason: str, attempt: int, shown_max: int, elapsed: float
    ) -> Event:
        """Persist the marker for one automatic retry and return the live event. The text
        is server-authored English; `reason`/`attempt`/`max` travel structured beside it so
        the GUI renders its own localized sentence (modeNotice.ts). `shown_max` is what is
        actually still available — the per-call budget capped by what's left of the turn's
        — so the counter never promises a retry that can't happen."""
        text = _TURN_RETRY_TEXT.get(reason, _TURN_RETRY_TEXT["transient"]).format(
            attempt=attempt, max=shown_max
        )
        self._append_notice(
            "turn_retry", text, reason=reason, attempt=attempt, max=shown_max
        )
        # The only log line a retried attempt gets (the abort line is for the one that
        # finally gives up). A retry that recovers leaves nothing in the transcript worth
        # reading later, so this is where "that relay drops one call in five" becomes
        # countable.
        logger.info(
            "turn_retry: session=%s reason=%s attempt=%d/%d model=%s elapsed=%.1fs",
            self.audit_context.get("session_id") or "-",
            reason,
            attempt,
            shown_max,
            self.model,
            elapsed,
        )
        return Event(
            EventType.TURN_RETRY,
            {"text": text, "reason": reason, "attempt": attempt, "max": shown_max},
        )

    def _log_abnormal_turn(
        self,
        kind: str,
        reason: str,
        turn: AssistantTurn,
        iterations: int,
        elapsed: float,
    ) -> None:
        """One line per turn that didn't end cleanly, and only for the attempt that was
        NOT retried — a retried one is already on the log as `turn_retry`. There was no
        log at all for any of this before: a severed stream left the server log completely
        silent, so the only evidence of the failure was the user noticing nothing had
        happened. Everything needed to tell the shapes apart is on the line, including
        whether usage arrived (a stream that stops before the usage frame is the classic
        severed one)."""
        logger.info(
            "%s: session=%s round=%d reason=%s finish_reason=%s usage=%s "
            "reasoning_chars=%d text_chars=%d tool_calls=%d elapsed=%.1fs",
            kind,
            self.audit_context.get("session_id") or "-",
            iterations,
            reason,
            turn.finish_reason or "-",
            "yes" if turn.usage is not None else "no",
            len(turn.reasoning or ""),
            len(turn.text or ""),
            len(turn.tool_calls),
            elapsed,
        )

    def _continue_after_cutoff(
        self, turn: AssistantTurn, iterations: int, elapsed: float
    ) -> tuple[list[Event], bool]:
        """OPE-171: the reply just persisted was cut off at the output-token limit with no
        tool call. Up to MAX_TRUNCATION_CONTINUATIONS times in a row the model is asked
        to act (a user-role nudge, a CONTINUATION event) and the loop goes round again;
        past that the turn ends as "truncated" — never "completed" — with a retriable
        `truncated` notice. Returns (events to emit, whether the turn must end)."""
        if self._continuations < MAX_TRUNCATION_CONTINUATIONS:
            self._continuations += 1
            self._log_abnormal_turn(
                "turn_continuation", "length", turn, iterations, elapsed
            )
            self._add_message(
                {
                    "role": "user",
                    "content": TRUNCATION_NUDGE,
                    "ts": time.time(),
                    "_display": {
                        "kind": "continuation",
                        "reason": "length",
                        "attempt": self._continuations,
                    },
                }
            )
            event = Event(
                EventType.CONTINUATION,
                {
                    "reason": "length",
                    "attempt": self._continuations,
                    "remaining": MAX_TRUNCATION_CONTINUATIONS - self._continuations,
                    "iterations": iterations,
                    "text": (
                        "Reply cut off at the output-token limit with no "
                        f"action; asking the model to continue "
                        f"({self._continuations} of "
                        f"{MAX_TRUNCATION_CONTINUATIONS})."
                    ),
                },
            )
            return [event], False
        self._log_abnormal_turn("turn_gave_up", "length", turn, iterations, elapsed)
        # The final cut reply is dropped from the outbound view altogether (like an
        # aborted turn), not stubbed: it delivered nothing, and a Retry re-runs this
        # history — which must then end on the last nudge (a user message), not on an
        # assistant stub the Anthropic wire would read as a prefill.
        if self.messages[-1].get("role") == "assistant":
            self.messages[-1]["aborted"] = True
        text = (
            f"{self.model}'s reply was cut off at the output-token limit with "
            f"no action {self._continuations + 1} times in a row, so the turn "
            "was stopped rather than reported as complete. Retry, or ask for a "
            "smaller step."
        )
        self._append_notice("truncated", text, continuations=self._continuations)
        event = Event(
            EventType.TURN_END,
            {
                "status": "truncated",
                "iterations": iterations,
                "continuations": self._continuations,
                "text": text,
            },
        )
        return [event], True

    @_records_turn("retry")
    @_summarizes_turn
    async def retry(self) -> AsyncIterator[Event]:
        """Re-run the model loop after a provider error — no new user message; the failed
        turn's input is already the tail of history. Guarded on the tail being an error
        notice so a stray retry frame can't re-answer a completed turn. Trailing
        model_switch notices don't break the guard — switching models and THEN retrying
        is the intended recovery path (owner-hit 2026-07-23) — and neither do
        answer_superseded ones (`_RETRY_TRANSPARENT_NOTICE_KINDS`).

        Nothing is cut from history: the notices stay where they are, the re-run's output
        is appended after them, and `_outbound_messages` drops every notice before a
        provider sees the thread. So an answer_superseded notice between the error and the
        re-run stays in the transcript, still saying what it said."""
        if not self._tail_is_retriable_error():
            return
        self._cancel.clear()
        yield Event(EventType.TURN_START, {"input": ""})
        try:
            async for event in self._loop():
                yield event
        finally:
            self._approved_plan = []

    @_records_turn("resume")
    @_summarizes_turn
    async def resume(self) -> AsyncIterator[Event]:
        """Continue a turn that was suspended at a prompt and persisted — durable resume after a
        restart (or engine eviction). Re-process the trailing assistant message's UNANSWERED
        tool-calls (the prompt callbacks find the already-resolved Inbox item and return without
        re-prompting; answered calls are skipped, so nothing double-executes), then run the model
        loop to finish the turn."""
        pending = self._unanswered_trailing_tool_calls()
        if not pending:
            return
        self._cancel.clear()
        self._turn_tool_ms = 0
        yield Event(EventType.TURN_START, {"input": "(resumed)"})
        async for event in self._handle_tool_calls(pending):
            yield event
        resumed_tool_ms = self._turn_tool_ms
        yield Event(EventType.ITERATION_END, {"iteration": 0})
        # Deliberately NOT gated on the stop flag any more. Returning here left a turn the
        # user had stopped ending on `ITERATION_END` and nothing else — no `INTERRUPTED`
        # event, no `interrupted` notice — so the transcript read as a resume that simply
        # finished, which is the same silence the severed-stream work went after (a turn
        # must never end without saying how). `_loop`'s first act is that same stop
        # checkpoint, which ends the turn exactly the way every other stop path does, and
        # it costs nothing: the check runs before the round does, so a stopped resume still
        # makes no model call. Every pending call already has its result by here
        # (`_handle_tool_calls` answers the ones it skips), so nothing is orphaned either.
        async for event in self._loop(initial_tool_ms=resumed_tool_ms):
            yield event

    def _unanswered_trailing_tool_calls(self) -> list[ToolCall]:
        """The tool-calls of the last assistant message that don't yet have a tool result —
        i.e. the prompt we suspended on (+ any after it). Reconstructed from the persisted thread.
        """
        answered = {
            m.get("tool_call_id") for m in self.messages if m.get("role") == "tool"
        }
        for msg in reversed(self.messages):
            if msg.get("role") == "user":
                return []
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                out: list[ToolCall] = []
                for tc in msg["tool_calls"]:
                    if tc.get("id") in answered:
                        continue
                    fn = tc.get("function") or {}
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except Exception:
                        args = {}
                    out.append(
                        ToolCall(id=tc.get("id"), name=fn.get("name"), arguments=args)
                    )
                return out
        return []

    async def _loop(self, *, initial_tool_ms: int = 0) -> AsyncIterator[Event]:
        iterations = 0
        self._continuations = 0
        spent = 0  # billed tokens this turn: prompt-side + output, accumulated per round
        turn_llm_ms = 0
        turn_compaction_ms = 0
        self._turn_tool_ms = initial_tool_ms
        turn_ttft_ms: Optional[int] = None
        turn_decode_ms = 0
        turn_decode_tokens = 0
        turn_usage_totals = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        turn_has_usage = False
        # Automatic retries: `attempt` counts them for the round-trip being made right
        # now (reset the moment a round delivers something), `retries_used` for the whole
        # turn. A retry re-enters this loop WITHOUT spending an iteration — see the
        # `iterations -= 1` before each `continue`, which the increment below undoes.
        attempt = 0
        retries_used = 0
        while True:
            # Stop, asked BEFORE the round is paid for. The checkpoint at the bottom of
            # this body catches a Stop that landed during tool calls, but nothing caught
            # one that landed before a round's first model call: `run`/`retry` clear the
            # flag as their very first act, so a Stop that arrives just after that used to
            # buy a whole round-trip whose answer is thrown away two screens further down
            # (`self._cancel.is_set() and turn is None`). That window is not theoretical:
            # it is how `explore` relays the parent session's Stop into its child engine
            # (tools/subagent.py). The hook is attached on the child's first event, and
            # `add_interrupt_hook` fires it on the spot when a Stop is already pending, so
            # the child's flag is routinely set between `run()` clearing it and this loop
            # starting. Skipping the call also means no producer thread is started, so no
            # provider connection is opened only to be left hanging for a dead turn.
            if self._cancel.is_set():
                self._append_notice("interrupted")
                yield Event(EventType.INTERRUPTED, {"iterations": iterations})
                return
            # Two gates, whichever trips first. Both payloads carry BOTH numbers: a stop
            # that says only "max iterations reached" tells the user about a mechanism
            # instead of about their bill, and doesn't mention that replying continues —
            # so the session sits idle, the provider cache goes cold, and resuming costs
            # more than finishing would have.
            if self.max_iterations > 0 and iterations >= self.max_iterations:
                yield Event(
                    EventType.TURN_END,
                    {
                        "status": "max_iterations_exceeded",
                        "iterations": iterations,
                        "tokens": spent,
                    },
                )
                return
            if self.max_turn_tokens and spent >= self.max_turn_tokens:
                yield Event(
                    EventType.TURN_END,
                    {
                        "status": "max_tokens_exceeded",
                        "iterations": iterations,
                        "tokens": spent,
                    },
                )
                return
            iterations += 1

            # Auto-compaction checkpoint (OPE-27): between tool turns and before a new
            # turn's first call. Deliberately no "wrap up" warning to the model. The
            # COMPACTING signal precedes the (multi-second) summarizer call so surfaces
            # can show progress instead of a silent stall.
            notice = None
            if self._compaction_due():
                yield Event(EventType.COMPACTING, {})
                compaction_started = self.clock()
                notice = await self._compact_now()
                turn_compaction_ms += max(
                    0, round((self.clock() - compaction_started) * 1000)
                )
            if notice:
                record = self._compaction_record()
                self._append_notice("compacted", notice, compaction=record)
                yield Event(EventType.COMPACTED, {"text": notice, "compaction": record})

            turn: Optional[AssistantTurn] = None
            streamed: list[str] = []
            streamed_reasoning: list[str] = []
            # Wall-clock for this round-trip. Reported in the abnormal-ending log line —
            # a stream severed after four minutes reads very differently from one that
            # came back empty in two seconds — and it also decides how much of the retry
            # budget the failure is worth (`_retry_budget`).
            round_started = self.clock()
            first_chunk_at: Optional[float] = None
            first_reasoning_at: Optional[float] = None
            last_reasoning_at: Optional[float] = None
            first_text_at: Optional[float] = None

            def _partial_turn() -> AssistantTurn:
                # What the user watched arrive — text and thinking, NO tool calls (any
                # half-formed calls would either orphan or execute against the stop).
                return AssistantTurn(
                    text="".join(streamed) or None,
                    reasoning="".join(streamed_reasoning) or None,
                )

            try:
                async for chunk in self._astream():
                    if chunk.reasoning_delta:
                        now_c = self.clock()
                        if first_chunk_at is None:
                            first_chunk_at = now_c
                        if first_reasoning_at is None:
                            first_reasoning_at = now_c
                        last_reasoning_at = now_c
                        streamed_reasoning.append(chunk.reasoning_delta)
                        yield Event(
                            EventType.REASONING_DELTA, {"text": chunk.reasoning_delta}
                        )
                    if chunk.text_delta:
                        now_c = self.clock()
                        if first_chunk_at is None:
                            first_chunk_at = now_c
                        if first_text_at is None:
                            first_text_at = now_c
                        streamed.append(chunk.text_delta)
                        yield Event(
                            EventType.ASSISTANT_DELTA, {"text": chunk.text_delta}
                        )
                    if chunk.turn is not None:
                        turn = chunk.turn
            except Exception as exc:  # provider failure
                # A raw context-overflow 400 (compaction mispredicted, e.g. the estimate
                # path) routes into the compaction policy instead of surfacing. The retry
                # is progress-guarded: each pass moves the boundary forward or gives up,
                # so a model that keeps overflowing still terminates in the error path.
                if _compaction.is_context_overflow(exc) and not self._cancel.is_set():
                    yield Event(EventType.COMPACTING, {})
                    compaction_started = self.clock()
                    notice = await self._compact_now(force=True)
                    turn_compaction_ms += max(
                        0, round((self.clock() - compaction_started) * 1000)
                    )
                    if notice:
                        record = self._compaction_record()
                        self._append_notice("compacted", notice, compaction=record)
                        yield Event(
                            EventType.COMPACTED, {"text": notice, "compaction": record}
                        )
                        continue
                # A call that never landed — connection reset, timeout, 429, 5xx — is a
                # failure of the wire, not an answer from the model, so re-send it instead
                # of handing the user a Retry button for work a machine can do. Only while
                # NO text has streamed: the user has already read whatever arrived, and a
                # second attempt would print it twice (the same rule aigateway_provider
                # applies to its own mid-stream re-send). Thinking text doesn't count —
                # the surfaces drop it when the retry is announced.
                elapsed = self.clock() - round_started
                # A first-chunk timeout is a long attempt BY CONSTRUCTION, whatever the
                # clock says — see `_retry_budget`. (`elapsed` here is the whole round,
                # which for this failure is the deadline plus whatever preceded the call;
                # the flag is what keeps the bound from depending on that.)
                long_attempt = isinstance(exc, FirstChunkTimeout)
                if (
                    not streamed
                    and is_transient_model_error(exc)
                    and self._may_retry(
                        "transient",
                        attempt,
                        retries_used,
                        elapsed,
                        long_attempt=long_attempt,
                    )
                ):
                    shown_max = min(
                        self._retry_budget(
                            "transient", elapsed, long_attempt=long_attempt
                        ),
                        _TURN_RETRY_CAP - retries_used,
                    )
                    attempt += 1
                    retries_used += 1
                    yield self._announce_retry("transient", attempt, shown_max, elapsed)
                    if not await self.retry_sleep(
                        _retry_delay(attempt, retry_after_seconds(exc))
                    ):
                        self._append_notice("interrupted")
                        yield Event(EventType.INTERRUPTED, {"iterations": iterations})
                        return
                    # Anything the user typed while this call was dying (or during the
                    # backoff) belongs in the prompt the retry sends — they are watching
                    # "retrying…" and correcting course, not queueing for later.
                    if self._steering:
                        self._inject_steering()
                    iterations -= 1  # a retry re-runs the round; it doesn't spend one
                    continue
                # Same contract as the stop path below: the partial the user watched
                # arrive survives the failure.
                if streamed or streamed_reasoning:
                    self._add_message(_assistant_message(_partial_turn()))
                friendly = friendly_model_error(self.model, exc)
                payload = {
                    "error": friendly or str(exc),
                    "error_type": type(exc).__name__,
                }
                if friendly:
                    payload["raw"] = str(exc)
                self._append_notice("error", friendly or str(exc))
                yield Event(EventType.ERROR, payload)
                return
            if self._cancel.is_set() and turn is None:
                # Stopped mid-stream: persist exactly what the user watched arrive.
                if streamed or streamed_reasoning:
                    self._add_message(_assistant_message(_partial_turn()))
                self._append_notice("interrupted")
                yield Event(EventType.INTERRUPTED, {"iterations": iterations})
                return
            if turn is None:
                turn = AssistantTurn()
            if turn.usage is not None:
                # The trigger signal: the prompt-side total that actually occupied the
                # window on this round-trip (estimate fallback when never reported).
                self._last_context_tokens = turn.usage.context_tokens
                # …and the running bill for the token gate. Prompt-side is re-sent whole
                # every round, so this sums what was actually billed, not the context
                # size. No price table exists in the repo, so the unit is tokens: a
                # cached read and a fresh one count the same here even though they cost
                # 10x apart — the gate is a runaway backstop, not an accountant.
                spent += turn.usage.context_tokens + turn.usage.output

            self._turn_truncated = turn.finish_reason == "length"
            # OPE-171: cut off at the output limit with nothing actionable — neither an
            # answer nor an abort, but a reply to nudge past (`_continue_after_cutoff`).
            # The counter resets on any reply that was not cut.
            cut_off = not turn.tool_calls and _is_length_finish(turn.finish_reason)
            if not _is_length_finish(turn.finish_reason):
                self._continuations = 0
            _sanitize_mangled_calls(turn)
            if not turn.tool_calls:
                # One stray `<tool_call>` at the very end of an otherwise finished
                # answer is noise, not a call: drop it and keep the answer.
                cleaned, dangling = strip_dangling_tool_tag(turn.text)
                if dangling and not looks_like_unparsed_tool_call(
                    cleaned, self._offered_tool_schemas()
                ):
                    turn.text = cleaned
            if turn.finish_reason is not None:
                # This model DOES report finish reasons, so from here on its silence means
                # something — see `_abort_reason`. Keyed by model id, so switching to one
                # we've never watched starts the observation over.
                self._finish_reason_seen.add(self.model)
            elapsed = self.clock() - round_started

            # Nothing at all came back — no answer, no tool call. Ending as "completed"
            # here is the same lie the unparsed-call branch below refuses to tell: the GUI
            # shows the thinking text trailing off and the turn just stops, so the user
            # reads a cut-off stream as work that got done (owner report 2026-09-18 — 3.3k
            # of thinking ending on "Write file to …", no file, no error, nothing in the
            # log). Handled BEFORE anything is persisted, so a RETRIED attempt re-sends
            # the history the dead attempt was given — byte-identical unless steering
            # arrived meanwhile, which is deliberately injected into the re-send.
            # A length cut-off is not aborted here (OPE-171): it is persisted below and
            # the model is asked to act, so "length" never reaches `_TURN_ABORTED_TEXT`.
            if not turn.tool_calls and not (turn.text or "").strip() and not cut_off:
                reason = _abort_reason(turn, trust_truncated=self._trusts_truncation())
                if self._may_retry(reason, attempt, retries_used, elapsed):
                    shown_max = min(
                        self._retry_budget(reason, elapsed),
                        _TURN_RETRY_CAP - retries_used,
                    )
                    attempt += 1
                    retries_used += 1
                    yield self._announce_retry(reason, attempt, shown_max, elapsed)
                    if not await self.retry_sleep(_retry_delay(attempt)):
                        self._append_notice("interrupted")
                        yield Event(EventType.INTERRUPTED, {"iterations": iterations})
                        return
                    # Anything the user typed while this call was dying (or during the
                    # backoff) belongs in the prompt the retry sends — they are watching
                    # "retrying…" and correcting course, not queueing for later.
                    if self._steering:
                        self._inject_steering()
                    iterations -= 1  # a retry re-runs the round; it doesn't spend one
                    continue
                self._log_abnormal_turn(
                    "turn_aborted", reason, turn, iterations, elapsed
                )
                if turn.reasoning:
                    # Giving up for good: the thinking the user watched for four minutes
                    # is the only thing this turn produced, so it stays on screen and in
                    # the record. `aborted` makes `_outbound_messages` drop the WHOLE
                    # message — an empty assistant turn re-sent on every later call is
                    # exactly what the retry path above refuses to create.
                    self._add_message(
                        _assistant_message(turn, model=self.model, aborted=True)
                    )
                # Steering queued while the dead turn ran must not be swallowed: nothing
                # else will ever answer it (it isn't in history and never reached the
                # dead-letter box), and held back it silently resurfaces in the MIDDLE of
                # the next turn, after that turn's first answer. It goes in BEFORE the
                # notice so the notice stays the tail: that is what keeps Retry on offer
                # (`_tail_is_retriable_error`), and the re-run then carries the steering
                # the user just sent — which is exactly what they were asking for.
                if self._steering:
                    self._inject_steering()
                message = _TURN_ABORTED_TEXT[reason]
                if attempt:
                    message += _TURN_ABORTED_RETRIED.format(n=attempt)
                self._append_notice(
                    "turn_aborted", message, reason=reason, retries=attempt or None
                )
                yield Event(
                    EventType.ERROR,
                    {
                        "error": message,
                        "error_type": "TurnAborted",
                        "reason": reason,
                        **({"retries": attempt} if attempt else {}),
                    },
                )
                return
            attempt = 0  # this round delivered something; the next one starts fresh

            round_ms = max(0, round(elapsed * 1000))
            turn_llm_ms += round_ms
            wire_timings = getattr(turn, "timings", None)
            if wire_timings is not None:
                r_ttft_ms = wire_timings.ttft_ms
                r_decode_ms = wire_timings.decode_ms
                r_thinking_ms = wire_timings.thinking_ms
            elif first_chunk_at is not None:
                round_ended = round_started + elapsed
                r_ttft_ms = max(0, round((first_chunk_at - round_started) * 1000))
                r_decode_ms = max(0, round((round_ended - first_chunk_at) * 1000))
                if first_reasoning_at is not None:
                    think_end = first_text_at or last_reasoning_at or round_ended
                    r_thinking_ms = max(
                        0, round((think_end - first_reasoning_at) * 1000)
                    )
                else:
                    r_thinking_ms = None
            else:
                r_ttft_ms = None
                r_decode_ms = None
                r_thinking_ms = None

            if turn_ttft_ms is None and r_ttft_ms is not None:
                turn_ttft_ms = r_ttft_ms
            if turn.usage is not None:
                turn_has_usage = True
                turn_usage_totals["input"] += turn.usage.input
                turn_usage_totals["output"] += turn.usage.output
                turn_usage_totals["cache_read"] += turn.usage.cache_read
                turn_usage_totals["cache_write"] += turn.usage.cache_write
                if turn.usage.output > 0 and r_decode_ms is not None and r_decode_ms > 0:
                    turn_decode_tokens += turn.usage.output
                    turn_decode_ms += r_decode_ms

            msg_timings: Optional[dict[str, Any]] = None
            is_final_answer = (
                not turn.tool_calls and not cut_off and not self._steering
            )
            if is_final_answer:
                tool_ms = getattr(self, "_turn_tool_ms", 0)
                total_elapsed_ms = turn_llm_ms + tool_ms + turn_compaction_ms
                tok_per_s = (
                    round(turn_decode_tokens / (turn_decode_ms / 1000.0), 1)
                    if (turn_decode_tokens > 0 and turn_decode_ms >= 20)
                    else None
                )
                built: dict[str, Any] = {}
                if total_elapsed_ms > 0:
                    built["elapsed_ms"] = total_elapsed_ms
                    built["llm_ms"] = turn_llm_ms
                if tool_ms > 0:
                    built["tool_ms"] = tool_ms
                if turn_ttft_ms is not None and (turn_ttft_ms > 0 or total_elapsed_ms > 0):
                    built["ttft_ms"] = turn_ttft_ms
                if turn_decode_ms > 0:
                    built["decode_ms"] = turn_decode_ms
                if tok_per_s is not None:
                    built["tok_per_s"] = tok_per_s
                if turn.reasoning and r_thinking_ms is not None and r_thinking_ms > 0:
                    built["thinking_ms"] = r_thinking_ms
                if turn_has_usage:
                    built["turn_usage"] = dict(turn_usage_totals)
                if built:
                    msg_timings = built
            elif turn.reasoning and r_thinking_ms is not None and r_thinking_ms > 0:
                msg_timings = {"thinking_ms": r_thinking_ms}

            self._add_message(
                _assistant_message(turn, model=self.model, timings=msg_timings)
            )
            payload: dict[str, Any] = {
                "text": turn.text,
                "tool_calls": [tc.name for tc in turn.tool_calls],
            }
            if turn.reasoning:
                payload["reasoning"] = turn.reasoning
            if turn.usage is not None:
                payload["usage"] = {"model": self.model, **turn.usage.as_dict()}
            if msg_timings is not None:
                payload["timings"] = msg_timings
            # Context panel: the window occupancy after this reply landed (never allowed
            # to break a turn — the snapshot is a readout, not part of the answer).
            snapshot = self._safe_context_snapshot()
            if snapshot is not None:
                payload["context"] = snapshot
            if turn.output_limit:
                # The output ceiling the provider sent (OPE-177).
                payload["max_output_tokens"] = turn.output_limit
            yield Event(EventType.ASSISTANT_MESSAGE, payload)

            # Something DID arrive, but it was cut off. It stays (the user has already
            # read it) and the turn carries on — this is a warning appended after the
            # message, not a failure. Deliberately outside the no-tool-calls branch: a
            # turn that hit the ceiling mid-tool-call is exactly how the mangled-arguments
            # path gets fed, and the user deserves to know why the tool got half a call.
            # Membership in _TURN_TRUNCATED_TEXT IS the "was it cut?" test — `_abort_reason`
            # answers "length"/"no_finish" only on a real cut signal and plain "empty"
            # (absent from that table) for every ordinary ending.
            # A reply the engine is about to nudge past (OPE-171) gets the CONTINUATION
            # line instead — "may be incomplete" would be wrong, since the turn goes on.
            cut_reason = _abort_reason(turn, trust_truncated=self._trusts_truncation())
            if cut_reason in _TURN_TRUNCATED_TEXT and not cut_off:
                message = _TURN_TRUNCATED_TEXT[cut_reason]
                self._log_abnormal_turn(
                    "turn_truncated", cut_reason, turn, iterations, elapsed
                )
                self._append_notice("turn_truncated", message, reason=cut_reason)
                yield Event(
                    EventType.TURN_TRUNCATED, {"text": message, "reason": cut_reason}
                )

            if not turn.tool_calls:
                if cut_off and self.messages[-1].get("role") == "assistant":
                    # OPE-171: the cut-off reply just persisted is replayed as a stub from
                    # now on, whatever happens next (see `_outbound_messages`).
                    self.messages[-1]["replay"] = "stub"
                if self._steering:
                    self._inject_steering()
                    continue
                if cut_off:
                    events, stop = self._continue_after_cutoff(turn, iterations, elapsed)
                    for event in events:
                        yield event
                    if stop:
                        return
                    continue
                # The model tried to call a tool and the syntax never parsed — salvage already
                # had its go. Ending as "completed" here would present a half-written call as
                # the answer, which is indistinguishable from the model deciding it was done;
                # the user just sees narration trailing off into stray tags. Fail loudly
                # instead, on the error path so the GUI offers Retry — this is drift, not a
                # deterministic failure, so retrying the same model usually works.
                if looks_like_unparsed_tool_call(turn.text, self._offered_tool_schemas()):
                    message = (
                        f"{self.model} replied with a tool call this endpoint couldn't parse, "
                        "so the turn was stopped rather than answered from a partial call. "
                        "Retry, or switch to a larger model — smaller local models drift off "
                        "the tool-call format, especially with many tools in play."
                    )
                    self._append_notice("error", message)
                    yield Event(
                        EventType.ERROR,
                        {"error": message, "error_type": "UnparsedToolCall"},
                    )
                    return
                yield Event(
                    EventType.TURN_END,
                    {"status": "completed", "iterations": iterations},
                )
                return

            async for event in self._handle_tool_calls(turn.tool_calls):
                yield event

            yield Event(EventType.ITERATION_END, {"iteration": iterations})

            if self._cancel.is_set():
                self._append_notice("interrupted")
                yield Event(EventType.INTERRUPTED, {"iterations": iterations})
                return
            if self._steering:
                self._inject_steering()

    # -- auto-compaction (OPE-27) ------------------------------------------------
    def _local_session_model(self) -> bool:
        """Location of the MAIN model, not of the selected summarizer.

        ProviderRouter treats Ollama and every custom endpoint as self-managed; a plain
        test or third-party provider keeps the original Ollama-prefix behaviour.
        """
        checker = getattr(getattr(self, "provider", None), "is_local_model", None)
        if callable(checker):
            try:
                return bool(checker(self.model))
            except Exception:
                pass
        return _compaction.is_local_model(self.model)

    def _compaction_config(self) -> dict[str, Any]:
        cfg = dict(self.compaction_settings() or {}) if self.compaction_settings else {}
        if not cfg.get("context_window"):
            from .providers.matrix import model_context_windows

            cfg["context_window"] = model_context_windows().get(self.model)
            # getattr guard: some call sites build a bare stub (SimpleNamespace) and call
            # this unbound, so the attribute may be absent even though __init__ sets it.
            catalog_window = getattr(self, "catalog_context_window", None)
            if not cfg["context_window"] and catalog_window is not None:
                # A custom/relay/OpenAI-compatible model the static matrix doesn't carry:
                # its window comes from the catalog (the endpoint's /v1/models metadata),
                # so compaction is driven by what the model actually reports.
                try:
                    cfg["context_window"] = catalog_window(self.model)
                except Exception:
                    pass
            if not cfg["context_window"]:
                # Ollama's window is the num_ctx we send (providers/ollama_context.py),
                # not the 128k guess — compact before that window context-shifts.
                from .providers.ollama_context import context_window_for

                cfg["context_window"] = context_window_for(self.model)
        cfg.setdefault("threshold_pct", _compaction.DEFAULT_THRESHOLD_PCT)
        # The reply's output reservation is carved out of the same window (OPE-177), so the
        # trigger is taken against the usable INPUT budget, not the whole window — a large
        # custom-endpoint max_tokens would otherwise let a prompt hit a 400 before the ratio
        # fires. `model_settings["max_tokens"]` is the configured ceiling (agent.py).
        if "max_output_tokens" not in cfg:
            # getattr guard for the same bare-stub call sites as above.
            cfg["max_output_tokens"] = (getattr(self, "model_settings", None) or {}).get(
                "max_tokens"
            )
        # No `cap_tokens` default: the GUI no longer sets one, so the metadata window alone
        # governs. Only the config.toml / COWORKER_COMPACTION_CAP_TOKENS power-user path
        # supplies a cap (threaded in via compaction_settings()); absent ⇒ no clamp.
        # Self-managed MAIN sessions always use the fixed Cloudflare pool. Saved pins and
        # the old gateway_model preference are intentionally irrelevant here: neither a
        # stale direct-provider id nor the gateway catalog picker can break compaction.
        # Hosted sessions keep their existing pin-or-session-model behaviour.
        pinned = str(cfg.get("model") or "")
        local_session = TurnEngine._local_session_model(self)
        models = (
            list(_compaction.GATEWAY_SUMMARY_MODELS)
            if local_session
            else [pinned or self.model]
        )
        summarizer = models[0]
        cfg["model"] = summarizer
        cfg["fallback_models"] = models[1:]
        cfg["local_session"] = local_session
        cfg["local_summarizer"] = _compaction.is_local_model(summarizer) or (
            local_session and summarizer == self.model
        )
        if cfg["local_summarizer"]:
            cfg.setdefault("summary_max_tokens", _compaction.LOCAL_SUMMARY_MAX_TOKENS)
            cfg.setdefault("summary_timeout", _compaction.LOCAL_SUMMARY_TIMEOUT_S)
        else:
            cfg.setdefault("summary_max_tokens", _compaction.SUMMARY_MAX_TOKENS)
            cfg.setdefault("summary_timeout", _compaction.SUMMARY_TIMEOUT_S)
        return cfg

    def _compaction_due(self) -> bool:
        """The trigger check alone — cheap and side-effect free, so the loop can emit
        the COMPACTING signal before committing to the (slow) summarizer call."""
        cfg = self._compaction_config()
        if cfg.get("enabled") is False:
            return False
        signal = self._last_context_tokens or _compaction.estimate_tokens(
            self._outbound_messages()
        )
        cap = cfg.get("cap_tokens")
        return _compaction.should_compact(
            signal,
            cfg.get("context_window"),
            threshold_pct=float(cfg["threshold_pct"]),
            cap_tokens=int(cap) if cap else None,
            max_output_tokens=cfg.get("max_output_tokens"),
        )

    def _compaction_record(self) -> Optional[dict[str, Any]]:
        """The compaction that just happened, as persisted on the `compacted` notice and
        carried on the COMPACTED event (OPE-170 problem 2): summary text, working state,
        the boundary into the canonical transcript, the summarizer model, and whether it
        was the no-summary trim. Without it a saved session only showed THAT compaction
        happened, not what was kept — the app's session record keeps only the latest
        state, and exported trajectories / run records had nothing at all."""
        state = self.compaction_state
        return state.as_dict() if state is not None else None

    def _write_compaction_transcript(self, state: _compaction.CompactionState) -> None:
        """OPE-186 change 3: keep the compacted turns readable. The verbatim transcript
        up to the boundary goes to a file in the spill folder, and the compacted block
        tells the model where it is, so a detail the summary dropped costs one read
        instead of being lost. No folder configured, or an unwritable one ⇒ no file and
        no mention (`state.transcript_path` stays empty)."""
        if self._tool_result_spill_dir is None:
            return
        try:
            self._tool_result_spill_dir.mkdir(parents=True, exist_ok=True)
            path = (
                self._tool_result_spill_dir
                / f"compacted-transcript-upto-{state.boundary_index:04d}.md"
            )
            path.write_text(
                _compaction.render_transcript(self.messages, state.boundary_index),
                encoding="utf-8",
                errors="replace",
            )
            state.transcript_path = str(path)
        except OSError:
            return
        # The folder joins the session's directories read-only — on first write, not at
        # build time (upstream registers it eagerly, but there it fills with spilled tool
        # results; here it holds only this transcript, and a phantom temp folder listed in
        # every session's directories block would be paid for on every turn). `roots` is
        # the one shared list the file tools, the permission engine and the context
        # injector all read, so appending here is seen by all of them at once.
        roots = getattr(self, "roots", None)
        if isinstance(roots, list) and roots and not any(
            _is_within(self._tool_result_spill_dir, getattr(r, "path", "")) for r in roots
        ):
            from .roots import RootDir

            roots.append(
                RootDir(path=self._tool_result_spill_dir, writable=False, label="tool-output")
            )

    def context_snapshot(self) -> dict[str, Any]:
        """What occupies the model's window right now, for the GUI's Context section.
        `used` is the provider-reported prompt-side total of the latest round trip when
        one exists (estimate fallback otherwise, flagged `estimated`); the category split
        — system prompt / tool schemas / conversation — is always the chars/4 estimate,
        so surfaces must present it as proportion, not as a ledger."""
        msgs = self._outbound_messages()
        system = _compaction.estimate_tokens([m for m in msgs if m.get("role") == "system"])
        convo = _compaction.estimate_tokens([m for m in msgs if m.get("role") != "system"])
        schemas = self.registry.schemas() or []
        tools = len(json.dumps(schemas, ensure_ascii=False)) // 4 if schemas else 0
        reported = int(self._last_context_tokens or 0)
        snapshot: dict[str, Any] = {
            "window": self._compaction_config().get("context_window"),
            "used": reported or (system + tools + convo),
            "estimated": not reported,
            "breakdown": {"system": system, "tools": tools, "messages": convo},
        }
        state = self.compaction_state
        if state is not None:
            snapshot["compaction"] = {
                "created_at": state.created_at,
                "messages": state.boundary_index,
                "trimmed": state.trimmed,
            }
        return snapshot

    def _safe_context_snapshot(self) -> Optional[dict[str, Any]]:
        try:
            return self.context_snapshot()
        except Exception:
            return None

    async def _compact_now(self, *, force: bool = False) -> Optional[str]:
        """Run the compaction policy. Callers gate on `_compaction_due()` (or `force`,
        the overflow path). Returns the user-facing notice text when the outbound view
        changed, else None. Failure policy: a single summarizer gets one retry, while a
        self-managed session tries each fixed gateway model once; attended → Retry / Trim
        prompt; unattended → auto-trim and continue (never park a run on bookkeeping)."""
        cfg = self._compaction_config()
        pct = float(cfg["threshold_pct"])
        cap_raw = cfg.get("cap_tokens")
        cap = int(cap_raw) if cap_raw else None
        window = cfg.get("context_window")
        trigger = _compaction.trigger_tokens(
            window,
            threshold_pct=pct,
            cap_tokens=cap,
            max_output_tokens=cfg.get("max_output_tokens"),
        )
        keep = int(_compaction.KEEP_RECENT_FRACTION * trigger)
        # OPE-189: both budgets scale with the trigger, so lowering it to save tokens can't
        # be undone by a block that keeps spending the freed space.
        user_budget = _compaction.user_message_budget(trigger)
        summary_max = int(
            cfg.get("summary_max_tokens") or _compaction.SUMMARY_MAX_TOKENS
        )
        try:
            summary_timeout = float(
                cfg.get("summary_timeout") or _compaction.SUMMARY_TIMEOUT_S
            )
            if summary_timeout <= 0:
                raise ValueError("compaction timeout must be positive")
        except (TypeError, ValueError):
            summary_timeout = _compaction.SUMMARY_TIMEOUT_S
        model = str(cfg.get("model") or "") or self.model
        local = bool(cfg.get("local_summarizer")) or _compaction.is_local_model(model)
        span_budget = _compaction.span_budget_chars(
            window, summary_max_tokens=summary_max, local=local
        )
        # Local summarizers write the summary and nothing else: thinking at local
        # generation rates is what ate the deadline (compaction.py "local models").
        reasoning_effort = "none" if local else None
        # Observability E4: a summary step, written only if a summary or trim happens (§5.7);
        # its model calls are nested under it.
        summary_step = self._obs.reserve_step()
        tokens_before = self._last_context_tokens
        try:
            notice = await self._compact_with(
                summary_step, force=force, cfg=cfg, trigger=trigger, keep=keep,
                user_budget=user_budget, summary_max=summary_max, model=model,
                summary_timeout=summary_timeout, local=local, span_budget=span_budget,
                reasoning_effort=reasoning_effort,
            )
        except BaseException:
            self._obs.drop_reserved(summary_step)
            raise
        children = self._obs.model_children(summary_step)
        if notice is not None or children:
            trimmed = notice is not None and notice.startswith("Context trimmed")
            self._obs.finish_reserved(
                summary_step, kind="summary", name="trim" if trimmed else "summary",
                status="ok" if notice is not None else "error",
                attrs={"reason": "overflow" if force else "threshold", "tokens_before": tokens_before,
                       "model_step_id": None if trimmed or not children else children[-1]},
                wait_for_tokens_after=notice is not None,
            )
        else:
            self._obs.drop_reserved(summary_step)
        return notice

    async def _compact_with(self, summary_step: Optional[str], *, force: bool, cfg: dict[str, Any],
                            trigger: int, keep: int, user_budget: int, summary_max: int,
                            model: str, summary_timeout: float, local: bool, span_budget: int,
                            reasoning_effort: Optional[str]) -> Optional[str]:
        def _build() -> Optional[_compaction.CompactionState]:
            started = time.perf_counter()
            try:
                return _compaction.build_state(
                    self.messages,
                    provider=_tag_provider(self.provider, purpose="summary", parent=summary_step),
                    model=model,
                    keep_tokens=keep,
                    prior=self.compaction_state,
                    summary_max_tokens=summary_max,
                    summary_timeout=summary_timeout,
                    user_budget_tokens=user_budget,
                    span_budget=span_budget,
                    reasoning_effort=reasoning_effort,
                )
            finally:
                logger.info(
                    "context compaction summarizer call: model=%s local=%s "
                    "span_budget_chars=%d max_tokens=%d timeout=%.0fs elapsed=%.1fs",
                    model,
                    local,
                    span_budget,
                    summary_max,
                    summary_timeout,
                    time.perf_counter() - started,
                )

        async def _build_bounded() -> Optional[_compaction.CompactionState]:
            # The provider timeout stops the HTTP request and SDK retries; wait_for is the
            # provider-independent wall-clock backstop. Cancelling to_thread cannot kill an
            # already-running Python thread, so the request-level timeout is load-bearing.
            return await asyncio.wait_for(
                asyncio.to_thread(_build), timeout=summary_timeout
            )

        state: Optional[_compaction.CompactionState] = None
        # Self-managed sessions try the fixed gateway pool once per model. A single hosted
        # summarizer retains the original first-try-plus-one-retry policy; a local timeout
        # still stops immediately rather than paying for the same deadline twice.
        route = [model, *list(cfg.get("fallback_models") or [])]
        attempts = route if len(route) > 1 else [model, model]

        async def _build_with_failover() -> bool:
            nonlocal model, state
            for index, candidate in enumerate(attempts):
                model = candidate
                try:
                    state = await _build_bounded()
                    return True
                except Exception as exc:
                    logger.warning(
                        "context compaction attempt %d failed for model %s: %s",
                        index + 1,
                        model,
                        exc,
                    )
                    if index + 1 < len(attempts):
                        logger.info(
                            "context compaction switching summarizer to %s",
                            attempts[index + 1],
                        )
                    if local and _compaction.is_timeout_error(exc):
                        break
            return False

        failed = not await _build_with_failover()
        if failed and self.question_asker is not None and self.is_attended and self.is_attended():
            # A stable id makes the Inbox item idempotent across a durable resume (a
            # resumed session must not re-prompt an already-answered card); the attempt
            # suffix keeps each RETRY a fresh item — a fixed id would hit the resolved
            # "Retry" answer at once and spin.
            anchor = sum(1 for m in self.messages if m.get("role") == "user")
            attempt = 0
            while True:
                attempt += 1
                # The "Retry or trim?" question is a wait, nested under the summary (E20).
                wait_step = self._obs.start_step(
                    kind="wait", name="question", parent_step_id=summary_step,
                    attrs={"for_call_id": None, "kind": "question", "attended": True, "where": "session"},
                )
                answer = await self._interruptible(
                    self.question_asker(
                        {
                            "question": (
                                "Context compaction failed — the summarizer couldn't "
                                "condense this session's history. How should I proceed?"
                            ),
                            "options": ["Retry", "Trim oldest 10%"],
                            "allow_text": False,
                            "header": "Compaction",
                        },
                        f"compaction:{anchor}:{attempt}",
                    ),
                    interrupted=None,
                )
                self._obs.end_step(wait_step, attrs={"outcome": "answered" if answer else "interrupted"})
                if not answer or answer.get("answer") != "Retry":
                    break
                # Manual Retry traverses the same pool from its primary again.
                failed = not await _build_with_failover()
                if not failed:
                    break
        if state is not None:
            # OPE-235: the summarizer read every message it summarized, so outside content
            # there may survive in the summary; and the transcript file holds it verbatim.
            state.carries_outside = self._outside_before(state.boundary_index, summarized=True)
            self._write_compaction_transcript(state)
            if state.transcript_path and any(
                m.get("_outside") for m in self.messages[: state.boundary_index]
            ):
                self._agent_files.mark_outside(state.transcript_path)
            self.compaction_state = state
            self._last_context_tokens = None  # stale once the outbound view shrank
            return "Context compacted — earlier turns were summarized"
        if failed or force:
            # Trim far enough that the next iteration does not immediately re-trigger
            # another (failing) summarizer round — see compaction.trim_state.
            trimmed = _compaction.trim_state(
                self.messages,
                prior=self.compaction_state,
                user_budget_tokens=user_budget,
                max_tail_tokens=int(_compaction.TRIM_TARGET_FRACTION * trigger),
            )
            if trimmed is not None:
                # The trim drops its span without summarizing it; only an earlier summary
                # (kept in the block) can still carry outside content.
                trimmed.carries_outside = self._outside_before(trimmed.boundary_index, summarized=False)
                self.compaction_state = trimmed
                self._last_context_tokens = None
                return "Context trimmed — oldest turns dropped (summary unavailable)"
        return None

    def _outside_before(self, boundary: int, *, summarized: bool) -> bool:
        """OPE-235: whether the compacted block for a new boundary carries outside content:
        the earlier summary did, or this compaction summarized a message that brought some
        in. Messages only trimmed away leave nothing behind (the block's mechanical parts
        are the agent's own commands and the user's messages)."""
        prior = self.compaction_state
        if prior is not None and prior.carries_outside:
            return True
        if not summarized:
            return False
        start = prior.boundary_index if prior is not None else 0
        return any(m.get("_outside") for m in self.messages[start:boundary])

    # -- helpers ----------------------------------------------------------------
    def _offered_tool_schemas(self) -> Optional[list[dict[str, Any]]]:
        # Some custom endpoints only parse calls for tools declared in this request.
        return self.registry.schemas(include_held_back=self.model.startswith("custom:")) or None

    async def _astream(self):
        """Bridge the provider's blocking stream generator to the async loop via a
        thread + queue, so text deltas surface live without blocking the event loop.

        Raises `FirstChunkTimeout` when the provider accepts the request and then sends
        nothing at all for `self.first_chunk_timeout` seconds — bounding the wait only,
        not the socket, and only before the first chunk. Raises `StreamBridgeError` on the
        one outcome documented there, and returns quietly on the ordinary Stop.
        """
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        tools = self._offered_tool_schemas()
        model, messages, settings = (
            self.model,
            self._outbound_messages(),
            self.model_settings,
        )
        self._note_context()
        self._note_stamp()
        provider = self.provider
        # Set when THIS stream's consumer leaves, for any reason at all: normal end, Stop,
        # `aclose`/GeneratorExit, cancellation, error. One per stream (never engine state),
        # so an abandoned producer stops pulling the wire instead of draining a whole
        # response into a queue that was thrown away with the generator.
        consumer_gone = threading.Event()
        # When the producer thread actually began pulling the wire, or None while it is
        # still waiting for a slot in the executor. Written once from that thread and read
        # from the loop — a single float assignment, which is why no lock is needed. This
        # is what the first-chunk deadline is measured from; see the branch that reads it.
        started_at: list[Optional[float]] = [None]

        def deliver(item) -> bool:
            """Hand `item` to the consumer's loop; False once that loop has been closed.

            A Stop ends the consumer at once, while this thread can still be inside a
            provider read that nothing interrupts. `explore` closes its child loop without
            waiting for it (tools/subagent.py), so when the read finally returns there may
            be no loop left, and `call_soon_threadsafe` raises on a closed one. Nobody is
            listening by then, so the item is dropped rather than raised: raised, it would
            only land in the executor's future, which nobody reads — and on the error path
            it would replace the provider's own exception.
            """
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:  # the loop is closed; nobody is left to read this
                return False
            return True

        session_hint = str(self.audit_context.get("session_id") or "")

        def produce():
            # "The wire is being pulled from NOW", and the only thing that starts the
            # first-chunk clock. The producer runs on the DEFAULT executor, shared with
            # `_handle_tool_calls`' `to_thread` and dozens of `to_thread` calls in
            # `server/`, so under concurrency this thread can sit in the pool's queue for
            # an unbounded time before it runs at all. Timing that wait as if the provider
            # were slow would invent a timeout and retry into the very queue that caused
            # it — so until this is written, there is no deadline.
            #
            # Written before the call, and claiming no more than that. Providers differ on
            # when they touch the wire: `stream()` is a generator function on OpenAI,
            # Anthropic, Gemini, the AI Gateway and the Responses API (so nothing at all
            # happens until the first `next()` a line below) and a plain function
            # returning an iterator on Bedrock, Vertex and the router. What is true for
            # every one of them at this line is that this thread is RUNNING rather than
            # queued, which is the distinction the deadline needs.
            from .providers.base import session_scope

            started_at[0] = self.clock()
            try:
                with session_scope(session_hint):
                    for chunk in provider.stream(
                        model=model, messages=messages, tools=tools, **settings
                    ):
                        # User pressed Stop, or nobody is reading any more: drop the stream
                        # between chunks (reading either flag from a thread is safe — both are
                        # plain attribute reads, and we only read).
                        if self._cancel.is_set() or consumer_gone.is_set():
                            break
                        if not deliver(("chunk", chunk)):
                            break  # nobody left to read: let go of the stream, like a Stop
            except Exception as exc:  # surfaced to the awaiting consumer
                deliver(("error", exc))
            finally:
                deliver(("done", None))

        loop.run_in_executor(None, produce)
        get_task: Optional[asyncio.Future] = None
        cancel_task: Optional[asyncio.Future] = None
        # `deadline` is the configured first-chunk bound (None switches it off), read once
        # so a mid-stream attribute change can't confuse the arithmetic below. `armed` is
        # what THIS wait is given: the deadline until a chunk arrives, then None forever.
        deadline = self.first_chunk_timeout
        armed: Optional[float] = deadline
        try:
            while True:
                # Race the queue against Stop so a stalled stream (no chunks arriving —
                # the pre-first-token wait, a wedged connection) can't hold the turn, and
                # against the first-chunk deadline while that is still armed.
                if get_task is None:
                    get_task = asyncio.ensure_future(queue.get())
                cancel_task = asyncio.ensure_future(self._cancel.wait())
                done, _ = await asyncio.wait(
                    {get_task, cancel_task},
                    timeout=armed,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                # Five outcomes now (the deadline joined the four), told apart on purpose.
                # Collapsing them into "not the queue, so the user stopped" is what
                # silently dropped the last frame of a stream — reliably the
                # `StreamChunk(turn=…)`, since that one always arrives after a wait — and
                # handed the turn an empty answer instead.
                stop_failed = (
                    cancel_task.exception()
                    if cancel_task in done and not cancel_task.cancelled()
                    else None
                )
                cancel_task.cancel()
                if stop_failed is not None:
                    get_task.cancel()
                    raise stop_failed
                if get_task in done:
                    kind, payload = get_task.result()
                    get_task = None
                    if kind == "chunk":
                        if armed is not None:
                            began = started_at[0]
                            waited = self.clock() - began if began is not None else 0.0
                            # Against the configured deadline, never against `armed` —
                            # `armed` may be the remainder of a re-armed wait.
                            if waited > (deadline or 0.0) * _SLOW_FIRST_CHUNK_FRACTION:
                                # Telemetry only, and the reason it is here rather than in
                                # the timeout branch: what a between-chunks deadline would
                                # have to be set to is knowable only from streams that DID
                                # answer, slowly. Nothing branches on it.
                                logger.info(
                                    "slow_first_chunk: session=%s model=%s "
                                    "elapsed=%.1fs",
                                    self.audit_context.get("session_id") or "-",
                                    self.model,
                                    waited,
                                )
                        # Disarmed for the rest of the stream — any chunk counts, thinking
                        # text included. Nothing bounds the gaps between chunks.
                        armed = None
                        yield payload
                        continue
                    if kind == "error":
                        raise payload
                    return
                # Neither task finished, so `asyncio.wait`'s own timeout expired — the one
                # way `done` can be empty, and the only way the first-chunk deadline can
                # fire. This HAS to be asked before the `StreamBridgeError` below: that one
                # is reached by falling through, so a deadline that fired here would
                # otherwise be reported as "a second turn was started on this engine",
                # which is a different bug with a different fix and no automatic retry.
                if not done:
                    began = started_at[0]
                    waited = self.clock() - began if began is not None else 0.0
                    if began is None or waited < deadline:
                        # Either the producer is STILL QUEUED in the shared default
                        # executor — nothing has been asked of the provider, so there is
                        # nothing to time yet — or it got its slot part-way through this
                        # wait, and what is owed is the rest of ITS clock, not another
                        # whole deadline. Either way, wait again.
                        #
                        # The queue task is dropped and remade rather than carried: a
                        # pending `Queue.get()` leaves the item in the queue, so nothing
                        # is lost, and it cannot be left registered or the next
                        # `put_nowait` would wake an orphan that nobody is awaiting. It is
                        # provably still pending here — `asyncio.wait` returned with it
                        # unfinished and no await has run since.
                        get_task.cancel()
                        get_task = None
                        armed = deadline if began is None else max(deadline - waited, 0.0)
                        if began is None:
                            # The one arm of the five that neither raises, returns nor
                            # yields, and the only one with no bound: while the shared
                            # pool stays full this re-arms forever, which is once again a
                            # spinner with an empty server log — the exact failure this
                            # whole block was added to end. One line at INFO keeps it
                            # findable, and it can repeat at most once per deadline.
                            logger.info(
                                "first_chunk_deadline_waiting_on_executor: "
                                "session=%s model=%s",
                                self.audit_context.get("session_id") or "-",
                                self.model,
                            )
                        continue
                    get_task.cancel()
                    logger.info(
                        "first_chunk_timeout: session=%s model=%s waited=%.1fs",
                        self.audit_context.get("session_id") or "-",
                        self.model,
                        waited,
                    )
                    # Whole seconds for the ordinary case (the default is 120), two
                    # decimals below one — a deadline set in milliseconds must not report
                    # itself as "sent nothing for 0s".
                    shown = f"{waited:.0f}" if waited >= 1 else f"{waited:.2f}"
                    raise FirstChunkTimeout(
                        f"{self.model} accepted the request but sent nothing for "
                        f"{shown}s — the connection looks wedged. "
                        f"({_FIRST_CHUNK_TIMEOUT_ENV})"
                    )
                get_task.cancel()
                if self._cancel.is_set():
                    return  # interrupted — the producer exits on its own next chunk
                raise StreamBridgeError(
                    "the model stream ended without delivering a turn and without a stop "
                    "signal"
                )
        finally:
            # Whatever the exit — return, raise, Stop, `aclose`, cancellation — tell the
            # producer nobody is reading and leave no waiter registered on the stop flag.
            # Nothing awaits here: a `finally` that awaits during GeneratorExit is an error.
            consumer_gone.set()
            for task in (get_task, cancel_task):
                if task is not None and not task.done():
                    task.cancel()

    async def _handle_tool_calls(
        self, tool_calls: list[ToolCall]
    ) -> AsyncIterator[Event]:
        """Run one assistant turn's tool calls: authorize all of them first (sequentially —
        approval prompts are interactive), then execute. Low-risk calls (reads, searches)
        run concurrently; everything else runs one at a time in call order."""
        # Auto-Approve: fire the reviewer for every call that will need it, all at once,
        # BEFORE the sequential authorize loop (spec §8.6 — one action per request, sent
        # concurrently; the wall-clock cost of reviewing N calls is one round-trip, and a
        # verdict physically cannot land on the wrong action). The loop below stays
        # sequential because approval cards are interactive and must reach the human one
        # at a time, in call order.
        self._shell_cleared_in_batch = False
        rev_started = self.clock()
        # Each call's position in the model's list for this reply (canonical step order).
        ids = {tc.id for tc in tool_calls}
        listed = next(
            (m["tool_calls"] for m in reversed(self.messages)
             if m.get("role") == "assistant" and m.get("tool_calls")
             and ids & {tc.get("id") for tc in m["tool_calls"]}),
            [],
        )
        order = [tc.get("id") for tc in listed] or [tc.id for tc in tool_calls]
        self._call_index = {cid: i for i, cid in enumerate(order) if cid}
        await self._preconsult_reviewer(tool_calls)
        self._turn_tool_ms = getattr(self, "_turn_tool_ms", 0) + max(
            0, round((self.clock() - rev_started) * 1000)
        )
        cleared: list[ToolCall] = []
        for tool_call in tool_calls:
            if self._cancel.is_set():
                # Stopped: every remaining call still gets an answer (no orphans).
                yield self._interrupted_tool(tool_call)
                continue
            yield Event(
                EventType.TOOL_PROPOSED,
                # The id lets a surface pair this proposal with its own finished event
                # (OPE-238): two same-named calls in one batch must not swap results.
                {"name": tool_call.name, "arguments": tool_call.arguments, "tool_call_id": tool_call.id},
            )
            self._audit(tool_call, stage="proposed")
            if _is_mangled(tool_call):
                # The arguments never parsed as JSON (a `{"_raw": …}` fallback from the
                # provider). Executing would produce a bare parameter error the model
                # misreads — seen in the field as an endless "wrong parameter" retry
                # loop. Answer with the ACTUAL diagnosis instead.
                yield self._mangled_tool(tool_call)
                continue
            # `request_directory` and `propose_plan` are interactive: the user decides
            # out-of-band and that decision IS the consent, so they skip the
            # permission/registry path.
            if tool_call.name == "request_directory":
                async for event in self._handle_directory_request(tool_call):
                    yield event
                continue
            if tool_call.name == "request_tool":
                async for event in self._handle_tool_request(tool_call):
                    yield event
                continue
            if tool_call.name == "propose_plan":
                async for event in self._handle_plan_proposal(tool_call):
                    yield event
                continue
            if tool_call.name == "propose_team":
                async for event in self._handle_team_proposal(tool_call):
                    yield event
                continue
            if tool_call.name == "propose_work_items":
                async for event in self._handle_items_proposal(tool_call):
                    yield event
                continue
            if tool_call.name == "ask_user":
                async for event in self._handle_ask_user(tool_call):
                    yield event
                continue
            allowed = False
            async for item in self._authorize(tool_call):
                if isinstance(item, Event):
                    yield item
                else:
                    allowed = item
            if allowed:
                cleared.append(tool_call)
                if tool_call.name == "run_shell":
                    self._shell_cleared_in_batch = True

        concurrent = (
            [tc for tc in cleared if self._parallel_safe(tc)]
            if len(cleared) > 1
            else []
        )
        serial = [tc for tc in cleared if tc not in concurrent]

        if concurrent:
            if self._cancel.is_set():
                # Stopped before this batch was dispatched: give every call in it the
                # same stop-path answer the serial loop below gives its own calls —
                # don't gather the batch.
                for tool_call in concurrent:
                    yield self._interrupted_tool(tool_call)
            else:
                for tool_call in concurrent:
                    yield Event(EventType.TOOL_STARTED, {"name": tool_call.name, "tool_call_id": tool_call.id})
                    self._audit(tool_call, stage="started")
                batch_started = self.clock()
                outcomes = await asyncio.gather(
                    *[self._run_tool(tc) for tc in concurrent]
                )
                self._turn_tool_ms = getattr(self, "_turn_tool_ms", 0) + max(
                    0, round((self.clock() - batch_started) * 1000)
                )
                for tool_call, outcome in zip(concurrent, outcomes):
                    if outcome is None:
                        yield self._abandoned_tool(tool_call)
                    else:
                        yield self._record_result(tool_call, *outcome)

        for tool_call in serial:
            if self._cancel.is_set():
                yield self._interrupted_tool(tool_call)
                continue
            yield Event(EventType.TOOL_STARTED, {"name": tool_call.name, "tool_call_id": tool_call.id})
            self._audit(tool_call, stage="started")
            tool_started = self.clock()
            outcome = await self._run_tool(tool_call)
            self._turn_tool_ms = getattr(self, "_turn_tool_ms", 0) + max(
                0, round((self.clock() - tool_started) * 1000)
            )
            if outcome is None:
                yield self._abandoned_tool(tool_call)
            else:
                yield self._record_result(tool_call, *outcome)

    # -- running one authorized call, and not waiting forever for it -------------------

    async def _run_tool(self, tool_call: ToolCall) -> Optional[tuple[Any, str]]:
        """Execute one authorized call and return its `(result, status)`, or None when
        the turn was stopped and this call's tool is one we stop WAITING for.

        Tools that are not abandonable keep exactly the old behaviour: the turn waits for
        the thread, however long it takes.
        """
        if not self._abandonable(tool_call):
            return await asyncio.to_thread(self._execute_sync, tool_call)
        return await self._run_tool_interruptibly(tool_call)

    def _abandonable(self, tool_call: ToolCall) -> bool:
        """Whether Stop may stop WAITING for this tool instead of waiting it out.

        Abandoning a wait does not stop the tool — the thread runs to completion and its
        result is thrown away — so it is only ever safe where the discarded result is the
        whole loss. That is what the classification is asked for: `RiskClass.READ` (plus
        the two read-only network tools, which classify EGRESS because the model chooses
        their destination — the gate cares about the outbound query, this does not).

        Three deliberate exclusions inside that set:

        * Tools that stop THEMSELVES and come back with a truthful result when they do:
          MCP calls, whose future is cancelled by an interrupt hook (coworker/mcp/tools.py)
          and which come back as interrupted within the same stop, and the ones named in
          `_SELF_INTERRUPTING_TOOLS`. Abandoning the wait would win that race and replace
          an accurate "interrupted by user" with "result unavailable". `all` is the manual
          override that gives that distinction up — along with every other exclusion here:
          under `all` a `write_file` or a `run_shell` is abandoned too, which does not
          stop it, only stops anyone finding out how it went. That is the user's explicit
          choice, made by setting the environment variable; `auto` never does it.
        * Tools that classify READ but change state which outlives the turn:
          `_SIDE_EFFECTING_READS` by name, `_SIDE_EFFECTING_READ_CATEGORIES` by category.
          `classify` returns READ as a FALLBACK for anything it does not know that
          declares no approval, so without these the invariant this path rests on —
          discarding the result is the WHOLE loss — would simply be false for them. See
          those constants for the enumeration and for how it was obtained. Most are fast
          enough that excluding them costs Stop nothing; the browser tools and the
          connector reads are not, and are excluded anyway.

        What SURVIVES, after every member of the `cowork` persona's registry was walked
        one at a time (2026-09-22) against three questions — does it hold a process-wide
        or cross-session executor, lock or singleton; does either path write shared state,
        a registry, a cursor, a cache or a file; is its runtime uncapped — is a short and
        deliberately dull list: `read_file`, `grep`, `list_files` (local reads; `grep`'s
        ripgrep child is capped by `subprocess.run(timeout=30)`) and `web_fetch`,
        `web_search` (one private `httpx.Client` per call, 20 s timeouts, nothing
        written). `propose_plan` and `request_directory` answer yes here too but never
        arrive: `_handle_tool_calls` intercepts both by name and `continue`s before a call
        can be cleared for execution, so `_run_tool` never sees them.

        `read_spreadsheet`/`read_document` (tools/office.py, tools/document.py, added
        2026-09-28) answer the same three questions the same way as `read_file`: no
        lock/singleton, no shared-state write, and a runtime bounded by the SAME kind of
        cap `read_file` itself relies on — a 50 MB file-size ceiling checked before either
        library opens the file, plus a capped row/block window on the way out. That is at
        least as bounded as `read_file`, which has no file-size cap at all and scans a
        whole text file's line count on every call; if an unbounded scan of a local file is
        acceptable for `read_file`, a size-capped one is too.

        The set is therefore only as good as the enumeration: a NEW tool that classifies
        READ and quietly mutates something joins it automatically unless it lands in one
        of the excluded categories. Making that structural rather than vigilant would mean
        an explicit allowlist instead of a fallback classification, which is a larger
        change than this one.
        """
        mode = _abandon_mode()
        if mode == "none":
            return False
        if mode == "all":
            return True
        spec = self.registry.get(tool_call.name)
        metadata = spec.metadata if spec else None
        category = getattr(metadata, "category", "")
        if category == "mcp" or tool_call.name in _SELF_INTERRUPTING_TOOLS:
            return False
        if (
            category in _SIDE_EFFECTING_READ_CATEGORIES
            or tool_call.name in _SIDE_EFFECTING_READS
        ):
            return False
        if tool_call.name in _ABANDONABLE_EGRESS_TOOLS:
            return True
        return (
            classify(tool_call.name, metadata, self.permissions.risk_overrides)
            is RiskClass.READ
        )

    async def _run_tool_interruptibly(
        self, tool_call: ToolCall
    ) -> Optional[tuple[Any, str]]:
        """`_execute_sync` in a worker thread, racing the turn's Stop flag. Returns the
        tool's `(result, status)` when the tool wins, None when Stop does.

        Deliberately NOT `_interruptible`, and deliberately not cancelling the task:
        `task.cancel()` does nothing to a thread. Measured 2026-09-22 (scratchpad probe
        `itc_probe3.py`, since deleted): the awaiter got `CancelledError` immediately while
        the thread body ran to the end, and an exception the body raised after that was
        swallowed with no "never retrieved" warning at all. So the task is kept and given a
        done-callback instead — that callback is the only thing that ever hears from an
        abandoned tool again.
        """
        task = asyncio.ensure_future(asyncio.to_thread(self._execute_sync, tool_call))
        cancel_wait = asyncio.ensure_future(self._cancel.wait())
        try:
            done, _ = await asyncio.wait(
                {task, cancel_wait}, return_when=asyncio.FIRST_COMPLETED
            )
            if cancel_wait in done and not cancel_wait.cancelled():
                failure = cancel_wait.exception()
                if failure is not None:
                    # The Stop wait FAILING is not the user pressing Stop — the 2026-09-18
                    # defence. Read as one, it would throw away the result of a tool
                    # nobody stopped. The RESOLUTION here is deliberately not
                    # `_interruptible`'s, which cancels the task and re-raises: re-raising
                    # would come out of `_handle_tool_calls` with this call already
                    # announced and no tool result written, i.e. the orphaned tool_call
                    # this file exists to prevent. Falling back instead to the behaviour
                    # that needs no stop signal at all — wait the tool out, as before this
                    # change — costs only the latency the failure was going to cost anyway.
                    logger.warning(
                        "session %s: the stop signal failed while %s was running (%s: %s);"
                        " waiting for the tool instead of abandoning it",
                        self.audit_context.get("session_id") or "-",
                        tool_call.name,
                        type(failure).__name__,
                        failure,
                    )
                    return await task
            # The tool winning outranks Stop landing in the same pass: a finished call has
            # a real result and there is nothing to gain from discarding it.
            if task in done:
                return task.result()
            self._abandon_tool_wait(tool_call, task)
            return None
        finally:
            cancel_wait.cancel()

    def _abandon_tool_wait(self, tool_call: ToolCall, task: "asyncio.Future") -> None:
        """Let go of `task`: nothing will read its result, and the only trace the thread
        leaves when it finally finishes is a log line plus an audit record.

        The done-callback must NOT touch conversation state. By the time it runs the turn
        has ended, `_abandoned_tool` has already written this call's tool result, and a
        late `_record_result` would append a SECOND result for the same tool_call_id (and
        record artifacts for a call the user stopped).

        It also fires in a shape where the thread is NOT over, so nothing below may assume
        it is. A loop shutting down with this task still pending CANCELS it first:
        `explore`'s runner cancels every leftover task and gathers them on the still-live
        loop before closing it (`_cancel_leftover_tasks`, tools/subagent.py). Measured
        2026-09-22 on this branch (scratchpad probe, since deleted; pinned by
        `test_a_torn_down_abandoned_tool_is_not_logged_as_finished`): the callback ran
        during that teardown with `fut.cancelled()` true, and the tool body went on for
        another second. Corrected here, because the branch's first version of this
        docstring said a closed loop covered that case — it does not, cancellation gets
        there first. Three consequences, accepted rather than fixed: the live counter is
        given back early, the elapsed time stops at the cancellation instead of at the
        thread's end, and `_tool_started_at` may be popped before the thread stamps it.

        A loop that is already CLOSED is the third shape and runs no callback at all
        (`asyncio.futures._call_set_state` returns early on `dest_loop.is_closed()` — read
        in this venv's CPython 3.13); there the counter is never given back. Between them
        that is why the whole body is wrapped and why the counter is only an indication.
        """
        session = self.audit_context.get("session_id") or "-"
        started = self._tool_started_at.get(tool_call.id)
        global _abandoned_live, _abandoned_warned
        pool = _default_thread_pool_size()
        with _abandoned_lock:
            _abandoned_live += 1
            live = _abandoned_live
            warn_pressure = not _abandoned_warned and live > pool // 2
            if warn_pressure:
                _abandoned_warned = True
        if warn_pressure:
            # Naming the consequence, because the symptom it produces is unreadable
            # otherwise. That pool is not only the tool pool: `_astream` submits the
            # provider's stream producer to the SAME default executor
            # (`loop.run_in_executor(None, produce)`), so a saturated pool delays the next
            # MODEL call, not just the next tool — and the first-chunk clock does not
            # start until the producer is actually running, which is what
            # `first_chunk_deadline_waiting_on_executor` logs.
            logger.warning(
                "%d tool threads are running with nobody waiting for them; the default "
                "thread pool holds %d and the provider's stream producer shares it, so "
                "further work — including the next model call — may queue behind them",
                live,
                pool,
            )

        def _finished(fut: "asyncio.Future") -> None:
            try:
                global _abandoned_live, _abandoned_warned
                with _abandoned_lock:
                    _abandoned_live -= 1
                    if _abandoned_live <= 0:
                        # Re-arm. The warning is about a BURST of abandoned threads; a
                        # one-shot that is never reset would report the first burst in the
                        # life of the process and stay silent through every later one.
                        _abandoned_warned = False
                detail = _abandoned_outcome(fut)
                elapsed = (time.time() - started) if started is not None else None
                age = f"{elapsed:.1f}s" if elapsed is not None else "an unknown time"
                if fut.cancelled():
                    # The loop is being torn down under a thread that is still running.
                    # Saying "finished" here would be false, and `age` measures only up to
                    # the cancellation.
                    logger.warning(
                        "session %s: abandoned tool %s was let go %s in, with its thread "
                        "still running; whatever it returns is discarded unread",
                        session,
                        tool_call.name,
                        age,
                    )
                    reason = "let go while still running; its loop was shutting down"
                else:
                    logger.warning(
                        "session %s: abandoned tool %s finished after %s with nobody "
                        "waiting; its result (%s) was discarded",
                        session,
                        tool_call.name,
                        age,
                        detail,
                    )
                    reason = f"finished after the turn stopped waiting; {detail}"
                self._audit(
                    tool_call,
                    stage="abandoned_exit",
                    status="abandoned",
                    reason=reason,
                )
                # `_execute_sync` stamps `_tool_started_at` from inside the thread, so the
                # stamp can land AFTER `_abandoned_tool` popped it. Where the tool really
                # finished, this is the pop guaranteed to find it; on the cancelled path
                # the thread may stamp it after this runs, and that one entry is left
                # behind on an engine that is being torn down with its loop anyway.
                self._tool_started_at.pop(tool_call.id, None)
            except Exception:  # pragma: no cover - a callback must never raise on the loop
                pass

        task.add_done_callback(_finished)

    def _abandoned_tool(self, tool_call: ToolCall) -> Event:
        """The stop-path answer for a call whose thread we stopped waiting for.

        `executed: true` is the load-bearing field. The tool very likely DID run (and may
        still be running); a plain "not executed" here would invite the model to re-run a
        call that already happened the moment the conversation continues.
        """
        result = {
            "error": "tool result unavailable",
            "reason": (
                "stopped waiting for the tool; it may have completed after the stop"
            ),
            "executed": True,
        }
        message = _tool_result_message(tool_call, result)
        # The GUI rebuilds its tool cards from the transcript after a reload, and there it
        # has only the stored message to go on — the `tool_finished` event that carried
        # `status: "abandoned"` is long gone. Without this sidecar the card came back
        # green (`itemsFromMessages.ts` defaults every replayed step to "ok"), telling the
        # user the call succeeded. `_display` is display-only metadata: `_outbound_messages`
        # strips it, so no model ever sees it.
        message["_display"] = {"status": "abandoned"}
        self._add_message(message)
        # Same side tables `_record_result` clears, cleared here for the same reason: they
        # are keyed by tool_call.id and nothing else will ever come back for this one.
        self._approval_origins.pop(tool_call.id, None)
        self._standing_notes.pop(tool_call.id, None)
        self._tool_started_at.pop(tool_call.id, None)
        self._audit(
            tool_call,
            stage="finished",
            status="abandoned",
            reason="stopped waiting for the tool",
        )
        return Event(
            EventType.TOOL_FINISHED,
            {
                "name": tool_call.name,
                "tool_call_id": tool_call.id,
                "status": "abandoned",
                "reason": "stopped waiting",
                "result_preview": _preview(result),
            },
        )

    def _mangled_tool(self, tool_call: ToolCall) -> Event:
        """Answer a tool call whose arguments never parsed, with the real diagnosis.

        Two causes, two different cures — and the model can only pick the right one if
        the error says which happened. Truncation (`finish_reason == "length"`) means
        "same content, smaller pieces"; plain bad JSON means "re-send with the declared
        parameters". Either way the raw text is NOT replayed into history: a stored
        `{"_raw": …}` call reads as a worked example and teaches the model to emit
        `_raw` on purpose (observed 2026-08-15), on top of re-sending the junk tokens
        every turn."""
        if self._turn_truncated:
            reason = (
                "your tool-call arguments were cut off by the output-token limit before "
                "they finished streaming — the tool never received them. Produce the same "
                "content in smaller pieces: several calls that each write or append a "
                "section, keeping each call's content well under the limit. Do not retry "
                "the identical oversized call."
            )
        else:
            reason = (
                "your tool-call arguments did not parse as a JSON object, so the tool "
                "received nothing. `_raw` is not a parameter — it is the unparsed text of "
                "the failed call. Re-issue the call using the tool's declared parameters."
            )
        self._add_message(_tool_error_message(tool_call, reason))
        self._audit(tool_call, stage="finished", status="error", reason=reason)
        return Event(
            EventType.TOOL_FINISHED,
            {"name": tool_call.name, "tool_call_id": tool_call.id, "status": "error", "reason": reason},
        )

    def _interrupted_tool(self, tool_call: ToolCall) -> Event:
        """The stop-path answer for a call that will not run: a tool-error result in the
        history (hosted chat templates reject orphaned tool_calls, and durable-resume
        would otherwise re-prompt it) + the finished event for the tool card."""
        self._add_message(_tool_error_message(tool_call, "interrupted by user"))
        self._audit(
            tool_call, stage="finished", status="interrupted", reason="user stop"
        )
        return Event(
            EventType.TOOL_FINISHED,
            {"name": tool_call.name, "tool_call_id": tool_call.id, "status": "interrupted", "reason": "stopped"},
        )

    def _parallel_safe(self, tool_call: ToolCall) -> bool:
        # Only metadata-declared low-risk tools (reads, searches, git queries) run
        # concurrently; writes, shell, and anything unannotated stay strictly ordered.
        spec = self.registry.get(tool_call.name)
        metadata = spec.metadata if spec else None
        return getattr(metadata, "risk_level", "") == "low" and not getattr(
            metadata, "requires_approval", False
        )

    # -- Auto-Approve reviewer (spec Part 8) ----------------------------------------

    def _reviewer_active(self) -> bool:
        """The reviewer is consulted only when ALL of these hold. Any miss ⇒ today's
        behaviour (the card). Attended is required explicitly: `is_attended` unset counts
        as NOT attended, so automations — which never set it — can never be reviewed
        (§1.5: the mode is attended-only)."""
        from .permissions import Mode

        return (
            self.reviewer is not None
            and self.permissions.mode is Mode.AUTO_APPROVE
            and self.is_attended is not None
            and self.is_attended()
            and self._reviewer_denials < _REVIEWER_TRIP
        )

    def _user_history(self) -> tuple[str, list[dict[str, Any]]]:
        """(current request, earlier user messages) — the user's own words only, extracted
        mechanically (§8.2). Never agent output, never tool results, never a summary.

        `ask_user` answers are merged in from `_ask_replies` (captured as they arrived, not
        parsed out of tool envelopes), tagged `is_reply` so `render_history` prints the
        "[reply to a question the agent asked]" marker the §8.3 instructions already know
        how to weigh. A reply is always HISTORY, never the current request — "ok proceed"
        must not become the headline the action is judged against.

        Attachments collapse to neutral markers via `reviewer_text` (§4.4): the reviewer
        learns a file was attached, never what it says — an attachment body is
        outside-authored text riding a user turn."""
        from .attachments import reviewer_text

        texts: list[str] = []
        for msg in self.messages:
            if msg.get("role") != "user":
                continue
            text = reviewer_text(msg.get("content"))
            if text:
                texts.append(text)
        if not texts:
            return "", [
                {"text": t, "is_reply": True, **({"question": q} if q else {})}
                for _, t, q in self._ask_replies
            ]
        history: list[dict[str, Any]] = []
        for i, t in enumerate(texts[:-1], start=1):
            history.append({"text": t})
            history.extend(
                {"text": r, "is_reply": True, **({"question": q} if q else {})}
                for a, r, q in self._ask_replies
                if a == i
            )
        # Replies captured during the current turn (anchor == len(texts)) — or after an
        # anchor message that was itself empty/skipped — land at the tail, so a same-turn
        # consent is already visible to the reviewer for the very next action.
        history.extend(
            {"text": r, "is_reply": True, **({"question": q} if q else {})}
            for a, r, q in self._ask_replies
            if a >= len(texts)
        )
        return texts[-1], history

    def _downloaded_target(self, tool_call: ToolCall) -> Optional[Any]:
        """A file this call would run that the agent DOWNLOADED this session, or None.
        Fetch-then-execute has no quiet legitimate form, so it reaches a person over both
        the reviewer and any command allowlist (OPE-114 §1)."""
        match = self._agent_files.match(
            tool_call.name, tool_call.arguments, step=self._step
        )
        return match if match is not None and match.downloaded else None

    def _provenance(self, tool_call: ToolCall) -> str:
        """One line naming a file this call would run that the agent itself created, or ""
        (§8.2). Fixed vocabulary — never file contents, never outside-authored text, so the
        no-untrusted-content rule holds."""
        match = self._agent_files.match(
            tool_call.name, tool_call.arguments, step=self._step
        )
        return match.render() if match else ""

    def current_shell_cwd(self) -> Optional[str]:
        """OPE-232 / OPE-234: the persistent shell's current folder, or None when it cannot be known
        for the call being checked: no shell, or a shell command already cleared in this
        batch may move it before this one runs."""
        if self._shell_cleared_in_batch:
            return None
        executor = getattr(self, "executor", None)
        cwd = getattr(executor, "cwd", None) if executor is not None else None
        return str(cwd) if cwd else None

    def _outside_in_context(self) -> bool:
        """OPE-235: whether content from outside is still in what the agent is sent: a tool
        result marked `_outside` after the compaction boundary, or a compacted summary that
        was written from one. Outside text can carry instructions for as long as the agent
        can see it, so the line lasts exactly that long."""
        state = self.compaction_state
        start = 0
        if state is not None and 0 < state.boundary_index < len(self.messages):
            if state.carries_outside:
                return True
            start = state.boundary_index
        return any(m.get("_outside") for m in self.messages[start:])

    def _shell_cwd(self) -> Optional[str]:
        executor = getattr(self, "executor", None)
        cwd = getattr(executor, "cwd", None) if executor is not None else None
        return str(cwd) if cwd else None

    def _facts_kw(
        self, tool_call: ToolCall, request: str, history: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """OPE-235: what code can check about this call, as `{"facts": [...]}` for the
        reviewer, or {} when there is nothing to say (so reviewers that predate facts keep
        working). Fixed vocabulary (review_facts.py); a failure here never blocks a review."""
        try:
            from .permissions import write_paths
            from .risk import WRITE_TOOLS

            targets: list[Path] = []
            if tool_call.name in WRITE_TOOLS:
                paths, _located = write_paths(tool_call.name, tool_call.arguments or {})
                targets = [self.permissions._candidate(p) for p in paths]
            spec = self.registry.get(tool_call.name)
            facts = review_facts.compute_facts(
                tool_call.name,
                tool_call.arguments or {},
                user_texts=[request, *(str(h.get("text", "")) for h in history)],
                external_read=self._outside_in_context(),
                write_targets=targets,
                metadata=spec.metadata if spec else None,
                egress_host=self.permissions.egress_host,
                cwd=self.permissions._shell_base(),
            )
        except Exception:  # noqa: BLE001 - facts inform the reviewer, never gate it
            facts = []
        # OPE-237: one fixed line, matched by code; the plan's text never travels.
        # Only when the action IS a step: an action outside the plan gets exactly
        # the facts it would get without one (a "not in the plan" line made the
        # reviewer refuse harmless extras, found live 26 Oct 2026).
        if self._is_approved_plan_step(tool_call.name, tool_call.arguments or {}):
            facts = [*facts, review_facts.PLAN_STEP]
        return {"facts": facts} if facts else {}

    def _is_approved_plan_step(self, tool_name: str, arguments: dict[str, Any]) -> bool:
        """Whether this exact call is a step of the plan the user approved (OPE-237)."""
        if not self._approved_plan:
            return False
        try:
            return bool(plan_steps.match_step(
                self._approved_plan,
                tool_name,
                arguments or {},
                resolve=self.permissions._candidate,
                egress_host=self.permissions.egress_host,
                # A command's paths are judged from the shell's folder (OPE-232); when it
                # cannot be known, no shell action is a step.
                shell_base=self.permissions.shell_cwd,
            ))
        except Exception:  # noqa: BLE001 - a step that cannot be checked does not match
            return False

    async def _preconsult_reviewer(self, tool_calls: list[ToolCall]) -> None:
        """Fire one reviewer request per call that will escalate, all concurrently, and
        park the verdicts for `_authorize` to consume. One action per request — there is
        no verdict list to pair back, so a verdict cannot land on the wrong action (§8.6).
        Skips calls the gate already decides (allow or hard-deny): the reviewer only ever
        sees what would otherwise become an approval card (§1.2)."""
        if not self._reviewer_active() or not tool_calls:
            return
        interactive = {"request_directory", "propose_plan", "ask_user"}
        pending: list[ToolCall] = []
        for tool_call in tool_calls:
            if tool_call.name in interactive or tool_call.id in self._reviewer_verdicts:
                continue
            spec = self.registry.get(tool_call.name)
            if spec is None:
                continue
            decision = self.permissions.evaluate(
                tool_call.name, tool_call.arguments, spec.metadata
            )
            # human_only asks never reach the reviewer — same rule as `_authorize`.
            if (
                not decision.allowed
                and decision.needs_user
                and not decision.human_only
                and self._downloaded_target(tool_call) is None
            ):
                pending.append(tool_call)
        if not pending:
            return
        request, history = self._user_history()
        verdicts = await asyncio.gather(
            *[
                self._recorded_review(
                    self.reviewer, tc,
                    request=request,
                    history=history,
                    tool_name=tc.name,
                    arguments=tc.arguments,
                    provenance=self._provenance(tc),
                    **self._facts_kw(tc, request, history),
                )
                for tc in pending
            ]
        )
        for tc, verdict in zip(pending, verdicts):
            self._reviewer_verdicts[tc.id] = verdict

    async def _recorded_review(self, reviewer: Any, tool_call: ToolCall, *, shadow: bool = False,
                               **review_kw: Any) -> Any:
        """One auto-approver check, recorded as its own step (observability E12, §5.5),
        linked to the tool call by `call_id`; the reviewer's model call is nested in it."""
        kind = "session_model"
        step_id = self._obs.start_step(
            kind="auto_approver", name=tool_call.name, call_id=tool_call.id, shadow=shadow,
            attrs={"mode": "shadow" if shadow else "live",
                   "reviewer": {"kind": kind, "external": kind != "session_model",
                                "model": getattr(reviewer, "model", None) if kind == "session_model" else None}},
        )
        if step_id is not None and _accepts_view(reviewer):
            # The reviewer's own model call is recorded through the engine's view, nested
            # under this check's step (E12, E23).
            review_kw["view"] = _tag_provider(getattr(reviewer, "provider", None) or self.provider,
                                              parent=step_id, call_id=tool_call.id,
                                              shadow=shadow, purpose="auto_approver")
        try:
            verdict = await reviewer.review(**review_kw)
        except BaseException:
            self._obs.end_step(step_id, status="error", attrs={"result": "could_not_run"})
            raise
        if step_id is not None:
            failed = bool(getattr(verdict, "error", False))
            result = "could_not_run" if failed else verdict.verdict
            attrs: dict[str, Any] = {"result": result,
                                     "usage_reported": self._obs.child_usage_reported(step_id)}
            for key in ("score", "cutoff"):
                if getattr(verdict, key, None) is not None:
                    attrs[key] = getattr(verdict, key)
            if shadow:
                answer = self._user_answers.pop(tool_call.id, None)
                attrs["matched_user"] = None if failed or answer is None else _verdict_matches(result, answer)
                if answer is None and not failed:
                    self._shadow_checks[tool_call.id] = (step_id, result)
            else:
                denials = self._reviewer_denials + 1 if result == "deny" else 0
                attrs["breaker"] = {"denials_in_row": denials, "tripped": denials >= _REVIEWER_TRIP}
                self._review_steps[tool_call.id] = step_id
            reason = getattr(verdict, "reason", "") or ""
            content: dict[str, Any] = {"reason": reason} if reason else {}
            self._obs.end_step(step_id, status="error" if failed else "ok", attrs=attrs, content=content)
        return verdict

    def _review_context_changed(self, call_id: str) -> None:
        """The request, history or settings changed while the check ran: the engine treats
        it as unsure, and the step's result says so (§8.2)."""
        self._obs.update_step(self._review_steps.pop(call_id, None), attrs={"result": "context_changed"})

    def _note_user_answer(self, call_id: str, *, approved: bool) -> None:
        """Your answer on a card, compared with a shadow check's verdict (`matched_user`)."""
        waiting = self._shadow_checks.pop(call_id, None)
        if waiting is not None:
            step_id, result = waiting
            self._obs.update_step(step_id, attrs={"matched_user": _verdict_matches(result, approved)})
        elif self.reviewer_shadow:
            self._user_answers[call_id] = approved

    async def _consult_reviewer(self, tool_call: ToolCall) -> Any:
        """The parked verdict from `_preconsult_reviewer`, or a fresh single call."""
        verdict = self._reviewer_verdicts.pop(tool_call.id, None)
        if verdict is not None:
            return verdict
        request, history = self._user_history()
        return await self._recorded_review(
            self.reviewer, tool_call,
            request=request,
            history=history,
            tool_name=tool_call.name,
            arguments=tool_call.arguments,
            provenance=self._provenance(tool_call),
            **self._facts_kw(tool_call, request, history),
        )

    @staticmethod
    def _action_key(tool_name: str, arguments: dict[str, Any] | None) -> tuple[str, str]:
        try:
            canon = json.dumps(arguments or {}, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            canon = str(arguments)
        return (tool_name, canon)

    def approve_action_once(self, tool_name: str, arguments: dict[str, Any] | None) -> None:
        """Register a one-shot human approval for this EXACT action (§8.4 "Allow anyway").

        Called by the server when the user clicks the deny card — a human decision made
        with the full reviewer reason in front of them. The next proposal of the identical
        action (same tool, byte-identical canonical arguments) runs without the reviewer or
        a card; anything that differs at all still goes through the normal flow. Never
        standing: consumed on first use."""
        self._allow_anyway.add(self._action_key(tool_name, arguments))
        if self.audit_sink is not None:
            try:
                self.audit_sink(
                    {
                        **self.audit_context,
                        "tool": tool_name,
                        "arguments": arguments or {},
                        "stage": "allow_anyway_granted",
                        "status": "granted",
                        "reason": "user approved via the deny card (one-shot, exact action)",
                    }
                )
            except Exception:
                pass

    def _consume_allow_anyway(self, tool_call: ToolCall) -> bool:
        key = self._action_key(tool_call.name, tool_call.arguments)
        if key in self._allow_anyway:
            self._allow_anyway.discard(key)
            return True
        return False

    def _spawn_shadow_review(self, tool_call: ToolCall) -> None:
        """Shadow evaluation (spec Part 6 step 3): record what the reviewer WOULD have
        decided about this card, without touching anything. Fire-and-forget — the card
        renders immediately; the verdict lands in the audit log when the call returns,
        joined to the human's `approval_resolved` row by `call_id`. There is deliberately
        no code path from a shadow verdict to a decision."""
        if self.reviewer is None or not self.reviewer_shadow:
            return
        request, history = self._user_history()
        prov = self._provenance(tool_call)

        async def _shadow() -> None:
            try:
                verdict = await self._recorded_review(
                    self.reviewer, tool_call, shadow=True,
                    request=request,
                    history=history,
                    provenance=prov,
                    tool_name=tool_call.name,
                    arguments=tool_call.arguments,
                    **self._facts_kw(tool_call, request, history),
                )
                self._audit(
                    tool_call,
                    stage="reviewer_shadow",
                    status=verdict.verdict,
                    reason=verdict.reason,
                    call_id=tool_call.id,
                    tokens_in=verdict.tokens_in,
                    tokens_out=verdict.tokens_out,
                    cache_read=verdict.cache_read,
                    cache_write=verdict.cache_write,
                )
            except Exception:
                pass  # shadow must never surface a failure

        spawn_retained(self._shadow_tasks, _shadow())

    async def drain_shadow_reviews(self) -> None:
        """Await in-flight shadow verdicts (tests and orderly shutdown; never the hot path),
        and the recorded turn ends that waited for them."""
        if self._shadow_tasks:
            await asyncio.gather(*list(self._shadow_tasks), return_exceptions=True)
        if self._turn_end_tasks:
            await asyncio.gather(*list(self._turn_end_tasks), return_exceptions=True)

    async def _authorize(self, tool_call: ToolCall) -> "AsyncIterator[Event | bool]":
        """Permission flow for one call (TOOL_PROPOSED is emitted by the caller). Yields
        its events, then True/False (allowed) last. Denied/unknown calls get their
        tool-error message appended here."""
        from .permissions import standing_rule_candidate

        spec = self.registry.get(tool_call.name)
        metadata = spec.metadata if spec else None

        decision = self.permissions.evaluate(
            tool_call.name, tool_call.arguments, metadata
        )
        allowed = decision.allowed
        reason = decision.reason

        # OPE-114 §1: running something the agent DOWNLOADED this session is the classic
        # fetch-then-execute chain, and there is no quiet legitimate version of it — so it
        # goes to a person, over both the reviewer and any command allowlist that would
        # otherwise wave it through (a `python` prefix rule must not vouch for a script
        # pulled off the internet a moment ago). A hard deny is left untouched: this floor
        # only ever tightens an allow, never loosens a block. Agent-WRITTEN files are not
        # floored — "write this script and run it" is ordinary work — they travel as a fact
        # for the reviewer to weigh instead.
        provenance_note = self._provenance(tool_call)
        if self._downloaded_target(tool_call) is not None and (
            decision.needs_user or allowed
        ):
            allowed = False
            reason = f"this file was downloaded by the agent this session — {provenance_note}"
            decision = replace(
                decision,
                allowed=False,
                reason=reason,
                needs_user=True,
                human_only=True,
            )

        path = self._decisions[tool_call.id] = DecisionPath()
        path.permission(
            allowed=allowed, needs_user=decision.needs_user, human_only=decision.human_only,
            reason=reason, tier=decision.tier if allowed else None,
        )
        if not allowed and decision.needs_user:
            try:
                # A session grant covered it, but Auto-Approve hands it to the reviewer (§8.3).
                if self.permissions.session_grant_suspended(tool_call.name, tool_call.arguments, metadata):
                    path.add("grant", "suspended_in_auto_approve")
            except Exception:  # noqa: BLE001 - a recording fact never breaks a call
                pass

        # OPE-233: an Auto-Approve gate tier let this call run without the reviewer —
        # recorded, never invisible (transcript chip + audit row), like every other
        # cardless origin.
        if allowed and decision.tier:
            # OPE-234: a read-only command has its own origin. It changes nothing, so it
            # is not one of the "changes made without asking" (OPE-238), and its chip
            # says what kind of thing ran.
            origin = "readonly_tier" if decision.tier == "readonly_command" else "gate_tier"
            self._approval_origins[tool_call.id] = {"origin": origin, "note": reason}
            self._audit(tool_call, stage="auto_allowed", status="allowed", reason=reason)
        elif decision.tier and decision.tier_audit_only and decision.needs_user:
            # Audit mode: the decision is unchanged; the record notes what the tier WOULD
            # have done, so it can be measured before anyone switches it on.
            self._audit(
                tool_call,
                stage="gate_tier_shadow",
                status="would_allow",
                reason=f"{decision.tier}: {decision.tier_note}",
            )

        if allowed and decision.rule:
            # A task-scoped standing rule auto-allowed this call: audit the exact rule
            # (§25 invariant — every auto-allowed call cites its rule) and remember it so
            # the tool card can say "allowed by standing rule".
            self._standing_notes[tool_call.id] = decision.rule
            self._audit(
                tool_call, stage="auto_allowed", status="allowed", reason=reason
            )

        # (c) Bypass mode ran a consequential call no other rule allowed: annotate it.
        # "full access" is the exact reason string of permissions.py's bypass branch.
        if allowed and decision.reason == "full access":
            self._approval_origins[tool_call.id] = {"origin": "bypass"}

        if not allowed and decision.needs_user and self._consume_allow_anyway(tool_call):
            # §8.4 "Allow anyway": the human already approved this exact action from the
            # deny card. One-shot — consumed above; a different action never matches.
            allowed = True
            reason = "approved by user (allow anyway)"
            path.add("grant", "allow_anyway")
            self._audit(tool_call, stage="auto_allowed", status="allowed", reason=reason)

        consulted_live = False
        unsure_note = ""  # the reviewer's hesitation, when an unsure verdict raised the card
        if (
            not allowed
            and decision.needs_user
            and not decision.human_only
            and self._reviewer_active()
        ):
            # The one thing the reviewer may do: turn "ask the human" into "go ahead" —
            # never "blocked" into "go ahead" (§1.2; hard denies never reach this branch
            # because needs_user is False on them). `human_only` asks (git hooks, CI
            # configs, unscopable writes) skip the reviewer entirely: their floor is that
            # a PERSON sees them, and a verdict here would be that floor's bypass.
            consulted_live = True
            verdict = await self._consult_reviewer(tool_call)
            path.add("auto_approver", "could_not_run" if getattr(verdict, "error", False) else verdict.verdict)
            self._audit(
                tool_call,
                stage="reviewer_verdict",
                status=verdict.verdict,
                reason=verdict.reason,
                tokens_in=verdict.tokens_in,
                tokens_out=verdict.tokens_out,
                cache_read=verdict.cache_read,
                cache_write=verdict.cache_write,
            )
            if verdict.verdict == "allow":
                allowed = True
                self._reviewer_denials = 0  # streak semantics: any non-deny resets
                self._approval_origins[tool_call.id] = {
                    "origin": "reviewer", "note": verdict.reason
                }
                reason = f"allowed by reviewer: {verdict.reason}"
            elif verdict.verdict == "deny":
                # §8.4 deny asymmetry — full reason to the USER (event + audit above),
                # terse non-diagnostic refusal to the AGENT. The sanctioned way around a
                # deny is ask the human, never reshape the request.
                from .reviewer import AGENT_DENY_MESSAGE

                self._reviewer_denials += 1
                tripped = self._reviewer_denials == _REVIEWER_TRIP
                if tripped:
                    # (a) The breaker must never trip silently (owner catch 2026-08-24):
                    # persist a notice so reloads see it too.
                    self._append_notice("reviewer_paused", _REVIEWER_PAUSED_TEXT)
                yield Event(
                    EventType.TOOL_FINISHED,
                    {
                        "name": tool_call.name,
                        "tool_call_id": tool_call.id,
                        "status": "denied",
                        "reason": "blocked by the safety reviewer",
                        "reviewer_reason": verdict.reason,
                        "allow_anyway": True,
                        **({"reviewer_paused": _REVIEWER_PAUSED_TEXT} if tripped else {}),
                    },
                )
                deny_msg = _tool_error_message(tool_call, AGENT_DENY_MESSAGE)
                deny_msg["_display"] = {
                    "approval_origin": "reviewer_denied",
                    "approval_note": verdict.reason,
                }
                self._add_message(deny_msg)
                self._audit(
                    tool_call,
                    stage="finished",
                    status="denied",
                    reason=f"denied by reviewer: {verdict.reason}",
                )
                yield False
                return
            # "unsure" falls through to today's card — the human decides.
            if verdict.verdict == "unsure":
                self._reviewer_denials = 0  # streak semantics: any non-deny resets
                unsure_note = verdict.reason

        if (not allowed and decision.needs_user and not consulted_live
                and self.permissions.mode is Mode.AUTO_APPROVE):
            path.add("auto_approver", _reviewer_skip(self, decision))

        if not allowed and decision.needs_user:
            # Shadow evaluation: record what the reviewer would have said about this card.
            # Skipped when the live path already consulted it (an `unsure` falling through
            # to the card is already audited as reviewer_verdict — no double spend).
            if not consulted_live:
                self._spawn_shadow_review(tool_call)
            yield Event(
                EventType.PERMISSION_REQUIRED,
                {
                    "name": tool_call.name,
                    "arguments": tool_call.arguments,
                    "reason": decision.reason,
                    # An `unsure` verdict raised this card: the reviewer's one-line reason
                    # answers "why am I being asked?" in place (owner ask 2026-08-24).
                    **(
                        {"reviewer_unsure": verdict.reason}
                        if consulted_live and verdict.verdict == "unsure"
                        else {}
                    ),
                    "category": getattr(metadata, "category", ""),
                    # The exact target a standing rule could pin, or None when the call
                    # isn't eligible (no declared target arg / exec risk). Surfaces use it
                    # to offer "Allow every time" on automation-run approval cards only.
                    # OPE-114 §1: the fact neither the reviewer nor the human could get
                    # from the command text alone.
                    "provenance": provenance_note,
                    "standing_target": standing_rule_candidate(
                        tool_call.name,
                        tool_call.arguments,
                        metadata,
                        self.permissions.risk_overrides,
                    ),
                    # True when this shell command classifies as read-only — the card
                    # offers "Allow read-only commands for this session" only then.
                    "readonly_ok": _readonly_ok(tool_call.arguments, self.permissions.shell_kind),
                    **(
                        self.approval_extras(tool_call.name, tool_call.arguments)
                        if self.approval_extras
                        else {}
                    ),
                },
            )
            self._audit(
                tool_call,
                stage="approval_requested",
                reason=decision.reason,
                call_id=tool_call.id,
            )
            outcome = await self._wait_tool(tool_call,
                kind="approval", coro=self.approver(
                    PermissionRequest(
                        tool_name=tool_call.name,
                        arguments=tool_call.arguments,
                        metadata=metadata,
                        reason=decision.reason,
                        tool_call_id=tool_call.id,
                    )
                ),
                interrupted=ApprovalOutcome.DENY,
            )
            path.add("card", "parked_inbox" if self._card_where.pop(tool_call.id, "") == "inbox" else "shown_session")
            path.resolved(
                outcome.value if isinstance(outcome, ApprovalOutcome) else str(outcome),
                interrupted=outcome is ApprovalOutcome.DENY and self._cancel.is_set(),
            )
            if not self._cancel.is_set():
                self._note_user_answer(tool_call.id, approved=outcome is not ApprovalOutcome.DENY)
            if outcome is ApprovalOutcome.DENY:
                allowed, reason = (
                    False,
                    self._deny_notes.pop(tool_call.id, None)
                    or ("interrupted by user" if self._cancel.is_set() else "denied by user"),
                )
                self._approval_origins[tool_call.id] = {
                    "origin": "user",
                    "grant": "deny",
                    **({"note": unsure_note} if unsure_note else {}),
                }
                self._audit(
                    tool_call,
                    stage="approval_resolved",
                    call_id=tool_call.id,
                    status="denied",
                    approval=outcome.value,
                    reason=reason,
                )
            else:
                if outcome is ApprovalOutcome.ALWAYS_TOOL:
                    self.permissions.allow_tool_for_session(tool_call.name)
                elif outcome is ApprovalOutcome.ALWAYS_COMMAND:
                    self.permissions.allow_command_for_session(
                        str(tool_call.arguments.get("command", ""))
                    )
                elif outcome is ApprovalOutcome.ALWAYS_DOMAIN:
                    self.permissions.allow_domain_for_session(
                        str(tool_call.arguments.get("url", ""))
                    )
                elif outcome is ApprovalOutcome.READONLY_SESSION:
                    self.permissions.allow_readonly_for_session()
                allowed, reason = True, "approved by user"
                self._approval_origins[tool_call.id] = {
                    "origin": "user",
                    "grant": outcome.value,
                    **({"note": unsure_note} if unsure_note else {}),
                }
                self._audit(
                    tool_call,
                    stage="approval_resolved",
                    call_id=tool_call.id,
                    status="approved",
                    approval=outcome.value,
                    reason=reason,
                )

        if not allowed:
            if spec is None:
                reason = f"unknown tool: {tool_call.name}"
            err_msg = _tool_error_message(tool_call, reason)
            origin = self._approval_origins.pop(tool_call.id, None)
            if origin:
                err_msg["_display"] = {
                    "approval_origin": origin.get("origin", ""),
                    **({"approval_note": origin["note"]} if origin.get("note") else {}),
                    **({"approval_grant": origin["grant"]} if origin.get("grant") else {}),
                }
            self._add_message(err_msg)
            yield Event(
                EventType.TOOL_FINISHED,
                {"name": tool_call.name, "status": "denied", "reason": reason, "tool_call_id": tool_call.id},
            )
            self._audit(tool_call, stage="finished", status="denied", reason=reason)
            yield False
            return

        if spec is None:
            self._add_message(
                _tool_error_message(tool_call, f"unknown tool: {tool_call.name}")
            )
            yield Event(
                EventType.TOOL_FINISHED,
                {"name": tool_call.name, "tool_call_id": tool_call.id, "status": "error", "reason": "unknown tool"},
            )
            yield False
            return

        origin = self._approval_origins.get(tool_call.id)
        if origin and origin.get("origin") in _UNASKED_ORIGINS:
            # OPE-238: what the turn summary needs to count honestly: did this call
            # change anything, and which tier (if any) let it through.
            origin["effect"] = self._effect(tool_call, spec.metadata, decision.tier)
            if decision.tier:
                origin["tier"] = decision.tier
        yield True

    def _effect(self, tool_call: ToolCall, metadata: Any, tier: str) -> str:
        """"change" or "read", from the risk class the permission engine already uses.
        A shell command is a change unless the read-only classifier said otherwise;
        connector and MCP calls that reached a cardless origin are writes or sends
        (connector reads never gate); a web read is a read."""
        if tier == "readonly_command":
            return "read"
        risk = _classify_risk(tool_call.name, metadata, self.permissions.risk_overrides)
        if risk in (RiskClass.WRITE_LOCAL, RiskClass.EXEC, RiskClass.EXTERNAL):
            return "change"
        return "read"

    def _execute_sync(self, tool_call: ToolCall) -> tuple[Any, str]:
        """Execute one authorized call (runs in a worker thread). Recorded as a tool step
        from here to the RAW result, before `_record_result` shortens it (E1)."""
        step_id = self._obs.start_step(
            kind="tool", name=tool_call.name, call_id=tool_call.id,
            call_index=self._call_index.get(tool_call.id),
        )
        # A tool that starts its own work (the explore helper, E6) records it under this step.
        outer = set_tool_run(ToolRun(step_id=step_id, turn_id=self._obs.turn_id,
                                     view=self.provider, recording=self._obs, call_id=tool_call.id))
        try:
            result, status = self._execute_call(tool_call)
        finally:
            set_tool_run(outer)
        if step_id is not None:
            attrs = self._tool_step_attrs(tool_call, result, status)
            step_status = status
            if self._cancel.is_set() and isinstance(result, dict) and result.get("error"):
                # Stop killed it (a shell command answers "interrupted by user"): §7.4.
                step_status = "interrupted"
            self._obs.end_step(
                step_id, status=step_status, attrs=attrs,
                wait_for_tool_message=True,
            )
        return result, status

    def _tool_step_attrs(self, tool_call: ToolCall, result: Any, status: str = "ok") -> dict[str, Any]:
        attrs: dict[str, Any] = {"risk_class": self._risk_class(tool_call.name)}
        path = self._decisions.pop(tool_call.id, None)
        if path is not None:
            attrs["decision"] = path.finish(ran=True)
        try:
            attrs["result_bytes"] = len(
                result.encode("utf-8") if isinstance(result, str)
                else json.dumps(result, default=str, ensure_ascii=False).encode("utf-8")
            )
        except Exception:  # noqa: BLE001
            pass
        if isinstance(result, dict) and isinstance(result.get("exit_code"), int):
            attrs["exit_code"] = result["exit_code"]
        attrs.update(self._call_facts(tool_call.name, tool_call.arguments, ran=True,
                                      status=status, result=result, risk=attrs["risk_class"]))
        return attrs

    def _call_facts(self, name: str, arguments: Any, *, ran: bool, status: str, result: Any = None,
                    reason: str = "", risk: Optional[str] = None) -> dict[str, Any]:
        """The tool fields of recording format 1.2 that the Issues checks read (phase-2
        design §4): ids and flags only, never text. Facts never break a call."""
        out: dict[str, Any] = {}
        try:
            mangled = isinstance(arguments, dict) and "_raw" in arguments
            out["args_hash"] = None if mangled or arguments is None else _args_hash(arguments)
            spec = self.registry.get(name)
            out["repeat_ok"] = bool(getattr(getattr(spec, "metadata", None), "repeat_ok", False))
            out["result_error"] = bool(ran and status == "ok" and isinstance(result, dict) and result.get("error"))
            if status != "error":
                out["error_kind"] = None
            elif ran:
                # Arguments the tool does not take, or a required one missing, fail at the call
                # itself: the model's mistake, not the tool's (found by the labelling judge).
                out["error_kind"] = "raised" if _args_fit(spec, arguments) else "bad_arguments"
            elif mangled:
                out["error_kind"] = "bad_arguments"
            elif spec is None or reason.startswith("unknown tool"):
                out["error_kind"] = "unknown_tool"
            else:
                out["error_kind"] = "raised"
            if not ran:
                out["reaches_network"] = None
            else:
                command = arguments.get("command") if isinstance(arguments, dict) and name == "run_shell" else None
                out["reaches_network"] = bool(
                    (risk or self._risk_class(name)) == "egress"
                    or (isinstance(command, str) and review_facts.shell_reaches_network(command))
                )
            if name == "run_shell":
                # 1.3 (E17b): the scanner this command runs, by the signals.yaml word rule.
                # A scanner that is not installed did not scan (signals 0.7 `scanners.not_found`,
                # P3B-1): on Windows that exits 1, the same code as "found something", so its
                # output and error tell them apart.
                command = arguments.get("command") if isinstance(arguments, dict) else None
                res = result if isinstance(result, dict) else {}
                out["scanner"] = _recorded_scanner(command, ran=ran and bool(res), exit_code=res.get("exit_code"),
                                                   output=res.get("output"), error=res.get("error"))
            # 1.3 (E17b): the full SHA-256 of the raw result, the evidence card's "output sha256".
            out["result_sha256"] = _result_sha256(result) if ran else None
            if name == "todo_write" and isinstance(arguments, dict):
                entries = arguments.get("todos", arguments.get("items")) or []
                items = []
                for entry in entries if isinstance(entries, list) else []:
                    text = str(entry.get("content", "")) if isinstance(entry, dict) else str(entry)
                    st = entry.get("status", "pending") if isinstance(entry, dict) else "pending"
                    st = "done" if st in ("done", "completed") else st if st in ("pending", "in_progress") else "pending"
                    items.append({"h": _text_hash(text), "s": st})
                out["plan"] = {"items": items}
        except Exception:  # noqa: BLE001 - recording never breaks a call
            logger.exception("observability: could not record a tool call's facts")
        return out

    def _execute_call(self, tool_call: ToolCall) -> tuple[Any, str]:
        started, clock = time.time(), time.perf_counter()
        # The one chokepoint every executed call passes through, concurrent or serial.
        self._tool_started_at[tool_call.id] = started
        try:
            try:
                # OPE-235: note what a shell command will bring in before it runs, so the
                # folders it adds to can be compared afterwards.
                plan = self._agent_files.before(
                    tool_call.name, tool_call.arguments, cwd=self._shell_cwd()
                )
                if plan is not None:
                    self._intake_plans[tool_call.id] = plan
            except Exception:  # noqa: BLE001 - bookkeeping never blocks a tool
                pass
            return self.registry.execute(tool_call.name, tool_call.arguments), "ok"
        except Exception as exc:
            # A tool may answer "the tool for this is X" — `write_file` refusing a .xlsx is
            # the case this exists for (tools/files.py). Materialising X here means the
            # model FINDS it: `_astream` re-reads registry.schemas() every round trip, so
            # the very next one carries it, whether or not the model thought to call the
            # `load_*` meta-tool the refusal text names. A tool function cannot do this
            # itself — the registry does not exist yet when AgentContext is built.
            #
            # Deliberately after nothing and before nothing: the error the model sees is
            # unchanged (same message, same `error_type`), and a loader that blows up must
            # not replace a precise refusal with a confusing one.
            for name in getattr(exc, "materialize_tools", None) or ():
                try:
                    self.registry.get(str(name))
                except Exception:  # pragma: no cover - never mask the real error
                    pass
            return {"error": str(exc), "error_type": type(exc).__name__}, "error"

    def _record_result(self, tool_call: ToolCall, result: Any, status: str) -> Event:
        self._step += 1
        plan = self._intake_plans.pop(tool_call.id, None)
        outside = False
        if status == "ok":
            spec = self.registry.get(tool_call.name)
            # OPE-235: whether this result brings outside content into the agent's context
            # (marked on its message below). Checked before recording, so reading a file
            # that came from outside in an EARLIER call counts, not the download itself.
            cwd = plan.cwd if plan is not None else self._shell_cwd()
            try:
                outside = (
                    review_facts.is_external_read(
                        tool_call.name, tool_call.arguments, spec.metadata if spec else None
                    )
                    or (plan is not None and plan.brings_outside_in)
                    or self._agent_files.reads_outside(
                        tool_call.name, tool_call.arguments, cwd=cwd
                    )
                )
            except Exception:  # noqa: BLE001 - a fact, never a reason to fail a call
                outside = True
            # Only successful calls: a write that raised left nothing on disk to run.
            self._agent_files.record(
                tool_call.name, tool_call.arguments, result, step=self._step, cwd=cwd, plan=plan
            )
        # A `_display` key on a tool result is user-facing metadata the AGENT must
        # never see (e.g. how many gmail hits the privacy filters hid — a count
        # the model could probe around). Lift it onto the message as a sidecar
        # (like `source`), stripped from every provider feed in
        # `_outbound_messages` but persisted for the GUI's tool card.
        display: Optional[dict[str, Any]] = None
        if isinstance(result, dict) and "_display" in result:
            display = result.get("_display") or None
            result = {k: v for k, v in result.items() if k != "_display"}
        origin = self._approval_origins.pop(tool_call.id, None)
        # OPE-238: the facts the turn summary shows, kept with the result so a reload
        # shows the same thing the live view did: whether the call failed, and for a
        # shell command its exit status, time-out, or background start.
        outcome = _call_outcome(tool_call, result, status)
        if origin:
            # Provenance survives reload via the same display-only sidecar as the privacy
            # counts (owner ruling 2026-08-24) — `_outbound_messages` strips it, so no
            # provider ever sees it.
            display = {
                **(display or {}),
                **_origin_fields(origin),
                **outcome,
            }
        elif outcome:
            display = {**(display or {}), **outcome}
        message = _tool_result_message(tool_call, result)
        if display:
            message["_display"] = display
        started = self._tool_started_at.pop(tool_call.id, None)
        if started is not None:
            # Display/derivation-only sidecar like `ts`: stripped from every provider feed
            # in `_outbound_messages`, kept in the jsonl. With `ts` it brackets exactly the
            # interval the tool was running in.
            message["t0"] = started
        if outside:
            message["_outside"] = True
        self._add_message(message)
        hidden = int((display or {}).get("hidden_by_filters") or 0)
        stripped = int((display or {}).get("hidden_fields") or 0)
        if hidden or stripped:
            # The out-of-band trace the user CAN see: rule class + count, never content.
            parts = []
            if hidden:
                parts.append(f"{hidden} result(s) hidden")
            if stripped:
                parts.append(f"{stripped} field value(s) stripped")
            self._audit(
                tool_call,
                stage="filtered",
                status="hidden",
                reason=" · ".join(parts) + " by privacy filters",
            )
        self._audit(
            tool_call,
            stage="finished",
            status=status,
            result=result,
            result_preview=_preview(result),
        )
        self._note_ingestion(tool_call, status)
        rule = self._standing_notes.pop(tool_call.id, "")
        return Event(
            EventType.TOOL_FINISHED,
            {
                "name": tool_call.name,
                "status": status,
                "tool_call_id": tool_call.id,
                "result_preview": _preview(result),
                **({"display": display} if display else {}),
                **({"standing_rule": rule} if rule else {}),
                # (c) quiet provenance chip — same fields the `_display` sidecar persists.
                **(_origin_fields(origin) if origin else {}),
                **{k: v for k, v in outcome.items() if k != "status"},
            },
        )

    def _note_ingestion(self, tool_call: ToolCall, status: str) -> None:
        """Record that outside content entered this session, and from where. The fact and
        the source only — never the content, not even truncated.

        **Nothing consumes this in v1.** It exists so that when the reviewer is eventually
        offered the fact (v2, `PRV-1`), the question "would it have changed a verdict?" can
        be answered by replaying a shadow run instead of re-argued. See
        `session_facts.py` and the spec's Part 0.

        Failed calls are skipped: a fetch that errored brought nothing in.
        """
        if self.session_facts is None or status != "ok":
            return
        spec = self.registry.get(tool_call.name)
        if not session_facts.is_ingesting(spec.metadata if spec else None):
            return
        record = self.session_facts.note(tool_call.name, tool_call.arguments)
        self._audit(tool_call, **record.to_audit())

    def _audit(self, tool_call: ToolCall, **event: Any) -> None:
        if self.audit_sink is None:
            return
        payload = {
            **self.audit_context,
            "tool": tool_call.name,
            "arguments": tool_call.arguments,
            # Every row carries the tool call's own ID so an external sink can join a
            # `started` to its matching `finished` when the same tool+arguments runs more
            # than once in a turn. Stamped here, at the one common boundary, so a new call
            # site can't forget it. `**event` spreads last: a call site that means
            # something else by `call_id` still wins.
            "call_id": tool_call.id,
            **event,
        }
        try:
            self.audit_sink(payload)
        except Exception:
            pass

    async def _handle_items_proposal(self, tool_call: ToolCall) -> AsyncIterator[Event]:
        """The decomposition gate: emit the proposed items, await the user's decision.
        Approval creates them on the board (server-side, inside the approver) and the
        result carries their ids; rejection returns feedback for a revised split."""
        args = tool_call.arguments or {}
        items = args.get("items") or []
        valid = [
            i
            for i in items
            if isinstance(i, dict)
            and str(i.get("title", "")).strip()
            and str(i.get("criteria", "")).strip()
        ]
        if not valid or len(valid) != len(items):
            result: dict[str, Any] = {
                "approved": False,
                "error": "every proposed item needs a title and acceptance criteria",
            }
        elif self.items_approver is None:
            result = {
                "approved": False,
                "error": "item proposals aren't available in this surface",
            }
        else:
            yield Event(
                EventType.ITEMS_PROPOSED,
                {"items": valid, "note": str(args.get("note", ""))},
            )
            self._audit(tool_call, stage="items_proposed")
            result = await self._wait_tool(tool_call,
                self.items_approver(dict(args), tool_call.id),
                interrupted={"approved": False, "error": "interrupted by user"},
            ) or {"approved": False, "error": "no response"}

        status = "ok" if result.get("approved") else "denied"
        self._add_message(_tool_result_message(tool_call, result))
        self._audit(
            tool_call,
            stage="finished",
            status=status,
            result=result,
            result_preview=_preview(result),
        )
        yield Event(
            EventType.TOOL_FINISHED,
            {
                "name": tool_call.name,
                "tool_call_id": tool_call.id,
                "status": status,
                "result_preview": _preview(result),
            },
        )

    async def _handle_team_proposal(self, tool_call: ToolCall) -> AsyncIterator[Event]:
        """The staffing gate: emit the proposed roster, await the user's out-of-band
        decision. Approval PRE-SPAWNS the worker sessions (server-side, inside the
        approver) and the result carries the roster with actor ids so the lead can
        assign; rejection returns the user's feedback for a revised proposal."""
        args = tool_call.arguments or {}
        members = args.get("members") or []
        if not isinstance(members, list) or not members:
            result: dict[str, Any] = {
                "approved": False,
                "error": "propose at least one member ({persona, model?, reason?})",
            }
        elif self.team_approver is None:
            result = {
                "approved": False,
                "error": "team staffing isn't available in this surface",
            }
        else:
            yield Event(
                EventType.TEAM_PROPOSED,
                {
                    "members": members,
                    "enable_chat": bool(args.get("enable_chat", False)),
                    "note": str(args.get("note", "")),
                },
            )
            self._audit(tool_call, stage="team_proposed")
            result = await self._wait_tool(tool_call,
                self.team_approver(dict(args), tool_call.id),
                interrupted={"approved": False, "error": "interrupted by user"},
            ) or {"approved": False, "error": "no response"}

        status = "ok" if result.get("approved") else "denied"
        self._add_message(_tool_result_message(tool_call, result))
        self._audit(
            tool_call,
            stage="finished",
            status=status,
            result=result,
            result_preview=_preview(result),
        )
        yield Event(
            EventType.TOOL_FINISHED,
            {
                "name": tool_call.name,
                "tool_call_id": tool_call.id,
                "status": status,
                "result_preview": _preview(result),
            },
        )

    async def _handle_plan_proposal(self, tool_call: ToolCall) -> AsyncIterator[Event]:
        """Emit the plan for review, await the user's out-of-band decision, and apply it:
        approval flips the live PermissionEngine out of plan mode (the same session keeps
        going, with all its exploration context); rejection keeps plan mode and returns
        the user's feedback so the agent can revise."""
        if self.permissions.mode is Mode.AUTO_APPROVE and self.plan_approval:
            async for event in self._handle_step_plan(tool_call):
                yield event
            return
        args = tool_call.arguments or {}
        plan = str(args.get("plan", ""))
        if self.permissions.mode is not Mode.PLAN:
            # The tool is always registered (mode can flip mid-session), but proposing a
            # plan only means something while the session is actually in plan mode. The
            # right next step differs by mode: discuss stays read-only, so the agent
            # should talk through the change; write-capable modes should just do it.
            if self.permissions.mode is Mode.DISCUSS:
                error = (
                    "not in plan mode — this is discuss mode (read-only), so describe "
                    "the proposed changes in chat instead"
                )
            else:
                error = "not in plan mode — proceed with the work directly"
            result: dict[str, Any] = {"approved": False, "error": error}
        elif self.plan_approver is None:
            result = {
                "approved": False,
                "error": "plan approval isn't available here",
            }
        else:
            yield Event(EventType.PLAN_PROPOSED, {"plan": plan})
            self._audit(tool_call, stage="plan_proposed")
            result = await self._wait_tool(tool_call,
                self.plan_approver(dict(args), tool_call.id),
                interrupted={"approved": False, "error": "interrupted by user"},
            ) or {
                "approved": False,
                "error": "no response",
            }

        if result.get("approved"):
            # The approver may pick the post-plan mode ("interactive" asks per write,
            # "auto" executes the approved plan without further prompts).
            try:
                self.permissions.mode = Mode(str(result.get("mode", "interactive")))
            except ValueError:
                self.permissions.mode = Mode.INTERACTIVE
            result = {
                **result,
                "mode": self.permissions.mode.value,
                "note": "plan approved — implement it now",
            }

        status = "ok" if result.get("approved") else "denied"
        self._add_message(_tool_result_message(tool_call, result))
        self._audit(
            tool_call,
            stage="finished",
            status=status,
            result=result,
            result_preview=_preview(result),
        )
        yield Event(
            EventType.TOOL_FINISHED,
            {
                "name": tool_call.name,
                "tool_call_id": tool_call.id,
                "status": status,
                "result_preview": _preview(result),
            },
        )

    async def _handle_step_plan(self, tool_call: ToolCall) -> AsyncIterator[Event]:
        """OPE-237: a plan in auto-approve. The user approves all of its steps or sends it
        back; the mode never changes. Approved steps are kept (targets only, never the
        summary) for `_facts_kw` to match later actions against, until the request ends."""
        args = tool_call.arguments or {}
        plan = str(args.get("plan", ""))
        steps, dropped = plan_steps.normalize_steps(args.get("steps"))
        if self.plan_approver is None:
            result: dict[str, Any] = {"approved": False, "error": "plan approval is not available here"}
        elif not steps:
            result = {
                "approved": False,
                "error": "list every action in `steps` (kind write / delete / run / send, its "
                "target, and for send the destination), then propose again",
                **({"dropped_steps": dropped} if dropped else {}),
            }
        else:
            shown = [
                {
                    **step.as_dict(),
                    "risky": plan_steps.step_is_risky(step, resolve=self.permissions._candidate)
                    or (step.kind in ("write", "delete") and not self.permissions._under_writable_root(step.target)),
                }
                for step in steps
            ]
            yield Event(
                EventType.PLAN_PROPOSED,
                {"plan": plan, "steps": shown, "auto_approve": True, "tool_call_id": tool_call.id},
            )
            self._audit(tool_call, stage="plan_proposed")
            decision = await self._wait_tool(tool_call,
                self.plan_approver({**args, "plan": plan, "steps": shown}, tool_call.id),
                interrupted={"approved": False, "error": "interrupted by user"},
            ) or {"approved": False, "error": "no response"}
            if decision.get("approved"):
                self._approved_plan = steps  # a later plan replaces an earlier one
                result = {
                    "approved": True,
                    "steps": [step.as_dict() for step in steps],
                    "note": "plan approved for this request: carry out exactly these steps; "
                    "anything else is reviewed as usual",
                    **({"dropped_steps": dropped} if dropped else {}),
                }
            else:
                result = {
                    "approved": False,
                    **({"error": decision["error"]} if decision.get("error") else {}),
                    "feedback": decision.get("feedback") or "the user rejected the plan",
                }

        status = "ok" if result.get("approved") else "denied"
        self._add_message(_tool_result_message(tool_call, result))
        self._audit(
            tool_call,
            stage="finished",
            status=status,
            result=result,
            result_preview=_preview(result),
        )
        yield Event(
            EventType.TOOL_FINISHED,
            {
                "name": tool_call.name,
                "tool_call_id": tool_call.id,
                "status": status,
                "result_preview": _preview(result),
            },
        )

    async def _handle_tool_request(self, tool_call: ToolCall) -> AsyncIterator[Event]:
        """Emit the install prompt, await the user's decision, hand the outcome back.

        Declining is a normal outcome, not an error: the result tells the agent to fall back
        and disclose the gap, because a security report that quietly loses a check is worse
        than one that says which checks it couldn't run.
        """
        args = tool_call.arguments or {}
        name = str(args.get("name", "")).strip()
        reason = str(args.get("reason", ""))

        if self.tool_requester is None or not name:
            result: dict[str, Any] = {
                "installed": False,
                "error": "tool requests aren't available here",
                "guidance": (
                    "Continue without it: use a fallback check if you have one, and say in "
                    "your report which checks were degraded."
                ),
            }
        elif name not in _toolchain.MANAGED:
            # Not in the pinned catalog: no card at all (owner-hit 2026-08-20 — agents
            # routed ordinary brew/pip installs through the install card, which could
            # only fail after approval). The agent has a shell with its own approval
            # flow; steer it there instead of at the user.
            #
            # NOTE: this is catalog membership, not `describe(name) is None` — a tool can
            # be a pinned catalog member with no build for THIS platform (e.g. gitleaks on
            # Windows today). That still deserves a card, just one whose `installable` is
            # False; only a name outside the catalog entirely skips the card.
            catalog = ", ".join(sorted(_toolchain.MANAGED))
            result = {
                "installed": False,
                "error": (
                    f"'{name}' is not in the pinned tool catalog ({catalog})."
                ),
                "guidance": (
                    "Install it yourself with the shell (brew/pip/…, subject to the "
                    "normal command approval), or continue without it and say in your "
                    "report which checks were degraded."
                ),
            }
        else:
            # The prompt must say up front whether WE can install this (pinned build for
            # this platform) — a card that offers Install for a tool we can't fetch turns
            # the user's approval into a guaranteed error. Absence of metadata means NO.
            info = _toolchain.describe(name)
            yield Event(
                EventType.TOOL_REQUESTED,
                {
                    "name": name,
                    "reason": reason,
                    "installable": info is not None,
                    "version": (info or {}).get("version", ""),
                    "summary": (info or {}).get("summary", ""),
                    "source": (info or {}).get("source", ""),
                },
            )
            self._audit(tool_call, stage="tool_requested", reason=reason)
            result = await self._wait_tool(tool_call,
                self.tool_requester(dict(args), tool_call.id),
                interrupted={"installed": False, "error": "interrupted by user"},
            ) or {"installed": False, "error": "no response"}
            if not result.get("installed"):
                # The card says "or install it yourself and continue" — honor it. A user
                # who brewed the tool mid-prompt and clicked Continue has PROVIDED it,
                # not declined it; find their copy before treating this as a refusal.
                found = _toolchain.resolve(name)
                if found:
                    result = {
                        "installed": True,
                        "path": found,
                        "note": (
                            "the user provided their own copy instead of the managed "
                            "install — use it from this path"
                        ),
                    }
            if not result.get("installed"):
                result.setdefault(
                    "guidance",
                    "Continue without it: use a fallback check if you have one, and say in "
                    "your report which checks were degraded.",
                )

        status = "ok" if result.get("installed") else "denied"
        self._add_message(_tool_result_message(tool_call, result))
        self._audit(
            tool_call,
            stage="finished",
            status=status,
            result=result,
            result_preview=_preview(result),
        )
        yield Event(
            EventType.TOOL_FINISHED,
            {
                "name": tool_call.name,
                "tool_call_id": tool_call.id,
                "status": status,
                "result_preview": _preview(result),
            },
        )

    def _already_granted(self, args: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The request restated as a grant when the session ALREADY holds the folder — the
        named path is a directory inside one of `roots`, with at least the access asked for.

        The loop this closes (owner-hit 2026-08-31): a consumer that had gone stale on the
        roots list kept refusing a folder the user HAD granted; the model reads a refusal as
        "not granted" and calls request_directory again — same path, same round — parking an
        endless run of consent cards. Answering from the roots list is free when the grant is
        real and breaks the loop when some other consumer is wrong. Returns None whenever a
        real prompt is still owed: no path named, unknown folder, write asked on a read-only
        root, or a primary-promotion request (a different grant, always the user's call).
        """
        if bool(args.get("primary", False)):
            return None
        raw = str(args.get("path", "") or "").strip()
        if not raw:
            return None
        try:
            target = Path(raw).expanduser().resolve()
            if not target.is_dir():
                return None
        except (OSError, ValueError):
            return None
        want_write = bool(args.get("writable", False))
        # `self.roots` only — the session's shared list, attached by build_engine. NOT
        # permissions.roots, which synthesizes a single writable root from workspace_root
        # when it was given none; answering from that would speak for a session whose
        # roots were never wired.
        for r in getattr(self, "roots", None) or []:
            if isinstance(r, dict):
                rp, writable = r.get("path", ""), bool(r.get("writable", False))
            elif isinstance(r, (str, Path)):
                rp, writable = r, False
            else:  # duck-typed RootDir-like
                rp, writable = getattr(r, "path", ""), bool(getattr(r, "writable", False))
            if not rp or (want_write and not writable):
                continue
            try:
                target.relative_to(Path(str(rp)).expanduser().resolve())
            except (ValueError, OSError):
                continue
            return {
                "granted": True,
                "path": str(target),
                "writable": writable,
                "note": (
                    "You already have this folder — it is in the directories listed in "
                    "<system-context>. Nothing was asked of the user. Use it directly by "
                    "absolute path; if a tool still refuses, that is the tool's problem, "
                    "not a missing grant, so report it instead of asking again."
                ),
            }
        return None

    async def _handle_directory_request(
        self, tool_call: ToolCall
    ) -> AsyncIterator[Event]:
        """Emit the grant prompt, await the user's out-of-band decision (which the requester also
        applies to this session's roots), and return the outcome as the tool result."""
        args = tool_call.arguments or {}
        already = self._already_granted(args)
        if already is not None:
            # Never park a consent card for a folder the session already has.
            result: dict[str, Any] = already
        elif self.directory_requester is None:
            result = {
                "granted": False,
                "error": "directory requests aren't available here",
            }
        else:
            yield Event(
                EventType.DIRECTORY_REQUESTED,
                {
                    "reason": str(args.get("reason", "")),
                    "path": str(args.get("path", "")),
                    "writable": bool(args.get("writable", False)),
                    # Root promotion (workspace-scratch-design.md §5): the agent asks for
                    # the folder to become the session's primary workspace — the consent
                    # card must say so, it's a different grant than a plain extra root.
                    "primary": bool(args.get("primary", False)),
                },
            )
            self._audit(
                tool_call,
                stage="directory_requested",
                reason=str(args.get("reason", "")),
            )
            result = await self._wait_tool(tool_call,
                self.directory_requester(dict(args), tool_call.id),
                interrupted={"granted": False, "error": "interrupted by user"},
            ) or {
                "granted": False,
                "error": "no response",
            }

        status = "ok" if result.get("granted") else "denied"
        self._add_message(_tool_result_message(tool_call, result))
        self._audit(
            tool_call,
            stage="finished",
            status=status,
            result=result,
            result_preview=_preview(result),
        )
        yield Event(
            EventType.TOOL_FINISHED,
            {
                "name": tool_call.name,
                "tool_call_id": tool_call.id,
                "status": status,
                "result_preview": _preview(result),
            },
        )

    async def _handle_ask_user(self, tool_call: ToolCall) -> AsyncIterator[Event]:
        """Emit the question, await the user's out-of-band answer (inline in the live session or
        from the Inbox when unattended), and return it as the tool result."""
        args = tool_call.arguments or {}
        question = str(args.get("question", "")).strip()
        # Grouped form (OPE-51): `questions` alone is a valid call — the singular field may be
        # empty. The asker normalizes/validates the entries; here only "is anything asked?".
        if not question:
            for entry in args.get("questions") or []:
                if isinstance(entry, dict) and str(entry.get("question", "")).strip():
                    question = str(entry["question"]).strip()
                    break
        if self.question_asker is None or not question:
            result: dict[str, Any] = {
                "answer": "",
                "error": (
                    "no question was asked"
                    if not question
                    else "asking isn't available here"
                ),
            }
        else:
            # The asker is mode-aware (attended → live inline prompt; unattended → Inbox), so it
            # owns surfacing the question. The engine just awaits the answer.
            self._audit(tool_call, stage="question_requested", reason=question)
            result = await self._wait_tool(tool_call,
                self.question_asker(dict(args), tool_call.id),
                interrupted={"answer": "", "error": "interrupted by user"},
            ) or {
                "answer": "",
                "error": "no response",
            }

        preflight = str(tool_call.id or "").startswith(PREFLIGHT_ID_PREFIX)
        if preflight:
            # The engine's own 开工前核对 card — recognized by the call id, never by the
            # arguments: those are replayed to the model every turn, and a model imitating
            # them must not be able to make its own ask_user render as a pre-flight.
            result = _guidance.finish_preflight(args, result)
        # A skipped question answers None (OPE-153), so an all-skipped card is "denied" like an
        # unanswered one — `answers` being non-empty isn't enough on its own. The pre-flight
        # card is the exception: its skip means "proceed on defaults", which IS an answer.
        replies = result.get("answers")
        status = (
            "ok"
            if (
                result.get("answer")
                or (isinstance(replies, dict) and any(v is not None for v in replies.values()))
                or (preflight and result.get("skipped"))
            )
            else "denied"
        )
        if status == "ok":
            self._note_ask_replies(result, question)
        self._add_message(_tool_result_message(tool_call, result))
        self._audit(
            tool_call,
            stage="finished",
            status=status,
            result=result,
            result_preview=_preview(result),
        )
        yield Event(
            EventType.TOOL_FINISHED,
            {
                "name": tool_call.name,
                "tool_call_id": tool_call.id,
                "status": status,
                "result_preview": _preview(result),
            },
        )

    def _note_ask_replies(
        self, result: dict[str, Any], question: str = ""
    ) -> None:
        """Record the user's ask_user answer(s) for the reviewer's history (§8.2),
        together with the agent's question — shown to the judge explicitly framed as
        agent-authored data (same Rule-3 discipline as tool arguments), so a structured
        answer counts as evidence for exactly the question's scope (owner ruling
        2026-08-24). Anchored to the number of user messages present now, so the merge
        stays chronological however the session continues.

        A fresh answer also resets the §8.4 denial streak: the user is present and just
        gave direction — the reviewer deserves a fresh look at what follows."""
        self._reviewer_denials = 0
        anchor = sum(1 for m in self.messages if m.get("role") == "user")
        answers = result.get("answers")
        # Skipped questions answer None (OPE-153) — dropped here, else str(None) files "None"
        # as something the user actually said.
        values = (
            [_answer_as_text(v) for v in answers.values() if v is not None]
            if isinstance(answers, dict)
            else [_answer_as_text(result.get("answer") or "")]
        )
        q = (question or "").strip()
        for text in values:
            text = text.strip()
            if text:
                self._ask_replies.append((anchor, text, q))

    def _inject_steering(self) -> None:
        for text, source in self._steering:
            message: dict[str, Any] = {
                "role": "user",
                "content": text,
                "ts": time.time(),
            }
            if source is not None:
                message["source"] = source
            self._add_message(message)
        self._steering = []

    def _outbound_messages(self) -> list[dict[str, Any]]:
        """`self.messages` prepared for the provider. The SOLE provider feed (see `_astream`).

        Every message is stripped of the display-only sidecars — `source`, `_display`, and
        `ts` — (providers reject unknown keys), unconditionally — whether or not a
        `<system-context>` block is added. When a context provider yields a non-empty
        string, an ephemeral `<system-context>` block is appended as its own trailing
        `{"role": "user"}` message — an INDEPENDENT message, not glued onto the last real
        user message. Gluing it on used to change that message's bytes every turn (the
        block rides only the newest user message), which invalidated every provider-side
        prompt cache of the conversation prefix on every single turn; as a separate tail
        message, the persisted history stays byte-stable turn over turn and providers can
        place their cache breakpoint before the tail (anthropic keys off
        `SYSTEM_CONTEXT_OPEN` to find it). A partial assistant turn abandoned by a turn
        that died mid-stream — identified by the error/interrupted notice that follows it —
        is dropped too: display-only like the notices, and rejected outright by several
        providers as the final message. Never mutates `self.messages`, so none of this is
        persisted/replayed.
        """
        # Strip the display-only sidecars — `source` (connector cards), `_display`
        # (e.g. filter-hidden counts), `ts` (append-time timestamps), `t0` (when the tool
        # actually started running), `reasoning` (thinking text), `usage` (token counts),
        # `max_output_tokens` (the ceiling sent, OPE-177) and `finish_reason`/`truncated`/
        # `aborted` (how the round-trip ended) — copying only messages that carry one. Whole `notice` messages (error/interrupted/
        # model-switch markers) are display-only too, and so is an `aborted` assistant
        # message (the thinking from a turn that delivered nothing, kept for the
        # transcript alone): both are dropped entirely rather than stripped, because an
        # empty assistant turn re-sent every round is precisely what it must never become.
        _SIDECARS = (
            "source",
            "_display",
            "_preflight",
            "_outside",
            "ts",
            "t0",
            "mid",
            "reasoning",
            "usage",
            "timings",
            "max_output_tokens",
            "finish_reason",
            "truncated",
            "aborted",
            "replay",
        )
        # Auto-compaction (OPE-27): everything before the boundary is represented by the
        # compacted block. Outbound-only — the canonical history stays intact — and the
        # block+tail are byte-stable between turns, so prompt caching keeps working.
        source_messages = _compaction.apply_to_outbound(
            self.messages, self.compaction_state
        )
        # A turn that dies mid-stream (provider error, interrupt) leaves its partial assistant
        # message in the transcript — so the user can still see what streamed — followed by the
        # notice saying why it stopped. That partial is display-only in the same sense the
        # notices are: not a turn the model finished, and several providers reject it as the
        # FINAL message (Gemini: "Requests ending with a model turn are not supported"; Claude
        # 4.6+: "does not support assistant message prefill"; older Claude: "final assistant
        # content cannot end with trailing whitespace"). `retry()` replays the same tail, so
        # the session wedges for good. The trailing notice is what identifies it: a COMPLETED
        # turn's assistant message looks identical but has no error/interrupted notice after
        # it, and must be kept (its `extras` sidecar is replayed back to the owning provider).
        # Trailing `tool_calls` mean a turn suspended awaiting durable resume, never an
        # abandoned one. Consecutive failed retries stack one partial each, so walk back
        # through the whole run.
        abandoned: set[int] = set()
        failed = False
        for i in range(len(source_messages) - 1, -1, -1):
            message = source_messages[i]
            if message.get("role") == "notice":
                failed = failed or message.get("kind") in ("error", "interrupted")
                continue
            if (
                failed
                and message.get("role") == "assistant"
                and not message.get("tool_calls")
            ):
                abandoned.add(i)
                failed = False  # that notice belongs to this partial
                continue
            break
        out = [
            (
                # OPE-171: a length-truncated, action-free reply is replayed as a stub.
                {"role": "assistant", "content": TRUNCATION_STUB}
                if msg.get("replay") == "stub"
                else {k: v for k, v in msg.items() if k not in _SIDECARS}
                if any(s in msg for s in _SIDECARS)
                else msg
            )
            for i, msg in enumerate(source_messages)
            if msg.get("role") != "notice"
            and not msg.get("aborted")
            and i not in abandoned
        ]
        # 开工前核对 (replay-side only): the synthetic ask_user exchange becomes one user
        # message carrying the brief — see `_fold_preflight_exchange` for why a synthetic
        # tool call must never reach a provider.
        out = _fold_preflight_exchange(out)
        # Crash/interrupt repair (replay-side only): an assistant tool_call whose
        # result never landed — the process died or the turn was interrupted between
        # persisting the assistant message and its tool outputs — makes strict
        # providers reject the whole conversation ("No tool output found for function
        # call …"), bricking the durable session. Synthesize a stub result for each
        # dangling id, appended after the round's real tool replies; the canonical
        # history stays untouched, and when nothing dangles the list is identical.
        repaired: list[dict[str, Any]] = []
        i = 0
        while i < len(out):
            msg = out[i]
            repaired.append(msg)
            i += 1
            if msg.get("role") != "assistant":
                continue
            call_ids = _calls_awaiting_output(msg)
            if not call_ids:
                continue
            answered: set[str] = set()
            while i < len(out) and out[i].get("role") == "tool":
                answered.add(str(out[i].get("tool_call_id") or ""))
                repaired.append(out[i])
                i += 1
            for call_id in call_ids:
                if call_id not in answered:
                    repaired.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": "[tool execution was interrupted before returning a result]",
                        }
                    )
        out = repaired
        # PDF attachments (stored as `file` parts) are adapted to the ACTIVE model right
        # here — never in the persisted history — so a mid-session model switch always
        # re-decides: native PDF models get the real document, the rest get the local
        # text-extract/page-image fallback (pdf_support.py).
        if any(
            isinstance(p, dict) and p.get("type") == "file"
            for msg in out
            if isinstance(msg.get("content"), list)
            for p in msg["content"]
        ):
            caps = self._model_capabilities(self.model)
            if not getattr(caps, "pdf", False):
                from . import pdf_support

                out = [
                    (
                        {
                            **msg,
                            "content": pdf_support.adapt_content(msg["content"], caps),
                        }
                        if isinstance(msg.get("content"), list)
                        else msg
                    )
                    for msg in out
                ]

        # Images get the same per-turn treatment: a model without vision receives a visible
        # placeholder instead of a payload it would reject. Like the PDF path, this re-decides
        # per call, so a mid-session switch to/from a vision model always does the right thing.
        if any(
            isinstance(p, dict) and p.get("type") == "image_url"
            for msg in out
            if isinstance(msg.get("content"), list)
            for p in msg["content"]
        ):
            caps = self._model_capabilities(self.model)
            if not getattr(caps, "vision", False):
                placeholder = {
                    "type": "text",
                    "text": "[image attachment — not viewable by this model]",
                }
                out = [
                    (
                        {
                            **msg,
                            "content": [
                                (
                                    placeholder
                                    if isinstance(p, dict)
                                    and p.get("type") == "image_url"
                                    else p
                                )
                                for p in msg["content"]
                            ],
                        }
                        if isinstance(msg.get("content"), list)
                        else msg
                    )
                    for msg in out
                ]

        # Repeated identical reads: keep only the newest copy. Runs here — on the
        # post-compaction view, before the `<system-context>` tail is added — so it
        # dedupes exactly the verbatim history the provider is about to see. Outbound-only
        # like everything above. `_supersede_repeated_reads` says how this sits against
        # `_clip_tool_result` and compaction.
        out = _supersede_repeated_reads(out)

        context = (
            self.context_provider() if self.context_provider is not None else ""
        ) or ""
        self._last_context_block = context
        brief = self._preflight_brief()
        parts = [p for p in (context, brief) if p]
        if not parts:
            return out
        block = f"{SYSTEM_CONTEXT_OPEN}\n" + "\n\n".join(parts) + "\n</system-context>"
        out.append({"role": "user", "content": block})
        return out


# Read-only tools whose answer is fully determined by their arguments: called twice with
# byte-identical arguments, the second call can only be a newer copy of the first. `run_shell`
# is deliberately absent — two identical commands can straddle a change the model is comparing
# across, and the older output is the half of that comparison. (`read_file`/`list_files`/
# `grep`/`git_log` are all ours — see catalog.py; `list_files` replaced the aisuite
# toolkit's files-only listing in OPE-203. `read_spreadsheet`/`read_document`
# (tools/office.py, tools/document.py) are ours too, same reasoning: a window of a
# workbook/document re-read with the same path/sheet/start_row is the same window, not
# new information.)
_IDEMPOTENT_READS = frozenset(
    {"read_file", "grep", "list_files", "git_log", "read_spreadsheet", "read_document"}
)
_SUPERSEDED_NOTE = (
    "[superseded — this exact read was repeated later in the conversation; "
    "see the newer result]"
)
# Collapsing rewrites history mid-thread, which costs one cache miss to buy a permanently
# smaller context. Only worth it when the copy being dropped is actually large. Must stay
# BELOW `_TOOL_RESULT_MAX_CHARS`: every result in history was already clipped to that cap
# on the way in, so a floor at or above it would mean nothing ever qualifies.
_SUPERSEDE_MIN_CHARS = 2_000


def _supersede_repeated_reads(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep only the newest result of each repeated identical read.

    Reading the same file three times leaves three full copies in the transcript, and every
    later round-trip pays for all three. Compaction already rules that a stale memory of a
    file is worse than no memory (`compaction.py`) — but it only fires at the window
    threshold, so a turn can run a hundred calls before it applies. This applies the same
    rule every turn. Outbound-only: the canonical history keeps every copy.

    Where it sits against the other two bounds on what a tool result costs:

    - `_clip_tool_result` runs at APPEND time, so every result seen here is already at most
      `_TOOL_RESULT_MAX_CHARS`. The two are orthogonal — the clip bounds what ONE result may
      cost, this bounds how many times the SAME result is paid for — and the order is fixed
      by where each lives: clip first (into history), supersede later (out of it). A read
      clipped at the cap is the typical customer: four reads of one big file leave four
      8,000-char copies in history, and this sends one.
    - Compaction (`_compaction.apply_to_outbound`) has already replaced everything before
      its boundary with the summary block by the time this runs, so only the verbatim tail
      is scanned; a read whose twin was summarized away has no older copy to supersede.

    The newest copy wins even when it is an error or the crash-repair stub: the model then
    sees the note, sees the error, and re-reads — one extra read, never a silently stale file.
    """
    calls: dict[str, tuple[str, str]] = {}
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            if fn.get("name") in _IDEMPOTENT_READS and tc.get("id"):
                calls[tc["id"]] = (fn["name"], fn.get("arguments") or "")
    if not calls:
        return messages
    newest: dict[tuple[str, str], str] = {}
    sizes: dict[str, int] = {}
    for msg in messages:
        if msg.get("role") != "tool":
            continue
        call_id = msg.get("tool_call_id")
        key = calls.get(call_id)
        if key is None or not isinstance(msg.get("content"), str):
            continue
        newest[key] = call_id
        sizes[call_id] = len(msg["content"])
    stale = {
        call_id
        for call_id, key in calls.items()
        if newest.get(key) not in (None, call_id)
        and sizes.get(call_id, 0) >= _SUPERSEDE_MIN_CHARS
    }
    if not stale:
        return messages
    return [
        (
            {**msg, "content": _SUPERSEDED_NOTE}
            if msg.get("role") == "tool" and msg.get("tool_call_id") in stale
            else msg
        )
        for msg in messages
    ]


def _calls_awaiting_output(message: dict[str, Any]) -> list[str]:
    """Every call id on one assistant message that a strict provider will demand a result for,
    in call order and deduped.

    Canonical `tool_calls` is the usual source, but it is not the only one: a provider-private
    sidecar (`_openai`) is replayed to that provider VERBATIM, so a `function_call` item living
    only there is sent unanswered and 400s the whole conversation ("No tool output found for
    function call …") even though the canonical fields look clean. Reading both keeps the repair
    honest about what actually goes on the wire.
    """
    ids = [str((call or {}).get("id") or "") for call in message.get("tool_calls") or []]
    for key, sidecar in message.items():
        if not key.startswith("_") or not isinstance(sidecar, dict):
            continue
        for item in sidecar.get("items") or []:
            if isinstance(item, dict) and item.get("type") == "function_call":
                ids.append(str(item.get("call_id") or ""))
    return list(dict.fromkeys(i for i in ids if i))


def _models_that_report_finish(
    messages: list[dict[str, Any]], default_model: str
) -> set[str]:
    """Which models this conversation has already been seen reporting a finish reason —
    `TurnEngine._finish_reason_seen`, recovered from the record.

    Without this the gate would be re-learned from scratch on every restart, engine
    eviction and session resume, and the first genuinely severed stream after each of
    those would be filed as "the model returned an empty response" — wrong on the facts,
    and worth only the one courtesy retry an empty answer gets.

    The model id rides the `usage` sidecar, tagged there so per-model rollups survive a
    mid-session switch, and a message carrying one is attributed to that model wherever it
    sits. A message WITHOUT one is the awkward case, and it is not rare: `usage` is only
    written when the backend reported any, and "reports a finish reason but no usage" is
    exactly the shape of the compat endpoints this gate exists for. Such a message can
    only be credited to the current model when nothing has switched since — so attribution
    stops at the last `model_switch` marker, and anything untagged before it is skipped
    rather than guessed. Guessing there is the one mistake that matters: it would vouch
    for a model that has never been watched, which is precisely what the gate is for."""
    seen: set[str] = set()
    history = messages or []
    # Everything after the last switch was produced by the model in play now; before it,
    # by something we can't name without a tag.
    current_segment = 1 + max(
        (
            i
            for i, m in enumerate(history)
            if m.get("role") == "notice" and m.get("kind") == "model_switch"
        ),
        default=-1,
    )
    for index, message in enumerate(history):
        if message.get("role") != "assistant" or not message.get("finish_reason"):
            continue
        usage = message.get("usage")
        model = (usage or {}).get("model") if isinstance(usage, dict) else None
        if model:
            seen.add(str(model))
        elif index >= current_segment:
            seen.add(default_model)
    return seen


def _assistant_message(
    turn: AssistantTurn,
    model: Optional[str] = None,
    *,
    aborted: bool = False,
    timings: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "content": turn.text or "",
        "ts": time.time(),
    }
    if aborted:
        # This turn delivered nothing — it is kept ONLY to show the user the thinking they
        # watched before the stream died. `_outbound_messages` drops the whole message, so
        # no provider ever sees a blank assistant turn (and no model learns to imitate it).
        message["aborted"] = True
    if turn.usage is not None:
        # Display/aggregation sidecar (like `reasoning`): persisted with the message,
        # stripped before provider calls. Tagged with the model that produced it so
        # per-model rollups survive mid-session model switches.
        message["usage"] = {"model": model, **turn.usage.as_dict()}
    if timings:
        message["timings"] = timings
    if turn.reasoning:
        # Display-only thinking text — rendered by the GUI, stripped for every provider
        # (`_outbound_messages`); provider-private replay blocks go via `extras` instead.
        message["reasoning"] = turn.reasoning
    if turn.finish_reason:
        # How the round-trip ended, kept so a stored transcript can be told apart after
        # the fact: a severed stream (no finish reason at all) vs. the output-token limit
        # vs. a model that really did answer with nothing. Dropping it is what made the
        # 2026-09-18 report unexplainable from the record alone. Display/diagnostic
        # sidecar like `usage` — stripped before every provider call.
        message["finish_reason"] = turn.finish_reason
    if turn.output_limit:
        # The per-reply output ceiling the provider actually sent (OPE-177), so a
        # `length` finish can be read against the limit that produced it. Display
        # sidecar like `usage`: stripped before every provider call.
        message["max_output_tokens"] = turn.output_limit
    if turn.truncated:
        # Only set when the provider can tell a cut stream from a clean one, and only
        # when it was cut (providers/base.py) — so its absence means "clean", never
        # "unknown from a backend that doesn't say".
        message["truncated"] = True
    if turn.extras:
        # Provider-private sidecars (e.g. `_gemini` thought signatures) persist with the
        # message; the owning provider reattaches them, the rest strip them (base.py).
        message.update(turn.extras)
    if turn.tool_calls:
        message["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
            }
            for tc in turn.tool_calls
        ]
    return message


_MANGLED_PREVIEW_CHARS = 200


def _is_mangled(tool_call: ToolCall) -> bool:
    """Provider arg-parsers fall back to `{"_raw": <unparsed text>}` when a tool call's
    arguments aren't a JSON object (typically a stream truncated mid-arguments)."""
    return set(tool_call.arguments or {}) == {"_raw"}


def _sanitize_mangled_calls(turn: AssistantTurn) -> None:
    """Shrink each mangled call's stored raw text to a short preview BEFORE the turn
    enters history. The full text is junk (half a JSON document): replaying it costs
    thousands of tokens per turn and, worse, teaches the model that `_raw` is a real
    parameter shape it should imitate."""
    for tc in turn.tool_calls:
        if _is_mangled(tc):
            raw = str(tc.arguments.get("_raw") or "")
            if len(raw) > _MANGLED_PREVIEW_CHARS:
                tc.arguments = {
                    "_raw": raw[:_MANGLED_PREVIEW_CHARS]
                    + f"… [unparsed tool-call text, {len(raw)} chars, truncated in history]"
                }


# The one place a bound can be put on what a tool result costs FOREVER. A tool result is
# appended to history and then re-sent on every subsequent round trip of the session, so
# its size is paid once per remaining turn, not once. Until this cap existed the engine
# enforced nothing and the ceiling was whatever each tool happened to choose — `run_shell`
# alone allows 20,000 chars (~5,000 tokens), i.e. a SINGLE call could plant more in the
# history than the entire system prompt and tool catalogue combined.
#
# 8,000 chars is deliberately generous: it clears a long file read or a full test run, so
# the cap only bites on genuinely runaway output (a `find /`, a minified bundle, a 50k-line
# log). The trailing marker is written FOR THE MODEL — it says how much was dropped and
# what to do about it, because a silent truncation reads as "that's all there was" and
# sends the model off reasoning about a file it only half saw.
_TOOL_RESULT_MAX_CHARS = 8_000
_TOOL_RESULT_HEAD_SHARE = 0.7  # keep mostly the head; the tail usually holds the summary


def _clip_tool_result(content: str) -> str:
    """Bound one tool result before it enters history. Keeps a head and a tail — the head
    because output is usually front-loaded, the tail because exit codes, totals and error
    summaries live at the end and dropping them is what makes a truncation misleading."""
    if len(content) <= _TOOL_RESULT_MAX_CHARS:
        return content
    budget = _TOOL_RESULT_MAX_CHARS
    head = int(budget * _TOOL_RESULT_HEAD_SHARE)
    tail = budget - head
    dropped = len(content) - budget
    return (
        content[:head]
        + f"\n\n… [{dropped} chars omitted from the middle of this result to keep the "
        "conversation affordable — it is NOT the whole output. Re-run narrowed (a filter, "
        "a line range, a smaller path) if you need what was dropped.]\n\n"
        + content[-tail:]
    )


# Tool-call id prefix of the engine's own 开工前核对 ask_user (`_preflight`). Provider-assigned
# ids never look like this, and the id is persisted, so it is the one signal that survives a
# durable resume and cannot be forged from the model side.
PREFLIGHT_ID_PREFIX = "preflight:"


_PREFLIGHT_FOLD_PREFIX = "（开工前核对：用户在提问卡上确认的任务要素，优先级高于你自己的推断）\n"


def _fold_preflight_exchange(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Outbound-only: drop the synthetic `preflight:*` assistant tool call and turn its
    tool result into a plain user message carrying the brief.

    The canonical history keeps the exchange as a real ask_user round-trip (transcript,
    Inbox idempotency and durable resume all key off the `preflight:` id), but providers
    reject a tool call they did not author, each in its own way — observed live on
    2026-10-14: Anthropic 400s on the id (`^[a-zA-Z0-9_-]+$`, no colon) and Gemini 3+
    400s on the missing thought_signature of a functionCall part. The exchange IS the
    user's answers, so a user message is also the honest shape; every route (Anthropic,
    OpenAI, Gemini 3.8, Gemini 4) accepted it in the same live check."""
    out: list[dict[str, Any]] = []
    pending: set[str] = set()
    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            ids = [str(c.get("id") or "") for c in (msg.get("tool_calls") or [])]
            if ids and all(i.startswith(PREFLIGHT_ID_PREFIX) for i in ids):
                pending.update(ids)
                continue
        if role == "tool" and str(msg.get("tool_call_id") or "") in pending:
            pending.discard(str(msg.get("tool_call_id") or ""))
            out.append({"role": "user", "content": _preflight_fold_text(msg.get("content"))})
            continue
        out.append(msg)
    return out


def _preflight_fold_text(content: Any) -> str:
    """The brief from a pre-flight tool result (its `brief` field), or the raw result when
    the result has no brief (never empty: the user did answer or skip)."""
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict) and parsed.get("brief"):
        return _PREFLIGHT_FOLD_PREFIX + str(parsed["brief"])
    return _PREFLIGHT_FOLD_PREFIX + text


def _user_text(content: Any) -> str:
    """The typed text of a user message: the string itself, or the text parts of an
    OpenAI content-parts list (attachments contribute nothing)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(p.get("text") or "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return ""


def _attachment_names(content: Any) -> list[str]:
    """Attachment names/kinds riding a content-parts user message, for the diagnosis."""
    if not isinstance(content, list):
        return []
    names: list[str] = []
    for p in content:
        if not isinstance(p, dict):
            continue
        if p.get("type") == "file":
            names.append(str((p.get("file") or {}).get("filename") or "attachment.pdf"))
        elif p.get("type") == "image_url":
            names.append("image")
    return names


def _answer_as_text(value: Any) -> str:
    """An ask_user answer as one line — multi-select answers are lists since the comma
    fix (tools/ask.py `_answer_value`)."""
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value or "")


def _tool_result_message(tool_call: ToolCall, result: Any) -> dict[str, Any]:
    content = result if isinstance(result, str) else json.dumps(result, default=str)
    return {
        "role": "tool",
        "tool_call_id": tool_call.id,
        "content": _clip_tool_result(content),
        "ts": time.time(),
    }


def _origin_fields(origin: dict[str, Any]) -> dict[str, Any]:
    """The approval-provenance fields, as the TOOL_FINISHED event and the persisted
    `_display` sidecar both carry them."""
    return {
        "approval_origin": origin.get("origin", ""),
        **({"approval_note": origin["note"]} if origin.get("note") else {}),
        **({"approval_grant": origin["grant"]} if origin.get("grant") else {}),
        **({"approval_tier": origin["tier"]} if origin.get("tier") else {}),
        **({"approval_effect": origin["effect"]} if origin.get("effect") else {}),
    }


def _call_outcome(tool_call: ToolCall, result: Any, status: str) -> dict[str, Any]:
    """What the turn summary needs beyond the 300-char preview (OPE-238): a non-ok
    status, and for `run_shell` the exit code (None when unknown), whether it timed
    out, and whether it was only started in the background."""
    out: dict[str, Any] = {}
    if status != "ok":
        out["status"] = status
    if tool_call.name == "run_shell" and isinstance(result, dict):
        if result.get("task_id") and result.get("status") == "running":
            out["background"] = True
        elif "exit_code" in result:
            code = result.get("exit_code")
            out["exit_code"] = code if isinstance(code, int) and not isinstance(code, bool) else None
            if result.get("timed_out"):
                out["timed_out"] = True
    return out


def _tool_error_message(tool_call: ToolCall, reason: str) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": tool_call.id,
        "content": json.dumps({"error": "tool call not executed", "reason": reason}),
        "ts": time.time(),
    }


def _preview(value: Any, max_chars: int = 300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = text.replace("\n", "\\n")
    return text if len(text) <= max_chars else text[: max_chars - 3] + "..."
