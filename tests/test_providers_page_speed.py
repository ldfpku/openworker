"""Upstream OPE-229 / OPE-250: Models & Keys waited seconds on a local model server that is
not running. On Windows a refused loopback connection takes about 2 s, `localhost` tries two
addresses, and `httpx.get()` builds a client per call (about 2 s more, for the certificate
store a plain http request never uses). Now every probe shares one client, the loopback
connect wait is short, and a saved profile with the old default is migrated once."""

from __future__ import annotations

import httpx

from coworker.providers import probe_http
from coworker.server import SessionManager


def _manager(tmp_path, monkeypatch) -> SessionManager:
    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    return SessionManager(workspace=tmp_path)


def test_probe_timeout_is_short_on_loopback_only():
    assert probe_http.probe_timeout("http://127.0.0.1:11434/api/tags", 4.0).connect == 0.3
    assert probe_http.probe_timeout("http://localhost:11434/api/tags", 4.0).connect == 0.3
    assert probe_http.probe_timeout("http://[::1]:11434/api/tags", 4.0).connect == 0.3
    assert probe_http.probe_timeout("http://127.0.0.1:11434", 4.0).read == 4.0
    elsewhere = probe_http.probe_timeout("http://gpu-box.lan:11434/api/tags", 4.0)
    assert elsewhere.connect == 4.0 and elsewhere.read == 4.0


def test_ollama_probes_go_through_the_one_shared_client(tmp_path, monkeypatch):
    """A probe that built its own client (`httpx.get` does) would fail this test."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:8b"}]})
        return httpx.Response(404)

    def own_client(*_a, **_k):
        raise AssertionError("a probe built its own HTTP client")

    manager = _manager(tmp_path, monkeypatch)
    monkeypatch.setattr(httpx, "get", own_client)
    monkeypatch.setattr(httpx, "post", own_client)
    monkeypatch.setattr(
        probe_http, "_client", httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert manager._ollama_alive() is True
    assert manager._ollama_models() == ["ollama:qwen3:8b"]
    assert asked.count("/api/tags") == 2


def test_a_server_that_does_not_answer_is_not_asked_for_its_models(tmp_path, monkeypatch):
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(503)

    manager = _manager(tmp_path, monkeypatch)
    monkeypatch.setattr(
        probe_http, "_client", httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert manager._ollama_models() == []
    assert asked == ["/api/tags"]  # the liveness probe only; no second ask for the list


def test_model_list_fetches_use_the_shared_client(monkeypatch):
    """The gateway's list (and every other provider's) is fetched through the shared client
    too, not a per-call `httpx.get`."""
    from coworker.providers.registry import _catalog_request

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": []})

    def own_client(*_a, **_k):
        raise AssertionError("a model-list fetch built its own HTTP client")

    monkeypatch.setattr(httpx, "get", own_client)
    monkeypatch.setattr(
        probe_http, "_client", httpx.Client(transport=httpx.MockTransport(handler))
    )
    resp, err = _catalog_request(
        "openai",
        key="sk-test",
        base_url="https://models.example/v1",
        fields=None,
        timeout=5.0,
    )
    assert err is None and resp.status_code == 200
    assert seen == ["https://models.example/v1/models"]


def test_an_ollama_profile_saved_as_the_old_default_becomes_127_0_0_1(tmp_path, monkeypatch):
    """The Settings form saved the prefilled default, so older profiles carry
    `http://localhost:11434` without anyone having typed it. That exact value (a trailing
    slash or `/v1` allowed) becomes the current default once; any other address stays as
    typed."""
    from coworker.secrets import SecretStore

    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    store = SecretStore()

    def after(saved: str) -> str:
        store.put("provider:ollama", {"base_url": saved, "note": "kept"})
        manager = SessionManager(workspace=tmp_path)
        got = manager.secrets.get("provider:ollama")
        assert got["note"] == "kept"  # the rest of the profile is untouched
        return got["base_url"]

    assert after("http://localhost:11434") == "http://127.0.0.1:11434"
    assert after("http://localhost:11434/") == "http://127.0.0.1:11434"
    assert after("http://LOCALHOST:11434/v1") == "http://127.0.0.1:11434/v1"
    # Addresses someone chose are used as typed.
    assert after("http://localhost:11435") == "http://localhost:11435"
    assert after("http://localhost:11434/ollama") == "http://localhost:11434/ollama"
    assert after("http://gpu-box.lan:11434") == "http://gpu-box.lan:11434"
    # No profile at all: nothing is written.
    store.delete("provider:ollama")
    manager = SessionManager(workspace=tmp_path)
    assert manager.secrets.get("provider:ollama") is None
