#!/usr/bin/env python3
"""Extract release highlights for a version (docs/release-notes/<ver>.md or git log)."""

from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path

_LEADING_H1_RE = re.compile(r"\A#\s+[^\r\n]+(?:\r?\n)+")
_RELEASE_BUMP_RE = re.compile(r"\APrepare app release\b", re.IGNORECASE)
_STABLE_TAG_RE = re.compile(r"\Av\d+\.\d+\.\d+\Z")


def strip_leading_heading(markdown: str) -> str:
    return _LEADING_H1_RE.sub("", (markdown or "").strip()).strip()


def _previous_tag(repo_root: Path, current_tag: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "tag", "--list", "v*", "--sort=-version:refname"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return None
    tags = [t.strip() for t in proc.stdout.splitlines() if _STABLE_TAG_RE.match(t.strip())]
    for tag in tags:
        if tag != current_tag:
            return tag
    return None


def _git_commit_highlights(repo_root: Path, version: str, tag: str) -> str:
    prev = _previous_tag(repo_root, tag)
    rev_range = f"{prev}..{tag}" if prev else f"{tag}~10..{tag}"
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "log", rev_range, "--no-merges", "--format=%s"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return f"smjworker {version}"
    bullets: list[str] = []
    for line in proc.stdout.splitlines():
        subj = line.strip()
        if not subj or _RELEASE_BUMP_RE.match(subj):
            continue
        bullets.append(f"- {subj}")
    if not bullets:
        return f"smjworker {version}"
    return f"# smjworker {version}\n\n" + "\n".join(bullets)


def resolve_release_notes(
    repo_root: Path,
    *,
    version: str,
    tag: str | None = None,
    notes_dir: Path | None = None,
    strip_heading: bool = False,
) -> str:
    effective_tag = tag or f"v{version}"
    folder = notes_dir or (repo_root / "docs" / "release-notes")
    note_file = folder / f"{version}.md"
    if note_file.is_file():
        raw = note_file.read_text(encoding="utf-8").strip()
    else:
        raw = _git_commit_highlights(repo_root, version, effective_tag)
    if strip_heading:
        cleaned = strip_leading_heading(raw)
        return cleaned or f"smjworker {version}"
    return raw or f"smjworker {version}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", required=True, help="bare version, e.g. 1.3.2")
    ap.add_argument("--tag", default=None, help="git tag, e.g. v1.3.2")
    ap.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
    )
    ap.add_argument("--notes-dir", type=Path, default=None)
    ap.add_argument("--strip-heading", action="store_true")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    text = resolve_release_notes(
        args.repo_root,
        version=args.version,
        tag=args.tag,
        notes_dir=args.notes_dir,
        strip_heading=args.strip_heading,
    )
    args.out.write_bytes((text + "\n").encode("utf-8"))
    print(f"wrote release notes to {args.out} ({len(text)} chars)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
