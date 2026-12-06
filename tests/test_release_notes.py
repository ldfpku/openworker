"""Tests for packaging/extract_release_notes.py and make_update_manifest.py --notes-file."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "_ow_extract_release_notes", _ROOT / "packaging" / "extract_release_notes.py"
)
assert _SPEC and _SPEC.loader
notes_mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(notes_mod)


def test_extract_release_notes_reads_version_markdown_and_strips_h1(tmp_path: Path):
    notes_dir = tmp_path / "release-notes"
    notes_dir.mkdir()
    (notes_dir / "1.3.2.md").write_text(
        "# smjworker 1.3.2\n\nSummary line.\n\n- Highlight A\n- Highlight B\n",
        encoding="utf-8",
    )
    full = notes_mod.resolve_release_notes(
        tmp_path, version="1.3.2", notes_dir=notes_dir, strip_heading=False
    )
    stripped = notes_mod.resolve_release_notes(
        tmp_path, version="1.3.2", notes_dir=notes_dir, strip_heading=True
    )
    assert full.startswith("# smjworker 1.3.2")
    assert stripped == "Summary line.\n\n- Highlight A\n- Highlight B"
    summary = notes_mod.extract_release_summary(
        tmp_path, version="1.3.2", notes_dir=notes_dir
    )
    assert summary == "Summary line"
    assert (
        notes_mod.format_release_commit_subject("1.3.2", summary)
        == "release: 1.3.2 Summary line"
    )
    tag_msg = notes_mod.format_tag_message(
        tmp_path, version="1.3.2", notes_dir=notes_dir
    )
    assert tag_msg == "release: 1.3.2 Summary line\n\nSummary line.\n\n- Highlight A\n- Highlight B"


def test_make_update_manifest_accepts_notes_file(tmp_path: Path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "OpenWorker-windows-setup.exe").write_bytes(b"exe")
    (dist / "OpenWorker-windows-setup.exe.sig").write_text("sig123\n", encoding="utf-8")
    notes_file = tmp_path / "notes.md"
    notes_file.write_text("【新增与改进】\n\n- 支持用时与速度显示\n", encoding="utf-8")
    out = dist / "latest.json"

    proc = subprocess.run(
        [
            sys.executable,
            str(_ROOT / "packaging" / "make_update_manifest.py"),
            "--version",
            "1.3.2",
            "--tag",
            "v1.3.2",
            "--repo",
            "ldfpku/openworker",
            "--dist",
            str(dist),
            "--out",
            str(out),
            "--notes",
            "smjworker 1.3.2",
            "--notes-file",
            str(notes_file),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    manifest = json.loads(out.read_text(encoding="utf-8"))
    assert manifest["version"] == "1.3.2"
    assert "支持用时与速度显示" in manifest["notes"]
