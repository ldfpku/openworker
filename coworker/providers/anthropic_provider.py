"""Anthropic provider — native Claude Messages API.

The runtime's canonical message format is OpenAI-shaped (that is what the engine builds and
persists), so this module is mostly a pair of pure converters: OpenAI-style messages → Anthropic
`messages` + `system`, and OpenAI function schemas → Anthropic `tools`. The Messages API differs
from chat.completions in ways the converters must absorb:

- `system` is a top-level param, not a message role.
- Assistant tool calls are `tool_use` content blocks (input is a dict, not a JSON string).
- Tool results are `tool_result` blocks that must ALL land in the single next user message —
  N consecutive `role:"tool"` messages collapse into one user message here.
- `max_tokens` is required.
- Extended thinking (opt-in via the provider profile's `thinking_budget` field): responses
  carry `thinking`/`redacted_thinking` blocks that MUST be replayed verbatim (signatures
  and all) ahead of the same turn's tool_use blocks when returning tool results — they ride
  the canonical assistant message as the `_anthropic` sidecar and are reattached here. The
  thinking text also lands on `AssistantTurn.reasoning` for display.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from .base import (
    SYSTEM_CONTEXT_OPEN,
    AssistantTurn,
    ModelCapabilities,
    ProviderClient,
    StreamChunk,
    StreamStopwatch,
    TokenUsage,
    ToolCall,
    bounded_client,
    close_stream,
)
from .capabilities import capabilities_for


def _usage_from(usage: Any) -> Optional[TokenUsage]:
    """Messages-API usage object → normalized counts (input_tokens excludes cache)."""
    if usage is None:
        return None
    read = getattr(usage, "cache_read_input_tokens", None)
    write = getattr(usage, "cache_creation_input_tokens", None)
    thinking = getattr(getattr(usage, "output_tokens_details", None), "thinking_tokens", None)
    return TokenUsage(
        input=int(getattr(usage, "input_tokens", 0) or 0),
        output=int(getattr(usage, "output_tokens", 0) or 0),
        cache_read=int(read or 0),
        cache_write=int(write or 0),
        reasoning=None if thinking is None else int(thinking),
        cache_read_reported=read is not None,
        cache_write_reported=write is not None,
    )


def _merge_final_usage(usage: Optional[TokenUsage], final: Any) -> Optional[TokenUsage]:
    """The stream's last `message_delta` usage holds the call's totals (observability E3):
    every count it carries replaces the opening event's."""
    if final is None:
        return usage
    usage = usage or TokenUsage()
    for attr, field in (("input_tokens", "input"), ("output_tokens", "output")):
        value = getattr(final, attr, None)
        if value:
            setattr(usage, field, int(value))
    read = getattr(final, "cache_read_input_tokens", None)
    if read is not None:
        usage.cache_read, usage.cache_read_reported = int(read), True
    write = getattr(final, "cache_creation_input_tokens", None)
    if write is not None:
        usage.cache_write, usage.cache_write_reported = int(write), True
    thinking = getattr(getattr(final, "output_tokens_details", None), "thinking_tokens", None)
    if thinking is not None:
        usage.reasoning = int(thinking)
    return usage


# Required by the Messages API; a ceiling, not a spend target. Sized for file
# generation, not just chat: a coworker writing a self-contained HTML report ships the
# whole file inside one tool call's arguments, and 16k proved too small in the field
# (the call truncates mid-arguments and the write fails). Current Claude models all
# accept ≥32k output.
DEFAULT_MAX_TOKENS = 32000

logger = logging.getLogger(__name__)

# The API offers exactly two ephemeral-cache tiers, 5m and 1h. 1h was chosen 2026-08-29
# as the baseline (owner call — the user wanted ~30min; 1h is the nearest tier) so the
# cached prefix survives cross-session reuse and mid-session idle, not just back-to-back
# turns. Tradeoff: a 2x write premium versus 1.25x at 5m, repaid by a single reuse.
_CACHE_TTL = "1h"


def _nonstreaming_timeout(max_tokens: int) -> Any:
    """Per-request timeout for NON-streaming completes, to opt out of an SDK guard.

    The SDK refuses a non-streaming `messages.create` outright — client-side, before any
    request goes out — when it estimates the call could exceed 10 minutes:

        ValueError: Streaming is required for operations that may take longer than 10 minutes.

    Its estimate is linear in max_tokens (`3600 * max_tokens / 128_000`), so anything above
    ~21.3k trips it, and DEFAULT_MAX_TOKENS is 32000. (The SDK also pins a handful of
    retired Opus 4/4.1 ids to 8192 for non-streaming — this app selects none of them, but
    it is why lowering the default ceiling would not be a general fix.)

    The guard only fires when the caller supplies no timeout, so passing one is the SDK's
    own escape hatch. We are overriding a 10-minute *heuristic*, NOT loosening a network
    timeout: the number below is the SDK's own extrapolation of how long this many tokens
    could take, so a request gets exactly the time it may legitimately need and no more.
    `connect` stays at the SDK's 5s so a dead network still fails fast.

    This lives at the call site rather than on the client because AnthropicProvider serves
    three client sources — the lazily built native one plus the AnthropicBedrock and
    AnthropicVertex clients that BedrockProvider/VertexProvider inject — and all three hit
    the same guard. It also leaves stream()'s timeout at the SDK default, since streaming
    is exempt and has no reason to wait longer.

    The class comes from the SDK, not from `httpx`: anthropic 1.0 moved to `httpx2`, and
    since this project depends on plain `httpx` as well, both are importable and reaching
    for the wrong one is a type error rather than a fallback. `anthropic.Timeout` is
    whichever is right for the installed version.
    """
    from anthropic import Timeout

    return Timeout(max(600.0, 3600.0 * int(max_tokens) / 128_000), connect=5.0)


# Extended thinking is ON by default (owner call 2026-07-23: no user-facing setting —
# most users wouldn't know what a budget is; a per-turn composer control is future work).
# The provider profile's `thinking_budget` remains a hidden override: a number replaces
# the default, 0 disables thinking (where the model allows disabling).
DEFAULT_THINKING_BUDGET = 8192

# API drift (2026): thinking config is MODEL-FAMILY specific.
# - The 4.5 generation (Haiku 4.5, Sonnet 4.5, Opus 4.5): thinking needs
#   {"type": "enabled", "budget_tokens": N}.
# - 4.6+ and the Claude 5 family (Fable/Mythos 5, Opus 4.8/4.7, Sonnet 5, the 4.6 pair):
#   budget_tokens is deprecated/REMOVED (hard 400 on 4.7+: '"thinking.type.enabled" is
#   not supported for this model') — use {"type": "adaptive"}. Fable 5 thinking is
#   always on and can't be disabled. `display: "summarized"` is required to get trace
#   text on 4.7+ (default "omitted" streams thinking blocks with EMPTY text).
#
# Only the 4.5 generation is listed. The Claude 2/3 and 4.0/4.1 entries that used to sit
# here are gone from every catalog this app can reach, and nothing in the repo selected
# them; a custom id from that era now gets the adaptive shape, which those models would
# reject — an acceptable trade for not carrying a table nobody can exercise.
_BUDGET_THINKING_PREFIXES = (
    "claude-haiku-4-5",
    "claude-sonnet-4-5",
    "claude-opus-4-5",
)


def _family(model: str) -> str:
    """A model id reduced to Anthropic's own spelling of the family name.

    The same model reaches this provider two ways: `claude-haiku-4-5` straight from
    Anthropic, and `anthropic/claude-haiku-4.5` when routed through Cloudflare AI Gateway
    (author prefix, dots instead of dashes). Every family check below picks a *different
    request shape* — budget vs adaptive thinking, refusal fallback on or off — so reading
    the gateway spelling as "unknown family" is a silent 400, not a missing nicety.
    """
    return model.rsplit("/", 1)[-1].replace(".", "-")


def _uses_budget_thinking(model: str) -> bool:
    return _family(model).startswith(_BUDGET_THINKING_PREFIXES)


# Fable/Mythos 5 run safety classifiers that can decline benign-adjacent requests
# (HTTP 200, stop_reason "refusal", empty or partial content). Recommended posture is
# the server-side fallback: the API re-serves the declined request on Opus 4.8 within
# the same call. Beta header + param, beta messages endpoint.
_FALLBACK_BETA = "server-side-fallback-2026-06-01"
_FALLBACK_MODEL = "claude-opus-4-8"


def _needs_refusal_fallback(model: str) -> bool:
    return _family(model).startswith(("claude-fable", "claude-mythos"))


def _raise_on_refusal(stop_reason: Any, raw: Any) -> None:
    """A refusal that survived the fallback chain becomes a normal provider error —
    the engine persists it as an error notice with Retry, instead of a silent blank."""
    if stop_reason != "refusal":
        return
    details = getattr(raw, "stop_details", None)
    category = getattr(details, "category", None)
    suffix = f" (category: {category})" if category else ""
    raise RuntimeError(
        "Claude's safety filter declined this request"
        + suffix
        + " — try rephrasing, or switch model and press Retry."
    )

# Anthropic stop_reason → the engine's OpenAI-shaped finish_reason vocabulary. `refusal`
# is DELIBERATELY absent: `_raise_on_refusal` fires unconditionally before either call
# site builds a turn, so a refusal never reaches this table — leaving an entry here would
# read as a live mapping and invite someone to rely on it. If that raise is ever relaxed
# into a normal turn, the entry to add is `"refusal": "content_filter"` (the engine's
# spelling for "something refused to let this through", which it never retries), matching
# what bedrock and gemini already map their block reasons to.
_STOP_REASON_MAP = {
    "end_turn": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "stop_sequence": "stop",
    "pause_turn": "stop",
}

# Settings the Messages API accepts; everything else (frequency_penalty, …) is dropped.
_SETTINGS_WHITELIST = {
    "max_tokens",
    "temperature",
    "top_p",
    "top_k",
    "stop_sequences",
    "metadata",
    "thinking",
}

# Sampling knobs the API rejects alongside extended thinking (temperature must stay 1).
_THINKING_INCOMPATIBLE = ("temperature", "top_p", "top_k")

_DATA_URL_RE = re.compile(
    r"^data:(image/[a-z0-9.+-]+);base64,(.+)$", re.IGNORECASE | re.DOTALL
)

_PDF_DATA_URL_RE = re.compile(
    r"^data:application/pdf;base64,(.+)$", re.IGNORECASE | re.DOTALL
)


def resolve_api_key(secrets: Any = None) -> Optional[str]:
    """Resolve the Anthropic API key: env `ANTHROPIC_API_KEY` first, else the SecretStore
    `provider:anthropic` profile (`{api_key}`). Same contract as the OpenAI resolver: the
    Tauri-launched sidecar does not inherit the shell env, so Settings-entered keys must work.
    """
    import os

    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key
    if secrets is not None:
        profile = secrets.get("provider:anthropic") or {}
        return profile.get("api_key") or None
    return None


def _parse_args(raw: Any) -> dict[str, Any]:
    """Tool-call arguments: dict passthrough, JSON string parse, `{"_raw": …}` fallback."""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"_raw": raw}
    except (TypeError, json.JSONDecodeError):
        return {"_raw": raw}


def _image_block(url: str) -> Optional[dict[str, Any]]:
    """An OpenAI `image_url` part → an Anthropic image block. Attachments are always data URLs
    (attachments.py); plain http(s) URLs map to a url source. Anything else → None."""
    match = _DATA_URL_RE.match(url or "")
    if match:
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": match.group(1).lower(),
                "data": match.group(2),
            },
        }
    if (url or "").startswith(("http://", "https://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    return None


def _document_block(part: dict[str, Any]) -> Optional[dict[str, Any]]:
    """An OpenAI `file` part (PDF data URL, attachments.py) → an Anthropic document block."""
    file = part.get("file") or {}
    match = _PDF_DATA_URL_RE.match(file.get("file_data") or "")
    if not match:
        return None
    block: dict[str, Any] = {
        "type": "document",
        "source": {
            "type": "base64",
            "media_type": "application/pdf",
            "data": match.group(1),
        },
    }
    name = file.get("filename")
    if name:
        block["title"] = str(name)
    return block


def _user_blocks(content: Any) -> list[dict[str, Any]]:
    """User content (str or OpenAI parts list) → Anthropic content blocks."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict[str, Any]] = []
    for part in content or []:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "text":
            text = part.get("text") or ""
            if text:
                blocks.append({"type": "text", "text": text})
        elif kind == "image_url":
            url = (part.get("image_url") or {}).get("url") or ""
            block = _image_block(url)
            blocks.append(
                block
                if block
                else {"type": "text", "text": "[unsupported image attachment]"}
            )
        elif kind == "file":
            block = _document_block(part)
            blocks.append(
                block
                if block
                else {"type": "text", "text": "[unsupported file attachment]"}
            )
    return blocks


def convert_messages(
    messages: list[dict[str, Any]],
) -> tuple[Optional[str], list[dict[str, Any]]]:
    """OpenAI-shaped history → (`system`, Anthropic `messages`).

    Leading system messages become the `system` param. Consecutive same-role outputs are folded
    into one message — this is what collapses a run of `role:"tool"` results (one per parallel
    call) into the single user message Anthropic requires, with any steering user text after.
    """
    system_parts: list[str] = []
    index = 0
    while index < len(messages) and messages[index].get("role") == "system":
        content = messages[index].get("content")
        if isinstance(content, str) and content:
            system_parts.append(content)
        index += 1

    converted: list[dict[str, Any]] = []
    for message in messages[index:]:
        role = message.get("role")
        if role == "system":
            # Defensive: a stray mid-thread system message rides as marked user text.
            text = message.get("content") or ""
            if text:
                converted.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": f"<system>\n{text}\n</system>"}
                        ],
                    }
                )
        elif role == "user":
            blocks = _user_blocks(message.get("content"))
            if blocks:
                converted.append({"role": "user", "content": blocks})
        elif role == "assistant":
            blocks = []
            # Replay thinking/redacted_thinking blocks VERBATIM, ahead of the turn's own
            # blocks — required whenever the turn's tool calls are being answered.
            blocks.extend((message.get("_anthropic") or {}).get("blocks") or [])
            text = message.get("content")
            if isinstance(text, str) and text:
                blocks.append({"type": "text", "text": text})
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.get("id") or "",
                        "name": function.get("name") or "",
                        "input": _parse_args(function.get("arguments")),
                    }
                )
            if blocks:
                converted.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            converted.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": message.get("tool_call_id") or "",
                            "content": str(message.get("content") or ""),
                        }
                    ],
                }
            )

    folded: list[dict[str, Any]] = []
    for message in converted:
        if (
            folded
            and folded[-1]["role"] == message["role"]
            # The per-turn <system-context> tail must stay its OWN entry (the API accepts
            # consecutive user messages): folded into the last real user message it would
            # change that message's bytes every turn, and _add_cache_breakpoints could no
            # longer skip it — the conversation breakpoint would cache a prefix that never
            # recurs.
            and not _is_system_context_tail(message)
        ):
            folded[-1]["content"].extend(message["content"])
        else:
            folded.append(message)

    if not folded:
        raise ValueError("no convertible messages for the Anthropic Messages API")
    if folded[0]["role"] != "user":
        folded.insert(
            0, {"role": "user", "content": [{"type": "text", "text": "(continued)"}]}
        )

    return ("\n\n".join(system_parts) or None), folded


def convert_tools(tools: Optional[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """OpenAI function schemas → Anthropic tool definitions. Missing description is omitted;
    missing/typeless parameters become an empty object schema (Anthropic requires one).
    """
    converted = []
    for tool in tools or []:
        function = tool.get("function") or {}
        entry: dict[str, Any] = {"name": function.get("name") or ""}
        if function.get("description"):
            entry["description"] = function["description"]
        parameters = function.get("parameters")
        if not isinstance(parameters, dict) or not parameters.get("type"):
            parameters = {"type": "object", "properties": {}}
        entry["input_schema"] = parameters
        converted.append(entry)
    return converted


def _marker() -> dict[str, Any]:
    """A fresh ephemeral-cache marker. Never share one dict object across breakpoints —
    each is a distinct request field even though the value is identical."""
    return {"type": "ephemeral", "ttl": _CACHE_TTL}


def _is_system_context_tail(message: dict[str, Any]) -> bool:
    """True for the engine's per-turn `<system-context>` block, appended as its own
    trailing user message and rebuilt every turn (it carries a live clock) — never a
    cache breakpoint candidate, since marking it would just churn the cache."""
    if message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, str):
        return content.startswith(SYSTEM_CONTEXT_OPEN)
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                return (block.get("text") or "").startswith(SYSTEM_CONTEXT_OPEN)
    return False


def _add_cache_breakpoints(kwargs: dict[str, Any]) -> None:
    """Opt the request into prompt caching (1h ephemeral, prefix-matched).

    Three breakpoints, the standard agent-loop shape:
    - last tool definition — tools render first in the prefix and are byte-stable
      across sessions even when the system prompt varies per session, so they earn
      their own breakpoint independent of system;
    - last system block — caches tools + system together;
    - last content block of the final message that ISN'T the per-turn
      `<system-context>` tail — caches the whole conversation prefix, so each
      request re-reads the previous turns' cache and writes only the new tail
      (append-only history keeps the prefix byte-identical). The system-context
      tail changes every turn (live clock), so caching it would be pure waste —
      walk backward from the end past it to the message underneath.

    Outbound-only: the canonical history never carries `cache_control` (the marked
    message's blocks are freshly built by convert_messages — thinking replays sit
    in earlier assistant turns — and the marked block is copied, not mutated).
    Prefixes under the model's cacheable minimum silently don't cache; reads bill
    ~0.1x and show up as `cache_read_input_tokens` (the metering's cache_read).
    """
    system = kwargs.get("system")
    if isinstance(system, str) and system:
        kwargs["system"] = [
            {"type": "text", "text": system, "cache_control": _marker()}
        ]

    tools = kwargs.get("tools")
    if isinstance(tools, list) and tools:
        tools[-1] = {**tools[-1], "cache_control": _marker()}

    messages = kwargs.get("messages") or []
    target: Optional[dict[str, Any]] = None
    for message in reversed(messages):
        if _is_system_context_tail(message):
            continue
        target = message
        break
    if target is not None:
        content = target.get("content")
        if isinstance(content, str) and content:
            target["content"] = [
                {"type": "text", "text": content, "cache_control": _marker()}
            ]
        elif isinstance(content, list) and content:
            content[-1] = {**content[-1], "cache_control": _marker()}


def _reasoning_text(thinking_blocks: list[dict[str, Any]]) -> Optional[str]:
    """Display text for the GUI's disclosure — thinking text only (redacted stays opaque)."""
    text = "".join(
        b.get("thinking", "") for b in thinking_blocks if b.get("type") == "thinking"
    )
    return text or None


def _thinking_extras(thinking_blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """Raw blocks → the `_anthropic` sidecar convert_messages replays (empty when none)."""
    return {"_anthropic": {"blocks": thinking_blocks}} if thinking_blocks else {}


class AnthropicProvider(ProviderClient):
    def __init__(
        self,
        client: Any = None,
        *,
        default_model: str = "claude-sonnet-4-6",
        api_key: Optional[str] = None,
        secrets: Any = None,
        thinking_budget: Optional[int] = None,
        base_url: Optional[str] = None,
        auth_token: Optional[str] = None,
        default_headers: Optional[dict[str, str]] = None,
        refusal_fallback: bool = True,
    ):
        # Mirrors OpenAIProvider: the SDK client is built lazily so engines can be assembled
        # before any key exists; the key resolves at call time (explicit → env → SecretStore).
        # Tests inject a `client` directly. `thinking_budget` (tokens, from the provider
        # profile's optional field) opts every request into extended thinking.
        self._client = client
        self._api_key = api_key
        self._secrets = secrets
        self.default_model = default_model
        self.thinking_budget = thinking_budget or 0
        # Gateway knobs. `base_url` + `auth_token` point the same SDK at a proxy that
        # authenticates with a bearer token instead of an Anthropic key (Cloudflare AI
        # Gateway); `default_headers` carries that proxy's routing header. `refusal_fallback`
        # is off there because the beta endpoint's `fallbacks` names a model by Anthropic's
        # own id, which a proxy with its own namespace would not recognize.
        self._base_url = (base_url or "").strip().rstrip("/") or None
        self._auth_token = (auth_token or "").strip() or None
        self._default_headers = dict(default_headers or {}) or None
        self._refusal_fallback = bool(refusal_fallback)

    def _use_refusal_fallback(self, model: str) -> bool:
        return self._refusal_fallback and _needs_refusal_fallback(model)

    def _ensure_client(self) -> Any:
        if self._client is None:
            # Lazy import so the SDK is only required when actually talking to Anthropic.
            from anthropic import Anthropic

            kwargs: dict[str, Any] = {}
            if self._base_url:
                kwargs["base_url"] = self._base_url
            if self._default_headers:
                kwargs["default_headers"] = self._default_headers
            if self._auth_token:
                # A proxy that authenticates with `Authorization: Bearer` rather than
                # `x-api-key`; there is no Anthropic key in this configuration at all.
                kwargs["auth_token"] = self._auth_token
            else:
                key = self._api_key or resolve_api_key(self._secrets)
                if not key:
                    raise RuntimeError(
                        "No Anthropic API key configured. Set ANTHROPIC_API_KEY in the "
                        "environment, or add your key in Manage → Configure Models."
                    )
                kwargs["api_key"] = key
            self._client = Anthropic(**kwargs)
        return self._client

    def _request_kwargs(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]],
        settings: dict[str, Any],
    ) -> dict[str, Any]:
        system, converted = convert_messages(messages)
        if "stop" in settings and "stop_sequences" not in settings:
            stop = settings["stop"]
            settings["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
        # Read before whitelist filtering — `reasoning_effort` is never whitelisted (it
        # must never reach the wire as a Messages API param), so this is the only chance
        # to see it. Utility calls (auto-title) pass "none" to mean "don't think at all";
        # previously the whitelist silently dropped the setting and the thinking-injection
        # gate below fired anyway, which ate the entire small max_tokens as thinking
        # (observed live: title calls returning exactly 64 output tokens of pure thinking
        # and an empty title).
        effort = str(settings.get("reasoning_effort") or "").strip().lower()
        filtered = {k: v for k, v in settings.items() if k in _SETTINGS_WHITELIST}
        if self.thinking_budget > 0 and "thinking" not in filtered and effort != "none":
            if _uses_budget_thinking(model):
                filtered["thinking"] = {
                    "type": "enabled",
                    "budget_tokens": self.thinking_budget,
                }
            else:
                # 4.6+/Claude 5 family: adaptive only (budget_tokens 400s on 4.7+);
                # display opt-in or the trace text arrives empty.
                filtered["thinking"] = {"type": "adaptive", "display": "summarized"}
        thinking = filtered.get("thinking") or {}
        if thinking.get("type") == "enabled":
            # Budget must fit under max_tokens.
            budget = int(thinking.get("budget_tokens") or 0)
            floor = max(DEFAULT_MAX_TOKENS, budget + 4096)
            requested = int(filtered.get("max_tokens") or 0)
            if requested <= budget:
                if requested:
                    # A configured max_output_tokens (OPE-177) that does not clear the
                    # budget would be rejected by the API; say so rather than silently
                    # sending a different ceiling than the one configured.
                    logger.warning(
                        "max_output_tokens=%d is not above the thinking budget (%d); "
                        "sending max_tokens=%d instead",
                        requested,
                        budget,
                        floor,
                    )
                filtered["max_tokens"] = floor
        if thinking.get("type") in ("enabled", "adaptive"):
            # Sampling knobs are rejected alongside thinking (and removed outright on 4.7+).
            for key in _THINKING_INCOMPATIBLE:
                filtered.pop(key, None)
        filtered.setdefault("max_tokens", DEFAULT_MAX_TOKENS)
        kwargs: dict[str, Any] = {"model": model, "messages": converted, **filtered}
        # SDK request option, not a Messages API body field (same split as Responses).
        if settings.get("timeout") is not None:
            kwargs["timeout"] = settings["timeout"]
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = convert_tools(tools)
        _add_cache_breakpoints(kwargs)
        return kwargs

    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        **settings: Any,
    ) -> AssistantTurn:
        kwargs = self._request_kwargs(
            model=model, messages=messages, tools=tools, settings=settings
        )
        # Only a caller-supplied timeout disables SDK retries. Ordinary turns keep the
        # SDK's resilience; bounded one-shot calls (notably compaction) do not multiply
        # their deadline behind the engine's back.
        client = bounded_client(self._ensure_client(), kwargs.get("timeout"))
        # Non-streaming only: opts out of the SDK's 10-minute refusal (see _nonstreaming_timeout).
        kwargs.setdefault("timeout", _nonstreaming_timeout(kwargs["max_tokens"]))
        if self._use_refusal_fallback(model):
            response = client.beta.messages.create(
                **kwargs,
                betas=[_FALLBACK_BETA],
                fallbacks=[{"model": _FALLBACK_MODEL}],
            )
        else:
            response = client.messages.create(**kwargs)

        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        thinking_blocks: list[dict[str, Any]] = []
        for block in getattr(response, "content", None) or []:
            kind = getattr(block, "type", None)
            if kind == "text":
                text_parts.append(getattr(block, "text", "") or "")
            elif kind == "tool_use":
                tool_calls.append(
                    ToolCall(
                        id=getattr(block, "id", "") or "",
                        name=getattr(block, "name", "") or "",
                        arguments=dict(getattr(block, "input", None) or {}),
                    )
                )
            elif kind == "thinking":
                thinking_blocks.append(
                    {
                        "type": "thinking",
                        "thinking": getattr(block, "thinking", "") or "",
                        "signature": getattr(block, "signature", "") or "",
                    }
                )
            elif kind == "redacted_thinking":
                thinking_blocks.append(
                    {
                        "type": "redacted_thinking",
                        "data": getattr(block, "data", "") or "",
                    }
                )
        stop_reason = getattr(response, "stop_reason", None)
        _raise_on_refusal(stop_reason, response)
        return AssistantTurn(
            text="".join(text_parts) or None,
            tool_calls=tool_calls,
            finish_reason=_STOP_REASON_MAP.get(stop_reason, stop_reason),
            raw=response,
            reasoning=_reasoning_text(thinking_blocks),
            extras=_thinking_extras(thinking_blocks),
            usage=_usage_from(getattr(response, "usage", None)),
            output_limit=kwargs.get("max_tokens"),
        )

    def capabilities(self, model: str) -> ModelCapabilities:
        return capabilities_for(model)

    def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        **settings: Any,
    ):
        kwargs = self._request_kwargs(
            model=model, messages=messages, tools=tools, settings=settings
        )
        kwargs["stream"] = True
        client = self._ensure_client()
        watch = StreamStopwatch()
        if self._use_refusal_fallback(model):
            events = client.beta.messages.create(
                **kwargs,
                betas=[_FALLBACK_BETA],
                fallbacks=[{"model": _FALLBACK_MODEL}],
            )
        else:
            events = client.messages.create(**kwargs)

        try:
            text_parts: list[str] = []
            tool_accum: dict[int, dict[str, str]] = {}
            # Thinking blocks accumulate per stream index and must be replayed verbatim later,
            # so both the text and the signature_delta tail are collected (in block order).
            thinking_accum: dict[int, dict[str, Any]] = {}
            stop_reason = None
            usage: Optional[TokenUsage] = None

            last_message_delta: Any = None
            for event in events:
                kind = getattr(event, "type", None)
                if kind == "message_start":
                    # Prompt-side counts (input + cache split) ride the opening event.
                    usage = (
                        _usage_from(getattr(getattr(event, "message", None), "usage", None))
                        or usage
                    )
                elif kind == "content_block_start":
                    block = getattr(event, "content_block", None)
                    block_kind = getattr(block, "type", None)
                    if block_kind == "tool_use":
                        tool_accum[getattr(event, "index", 0)] = {
                            "id": getattr(block, "id", "") or "",
                            "name": getattr(block, "name", "") or "",
                            "json": "",
                        }
                    elif block_kind == "thinking":
                        thinking_accum[getattr(event, "index", 0)] = {
                            "type": "thinking",
                            "thinking": getattr(block, "thinking", "") or "",
                            "signature": getattr(block, "signature", "") or "",
                        }
                    elif block_kind == "redacted_thinking":
                        # Arrives whole — opaque data, no deltas.
                        thinking_accum[getattr(event, "index", 0)] = {
                            "type": "redacted_thinking",
                            "data": getattr(block, "data", "") or "",
                        }
                elif kind == "content_block_delta":
                    delta = getattr(event, "delta", None)
                    delta_kind = getattr(delta, "type", None)
                    if delta_kind == "text_delta":
                        text = getattr(delta, "text", "") or ""
                        if text:
                            watch.on_output()
                            text_parts.append(text)
                            yield StreamChunk(text_delta=text)
                    elif delta_kind == "input_json_delta":
                        acc = tool_accum.get(getattr(event, "index", 0))
                        if acc is not None:
                            part = getattr(delta, "partial_json", "") or ""
                            if part:
                                watch.on_output()
                            acc["json"] += part
                    elif delta_kind == "thinking_delta":
                        acc = thinking_accum.get(getattr(event, "index", 0))
                        thought = getattr(delta, "thinking", "") or ""
                        if acc is not None and thought:
                            watch.on_reasoning()
                            acc["thinking"] += thought
                            yield StreamChunk(reasoning_delta=thought)
                    elif delta_kind == "signature_delta":
                        acc = thinking_accum.get(getattr(event, "index", 0))
                        if acc is not None:
                            acc["signature"] = (acc.get("signature") or "") + (
                                getattr(delta, "signature", "") or ""
                            )
                elif kind == "message_delta":
                    last_message_delta = getattr(event, "delta", None)
                    reason = getattr(last_message_delta, "stop_reason", None)
                    if reason:
                        stop_reason = reason
                    # The final (cumulative) counts ride message_delta.usage.
                    usage = _merge_final_usage(usage, getattr(event, "usage", None))

            _raise_on_refusal(stop_reason, last_message_delta)
            tool_calls = []
            for index in sorted(tool_accum):
                acc = tool_accum[index]
                tool_calls.append(
                    ToolCall(
                        id=acc["id"], name=acc["name"], arguments=_parse_args(acc["json"])
                    )
                )
            thinking_blocks = [thinking_accum[i] for i in sorted(thinking_accum)]

            yield StreamChunk(
                turn=AssistantTurn(
                    text="".join(text_parts) or None,
                    tool_calls=tool_calls,
                    finish_reason=_STOP_REASON_MAP.get(stop_reason, stop_reason),
                    reasoning=_reasoning_text(thinking_blocks),
                    extras=_thinking_extras(thinking_blocks),
                    usage=usage,
                    output_limit=kwargs.get("max_tokens"),
                    timings=watch.finish(),
                )
            )
        finally:
            close_stream(events)
