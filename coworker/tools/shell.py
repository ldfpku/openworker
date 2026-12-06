"""Persistent shell behind an `Executor` boundary.

`LocalExecutor` keeps one long-lived shell process, so `cd`, `export`, activated venvs,
etc. persist across `run_shell` calls (unlike a per-call `subprocess.run`). The `Executor`
interface is the hedge for a future `ContainerExecutor`/`VMExecutor` (sandboxing) without
touching the engine.

The shell is OS-native: `/bin/bash` on POSIX, `powershell.exe` (`-Command -` REPL) on
Windows. Each backend has its own marker/exit-code protocol and interrupt mechanism, but
the `Executor` contract (and the parsed `{marker} {exit_code} {cwd}` trailer) is identical.

Safety here is permission-gating (high-risk tool → approval) + per-command timeout +
best-effort non-interactive enforcement. A timed-out command is interrupted (SIGINT to the
foreground child on POSIX, Ctrl-Break to the child group on Windows); the shell survives so
session state is preserved.

Background tasks (`run_shell` with `run_in_background`) get their own detached process —
NOT the persistent shell — so a dev server can run while the session keeps working. They
are deliberately not killed by `close()` (which the timeout-recovery path calls); they end
when they exit or via `shell_task_kill`.
"""

from __future__ import annotations

import base64
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Optional

import aisuite as ai

from .. import procutil

_IS_WINDOWS = sys.platform == "win32"

# Foreground timeout bounds: long enough for installs/builds/test runs by default, capped so
# a model-requested timeout can't wedge the turn for more than ten minutes.
_DEFAULT_TIMEOUT = 120.0
_MAX_TIMEOUT = 600.0

# Env defaults that discourage commands from blocking on a prompt.
_NONINTERACTIVE_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "DEBIAN_FRONTEND": "noninteractive",
    "PYTHONUNBUFFERED": "1",
    "PIP_NO_INPUT": "1",
}


# OpenWorker's own sidecar credential. It authenticates every request to the local API
# (server/app.py `require_sidecar_token`), which is the only thing standing between a
# process on this machine and the agent's shell/file tools. `run_shell` used to inherit it
# straight from `os.environ`, so `echo $COWORKER_API_TOKEN` — or any build script, test
# suite or npm postinstall the agent runs — read it back out. Nothing a user asks the shell
# to do needs OpenWorker's own token, so it never enters the shell environment.
_SIDECAR_ENV_VARS = ("COWORKER_API_TOKEN",)


def _shell_base_env() -> dict[str, str]:
    """The parent environment minus OpenWorker's own sidecar credential."""
    return {k: v for k, v in os.environ.items() if k not in _SIDECAR_ENV_VARS}


class Executor(ABC):
    @abstractmethod
    def run(self, command: str, timeout: Optional[float] = None) -> dict[str, Any]: ...

    def run_background(self, command: str) -> dict[str, Any]:
        return {"error": "background execution is not supported by this executor"}

    def background_output(self, task_id: str, wait_seconds: float = 0) -> dict[str, Any]:
        return {"error": "background execution is not supported by this executor"}

    def background_kill(self, task_id: str) -> dict[str, Any]:
        return {"error": "background execution is not supported by this executor"}

    def interrupt(self) -> None:  # pragma: no cover - default no-op
        pass

    def close(self) -> None:  # pragma: no cover - default no-op
        pass


class _BackgroundTask:
    """One detached background command: its own process (not the persistent shell), a
    reader thread draining output into a buffer, and an incremental-read cursor."""

    def __init__(self, task_id: str, command: str, cwd: str, env: dict[str, str]):
        self.id = task_id
        self.command = command
        if _IS_WINDOWS:
            argv = ["powershell.exe", "-NoProfile", "-Command", command]
        else:
            argv = ["/bin/bash", "-c", command]
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=cwd,
            text=True,
            # The pipe carries whatever bytes child tools emit (git/node write UTF-8
            # even on zh-CN Windows, whose locale decode is GBK). Strict decoding lets
            # one bad byte kill the reader thread and silence the task forever.
            errors="replace",
            bufsize=1,
            env=env,
            # Own process group, same as the persistent shell's _spawn() below — kept
            # consistent even though background_kill() only ever uses taskkill /F /T (no
            # Ctrl-Break here). console_ctrl=True hides the window via SW_HIDE instead of
            # CREATE_NO_WINDOW, which would otherwise give the child its own new console.
            **procutil.popen_kwargs(group=True, console_ctrl=True, session=True),
        )
        self._lock = threading.Lock()
        self._lines: list[str] = []
        self._cursor = 0
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            with self._lock:
                self._lines.append(line)

    def read_new(self) -> str:
        with self._lock:
            new = "".join(self._lines[self._cursor :])
            self._cursor = len(self._lines)
        return new

    def has_new(self) -> bool:
        """Unread output exists — without moving the cursor, so a waiter can look
        without consuming what the caller is about to read."""
        with self._lock:
            return len(self._lines) > self._cursor

    def drain(self, timeout: float) -> None:
        """After the process exits, give the reader thread a moment to append the
        last lines, so an exit-triggered read does not miss the final output."""
        self._reader.join(timeout=timeout)

    def kill(self) -> None:
        if self.proc.poll() is not None:
            return
        if _IS_WINDOWS:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                    capture_output=True,
                    **procutil.popen_kwargs(),
                )
            except (OSError, subprocess.SubprocessError):
                pass
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass


# How much of the command to echo back in its own result. Enough to tell two calls apart
# in a transcript; not a second full copy of a heredoc.
_ECHO_CHARS = 200


def _echo(command: Any) -> str:
    text = command if isinstance(command, str) else str(command)
    if len(text) <= _ECHO_CHARS:
        return text
    return text[:_ECHO_CHARS] + f"… [{len(text)} chars; full text is in the tool call]"


class LocalExecutor(Executor):
    def __init__(
        self,
        *,
        cwd: str | Path,
        env: Optional[dict[str, str]] = None,
        shell_path: Optional[str] = None,
        default_timeout: float = _DEFAULT_TIMEOUT,
        max_output_chars: int = 20_000,
    ) -> None:
        self.cwd = str(Path(cwd).expanduser().resolve())
        self.default_timeout = default_timeout
        self.max_output_chars = max_output_chars
        self._marker = f"__COWORKER_DONE_{uuid.uuid4().hex}__"
        # Ends the PowerShell parse check's answer (Windows only; see run()).
        self._parse_marker = f"__COWORKER_PARSED_{uuid.uuid4().hex}__"
        # One foreground command at a time: the REPL is a single stdin/stdout pair, so two
        # callers interleaving (the session and an `inherit` background subagent share this
        # executor) would read each other's output and markers. A second caller waits.
        self._run_lock = threading.Lock()
        self._is_windows = _IS_WINDOWS
        self._bg_tasks: dict[str, _BackgroundTask] = {}
        self._bg_counter = 0
        # Set by interrupt_now() (user Stop) — run()'s read loop treats it like an
        # early deadline, so the in-flight foreground command dies within one tick.
        self._abort = threading.Event()
        # Bumped by every interrupt_now(). A background wait compares it to the value it
        # started with instead of reading `_abort`, which stays set until the next run()
        # clears it — a Stop from an earlier turn must not cut today's wait to nothing.
        self._interrupts = 0

        # Pick a native shell per-OS. POSIX drives bash line-by-line; Windows drives
        # PowerShell in `-Command -` mode, which is a true stdin REPL (executes
        # incrementally, and cwd/env persist across commands).
        if shell_path is None:
            shell_path = "powershell.exe" if self._is_windows else "/bin/bash"
        self._shell_path = shell_path
        self._env = {
            **_shell_base_env(),
            **_NONINTERACTIVE_ENV,
            **(env or {}),
        }
        # Managed pinned tools (toolchain.install) land under one stable bin dir; putting
        # it on PATH up front — even before anything is installed there — means a tool the
        # user approves mid-session works in THIS shell immediately, by name, no respawn.
        # Appended last: the user's own copies always win.
        from .. import toolchain

        path = self._env.get("PATH", "")
        managed_bin = str(toolchain.bin_dir())
        if managed_bin not in path.split(os.pathsep):
            self._env["PATH"] = f"{path}{os.pathsep}{managed_bin}" if path else managed_bin
        # The shell starts on the first `run()`, not here: every session engine builds an
        # executor, and most sessions never run a command — an eager spawn left one idle
        # PowerShell per open session, and on Windows a process whose cwd is the
        # workspace pins that directory (it can't be renamed or moved while the engine
        # lives; owner-hit 2026-09-03 via test_workspace_command_trust_controls_live_engine).
        self._proc: Optional[subprocess.Popen[str]] = None
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._reader: Optional[threading.Thread] = None

    def _spawn(self) -> None:
        """Start (or restart) the shell process and its reader. Reused for self-healing:
        if a command times out and the shell is hard-closed, the next `run` respawns here
        in the last known `cwd` (in-shell env/vars are lost, but the session continues).
        """
        if self._is_windows:
            argv = [
                self._shell_path,
                "-NoProfile",
                "-NoLogo",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                "-",
            ]
        else:
            argv = [self._shell_path]

        self._proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=self.cwd,
            text=True,
            # Same mixed-encoding pipe as _BackgroundTask: a strict decode failure
            # kills the reader thread and wedges the whole persistent shell.
            errors="replace",
            bufsize=1,
            env=self._env,
            # New process group so a timeout can deliver Ctrl-Break to the child (and only
            # the child) — console_ctrl=True keeps that working (see coworker/procutil.py):
            # CREATE_NO_WINDOW would give the child its own console and silently break
            # GenerateConsoleCtrlEvent delivery, so the window is hidden via SW_HIDE instead.
            **procutil.popen_kwargs(group=True, console_ctrl=True, session=True),
        )
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

        if self._is_windows and self._proc.stdin is not None:
            # Silence the REPL prompt so it never pollutes captured command output.
            self._proc.stdin.write("function prompt { '' }\n")
            self._proc.stdin.flush()

    def _read_loop(self) -> None:
        try:
            assert self._proc.stdout is not None
            for line in self._proc.stdout:
                self._queue.put(line)
        finally:
            self._queue.put(None)  # EOF sentinel

    def run(self, command: str, timeout: Optional[float] = None) -> dict[str, Any]:
        with self._run_lock:
            return self._run_one(command, timeout)

    def _run_one(self, command: str, timeout: Optional[float] = None) -> dict[str, Any]:
        if self._proc is None or self._proc.poll() is not None:
            # First command, or the shell exited (e.g. hard-closed after a prior command's
            # timeout). (Re)spawn so the session self-heals rather than wedging every
            # future command.
            self._spawn()
        if self._proc.stdin is None:
            return self._result(
                command, None, "", timed_out=False, error="shell not running"
            )

        # The pipe's errors="replace" (there so a stray output byte can't kill the reader
        # thread) applies to the stdin ENCODER too, which would quietly rewrite characters
        # the shell's codepage lacks as "?" — a corrupted command that still RUNS. On
        # zh-CN Windows (cp936) that turns `git commit -m "done ✅"` into `"done ?"`.
        # Refuse up front instead: a loud tool error the agent can act on.
        stdin_encoding = getattr(self._proc.stdin, "encoding", None)
        if stdin_encoding:
            try:
                command.encode(stdin_encoding)
            except UnicodeEncodeError as exc:
                bad = exc.object[exc.start : exc.end]
                return self._result(
                    command,
                    None,
                    "",
                    timed_out=False,
                    error=(
                        f"command contains {bad!r}, which this shell's {stdin_encoding} "
                        "encoding cannot represent — rewrite the command without it "
                        "(e.g. write non-ASCII text to a UTF-8 file instead of passing "
                        "it as a shell argument)"
                    ),
                )

        timeout = timeout or self.default_timeout
        self._abort.clear()
        deadline = time.monotonic() + timeout

        if self._is_windows:
            # PowerShell's `-Command -` REPL skips a line it cannot parse, so the trailer's
            # `$?` still holds the previous (successful) trailer and the result said exit 0.
            # An unclosed quote was worse: it swallowed the trailer and hung to the timeout.
            # So parse first, with PowerShell's own parser; on errors nothing runs.
            checked = self._powershell_parse_check(command, deadline)
            if checked is not None:
                return checked

        # Run the command, then emit a marker line with exit code + cwd.
        self._proc.stdin.write(command + "\n")
        if self._is_windows and "\n" in command.strip("\n"):
            # The REPL keeps reading a statement that spans lines (`foreach (...) {` ... `}`)
            # until an empty line, as in an interactive console. Without one, the trailer
            # was read into the block and the call hung until its timeout. The parse check
            # above guarantees the command is complete, so this line only ends it.
            self._proc.stdin.write("\n")
        self._proc.stdin.write(self._trailer())
        self._proc.stdin.flush()

        interrupted = False
        timed_out = False
        aborted = False
        exit_code: Optional[int] = None
        lines: list[str] = []

        while True:
            if self._abort.is_set():
                # User Stop: reuse the deadline path this tick (interrupt-and-resync on
                # POSIX, decisive shell kill on Windows) instead of waiting out the timeout.
                aborted = True
                deadline = time.monotonic()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if self._is_windows:
                    # PowerShell has no reliable "interrupt one command, keep the REPL"
                    # primitive, so don't try to resync — kill the shell tree decisively.
                    # The next run() respawns in the last cwd (session continues).
                    timed_out = True
                    self.close()
                    break
                if not interrupted:
                    # First deadline: interrupt the running command and keep reading
                    # until ITS marker arrives, so the stream stays in sync for the
                    # next command. SIGINT makes the command exit and the trailer
                    # printf emit the marker.
                    interrupted = True
                    timed_out = True
                    self._interrupt()
                    deadline = time.monotonic() + 3.0  # grace to resync on the marker
                    continue
                # Grace expired and still no marker: the shell is wedged. Hard-kill
                # so future commands don't desync (session state is lost).
                self.close()
                break
            try:
                item = self._queue.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                continue
            if item is None:
                break  # shell died
            if self._marker in item:
                exit_code = _parse_exit_code(item, self._marker)
                cwd = _parse_cwd(item, self._marker)
                if cwd:
                    self.cwd = cwd
                break
            lines.append(item)

        output = "".join(lines)
        truncated = len(output) > self.max_output_chars
        if truncated:
            # Keep the TAIL: builds and test runners put the verdict at the end.
            output = output[-self.max_output_chars :]
        return self._result(
            command,
            exit_code,
            output,
            timed_out=timed_out,
            truncated=truncated,
            error="interrupted by user" if aborted else None,
        )

    def _powershell_parse_check(
        self, command: str, deadline: float
    ) -> Optional[dict[str, Any]]:
        """Parse `command` in the running PowerShell before it is sent. Returns None when it
        parses (the caller runs it), else the finished result: exit code 1 and PowerShell's
        own error text, the same text and code `powershell -Command` gives. The command
        travels as base64, so no quoting in it can break the check line; the check's
        variables are removed again so the session never sees them.

        When the command parses, the same line also clears `$LASTEXITCODE`, so the trailer
        reads only a native program that ran in THIS command. Before, a failing cmdlet
        reported the code of a native program from an earlier call (`cmd /c exit 3`, then
        a failed `Get-Item`, said 3). Like bash, where the trailer's `printf` resets `$?`,
        a later call no longer sees the previous call's code; each result carries its own."""
        assert self._proc.stdin is not None
        encoded = base64.b64encode(command.encode("utf-8")).decode("ascii")
        self._proc.stdin.write(
            "$__cwSrc=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String("
            f"'{encoded}'));$__cwErr=$null;"
            "$null=[Management.Automation.Language.Parser]::ParseInput("
            "$__cwSrc,[ref]$null,[ref]$__cwErr);$__cwN=@($__cwErr).Count;"
            "if($__cwN){(New-Object Management.Automation.ParseException (,$__cwErr)).Message}"
            "else{$global:LASTEXITCODE=$null};"
            "Remove-Variable __cwSrc,__cwErr -ErrorAction Ignore;"
            f'"`n{self._parse_marker} $__cwN";Remove-Variable __cwN -ErrorAction Ignore\n'
        )
        self._proc.stdin.flush()

        lines: list[str] = []
        while True:
            aborted = self._abort.is_set()
            remaining = deadline - time.monotonic()
            if aborted or remaining <= 0:
                # Same as a command that overran on Windows: kill the shell, the next
                # run() respawns it in the last cwd.
                self.close()
                return self._result(
                    command,
                    None,
                    "",
                    timed_out=not aborted,
                    error="interrupted by user" if aborted else None,
                )
            try:
                item = self._queue.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                continue
            if item is None:
                return self._result(
                    command, None, "".join(lines), timed_out=False, error="shell exited"
                )
            if self._parse_marker in item:
                count = _parse_exit_code(item, self._parse_marker)
                break
            lines.append(item)
        if not count:
            return None
        # A parse error is the command failing, not the tool: like bash's syntax error,
        # it is a non-zero exit code with the shell's message as the output.
        return self._result(command, 1, "".join(lines).strip("\n") + "\n", timed_out=False)

    def interrupt_now(self) -> None:
        """User Stop: make an in-flight foreground `run()` bail on its next read tick
        (≤0.5s). Thread-safe; a no-op when nothing is running. Background tasks are
        left alone — they're explicitly fire-and-forget; a `shell_task_output` wait on
        one returns early."""
        self._interrupts += 1
        self._abort.set()

    # -- background tasks ---------------------------------------------------------
    def run_background(self, command: str) -> dict[str, Any]:
        self._bg_counter += 1
        task_id = f"bg-{self._bg_counter}"
        try:
            task = _BackgroundTask(task_id, command, self.cwd, self._env)
        except OSError as exc:
            return {"error": f"failed to start background task: {exc}"}
        self._bg_tasks[task_id] = task
        return {
            "task_id": task_id,
            "command": _echo(command),
            "status": "running",
            "note": "use shell_task_output to read its output (wait_seconds=N to wait for "
            "it to exit or print more), shell_task_kill to stop it",
        }

    def background_output(self, task_id: str, wait_seconds: float = 0) -> dict[str, Any]:
        task = self._bg_tasks.get(task_id)
        if task is None:
            return {"error": f"unknown task: {task_id}"}
        # Wait (bounded) until the task exits or prints something new. Without this a
        # model whose next step depends on the task has to poll, and every poll is a
        # full model call. A sleep via run_shell is the only alternative and cannot
        # return early. Capped at the shell's own ceiling so a tool call never outlives
        # what run_shell would allow; a user Stop ends the wait within one tick.
        started = time.monotonic()
        interrupts = self._interrupts
        try:
            wait = float(wait_seconds or 0)
        except (TypeError, ValueError):
            wait = 0.0
        deadline = started + max(0.0, min(wait, _MAX_TIMEOUT))
        while time.monotonic() < deadline:
            if (
                task.proc.poll() is not None
                or task.has_new()
                or self._interrupts != interrupts
            ):
                break
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        if task.proc.poll() is not None:
            task.drain(0.5)
        output = task.read_new()
        truncated = len(output) > self.max_output_chars
        if truncated:
            output = output[-self.max_output_chars :]
        exit_code = task.proc.poll()
        return {
            "task_id": task_id,
            "status": "running" if exit_code is None else "exited",
            "exit_code": exit_code,
            "output": output,
            "truncated": truncated,
            "waited_seconds": round(time.monotonic() - started, 1),
        }

    def background_kill(self, task_id: str) -> dict[str, Any]:
        task = self._bg_tasks.get(task_id)
        if task is None:
            return {"error": f"unknown task: {task_id}"}
        task.kill()
        try:
            task.proc.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return {
            "task_id": task_id,
            "status": "running" if task.proc.poll() is None else "killed",
            "exit_code": task.proc.poll(),
        }

    def _trailer(self) -> str:
        """Command appended after each user command. Emits one line `<marker> <exit> <cwd>`
        parsed by `_parse_exit_code` / `_parse_cwd`. Reads the exit status of the *preceding*
        command, so it must run as its own statement right after it."""
        if self._is_windows:
            # PowerShell: `$?` is the success bool; `$LASTEXITCODE` is the exit code of the
            # last native program in this command (cleared before it, see
            # `_powershell_parse_check`). Success → 0; else the program's code, falling back
            # to 1.
            return (
                f'"`n{self._marker} '
                f"$(if ($?) {{0}} else {{ if ($LASTEXITCODE) {{$LASTEXITCODE}} else {{1}} }}) "
                f'$($PWD.Path)"\n'
            )
        return f'printf "\\n%s %s %s\\n" "{self._marker}" "$?" "$PWD"\n'

    def _interrupt(self) -> None:
        # Interrupt the running command, not the shell itself, so the session survives; the
        # queued trailer then emits the marker and the stream resyncs.
        if self._proc is None:
            return  # nothing has run yet — no shell to interrupt
        if self._is_windows:
            # Ctrl-Break to the child's process group (best-effort). If the marker never
            # resyncs, run()'s grace timeout hard-closes the shell.
            try:
                self._proc.send_signal(signal.CTRL_BREAK_EVENT)
            except (OSError, ValueError):
                pass
            return
        try:
            found = subprocess.run(
                ["pgrep", "-P", str(self._proc.pid)],
                capture_output=True,
                text=True,
                **procutil.popen_kwargs(),
            )
            for pid in found.stdout.split():
                try:
                    os.kill(int(pid), signal.SIGINT)
                except (ProcessLookupError, ValueError, OSError):
                    pass
        except (FileNotFoundError, OSError):
            pass

    def interrupt(self) -> None:
        self._interrupt()

    def close(self) -> None:
        if self._proc is None:
            return  # never spawned — nothing to reap
        if self._is_windows:
            # Kill the whole tree — a timed-out command may have spawned children that
            # `terminate()` (the shell only) would orphan. Then reap so `poll()` reliably
            # reports the exit, which the next run()'s respawn check depends on.
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(self._proc.pid)],
                    capture_output=True,
                    **procutil.popen_kwargs(),
                )
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                self._proc.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                pass
            return
        try:
            self._proc.terminate()
        except (ProcessLookupError, OSError):
            pass

    def _result(
        self, command, exit_code, output, *, timed_out, truncated=False, error=None
    ):
        result = {
            # Echoed back only far enough to identify WHICH call this is. The command is
            # already in the assistant message's `tool_calls[].arguments`, verbatim and
            # in full, so a complete echo stores the text twice in history and re-sends
            # both copies on every later round trip — and the cost scales with the worst
            # case, a heredoc or an inline script.
            "command": _echo(command),
            "cwd": self.cwd,
            "exit_code": exit_code,
            "output": output,
            "timed_out": timed_out,
            "truncated": truncated,
        }
        if error:
            result["error"] = error
        return result


def _parse_exit_code(line: str, marker: str) -> Optional[int]:
    parts = line.strip().split()
    try:
        return int(parts[parts.index(marker) + 1])
    except (ValueError, IndexError):
        return None


def _parse_cwd(line: str, marker: str) -> Optional[str]:
    parts = line.strip().split()
    try:
        return " ".join(parts[parts.index(marker) + 2 :]) or None
    except (ValueError, IndexError):
        return None


_RUN_SHELL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "run_shell",
        "description": (
            "Run a shell command in the persistent session (cwd and env persist across "
            "calls). Output longer than the limit keeps the END (where test/build verdicts "
            "are). Set run_in_background for processes you don't need to wait for, like dev "
            "servers, and check them with shell_task_output. If your next step depends on "
            "the process finishing, use shell_task_output with wait_seconds rather than "
            "polling."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The command to run.",
                },
                "description": {
                    "type": "string",
                    "description": (
                        "Short human-readable summary of what the command does (e.g. "
                        "'Install dependencies'), shown in approval prompts and logs."
                    ),
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": (
                        f"Max seconds to wait (default {int(_DEFAULT_TIMEOUT)}, "
                        f"max {int(_MAX_TIMEOUT)}). Ignored for background tasks."
                    ),
                },
                "run_in_background": {
                    "type": "boolean",
                    "description": (
                        "Run detached and return a task_id immediately instead of waiting. "
                        "Use for servers, watchers, and very long builds."
                    ),
                },
            },
            "required": ["command"],
        },
    },
}

_TASK_OUTPUT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "shell_task_output",
        "description": (
            "Read NEW output (since the last read) from a background task started with "
            "run_shell run_in_background=true, plus its status and exit code. By default "
            "returns at once. Pass wait_seconds to block until the task exits or prints "
            "something new, up to that many seconds - use it when your next step depends "
            "on the task finishing, instead of calling this repeatedly."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "The task_id returned by run_shell.",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": (
                        f"Wait up to this many seconds (max {int(_MAX_TIMEOUT)}) for the "
                        "task to exit or print new output; returns as soon as either "
                        "happens. Default 0: return immediately."
                    ),
                },
            },
            "required": ["task_id"],
        },
    },
}

_TASK_KILL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "shell_task_kill",
        "description": "Stop a background task started with run_shell run_in_background=true.",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "The task_id returned by run_shell.",
                }
            },
            "required": ["task_id"],
        },
    },
}


def shell_tools(executor: Executor) -> list:
    """Return the shell tools (`run_shell` + background-task helpers) bound to a
    persistent executor."""

    def run_shell(
        command: str,
        description: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        run_in_background: bool = False,
    ) -> dict:
        # `description` is not used here on purpose: it rides along in the call arguments
        # so approval prompts and the audit log can show intent, not just the raw command.
        if run_in_background:
            return executor.run_background(command)
        timeout = None
        if isinstance(timeout_seconds, (int, float)) and timeout_seconds > 0:
            timeout = min(float(timeout_seconds), _MAX_TIMEOUT)
        return executor.run(command, timeout=timeout)

    def shell_task_output(task_id: str, wait_seconds: Optional[int] = None) -> dict:
        wait = 0.0
        if isinstance(wait_seconds, (int, float)) and wait_seconds > 0:
            wait = min(float(wait_seconds), _MAX_TIMEOUT)
        return executor.background_output(task_id, wait_seconds=wait)

    def shell_task_kill(task_id: str) -> dict:
        return executor.background_kill(task_id)

    wrapped_run = ai.tool(
        run_shell,
        metadata=ai.ToolMetadata(
            category="shell",
            risk_level="high",
            capabilities=["run_command"],
            requires_approval=True,
        ),
    )
    wrapped_run.__coworker_schema__ = _RUN_SHELL_SCHEMA
    wrapped_output = ai.tool(
        shell_task_output,
        metadata=ai.ToolMetadata(
            category="shell",
            risk_level="low",
            capabilities=["run_command"],
            requires_approval=False,
        ),
    )
    wrapped_output.__coworker_schema__ = _TASK_OUTPUT_SCHEMA
    wrapped_kill = ai.tool(
        shell_task_kill,
        metadata=ai.ToolMetadata(
            category="shell",
            risk_level="low",
            capabilities=["run_command"],
            requires_approval=False,
        ),
    )
    wrapped_kill.__coworker_schema__ = _TASK_KILL_SCHEMA
    return [wrapped_run, wrapped_output, wrapped_kill]
