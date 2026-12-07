"""packaging/wait_for_ci.py — the Release workflow's gate on CI's verdict.

Written after v2.1.3 (2026-12-07) never shipped: the Release workflow re-ran CI itself,
its copy of the macOS WebKit job could not get a runner four times, and every re-run put
the same job back into the same empty queue, while CI on main had passed that commit.

Nothing here touches the network or the real `gh`: the gate takes its fetch function,
clock and sleep by injection, so a 90-minute wait costs no wall-clock time.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent

# The repo's `packaging/` is not the `packaging` PyPI distribution: load by path.
_spec = importlib.util.spec_from_file_location("_wait_for_ci", _REPO_ROOT / "packaging/wait_for_ci.py")
w = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(w)

SHA = "ab686092" + "0" * 32


def run(status="completed", conclusion="success", branch="main", run_id=1, sha=SHA):
    return {
        "id": run_id,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "head_branch": branch,
        "head_sha": sha,
        "run_attempt": 1,
        "html_url": f"https://github.com/o/r/actions/runs/{run_id}",
    }


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def scripted(*answers):
    """A fetch() that returns (or raises) each answer in turn, repeating the last."""
    answers = list(answers)
    calls = {"n": 0}

    def fetch():
        i = min(calls["n"], len(answers) - 1)
        calls["n"] += 1
        answer = answers[i]
        if isinstance(answer, Exception):
            raise answer
        return answer

    fetch.calls = calls
    return fetch


def gate(fetch, *, appear_grace=300, timeout=5400, interval=30):
    fc = FakeClock()
    logs: list[str] = []
    verdict = w.wait_for_ci(
        fetch,
        appear_grace=appear_grace,
        timeout=timeout,
        interval=interval,
        clock=fc.clock,
        sleep=fc.sleep,
        log=logs.append,
    )
    return verdict, fc, logs


# --- judge ----------------------------------------------------------------------------


def test_judge_no_runs_is_none():
    assert w.judge([]) == w.NONE


def test_judge_success_is_verified():
    assert w.judge([run()]) == w.VERIFIED


def test_judge_any_success_wins_over_a_failed_or_running_one():
    # The same commit pushed to main and to a branch: one green run is enough.
    assert w.judge([run(conclusion="failure", run_id=2), run(run_id=1)]) == w.VERIFIED
    assert w.judge([run(status="in_progress", run_id=2), run(run_id=1)]) == w.VERIFIED


def test_judge_running_is_pending():
    for status in ("queued", "in_progress", "waiting", "requested", "pending"):
        assert w.judge([run(status=status)]) == w.PENDING


def test_judge_finished_without_success_is_failed():
    # "cancelled" is what a job that never got a runner leaves behind.
    for conclusion in ("failure", "cancelled", "timed_out", "skipped", "action_required"):
        assert w.judge([run(conclusion=conclusion)]) == w.FAILED


def test_judge_failed_but_rerun_in_flight_is_pending():
    assert w.judge([run(conclusion="cancelled", run_id=1), run(status="queued", run_id=2)]) == w.PENDING


# --- wait_for_ci ----------------------------------------------------------------------


def test_green_ci_passes_at_once():
    verdict, fc, _ = gate(scripted([run()]))
    assert verdict == w.VERIFIED
    assert fc.sleeps == []


def test_waits_for_running_ci_then_passes():
    fetch = scripted([run(status="queued")], [run(status="in_progress")], [run()])
    verdict, fc, logs = gate(fetch)
    assert verdict == w.VERIFIED
    assert fetch.calls["n"] == 3
    assert fc.sleeps == [30, 30]
    # One log line per change of state, not one per poll.
    assert len(logs) == 3


def test_red_ci_fails_the_gate():
    verdict, _, _ = gate(scripted([run(status="in_progress")], [run(conclusion="cancelled")]))
    assert verdict == w.FAILED


def test_ci_run_that_appears_late_is_still_waited_for():
    # A tag push starts CI on main in the same instant; its run can show up a little later.
    fetch = scripted([], [], [run(status="queued")], [run()])
    verdict, _, _ = gate(fetch, appear_grace=300)
    assert verdict == w.VERIFIED


def test_no_ci_run_after_the_grace_period_is_unverified():
    verdict, fc, _ = gate(scripted([]), appear_grace=300)
    assert verdict == w.NONE
    assert 300 <= fc.now < 300 + 30 + 1


def test_zero_grace_decides_on_the_first_look():
    # Bump and tag's dispatch: its GITHUB_TOKEN push started no CI, and none will come.
    verdict, fc, _ = gate(scripted([]), appear_grace=0)
    assert verdict == w.NONE
    assert fc.sleeps == []


def test_fetch_errors_are_retried():
    fetch = scripted(RuntimeError("HTTP 502"), RuntimeError("HTTP 502"), [run()])
    verdict, _, logs = gate(fetch)
    assert verdict == w.VERIFIED
    assert sum("could not read CI runs" in line for line in logs) == 2


def test_fetch_errors_do_not_count_as_no_run():
    # An API outage during the grace period must not send the release down the
    # "untested commit" path; it keeps trying until the overall deadline.
    verdict, fc, _ = gate(scripted(RuntimeError("HTTP 500")), appear_grace=0, timeout=600)
    assert verdict == w.PENDING
    assert fc.now >= 600


def test_ci_still_running_at_the_deadline_is_pending():
    verdict, fc, _ = gate(scripted([run(status="queued")]), timeout=5400)
    assert verdict == w.PENDING
    assert 5400 <= fc.now < 5400 + 30 + 1


# --- fetch_runs -----------------------------------------------------------------------


def test_fetch_runs_asks_for_push_runs_of_this_commit_and_drops_others(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        body = {"workflow_runs": [run(run_id=1), run(run_id=2, sha="f" * 40)]}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(body), stderr="")

    monkeypatch.setattr(w.subprocess, "run", fake_run)
    runs = w.fetch_runs("o/r", "ci.yml", SHA)
    assert [r["id"] for r in runs] == [1]
    path = seen["cmd"][-1]
    assert path.startswith("repos/o/r/actions/workflows/ci.yml/runs?")
    assert f"head_sha={SHA}" in path and "event=push" in path


def test_fetch_runs_raises_on_gh_failure(monkeypatch):
    monkeypatch.setattr(
        w.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 502"),
    )
    with pytest.raises(RuntimeError, match="HTTP 502"):
        w.fetch_runs("o/r", "ci.yml", SHA)


# --- main: exit codes and the step output the workflow branches on --------------------


@pytest.mark.parametrize(
    "runs, code, output",
    [
        ([run()], 0, "verified=true\n"),
        ([], 0, "verified=false\n"),
        ([run(conclusion="cancelled")], 1, ""),
    ],
)
def test_main_exit_code_and_output(monkeypatch, tmp_path, runs, code, output):
    out = tmp_path / "github_output"
    out.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(w, "fetch_runs", lambda repo, wf, sha: runs)
    argv = ["--repo", "o/r", "--sha", SHA, "--appear-grace", "0", "--timeout", "0"]
    assert w.main(argv) == code
    assert out.read_text(encoding="utf-8") == output


def test_main_times_out_while_ci_is_still_running(monkeypatch, tmp_path):
    out = tmp_path / "github_output"
    out.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(w, "fetch_runs", lambda repo, wf, sha: [run(status="queued")])
    assert w.main(["--repo", "o/r", "--sha", SHA, "--timeout", "0"]) == 1
    assert out.read_text(encoding="utf-8") == ""


# --- the workflows wire the gate the way this script expects ---------------------------


def _workflow(name: str) -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load((_REPO_ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def test_release_gates_on_ci_verdict_instead_of_rerunning_ci():
    jobs = _workflow("release.yml")["jobs"]
    gate_steps = " ".join(s.get("run", "") for s in jobs["ci-gate"]["steps"])
    assert "packaging/wait_for_ci.py" in gate_steps
    assert jobs["ci-gate"]["permissions"]["actions"] == "read"
    # The full CI suite runs inside the release only for a commit CI never saw.
    assert jobs["checks"]["uses"] == "./.github/workflows/ci.yml"
    assert jobs["checks"]["if"] == "needs.ci-gate.outputs.verified == 'false'"
    assert set(jobs["build"]["needs"]) == {"ci-gate", "checks"}
    build_if = jobs["build"]["if"]
    for part in ("!cancelled()", "needs.ci-gate.result == 'success'",
                 "needs.ci-gate.outputs.verified == 'true'", "needs.checks.result == 'success'"):
        assert part in build_if
    # Nothing else calls ci.yml unconditionally.
    for name, job in jobs.items():
        if job.get("uses") == "./.github/workflows/ci.yml":
            assert name == "checks"
    release_if = jobs["release"]["if"]
    assert "needs.build.result == 'success'" in release_if
    assert "startsWith(github.ref, 'refs/tags/v')" in release_if


def test_ci_runs_on_branch_pushes_only():
    # PyYAML reads the bare key `on` as True.
    wf = _workflow("ci.yml")
    triggers = wf.get("on", wf.get(True))
    assert triggers["push"] == {"branches": ["**"]}
    assert "workflow_call" in triggers
