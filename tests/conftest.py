"""Shared pytest fixtures.

`fake_slack` boots the in-process FakeSlack harness on an ephemeral port and points the Slack
adapter at it via `SLACK_API_URL`, so the real `SlackAdapter` / `slack_bolt` stack runs
end-to-end with no network, tokens, or the Slack app console. See
`coworker.testing.fake_slack` and `platform/docs/FAKE-SLACK-SPEC.md`.
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from coworker.server.manager import SessionManager
from coworker.testing.fake_slack import FakeSlack


@pytest.fixture(autouse=True)
def _no_live_model_catalog(monkeypatch):
    """The live model-catalog feature (providers/catalog.py, manager._fetch_model_catalog)
    fetches a provider's real model list over the network. Without this, every test that
    configures a catalog-supported provider (set_provider, get_providers' background kick,
    verify_provider's catalog-pull-on-Test) would reach out to the real vendor API — so
    EVERY test gets an offline stub, same reasoning as `_isolated_state_dir` below. Tests
    that specifically exercise catalog fetching (tests/test_model_catalog.py) override this
    per-test with their own monkeypatch of `list_provider_models`/`httpx`."""
    monkeypatch.setattr(
        SessionManager,
        "_fetch_model_catalog",
        lambda self, name, fields=None, refresh=False: {
            "ok": False,
            "error": "offline (test)",
        },
    )


class _HttpxShim:
    """Stands in for the shared probe client (providers/probe_http.py) in every test: it
    forwards to the module-level `httpx.get` / `httpx.post`, looked up at call time, so the
    many fixtures that stub those two functions keep intercepting the model-server and
    model-list probes. A test of the shared client itself installs its own with
    `monkeypatch.setattr(probe_http, "_client", ...)`."""

    def get(self, url, **kwargs):
        import httpx

        return httpx.get(url, **kwargs)

    def post(self, url, **kwargs):
        import httpx

        return httpx.post(url, **kwargs)


@pytest.fixture(autouse=True)
def _probe_client_forwards_to_httpx(monkeypatch):
    from coworker.providers import probe_http

    monkeypatch.setattr(probe_http, "_client", _HttpxShim())


@pytest.fixture(autouse=True)
def _forget_refused_params():
    """The Responses provider remembers which params each model refused (process-wide,
    `openai_responses._REFUSED_PARAMS`) so later calls skip the 400 round trip. Tests
    that queue an "Unsupported parameter" error would otherwise teach every later test
    using the same model id to pre-drop that param."""
    from coworker.providers import openai_responses

    openai_responses._REFUSED_PARAMS.clear()
    openai_responses._EFFORT_SWAPS.clear()
    yield
    openai_responses._REFUSED_PARAMS.clear()
    openai_responses._EFFORT_SWAPS.clear()


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path, monkeypatch):
    """EVERY test gets an isolated SecretStore/state dir. Without this, any test that builds
    a SessionManager reads the developer's real machine-global state — including their cloud
    sign-in, which made test session creation emit REAL telemetry to prod (found 2026-07-03
    as burst noise in the ocw-connect-telemetry-events table)."""
    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "coworker-state"))
    # Universal scratch provisions a per-session dir for EVERY session — without this,
    # tests would mkdir under the developer's real ~/OpenWorker.
    monkeypatch.setenv("COWORKER_SCRATCH_BASE", str(tmp_path / "coworker-scratch"))
    # External skill sources (~/.agents/skills, ~/.claude/skills…) hang off this home, so
    # no test ever reads — or upgrades into — the developer's real agent folders.
    monkeypatch.setenv("COWORKER_SKILL_HOME", str(tmp_path / "skill-home"))
    # Skill update checks read a GitHub token from the env; tests run token-less.
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("COWORKER_API_TOKEN", raising=False)


@pytest_asyncio.fixture
async def fake_slack(monkeypatch):
    """A running FakeSlack control object; `SLACK_API_URL` is set to it for the test's duration."""
    # slack_sdk's Socket Mode client (coworker/connectors/adapters.py's SlackAdapter, via
    # slack_bolt's AsyncSocketModeHandler) reads HTTP_PROXY/HTTPS_PROXY unconditionally —
    # unlike aiohttp/httpx it does NOT consult NO_PROXY (see
    # slack_sdk.proxy_env_variable_loader.load_http_proxy_from_env). On a dev machine with a
    # system/VPN proxy set (common; not present in CI), that routes the websocket handshake
    # to the fake's loopback port through the real proxy, which can't reach it — the
    # handshake then fails or hangs until the test's own timeout. Clear proxy env vars for
    # the fixture's duration so the fake is reachable regardless of the host's proxy config.
    for var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(var, raising=False)
    fake = FakeSlack()
    await fake.start()
    monkeypatch.setenv("SLACK_API_URL", fake.api_url)
    try:
        yield fake
    finally:
        await fake.stop()
