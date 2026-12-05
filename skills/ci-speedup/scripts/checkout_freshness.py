"""Is the checkout about to be audited the commit CI actually runs? (issue #561)

Phase 1 points `--root` at the user's checkout. A local default branch that was not
pulled, or one carrying uncommitted edits, is not what CI runs and not what a fix
would land on: auditing it as-is named an already-fixed check as the slowest gate.

`run.py` therefore fetches the remote default branch first and, when the checkout
differs from its tip, scans a clean detached copy of that tip instead. The user's
checkout is never changed: no reset, no stash, no checkout of their branch. The only
writes to their repository are the fetched tracking ref and a temporary worktree
entry that is removed when the run ends.

`freshness_verdict` is the pure decision; `probe_checkout` gathers its facts with
git; `add_tip_copy` / `remove_tip_copy` manage the clean copy.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

_FETCH_TIMEOUT_S = 180  # report-defaults: internal
_GIT_TIMEOUT_S = 30  # report-defaults: internal
_MAX_COMPARED_PATHS = 500  # report-defaults: internal


def _git(root: Path, *args: str, timeout: int = _GIT_TIMEOUT_S) -> subprocess.CompletedProcess[str] | None:
    """Run git non-interactively; None when git is missing or the call times out."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                              text=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return None


def _out(root: Path, *args: str) -> str | None:
    proc = _git(root, *args)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.strip()


def freshness_verdict(*, git_checkout: bool, fetch_error: str | None,
                      default_branch: str | None, head_sha: str | None,
                      tip_sha: str | None, ahead: int | None, behind: int | None,
                      dirty_paths: list[str], shipped_paths: list[str]) -> dict[str, Any]:
    """Decide which tree the audit scans.

    status "current": the checkout is exactly the fetched tip, with no uncommitted
    changes, so scanning it in place is scanning what CI runs.
    status "tip": it differs (behind, ahead, or dirty), so scan a clean copy of the tip.
    status "unverified": the tip could not be established (not a git checkout, no
    default branch, the fetch failed). The checkout is scanned as it stands and the
    report says so; it is never presented as current."""
    remote = f"origin/{default_branch}" if default_branch else "the remote default branch"
    base: dict[str, Any] = {
        "default_branch": default_branch, "head_sha": head_sha, "tip_sha": tip_sha,
        "ahead": ahead, "behind": behind, "dirty_count": len(dirty_paths),
        "shipped_paths": list(shipped_paths),
    }
    if not git_checkout:
        return {**base, "status": "unverified", "scan_tip": False,
                "reason": "the audited path is not a git checkout with an `origin` "
                          "remote, so whether it matches the default branch could not "
                          "be checked"}
    if fetch_error or not default_branch or not tip_sha:
        why = fetch_error or "the default branch could not be determined"
        return {**base, "status": "unverified", "scan_tip": False,
                "reason": f"`{remote}` could not be fetched ({why}), so the local "
                          "checkout may be behind what CI runs"}
    parts = []
    if behind:
        parts.append(f"{behind} commit(s) behind `{remote}`")
    if ahead:
        parts.append(f"{ahead} local commit(s) not on `{remote}`")
    if head_sha != tip_sha and not parts:
        parts.append(f"on a different commit than `{remote}`")
    if dirty_paths:
        dirty = f"{len(dirty_paths)} uncommitted change(s)"
        if shipped_paths:
            dirty += f", {len(shipped_paths)} of them already on `{remote}`"
        parts.append(dirty)
    if not parts:
        return {**base, "status": "current", "scan_tip": False,
                "reason": f"the local checkout matches `{remote}`"}
    return {**base, "status": "tip", "scan_tip": True,
            "reason": "the local checkout is " + " with ".join(parts)}


def _dirty_paths(root: Path) -> list[tuple[str, bool]]:
    """(path, exists_in_working_tree) for every uncommitted change, untracked included."""
    out = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=normal")
    if out is None or out.returncode != 0:
        return []
    entries = out.stdout.split("\0")
    paths: list[tuple[str, bool]] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            i += 1  # the rename/copy source follows; the destination is the change
        paths.append((path, (root / path).exists()))
    return paths


def _shipped(root: Path, tip_sha: str, dirty: list[tuple[str, bool]]) -> list[str]:
    """Dirty paths whose working-tree state already equals the tip's: changes that
    have shipped on the default branch, not someone else's unfinished work."""
    dirty = dirty[:_MAX_COMPARED_PATHS]
    if not dirty:
        return []
    names = [p for p, _ in dirty]
    listing = _git(root, "ls-tree", "-z", tip_sha, "--", *names)
    if listing is None or listing.returncode != 0:
        return []
    at_tip: dict[str, str] = {}
    for row in listing.stdout.split("\0"):
        meta, _, path = row.partition("\t")
        fields = meta.split()
        if len(fields) == 3 and fields[1] == "blob":
            at_tip[path] = fields[2]
    present = [p for p, exists in dirty if exists and (root / p).is_file()]
    local: dict[str, str] = {}
    if present:
        hashed = _git(root, "hash-object", "--", *present)
        if hashed is not None and hashed.returncode == 0:
            local = dict(zip(present, hashed.stdout.split()))
    shipped = []
    for path, exists in dirty:
        if exists and local.get(path) and local[path] == at_tip.get(path):
            shipped.append(path)
        elif not exists and path not in at_tip:
            shipped.append(path)
    return sorted(shipped)


def _default_branch(root: Path) -> str | None:
    """The remote's default branch: asked of the remote, else the local origin/HEAD."""
    proc = _git(root, "ls-remote", "--symref", "origin", "HEAD", timeout=_FETCH_TIMEOUT_S)
    if proc is not None and proc.returncode == 0:
        for line in proc.stdout.splitlines():
            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
                return line[len("ref: refs/heads/"):-len("\tHEAD")]
    ref = _out(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if ref and ref.startswith("origin/"):
        return ref[len("origin/"):]
    return None


def probe_checkout(root: Path) -> dict[str, Any]:
    """Fetch the remote default branch and return the verdict for `root`."""
    toplevel = _out(root, "rev-parse", "--show-toplevel")
    origin = _out(root, "remote", "get-url", "origin") if toplevel else None
    head = _out(root, "rev-parse", "HEAD") if toplevel else None
    if not toplevel or not origin or not head:
        return freshness_verdict(git_checkout=False, fetch_error=None, default_branch=None,
                                 head_sha=head, tip_sha=None, ahead=None, behind=None,
                                 dirty_paths=[], shipped_paths=[])
    dirty = _dirty_paths(root)
    dirty_names = [p for p, _ in dirty]
    branch = _default_branch(root)
    fetch_error = None
    tip = None
    if branch:
        fetched = _git(root, "fetch", "--quiet", "--no-tags", "origin",
                       f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
                       timeout=_FETCH_TIMEOUT_S)
        if fetched is None:
            fetch_error = "the fetch timed out or git is unavailable"
        elif fetched.returncode != 0:
            fetch_error = "git fetch failed"
        else:
            tip = _out(root, "rev-parse", "--verify", "--quiet",
                       f"refs/remotes/origin/{branch}^{{commit}}")
    ahead = behind = None
    shipped: list[str] = []
    if tip:
        counts = _out(root, "rev-list", "--left-right", "--count", f"HEAD...{tip}")
        try:
            ahead, behind = (int(x) for x in (counts or "").split())
        except ValueError:
            ahead = behind = None
        shipped = _shipped(root, tip, dirty)
    return freshness_verdict(git_checkout=True, fetch_error=fetch_error,
                             default_branch=branch, head_sha=head, tip_sha=tip,
                             ahead=ahead, behind=behind, dirty_paths=dirty_names,
                             shipped_paths=shipped)


def add_tip_copy(root: Path, tip_sha: str, dest: Path) -> str | None:
    """Check the tip out, detached, into `dest`. Returns an error sentence or None."""
    if dest.exists():
        remove_tip_copy(root, dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = _git(root, "worktree", "add", "--quiet", "--detach", str(dest), tip_sha,
                timeout=_FETCH_TIMEOUT_S)
    if proc is None or proc.returncode != 0:
        return "git could not create a clean copy of the default branch's tip"
    return None


def remove_tip_copy(root: Path, dest: Path) -> None:
    """Remove the clean copy and its worktree registration. Never raises."""
    _git(root, "worktree", "remove", "--force", str(dest))
    _git(root, "worktree", "prune")
