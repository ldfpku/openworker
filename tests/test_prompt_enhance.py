"""Composer "Enhance prompt" button — POST /v1/prompt/enhance → manager.enhance_prompt().

Session-agnostic (like autotitle): one one-shot provider.complete call, no agent loop, no
session id required — so a draft session (nothing persisted yet) can still use it. Every
failure path (empty/too-long input, provider error, empty completion) must come back as
{"ok": False, "error": ...} over a 200 response — never a 500 — so the frontend's `!r.ok`
check on the HTTP response can never be the thing that catches a backend failure.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from coworker.providers import AssistantTurn, ModelCapabilities, ProviderClient
from coworker.server import SessionManager, create_app
from coworker.server.manager import (
    _ONESHOT_TIMEOUT_DEFAULT,
    _ONESHOT_TIMEOUT_ENV,
    _oneshot_timeout,
)


class RecordingProvider(ProviderClient):
    """Queues completions (or exceptions) and records every call's model/messages/settings."""

    def __init__(self, turns):
        self._turns = list(turns)
        self.calls: list[dict] = []

    def complete(self, *, model, messages, tools=None, **settings):
        self.calls.append({"model": model, "messages": messages, **settings})
        item = self._turns.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def capabilities(self, model):
        return ModelCapabilities()


def _text(text):
    return AssistantTurn(text=text, finish_reason="stop")


def _client(tmp_path, turns, model="gpt-5.6-sol"):
    provider = RecordingProvider(turns)
    manager = SessionManager(workspace=tmp_path, provider=provider, model=model)
    return TestClient(create_app(manager)), provider


def test_enhance_prompt_success(tmp_path):
    client, provider = _client(tmp_path, [_text("写一份更清楚的提示词")])
    resp = client.post("/v1/prompt/enhance", json={"text": "帮我写个东西"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "text": "写一份更清楚的提示词"}
    assert len(provider.calls) == 1


def test_system_prompt_contains_rewrite_only_rules(tmp_path):
    client, provider = _client(tmp_path, [_text("改写后的提示词")])
    client.post("/v1/prompt/enhance", json={"text": "帮我写个东西"})
    system_msg = provider.calls[0]["messages"][0]
    assert system_msg["role"] == "system"
    # Only-rewrite-never-execute, and the "preserve as-is" carve-outs, must be in the
    # instructions actually sent to the model — not just in a comment above the constant.
    assert "改写" in system_msg["content"]
    assert "不执行" in system_msg["content"]
    assert "原样保留" in system_msg["content"]
    user_msg = provider.calls[0]["messages"][1]
    assert user_msg["role"] == "user"
    assert "帮我写个东西" in user_msg["content"]


def test_model_passthrough(tmp_path):
    client, provider = _client(tmp_path, [_text("x")])
    client.post(
        "/v1/prompt/enhance", json={"text": "hi", "model": "anthropic:claude-opus-4-8"}
    )
    assert provider.calls[0]["model"] == "anthropic:claude-opus-4-8"


def test_model_falls_back_to_session_default(tmp_path):
    client, provider = _client(tmp_path, [_text("x")], model="gpt-5.6-terra")
    client.post("/v1/prompt/enhance", json={"text": "hi"})
    assert provider.calls[0]["model"] == "gpt-5.6-terra"


def test_empty_text_does_not_call_provider(tmp_path):
    client, provider = _client(tmp_path, [])
    resp = client.post("/v1/prompt/enhance", json={"text": "   "})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "error" in body
    assert provider.calls == []


def test_missing_text_field_does_not_call_provider(tmp_path):
    client, provider = _client(tmp_path, [])
    resp = client.post("/v1/prompt/enhance", json={})
    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    assert provider.calls == []


def test_too_long_text_does_not_call_provider(tmp_path):
    client, provider = _client(tmp_path, [])
    resp = client.post("/v1/prompt/enhance", json={"text": "x" * 8001})
    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    assert provider.calls == []


def test_non_string_text_returns_200_with_ok_false(tmp_path):
    """A malformed body (e.g. {"text": 12345}) must never 500 — `int`/`list` have no
    .strip(), so the handler must reject non-str input before touching it."""
    client, provider = _client(tmp_path, [])
    resp = client.post("/v1/prompt/enhance", json={"text": 12345})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "error" in body
    assert provider.calls == []


def test_provider_error_returns_200_with_ok_false(tmp_path):
    client, provider = _client(tmp_path, [RuntimeError("model down")] * 2)
    resp = client.post("/v1/prompt/enhance", json={"text": "hi"})
    assert resp.status_code == 200  # must never 500 — the frontend relies on this
    body = resp.json()
    assert body["ok"] is False
    assert "error" in body


def test_empty_completion_does_not_overwrite(tmp_path):
    """A whitespace-only completion is treated as a failure, not a text to hand back —
    the composer must not replace the user's draft with an empty string."""
    client, provider = _client(tmp_path, [_text("   "), _text("")])
    resp = client.post("/v1/prompt/enhance", json={"text": "hi"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "text" not in body


def test_strips_surrounding_code_fence(tmp_path):
    client, provider = _client(tmp_path, [_text("```\n改写后的提示词\n```")])
    resp = client.post("/v1/prompt/enhance", json={"text": "hi"})
    assert resp.json() == {"ok": True, "text": "改写后的提示词"}


def test_strips_surrounding_quotes(tmp_path):
    client, provider = _client(tmp_path, [_text('"改写后的提示词"')])
    resp = client.post("/v1/prompt/enhance", json={"text": "hi"})
    assert resp.json() == {"ok": True, "text": "改写后的提示词"}


def test_settings_passed_to_provider(tmp_path):
    client, provider = _client(tmp_path, [_text("x")])
    client.post("/v1/prompt/enhance", json={"text": "hi"})
    call = provider.calls[0]
    assert call["temperature"] == 0.3
    assert call["max_tokens"] == 2000
    assert call["reasoning_effort"] == "none"


# -- the one-shot deadline ------------------------------------------------------------
# Nobody was watching the clock on this call: with no timeout the OpenAI SDK waits 600s and
# then retries twice, so a slow model left the button spinning with no error ever shown
# (2026-09-16, a NIM-hosted model behind the relay). The budget below is what turns that
# hang into a message the user can act on.


class _Timeout(Exception):
    """Shaped like an SDK timeout: the classifier matches on the class NAME, because
    importing every vendor's APITimeoutError here would defeat the provider layer."""


def test_enhance_sends_a_timeout(tmp_path):
    client, provider = _client(tmp_path, [_text("x")])
    client.post("/v1/prompt/enhance", json={"text": "hi"})
    assert provider.calls[0]["timeout"] == _ONESHOT_TIMEOUT_DEFAULT


def test_timeout_reports_a_readable_reason(tmp_path):
    client, provider = _client(tmp_path, [_Timeout("Request timed out.")])
    resp = client.post("/v1/prompt/enhance", json={"text": "hi"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    # `reason` is what the composer keys its copy off; the message must be the readable
    # Chinese line, never the raw exception (stack frames / a base URL on screen).
    assert body["reason"] == "timeout"
    assert body["error"] == "增强提示词超时，请换个更快的模型或稍后重试。"
    assert "Request timed out" not in body["error"]
    # A timeout is not a parameter problem: no plain retry spends a second minute on it.
    assert len(provider.calls) == 1


def test_gateway_524_counts_as_a_timeout(tmp_path):
    """The relay can give up before we do — Cloudflare answers 524 and the SDK raises a
    plain InternalServerError, which is the same user-visible fact and must read the same."""
    client, _ = _client(
        tmp_path,
        [RuntimeError("Error code: 524 - {'error': {'message': 'error code: 524'}}")],
    )
    body = client.post("/v1/prompt/enhance", json={"text": "hi"}).json()
    assert body["ok"] is False and body["reason"] == "timeout"


def test_other_provider_errors_keep_their_own_message(tmp_path):
    """Only timeouts get the special copy — a 401 or a bad model id must still surface
    what actually went wrong, and must NOT claim to be a timeout."""
    client, _ = _client(tmp_path, [RuntimeError("Error code: 401 - invalid api key")] * 2)
    body = client.post("/v1/prompt/enhance", json={"text": "hi"}).json()
    assert body["ok"] is False
    assert "reason" not in body
    assert "401" in body["error"]


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("90", 90.0),
        ("12.5", 12.5),
        # A bad or non-positive override falls back — "0" must not mean "wait forever",
        # which is the exact failure the budget exists to prevent.
        ("0", _ONESHOT_TIMEOUT_DEFAULT),
        ("-5", _ONESHOT_TIMEOUT_DEFAULT),
        ("soon", _ONESHOT_TIMEOUT_DEFAULT),
        ("", _ONESHOT_TIMEOUT_DEFAULT),
    ],
)
def test_timeout_env_override(monkeypatch, raw, expected):
    monkeypatch.setenv(_ONESHOT_TIMEOUT_ENV, raw)
    assert _oneshot_timeout() == expected


def test_timeout_default_without_env(monkeypatch):
    monkeypatch.delenv(_ONESHOT_TIMEOUT_ENV, raising=False)
    assert _oneshot_timeout() == 60.0


# -- the plain retry ------------------------------------------------------------------
# Owner report 2026-12-05: on gpt-6.2-astra the button failed on every click while chat on
# the same model worked. Chat never sends the rewrite's tuned knobs; a model can refuse one
# of them in a wording no provider's param-fix retry recognizes. One retry without them is
# what makes the button work whatever the wording.

_TUNED_KEYS = ("temperature", "max_tokens", "reasoning_effort")


def test_tuned_failure_retries_with_plain_settings(tmp_path):
    client, provider = _client(
        tmp_path,
        [RuntimeError("Error code: 400 - reasoning.effort 'none' is not allowed"), _text("好")],
    )
    body = client.post("/v1/prompt/enhance", json={"text": "hi"}).json()
    assert body == {"ok": True, "text": "好"}
    tuned, plain = provider.calls
    assert all(key in tuned for key in _TUNED_KEYS)
    assert not any(key in plain for key in _TUNED_KEYS)
    assert plain["model"] == tuned["model"]
    # Still bounded: the retry shares the one budget, it does not get a fresh minute.
    assert 0 < plain["timeout"] <= _ONESHOT_TIMEOUT_DEFAULT


def test_empty_tuned_completion_retries_plain(tmp_path):
    """A thinking model can spend the 2000-token ceiling before writing a word — the plain
    retry lifts the ceiling instead of reporting an empty rewrite."""
    client, provider = _client(tmp_path, [_text(""), _text("改写后")])
    body = client.post("/v1/prompt/enhance", json={"text": "hi"}).json()
    assert body == {"ok": True, "text": "改写后"}
    assert "max_tokens" not in provider.calls[1]


def test_error_names_the_model_and_its_first_failure(tmp_path):
    client, _ = _client(
        tmp_path, [RuntimeError("400 bad effort"), RuntimeError("other")], model="m-1"
    )
    body = client.post("/v1/prompt/enhance", json={"text": "hi"}).json()
    assert body["ok"] is False
    assert body["error"] == "m-1: 400 bad effort"


# -- the enhance_model pin ------------------------------------------------------------
# The rewrite no longer has to ride the session's flagship: a pinned model goes first and
# the session model stays the fallback, so a dead pin never breaks the button.

PIN = "custom:localai"


def _pinned_client(tmp_path, turns, model="gpt-5.6-sol"):
    client, provider = _client(tmp_path, turns, model=model)
    assert client.post("/v1/settings/enhance", json={"enhance_model": PIN}).json()["ok"]
    return client, provider


def test_pinned_model_goes_first(tmp_path):
    client, provider = _pinned_client(tmp_path, [_text("x")])
    assert client.post("/v1/prompt/enhance", json={"text": "hi"}).json()["ok"] is True
    assert [c["model"] for c in provider.calls] == [PIN]
    # While a fallback is queued the pin may use only half the budget.
    assert provider.calls[0]["timeout"] == _ONESHOT_TIMEOUT_DEFAULT / 2


def test_pin_overrides_the_model_the_composer_sends(tmp_path):
    client, provider = _pinned_client(tmp_path, [_text("x")])
    client.post("/v1/prompt/enhance", json={"text": "hi", "model": "gpt-6.2-astra"})
    assert provider.calls[0]["model"] == PIN


def test_failed_pin_falls_back_to_the_session_model(tmp_path):
    client, provider = _pinned_client(
        tmp_path, [RuntimeError("503 busy"), RuntimeError("503 busy"), _text("改写后")]
    )
    body = client.post(
        "/v1/prompt/enhance", json={"text": "hi", "model": "gpt-6.2-astra"}
    ).json()
    assert body == {"ok": True, "text": "改写后"}
    assert [c["model"] for c in provider.calls] == [PIN, PIN, "gpt-6.2-astra"]
    # The last model in line gets whatever budget is left, not a capped half.
    assert provider.calls[2]["timeout"] > _ONESHOT_TIMEOUT_DEFAULT / 2


def test_timed_out_pin_skips_its_plain_retry_and_falls_back(tmp_path):
    client, provider = _pinned_client(tmp_path, [_Timeout("Request timed out."), _text("x")])
    body = client.post("/v1/prompt/enhance", json={"text": "hi"}).json()
    assert body == {"ok": True, "text": "x"}
    assert [c["model"] for c in provider.calls] == [PIN, "gpt-5.6-sol"]


def test_every_model_failing_lists_each_first_error(tmp_path):
    client, _ = _pinned_client(
        tmp_path,
        [
            RuntimeError("403 not on list"),
            RuntimeError("x"),
            RuntimeError("400 effort"),
            RuntimeError("y"),
        ],
    )
    body = client.post("/v1/prompt/enhance", json={"text": "hi"}).json()
    assert body["ok"] is False and "reason" not in body
    assert body["error"] == f"{PIN}: 403 not on list; gpt-5.6-sol: 400 effort"


def test_pin_equal_to_the_session_model_is_tried_once(tmp_path):
    client, provider = _client(tmp_path, [_text("x")], model=PIN)
    client.post("/v1/settings/enhance", json={"enhance_model": PIN})
    client.post("/v1/prompt/enhance", json={"text": "hi"})
    assert [c["model"] for c in provider.calls] == [PIN]
    # No fallback queued → the full budget, not half.
    assert provider.calls[0]["timeout"] == _ONESHOT_TIMEOUT_DEFAULT


def test_spent_budget_reports_a_timeout_instead_of_a_doomed_call(tmp_path, monkeypatch):
    """Called on the manager directly: faking the clock under a TestClient would fake it
    for the event loop too."""
    import coworker.server.manager as manager_module

    monkeypatch.delenv(_ONESHOT_TIMEOUT_ENV, raising=False)
    now = [1000.0]

    class _SlowFailing(RecordingProvider):
        def complete(self, **kwargs):
            now[0] += 58.0  # most of the minute gone, then a non-timeout error
            return super().complete(**kwargs)

    provider = _SlowFailing([RuntimeError("502 upstream")])
    manager = SessionManager(workspace=tmp_path, provider=provider, model="m")
    monkeypatch.setattr(manager_module.time, "monotonic", lambda: now[0])
    body = manager.enhance_prompt("hi")
    assert body["ok"] is False and body["reason"] == "timeout"
    assert len(provider.calls) == 1


def test_enhance_settings_round_trip(tmp_path):
    client, _ = _client(tmp_path, [])
    assert client.get("/v1/settings").json()["enhance_model"] == ""
    resp = client.post("/v1/settings/enhance", json={"enhance_model": f" {PIN} "}).json()
    assert resp == {"ok": True, "model": PIN}
    assert client.get("/v1/settings").json()["enhance_model"] == PIN
    assert client.post("/v1/settings/enhance", json={"enhance_model": 7}).json()["ok"] is False
    assert client.post("/v1/settings/enhance", json={"enhance_model": ""}).json()["model"] == ""
