"""Turn-level timings & pure decode tok/s rollup in TurnEngine + StreamStopwatch."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from coworker.engine import ApprovalOutcome, PermissionRequest, TurnEngine
from coworker.events import EventType
from coworker.permissions import PermissionEngine
from coworker.providers import (
    AssistantTurn,
    ModelCapabilities,
    ProviderClient,
    RoundTimings,
    StreamChunk,
    StreamStopwatch,
    ToolCall,
)
from coworker.providers.base import TokenUsage
from coworker.tools.registry import ToolRegistry


class _FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _TimedProvider(ProviderClient):
    def __init__(self, rounds: list[tuple[float, AssistantTurn]], clock: _FakeClock) -> None:
        self._rounds = list(rounds)
        self._clock = clock
        self.seen_messages: list[list[dict]] = []

    def capabilities(self, model: str) -> ModelCapabilities:
        return ModelCapabilities(streaming=True)

    def stream(self, *, model, messages, tools=None, **settings):
        self.seen_messages.append([dict(m) for m in messages])
        round_s, turn = self._rounds.pop(0)
        self._clock.advance(round_s)
        if turn.reasoning:
            yield StreamChunk(reasoning_delta=turn.reasoning)
        if turn.text:
            yield StreamChunk(text_delta=turn.text)
        yield StreamChunk(turn=turn)

    def complete(self, *, model, messages, tools=None, **settings):  # pragma: no cover
        raise AssertionError("stream() should be used")


def test_stream_stopwatch_splits_ttft_decode_and_thinking():
    clock = _FakeClock(10.0)
    watch = StreamStopwatch(clock=clock)
    clock.advance(0.6)  # 600ms TTFT
    watch.on_reasoning()
    clock.advance(1.4)  # 1.4s thinking so far
    watch.on_reasoning()
    clock.advance(0.5)  # transition into answer output at +1.9s from first reasoning
    watch.on_output()
    clock.advance(2.1)  # 2.1s more output -> total decode = 1.4 + 0.5 + 2.1 = 4.0s
    timings = watch.finish()

    assert timings is not None
    assert timings.ttft_ms == 600
    assert timings.thinking_ms == 1900
    assert timings.decode_ms == 4000


async def test_multi_step_turn_aggregates_decode_speed_and_excludes_approval_wait(
    tmp_path: Path,
):
    clock = _FakeClock(50.0)
    round1 = AssistantTurn(
        text=None,
        tool_calls=[ToolCall(id="tc1", name="slow_write", arguments={"path": "a.html"})],
        finish_reason="tool_calls",
        usage=TokenUsage(input=1000, output=400, cache_read=500),
        timings=RoundTimings(ttft_ms=800, decode_ms=8000, thinking_ms=None),
    )
    round2 = AssistantTurn(
        text="Done!",
        reasoning="Checking syntax.",
        tool_calls=[],
        finish_reason="stop",
        usage=TokenUsage(input=300, output=100, cache_read=1200),
        timings=RoundTimings(ttft_ms=400, decode_ms=2000, thinking_ms=900),
    )

    provider = _TimedProvider([(8.8, round1), (2.4, round2)], clock=clock)
    reg = ToolRegistry()

    def slow_write(path: str) -> str:
        """Write a file."""
        clock.advance(1.5)  # 1.5s actual tool execution
        return f"wrote {path}"

    reg.register(
        slow_write,
        metadata=SimpleNamespace(risk_level="high", requires_approval=True),
    )

    async def _approve(_req: PermissionRequest):
        # Simulate user taking 120 seconds to click Allow — must NOT inflate elapsed_ms!
        clock.advance(120.0)
        return ApprovalOutcome.ONCE

    engine = TurnEngine(
        provider=provider,
        model="custom:qwen4",
        registry=reg,
        permissions=PermissionEngine(workspace_root=tmp_path),
        approver=_approve,
    )
    engine.clock = clock

    events = [ev async for ev in engine.run("build game")]
    assert EventType.PERMISSION_REQUIRED in [ev.type for ev in events]
    final_ev = [ev for ev in events if ev.type == EventType.ASSISTANT_MESSAGE][-1]
    timings = final_ev.data["timings"]

    # Active execution: 8.8s + 2.4s LLM (11200ms) + 1.5s tool (1500ms) = 12700ms (120s human wait excluded!)
    assert timings["llm_ms"] == 11200
    assert timings["tool_ms"] == 1500
    assert timings["elapsed_ms"] == 12700
    assert timings["ttft_ms"] == 800
    assert timings["thinking_ms"] == 900
    # Pure decode speed: (400 + 100) tokens / ((8000 + 2000) / 1000s) = 500 / 10s = 50.0 tok/s
    assert timings["decode_ms"] == 10000
    assert timings["tok_per_s"] == 50.0
    assert timings["turn_usage"] == {
        "input": 1300,
        "output": 500,
        "cache_read": 1700,
        "cache_write": 0,
    }
    # Persisted on canonical message, but stripped before outbound provider calls:
    assert engine.messages[-1]["timings"] == timings
    outbound = engine._outbound_messages()
    assert all("timings" not in m for m in outbound)
