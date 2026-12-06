"""Gemini provider — native Google GenAI API (`google-genai` SDK).

Like the Anthropic provider, this is mostly a pair of pure converters from our canonical
OpenAI-shaped history to Gemini's `generateContent` format. The differences the converters
must absorb:

- The system prompt is `system_instruction` inside the request config, not a message role.
- Roles are `user`/`model`; tool results ride as `function_response` parts in a user message.
- Function calls carry NO ids — we synthesize `call_<n>` ids for the engine and map results
  back by name (an id→name map built from the assistant turns during conversion).
- Tool parameter schemas are an OpenAPI 3.0 subset: unsupported JSON Schema keys
  (`additionalProperties`, `$schema`, …) must be stripped or the API rejects the request.
- Gemini 3 thought signatures: response parts carry `thought_signature` (bytes) that MUST
  be echoed back on the same parts in later requests — tool loops break without them. They
  ride the canonical assistant message as the `_gemini` sidecar (base64 strings; the SDK's
  `val_json_bytes="base64"` decodes them on send) and are reattached here. Parts flagged
  `thought` are reasoning summaries, never answer text.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field as dataclass_field
from typing import Any, Optional

from .base import (
    AssistantTurn,
    ModelCapabilities,
    ProviderClient,
    StreamChunk,
    StreamStopwatch,
    TokenUsage,
    ToolCall,
    close_stream,
)
from .capabilities import capabilities_for


def _usage_from(meta: Any) -> Optional[TokenUsage]:
    """`usage_metadata` → normalized counts. `prompt_token_count` INCLUDES the cached
    share; thinking tokens are billed as output, so they fold into `output`."""
    if meta is None:
        return None
    prompt = int(getattr(meta, "prompt_token_count", 0) or 0)
    cached = getattr(meta, "cached_content_token_count", None)
    thoughts = getattr(meta, "thoughts_token_count", None)
    return TokenUsage(
        input=max(prompt - int(cached or 0), 0),
        output=int(getattr(meta, "candidates_token_count", 0) or 0) + int(thoughts or 0),
        cache_read=int(cached or 0),
        # Observability E3: a count the server did not send is unknown, not 0.
        reasoning=None if thoughts is None else int(thoughts),
        cache_read_reported=cached is not None,
        cache_write_reported=False,
    )

# Gemini finishReason → the engine's OpenAI-shaped finish_reason vocabulary. STOP maps to
# "tool_calls" instead when the turn contains function calls (Gemini has no distinct reason).
# Everything Gemini blocks on — safety, recitation, the blocklist, personal data — maps to
# `content_filter` (OpenAI's own spelling), NOT to `stop`: the engine retries an empty turn
# that merely stopped, and a block answers identically however many times it is asked.
_FINISH_REASON_MAP = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "BLOCKLIST": "content_filter",
    "SPII": "content_filter",
    "IMAGE_SAFETY": "content_filter",
    "MALFORMED_FUNCTION_CALL": "stop",
}

# GenerateContentConfig keys we pass through; everything else (frequency_penalty, …) is dropped.
_SETTINGS_WHITELIST = {
    "temperature",
    "top_p",
    "top_k",
    "max_output_tokens",
    "stop_sequences",
}

# The OpenAPI-subset schema keys Gemini function declarations accept.
_SCHEMA_KEYS = {
    "type",
    "format",
    "description",
    "nullable",
    "enum",
    "items",
    "properties",
    "required",
    "anyOf",
    "minimum",
    "maximum",
    "minItems",
    "maxItems",
    "minLength",
    "maxLength",
    "pattern",
    "example",
    "default",
    "title",
}

_DATA_URL_RE = re.compile(
    r"^data:(image/[a-z0-9.+-]+);base64,(.+)$", re.IGNORECASE | re.DOTALL
)

_PDF_DATA_URL_RE = re.compile(
    r"^data:application/pdf;base64,(.+)$", re.IGNORECASE | re.DOTALL
)


# Relay tokens carry this prefix so they can never be mistaken for a Google `AIza...` key.
# Kept in sync with `TOKEN_PREFIX` in gemini-relay/worker/src/auth.ts and relay_auth.py.
RELAY_TOKEN_PREFIX = "owr_"

#: The relay login, for scripts and CI that have no SecretStore (scripts/test_relay.py).
RELAY_TOKEN_ENV = "OPENWORKER_RELAY_TOKEN"

# NOTE on key formats (learned the hard way, 2026-08-27): AI Studio now mints two kinds of
# key — legacy `AIza…` standard keys AND `AQ.…` auth keys (service-account-bound; every NEW
# AI Studio key is one). Never gate on the prefix: an `AQ.` key is legitimate, and a healthy
# one works through plain `x-goog-api-key` (and the relay) untouched. When Google answers
# 401 ACCESS_TOKEN_TYPE_UNSUPPORTED / API_KEY_SERVICE_BLOCKED for one, THAT key is unusable
# (dead / mis-copied / the wrong one) — swap the key. There is no client-side fix, and no
# "Restrict to Gemini API only" switch exists in the AI Studio UI despite what docs imply.
# verify_provider_key maps those reasons to a hint; the chat path passes Google's words
# through. First diagnostic is always tests/gemini_live_check.py (bypasses relay + app).


def resolve_api_key(secrets: Any = None) -> Optional[str]:
    """Resolve the caller's OWN Gemini API key — the credential Google bills.

    Order: env `GEMINI_API_KEY` → env `GOOGLE_API_KEY` (the SDK's own convention) → the
    SecretStore `provider:gemini` profile. Same env-first contract as the Anthropic and
    OpenAI resolvers.

    This is not the relay login. Each person holds a DISTINCT Gemini key — issued by the
    administrator out of one company Google account and named after them, so per-person
    usage is visible on Google's side too — while signing in to the relay only says who you
    are. That token lives in the same profile under `relay_token`
    (see `resolve_relay_token`). The two travel in different headers and neither
    substitutes for the other.
    """
    import os

    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if key:
        return key
    if secrets is not None:
        profile = secrets.get("provider:gemini") or {}
        stored = (profile.get("api_key") or "").strip()
        # A pre-quota build parked the relay token in this slot. It is not a Gemini key, and
        # handing it to the SDK would only move the confusion one layer down.
        if stored and not stored.startswith(RELAY_TOKEN_PREFIX):
            return stored
    return None


def resolve_relay_token(secrets: Any = None) -> Optional[str]:
    """The company relay login token, if this machine is signed in.

    Env first, for the same reason as the keys: the Tauri-launched sidecar does not inherit
    a shell, so scripts get the env channel and the app gets the SecretStore. Anything that
    does not carry the `owr_` prefix is treated as absent rather than passed along — a
    malformed value should surface as "not signed in", not as a 401 from the relay.
    """
    import os

    token = (os.environ.get(RELAY_TOKEN_ENV) or "").strip()
    if not token and secrets is not None:
        profile = secrets.get("provider:gemini") or {}
        token = (profile.get("relay_token") or "").strip()
    return token if token.startswith(RELAY_TOKEN_PREFIX) else None


# Company relay — generativelanguage.googleapis.com is unreachable from mainland China.
# No fallback by design: if the relay is down, requests fail rather than silently leaking
# to the (unreachable) upstream.
RELAY_BASE_URL = "https://gemini.smjtools.com"


def resolve_base_url(explicit: Optional[str] = None) -> str:
    """Resolve the Gemini API base URL: explicit → env `GOOGLE_GEMINI_BASE_URL` (debug
    channel) → RELAY_BASE_URL."""
    import os

    if explicit and explicit.strip():
        return explicit.strip().rstrip("/")
    env = os.environ.get("GOOGLE_GEMINI_BASE_URL")
    if env and env.strip():
        return env.strip().rstrip("/")
    return RELAY_BASE_URL


def relay_headers(secrets: Any = None, base_url: Optional[str] = None) -> dict[str, str]:
    """The extra request headers the company relay needs, or `{}` when signed out.

    The relay wants two credentials on every call and the SDK only has one slot for a
    credential: `api_key` becomes `x-goog-api-key`, which the relay forwards to Google
    untouched. The login token therefore rides `Authorization: Bearer` via
    `HttpOptions.headers`, which the relay consumes and strips.

    The token only means something to the relay, so when the caller says where the request
    is headed (`base_url`), any other host — the `GOOGLE_GEMINI_BASE_URL` debug channel,
    Google direct — gets `{}` instead: a stray `Bearer owr_…` reaching Google earns the same
    opaque ACCESS_TOKEN_TYPE_UNSUPPORTED 401 a wrong-kind key does. `None` keeps the old
    "assume the relay" behavior for callers that resolve the base themselves.
    """
    token = resolve_relay_token(secrets)
    if not token:
        return {}
    if base_url is not None and base_url.rstrip("/") not in _relay_hosts(secrets):
        return {}
    return {"Authorization": f"Bearer {token}"}


def _relay_hosts(secrets: Any = None) -> set[str]:
    """Base URLs that ARE the relay: the compiled-in default, plus whichever relay the
    stored token was actually minted by (they differ during a relay migration)."""
    hosts = {RELAY_BASE_URL}
    if secrets is not None:
        profile = secrets.get("provider:gemini") or {}
        issuer = (profile.get("relay_base_url") or "").strip().rstrip("/")
        if issuer:
            hosts.add(issuer)
    return hosts


def _image_part(url: str) -> Optional[dict[str, Any]]:
    """An OpenAI `image_url` part → a Gemini inline_data part. Attachments are always data
    URLs (attachments.py). Plain http(s) URLs are not fetchable by the API → None."""
    match = _DATA_URL_RE.match(url or "")
    if match:
        return {
            "inline_data": {"mime_type": match.group(1).lower(), "data": match.group(2)}
        }
    return None


def _pdf_part(part: dict[str, Any]) -> Optional[dict[str, Any]]:
    """An OpenAI `file` part (PDF data URL, attachments.py) → a Gemini inline_data part."""
    file = part.get("file") or {}
    match = _PDF_DATA_URL_RE.match(file.get("file_data") or "")
    if match:
        return {"inline_data": {"mime_type": "application/pdf", "data": match.group(1)}}
    return None


def _user_parts(content: Any) -> list[dict[str, Any]]:
    """User content (str or OpenAI parts list) → Gemini parts."""
    if isinstance(content, str):
        return [{"text": content}] if content else []
    parts: list[dict[str, Any]] = []
    for part in content or []:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "text":
            text = part.get("text") or ""
            if text:
                parts.append({"text": text})
        elif kind == "image_url":
            url = (part.get("image_url") or {}).get("url") or ""
            image = _image_part(url)
            parts.append(image if image else {"text": "[unsupported image attachment]"})
        elif kind == "file":
            pdf = _pdf_part(part)
            parts.append(pdf if pdf else {"text": "[unsupported file attachment]"})
    return parts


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


def _result_payload(content: Any) -> dict[str, Any]:
    """A tool result string → the JSON object Gemini requires as a function response."""
    if isinstance(content, dict):
        return content
    try:
        parsed = json.loads(content)
        return parsed if isinstance(parsed, dict) else {"result": parsed}
    except (TypeError, json.JSONDecodeError):
        return {"result": str(content or "")}


def convert_messages(
    messages: list[dict[str, Any]],
) -> tuple[Optional[str], list[dict[str, Any]]]:
    """OpenAI-shaped history → (`system_instruction`, Gemini `contents`).

    Function calls have no ids on the wire, so tool results are matched back to their function
    NAME via an id→name map built from the assistant turns. Consecutive same-role outputs fold
    into one content entry (tool-result runs collapse into a single user message, steering text
    merging after — Gemini also dislikes non-alternating roles).
    """
    system_parts: list[str] = []
    index = 0
    while index < len(messages) and messages[index].get("role") == "system":
        content = messages[index].get("content")
        if isinstance(content, str) and content:
            system_parts.append(content)
        index += 1

    call_names: dict[str, str] = {}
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
                        "parts": [{"text": f"<system>\n{text}\n</system>"}],
                    }
                )
        elif role == "user":
            parts = _user_parts(message.get("content"))
            if parts:
                converted.append({"role": "user", "parts": parts})
        elif role == "assistant":
            sidecar = message.get("_gemini") or {}
            call_sigs = sidecar.get("call_sigs") or []
            parts = []
            text = message.get("content")
            if isinstance(text, str) and text:
                part: dict[str, Any] = {"text": text}
                if sidecar.get("text_sig"):
                    part["thought_signature"] = sidecar["text_sig"]
                parts.append(part)
            for i, call in enumerate(message.get("tool_calls") or []):
                function = call.get("function") or {}
                name = function.get("name") or ""
                call_names[call.get("id") or ""] = name
                part = {
                    "function_call": {
                        "name": name,
                        "args": _parse_args(function.get("arguments")),
                    }
                }
                if i < len(call_sigs) and call_sigs[i]:
                    part["thought_signature"] = call_sigs[i]
                parts.append(part)
            if parts:
                converted.append({"role": "model", "parts": parts})
        elif role == "tool":
            call_id = message.get("tool_call_id") or ""
            converted.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "function_response": {
                                "name": call_names.get(call_id) or call_id,
                                "response": _result_payload(message.get("content")),
                            }
                        }
                    ],
                }
            )

    folded: list[dict[str, Any]] = []
    for message in converted:
        if folded and folded[-1]["role"] == message["role"]:
            folded[-1]["parts"].extend(message["parts"])
        else:
            folded.append(message)

    if not folded:
        raise ValueError("no convertible messages for the Gemini API")
    if folded[0]["role"] != "user":
        folded.insert(0, {"role": "user", "parts": [{"text": "(continued)"}]})

    return ("\n\n".join(system_parts) or None), folded


def _sanitize_schema(schema: Any) -> Any:
    """Strip JSON Schema keys Gemini's OpenAPI subset rejects (recursively), and coerce
    list-valued `type` (JSON Schema union, e.g. ["string", "number"] — common in vendor
    MCP tool schemas) into shapes the API accepts: null joins as `nullable`, a single
    remaining type stays `type`, several become `anyOf` (owner-hit 2026-07-23: monday's
    compareValue union 400'd every Gemini turn in sessions with MCP tools)."""
    if not isinstance(schema, dict):
        return schema
    cleaned: dict[str, Any] = {}
    for key, value in schema.items():
        if key not in _SCHEMA_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            cleaned[key] = {name: _sanitize_schema(sub) for name, sub in value.items()}
        elif key == "items":
            cleaned[key] = _sanitize_schema(value)
        elif key == "anyOf" and isinstance(value, list):
            cleaned[key] = [_sanitize_schema(sub) for sub in value]
        elif key == "type" and isinstance(value, list):
            types = [t for t in value if t != "null"]
            if len(value) != len(types):
                cleaned["nullable"] = True
            if len(types) == 1:
                cleaned["type"] = types[0]
            elif types:
                cleaned["anyOf"] = [{"type": t} for t in types]
        else:
            cleaned[key] = value
    return cleaned


def convert_tools(tools: Optional[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """OpenAI function schemas → Gemini tool declarations (one tool, N function_declarations)."""
    declarations = []
    for tool in tools or []:
        function = tool.get("function") or {}
        entry: dict[str, Any] = {"name": function.get("name") or ""}
        if function.get("description"):
            entry["description"] = function["description"]
        parameters = function.get("parameters")
        if isinstance(parameters, dict) and parameters.get("properties"):
            entry["parameters"] = _sanitize_schema(parameters)
        # parameter-less functions omit `parameters` entirely (Gemini rejects empty objects)
        declarations.append(entry)
    return [{"function_declarations": declarations}] if declarations else []


def _sig_str(part: Any) -> Optional[str]:
    """A part's thought signature as a base64 string (jsonl-safe; the SDK's base64 bytes
    validation turns it back into the original bytes on send)."""
    sig = getattr(part, "thought_signature", None)
    if not sig:
        return None
    if isinstance(sig, (bytes, bytearray)):
        return base64.b64encode(bytes(sig)).decode("ascii")
    return str(sig)


def _signature_extras(
    text_sig: Optional[str], call_sigs: list[Optional[str]]
) -> dict[str, Any]:
    """Captured signatures → the `_gemini` assistant-message sidecar (empty when none)."""
    if not text_sig and not any(call_sigs):
        return {}
    return {"_gemini": {"text_sig": text_sig, "call_sigs": call_sigs}}


@dataclass
class _Parsed:
    """One GenerateContentResponse (or streamed chunk), split into our concerns."""

    texts: list[str] = dataclass_field(default_factory=list)
    thoughts: list[str] = dataclass_field(default_factory=list)  # `thought` summary parts
    calls: list[ToolCall] = dataclass_field(default_factory=list)
    finish: Optional[str] = None
    text_sig: Optional[str] = None
    call_sigs: list[Optional[str]] = dataclass_field(default_factory=list)


def _parse_candidate(response: Any) -> _Parsed:
    """Pull answer text, thought summaries, function calls (ids synthesized by the caller),
    the finish reason, and thought signatures out of a response or streamed chunk. Parts
    flagged `thought` are reasoning — their signature is kept, their text never joins the
    answer."""
    out = _Parsed()
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return out
    candidate = candidates[0]
    content = getattr(candidate, "content", None)
    for part in getattr(content, "parts", None) or []:
        sig = _sig_str(part)
        function_call = getattr(part, "function_call", None)
        if function_call is not None:
            out.calls.append(
                ToolCall(
                    id="",
                    name=getattr(function_call, "name", "") or "",
                    arguments=dict(getattr(function_call, "args", None) or {}),
                )
            )
            out.call_sigs.append(sig)
            continue
        if sig:
            out.text_sig = sig
        text = getattr(part, "text", None)
        if getattr(part, "thought", False):
            if text:
                out.thoughts.append(text)
            continue
        if text:
            out.texts.append(text)
    raw_finish = getattr(candidate, "finish_reason", None)
    if raw_finish is not None:
        out.finish = getattr(raw_finish, "name", None) or str(raw_finish)
    return out


def _map_finish(finish: Optional[str], has_calls: bool) -> Optional[str]:
    if has_calls:
        return "tool_calls"
    if finish is None:
        return None
    return _FINISH_REASON_MAP.get(finish, finish.lower())


class GeminiProvider(ProviderClient):
    def __init__(
        self,
        client: Any = None,
        *,
        default_model: str = "gemini-3.5-flash-lite",
        api_key: Optional[str] = None,
        secrets: Any = None,
        base_url: Optional[str] = None,
    ):
        # Mirrors AnthropicProvider: the SDK client is built lazily so engines can be assembled
        # before any key exists; the key resolves at call time (explicit → env → SecretStore).
        # Tests inject a `client` directly.
        self._client = client
        self._api_key = api_key
        self._secrets = secrets
        self._base_url = base_url
        self.default_model = default_model

    def _ensure_client(self) -> Any:
        if self._client is None:
            # Lazy import so the SDK is only required when actually talking to Gemini.
            from google import genai
            from google.genai import types
            import httpx

            key = self._api_key or resolve_api_key(self._secrets)
            base_url = resolve_base_url(self._base_url)
            headers = relay_headers(self._secrets, base_url)
            # Going through the company relay takes BOTH: the login says who you are, the
            # key says who pays. Missing either one is a 401/400 from the relay that reads
            # as "Gemini is broken", so say which half is missing while we still can.
            missing = []
            if not key:
                missing.append(
                    "还没有填 Gemini API key（找管理员要一把，"
                    "填进「设置 ▸ 模型 ▸ Gemini」）"
                )
            if base_url == RELAY_BASE_URL and not headers:
                missing.append("还没有登录公司中转（「设置 ▸ 模型 ▸ Gemini」里用工作邮箱收验证码）")
            if missing:
                raise RuntimeError("；".join(missing) + "。")

            # google-genai 2.19.0 leaves the underlying httpx client's `timeout` at `None`
            # (unbounded) whenever `client_args`/`async_client_args` don't set it
            # themselves (_api_client.py's `_maybe_set`, ~line 1131: `if 'timeout' not in
            # args: args['timeout'] = None`) — a stalled relay/upstream connection would
            # hang forever instead of erroring. This is a resource-exhaustion backstop,
            # not a user-facing turn time limit: 600s aligns with the analogous
            # non-streaming guard in anthropic_provider._nonstreaming_timeout.
            #
            # Setting `client_args["timeout"]` alone does NOT bound requests, even though
            # it looks like it should: every call `_api_client._request_once` makes goes
            # through `self._httpx_client.build_request(..., timeout=http_request.timeout)`
            # with an explicit (non-default) `timeout=` argument — `None` unless
            # `HttpOptions.timeout` is set. httpx 0.28's `build_request` treats an explicit
            # `timeout=None` as `Timeout(None)` and that OVERRIDES the client's own default
            # timeout for that request. So the client-level default set via `client_args`
            # is reachable only by code that calls the httpx client directly, never by
            # `models.generate_content`/`generate_content_stream`, which are the only
            # calls this provider makes. Verified end to end against the installed SDK
            # (google-genai 2.19.0, httpx 0.28.1) with a `MockTransport` recording the
            # outgoing request: with `client_args` alone the captured request extensions
            # were `{'connect': None, 'read': None, 'write': None, 'pool': None}` —
            # unbounded — on both `generate_content` and `generate_content_stream`.
            #
            # `HttpOptions.timeout` (milliseconds, a single scalar) is what actually ends
            # up on `http_request.timeout` and therefore on the outgoing request; setting
            # it made the same probe capture `{'connect': 600.0, 'read': 600.0, 'write':
            # 600.0, 'pool': 600.0}`. Because it is one scalar for the whole `httpx.Timeout`,
            # there is no way through this field to keep a short connect timeout — connect
            # shares the 600s bound with read/write/pool. `client_args`/`async_client_args`
            # are kept anyway as the client-level default, in case some future call path
            # goes through the httpx client without an explicit per-request timeout.
            #
            # This client is also what stream() uses (see _ensure_client's call site
            # below), so `HttpOptions.timeout` is the read bound on THIS provider's
            # (plain `gemini/…`, API-key) STREAM path — NOT the only per-provider read
            # bound on a stream path anywhere in this tree: openai and anthropic's SDKs
            # already default to `Timeout(read=600, …)` and bedrock's botocore client
            # defaults to a 60s `read_timeout` (grepped for `timeout` across
            # anthropic_provider.py/openai_provider.py/openai_responses.py/
            # bedrock_provider.py — none of those set one explicitly in their own code;
            # it's inherited from the SDK's own default, unlike here). What makes this
            # provider different is that google-genai 2.19.0's own default for an
            # unconfigured client is UNBOUNDED (`timeout=None`, verified above), so this
            # is the one provider where the bound has to be set explicitly rather than
            # inherited from the SDK. `vertex_provider._family_client` sets the
            # identical `HttpOptions.timeout=600_000` / `httpx.Timeout(600.0,
            # connect=10.0)` on the client it injects for `vertex:gemini/…` models —
            # that route bypasses this whole `if self._client is None:` branch (a
            # `client=` was already passed to `GeminiProvider.__init__`), so it needed
            # (and, as of this branch, has) the same explicit bound set at its own call
            # site rather than inheriting it from here.
            #
            # None of this makes the bridge-level FirstChunkTimeout (engine.py)
            # redundant — that one frees the *engine* on a stall via the bounded retry,
            # while this is the backstop that eventually frees the *socket and thread* a
            # wedged Gemini read is still holding, worst case 600s after
            # FirstChunkTimeout gives up on it.
            request_timeout = httpx.Timeout(600.0, connect=10.0)
            self._client = genai.Client(
                api_key=key,
                http_options=types.HttpOptions(
                    base_url=base_url,
                    headers=headers or None,
                    timeout=600_000,
                    client_args={"timeout": request_timeout},
                    async_client_args={"timeout": request_timeout},
                ),
            )
        return self._client

    def _request_kwargs(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]],
        settings: dict[str, Any],
    ) -> dict[str, Any]:
        system, contents = convert_messages(messages)
        # The engine's generic `max_tokens` (a configured `max_output_tokens`, OPE-177, or
        # a one-shot helper's own ceiling) becomes Gemini's `max_output_tokens`; unset
        # stays unset — Google applies the model's own default, and `output_limit` on the
        # turn is None to say so.
        if "max_tokens" in settings and "max_output_tokens" not in settings:
            settings["max_output_tokens"] = settings["max_tokens"]
        if "stop" in settings and "stop_sequences" not in settings:
            stop = settings["stop"]
            settings["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
        config: dict[str, Any] = {
            k: v for k, v in settings.items() if k in _SETTINGS_WHITELIST
        }
        # Thinking models (2.5+/3.x — all our curated ids) think by default; ask for the
        # thought SUMMARIES too so the GUI can show them. Parse-side keeps them out of
        # answer text (`thought` parts → reasoning).
        if model.startswith("gemini-"):
            config["thinking_config"] = {"include_thoughts": True}
        if system:
            config["system_instruction"] = system
        if tools:
            converted = convert_tools(tools)
            if converted:
                config["tools"] = converted
        return {"model": model, "contents": contents, "config": config}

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
        response = self._ensure_client().models.generate_content(**kwargs)
        parsed = _parse_candidate(response)
        tool_calls = [
            ToolCall(id=f"call_{i}", name=c.name, arguments=c.arguments)
            for i, c in enumerate(parsed.calls)
        ]
        return AssistantTurn(
            text="".join(parsed.texts) or None,
            tool_calls=tool_calls,
            finish_reason=_map_finish(parsed.finish, bool(tool_calls)),
            raw=response,
            reasoning="".join(parsed.thoughts) or None,
            extras=_signature_extras(parsed.text_sig, parsed.call_sigs),
            usage=_usage_from(getattr(response, "usage_metadata", None)),
            output_limit=settings.get("max_output_tokens"),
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
        client = self._ensure_client()
        watch = StreamStopwatch()
        # Named so `close_stream` has something to call: the SDK method itself returns a
        # bare generator (no local name to close), unlike the openai/anthropic SDKs' Stream
        # objects — here `.close()` is just the generator's own, not a real teardown gap
        # (a plain generator's refcount hits zero, and it closes, as soon as this frame
        # drops it — no reference cycle keeps it alive the way Stream's does). This is
        # contract consistency across providers, not a fix for an observed leak here.
        events = client.models.generate_content_stream(**kwargs)

        try:
            text_parts: list[str] = []
            thought_parts: list[str] = []
            calls: list[ToolCall] = []
            finish = None
            text_sig: Optional[str] = None
            call_sigs: list[Optional[str]] = []
            usage: Optional[TokenUsage] = None

            # Unlike Anthropic, function_call parts arrive whole (args are a complete dict
            # per part), so there is no JSON accumulation — just collect parts across chunks.
            for chunk in events:
                # Counts are cumulative per chunk; the last one seen is the final total.
                chunk_usage = _usage_from(getattr(chunk, "usage_metadata", None))
                if chunk_usage is not None:
                    usage = chunk_usage
                parsed = _parse_candidate(chunk)
                for thought in parsed.thoughts:
                    watch.on_reasoning()
                    thought_parts.append(thought)
                    yield StreamChunk(reasoning_delta=thought)
                for text in parsed.texts:
                    watch.on_output()
                    text_parts.append(text)
                    yield StreamChunk(text_delta=text)
                if parsed.calls:
                    watch.on_output()
                calls.extend(parsed.calls)
                call_sigs.extend(parsed.call_sigs)
                if parsed.text_sig:
                    text_sig = parsed.text_sig
                if parsed.finish:
                    finish = parsed.finish

            tool_calls = [
                ToolCall(id=f"call_{i}", name=c.name, arguments=c.arguments)
                for i, c in enumerate(calls)
            ]
            yield StreamChunk(
                turn=AssistantTurn(
                    text="".join(text_parts) or None,
                    tool_calls=tool_calls,
                    finish_reason=_map_finish(finish, bool(tool_calls)),
                    reasoning="".join(thought_parts) or None,
                    extras=_signature_extras(text_sig, call_sigs),
                    usage=usage,
                    output_limit=settings.get("max_output_tokens"),
                    timings=watch.finish(),
                )
            )
        finally:
            close_stream(events)
