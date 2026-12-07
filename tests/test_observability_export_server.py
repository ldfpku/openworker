"""OB-6 through the real server: the settings, status and test endpoints, the managed state,
a rating saying where it went, Record steps off, and Off meaning no exporter and no
connection at all (phase-2 design §10.3, §10.6 to §10.8)."""

from __future__ import annotations

import json
import threading

from fastapi.testclient import TestClient

from coworker.observability import export as ex
from coworker.providers import AssistantTurn, ModelCapabilities, ProviderClient
from coworker.providers.base import TokenUsage
from coworker.server import SessionManager, create_app


class _Scripted(ProviderClient):
    def complete(self, *, model, messages, tools=None, **settings):
        if str(messages[0].get("content") or "").startswith("You title"):
            return AssistantTurn(text="Notes", usage=TokenUsage(input=40, output=2))
        return AssistantTurn(text="Done.", finish_reason="stop", usage=TokenUsage(input=20, output=5))

    def capabilities(self, model):
        return ModelCapabilities()


def _turn(client, sid: str, text: str = "hello") -> None:
    with client.websocket_connect(f"/ws/session/{sid}") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "user_message", "text": text})
        while ws.receive_json()["type"] != "turn_done":
            pass


def _app(tmp_path, monkeypatch, posts: list):
    def post(url, body, headers, timeout):
        posts.append(url)
        return 200, ""

    # Every send the exporter or the test button could make goes through `post`; with Off it
    # must never be called.
    manager = SessionManager(workspace=tmp_path, provider=_Scripted())
    manager.observability.post = post
    return manager, TestClient(create_app(manager))


def test_off_creates_no_exporter_and_sends_nothing(tmp_path, monkeypatch):
    import socket

    def _no_dns(*a, **k):
        raise AssertionError("Off must not look up any address")

    posts: list = []
    manager, client = _app(tmp_path, monkeypatch, posts)
    monkeypatch.setattr(socket, "getaddrinfo", _no_dns)
    _turn(client, "s1")
    assert client.get("/v1/sessions/s1/turns").json()["turns"]  # recording works
    assert manager.observability.exporter is None
    assert not any(t.name == "observability-export" for t in threading.enumerate())
    assert client.get("/v1/observability/status").json()["state"] == "off"
    test = client.post("/v1/observability/test").json()
    assert test["ok"] is False and posts == []


def test_settings_endpoints_are_write_only_for_keys(tmp_path, monkeypatch):
    posts: list = []
    manager, client = _app(tmp_path, monkeypatch, posts)
    got = client.get("/v1/observability/settings").json()
    assert got == {"record": True, "retention_days": 30, "destination": {"kind": "off"},
                   "include": {"messages": False, "tool_io": False, "context": False, "names": False},
                   "secrets": {}, "managed": None, "notice": None}
    r = client.put("/v1/observability/settings", json={
        "destination": {"kind": "otlp", "url": "http://127.0.0.1:9/v1/traces", "header_names": ["x-honeycomb-team"]},
        "secrets": {"headers": {"x-honeycomb-team": "PLANT-header-value"}}, "retention_days": 7})
    assert r.status_code == 200
    body = r.json()
    assert body["secrets"] == {"headers": {"x-honeycomb-team": "••••••••"}}
    for answer in (body, client.get("/v1/observability/settings").json(), client.get("/v1/observability/status").json()):
        assert "PLANT" not in json.dumps(answer)
    state = manager.secrets.path.parent
    assert "PLANT" not in (state / ex.SETTINGS_FILE).read_text(encoding="utf-8")
    assert manager.secrets.get(ex.PROFILE)["user"]["headers"] == {"x-honeycomb-team": "PLANT-header-value"}
    assert manager.recordings_store.retention_days == 7
    assert manager.observability.exporter is not None
    # A turn after the change is sent; the status counts it.
    _turn(client, "s2")
    manager.observability.exporter.flush_once()
    status = client.get("/v1/observability/status").json()
    assert status["state"] == "sending" and status["sent"] > 0 and status["last_sent_at"]
    assert set(status) >= {"state", "last_sent_at", "sent", "failed", "dropped", "last_error"}
    assert posts and all(u == "http://127.0.0.1:9/v1/traces" for u in posts)
    manager.observability.close()


def test_a_company_policy_makes_the_page_read_only(tmp_path, monkeypatch):
    posts: list = []
    manager, client = _app(tmp_path, monkeypatch, posts)
    policy = {"org_id": "org_1", "org_name": "Acme Corp", "version": 2, "observability_export": {
        "enabled": True, "name": "Security team default", "set_at": "2026-10-12",
        "destination": {"kind": "langfuse", "host": "https://langfuse.acme.internal",
                        "public_key": "pk-lf-PLANT-0001", "secret_key": "sk-lf-PLANT"},
        "include": {"messages": True}}}
    # This app has no policy source of its own: the default is "no policy".
    assert manager.load_org_policy() is None
    assert client.get("/v1/observability/settings").json()["managed"] is None
    manager.apply_org_policy(policy)
    got = client.get("/v1/observability/settings").json()
    assert got["managed"]["by"] == "Acme Corp" and got["destination"]["host"] == "https://langfuse.acme.internal"
    assert "PLANT" not in json.dumps(got)
    assert manager.secrets.get(ex.PROFILE)["policy"]["public_key"] == "pk-lf-PLANT-0001"
    r = client.put("/v1/observability/settings", json={"include": {"tool_io": True}})
    assert r.status_code == 409 and r.json()["error"] == "Managed by Acme Corp"
    # The policy going away hands the page back and removes the keys it stored.
    manager.apply_org_policy(None)
    assert client.get("/v1/observability/settings").json()["managed"] is None
    assert "policy" not in (manager.secrets.get(ex.PROFILE) or {})
    manager.observability.close()


def test_a_rating_says_where_it_went(tmp_path, monkeypatch):
    posts: list = []
    manager, client = _app(tmp_path, monkeypatch, posts)
    _turn(client, "r1")
    turn = client.get("/v1/sessions/r1/turns").json()["turns"][0]["turn_id"]
    where = client.get(f"/v1/sessions/r1/turns/{turn}/feedback").json()["where"]
    assert where["local"] is True and where["export"] is None
    client.put("/v1/observability/settings", json={
        "destination": {"kind": "langfuse", "host": "http://127.0.0.1:9"},
        "secrets": {"public_key": "pk-lf-1", "secret_key": "sk-lf-1"}, "include": {"messages": True}})
    r = client.put(f"/v1/sessions/r1/turns/{turn}/feedback", json={"rating": "down", "reasons": ["other"], "note": "no"})
    assert r.json()["where"] == {"local": True, "export": "langfuse", "managed": False, "by": None, "with_note": True}
    manager.observability.close()


def test_record_steps_off_records_nothing_for_new_sessions(tmp_path, monkeypatch):
    manager, client = _app(tmp_path, monkeypatch, [])
    assert client.put("/v1/observability/settings", json={"record": False}).status_code == 200
    _turn(client, "quiet")
    assert client.get("/v1/sessions/quiet/turns").json()["turns"] == []
    assert client.get("/v1/observability/settings").json()["record"] is False


def test_today_is_the_viewers_day(tmp_path, monkeypatch):
    manager, _ = _app(tmp_path, monkeypatch, [])
    obs = manager.observability
    seen = []
    monkeypatch.setattr(obs.store, "outside_calls", lambda since_ms: seen.append(since_ms) or {"calls": 0, "tokens": 0})
    obs.status(day_start_ms=1_700_000_000_000)
    obs.status()  # no viewer's day: this machine's midnight
    obs.status(day_start_ms=-5)  # nonsense: the same
    assert seen[0] == 1_700_000_000_000
    assert seen[1] == seen[2] != seen[0]
