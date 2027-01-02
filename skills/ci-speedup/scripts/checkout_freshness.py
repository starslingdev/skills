"""Is the checkout about to be audited the commit CI actually runs? (issue #561)

Phase 1 points `--root` at the user's checkout. A local default branch that was not
pulled, or one carrying uncommitted edits, is not what CI runs and not what a fix
would land on: auditing it as-is named an already-fixed check as the slowest gate.

`run.py` (and `scan.py --audit-default-tip`, the static-only path) therefore fetches
the default branch of the remote that IS the audited repository (`origin` when it
is, else whichever remote's URL names `--repo`: a fork's `origin` is not what CI
runs) and, when the checkout differs from its tip, scans a clean detached copy of
that tip instead. The user's checkout is never changed: no reset, no stash, no
checkout of their branch, none of their hooks run, no other worktree entry is
pruned. The only writes to their repository are the fetched tracking ref and a
temporary worktree entry, outside the checkout, removed when the run ends (and, if
a hard kill skipped that, by the next run).

`freshness_verdict` is the pure decision; `probe_checkout` gathers its facts with
git; `add_tip_copy` / `remove_tip_copy` manage the clean copy; `audited_tree` wires
them together for a caller.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterator

_TIP_PREFIX = "ci-speedup-tip-"
# Written beside every tip copy this module creates; the only proof the sweep accepts.
_TIP_MARKER = "ci-speedup-tip-owner.json"
_TIP_MARKER_OWNER = "ci-speedup checkout_freshness"

_FETCH_TIMEOUT_S = 180  # report-defaults: internal
_GIT_TIMEOUT_S = 30  # report-defaults: internal
_MAX_COMPARED_PATHS = 500  # report-defaults: internal


def _git(root: Path, *args: str, timeout: int = _GIT_TIMEOUT_S) -> subprocess.CompletedProcess[str] | None:
    """Run git non-interactively; None when git is missing or the call times out."""
    os.environ["GIT_TERMINAL_PROMPT"] = "0"  # inherited by git: fail, never ask for a password
    try:
        # Paths come back as raw bytes (`status -z`, `ls-tree -z`): surrogateescape
        # keeps any filename round-trippable instead of raising UnicodeDecodeError.
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                              encoding="utf-8", errors="surrogateescape",
                              timeout=timeout)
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
                      dirty_paths: list[str] | None, shipped_paths: list[str],
                      remote: str = "origin",
                      remote_error: str | None = None) -> dict[str, Any]:
    """Decide which tree the audit scans.

    status "current": the checkout is exactly the fetched tip, with no uncommitted
    changes, so scanning it in place is scanning what CI runs.
    status "tip": it differs (behind, ahead, or dirty), so scan a clean copy of the tip.
    status "unverified": the tip could not be established (not a git checkout, no
    default branch, no remote is the audited repository, the fetch failed). The
    checkout is scanned as it stands and the report says so; it is never presented
    as current."""
    remote_name = remote
    remote = f"{remote}/{default_branch}" if default_branch else "the remote default branch"
    base: dict[str, Any] = {
        "remote": remote_name,
        "default_branch": default_branch, "head_sha": head_sha, "tip_sha": tip_sha,
        "ahead": ahead, "behind": behind,
        "dirty_count": len(dirty_paths) if dirty_paths is not None else None,
        "shipped_paths": list(shipped_paths),
    }
    if not git_checkout:
        return {**base, "status": "unverified", "scan_tip": False,
                "reason": "the audited path is not a git checkout with a remote for "
                          "the audited repository, so whether it matches the default "
                          "branch could not be checked"}
    if remote_error:
        return {**base, "status": "unverified", "scan_tip": False,
                "reason": remote_error}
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
    if dirty_paths is None:
        # A failed or timed-out `git status` is not a clean tree: the tip copy is
        # clean whatever the working tree holds, so scan that.
        parts.append("its uncommitted changes could not be checked")
    elif dirty_paths:
        dirty = f"{len(dirty_paths)} uncommitted change(s)"
        if shipped_paths:
            dirty += f", {len(shipped_paths)} of them already on `{remote}`"
        parts.append(dirty)
    if not parts:
        return {**base, "status": "current", "scan_tip": False,
                "reason": f"the local checkout matches `{remote}`"}
    return {**base, "status": "tip", "scan_tip": True,
            "reason": "the local checkout is " + " with ".join(parts)}


def _dirty_paths(root: Path) -> list[tuple[str, bool]] | None:
    """(path, exists_in_working_tree) for every uncommitted change, untracked included;
    None when `git status` failed or timed out (unknown, never "clean")."""
    out = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=normal")
    if out is None or out.returncode != 0:
        return None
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


def _default_branch(root: Path, remote: str) -> str | None:
    """The remote's default branch: asked of the remote, else the local <remote>/HEAD."""
    proc = _git(root, "ls-remote", "--symref", remote, "HEAD", timeout=_FETCH_TIMEOUT_S)
    if proc is not None and proc.returncode == 0:
        for line in proc.stdout.splitlines():
            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
                return line[len("ref: refs/heads/"):-len("\tHEAD")]
    ref = _out(root, "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD")
    if ref and ref.startswith(f"{remote}/"):
        return ref[len(remote) + 1:]
    return None


def repo_slug_of_url(url: str) -> str | None:
    """`owner/repo` from a git remote URL (https, ssh, scp-style, proxy, local path):
    its last two path components, lower-cased, `.git` dropped."""
    parts = [p for p in url.strip().rstrip("/").replace(":", "/").split("/") if p]
    if len(parts) < 2:
        return None
    name = parts[-1][:-4] if parts[-1].endswith(".git") else parts[-1]
    return f"{parts[-2]}/{name}".lower() if name else None


def _remote_for(root: Path, repo: str | None) -> tuple[str | None, str | None]:
    """(remote name, error). `origin` unless `repo` names another remote's repository:
    a fork's `origin` is not the default branch CI runs."""
    names = (_out(root, "remote") or "").split()
    urls = {n: _out(root, "remote", "get-url", n) or "" for n in names}
    if not repo:
        return ("origin", None) if "origin" in urls else (None, None)
    want = repo.strip().lower()
    matching = [n for n in names if repo_slug_of_url(urls[n]) == want]
    if not matching:
        return None, (f"no remote of the checkout points at `{repo}`, so whether it "
                      "matches that repository's default branch could not be checked")
    return ("origin" if "origin" in matching else matching[0]), None


def probe_checkout(root: Path, repo: str | None = None) -> dict[str, Any]:
    """Fetch the audited repository's default branch and return the verdict for
    `root`. The verdict also carries `toplevel`, the checkout's root."""
    toplevel = _out(root, "rev-parse", "--show-toplevel")
    remote, remote_error = _remote_for(root, repo) if toplevel else (None, None)
    head = _out(root, "rev-parse", "HEAD") if toplevel else None
    if not toplevel or not head or not (remote or remote_error):
        return freshness_verdict(git_checkout=False, fetch_error=None, default_branch=None,
                                 head_sha=head, tip_sha=None, ahead=None, behind=None,
                                 dirty_paths=[], shipped_paths=[])
    dirty = _dirty_paths(root)
    dirty_names = [p for p, _ in dirty] if dirty is not None else None
    if remote is None:
        verdict = freshness_verdict(git_checkout=True, fetch_error=None, default_branch=None,
                                    head_sha=head, tip_sha=None, ahead=None, behind=None,
                                    dirty_paths=dirty_names, shipped_paths=[],
                                    remote_error=remote_error)
        return {**verdict, "toplevel": toplevel}
    branch = _default_branch(root, remote)
    fetch_error = None
    tip = None
    if branch:
        # No auto-maintenance: `git fetch` otherwise runs `gc --auto` / `maintenance
        # run --auto`, which repacks the user's repository and can prune their
        # worktree entries. The fetched ref is the only write this run makes there.
        fetched = _git(root, "-c", "maintenance.auto=false", "-c", "gc.auto=0",
                       "fetch", "--quiet", "--no-tags", remote,
                       f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}",
                       timeout=_FETCH_TIMEOUT_S)
        if fetched is None:
            fetch_error = "the fetch timed out or git is unavailable"
        elif fetched.returncode != 0:
            fetch_error = "git fetch failed"
        else:
            tip = _out(root, "rev-parse", "--verify", "--quiet",
                       f"refs/remotes/{remote}/{branch}^{{commit}}")
    ahead = behind = None
    shipped: list[str] = []
    if tip:
        counts = _out(root, "rev-list", "--left-right", "--count", f"HEAD...{tip}")
        try:
            ahead, behind = (int(x) for x in (counts or "").split())
        except ValueError:
            ahead = behind = None
        shipped = _shipped(root, tip, dirty or [])
    verdict = freshness_verdict(git_checkout=True, fetch_error=fetch_error,
                                default_branch=branch, head_sha=head, tip_sha=tip,
                                ahead=ahead, behind=behind, dirty_paths=dirty_names,
                                shipped_paths=shipped, remote=remote)
    return {**verdict, "toplevel": toplevel}


def _owner_record(path: Path) -> "int | None":
    """The pid this module wrote beside a tip copy it created, or None when `path` is
    not provably one: the name must match, the parent must sit directly in the system
    temporary directory, and the marker must be the one `add_tip_copy` writes. A
    matching name alone, or a stray `owner.pid`, is never proof."""
    try:
        parent = path.parent
        if path.name != "tip" or not parent.name.startswith(_TIP_PREFIX):
            return None
        if parent.parent.resolve() != Path(tempfile.gettempdir()).resolve():
            return None
        doc = json.loads((parent / _TIP_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("created_by") != _TIP_MARKER_OWNER:
        return None
    pid = doc.get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) else None


def _is_our_tip_copy(path: Path) -> bool:
    return _owner_record(path) is not None


def _owner_alive(path: Path) -> bool:
    """Is the run that created this tip copy still running? (A concurrent audit of the
    same checkout must keep its copy.) A copy with no provable owner counts as alive,
    so it is never removed."""
    pid = _owner_record(path)
    if pid is None:
        return True
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # exists, owned by someone else
    return True


def _remove_leftover_copies(root: Path) -> None:
    """Remove tip copies a hard-killed earlier run left registered. Only entries this
    module provably created (`<tmp>/ci-speedup-tip-*/tip` carrying its marker file)
    whose run is gone are touched; never
    `worktree prune`, which would also drop the user's own entries for worktrees that
    are offline."""
    listing = _out(root, "worktree", "list", "--porcelain")
    for line in (listing or "").splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
            if _is_our_tip_copy(path) and not _owner_alive(path):
                remove_tip_copy(root, path)


def add_tip_copy(root: Path, tip_sha: str) -> Path | str:
    """Check the tip out, detached, into a fresh temporary directory outside the
    checkout. Returns that path, or an error sentence. The user's hooks do not run."""
    _remove_leftover_copies(root)
    try:
        parent = Path(tempfile.mkdtemp(prefix=_TIP_PREFIX))
        (parent / _TIP_MARKER).write_text(
            json.dumps({"created_by": _TIP_MARKER_OWNER, "pid": os.getpid()}),
            encoding="utf-8")
        dest = parent / "tip"
    except OSError:
        return "a temporary directory for a clean copy of the default branch's tip could not be created"
    with tempfile.TemporaryDirectory(prefix="ci-speedup-nohooks-") as no_hooks:
        proc = _git(root, "-c", f"core.hooksPath={no_hooks}", "worktree", "add", "--quiet",
                    "--detach", str(dest), tip_sha, timeout=_FETCH_TIMEOUT_S)
    if proc is None or proc.returncode != 0:
        remove_tip_copy(root, dest)
        return "git could not create a clean copy of the default branch's tip"
    return dest


def remove_tip_copy(root: Path, dest: Path) -> None:
    """Remove the clean copy, its worktree registration and its temporary parent.
    Never raises; touches nothing it cannot prove this module created."""
    if not _is_our_tip_copy(dest):
        return
    _git(root, "worktree", "remove", "--force", str(dest))
    shutil.rmtree(dest.parent, ignore_errors=True)


def _shown(path: str) -> str:
    """A path safe to print or write as UTF-8 (undecodable bytes as \\xNN)."""
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def checkout_line(fresh: dict[str, Any]) -> str:
    """One agent-facing line naming which tree was audited (issue #561)."""
    status = fresh.get("status")
    if status == "tip":
        line = (f"Checkout: audited a clean copy of the tip of "
                f"`{fresh.get('remote') or 'origin'}/{fresh.get('default_branch')}` "
                f"({str(fresh.get('tip_sha') or '')[:7]}) because {fresh.get('reason')}. "
                "The local checkout was not modified.")
        shipped = fresh.get("shipped_paths") or []
        if shipped:
            line += (" Already on the default branch, so shipped rather than unfinished "
                     "work: " + ", ".join(_shown(p) for p in shipped[:20])
                     + (f" (+{len(shipped) - 20} more)" if len(shipped) > 20 else "") + ".")
        return line
    if status == "unverified":
        return (f"Checkout: WARNING {fresh.get('reason')}. Audited the local checkout as it "
                "stands; tell the user before presenting numbers.")
    return f"Checkout: {fresh.get('reason')}."


def stamp(fresh: dict[str, Any]) -> dict[str, Any]:
    """The verdict as stamped into the findings JSON: no local absolute paths."""
    out = {k: v for k, v in fresh.items() if k not in ("scan_tip", "toplevel")}
    out["shipped_paths"] = [_shown(p) for p in out.get("shipped_paths") or []]
    return out


@contextlib.contextmanager
def audited_tree(root: str | Path, repo: str | None) -> Iterator[tuple[str, dict[str, Any] | str]]:
    """Yield (tree to scan, verdict) for the checkout at `root`, or (root, error
    sentence) when the tip copy could not be created: the caller must stop then,
    never scan the stale checkout. A `root` below the checkout's top level maps to
    the same subdirectory of the tip copy. The copy is removed on exit."""
    fresh = probe_checkout(Path(root), repo)
    if not fresh["scan_tip"]:
        yield str(root), fresh
        return
    made = add_tip_copy(Path(root), fresh["tip_sha"])
    if isinstance(made, str):
        yield str(root), f"{fresh['reason']}, and {made}"
        return
    try:
        rel = os.path.relpath(Path(root).resolve(), Path(fresh["toplevel"]).resolve())
        target = made if rel == "." else made / rel
        yield str(target), fresh
    finally:
        remove_tip_copy(Path(root), made)


def print_checkout_line(fresh: dict[str, Any], *, stream=None) -> None:
    print(checkout_line(fresh), file=stream or sys.stdout, flush=True)
