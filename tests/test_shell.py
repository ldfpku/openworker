"""P3 gate tests — persistent shell executor.

The executor drives the OS-native shell (bash on POSIX, PowerShell on Windows), so the
command strings here are parameterized per-OS. The behavior under test (cwd/env persistence,
exit codes, timeout-and-recover, truncation) is identical across both.
"""

from __future__ import annotations

import sys
import time

import pytest

from coworker.permissions import PermissionEngine
from coworker.tools import ToolRegistry
from coworker.tools.shell import LocalExecutor, shell_tools

_WIN = sys.platform == "win32"

# Per-OS command snippets exercising the same behavior in the native shell.
SET_ENV = "$env:GREETING='hello_world'" if _WIN else "export GREETING=hello_world"
ECHO_ENV = "echo $env:GREETING" if _WIN else "echo $GREETING"
# Print the working directory as a PLAIN string. PowerShell's `pwd` (an alias of
# Get-Location) renders a formatted TABLE whose Path column wraps to the console width —
# a long tmp path then has a newline spliced into it, so `"sub" in output` fails depending
# on how wide the terminal running the suite happens to be (it passed solo, failed under
# the full run). `$PWD.Path` is the unwrapped string; POSIX `pwd` already prints one.
PRINT_CWD = "$PWD.Path" if _WIN else "pwd"
EXIT_OK = "cmd /c exit 0" if _WIN else "true"
EXIT_FAIL = "cmd /c exit 1" if _WIN else "false"
SLEEP_5 = "Start-Sleep -Seconds 5" if _WIN else "sleep 5"
PRINT_1000 = (
    'foreach ($i in 1..1000) { "line$i" }'
    if _WIN
    else "for i in $(seq 1 1000); do echo line$i; done"
)


@pytest.fixture
def executor(tmp_path):
    ex = LocalExecutor(cwd=tmp_path, default_timeout=10)
    yield ex
    ex.close()


def test_cwd_persists_across_calls(executor, tmp_path):
    (tmp_path / "sub").mkdir()
    executor.run("cd sub")
    result = executor.run(PRINT_CWD)
    assert result["exit_code"] == 0
    assert "sub" in result["output"]
    assert executor.cwd.endswith("sub")


def test_env_persists_across_calls(executor):
    executor.run(SET_ENV)
    result = executor.run(ECHO_ENV)
    assert "hello_world" in result["output"]


def test_managed_bin_dir_is_on_path_from_spawn(tmp_path, monkeypatch):
    """A tool the user approves mid-session must work by name in the ALREADY-running
    shell (owner-hit 2026-08-14: freshly installed trivy needed a full-path retry). The
    stable bin dir goes on PATH at spawn, before anything exists in it."""
    import os as _os

    from coworker import toolchain

    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    ex = LocalExecutor(cwd=tmp_path, default_timeout=10)
    try:
        assert str(toolchain.bin_dir()) in ex._env["PATH"].split(_os.pathsep)
        # User's own PATH entries stay ahead — their copies always win.
        assert not ex._env["PATH"].startswith(str(toolchain.bin_dir()))
    finally:
        ex.close()


def test_exit_code_captured(executor):
    assert executor.run(EXIT_OK)["exit_code"] == 0
    assert executor.run(EXIT_FAIL)["exit_code"] == 1


@pytest.mark.skipif(not _WIN, reason="PowerShell's REPL skips a line it cannot parse")
@pytest.mark.parametrize(
    "command, message",
    [
        # Round-2 F-8: `@notes.txt` (curl's upload syntax) is splatting to PowerShell.
        ("Write-Output @notes.txt", "splatting operator"),
        ("if (1 {", "Missing closing"),
        # An unclosed quote used to swallow the trailer and hang until the timeout.
        ("Write-Output 'unclosed", "missing the terminator"),
    ],
)
def test_powershell_parse_error_is_a_failure(executor, command, message):
    start = time.monotonic()
    result = executor.run("Write-Output before")  # a success first: `$?` was left true
    assert result["exit_code"] == 0
    result = executor.run(command)
    assert result["exit_code"] == 1
    assert result["timed_out"] is False
    assert message in result["output"]
    assert "At line:1 char:" in result["output"]
    assert time.monotonic() - start < 8.0
    # Nothing of the check is left in the session, and the shell carries on.
    after = executor.run("Get-Variable __cw* -ErrorAction SilentlyContinue | Measure-Object | % Count")
    assert after["exit_code"] == 0
    assert after["output"].strip() == "0"


@pytest.mark.skipif(not _WIN, reason="PowerShell parse check")
def test_powershell_parse_check_leaves_valid_commands_alone(executor, tmp_path):
    # Quotes and `$` travel through the check unchanged; state persists.
    result = executor.run("$cwValue = \"it's $(1+1) ok\"; Write-Output $cwValue")
    assert result["exit_code"] == 0
    assert "it's 2 ok" in result["output"]
    assert "it's 2 ok" in executor.run("Write-Output $cwValue")["output"]
    assert executor.run("cmd /c exit 3")["exit_code"] == 3


@pytest.mark.skipif(not _WIN, reason="PowerShell's REPL waits for an empty line after a block")
@pytest.mark.parametrize(
    "command, expected",
    [
        ('foreach ($i in 1..2) {\n  Write-Output "n$i"\n}', ["n1", "n2"]),
        ('foreach ($i in 1..2) {\n\n  Write-Output "n$i"\n}', ["n1", "n2"]),  # empty line inside
        ("if ($true) {\n  Write-Output yes\n} else {\n  Write-Output no\n}", ["yes"]),
        ("Write-Output a\nWrite-Output b\n", ["a", "b"]),
    ],
)
def test_powershell_multi_line_command_finishes(executor, command, expected):
    # Used to hang until the timeout: the trailer was read into the open block.
    start = time.monotonic()
    result = executor.run(command, timeout=8)
    assert result["timed_out"] is False
    assert result["exit_code"] == 0
    assert result["output"].split() == expected
    assert time.monotonic() - start < 6.0


@pytest.mark.skipif(not _WIN, reason="PowerShell multi-line commands")
def test_powershell_multi_line_keeps_exit_codes_and_state(executor):
    assert executor.run("Write-Output a\ncmd /c exit 4")["exit_code"] == 4  # last line decides
    assert executor.run("cmd /c exit 4\nWrite-Output a")["exit_code"] == 0
    defined = executor.run("$cwMulti = 7\nfunction Get-CwMulti {\n  'from-function'\n}")
    assert defined["exit_code"] == 0
    used = executor.run("Get-CwMulti; $cwMulti")
    assert used["output"].split() == ["from-function", "7"]


@pytest.mark.skipif(not _WIN, reason="PowerShell's $LASTEXITCODE")
def test_powershell_failed_cmdlet_does_not_report_an_earlier_programs_code(executor, tmp_path):
    missing = str(tmp_path / "missing.invalid")
    assert executor.run("cmd /c exit 3")["exit_code"] == 3
    # Used to say 3: `$LASTEXITCODE` still held the earlier call's native program.
    assert executor.run(f"Get-Item '{missing}'")["exit_code"] == 1
    assert executor.run("Write-Output ok")["exit_code"] == 0
    assert executor.run(f"Get-Item '{missing}'")["exit_code"] == 1
    # A native program in the same command still gives its own code.
    assert executor.run(f"Get-Item '{missing}'; cmd /c exit 6")["exit_code"] == 6


def test_timeout_kills_command(executor):
    start = time.monotonic()
    result = executor.run(SLEEP_5, timeout=1)
    elapsed = time.monotonic() - start
    assert result["timed_out"] is True
    assert elapsed < 4.0  # did not block for the full sleep
    # session survives the timeout — still usable (POSIX keeps the shell; Windows respawns)
    assert executor.run("echo alive")["output"].strip().endswith("alive")


def test_large_output_truncated_keeps_tail(tmp_path):
    ex = LocalExecutor(cwd=tmp_path, max_output_chars=200, default_timeout=10)
    try:
        result = ex.run(PRINT_1000)
        assert result["truncated"] is True
        assert len(result["output"]) <= 200
        # the END survives (where test/build verdicts live), the head is dropped
        assert "line1000" in result["output"]
        assert "line1\n" not in result["output"]
    finally:
        ex.close()


def test_shell_tool_integration(executor, tmp_path):
    reg = ToolRegistry()
    reg.register_all(shell_tools(executor))
    assert {"run_shell", "shell_task_output", "shell_task_kill"} <= set(reg.names())

    spec = reg.get("run_shell")
    assert spec.metadata.requires_approval is True
    # polling/killing the agent's own background tasks doesn't need approval
    assert reg.get("shell_task_output").metadata.requires_approval is False
    assert reg.get("shell_task_kill").metadata.requires_approval is False

    eng = PermissionEngine(workspace_root=tmp_path)
    decision = eng.evaluate("run_shell", {"command": "echo hi"}, spec.metadata)
    assert not decision.allowed and decision.needs_user  # high-risk → asks

    out = reg.execute("run_shell", {"command": "echo hi"})
    assert "hi" in out["output"]


def test_run_shell_accepts_description_and_clamped_timeout(executor):
    reg = ToolRegistry()
    reg.register_all(shell_tools(executor))
    # `description` rides along for approval prompts/audit; it must not break execution.
    out = reg.execute(
        "run_shell",
        {"command": "echo ok", "description": "Say ok", "timeout_seconds": 99999},
    )
    assert out["exit_code"] == 0 and "ok" in out["output"]


# -- background tasks ------------------------------------------------------------

ECHO_THEN_SLEEP = (
    "Write-Output started; Start-Sleep -Seconds 30"
    if _WIN
    else "echo started; sleep 30"
)
QUICK_ECHO = "Write-Output quick_done" if _WIN else "echo quick_done"


def _poll_output(reg, task_id, *, until_status=None, deadline=10.0):
    """Poll shell_task_output, accumulating output until a status is reached."""
    acc = ""
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        res = reg.execute("shell_task_output", {"task_id": task_id})
        acc += res["output"]
        if until_status is None or res["status"] == until_status:
            if until_status is None and not acc:
                time.sleep(0.1)
                continue
            if until_status is not None:
                # Output reads are incremental and the status can flip to its
                # terminal value on the same tick the final chunk is still being
                # drained into the task buffer. Drain the tail: consume anything
                # already buffered greedily (no sleep), and only wait between
                # *empty* reads, stopping once two consecutive reads yield nothing
                # (robust to a one-tick gap between chunks). Bounded and cheap —
                # the common case is a couple of reads, not a tight 2s poll.
                grace_end = time.monotonic() + 0.5
                empty_reads = 0
                while empty_reads < 2 and time.monotonic() < grace_end:
                    extra = reg.execute("shell_task_output", {"task_id": task_id})
                    if extra["output"]:
                        acc += extra["output"]
                        res = extra
                        empty_reads = 0
                        continue  # more available now — keep draining, no sleep
                    empty_reads += 1
                    time.sleep(0.02)
            return acc, res
        time.sleep(0.1)
    return acc, res


def test_background_task_runs_and_exits(executor):
    reg = ToolRegistry()
    reg.register_all(shell_tools(executor))
    started = reg.execute(
        "run_shell", {"command": QUICK_ECHO, "run_in_background": True}
    )
    assert started["status"] == "running" and started["task_id"]

    acc, res = _poll_output(reg, started["task_id"], until_status="exited")
    assert res["status"] == "exited"
    assert res["exit_code"] == 0
    assert "quick_done" in acc

    # output reads are incremental: a second read returns nothing new
    again = reg.execute("shell_task_output", {"task_id": started["task_id"]})
    assert again["output"] == ""


def test_background_task_kill(executor):
    reg = ToolRegistry()
    reg.register_all(shell_tools(executor))
    started = reg.execute(
        "run_shell", {"command": ECHO_THEN_SLEEP, "run_in_background": True}
    )
    acc, _ = _poll_output(reg, started["task_id"])
    assert "started" in acc  # it's alive and producing output

    killed = reg.execute("shell_task_kill", {"task_id": started["task_id"]})
    assert killed["status"] == "killed"

    res = reg.execute("shell_task_output", {"task_id": started["task_id"]})
    assert res["status"] == "exited"


DELAYED_ECHO = (
    "Start-Sleep -Seconds 1; Write-Output later_line" if _WIN else "sleep 1; echo later_line"
)


def test_background_wait_returns_as_soon_as_the_task_exits(executor):
    reg = ToolRegistry()
    reg.register_all(shell_tools(executor))
    started = reg.execute("run_shell", {"command": QUICK_ECHO, "run_in_background": True})
    t0 = time.monotonic()
    res = reg.execute("shell_task_output", {"task_id": started["task_id"], "wait_seconds": 10})
    elapsed = time.monotonic() - t0
    if res["status"] == "running":
        # The line can land a moment before the process exits — the wait legitimately
        # returns on new output; a second wait then sees the exit.
        res2 = reg.execute("shell_task_output", {"task_id": started["task_id"], "wait_seconds": 10})
        res = {**res2, "output": res["output"] + res2["output"]}
        elapsed = time.monotonic() - t0
    # Asked for up to 10 s; got the exit (and its last line) well before that.
    assert res["status"] == "exited" and res["exit_code"] == 0, res
    assert "quick_done" in res["output"], res
    assert elapsed < 8, elapsed
    assert res["waited_seconds"] <= 8


def test_background_wait_returns_when_new_output_arrives(executor):
    reg = ToolRegistry()
    reg.register_all(shell_tools(executor))
    started = reg.execute("run_shell", {"command": DELAYED_ECHO, "run_in_background": True})
    t0 = time.monotonic()
    res = reg.execute("shell_task_output", {"task_id": started["task_id"], "wait_seconds": 10})
    elapsed = time.monotonic() - t0
    # Nothing is printed for ~1 s; the wait ends on the first line, not at 10 s.
    assert "later_line" in res["output"], res
    assert elapsed < 8, elapsed


def test_background_wait_gives_up_at_the_deadline_while_still_running(executor):
    reg = ToolRegistry()
    reg.register_all(shell_tools(executor))
    started = reg.execute("run_shell", {"command": ECHO_THEN_SLEEP, "run_in_background": True})
    _poll_output(reg, started["task_id"])  # consume the initial "started" line
    t0 = time.monotonic()
    res = reg.execute("shell_task_output", {"task_id": started["task_id"], "wait_seconds": 1})
    elapsed = time.monotonic() - t0
    assert res["status"] == "running" and res["output"] == "", res
    assert 0.8 <= elapsed < 4, elapsed
    assert 0.8 <= res["waited_seconds"] <= 4
    reg.execute("shell_task_kill", {"task_id": started["task_id"]})


def test_background_read_without_wait_is_unchanged(executor):
    reg = ToolRegistry()
    reg.register_all(shell_tools(executor))
    started = reg.execute("run_shell", {"command": ECHO_THEN_SLEEP, "run_in_background": True})
    _poll_output(reg, started["task_id"])
    for args in ({"task_id": started["task_id"]}, {"task_id": started["task_id"], "wait_seconds": 0},
                 {"task_id": started["task_id"], "wait_seconds": -3}):
        t0 = time.monotonic()
        res = reg.execute("shell_task_output", args)
        assert res["status"] == "running" and time.monotonic() - t0 < 0.5, (args, res)
        assert res["waited_seconds"] == 0.0
    reg.execute("shell_task_kill", {"task_id": started["task_id"]})


def test_wait_is_capped_at_the_shell_maximum(executor):
    from coworker.tools.shell import _MAX_TIMEOUT, _TASK_OUTPUT_SCHEMA

    desc = _TASK_OUTPUT_SCHEMA["function"]["parameters"]["properties"]["wait_seconds"]["description"]
    assert f"max {int(_MAX_TIMEOUT)}" in desc
    # The wrapper clamps before the executor sees it: a huge wait on an exited task is instant.
    # The task prints nothing, so only its exit can end the wait. With a printing command the
    # wait may legitimately return on the new line a moment before the process exits, still
    # "running" - the early return on new output tested above.
    reg = ToolRegistry()
    reg.register_all(shell_tools(executor))
    started = reg.execute("run_shell", {"command": EXIT_OK, "run_in_background": True})
    t0 = time.monotonic()
    res = reg.execute("shell_task_output", {"task_id": started["task_id"], "wait_seconds": 10 ** 6})
    assert res["status"] == "exited" and time.monotonic() - t0 < 8


def test_background_wait_ends_on_user_stop_but_not_on_an_earlier_one(executor):
    import threading

    reg = ToolRegistry()
    reg.register_all(shell_tools(executor))
    # A Stop from an earlier turn (nothing running then) must not cut a later wait short.
    executor.interrupt_now()
    started = reg.execute("run_shell", {"command": ECHO_THEN_SLEEP, "run_in_background": True})
    _poll_output(reg, started["task_id"])
    res = reg.execute("shell_task_output", {"task_id": started["task_id"], "wait_seconds": 1})
    assert res["waited_seconds"] >= 0.8, res

    # A Stop during the wait ends it within a tick.
    timer = threading.Timer(0.5, executor.interrupt_now)
    timer.start()
    t0 = time.monotonic()
    res = reg.execute("shell_task_output", {"task_id": started["task_id"], "wait_seconds": 30})
    timer.join()
    assert res["status"] == "running" and time.monotonic() - t0 < 3, res
    reg.execute("shell_task_kill", {"task_id": started["task_id"]})


def test_background_unknown_task_errors(executor):
    reg = ToolRegistry()
    reg.register_all(shell_tools(executor))
    assert (
        "unknown task"
        in reg.execute("shell_task_output", {"task_id": "bg-99"})["error"]
    )
    assert (
        "unknown task" in reg.execute("shell_task_kill", {"task_id": "bg-99"})["error"]
    )


def test_unencodable_command_fails_loudly_instead_of_running_corrupted(tmp_path):
    """The pipe carries errors="replace" so a stray OUTPUT byte can't kill the reader
    thread — but that setting also governs the stdin ENCODER, which would silently
    rewrite characters the shell's codepage lacks as "?" and RUN the corrupted command
    (on zh-CN cp936, `git commit -m "done <emoji>"` becomes `"done ?"`). The executor
    must refuse up front with an error the agent can act on.
    """

    class _FakeStdin:
        encoding = "gbk"  # emulate a zh-CN Windows console pipe

        def write(self, _text):  # pragma: no cover - must never be reached
            raise AssertionError("unencodable command was written to the shell")

        def flush(self):  # pragma: no cover
            raise AssertionError("unencodable command was flushed to the shell")

    ex = LocalExecutor(cwd=tmp_path)
    try:
        ex._spawn()  # the shell is lazy (first run() starts it); swap its stdin in first
        ex._proc.stdin = _FakeStdin()
        out = ex.run('echo "done ✅"')
        assert "gbk" in out["error"]
        assert out["exit_code"] is None
        assert out["output"] == ""
    finally:
        ex.close()


def test_command_is_not_stored_twice_in_history():
    """A shell result used to echo the command verbatim — but the full text is already in
    the assistant message's `tool_calls[].arguments`, so history carried two copies and
    re-sent both on every later round trip. Worst case is a heredoc or an inline script,
    where the duplicate dwarfs the actual output."""
    from coworker.tools.shell import _ECHO_CHARS, _echo

    short = "git status --porcelain"
    assert _echo(short) == short  # short commands stay whole — they cost nothing

    script = "python - <<'EOF'\n" + ("print('x')\n" * 200) + "EOF"
    echoed = _echo(script)
    assert len(echoed) < _ECHO_CHARS + 80
    assert echoed.startswith("python - <<'EOF'")  # still identifies WHICH call this is
    assert str(len(script)) in echoed  # and says how much was elided
    assert "in the tool call" in echoed  # …and where the full text still lives


def test_concurrent_foreground_runs_do_not_interleave(executor):
    # The session and an `inherit` background subagent share one executor. Two foreground
    # commands at once must each get their own output and exit code, never the other's
    # lines or marker (one REPL behind them: the second waits for the first).
    import threading

    slow = (
        "Write-Output SLOW_A; Start-Sleep -Milliseconds 400; Write-Output SLOW_B"
        if _WIN
        else "echo SLOW_A; sleep 0.4; echo SLOW_B"
    )
    fast = "Write-Output FAST_ONLY" if _WIN else "echo FAST_ONLY"
    results: dict[str, dict] = {}

    def go(name: str, command: str) -> None:
        results[name] = executor.run(command)

    first = threading.Thread(target=go, args=("slow", slow))
    first.start()
    time.sleep(0.1)  # the slow command is in flight before the fast one starts
    second = threading.Thread(target=go, args=("fast", fast))
    second.start()
    first.join(20)
    second.join(20)

    assert results["slow"]["exit_code"] == 0
    assert "SLOW_A" in results["slow"]["output"] and "SLOW_B" in results["slow"]["output"]
    assert "FAST_ONLY" not in results["slow"]["output"]
    assert results["fast"]["exit_code"] == 0
    assert "FAST_ONLY" in results["fast"]["output"]
    assert "SLOW" not in results["fast"]["output"]
