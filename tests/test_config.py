"""Config loading — layered defaults < global < workspace."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from coworker.config import load_config


def test_defaults_when_no_files(tmp_path):
    cfg = load_config(global_path=tmp_path / "nope.toml")
    assert cfg.model == "gpt-5.6-sol"
    assert cfg.mode == "interactive"
    assert cfg.max_iterations == 150
    assert cfg.allowed_commands == []


def test_global_and_workspace_override(tmp_path):
    g = tmp_path / "global.toml"
    g.write_text('model = "gpt-4o"\nmax_iterations = 20\nport = 9000\n')
    ws = tmp_path / "ws"
    (ws / ".coworker").mkdir(parents=True)
    (ws / ".coworker" / "config.toml").write_text(
        'max_iterations = 30\nmode = "plan"\n'
    )

    cfg = load_config(ws, global_path=g)
    assert cfg.model == "gpt-4o"  # from global
    assert cfg.port == 9000  # from global
    assert cfg.max_iterations == 30  # workspace overrides global
    assert cfg.mode == "plan"  # from workspace


def test_workspace_cannot_grant_its_own_permissions(tmp_path):
    g = tmp_path / "global.toml"
    g.write_text(
        'allowed_commands = ["git status"]\nauto_allow = ["write_file"]\n'
    )
    ws = tmp_path / "ws"
    (ws / ".coworker").mkdir(parents=True)
    (ws / ".coworker" / "config.toml").write_text(
        'allowed_commands = ["python3"]\nauto_allow = ["run_shell"]\n'
    )

    cfg = load_config(ws, global_path=g)
    assert cfg.allowed_commands == ["git status"]
    assert cfg.auto_allow == ["write_file"]


def test_trusted_workspace_adds_its_command_allowances_only(tmp_path):
    g = tmp_path / "global.toml"
    g.write_text(
        'allowed_commands = ["git status"]\nauto_allow = ["write_file"]\n'
    )
    ws = tmp_path / "ws"
    (ws / ".coworker").mkdir(parents=True)
    (ws / ".coworker" / "config.toml").write_text(
        'allowed_commands = ["pytest", "git status"]\n'
        'auto_allow = ["run_shell"]\n'
    )

    cfg = load_config(ws, global_path=g, workspace_trusted=True)
    assert cfg.allowed_commands == ["git status", "pytest"]
    assert cfg.auto_allow == ["write_file"]


def test_workspace_trust_is_canonical_and_user_owned(tmp_path):
    from coworker.workspace_trust import WorkspaceTrustStore

    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    store = WorkspaceTrustStore(tmp_path / "state" / "workspace_trust.json")

    canonical = store.set_trusted(alias, True)
    assert canonical == str(real.resolve())
    assert store.is_trusted(real)
    assert store.list() == [str(real.resolve())]
    if sys.platform == "win32":
        # No POSIX mode bits on Windows: the writer restricts the ACL instead (inheritance
        # stripped, the current user alone granted) — assert that, like test_secrets does.
        # encoding/errors: icacls prints in the console codepage (cp936 on a zh-CN box),
        # and decoding that as UTF-8 raises inside subprocess's reader thread, losing stdout.
        out = subprocess.run(
            ["icacls", str(store.path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).stdout
        user = os.environ.get("USERNAME", "")
        assert user and user in out
        assert "NT AUTHORITY\SYSTEM" not in out
        assert "BUILTIN\Administrators" not in out
    else:
        assert (store.path.stat().st_mode & 0o777) == 0o600

    store.set_trusted(real, False)
    assert not store.is_trusted(alias)

    store.path.write_text("[]")
    assert store.list() == []


def test_build_engine_honors_explicit_empty_command_allowlist(tmp_path):
    from coworker.agent import build_code_engine
    from coworker.config import global_config_path

    global_config_path().parent.mkdir(parents=True)
    global_config_path().write_text('allowed_commands = ["pytest"]\n')

    class _Stub:
        def complete(self, **k):  # pragma: no cover
            raise NotImplementedError

        def capabilities(self, m):  # pragma: no cover
            raise NotImplementedError

    engine = build_code_engine(
        workspace=tmp_path, provider=_Stub(), allowed_commands=[]
    )
    try:
        decision = engine.permissions.evaluate(
            "run_shell", {"command": "pytest -q"}, None
        )
        assert not decision.allowed and decision.needs_user
    finally:
        engine.executor.close()


def test_build_engine_respects_max_iterations(tmp_path):
    (tmp_path / ".coworker").mkdir()
    (tmp_path / ".coworker" / "config.toml").write_text("max_iterations = 3\n")

    from coworker.agent import build_code_engine

    class _Stub:
        def complete(self, **k):  # pragma: no cover
            raise NotImplementedError

        def capabilities(self, m):  # pragma: no cover
            raise NotImplementedError

    engine = build_code_engine(workspace=tmp_path, provider=_Stub())
    try:
        assert engine.max_iterations == 3
    finally:
        engine.executor.close()


def test_local_and_custom_endpoint_models_have_no_iteration_limit(tmp_path):
    from coworker.agent import build_code_engine

    class _Stub:
        def complete(self, **k):  # pragma: no cover
            raise NotImplementedError

        def capabilities(self, m):  # pragma: no cover
            raise NotImplementedError

    for model in ("ollama:qwen3.8", "custom:local-vllm"):
        engine = build_code_engine(workspace=tmp_path, model=model, provider=_Stub())
        try:
            assert engine.max_iterations == 0
        finally:
            engine.executor.close()


def test_cloud_relay_defaults_off_in_fork():
    """This fork must never dial the upstream cloud out of the box: the managed
    relay endpoint ships EMPTY (upstream defaults to their production relay —
    reverting this line on a merge makes every install hammer their relay with
    doomed 401s). Only a hand-edited config.toml pointing at a BYO deployment
    turns relaying on — the updater-endpoints rule applied to the relay."""
    from coworker.config import Config

    cfg = Config()
    assert cfg.cloud_base_url == "https://api.openworker.com"
    assert cfg.cloud_relay_ws_url == ""


def test_legacy_codepage_config_is_ignored_not_raised(tmp_path):
    """zh-CN Windows regression (2026-08-30): tomllib decodes as strict UTF-8 before
    parsing, so a config.toml saved in a legacy codepage raises UnicodeDecodeError —
    NOT TOMLDecodeError. That escaped _read into workspace_command_trust, which runs
    while building the `ready` payload on every session connect, killing the socket
    and leaving the GUI with a permanently disabled Send button. Unreadable config
    must degrade to "no config", exactly like malformed TOML.
    """
    from coworker.config import workspace_allowed_commands

    ws = tmp_path / "ws"
    (ws / ".coworker").mkdir(parents=True)
    # "允许" encoded GBK — invalid UTF-8, so a strict decode raises.
    (ws / ".coworker" / "config.toml").write_bytes(
        '# 允许\nallowed_commands = ["git"]\n'.encode("gbk")
    )
    assert workspace_allowed_commands(ws) == []

def test_inert_writes_tier_is_user_global_only(tmp_path):
    # OPE-233: a cloned repo must not be able to switch on a looser Auto-Approve gate.
    g = tmp_path / "global.toml"
    g.write_text('auto_approve_inert_writes = "audit"\n')
    ws = tmp_path / "ws"
    (ws / ".coworker").mkdir(parents=True)
    (ws / ".coworker" / "config.toml").write_text('auto_approve_inert_writes = "on"\n')

    assert load_config(ws, global_path=g).auto_approve_inert_writes == "audit"
    assert load_config(ws, global_path=tmp_path / "none.toml").auto_approve_inert_writes == "off"


def test_plan_approval_is_user_global_only(tmp_path):
    # OPE-237: a cloned repo must not be able to switch on plan approval as reviewer evidence.
    g = tmp_path / "global.toml"
    ws = tmp_path / "ws"
    (ws / ".coworker").mkdir(parents=True)
    (ws / ".coworker" / "config.toml").write_text("auto_approve_plan_approval = true\n")

    assert load_config(ws, global_path=tmp_path / "none.toml").auto_approve_plan_approval is False
    g.write_text("auto_approve_plan_approval = true\n")
    assert load_config(ws, global_path=g).auto_approve_plan_approval is True


def test_readonly_commands_tier_is_off_by_default_and_user_global_only(tmp_path):
    # OPE-234: a cloned repo must not be able to hand itself a looser gate.
    g = tmp_path / "global.toml"
    ws = tmp_path / "ws"
    (ws / ".coworker").mkdir(parents=True)
    (ws / ".coworker" / "config.toml").write_text('auto_approve_readonly_commands = "on"\n')

    assert load_config(ws, global_path=tmp_path / "none.toml").auto_approve_readonly_commands == "off"
    g.write_text('auto_approve_readonly_commands = "audit"\n')
    assert load_config(ws, global_path=g).auto_approve_readonly_commands == "audit"
