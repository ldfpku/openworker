"""Project identity — the key under boards and workspace memory, plus user names.

Twentieth-pass ladder (agent-teams-design.md): an explicit per-session binding
beats derivation; derivation prefers the git repo (all worktrees of one repo
collapse to one project); a plain folder falls back to its resolved path — the
status-quo key. Resolution happens at discrete moments (engine build, root
grant); nothing watches the filesystem.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from . import procutil
from .gitprobe import TTLCache

NAME_KINDS = ("memory", "board")
MAX_NAME_CHARS = 60

_UNSET: Any = object()
_BAD_DIRNAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RUN = re.compile(r"\s+")
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_project_dirname(name: str, *, max_chars: int = MAX_NAME_CHARS) -> str:
    """Turn a user-facing project display name into a safe single-segment directory name."""
    cleaned = _BAD_DIRNAME_CHARS.sub(" ", str(name or ""))
    cleaned = _WHITESPACE_RUN.sub(" ", cleaned).strip(" .")
    if not cleaned:
        return "project"
    cleaned = cleaned[:max_chars].strip(" .")
    if not cleaned:
        return "project"
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED:
        cleaned = f"{cleaned}-dir"
    return cleaned


@dataclass
class ProjectRecord:
    project_id: str
    name: str
    path: str
    project_key: str
    default_agent: Optional[str] = None
    instructions: Optional[str] = None
    pinned: bool = False
    archived: bool = False
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "name": self.name,
            "path": self.path,
            "project_key": self.project_key,
            "default_agent": self.default_agent,
            "instructions": self.instructions,
            "pinned": self.pinned,
            "archived": self.archived,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _row_to_project(row: sqlite3.Row | tuple[Any, ...]) -> ProjectRecord:
    if isinstance(row, sqlite3.Row):
        return ProjectRecord(
            project_id=row["project_id"],
            name=row["name"],
            path=row["path"],
            project_key=row["project_key"],
            default_agent=row["default_agent"],
            instructions=row["instructions"],
            pinned=bool(row["pinned"]),
            archived=bool(row["archived"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
    return ProjectRecord(
        project_id=row[0],
        name=row[1],
        path=row[2],
        project_key=row[3],
        default_agent=row[4],
        instructions=row[5],
        pinned=bool(row[6]),
        archived=bool(row[7]),
        created_at=row[8],
        updated_at=row[9],
    )


def _norm_path_str(path: str | Path) -> str:
    p = Path(path).expanduser()
    try:
        return str(p.resolve())
    except OSError:
        return str(p)


class ProjectsStore:
    """First-class persisted projects: display name decoupled from physical folder path.
    Shares the conversation DB connection and lock so migrations and session links stay atomic."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._conn = conn
        self._lock = lock
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    project_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    path TEXT NOT NULL,
                    project_key TEXT NOT NULL,
                    default_agent TEXT,
                    instructions TEXT,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    archived INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_projects_key ON projects (project_key);
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    name TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            self._conn.commit()

    def has_migration(self, name: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = ?", (name,)
            ).fetchone()
        return row is not None

    def mark_migration(self, name: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (name) VALUES (?)", (name,)
            )
            self._conn.commit()

    def list(self, *, include_archived: bool = True) -> list[ProjectRecord]:
        with self._lock:
            if include_archived:
                rows = self._conn.execute(
                    "SELECT project_id, name, path, project_key, default_agent, instructions, "
                    "pinned, archived, created_at, updated_at FROM projects "
                    "ORDER BY pinned DESC, updated_at DESC, created_at DESC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT project_id, name, path, project_key, default_agent, instructions, "
                    "pinned, archived, created_at, updated_at FROM projects "
                    "WHERE archived = 0 ORDER BY pinned DESC, updated_at DESC, created_at DESC"
                ).fetchall()
        return [_row_to_project(r) for r in rows]

    def get(self, project_id: str) -> Optional[ProjectRecord]:
        if not project_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT project_id, name, path, project_key, default_agent, instructions, "
                "pinned, archived, created_at, updated_at FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
        return _row_to_project(row) if row is not None else None

    def find_by_path(self, path: str | Path, *, include_archived: bool = True) -> Optional[ProjectRecord]:
        if not path:
            return None
        norm = _norm_path_str(path)
        norm_cmp = norm.lower()
        key = project_key(norm)
        key_cmp = key.lower()
        for proj in self.list(include_archived=include_archived):
            if _norm_path_str(proj.path).lower() == norm_cmp:
                return proj
        for proj in self.list(include_archived=include_archived):
            if _norm_path_str(proj.project_key).lower() == key_cmp:
                return proj
        return None

    def find_by_key(self, key: str, *, include_archived: bool = False) -> Optional[ProjectRecord]:
        if not key:
            return None
        key_cmp = _norm_path_str(key).lower()
        for proj in self.list(include_archived=include_archived):
            if _norm_path_str(proj.project_key).lower() == key_cmp:
                return proj
        return None

    def create(
        self,
        name: str,
        path: str | Path,
        *,
        default_agent: Optional[str] = None,
        instructions: Optional[str] = None,
        project_id: Optional[str] = None,
        updated_at: Optional[str] = None,
    ) -> ProjectRecord:
        clean_name = " ".join(str(name or "").split())[:MAX_NAME_CHARS]
        if not clean_name:
            raise ValueError("项目名称不能为空")
        norm_path = _norm_path_str(path)
        pkey = project_key(norm_path)
        pid = project_id or f"proj_{uuid.uuid4().hex[:12]}"
        clean_agent = (default_agent or "").strip() or None
        clean_instr = (instructions or "").strip() or None
        with self._lock:
            if updated_at:
                self._conn.execute(
                    "INSERT INTO projects (project_id, name, path, project_key, default_agent, "
                    "instructions, pinned, archived, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 0, 0, CURRENT_TIMESTAMP, ?)",
                    (pid, clean_name, norm_path, pkey, clean_agent, clean_instr, updated_at),
                )
            else:
                self._conn.execute(
                    "INSERT INTO projects (project_id, name, path, project_key, default_agent, "
                    "instructions, pinned, archived, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 0, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                    (pid, clean_name, norm_path, pkey, clean_agent, clean_instr),
                )
            self._conn.commit()
        created = self.get(pid)
        assert created is not None
        return created

    def update(
        self,
        project_id: str,
        *,
        name: Any = _UNSET,
        path: Any = _UNSET,
        default_agent: Any = _UNSET,
        instructions: Any = _UNSET,
        pinned: Any = _UNSET,
        archived: Any = _UNSET,
        touch: bool = True,
    ) -> Optional[ProjectRecord]:
        sets: list[str] = []
        params: list[Any] = []
        if name is not _UNSET:
            clean_name = " ".join(str(name or "").split())[:MAX_NAME_CHARS]
            if not clean_name:
                raise ValueError("项目名称不能为空")
            sets.append("name = ?")
            params.append(clean_name)
        if path is not _UNSET:
            norm_path = _norm_path_str(path)
            sets.append("path = ?")
            params.append(norm_path)
            sets.append("project_key = ?")
            params.append(project_key(norm_path))
        if default_agent is not _UNSET:
            sets.append("default_agent = ?")
            params.append((str(default_agent).strip() or None) if default_agent else None)
        if instructions is not _UNSET:
            sets.append("instructions = ?")
            params.append((str(instructions).strip() or None) if instructions else None)
        if pinned is not _UNSET:
            sets.append("pinned = ?")
            params.append(1 if pinned else 0)
        if archived is not _UNSET:
            sets.append("archived = ?")
            params.append(1 if archived else 0)
        if not sets:
            return self.get(project_id)
        if touch:
            sets.append("updated_at = CURRENT_TIMESTAMP")
        params.append(project_id)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE projects SET {', '.join(sets)} WHERE project_id = ?",
                params,
            )
            self._conn.commit()
        return self.get(project_id) if cur.rowcount > 0 else None

    def touch(self, project_id: str) -> None:
        if not project_id:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE projects SET updated_at = CURRENT_TIMESTAMP WHERE project_id = ?",
                (project_id,),
            )
            self._conn.commit()

    def delete(self, project_id: str) -> bool:
        """Remove the project DB entry only — never touches any directory or file on disk."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM projects WHERE project_id = ?", (project_id,)
            )
            self._conn.commit()
        return cur.rowcount > 0

# resolve_memory_key / resolve_board_space run on every engine build, and the draft
# re-target path rebuilds on every coworker and folder pick (audit 2026-09-13). A folder's
# repo does not change between two clicks; the short TTL is what keeps `git init` in a
# folder the user is looking at from staying invisible for the rest of the process.
_COMMON_DIR_CACHE = TTLCache()


def _git_common_dir(workspace: Path) -> Optional[Path]:
    # Callers pass an already-resolved path (project_key resolves first), so the string is
    # a stable key.
    return _COMMON_DIR_CACHE.get(str(workspace), lambda: _git_common_dir_uncached(workspace))


def _git_common_dir_uncached(workspace: Path) -> Optional[Path]:
    try:
        out = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--git-common-dir"],
            # git emits UTF-8 paths on every platform, but text=True decodes with the
            # LOCALE codec — cp936 on zh-CN Windows. A project folder with Chinese in its
            # name came back as mojibake, and this path feeds project_key(), so the memory
            # and board bindings keyed off it silently pointed at a garbled identity.
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            **procutil.popen_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    raw = out.stdout.strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = workspace / p
    try:
        return p.resolve()
    except OSError:
        return None


def project_key(workspace: str | Path) -> str:
    """Derive the project key for a directory. Git repo → the repo directory
    (common-dir's parent — shared by every worktree); otherwise the resolved
    path. Never raises; a missing directory just resolves as a path."""
    ws = Path(workspace).expanduser()
    try:
        ws = ws.resolve()
    except OSError:
        ws = Path(str(workspace))
    if ws.is_dir():
        common = _git_common_dir(ws)
        if common is not None:
            # Normal layout: <repo>/.git → key is <repo>. Bare/odd layouts keep
            # the common dir itself — still one stable key per repo.
            return str(common.parent if common.name == ".git" else common)
    return str(ws)


def project_label(key: str, *, home: Optional[str] = None) -> dict[str, Any]:
    """Display info for a derived key. kind 'git' when the key currently looks
    like a repo (has a .git); label rules per UX-044: git = repo folder name,
    folder = ~-collapsed path (the GUI trims to the last 3 segments)."""
    p = Path(key)
    is_git = (p / ".git").exists()
    full = key
    h = home or str(Path.home())
    shown = key
    # Compare via Path, not raw string prefixing: on Windows `key`/`h` are
    # backslash-separated (and may differ in drive-letter case), so a literal
    # ``shown.startswith(h + "/")`` never matches there. The collapsed label
    # itself always uses "/" — that's the display convention on every platform.
    try:
        key_path = Path(key)
        home_path = Path(h)
        if key_path == home_path:
            shown = "~"
        else:
            shown = "~/" + key_path.relative_to(home_path).as_posix()
    except ValueError:
        pass  # key isn't under home — leave shown as the original key
    return {
        "kind": "git" if is_git else "folder",
        "label": p.name if is_git else shown,
        "full": full,
    }


class ProjectNames:
    """User-given names for memories and boards — aliases over project keys.
    One table in the session DB; a name never moves data, it only points."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._conn = conn
        self._lock = lock
        with self._lock:
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS project_names (
                    kind TEXT NOT NULL, name TEXT NOT NULL, key TEXT NOT NULL,
                    last_used_at TEXT NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (kind, name)
                )"""
            )
            self._conn.commit()

    def name_current(self, kind: str, name: str, key: str) -> dict[str, Any]:
        name = (name or "").strip()[:MAX_NAME_CHARS]
        if kind not in NAME_KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        if not name:
            raise ValueError("empty name")
        with self._lock:
            self._conn.execute(
                "INSERT INTO project_names (kind, name, key) VALUES (?, ?, ?) "
                "ON CONFLICT (kind, name) DO UPDATE SET key = excluded.key, "
                "last_used_at = datetime('now')",
                (kind, name, key),
            )
            self._conn.commit()
        return {"kind": kind, "name": name, "key": key}

    def resolve(self, kind: str, name: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT key FROM project_names WHERE kind = ? AND name = ?",
                (kind, name),
            ).fetchone()
        return row[0] if row else None

    def touch(self, kind: str, name: str) -> None:
        """Bump MRU when a binding is used."""
        with self._lock:
            self._conn.execute(
                "UPDATE project_names SET last_used_at = datetime('now') "
                "WHERE kind = ? AND name = ?",
                (kind, name),
            )
            self._conn.commit()

    def list(self, kind: str, *, limit: Optional[int] = None) -> list[dict[str, Any]]:
        q = (
            "SELECT name, key, last_used_at FROM project_names "
            "WHERE kind = ? ORDER BY last_used_at DESC, name"
        )
        args: list[Any] = [kind]
        if limit:
            q += " LIMIT ?"
            args.append(limit)
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        return [{"name": r[0], "key": r[1], "last_used_at": r[2]} for r in rows]

    def forget(self, kind: str, name: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM project_names WHERE kind = ? AND name = ?", (kind, name)
            )
            self._conn.commit()
        return cur.rowcount > 0


def resolve_memory_key(
    workspace: Optional[str],
    *,
    binding: Optional[str] = None,
    names: Optional["ProjectNames"] = None,
    memory_store: Any = None,
) -> Optional[str]:
    """The identity ladder for memory: explicit binding > git > path. Applies the
    one-time path→git re-key as a read-path side effect (idempotent: once moved,
    the path key has no rows left to move)."""
    if binding and names is not None:
        key = names.resolve("memory", binding)
        if key:
            names.touch("memory", binding)
            return key
    if not workspace:
        return None
    derived = project_key(workspace)
    path_key = str(Path(workspace).expanduser().resolve()) if Path(
        workspace
    ).expanduser().exists() else str(Path(workspace).expanduser())
    if memory_store is not None and derived != path_key:
        try:
            memory_store.rekey_workspace(path_key, derived)
        except Exception:
            pass
    return derived


def resolve_board_space(
    workspace: Optional[str],
    *,
    binding: Optional[str] = None,
    names: Optional["ProjectNames"] = None,
    team_store: Any = None,
) -> Optional[str]:
    """The identity ladder for the board space — same ladder, board collision
    rule: when both a path-keyed and a git-keyed space have events, the git key
    wins and the path space stays dormant (rekey_space refuses; nothing merges)."""
    if binding and names is not None:
        key = names.resolve("board", binding)
        if key:
            names.touch("board", binding)
            return key
    if not workspace:
        return None
    derived = project_key(workspace)
    path_key = str(Path(workspace).expanduser().resolve()) if Path(
        workspace
    ).expanduser().exists() else str(Path(workspace).expanduser())
    if team_store is not None and derived != path_key:
        try:
            team_store.rekey_space(path_key, derived)
        except Exception:
            pass
    return derived


def project_presence(
    key: str, *, memory_store: Any = None, team_store: Any = None
) -> dict[str, int]:
    """What already exists under a project key — feeds the grant-time notice.
    Counts only; the notice is a pointer, never content."""
    memories = 0
    items = 0
    if memory_store is not None:
        try:
            memories = len(memory_store.list(workspace=key))
        except Exception:
            pass
    if team_store is not None:
        try:
            # A cheap existence probe that needs no actor: any event under the key.
            items = team_store.event_count(key)
        except Exception:
            pass
    return {"memories": memories, "board_items": items}
