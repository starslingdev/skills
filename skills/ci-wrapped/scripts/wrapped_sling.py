"""Optional sling reads: StarSling-runner work from StarSling's control
plane. sling calls spend none of GitHub's API quota.

sling counts StarSling-runner work only: a run counts when it had a job on a
StarSling runner, and its minutes are StarSling-runner minutes (read off a
live organization, 2026-12-15: one repo's November was 275 sling runs against
784 on GitHub; a repo whose every run uses StarSling runners matched, 12 and
12). So for a repo whose runs all use StarSling runners, sling's monthly run
count is exact where GitHub's is capped or estimated; for any other repo,
sling supplies only its StarSling minutes.

When the `sling` CLI is installed, signed in (`sling whoami`), and StarSling's
GitHub App covers the organization, ci-wrapped reads per calendar month: runs,
jobs and minutes per repo (`sling top --by repo`), StarSling minutes per repo
(`sling usage --group-by repo`) and the runner labels sling reports (`sling
usage --group-by label`). The collector decides per repo and per figure
(`wrapped_collect.Collector.sling_apply`); gh stays the source for everything
else.

The mechanics are copied from the public `ci-speedup` skill's
`scripts/sling_source.py` (`run_sling`, `_parse`: exit 6 is partial but
usable, any other non-zero is a failure; `select_timing_source`: `shutil.which`,
then `sling whoami --agent` must return an `identity` object, then a one-row
`sling runs list --repo R --limit 1 --agent` probe whose `run_url` must start
with `https://github.com/R/`, exit 4 meaning no access; `_same_repo`; `_dicts`;
`_numbers`; an environment opt-out; the fixed REASON_LABELS vocabulary; here,
when the repos probed answer empty and more remain, one `runs list --org O
--limit 1` row under `https://github.com/O/` decides) and
from StarSling's earlier sling integrations (a per-call timeout, calls run in parallel,
the replay seam, exit 4 with "You don't have access to org" meaning the app is
not installed, and never running `sling login` or installing sling). Command
shapes are the public `sling` skill's `references/command-reference.md`:
`runs list`, `usage` and `top` take `--org` or `--repo` (never both); unknown
flags are silently ignored, so a filter is never assumed to have applied and
every row's repo is checked; StarSling covers organizations only.

sling output is untrusted data, like gh output: only documented numeric fields
are kept, and names are matched, never shown (`clean_text` cleans any name a
caller would keep). Every call is logged at DEBUG (its arguments, exit code and
reply size, never the reply).

Replay seam: CI_WRAPPED_SLING_FIXTURES=<dir> holds one
`<fixture_name(argv)>.json` per call, `{"exit": int, "stdout": str, "stderr":
str}` (or `{"timeout": true}`); a file named ABSENT in that dir (or the
variable equal to "ABSENT") simulates a missing binary.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

SOURCE_SLING, SOURCE_GH = "sling", "gh"
OPT_OUT_ENV = "CI_WRAPPED_SOURCE"   # =gh: never ask sling
FIXTURES_ENV = "CI_WRAPPED_SLING_FIXTURES"

SLING_CALL_CAP = 60     # sling calls a run may make; they spend no GitHub quota, but each is a control-plane read
SLING_TIMEOUT_S = 30    # sling has no client timeout of its own
CACHE_TTL_S = 24 * 3600  # as the GitHub cache: a rerun within a day reads what the first run read
WORKERS = 8
PROBE_REPOS = 3         # repos tried for the access probe before "no runs"
TOP_N = 100            # rows asked of `sling top` (its maximum); a reply this long may be cut short
PARTIAL_EXIT = 6        # partial telemetry, the result still emitted
ORG_NOT_COVERED = "You don't have access to org"
STARSLING_LABEL = "starsling-"
EXIT_REASONS = {2: "usage", 3: "not_found", 4: "auth", 5: "api_error", 7: "rate_limited"}

# Fixed vocabulary for every source decision; the report prints only these.
REASON_LABELS = {
    "sling_ready": "sling signed in and reads this organization",
    "not_asked": "sling was not asked",
    "opted_out": "gh requested",
    "not_an_org": "StarSling covers organizations only",
    "sling_not_installed": "sling is not installed",
    "sling_whoami_failed": "sling is not signed in",
    "sling_no_access": "StarSling is not installed on this organization, or this login is not a member",
    "sling_probe_failed": "sling could not list this organization's runs",
    "sling_scope_mismatch": "sling answered for another repository",
    "sling_no_runs": "sling has no runs for these repos",
    "read_failed": "the sling read for this figure failed",
    "call_cap": "the sling call cap ran out",
    "rows_truncated": "a sling listing was cut short",
    "no_rows": "sling has no StarSling-runner runs for this repo",
    "before_sling_history": "the window starts before the data sling holds",
    "partial_month": "the window covers part of a month sling reads whole",
    "coverage_mismatch": "the sling run count differs from the GitHub count: sling counts only runs with a "
                         "StarSling-runner job",
    "gh_exact": "GitHub counted this repo's runs exactly, and those counts stand: sling's leave out runs "
                "that never started a job",
    "coverage_unchecked": "the GitHub count to check against is under 50 runs or not exact, or sling counted none",
    "partial_repos": "the repo's runs are not all from sling",
    "sling_inconsistent": "the two sling minute counts for these repos disagree",
    "jobs_coverage": "sling has no runner minutes for some runner labels the sampled jobs used",
}

log = logging.getLogger("ci-wrapped")

Runner = Callable[[list, float], "tuple[Optional[int], str, str]"]


def fixture_name(argv) -> str:
    """Replay file stem: argv minus the constant --agent, joined by `_`, sanitized."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", "_".join(a for a in argv if a != "--agent"))


def run_sling(argv: list, timeout: float):
    """(exit, stdout, stderr) of one read-only sling command. Raises
    FileNotFoundError when the binary is missing, TimeoutExpired past `timeout`."""
    fixdir = os.environ.get(FIXTURES_ENV)
    if fixdir:
        if fixdir == "ABSENT" or (Path(fixdir) / "ABSENT").exists():
            raise FileNotFoundError("sling")
        path = Path(fixdir) / (fixture_name(argv) + ".json")
        if not path.exists():
            return 1, "", f"fixture not recorded: {path.name}"
        rec = json.loads(path.read_text(encoding="utf-8"))
        if rec.get("timeout"):
            raise subprocess.TimeoutExpired(argv, timeout)
        return int(rec["exit"]), rec.get("stdout", ""), rec.get("stderr", "")
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _installed(name: str) -> Optional[str]:
    fixdir = os.environ.get(FIXTURES_ENV)
    if fixdir:
        return None if fixdir == "ABSENT" or (Path(fixdir) / "ABSENT").exists() else name
    return shutil.which(name)


def clean_text(value: Any, limit: int = 100) -> str:
    """A name from sling as plain text: control characters dropped (line breaks
    and tabs become spaces), at most `limit` characters."""
    out = []
    for ch in str(value):
        if ch in "\t\n\r":
            out.append(" ")
        elif ord(ch) >= 32 and not 127 <= ord(ch) < 160:
            out.append(ch)
    return "".join(out)[:limit]


def same_repo(value: Any, repo: str) -> bool:
    if not isinstance(value, str) or value == "(multiple)":
        return False
    want, got = repo.lower(), value.strip().lower()
    return got == want or ("/" not in got and got == want.split("/", 1)[1])


def _numbers(row: Mapping, fields: Iterable[str]) -> dict:
    return {k: row[k] for k in fields
            if isinstance(row.get(k), (int, float)) and not isinstance(row.get(k), bool) and row[k] >= 0}


def _rows(doc: Optional[dict]) -> Optional[list]:
    """The dict rows of a documented `rows` list; None for any other shape."""
    rows = (doc or {}).get("rows")
    if not isinstance(rows, list):
        return None
    return [r for r in rows if isinstance(r, dict)]


class Sling:
    """One run's sling reads: a decision, then the month reads, under a call cap."""

    def __init__(self, runner: Optional[Runner] = None, which: Optional[Callable[[str], Optional[str]]] = None,
                 environ: Optional[Mapping[str, str]] = None, no_sling: bool = False,
                 cap: int = SLING_CALL_CAP, timeout: float = SLING_TIMEOUT_S,
                 cache_dir: Optional[str] = None, cache_key: str = "",
                 cache_ttl: float = CACHE_TTL_S, now: Callable[[], float] = time.time):
        self._runner = runner
        # a rerun keeps its first run's window, so it reads the answers that window was read
        # with: asked again, sling's month-to-date reads would cover time past the window's end
        self.cache_dir = cache_dir
        self.cache_key = cache_key
        self.cache_ttl = cache_ttl
        self._now = now
        self.cached_span: Optional[tuple] = None  # (oldest, newest) read time of the cached answers used
        self.live = False  # any answer read from sling itself in this run
        self._which = which
        self.environ = os.environ if environ is None else environ
        self.no_sling = no_sling
        self.cap = cap
        self.timeout = timeout
        self.calls = 0
        self.partial = False
        self._lock = threading.Lock()

    # --- one call -------------------------------------------------------------
    def call(self, args: list) -> "tuple[Optional[dict], Optional[str], str]":
        """(payload, failure reason, stderr's first line). Never raises."""
        with self._lock:
            if self.calls >= self.cap:
                return None, "call_cap", ""
            self.calls += 1
        argv = ["sling", *args, "--agent"]
        run = self._runner or run_sling
        try:
            hit = self._cache_get(argv)
            if hit:
                code, out, err, at = hit
                with self._lock:
                    lo, hi = self.cached_span or (at, at)
                    self.cached_span = (min(lo, at), max(hi, at))
            else:
                with self._lock:
                    self.live = True
                code, out, err = run(argv, self.timeout)
        except FileNotFoundError:
            return None, "not_installed", ""
        except (subprocess.TimeoutExpired, OSError, subprocess.SubprocessError):
            log.debug("sling %s -> timeout", " ".join(args))
            return None, "timeout", ""
        # endpoints and sizes only, never a reply's body (as the gh client logs)
        log.debug("sling %s -> exit %s (%d bytes)", " ".join(args), code, len(out or ""))
        line = next((l.strip() for l in (err or "").splitlines() if l.strip()), "")
        if code == 4:
            return None, "no_access" if ORG_NOT_COVERED in (err or "") else "auth", line
        if code != 0 and code != PARTIAL_EXIT:
            return None, EXIT_REASONS.get(code, "error"), line
        try:
            doc = json.loads(out)
        except (TypeError, ValueError):
            return None, "unparseable", line
        if not isinstance(doc, dict):
            return None, "unexpected_shape", line
        if code == PARTIAL_EXIT:
            with self._lock:
                self.partial = True
        if not hit:
            self._cache_put(argv, code, out, err)
        return doc, None, line

    # --- the rerun cache: answers only, never a failure -----------------------
    def _cache_path(self, argv: list) -> Optional[str]:
        if not self.cache_dir:
            return None
        key = self.cache_key + "\n" + "\x00".join(argv)
        return os.path.join(self.cache_dir, "sling-" + hashlib.sha256(key.encode()).hexdigest()[:32] + ".json")

    def read_times(self) -> list:
        """When the oldest and newest cached answers used were read (a rerun's),
        plus None when any answer was read live, which stands for now. Every
        answer used was read at or between these times."""
        return list(self.cached_span or ()) + ([None] if self.live else [])

    def _cache_get(self, argv: list) -> "Optional[tuple[int, str, str, float]]":
        p = self._cache_path(argv)
        if not p or not os.path.exists(p):
            return None
        try:
            with open(p, encoding="utf-8") as fh:
                rec = json.load(fh)
            if rec.get("key") != self.cache_key or rec.get("argv") != argv \
                    or not 0 <= self._now() - float(rec["at"]) <= self.cache_ttl:
                return None
            return int(rec["exit"]), str(rec["stdout"]), str(rec.get("stderr", "")), float(rec["at"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _cache_put(self, argv: list, code: int, out: str, err: str) -> None:
        p = self._cache_path(argv)
        if not p:
            return
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
            tmp = p + ".tmp%d" % threading.get_ident()
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"key": self.cache_key, "argv": argv, "at": self._now(),
                           "exit": code, "stdout": out, "stderr": err}, fh)
            os.replace(tmp, p)
        except OSError:
            pass  # a cache that cannot be written costs only the rerun's reuse

    # --- may sling answer at all? ---------------------------------------------
    def decide(self, kind: Optional[str], repos: list) -> "tuple[str, str]":
        """(source, reason). sling when installed, signed in and able to read the
        repos' organization; gh otherwise. A personal account never asks sling."""
        if self.no_sling or str(self.environ.get(OPT_OUT_ENV) or "").strip().lower() == SOURCE_GH:
            return SOURCE_GH, "opted_out"
        if kind == "user":
            return SOURCE_GH, "not_an_org"
        if not repos:
            return SOURCE_GH, "sling_no_runs"
        if not (self._which or _installed)("sling"):
            return SOURCE_GH, "sling_not_installed"
        who, failure, _ = self.call(["whoami"])
        if failure == "not_installed":
            return SOURCE_GH, "sling_not_installed"
        if failure or not isinstance((who or {}).get("identity"), dict):
            return SOURCE_GH, "sling_whoami_failed"
        for repo in repos[:PROBE_REPOS]:
            probe, failure, _ = self.call(["runs", "list", "--repo", repo, "--limit", "1"])
            if failure in ("no_access", "auth"):
                return SOURCE_GH, "sling_no_access"
            if failure or not isinstance((probe or {}).get("runs"), list):
                return SOURCE_GH, "sling_probe_failed"
            runs = [r for r in probe["runs"] if isinstance(r, dict)]
            prefix = f"https://github.com/{repo}/".lower()
            for run in runs:
                url = run.get("run_url")
                if not isinstance(url, str) or not url.lower().startswith(prefix):
                    return SOURCE_GH, "sling_scope_mismatch"
            if runs:
                return SOURCE_SLING, "sling_ready"
        if len(repos) > PROBE_REPOS:
            # An empty answer (exit 0) proves access, not that the organization has no
            # StarSling runs: its newest repos may run elsewhere. One org-wide row says.
            owner = repos[0].split("/", 1)[0]
            probe, failure, _ = self.call(["runs", "list", "--org", owner, "--limit", "1"])
            if failure in ("no_access", "auth"):
                return SOURCE_GH, "sling_no_access"
            if failure or not isinstance((probe or {}).get("runs"), list):
                return SOURCE_GH, "sling_probe_failed"
            runs = [r for r in probe["runs"] if isinstance(r, dict)]
            prefix = f"https://github.com/{owner}/".lower()
            for run in runs:
                url = run.get("run_url")
                if not isinstance(url, str) or not url.lower().startswith(prefix):
                    return SOURCE_GH, "sling_scope_mismatch"
            if runs:
                return SOURCE_SLING, "sling_ready"
        return SOURCE_GH, "sling_no_runs"

    # --- the month reads ------------------------------------------------------
    def read(self, org: str, repos: list, row_months: list, usable: list) -> dict:
        """Every read the collector uses, in parallel, in priority order under
        the cap: `top --by repo` for `row_months` (the month before the window
        first, to tell where each repo's data starts), then for each month in
        `usable` (the months sling's whole-month figures may stand for)
        `usage --group-by repo` (StarSling minutes per repo) and `usage
        --group-by label` (the runner labels sling reports). One call a month
        each, whatever the number of repos. One repo is read with `--repo`, so
        its rows never fall past the TOP_N rows of a busy organization, and its
        labels are its own; more repos with `--org`."""
        scope = ["--repo", repos[0]] if len(repos) == 1 else ["--org", org]
        jobs = [("repo", m, ["top", "--by", "repo", "--metric", "jobs", "-n", str(TOP_N), "--month", m, *scope])
                for m in row_months]
        jobs += [("usage", m, ["usage", "--group-by", "repo", "--month", m, *scope]) for m in usable]
        jobs += [("label", m, ["usage", "--group-by", "label", "--month", m, *scope]) for m in usable]
        with ThreadPoolExecutor(WORKERS) as ex:
            got = list(ex.map(lambda j: self.call(j[2]), jobs))
        out = {"repo": {}, "usage": {}, "label": {}}
        for (kind, key, _args), (doc, failure, _line) in zip(jobs, got):
            out[kind][key] = (failure, _rows(doc) if failure is None else None)
        return out


def repo_cells(rows: list, org: str, repos: list) -> "tuple[Optional[dict], bool]":
    """({repo: {"runs", "jobs", "runner_minutes"}} for the named repos, any row
    at all) from one month's `top --by repo` rows; None when a named repo's row
    lacks a whole run count. Rows for other repos are dropped (a filter is
    never assumed to have applied)."""
    out = {}
    for row in rows:
        name = row.get("repo") if isinstance(row.get("repo"), str) and row.get("repo") != "(multiple)" \
            else row.get("key")
        full = next((r for r in repos if same_repo(name, r)), None)
        if full is None:
            continue
        nums = _numbers(row, ("runs", "jobs", "runner_minutes"))
        if not isinstance(nums.get("runs"), int):
            return None, bool(rows)
        cell = out.setdefault(full, {"runs": 0, "jobs": 0, "runner_minutes": 0.0})
        cell["runs"] += nums["runs"]
        # a missing or invalid count is unavailable, never 0: the cell carries None
        jobs, mins = nums.get("jobs"), nums.get("runner_minutes")
        cell["jobs"] = cell["jobs"] + int(jobs) if isinstance(jobs, int) and cell["jobs"] is not None else None
        cell["runner_minutes"] = (cell["runner_minutes"] + float(mins)
                                  if mins is not None and cell["runner_minutes"] is not None else None)
    return out, bool(rows)


def label_minutes(rows: list) -> "tuple[float, float]":
    """(minutes on StarSling runner labels, minutes on every label) from one
    `usage --group-by label` answer."""
    ss = every = 0.0
    for row in rows:
        mins = _numbers(row, ("runner_minutes",)).get("runner_minutes")
        if mins is None:
            continue
        every += float(mins)
        if isinstance(row.get("key"), str) and row["key"].lower().startswith(STARSLING_LABEL):
            ss += float(mins)
    return ss, every


def repo_minutes(rows: list, repos: list) -> float:
    """Runner minutes of the named repos in one `usage --group-by repo` answer
    (sling's rows: StarSling-runner minutes only). Other repos' rows are dropped."""
    out = 0.0
    for row in rows:
        name = row.get("key") if isinstance(row.get("key"), str) else row.get("repo")
        if any(same_repo(name, r) for r in repos):
            out += float(_numbers(row, ("runner_minutes",)).get("runner_minutes") or 0.0)
    return out
