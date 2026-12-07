#!/usr/bin/env python3
"""Release gate: wait for the CI workflow's own verdict on the commit being released.

Why this exists: until 2.1.4 the Release workflow re-ran the whole CI suite itself
(`checks: uses: ./.github/workflows/ci.yml`). The commit it released had always been
tested already, by the CI run that the same `git push --atomic origin main vX` started,
so the release paid for a second copy of every job, and its one macOS job was a single
point of failure. v2.1.3 (2026-12-07) never shipped: GitHub's hosted macOS arm64 pool was
short of capacity, the release's copy of the WebKit lane was cancelled four times with
"not acquired by Runner ... after multiple attempts", and every re-run only put the same
job back into the same empty queue, while CI on main had passed that very commit.

The gate reads CI's push run(s) for the exact commit instead:

    some run completed with conclusion "success"   -> verified (exit 0, verified=true)
    some run still queued / running                -> keep waiting
    every run completed, none of them successful   -> fail (exit 1): re-run CI's failed
                                                      jobs, then this workflow's
    no run at all, after the grace period          -> unverified (exit 0, verified=false):
                                                      the workflow then runs ci.yml itself

The last case is Bump and tag's version commit: it is pushed with GITHUB_TOKEN, and such
a push starts no workflow, so no one else will ever test it.

Pull-request runs do not count: they test a merge commit, not this one.

All GitHub access goes through the `gh` CLI (CI: the GH_TOKEN env var). Log lines are
plain ASCII, like the other release scripts (a Chinese-locale Windows console is cp936).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from typing import Callable, Iterable, Sequence

VERIFIED = "verified"
PENDING = "pending"
FAILED = "failed"
NONE = "none"

_DONE = "completed"


def judge(runs: Iterable[dict]) -> str:
    """Classify CI's push runs for one commit. A success anywhere wins; then anything
    still in flight means wait; then any finished run means failed; else none."""
    runs = list(runs)
    if not runs:
        return NONE
    if any(r.get("status") == _DONE and r.get("conclusion") == "success" for r in runs):
        return VERIFIED
    if any(r.get("status") != _DONE for r in runs):
        return PENDING
    return FAILED


def describe(run: dict) -> str:
    state = run.get("conclusion") if run.get("status") == _DONE else run.get("status")
    return (
        f"run {run.get('id')} attempt {run.get('run_attempt', 1)} "
        f"on {run.get('head_branch')}: {state}  {run.get('html_url', '')}"
    )


def fetch_runs(repo: str, workflow: str, sha: str) -> list[dict]:
    """CI's push runs for this exact commit (newest first). Raises on a gh failure."""
    path = f"repos/{repo}/actions/workflows/{workflow}/runs?head_sha={sha}&event=push&per_page=100"
    proc = subprocess.run(
        ["gh", "api", path],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh api failed ({proc.returncode}): {proc.stderr.strip()[:300]}")
    runs = json.loads(proc.stdout).get("workflow_runs", [])
    # The query already filters by commit; keep the check so a wrong API answer cannot
    # let another commit's green run through.
    return [r for r in runs if r.get("head_sha") == sha]


def wait_for_ci(
    fetch: Callable[[], list[dict]],
    *,
    appear_grace: float,
    timeout: float,
    interval: float = 30.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> str:
    """Poll until CI's verdict is known. Returns VERIFIED, NONE or FAILED; a run still
    pending when `timeout` runs out comes back as PENDING. A failed fetch is retried
    until the deadline (the API's own hiccups must not sink a release)."""
    start = clock()
    last_seen: str | None = None
    while True:
        elapsed = clock() - start
        try:
            runs = fetch()
        except Exception as exc:  # noqa: BLE001 - any fetch failure is retried
            log(f"could not read CI runs yet: {exc}")
            runs = None
        if runs is not None:
            verdict = judge(runs)
            summary = "; ".join(describe(r) for r in runs) or "no CI run for this commit yet"
            if summary != last_seen:
                log(summary)
                last_seen = summary
            if verdict in (VERIFIED, FAILED):
                return verdict
            if verdict == NONE and elapsed >= appear_grace:
                return NONE
        if elapsed >= timeout:
            return PENDING
        sleep(interval)


def _write_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", required=True, help="owner/name")
    ap.add_argument("--sha", required=True, help="the commit being released")
    ap.add_argument("--workflow", default="ci.yml", help="CI workflow file name")
    ap.add_argument(
        "--appear-grace",
        type=float,
        default=300,
        help="seconds to wait for a CI run to show up before treating the commit as untested",
    )
    ap.add_argument("--timeout", type=float, default=5400, help="seconds to wait for CI to finish")
    ap.add_argument("--interval", type=float, default=30, help="seconds between polls")
    args = ap.parse_args(argv)

    print(f"waiting for {args.workflow} on {args.sha[:12]} in {args.repo}")
    verdict = wait_for_ci(
        lambda: fetch_runs(args.repo, args.workflow, args.sha),
        appear_grace=args.appear_grace,
        timeout=args.timeout,
        interval=args.interval,
    )
    if verdict == VERIFIED:
        print("CI passed on this commit: release may proceed")
        _write_output("verified", "true")
        return 0
    if verdict == NONE:
        print("::notice::no CI run for this commit; the release runs the CI suite itself")
        _write_output("verified", "false")
        return 0
    if verdict == FAILED:
        print(
            "::error::CI did not pass on this commit. If a job was cancelled because no "
            "runner picked it up, re-run CI's failed jobs; once CI is green, re-run this "
            "workflow's failed jobs (no new tag needed)."
        )
        return 1
    print(
        f"::error::CI was still running after {int(args.timeout // 60)} minutes (a job waiting "
        "for a runner?). Once CI is green, re-run this workflow's failed jobs."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
