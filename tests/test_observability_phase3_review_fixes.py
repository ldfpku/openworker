"""Phase 3 code review before merging (4 Nov), one test per fix: the rating export keeps moving
past 100 (P3B-2), the same approval asked twice points at the repeat in both views (P3B-4), a
team's numbers are read once and kept until something changes (P3B-5), a ledger error keeps the
recorded steps (P3B-6), and a resumed automation turn is the run's (P3B-7). P3B-3 (the offline
machine's cached Usage answer) is in test_remote_home.py."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

from coworker.observability import RecordingStore, rollups, scopes, signals, usage_api
from coworker.server.manager import SessionManager
from coworker.sessions import SessionRecord

# A turn an hour old, not from 1970: a store with the background writer sweeps on its first tick, and
# a 1970 turn is past the 30 days, so it could vanish between the write and the read.
RECENT = int(time.time() * 1000) - 3_600_000


def _turn(tid, sid, seq, at, *, automation=None, status="completed"):
    t = {"turn_id": tid, "session_id": sid, "seq": seq, "kind": "run", "trigger": "user", "started_at": at,
         "duration_ms": 1000, "status": status, "incomplete": False, "approval_mode": "interactive",
         "attended": True, "reviewer": None, "stamp": {"machine": {"kind": "this_machine", "id": None}},
         "first_message_id": None, "last_message_id": None, "schema_version": 1, "wake": {"reason": "user"}}
    if automation:
        t["automation"] = automation
    return t


def _step(tid, sid, n, at, *, kind="model", name="model", call_id=None, attrs=None):
    return {"step_id": f"{tid}-s{n}", "turn_id": tid, "session_id": sid, "parent_step_id": None, "seq": n,
            "kind": kind, "name": name, "started_at": at, "duration_ms": 100, "status": "ok",
            "call_id": call_id, "call_index": None, "message_id": None, "shadow": False, "after_turn": False,
            "attrs": attrs if attrs is not None else
            {"purpose": "main", "model": "model-x",
             "usage": {"reported": True, "input_fresh": 10, "cache_read": 0, "cache_write": 0, "output": 1}},
            "content": {}}


def _write(store, turns, steps):
    for t in turns:
        store.write_turn(t)
    for s in steps:
        store.write_step(s)
    store.flush()


# -- P3B-2 ----------------------------------------------------------------------------------------


# -- P3B-4 ----------------------------------------------------------------------------------------
def _approval(store, tid, sid, seq, at, call_id, args_hash, outcome):
    """A turn with one tool step and its approval card (wait step)."""
    _write(store, [_turn(tid, sid, seq, at)], [
        _step(tid, sid, 1, at, kind="tool", name="run_shell", call_id=call_id, attrs={"args_hash": args_hash}),
        _step(tid, sid, 2, at + 1, kind="wait", name="approval",
              attrs={"kind": "approval", "for_call_id": call_id, "outcome": outcome}),
    ])




# -- P3B-6 ----------------------------------------------------------------------------------------
def test_a_ledger_error_keeps_the_recorded_steps(tmp_path, monkeypatch):
    store = RecordingStore(tmp_path / "recordings.db", background=False)
    real = rollups.ledger_rows

    def ledger_rows(turn, *args, **kwargs):
        if turn["turn_id"] == "BAD":
            raise RuntimeError("ledger bug")
        return real(turn, *args, **kwargs)

    monkeypatch.setattr(rollups, "ledger_rows", ledger_rows)
    good, bad = _turn("GOOD", "s1", 1, 1_000), _turn("BAD", "s2", 1, 1_000)
    for t in (good, bad):
        store.write_turn(t)
        store.write_step(_step(t["turn_id"], t["session_id"], 1, 1_000))
        store.write_issues(t["turn_id"], {"signals_version": signals.version(), "warn": 0, "info": 0,
                                          "issues": [], "fine": []}, seen=True)
    store.flush()  # one batch with both turns: the ledger error must not throw it away
    for sid, tid in (("s1", "GOOD"), ("s2", "BAD")):
        rec = store.load_recording(sid)
        assert [t["turn_id"] for t in rec["turns"]] == [tid]
        assert [s["step_id"] for s in rec["steps"]] == [f"{tid}-s1"]
    # the other turn's ledger rows were still worked out
    assert [t["turn_id"] for t in store.usage_turns(0, 2**62)] == ["GOOD"]
    store.close()


# -- P3B-5 ----------------------------------------------------------------------------------------


# -- P3B-7 ----------------------------------------------------------------------------------------
class _Resumable:
    def __init__(self):
        self.kwargs = None

    async def resume(self, **kwargs):
        self.kwargs = kwargs
        if False:
            yield None


def _resume(manager, session_id):
    engine = _Resumable()
    manager.get_engine = lambda sid, *a, **k: engine
    manager.save = lambda *a, **k: None
    asyncio.run(manager._durable_resume(SimpleNamespace(id=None, session_id=session_id, tool_call_id="c1",
                                                        resolved_by="")))
    return engine.kwargs


def test_a_resumed_automation_turn_is_tagged_with_its_run(tmp_path, monkeypatch):
    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    manager = SessionManager(workspace=tmp_path / "repo", data_dir=tmp_path / "data")
    store = manager.recordings_store
    run = {"task_id": "task-1", "run_id": "run-1", "trigger": "schedule"}
    # the run's own turn stopped at an approval; the app restarted; the card is answered
    _write(store, [_turn("R1", "__run__run-1", 1, RECENT + 1_000, automation=run, status="unknown")],
           [_step("R1", "__run__run-1", 1, RECENT + 1_000)])
    got = _resume(manager, "__run__run-1")
    assert got["automation"] == run and got["wake"]["reason"] == "answer"
    # a follow-up typed into the run's session later is not the run's, nor is its resume (TD3-23)
    _write(store, [_turn("R2", "__run__run-1", 2, RECENT + 9_000, status="unknown")], [_step("R2", "__run__run-1", 1, RECENT + 9_000)])
    assert _resume(manager, "__run__run-1")["automation"] is None
    # an ordinary session's resume carries none
    _write(store, [_turn("S1", "plain", 1, RECENT + 1_000, automation=run)], [_step("S1", "plain", 1, RECENT + 1_000)])
    assert _resume(manager, "plain")["automation"] is None
