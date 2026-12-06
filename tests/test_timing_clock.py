"""OPE-245: engine durations use a millisecond-resolution clock on every OS.

On Windows `time.monotonic()` ticks every 15.625 ms (GetTickCount64); `perf_counter()` is
monotonic too and ticks in fractions of a microsecond. The engine's `clock` seam (used for
round, compaction, tool and review timings) must therefore be `perf_counter`."""

from __future__ import annotations

import time

from coworker.engine import TurnEngine
from coworker.permissions import PermissionEngine
from coworker.providers import AssistantTurn, ModelCapabilities, ProviderClient
from coworker.tools import ToolRegistry


class _Provider(ProviderClient):
    def complete(self, *, model, messages, tools=None, **settings):
        return AssistantTurn(text="ok", finish_reason="stop")

    def capabilities(self, model):
        return ModelCapabilities()


def test_engine_clock_is_perf_counter(tmp_path):
    engine = TurnEngine(
        provider=_Provider(),
        registry=ToolRegistry(),
        permissions=PermissionEngine(workspace_root=tmp_path),
        model="gpt-5.5",
    )
    assert engine.clock is time.perf_counter


def test_engine_clock_resolves_milliseconds(tmp_path):
    engine = TurnEngine(
        provider=_Provider(),
        registry=ToolRegistry(),
        permissions=PermissionEngine(workspace_root=tmp_path),
        model="gpt-5.5",
    )
    start = engine.clock()
    end = time.perf_counter() + 0.004
    while time.perf_counter() < end:
        pass
    # A 15.6 ms tick would read this as 0 or ~15.6.
    assert 3.5 <= (engine.clock() - start) * 1000 < 15
