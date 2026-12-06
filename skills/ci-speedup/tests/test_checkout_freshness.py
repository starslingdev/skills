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
    origin = tmp_path / "example" / "repo.git"  # the remote `--repo example/repo` names
    origin.mkdir(parents=True)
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


def _drive(monkeypatch, user: Path, out: Path, *, repo: str = "example/repo",
           root: Path | None = None) -> dict:
    """Run `run.main` with the scan and collect steps stubbed. Each stubbed step
    records the tree it was pointed at while it still exists."""
    seen: dict = {"scan": None, "collect": None}

    def fake_step(cmd, *, capture_stdout):
        cmd = [str(c) for c in cmd]
        root = Path(cmd[cmd.index("--root") + 1])
        test_sh = root / "scripts" / "test.sh"
        record = {
            "cmd": cmd,
            "root": root,
            "head": _git(root, "rev-parse", "HEAD"),
            "test_sh": test_sh.read_text(encoding="utf-8") if test_sh.exists() else None,
            "files": sorted(p.name for p in root.iterdir()),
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
    rc = run_mod.main(["--root", str(root or user), "--out", str(out), "--repo", repo,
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
    _git(user, "remote", "set-url", "origin", str(tmp_path / "moved" / "example" / "repo.git"))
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


# --- Hardening (#566) ------------------------------------------------------------------

def test_a_stale_fork_origin_is_not_taken_for_the_audited_repo(monkeypatch, tmp_path):
    """`origin` is the user's fork, not the audited repository. The fork's default
    branch matches the checkout, but CI runs the upstream tip: comparing with `origin`
    would call the stale checkout current."""
    origin, upstream, user = _origin_and_clone(tmp_path)
    fork = tmp_path / "someone" / "repo.git"
    fork.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(origin), str(fork))
    tip = _merge_speedup_upstream(upstream)
    _git(user, "remote", "rename", "origin", "upstream")
    _git(user, "remote", "add", "origin", str(fork))
    _git(user, "fetch", "-q", "origin")
    out = tmp_path / "scratch" / "findings.json"

    seen = _drive(monkeypatch, user, out)

    assert seen["scan"]["head"] == tip, "audited the fork's stale tip, not example/repo's"
    assert seen["scan"]["test_sh"] == _FAST
    fresh = json.loads(out.read_text(encoding="utf-8"))["checkout_freshness"]
    assert fresh["status"] == "tip" and fresh["remote"] == "upstream"


def test_no_remote_for_the_audited_repo_is_disclosed(monkeypatch, tmp_path):
    _origin, upstream, user = _origin_and_clone(tmp_path)
    _merge_speedup_upstream(upstream)
    out = tmp_path / "scratch" / "findings.json"
    seen = _drive(monkeypatch, user, out, repo="example/other")
    assert seen["scan"]["root"].resolve() == user.resolve()
    fresh = json.loads(out.read_text(encoding="utf-8"))["checkout_freshness"]
    assert fresh["status"] == "unverified"
    assert "example/other" in fresh["reason"]


def _arm_auto_gc(repo: Path) -> None:
    """Make the next automatic `gc --auto` in `repo` fire and prune worktrees at once:
    two loose objects in `objects/17/` exceed `gc.auto=1`, and the prune expiry is now."""
    import hashlib
    found = 0
    i = 0
    while found < 2:
        body = f"loose {i}\n".encode()
        i += 1
        if hashlib.sha1(b"blob %d\0" % len(body) + body,
                        usedforsecurity=False).hexdigest().startswith("17"):
            subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, input=body,
                           check=True, env=_ENV, capture_output=True)
            found += 1
    for key, value in (("gc.auto", "1"), ("gc.autoDetach", "false"),
                       ("gc.worktreePruneExpire", "now")):
        _git(repo, "config", key, value)


def test_the_run_writes_nothing_else_to_the_users_repository(monkeypatch, tmp_path):
    """Only the fetched tracking ref and the temporary worktree may touch the user's
    repository: no hook of theirs runs, no other worktree entry is pruned, and the
    clean copy is not created inside their checkout even when `--out` is."""
    _origin, upstream, user = _origin_and_clone(tmp_path)
    _merge_speedup_upstream(upstream)
    hook = user / ".git" / "hooks" / "post-checkout"
    hook.write_text("#!/bin/sh\ntouch \"$(git rev-parse --git-common-dir)/../HOOK_RAN\"\n",
                    encoding="utf-8")
    hook.chmod(0o755)
    elsewhere = tmp_path / "unmounted" / "wt"
    _git(user, "worktree", "add", "-q", "--detach", "--no-checkout", str(elsewhere), "HEAD")
    import shutil
    shutil.rmtree(elsewhere.parent)          # e.g. a worktree on an unplugged drive
    _write(user, ".git/info/exclude", "scratch/\n")
    _arm_auto_gc(user)       # any `gc --auto` / auto-maintenance now prunes and repacks
    out = user / "scratch" / "findings.json"

    seen = _drive(monkeypatch, user, out)

    assert user.resolve() not in seen["scan"]["root"].resolve().parents
    assert not (user / "HOOK_RAN").exists(), "the user's post-checkout hook ran"
    listed = _git(user, "worktree", "list", "--porcelain")
    assert str(elsewhere) in listed, "the user's own worktree entry was pruned"
    assert len([ln for ln in listed.splitlines() if ln.startswith("worktree ")]) == 2


def test_a_tip_copy_left_by_a_killed_run_is_removed_by_the_next(monkeypatch, tmp_path):
    _origin, upstream, user = _origin_and_clone(tmp_path)
    _merge_speedup_upstream(upstream)
    out = tmp_path / "scratch" / "findings.json"
    spec = importlib.util.spec_from_file_location("ci_speedup_cf_kill", _SCRIPTS / "checkout_freshness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    leftover = mod.add_tip_copy(user, _git(user, "rev-parse", "HEAD"))
    assert isinstance(leftover, Path) and leftover.exists()   # never cleaned: a hard kill
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    marker = leftover.parent / mod._TIP_MARKER
    marker.write_text(json.dumps({**json.loads(marker.read_text(encoding="utf-8")),
                                  "pid": dead.pid}), encoding="utf-8")
    _drive(monkeypatch, user, out)
    assert str(leftover) not in _git(user, "worktree", "list", "--porcelain")
    assert not leftover.exists()


@pytest.mark.parametrize("in_system_tmp", [False, True])
def test_a_user_worktree_that_only_looks_like_a_tip_copy_is_never_swept(
        monkeypatch, tmp_path, in_system_tmp):
    """A matching name and a missing or stale owner file are not proof the audit made
    the directory: the user's worktree and its siblings must survive the sweep."""
    import shutil
    import tempfile
    _origin, upstream, user = _origin_and_clone(tmp_path)
    _merge_speedup_upstream(upstream)
    base = Path(tempfile.mkdtemp()) if in_system_tmp else tmp_path / "projects"
    parent = (Path(tempfile.gettempdir()) / f"ci-speedup-tip-review-{os.getpid()}"
              if in_system_tmp else base / "ci-speedup-tip-review")
    parent.mkdir(parents=True)
    try:
        mine = parent / "tip"
        _git(user, "worktree", "add", "-q", "--detach", str(mine), "HEAD")
        _write(mine, "WIP.txt", "uncommitted work\n")
        _write(parent, "notes.md", "a sibling file\n")
        if in_system_tmp:   # the old shape of the owner file, naming a dead process
            dead = subprocess.Popen([sys.executable, "-c", "pass"])
            dead.wait()
            (parent / "owner.pid").write_text(str(dead.pid), encoding="utf-8")
        _drive(monkeypatch, user, tmp_path / "scratch" / "findings.json")
        assert (mine / "WIP.txt").exists(), "the user's worktree was deleted"
        assert (parent / "notes.md").exists(), "a sibling of the worktree was deleted"
        assert str(mine) in _git(user, "worktree", "list", "--porcelain")
    finally:
        shutil.rmtree(parent, ignore_errors=True)
        if in_system_tmp:
            shutil.rmtree(base, ignore_errors=True)


def test_a_subdirectory_root_scans_the_same_subdirectory_of_the_tip(monkeypatch, tmp_path):
    _origin, upstream, user = _origin_and_clone(tmp_path)
    tip = _merge_speedup_upstream(upstream)
    out = tmp_path / "scratch" / "findings.json"
    seen = _drive(monkeypatch, user, out, root=user / "scripts")
    assert seen["scan"]["head"] == tip
    assert seen["scan"]["root"].name == "scripts"
    assert seen["scan"]["files"] == ["test.sh"]


def test_static_only_scan_audits_the_tip_when_asked(tmp_path):
    """The no-gh path runs scan.py alone; `--audit-default-tip` gives it the same
    freshness check run.py does."""
    _origin, upstream, user = _origin_and_clone(tmp_path)
    tip = _merge_speedup_upstream(upstream)
    _write(user, "scripts/test.sh", _FAST)
    status_before = _git(user, "status", "--porcelain")
    env = {**_ENV}
    env.pop("CI_SPEEDUP_GH_FIXTURES", None)
    r = subprocess.run([sys.executable, str(_SCRIPTS / "scan.py"), "--root", str(user),
                        "--audit-default-tip"], capture_output=True, text=True,
                       timeout=300, env=env)
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    fresh = doc["checkout_freshness"]
    assert fresh["status"] == "tip" and fresh["tip_sha"] == tip
    assert doc["commit_sha"] == tip
    assert "Checkout: audited a clean copy" in r.stderr
    assert _git(user, "status", "--porcelain") == status_before
    assert len(_git(user, "worktree", "list").splitlines()) == 1


def test_a_concurrent_runs_tip_copy_is_left_alone(monkeypatch, tmp_path):
    """Another audit of the same checkout is still running: its copy must survive."""
    _origin, upstream, user = _origin_and_clone(tmp_path)
    _merge_speedup_upstream(upstream)
    spec = importlib.util.spec_from_file_location("ci_speedup_cf_live", _SCRIPTS / "checkout_freshness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    live = mod.add_tip_copy(user, _git(user, "rev-parse", "HEAD"))
    try:
        _drive(monkeypatch, user, tmp_path / "scratch" / "findings.json")
        assert live.exists() and str(live) in _git(user, "worktree", "list", "--porcelain")
    finally:
        mod.remove_tip_copy(user, live)
    assert not live.parent.exists()


@pytest.mark.parametrize("url, slug", [
    ("https://git.example.invalid/Example/Repo.git", "example/repo"),
    ("git@git.example.invalid:example/repo.git", "example/repo"),
    ("ssh://git@git.example.invalid/example/repo", "example/repo"),
    ("http://proxy@127.0.0.1:8080/git/example/repo", "example/repo"),
    ("/srv/mirrors/example/repo.git/", "example/repo"),
    ("repo", None),
])
def test_repo_slug_of_url(url, slug):
    spec = importlib.util.spec_from_file_location("ci_speedup_cf_slug", _SCRIPTS / "checkout_freshness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.repo_slug_of_url(url) == slug


def test_report_names_the_remote_that_was_fetched(tmp_path):
    report = _render_with(tmp_path, {
        "status": "tip", "remote": "upstream", "default_branch": "main",
        "tip_sha": "b" * 40, "behind": 2, "ahead": 0, "dirty_count": 0,
        "shipped_paths": [], "reason": "the local checkout is 2 commit(s) behind"})
    row = next(line for line in report.splitlines() if line.startswith("| **Checkout** |"))
    assert "tip of `upstream/main`" in row


def test_a_failed_status_check_is_not_read_as_a_clean_checkout(monkeypatch, tmp_path):
    """`git status` failing (or timing out) is not evidence of a clean tree: the
    checkout's local edits must not be scanned under a `current` verdict."""
    _origin, _upstream, user = _origin_and_clone(tmp_path)
    _write(user, "scripts/test.sh", _FAST)                     # an uncommitted edit
    spec = importlib.util.spec_from_file_location("ci_speedup_cf_status", _SCRIPTS / "checkout_freshness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    real = mod._git

    def flaky(root, *args, **kw):
        if args and args[0] == "status":
            return None                                        # timed out
        return real(root, *args, **kw)

    monkeypatch.setattr(mod, "_git", flaky)
    verdict = mod.probe_checkout(user, "example/repo")
    assert verdict["status"] == "tip" and verdict["scan_tip"] is True
    assert "could not be checked" in verdict["reason"]


@pytest.mark.skipif(sys.platform != "linux", reason="arbitrary filename bytes need Linux")
def test_a_non_utf8_filename_does_not_crash_the_check(tmp_path):
    _origin, upstream, user = _origin_and_clone(tmp_path)
    tip = _merge_speedup_upstream(upstream)
    with open(os.path.join(os.fsencode(user), b"notes-\xff.txt"), "wb") as fh:
        fh.write(b"x")
    spec = importlib.util.spec_from_file_location("ci_speedup_cf_bytes", _SCRIPTS / "checkout_freshness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    verdict = mod.probe_checkout(user, "example/repo")
    assert verdict["status"] == "tip" and verdict["tip_sha"] == tip
    assert verdict["dirty_count"] == 1
    line = mod.checkout_line(verdict)
    line.encode("utf-8")                                       # printable as-is
    json.dumps(mod.stamp(verdict), ensure_ascii=False).encode("utf-8")
