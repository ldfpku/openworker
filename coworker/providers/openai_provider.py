"""OpenAI Chat Completions provider — the compat workhorse.

Uses the OpenAI Python SDK `chat.completions` API only, which is what the entire
OpenAI-compatible world implements: the compat vendors (DeepSeek, Z AI, Kimi, …),
resellers, Ollama, custom endpoints (Azure OpenAI, vLLM), and the Bedrock/Vertex MaaS
paths. Native OpenAI models (the `openai` provider with no custom endpoint) route to
`openai_responses.OpenAIResponsesProvider` instead — Chat Completions rejects function
tools combined with reasoning on GPT-5.6+, so reasoning + tools needs `/v1/responses`.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Optional

from .base import (
    AssistantTurn,
    ModelCapabilities,
    ProviderClient,
    StreamChunk,
    StreamStopwatch,
    TokenUsage,
    ToolCall,
    bounded_client,
    close_stream,
    current_session_id,
)
from .capabilities import capabilities_for

logger = logging.getLogger(__name__)


def resolve_api_key(secrets: Any = None) -> Optional[str]:
    """Resolve the OpenAI API key: env `OPENAI_API_KEY` first, else the SecretStore
    `provider:openai` profile (`{api_key}`). Lets a Tauri-launched sidecar — which does NOT
    inherit the shell env — still find a key the user entered in Settings. The value never
    enters the model context; it only configures the SDK client.
    """
    import os

    key = os.environ.get("OPENAI_API_KEY")
    if key:
        return key
    if secrets is not None:
        profile = secrets.get("provider:openai") or {}
        return profile.get("api_key") or None
    return None


# GPT-5.6 (2026-07) defaults reasoning_effort to "medium" server-side, and
# /v1/chat/completions rejects function tools combined with any effort other than
# "none" ("use /v1/responses"). Native OpenAI now routes to the Responses provider,
# but GPT-5.6 can still land here through a custom endpoint (Azure OpenAI serves the
# same wire), so keep pinning effort to none whenever tools ride along on these
# models — and when the API rejects a call with that exact complaint anyway (a future
# generation, an alias we didn't list), retry once at effort none so the user gets a
# working turn instead of a 400.
_EFFORT_ERROR = "function tools with reasoning_effort are not supported"
_SESSION_HEADER_VALUE_RE = re.compile(r"^[\x21-\x7e]{1,128}$")


def _pin_reasoning_effort(kwargs: dict[str, Any]) -> None:
    if kwargs.get("tools") and str(kwargs.get("model", "")).startswith("gpt-5.6"):
        kwargs.setdefault("reasoning_effort", "none")


def _reasoning_field(obj: Any) -> Optional[str]:
    """Which field the thinking arrived in: `reasoning_content` (Together, Moonshot,
    DeepSeek, GLM) or `reasoning` (OpenRouter, xAI). The same name is used to send it
    back (OPE-178)."""
    for name in ("reasoning_content", "reasoning"):
        value = getattr(obj, name, None)
        if isinstance(value, str) and value:
            return name
    return None


def _reasoning_extras(field: Optional[str], text: Optional[str]) -> dict[str, Any]:
    """The `_openai_compat` sidecar persisted on the assistant message: the thinking text
    and the field it arrived in, replayed verbatim by `replay_reasoning`. Kimi K3 requires
    the complete assistant message — reasoning included — back on later turns; other
    reasoning models on this path document the same. Empty when nothing arrived."""
    if field and text:
        return {"_openai_compat": {"field": field, "text": text}}
    return {}


def _tool_extra_sidecar(by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The `_openai_compat_tool_extra` sidecar: per-call `extra_content` as the wire sent
    it (Gemini 3+ puts `google.thought_signature` there on the OpenAI-compatible route),
    keyed by call id so it can be re-attached to the matching outbound tool call. Wrapped
    in `by_id` so it can't be mistaken for a sidecar carrying `items`. Empty when the
    wire sent none, keeping extras exactly as they were before."""
    if by_id:
        return {"_openai_compat_tool_extra": {"by_id": by_id}}
    return {}


def _message_tool_extras(raw_tool_calls: Any) -> dict[str, dict[str, Any]]:
    """`{call_id: extra_content}` from a non-streaming message's tool calls: only calls
    with a non-empty id and a non-empty dict. Kept apart from `_parse_tool_calls` so the
    parsed `ToolCall` list is untouched."""
    by_id: dict[str, dict[str, Any]] = {}
    for tc in raw_tool_calls or []:
        call_id = getattr(tc, "id", None) or ""
        extra = getattr(tc, "extra_content", None)
        if call_id and isinstance(extra, dict) and extra and call_id not in by_id:
            by_id[call_id] = extra
    return by_id


# Model families whose thinking is sent back on later turns (OPE-178). An allow-list, not
# "everyone": the sidecar is saved for every model, but replay is gated because some
# endpoints 400 on a `reasoning_content` key in the INPUT (DeepSeek's own API for
# `deepseek-reasoner`), and a model that never documented replay gains nothing from it.
# Matched as substrings of the lowercased id, so vendor prefixes and gateway namespaces
# (`together:moonshotai/Kimi-K3`, `@cf/zai-org/glm-5.3-flash`) all match.
_REASONING_REPLAY_FAMILIES = ("kimi", "moonshot", "deepseek", "glm", "qwen3")
# …and the exceptions within those families that reject the replayed field.
_REASONING_REPLAY_EXCLUDED = ("deepseek-reasoner",)


def replays_reasoning(model: str) -> bool:
    """Whether `replay_reasoning` runs for this model id (see the allow-list above)."""
    ident = (model or "").lower()
    if any(name in ident for name in _REASONING_REPLAY_EXCLUDED):
        return False
    return any(name in ident for name in _REASONING_REPLAY_FAMILIES)


def replay_reasoning(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Re-attach each assistant message's persisted thinking under the field name it
    arrived in (OPE-178). Messages without the sidecar are returned untouched, so models
    that never send reasoning see byte-identical requests. Call before
    `_strip_foreign_sidecars`, which then removes the underscore key itself."""
    out: list[dict[str, Any]] = []
    for m in messages:
        sidecar = m.get("_openai_compat") if m.get("role") == "assistant" else None
        if isinstance(sidecar, dict) and sidecar.get("text") and sidecar.get("field"):
            out.append({**m, str(sidecar["field"]): str(sidecar["text"])})
        else:
            out.append(m)
    return out


def replay_tool_extra(model: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Re-attach each tool call's persisted `extra_content` (the `_openai_compat_tool_extra`
    sidecar, see `_tool_extra_sidecar`) to the matching outbound `tool_calls` entry, so a
    Gemini 3+ thought signature on the OpenAI-compatible route goes back as it arrived.
    Only for Gemini model ids: other vendors don't know the field. Messages without the
    sidecar are returned untouched, and the input is never mutated. Call before
    `_strip_foreign_sidecars`, which then removes the underscore key itself."""
    if "gemini" not in (model or "").lower():
        return messages
    out: list[dict[str, Any]] = []
    for m in messages:
        sidecar = m.get("_openai_compat_tool_extra") if m.get("role") == "assistant" else None
        by_id = sidecar.get("by_id") if isinstance(sidecar, dict) else None
        tool_calls = m.get("tool_calls")
        if not (isinstance(by_id, dict) and by_id and isinstance(tool_calls, list)):
            out.append(m)
            continue
        calls = [
            (
                {**tc, "extra_content": by_id[tc.get("id")]}
                if isinstance(tc, dict) and isinstance(by_id.get(tc.get("id")), dict)
                else tc
            )
            for tc in tool_calls
        ]
        out.append({**m, "tool_calls": calls})
    return out


def _outbound(model: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The messages as the wire sees them: thinking replayed for the models that take
    it back, tool-call `extra_content` replayed for Gemini, then every provider-private
    sidecar stripped."""
    messages = replay_tool_extra(model, messages)
    return _strip_foreign_sidecars(
        replay_reasoning(messages) if replays_reasoning(model) else messages
    )


def _delta_reasoning(obj: Any) -> Optional[str]:
    """Thinking text off a delta/message: `reasoning_content` (DeepSeek, GLM, Kimi, and
    most compat vendors) or `reasoning` (xAI, OpenRouter). Extra response fields survive
    the OpenAI SDK's models (extra="allow"), so plain getattr sees them."""
    value = getattr(obj, "reasoning_content", None) or getattr(obj, "reasoning", None)
    return value if isinstance(value, str) and value else None


def _strip_foreign_sidecars(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop provider-private message sidecars (underscore-prefixed keys, e.g. `_gemini`
    thought signatures — see providers/base.py): they belong to other providers, and the
    OpenAI wire (and its compat servers) rejects unknown message fields."""
    return [
        (
            {k: v for k, v in m.items() if not k.startswith("_")}
            if any(k.startswith("_") for k in m)
            else m
        )
        for m in messages
    ]


_MAX_TOKENS_ERROR = "'max_tokens' is not supported"

# Ceiling, not a spend target — same rationale as the Anthropic provider's default: a
# coworker writing a report ships the whole file inside one tool call's arguments, and
# compat servers left to their OWN defaults cap completions absurdly low (observed
# 2026-08-15: Together defaulted Kimi K3 to ~2k tokens — every ~5KB write truncated).
DEFAULT_MAX_TOKENS = 32000


def _param_fix_retry(kwargs: dict[str, Any], exc: Exception) -> dict[str, Any]:
    """Kwargs for the one retry an unsupported-parameter error earns, or re-raise.

    Reasoning-routed OpenAI models reject `max_tokens` outright (they want
    `max_completion_tokens`) — but compat servers (Ollama's /v1) know ONLY
    `max_tokens`, so the swap must happen on rejection, never up front. Same
    contract as the reasoning_effort retry: fix exactly what the server named.
    """
    msg = str(exc).lower()
    if _EFFORT_ERROR in msg and kwargs.get("reasoning_effort") != "none":
        return {**kwargs, "reasoning_effort": "none"}
    if "reasoning_effort" in msg and "reasoning_effort" in kwargs:
        # The server knows the parameter but not the VALUE we sent. Our utility calls
        # (Enhance prompt, auto-title) pin effort "none" for EVERY model, and a NIM-hosted
        # model that only grades low/medium/high 400s on it outright (observed 2026-09-16:
        # llama-3.2-11b-vision answered in ~2.7s with the param dropped and 400'd in ~2.3s
        # with it) — so "don't think" silently became "don't answer at all". Drop the
        # param and take the server's own default: worse than no thinking, far better
        # than no completion.
        fixed = dict(kwargs)
        fixed.pop("reasoning_effort")
        return fixed
    effort = kwargs.get("reasoning_effort")
    if isinstance(effort, str) and effort and f"unsupported value: '{effort.lower()}'" in msg:
        # Same refusal, worded by the VALUE alone ("Unsupported value: 'none' is not
        # supported with the 'gpt-6.2-astra' model. Supported values are: 'low', …" —
        # observed 2026-12-05 on the ChatGPT-plan backend, see openai_responses
        # `_effort_swap`), so the check above never sees the param's name. Same answer.
        fixed = dict(kwargs)
        fixed.pop("reasoning_effort")
        return fixed
    if _MAX_TOKENS_ERROR in msg and "max_tokens" in kwargs:
        fixed = dict(kwargs)
        fixed["max_completion_tokens"] = fixed.pop("max_tokens")
        return fixed
    if "stream_options" in msg and "stream_options" in kwargs:
        # Older compat servers don't know the usage opt-in; drop it, lose only metering.
        fixed = dict(kwargs)
        fixed.pop("stream_options")
        return fixed
    if ("max_tokens" in msg or "max_new_tokens" in msg) and "max_tokens" in kwargs:
        # Our 32k default exceeded this model's completion limit (each server words the
        # 400 differently, so no number parsing) — drop the param and retry on the
        # server's own default rather than surfacing the 400. Worst case is exactly
        # yesterday's behavior; best case the server allows far more once asked.
        fixed = dict(kwargs)
        fixed.pop("max_tokens")
        return fixed
    raise exc


def _field(obj: Any, name: str) -> Any:
    """One field off a usage object that may be a pydantic model OR a plain dict.

    Load-bearing for compat vendors. The SDK models the fields OpenAI documents; a
    vendor-specific extra (or a whole `prompt_tokens_details` the SDK didn't model)
    arrives as a `dict` in `model_extra` instead. A bare `getattr` on that dict returns
    the default and the value is lost SILENTLY — which is exactly how "this vendor does
    no prompt caching" gets concluded from a parsing miss. Bedrock avoids this by
    reading dicts with `.get()`; do both here.
    """
    if obj is None:
        return None
    value = getattr(obj, name, None)
    if value is None and isinstance(obj, dict):
        value = obj.get(name)
    if value is None:
        extra = getattr(obj, "model_extra", None)
        if isinstance(extra, dict):
            value = extra.get(name)
    return value


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# Cached-prompt tokens under the names compat vendors actually use. OpenAI's own shape
# is `prompt_tokens_details.cached_tokens`; several vendors report a flat field instead
# (DeepSeek's hit/miss pair is the widest-deployed example). Order matters only in that
# the nested OpenAI shape is checked first — it is the one we can trust the meaning of.
_CACHE_READ_FLAT_KEYS = ("prompt_cache_hit_tokens", "cached_tokens", "cache_read_input_tokens")


def _cache_read_from(usage: Any) -> int:
    details = _field(usage, "prompt_tokens_details")
    nested = _int(_field(details, "cached_tokens"))
    if nested:
        return nested
    for key in _CACHE_READ_FLAT_KEYS:
        flat = _int(_field(usage, key))
        if flat:
            return flat
    return 0


def _cache_write_from(usage: Any) -> int:
    """Cache-CREATION tokens, where a vendor reports them. OpenAI's own chat.completions
    shape has no write side, which is why this used to be hardcoded 0 — but NVIDIA NIM,
    for one, carries `prompt_tokens_details.cache_write_tokens` (observed 2026-08-31,
    null while caching is off). Reading it costs nothing and means the metering is
    already right on the day a vendor turns caching on."""
    details = _field(usage, "prompt_tokens_details")
    for key in ("cache_write_tokens", "cache_creation_tokens"):
        value = _int(_field(details, key)) or _int(_field(usage, key))
        if value:
            return value
    # Deliberately NOT `prompt_cache_miss_tokens` (DeepSeek): a miss is prompt that was
    # read fresh, not prompt that was written to a cache. Counting it here would price
    # ordinary input at the cache-write rate.
    return 0


def _reasoning_from(usage: Any) -> Optional[int]:
    value = _field(_field(usage, "completion_tokens_details"), "reasoning_tokens")
    return None if value is None else _int(value)


def _cache_read_reported(usage: Any) -> bool:
    """Whether the server said anything about cache reads (the nested count or a flat key)."""
    if _field(_field(usage, "prompt_tokens_details"), "cached_tokens") is not None:
        return True
    return any(_field(usage, key) is not None for key in _CACHE_READ_FLAT_KEYS)


def _cache_write_reported(usage: Any) -> bool:
    details = _field(usage, "prompt_tokens_details")
    return any(
        _field(details, key) is not None or _field(usage, key) is not None
        for key in ("cache_write_tokens", "cache_creation_tokens")
    )


def _output_limit(kwargs: dict[str, Any]) -> Optional[int]:
    """The completion ceiling actually sent, after `_param_fix_retry` may have renamed
    `max_tokens` to `max_completion_tokens` or dropped it (server default -> None)."""
    value = kwargs.get("max_tokens", kwargs.get("max_completion_tokens"))
    return int(value) if value else None


def _usage_from(usage: Any) -> Optional[TokenUsage]:
    """chat.completions usage → normalized counts. `prompt_tokens` INCLUDES cached
    tokens, so the cached share is subtracted into `cache_read`.

    Set `OPENWORKER_DEBUG_USAGE=1` to log the raw usage object once per process. There
    is no other way to tell "the vendor reported no cache hit" apart from "we failed to
    find where the vendor put it", and that distinction decides real money — the whole
    reason this function stopped being three `getattr` calls.
    """
    if usage is None:
        return None
    _debug_usage_once(usage)
    prompt = _int(_field(usage, "prompt_tokens"))
    cached = _cache_read_from(usage)
    return TokenUsage(
        # The cache write is inside the prompt count too (V-21), as the read is.
        input=max(prompt - cached - _cache_write_from(usage), 0),
        output=_int(_field(usage, "completion_tokens")),
        cache_read=cached,
        cache_write=_cache_write_from(usage),
        # Observability E3: a count the server did not send is unknown, not 0.
        reasoning=_reasoning_from(usage),
        cache_read_reported=_cache_read_reported(usage),
        cache_write_reported=_cache_write_reported(usage),
    )


_usage_logged = False


def _debug_usage_once(usage: Any) -> None:
    global _usage_logged
    if _usage_logged or not os.environ.get("OPENWORKER_DEBUG_USAGE", "").strip():
        return
    _usage_logged = True
    dumped: Any
    try:
        dumped = usage.model_dump()  # pydantic
    except Exception:  # noqa: BLE001 - a dict, a namespace, anything
        dumped = getattr(usage, "__dict__", None) or repr(usage)
    logger.warning(
        "raw chat.completions usage (type=%s): %r", type(usage).__name__, dumped
    )


class OpenAIProvider(ProviderClient):
    def __init__(
        self,
        client: Any = None,
        *,
        default_model: str = "gpt-5.6-sol",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        secrets: Any = None,
        default_headers: Optional[dict[str, str]] = None,
        http_client: Any = None,
    ):
        # The SDK client is built lazily on first use, NOT at construction. This lets an engine
        # be assembled before any key exists — the desktop app lets you enter the key in Settings
        # *after* launch — and the super-agent engine to be built at startup with no key. The key
        # is resolved at call time: explicit `api_key` → env `OPENAI_API_KEY` → SecretStore. Tests
        # inject a `client` directly, bypassing all of this.
        #
        # `base_url` points the same OpenAI SDK at any OpenAI-compatible endpoint — used by the
        # provider router for Ollama (`http://localhost:11434/v1`, with a placeholder key) and,
        # later, other OpenAI-shaped backends. When None, behavior is identical to stock OpenAI.
        # `default_headers` rides along for endpoints that need more than a bearer token —
        # Cloudflare AI Gateway wants `cf-aig-gateway-id` on every request to pick the gateway.
        #
        # `http_client` is an optional httpx.Client handed to the SDK. Ollama uses it to carry
        # a transport that rewrites chat calls onto the native API (see ollama_context.py).
        self._client = client
        self._api_key = api_key
        self._base_url = base_url
        self._secrets = secrets
        self._default_headers = dict(default_headers or {}) or None
        self._http_client = http_client
        self.default_model = default_model

    def _ensure_client(self) -> Any:
        if self._client is None:
            # Lazy import so the SDK is only required when actually talking to OpenAI.
            from openai import OpenAI

            key = self._api_key or resolve_api_key(self._secrets)
            if not key:
                raise RuntimeError(
                    "No model API key configured. Set OPENAI_API_KEY in the environment, "
                    "or add your key in Manage → Settings."
                )
            kwargs: dict[str, Any] = {"api_key": key}
            if self._base_url:
                kwargs["base_url"] = self._base_url
            if self._default_headers:
                kwargs["default_headers"] = self._default_headers
            if self._http_client is not None:
                kwargs["http_client"] = self._http_client
            self._client = OpenAI(**kwargs)
        return self._client

    def _attach_session_header(self, kwargs: dict[str, Any]) -> None:
        """Forward `x-session-id` to custom / self-hosted OpenAI-compatible gateways so multi-window
        sessions sharing an opening prompt keep isolated KV-cache node affinity. Stock `api.openai.com`
        (`_base_url` is None) is untouched."""
        if not self._base_url:
            return
        sid = current_session_id().strip()
        if not sid or not _SESSION_HEADER_VALUE_RE.match(sid):
            return
        existing = kwargs.get("extra_headers")
        if isinstance(existing, dict):
            if any(str(k).lower() in ("x-session-id", "x-conversation-id") for k in existing):
                return
            kwargs["extra_headers"] = {**existing, "x-session-id": sid}
        elif existing is None:
            kwargs["extra_headers"] = {"x-session-id": sid}

    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        **settings: Any,
    ) -> AssistantTurn:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": _outbound(model, messages),
            **settings,
        }
        if tools:
            kwargs["tools"] = tools
        # A caller that already renamed to `max_completion_tokens` (the dynamic-routing
        # retry in aigateway_provider does this unconditionally now — gpt-5.6 on Chat
        # Completions 400s on `max_tokens`) must not have this default re-add the field it
        # just removed.
        if "max_completion_tokens" not in kwargs:
            kwargs.setdefault("max_tokens", DEFAULT_MAX_TOKENS)
        _pin_reasoning_effort(kwargs)
        self._attach_session_header(kwargs)

        # An explicit `timeout` (one-shot helpers only — see manager._oneshot_timeout)
        # must be a wall-clock bound, not a per-attempt one; see base.bounded_client.
        client = bounded_client(self._ensure_client(), kwargs.get("timeout"))
        # Up to four param-fix retries: the effort pin, the effort drop, the max_tokens
        # rename, and the max_tokens over-limit drop can ALL need fixing on one call.
        for _ in range(4):
            try:
                response = client.chat.completions.create(**kwargs)
                break
            except Exception as exc:
                kwargs = _param_fix_retry(kwargs, exc)
        else:
            response = client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        message = choice.message
        text = getattr(message, "content", None)
        raw_tool_calls = getattr(message, "tool_calls", None)
        tool_calls = _parse_tool_calls(raw_tool_calls)
        text, tool_calls = _maybe_salvage_tool_calls(text, tool_calls, tools=tools)
        reasoning_text = _delta_reasoning(message)
        return AssistantTurn(
            text=text,
            tool_calls=tool_calls,
            finish_reason=getattr(choice, "finish_reason", None),
            raw=response,
            reasoning=reasoning_text,
            extras={
                **_reasoning_extras(_reasoning_field(message), reasoning_text),
                **_tool_extra_sidecar(_message_tool_extras(raw_tool_calls)),
            },
            usage=_usage_from(getattr(response, "usage", None)),
            output_limit=_output_limit(kwargs),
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
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": _outbound(model, messages),
            "stream": True,
            # Usage on the final chunk (empty `choices`). Compat servers that reject
            # the option get a one-shot retry without it (_param_fix_retry).
            "stream_options": {"include_usage": True},
            **settings,
        }
        if tools:
            kwargs["tools"] = tools
        # See the matching note in `complete()`: don't re-add `max_tokens` when the
        # caller already renamed it to `max_completion_tokens`.
        if "max_completion_tokens" not in kwargs:
            kwargs.setdefault("max_tokens", DEFAULT_MAX_TOKENS)
        _pin_reasoning_effort(kwargs)
        self._attach_session_header(kwargs)
        # An explicit `timeout` (one-shot helpers only) must be a wall-clock bound here
        # too — symmetric with `complete()`. Without this, the SDK's default
        # max_retries=2 stayed in force on the streaming path, so a caller-supplied 60s
        # budget could still silently balloon to 180s; see base.bounded_client.
        client = bounded_client(self._ensure_client(), kwargs.get("timeout"))

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        reasoning_field: Optional[str] = None
        acc = _StreamToolCalls()
        finish_reason = None
        usage: Optional[TokenUsage] = None
        watch = StreamStopwatch()

        # Up to four param-fix retries: the effort pin, the effort drop, the max_tokens
        # rename, and the max_tokens over-limit drop can ALL need fixing on one call.
        for _ in range(4):
            try:
                watch.reset()
                chunks = client.chat.completions.create(**kwargs)
                break
            except Exception as exc:
                kwargs = _param_fix_retry(kwargs, exc)
        else:
            watch.reset()
            chunks = client.chat.completions.create(**kwargs)
        try:
            for chunk in chunks:
                chunk_usage = _usage_from(getattr(chunk, "usage", None))
                if chunk_usage is not None:
                    usage = chunk_usage
                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue
                choice = choices[0]
                delta = getattr(choice, "delta", None)
                if delta is not None:
                    reasoning = _delta_reasoning(delta)
                    if reasoning:
                        watch.on_reasoning()
                        reasoning_field = reasoning_field or _reasoning_field(delta)
                        reasoning_parts.append(reasoning)
                        yield StreamChunk(reasoning_delta=reasoning)
                    content = getattr(delta, "content", None)
                    if content:
                        watch.on_output()
                        text_parts.append(content)
                        yield StreamChunk(text_delta=content)
                    delta_calls = getattr(delta, "tool_calls", None) or []
                    if delta_calls:
                        watch.on_output()
                    for tc in delta_calls:
                        acc.add(tc)
                chunk_finish = getattr(choice, "finish_reason", None)
                if chunk_finish is not None:
                    # `is not None`, not truthiness: an endpoint that sends `finish_reason: ""`
                    # HAS reported one, and reading that as "never reported" is what made a
                    # perfectly ordinary reply look like a severed stream.
                    finish_reason = chunk_finish

            tool_calls = acc.calls()

            text, tool_calls = _maybe_salvage_tool_calls(
                "".join(text_parts) or None, tool_calls, tools=tools
            )
            yield StreamChunk(
                turn=AssistantTurn(
                    text=text,
                    tool_calls=tool_calls,
                    finish_reason=finish_reason,
                    reasoning="".join(reasoning_parts) or None,
                    extras={
                        **_reasoning_extras(
                            reasoning_field, "".join(reasoning_parts) or None
                        ),
                        **_tool_extra_sidecar(acc.extras_by_id()),
                    },
                    usage=usage,
                    output_limit=_output_limit(kwargs),
                    timings=watch.finish(),
                    # A clean Chat Completions stream ALWAYS ends with a choice chunk carrying
                    # `finish_reason`; reaching here without one means the connection was cut
                    # mid-response (relay/gateway hang-up, upstream timeout). The engine needs
                    # that distinction to tell "the model said nothing" from "the model never
                    # got to finish" — an empty turn ended as `completed` reads to the user as
                    # a silent success (owner-hit 2026-09-18: 3.3k of thinking, no answer, no
                    # error). Missing usage is NOT usable as the signal: compat endpoints that
                    # ignore `include_usage` would trip it on every good turn. The engine
                    # still gates on having SEEN this model report one, so a backend that
                    # never sends the field can't be accused of cutting every reply short.
                    truncated=finish_reason is None,
                )
            )
        finally:
            close_stream(chunks)


def _is_complete_json(text: str) -> bool:
    """True when `text` is a non-blank, fully parseable JSON document.

    Used only as a call-boundary signal for index-less streams: an empty or partial
    argument buffer is never "complete", which biases the accumulator toward the
    pre-fix behavior (continuing the current call).
    """
    if not text or not text.strip():
        return False
    try:
        json.loads(text)
    except (TypeError, ValueError):
        return False
    return True


class _StreamToolCalls:
    """Assembles streamed Chat Completions tool-call deltas into `ToolCall`s.

    Deltas that carry an `index` are grouped by it, exactly as before. Gemini's
    OpenAI-compatible stream (via Cloudflare AI Gateway `/compat`) sends parallel calls
    with NO index (the SDK reads it as `None`); grouping those by index merged every call
    into one with concatenated, unparseable arguments. For index-less deltas the call
    boundary is inferred instead: a new `id`, or — in a stream that never sends ids — a
    name arriving after the current call's arguments already form a complete JSON value.
    Anything else continues the most recent call.
    """

    def __init__(self) -> None:
        # Entries in creation order; each is {"index", "id", "name", "args", "extra"}.
        # `extra` is reserved for provider-specific per-call data (e.g. `extra_content`).
        self.entries: list[dict[str, Any]] = []
        self.by_index: dict[int, dict[str, Any]] = {}

    def _new_entry(self, index: Optional[int]) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "index": index,
            "id": "",
            "name": "",
            "args": "",
            "extra": None,
        }
        self.entries.append(entry)
        if index is not None:
            self.by_index[index] = entry
        return entry

    @staticmethod
    def _starts_new_call(
        last: Optional[dict[str, Any]], call_id: str, name: str, args: str
    ) -> bool:
        if last is None:
            return True
        if call_id:
            if last["id"]:
                return call_id != last["id"]
            return bool(last["name"]) and _is_complete_json(last["args"])
        # Name-based split only in a stream that has never used ids: once ids are in
        # play, a new call always brings a new id, so a repeated name must not split.
        return (
            not last["id"]
            and bool(name)
            and bool(last["name"])
            and _is_complete_json(last["args"])
            and (name != last["name"] or bool(args.strip()))
        )

    def add(self, tc: Any) -> None:
        index = getattr(tc, "index", None)  # absent and None are treated alike
        call_id = getattr(tc, "id", None) or ""
        fn = getattr(tc, "function", None)
        name = (getattr(fn, "name", None) or "") if fn is not None else ""
        args = (getattr(fn, "arguments", None) or "") if fn is not None else ""

        if index is not None:
            acc = self.by_index.get(index) or self._new_entry(index)
        else:
            last = self.entries[-1] if self.entries else None
            if self._starts_new_call(last, call_id, name, args):
                acc = self._new_entry(None)
            else:
                acc = last  # type: ignore[assignment]

        if call_id:
            acc["id"] = call_id
        if name:
            acc["name"] = name
        if args:
            acc["args"] += args
        # Non-standard per-call data (Gemini's `extra_content.google.thought_signature`).
        # The SDK keeps unknown fields as raw values; record the first non-empty one.
        extra = getattr(tc, "extra_content", None)
        if isinstance(extra, dict) and extra and not acc["extra"]:
            acc["extra"] = extra

    def extras_by_id(self) -> dict[str, dict[str, Any]]:
        """`{call_id: extra_content}` for every call that has both; empty otherwise."""
        return {
            e["id"]: e["extra"] for e in self.entries if e["id"] and e["extra"]
        }

    def calls(self) -> list[ToolCall]:
        """Indexed calls in ascending index order, then index-less calls in arrival order."""
        indexed = [self.by_index[i] for i in sorted(self.by_index)]
        unindexed = [e for e in self.entries if e["index"] is None]
        tool_calls: list[ToolCall] = []
        for acc in indexed + unindexed:
            try:
                arguments = json.loads(acc["args"]) if acc["args"] else {}
            except (TypeError, json.JSONDecodeError):
                arguments = {"_raw": acc["args"]}
            tool_calls.append(ToolCall(id=acc["id"], name=acc["name"], arguments=arguments))
        return tool_calls


def _parse_tool_calls(raw_tool_calls: Any) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for tc in raw_tool_calls or []:
        function = tc.function
        raw_args = getattr(function, "arguments", None)
        try:
            arguments = json.loads(raw_args) if raw_args else {}
        except (TypeError, json.JSONDecodeError):
            # Surface unparseable arguments rather than dropping the call; the engine
            # can return a tool-error so the model corrects itself.
            arguments = {"_raw": raw_args}
        calls.append(
            ToolCall(id=getattr(tc, "id", ""), name=function.name, arguments=arguments)
        )
    return calls


# Some OpenAI-compatible backends — notably Ollama for several local models (qwen, etc.) —
# fail to populate the structured `tool_calls` field and instead emit the call as TEXT, in
# wildly varied shapes: a `<tool_call>{…}</tool_call>` block, a bare `{"name","arguments"}` object
# (often mixed in with prose), or a `toolname {args}` / `toolname [args]` shorthand. Our agent
# loop needs structured calls, so we recover them — using the requested tool SCHEMAS to recognize
# tool-name forms and to filter out anything whose name isn't a real tool (no false positives).
# Gated on: tools were requested AND no structured calls came back. Never fires for OpenAI.
_TOOLCALL_OPEN = re.compile(r"<tool_call>\s*", re.IGNORECASE)

# Qwen/Hermes native tool-call template — NOT JSON. The model writes the call as nested XML:
#   <function=write_file><parameter=path>hello.txt</parameter><parameter=content>hi</parameter></function>
# (usually wrapped in <tool_call>…</tool_call>). qwen3-coder emits exactly this, so we parse the
# function/parameter tags directly. Values are taken verbatim (stripped); only no-whitespace JSON
# tokens (numbers, bools, objects/arrays) are coerced, so free-text content stays a string.
_FUNCTION_BLOCK = re.compile(
    r"<function\s*=\s*(?P<name>[^>\s]+)\s*>(?P<body>.*?)</function\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PARAM_BLOCK = re.compile(
    r"<parameter\s*=\s*(?P<key>[^>\s]+)\s*>(?P<val>.*?)</parameter\s*>",
    re.IGNORECASE | re.DOTALL,
)

# A `<function=NAME>` that never closes — the model ran out of tokens (or drifted) partway
# through writing the call. Anchored to end-of-text so it only matches a genuinely unfinished
# tail, never a well-formed block earlier in the message. Small local models hit this often on
# a large tool schema, and the turn used to end silently on the leftover text.
_FUNCTION_OPEN_TRUNCATED = re.compile(
    r"<function\s*=\s*(?P<name>[^>\s]+)\s*>(?P<body>(?:(?!</function\s*>).)*)$",
    re.IGNORECASE | re.DOTALL,
)

# Markers that mean "this text IS a tool call the endpoint failed to parse", used to tell a
# real answer from a leaked one. Fenced code is stripped first: a model *explaining* tool-call
# syntax in a ``` block is answering, not calling.
_LEAKED_TOOL_SYNTAX = (
    "<tool_call>",
    "</tool_call>",
    "<function=",
    "</function>",
    "<parameter=",
    "</parameter>",
    "<function_calls>",
    "<invoke ",
)
_FENCED = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.DOTALL)


# A finished answer with one stray tool tag at its very end and nothing after it. Seen
# live on qwen3-coder:30b (Ollama 0.35.1): a complete, correct answer ended in `<tool_call>`
# and was thrown away as a failed call, and the retry gave a weaker second answer.
_DANGLING_TOOL_TAG = re.compile(r"\s*</?tool_call>\s*$", re.IGNORECASE)


def strip_dangling_tool_tag(text: Optional[str]) -> tuple[Optional[str], bool]:
    """(text without a trailing empty tool tag, whether one was removed). Only the tag
    at the end goes; a tag with anything after it is a call that did not parse."""
    if not text:
        return text, False
    stripped = _DANGLING_TOOL_TAG.sub("", text, count=1)
    if stripped == text or not stripped.strip():
        return text, False
    return stripped.rstrip(), True


def looks_like_unparsed_tool_call(
    text: Optional[str], tools: Optional[list[dict[str, Any]]] = None
) -> bool:
    """True when assistant text still carries tool-call markup that salvage couldn't turn into
    a call — i.e. the model tried to call a tool and the syntax was mangled or cut off.

    Only meaningful when tools were actually offered, and only over OpenAI-compatible endpoints
    that parse tool calls out of the model's raw output (LM Studio, Ollama, vLLM). The caller
    uses it to end the turn as a retriable error instead of presenting the fragment as an answer.
    """
    if not tools or not text:
        return False
    return any(m in _FENCED.sub("", text).lower() for m in _LEAKED_TOOL_SYNTAX)


def _coerce_param(raw: str) -> Any:
    """Keep free-text verbatim (the common case: file content), but recover real JSON values when
    the whole token is unambiguous JSON (no embedded whitespace) — e.g. `3`, `true`, `{"a":1}`.
    """
    s = raw.strip()
    if s and not any(c.isspace() for c in s):
        v = _loads(s)
        if isinstance(v, (dict, list, int, float, bool)):
            return v
    return s


def _maybe_salvage_tool_calls(
    text: Optional[str],
    tool_calls: list[ToolCall],
    *,
    tools: Optional[list[dict[str, Any]]],
) -> tuple[Optional[str], list[ToolCall]]:
    """If the model returned tool calls as text, convert them. Returns (text, tool_calls):
    on success the salvaged calls replace `tool_calls` and `text` is cleared."""
    if tool_calls or not tools or not text:
        return text, tool_calls
    salvaged = _salvage_tool_calls_from_text(text, tools)
    if salvaged:
        return None, salvaged
    return text, tool_calls


def _tool_index(
    tools: Optional[list[dict[str, Any]]],
) -> tuple[Optional[set[str]], dict[str, Optional[str]]]:
    """(known tool names, {name: sole-parameter-name}) from OpenAI tool schemas. The sole-param
    map lets us map a bare `toolname [args]` to `{param: args}` when a tool has one parameter.
    """
    if not tools:
        return None, {}
    names: set[str] = set()
    single: dict[str, Optional[str]] = {}
    for t in tools:
        fn = (t or {}).get("function") or {}
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        names.add(name)
        params = fn.get("parameters") or {}
        props = params.get("properties") or {}
        if len(props) == 1:
            single[name] = next(iter(props))
        else:
            required = params.get("required") or []
            single[name] = required[0] if len(required) == 1 else None
    return names, single


def _loads(s: str) -> Any:
    try:
        return json.loads(s)
    except (TypeError, json.JSONDecodeError):
        return None


def _extract_balanced(text: str, start: int) -> Optional[str]:
    """Return the balanced `{…}`/`[…]` substring beginning at `text[start]` (string-aware), or
    None if it doesn't close — so nested braces/brackets are handled correctly."""
    open_ch = text[start]
    close_ch = "]" if open_ch == "[" else "}"
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def _iter_top_objects(text: str):
    """Yield balanced `{…}` substrings at brace-depth 0 (array brackets ignored), so embedded
    JSON objects are found even amid surrounding prose."""
    i = 0
    while i < len(text):
        if text[i] == "{":
            sub = _extract_balanced(text, i)
            if sub:
                yield sub
                i += len(sub)
                continue
        i += 1


def _call_from_dict(d: Any, names: Optional[set[str]]) -> Optional[ToolCall]:
    """Build a ToolCall from a `{"name","arguments"}` dict, or None if it isn't one / the name
    isn't a known tool."""
    if not isinstance(d, dict):
        return None
    name = d.get("name")
    if not isinstance(name, str) or not name:
        return None
    if names is not None and name not in names:
        return None
    args = d.get("arguments", d.get("parameters"))
    if args is None:
        args = {}
    if isinstance(args, str):
        args = _loads(args)
        if not isinstance(args, dict):
            args = {"_raw": d.get("arguments")}
    if not isinstance(args, dict):
        args = {"_raw": args}
    return ToolCall(id="", name=name, arguments=args)


def _renumber(calls: list[ToolCall]) -> list[ToolCall]:
    return [
        ToolCall(id=f"call_salvaged_{i}", name=c.name, arguments=c.arguments)
        for i, c in enumerate(calls)
    ]


def _salvage_tool_calls_from_text(
    content: str, tools: Optional[list[dict[str, Any]]] = None
) -> list[ToolCall]:
    """Best-effort recovery of tool calls embedded in assistant text. Tries, in order:
    1. `<tool_call>…</tool_call>` blocks (anywhere, balanced); 2. embedded `{"name","arguments"}`
    objects (even mixed with prose); 3. `toolname {args}` / `toolname [args]` for known tools.
    Returns [] (treat as plain text) when nothing tool-shaped is found."""
    text = (content or "").strip()
    if not text:
        return []
    names, single = _tool_index(tools)

    # 1) <tool_call> … </tool_call> blocks.
    calls: list[ToolCall] = []
    for m in _TOOLCALL_OPEN.finditer(text):
        j = m.end()
        if j < len(text) and text[j] in "{[":
            sub = _extract_balanced(text, j)
            parsed = _loads(sub) if sub else None
            for d in parsed if isinstance(parsed, list) else [parsed]:
                c = _call_from_dict(d, names)
                if c:
                    calls.append(c)
    if calls:
        return _renumber(calls)

    # 1b) Qwen/Hermes XML calls: <function=NAME><parameter=KEY>VAL</parameter>…</function>.
    for fm in _FUNCTION_BLOCK.finditer(text):
        name = fm.group("name").strip()
        if names is not None and name not in names:
            continue
        args = {
            pm.group("key").strip(): _coerce_param(pm.group("val"))
            for pm in _PARAM_BLOCK.finditer(fm.group("body"))
        }
        calls.append(ToolCall(id="", name=name, arguments=args))
    if calls:
        return _renumber(calls)

    # 1c) A TRUNCATED XML call: `<function=NAME>` with no closing tag, because the model ran
    # out of tokens mid-call. Take the name plus every parameter that DID close; a trailing
    # unterminated `<parameter=…>` is dropped rather than guessed, so a half-written path or
    # file body can never reach a tool. If that leaves a required argument missing the call
    # fails validation and the model gets a corrective tool error — which is the agent loop
    # working, and strictly better than the turn ending on the leftover fragment.
    tm = _FUNCTION_OPEN_TRUNCATED.search(text)
    if tm:
        name = tm.group("name").strip()
        if names is None or name in names:
            args = {
                pm.group("key").strip(): _coerce_param(pm.group("val"))
                for pm in _PARAM_BLOCK.finditer(tm.group("body"))
            }
            return _renumber([ToolCall(id="", name=name, arguments=args)])

    # 2) Embedded {"name": …, "arguments": …} objects, even surrounded by prose.
    for sub in _iter_top_objects(text):
        d = _loads(sub)
        if isinstance(d, dict) and "name" in d:
            c = _call_from_dict(d, names)
            if c:
                calls.append(c)
    if calls:
        return _renumber(calls)

    # 3) `toolname {args}` / `toolname [args]` shorthand — only for tools we actually offered.
    if names:
        for name in names:
            for m in re.finditer(re.escape(name) + r"\s*[:=]?\s*", text):
                j = m.end()
                if j >= len(text) or text[j] not in "{[":
                    continue
                sub = _extract_balanced(text, j)
                parsed = _loads(sub) if sub else None
                if parsed is None:
                    continue
                if isinstance(parsed, dict):
                    args = parsed
                else:
                    param = single.get(name)
                    if not param:
                        continue
                    args = {param: parsed}
                calls.append(ToolCall(id="", name=name, arguments=args))
                break  # one salvaged call per tool name
    return _renumber(calls)
