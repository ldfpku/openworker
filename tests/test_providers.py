"""P0 gate tests — provider layer. SDK-free (inject a fake OpenAI client)."""

from __future__ import annotations

import json
from types import SimpleNamespace

from coworker.providers import (
    AssistantTurn,
    ModelCapabilities,
    OpenAIProvider,
    ToolCall,
    capabilities_for,
)


class _FakeCompletions:
    def __init__(self, response):
        self._response = response
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._response


class _FakeClient:
    def __init__(self, response):
        self.chat = SimpleNamespace(completions=_FakeCompletions(response))


def _response(content=None, tool_calls=None, finish_reason="stop"):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    choice = SimpleNamespace(message=message, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice])


def test_complete_returns_text():
    client = _FakeClient(_response(content="hello there"))
    provider = OpenAIProvider(client=client)

    turn = provider.complete(
        model="gpt-5.5", messages=[{"role": "user", "content": "hi"}]
    )

    assert isinstance(turn, AssistantTurn)
    assert turn.text == "hello there"
    assert turn.tool_calls == []
    assert turn.has_tool_calls is False
    assert turn.finish_reason == "stop"


def test_complete_parses_tool_calls():
    tc = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(
            name="read_file", arguments=json.dumps({"path": "a.py"})
        ),
    )
    client = _FakeClient(_response(tool_calls=[tc], finish_reason="tool_calls"))
    provider = OpenAIProvider(client=client)

    turn = provider.complete(
        model="gpt-5.5",
        messages=[],
        tools=[{"type": "function", "function": {"name": "read_file"}}],
    )

    assert turn.has_tool_calls
    assert turn.tool_calls[0] == ToolCall(
        id="call_1", name="read_file", arguments={"path": "a.py"}
    )
    # tools forwarded to the API
    assert "tools" in client.chat.completions.calls[0]


def test_complete_tolerates_bad_tool_args():
    tc = SimpleNamespace(
        id="call_2", function=SimpleNamespace(name="x", arguments="{not json")
    )
    client = _FakeClient(_response(tool_calls=[tc]))
    provider = OpenAIProvider(client=client)

    turn = provider.complete(model="gpt-5.5", messages=[])

    assert turn.tool_calls[0].arguments == {"_raw": "{not json"}


def test_tools_omitted_when_none():
    client = _FakeClient(_response(content="x"))
    provider = OpenAIProvider(client=client)

    provider.complete(model="gpt-5.5", messages=[])

    assert "tools" not in client.chat.completions.calls[0]


def test_settings_forwarded():
    client = _FakeClient(_response(content="x"))
    provider = OpenAIProvider(client=client)

    provider.complete(model="gpt-5.5", messages=[], temperature=0.2)

    assert client.chat.completions.calls[0]["temperature"] == 0.2


def test_capabilities_known_models():
    assert capabilities_for("gpt-5.5").tools is True
    assert capabilities_for("openai:gpt-5.5").vision is True  # provider prefix stripped
    assert capabilities_for("o3-mini").parallel_tool_calls is False
    assert capabilities_for("deepseek-chat").tools is True


def test_capabilities_via_provider():
    provider = OpenAIProvider(client=_FakeClient(_response()))
    caps = provider.capabilities("gpt-5.5")
    assert isinstance(caps, ModelCapabilities)
    assert caps.tools is True


# -- GPT-5.6 tools + reasoning_effort on chat/completions (owner repro 2026-07-14) ----
# The API defaults these models to effort "medium" and then rejects function tools:
# "Function tools with reasoning_effort are not supported for gpt-5.6-sol in
# /v1/chat/completions. To use function tools, use /v1/responses or set
# reasoning_effort to 'none'." Until we speak the Responses API, we pin effort none.

_TOOLS = [{"type": "function", "function": {"name": "read_file"}}]
_EFFORT_400 = (
    "Error code: 400 - {'error': {'message': \"Function tools with reasoning_effort "
    "are not supported for %s in /v1/chat/completions. To use function tools, use "
    "/v1/responses or set reasoning_effort to 'none'.\", 'type': "
    "'invalid_request_error', 'param': 'reasoning_effort', 'code': None}}"
)


def test_gpt56_tools_pin_reasoning_effort_none():
    client = _FakeClient(_response(content="x"))
    provider = OpenAIProvider(client=client)
    calls = client.chat.completions.calls

    for model in ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"):
        provider.complete(model=model, messages=[], tools=_TOOLS)
    assert [c["reasoning_effort"] for c in calls] == ["none"] * 3

    # an explicit caller choice is respected on the first attempt
    provider.complete(
        model="gpt-5.6-sol", messages=[], tools=_TOOLS, reasoning_effort="low"
    )
    assert calls[3]["reasoning_effort"] == "low"

    # no tools, or another model → the request is untouched
    provider.complete(model="gpt-5.6-sol", messages=[])
    provider.complete(model="gpt-5.5", messages=[], tools=_TOOLS)
    assert "reasoning_effort" not in calls[4] and "reasoning_effort" not in calls[5]


class _EffortRejectingCompletions:
    """Behaves like the live API: tools + any effort other than 'none' → the 400."""

    def __init__(self, response):
        self._response = response
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("tools") and kwargs.get("reasoning_effort") != "none":
            raise RuntimeError(_EFFORT_400 % kwargs["model"])
        if kwargs.get("stream"):
            return iter([_chunk(content="ok"), _chunk(finish="stop")])
        return self._response


def test_effort_400_from_an_unpinned_model_retries_once_at_none():
    # a hypothetical next generation we haven't listed yet — proactive pin misses it
    client = _FakeClient(_response(content="x"))
    client.chat.completions = _EffortRejectingCompletions(_response(content="x"))
    provider = OpenAIProvider(client=client)

    turn = provider.complete(model="gpt-5.7-sol", messages=[], tools=_TOOLS)
    calls = client.chat.completions.calls
    assert turn.text == "x" and len(calls) == 2
    assert "reasoning_effort" not in calls[0] and calls[1]["reasoning_effort"] == "none"

    # streaming path retries the same way
    out = list(provider.stream(model="gpt-5.7-sol", messages=[], tools=_TOOLS))
    assert out[-1].turn.text == "ok" and len(client.chat.completions.calls) == 4


def test_max_tokens_rejection_retries_as_max_completion_tokens():
    """Reasoning-routed models 400 on max_tokens (want max_completion_tokens); compat
    servers know only max_tokens — so the swap happens on rejection, never up front.
    (Owner-hit 2026-07-20: the auto-title call silently no-oped on gpt-5.6-sol.)"""

    class _MaxTokensRejecting:
        def __init__(self, response):
            self._response = response
            self.calls: list[dict] = []

        def create(self, **kwargs):
            self.calls.append(kwargs)
            if "max_tokens" in kwargs:
                raise RuntimeError(
                    "Error code: 400 - Unsupported parameter: 'max_tokens' is not "
                    "supported with this model. Use 'max_completion_tokens' instead."
                )
            return self._response

    client = _FakeClient(_response(content="Jira vs Linear"))
    client.chat.completions = _MaxTokensRejecting(_response(content="Jira vs Linear"))
    provider = OpenAIProvider(client=client)

    turn = provider.complete(model="gpt-5.6-sol", messages=[], max_tokens=64)
    calls = client.chat.completions.calls
    assert turn.text == "Jira vs Linear" and len(calls) == 2
    assert calls[0]["max_tokens"] == 64
    assert "max_tokens" not in calls[1] and calls[1]["max_completion_tokens"] == 64


def test_unrelated_400s_are_not_retried():
    class _AlwaysRejects:
        calls: list = []

        def create(self, **kwargs):
            self.calls.append(kwargs)
            raise RuntimeError("Error code: 400 - context_length_exceeded")

    client = _FakeClient(_response(content="x"))
    client.chat.completions = _AlwaysRejects()
    provider = OpenAIProvider(client=client)
    try:
        provider.complete(model="gpt-5.5", messages=[], tools=_TOOLS)
        raise AssertionError("should have raised")
    except RuntimeError:
        pass
    assert len(client.chat.completions.calls) == 1  # no blind second attempt


# -- streaming ------------------------------------------------------------------


def _chunk(content=None, tool_call=None, finish=None):
    delta = SimpleNamespace(
        content=content, tool_calls=[tool_call] if tool_call else None
    )
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)])


class _StreamClient:
    def __init__(self, chunks):
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=lambda **kwargs: iter(chunks))
        )


def test_stream_text_deltas():
    chunks = [_chunk(content="Hel"), _chunk(content="lo"), _chunk(finish="stop")]
    provider = OpenAIProvider(client=_StreamClient(chunks))
    out = list(provider.stream(model="gpt-5.5", messages=[]))
    assert [c.text_delta for c in out if c.text_delta] == ["Hel", "lo"]
    assert out[-1].turn.text == "Hello"
    assert out[-1].turn.finish_reason == "stop"


def test_stream_accumulates_tool_calls():
    tc1 = SimpleNamespace(
        index=0,
        id="call_1",
        function=SimpleNamespace(name="read_file", arguments='{"pa'),
    )
    tc2 = SimpleNamespace(
        index=0, id=None, function=SimpleNamespace(name=None, arguments='th": "a.py"}')
    )
    chunks = [_chunk(tool_call=tc1), _chunk(tool_call=tc2), _chunk(finish="tool_calls")]
    provider = OpenAIProvider(client=_StreamClient(chunks))
    turn = list(provider.stream(model="gpt-5.5", messages=[]))[-1].turn
    assert turn.tool_calls[0] == ToolCall(
        id="call_1", name="read_file", arguments={"path": "a.py"}
    )


def test_stream_cut_off_before_any_finish_reason_is_marked_truncated():
    """A clean Chat Completions stream always ends with a chunk carrying `finish_reason`.
    Reaching the end without one means the connection was severed mid-response — the
    engine needs that flag to tell "the model said nothing" from "the model never got to
    finish" (owner report 2026-09-18: a relayed turn ended after 3.3k of thinking with no
    answer and no error). The missing usage frame is deliberately NOT the signal: compat
    endpoints that ignore `include_usage` would trip it on every good turn."""
    chunks = [_chunk(content="Write file to rep")]
    provider = OpenAIProvider(client=_StreamClient(chunks))
    turn = list(provider.stream(model="gpt-5.5", messages=[]))[-1].turn
    assert turn.truncated is True
    assert turn.finish_reason is None
    assert turn.usage is None


def test_normal_stream_is_never_marked_truncated():
    for finish in ("stop", "length", "tool_calls", "content_filter"):
        chunks = [_chunk(content="hi"), _chunk(finish=finish)]
        provider = OpenAIProvider(client=_StreamClient(chunks))
        turn = list(provider.stream(model="gpt-5.5", messages=[]))[-1].turn
        assert turn.truncated is False, finish
        assert turn.finish_reason == finish


def test_complete_never_marks_truncated():
    """Only the streaming path can observe a severed stream; a non-streaming response is
    a whole JSON body, so a missing finish_reason there says nothing about the wire."""
    provider = OpenAIProvider(client=_FakeClient(_response("hi", finish_reason=None)))
    turn = provider.complete(model="gpt-5.5", messages=[])
    assert turn.truncated is False and turn.finish_reason is None


# -- explicit close of the wire stream ------------------------------------------------


class _CountingChunks:
    """A fake wire stream with the same shape `close_stream` cares about: iterable, with
    a `.close()` that counts calls — and, optionally, one that raises mid-iteration so the
    "the finally still runs, and the real error still wins" case is exercised too."""

    def __init__(self, chunks, raise_at=None, exc=None):
        self._chunks = list(chunks)
        self.raise_at = raise_at
        self.exc = exc
        self.closed = 0

    def __iter__(self):
        index = 0
        for chunk in self._chunks:
            if self.raise_at is not None and index == self.raise_at:
                raise self.exc
            yield chunk
            index += 1
        # `raise_at == len(chunks)` reads as "raise instead of ending normally" — a
        # connection dying with nothing left queued, the shape a real severed stream
        # takes (no sentinel chunk to point the error at, just no more to give).
        if self.raise_at is not None and self.raise_at == index:
            raise self.exc

    def close(self):
        self.closed += 1


class _CountingStreamClient:
    """`client.chat.completions.create(**kwargs)` hands back `wire` itself — not
    `iter(wire)` — the same as `_StreamClient`'s next-door cousin above but returning the
    object `close_stream(chunks)` is meant to close, not a throwaway `iter()` generator
    that would swallow the `.close()` call unnoticed."""

    def __init__(self, wire):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: wire))


def test_stream_closes_the_wire_when_the_consumer_leaves_early():
    wire = _CountingChunks(
        [_chunk(content="a"), _chunk(content="b"), _chunk(finish="stop")]
    )
    gen = OpenAIProvider(client=_CountingStreamClient(wire)).stream(
        model="gpt-5.5", messages=[]
    )
    first = next(gen)
    assert first.text_delta == "a"
    assert wire.closed == 0  # nothing has closed yet, mid-stream
    gen.close()  # what engine._astream's producer triggers on a Stop
    assert wire.closed == 1


def test_stream_closes_the_wire_on_a_normal_finish():
    wire = _CountingChunks([_chunk(content="a"), _chunk(finish="stop")])
    out = list(
        OpenAIProvider(client=_CountingStreamClient(wire)).stream(
            model="gpt-5.5", messages=[]
        )
    )
    assert out[-1].turn.text == "a"
    assert wire.closed == 1


def test_stream_closes_the_wire_and_still_raises_the_real_error_mid_stream():
    """The wire raising mid-iteration must reach the caller exactly as-is — closing it in
    `finally` must never swallow or replace that exception."""
    boom = RuntimeError("boom")
    wire = _CountingChunks([_chunk(content="a")], raise_at=1, exc=boom)
    gen = OpenAIProvider(client=_CountingStreamClient(wire)).stream(
        model="gpt-5.5", messages=[]
    )
    assert next(gen).text_delta == "a"
    import pytest

    with pytest.raises(RuntimeError) as err:
        next(gen)
    assert err.value is boom
    assert wire.closed == 1


# -- OpenAI-compatible vendor providers (Z AI, DeepSeek, Kimi, MiniMax, Qwen, xAI, Mistral) ------

COMPAT_VENDORS = {
    "zai": "https://api.z.ai/api/paas/v4",
    "deepseek": "https://api.deepseek.com",
    "kimi": "https://api.moonshot.ai/v1",
    "minimax": "https://api.minimax.io/v1",
    "qwen": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
    "xai": "https://api.x.ai/v1",
    "mistral": "https://api.mistral.ai/v1",
}


def test_compat_vendor_descriptors_ship_prefilled_endpoints():
    from coworker.providers.registry import get_descriptor

    for name, endpoint in COMPAT_VENDORS.items():
        d = get_descriptor(name)
        assert d is not None and d.needs_key, name
        base = next(f for f in d.fields if f.key == "base_url")
        assert base.default == endpoint  # prefilled, editable
        assert not base.required  # blank falls back to the default in the builder
        assert "OpenAI-compatible" in d.blurb
        assert d.env_key and d.recommended_model


def test_compat_builder_defaults_and_profile_override(monkeypatch):
    from coworker.providers.registry import build_provider_client

    p = build_provider_client("zai", {"api_key": "zk"}, None)
    assert p._base_url == COMPAT_VENDORS["zai"]
    assert p._api_key == "zk"

    override = "https://open.bigmodel.cn/api/paas/v4"
    p2 = build_provider_client("zai", {"api_key": "zk", "base_url": override}, None)
    assert p2._base_url == override


def test_compat_builder_env_key_fallback(monkeypatch):
    from coworker.providers.registry import build_provider_client

    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    p = build_provider_client("deepseek", {}, None)
    assert p._api_key == "ds-key"
    assert p._base_url == COMPAT_VENDORS["deepseek"]


def test_compat_builder_never_leaks_the_openai_key(monkeypatch):
    """A configured OPENAI_API_KEY must never be sent to a different vendor's endpoint —
    a missing vendor key fails fast with a vendor-named error instead."""
    import pytest

    from coworker.providers.registry import build_provider_client

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-real")
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="Kimi"):
        build_provider_client("kimi", {}, None)


ARK_RESPONSES_VENDORS = {
    "ark": {
        "base_url": "https://ark.ap-southeast.bytepluses.com/api/v3",
        "env_key": "ARK_API_KEY",
        "recommended_model": "dola-seed-evolving-latest-version",
        "reasoning_summary": False,
    },
    "ark-agent-plan-cn": {
        "base_url": "https://ark.cn-beijing.volces.com/api/plan/v3",
        "env_key": "ARK_AGENT_PLAN_CN_API_KEY",
        "recommended_model": "doubao-seed-evolving",
        "reasoning_summary": True,
    },
}


def test_ark_responses_descriptors_are_separate():
    from coworker.providers.registry import get_descriptor

    for name, expected in ARK_RESPONSES_VENDORS.items():
        d = get_descriptor(name)
        assert d is not None and d.needs_key, name
        assert d.env_key == expected["env_key"]
        assert d.recommended_model == expected["recommended_model"]
        assert "Responses API" in d.blurb
        base = next(f for f in d.fields if f.key == "base_url")
        assert base.default == expected["base_url"]
        assert not base.required


def test_ark_responses_builder_capabilities_PathsUnchanged(monkeypatch):
    from coworker.providers.openai_responses import OpenAIResponsesProvider
    from coworker.providers.registry import build_provider_client

    monkeypatch.setenv("ARK_AGENT_PLAN_CN_API_KEY", "plan-key")
    bp = build_provider_client("ark", {"api_key": "bp-key"}, None)
    plan = build_provider_client("ark-agent-plan-cn", {}, None)

    assert isinstance(bp, OpenAIResponsesProvider)
    assert (bp._api_key, bp._base_url) == (
        "bp-key",
        ARK_RESPONSES_VENDORS["ark"]["base_url"],
    )
    assert isinstance(plan, OpenAIResponsesProvider)
    assert (plan._api_key, plan._base_url) == (
        "plan-key",
        ARK_RESPONSES_VENDORS["ark-agent-plan-cn"]["base_url"],
    )
    assert bp._reasoning_summary is ARK_RESPONSES_VENDORS["ark"]["reasoning_summary"]
    assert plan._reasoning_summary is ARK_RESPONSES_VENDORS["ark-agent-plan-cn"][
        "reasoning_summary"
    ]


def test_ark_responses_never_leak_the_openai_key(monkeypatch):
    import pytest

    from coworker.providers.registry import build_provider_client

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-real")
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="BytePlus Ark"):
        build_provider_client("ark", {}, None)


def test_existing_chat_compat_paths_unchanged():
    """Lockdown: adding Responses vendors must not migrate existing compat providers."""
    from coworker.providers.registry import build_provider_client

    provider = build_provider_client("deepseek", {"api_key": "ds-key"}, None)
    assert isinstance(provider, OpenAIProvider)
    assert provider._base_url == COMPAT_VENDORS["deepseek"]


def test_ark_curated_models_are_strict_allowlists():
    from coworker.providers.matrix import models_for_provider

    assert models_for_provider("ark") == [
        "dola-seed-evolving-latest-version",
        "dola-seed-2-1-turbo-260628",
    ]
    assert models_for_provider("ark-agent-plan-cn") == [
        "doubao-seed-evolving",
        "doubao-seed-2.1-turbo",
    ]


def test_ark_models_route_and_get_verified_agent_capabilities():
    from coworker.providers.router import ProviderRouter

    models = (
        "ark:dola-seed-evolving-latest-version",
        "ark:dola-seed-2-1-turbo-260628",
        "ark-agent-plan-cn:doubao-seed-evolving",
        "ark-agent-plan-cn:doubao-seed-2.1-turbo",
    )
    router = ProviderRouter.__new__(ProviderRouter)
    for model in models:
        prefix, bare = model.split(":", 1)
        assert router._provider_name(model) == prefix
        assert ProviderRouter._bare(model) == bare
        caps = capabilities_for(model)
        assert caps.tools and caps.parallel_tool_calls and caps.streaming
        assert not caps.vision


def test_ark_recommended_models_are_curated():
    from coworker.providers.matrix import models_for_provider
    from coworker.providers.registry import get_descriptor

    for name in ARK_RESPONSES_VENDORS:
        d = get_descriptor(name)
        assert d.recommended_model in models_for_provider(name)


def test_compat_models_route_and_get_tool_capabilities():
    from coworker.providers.router import ProviderRouter

    router = ProviderRouter.__new__(
        ProviderRouter
    )  # only using _provider_name (stateless)
    for model in (
        "zai:glm-5.2",
        "deepseek:deepseek-v4-flash",
        "kimi:kimi-k2.6",
        "minimax:MiniMax-M2.5",
        "qwen:qwen3-max",
        "xai:grok-4.3",
        "mistral:mistral-large-latest",
    ):
        prefix = model.split(":", 1)[0]
        assert router._provider_name(model) == prefix
        assert ProviderRouter._bare(model) == model.split(":", 1)[1]
        caps = capabilities_for(model)
        assert caps.tools and caps.streaming


def test_compat_recommended_models_are_in_the_suggested_lists():
    """set_provider only auto-adds the recommended model if it's in _suggested_models —
    keep the registry and the manager's COMPAT_MODELS table in lockstep."""
    from coworker.providers.registry import get_descriptor
    from coworker.server.manager import SessionManager

    for name in COMPAT_VENDORS:
        d = get_descriptor(name)
        assert d.recommended_model in SessionManager.COMPAT_MODELS[name], name


# -- curated model matrix (labels + capabilities by full routed id) -----------------


def test_matrix_answers_capabilities_for_reseller_ids():
    """Reseller ids ('together:zai-org/GLM-5.2') defeat the name-prefix heuristics — the
    matrix must answer them exactly, with tool calling on."""
    for mid in (
        "together:zai-org/GLM-5.2",
        "together:meta-llama/Llama-4-Maverick-17B-128E-Instruct-FP8",
        "fireworks:accounts/fireworks/models/kimi-k2p6",
        "openrouter:z-ai/glm-5.2",
        "openrouter:meta-llama/llama-4-maverick",
    ):
        caps = capabilities_for(mid)
        assert caps.tools and caps.parallel_tool_calls and caps.streaming


def test_openrouter_vision_matches_declared_input_modalities():
    """Vision must track what OpenRouter declares per model, or the engine swaps in its
    non-vision placeholder and the image never reaches a model that can read it."""
    for mid in (
        "openrouter:moonshotai/kimi-k2.6",
        "openrouter:meta-llama/llama-4-maverick",
    ):
        caps = capabilities_for(mid)
        assert caps.vision and not caps.pdf, mid
    for mid in ("openrouter:z-ai/glm-5.2", "openrouter:deepseek/deepseek-v4-pro"):
        assert not capabilities_for(mid).vision, mid


def test_qwen38_max_is_curated_vision_true():
    """Qwen3.8 Max is multimodal, unlike the text-only Qwen3 Max — it needs its own
    matrix entry so the blanket qwen-prefix heuristic (vision=False) doesn't strip
    images client-side (issue: images silently replaced with a placeholder). The bare
    Qwen3 Max entry is untouched by the fix."""
    from coworker.providers.matrix import MATRIX, model_context_windows

    assert capabilities_for("qwen:qwen3.8-max").vision is True
    assert capabilities_for("qwen:qwen3-max").vision is False
    # the heuristic alone (no provider prefix) still can't tell the two apart — the
    # matrix entry, not the heuristic, is what fixes this.
    assert capabilities_for("qwen3.8-max").vision is False
    # GA id only: Model Studio no longer lists the preview id.
    assert "qwen:qwen3.8-max-preview" not in MATRIX
    assert model_context_windows()["qwen:qwen3.8-max"] == 1_000_000


def test_matrix_labels_and_custom_model_fallback():
    from coworker.providers.matrix import MATRIX, model_labels

    labels = model_labels()
    assert labels["together:zai-org/GLM-5.2"] == "GLM-5.2 · via Together"
    assert labels["zai:glm-5.2"] == "GLM-5.2 · Z AI"
    # Deliberately small: agent-capable current models only (owner call, 2026-07-04).
    # The per-provider bound is the one that matters — the GUI's pickers filter by
    # provider, so that is the list a human actually reads. The total is a sprawl alarm:
    # reclaim slack by pruning retired entries before raising it again.
    from collections import Counter

    assert len(MATRIX) < 90
    assert all(e.caps.tools for e in MATRIX.values())
    per_provider = Counter(
        mid.split(":", 1)[0] if ":" in mid else "openai" for mid in MATRIX
    )
    # The gateway fronts a dozen labs at once, so its list is legitimately the longest
    # here; the bound is set to catch someone pasting a whole catalog, not to police it.
    assert max(per_provider.values()) <= 30, per_provider
    # A custom (unlisted) reseller model falls back to the conservative default — usable,
    # but at the user's own risk (no parallel tool calls assumed).
    caps = capabilities_for("together:some-org/Brand-New-Model")
    assert caps.tools and not caps.parallel_tool_calls


def test_reseller_descriptors_and_matrix_stay_in_lockstep():
    """Reseller/relay suggested models derive from the matrix, and each descriptor's
    recommended model must be one of them (set_provider's auto-add depends on it)."""
    from coworker.providers.matrix import models_for_provider
    from coworker.providers.registry import get_descriptor

    for name in ("together", "fireworks", "openrouter"):
        d = get_descriptor(name)
        assert d is not None and d.needs_key
        curated = models_for_provider(name)
        assert curated and d.recommended_model in curated
        # full ids in the matrix must round-trip: prefix + bare == matrix key
        base = next(f for f in d.fields if f.key == "base_url")
        assert base.default.startswith("https://")


def test_utility_model_for_every_table_row_and_fallback():
    """Cheap same-provider sibling for auxiliary calls (auto-titles) — every prefix in
    the table routes to its target, and every target must be a live matrix row (a
    dangling sibling id would 404 through the ProviderRouter). Anything unmapped —
    custom endpoints, resellers — passes through unchanged, since there's no safe
    sibling to assume on an endpoint whose catalog we don't control."""
    from coworker.providers.matrix import MATRIX, utility_model_for

    cases = {
        "aigw:anthropic/claude-fable-5": "aigw:anthropic/claude-haiku-5.5",
        "aigw:openai/gpt-5.6-sol": "aigw:openai/gpt-5.6-luna",
        "aigw:google-ai-studio/gemini-3.6-flash": (
            "aigw:google-ai-studio/gemini-3.1-flash-lite"
        ),
        "anthropic:claude-opus-4-8": "anthropic:claude-haiku-5-5",
        "gemini:gemini-3.7-flash": "gemini:gemini-3.5-flash-lite",
        "bedrock:claude/anthropic.claude-sonnet-4-6-v1:0": (
            "bedrock:claude/anthropic.claude-haiku-5-5-v1:0"
        ),
        "vertex:claude/claude-sonnet-4-6": "vertex:claude/claude-haiku-5-5",
        "vertex:gemini/gemini-3.1-pro-preview": "vertex:gemini/gemini-3.6-flash",
        # bare id starting "gpt-": no provider prefix, routes to the OpenAI default's
        # cheap tier.
        "gpt-5.6-sol": "gpt-5.6-luna",
    }
    for model, expected in cases.items():
        assert utility_model_for(model) == expected, model
        assert expected in MATRIX, expected

    for unmapped in (
        "together:zai-org/GLM-5.2",
        "ollama:llama3.3",
        "custom:my-self-hosted-model",
    ):
        assert utility_model_for(unmapped) == unmapped


def test_foreign_sidecars_stripped_from_outbound_messages():
    """Provider-private sidecars (`_gemini` thought signatures et al) must never reach the
    OpenAI wire — it and its compat servers reject unknown message fields."""
    client = _FakeClient(_response(content="ok"))
    provider = OpenAIProvider(client=client)
    provider.complete(
        model="gpt-5.5",
        messages=[
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "prev", "_gemini": {"call_sigs": ["x"]}},
        ],
    )
    sent = client.chat.completions.calls[0]["messages"]
    assert sent[1] == {"role": "assistant", "content": "prev"}


def test_stream_reasoning_content_deltas():
    """DeepSeek-style thinking: reasoning_content deltas surface as reasoning chunks and
    land on the final turn — never mixed into the answer text."""
    def rchunk(text):
        delta = SimpleNamespace(content=None, tool_calls=None, reasoning_content=text)
        return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)])

    chunks = [rchunk("hmm "), rchunk("okay."), _chunk(content="Answer"), _chunk(finish="stop")]
    provider = OpenAIProvider(client=_StreamClient(chunks))
    out = list(provider.stream(model="deepseek-v4-pro", messages=[]))
    assert [c.reasoning_delta for c in out if c.reasoning_delta] == ["hmm ", "okay."]
    final = out[-1].turn
    assert final.text == "Answer" and final.reasoning == "hmm okay."


def test_complete_picks_up_reasoning_content():
    message = SimpleNamespace(content="Answer", tool_calls=None, reasoning_content="deep thought")
    choice = SimpleNamespace(message=message, finish_reason="stop")
    provider = OpenAIProvider(client=_FakeClient(SimpleNamespace(choices=[choice])))
    turn = provider.complete(model="deepseek-v4-pro", messages=[{"role": "user", "content": "x"}])
    assert turn.text == "Answer" and turn.reasoning == "deep thought"


def test_default_max_tokens_injected_and_caller_setting_wins():
    """Compat servers left to their OWN defaults cap completions absurdly low
    (owner-hit 2026-08-15: Together defaulted Kimi K3 to ~2k tokens, so every report
    write truncated mid-arguments). The request always names a ceiling now."""
    from coworker.providers.openai_provider import DEFAULT_MAX_TOKENS

    client = _FakeClient(_response(content="ok"))
    provider = OpenAIProvider(client=client)
    provider.complete(model="kimi-k3", messages=[])
    assert client.chat.completions.calls[0]["max_tokens"] == DEFAULT_MAX_TOKENS

    client2 = _FakeClient(_response(content="ok"))
    provider2 = OpenAIProvider(client=client2)
    provider2.complete(model="kimi-k3", messages=[], max_tokens=512)
    assert client2.chat.completions.calls[0]["max_tokens"] == 512


def test_max_completion_tokens_caller_setting_suppresses_the_max_tokens_default():
    """`aigateway_provider`'s dynamic-routing retry now renames `max_tokens` to
    `max_completion_tokens` itself (gpt-5.6 rejects `max_tokens` on `/compat`) before
    calling in here — this default must not re-add the field the caller just removed."""
    from coworker.providers.openai_provider import DEFAULT_MAX_TOKENS

    client = _FakeClient(_response(content="ok"))
    provider = OpenAIProvider(client=client)
    provider.complete(model="dynamic/ow-openai-gpt-5-6-terra", messages=[], max_completion_tokens=4096)
    calls = client.chat.completions.calls
    assert calls[0]["max_completion_tokens"] == 4096
    assert "max_tokens" not in calls[0]

    # Absent both settings, the default still lands as `max_tokens` (unaffected callers —
    # compat servers that only know `max_tokens` — see identical behavior to before).
    client2 = _FakeClient(_response(content="ok"))
    provider2 = OpenAIProvider(client=client2)
    provider2.complete(model="kimi-k3", messages=[])
    assert client2.chat.completions.calls[0]["max_tokens"] == DEFAULT_MAX_TOKENS
    assert "max_completion_tokens" not in client2.chat.completions.calls[0]


def test_max_completion_tokens_setting_suppresses_the_default_while_streaming():
    class _RecordingStreamCompletions:
        def __init__(self, chunks):
            self._chunks = chunks
            self.calls: list[dict] = []

        def create(self, **kwargs):
            self.calls.append(kwargs)
            return iter(self._chunks)

    chunks = [_chunk(content="ok"), _chunk(finish="stop")]
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=_RecordingStreamCompletions(chunks))
    )
    provider = OpenAIProvider(client=client)
    list(
        provider.stream(
            model="dynamic/ow-openai-gpt-5-6-terra",
            messages=[],
            max_completion_tokens=2048,
        )
    )
    calls = client.chat.completions.calls
    assert calls[0]["max_completion_tokens"] == 2048
    assert "max_tokens" not in calls[0]


def test_over_limit_max_tokens_is_dropped_and_retried():
    """A model whose completion limit sits below our default must not surface the 400:
    drop the param, retry on the server's own default (yesterday's behavior, at worst)."""

    class _LimitRejecting:
        def __init__(self, response):
            self._response = response
            self.calls: list[dict] = []

        def create(self, **kwargs):
            self.calls.append(kwargs)
            if "max_tokens" in kwargs:
                raise RuntimeError(
                    "Error code: 400 - max_tokens must be at most 8193 for this model"
                )
            return self._response

    client = _FakeClient(_response(content="ok"))
    client.chat.completions = _LimitRejecting(_response(content="ok"))
    provider = OpenAIProvider(client=client)

    turn = provider.complete(model="tiny-model", messages=[])
    calls = client.chat.completions.calls
    assert turn.text == "ok" and len(calls) == 2
    assert "max_tokens" not in calls[1]


# -- Custom endpoint provider (one user-named OpenAI-compatible endpoint, single instance) ---


def test_custom_descriptor_shape():
    from coworker.providers.registry import get_descriptor

    d = get_descriptor("custom")
    assert d is not None and d.needs_key
    assert d.title == "Custom endpoint"
    # Unlike the vendor _compat cards: nothing to prefill, so no recommended model and no
    # env var (an env fallback would let a stale key from a previous typed-over endpoint
    # keep "working" silently against whatever server used to live at that address).
    assert d.recommended_model is None
    assert d.env_key is None
    assert [f.key for f in d.fields] == ["display_name", "api_key", "base_url"]
    display_name = next(f for f in d.fields if f.key == "display_name")
    base_url = next(f for f in d.fields if f.key == "base_url")
    assert display_name.required
    assert base_url.required and not base_url.default


def test_custom_builder_uses_profile_fields():
    from coworker.providers.registry import build_provider_client

    p = build_provider_client(
        "custom",
        {
            "display_name": "Acme Gateway",
            "api_key": "ak-test",
            "base_url": "https://acme.example/v1",
        },
        None,
    )
    assert isinstance(p, OpenAIProvider)
    assert p._api_key == "ak-test"
    assert p._base_url == "https://acme.example/v1"


def test_custom_builder_fails_fast_with_a_pointer_to_settings():
    import pytest

    from coworker.providers.registry import build_provider_client

    with pytest.raises(RuntimeError, match="endpoint URL"):
        build_provider_client("custom", {"api_key": "ak-test"}, None)
    with pytest.raises(RuntimeError, match="API key"):
        build_provider_client(
            "custom", {"base_url": "https://acme.example/v1"}, None
        )


def test_custom_configured_requires_key_and_endpoint():
    """Unlike the generic 'has an api_key field' rule, custom also needs base_url (and its
    other required field, display_name) — a bare key would build a client that immediately
    raises, since there's no vendor default standing in behind it."""
    from coworker.providers.registry import descriptor_configured, get_descriptor

    d = get_descriptor("custom")
    assert not descriptor_configured(d, {})
    assert not descriptor_configured(d, {"api_key": "ak-test"})
    assert not descriptor_configured(
        d, {"api_key": "ak-test", "base_url": "https://acme.example/v1"}
    )  # display_name still missing
    assert descriptor_configured(
        d,
        {
            "display_name": "Acme Gateway",
            "api_key": "ak-test",
            "base_url": "https://acme.example/v1",
        },
    )


# -- one-shot deadlines (Enhance prompt, auto-title) ---------------------------------
# These callers pass an explicit `timeout`; two things have to be true of it. It must reach
# the SDK, and it must be a WALL-CLOCK bound: the SDK's default max_retries=2 counts a
# timed-out request as retryable, so an unprotected 60s budget is really 180s of spinning.


class _RetryAwareClient(_FakeClient):
    """Adds the SDK's `with_options`, which is the only way to change max_retries per call."""

    def __init__(self, response):
        super().__init__(response)
        self.options: list[dict] = []

    def with_options(self, **kwargs):
        self.options.append(kwargs)
        return self


def test_timeout_reaches_the_sdk_and_disables_retries():
    client = _RetryAwareClient(_response(content="x"))
    provider = OpenAIProvider(client=client)

    provider.complete(model="nvidia-hosted", messages=[], timeout=60.0)

    assert client.chat.completions.calls[0]["timeout"] == 60.0
    assert client.options == [{"max_retries": 0}]


def test_a_normal_turn_keeps_the_sdk_defaults():
    """Lockdown: only a caller-supplied timeout opts out of the SDK's resilience — the
    agent loop must keep its retries."""
    client = _RetryAwareClient(_response(content="x"))
    provider = OpenAIProvider(client=client)

    provider.complete(model="gpt-5.5", messages=[])

    assert client.options == []
    assert "timeout" not in client.chat.completions.calls[0]


def test_timeout_survives_a_client_without_with_options():
    """Ollama-shaped stand-ins and test fakes have no `with_options`; the request-level
    timeout must still go out rather than the call blowing up."""
    client = _FakeClient(_response(content="x"))
    provider = OpenAIProvider(client=client)

    turn = provider.complete(model="ollama-ish", messages=[], timeout=30.0)

    assert turn.text == "x"
    assert client.chat.completions.calls[0]["timeout"] == 30.0


class _RetryAwareStreamClient:
    """Stream-path analog of `_RetryAwareClient`: `chat.completions.create` returns an
    iterator of chunks (like `_StreamClient`), while `with_options` is tracked the same
    way — the only way to tell whether the streaming path was ever routed through
    `bounded_client`, the same as the non-streaming one."""

    def __init__(self, chunks):
        self._chunks = chunks
        self.calls: list[dict] = []
        self.options: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return iter(self._chunks)

    def with_options(self, **kwargs):
        self.options.append(kwargs)
        return self


def test_stream_timeout_reaches_the_sdk_and_disables_retries():
    """stream() must be symmetric with complete(): a caller-supplied timeout has to route
    through bounded_client too, or the one-shot 60s budget silently balloons to 180s here
    exactly as it did before complete() got this treatment."""
    chunks = [_chunk(content="ok"), _chunk(finish="stop")]
    client = _RetryAwareStreamClient(chunks)
    provider = OpenAIProvider(client=client)

    list(provider.stream(model="nvidia-hosted", messages=[], timeout=60.0))

    assert client.calls[0]["timeout"] == 60.0
    assert client.options == [{"max_retries": 0}]


def test_stream_without_timeout_keeps_the_sdk_defaults():
    """Lockdown: a normal (no-timeout) stream call must not touch with_options — the
    agent loop keeps the SDK's own retries."""
    chunks = [_chunk(content="ok"), _chunk(finish="stop")]
    client = _RetryAwareStreamClient(chunks)
    provider = OpenAIProvider(client=client)

    list(provider.stream(model="gpt-5.5", messages=[]))

    assert client.options == []
    assert "timeout" not in client.calls[0]


# -- reasoning_effort the server knows but won't take that VALUE ----------------------
# NVIDIA NIM grades effort low/medium/high on some models and 400s on "none" — which our
# utility calls pin for EVERY model, so "don't think" turned into "don't answer at all"
# (2026-09-16 repro: the same model answered fine with the param dropped).

# Verbatim shape of the live 400 (NVIDIA NIM, 2026-09-16) — pydantic's literal_error, which
# names the offending param only inside a `loc` tuple and never uses the word "unsupported".
_EFFORT_VALUE_400 = (
    "Error code: 400 - {'error': {'message': '[{\'type\': \'literal_error\', "
    "\'loc\': (\'body\', \'reasoning_effort\'), \'msg\': \"Input should be "
    "\'low\', \'medium\' or \'high\'\", \'input\': \'none\'}]'}}"
)


class _EffortValueRejectingCompletions:
    def __init__(self, response):
        self._response = response
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if "reasoning_effort" in kwargs:
            raise RuntimeError(_EFFORT_VALUE_400)
        return self._response


def test_unsupported_effort_value_is_dropped_and_retried():
    client = _FakeClient(_response(content="x"))
    client.chat.completions = _EffortValueRejectingCompletions(_response(content="x"))
    provider = OpenAIProvider(client=client)

    turn = provider.complete(model="llama-vision", messages=[], reasoning_effort="none")

    calls = client.chat.completions.calls
    assert turn.text == "x" and len(calls) == 2
    assert calls[0]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in calls[1]


def test_effort_drop_does_not_fire_without_the_param():
    """An error that merely mentions the word must not be turned into an endless retry
    loop when we never sent the parameter — it re-raises, as before."""
    import pytest

    from coworker.providers.openai_provider import _param_fix_retry

    client = _FakeClient(_response(content="x"))
    client.chat.completions = _EffortValueRejectingCompletions(_response(content="x"))
    provider = OpenAIProvider(client=client)

    # No effort in the request → the fake answers normally; nothing to fix, one call.
    provider.complete(model="llama-vision", messages=[])
    assert len(client.chat.completions.calls) == 1

    with pytest.raises(RuntimeError, match="unrelated"):
        _param_fix_retry({"model": "m"}, RuntimeError("unrelated reasoning_effort note"))


def test_effort_refused_by_value_alone_is_dropped():
    """The wording that names only the VALUE (ChatGPT-plan backend, 2026-12-05) — no
    "reasoning_effort" anywhere in it — must still earn the drop, not a re-raise."""
    import pytest

    from coworker.providers.openai_provider import _param_fix_retry

    error = RuntimeError(
        "Error code: 400 - Unsupported value: 'none' is not supported with the "
        "'gpt-6.2-astra' model. Supported values are: 'low', 'medium', 'high', 'xhigh', "
        "and 'max'."
    )
    kwargs = {"model": "gpt-6.2-astra", "reasoning_effort": "none", "max_tokens": 800}
    fixed = _param_fix_retry(kwargs, error)
    assert "reasoning_effort" not in fixed and fixed["max_tokens"] == 800
    assert kwargs["reasoning_effort"] == "none"  # a copy, not a mutation
    # A value we did not send is somebody else's problem.
    with pytest.raises(RuntimeError, match="Unsupported value"):
        _param_fix_retry({"model": "m", "reasoning_effort": "low"}, error)
