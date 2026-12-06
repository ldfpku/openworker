"""Observability P1: no credential reaches recordings.db, whichever way a provider sends it.

The company gateway (`aigw`) sends `cf-access-token` (or an OAuth `Authorization: Bearer`);
the vendor SDKs send `Authorization`, `x-api-key` or `x-goog-api-key`; some clients carry a key
in the query string. None of them may appear in the stored exchange, in the step, or in the
database file itself.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from coworker.observability import Recorder, RecordingStore, capture
from coworker.observability.engine_hooks import TurnRecording
from coworker.observability.provider_view import RecordingProvider
from coworker.providers import openai_provider

_REPLY = {
    "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "m-1",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
}

SECRETS = [
    "sk-live-AAAA1111", "cf-access-SECRET-2222", "bearer-SECRET-3333", "goog-SECRET-4444",
    "cookie-SECRET-5555", "query-SECRET-6666", "gw-SECRET-7777",
]


class _Handler(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("content-length") or 0)
        self.rfile.read(n)
        _Handler.seen.append(dict(self.headers))
        data = json.dumps(_REPLY).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("set-cookie", "session=cookie-SECRET-5555")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()


def _call(base_url: str, tmp_path=None):
    store = RecordingStore(tmp_path / "recordings.db") if tmp_path is not None else None
    rec = Recorder(store=store) if store is not None else Recorder()
    sink = TurnRecording(rec, lambda: "sess_s")
    inner = openai_provider.OpenAIProvider(
        api_key="sk-live-AAAA1111",
        base_url=base_url + "?key=query-SECRET-6666",
        default_headers={
            "cf-access-token": "cf-access-SECRET-2222",
            "Authorization": "Bearer bearer-SECRET-3333",
            "x-goog-api-key": "goog-SECRET-4444",
            "Cookie": "session=cookie-SECRET-5555",
            "X-Gateway-Key": "gw-SECRET-7777",
            "cf-aig-metadata": '{"app":"openworker"}',
        },
    )
    view = RecordingProvider(inner).tagged(purpose="main", sink=sink)
    view.complete(model="m", messages=[{"role": "user", "content": "hi"}])
    return rec, store


def test_no_credential_is_stored_for_a_gateway_style_call(server):
    rec, _ = _call(server)
    # The server really did receive them (the test would prove nothing otherwise).
    sent = {k.lower(): v for k, v in _Handler.seen[-1].items()}
    assert sent.get("cf-access-token") == "cf-access-SECRET-2222"

    [step] = rec.as_dict()["steps"]
    stored = json.dumps(step)
    for secret in SECRETS:
        assert secret not in stored, secret
    [exchange] = step["content"]["exchange"]
    names = {k.lower() for k in exchange["request"]["headers"]}
    assert not names & {"authorization", "cf-access-token", "x-goog-api-key", "cookie", "x-gateway-key"}
    assert "set-cookie" not in {k.lower() for k in exchange["response"]["headers"]}
    # The harmless gateway metadata is kept: it is what makes a gateway call recognisable.
    assert "cf-aig-metadata" in names
    # The query-string key is blanked, the rest of the URL is intact.
    assert "query-SECRET-6666" not in exchange["request"]["url"]
    assert "?key=REDACTED" in exchange["request"]["url"]


def test_no_credential_is_in_the_database_file(server, tmp_path):
    rec, store = _call(server, tmp_path)
    store.close()  # drains the writer thread
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("recordings.db*"))
    assert raw  # something was written
    for secret in SECRETS:
        assert secret.encode() not in raw, secret


def test_public_url_only_touches_secret_parameters():
    assert capture._public_url("http://h/p") == "http://h/p"
    assert capture._public_url("http://h/p?a=1&b=2") == "http://h/p?a=1&b=2"
    assert capture._public_url("http://h/p?api_key=x&n=3") == "http://h/p?api_key=REDACTED&n=3"
    assert capture._public_url("http://h/p?access_token=x") == "http://h/p?access_token=REDACTED"
