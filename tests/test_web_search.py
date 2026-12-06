"""Tests for web search — provider abstraction, the tool, and config resolution.

No network: a FakeProvider is injected; third-party key handling and the REST config path
are exercised without hitting DuckDuckGo/Tavily/Brave.
"""

from __future__ import annotations

import pytest

from coworker.secrets import SecretStore
from coworker.web import (
    SearchResult,
    build_provider,
    make_web_search_tool,
    provider_names,
)
from coworker.web.providers import (
    BraveProvider,
    DuckDuckGoProvider,
    TavilyProvider,
    WebSearchProvider,
)


class FakeProvider(WebSearchProvider):
    name = "fake"

    def __init__(self):
        self.calls = []

    def search(self, query, max_results=5):
        self.calls.append((query, max_results))
        return [
            SearchResult(title=f"r{i}", url=f"https://x/{i}", snippet="s")
            for i in range(max_results)
        ]


def test_tool_returns_results():
    fake = FakeProvider()
    tool = make_web_search_tool(provider=fake)
    out = tool(query="anthropic", max_results=3)
    assert out["provider"] == "fake"
    assert [r["title"] for r in out["results"]] == ["r0", "r1", "r2"]
    assert fake.calls == [("anthropic", 3)]
    # metadata + schema for the registry
    assert tool.__aisuite_tool_metadata__.category == "web"
    assert tool.__coworker_schema__["function"]["name"] == "web_search"


def test_tool_clamps_max_results():
    fake = FakeProvider()
    make_web_search_tool(provider=fake)(query="q", max_results=99)
    assert fake.calls[0][1] == 10  # clamped to 10
    make_web_search_tool(provider=fake)(query="q", max_results=0)
    assert fake.calls[1][1] == 1  # clamped to >=1


def test_tool_reports_search_errors():
    class Boom(WebSearchProvider):
        name = "boom"

        def search(self, query, max_results=5):
            raise RuntimeError("network down")

    out = make_web_search_tool(provider=Boom())(query="q")
    assert "web search failed" in out["error"] and out["provider"] == "boom"


def test_build_provider_default_is_keyless_duckduckgo():
    assert isinstance(build_provider("duckduckgo"), DuckDuckGoProvider)
    assert isinstance(build_provider("unknown-thing"), DuckDuckGoProvider)  # falls back
    assert "duckduckgo" in provider_names()


def test_build_provider_third_party_requires_key():
    with pytest.raises(ValueError):
        build_provider("tavily")  # no key
    assert isinstance(build_provider("tavily", "tvly-x"), TavilyProvider)
    assert isinstance(build_provider("brave", "brv-x"), BraveProvider)


def test_tool_surfaces_missing_key_error(tmp_path):
    secrets = SecretStore(tmp_path / "secrets.json")
    secrets.put("web_search:default", {"provider": "tavily"})  # no api_key
    out = make_web_search_tool(secrets)(
        query="q"
    )  # resolve_provider raises ValueError → error dict
    assert "needs an API key" in out["error"]


def test_resolve_provider_from_secretstore(tmp_path):
    from coworker.web import resolve_provider

    secrets = SecretStore(tmp_path / "secrets.json")
    secrets.put("web_search:default", {"provider": "tavily", "api_key": "tvly-123"})
    p = resolve_provider(secrets)
    assert p.name == "tavily" and p.api_key == "tvly-123"


def _rest_client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from coworker.server.app import create_app
    from coworker.server.manager import SessionManager

    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    for name in provider_names():
        monkeypatch.delenv(f"{name.upper()}_API_KEY", raising=False)
    manager = SessionManager(data_dir=tmp_path / "data")
    return TestClient(create_app(manager)), manager


def test_web_search_rest_lists_providers_in_registry_order(tmp_path, monkeypatch):
    client, _ = _rest_client(tmp_path, monkeypatch)
    got = client.get("/v1/web-search").json()
    assert got["provider"] == "duckduckgo" and got["fetch_via_provider"] is False
    names = [p["name"] for p in got["providers"]]
    assert names == provider_names() == ["duckduckgo", "tavily", "brave"]
    by = {p["name"]: p for p in got["providers"]}
    assert by["duckduckgo"] == {
        "name": "duckduckgo", "display_name": "DuckDuckGo", "key_mode": "none", "key_url": "",
        "has_key": False, "key_source": None, "key_env": "", "supports_fetch": False,
    }
    assert by["tavily"]["key_mode"] == "required" and by["tavily"]["supports_fetch"] is True
    assert by["brave"]["display_name"] == "Brave Search" and by["brave"]["supports_fetch"] is False


def test_web_search_rest_key_from_environment(tmp_path, monkeypatch):
    client, _ = _rest_client(tmp_path, monkeypatch)
    monkeypatch.setenv("BRAVE_API_KEY", "brv-env")
    row = next(p for p in client.get("/v1/web-search").json()["providers"] if p["name"] == "brave")
    assert row["has_key"] and row["key_source"] == "env" and row["key_env"] == "BRAVE_API_KEY"
    assert "brv-env" not in client.get("/v1/web-search").text
    # With a key in the environment the provider can be chosen.
    assert client.post("/v1/web-search", json={"provider": "brave"}).json()["provider"] == "brave"


def test_web_search_rest_refuses_a_keyless_required_provider(tmp_path, monkeypatch):
    client, _ = _rest_client(tmp_path, monkeypatch)
    resp = client.post("/v1/web-search", json={"provider": "tavily"})
    assert resp.status_code == 400
    assert resp.json()["ok"] is False and "Tavily needs an API key" in resp.json()["error"]
    assert client.get("/v1/web-search").json()["provider"] == "duckduckgo"
    assert client.post("/v1/web-search", json={"provider": "nope"}).status_code == 400
    assert client.post("/v1/web-search", json={}).status_code == 400


def test_web_search_rest_test_and_save_key(tmp_path, monkeypatch):
    """PUT runs one search with the key before storing it; a failure returns the provider's
    error and stores nothing. Each provider keeps its own key."""
    from coworker.web import providers as providers_mod

    searched = []

    class Verify(TavilyProvider):
        def search(self, query, max_results=5):
            searched.append((self.name, self.api_key, query, max_results, self.timeout))
            if self.api_key == "bad":
                raise RuntimeError("401 Unauthorized for key bad")
            return []

    monkeypatch.setitem(providers_mod._PROVIDERS, "tavily", Verify)
    client, manager = _rest_client(tmp_path, monkeypatch)

    resp = client.put("/v1/web-search/keys/tavily", json={"api_key": "bad"})
    assert resp.status_code == 400
    assert resp.json()["error"] == "401 Unauthorized for key ***"  # never the key
    assert client.get("/v1/web-search").json()["providers"][1]["has_key"] is False

    resp = client.put("/v1/web-search/keys/tavily", json={"api_key": "tvly-good"})
    assert resp.status_code == 200 and resp.json()["ok"] is True
    assert searched[-1] == ("tavily", "tvly-good", "openworker", 1, providers_mod._VERIFY_TIMEOUT)
    row = next(p for p in resp.json()["providers"] if p["name"] == "tavily")
    assert row["has_key"] and row["key_source"] == "store"
    assert "tvly-good" not in resp.text
    # The key is stored per provider; the active provider is unchanged until chosen.
    assert manager.secrets.get("web_search:default")["keys"] == {"tavily": "tvly-good"}
    assert resp.json()["provider"] == "duckduckgo"
    assert client.post("/v1/web-search", json={"provider": "tavily"}).json()["provider"] == "tavily"

    # Empty, keyless and unknown providers are refused.
    assert client.put("/v1/web-search/keys/tavily", json={"api_key": " "}).status_code == 400
    assert client.put("/v1/web-search/keys/duckduckgo", json={"api_key": "x"}).status_code == 400
    assert client.put("/v1/web-search/keys/nope", json={"api_key": "x"}).status_code == 400


def test_web_search_rest_switching_keeps_other_keys(tmp_path, monkeypatch):
    from coworker.web import providers as providers_mod

    class Ok(WebSearchProvider):
        name = "stub"
        display_name = "Stub"
        key_mode = "required"
        requires_key = True

        def __init__(self, api_key):
            self.api_key = api_key

        def search(self, query, max_results=5):
            return []

    monkeypatch.setitem(providers_mod._PROVIDERS, "tavily", type("T", (Ok,), {"name": "tavily"}))
    monkeypatch.setitem(providers_mod._PROVIDERS, "brave", type("B", (Ok,), {"name": "brave"}))
    client, manager = _rest_client(tmp_path, monkeypatch)
    assert client.put("/v1/web-search/keys/tavily", json={"api_key": "t-1"}).json()["ok"]
    assert client.put("/v1/web-search/keys/brave", json={"api_key": "b-1"}).json()["ok"]
    assert client.post("/v1/web-search", json={"provider": "tavily"}).json()["ok"]
    assert client.post("/v1/web-search", json={"provider": "brave"}).json()["ok"]
    assert client.post("/v1/web-search", json={"provider": "tavily"}).json()["ok"]
    assert manager.secrets.get("web_search:default")["keys"] == {"tavily": "t-1", "brave": "b-1"}

    # DELETE forgets one key; the other stays. Removing the active provider's only key
    # falls back to the keyless default instead of leaving every search failing.
    got = client.delete("/v1/web-search/keys/brave").json()
    assert got["ok"] and got["provider"] == "tavily"
    assert manager.secrets.get("web_search:default")["keys"] == {"tavily": "t-1"}
    got = client.delete("/v1/web-search/keys/tavily").json()
    assert got["provider"] == "duckduckgo"
    assert manager.secrets.get("web_search:default")["keys"] == {}
    assert client.delete("/v1/web-search/keys/nope").status_code == 400


def test_web_search_rest_fetch_via_provider(tmp_path, monkeypatch):
    client, manager = _rest_client(tmp_path, monkeypatch)
    got = client.post("/v1/web-search/fetch-via-provider", json={"enabled": True}).json()
    assert got["ok"] and got["fetch_via_provider"] is True
    assert manager.secrets.get("web_search:default")["fetch_via_provider"] is True
    assert client.get("/v1/web-search").json()["fetch_via_provider"] is True
    got = client.post("/v1/web-search/fetch-via-provider", json={"enabled": False}).json()
    assert got["fetch_via_provider"] is False


def test_legacy_profile_is_read_as_a_per_provider_key(tmp_path, monkeypatch):
    """The older `{provider, api_key}` profile: resolution still finds the key, and the
    first read through the manager lands the new shape."""
    from coworker.web import resolve_provider
    from coworker.web.tool import load_profile

    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    secrets = SecretStore(tmp_path / "secrets.json")
    secrets.put("web_search:default", {"provider": "tavily", "api_key": "tvly-old"})
    assert load_profile(secrets) == {
        "provider": "tavily", "keys": {"tavily": "tvly-old"}, "fetch_via_provider": False,
    }
    assert resolve_provider(secrets).api_key == "tvly-old"

    from coworker.server.manager import SessionManager

    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    manager = SessionManager(data_dir=tmp_path / "data")
    manager.secrets = secrets
    got = manager.get_web_search()
    assert got["provider"] == "tavily"
    assert next(p for p in got["providers"] if p["name"] == "tavily")["key_source"] == "store"
    assert secrets.get("web_search:default") == {
        "provider": "tavily", "keys": {"tavily": "tvly-old"}, "fetch_via_provider": False,
    }


def test_resolve_provider_uses_the_active_providers_own_key(tmp_path, monkeypatch):
    """Keys are per provider: the active one's stored key, then its environment variable,
    never another provider's key."""
    from coworker.web import resolve_provider

    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    secrets = SecretStore(tmp_path / "secrets.json")
    secrets.put("web_search:default", {"provider": "brave", "keys": {"tavily": "t-1", "brave": "b-1"}})
    assert resolve_provider(secrets).api_key == "b-1"
    secrets.put("web_search:default", {"provider": "tavily", "keys": {"tavily": "t-1", "brave": "b-1"}})
    assert resolve_provider(secrets).api_key == "t-1"
    secrets.put("web_search:default", {"provider": "brave", "keys": {"tavily": "t-1"}})
    with pytest.raises(ValueError):
        resolve_provider(secrets)  # tavily's key is not brave's
    monkeypatch.setenv("BRAVE_API_KEY", "b-env")
    assert resolve_provider(secrets).api_key == "b-env"


def test_engine_registers_web_search(tmp_path):
    from coworker.agent import build_engine
    from coworker.agents import chat_agent

    eng = build_engine(
        agent=chat_agent(),
        provider=_StubProvider(),
        secrets=SecretStore(tmp_path / "s.json"),
    )
    assert "web_search" in eng.registry.names()


class _StubProvider:
    def complete(self, **_kw):
        from coworker.providers import AssistantTurn

        return AssistantTurn()

    def capabilities(self, _model):
        from coworker.providers.base import ModelCapabilities

        return ModelCapabilities()

    def stream(self, **_kw):
        from coworker.providers.base import StreamChunk

        yield StreamChunk(turn=self.complete())
