#!/usr/bin/env python3
"""Extract release highlights, summary, and tag message (docs/release-notes/<ver>.md or git log)."""

from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path

_LEADING_H1_RE = re.compile(r"\A#\s+[^\r\n]+(?:\r?\n)+")
_RELEASE_BUMP_RE = re.compile(
    r"\A(?:Prepare app release|release:\s*v?\d+\.\d+\.\d+)\b",
    re.IGNORECASE,
)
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


def _git_commit_subjects(repo_root: Path, tag: str) -> list[str]:
    prev = _previous_tag(repo_root, tag)
    # When preparing a release BEFORE tagging, `tag` may not exist yet; fall back to HEAD.
    target_check = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    end_ref = tag if target_check.returncode == 0 else "HEAD"
    rev_range = f"{prev}..{end_ref}" if prev else f"{end_ref}~10..{end_ref}"
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "log", rev_range, "--no-merges", "--format=%s"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return []
    subjects: list[str] = []
    for line in proc.stdout.splitlines():
        subj = line.strip()
        if not subj or _RELEASE_BUMP_RE.match(subj):
            continue
        subjects.append(subj)
    return subjects


def _git_commit_highlights(repo_root: Path, version: str, tag: str) -> str:
    subjects = _git_commit_subjects(repo_root, tag)
    if not subjects:
        return f"smjworker {version}"
    bullets = [f"- {subj}" for subj in subjects]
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


def extract_release_summary(
    repo_root: Path,
    *,
    version: str,
    tag: str | None = None,
    notes_dir: Path | None = None,
) -> str:
    """Return a concise one-line summary suitable for ShockerLoc-style `release: X.Y.Z <summary>`."""
    body = resolve_release_notes(
        repo_root,
        version=version,
        tag=tag,
        notes_dir=notes_dir,
        strip_heading=True,
    )
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(("#", "【", "-", "*")):
            continue
        if re.fullmatch(r"(?:smjworker|openworker)\s+v?\d+\.\d+\.\d+", line, re.IGNORECASE):
            continue
        cleaned = re.sub(r"\s+", " ", line).rstrip("。.；;！")
        if cleaned:
            return cleaned
    subjects = _git_commit_subjects(repo_root, tag or f"v{version}")
    if subjects:
        first = re.sub(r"^[a-z]+(?:\([^)]+\))?:\s*", "", subjects[0]).strip().rstrip("。.")
        if first:
            return first
    return ""


def format_release_commit_subject(version: str, summary: str) -> str:
    clean_summary = (summary or "").strip()
    return f"release: {version} {clean_summary}" if clean_summary else f"release: {version}"


def format_tag_message(
    repo_root: Path,
    *,
    version: str,
    tag: str | None = None,
    notes_dir: Path | None = None,
) -> str:
    summary = extract_release_summary(
        repo_root, version=version, tag=tag, notes_dir=notes_dir
    )
    subject = format_release_commit_subject(version, summary)
    body = resolve_release_notes(
        repo_root,
        version=version,
        tag=tag,
        notes_dir=notes_dir,
        strip_heading=True,
    )
    if body and body != f"smjworker {version}":
        return f"{subject}\n\n{body}"
    return subject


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
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--strip-heading", action="store_true")
    mode.add_argument("--commit-subject", action="store_true")
    mode.add_argument("--tag-message", action="store_true")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    if args.commit_subject:
        summary = extract_release_summary(
            args.repo_root,
            version=args.version,
            tag=args.tag,
            notes_dir=args.notes_dir,
        )
        text = format_release_commit_subject(args.version, summary)
    elif args.tag_message:
        text = format_tag_message(
            args.repo_root,
            version=args.version,
            tag=args.tag,
            notes_dir=args.notes_dir,
        )
    else:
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
