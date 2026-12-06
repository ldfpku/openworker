"""New-flagship rollout (2026-07-14): GPT-5.6 Sol/Terra/Luna + Claude Fable 5 in the
matrix, both families' flagships as defaults, and friendly errors when an account can't
use them (GPT-5.6 rolls out per-organization; quota/credits can run out on any model).
"""

import pytest

from coworker.config import Config
from coworker.providers.errors import (
    friendly_model_error,
    is_gateway_busy,
    is_transient_model_error,
    retry_after_seconds,
)
from coworker.providers.matrix import MATRIX, models_for_provider
from coworker.providers.registry import get_descriptor


def test_new_flagships_in_matrix_with_labels():
    for mid, label in {
        "gpt-5.6-sol": "GPT-5.6 Sol · OpenAI",
        "gpt-5.6-terra": "GPT-5.6 Terra · OpenAI",
        "gpt-5.6-luna": "GPT-5.6 Luna · OpenAI",
        "anthropic:claude-fable-5": "Claude Fable 5 · Anthropic",
    }.items():
        assert MATRIX[mid].label == label
        assert MATRIX[mid].caps.tools and MATRIX[mid].caps.vision

    assert "gpt-5.6-sol" in models_for_provider("openai")
    assert "claude-fable-5" in models_for_provider("anthropic")


def test_flagships_are_the_defaults():
    assert Config().model == "gpt-5.6-sol"
    assert get_descriptor("openai").recommended_model == "gpt-5.6-sol"
    assert get_descriptor("anthropic").recommended_model == "claude-fable-5"


# -- friendly access/quota errors --------------------------------------------------------
def test_no_access_errors_are_translated():
    # OpenAI's 404/403 body for a model the org can't use yet
    exc = RuntimeError(
        "Error code: 404 - {'error': {'code': 'model_not_found', 'message': "
        "'The model `gpt-5.6-sol` does not exist or you do not have access to it.'}}"
    )
    msg = friendly_model_error("gpt-5.6-sol", exc)
    assert msg and "doesn't have access to gpt-5.6-sol" in msg

    # Anthropic's 404 body is type not_found_error + "model: <id>"
    exc = RuntimeError(
        "Error code: 404 - {'type': 'error', 'error': {'type': 'not_found_error', "
        "'message': 'model: claude-fable-5'}}"
    )
    msg = friendly_model_error("anthropic:claude-fable-5", exc)
    assert msg and "doesn't have access to anthropic:claude-fable-5" in msg


def test_quota_errors_are_translated():
    exc = RuntimeError(
        "Error code: 429 - {'error': {'code': 'insufficient_quota', 'message': "
        "'You exceeded your current quota, please check your plan and billing details.'}}"
    )
    msg = friendly_model_error("gpt-5.6-sol", exc)
    assert msg and "out of quota for gpt-5.6-sol" in msg

    exc = RuntimeError(
        "Error code: 400 - {'type': 'error', 'error': {'type': 'invalid_request_error', "
        "'message': 'Your credit balance is too low to access the Anthropic API.'}}"
    )
    msg = friendly_model_error("anthropic:claude-fable-5", exc)
    assert msg and "out of quota" in msg


def test_gateway_guard_restriction_surfaces_its_own_message():
    # gateway-guard (the company gateway's per-person allowlist) answers 403 with code
    # model_restricted — a model that is not on the caller's list, one outside the vendor
    # scope, or an unregistered dynamic route — and a Chinese message that is already the
    # right thing to show: extract it verbatim instead of wrapping it in the
    # "Error code: 403 - {...}" shell.
    exc = RuntimeError(
        "Error code: 403 - {'error': {'code': 'model_restricted', 'type': "
        "'model_restricted', 'status': 403, 'message': '模型 anthropic/claude-fable-5 "
        "暂未对你的账号开放（现仅管理员、总经理可用）。请改用其他模型，或联系管理员开通。"
        "[gateway-guard]'}}"
    )
    msg = friendly_model_error("aigw:anthropic/claude-fable-5", exc)
    assert msg and msg.endswith("[gateway-guard]")
    assert "暂未对你的账号开放" in msg
    assert "Error code" not in msg

    # The JSON double-quote shape (a raw body, not the SDKs' dict repr) extracts too
    exc = RuntimeError('403 {"error": {"code": "model_restricted", "message": "模型受限。[gateway-guard]"}}')
    assert friendly_model_error("m", exc) == "模型受限。[gateway-guard]"


_GUARD_QUOTA_429 = (
    "Error code: 429 - {'error': {'code': 'quota_exceeded', 'type': 'quota_exceeded', "
    "'status': 429, 'scope': 'rpd', 'limit': 1200, 'used': 1200, 'retry_after': 3600, "
    "'message': '你今天的网关请求次数已达上限（每天 1200 次，北京时间零点重置），约 1 小时后恢复。"
    "如需提高上限请联系管理员。[gateway-guard]'}}"
)


def test_gateway_guard_quota_surfaces_its_own_message():
    # gateway-guard's per-person usage ceiling (429 quota_exceeded): its Chinese message
    # already says which ceiling and when it resets — shown verbatim, no SDK shell.
    exc = _status_error(429, _GUARD_QUOTA_429.split(" - ", 1)[1])
    msg = friendly_model_error("aigw:anthropic/claude-sonnet-5", exc)
    assert msg and msg.endswith("[gateway-guard]")
    assert "北京时间零点重置" in msg
    assert "Error code" not in msg


def test_gateway_guard_quota_is_permanent_and_never_the_busy_pool():
    exc = _status_error(429, _GUARD_QUOTA_429.split(" - ", 1)[1])
    # a 429 would normally earn the engine's automatic retry — not this one
    assert not is_transient_model_error(exc)
    # and it must never trigger the dynamic-route re-send (same person, same meter)
    assert not is_gateway_busy(exc)
    # …even if a future wording happened to contain the busy pool's marker phrase
    worded = _status_error(429, "{'code': 'quota_exceeded', 'message': 'rate limited [gateway-guard]'}")
    assert not is_gateway_busy(worded)
    assert not is_transient_model_error(worded)


def test_gateway_guard_quota_without_extractable_message_gets_a_fallback():
    msg = friendly_model_error("aigw:openai/gpt-5.6-terra", RuntimeError("429 quota_exceeded [gateway-guard]"))
    assert msg and "personal usage limit" in msg


def test_other_quota_exceeded_429s_keep_their_old_handling():
    # Without the guard's tag it is somebody else's limiter: Google's own wording, say.
    # That one is still transient and still passes through raw, exactly as before.
    google = _status_error(429, "Quota exceeded for metric: generate_content_requests quota_exceeded")
    assert is_transient_model_error(google)
    assert friendly_model_error("gemini-3.8-flash", google) is None


def test_model_restricted_without_extractable_message_gets_a_fallback():
    msg = friendly_model_error(
        "aigw:openai/gpt-5.6-sol", RuntimeError("403 model_restricted")
    )
    assert msg and "isn't on your model list" in msg
    assert "ask the administrator to add it" in msg


_GUARD_GATE_503 = (
    "Error code: 503 - {'error': {'code': 'gate_unavailable', 'type': 'gate_unavailable', "
    "'status': 503, 'message': '网关的模型开通配置暂时读不到，请稍后重试；如持续出现请联系管理员。"
    "[gateway-guard]'}}"
)


def test_gateway_guard_gate_unavailable_surfaces_its_own_message():
    # 503 gate_unavailable: the guard could not read its own gate config just now. Its
    # Chinese sentence is shown verbatim, like model_restricted / model_uncovered.
    exc = _status_error(503, _GUARD_GATE_503.split(" - ", 1)[1])
    msg = friendly_model_error("aigw:anthropic/claude-sonnet-5", exc)
    assert msg == "网关的模型开通配置暂时读不到，请稍后重试；如持续出现请联系管理员。[gateway-guard]"
    assert "Error code" not in msg
    # The raw JSON body shape extracts too, whatever model id the call carried.
    raw = RuntimeError('503 {"error": {"code": "gate_unavailable", "message": "稍后重试。[gateway-guard]"}}')
    assert friendly_model_error("m", raw) == "稍后重试。[gateway-guard]"


def test_gateway_guard_gate_unavailable_is_transient_unlike_the_other_refusals():
    # Nothing is wrong with the model or the person's list — the guard asks to be retried
    # (Retry-After). So unlike model_restricted / model_uncovered it earns the engine's
    # automatic retry, and it is never the busy shared pool (no dynamic-route re-send).
    exc = _status_error(503, _GUARD_GATE_503.split(" - ", 1)[1])
    assert is_transient_model_error(exc)
    assert not is_gateway_busy(exc)
    assert not is_transient_model_error(_status_error(403, "{'code': 'model_restricted'}"))


def test_gate_unavailable_without_extractable_message_gets_a_fallback():
    msg = friendly_model_error("aigw:openai/gpt-5.6-terra", RuntimeError("503 gate_unavailable"))
    assert msg and "couldn't check your model list" in msg


_GUARD_UNCOVERED_403 = (
    "Error code: 403 - {'error': {'code': 'model_uncovered', 'type': 'model_uncovered', "
    "'status': 403, 'message': '模型 openai/gpt-6.1-sol-pro 目前不在公司网关的统一计费覆盖内，"
    "或厂商已下线（发出去只会收到厂商的「缺 key」错误），已从可选清单移除。请改用清单里的其他模型；"
    "确需此模型请联系管理员。[gateway-guard]'}}"
)


def test_gateway_guard_uncovered_surfaces_its_own_message():
    # gateway-guard's "cannot be sent" refusal (403 model_uncovered): the Chinese message
    # already says it is a billing-coverage gap — shown verbatim, no SDK shell, and never
    # the "ask the administrator to add it" advice of model_restricted.
    exc = _status_error(403, _GUARD_UNCOVERED_403.split(" - ", 1)[1])
    msg = friendly_model_error("aigw:openai/gpt-6.1-sol-pro", exc)
    assert msg and msg.endswith("[gateway-guard]")
    assert "统一计费" in msg
    assert "Error code" not in msg
    assert not is_transient_model_error(exc)

    fallback = friendly_model_error("aigw:openai/gpt-6.1-sol-pro", RuntimeError("403 model_uncovered"))
    assert fallback and "isn't covered by the company gateway's credits" in fallback


@pytest.mark.parametrize(
    "body",
    [
        # OpenAI, 401, through /openai/v1/responses — the employee report of 2026-10-10
        "{'error': {'message': 'Missing bearer or basic authentication in header', "
        "'type': 'invalid_request_error', 'param': None, 'code': None}}",
        # Anthropic, 401, through /anthropic/v1/messages
        '{"type":"error","error":{"type":"authentication_error","message":"x-api-key header is required"}}',
        # Google AI Studio, 400, through /compat
        '[{"error": {"code": 400, "message": "Missing or invalid Authorization header.", "status": "INVALID_ARGUMENT"}}]',
    ],
)
def test_vendor_keyless_refusal_on_a_gateway_model_is_a_coverage_gap(body):
    # Unified Billing did not apply (gateway log `wholesale: false`): the gateway forwarded
    # the call bare and the vendor asked for a key. Through the company gateway that is
    # "not covered", never "enter your key" — there is no per-person key to enter.
    status = 400 if "INVALID_ARGUMENT" in body else 401
    exc = _status_error(status, body)
    msg = friendly_model_error("aigw:openai/gpt-6.1-sol-pro", exc)
    assert msg and "isn't covered by the company gateway's credits" in msg
    assert "key of your own" in msg
    assert not is_transient_model_error(exc)


def test_vendor_keyless_refusal_on_a_direct_provider_passes_through_raw():
    # The same words from OpenAI itself mean "you have not entered your key" — a different
    # fix, so the raw message (which says exactly that) must survive.
    exc = _status_error(401, "{'error': {'message': 'Missing bearer or basic authentication in header'}}")
    assert friendly_model_error("gpt-5.6-sol", exc) is None


def test_withdrawn_no_tools_plan_and_busy_errors_say_to_pick_another_model():
    """Real bodies from Google and MiniMax (upstream OPE-252, 2026-11-10). Each sentence ends
    by pointing the user at another model; nothing is remembered from it."""
    google_gone = RuntimeError("404 NOT_FOUND. " + '{"error": {"code": 404, "message": "This model models/gemini-2.5-flash is no longer available to new users. Please update your code to use models/gemini-3.8-flash for the latest features and improvements.", "status": "NOT_FOUND"}}')
    msg = friendly_model_error("gemini:gemini-2.5-flash", google_gone)
    assert msg and "no longer available to your account" in msg and "Pick a different model" in msg
    minimax_gone = RuntimeError("Error code: 404 - " + '{"type":"error","error":{"type":"not_found_error","message":"The model \\"MiniMax-M2.5\\" is no longer available. (2069)"}}')
    assert "no longer available" in friendly_model_error("minimax:MiniMax-M2.5", minimax_gone)
    no_tools = RuntimeError("400 INVALID_ARGUMENT. {'error': {'code': 400, 'message': 'Function calling is not enabled for models/antigravity-preview-latest'}}")
    assert "can't use tools" in friendly_model_error("gemini:antigravity-preview-latest", no_tools)
    free_tier = RuntimeError("429 RESOURCE_EXHAUSTED. " + '{"error": {"code": 429, "message": "You exceeded your current quota, please check your plan and billing details. * Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 0, model: computer-use-preview", "status": "RESOURCE_EXHAUSTED"}}')
    assert "plan doesn't include" in friendly_model_error("gemini:gemini-2.5-computer-use-preview-10-2025", free_tier)
    busy = RuntimeError("503 UNAVAILABLE. " + '{"error": {"code": 503, "message": "This model is currently experiencing high demand. Spikes in demand are usually temporary. Please try again later.", "status": "UNAVAILABLE"}}')
    msg = friendly_model_error("gemini:gemini-3.8-flash", busy)
    assert msg and "busy at the provider" in msg and "pick a different model" in msg
    # any provider: a 404 that names the model and says it is not found
    other = RuntimeError("Error code: 404 - {'error': {'message': 'Model new-vendor-x1 not found'}}")
    assert "isn't available to your account" in friendly_model_error("newvendor:new-vendor-x1", other)
    # a 404 that does not name the model (a wrong address) keeps its raw message
    assert friendly_model_error("newvendor:new-vendor-x1", RuntimeError("Error code: 404 - page not found")) is None


def test_unrelated_errors_pass_through_raw():
    # a plain rate-limit (429 without a quota code) must NOT be dressed up
    assert (
        friendly_model_error(
            "gpt-5.6-sol",
            RuntimeError("Error code: 429 - rate_limit_exceeded, retry after 2s"),
        )
        is None
    )
    # a 404 from a wrong base_url isn't an access problem
    assert (
        friendly_model_error(
            "gpt-5.6-sol", RuntimeError("Error code: 404 - no route /v2/chat")
        )
        is None
    )
    assert (
        friendly_model_error("gpt-5.6-sol", RuntimeError("connection reset by peer"))
        is None
    )


# -- transient vs. permanent (the automatic-retry gate) --------------------------------
#
# The engine re-runs a model call that never landed. A wrong True here costs the user
# three round-trips and two backoffs before the real diagnosis arrives, so the classifier
# is deliberately conservative — these pin both halves of that judgment.


def _status_error(status, body=""):
    exc = RuntimeError(f"Error code: {status} - {body}")
    exc.status_code = status
    return exc


def test_wire_and_capacity_failures_are_transient():
    for status in (408, 409, 425, 429, 500, 502, 503, 504, 529):
        assert is_transient_model_error(_status_error(status)), status
    for exc in (
        TimeoutError("read timed out"),
        ConnectionResetError("connection reset by peer"),
        type("APIConnectionError", (Exception,), {})("upstream closed"),
        type("OverloadedError", (Exception,), {})("overloaded"),
        type("ThrottlingException", (Exception,), {})("slow down"),
        RuntimeError("server disconnected without sending a response"),
        RuntimeError("Error code: 502 - bad gateway"),
    ):
        assert is_transient_model_error(exc), type(exc).__name__


def test_refusals_and_quota_failures_are_not_transient():
    for status in (400, 401, 402, 403, 404, 422):
        assert not is_transient_model_error(_status_error(status)), status
    # OpenAI bills an exhausted quota as 429 and the gateway bills "needs BYOK" as 402:
    # transient-LOOKING, but nothing about the account changes in six seconds.
    assert not is_transient_model_error(
        _status_error(429, "{'code': 'insufficient_quota'}")
    )
    assert not is_transient_model_error(
        _status_error(402, "This model is not available via unified billing. Please use BYOK.")
    )
    assert not is_transient_model_error(
        _status_error(403, "{'code': 'model_restricted'}")
    )
    assert not is_transient_model_error(RuntimeError("your prompt was rejected"))


def test_the_gateways_busy_pool_counts_as_transient_despite_its_402():
    """Cloudflare answers "the shared pool for this model is busy" with 402 OR 429, and
    `is_gateway_busy` exists precisely to say that one IS worth waiting out. Asking the
    status code first would have called the 402 half permanent and contradicted it."""
    assert is_transient_model_error(
        _status_error(402, "Wholesale rate limit exceeded for this gateway. Please use BYOK.")
    )
    busy_429 = _status_error(429, "{'code': 2018, 'message': 'Wholesale Rate limited'}")
    assert is_gateway_busy(busy_429) and is_transient_model_error(busy_429)
    # …and the OTHER 402, which really is permanent, still is.
    assert not is_transient_model_error(
        _status_error(402, "This model is not available via unified billing. Please use BYOK.")
    )


def test_the_busy_pool_test_is_loose_so_it_is_asked_last_and_only_on_its_own_statuses():
    """`is_gateway_busy` matches on the phrase "rate limited" plus a 429 ANYWHERE in the
    text, which is loose enough to over-claim twice. Two guards, both load-bearing: the
    permanent markers are asked first, and the response's OWN status has to be one the
    gateway actually answers with — quoting a status is not being given one."""
    # An exhausted quota that happens to word itself as a rate limit is still permanent.
    quota = _status_error(
        429, "{'code':'insufficient_quota','message':'Rate limited, quota exceeded'}"
    )
    assert is_gateway_busy(quota) and not is_transient_model_error(quota)
    # A 400 that merely quotes an upstream 429 was never rate-limited itself.
    quoting = _status_error(400, "upstream said 'Rate limited' (429)")
    assert is_gateway_busy(quoting) and not is_transient_model_error(quoting)


def test_retry_after_also_accepts_an_http_date():
    """RFC 9110 allows a date instead of a delay, and CDNs in front of model endpoints
    send one. Read relative to our own clock — a date already past yields a non-positive
    value and the caller falls back to its own schedule."""
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    class _Headers:
        def __init__(self, value):
            self.value = value

        def get(self, name):
            return self.value if name == "retry-after" else None

    def _with(value):
        exc = _status_error(503)
        exc.response = type("R", (), {"headers": _Headers(value)})()
        return exc

    soon = datetime.now(timezone.utc) + timedelta(seconds=20)
    assert retry_after_seconds(_with(format_datetime(soon))) == pytest.approx(20, abs=3)
    past = datetime.now(timezone.utc) - timedelta(seconds=60)
    assert retry_after_seconds(_with(format_datetime(past))) < 0
    assert retry_after_seconds(_with("not a date and not a number")) is None


def test_retry_after_is_read_when_the_vendor_sends_one():
    class _Headers:
        def get(self, name):
            return "12" if name == "retry-after" else None

    exc = _status_error(429)
    exc.response = type("R", (), {"headers": _Headers()})()
    assert retry_after_seconds(exc) == 12.0
    assert retry_after_seconds(_status_error(429)) is None
    assert retry_after_seconds(RuntimeError("no headers here")) is None


def test_os_permission_error_is_not_a_model_access_error():
    """An unreadable FILE is not a billing problem.

    Every OS PermissionError stringifies as "[Errno 13] Permission denied: <path>". The
    marker list used to contain "permission denied" with a space, so any such error was
    reported as "your account doesn't have access to <model>", sending debugging after a
    provider outage that never happened. Unrecognized errors must return None so the
    caller surfaces the raw message.
    """
    exc = PermissionError(13, "Permission denied", "/src/.coworker/skills")
    assert friendly_model_error("openrouter:moonshotai/kimi-k3", exc) is None

    # The genuine provider marker (Anthropic's underscored error type) still translates.
    real = RuntimeError("Error code: 403 - {'type': 'permission_error', 'message': '...'}")
    msg = friendly_model_error("anthropic:claude-fable-5", real)
    assert msg and "doesn't have access to anthropic:claude-fable-5" in msg


# -- friendly authentication errors ------------------------------------------------------
def test_qwen_auth_error_mentions_endpoint_mismatch():
    # DashScope's 401 InvalidApiKey — the exact shape the OpenAI SDK surfaces when a
    # China-portal key hits the international endpoint (or vice versa).
    exc = RuntimeError(
        "Error code: 401 - {'code': 'InvalidApiKey', 'message': 'Invalid API-key "
        "provided.'}"
    )
    msg = friendly_model_error("qwen:qwen3-max", exc)
    assert msg is not None
    assert "qwen3-max" in msg
    assert "dashscope.aliyuncs.com" in msg
    assert "dashscope-intl.aliyuncs.com" in msg
    assert "endpoint" in msg.lower()


def test_qwen_auth_error_works_with_bare_model_name():
    # A bare "qwen3-max" (no provider prefix) should still be recognized as Qwen.
    exc = RuntimeError(
        "Error code: 401 - {'code': 'InvalidApiKey', 'message': 'Invalid API-key "
        "provided.'}"
    )
    msg = friendly_model_error("qwen3-max", exc)
    assert msg is not None
    assert "qwen3-max" in msg


def test_generic_auth_error_for_non_qwen_provider():
    # DeepSeek uses "invalid_api_key" — should get the generic key-check message,
    # not the Qwen-specific endpoint guidance.
    exc = RuntimeError(
        "Error code: 401 - {'error': {'code': 'invalid_api_key', 'message': "
        "'Incorrect API key provided.'}}"
    )
    msg = friendly_model_error("deepseek:deepseek-v4-pro", exc)
    assert msg is not None
    assert "deepseek-v4-pro" in msg
    assert "Settings" in msg
    # Must NOT mention DashScope endpoints for a non-Qwen provider
    assert "dashscope" not in msg.lower()


def test_permission_error_is_not_treated_as_auth_failure():
    # A 403 permission_error is about model access, not key validity — it must be
    # caught by _NO_ACCESS, not by the auth-failure path.
    exc = RuntimeError(
        "Error code: 403 - {'error': {'type': 'permission_error', 'message': "
        "'You do not have access to this model.'}}"
    )
    msg = friendly_model_error("qwen:qwen3-max", exc)
    assert msg is not None
    assert "doesn't have access" in msg
    assert "endpoint" not in msg.lower()


def test_unrelated_401_passes_through_raw():
    # A 401 that doesn't carry an invalid-key marker should NOT be dressed up.
    assert (
        friendly_model_error(
            "qwen:qwen3-max",
            RuntimeError("Error code: 401 - token expired, refresh required"),
        )
        is None
    )


def test_gateway_models_keep_the_vendors_raw_auth_error():
    # Nobody enters a key for the company gateway, so "check the key in Settings ▸
    # Models" would point at a field that does not exist. A vendor 401 relayed by the
    # gateway is the gateway's own stored key (an administrator matter): the raw text,
    # which names the vendor, stays — and `is_transient_model_error` still says
    # permanent, so the engine does not burn retries on it.
    exc = RuntimeError(
        "Error code: 401 - {'error': {'code': 'invalid_api_key', 'message': "
        "'Incorrect API key provided.'}}"
    )
    assert friendly_model_error("aigw:deepseek/deepseek-v4-pro", exc) is None
    assert is_transient_model_error(exc) is False
