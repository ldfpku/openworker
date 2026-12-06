"""FB-010 — LLM auto-titles.

After a user turn completes, the manager fires ONE fire-and-forget completion on the
session's own provider/model to generate a 4-5 word title, stored in `auto_title` —
never in `title`, so a manual rename always wins. The small-talk sentinel earns exactly
one retry (with both openers) after the next user turn; every failure is swallowed."""

from __future__ import annotations

import asyncio
import threading
import time

from coworker.providers import AssistantTurn, ModelCapabilities, ProviderClient
from coworker.server.manager import SessionManager
from coworker.testing.autotitle import AUTOTITLE_MARKER, is_autotitle_call


class TitleAwareProvider(ProviderClient):
    """Chat turns come from one queue; title calls (recognized via
    coworker.testing.autotitle.is_autotitle_call) are answered from another — so the
    fire-and-forget title call can never steal a scripted chat turn."""

    def __init__(self, chat_turns, titles):
        self._chat = list(chat_turns)
        self._titles = list(titles)
        self.title_calls: list[list[dict]] = []
        # Full kwargs (model, max_tokens, ...) per title call, for routing/settings
        # assertions — title_calls above stays messages-only for the existing tests.
        self.title_requests: list[dict] = []

    def complete(self, *, model, messages, tools=None, **settings):
        if is_autotitle_call(messages):
            self.title_calls.append([dict(m) for m in messages])
            self.title_requests.append({"model": model, **settings})
            item = self._titles.pop(0)
            if isinstance(item, Exception):
                raise item
            return AssistantTurn(text=item, finish_reason="stop")
        return self._chat.pop(0)

    def capabilities(self, model):
        return ModelCapabilities()


def _text(text):
    return AssistantTurn(text=text, finish_reason="stop")


async def _turn(mgr: SessionManager, sid: str, text: str) -> None:
    """Drive one user turn the way the server does: run, save, mark idle (the
    auto-title hook), then wait for the fire-and-forget call to settle."""
    engine = mgr.get_engine(sid, agent="chat")
    mgr.mark_running(sid)
    async for _ in engine.run(text):
        pass
    mgr.save(sid, engine)
    mgr.mark_idle(sid)
    deadline = time.time() + 5.0
    while sid in mgr._autotitle_inflight and time.time() < deadline:
        await asyncio.sleep(0.005)


def _mgr(tmp_path, chat_turns, titles, model="gpt-5.6-sol"):
    provider = TitleAwareProvider(chat_turns, titles)
    return SessionManager(workspace=tmp_path, provider=provider, model=model), provider


def _gateway_list(mgr: SessionManager, *ids: str) -> None:
    """Give the manager a company-gateway server list (the `aigw` catalog cache), as if
    `GET /gate/models` had answered with exactly these ids."""
    mgr._model_catalog["aigw"] = {
        "fetched_at": "2026-10-13T00:00:00+00:00",
        "models": [{"id": i, "label": i, "context_window": None} for i in ids],
        "error": None,
        "failed_at": None,
    }


async def test_title_set_after_first_turn(tmp_path):
    mgr, provider = _mgr(tmp_path, [_text("sure")], ["Japan Trip Planning Help"])
    await _turn(mgr, "s1", "help me plan a trip to japan")

    assert len(provider.title_calls) == 1
    # The agent's first reply rides along as titling evidence (owner ruling 2026-08-24).
    assert provider.title_calls[0][-1]["content"] == (
        "help me plan a trip to japan\n\n[the assistant's first reply]\nsure"
    )
    assert mgr.session_store.title_state("s1")["auto_title"] == (
        "Japan Trip Planning Help"
    )
    # display precedence: the auto title wins over the title_from snapshot everywhere
    assert mgr.session_store.load("s1").title == "Japan Trip Planning Help"
    row = next(s for s in mgr.list_sessions() if s["session_id"] == "s1")
    assert row["title"] == "Japan Trip Planning Help"


async def test_small_talk_sentinel_then_retry_with_both_openers(tmp_path):
    mgr, provider = _mgr(
        tmp_path,
        [_text("hey!"), _text("on it")],
        ["small-talk", "Quarterly Report Draft"],
    )
    await _turn(mgr, "s2", "hey")
    assert mgr.session_store.title_state("s2")["auto_title"] is None
    assert mgr.session_store.load("s2").title == "hey"  # title_from fallback stands

    await _turn(mgr, "s2", "help me draft the quarterly report")
    assert len(provider.title_calls) == 2
    retry_opener = provider.title_calls[1][-1]["content"]
    assert "hey" in retry_opener and "quarterly report" in retry_opener
    assert mgr.session_store.load("s2").title == "Quarterly Report Draft"


async def test_gives_up_after_second_sentinel(tmp_path):
    mgr, provider = _mgr(
        tmp_path,
        [_text("hi"), _text("hello"), _text("yo")],
        ["small-talk", "small-talk", "Should Never Be Asked"],
    )
    await _turn(mgr, "s3", "hey")
    await _turn(mgr, "s3", "how are you")
    await _turn(mgr, "s3", "good morning")
    assert len(provider.title_calls) == 2  # attempt 1 + the single retry, then give up
    assert mgr.session_store.title_state("s3")["auto_title"] is None
    assert mgr.session_store.load("s3").title == "hey"


async def test_manual_rename_always_wins(tmp_path):
    # rename AFTER the auto title landed
    mgr, _ = _mgr(tmp_path, [_text("ok")], ["Login Bug Investigation"])
    await _turn(mgr, "s4", "the login page 500s")
    assert mgr.session_store.load("s4").title == "Login Bug Investigation"
    mgr.rename_session("s4", "Prod incident 42")
    assert mgr.session_store.load("s4").title == "Prod incident 42"
    # ...and a late-landing generated title can't displace it
    assert mgr.session_store.set_auto_title("s4", "sneaky") is False
    assert mgr.session_store.load("s4").title == "Prod incident 42"


async def test_rename_before_generation_blocks_it(tmp_path):
    mgr, provider = _mgr(
        tmp_path, [_text("hi"), _text("ok")], ["small-talk", "Should Never Be Asked"]
    )
    await _turn(mgr, "s5", "hey")  # sentinel — no title yet
    mgr.rename_session("s5", "My Thread")
    await _turn(mgr, "s5", "help me plan the offsite")
    assert len(provider.title_calls) == 1  # the retry never fired
    assert mgr.session_store.load("s5").title == "My Thread"


async def test_provider_failure_is_swallowed(tmp_path):
    mgr, provider = _mgr(tmp_path, [_text("ok")], [RuntimeError("model down")])
    await _turn(mgr, "s6", "summarize this doc")  # must not raise
    assert mgr.session_store.title_state("s6")["auto_title"] is None
    assert mgr.session_store.load("s6").title == "summarize this doc"


async def test_sanitizes_and_rejects_absurd_output(tmp_path):
    # surrounding quotes stripped + whitespace collapsed
    mgr, _ = _mgr(tmp_path, [_text("ok")], ['"Fix   Login Bug"'])
    await _turn(mgr, "s7", "the login page 500s")
    assert mgr.session_store.load("s7").title == "Fix Login Bug"

    # absurdly long output (>80 chars) is a failure, not a title
    mgr2, _ = _mgr(tmp_path / "b", [_text("ok")], ["x" * 90])
    await _turn(mgr2, "s8", "the login page 500s")
    assert mgr2.session_store.title_state("s8")["auto_title"] is None


async def test_routes_to_cheap_sibling_not_the_session_model(tmp_path):
    """The title call must never ride an expensive pinned model (observed live:
    claude-fable-5 burning its whole max_tokens as thinking) — it goes to
    utility_model_for(engine.model) instead."""
    mgr, provider = _mgr(
        tmp_path,
        [_text("sure")],
        ["Japan Trip Planning Help"],
        model="aigw:anthropic/claude-fable-5",
    )
    _gateway_list(mgr, "anthropic/claude-fable-5", "anthropic/claude-haiku-5.5")
    await _turn(mgr, "s9", "help me plan a trip to japan")
    assert provider.title_requests[0]["model"] == "aigw:anthropic/claude-haiku-5.5"


async def test_gateway_sibling_off_the_persons_list_falls_back_to_the_session_model(
    tmp_path,
):
    """The company gateway only lets a person call the models on their own server list.
    A cheap sibling the administrator has not ticked would be a guaranteed 403 — a
    session that silently never gets a title — so the session's own model is used."""
    mgr, provider = _mgr(
        tmp_path,
        [_text("sure")],
        ["Japan Trip Planning Help"],
        model="aigw:anthropic/claude-fable-5",
    )
    _gateway_list(mgr, "anthropic/claude-fable-5", "openai/gpt-5.6-luna")  # no Haiku
    await _turn(mgr, "s9b", "help me plan a trip to japan")
    assert provider.title_requests[0]["model"] == "aigw:anthropic/claude-fable-5"
    assert mgr.session_store.load("s9b").title == "Japan Trip Planning Help"


async def test_autotitle_model_pref_overrides_the_sibling(tmp_path):
    mgr, provider = _mgr(
        tmp_path,
        [_text("sure")],
        ["Japan Trip Planning Help"],
        model="aigw:anthropic/claude-fable-5",
    )
    mgr._prefs["autotitle_model"] = "anthropic:claude-opus-4-8"
    await _turn(mgr, "s10", "help me plan a trip to japan")
    assert provider.title_requests[0]["model"] == "anthropic:claude-opus-4-8"


async def test_unmapped_model_passes_through_unchanged(tmp_path):
    """No safe sibling to assume for a custom endpoint/reseller not in the table —
    the title call rides the session's own model rather than guessing an id."""
    mgr, provider = _mgr(
        tmp_path,
        [_text("sure")],
        ["Japan Trip Planning Help"],
        model="together:zai-org/GLM-5.2",
    )
    await _turn(mgr, "s11", "help me plan a trip to japan")
    assert provider.title_requests[0]["model"] == "together:zai-org/GLM-5.2"


async def test_max_tokens_is_800(tmp_path):
    """64 was observed eaten entirely by a native-thinking model's hidden thinking,
    yielding an empty completion and a silent retry; 800 leaves room."""
    mgr, provider = _mgr(tmp_path, [_text("ok")], ["Japan Trip Planning Help"])
    await _turn(mgr, "s12", "help me plan a trip to japan")
    assert provider.title_requests[0]["max_tokens"] == 800
    assert provider.title_requests[0]["reasoning_effort"] == "none"


def test_turn_start_titles_before_the_turn_completes(tmp_path):
    # Owner catch 2026-08-24: titling used to ride ONLY turn completion, so a long
    # agentic turn left the session titled by its first message for the whole run. The
    # turn-start hook titles on the user's words the moment they land.
    async def go():
        mgr, provider = _mgr(tmp_path, [_text("working on it…")], ["Scan the API for secrets"])
        sid = "early1"
        engine = mgr.get_engine(sid, agent="chat")
        engine.messages.append({"role": "user", "content": "scan code for vuln and secrets"})
        mgr.save(sid, engine)
        mgr.mark_running(sid)  # the turn is RUNNING — no completion in sight
        mgr._maybe_autotitle(sid)  # the app's turn_start hook
        deadline = time.time() + 5.0
        while sid in mgr._autotitle_inflight and time.time() < deadline:
            await asyncio.sleep(0.005)
        state = mgr.session_store.title_state(sid)
        assert state["auto_title"] == "Scan the API for secrets"
        # The completion hook later, same openers: skipped WITHOUT burning attempt 2.
        mgr.mark_idle(sid)
        assert mgr._autotitle_attempts[sid] == 1

    asyncio.run(go())


async def test_maybe_autotitle_task_tracked_and_cleared(tmp_path):
    """`_maybe_autotitle` retains its fire-and-forget `_generate_autotitle` task in
    `_autotitle_tasks` (spawn_retained) for as long as the completion call is in
    flight, and clears both the task and the `_autotitle_inflight` guard once it
    settles — same mechanism as `spawn_turn_task`/`_spawn_weixin_task`
    (tests/test_server.py)."""
    started = threading.Event()
    gate = threading.Event()

    class BlockingTitleProvider(ProviderClient):
        def complete(self, *, model, messages, tools=None, **settings):
            started.set()
            gate.wait(5.0)
            return AssistantTurn(text="Blocked Title", finish_reason="stop")

        def capabilities(self, model):
            return ModelCapabilities()

    mgr = SessionManager(
        workspace=tmp_path, provider=BlockingTitleProvider(), model="gpt-5.6-sol"
    )
    sid = "autotitle-block-1"
    engine = mgr.get_engine(sid, agent="chat")
    engine.messages.append({"role": "user", "content": "help me plan a trip"})
    mgr.save(sid, engine)
    mgr.mark_running(sid)

    try:
        mgr._maybe_autotitle(sid)
        assert len(mgr._autotitle_tasks) == 1
        (task,) = mgr._autotitle_tasks
        assert not task.done()
        assert sid in mgr._autotitle_inflight

        assert await asyncio.to_thread(started.wait, 2.0), "title call never started"
        assert not task.done()  # still blocked on `gate`
    finally:
        gate.set()

    await asyncio.wait_for(task, timeout=5.0)
    assert mgr._autotitle_tasks == set()
    assert sid not in mgr._autotitle_inflight
    assert mgr.session_store.title_state(sid)["auto_title"] == "Blocked Title"


def test_autotitle_marker_matches_the_live_prompt():
    """coworker/testing/autotitle.py's AUTOTITLE_MARKER is the string every scripted
    ProviderClient double in tests/ keys off to recognize an auto-title call. Pin it
    against the actual system prompt SessionManager sends (_AUTOTITLE_PROMPT) so a future
    prompt rewrite that drops the marker fails HERE, loudly, instead of silently breaking
    every provider double across tests/ that relies on is_autotitle_call."""
    assert AUTOTITLE_MARKER in SessionManager._AUTOTITLE_PROMPT


async def test_title_call_pins_the_opener_language(tmp_path):
    # With no language pinned in the titling instruction, an English system prompt
    # ("4-5 word title") biases the model toward English titles even for non-English
    # sessions. The prompt must tell the model to match the opener's language.
    mgr, provider = _mgr(tmp_path, [_text("好的")], ["日本行程规划"])
    await _turn(mgr, "lang1", "帮我规划一下日本的旅行")

    system = provider.title_calls[0][0]["content"]
    assert "same language as the user's opening message" in system


async def test_non_english_opener_keeps_non_english_title(tmp_path):
    # End to end: a CJK title survives the sanitizer (whitespace collapse and quote
    # strip don't touch CJK) and the 80-char absurdity cap, and is stored verbatim.
    mgr, _ = _mgr(tmp_path, [_text("好的，我来帮你安排")], ["日本行程规划"])
    await _turn(mgr, "lang2", "帮我规划一下日本的旅行")
    assert mgr.session_store.load("lang2").title == "日本行程规划"


async def test_non_english_small_talk_still_hits_the_sentinel(tmp_path):
    # The sentinel is a fixed English token regardless of the session's language;
    # normalization must keep catching it after the prompt rewording.
    mgr, provider = _mgr(
        tmp_path,
        [_text("你好呀"), _text("在的")],
        ["small-talk", "季度汇报整理"],
    )
    await _turn(mgr, "lang3", "你好")
    assert mgr.session_store.title_state("lang3")["auto_title"] is None

    await _turn(mgr, "lang3", "帮我整理季度汇报")
    assert len(provider.title_calls) == 2
    assert mgr.session_store.load("lang3").title == "季度汇报整理"


async def test_empty_title_completion_is_logged_not_silent(tmp_path, caplog):
    # An empty completion (a thinking model that ignored `reasoning_effort="none"` and
    # spent the whole budget thinking) is not an exception, so the `except` never sees
    # it. It must still leave a trace: the 2026-10-20 audit found untitled sessions and
    # not one "autotitle" line in the server log. Over-long output is logged the same way.
    import logging

    # Three windows fire (turn-1 start, turn-1 end, turn-2 start); the third answers
    # with the sentinel, which is a silent no-op by design.
    mgr, _ = _mgr(tmp_path, [_text("ok"), _text("ok")], ["", "x" * 81, "small-talk"])
    with caplog.at_level(logging.WARNING, logger="coworker.server.manager"):
        await _turn(mgr, "diag1", "帮我整理季度汇报")
        await _turn(mgr, "diag1", "再加一张图表")
    assert mgr.session_store.title_state("diag1")["auto_title"] is None
    notes = [r.getMessage() for r in caplog.records if "autotitle for diag1" in r.getMessage()]
    assert len(notes) == 2, caplog.text
    assert "came back empty" in notes[0] and "gpt-5.6-luna" in notes[0]
    assert "81 chars" in notes[1]


async def test_autotitle_strips_outer_title_think_and_markdown_wrappers(tmp_path):
    cases = [
        ("wrap1", "<title>Three.js 极简版 Minecraft</title>", "Three.js 极简版 Minecraft"),
        (
            "wrap2",
            "<think>用户想用 Three.js 写小游戏</think>\n<title>Three.js 极简版 Minecraft</title>",
            "Three.js 极简版 Minecraft",
        ),
        ("wrap3", "# **标题：本地 U 盘格式化指南**", "本地 U 盘格式化指南"),
        ("wrap4", "<title>截断未闭合标题", "截断未闭合标题"),
        ("wrap5", "Vue <template> 编译报错排查", "Vue <template> 编译报错排查"),
    ]
    for sid, raw_title, expected in cases:
        mgr, _ = _mgr(tmp_path, [_text("好的")], [raw_title])
        await _turn(mgr, sid, "帮我看看这个问题")
        assert mgr.session_store.load(sid).title == expected


async def test_autotitle_ignores_unclosed_think_and_wrapped_sentinel(tmp_path):
    mgr, _ = _mgr(
        tmp_path,
        [_text("你好"), _text("在的")],
        ["<think>还没想完就被截断了", "<title>small-talk</title>", "small-talk"],
    )
    await _turn(mgr, "wrap_sentinel", "你好")
    assert mgr.session_store.title_state("wrap_sentinel")["auto_title"] is None
    await _turn(mgr, "wrap_sentinel", "在吗")
    assert mgr.session_store.title_state("wrap_sentinel")["auto_title"] is None



async def test_a_model_that_cannot_turn_reasoning_off_still_gets_a_title(tmp_path):
    # OPE-201: an endpoint whose reasoning is mandatory refuses effort "none" (OpenRouter
    # GLM 5.3 answers 400). The title is asked once more without the effort, with room for
    # the reasoning the model spends first.
    refused = RuntimeError(
        "Error code: 400 - {'error': {'message': 'Reasoning is mandatory for "
        "this endpoint and cannot be disabled.', 'code': 400}}"
    )
    mgr, provider = _mgr(tmp_path, [_text("sure")], [refused, "Release Notes Draft"])
    await _turn(mgr, "s20", "draft the release notes")

    first, second = provider.title_requests
    assert first["reasoning_effort"] == "none" and first["max_tokens"] == 800
    assert "reasoning_effort" not in second
    assert second["max_tokens"] == SessionManager._AUTOTITLE_REASONING_MAX_TOKENS == 1024
    assert mgr.session_store.title_state("s20")["auto_title"] == "Release Notes Draft"


async def test_other_title_failures_are_not_retried(tmp_path):
    mgr, provider = _mgr(tmp_path, [_text("ok")], [RuntimeError("model down"), "Never Used"])
    await _turn(mgr, "s21", "summarize this doc")
    assert len(provider.title_requests) == 1
    assert mgr.session_store.title_state("s21")["auto_title"] is None
