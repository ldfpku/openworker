"""Tests for first-class project management, legacy migration, scratch safety,
project instructions injection, and in-app GitHub token configuration."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi.testclient import TestClient

from coworker.conversations import ConversationStore
from coworker.project import load_agents_md
from coworker.projects import sanitize_project_dirname
from coworker.secrets import SecretStore
from coworker.server.app import create_app
from coworker.server.manager import SessionManager
from coworker.sessions import SessionRecord
from coworker.skills.github import (
    GITHUB_TOKEN_SECRET_PROFILE,
    GitHubClient,
    resolve_github_token,
)


def _make_manager(tmp_path: Path, monkeypatch) -> SessionManager:
    state = tmp_path / "state"
    scratch = tmp_path / "scratch"
    state.mkdir(parents=True, exist_ok=True)
    scratch.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("COWORKER_STATE_DIR", str(state))
    monkeypatch.setenv("COWORKER_SCRATCH_BASE", str(scratch))
    return SessionManager(data_dir=state)


def test_sanitize_project_dirname():
    assert sanitize_project_dirname("2026 Q4 质量周报") == "2026 Q4 质量周报"
    assert sanitize_project_dirname('A/B:C*D?"<E>|') == "A B C D E"
    assert sanitize_project_dirname("   ...  ") == "project"
    assert sanitize_project_dirname("CON") == "CON-dir"
    assert len(sanitize_project_dirname("x" * 100)) == 60


def test_project_create_rename_decoupled_and_duplicate_guard(tmp_path: Path, monkeypatch):
    mgr = _make_manager(tmp_path, monkeypatch)

    # Auto-create mode creates under ~/OpenWorker/Projects with suffix on collision.
    r1 = mgr.create_project({"name": "质量周报", "mode": "auto"})
    assert r1["ok"] is True
    p1 = r1["project"]
    p1_dir = Path(p1["path"])
    assert p1_dir.is_dir()
    assert p1_dir.parent == mgr.projects_base().resolve()
    assert mgr.is_scratch_workspace(p1_dir) is False

    # Second project with same display name gets a distinct directory suffix (-2).
    r2 = mgr.create_project({"name": "质量周报", "mode": "auto"})
    assert r2["ok"] is True
    p2_dir = Path(r2["project"]["path"])
    assert p2_dir.is_dir()
    assert p2_dir != p1_dir
    assert p2_dir.name == "质量周报-2"

    # Rename updates display name ONLY — disk folder stays untouched.
    upd = mgr.update_project(p1["project_id"], {"name": "2026 Q4 质量周报"})
    assert upd["ok"] is True
    assert upd["project"]["name"] == "2026 Q4 质量周报"
    assert upd["project"]["path"] == str(p1_dir)
    assert p1_dir.is_dir()

    # Existing folder duplicate guard refuses creating a second project for the same folder.
    dup = mgr.create_project({"name": "重复项目", "mode": "existing", "path": str(p1_dir)})
    assert dup["ok"] is False
    assert dup["code"] == "duplicate_project"
    assert dup["existing"]["project_id"] == p1["project_id"]


def test_delete_project_never_deletes_disk_folder(tmp_path: Path, monkeypatch):
    mgr = _make_manager(tmp_path, monkeypatch)
    p = mgr.create_project({"name": "华北基地盘点", "mode": "auto"})["project"]
    p_dir = Path(p["path"])
    sentinel = p_dir / "重要报告.txt"
    sentinel.write_text("do not delete", encoding="utf-8")

    # Add two sessions inside the auto-created project directory.
    for sid in ("sess-a", "sess-b"):
        mgr.session_store.save(
            SessionRecord(
                session_id=sid,
                workspace=str(p_dir),
                model="m",
                mode="interactive",
                messages=[{"role": "user", "content": "hi"}],
                project_id=p["project_id"],
            )
        )

    # Deleting a session inside an auto-created project folder must NOT delete the folder.
    mgr.delete_session("sess-a")
    assert p_dir.is_dir()
    assert sentinel.read_text(encoding="utf-8") == "do not delete"

    # Removing project with delete_sessions=False keeps remaining session in Recent and keeps folder.
    res = mgr.delete_project(p["project_id"], delete_sessions=False)
    assert res["ok"] is True
    assert mgr.session_store.load("sess-b").project_id is None
    assert p_dir.is_dir()
    assert sentinel.exists()

    # Re-create and remove with delete_sessions=True: still NEVER deletes folder!
    p2 = mgr.create_project({"name": "华北基地盘点2", "mode": "existing", "path": str(p_dir)})["project"]
    mgr.session_store.set_project_id("sess-b", p2["project_id"])
    res2 = mgr.delete_project(p2["project_id"], delete_sessions=True)
    assert res2["ok"] is True
    assert mgr.session_store.load("sess-b") is None
    assert p_dir.is_dir()
    assert sentinel.exists()


def test_delete_real_scratch_session_still_cleans_scratch(tmp_path: Path, monkeypatch):
    mgr = _make_manager(tmp_path, monkeypatch)
    scratch_dir = Path(mgr.scratch_base()) / "sess-scratch-1"
    scratch_dir.mkdir(parents=True, exist_ok=True)
    (scratch_dir / "tmp.txt").write_text("temp", encoding="utf-8")
    assert mgr.is_scratch_workspace(scratch_dir) is True

    mgr.session_store.save(
        SessionRecord(
            session_id="sess-scratch-1",
            workspace=str(scratch_dir),
            model="m",
            mode="interactive",
            messages=[{"role": "user", "content": "hi"}],
        )
    )
    mgr.delete_session("sess-scratch-1")
    assert not scratch_dir.exists()


def test_move_session_and_save_temp_as_project(tmp_path: Path, monkeypatch):
    mgr = _make_manager(tmp_path, monkeypatch)
    proj = mgr.create_project({"name": "项目甲", "mode": "auto"})["project"]
    scratch_dir = Path(mgr.scratch_base()) / "sess-move-1"
    scratch_dir.mkdir(parents=True, exist_ok=True)
    (scratch_dir / "draft.md").write_text("hello", encoding="utf-8")

    mgr.session_store.save(
        SessionRecord(
            session_id="sess-move-1",
            workspace=str(scratch_dir),
            model="m",
            mode="interactive",
            messages=[{"role": "user", "content": "hi"}],
        )
    )
    # Move scratch session into project.
    mv = mgr.move_session_to_project("sess-move-1", proj["project_id"])
    assert mv["ok"] is True
    loaded = mgr.session_store.load("sess-move-1")
    assert loaded.project_id == proj["project_id"]
    assert loaded.workspace == proj["path"]

    # Move out back to Recent.
    mv_out = mgr.move_session_to_project("sess-move-1", None)
    assert mv_out["ok"] is True
    assert mgr.session_store.load("sess-move-1").project_id is None

    # Save temp session as a new auto-named project.
    temp_dir = Path(mgr.scratch_base()) / "sess-temp-1"
    temp_dir.mkdir(parents=True, exist_ok=True)
    (temp_dir / "report.xlsx").write_text("sheet", encoding="utf-8")
    mgr.session_store.save(
        SessionRecord(
            session_id="sess-temp-1",
            workspace=str(temp_dir),
            model="m",
            mode="interactive",
            messages=[{"role": "user", "content": "hi"}],
        )
    )
    saved = mgr.save_temp_as_project("sess-temp-1", mode="auto", name="临时转正项目")
    assert saved["ok"] is True
    assert saved["project"]["name"] == "临时转正项目"
    assert (Path(saved["path"]) / "report.xlsx").exists()
    assert mgr.session_store.load("sess-temp-1").project_id == saved["project"]["project_id"]


def test_legacy_project_migration_is_idempotent_and_inherits_alias(tmp_path: Path):
    base = tmp_path / "data"
    scratch = tmp_path / "scratch"
    repo = tmp_path / "my-repo"
    repo.mkdir(parents=True)
    (repo / ".git").mkdir()
    scratch_sess = scratch / "s-scratch"
    scratch_sess.mkdir(parents=True)

    store = ConversationStore(base)
    store.names().name_current("memory", "我的核心项目", str(repo.resolve()))
    store.save(
        SessionRecord(
            session_id="s-legacy-1",
            workspace=str(repo.resolve()),
            model="m",
            mode="interactive",
            messages=[{"role": "user", "content": "a"}],
            agent="code",
        )
    )
    store.save(
        SessionRecord(
            session_id="s-legacy-2",
            workspace=str(scratch_sess.resolve()),
            model="m",
            mode="interactive",
            messages=[{"role": "user", "content": "b"}],
            agent="cowork",
        )
    )

    is_scratch = lambda p: Path(p).resolve().is_relative_to(scratch.resolve())
    created = store.migrate_legacy_projects(is_scratch)
    assert created == 1
    projs = store.projects().list()
    assert len(projs) == 1
    assert projs[0].name == "我的核心项目"
    assert store.load("s-legacy-1").project_id == projs[0].project_id
    assert store.load("s-legacy-2").project_id is None

    # Second run is a no-op.
    assert store.migrate_legacy_projects(is_scratch) == 0
    store.close()


def test_load_agents_md_includes_project_instructions(tmp_path: Path):
    global_file = tmp_path / "global_AGENTS.md"
    global_file.write_text("GLOBAL RULE", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "AGENTS.md").write_text("REPO RULE", encoding="utf-8")

    block = load_agents_md(ws, global_path=global_file, project_instructions="使用北京时间")
    assert "<global AGENTS.md>\nGLOBAL RULE\n</global AGENTS.md>" in block
    assert "<project instructions>\n使用北京时间\n</project instructions>" in block
    assert "<project AGENTS.md>\nREPO RULE\n</project AGENTS.md>" in block
    assert block.index("GLOBAL RULE") < block.index("使用北京时间") < block.index("REPO RULE")


def test_github_token_priority_and_rest_api_no_leak(tmp_path: Path, monkeypatch):
    mgr = _make_manager(tmp_path, monkeypatch)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)

    assert resolve_github_token(mgr.secrets) == ("", "none")

    monkeypatch.setenv("GITHUB_TOKEN", "env-token-abc")
    assert resolve_github_token(mgr.secrets) == ("env-token-abc", "env")

    # Saved token overrides env var.
    mgr.secrets.put(GITHUB_TOKEN_SECRET_PROFILE, {"token": "saved-token-xyz"})
    assert resolve_github_token(mgr.secrets) == ("saved-token-xyz", "saved")
    client = GitHubClient(secrets=mgr.secrets)
    try:
        assert client.authenticated is True
    finally:
        client.close()

    # REST endpoints never echo plaintext token.
    app = create_app(mgr)
    api = TestClient(app)
    r_get = api.get("/v1/skills/github-token")
    assert r_get.status_code == 200
    assert r_get.json() == {"ok": True, "configured": True, "source": "saved"}
    assert "saved-token-xyz" not in r_get.text

    r_put = api.put("/v1/skills/github-token", json={"token": "new-saved-tok"})
    assert r_put.status_code == 200
    assert r_put.json() == {"ok": True, "configured": True, "source": "saved"}
    assert "new-saved-tok" not in r_put.text

    r_del = api.delete("/v1/skills/github-token")
    assert r_del.status_code == 200
    assert r_del.json() == {"ok": True, "configured": True, "source": "env"}

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    r_empty = api.get("/v1/skills/github-token")
    assert r_empty.json() == {"ok": True, "configured": False, "source": "none"}
