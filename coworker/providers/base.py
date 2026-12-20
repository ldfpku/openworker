"""Provider-agnostic model access layer.

The runtime never imports a provider SDK directly — it talks to a `ProviderClient`.
Implementations: `OpenAIResponsesProvider` (native OpenAI via `/v1/responses`),
`OpenAIProvider` (Chat Completions — the compat world), and the native
Anthropic/Gemini/Bedrock/Vertex providers, all selected by the registry/router.
"""

from __future__ import annotations

import logging
import threading
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)

# Opening tag of the ephemeral per-turn context block the engine appends as its own
# trailing user message (engine._outbound_messages). Shared here so providers can
# recognize the block — it changes every turn (live clock, skills rescan), so cache
# breakpoints must land on the last message BEFORE it, never on it.
SYSTEM_CONTEXT_OPEN = "<system-context>"

_session_local = threading.local()


def current_session_id() -> str:
    """Return the active engine session id on the current thread, or '' when outside one."""
    val = getattr(_session_local, "session_id", "")
    return val if isinstance(val, str) else ""


@contextmanager
def session_scope(session_id: Optional[str]) -> Iterator[None]:
    """Bind `session_id` to the current worker thread for downstream self-hosted gateways."""
    clean = (session_id or "").strip()
    if not clean:
        yield
        return
    prev = getattr(_session_local, "session_id", "")
    _session_local.session_id = clean
    try:
        yield
    finally:
        _session_local.session_id = prev


def bounded_client(client: Any, timeout: Any) -> Any:
    """A per-call clone of an SDK client with automatic retries off, for a call that
    carries an explicit `timeout`.

    A timeout is only a wall-clock bound if nothing silently multiplies it. The OpenAI SDK
    defaults to `max_retries=2` and counts a timed-out request as retryable, so a caller
    that asks for 60s can still be kept waiting 180s — which is exactly how a one-shot
    helper (Enhance prompt, auto-title) turns into an unexplained hang instead of a clean
    failure. `with_options` returns a shallow copy sharing the same HTTP pool, so this
    costs nothing and never mutates the cached client other calls are using.

    `timeout` None (every normal turn) returns the client untouched: the agent loop wants
    the SDK's own resilience. Clients without `with_options` (test fakes, hand-rolled
    stand-ins) are returned unchanged too — the request-level timeout still applies there,
    it just isn't protected from retries.
    """
    if timeout is None:
        return client
    with_options = getattr(client, "with_options", None)
    if not callable(with_options):
        return client
    try:
        return with_options(max_retries=0)
    except Exception:  # noqa: BLE001 - a clone we can't make is no reason to fail the call
        return client


def close_stream(stream: Any) -> None:
    """Best-effort explicit close of an SDK stream object, from the `finally` of a
    provider's `stream()` generator.

    Several provider SDKs (openai, anthropic) build the streaming iterator with a
    reference cycle back to the client/stream object (`self._iterator = self.__stream__()`),
    so their `__del__`/`close`-on-GC path only runs once the cycle is collected, not the
    moment the last reference drops — a consumer that stops iterating (a chat turn the
    user cancels) leaves the underlying HTTP connection open until GC happens to run.
    Calling `stream.close()` here severs that instead of waiting on GC.

    `stream` may be anything: a bare generator, a test double, or an object with no
    `close` at all — those are silently skipped, since the whole codebase's fake/streaming
    stand-ins are never required to implement it. And any `Exception` `close()` itself
    raises is only ever logged at debug level, never re-raised: this always runs from a
    `finally`, frequently while a real exception (or GeneratorExit) is already
    propagating out of the generator, and a close failure must never clobber that
    in-flight error. Only `Exception` is caught, not `BaseException` — a `close()` that
    raises e.g. `KeyboardInterrupt` would still propagate and clobber it, but real SDK
    `close` methods are plain synchronous calls with nothing that realistically raises
    one, so this is a known, accepted gap rather than a guarantee this function makes.
    """
    close = getattr(stream, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception:  # noqa: BLE001 - never let a close failure mask the real error
        logger.debug("close_stream: stream.close() raised", exc_info=True)


@dataclass
class ToolCall:
    """A single tool call requested by the model, with parsed arguments."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class TokenUsage:
    """Normalized token counts for one model round-trip.

    `input` counts only fresh (uncached) prompt tokens; cached prompt tokens are
    split into `cache_read`/`cache_write`. Providers that don't report a cache
    split (Ollama, most compat vendors) leave the cache fields at 0. `output`
    includes thinking tokens where the vendor bills them as output (Gemini).

    For observability (E3) a count the provider did not send must read as unknown, not
    0: `cache_read_reported` / `cache_write_reported` say whether it was sent, and
    `reasoning` (thinking tokens within `output`) is None when not sent. The int fields
    stay ints, so existing sums are unchanged.
    """

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    # Not part of equality: two usages with the same counts are equal, as before.
    reasoning: Optional[int] = field(default=None, compare=False)
    cache_read_reported: bool = field(default=True, compare=False)
    cache_write_reported: bool = field(default=True, compare=False)

    @property
    def context_tokens(self) -> int:
        """Prompt-side total — what actually occupied the context window."""
        return self.input + self.cache_read + self.cache_write

    def as_dict(self) -> dict[str, int]:
        return {
            "input": self.input,
            "output": self.output,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
        }


@dataclass
class RoundTimings:
    """Wire-level streaming timings for one model round-trip (milliseconds)."""

    ttft_ms: Optional[int] = None
    decode_ms: Optional[int] = None
    thinking_ms: Optional[int] = None


class StreamStopwatch:
    """Tracks TTFT, pure decode duration, and thinking duration across stream chunks."""

    def __init__(self, clock: Any = time.perf_counter) -> None:
        self._clock = clock
        self._started = clock()
        self._first_token: Optional[float] = None
        self._first_reasoning: Optional[float] = None
        self._last_reasoning: Optional[float] = None
        self._first_post_reasoning: Optional[float] = None

    def reset(self) -> None:
        self._started = self._clock()
        self._first_token = None
        self._first_reasoning = None
        self._last_reasoning = None
        self._first_post_reasoning = None

    def on_reasoning(self) -> None:
        now = self._clock()
        if self._first_token is None:
            self._first_token = now
        if self._first_reasoning is None:
            self._first_reasoning = now
        self._last_reasoning = now

    def on_output(self) -> None:
        now = self._clock()
        if self._first_token is None:
            self._first_token = now
        if self._first_reasoning is not None and self._first_post_reasoning is None:
            self._first_post_reasoning = now

    def finish(self) -> Optional[RoundTimings]:
        if self._first_token is None:
            return None
        ended = self._clock()
        ttft_ms = max(0, round((self._first_token - self._started) * 1000))
        decode_ms = max(0, round((ended - self._first_token) * 1000))
        thinking_ms: Optional[int] = None
        if self._first_reasoning is not None:
            think_end = self._first_post_reasoning or self._last_reasoning or ended
            thinking_ms = max(0, round((think_end - self._first_reasoning) * 1000))
        return RoundTimings(
            ttft_ms=ttft_ms,
            decode_ms=decode_ms,
            thinking_ms=thinking_ms,
        )


@dataclass
class AssistantTurn:
    """One assistant response: free text and/or a set of tool calls."""

    text: Optional[str] = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: Optional[str] = None
    raw: Any = field(default=None, repr=False, compare=False)
    # The model's thinking text (DeepSeek reasoning_content, Gemini thought summaries, …).
    # Display-only: persisted on the assistant message as the `reasoning` sidecar and shown
    # in the GUI, but stripped before every provider call — never replayed as context.
    reasoning: Optional[str] = None
    # Provider-private sidecars to persist on the canonical assistant message
    # (underscore-prefixed keys, e.g. `_gemini` thought signatures). Contract: the
    # owning provider consumes its own key when converting history; every other
    # provider must strip or ignore foreign underscore keys before its wire call.
    extras: dict[str, Any] = field(default_factory=dict)
    # Token counts for this round-trip, normalized across providers. None when the
    # backend didn't report usage (some compat servers) — never guessed.
    usage: Optional[TokenUsage] = None
    # True when the STREAM ended without the provider ever reporting a finish reason —
    # i.e. the response was severed mid-flight rather than completed. Only providers that
    # always report one on a clean finish set this (OpenAI-compatible chat streaming,
    # where the last choice chunk always carries `finish_reason`); everywhere else it
    # stays False, so a backend that simply doesn't report finish reasons can never be
    # mistaken for a cut connection. Usage is NOT a substitute signal here: plenty of
    # compat endpoints ignore `stream_options.include_usage` on a perfectly good stream.
    truncated: bool = False
    # The per-reply output-token ceiling the provider actually sent on this request
    # (`max_tokens` / `max_completion_tokens` / `max_output_tokens`), after any
    # provider-side adjustment (Anthropic budget floor, OpenAI rename). None when the
    # provider left it to the server. Persisted on the assistant message as the
    # `max_output_tokens` sidecar so a run record states its ceiling (OPE-177).
    output_limit: Optional[int] = None
    # Wire-level streaming timings (TTFT, pure decode window, thinking duration).
    timings: Optional[RoundTimings] = None

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


@dataclass(frozen=True)
class ModelCapabilities:
    """What a given model/provider can do; used for graceful degradation."""

    tools: bool = True
    vision: bool = False
    # Native PDF ingestion (OpenAI `file` part / Anthropic document / Gemini inline_data).
    # Models without it get a local fallback: text extraction or page images (pdf_support.py).
    pdf: bool = False
    parallel_tool_calls: bool = True
    streaming: bool = True


@dataclass
class StreamChunk:
    """One streamed piece: a text and/or reasoning delta, and/or (final) the full turn."""

    text_delta: Optional[str] = None
    reasoning_delta: Optional[str] = None
    turn: Optional[AssistantTurn] = None


class ProviderClient(ABC):
    """Single-shot, provider-agnostic completion interface.

    Deliberately blocking (the turn engine wraps it in `asyncio.to_thread`) and
    deliberately without a `max_turns` loop — the runtime owns the agent loop.
    """

    @abstractmethod
    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        **settings: Any,
    ) -> AssistantTurn:
        """Return one assistant turn for the given messages/tools."""

    @abstractmethod
    def capabilities(self, model: str) -> ModelCapabilities:
        """Return capability flags for the given model."""

    def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        **settings: Any,
    ):
        """Yield StreamChunks. Default: no token streaming — one final chunk with the
        full turn. Providers that support streaming (OpenAIProvider) override this."""
        yield StreamChunk(
            turn=self.complete(model=model, messages=messages, tools=tools, **settings)
        )
