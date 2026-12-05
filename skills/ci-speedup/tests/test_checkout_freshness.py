"""The audit runs on what CI runs: the fetched tip of the default branch (issue #561).

The live miss: the user's local default branch had not been pulled and carried
uncommitted edits identical to a change that had already merged. The audit scanned
that stale tree, named an already-fixed check as the slowest gate, offered to fix it,
and then read the uncommitted edits as someone else's unfinished work.

These tests drive `run.main` against real local git repositories (a bare `origin`
on disk, so nothing touches the network) and assert on what the scan actually read,
what the user's checkout looks like afterwards, and what the rendered report says.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SKILL = Path(__file__).resolve().parents[1]
_SCRIPTS = _SKILL / "scripts"
_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "verdict_gate_findings.json"

_spec = importlib.util.spec_from_file_location("ci_speedup_run_freshness", _SCRIPTS / "run.py")
run_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_mod)

_ENV = {**os.environ,
        "GIT_AUTHOR_NAME": "ci-speedup-test", "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "ci-speedup-test", "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

_WORKFLOW = ("on: [push, pull_request]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
             "    steps:\n      - uses: actions/checkout@v4\n      - run: ./scripts/test.sh\n")
_SLOW = "#!/bin/sh\nsleep 600\n"
_FAST = "#!/bin/sh\nsleep 6\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, env=_ENV,
                          capture_output=True, text=True).stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _origin_and_clone(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A bare origin whose default branch is `main`, a maintainer clone that pushes to
    it, and the user's clone. Returns (origin, upstream_clone, user_clone)."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare")
    _git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    upstream = tmp_path / "upstream"
    _git(tmp_path, "clone", "-q", str(origin), str(upstream))
    _git(upstream, "symbolic-ref", "HEAD", "refs/heads/main")
    _write(upstream, ".github/workflows/ci.yml", _WORKFLOW)
    _write(upstream, "scripts/test.sh", _SLOW)
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-q", "-m", "init")
    _git(upstream, "push", "-q", "origin", "main")
    user = tmp_path / "user"
    _git(tmp_path, "clone", "-q", str(origin), str(user))
    return origin, upstream, user


def _merge_speedup_upstream(upstream: Path) -> str:
    _write(upstream, "scripts/test.sh", _FAST)
    _git(upstream, "commit", "-q", "-am", "speed up the test check")
    _git(upstream, "push", "-q", "origin", "main")
    return _git(upstream, "rev-parse", "HEAD")


def _drive(monkeypatch, user: Path, out: Path) -> dict:
    """Run `run.main` with the scan and collect steps stubbed. Each stubbed step
    records the tree it was pointed at while it still exists."""
    seen: dict = {"scan": None, "collect": None}

    def fake_step(cmd, *, capture_stdout):
        cmd = [str(c) for c in cmd]
        root = Path(cmd[cmd.index("--root") + 1])
        record = {
            "cmd": cmd,
            "root": root,
            "head": _git(root, "rev-parse", "HEAD"),
            "test_sh": (root / "scripts" / "test.sh").read_text(encoding="utf-8"),
        }
        if cmd[1].endswith("scan.py"):
            seen["scan"] = record
            return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}')
        seen["collect"] = record
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    def no_estimate(*_a, **_kw):
        raise RuntimeError("offline test")

    monkeypatch.setattr(run_mod, "_step", fake_step)
    monkeypatch.setattr(run_mod, "_estimate_data_pass", no_estimate)
    monkeypatch.delenv("CI_SPEEDUP_GH_FIXTURES", raising=False)
    rc = run_mod.main(["--root", str(user), "--out", str(out), "--repo", "example/repo",
                       "--skill-commit-sha", "deadbee"])
    assert rc == 0
    return seen


def test_a_stale_dirty_checkout_audits_the_remote_tip_and_is_left_untouched(
        monkeypatch, tmp_path):
    """The issue's exact shape: local `main` not pulled, with uncommitted edits
    identical to the change that already merged."""
    _origin, upstream, user = _origin_and_clone(tmp_path)
    stale_head = _git(user, "rev-parse", "HEAD")
    tip = _merge_speedup_upstream(upstream)
    _write(user, "scripts/test.sh", _FAST)        # the same edit, uncommitted
    status_before = _git(user, "status", "--porcelain")
    out = tmp_path / "scratch" / "findings.json"

    seen = _drive(monkeypatch, user, out)

    scan = seen["scan"]
    assert scan["root"].resolve() != user.resolve(), (
        "the scan read the user's stale checkout instead of the default branch's tip")
    assert scan["head"] == tip
    assert scan["test_sh"] == _FAST
    assert scan["cmd"][scan["cmd"].index("--commit-sha") + 1] == tip
    assert seen["collect"]["root"].resolve() == scan["root"].resolve()

    # The user's checkout is exactly as it was: same commit, same branch, same edits.
    assert _git(user, "rev-parse", "HEAD") == stale_head
    assert _git(user, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(user, "status", "--porcelain") == status_before
    assert (user / "scripts" / "test.sh").read_text(encoding="utf-8") == _FAST
    assert _git(user, "stash", "list") == ""
    # The clean copy is gone and unregistered once the run ends.
    assert not scan["root"].exists()
    assert len(_git(user, "worktree", "list").splitlines()) == 1

    fresh = json.loads(out.read_text(encoding="utf-8"))["checkout_freshness"]
    assert fresh["status"] == "tip"
    assert fresh["default_branch"] == "main"
    assert fresh["tip_sha"] == tip
    assert fresh["behind"] == 1 and fresh["ahead"] == 0
    assert fresh["dirty_count"] == 1
    # The uncommitted edit is already on the default branch: shipped, not someone
    # else's unfinished work.
    assert fresh["shipped_paths"] == ["scripts/test.sh"]


def test_a_current_clean_checkout_is_scanned_in_place(monkeypatch, tmp_path):
    _origin, _upstream, user = _origin_and_clone(tmp_path)
    out = tmp_path / "scratch" / "findings.json"
    seen = _drive(monkeypatch, user, out)
    assert seen["scan"]["root"].resolve() == user.resolve()
    fresh = json.loads(out.read_text(encoding="utf-8"))["checkout_freshness"]
    assert fresh["status"] == "current"


def test_a_failed_fetch_is_disclosed_not_silently_audited(monkeypatch, tmp_path, capsys):
    _origin, upstream, user = _origin_and_clone(tmp_path)
    _merge_speedup_upstream(upstream)
    _git(user, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    out = tmp_path / "scratch" / "findings.json"
    seen = _drive(monkeypatch, user, out)
    assert seen["scan"]["root"].resolve() == user.resolve()
    fresh = json.loads(out.read_text(encoding="utf-8"))["checkout_freshness"]
    assert fresh["status"] == "unverified"
    assert "could not be fetched" in fresh["reason"]
    captured = capsys.readouterr()
    assert "could not be fetched" in captured.out + captured.err


# --- The verdict itself: a pure function, fixture-tested ------------------------------

def _verdict(**facts):
    spec = importlib.util.spec_from_file_location(
        "ci_speedup_checkout_freshness", _SCRIPTS / "checkout_freshness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    base = {"git_checkout": True, "fetch_error": None, "default_branch": "main",
            "head_sha": "a" * 40, "tip_sha": "a" * 40, "ahead": 0, "behind": 0,
            "dirty_paths": [], "shipped_paths": []}
    base.update(facts)
    return mod.freshness_verdict(**base)


@pytest.mark.parametrize("facts, status", [
    ({}, "current"),
    ({"tip_sha": "b" * 40, "behind": 3}, "tip"),
    ({"tip_sha": "b" * 40, "ahead": 2}, "tip"),
    ({"dirty_paths": ["x.sh"]}, "tip"),
    ({"fetch_error": "the fetch timed out", "tip_sha": None}, "unverified"),
    ({"git_checkout": False, "tip_sha": None, "head_sha": None}, "unverified"),
    ({"default_branch": None, "tip_sha": None}, "unverified"),
])
def test_freshness_verdict(facts, status):
    verdict = _verdict(**facts)
    assert verdict["status"] == status
    assert verdict["scan_tip"] is (status == "tip")
    assert verdict["reason"]


def test_verdict_reason_names_behind_and_dirty_counts():
    verdict = _verdict(tip_sha="b" * 40, behind=4, dirty_paths=["a", "b"],
                       shipped_paths=["a"])
    assert "4 commit(s) behind `origin/main`" in verdict["reason"]
    assert "2 uncommitted change(s)" in verdict["reason"]
    assert "1 of them already on `origin/main`" in verdict["reason"]


# --- The report says which tree it audited --------------------------------------------

def _render_with(tmp_path: Path, freshness: dict) -> str:
    doc = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    doc["checkout_freshness"] = freshness
    findings = tmp_path / "findings.json"
    findings.write_text(json.dumps(doc), encoding="utf-8")
    report = tmp_path / "report.md"
    r = subprocess.run([sys.executable, str(_SCRIPTS / "blocking_path.py"),
                        "--in", str(findings), "--out", str(report)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return report.read_text(encoding="utf-8")


def test_report_names_the_audited_tip_when_the_checkout_was_stale(tmp_path):
    report = _render_with(tmp_path, {
        "status": "tip", "default_branch": "main", "tip_sha": "b" * 40,
        "behind": 1, "ahead": 0, "dirty_count": 1, "shipped_paths": ["scripts/test.sh"],
        "reason": "the local checkout is 1 commit(s) behind `origin/main`"})
    row = next(line for line in report.splitlines() if line.startswith("| **Checkout** |"))
    assert "tip of `origin/main`" in row and "1 commit(s) behind" in row
    assert "not modified" in row


def test_report_warns_when_the_tip_could_not_be_fetched(tmp_path):
    report = _render_with(tmp_path, {
        "status": "unverified", "default_branch": "main",
        "reason": "`origin/main` could not be fetched"})
    row = next(line for line in report.splitlines() if line.startswith("| **Checkout** |"))
    assert "⚠️" in row and "could not be fetched" in row and "as it stands" in row


def test_report_is_quiet_for_a_current_checkout(tmp_path):
    report = _render_with(tmp_path, {"status": "current", "default_branch": "main",
                                     "reason": "matches `origin/main`"})
    assert "| **Checkout** |" not in report
