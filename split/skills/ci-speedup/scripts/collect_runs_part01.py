#!/usr/bin/env python3
"""ci-speedup gh-data sizer.

Reads the static-scan findings JSON, samples GitHub Actions run history via
the gh API, and attaches measured wall-clock + runner-minute deltas to every
finding using the critical-path / cluster-floor model from
`references/wall-clock-methodology.md`.

Frugal gh strategy:
  - one `workflows` list per repo
  - one `total_count` query per workflow (30-day volume — Term 0)
  - one `jobs` listing per sampled successful run (default: 8)
  - no per-step API calls; step timings come from the job JSON
  - atomic-write the output JSON (`.partial` → rename)

CLI:
    collect_runs.py --in <findings.json> --out <out.json> --repo <owner/name>
                    [--max-runs N]
"""
from __future__ import annotations

import argparse
import base64
import copy
import datetime as _dt
import fnmatch
import functools
import hashlib
import itertools
import json
import logging
import math
import os
import posixpath as _posixpath
import random
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from urllib.parse import quote
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

_DIR = Path(__file__).resolve().parent
if str(_DIR) not in sys.path:
    sys.path.insert(0, str(_DIR))

from gate_frequency_contract import (
    GATE_BOOKKEEPING_CUTOFF_S as _GATE_BOOKKEEPING_CUTOFF_S,
    GATE_INTERVAL_Z as _GATE_INTERVAL_Z,
    GATE_MIN_COUNT_FOR_RANKING as _GATE_MIN_COUNT_FOR_RANKING,
    GATE_SHORT_SAMPLE_DAYS,
)
from pr_sample_contract import (
    PR_SAMPLE_CANDIDATE_PAGE_CAP as _PR_CANDIDATE_PAGE_CAP,
    PR_SAMPLE_JOB_LIST_READ_CAP as _PR_SAMPLE_JOB_LIST_READ_CAP,
    PR_SAMPLE_MIN_DISTINCT_DAYS as _PR_SAMPLE_MIN_DISTINCT_DAYS,
    PR_SAMPLE_TARGET as _PR_SAMPLE_TARGET,
)

logger = logging.getLogger("collect_runs")
sys.modules.setdefault("collect_runs", sys.modules[__name__])

import sling_source  # noqa: E402  (sling-first run timings, issue #562)

from wall_clock import (  # noqa: E402
    PrPopulation,
    WallClockContext,
    _cap_wall_clock,
    _cap_wall_clock_cross_workflow,
    _concurrent_workflows,
    _resolve_job_p50,
    _wf_basename,
    bound_commit_projection,
    bound_within_workflow, CASCADE,
    credit_detrigger,
    credit_shared_substep,
    observed_commit_wall_s,
    project_commit_wall,
    size_wall_clock,
)

from workflow_steps import is_group_step, job_walk  # noqa: E402
import joint_scenario as joint  # noqa: E402
from tsconfig import project_no_emit  # noqa: E402
from detectors import (  # noqa: E402
    PATTERNS as _REGISTERED_PATTERNS,
    CollectedRuns,
    append_collected_findings,
    registered_mapping,
)



_FIXTURE_SAFE_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
)


_FIXTURE_OPERATOR_WORDS = ((">=", "gte"), ("<=", "lte"), (">", "gt"), ("<", "lt"))


def _fixture_name(endpoint: str, ext: str) -> str:
    endpoint_safe = endpoint
    for op, word in _FIXTURE_OPERATOR_WORDS:
        endpoint_safe = endpoint_safe.replace(op, word)
    safe = "".join(c if c in _FIXTURE_SAFE_CHARS else "_" for c in endpoint_safe)
    if len(safe) > 200:
        safe = safe[:200] + hashlib.sha256(endpoint.encode()).hexdigest()[:8]
    return f"{safe}.{ext}"


_FETCH_CONCURRENCY_DEFAULT = 12
_FETCH_CONCURRENCY_MAX = 100


def _resolve_fetch_concurrency() -> int:
    raw = os.environ.get("CI_SPEEDUP_FETCH_CONCURRENCY")
    if not raw:
        return _FETCH_CONCURRENCY_DEFAULT
    try:
        width = int(raw)
    except ValueError:
        logger.warning("CI_SPEEDUP_FETCH_CONCURRENCY=%r is not an integer; using default %d",
                       raw, _FETCH_CONCURRENCY_DEFAULT)
        return _FETCH_CONCURRENCY_DEFAULT
    clamped = max(1, min(width, _FETCH_CONCURRENCY_MAX))
    if clamped != width:
        logger.warning("CI_SPEEDUP_FETCH_CONCURRENCY=%d out of range [1, %d]; clamped to %d",
                       width, _FETCH_CONCURRENCY_MAX, clamped)
    return clamped


_FETCH_CONCURRENCY = _resolve_fetch_concurrency()  # report-defaults: internal

_TEXT_WINDOW = 2 * _FETCH_CONCURRENCY      # 24 at the default width 12
_TEXT_LOW_WATER = _FETCH_CONCURRENCY       # 12 at the default width 12


_REST_RATE_PER_MIN = 600

_REST_BURST = 100

_ROUTE_ID_RE = re.compile(r"\d+")
_ROUTE_SHA_RE = re.compile(r"[0-9a-f]{7,40}")


def _route_key(endpoint: str) -> str:
    segs = endpoint.split("?", 1)[0].split("/")
    out: list[str] = []
    i = 0
    while i < len(segs):
        seg = segs[i]
        if seg == "repos" and i + 2 < len(segs):
            out.extend(["repos", "*", "*"])       # {owner}/{repo} are params, not routes
            i += 3
            continue
        if seg == "contents":
            out.extend(["contents", "*"])         # {path} may contain slashes — one param
            break
        out.append("*" if (_ROUTE_ID_RE.fullmatch(seg) or _ROUTE_SHA_RE.fullmatch(seg))
                   else seg)
        i += 1
    return "/".join(out)


class _RestRateLimiter:

    def __init__(self, per_min: int = _REST_RATE_PER_MIN,
                 burst: int = _REST_BURST,
                 now: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._capacity = float(burst)
        self._rate = per_min / 60.0          # tokens per second
        self._now = now
        self._sleep = sleep
        self._lock = threading.Lock()
        self._tokens = float(burst)
        self._last = now()

    _TOKEN_EPS = 1e-9

    def acquire(self, route: str = "") -> None:
        while True:
            with self._lock:
                now = self._now()
                tokens = min(self._capacity,
                             self._tokens + max(0.0, now - self._last) * self._rate)
                self._last = now
                if tokens >= 1.0 - self._TOKEN_EPS:
                    self._tokens = max(0.0, tokens - 1.0)
                    return
                self._tokens = tokens
                wait = (1.0 - tokens) / self._rate
            logger.debug("rate governor: REST budget dry (next call on route %s) — "
                         "pausing %.2fs", route or "?", wait)
            self._sleep(wait)


_POOL_LOCK = threading.Lock()
_FETCH_POOL: ThreadPoolExecutor | None = None


def _fetch_pool() -> ThreadPoolExecutor:
    global _FETCH_POOL
    with _POOL_LOCK:
        if _FETCH_POOL is None:
            _FETCH_POOL = ThreadPoolExecutor(max_workers=_FETCH_CONCURRENCY,
                                             thread_name_prefix="gh-fetch")
        return _FETCH_POOL


_NO_PREFETCH = object()


_NO_BUFFER_WARNED: set[str] = set()


def _note_no_buffer(client: Any, method: str) -> None:
    key = f"{type(client).__module__}.{type(client).__name__}.{method}"
    if key in _NO_BUFFER_WARNED:
        return
    _NO_BUFFER_WARNED.add(key)
    logger.debug("prefetch: client %s has no %s() — this run's fetches for that seam "
                 "are issued serially at their call sites", type(client).__name__, method)


def _prefetch_json(client: Any, endpoints: Any, *, allow_missing: bool = False) -> None:
    fn = getattr(client, "prefetch_json", None)
    if fn is None:
        _note_no_buffer(client, "prefetch_json")
        return
    fn(endpoints, allow_missing=allow_missing)


def _prefetch_text(client: Any, endpoints: Any) -> None:
    fn = getattr(client, "prefetch_text", None)
    if fn is None:
        _note_no_buffer(client, "prefetch_text")
        return
    fn(endpoints)



_GH_MAX_ATTEMPTS = 3
_GH_RATE_LIMIT_FLOOR_S = 60.0
_GH_TRANSIENT_BASE_S = 1.0
_GH_JITTER_S = 5.0
_GH_MAX_BACKOFF_S = 300.0
_GH_MAX_GIVEUPS = 2
_GH_TOTAL_BACKOFF_BUDGET_S = 900.0
_GH_MAX_PAGES = 50

_HTTP_STATUS_RE = re.compile(r"http\D{0,3}(\d{3})", re.IGNORECASE)
_HTTP_STATUS_LINE_RE = re.compile(r"^HTTP/[\d.]+\s+(\d{3})", re.IGNORECASE)


def _http_status_from_stderr(stderr: str) -> int | None:
    m = _HTTP_STATUS_RE.search(stderr or "")
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:                                          # pragma: no cover
        return None


_HEADER_TERMINATORS = ("\n\n", "\n\r\n", "\r\n\r\n", "\r\n\n")


def _split_header_block(rest: str) -> tuple[str, str] | None:
    if rest.startswith("\n"):                   # blank line immediately: no headers
        return "", rest[1:]
    if rest.startswith("\r\n"):
        return "", rest[2:]
    best: tuple[int, int] | None = None         # (index, terminator length)
    for term in _HEADER_TERMINATORS:
        i = rest.find(term)
        if i == -1:
            continue
        if best is None or i < best[0] or (i == best[0] and len(term) > best[1]):
            best = (i, len(term))
    if best is None:
        return None
    i, n = best
    return rest[:i], rest[i + n:]


def _split_headers_body(stdout: str) -> tuple[int | None, dict[str, str], str]:
    if not stdout:
        return None, {}, ""
    first, sep, rest = stdout.partition("\n")
    m = _HTTP_STATUS_LINE_RE.match(first.strip())
    if not sep or not m:
        return None, {}, stdout
    split = _split_header_block(rest)
    if split is None:                           # unterminated header block
        return None, {}, stdout
    head, body = split
    status = int(m.group(1))
    headers: dict[str, str] = {}
    for line in head.splitlines():
        key, kv_sep, value = line.partition(":")
        if kv_sep:
            headers[key.strip().lower()] = value.strip()
    return status, headers, body


_ESCAPE_FLAG = "--allow-escape-sequences"

_ESCAPE_FLAG_SUPPORTED = True
_ESCAPE_FLAG_LOCK = threading.Lock()

_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;:<=>?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[ -/]*[0-~]")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _strip_terminal_escapes(text: str) -> str:
    if not text or "\x1b" not in text and not _CONTROL_CHAR_RE.search(text):
        return text
    return _CONTROL_CHAR_RE.sub("", _ANSI_ESCAPE_RE.sub("", text))


def _gh_argv(endpoint: str) -> list[str]:
    argv = ["gh", "api", "-i"]
    if _ESCAPE_FLAG_SUPPORTED:
        argv.append(_ESCAPE_FLAG)
    argv.append(endpoint)
    return argv


def _flag_was_rejected(stderr: str) -> bool:
    s = (stderr or "").lower()
    return _ESCAPE_FLAG in s and ("unknown flag" in s or "unknown shorthand" in s
                                  or "flag provided but not defined" in s)


def _classify_gh_failure(stderr: str, status: int | None = None,
                         headers: dict[str, str] | None = None) -> str:
    s = (stderr or "").lower()
    if status is None:
        status = _http_status_from_stderr(s)
    limited = ("rate limit" in s or "abuse detection" in s
               or "exceeded a secondary" in s)
    h = headers or {}
    if status in (403, 429):
        remaining = str(h.get("x-ratelimit-remaining", "")).strip()
        if remaining == "0" or str(h.get("retry-after", "")).strip():
            return "rate_limit"
    if status == 429 or limited:
        return "rate_limit"
    if status == 401:
        return "auth"
    if status == 403 and (
            "bad credentials" in s
            or "requires authentication" in s
            or "token expired" in s
            or "token has expired" in s):
        return "auth"
    if status == 404:
        return "not_found"
    if status == 403:
        return "forbidden"
    if status is not None and 500 <= status <= 599:
        return "server_error"
    return "other"


class GhClient:
    def __init__(self) -> None:
        self.queries = 0
        self.errors = 0
        self.rest_request_budget: int | None = None
        self.rest_budget_exhausted = False
        self.stop_at: float | None = None
        self.time_limit_reached = False
        self._rest_core_attempts = 0
        self._rest_search_attempts = 0
        self._rest_remaining: int | None = None
        self._graphql_attempts = 0
        self._graphql_points: int | None = 0
        self._graphql_remaining: int | None = None
        self._lock = threading.Lock()
        self._governor = _RestRateLimiter()
        self._prefetched_json: dict[tuple[str, bool], deque[Any]] = {}
        self._prefetched_text: dict[str, deque[str | None]] = {}
        self._text_plan: deque[str] = deque()
        self.prefetch_unconsumed = 0
        self._blocked_until = 0.0
        self._gave_up = False
        self._had_successful_invoke = False
        self._consecutive_auth_failures = 0
        self._consecutive_plain_job_forbidden = 0
        self._plain_job_forbidden_uncounted = 0
        self.auth_interrupted = False
        self.job_fetch_count = 0
        self.job_fetch_failed_count = 0
        self._giveups = 0
        self._backoff_spent = 0.0
        self._failure_status_by_endpoint: dict[str, int | None] = {}
        self._failure_message_by_endpoint: dict[str, str] = {}
        self._fixtures_dir = os.environ.get("CI_SPEEDUP_GH_FIXTURES") or None
        self.probe_failure: str | None = None
        self._record_dir = os.environ.get("CI_SPEEDUP_GH_RECORD") or None
        self._recorded_from: dict[str, str] = {}
        self._replay_access_log = os.environ.get("CI_SPEEDUP_GH_FIXTURES_LOG") or None

    def _bump(self, *, query: bool = False, error: bool = False) -> None:
        with self._lock:
            self.queries += int(query)
            self.errors += int(error)

    def _reserve_rest_request(self, endpoint: str) -> bool:
        with self._lock:
            if self._gave_up:
                self.errors += 1
                return False
            if endpoint.partition("/")[0] == "search":
                self._rest_search_attempts += 1
                return True
            if (self.rest_request_budget is not None
                    and self._rest_core_attempts >= self.rest_request_budget):
                self.errors += 1
                self.rest_budget_exhausted = True
                self._gave_up = True
                logger.warning("GitHub REST request budget exhausted; collection will stop")
                return False
            self._rest_core_attempts += 1
            return True

    def _observe_rest_quota(self, headers: dict[str, str]) -> None:
        if headers.get("x-ratelimit-resource", "core") != "core":
            return
        remaining = headers.get("x-ratelimit-remaining", "")
        if not remaining.isdecimal():
            return
        with self._lock:
            value = int(remaining)
            if self._rest_remaining is None or value < self._rest_remaining:
                self._rest_remaining = value
            if self.rest_request_budget is not None:
                self.rest_request_budget = min(
                    self.rest_request_budget, self._rest_core_attempts + max(0, value - 1))
                if value <= 1:
                    self.rest_budget_exhausted = True
                    self._gave_up = True

    def api_usage(self) -> dict[str, Any]:
        with self._lock:
            return {
                "rest_core_requests": self._rest_core_attempts,
                "rest_search_requests": self._rest_search_attempts,
                "rest_remaining": self._rest_remaining,
                "graphql_requests": self._graphql_attempts,
                "graphql_points": self._graphql_points,
                "graphql_remaining": self._graphql_remaining,
                "rest_budget_exhausted": self.rest_budget_exhausted,
            }

    def record_job_fetch(self, failed: bool) -> None:
        with self._lock:
            self.job_fetch_count += 1
            self.job_fetch_failed_count += int(failed)

    def _remember_failure_status(
            self, endpoint: str, status: int | None, message: str = "") -> None:
        with self._lock:
            self._failure_status_by_endpoint[endpoint] = status
            if message:
                self._failure_message_by_endpoint[endpoint] = message
            else:
                self._failure_message_by_endpoint.pop(endpoint, None)

    def _clear_failure_status(self, endpoint: str) -> None:
        with self._lock:
            self._failure_status_by_endpoint.pop(endpoint, None)
            self._failure_message_by_endpoint.pop(endpoint, None)

    def failure_status(self, endpoint: str) -> int | None:
        with self._lock:
            return self._failure_status_by_endpoint.get(endpoint)

    def failure_message(self, endpoint: str) -> str | None:
        with self._lock:
            return self._failure_message_by_endpoint.get(endpoint)

    def recover_failure(self, endpoint: str) -> None:
        with self._lock:
            if endpoint in self._failure_status_by_endpoint:
                self.errors = max(0, self.errors - 1)
                del self._failure_status_by_endpoint[endpoint]
                self._failure_message_by_endpoint.pop(endpoint, None)

    @property
    def gave_up(self) -> bool:
        with self._lock:
            return self._gave_up

    def _stop_if_out_of_time(self) -> None:
        if self.stop_at is None or time.monotonic() < self.stop_at:
            return
        with self._lock:
            if self._gave_up:
                return
            self.time_limit_reached = True
        self._trip_breaker("the data pass reached its time limit")

    def _trip_breaker(self, why: str) -> None:
        with self._lock:
            already = self._gave_up
            self._gave_up = True
        if not already:
            self._warn_giving_up(why)

    @staticmethod
    def _warn_giving_up(why: str) -> None:
        logger.warning(
            "gh: GIVING UP on the whole gh pass — %s. Every remaining call will "
            "fail immediately (no backoff). A sustained block cannot be waited "
            "out inside a useful wall-clock, so the audit aborts with a DISCLOSED "
            "coverage gap rather than hanging for hours and then rendering a "
            "confident report off whatever survived.", why)

    def _note_giveup(self, kind: str) -> None:
        with self._lock:
            self._giveups += 1
            n = self._giveups
        if n >= _GH_MAX_GIVEUPS:
            self._trip_breaker(
                f"{n} endpoint(s) exhausted their retries against a sustained "
                f"{kind.replace('_', ' ')} (limit {_GH_MAX_GIVEUPS})")

    def _note_success(self) -> None:
        with self._lock:
            self._giveups = 0

    def _spend_backoff(self, seconds: float) -> None:
        with self._lock:
            self._backoff_spent += max(0.0, seconds)
            spent = self._backoff_spent
        if spent >= _GH_TOTAL_BACKOFF_BUDGET_S:
            self._trip_breaker(
                f"cumulative gh backoff reached {spent:.0f}s "
                f"(budget {_GH_TOTAL_BACKOFF_BUDGET_S:.0f}s)")

    def _record(self, endpoint: str, ext: str, payload: str) -> None:
        fname = _fixture_name(endpoint, ext)
        with self._lock:
            prior = self._recorded_from.get(fname)
            if prior is not None and prior != endpoint:
                raise RuntimeError(
                    f"gh record: fixture name collision on {fname!r} — endpoint "
                    f"{endpoint!r} maps to the same file already recorded from "
                    f"{prior!r} (the lossy _fixture_name mapping). Refusing to "
                    f"overwrite: the corpus could not replay both, and the survivor "
                    f"would be served under the loser's name (valid-but-WRONG JSON). "
                    f"Widen _fixture_name or record these endpoints separately.")
            self._recorded_from[fname] = endpoint      # claimed: a collider now raises
        record_dir = Path(self._record_dir)
        final = record_dir / fname
        tmp = record_dir / f".{fname}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            record_dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, final)                      # whole, or not there at all
        except OSError as e:
            logger.warning("gh record: failed to write fixture for %s: %s", endpoint, e)
        finally:
            try:
                tmp.unlink()                            # a no-op after a successful rename
            except OSError:
                pass

    def _note_replay_access(self, fname: str) -> None:
        if not self._replay_access_log:
            return
        try:
            with self._lock, open(self._replay_access_log, "a", encoding="utf-8") as fh:
                fh.write(fname + "\n")
        except OSError:
            pass


    def _take_prefetched(self, buf: dict[Any, deque], key: Any) -> Any:
        with self._lock:
            q = buf.get(key)
            if not q:
                return _NO_PREFETCH
            value = q.popleft()
            if not q:
                del buf[key]
            return value

    def _park(self, buf: dict[Any, deque], key: Any, value: Any) -> None:
        buf.setdefault(key, deque()).append(value)

    def prefetch_json(self, endpoints: Any, *, allow_missing: bool = False) -> None:
        todo = [e for e in dict.fromkeys(endpoints) if e]
        if not todo:
            return
        logger.debug("prefetch: %d json endpoint(s) at width %d",
                     len(todo), _FETCH_CONCURRENCY)
        results = list(_fetch_pool().map(
            lambda e: self._json_live(e, allow_missing), todo))
        with self._lock:
            for endpoint, result in zip(todo, results):
                self._park(self._prefetched_json, (endpoint, bool(allow_missing)), result)

    def prefetch_text(self, endpoints: Any) -> None:
        todo = [e for e in dict.fromkeys(endpoints) if e]
        if not todo:
            return
        logger.debug("prefetch: %d log endpoint(s) queued, window %d at width %d",
                     len(todo), _TEXT_WINDOW, _FETCH_CONCURRENCY)
        with self._lock:
            self._text_plan.extend(todo)
        self._pump_text()

    def _pump_text(self) -> None:
        with self._lock:
            parked = sum(len(q) for q in self._prefetched_text.values())
            if parked > _TEXT_LOW_WATER or not self._text_plan:
                return
            take = min(_TEXT_WINDOW - parked, len(self._text_plan))
            batch = [self._text_plan.popleft() for _ in range(take)]
        results = list(_fetch_pool().map(
            lambda e: self._text_live(e, allow_missing=True), batch))
        with self._lock:
            for endpoint, result in zip(batch, results):
                self._park(self._prefetched_text, endpoint, result)

    def _unqueue_text(self, endpoint: str) -> None:
        with self._lock:
            try:
                self._text_plan.remove(endpoint)
            except ValueError:
                pass

    def _warn_flag_mismatch(self, endpoint: str, allow_missing: bool) -> None:
        with self._lock:
            stranded = (endpoint, not bool(allow_missing)) in self._prefetched_json
        if stranded:
            logger.warning(
                "prefetch: %s was prefetched with allow_missing=%s but requested with "
                "allow_missing=%s — the plan disagrees with its call site about whether a "
                "failure here counts; fetching live under the call site's rule",
                endpoint, not bool(allow_missing), bool(allow_missing))

    def drain_prefetch(self) -> int:
        with self._lock:
            n = (sum(len(q) for q in self._prefetched_json.values())
                 + sum(len(q) for q in self._prefetched_text.values())
                 + len(self._text_plan))
            self._prefetched_json.clear()
            self._prefetched_text.clear()
            self._text_plan.clear()
        self.prefetch_unconsumed += n
        return n

    def _replay_json(self, endpoint: str, allow_missing: bool) -> Any:
        path = Path(self._fixtures_dir) / _fixture_name(endpoint, "json")
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            if not allow_missing:
                self._bump(error=True)
            return None
        self._note_replay_access(path.name)
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            if not allow_missing:
                self._bump(error=True)
            return None

    def _replay_text(self, endpoint: str, allow_missing: bool) -> str | None:
        path = Path(self._fixtures_dir) / _fixture_name(endpoint, "txt")
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            if not allow_missing:
                self._bump(error=True)
            return None
        self._note_replay_access(path.name)
        return raw

    def _rate_limit_wait(self, headers: dict[str, str], attempt: int) -> float:
        wait: float | None = None
        floored = True
        try:
            if headers.get("retry-after"):
                wait = float(headers["retry-after"])
                floored = False             # the server's own answer for THIS block
            elif headers.get("x-ratelimit-reset"):
                wait = float(headers["x-ratelimit-reset"]) - time.time()
        except (TypeError, ValueError):
            wait = None
        if wait is None or wait <= 0:
            wait = _GH_RATE_LIMIT_FLOOR_S * (2 ** (attempt - 1))
        elif floored:
            wait = max(wait, _GH_RATE_LIMIT_FLOOR_S)
        wait += random.uniform(0, _GH_JITTER_S)
        return min(max(wait, 1.0), _GH_MAX_BACKOFF_S)

    def _record_block(self, wait: float) -> None:
        with self._lock:
            self._blocked_until = max(self._blocked_until, time.time() + wait)

    def _sleep_until_unblocked(self, *, retry_at_cap: bool = False) -> None:
        served_until = 0.0
        while True:
            with self._lock:
                if self._gave_up:
                    return
                until = self._blocked_until
            if until <= served_until:   # already served this block; a further wait is
                return                  # the caller's next attempt to earn, not ours
            delay = until - time.time()
            if delay <= 0:
                return
            served_until = until
            served = _GH_MAX_BACKOFF_S if retry_at_cap else min(delay, _GH_MAX_BACKOFF_S)
            retry_at_cap = False  # any later extension uses its own remaining delay
            if self.stop_at is not None:
                served = min(served, max(0.0, self.stop_at - time.monotonic()))
            time.sleep(served)
            self._spend_backoff(served)

    def _invoke(self, endpoint: str, *, timeout: int,
                allow_missing: bool) -> str | None:
        self._stop_if_out_of_time()
        if self.gave_up:
            self._bump(error=True)
            logger.debug("gh api %s: skipped — the client gave up (rate-limit "
                         "breaker tripped); counted as a coverage gap", endpoint)
            return None
        retry_at_cap = False
        for attempt in range(1, _GH_MAX_ATTEMPTS + 1):
            self._sleep_until_unblocked(retry_at_cap=retry_at_cap)
            retry_at_cap = False
            self._stop_if_out_of_time()
            if self.gave_up:            # the breaker can trip while we were asleep
                self._bump(error=True)
                return None
            self._governor.acquire(_route_key(endpoint))
            self._stop_if_out_of_time()     # the wait for a slot can cross the limit
            if not self._reserve_rest_request(endpoint):
                return None
            headers: dict[str, str] = {}
            status: int | None = None
            failure_message = ""
            try:
                r = subprocess.run(
                    _gh_argv(endpoint),
                    capture_output=True, text=True, timeout=timeout,
                )
                if r.returncode != 0 and _flag_was_rejected(r.stderr or ""):
                    global _ESCAPE_FLAG_SUPPORTED
                    with _ESCAPE_FLAG_LOCK:
                        if _ESCAPE_FLAG_SUPPORTED:
                            _ESCAPE_FLAG_SUPPORTED = False
                            logger.debug(
                                "gh does not support %s — falling back to a "
                                "plain `gh api` for the rest of this run",
                                _ESCAPE_FLAG)
                    self._governor.acquire(_route_key(endpoint))
                    self._stop_if_out_of_time()
                    if not self._reserve_rest_request(endpoint):
                        return None
                    self._bump(query=True)
                    r = subprocess.run(
                        _gh_argv(endpoint),
                        capture_output=True, text=True, timeout=timeout,
                    )
            except FileNotFoundError as e:      # gh isn't installed — retrying can't help
                with self._lock:
                    self._consecutive_auth_failures = 0
                if not allow_missing:
                    self._bump(error=True)
                    print(f"gh error: {e}", file=sys.stderr)
                return None
            except subprocess.TimeoutExpired as e:
                kind, stderr, r = "server_error", f"timed out after {timeout}s: {e}", None
            except (OSError, UnicodeDecodeError) as e:
                with self._lock:
                    self._consecutive_auth_failures = 0
                self._bump(error=True)
                print(f"gh error: {e}", file=sys.stderr)
                return None
            else:
                status, headers, body = _split_headers_body(r.stdout or "")
                self._observe_rest_quota(headers)
                body = _strip_terminal_escapes(body)
                if r.returncode == 0:
                    self._clear_failure_status(endpoint)
                    self._note_success()
                    with self._lock:
                        self._had_successful_invoke = True
                        self._consecutive_auth_failures = 0
                        self._consecutive_plain_job_forbidden = 0
                        self._plain_job_forbidden_uncounted = 0
                    return body
                stderr = (r.stderr or "").strip()
                try:
                    error_doc = json.loads(body)
                    if isinstance(error_doc, dict) and isinstance(
                            error_doc.get("message"), str):
                        failure_message = error_doc["message"]
                except json.JSONDecodeError:
                    pass
                kind = _classify_gh_failure("\n".join((stderr, body)), status, headers)
            plain_late_job_forbidden = (
                kind == "forbidden"
                and status == 403
                and "/actions/runs/" in endpoint
                and endpoint.split("?", 1)[0].endswith("/jobs")
                and (failure_message or "").strip().lower() in ("", "forbidden")
                and not any(cue in (stderr or "").lower() for cue in (
                    "resource not accessible", "admin rights", "permission",
                ))
            )
            if plain_late_job_forbidden:
                with self._lock:
                    if self._had_successful_invoke:
                        self._consecutive_plain_job_forbidden += 1
                    else:
                        self._consecutive_plain_job_forbidden = 0
                        self._plain_job_forbidden_uncounted = 0
                    plain_forbidden = self._consecutive_plain_job_forbidden
                    if plain_forbidden >= 3:
                        self.errors += self._plain_job_forbidden_uncounted
                        self._plain_job_forbidden_uncounted = 0
                        self._consecutive_auth_failures = max(
                            self._consecutive_auth_failures,
                            plain_forbidden - 1,
                        )
                        kind = "auth"
                    elif self._had_successful_invoke and allow_missing:
                        self._plain_job_forbidden_uncounted += 1
            else:
                with self._lock:
                    self._consecutive_plain_job_forbidden = 0
                    self._plain_job_forbidden_uncounted = 0
            if kind != "auth":
                with self._lock:
                    self._consecutive_auth_failures = 0
            if kind in ("rate_limit", "server_error"):
                smaller_jobs_fallback = (
                    kind == "server_error"
                    and status == 502
                    and "/actions/runs/" in endpoint
                    and endpoint.split("?", 1)[0].endswith("/jobs")
                    and "per_page=100" in endpoint
                )
                if attempt < _GH_MAX_ATTEMPTS and (allow_missing or not smaller_jobs_fallback):
                    if kind == "rate_limit":
                        wait = self._rate_limit_wait(headers, attempt)
                        self._record_block(wait)    # pauses every worker, not just this one
                        retry_at_cap = wait == _GH_MAX_BACKOFF_S
                    else:
                        wait = (_GH_TRANSIENT_BASE_S * (2 ** (attempt - 1))
                                + random.uniform(0, 0.5))
                        time.sleep(wait)
                        self._spend_backoff(wait)
                    logger.warning(
                        "gh api %s: %s (attempt %d/%d) — backing off %.0fs then "
                        "retrying: %s",
                        endpoint, kind.replace("_", " "), attempt,
                        _GH_MAX_ATTEMPTS, wait, stderr[:200])
                    continue
                self._bump(error=True)
                self._remember_failure_status(endpoint, status, failure_message)
                if smaller_jobs_fallback:
                    return None         # `_paginate` logs the smaller-page retry
                logger.warning(
                    "gh api %s: %s — GAVE UP after %d attempts. This is a REAL "
                    "COVERAGE GAP (the data exists; we were blocked from it), not "
                    "an empty result — the report will disclose partial coverage: %s",
                    endpoint, kind.replace("_", " "), _GH_MAX_ATTEMPTS, stderr[:200])
                self._note_giveup(kind)
                return None
            if kind == "auth":
                self._bump(error=True)
                self._remember_failure_status(endpoint, status, failure_message)
                first_stop = False
                with self._lock:
                    if self._had_successful_invoke:
                        self._consecutive_auth_failures += 1
                    auth_failures = self._consecutive_auth_failures
                    if auth_failures >= 3:
                        first_stop = not self._gave_up
                        self.auth_interrupted = True
                        self._gave_up = True
                if first_stop:
                    self._warn_giving_up(
                        f"{auth_failures} consecutive authentication failures after "
                        "successful GitHub API calls; the token stopped working "
                        "partway through")
                logger.warning(
                    "gh api %s: authentication failed — counted as a coverage gap: %s",
                    endpoint, stderr[:200])
                return None
            if not allow_missing:
                self._bump(error=True)
            self._remember_failure_status(endpoint, status, failure_message)
            logger.debug("gh api %s failed (rc=%s, %s): %s",
                         endpoint, r.returncode, kind, stderr[:200])
            return None
        return None                                             # pragma: no cover

    @property
    def use_bulk_graphql(self) -> bool:
        return not self._fixtures_dir and not self._record_dir

    def graphql(self, query: str, variables: dict[str, str | int] | None = None) -> Any:
        import hashlib
        variable_args: list[str] = []
        for name, value in (variables or {}).items():
            if type(value) is int:
                variable_args += ["-F", f"{name}={value}"]
            elif isinstance(value, str):
                variable_args += ["-f", f"{name}={value}"]
            else:
                raise TypeError(f"GraphQL variable {name} must be a string or an integer")
        keyed = query if not variables else query + "\n" + json.dumps(variables, sort_keys=True)
        key = "graphql/lifecycle/" + hashlib.sha256(keyed.encode()).hexdigest()
        self._bump(query=True)
        if self._fixtures_dir:
            return self._replay_json(key, True)
        self._stop_if_out_of_time()
        if self.gave_up:
            return None
        self._sleep_until_unblocked()
        self._governor.acquire("graphql")
        self._stop_if_out_of_time()
        if self.gave_up:
            return None
        query = query.rstrip()
        if query.endswith("}"):
            query = query[:-1] + " rateLimit { cost remaining } }"
        rate = {}
        with self._lock:
            self._graphql_attempts += 1
        try:
            result = subprocess.run(
                _gh_argv("graphql") + ["-f", "query=" + query] + variable_args,
                capture_output=True, text=True, timeout=60)
            if result.returncode:
                return None
            _, _, body = _split_headers_body(result.stdout or "")
            data = json.loads(_strip_terminal_escapes(body))
            if isinstance(data, dict) and isinstance(data.get("data"), dict):
                rate = data["data"].get("rateLimit") or {}
            if not isinstance(data, dict) or data.get("errors"):
                return None
            if self._record_dir:
                self._record(key, "json", json.dumps(data))
            return data
        except (OSError, UnicodeDecodeError, subprocess.TimeoutExpired, json.JSONDecodeError):
            return None
        finally:
            with self._lock:
                cost = rate.get("cost") if isinstance(rate, dict) else None
                remaining = rate.get("remaining") if isinstance(rate, dict) else None
                if type(cost) is int and cost >= 0:
                    if self._graphql_points is not None:
                        self._graphql_points += cost
                else:
                    self._graphql_points = None
                if type(remaining) is int and remaining >= 0:
                    self._graphql_remaining = remaining

    def json(self, endpoint: str, allow_missing: bool = False) -> Any:
        parked = self._take_prefetched(self._prefetched_json,
                                       (endpoint, bool(allow_missing)))
        if parked is not _NO_PREFETCH:
            return parked
        self._warn_flag_mismatch(endpoint, allow_missing)
        return self._json_live(endpoint, allow_missing)

    def _json_live(self, endpoint: str, allow_missing: bool = False) -> Any:
        self._bump(query=True)
        if self._fixtures_dir:
            return self._replay_json(endpoint, allow_missing)
        out = self._invoke(endpoint, timeout=60, allow_missing=allow_missing)
        if out is None:
            return None
        try:
            parsed = json.loads(out)
        except json.JSONDecodeError:
            if not allow_missing:
                self._bump(error=True)
                logger.debug("gh api %s: non-JSON response (%d bytes)",
                             endpoint, len(out or ""))
            return None
        if self._record_dir:
            self._record(endpoint, "json", out)
        return parsed

    def text(self, endpoint: str, allow_missing: bool = False) -> str | None:
        parked = self._take_prefetched(self._prefetched_text, endpoint)
        if parked is not _NO_PREFETCH:
            self._pump_text()
            return parked
        self._unqueue_text(endpoint)
        return self._text_live(endpoint, allow_missing)

    def _text_live(self, endpoint: str, allow_missing: bool = False) -> str | None:
        self._bump(query=True)
        if self._fixtures_dir:
            return self._replay_text(endpoint, allow_missing)
        out = self._invoke(endpoint, timeout=90, allow_missing=allow_missing)
        if out is None:
            return None
        if self._record_dir:
            self._record(endpoint, "txt", out)
        return out

    def available(self) -> bool:
        if self._fixtures_dir:
            return True
        try:
            r = subprocess.run(
                ["gh", "auth", "status"], capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            self.probe_failure = f"`gh auth status` could not run: {e}"
            return False
        with self._lock:
            self._rest_core_attempts += 1
        if r.returncode == 0:
            return True
        first = _gh_probe_error_line(f"{r.stderr or ''}\n{r.stdout or ''}")
        self.probe_failure = (f"`gh auth status` exited {r.returncode}"
                              + (f": {first}" if first else ""))
        return False

    def diagnose_unavailability(self) -> str:
        if self._fixtures_dir:
            return "absent"
        try:
            binary = subprocess.run(
                ["gh", "--version"], capture_output=True, text=True, timeout=10,
            ).returncode == 0
            token = subprocess.run(
                ["gh", "auth", "token"], capture_output=True, text=True, timeout=10,
            ).returncode == 0
        except FileNotFoundError:
            return "absent"
        except (OSError, subprocess.TimeoutExpired):
            return "api_blocked"
        return "api_blocked" if (binary and token) else "absent"


def _paginate(client: GhClient, path: str, key: str, *, params: str = "",
              per_page: int = 100,
              completion: dict[str, bool] | None = None) -> list[Any] | None:
    if completion is not None:
        completion["complete"] = False
    items: list[Any] = []
    declared_total: int | None = None
    page = 1
    while True:
        endpoint = f"{path}?per_page={per_page}"
        if params:
            endpoint += f"&{params}"
        if page > 1:
            endpoint += f"&page={page}"
        doc = client.json(endpoint)
        if doc is None:
            failure_status = getattr(client, "failure_status", lambda _endpoint: None)
            if (per_page == 100 and key == "jobs" and failure_status(endpoint) == 502
                    and "/actions/runs/" in path and path.endswith("/jobs")):
                logger.warning(
                    "gh paginate %s: page %d returned 502 at 100 items/page; "
                    "restarting the complete jobs walk at 30 items/page", path, page)
                fallback = _paginate(
                    client, path, key, params=params, per_page=30,
                    completion=completion)
                if fallback is not None:
                    getattr(client, "recover_failure", lambda _endpoint: None)(endpoint)
                return fallback
            logger.warning(
                "gh paginate %s: page %d failed — abandoning the whole fetch "
                "(%d item(s) already read) rather than returning a silently "
                "truncated list", path, page, len(items))
            return None
        if not isinstance(doc, dict):
            client._bump(error=True)
            logger.warning(
                "gh paginate %s: page %d returned a non-object body (%s) — "
                "abandoning the whole fetch (%d item(s) already read) rather than "
                "returning a silently truncated list",
                path, page, type(doc).__name__, len(items))
            return None
        total = doc.get("total_count")
        has_total = isinstance(total, int) and not isinstance(total, bool)
        if has_total:
            declared_total = max(declared_total or 0, total)
        chunk = doc.get(key)
        if not isinstance(chunk, list):
            if page == 1 and has_total and total == 0:
                if completion is not None:
                    completion["complete"] = True
                return []               # genuinely empty collection, not a failure
            client._bump(error=True)
            logger.warning(
                "gh paginate %s: page %d is malformed (%r is %s, not a list; "
                "total_count=%r) — abandoning the whole fetch (%d item(s) already "
                "read) rather than returning a silently truncated list",
                path, page, key, type(chunk).__name__, total, len(items))
            return None
        items.extend(chunk)
        if len(chunk) < per_page:
            if has_total and total > len(items):
                logger.warning(
                    "gh paginate %s: short page %d ended the walk at %d item(s) but "
                    "total_count=%d — GitHub's own count disagrees with what it "
                    "served; reporting what was actually returned",
                    path, page, len(items), total)
            break
        page += 1
        if page > _GH_MAX_PAGES:
            client._bump(error=True)
            logger.warning(
                "gh paginate %s: hit the %d-page ceiling with %d item(s) — the "
                "stop condition is broken, so the accumulated list is of UNKNOWN "
                "completeness. Failing the whole fetch (a disclosed coverage gap) "
                "rather than returning a short list that looks complete",
                path, _GH_MAX_PAGES, len(items))
            return None
    if completion is not None:
        completion["complete"] = (
            declared_total is not None and len(items) >= declared_total)
    return items


_PARTIAL_STATIC_ONLY = "static_only"            # no --repo: the gh pass never ran
_PARTIAL_GH_UNAVAILABLE = "gh_unavailable"      # gh pass could not start (no gh / token)
_PARTIAL_COLLECTION_FAILED = "collection_failed"  # NOTHING was measured (whole-repo gap)
_PARTIAL_WORKFLOW_MISSING = "workflow_missing"  # >=1 workflow dropped out of the sample
_PARTIAL_SAMPLE_THINNED = "sample_thinned"      # some calls failed; the sample is thinner
_PARTIAL_MINOR_KINDS = frozenset({_PARTIAL_SAMPLE_THINNED})


_GH_HOST_LINE = re.compile(r"^[A-Za-z0-9.-]+(:\d+)?$")


def _gh_probe_error_line(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines()]
    for marks in ("X✗×", "!"):
        for s in lines:
            if re.match(rf"^[{marks}]\s+", s):
                return re.sub(rf"^[{marks}]\s+", "", s)
    for s in lines:
        if not s or _GH_HOST_LINE.match(s) or s.startswith(("✓", "-")):
            continue
        return s
    return ""


_GH_SANDBOX_HINT = ("If `gh auth status` succeeds in a normal terminal, this shell is "
                    "likely sandboxed or has no network access — retry the audit with "
                    "network / host access.")


def _gh_unavailable_reason(probe_failure: str | None) -> str:
    probe = (probe_failure or "`gh auth status` failed").rstrip(".")
    return (f"gh data pass could not start: {probe}. gh may be missing or logged out — "
            "or this shell is sandboxed / has no network access (gh works in a normal "
            "terminal but not here). If `gh auth status` succeeds elsewhere, retry the "
            "audit with network / host access.")


_GENERIC_ABORT_CAUSE = ("after repeated GitHub API failures (rate-limit blocks, "
                        "server errors, or timeouts)")


def _partial_reason(errors: int,
                    sample_gaps: list[dict[str, str]] | None = None,
                    gave_up: bool = False) -> str | None:
    gaps = sample_gaps or []
    if not errors and not gaps and not gave_up:
        return None
    parts = []
    if gave_up:
        parts.append(
            "collection was ABORTED " + _GENERIC_ABORT_CAUSE + ", so the gh pass is "
            "INCOMPLETE — whatever was measured before the abort is not a full "
            "picture of the repo")
    if errors:
        parts.append(f"{errors} gh API call(s) failed during collection")
    if gaps:
        named = "; ".join(f"{g.get('workflow_file')} ({g.get('fetch')})" for g in gaps)
        parts.append(
            f"the sample fetch FAILED for {len(gaps)} workflow sample(s) — "
            f"{named} — so those workflows are MISSING from the sample, not empty")
    return ", and ".join(parts)


def _partial_kind(errors: int,
                  sample_gaps: list[dict[str, str]] | None = None,
                  gave_up: bool = False) -> str | None:
    if gave_up:
        return _PARTIAL_COLLECTION_FAILED
    if sample_gaps:
        return _PARTIAL_WORKFLOW_MISSING
    if errors:
        return _PARTIAL_SAMPLE_THINNED
    return None


def _stamp_budget_exhaustion(ds: dict[str, Any], client: GhClient) -> None:
    if getattr(client, "rest_budget_exhausted", False) is True:
        limit = "the reserved REST request budget"
        ds["request_budget_reached"] = True
    elif getattr(client, "time_limit_reached", False) is True:
        limit = "the data pass's time limit"
        ds["time_limit_reached"] = True
    else:
        return
    reason = str(ds.get("partial_reason") or "")
    ds["partial_reason"] = (reason.replace(_GENERIC_ABORT_CAUSE, f"because {limit} was reached")
                            if _GENERIC_ABORT_CAUSE in reason else
                            f"{limit} was reached before measurement completed"
                            + ("; " + reason.replace(" (gh API error)", "") if reason else ""))


def _stamp_auth_interruption(ds: dict[str, Any], client: GhClient) -> None:
    if getattr(client, "auth_interrupted", False) is not True:
        return
    total = client.job_fetch_count
    failed = client.job_fetch_failed_count
    ds.update({
        "auth_interrupted": True,
        "job_fetch_count": total,
        "job_fetch_failed_count": failed,
        "partial_kind": _PARTIAL_COLLECTION_FAILED,
    })
    reason = ("the GitHub token stopped working partway through; "
              f"{failed} of {total} job fetches failed (including queued fetches "
              "skipped after collection stopped)")
    rest = str(ds.get("partial_reason") or "").replace(
        " " + _GENERIC_ABORT_CAUSE, "")
    ds["partial_reason"] = reason + ("; " + rest if rest else "")



def _parse_dt(value: str | None) -> _dt.datetime | None:
    if not value:
        return None
    try:
        return _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _duration_s(start: str | None, end: str | None) -> float | None:
    a, b = _parse_dt(start), _parse_dt(end)
    return (b - a).total_seconds() if (a and b) else None


def _dedupe_tied(tied: "list[tuple[list[str], int]]") -> "list[tuple[list[str], int]]":
    best_by_members: dict[tuple[str, ...], int] = {}
    for members, ways in tied:
        key = tuple(members)
        best_by_members[key] = max(best_by_members.get(key, 0), ways)
    return [(list(k), w) for k, w in sorted(best_by_members.items())]


def _chain_path_pool(
    capped: dict[str, float],
    graph: "dict[str, dict[str, dict[str, Any]]]",
    node_checks: "dict[tuple[str, str], list[str]]",
    peers: list[str],
) -> "tuple[list[tuple[float, list[str], int]], dict[str, str]]":
    fallback: dict[str, str] = {}
    candidates: list[tuple[float, list[str], int]] = []

    def _rep(names: list[str]) -> tuple[str, float]:
        top = max(capped[n] for n in names)
        return sorted(n for n in names if capped[n] == top)[0], top

    by_wf: dict[str, dict[str, tuple[str, float]]] = {}
    for (wf, jid), names in node_checks.items():
        by_wf.setdefault(wf, {})[jid] = _rep(names)

    for wf, observed in sorted(by_wf.items()):
        jobs = graph.get(wf) or {}

        memo: dict[str, tuple[float, list[str], int]] = {}
        visiting: set[str] = set()
        state = {"cycle": False}

        def best(jid: str) -> tuple[float, list[str], int]:
            if jid in memo:
                return memo[jid]
            if jid in visiting:
                state["cycle"] = True
                return (0.0, [], 1)
            visiting.add(jid)
            rep = observed.get(jid)
            w = rep[1] if rep else 0.0
            members = [rep[0]] if rep else []
            parents = (jobs.get(jid, {}) or {}).get("needs") or []
            parents = [parents] if isinstance(parents, str) else list(parents)
            parents = [p for p in parents if p in jobs]
            if parents:
                scored = [best(p) for p in parents]
                top = max(s for s, _, _ in scored)
                tied = _dedupe_tied(
                    [(m, ways) for s, m, ways in scored if s == top])
                ways = sum(w2 for _, w2 in tied) if top > 0 else 1
                out = (top + w, tied[0][0] + members, ways)
            else:
                out = (w, members, 1)
            visiting.discard(jid)
            memo[jid] = out
            return out

        leaves = [best(jid) for jid in sorted(jobs)]
        if state["cycle"]:
            fallback[wf] = "needs cycle"
            for jid, (name, span) in sorted(observed.items()):
                candidates.append((span, [name], 1))
            continue
        by_members: dict[tuple[str, ...], tuple[float, int]] = {}
        for s, m, ways in leaves:
            if not m:
                continue
            key = tuple(m)
            cur = by_members.get(key)
            if cur is None or (s, ways) > cur:
                by_members[key] = (s, ways)
        for key, (s, ways) in sorted(by_members.items()):
            if s > 0:
                candidates.append((s, list(key), ways))

    for name in peers:
        if capped.get(name):
            candidates.append((capped[name], [name], 1))
    return candidates, fallback


def _chain_facts_for_pr(
    checks: dict[str, float],
    caps: dict[str, float],
    job_graph: "dict[str, dict[str, dict[str, Any]]] | None",
    crit_by_wf: dict[str, dict[str, Any]],
    *,
    output_nodes: dict[tuple[str, str], str] | None = None,
) -> "dict[str, Any] | None":
    capped = {n: min(s, caps.get(n, s)) for n, s in checks.items() if s and s > 0}
    if not capped:
        return None
    graph = job_graph or {}

    node_checks: dict[tuple[str, str], list[str]] = {}
    peers: list[str] = []
    for name in sorted(capped):
        node = _check_to_job_node(name, graph, crit_by_wf, output_nodes=output_nodes)
        if node is None:
            peers.append(name)
        else:
            node_checks.setdefault(node, []).append(name)

    candidates, fallback = _chain_path_pool(capped, graph, node_checks, peers)
    if not candidates:
        return None
    top = max(s for s, _, _ in candidates)
    tied = _dedupe_tied([(m, ways) for s, m, ways in candidates if s == top])
    chain = tied[0][0]
    zeroed = {n: (0.0 if n in set(chain) else v) for n, v in capped.items()}
    z_candidates, _z_fallback = _chain_path_pool(zeroed, graph, node_checks, peers)
    runner_up = max((s for s, _, _ in z_candidates), default=0.0)
    _chain_set = set(chain)
    runner_up_floor = 0.0
    for s, members, _ways in z_candidates:
        if round(s, 3) == round(runner_up, 3):
            pole_cap = max((caps.get(n, 0.0) for n in members if n not in _chain_set),
                           default=0.0)
            runner_up_floor = max(runner_up_floor, pole_cap)
    runner_up_eff = max(runner_up, runner_up_floor)
    win = max(round(top, 3) - round(runner_up_eff, 3), 0.0)
    return {
        "chain": chain,
        "member_spans_s": {n: capped[n] for n in chain},
        "chain_s": round(top, 3),
        "co_longest_n": sum(w for _, w in tied),
        "runner_up_s": round(runner_up_eff, 3),
        "chain_win_s": round(win, 3),
        "fallback": fallback or None,
    }


def _cite_chain_in_opt21_evidence(findings: "list[dict[str, Any]]",
                                  chain_summary: "dict[str, Any] | None",
                                  jg: "dict[str, Any] | None",
                                  crit_by_wf: "dict[str, Any]",
                                  outcome_jobs_by_wf: "dict[str, list[list[dict[str, Any]]]] | None" = None,
                                  ) -> None:
    outcome_jobs_by_wf = outcome_jobs_by_wf or {}

    def _path_s(graph: dict[str, Any], durations: dict[str, float],
                removed: tuple[str, str] | None = None) -> float | None:
        memo: dict[str, float] = {}
        visiting: set[str] = set()

        def visit(node: str) -> float | None:
            if node in memo:
                return memo[node]
            if node in visiting or node not in durations:
                return None
            visiting.add(node)
            spec = graph.get(node) if isinstance(graph.get(node), dict) else {}
            parents = [str(parent) for parent in (spec.get("needs") or [])
                       if str(parent) in durations
                       if removed != (str(parent), node)]
            parent_spans = [visit(parent) for parent in parents]
            visiting.remove(node)
            if any(span is None for span in parent_spans):
                return None
            memo[node] = durations[node] + max(
                (float(span) for span in parent_spans if span is not None), default=0.0)
            return memo[node]

        spans = [visit(str(node)) for node in durations]
        if not spans or any(span is None for span in spans):
            return None
        return max(float(span) for span in spans if span is not None)

    for f in findings:
        if f.get("pattern") != "OPT21":
            continue
        wf = str(f.get("workflow_file") or "")
        graph = ((jg or {}).get(wf) or {})
        affected = [str(job) for job in (f.get("affected_jobs") or [])]
        needs = [str(job) for job in (f.get("opt21_needs") or [])]
        crit = crit_by_wf.get(wf) or {}
        if (len(affected) == 1 and len(needs) == 1 and affected[0] in graph
                and needs[0] in graph):
            durations: dict[str, float] = {}
            compute_durations: dict[str, float] = {}
            job_p50 = crit.get("job_p50") or {}
            for node, spec in graph.items():
                display = str((spec or {}).get("name") or node)
                duration = _resolve_job_p50(display, job_p50)
                if duration > 0:
                    durations[str(node)] = float(duration)
                    matrix_legs = [
                        float(value) for name, value in job_p50.items()
                        if str(name).startswith(display + " (")
                        and isinstance(value, (int, float))
                    ]
                    compute_durations[str(node)] = (
                        sum(matrix_legs) if matrix_legs else float(duration))
            before = _path_s(graph, durations)
            after = _path_s(graph, durations, (needs[0], affected[0]))
            samples = outcome_jobs_by_wf.get(wf) or []
            dep_outcomes: list[str] = []
            for run_jobs in samples:
                dependency_names = {
                    needs[0], _matrix_base_name(str(
                        (graph.get(needs[0]) or {}).get("name") or needs[0])),
                }
                dependency_legs = [
                    job for job in run_jobs
                    if _matrix_base_name(str(job.get("name") or "")) in dependency_names
                ]
                conclusions = [str(job.get("conclusion") or "")
                               for job in dependency_legs]
                if dependency_legs and all(conclusions):
                    dep_outcomes.append(
                        "success" if all(outcome in {"success", "neutral"}
                                         for outcome in conclusions) else "failure"
                    )
            if (before is not None and after is not None and before > after
                    and dep_outcomes):
                failed = sum(outcome not in {"success", "neutral"}
                             for outcome in dep_outcomes)
                share = failed / len(dep_outcomes)
                downstream = {affected[0]}
                changed = True
                while changed:
                    prior = len(downstream)
                    downstream.update(
                        str(node) for node, spec in graph.items()
                        if any(str(parent) in downstream
                               for parent in ((spec or {}).get("needs") or [])))
                    changed = len(downstream) != prior
                downstream_s = sum(compute_durations.get(node, 0.0)
                                   for node in downstream)
                projection = project_commit_wall(
                    before, before, after, float("inf"), chain_s=before,
                    pole_s=before - after, runner_up_s=after)
                extra_minutes = round(share * downstream_s / 60.0, 2)
                stamp = {
                    "dependency": needs[0], "dependent": affected[0],
                    "chain_before_s": round(before, 1),
                    "chain_after_s": round(projection.projected_s, 1),
                    "dependency_failed_runs": failed,
                    "dependency_sampled_runs": len(dep_outcomes),
                    "dependency_unmatched_runs": len(samples) - len(dep_outcomes),
                    "dependency_failure_share": round(share, 4),
                    "downstream_p50_s": round(downstream_s, 1),
                    "downstream_jobs": sorted(
                        str((graph.get(node) or {}).get("name") or node)
                        for node in downstream),
                    "extra_runner_min_per_run": extra_minutes,
                }
                unmatched_note = (
                    f" {len(samples) - len(dep_outcomes)} sampled run(s) without a "
                    "resolvable dependency job were excluded."
                    if len(samples) != len(dep_outcomes) else ""
                )
                f.update({
                    "opt21_edge_sizing": stamp,
                    "sizing_basis": "measured",
                    "wall_clock_p50_s": round(before - projection.projected_s, 1),
                    "runner_min_saving": None,
                    "runner_min_no_effect_reason": _OPT21_NO_RUNNER_MIN_EFFECT,
                    "tier": 1,
                    "realization": "direct",
                    "size_note": "measured change in the workflow's longest dependency path",
                })
                f["evidence"] = (str(f.get("evidence") or "")
                    + f" Measured longest path: {before:.0f}s -> "
                      f"{projection.projected_s:.0f}s. The dependency did not succeed "
                      f"on {failed}/{len(dep_outcomes)} sampled runs ({share:.0%}); "
                      f"starting downstream work on those paths can add up to "
                      f"{extra_minutes:.2f} extra runner-minutes per run."
                      f"{unmatched_note}")

    modal = [str(m) for m in ((chain_summary or {}).get("modal_chain") or [])]
    if len(modal) < 2:
        return
    chain_wf = (_check_to_job_node(modal[-1], jg, crit_by_wf) or (None,))[0]
    if not chain_wf:
        return
    note = (" NOTE: this workflow hosts the measured gate chain "
            f"({' -> '.join(modal)}) — the `needs:` edge in "
            "question is the serialization the headline measures; "
            "removing a truly-unnecessary edge would collapse the "
            "chain into parallel checks.")
    for f in findings:
        if f.get("pattern") == "OPT21" and str(f.get("workflow_file")) == chain_wf:
            if note not in str(f.get("evidence") or ""):
                f["evidence"] = str(f.get("evidence") or "") + note


def _chain_summary(chain_facts: "list[dict[str, Any]]") -> "dict[str, Any] | None":
    if not chain_facts:
        return None
    chains = [tuple(cf.get("chain") or ()) for cf in chain_facts]
    counts: dict[tuple[str, ...], int] = {}
    for c in chains:
        counts[c] = counts.get(c, 0) + 1
    modal = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
    makespans = [float(cf["makespan_s"]) for cf in chain_facts
                 if cf.get("makespan_s") is not None]
    makespan_p50 = round(statistics.median(makespans), 3) if makespans else None
    chain_p50 = round(statistics.median(
        [float(cf.get("chain_s") or 0.0) for cf in chain_facts]), 3)
    divergence = (round((chain_p50 - makespan_p50) / makespan_p50 * 100.0, 2)
                  if makespan_p50 else None)
    return {
        "n": len(chain_facts),
        "chain_p50_s": chain_p50,
        "modal_chain": list(modal[0]),
        "modal_n": modal[1],
        "runner_up_p50_s": round(statistics.median(
            [float(cf.get("runner_up_s") or 0.0) for cf in chain_facts]), 3),
        "chain_win_p50_s": round(statistics.median(
            [float(cf.get("chain_win_s") or 0.0) for cf in chain_facts]), 3),
        "makespan_p50_s": makespan_p50,
        "divergence_pct": divergence,
    }


def _stamp_chain_facts(
    repr_shas: list[str],
    per_sha_checks: "list[dict[str, float]]",
    spine_checks: set,
    caps: dict[str, float],
    job_graph: "dict[str, dict[str, dict[str, Any]]] | None",
    crit_by_wf: dict[str, dict[str, Any]],
    sha_intervals: "dict[str, dict[str, tuple[str, str]]]",
    *,
    output_nodes_by_sha: dict[str, dict[tuple[str, str], str]] | None = None,
) -> "list[dict[str, Any]]":
    out: list[dict[str, Any]] = []
    for sha, sha_checks in zip(repr_shas, per_sha_checks):
        scoped = {n: v for n, v in sha_checks.items() if n in spine_checks}
        cf = _chain_facts_for_pr(
            scoped, caps, job_graph, crit_by_wf,
            output_nodes=(None if output_nodes_by_sha is None
                          else output_nodes_by_sha.get(sha, {})))
        if cf is None:
            continue
        intervals = {n: iv for n, iv in (sha_intervals.get(sha) or {}).items()
                     if n in spine_checks}
        ms = _pr_makespan(intervals, caps)
        out.append({
            "sha": sha,
            **cf,
            "makespan_s": ms,
            **({"makespan_basis":
                "latest-attempt check-run intervals, span-capped per check"}
               if ms is not None else {}),
        })
    return out


def _pr_makespan(intervals: "dict[str, tuple[str, str]]",
                 caps: dict[str, float]) -> "float | None":
    starts: list[float] = []
    ends: list[float] = []
    for name, (start, end) in intervals.items():
        a, b = _parse_dt(start), _parse_dt(end)
        if not (a and b):
            continue
        s = a.timestamp()
        e = b.timestamp()
        cap = caps.get(name)
        if cap is not None:
            e = min(e, s + float(cap))
        if e > s:
            starts.append(s)
            ends.append(e)
    if not starts:
        return None
    return round(max(ends) - min(starts), 3)


def _commit_queue_work_split(commit_fact: dict[str, Any]) -> dict[str, float]:
    wall_s = _finite_float(commit_fact.get("commit_wall_s"))
    if wall_s is None:
        wall_s = _finite_float(commit_fact.get("wall_s"))
    wall_start = _parse_dt(str(commit_fact.get("created_at") or ""))
    jobs = [j for j in (commit_fact.get("jobs") or []) if isinstance(j, dict)]
    if wall_s is None or wall_s < 0 or wall_start is None or not jobs:
        return {}
    start = wall_start.timestamp()
    end = start + wall_s
    queued: list[tuple[float, float]] = []
    running: list[tuple[float, float]] = []
    starts: list[float] = []
    for job in jobs:
        js = _parse_dt(str(job.get("started_at") or ""))
        jc = _parse_dt(str(job.get("completed_at") or ""))
        jq = _parse_dt(str(job.get("queued_at") or job.get("created_at")
                           or commit_fact.get("created_at") or ""))
        if js is None:
            continue
        js_s = min(max(js.timestamp(), start), end)
        starts.append(js_s)
        if jq is not None:
            jq_s = min(max(jq.timestamp(), start), end)
            if js_s > jq_s:
                queued.append((jq_s, js_s))
        if jc is not None:
            jc_s = min(max(jc.timestamp(), start), end)
            if jc_s > js_s:
                running.append((js_s, jc_s))

    if starts and min(starts) > start:
        queued.append((start, min(starts)))

    points = sorted({start, end, *(v for iv in queued + running for v in iv)})
    queue_s = 0.0
    for left, right in zip(points, points[1:]):
        if right <= left:
            continue
        is_queued = any(a < right and b > left for a, b in queued)
        is_running = any(a < right and b > left for a, b in running)
        if is_queued and not is_running:
            queue_s += right - left
    queue_s = min(max(queue_s, 0.0), wall_s)
    return {"queue_s": round(queue_s, 3),
            "work_s": round(wall_s - queue_s, 3)}


def _stamp_commit_queue_work(clock: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(clock)
    complete: list[dict[str, Any]] = []
    stamped: list[dict[str, Any]] = []
    key = "facts" if isinstance(out.get("facts"), list) else "commits"
    for raw in out.get(key) or []:
        if not isinstance(raw, dict):
            continue
        fact = dict(raw)
        split = _commit_queue_work_split(fact)
        if split:
            fact.update(split)
            if fact.get("partial") is not True:
                complete.append(fact)
        stamped.append(fact)
    out[key] = stamped
    if not complete or out.get("representative") is False:
        return out
    queue = [float(f["queue_s"]) for f in complete]
    work = [float(f["work_s"]) for f in complete]
    walls = [float(f.get("commit_wall_s") or f.get("wall_s") or 0.0) for f in complete]
    shares = [q / wall for q, wall in zip(queue, walls) if wall > 0]
    out.update({
        "n": len(complete),
        "queue_p50_s": round(statistics.median(queue), 3),
        "queue_p90_s": round(_percentile(queue, 90), 3),
        "work_p50_s": round(statistics.median(work), 3),
        "work_p90_s": round(_percentile(work, 90), 3),
        "queue_share_p50": round(statistics.median(shares), 6) if shares else 0.0,
    })
    return out


_RUNNER_POOL_QUEUE_PATTERNS = frozenset({"OPT43", "OPT97"})


def _commit_work_budget(clock: dict[str, Any]) -> float | None:
    work = _finite_float(clock.get("work_p50_s"))
    wall = _finite_float(clock.get("p50_s"))
    queue = _finite_float(clock.get("queue_p50_s"))
    candidates = [work] if work is not None and work >= 0 else []
    if wall is not None and queue is not None and wall >= 0 and queue >= 0:
        candidates.append(max(wall - min(queue, wall), 0.0))
    return min(candidates) if candidates else None


def _cap_code_findings_at_commit_work(findings: list[dict[str, Any]],
                                      work_s: float | None) -> None:
    if work_s is None or work_s < 0:
        return
    for finding in findings:
        if str(finding.get("pattern") or "") in _RUNNER_POOL_QUEUE_PATTERNS:
            continue
        credited = _finite_float(finding.get("wall_clock_p50_s"))
        if credited is None or credited <= work_s:
            continue
        capped = round(work_s, 1)
        if _finite_float(finding.get("wall_clock_uncapped_p50_s")) is None:
            finding["wall_clock_uncapped_p50_s"] = credited
        finding["wall_clock_p50_s"] = capped
        reason = ("capped at the per-commit work time; code and workflow changes "
                  "cannot remove runner-pickup queue")
        steps = finding.get("wall_clock_derivation")
        steps = list(steps) if isinstance(steps, list) else []
        steps.append({"bound": "commit-work", "from_s": credited,
                      "to_s": capped, "reason": reason})
        finding["wall_clock_derivation"] = steps
        derivation = str(finding.get("derivation") or "")
        finding["derivation"] = (
            f"{derivation}; {reason}" if derivation else reason)
        note = str(finding.get("size_note") or "")
        finding["size_note"] = f"{note}; {reason}" if note else reason


def _check_presence(per_sha_checks: list[dict[str, float]],
                    candidates: "set[str] | frozenset[str]") -> tuple[dict[str, int], int]:
    maps = [{c for c in m if c in candidates} for m in per_sha_checks]
    maps = [s for s in maps if s]
    present: dict[str, int] = {c: 0 for c in candidates}
    for s in maps:
        for c in s:
            present[c] += 1
    return present, len(maps)


def _pole_caps(job_p50_all: dict[str, float],
               job_bimodal_all: dict[str, dict[str, Any]]) -> dict[str, float]:
    caps: dict[str, float] = dict(job_p50_all)
    for name, bi in job_bimodal_all.items():
        hi = (bi or {}).get("high_p50_s")
        if hi:
            caps[name] = max(caps.get(name, 0.0), float(hi))
    return caps


def _partition_fileless_checks(
    pr_check_p50: dict[str, float],
    check_timing_source: dict[str, str],
    crit_by_wf: dict[str, dict[str, Any]],
    job_graph: "dict[str, dict[str, dict[str, Any]]] | None",
) -> tuple[dict[str, float], dict[str, float]]:
    jg = job_graph or {}
    groundable: dict[str, float] = {}
    fileless: dict[str, float] = {}
    for name, span in pr_check_p50.items():
        if (check_timing_source.get(name) == "workflow_jobs"
                or _map_check_to_job(name, crit_by_wf, require_developer_timing=True) is not None
                or (bool(jg) and _check_to_job_node_scanned(name, jg) is not None)):
            groundable[name] = span
        else:
            fileless[name] = span
    return groundable, fileless


_POLE_BASIS_RULE = "finish_last_measured_p95_v1"


def _pole_basis_rows(
    per_sha_checks: list[dict[str, float]],
    candidates: "set[str] | frozenset[str]",
    intervals: "list[dict[str, tuple[str, str]]] | None" = None,
    attempts: "list[dict[str, int]] | None" = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for idx, m in enumerate(per_sha_checks):
        ivs = (intervals[idx] if intervals is not None and idx < len(intervals) else None) or {}
        atts = (attempts[idx] if attempts is not None and idx < len(attempts) else None) or {}
        spans: dict[str, float] = {}
        starts: dict[str, float] = {}
        for c, v in m.items():
            if c not in candidates or not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            iv = ivs.get(c)
            a = _parse_dt(iv[0]) if iv else None
            b = _parse_dt(iv[1]) if iv else None
            span = ((b - a).total_seconds() if a is not None and b is not None and b >= a
                    else float(v))
            span = round(span, 1)
            if span <= 0:
                continue
            spans[c] = span
            if a is not None:
                starts[c] = a.timestamp()
        if not spans:
            continue
        first = min(starts.values(), default=0.0)
        row: dict[str, Any] = {
            "spans_s": spans,
            "offsets_s": {c: round(t - first, 1) for c, t in starts.items()},
        }
        retried = {c: int(atts[c]) for c in spans
                   if isinstance(atts.get(c), int) and not isinstance(atts.get(c), bool)
                   and atts[c] > 1}
        if retried:
            row["retried"] = retried
        rows.append(row)
    return rows


def _finish_times(spans: dict[str, float],
                  offsets: "dict[str, float] | None") -> dict[str, float]:
    offs = offsets or {}
    timed = [offs[c] for c, v in spans.items() if c in offs and v > 0]
    base = min(timed, default=0.0)
    return {c: round(v + (offs[c] - base if c in offs and v > 0 else 0.0), 1)
            for c, v in spans.items()}


def _late_reruns(row: dict[str, Any]) -> set[str]:
    spans = row.get("spans_s") or {}
    offs = row.get("offsets_s") or {}
    retried = set(row.get("retried") or {})
    first_ends = [offs[c] + v for c, v in spans.items() if c not in retried and c in offs]
    if not retried or not first_ends:
        return set()
    last_end = max(first_ends)
    return {c for c in retried if c in spans and c in offs and offs[c] >= last_end}


def _pole_basis_winners(rows: list[dict[str, Any]]) -> list[list[str]]:
    late = [_late_reruns(row) for row in rows]
    by_check: dict[str, list[float]] = {}
    for row, drop in zip(rows, late):
        for c, v in (row.get("spans_s") or {}).items():
            if c not in drop:
                by_check.setdefault(c, []).append(float(v))
    p95 = {c: _percentile(vals, 95) for c, vals in by_check.items()}
    out: list[list[str]] = []
    for row, drop in zip(rows, late):
        kept = {c: round(min(float(v), p95[c]), 1)
                for c, v in (row.get("spans_s") or {}).items() if c not in drop}
        if not kept:
            out.append([])
            continue
        fin = _finish_times(kept, row.get("offsets_s"))
        mx = max(fin.values())
        out.append([c for c in kept if fin[c] == mx])
    return out


def _pole_frequencies(per_sha_checks: list[dict[str, float]],
                      candidates: "set[str] | frozenset[str]",
                      intervals: "list[dict[str, tuple[str, str]]] | None" = None,
                      attempts: "list[dict[str, int]] | None" = None,
                      *, pole_basis: "list[dict[str, Any]] | None" = None) -> dict[str, int]:
    rows = (pole_basis if pole_basis is not None
            else _pole_basis_rows(per_sha_checks, candidates, intervals, attempts))
    freq: dict[str, int] = {c: 0 for c in candidates}
    for winners in _pole_basis_winners(rows):
        for c in winners:
            if c in freq:
                freq[c] += 1
    return freq


def _short_pole_exclusion_sets(
    pr_check_p50: dict[str, float],
    _span_caps: dict[str, float],
    _era_sha_intervals: "dict[str, dict[str, tuple[str, str]]]",
    _era_check_wf_of: "Callable[[str], str | None]",
    _confirmed_gate_checks: "frozenset[str] | None",
    spine_required_scoped: bool,
    req_names: "frozenset[str] | set[str]",
    _job_graph: "dict[str, dict[str, dict[str, Any]]] | None",
    crit_by_wf: dict[str, dict[str, Any]],
) -> "tuple[set[str], set[str], set[str]]":
    _bookkeeping_last_finishers: set[str] = set()
    _bookkeeping_last_freq: dict[str, int] = defaultdict(int)
    for _intervals in _era_sha_intervals.values():
        _completed_by_wf: dict[str, dict[str, datetime]] = defaultdict(dict)
        for _name, (_start, _end) in _intervals.items():
            _ended = _parse_dt(_end)
            if _name not in pr_check_p50 or _ended is None:
                continue
            _wf_key = _era_check_wf_of(_name) or f"<unmapped:{_name}>"
            _completed_by_wf[_wf_key][_name] = _ended
        for _completed in _completed_by_wf.values():
            _latest = max(_completed.values())
            for _name, _ended in _completed.items():
                if _ended == _latest:
                    _bookkeeping_last_finishers.add(_name)
                    _bookkeeping_last_freq[_name] += 1
    _bookkeeping_checks = {
        name for name, span in pr_check_p50.items()
        if float(_span_caps.get(name, span)) < _GATE_BOOKKEEPING_CUTOFF_S
        and name in _bookkeeping_last_finishers
        and (_confirmed_gate_checks is None or name not in _confirmed_gate_checks)
    }
    _protected_short_gates: set[str] = set()
    if _confirmed_gate_checks is None and _bookkeeping_checks:
        _remaining = set(pr_check_p50) - _bookkeeping_checks
        _remaining_has_substantive = any(
            float(_span_caps.get(name, pr_check_p50[name]))
            >= _GATE_BOOKKEEPING_CUTOFF_S
            for name in _remaining)
        if (not _remaining_has_substantive
                and not any(_bookkeeping_last_freq.get(name, 0) > 0
                            for name in _remaining)):
            _best = max(_bookkeeping_last_freq.get(name, 0)
                        for name in _bookkeeping_checks)
            _protected_short_gates = {
                name for name in _bookkeeping_checks
                if _bookkeeping_last_freq.get(name, 0) == _best}
            _bookkeeping_checks.difference_update(_protected_short_gates)
    _short_required_aggregators: set[str] = set()
    if spine_required_scoped and req_names and _job_graph:
        for _name, _span in pr_check_p50.items():
            if (_name not in req_names
                    or _name not in _bookkeeping_last_finishers
                    or float(_span_caps.get(_name, _span)) >= _GATE_BOOKKEEPING_CUTOFF_S):
                continue
            _node = _check_to_job_node(_name, _job_graph, crit_by_wf)
            if _node is None:
                _node = _check_to_job_node_scanned(_name, _job_graph)
            if _node is None:
                continue
            _wf, _jid = _node
            _meta = (_job_graph.get(_wf) or {}).get(_jid) or {}
            if _meta.get("needs"):
                _short_required_aggregators.add(_name)
    return _bookkeeping_checks, _protected_short_gates, _short_required_aggregators


def _rank_spine_present_first(
    pr_check_p50: dict[str, float],
    per_sha_checks: list[dict[str, float]],
    req_names: "frozenset[str] | set[str]",
    confirmed_gate_checks: "frozenset[str] | set[str] | None" = None,
    pole_basis: "list[dict[str, Any]] | None" = None,
) -> tuple[tuple[tuple[str, float], ...], dict[str, int], int, dict[str, int]]:
    all_checks = set(pr_check_p50)
    present, n_pr = _check_presence(per_sha_checks, all_checks)
    gate_freq = _pole_frequencies(per_sha_checks, all_checks, pole_basis=pole_basis)
    pole_freq = {c: gate_freq.get(c, 0) for c in all_checks}
    tier_ok = n_pr >= _RARE_PRESENCE_MIN_PR

    def is_rare(c: str) -> bool:
        if confirmed_gate_checks is not None and c not in confirmed_gate_checks:
            return True
        return bool(tier_ok and c not in req_names
                    and pole_freq.get(c, 0) < _POLE_RECUR_FLOOR)

    order = tuple(sorted(pr_check_p50.items(),
                         key=lambda kv: (1 if is_rare(kv[0]) else 0, -kv[1])))
    return order, present, n_pr, pole_freq


def _fallback_job_observations(
    repr_shas: list[str],
    rep_members: dict[str, list[str]],
    jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]],
) -> dict[str, dict[str, tuple[float, str, str]]]:
    member_to_rep = {
        member: rep
        for rep in repr_shas
        for member in rep_members.get(rep, [rep])
    }
    observations: dict[str, dict[str, tuple[float, str, str]]] = {}
    for workflow_runs in jobs_per_run_by_wf.values():
        for run_jobs in workflow_runs:
            for job in run_jobs:
                if str(job.get("_run_event") or "") not in _DEVELOPER_EVENTS:
                    continue
                rep = member_to_rep.get(str(job.get("_run_head_sha") or ""))
                duration = _job_duration_s(job)
                name = str(job.get("name") or "")
                started = str(job.get("started_at") or "")
                completed = str(job.get("completed_at") or "")
                if (rep is None or duration is None or not name
                        or _parse_dt(started) is None or _parse_dt(completed) is None):
                    continue
                row = observations.setdefault(rep, {})
                previous = row.get(name)
                max_duration = max(previous[0] if previous else 0.0, round(duration, 1))
                interval = ((started, completed) if previous is None or started > previous[1]
                            else (previous[1], previous[2]))
                row[name] = (max_duration, interval[0], interval[1])
    return observations


def _run_wall_s(r: dict[str, Any]) -> float | None:
    return _duration_s(r.get("run_started_at") or r.get("created_at"),
                       r.get("updated_at"))


def _max_sampled_run_wall_s(runs: list[dict[str, Any]]) -> float:
    return max((_run_wall_s(r) or 0.0 for r in runs), default=0.0)


def _should_triage_workflow(runs: list[dict[str, Any]]) -> bool:
    if not runs:
        return False
    durs = [_run_wall_s(r) for r in runs]
    if any(d is None for d in durs):
        return False
    return 0.0 < max(durs) < _TRIAGE_WALLCLOCK_FLOOR_S


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    k = (len(v) - 1) * pct / 100.0
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)



def _list_workflows(client: GhClient, repo: str) -> list[dict[str, Any]] | None:
    return _paginate(client, f"repos/{repo}/actions/workflows", "workflows")


def _run_list(client: GhClient, endpoint: str) -> list[dict[str, Any]] | None:
    doc = client.json(endpoint)
    if not isinstance(doc, dict):
        return None
    runs = doc.get("workflow_runs")
    if isinstance(runs, list):
        return runs
    client._bump(error=True)
    logger.warning(
        "gh run list %s: the body is malformed ('workflow_runs' is %s, not a list) — "
        "failing the fetch. This is NOT 'the workflow has no runs'; it is a coverage "
        "gap, and it will be disclosed by name.",
        endpoint, type(runs).__name__)
    return None


def _normalize_pin(created_before: str | None) -> str | None:
    if not created_before:
        return None
    try:
        dt = _dt.datetime.fromisoformat(
            created_before.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(_dt.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


_UNPINNED_NOW: _dt.datetime | None = None
_UNPINNED_NOW_LOCK = threading.Lock()


def _unpinned_now() -> _dt.datetime:
    global _UNPINNED_NOW
    with _UNPINNED_NOW_LOCK:
        if _UNPINNED_NOW is None:
            _UNPINNED_NOW = _dt.datetime.now(_dt.timezone.utc)
        return _UNPINNED_NOW


def _reset_unpinned_now() -> None:
    global _UNPINNED_NOW
    with _UNPINNED_NOW_LOCK:
        _UNPINNED_NOW = None


def _window_30d(created_before: str | None) -> tuple[str, str | None]:
    upper = _normalize_pin(created_before)
    end = (_dt.datetime.strptime(upper, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
           if upper else _unpinned_now())
    since = (end - _dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return since, upper




def _commit_date(entry: object) -> str | None:
    if not isinstance(entry, dict):
        return None
    commit = entry.get("commit")
    if not isinstance(commit, dict):
        return None
    for who in ("committer", "author"):
        meta = commit.get(who)
        if isinstance(meta, dict) and meta.get("date"):
            return str(meta["date"])
    return None


def _commit_sha(entry: object) -> str | None:
    if isinstance(entry, dict) and entry.get("sha"):
        return str(entry["sha"])
    return None


def _workflow_change_boundary(
        client: "GhClient", repo: str, wf_path: str, created_before: str | None
) -> tuple[str | None, str | None, str | None, str | None]:
    params = f"path={wf_path}&per_page=2"
    pin = _normalize_pin(created_before)
    if pin:
        params += f"&until={pin}"
    endpoint = f"repos/{repo}/commits?{params}"
    logger.debug("config-era: last-change commit lookup %s", endpoint)
    data = client.json(endpoint, allow_missing=True)
    if not isinstance(data, list) or not data:
        return None, None, None, None
    last = _commit_date(data[0])
    prev = _commit_date(data[1]) if len(data) > 1 else None
    last_sha = _commit_sha(data[0])
    prev_sha = _commit_sha(data[1]) if len(data) > 1 else None
    return last, prev, last_sha, prev_sha


def _workflow_blob_at(client: "GhClient", repo: str, wf_path: str, ref: str) -> str | None:
    if not ref:
        return None
    endpoint = f"repos/{repo}/contents/{wf_path}?ref={ref}"
    logger.debug("config-era: workflow blob lookup %s", endpoint)
    data = client.json(endpoint, allow_missing=True)
    if isinstance(data, dict) and data.get("sha"):
        return str(data["sha"])
    return None


def _timestamp_straddles(runs: list[dict[str, Any]], boundary: str) -> bool:
    if not boundary:
        return False
    has_pre = has_post = False
    for r in runs:
        ca = str(r.get("created_at") or "")
        if not ca:
            continue
        if ca < boundary:
            has_pre = True
        else:
            has_post = True
        if has_pre and has_post:
            return True
    return False


def _resolve_content_eras(
        client: "GhClient", repo: str, wf_path: str, runs: list[dict[str, Any]],
        last_sha: str | None, prev_sha: str | None,
) -> tuple[dict[str, str], dict[str, Any]]:
    post_blob = _workflow_blob_at(client, repo, wf_path, last_sha or "")
    basis: dict[str, Any] = {"content": 0, "timestamp": 0, "boundary_blob_resolved": bool(post_blob)}
    if not post_blob:
        basis["timestamp"] = len({str(r.get("head_sha") or "") for r in runs if r.get("head_sha")})
        return {}, basis
    pre_blob = _workflow_blob_at(client, repo, wf_path, prev_sha or "") if prev_sha else None
    era_by_sha: dict[str, str] = {}
    for sha in dict.fromkeys(str(r.get("head_sha") or "") for r in runs):
        if not sha:
            continue
        blob = _workflow_blob_at(client, repo, wf_path, sha)   # 1 call per UNIQUE head (deduped by dict.fromkeys above)
        if blob and blob == post_blob:
            era_by_sha[sha] = "post"
            basis["content"] += 1
        elif blob and pre_blob and blob == pre_blob:
            era_by_sha[sha] = "pre"
            basis["content"] += 1
        else:
            basis["timestamp"] += 1   # NEITHER blob → timestamp fallback for this head
    return era_by_sha, basis


def _run_config_era(run: dict[str, Any], boundary: str,
                    content_era: dict[str, str] | None) -> str | None:
    if content_era:
        e = content_era.get(str(run.get("head_sha") or ""))
        if e in ("pre", "post"):
            return e
    ca = str(run.get("created_at") or "")
    if not ca:
        return None
    return "post" if ca >= boundary else "pre"


def _partition_config_era(
        runs: list[dict[str, Any]], boundary: str | None, prev_boundary: str | None = None,
        content_era: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    if not boundary:
        return runs, None
    pre = [r for r in runs if _run_config_era(r, boundary, content_era) == "pre"]
    post = [r for r in runs if _run_config_era(r, boundary, content_era) == "post"]
    if not pre or not post:
        return runs, None
    fact: dict[str, Any] = {"boundary": boundary, "pre_count": len(pre),
                            "post_count": len(post),
                            "sufficiency_min": _RARE_PRESENCE_MIN_PR}
    if len(post) >= _RARE_PRESENCE_MIN_PR:
        fact.update(kept_era="post", rule="post_only")
        return post, fact
    kept = pre
    multi = False
    if prev_boundary:
        narrowed = [r for r in pre if str(r.get("created_at") or "") >= prev_boundary]
        if narrowed and len(narrowed) < len(pre):
            kept, multi = narrowed, True
    fact.update(kept_era="pre", rule="disclosed_pre",
                prev_boundary=prev_boundary, multi_change=multi,
                kept_count=len(kept))
    return kept, fact


def _era_pr_side(ts: str, fact: dict[str, Any], head_sha: str = "") -> str | None:
    boundary = str(fact.get("boundary") or "")
    if not boundary:
        return None
    content = None
    if head_sha:
        cmap = fact.get("content_era_by_sha")
        c = cmap.get(head_sha) if isinstance(cmap, dict) else None
        if c in ("pre", "post"):
            content = c
    if content == "post":
        side_post = True
    elif content == "pre":
        side_post = False
    elif ts:
        side_post = ts >= boundary
    else:
        return None   # no content match and no timestamp — unplaceable
    if fact.get("kept_era") == "post":
        return "kept" if side_post else "dropped"
    if side_post:
        return "dropped"
    if fact.get("multi_change") and ts:
        prev = str(fact.get("prev_boundary") or "")
        if prev and ts < prev:
            return "dropped"   # an even-older era, outside the kept [prev, boundary) window
    return "kept"


def _era_resolve_thin_flip(
        config_era_facts: list[dict[str, Any]],
        repr_shas: list[str],
        per_sha_checks: list[dict[str, float]],
        rep_ts: dict[str, str],
        check_wf_of: "Callable[[str], str | None]",
        sampled_runs_by_wf: dict[str, list[dict[str, Any]]],
        redrill: "Callable[[str, list[dict[str, Any]]], None]",
        jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]] | None = None,
) -> list[str]:
    flipped: list[str] = []

    jobs_per_run_by_wf = jobs_per_run_by_wf or {}
    existing_content_wfs = {
        str(f.get("workflow_file") or "") for f in config_era_facts
        if f.get("rule") != "runner_label_change"
    }
    gate_names_by_wf: dict[str, set[str]] = {}
    for checks in per_sha_checks:
        for check_name in checks:
            wf = check_wf_of(check_name)
            if wf:
                gate_names_by_wf.setdefault(str(wf), set()).add(str(check_name))
    for wf, gate_names in gate_names_by_wf.items():
        if wf in existing_content_wfs:
            continue  # a literal workflow edit already supplies the configuration-era disclosure
        retained_by_run: dict[str, list[dict[str, Any]]] = {}
        for run_jobs in jobs_per_run_by_wf.get(wf, []):
            for job in run_jobs:
                rid = str(job.get("_run_id") or "")
                if rid:
                    retained_by_run.setdefault(rid, []).append(job)
        runs = sorted(sampled_runs_by_wf.get(wf, []),
                      key=lambda r: str(r.get("created_at") or ""))
        for gate_name in sorted(gate_names):
            gate_tokens = _struct_toks(gate_name)
            observations: list[tuple[str, str]] = []
            job_display = ""
            for run in runs:
                embedded = run.get("jobs")
                run_jobs = (embedded if isinstance(embedded, list)
                            else retained_by_run.get(_run_id(run), []))
                matches = [j for j in run_jobs if isinstance(j, dict)
                           and _struct_toks(str(j.get("name") or "")) == gate_tokens]
                labels = {_job_runner_label(j) for j in matches if _job_runner_label(j)}
                if len(labels) != 1:
                    continue
                label = next(iter(labels))
                job_display = str(matches[0].get("name") or gate_name)
                observations.append((str(run.get("created_at") or ""), label))
            if len(observations) < 2:
                continue
            groups: list[tuple[str, int, str]] = []
            for ts, label in observations:
                if groups and groups[-1][0] == label:
                    old_label, count, start = groups[-1]
                    groups[-1] = (old_label, count + 1, start)
                else:
                    groups.append((label, 1, ts))
            if len(groups) != 2 or groups[0][0] == groups[1][0]:
                continue
            config_era_facts.append({
                "workflow_file": wf,
                "job": job_display,
                "boundary": groups[1][2],
                "kept_era": "all",
                "rule": "runner_label_change",
                "disclosure_only": True,
                "runner_label_counts": [
                    {"label": groups[0][0], "count": groups[0][1]},
                    {"label": groups[1][0], "count": groups[1][1]},
                ],
            })

    if not config_era_facts:
        return flipped
    indexed = list(zip(repr_shas, per_sha_checks))
    for fact in config_era_facts:
        if fact.get("rule") != "disclosed_pre":
            continue
        wf = fact.get("workflow_file")
        if not wf:
            continue
        kept_has = other_has = False
        for sha, m in indexed:
            side = _era_pr_side(rep_ts.get(sha, ""), fact, sha)
            if side is None:
                continue
            for name in m:
                if check_wf_of(name) != wf:
                    continue
                if side == "kept":
                    kept_has = True
                else:
                    other_has = True
        if kept_has or not other_has:
            continue   # the PRE era HAS a gate check (disclosed_pre stands), or nothing to flip
        boundary = str(fact.get("boundary") or "")
        content_era = fact.get("content_era_by_sha")
        content_era = content_era if isinstance(content_era, dict) else None
        post_runs = [r for r in sampled_runs_by_wf.get(wf, [])
                     if _run_config_era(r, boundary, content_era) == "post"]
        redrill(str(wf), post_runs)                    # SPINE now derives from the POST era
        fact["rule"] = "post_only_thin"
        fact["kept_era"] = "post"
        fact["thin_sample"] = True
        fact["redrilled_post_n"] = len(post_runs)
        logger.warning(
            "config-era: %s straddle's kept (pre) era carries no gate-bearing check in the PR "
            "sample (the gate PRs are all post-change) — flipping disclosed_pre → post_only_thin "
            "and re-drilling the SPINE from %d post-change run(s) so every rendered number derives "
            "from the new config", wf, len(post_runs))
        flipped.append(str(wf))
    return flipped


def _stamp_pole_repr_run_era(
        poles: list[dict[str, Any]],
        config_era_facts: list[dict[str, Any]],
        jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]]) -> None:
    if not config_era_facts:
        return
    fact_by_wf = {str(f.get("workflow_file")): f
                  for f in config_era_facts
                  if f.get("workflow_file") and f.get("rule") != "runner_label_change"}
    for p in poles:
        wf = str(p.get("workflow_file") or "")
        job = str(p.get("job") or "")
        fact = fact_by_wf.get(wf)
        if fact is None or not job:
            continue
        runs_meta = [(str(j.get("_run_created_at") or ""), str(j.get("_run_head_sha") or ""))
                     for run in jobs_per_run_by_wf.get(wf, [])
                     for j in run if str(j.get("name", "")) == job and j.get("_run_created_at")]
        if not runs_meta:
            continue
        created, head_sha = min(runs_meta, key=lambda t: t[0])   # earliest drilled run
        p["repr_run_created_at"] = created
        boundary = str(fact.get("boundary") or "")
        content_map = fact.get("content_era_by_sha")
        content = content_map.get(head_sha) if isinstance(content_map, dict) else None
        if head_sha:
            p["repr_run_head_sha"] = head_sha
        if content in ("pre", "post"):
            p["repr_run_era"] = content
            p["repr_run_era_basis"] = "content"
        elif boundary and created:
            p["repr_run_era"] = "post" if created >= boundary else "pre"
            p["repr_run_era_basis"] = "timestamp"


def _era_scope_enumeration(
        pr_check_p50: dict[str, float],
        repr_shas: list[str],
        per_sha_checks: list[dict[str, float]],
        rep_ts: dict[str, str],
        config_era_facts: list[dict[str, Any]],
        check_wf_of: "Callable[[str], str | None]",
) -> dict[str, float]:
    content_facts = [f for f in config_era_facts
                     if f.get("rule") != "runner_label_change"]
    if not content_facts:
        return pr_check_p50
    indexed = list(zip(repr_shas, per_sha_checks))
    to_drop: set[str] = set()
    for fact in content_facts:
        wf = fact.get("workflow_file")
        if not wf:
            continue
        sides = [(m, _era_pr_side(rep_ts.get(sha, ""), fact, sha)) for sha, m in indexed]
        kept_idx = [m for m, s in sides if s == "kept"]
        drop_idx = [m for m, s in sides if s == "dropped"]
        unplaceable = sum(1 for _, s in sides if s is None)
        kept_checks: list[str] = []
        other_checks: list[str] = []
        for name in pr_check_p50:
            if check_wf_of(name) != wf:
                continue   # a different (or unattributable) workflow — not this era's to cut
            on_kept = any(name in m for m in kept_idx)
            on_drop = any(name in m for m in drop_idx)
            if on_kept:
                kept_checks.append(name)
            elif on_drop:
                other_checks.append(name)
        logger.debug("config-era enumeration [%s]: %d kept-side / %d dropped-side / %d unplaceable "
                     "PR(s), %d kept-check(s) / %d other-era-check(s)",
                     wf, len(kept_idx), len(drop_idx), unplaceable,
                     len(kept_checks), len(other_checks))
        fact["kept_checks"] = sorted(kept_checks)
        fact["other_era_checks"] = sorted(other_checks)
        to_drop |= set(other_checks)
    if not to_drop:
        return pr_check_p50
    scoped = {n: v for n, v in pr_check_p50.items() if n not in to_drop}
    if not scoped:
        logger.warning("config-era: check enumeration scoping would empty the spine "
                       "(%d check(s) all bound to the dropped era, no flip applied) — leaving the "
                       "enumeration intact; the stamps survive so the guard FAILs on the leak",
                       len(to_drop))
        return pr_check_p50
    logger.info("config-era: dropped %d post/pre-boundary-only check(s) from the enumeration so "
                "the spine describes ONE configuration: %s",
                len(to_drop), ", ".join(sorted(to_drop)[:8]))
    return scoped


def _era_stamp_spine_relevance(
        config_era_facts: list[dict[str, Any]],
        wf_docs: dict[str, dict[str, Any]],
        crit_by_wf: dict[str, dict[str, Any]],
) -> None:
    for fact in config_era_facts:
        if fact.get("rule") == "runner_label_change":
            continue
        wf = fact.get("workflow_file")
        if not wf:
            continue
        kept = fact.get("kept_checks") or []
        other = fact.get("other_era_checks") or []
        has_spine_check = bool(kept or other)
        dev_timed = any(
            (_map_check_to_job(str(c), crit_by_wf, require_developer_timing=True) or (None,))[0]
            == str(wf) for c in (*kept, *other))
        known_doc = str(wf) in wf_docs
        if not known_doc and not dev_timed:
            continue
        dev_event = dev_timed or (known_doc and _on_has_pr_trigger(_wf_on(wf_docs[str(wf)])))
        fact["developer_event"] = dev_event
        fact["spine_relevant"] = dev_event and has_spine_check
        logger.debug("config-era spine relevance [%s]: dev_timed=%s dev_event=%s kept=%d other=%d "
                     "-> %s", wf, dev_timed, dev_event, len(kept), len(other), fact["spine_relevant"])


def _era_scope_pr_spine_sample(
        repr_shas: list[str],
        per_sha_checks: list[dict[str, float]],
        sha_intervals: "dict[str, dict[str, tuple[str, str]]]",
        rep_ts: dict[str, str],
        spine_checks: "set[str] | frozenset[str]",
        config_era_facts: list[dict[str, Any]],
        check_wf_of: "Callable[[str], str | None]",
) -> "tuple[list[str], list[dict[str, float]], dict[str, dict[str, tuple[str, str]]], int]":
    if not config_era_facts:
        return repr_shas, per_sha_checks, sha_intervals, 0
    facts = [f for f in config_era_facts
             if f.get("workflow_file") and f.get("rule") != "runner_label_change"]
    if not facts:
        return repr_shas, per_sha_checks, sha_intervals, 0
    kept_shas: list[str] = []
    kept_checks: list[dict[str, float]] = []
    kept_intervals: dict[str, dict[str, tuple[str, str]]] = {}
    dropped = 0
    for sha, m in zip(repr_shas, per_sha_checks):
        ts = rep_ts.get(sha, "")
        dropped_wfs = {str(f["workflow_file"]) for f in facts
                       if _era_pr_side(ts, f, sha) == "dropped"}
        if not dropped_wfs:
            kept_shas.append(sha)
            kept_checks.append(m)
            if sha in sha_intervals:
                kept_intervals[sha] = sha_intervals[sha]
            continue
        scoped_m = {n: v for n, v in m.items() if check_wf_of(n) not in dropped_wfs}
        if not any(n in spine_checks for n in scoped_m):
            dropped += 1
            logger.debug("config-era spine door: dropped PR %s — every gate-bearing check belongs to "
                         "a workflow it ran the dropped config of (%s)", sha, sorted(dropped_wfs))
            continue
        iv = sha_intervals.get(sha) or {}
        scoped_iv = {n: t for n, t in iv.items() if check_wf_of(n) not in dropped_wfs}
        kept_shas.append(sha)
        kept_checks.append(scoped_m)
        if scoped_iv:
            kept_intervals[sha] = scoped_iv
    if dropped or len(kept_shas) != len(repr_shas):
        logger.info("config-era spine door: scoped the per-PR spine sample to the kept era — "
                    "%d PR(s) kept, %d dropped-era PR row(s) removed from chain_facts / makespan / "
                    "populations / presence (issue #80)", len(kept_shas), dropped)
    return kept_shas, kept_checks, kept_intervals, dropped


_DEVELOPER_EVENTS = ("pull_request", "pull_request_target", "merge_group")

_VOLUME_CONTAMINATING_EVENTS = frozenset({
    "issue_comment", "pull_request_review", "pull_request_review_comment",
    "issues", "discussion", "discussion_comment",
})


def _volume_is_ci_clean(events: set[str] | None) -> bool:
    return not (set(events or ()) & _VOLUME_CONTAMINATING_EVENTS)


def _fold_observed_events(events_by_wf: dict[str, set[str]], wf_path: str,
                          runs: list[dict[str, Any]] | None) -> None:
    observed = {str(r.get("event")) for r in (runs or []) if r.get("event")}
    if observed:
        events_by_wf.setdefault(wf_path, set()).update(observed)


_PR_VOLUME_EVENTS = frozenset(_DEVELOPER_EVENTS) | {"pull_request_target"}

_PUSH_VOLUME_EVENTS = frozenset({"push"})

_MERGE_QUEUE_BRANCH_RE = re.compile(
    r"^gh-readonly-queue/.+/pr-(\d+)-[0-9A-Fa-f]+$")


def _merge_group_pr_number(head_branch: Any) -> int | None:
    m = _MERGE_QUEUE_BRANCH_RE.match(str(head_branch or ""))
    return int(m.group(1)) if m else None


def _run_pr_number(run: dict[str, Any]) -> int | None:
    ev = str(run.get("event") or "")
    if ev == "merge_group":
        return _merge_group_pr_number(run.get("head_branch"))
    prs = run.get("pull_requests")
    if isinstance(prs, list) and prs and isinstance(prs[0], dict):
        n = prs[0].get("number")
        if isinstance(n, int):
            return n
    return None


_QUEUE_ORPHAN_KEY = "\x00merge-queue-orphans"


def _group_dev_shas_by_pr(
    sha_meta: dict[str, dict[str, Any]],
) -> tuple[dict[str, str], dict[str, list[str]]]:
    has_merge_group = any(
        m.get("event") == "merge_group" for m in sha_meta.values())
    queue_pr_nums = {
        m.get("pr_num") for m in sha_meta.values()
        if m.get("event") == "merge_group" and m.get("pr_num") is not None}

    def _identity(sha: str, m: dict[str, Any]) -> Any:
        if not has_merge_group:
            return ("sha", sha)  # no queue in play — pre-#58 per-sha identity
        ev = m.get("event")
        pr = m.get("pr_num")
        if ev == "merge_group":
            return ("pr", pr) if pr is not None else _QUEUE_ORPHAN_KEY
        if pr is not None and pr in queue_pr_nums:
            return ("pr", pr)
        return ("sha", sha)

    groups: dict[Any, list[str]] = {}
    for sha, m in sha_meta.items():
        groups.setdefault(_identity(sha, m), []).append(sha)

    rep_ts: dict[str, str] = {}
    rep_members: dict[str, list[str]] = {}
    for shas in groups.values():
        ordered = sorted(
            shas, key=lambda s: (sha_meta[s].get("ts") or "", s), reverse=True)
        rep = ordered[0]
        rep_ts[rep] = sha_meta[rep].get("ts") or ""
        rep_members[rep] = ordered
    return rep_ts, rep_members


def _union_member_checks(
    members: list[str],
    fetch: "Callable[[str], list[dict[str, Any]] | None]",
) -> "tuple[dict[str, float], dict[str, tuple[str, str]]] | None":
    m: dict[str, float] = {}
    iv: dict[str, tuple[str, str]] = {}
    for member in members:
        crs = fetch(member)
        if crs is None:
            return None  # any member unfetched -> the PR's presence row is a gap
        for cr in crs:
            d = _duration_s(cr.get("started_at"), cr.get("completed_at"))
            if d is not None and d > 0:
                name = str(cr.get("name", "?"))
                m[name] = max(m.get(name, 0.0), d)
                start = str(cr.get("started_at"))
                prev = iv.get(name)
                if prev is None or start > prev[0]:
                    iv[name] = (start, str(cr.get("completed_at")))
    return m, iv


def _developer_event(jobs_by_event: dict[str, list]) -> str | None:
    return next((e for e in _DEVELOPER_EVENTS if jobs_by_event.get(e)), None)


def _job_runner_label(job: dict[str, Any]) -> str:
    labels = job.get("labels") or []
    return " ".join(sorted(str(x) for x in labels)) if labels else ""


def _joint_gating_observation(
    observation_id: str,
    check_nodes: dict[str, tuple[str, str]],
    job_rows: list[dict[str, Any]],
    coupled: Callable[[str, str, str], bool],
) -> dict[str, Any] | None:
    if len(check_nodes) < 2:
        return None

    selected: dict[str, dict[str, Any]] = {}
    for check, (workflow, node) in sorted(check_nodes.items()):
        matches = [
            row for row in job_rows
            if row.get("workflow_file") == workflow and row.get("node") == node
        ]
        if len(matches) != 1:
            return None
        row = matches[0]
        if not str(row.get("run_id") or "").strip():
            return None
        if not str(row.get("runner") or "").strip():
            return None
        attempt = row.get("run_attempt")
        try:
            attempt_number = int(attempt)
        except (TypeError, ValueError):
            return None
        if isinstance(attempt, bool) or attempt_number < 1:
            return None
        row = dict(row, run_attempt=attempt_number)
        selected[check] = row

    pairs = list(check_nodes.items())
    for index, (_left_check, (left_wf, left_node)) in enumerate(pairs):
        for _right_check, (right_wf, right_node) in pairs[index + 1:]:
            if left_wf == right_wf and (
                    coupled(left_wf, left_node, right_node)
                    or coupled(left_wf, right_node, left_node)):
                return None

    starts = [float(row["started_ts"]) for row in selected.values()]
    ends = [float(row["completed_ts"]) for row in selected.values()]
    residual = max(starts) - min(starts)
    overlap = max(starts) < min(ends)
    concurrency_validated = bool(
        overlap and residual <= joint.CONCURRENCY_TOLERANCE_S)
    if not concurrency_validated:
        return None

    return {
        "observation_id": observation_id,
        "basis": "job_started_at_to_completed_at",
        "check_durations": {
            check: float(row["duration_s"])
            for check, row in sorted(selected.items())
        },
        "concurrency_validated": concurrency_validated,
        "scheduling_residual_s": round(residual, 3),
        "check_attempts": {
            check: f"{row['run_id']}#attempt{row['run_attempt']}"
            for check, row in sorted(selected.items())
        },
        "check_runners": {
            check: str(row["runner"])
            for check, row in sorted(selected.items())
        },
    }



def _volume_endpoint(repo: str, wf_id: int, created_before: str | None,
                     event: str | None = None) -> str:
    since_iso, upper = _window_30d(created_before)
    created = f"{since_iso}..{upper}" if upper else f">={since_iso}"
    ev = f"&event={event}" if event else ""
    return (f"repos/{repo}/actions/workflows/{wf_id}/runs"
            f"?per_page=1{ev}&created={created}")


def _push_volume_endpoint(repo: str, wf_id: int, default_branch: str,
                          created_before: str | None) -> str:
    since_iso, upper = _window_30d(created_before)
    created = f"{since_iso}..{upper}" if upper else f">={since_iso}"
    return (f"repos/{repo}/actions/workflows/{wf_id}/runs"
            f"?per_page=1&event=push&branch={quote(default_branch, safe='')}"
            f"&created={created}")


def _run_list_endpoint(repo: str, wf_id: int, max_runs: int,
                       created_before: str | None, *,
                       status: str | None = None, event: str | None = None) -> str:
    pin_norm = _normalize_pin(created_before)
    pin = f"&created=<={pin_norm}" if pin_norm else ""
    st = f"&status={status}" if status else ""
    ev = f"&event={event}" if event else ""
    return (f"repos/{repo}/actions/workflows/{wf_id}/runs"
            f"?per_page={max_runs}{st}{ev}{pin}")


def _status_count_endpoint(repo: str, wf_id: int, status: str,
                           created_before: str | None) -> str:
    since_iso, upper = _window_30d(created_before)
    created = f"{since_iso}..{upper}" if upper else f">={since_iso}"
    return (f"repos/{repo}/actions/workflows/{wf_id}/runs"
            f"?per_page=1&status={status}&created={created}")


def _run_jobs_endpoint(repo: str, run_id: Any, filter_value: str | None = None) -> str:
    flt = f"&filter={filter_value}" if filter_value else ""
    return f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100{flt}"


def _job_log_endpoint(repo: str, job_id: Any) -> str:
    return f"repos/{repo}/actions/jobs/{job_id}/logs"


def _monthly_volume(client: GhClient, repo: str, wf_id: int,
                    created_before: str | None = None) -> int | None:
    doc = client.json(_volume_endpoint(repo, wf_id, created_before))
    if not isinstance(doc, dict):
        return None
    return doc.get("total_count")


def _monthly_event_volume(client: GhClient, repo: str, wf_id: int, event: str,
                          created_before: str | None = None) -> int | None:
    doc = client.json(_volume_endpoint(repo, wf_id, created_before, event=event))
    if not isinstance(doc, dict):
        return None
    return doc.get("total_count")


def _sample_runs(client: GhClient, repo: str, wf_id: int,
                 max_runs: int, created_before: str | None = None
                 ) -> list[dict[str, Any]] | None:
    pin_norm = _normalize_pin(created_before)
    pin = f"&created=<={pin_norm}" if pin_norm else ""
    return _run_list(
        client,
        f"repos/{repo}/actions/workflows/{wf_id}/runs"
        f"?per_page={max_runs}&status=success{pin}")


def _success_runs_from_all_status(all_runs: list[dict[str, Any]],
                                  max_runs: int) -> list[dict[str, Any]]:
    out = [r for r in all_runs
           if r.get("conclusion") == "success" and r.get("status") == "completed"]
    return out[:max_runs]


def _sample_event_runs(client: GhClient, repo: str, wf_id: int, event: str,
                       max_runs: int, created_before: str | None = None
                       ) -> list[dict[str, Any]] | None:
    pin_norm = _normalize_pin(created_before)
    pin = f"&created=<={pin_norm}" if pin_norm else ""
    return _run_list(
        client,
        f"repos/{repo}/actions/workflows/{wf_id}/runs"
        f"?per_page={max_runs}&status=success&event={event}{pin}")


def _all_status_runs(client: GhClient, repo: str, wf_id: int,
                     max_runs: int, created_before: str | None = None
                     ) -> list[dict[str, Any]] | None:
    pin_norm = _normalize_pin(created_before)
    pin = f"&created=<={pin_norm}" if pin_norm else ""
    return _run_list(
        client,
        f"repos/{repo}/actions/workflows/{wf_id}/runs"
        f"?per_page={max_runs}{pin}")


def _all_status_run_page(client: GhClient, repo: str, wf_id: int,
                         page: int, created_before: str | None = None
                         ) -> list[dict[str, Any]] | None:
    pin_norm = _normalize_pin(created_before)
    pin = f"&created=<={pin_norm}" if pin_norm else ""
    return _run_list(
        client,
        f"repos/{repo}/actions/workflows/{wf_id}/runs"
        f"?per_page={_COST_RUNLIST_MAX}{pin}&page={page}")


def _all_status_event_runs(client: GhClient, repo: str, wf_id: int, event: str,
                           max_runs: int, created_before: str | None = None
                           ) -> list[dict[str, Any]] | None:
    pin_norm = _normalize_pin(created_before)
    pin = f"&created=<={pin_norm}" if pin_norm else ""
    return _run_list(
        client,
        f"repos/{repo}/actions/workflows/{wf_id}/runs"
        f"?per_page={max_runs}&event={event}{pin}")


def _mean_run_compute_min(jobs_per_run: list[list[dict[str, Any]]]) -> tuple[float, int]:
    per_run: list[float] = []
    for run_jobs in jobs_per_run:
        secs = 0.0
        for j in run_jobs:
            d = _duration_s(j.get("started_at"), j.get("completed_at"))
            if d is not None and d > 0:
                secs += d
        if secs > 0:
            per_run.append(secs)
    if not per_run:
        return 0.0, 0
    return (sum(per_run) / len(per_run)) / 60.0, len(per_run)


def _elim_scale_and_basis(monthly_volume: int | None, sampled_n: int,
                          n_timed: int) -> tuple[float, str]:
    scale = (monthly_volume / sampled_n) if (monthly_volume and sampled_n) else 1.0
    parts = [f"mean over {n_timed} timed run(s)"]
    if monthly_volume and sampled_n:
        parts.append(f"×{scale:.2f} to the 30d volume ({monthly_volume} runs)")
    else:
        parts.append("30d volume unknown — credited over the sampled window")
    parts.append(f"{sampled_n}-run recent slice (not a full 30d census)")
    if n_timed < 3:
        parts.append("LOW CONFIDENCE: compute mean rests on <3 timed runs")
    return scale, "; ".join(parts)


_JOBS_PAGE_SIZE = 100


class _JobsPayload(list):

    truncated: bool = False

    def __init__(self, jobs: Any = (), *, truncated: bool = False) -> None:
        super().__init__(jobs)
        self.truncated = bool(truncated)


def _jobs_payload(doc: Any) -> _JobsPayload:
    if not isinstance(doc, dict):
        return _JobsPayload()
    jobs = doc.get("jobs") or []
    total = doc.get("total_count")
    if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
        return _JobsPayload(jobs, truncated=len(jobs) < total)
    return _JobsPayload(jobs, truncated=len(jobs) >= _JOBS_PAGE_SIZE)


def _jobs_truncated(jobs: Any) -> bool:
    flag = getattr(jobs, "truncated", None)
    if flag is not None:
        return bool(flag)
    return len(jobs) >= _JOBS_PAGE_SIZE


def _fetch_run_jobs(client: GhClient, repo: str,
                    run_id: int) -> list[dict[str, Any]] | None:
    items = _paginate(client, f"repos/{repo}/actions/runs/{run_id}/jobs", "jobs")
    record = getattr(client, "record_job_fetch", None)
    if callable(record):
        record(items is None)
    if items is None:
        return None
    return _JobsPayload(items, truncated=False)


def _fetch_run_jobs_filtered(client: GhClient, repo: str, run_id: int,
                             filter_value: str) -> list[dict[str, Any]] | None:
    items = _paginate(client, f"repos/{repo}/actions/runs/{run_id}/jobs", "jobs",
                      params=f"filter={filter_value}")
    record = getattr(client, "record_job_fetch", None)
    if callable(record):
        record(items is None)
    if items is None:
        return None
    return _JobsPayload(items, truncated=False)


def _fetch_run_jobs_all_attempts(client: GhClient, repo: str,
                                 run_id: int) -> list[dict[str, Any]] | None:
    return _fetch_run_jobs_filtered(client, repo, run_id, "all")


def _fetch_run_jobs_latest_attempt(client: GhClient, repo: str,
                                   run_id: int) -> list[dict[str, Any]] | None:
    return _fetch_run_jobs_filtered(client, repo, run_id, "latest")


class _JobFetchMemo:

    def __init__(self) -> None:
        self._hits: dict[tuple[str, str, Any], list[dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._key_locks: dict[tuple[str, str, Any], threading.Lock] = {}

    def _key_lock(self, key: tuple[str, str, Any]) -> threading.Lock:
        with self._lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = self._key_locks[key] = threading.Lock()
            return lock

    def contains(self, fetch: Callable[..., Any], repo: str, run_id: Any) -> bool:
        key = (self._flavour(fetch), repo, run_id)
        with self._lock:
            return key in self._hits

    @staticmethod
    def _flavour(fetch: Callable[..., Any]) -> str:
        name = getattr(fetch, "__qualname__", None) or getattr(fetch, "__name__", "")
        if not name or "<lambda>" in name or "<locals>" in name:
            return repr(fetch)
        return name

    def wrap(self, fetch: Callable[..., list[dict[str, Any]] | None]
             ) -> Callable[..., list[dict[str, Any]] | None]:
        flavour = self._flavour(fetch)

        def _memoized(client: GhClient, repo: str,
                      run_id: Any) -> list[dict[str, Any]] | None:
            key = (flavour, repo, run_id)
            with self._lock:
                hit = self._hits.get(key)
            if hit is not None:
                logger.debug("job-fetch memo hit: %s run %s", flavour, run_id)
                return copy.deepcopy(hit)
            if run_id is None:
                return fetch(client, repo, run_id)   # never memoized; nothing to race
            with self._key_lock(key):
                with self._lock:
                    hit = self._hits.get(key)
                if hit is not None:
                    logger.debug("job-fetch memo hit (raced): %s run %s", flavour, run_id)
                    return copy.deepcopy(hit)
                jobs = fetch(client, repo, run_id)
                if jobs is not None:
                    with self._lock:
                        self._hits[key] = copy.deepcopy(jobs)
                return jobs

        return _memoized


def _gather_run_jobs(
    client: GhClient, repo: str, runs: list[dict[str, Any]], *,
    fetch=_fetch_run_jobs,
    keep_empty: bool = False,
    memo: "_JobFetchMemo | None" = None,
) -> tuple[list[tuple[dict[str, Any], list[dict[str, Any]]]], int]:
    if memo is not None:
        fetch = memo.wrap(fetch)
    run_jobs = list(_fetch_pool().map(
        lambda r: fetch(client, repo, r.get("id")), runs))
    kept: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    failures = 0
    for run, jobs in zip(runs, run_jobs):
        if jobs is None:
            failures += 1
            continue
        if jobs or keep_empty:
            kept.append((run, jobs))
    return kept, failures


def _fetch_check_runs(
    client: GhClient,
    repo: str,
    sha: str,
    *,
    completion: dict[str, bool] | None = None,
) -> list[dict[str, Any]] | None:
    return _paginate(
        client, f"repos/{repo}/commits/{sha}/check-runs", "check_runs",
        completion=completion)


_JOB_CONCLUSIONS_WITHOUT_LOGS = frozenset({"skipped"})


def _job_started(job: dict[str, Any]) -> bool:
    if job.get("started_at"):
        return True
    steps = job.get("steps")
    return isinstance(steps, list) and bool(steps)


def _job_has_log(job: dict[str, Any] | None) -> bool:
    if not job:
        return False
    conclusion = job.get("conclusion")
    if conclusion is None or not str(conclusion).strip():
        return False                                   # queued / in progress
    c = str(conclusion).strip().lower()
    if c in _JOB_CONCLUSIONS_WITHOUT_LOGS:
        return False
    if c == "cancelled":
        return _job_started(job)
    return True


def _fetch_job_log(client: GhClient, repo: str,
                   job: dict[str, Any] | None) -> str | None:
    if not _job_has_log(job):
        logger.debug("skipping log fetch for job %s (conclusion=%r, started=%s — "
                     "no log to serve)", (job or {}).get("id"),
                     (job or {}).get("conclusion"), _job_started(job or {}))
        return None
    jid = (job or {}).get("id")
    if not jid:
        logger.warning(
            "job log fetch SKIPPED: job %r has no id, so its log cannot be "
            "requested — treating it as an absent log (a drill-down gap, not an "
            "empty log)", job)
        return None
    return client.text(f"repos/{repo}/actions/jobs/{jid}/logs", allow_missing=True)


def _select_repr_shas(
    sha_ts: dict[str, str],
    fetch_checks: Callable[[str], dict[str, float] | None],
    req_names: frozenset[str],
    target: int,
    repo_published: frozenset[str] = frozenset(),
    max_fetch_override: int | None = None,
) -> tuple[list[str], list[dict[str, float]], dict[str, list[float]], dict[str, Any]]:
    candidates = sorted(sha_ts, key=lambda s: sha_ts[s], reverse=True)
    max_fetch = (max(target * 8, 120) if max_fetch_override is None
                 else max(0, int(max_fetch_override)))
    check_durs: dict[str, list[float]] = {}
    per_sha_checks: list[dict[str, float]] = []
    repr_shas: list[str] = []
    fb_shas: list[str] = []
    fb_per_sha: list[dict[str, float]] = []
    fb_durs: dict[str, list[float]] = {}
    fetched = 0
    fetch_failures = 0
    idx, n = 0, len(candidates)
    pool = _fetch_pool()
    while idx < n and len(repr_shas) < target and fetched < max_fetch:
        size = min(_FETCH_CONCURRENCY, n - idx, max_fetch - fetched,
                   target - len(repr_shas))
        batch = candidates[idx:idx + size]
        idx += size
        for sha, m in zip(batch, pool.map(fetch_checks, batch)):
            fetched += 1
            if m is None:
                fetch_failures += 1
                continue
            if not m:
                continue
            if req_names and len(fb_shas) < target:
                fb_shas.append(sha)
                fb_per_sha.append(m)
                for name, d in m.items():
                    fb_durs.setdefault(name, []).append(d)
            if req_names and not req_names <= set(m):
                continue
            repr_shas.append(sha)
            per_sha_checks.append(m)
            for name, d in m.items():
                check_durs.setdefault(name, []).append(d)
    required_checks_unobservable: list[str] = []
    required_checks_repo_published: list[str] = []
    if req_names and len(repr_shas) < target and fb_per_sha:
        observed: set[str] = set().union(*(set(fm) for fm in fb_per_sha))
        req_observable = set(req_names) & observed
        req_unobservable = set(req_names) - observed
        unobs_published = req_unobservable & set(repo_published)
        if req_unobservable and (req_observable or unobs_published):
            required_checks_repo_published = sorted(unobs_published)
            required_checks_unobservable = sorted(req_unobservable - unobs_published)
            repr_shas, per_sha_checks, check_durs = [], [], {}
            for sha, fm in zip(fb_shas, fb_per_sha):
                if req_observable <= set(fm):
                    repr_shas.append(sha)
                    per_sha_checks.append(fm)
                    for name, d in fm.items():
                        check_durs.setdefault(name, []).append(d)
    required_suite_unsatisfiable = bool(req_names) and not repr_shas and bool(fb_shas)
    if required_suite_unsatisfiable:
        repr_shas, per_sha_checks, check_durs = fb_shas, fb_per_sha, fb_durs
        required_checks_unobservable = []
        required_checks_repo_published = []
    sample_diag = {
        "target": target,
        "kept": len(repr_shas),
        "fetched": fetched,
        "fetch_failures": fetch_failures,
        "complete": (
            len(repr_shas) >= target and not required_suite_unsatisfiable),
        "stop_reason": (
            "target_met" if (len(repr_shas) >= target
                             and not required_suite_unsatisfiable)
            else "fetch_failures" if fetch_failures
            else "page_cap" if fetched < len(candidates)
            else "candidates_exhausted"),
        "required_suite_scoped": bool(req_names) and not required_suite_unsatisfiable,
        "required_suite_unsatisfiable": required_suite_unsatisfiable,
        "required_checks_unobservable": required_checks_unobservable,
        "selection_limited": (
            fetched < len(candidates)
            and (len(repr_shas) < target or required_suite_unsatisfiable)),
    }
    if required_checks_repo_published:
        sample_diag["required_checks_repo_published"] = required_checks_repo_published
    if fetched >= max(target * 3, target + 8):
        logger.info(
            "repr-PR walk reached %d check-run fetches (kept %d/%d) to clear the "
            "required-suite filter — at or past the old %d-fetch cap",
            fetched, len(repr_shas), target, max(target * 3, target + 8))
    return repr_shas, per_sha_checks, check_durs, sample_diag


def _required_check_conditionality(doc: dict[str, Any]) -> dict[str, str]:
    conditionality = doc.get("workflow_trigger_conditionality") or {}
    job_graph = doc.get("workflow_job_graph") or {}
    out: dict[str, str] = {}
    for check in doc.get("required_checks") or []:
        name = str(check)
        matched: set[str] = set()
        for wf, jobs in job_graph.items():
            for meta in (jobs or {}).values():
                template = str((meta or {}).get("name") or "")
                template = template.split("${{", 1)[0].rstrip()
                if not template:
                    continue
                if (name == template or name.startswith(template + " (")
                        or ((meta or {}).get("reusable")
                            and name.startswith(template + " / "))):
                    matched.add(str(wf))
        kinds = {conditionality.get(wf, "unknown") for wf in matched}
        out[name] = kinds.pop() if len(kinds) == 1 else "unknown"
    return out


def _sampling_provenance_fields(sample_diag: dict[str, Any]) -> dict[str, Any]:
    first = _parse_dt(sample_diag.get("span_first"))
    last = _parse_dt(sample_diag.get("span_last"))
    window = {}
    if first is not None and last is not None and _utc(first) <= _utc(last):
        window["gate_sample_coverage"] = {
            "elapsed_s": (_utc(last) - _utc(first)).total_seconds(),
            "short_window_days": GATE_SHORT_SAMPLE_DAYS,
        }
    return {
        **window,
        "sample_target": sample_diag["target"],
        "sample_complete": sample_diag["complete"],
        "sample_stop_reason": sample_diag.get(
            "stop_reason",
            "target_met" if sample_diag["complete"] else "candidates_exhausted"),
        "sample_candidate_pages_fetched": sample_diag.get("candidate_pages_fetched", 1),
        "sample_candidate_page_cap": sample_diag.get(
            "candidate_page_cap", _PR_CANDIDATE_PAGE_CAP),
        "sample_job_list_reads": sample_diag.get("job_list_reads", 0),
        "sample_job_list_read_cap": sample_diag.get(
            "job_list_read_cap", _PR_SAMPLE_JOB_LIST_READ_CAP),
        "sample_job_list_cap_hit": sample_diag.get("job_list_cap_hit", False),
        "sample_candidate_pages_exhausted": sample_diag.get(
            "candidate_pages_exhausted", True),
        "sample_candidate_page_fetch_failures": sample_diag.get(
            "candidate_page_fetch_failures", 0),
        "sample_candidate_era_door": sample_diag.get("candidate_era_door", False),
        "sample_candidate_selection_limited": sample_diag.get(
            "selection_limited", False),
        "sample_distinct_days": sample_diag.get("distinct_days", 0),
        "sample_min_distinct_days": _PR_SAMPLE_MIN_DISTINCT_DAYS,
        **({"sample_min_elapsed_days": sample_diag["min_elapsed_days"]}
           if sample_diag.get("min_elapsed_days") is not None else {}),
        "sample_span_first": sample_diag.get("span_first", ""),
        "sample_span_last": sample_diag.get("span_last", ""),
        "sample_partial_count": sample_diag.get("partial_count", 0),
        "sample_job_list_scoped": sample_diag.get("job_list_scoped", False),
        "sample_fetch_failures": sample_diag["fetch_failures"],
        "sample_fetched": sample_diag["fetched"],
        "required_suite_scoped": sample_diag["required_suite_scoped"],
        "required_suite_unsatisfiable":
            sample_diag.get("required_suite_unsatisfiable", False),
        "required_checks_unobservable":
            sample_diag.get("required_checks_unobservable", []),
        **({"required_checks_repo_published": sample_diag["required_checks_repo_published"]}
           if sample_diag.get("required_checks_repo_published") else {}),
    }


def _pole_provenance(gate_kind: str | None, spine_required_scoped: bool,
                     pole_required_reachable: bool = True) -> str:
    if gate_kind == "pr_floor_fallback":
        return "pr_floor_fallback"
    if spine_required_scoped and pole_required_reachable:
        return "required_scoped"
    return "unresolved"


def _segment_pr_populations(
    per_sha_checks: list[dict[str, float]],
    pr_check_p50: dict[str, float],
    job_p50_all: dict[str, float],
    job_bimodal_all: dict[str, dict[str, Any]] | None = None,
    *,
    per_sha_check_runs_complete: list[bool] | None = None,
    population_completeness_out: list[bool] | None = None,
) -> list[PrPopulation]:
    if len(per_sha_checks) < 6 or not pr_check_p50:
        return []
    job_bimodal_all = job_bimodal_all or {}
    cap_all: dict[str, float] = _pole_caps(job_p50_all, job_bimodal_all)
    capped: list[dict[str, float]] = []
    capped_complete: list[bool] = []
    for idx, m in enumerate(per_sha_checks):
        cm: dict[str, float] = {}
        for name, raw in m.items():
            if name not in pr_check_p50:
                continue
            eff = min(raw, cap_all[name]) if name in cap_all else raw
            if eff > 0:
                cm[name] = round(eff, 1)
        if cm:
            capped.append(cm)
            capped_complete.append(bool(
                per_sha_check_runs_complete
                and idx < len(per_sha_check_runs_complete)
                and per_sha_check_runs_complete[idx]))
    n = len(capped)
    if n < 6:
        return []
    bimodal = any(name in job_bimodal_all for name in pr_check_p50)
    for name in pr_check_p50:
        high = max((cm[name] for cm in capped if name in cm), default=0.0)
        if high < 120:
            continue
        active = sum(1 for cm in capped if (cm.get(name) or 0.0) >= 0.4 * high)
        if 0 < active < n:  # active on some PRs, inactive on others
            bimodal = True
            break
    if not bimodal:
        return []
    share = round(1.0 / n, 4)
    pops: list[PrPopulation] = []
    for cm in capped:
        checks = sorted(cm.items(), key=lambda kv: -kv[1])
        pops.append((share, tuple(checks)))
    if population_completeness_out is not None:
        population_completeness_out.extend(capped_complete)
    return pops


def _job_duration_s(job: dict[str, Any]) -> float | None:
    return _duration_s(job.get("started_at"), job.get("completed_at"))


def _billable_equiv_min(job: dict[str, Any]) -> int | None:
    if (job.get("conclusion") or "").lower() == "skipped":
        return 0
    secs = _job_duration_s(job)
    if secs is None:
        return None
    if secs <= 0:
        return 0
    return int(math.ceil(secs / 60.0))


def _bimodal_split(durs: list[float], *, min_n: int = 8, min_frac: float = 0.30,
                   min_ratio: float = 1.6, min_high_s: float = 60.0) -> dict[str, Any] | None:
    vals = sorted(d for d in durs if d and d > 0)
    n = len(vals)
    if n < min_n:
        return None
    best_gap, split = -1.0, 0
    for i in range(1, n):
        gap = vals[i] - vals[i - 1]
        if gap > best_gap:
            best_gap, split = gap, i
    if not split:
        return None
    low, high = vals[:split], vals[split:]
    if min(len(low), len(high)) < min_frac * n:
        return None
    lo_med, hi_med = _percentile(low, 50), _percentile(high, 50)
    if lo_med <= 0 or hi_med / lo_med < min_ratio:
        return None
    if hi_med < min_high_s:
        return None  # a sub-minute "slow" mode isn't a meaningful gate (e.g. 2s->4s)
    return {"n": n, "slow_n": len(high), "slow_frac": round(len(high) / n, 2),
            "low_p50_s": round(lo_med, 1), "high_p50_s": round(hi_med, 1),
            "slow_min_s": round(high[0], 1)}


def _minority_gate_tail(observations: list[tuple[float, str]]) -> dict[str, Any] | None:
    rows = [(float(d), str(url or "")) for d, url in observations if d > 0]
    if not rows:
        return None
    durations = [d for d, _url in rows]
    p50 = _percentile(durations, 50)
    p90 = _percentile(durations, 90)
    if p90 < 600.0 or p90 < 3.0 * p50:
        return None
    slow = [(d, url) for d, url in rows if d >= p90]
    example = next((url for _d, url in slow if url), "")
    if not slow or not example:
        return None
    return {
        "n": len(rows),
        "p50_s": round(p50, 1),
        "p90_s": round(p90, 1),
        "tail_n": len(slow),
        "tail_share_pct": round(100.0 * len(slow) / len(rows), 1),
        "example_url": example,
        "observations": [
            {"duration_s": round(d, 1), "url": url} for d, url in rows
        ],
    }


_TIMING_SPREAD_VERSION = 1
_TIMING_SPREAD_BASIS = "job_started_at_to_completed_at"
_TIMING_SPREAD_ATTEMPT_POLICY = "one_observation_per_sampler_selected_run_attempt"
_TIMING_SPREAD_POPULATION = "pole_dominant_runner_sampled_runs"
_TIMING_SPREAD_MAX_SAMPLE_IDS = 60


def _job_observation_key(job: dict[str, Any]) -> tuple[Any, ...]:
    jid = job.get("id")
    if jid not in (None, ""):
        return ("id", jid)
    return ("run", job.get("run_id"), job.get("run_attempt"), str(job.get("name", "")))


def _timing_spread(observations: list[dict[str, Any]], *,
                   check: str, workflow_file: str, job: str,
                   runner_scope: str, config_era: str,
                   unavailable: str = "") -> dict[str, Any]:
    sel = {"check": check or "?",
           "workflow_file": workflow_file or "?",
           "job": job or "?",
           "runner_scope": runner_scope or "all-runners",
           "config_era": config_era or "all_sampled",
           "attempt_policy": _TIMING_SPREAD_ATTEMPT_POLICY,
           "population": _TIMING_SPREAD_POPULATION}
    base: dict[str, Any] = {"version": _TIMING_SPREAD_VERSION,
                            "basis": _TIMING_SPREAD_BASIS,
                            "selection": sel}
    if unavailable:
        return {**base, "n": 0, "coverage": "unavailable",
                "unavailable_reason": unavailable}

    scoped = runner_scope or ""
    seen: set[tuple[Any, ...]] = set()
    kept: list[tuple[Any, float]] = []
    other_runners: set[str] = set()
    dup = no_dur = 0
    for j in observations:
        label = _job_runner_label(j) or "?"
        if scoped and label != scoped:
            other_runners.add(label)
            continue
        key = _job_observation_key(j)
        if key in seen:
            dup += 1
            continue
        d = _job_duration_s(j)
        if (j.get("conclusion") or "").lower() == "skipped" or d is None or d <= 0:
            no_dur += 1
            seen.add(key)
            continue
        seen.add(key)
        jid = j.get("id")
        sid = (str(jid) if jid not in (None, "")
               else f"run{j.get('run_id')}#attempt{j.get('run_attempt')}")
        kept.append((sid, d))

    excluded = {"duplicate": dup, "no_duration": no_dur,
                "other_runner": sum(1 for j in observations
                                    if scoped and (_job_runner_label(j) or "?") != scoped)}
    extra: dict[str, Any] = {"excluded": excluded}
    if other_runners:
        extra["other_runner_labels"] = sorted(other_runners)

    n = len(kept)
    if n == 0:
        return {**base, **extra, "n": 0, "coverage": "unavailable",
                "unavailable_reason": (
                    "no comparable job durations were retained for this check on its "
                    "measured runner population")}

    vals = [d for _k, d in kept]
    ids = [str(k) for k, _d in kept][:_TIMING_SPREAD_MAX_SAMPLE_IDS]
    out: dict[str, Any] = {
        **base, **extra,
        "n": n,
        "min_s": round(min(vals), 1),
        "median_s": round(_percentile(vals, 50), 1),
        "max_s": round(max(vals), 1),
        "sample_ids": ids,
        "coverage": ("single_observation" if n == 1
                     else "constant_in_sample" if min(vals) == max(vals)
                     else "observed_spread"),
    }
    if len(ids) < n:
        out["sample_ids_truncated"] = True
    if _bimodal_split(vals) is not None:
        srt = sorted(vals)
        split = max(range(1, len(srt)), key=lambda i: srt[i] - srt[i - 1])
        out["modes"] = [
            {"mode": label, "n": len(part),
             "min_s": round(min(part), 1),
             "median_s": round(_percentile(part, 50), 1),
             "max_s": round(max(part), 1)}
            for label, part in (("fast", srt[:split]), ("slow", srt[split:]))]
    return out


_COLLISION_WORKFLOWS_NAMED = 3


def _safe_workflow_names(paths: list[str], cap: int = _COLLISION_WORKFLOWS_NAMED) -> str:
    import blocking_path as bp  # same-skill module; local import mirrors other call sites
    shown = [bp._safe_span(Path(str(p)).name) for p in paths[:cap]]
    rest = len(paths) - len(shown)
    return ", ".join(shown) + (f" and {rest} more" if rest > 0 else "")


def _pole_timing_spread(check: str, workflow_file: str, job: str,
                        crit_by_wf: dict[str, Any],
                        jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]],
                        config_era_facts: list[dict[str, Any]],
                        *, unavailable: str = "",
                        mapping_pinned: bool = False) -> dict[str, Any]:
    if not unavailable and workflow_file and not mapping_pinned:
        if _map_check_to_job(check, crit_by_wf,
                             require_developer_timing=True) != (workflow_file, job):
            producing = sorted(_check_producing_workflows(
                check, crit_by_wf, require_developer_timing=True))
            if len(producing) > 1:
                unavailable = (
                    f"this check's name is produced by {len(producing)} workflows "
                    f"({_safe_workflow_names(producing)}), so its duration was measured "
                    "as the slowest of them while these durations come from one — no "
                    "single workflow's retained job durations share its timing basis. "
                    "Rename one job (or its matrix leg) so the check names differ, then "
                    "re-run to get this check's own observed spread")
            else:
                unavailable = (
                    "this check's workflow was resolved from the scanned job graph, not "
                    "from the sampled timing that produced its duration, so no retained "
                    "job durations are known to share its timing basis")
    crit = crit_by_wf.get(workflow_file) or {}
    runner_scope = str((crit.get("job_runner") or {}).get(job) or "")
    era = next((str(f.get("kept_era") or "") for f in (config_era_facts or [])
                if str(f.get("workflow_file") or "") == workflow_file
                and f.get("rule") != "runner_label_change"), "")
    observations = [j for run in (jobs_per_run_by_wf.get(workflow_file) or [])
                    for j in run if str(j.get("name", "")) == job]
    return _timing_spread(observations, check=check, workflow_file=workflow_file,
                          job=job, runner_scope=runner_scope, config_era=era,
                          unavailable=unavailable)


def _critical_path(jobs_per_run: list[list[dict[str, Any]]]) -> dict[str, Any]:
    by_job_runner: dict[str, dict[str, list[float]]] = {}
    by_job_pr_observation: dict[str, dict[str, tuple[str, float, str]]] = {}
    anonymous_observation = 0
    for run_jobs in jobs_per_run:
        for j in run_jobs:
            d = _job_duration_s(j)
            if d is None or d <= 0:
                continue
            name = str(j.get("name", "?"))
            label = _job_runner_label(j) or "?"
            by_job_runner.setdefault(name, {}).setdefault(label, []).append(d)
            pr_number = j.get("_run_pr_number")
            head_sha = str(j.get("_run_head_sha") or "")
            run_id = str(j.get("_run_id") or "")
            if isinstance(pr_number, int):
                sample_id = f"pr:{pr_number}"
            elif head_sha:
                sample_id = f"sha:{head_sha}"
            elif run_id:
                sample_id = f"run:{run_id}"
            else:
                anonymous_observation += 1
                sample_id = f"observation:{anonymous_observation}"
            timestamp = str(j.get("_run_created_at") or "")
            prior = by_job_pr_observation.setdefault(name, {}).get(sample_id)
            observation = (timestamp, d, str(j.get("html_url") or ""))
            if prior is None or timestamp > prior[0] or (
                    timestamp == prior[0] and d > prior[1]):
                by_job_pr_observation[name][sample_id] = observation

    job_p50: dict[str, float] = {}
    job_p95: dict[str, float] = {}
    job_runner: dict[str, str] = {}
    job_bimodal: dict[str, dict[str, Any]] = {}
    job_minority_tail: dict[str, dict[str, Any]] = {}
    for name, by_runner in by_job_runner.items():
        dominant = max(sorted(by_runner), key=lambda r: len(by_runner[r]))
        job_p50[name] = _percentile(by_runner[dominant], 50)
        job_p95[name] = _percentile(by_runner[dominant], 95)
        job_runner[name] = dominant
        bi = _bimodal_split(by_runner[dominant])
        if bi is not None:
            job_bimodal[name] = bi
        tail = _minority_gate_tail([
            (duration, url)
            for _timestamp, duration, url in by_job_pr_observation[name].values()
        ])
        if tail is not None:
            job_minority_tail[name] = tail
    job_max = {name: round(max(d for ds in by_runner.values() for d in ds), 1)
               for name, by_runner in by_job_runner.items()}
    if not job_p50:
        return {"long_pole_job": "", "long_pole_p50": 0.0, "long_pole_p95": 0.0,
                "floor_p50": 0.0, "job_p50": {}, "job_bimodal": {},
                "runner_scope": "all-runners"}
    ranked = sorted(job_p50.items(), key=lambda kv: -kv[1])
    long_pole = ranked[0]
    floor = ranked[1][1] if len(ranked) > 1 else 0.0
    lp_runner = job_runner.get(long_pole[0], "")
    return {
        "long_pole_job": long_pole[0],
        "long_pole_p50": long_pole[1],
        "long_pole_p95": job_p95.get(long_pole[0], long_pole[1]),
        "floor_p50": floor,
        "job_p50": job_p50,
        "job_max": job_max,
        "job_bimodal": job_bimodal,
        "job_minority_tail": job_minority_tail,
        "job_runner": job_runner,
        "runner_scope": lp_runner if lp_runner and lp_runner != "?" else "all-runners",
    }


def _minority_tails_for_checks(
        pr_checks: list[tuple[str, float]],
        crit_by_wf: dict[str, dict[str, Any]],
        confirmed_checks: "frozenset[str] | set[str]",
) -> dict[str, dict[str, Any]]:
    if not confirmed_checks:
        return {}
    tails: dict[str, dict[str, Any]] = {}
    for check, _p50 in pr_checks:
        if check not in confirmed_checks:
            continue
        mapping = _map_check_to_job(
            check, crit_by_wf, require_developer_timing=True)
        if mapping is None:
            continue
        workflow, job = mapping
        tail = ((crit_by_wf.get(workflow, {}).get("job_minority_tail") or {})
                .get(job))
        if isinstance(tail, dict):
            tails[check] = tail
    return tails




_FAILURE_WASTE_PATTERNS: frozenset[str] = frozenset(
    {"OPT35", "OPT46", "OPT48", "OPT57", "OPT64"})


def _measured_compute_basis_for(f: dict[str, Any]) -> str:
    if str(f.get("pattern") or "") in _FAILURE_WASTE_PATTERNS:
        return "all_runs"
    if f.get("sizing_basis") == "measured":
        return "all_runs"
    cert = f.get("tier2_neutrality")
    if isinstance(cert, dict) and cert:
        return "all_runs"
    return "completed"


_ALL_RUNS_EXCLUDED_NOTE = (
    "every sampled run of the affected job(s) was excluded from measured compute "
    "(timed out, cancelled, or failed at or past the 6-hour default timeout), so "
    "there is no completed-run compute to measure this saving against")

_LEGACY_SIZING: dict[str, dict[str, Any]] = {
    "OPT17": {"model": "direct", "default_s": 30.0},
    "OPT28": {"model": "direct", "default_s": 5.0},
    "OPT32": {"model": "runner-min-only"},
    "OPT35": {"model": "runner-min-only", "hit_rate": 0.1, "scope": "job"},
    "OPT36": {"model": "runner-min-only", "hit_rate": 1.0},
    "OPT45": {"model": "runner-min-only", "hit_rate": 0.2, "cost_basis": "affected_jobs",
              "cost_basis_label": "the share reclaimed by cancelling superseded runs"},
    "OPT25": {"model": "measured"},
    "OPT43": {"model": "measured"},
    "OPT97": {"model": "measured"},
    "OPT48": {"model": "measured"},
    "OPT100": {"model": "measured"},
    "OPT49": {"model": "measured"},
    "OPT50": {"model": "measured"},
    "OPT51": {"model": "measured"},
    "OPT1":  {"model": "direct", "default_s": 30.0},  # unnecessary tool install
    "OPT2":  {"model": "direct", "default_s": 30.0},  # uncached large downloads
    "OPT3":  {"model": "direct", "default_s": 30.0},  # turbo cache misconfig
    "OPT4":  {"model": "direct", "default_s": 60.0},  # docker layer cache missing
    "OPT5":  {"model": "direct", "default_s": 25.0},  # pnpm store not cached
    "OPT6":  {"model": "direct", "default_s": 30.0},  # cache key entropy too high
    "OPT7":  {"model": "direct", "default_s": 5.0},   # pnpm version drift
    "OPT8":  {"model": "direct", "default_s": 20.0},  # cache key granularity
    "OPT9":  {"model": "direct", "default_s": 15.0},  # tool-specific cache flag
    "OPT11": {"model": "runner-min-only", "hit_rate": 0.0},  # redundant env vars — cosmetic
    "OPT12": {"model": "runner-min-only", "hit_rate": 0.0,  # duplicated setup
              "note": "maintainability only — a composite action de-duplicates "
                      "the YAML but changes zero runtime (each job still runs "
                      "checkout + install); no wall-clock or runner-minute saving"},
    "OPT14": {"model": "direct", "default_s": 45.0},  # repeated checkout/setup
    "OPT15": {"model": "direct", "default_s": 90.0},  # cross-workflow build redundancy
    "OPT16": {"model": "direct", "default_s": 10.0},  # within-job duplicate commands
    "OPT18": {"model": "direct", "default_s": 10.0},  # all containers started
    "OPT20": {"model": "runner-min-only", "hit_rate": 0.0},  # unpinned docker tags — reliability
    "OPT21": {"model": "measured"},  # unnecessary needs: edge path delta
    "OPT22": {"model": "direct", "default_s": 60.0},  # sequential workflow_run
    "OPT26": {"model": "runner-min-only", "hit_rate": 0.0},  # outdated action major
    "OPT27": {"model": "direct", "default_s": 5.0},   # duplicate setup-node
    "OPT108": {"model": "measured"},
    "OPT112": {"model": "measured"},
    "OPT29": {"model": "runner-min-only", "hit_rate": 0.1, "cost_basis": "affected_jobs",
              "cost_basis_rate_label": "the merge_group-run share",
              "cost_basis_label": "the merge_group-run share of the job's compute reclaimed by "
                                  "skipping the whole job (only runner provisioning is wasted today — "
                                  "the steps already skip on merge_group; this is a ceiling)"},  # merge queue skip step level
    "OPT30": {"model": "runner-min-only", "hit_rate": 0.2, "scope": "job"},  # matrix without job conditional
    "OPT31": {"model": "runner-min-only", "hit_rate": 0.2, "scope": "job"},  # conditional step uncond setup
    "OPT33": {"model": "runner-min-only", "hit_rate": 0.3, "scope": "job"},  # no draft PR gate (~30% of PRs are drafts)
    "OPT34": {"model": "runner-min-only", "hit_rate": 0.4, "scope": "job"},  # no changed-package filtering
    "OPT37": {"model": "runner-min-only", "hit_rate": 0.0},  # cache race — needs log evidence
    "OPT38": {"model": "runner-min-only", "hit_rate": 0.1},  # PR-edited triggers (~10% are metadata edits)
    "OPT39": {"model": "runner-min-only", "hit_rate": 0.5, "scope": "job"},  # multi-lang matrix no path filter
    "OPT40": {"model": "runner-min-only", "hit_rate": 0.3, "scope": "job"},  # monorepo job over-runs
    "OPT41": {"model": "direct", "default_s": 60.0},  # TURBO_FORCE: true
    "OPT42": {"model": "direct", "default_s": 30.0},  # TURBO_CACHE: remote:rw in release
    "OPT44": {"model": "runner-min-only", "hit_rate": 0.1},  # concurrency too restrictive
    "OPT46": {"model": "measured"},  # superseded runs — measured (was dead hit_rate 0.4)
    "OPT47": {"model": "measured"},  # push+PR double-trigger — measured
    "OPT107": {"model": "measured"},  # dense default-branch validation — measured
    "OPT52": {"model": "direct", "default_s": 30.0},  # turbo missing outputs
    "OPT53": {"model": "direct", "default_s": 30.0},  # turbo unstable env vars
    "OPT54": {"model": "direct", "default_s": 30.0},  # full-repo pnpm -r
    "OPT55": {"model": "runner-min-only", "hit_rate": 0.0},  # vitest watch in CI — cosmetic
    "OPT56": {"model": "runner-min-only", "hit_rate": 0.5},  # playwright traces unconditional
    "OPT57": {"model": "runner-min-only", "hit_rate": 0.0},  # missing timeout-minutes — reliability
    "OPT58": {"model": "direct", "default_s": 30.0},  # turbo missing inputs
    "OPT59": {"model": "direct", "default_s": 30.0},  # turbo globalEnv runtime-only
    "OPT60": {"model": "runner-min-only", "hit_rate": 0.0,
              "note": "log/CI-config hygiene — does not move wall-clock"},
    "OPT61": {"model": "direct", "default_s": 30.0},  # missing dependency caching
    "OPT62": {"model": "direct", "default_s": 60.0},  # build artifacts destroyed
    "OPT63": {"model": "direct", "default_s": 30.0},  # dep install with cache disabled
    "OPT64": {"model": "measured"},  # rerun/attempt waste — measured prior-attempt jobs
    "OPT65": {"model": "measured"},  # billing rounding waste — exact sampled matrix legs
    "OPT77": {"model": "measured"},  # repeated fixed setup across independent small jobs
    "OPT79": {"model": "measured"},  # a cache that costs more than it saves
    "OPT105": {"model": "measured"},
    "OPT68": {"model": "runner-min-only", "hit_rate": 0.0},  # broken step masked — reliability
    "OPT69": {"model": "runner-min-only", "hit_rate": 0.0},  # dead env vars — cosmetic
}
_SIZING = registered_mapping((
    *_LEGACY_SIZING.items(),
    *((p.id, p.sizing) for p in _REGISTERED_PATTERNS.values()
      if p.sizing is not None and not callable(p.sizing)),
))
_REGISTERED_SIZERS = {
    p.id: p.sizing for p in _REGISTERED_PATTERNS.values() if callable(p.sizing)
}
if _LEGACY_SIZING.keys() & _REGISTERED_PATTERNS.keys():
    raise ValueError("a registered pattern still owns a legacy sizing model")

_SERIAL_GATE_PATTERNS = {"OPT14", "OPT15"}

_EPHEMERAL_CACHE_SUSPECT = {"OPT3", "OPT8", "OPT9"}
_EPHEMERAL_CAVEAT = (
    "ephemeral-runner caveat — this saving assumes a warm local cache, which "
    "GitHub-hosted/ephemeral runners don't have; verify a warm-vs-cold step-time "
    "delta before claiming wall-clock (OPT8 guardrail)")
_EPHEMERAL_RUNNER_MIN_CAVEAT = (
    "runner-minute saving is ALSO unproven on ephemeral runners — the cache "
    "writes to a working-dir path the next runner discards; realizable only "
    "with a persisted actions/cache for that dir + a measured warm-vs-cold "
    "delta (none here), so this is config-hygiene, not a credited bill saving")

_OPT9_BUILD_STATE_RE = re.compile(
    r"(?:\btsc\b|typescript|tsbuildinfo|--incremental\b|"
    r"generated[ -](?:client|output|code)|\bcodegen\b|code generation)",
    re.IGNORECASE,
)
_OPT9_RESULT_CACHE_RE = re.compile(
    r"(?:\beslint\b|\bprettier\b|\bjest\b|\bvitest\b)",
    re.IGNORECASE,
)


def _opt9_is_build_state(f: dict[str, Any]) -> bool:
    if f.get("pattern") != "OPT9":
        return False
    tool = str(f.get("opt9_tool") or "").lower()
    if tool == "tsc":
        return True
    if tool in {"eslint", "prettier", "jest", "vitest"}:
        return False
    title = str(f.get("title") or "")
    if _OPT9_RESULT_CACHE_RE.search(title):
        return False
    if _OPT9_BUILD_STATE_RE.search(title):
        return True
    evidence = " ".join(
        str(f.get(key) or "")
        for key in ("evidence", "match_text", "fix_strategy")
    )
    if _OPT9_RESULT_CACHE_RE.search(evidence):
        return False
    return bool(_OPT9_BUILD_STATE_RE.search(evidence))

_WALL_CLOCK_ONLY_NO_RUNNER_MIN: set[str] = set()
_RUNNER_MIN_UPPER_BOUND = {"OPT32"}

_OPT32_CHANGED_FILES_MAX_PAGES = 30
_OPT32_DEFAULT_PATHS = ("*.md", "docs/**/*.md", "LICENSE*", ".github/*.md")


def _opt32_glob_matches(path: str, pattern: str) -> bool:
    path = path.lstrip("/")
    pattern = pattern.strip().lstrip("/")
    if not path or not _opt32_glob_supported(pattern):
        return False
    out = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if i + 1 < len(pattern) and pattern[i + 1] == "*":
                i += 2
                if i < len(pattern) and pattern[i] == "/":
                    out.append("(?:.*/)?")
                    i += 1
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            end = pattern.find("]", i + 1)
            content = pattern[i + 1:end]
            negate = content.startswith(("!", "^"))
            if negate:
                content = content[1:]
            escaped = "".join(ch if ch == "-" else re.escape(ch) for ch in content)
            out.append("[" + ("^" if negate else "") + escaped + "]")
            i = end
        else:
            out.append(re.escape(c))
        i += 1
    return re.fullmatch("".join(out), path) is not None


def _opt32_glob_supported(pattern: str) -> bool:
    pattern = pattern.strip().lstrip("/")
    if not pattern or any(c in pattern for c in "{}"):
        return False
    index = 0
    while index < len(pattern):
        if pattern[index] == "]":
            return False
        if pattern[index] != "[":
            index += 1
            continue
        end = pattern.find("]", index + 1)
        if end < 0 or end == index + 1:
            return False
        content = pattern[index + 1:end].lstrip("!^")
        if not content or any(not (ch.isalnum() or ch in "_.-") for ch in content):
            return False
        index = end + 1
    return True


def _opt32_default_path_matches(path: str) -> bool:
    path = path.lstrip("/")
    if "/" not in path and (path.endswith(".md") or path.startswith("LICENSE")):
        return True
    if path.startswith("docs/") and path.endswith(".md"):
        return True
    return (path.startswith(".github/") and path.count("/") == 1
            and path.endswith(".md"))


def _opt32_ignored_by_patterns(path: str, patterns: list[str]) -> bool:
    if any(str(raw).strip().startswith("!")
           and any(c in str(raw).strip()[1:] for c in "[]{}+\\")
           for raw in patterns):
        return False
    ignored = False
    for raw in patterns:
        pattern = str(raw).strip()
        negated = pattern.startswith("!")
        if negated:
            pattern = pattern[1:]
        if _opt32_glob_matches(path, pattern):
            ignored = not negated
    return ignored


def _opt32_repository_paths_ignore(
    wf_docs: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str]]:
    patterns: list[str] = []
    sources: list[str] = []
    for wf_path, doc in wf_docs.items():
        on = doc.get("on") if isinstance(doc, dict) else None
        if on is None and isinstance(doc, dict):
            on = doc.get(True)
        if not isinstance(on, dict):
            continue
        for event in ("pull_request", "pull_request_target", "push"):
            cfg = on.get(event)
            values = cfg.get("paths-ignore") if isinstance(cfg, dict) else None
            if isinstance(values, str):
                values = [values]
            if not isinstance(values, list):
                continue
            usable = [str(v) for v in values if isinstance(v, str) and v.strip()]
            if usable:
                patterns.extend(usable)
                sources.append(wf_path)
    return list(dict.fromkeys(patterns)), list(dict.fromkeys(sources))


def _opt32_changed_files(client: GhClient, repo: str, pr_number: int) -> list[str] | None:
    files: list[str] = []
    for page in range(1, _OPT32_CHANGED_FILES_MAX_PAGES + 1):
        endpoint = f"repos/{repo}/pulls/{pr_number}/files?per_page=100"
        if page > 1:
            endpoint += f"&page={page}"
        doc = client.json(endpoint)
        if not isinstance(doc, list):
            return None
        for row in doc:
            name = row.get("filename") if isinstance(row, dict) else None
            if isinstance(name, str) and name:
                files.append(name)
        if len(doc) < 100:
            return files
    return None


_OPT108_COMMENT_EVENTS = frozenset({"issue_comment", "pull_request_review_comment"})
_OPT108_SHORT_RUN_S = 30.0
_OPT108_MIN_PRICED_RUNS = 3
_OPT108_UNSIZED_PLACEHOLDER = (
    "not sized until matching short successful runs confirm the rejected share.")
_OPT108_NO_WALL_CLOCK = ("comment-triggered runs do not gate a pull-request merge, so "
                         "there is no wall-clock effect on the pull-request path")


def _opt108_short_comment_runs(
        all_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for run in all_runs:
        wall = _run_wall_s(run)
        if (str(run.get("event") or "") in _OPT108_COMMENT_EVENTS
                and str(run.get("conclusion") or "") == "success"
                and wall is not None and 0 < wall < _OPT108_SHORT_RUN_S):
            out.append(run)
    return out


def _opt108_mean_billable_min(
        jobs_per_run: list[list[dict[str, Any]]]) -> tuple[float, int]:
    per_run: list[int] = []
    for run_jobs in jobs_per_run:
        mins = [
            0 if str(job.get("conclusion") or "") == "skipped"
            else _billable_equiv_min(job)
            for job in run_jobs
        ]
        if any(m is None for m in mins):
            continue
        total = sum(int(m) for m in mins if m is not None)
        per_run.append(total)
    if not per_run:
        return 0.0, 0
    return sum(per_run) / len(per_run), len(per_run)


def _opt108_unmeasured(finding: dict[str, Any], reason: str, **counts: Any) -> None:
    finding["comment_runner_measurement"] = {
        "status": "unmeasured", "reason": reason, **counts}
    finding["wall_clock_p50_s"] = None
    finding["runner_min_saving"] = None
    finding["tier"] = 2
    finding["realization"] = "none"
    finding["size_note"] = (f"runner-minute saving not sized ({reason}); "
                            f"{_OPT108_NO_WALL_CLOCK}")
    finding["runner_min_unsized_reason"] = reason


def _size_opt108_comment_runs(
    finding: dict[str, Any],
    all_runs: list[dict[str, Any]],
    short_jobs: list[list[dict[str, Any]]],
    affected_jobs_per_run: list[list[dict[str, Any]]],
    monthly_volume: int | None,
) -> None:
    sampled = len(all_runs)
    comment_runs = sum(str(r.get("event") or "") in _OPT108_COMMENT_EVENTS
                       for r in all_runs)
    short = _opt108_short_comment_runs(all_runs)
    counts = {"sampled_runs": sampled, "comment_runs": comment_runs,
              "short_success_runs": len(short), "short_floor_s": _OPT108_SHORT_RUN_S}
    if not isinstance(monthly_volume, int) or monthly_volume <= 0:
        _opt108_unmeasured(finding, "the workflow's 30-day run volume is unknown or zero",
                           **counts)
        return
    if not comment_runs:
        _opt108_unmeasured(finding, "no comment-triggered runs in the sampled run list",
                           **counts)
        return
    if not short:
        _opt108_unmeasured(
            finding,
            f"no successful comment-triggered run finished under {_OPT108_SHORT_RUN_S:.0f}s "
            f"in the {sampled} sampled runs", **counts)
        return
    mean_short, priced = _opt108_mean_billable_min(short_jobs)
    if priced < _OPT108_MIN_PRICED_RUNS:
        _opt108_unmeasured(
            finding,
            f"only {priced} short successful run(s) could be priced; at least "
            f"{_OPT108_MIN_PRICED_RUNS} are needed", priced_runs=priced, **counts)
        return
    mean_affected, affected_priced = _opt108_mean_billable_min(
        list(affected_jobs_per_run) + list(short_jobs))
    raw = monthly_volume * len(short) / sampled * mean_short
    cap = round(monthly_volume * mean_affected, 1)
    saving = round(min(raw, cap), 1)
    finding["comment_runner_measurement"] = {
        "status": "measured", **counts, "priced_runs": priced,
        "mean_short_billable_min": round(mean_short, 4),
        "workflow_runs_30d": monthly_volume,
        "affected_priced_runs": affected_priced,
        "affected_mean_billable_min": round(mean_affected, 4),
        "affected_compute_min_30d": cap,
        "capped": raw > cap,
    }
    finding["wall_clock_p50_s"] = 0.0
    finding["runner_min_saving"] = saving
    finding["tier"] = 2
    finding["realization"] = "none"
    finding["sizing_basis"] = "measured"
    measured = (
        f"measured: {len(short)} of {sampled} sampled runs were successful "
        f"comment-triggered runs under {_OPT108_SHORT_RUN_S:.0f}s; at {mean_short:.2f} "
        f"billed minutes each over {priced} priced runs and {monthly_volume} runs per "
        f"30 days, about {saving:.1f} runner-minutes per 30 days, capped at the "
        f"affected jobs' measured {cap:.1f}.")
    evidence = str(finding.get("evidence") or "")
    if _OPT108_UNSIZED_PLACEHOLDER in evidence:
        evidence = evidence.replace(_OPT108_UNSIZED_PLACEHOLDER, measured)
    else:
        evidence = (evidence.rstrip() + " " + measured).strip()
    finding["evidence"] = evidence
    finding["measured_signal"] = (
        f"{len(short)} of {sampled} sampled runs short successful comment runs; "
        f"{saving:.1f} runner-min per 30 days")
    finding["size_note"] = f"runner-minute (bill) saving only; {_OPT108_NO_WALL_CLOCK}"


def _measure_opt108_comment_runs(
    client: GhClient, repo: str, findings: list[dict[str, Any]],
    all_status_page, wf_by_path: dict[str, dict[str, Any]],
    jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]],
    vol_by_wf: dict[str, int | None], job_memo: "_JobFetchMemo",
    job_graph: Any,
) -> int:
    failures = 0
    credited_jobs_by_workflow: dict[str, set[str]] = {}
    for finding in findings:
        if finding.get("pattern") != "OPT108":
            continue
        wf_path = str(finding.get("workflow_file") or "")
        requested_jobs = {
            str(name) for name in (finding.get("affected_jobs") or [])
            if str(name).strip()
        }
        credited_jobs = credited_jobs_by_workflow.setdefault(wf_path, set())
        sized_jobs = requested_jobs - credited_jobs
        if not sized_jobs:
            _opt108_unmeasured(
                finding,
                "the finding's affected jobs were already credited by another "
                "OPT108 finding in this workflow",
                sized_affected_jobs=[],
            )
            continue
        aliases: dict[str, str] = {}
        for job_name in sized_jobs:
            for alias in _own_workflow_job_identities(job_graph, wf_path, job_name):
                aliases[alias] = job_name
        wf_id = (wf_by_path.get(wf_path) or {}).get("id")
        all_runs = all_status_page(wf_path, wf_id) if wf_id is not None else None
        if all_runs is None:
            _opt108_unmeasured(finding, "the workflow's run list could not be fetched")
            continue
        short_ids = {run.get("id") for run in _opt108_short_comment_runs(all_runs)}
        kept, failed = (_gather_run_jobs(client, repo, all_runs, memo=job_memo)
                        if short_ids else ([], 0))
        failures += failed

        matched_jobs: set[str] = set()

        def affected_only(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
            selected = []
            for job in jobs:
                name = str(job.get("name") or "").strip()
                matched = aliases.get(_whole_run_cancel_base_key(name))
                if matched is not None:
                    matched_jobs.add(matched)
                    selected.append(job)
            return selected

        short_jobs = [
            affected_only(jobs) for run, jobs in kept if run.get("id") in short_ids]
        workflow_jobs = [
            affected_only(jobs) for run, jobs in kept if run.get("id") not in short_ids]
        if not workflow_jobs:
            workflow_jobs = [
                affected_only(jobs)
                for jobs in (jobs_per_run_by_wf.get(wf_path) or [])
            ]
        if short_ids and not matched_jobs:
            _opt108_unmeasured(
                finding,
                "the affected job identities could not be resolved in the "
                "sampled job lists",
                sized_affected_jobs=[],
                sampled_runs=len(all_runs),
                comment_runs=sum(
                    str(run.get("event") or "") in _OPT108_COMMENT_EVENTS
                    for run in all_runs
                ),
                short_success_runs=len(_opt108_short_comment_runs(all_runs)),
                short_floor_s=_OPT108_SHORT_RUN_S,
            )
            continue
        _size_opt108_comment_runs(
            finding, all_runs, short_jobs, workflow_jobs, vol_by_wf.get(wf_path))
        measurement = finding.get("comment_runner_measurement")
        if isinstance(measurement, dict):
            measurement["sized_affected_jobs"] = sorted(matched_jobs)
            if measurement.get("status") == "measured":
                credited_jobs.update(matched_jobs)
    return failures


def _measure_opt32_path_filters(
    client: GhClient,
    repo: str,
    findings: list[dict[str, Any]],
    sampled_runs_by_wf: dict[str, list[dict[str, Any]]],
    wf_docs: dict[str, dict[str, Any]],
    changed_files: dict[int, list[str] | None] | None = None,
) -> None:
    targets = [f for f in findings
               if f.get("pattern") == "OPT32"
               and not f.get("opt32_deploy_test_paths")]
    if not targets:
        return
    repo_patterns, pattern_sources = _opt32_repository_paths_ignore(wf_docs)
    pr_runs_by_workflow = {
        workflow: [
            run for run in runs
            if str(run.get("event") or "") in {"pull_request", "pull_request_target"}
        ]
        for workflow, runs in sampled_runs_by_wf.items()
    }
    numbers_by_workflow = {
        workflow: list(dict.fromkeys(
            number for run in runs for number in [_run_pr_number(run)]
            if isinstance(number, int)))
        for workflow, runs in pr_runs_by_workflow.items()
    }
    run_coverage_by_workflow = {
        workflow: (
            len(runs),
            sum(isinstance(_run_pr_number(run), int) for run in runs),
        )
        for workflow, runs in pr_runs_by_workflow.items()
    }
    all_numbers = list(dict.fromkeys(
        number for finding in targets
        for number in numbers_by_workflow.get(
            str(finding.get("workflow_file") or ""), [])))
    changed = changed_files if changed_files is not None else {}
    from github_bulk_reads import changed_files as bulk_changed_files

    changed.update(bulk_changed_files(
        client, repo, [number for number in all_numbers if number not in changed]))
    for number in all_numbers:
        if number not in changed:
            changed[number] = _opt32_changed_files(client, repo, number)
    for finding in targets:
        workflow = str(finding.get("workflow_file") or "")
        numbers = numbers_by_workflow.get(workflow, [])
        sampled_runs, runs_with_pr_number = run_coverage_by_workflow.get(
            workflow, (0, 0))
        if not numbers:
            if sampled_runs <= 0:
                continue
            finding["path_filter_measurement"] = {
                "status": "unmeasured",
                "reason": "no PR number on sampled runs",
                "sampled_prs": 0,
                "sampled_runs": sampled_runs,
                "runs_with_pr_number": runs_with_pr_number,
            }
            continue
        if any(changed[number] is None for number in numbers):
            finding["path_filter_measurement"] = {
                "status": "unmeasured",
                "reason": "changed-file list unavailable or incomplete",
                "sampled_prs": len(numbers),
                "sampled_runs": sampled_runs,
                "runs_with_pr_number": runs_with_pr_number,
            }
            continue
        would_skip = 0
        for number in numbers:
            paths = changed[number] or []
            if not paths:
                continue
            if repo_patterns:
                skip = all(_opt32_ignored_by_patterns(path, repo_patterns) for path in paths)
            else:
                skip = all(_opt32_default_path_matches(path) for path in paths)
            would_skip += int(skip)
        sampled = len(numbers)
        hit_rate = would_skip / sampled
        source = "repository paths-ignore" if repo_patterns else "conservative defaults"
        finding["path_filter_measurement"] = {
            "sampled_prs": sampled,
            "sampled_runs": sampled_runs,
            "runs_with_pr_number": runs_with_pr_number,
            "would_skip_prs": would_skip,
            "hit_rate": round(hit_rate, 4),
            "source": source,
            "patterns": repo_patterns or list(_OPT32_DEFAULT_PATHS),
            "source_workflows": pattern_sources,
        }
        measured = (f" Measured {would_skip} of {sampled} sampled PRs as fully "
                    "covered by the candidate filter.")
        coverage = (
            f" Measured on {runs_with_pr_number} of {sampled_runs} sampled runs; "
            "runs without a PR number were excluded."
            if runs_with_pr_number < sampled_runs else "")
        if repo_patterns:
            named = ", ".join(f"`{p}`" for p in repo_patterns)
            workflows = ", ".join(f"`{p}`" for p in pattern_sources)
            suffix = (f" Measured with repository `paths-ignore` from {workflows}: "
                      f"{named}.")
        else:
            suffix = (" Measured with conservative documentation-only defaults: "
                      "`*.md`, `docs/**/*.md`, `LICENSE*`, `.github/*.md`.")
        finding["evidence"] = (str(finding.get("evidence") or "").rstrip()
                               + measured + coverage + suffix)


_OPT39_LANGUAGE_SUFFIXES: dict[str, tuple[str, ...]] = {
    "go": (".go",),
    "python": (".py", ".pyi"),
    "rust": (".rs",),
}
def _opt39_paths_classification(
        paths: list[str], language_inputs: list[str], workflow_inputs: list[str]) -> str:
    if not paths:
        return "unknown"
    for path in paths:
        if any(_opt32_glob_matches(path, pattern) for pattern in language_inputs):
            return "relevant"
        if not any(_opt32_glob_matches(path, pattern) for pattern in workflow_inputs):
            return "unknown"
    return "irrelevant"


def _opt39_exact_changed_files(
        client: GhClient, repo: str, run: dict[str, Any]) -> list[str] | None:
    pulls = run.get("pull_requests")
    if not isinstance(pulls, list) or not pulls or not isinstance(pulls[0], dict):
        return None
    pull = pulls[0]
    base = (pull.get("base") or {}).get("sha") if isinstance(pull.get("base"), dict) else None
    head = (pull.get("head") or {}).get("sha") if isinstance(pull.get("head"), dict) else None
    run_head = run.get("head_sha")
    if isinstance(run_head, str) and re.fullmatch(r"[0-9a-fA-F]{40}", run_head):
        head = run_head
    if not (isinstance(base, str) and isinstance(head, str)
            and re.fullmatch(r"[0-9a-fA-F]{40}", base)
            and re.fullmatch(r"[0-9a-fA-F]{40}", head)):
        return None
    doc = client.json(f"repos/{repo}/compare/{base}...{head}")
    files = doc.get("files") if isinstance(doc, dict) else None
    if not isinstance(files, list) or not files or len(files) >= 300:
        return None
    paths: list[str] = []
    supported = {"added", "modified", "removed", "renamed", "copied", "changed",
                 "unchanged"}
    for row in files:
        if not isinstance(row, dict) or row.get("status") not in supported:
            return None
        filename = row.get("filename")
        previous = row.get("previous_filename")
        if not isinstance(filename, str) or not filename:
            return None
        if row.get("status") == "renamed" and not isinstance(previous, str):
            return None
        if previous is not None and not isinstance(previous, str):
            return None
        paths.append(filename)
        if previous:
            paths.append(previous)
    return paths


def _opt39_unsized(finding: dict[str, Any], reason: str, **counts: Any) -> None:
    finding["language_path_measurement"] = {
        "status": "unmeasured", "reason": reason, **counts}
    finding["wall_clock_p50_s"] = 0.0
    finding["runner_min_saving"] = None
    finding["runner_minute_effect"] = {"direction": "unsized", "reason": reason}
    finding["tier"] = 2
    finding["realization"] = "none"
    finding["sizing_basis"] = "measured"
    finding["size_note"] = (
        f"runner-minute saving not sized ({reason}); changed-path lookup must "
        "run the job whenever it is unknown or fails")
    finding["runner_min_unsized_reason"] = reason


def _measure_opt39_language_jobs(
    client: GhClient,
    repo: str,
    findings: list[dict[str, Any]],
    sampled_runs_by_wf: dict[str, list[dict[str, Any]]],
    jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]],
    vol_by_wf: dict[str, int | None],
    job_graph: Any,
) -> None:
    targets = [
        finding for finding in findings
        if finding.get("pattern") == "OPT39"
        and finding.get("opt39_job_kind") == "per-language-toolchain"
    ]

    def withhold(finding: dict[str, Any]) -> None:
        if finding in findings:
            findings.remove(finding)

    for finding in targets:
        workflow = str(finding.get("workflow_file") or "")
        languages = {
            str(language).lower() for language in finding.get("opt39_languages") or []
            if str(language).lower() in _OPT39_LANGUAGE_SUFFIXES
        }
        if not languages:
            withhold(finding)
            continue
        language_inputs = [
            str(pattern) for pattern in finding.get("opt39_language_inputs") or []
            if isinstance(pattern, str) and pattern.strip()
        ]
        workflow_inputs = [
            str(pattern) for pattern in finding.get("opt39_workflow_inputs") or []
            if isinstance(pattern, str) and pattern.strip()
        ]
        if not language_inputs or not workflow_inputs:
            _opt39_unsized(
                finding, "the job's complete language input map is not declared",
                sampled_prs=0, unknown_prs=0, missing_job_rows=0)
            continue
        workflow_runs = list(sampled_runs_by_wf.get(workflow, []))
        sampled_runs = [
            run for run in workflow_runs
            if str(run.get("event") or "") in {"pull_request", "pull_request_target"}
        ]
        if not workflow_runs or not sampled_runs:
            withhold(finding)
            continue
        if any(not isinstance(_run_pr_number(run), int) for run in sampled_runs):
            withhold(finding)
            continue
        exact_paths: dict[str, list[str] | None] = {}
        for run in sampled_runs:
            run_id = _run_id(run)
            if not run_id:
                withhold(finding)
                break
            exact_paths[run_id] = _opt39_exact_changed_files(client, repo, run)
        if finding not in findings:
            continue
        if any(paths is None for paths in exact_paths.values()):
            withhold(finding)
            continue
        classifications = {
            run_id: _opt39_paths_classification(
                paths or [], language_inputs, workflow_inputs)
            for run_id, paths in exact_paths.items()
        }
        if any(value == "unknown" for value in classifications.values()):
            withhold(finding)
            continue
        aliases: set[str] = set()
        for job_name in finding.get("affected_jobs") or []:
            aliases.update(_own_workflow_job_identities(
                job_graph, workflow, str(job_name)))
        rows: list[tuple[int, str, float]] = []
        missing_job_rows = 0
        for run_jobs in jobs_per_run_by_wf.get(workflow, []):
            run_id = next((
                str(job.get("_run_id")) for job in run_jobs
                if job.get("_run_id") not in (None, "")
            ), "")
            if not run_id or run_id not in classifications:
                continue
            matched = [
                job for job in run_jobs
                if _whole_run_cancel_base_key(str(job.get("name") or "")) in aliases
            ]
            priced = [_billable_equiv_min(job) for job in matched]
            if not matched or any(value is None for value in priced):
                missing_job_rows += 1
                continue
            classification = classifications.get(run_id, "unknown")
            rows.append((run_id, classification,
                         float(sum(value for value in priced if value is not None))))
        classified = rows
        if missing_job_rows:
            _opt39_unsized(
                finding, "some affected job timings were missing or unreadable",
                sampled_prs=len(classified), unknown_prs=0,
                missing_job_rows=missing_job_rows)
            continue
        if not classified:
            withhold(finding)
            continue
        monthly_volume = vol_by_wf.get(workflow)
        if not isinstance(monthly_volume, int) or monthly_volume <= 0:
            _opt39_unsized(
                finding, "the workflow's 30-day run volume is unknown or zero",
                sampled_prs=len(classified), unknown_prs=0,
                missing_job_rows=missing_job_rows)
            continue
        irrelevant = [row for row in classified if row[1] == "irrelevant"]
        if not irrelevant:
            withhold(finding)
            continue
        sample_saved = sum(row[2] for row in irrelevant)
        pr_volume = monthly_volume * len(sampled_runs) / len(workflow_runs)
        saving = round(sample_saved / len(classified) * pr_volume, 1)
        total_sample_compute = sum(row[2] for row in classified)
        cap = round(total_sample_compute / len(classified) * pr_volume, 1)
        saving = min(saving, cap)
        language_text = "/".join(sorted(languages))
        population = (
            f"one {len(workflow_runs)}-run workflow sample "
            f"({len(sampled_runs)} pull-request runs; {len(classified)} priced)"
        )
        measurement = {
            "status": "measured",
            "languages": sorted(languages),
            "sampled_prs": len(classified),
            "irrelevant_prs": len(irrelevant),
            "unknown_prs": 0,
            "missing_job_rows": missing_job_rows,
            "sample_runner_minutes_saved": round(sample_saved, 1),
            "sample_runner_minutes_total": round(total_sample_compute, 1),
            "workflow_runs_30d": monthly_volume,
            "estimated_pr_runs_30d": round(pr_volume, 1),
            "workflow_sampled_runs": len(workflow_runs),
            "pr_sampled_runs": len(sampled_runs),
            "runner_minutes_per_30d": saving,
            "affected_compute_cap_min_30d": cap,
            "sample_population": population,
        }
        finding["language_path_measurement"] = measurement
        finding["wall_clock_p50_s"] = 0.0
        finding["runner_min_saving"] = saving
        finding["runner_minute_effect"] = {
            "direction": "saving", "runner_min_per_month": saving}
        finding["tier"] = 2
        finding["realization"] = "none"
        finding["sizing_basis"] = "measured"
        finding["size_note"] = (
            f"runner-minute saving: {saving:.1f} per 30 days from {population}; "
            "pull-request wall-clock is not credited because an unchanged required "
            "aggregate may still gate the merge")
        finding["evidence"] = (
            str(finding.get("evidence") or "").rstrip()
            + f" Measured {len(irrelevant)} of {len(classified)} sampled pull-request "
              f"runs with no "
              f"{language_text} input; their affected jobs used {sample_saved:.1f} "
              f"runner-minutes in {population}, projecting a saving of {saving:.1f} "
              f"runner-minutes per 30 days from {monthly_volume} workflow runs."
            + f" The 30-day scale applies the sample's {len(sampled_runs)} of "
              f"{len(workflow_runs)} pull-request event share to the workflow's "
              f"{monthly_volume} total runs."
            + " Unknown or failed changed-path lookups must run every language job."
        )


_CACHE_SIZING_PATTERNS = frozenset(
    {"OPT4", "OPT6", "OPT9", "OPT61", "OPT62", "OPT96", "OPT101"})
_CACHE_DEFAULT_BUDGET_BYTES = 10 * 1024 ** 3
_CACHE_BUDGET_FULL_FRACTION = 0.90
_CACHE_LIMIT_UNKNOWN_ABOVE = 1.10
_HASH_FILES_CALL_RE = re.compile(r"hashFiles\((.*?)\)", re.I | re.S)
_HASH_FILES_ARG_RE = re.compile(r"(['\"])(.*?)\1", re.S)


def _cache_guard_candidates(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in findings if str(f.get("pattern") or "") in _CACHE_SIZING_PATTERNS
            or str((f.get("cache_dist") or {}).get("fix_key") or "")
            in {"dependency-cache", "buildx-no-cache"}]


def _cache_usage_bytes(client: GhClient, repo: str,
                       candidates: list[dict[str, Any]]) -> int | None:
    if not candidates:
        return None
    doc = client.json(f"repos/{repo}/actions/cache/usage", allow_missing=True)
    if not isinstance(doc, dict):
        return None
    value = doc.get("active_caches_size_in_bytes")
    return int(value) if isinstance(value, (int, float)) and value >= 0 else None


def _cache_guard_values(
    finding: dict[str, Any], eligible_shas: set[str] | None = None,
) -> list[dict[str, Any]]:
    cd = finding.get("cache_dist") if isinstance(finding.get("cache_dist"), dict) else {}
    pr = cd.get("pr") if isinstance(cd.get("pr"), dict) else {}
    candidates: list[dict[str, Any]] = []
    for value in pr.get("values") or []:
        if (not isinstance(value, dict) or value.get("fork")
                or not isinstance(value.get("cache_state"), dict)):
            continue
        sha = str(value.get("head_sha") or "")
        if sha and eligible_shas is not None:
            if sha not in eligible_shas:
                continue
        candidates.append(value)

    def run_id(value: dict[str, Any]) -> int:
        match = re.search(r"/actions/runs/(\d+)(?:/|$)", str(value.get("run_url") or ""))
        return int(match.group(1)) if match else sys.maxsize

    earliest: dict[str, tuple[int, int, dict[str, Any]]] = {}
    unstamped: list[dict[str, Any]] = []
    for order, value in enumerate(candidates):
        sha = str(value.get("head_sha") or "")
        if not sha:
            unstamped.append(value)
            continue
        candidate = (run_id(value), order, value)
        if sha not in earliest or candidate[:2] < earliest[sha][:2]:
            earliest[sha] = candidate
    selected = unstamped + [item[2] for item in sorted(earliest.values(), key=lambda x: x[1])]
    return [value["cache_state"] for value in selected]


def _cache_step_transfer_times(job: dict[str, Any]) -> tuple[float | None, float | None]:
    cache_steps = [
        (name, seconds) for name, seconds in _step_durations(job)
        if re.search(r"cache|setup[- ]?(?:node|go|python|java|ruby|uv)", name, re.I)
    ]
    restores = [seconds for name, seconds in cache_steps
                if not name.lower().startswith("post ")]
    saves = [seconds for name, seconds in cache_steps
             if name.lower().startswith("post ")]
    return (round(sum(restores), 2) if restores else None,
            round(sum(saves), 2) if saves else None)


def _cache_dist_for_finding(
    finding: dict[str, Any], poles: list[dict[str, Any]],
    wf_docs: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    if str(finding.get("pattern") or "") not in _CACHE_SIZING_PATTERNS:
        return None
    current = finding.get("cache_dist")
    if isinstance(current, dict):
        return current
    workflow = str(finding.get("workflow_file") or "")
    pole = next((p for p in poles
                 if str(p.get("workflow_file") or "") == workflow
                 and isinstance(p.get("cache_dist"), dict)
                 and _opt96_pole_matches(finding, p, wf_docs)), None)
    return pole.get("cache_dist") if isinstance(pole, dict) else None


def _cache_key_text_and_globs(finding: dict[str, Any],
                              wf_docs: dict[str, dict[str, Any]]) -> tuple[str, list[str]]:
    explicit = finding.get("cache_key_globs")
    if isinstance(explicit, list):
        return " ".join(str(v) for v in explicit), [str(v) for v in explicit if str(v)]
    wf = wf_docs.get(str(finding.get("workflow_file") or "")) or {}
    jobs = wf.get("jobs") if isinstance(wf, dict) else {}
    wanted = {str(v) for v in (finding.get("affected_jobs") or [])}
    texts: list[str] = []
    for key, job in (jobs.items() if isinstance(jobs, dict) else ()):
        if wanted and str(key) not in wanted and str((job or {}).get("name") or "") not in wanted:
            continue
        for leaf in job_walk(job).leaves:
            step = leaf.step if isinstance(leaf.step, dict) else {}
            uses = str(step.get("uses") or "").lower()
            with_ = step.get("with") if isinstance(step.get("with"), dict) else {}
            texts.extend(str(value) for name, value in with_.items()
                         if str(name).lower() in {"key", "cache-dependency-path"})
            if uses.startswith("actions/setup-go@") and "cache-dependency-path" not in with_:
                texts.append("**/go.sum")
            if uses.startswith("swatinem/rust-cache@"):
                texts.append("**/Cargo.lock")
    key_text = " ".join(texts)
    globs = [arg.group(2)
             for call in _HASH_FILES_CALL_RE.finditer(key_text)
             for arg in _HASH_FILES_ARG_RE.finditer(call.group(1))]
    if not globs:
        for text in texts:
            if "${{" not in text and any(token in text.lower()
                for token in ("lock", "requirements", "go.sum", "cargo")):
                globs.extend(part.strip() for part in text.splitlines() if part.strip())
    return key_text, list(dict.fromkeys(globs))


def _cache_copy_count(finding: dict[str, Any],
                      sampled_runs: list[dict[str, Any]],
                      wf_docs: dict[str, dict[str, Any]]) -> int:
    explicit = finding.get("cache_copies")
    if isinstance(explicit, int) and explicit > 0:
        return explicit
    refs = {str(r.get("head_branch") or "") for r in sampled_runs
            if str(r.get("head_branch") or "")}
    wf = wf_docs.get(str(finding.get("workflow_file") or "")) or {}
    jobs = wf.get("jobs") if isinstance(wf, dict) else {}
    wanted = {str(v) for v in (finding.get("affected_jobs") or [])}
    legs = 1
    for key, job in (jobs.items() if isinstance(jobs, dict) else ()):
        if wanted and str(key) not in wanted and str((job or {}).get("name") or "") not in wanted:
            continue
        strategy = (job or {}).get("strategy") if isinstance(job, dict) else {}
        matrix = strategy.get("matrix") if isinstance(strategy, dict) else {}
        if not isinstance(matrix, dict):
            continue
        axes = {str(axis): values for axis, values in matrix.items()
                if axis not in {"include", "exclude"}
                and isinstance(values, list) and values}
        product = math.prod(len(values) for values in axes.values()) if axes else 1
        include_rows = [row for row in matrix.get("include", []) if isinstance(row, dict)]
        standalone = (len(include_rows) if not axes else sum(
            any(axis in row and row[axis] not in values
                for axis, values in axes.items())
            for row in include_rows))
        excludes = [row for row in matrix.get("exclude", []) if isinstance(row, dict)]
        if axes and product <= 10_000:
            axis_names = list(axes)
            combinations = (
                dict(zip(axis_names, values))
                for values in itertools.product(*(axes[axis] for axis in axis_names)))
            base_legs = sum(
                not any(all(combo.get(str(key)) == value for key, value in row.items()
                            if str(key) in axes)
                        and any(str(key) in axes for key in row)
                        for row in excludes)
                for combo in combinations)
        else:
            base_legs = 0 if not axes and include_rows else product
        legs = max(legs, base_legs + standalone)
    return max(1, len(refs)) * legs


def _cache_guard_changed_files(
    client: GhClient, repo: str, candidates: list[dict[str, Any]],
    sampled_runs_by_wf: dict[str, list[dict[str, Any]]],
    changed: dict[int, list[str] | None],
) -> None:
    from github_bulk_reads import changed_files as bulk_changed_files

    workflows = {str(f.get("workflow_file") or "") for f in candidates}
    numbers = dict.fromkeys(number for workflow in sorted(workflows)
                            for run in sampled_runs_by_wf.get(workflow, [])
                            if isinstance(number := _run_pr_number(run), int))
    changed.update(bulk_changed_files(client, repo, [n for n in numbers if n not in changed]))
    for number in numbers:
        if number not in changed:
            changed[number] = _opt32_changed_files(client, repo, number)


def _cache_guard_check(status: str, detail: str, **data: Any) -> dict[str, Any]:
    return {"status": status, "detail": detail, **data}


def _apply_cache_sizing_guard(
    finding: dict[str, Any], *, usage_bytes: int | None,
    changed: dict[int, list[str] | None], sampled_runs: list[dict[str, Any]],
    wf_docs: dict[str, dict[str, Any]],
) -> None:
    old_guard = finding.get("cache_sizing_guard")
    if isinstance(old_guard, dict):
        old_checks = old_guard.get("checks") if isinstance(old_guard.get("checks"), dict) else {}
        old_details = "; ".join(
            str(value.get("detail") or "") for value in old_checks.values()
            if isinstance(value, dict) and value.get("status") != "passed"
        )
        if old_guard.get("status") == "passed":
            old_details = "all three cache sizing checks passed"
        old_suffix = f" Cache sizing guard: {old_details}."
        evidence = str(finding.get("evidence") or "")
        if old_details and evidence.endswith(old_suffix):
            finding["evidence"] = evidence[:-len(old_suffix)]
    real_edit_shas = {
        str(run.get("head_sha") or "")
        for run in sampled_runs
        for number in [_run_pr_number(run)]
        if isinstance(number, int) and bool(changed.get(number)) and run.get("head_sha")
    }
    values = _cache_guard_values(finding, real_edit_shas)
    sizes = [float(v["cache_size_gb"]) for v in values
             if isinstance(v.get("cache_size_gb"), (int, float)) and v["cache_size_gb"] >= 0]
    copies = _cache_copy_count(finding, sampled_runs, wf_docs)
    if usage_bytes is None:
        budget = _cache_guard_check("not_measured", "repository cache usage not measured")
    elif usage_bytes > _CACHE_DEFAULT_BUDGET_BYTES * _CACHE_LIMIT_UNKNOWN_ABOVE:
        budget = _cache_guard_check(
            "not_measured", "repository cache usage is far above 10 GB; limit unknown: not measured",
            usage_bytes=usage_bytes)
    elif usage_bytes >= _CACHE_DEFAULT_BUDGET_BYTES * _CACHE_BUDGET_FULL_FRACTION:
        budget = _cache_guard_check(
            "failed", "repository cache usage is at least 90% of the default 10 GB; "
            "new caches fail this guard even when an owner-raised limit may exist, "
            "because that admin-only limit is unreadable",
            usage_bytes=usage_bytes)
    elif not sizes:
        budget = _cache_guard_check("not_measured", "proposed cache size not measured")
    else:
        proposed = max(sizes) * copies * 1024 ** 3
        if usage_bytes + proposed > _CACHE_DEFAULT_BUDGET_BYTES:
            budget = _cache_guard_check(
                "failed", "the proposed copies would exceed the repository's cache budget",
                usage_bytes=usage_bytes, proposed_bytes=round(proposed), copies=copies)
        else:
            budget = _cache_guard_check(
                "passed", "cache fits beside measured repository usage",
                usage_bytes=usage_bytes, proposed_bytes=round(proposed), copies=copies)

    key_text, globs = _cache_key_text_and_globs(finding, wf_docs)
    numbers = list(dict.fromkeys(n for run in sampled_runs
                                 for n in [_run_pr_number(run)] if isinstance(n, int)))
    readable = bool(numbers) and all(changed.get(n) is not None for n in numbers)
    misses = [float(v["miss_pct"]) for v in values
              if isinstance(v.get("miss_pct"), (int, float))]
    if ("github.sha" in key_text or str((finding.get("cache_dist") or {}).get("fix_key"))
            in {"buildx-no-cache"}) and misses:
        miss_rate = statistics.mean(misses) / 100.0
        invalidation = _cache_guard_check(
            "failed" if miss_rate >= 0.5 else "passed",
            f"printed cache miss rate is {miss_rate:.0%} for a rolling or build-output cache",
            invalidation_rate=round(miss_rate, 4), sampled_runs=len(misses))
    elif not globs:
        invalidation = _cache_guard_check("not_measured", "cache key invalidation inputs not measured")
    elif not all(_opt32_glob_supported(glob) for glob in globs):
        invalidation = _cache_guard_check(
            "not_measured", "cache key invalidation glob syntax not measured")
    elif not readable:
        invalidation = _cache_guard_check("not_measured", "sampled PR changed files not measured")
    else:
        invalidated = sum(any(_opt32_glob_matches(path, glob)
                              for path in (changed.get(number) or []) for glob in globs)
                          for number in numbers)
        rate = invalidated / len(numbers)
        detail = f"cache key invalidated on {rate:.0%} of sampled PRs"
        invalidation = _cache_guard_check(
            "failed" if rate >= 0.5 else "passed", detail,
            invalidated_prs=invalidated, sampled_prs=len(numbers), invalidation_rate=round(rate, 4))

    restores = [float(v["restore_s"]) for v in values
                if isinstance(v.get("restore_s"), (int, float)) and v["restore_s"] >= 0]
    saves = [float(v["save_s"]) for v in values
             if isinstance(v.get("save_s"), (int, float)) and v["save_s"] >= 0]
    cd = finding.get("cache_dist") if isinstance(finding.get("cache_dist"), dict) else {}
    sizing = cd.get("sizing") if isinstance(cd.get("sizing"), dict) else {}
    miss_time = sizing.get("miss_time_s")
    hit_time = sizing.get("hit_time_s")
    saving = (max(0.0, float(miss_time) - float(hit_time))
              if isinstance(miss_time, (int, float))
              and isinstance(hit_time, (int, float)) else sizing.get("saving_s"))
    if not isinstance(saving, (int, float)):
        saving = finding.get("wall_clock_p50_s")
    if not misses or not restores or not saves or not isinstance(saving, (int, float)):
        economics = _cache_guard_check(
            "not_measured", "restore, save, hit-rate and avoided-work costs were not all measured")
    else:
        hit_rate = max(0.0, min(1.0, 1.0 - statistics.mean(misses) / 100.0))
        restore_s, save_s = statistics.median(restores), statistics.median(saves)
        unused_path = finding.get("cache_path_consumed") is False
        expected = (-restore_s - (1.0 - hit_rate) * save_s if unused_path
                    else hit_rate * float(saving) - restore_s
                    - (1.0 - hit_rate) * save_s)
        economics = _cache_guard_check(
            "passed" if expected > 0 else "failed",
            ("the job never reads the restored cache path, so restore and save are pure cost"
             if unused_path else "expected cache saving is positive" if expected > 0
             else "restore and save cost exceeds the expected saving"),
            hit_rate=round(hit_rate, 4), saving_s=round(float(saving), 2),
            restore_s=round(restore_s, 2), save_s=round(save_s, 2),
            expected_s=round(expected, 2), sampled_real_edits=len(real_edit_shas))

    checks = {"budget": budget, "invalidation": invalidation, "economics": economics}
    status = ("passed" if all(v["status"] == "passed" for v in checks.values())
              else "failed" if any(v["status"] == "failed" for v in checks.values())
              else "not_measured")
    finding["cache_sizing_guard"] = {"status": status, "checks": checks}
    details = "; ".join(v["detail"] for v in checks.values() if v["status"] != "passed")
    if status == "passed":
        details = "all three cache sizing checks passed"
    finding["evidence"] = (str(finding.get("evidence") or "").rstrip()
                           + f" Cache sizing guard: {details}.").strip()
    if status != "passed":
        finding["wall_clock_p50_s"] = None
        finding["runner_min_saving"] = None
        finding["tier"] = 2
        finding["realization"] = "none"
        prior_note = str(finding.get("size_note") or "").strip()
        guard_note = f"cache saving uncredited: {details}"
        finding["size_note"] = f"{prior_note}; {guard_note}" if prior_note else guard_note
        finding["runner_min_unsized_reason"] = (
            f"the cache sizing checks did not pass: {details}")


def _affected_job_p50(f: dict[str, Any], crit: dict[str, Any]) -> float:
    job_p50 = crit.get("job_p50") or {}
    return max((_resolve_job_p50(j, job_p50) for j in (f.get("affected_jobs") or [])),
               default=0.0)


def _ground_opt12_duplicate_test_work(
    findings: list[dict[str, Any]], push_lane: dict[str, Any],
) -> None:
    facts = [fact for fact in (push_lane.get("facts") or [])
             if isinstance(fact, dict) and fact.get("partial") is not True]
    pushes = int(push_lane.get("pushes_30d") or 0)
    for finding in findings:
        stamp = finding.get("opt12_duplicate_test_work")
        if not isinstance(stamp, dict):
            continue
        duplicate_wf = str(stamp.get("duplicate_workflow") or "")
        duplicate_job = str(stamp.get("duplicate_job") or "")
        duplicate_display = str(stamp.get("duplicate_job_display") or "")
        duplicate_aliases = {
            alias for alias in (
                duplicate_job, duplicate_display,
                _matrix_base_name(duplicate_job),
                _matrix_base_name(duplicate_display),
            ) if alias
        }
        existing_wf = str(stamp.get("existing_workflow") or "")
        rows: list[dict[str, Any]] = []
        for fact in facts:
            created = _parse_dt(str(fact.get("created_at") or ""))
            if created is None:
                continue
            jobs = [job for job in (fact.get("jobs") or []) if isinstance(job, dict)]
            duplicate = next((
                job for job in jobs
                if str(job.get("workflow_file") or "") == duplicate_wf
                and (str(job.get("name") or "") in duplicate_aliases
                     or _matrix_base_name(str(job.get("name") or ""))
                     in duplicate_aliases)
            ), None)
            producer_ends = [
                _parse_dt(str(job.get("completed_at") or ""))
                for job in jobs
                if str(job.get("workflow_file") or "") == existing_wf
            ]
            producer_ends = [end for end in producer_ends if end is not None]
            if duplicate is None or not producer_ends:
                continue
            duplicate_s = _duration_s(
                duplicate.get("started_at"), duplicate.get("completed_at"))
            if duplicate_s is None or duplicate_s <= 0:
                continue
            producer_s = max((end - created).total_seconds() for end in producer_ends)
            wall_s = (0.0 if stamp.get("same_workflow") is True
                      else max(0.0, duplicate_s - producer_s))
            rows.append({
                "sha": fact.get("sha"),
                "duplicate_s": round(duplicate_s, 3),
                "producer_completion_s": round(producer_s, 3),
                "workflow_run_wall_s": round(wall_s, 3),
            })
        if not rows:
            finding.update({
                "wall_clock_p50_s": 0.0,
                "runner_min_saving": None,
                "tier": 2,
                "realization": "none",
                "size_note": ("duplicate test work found, but matching push-lane job "
                              "timings were unavailable; measure the duplicate suite "
                              "before crediting time"),
                "runner_min_unsized_reason": (
                    "matching push-lane job timings were unavailable"),
                "sizing_basis": "measured",
            })
            continue
        duplicate_p50 = float(_stats.median(row["duplicate_s"] for row in rows))
        wall_p50 = float(_stats.median(row["workflow_run_wall_s"] for row in rows))
        runner_minutes = (round(math.ceil(duplicate_p50 / 60.0) * pushes, 1)
                          if pushes > 0 else None)
        stamp.update({
            "basis": "sampled_default_branch_push_jobs",
            "rows": rows,
            "duplicate_p50_s": round(duplicate_p50, 3),
            "workflow_run_wall_p50_s": round(wall_p50, 3),
            "pushes_30d": pushes,
            "runner_min_saving": runner_minutes,
        })
        finding.update({
            "wall_clock_p50_s": round(wall_p50, 1),
            "runner_min_saving": runner_minutes,
            "tier": 1 if wall_p50 > 0 else 2,
            "realization": "direct" if wall_p50 > 0 else "none",
            "size_note": ("measured duplicate test job; workflow_run wall credit is "
                          "max(0, duplicate duration - producer workflow completion); "
                          "same-workflow needs keeps wall credit at 0s; runner minutes "
                          "remove one billed suite run per push"),
            "sizing_basis": "measured",
        })


def _affected_jobs_p50_sum(f: dict[str, Any], crit: dict[str, Any]) -> float:
    job_p50 = crit.get("job_p50") or {}
    return sum(_resolve_job_p50(j, job_p50) for j in (f.get("affected_jobs") or []))


def _resolve_job_p50_strict(job_key: str, job_p50: dict[str, float]) -> float:
    if job_key in job_p50:
        return job_p50[job_key]
    prefix = job_key + " ("
    cands = [v for name, v in job_p50.items() if name.startswith(prefix)]
    return max(cands) if cands else 0.0


def _affected_job_p50_strict(f: dict[str, Any], crit: dict[str, Any]) -> float:
    job_p50 = crit.get("job_p50") or {}
    return max((_resolve_job_p50_strict(j, job_p50) for j in (f.get("affected_jobs") or [])),
               default=0.0)


def _demote_runner_min(f: dict[str, Any], note: str) -> None:
    rm = f.get("runner_min_saving")
    if isinstance(rm, (int, float)) and rm > 0:
        f["runner_min_unrealizable_s"] = rm
    f["runner_min_saving"] = None
    f["runner_min_unrealizable"] = True
    existing = f.get("runner_min_note") or ""
    f["runner_min_note"] = f"{existing}; {note}" if existing else note


_JOB_EXPANDING_EFFECT_PATTERNS = frozenset(("OPT24",))
def _unsized_runner_min(f: dict[str, Any], reason: str) -> None:
    if not f.get("runner_min_unsized_reason"):
        f["runner_min_unsized_reason"] = reason


_NO_MONTHLY_VOLUME_REASON = "the workflow's monthly run count was not measured"
_OPT16_TEST_BUILD_UNSIZED = (
    "static source proves the repeated build shape but no build duration or "
    "monthly execution count is measured")
_OPT21_NO_RUNNER_MIN_EFFECT = (
    "removing a `needs:` edge changes when the dependent job starts, not how long "
    "any job runs")


def _size_finding(f: dict[str, Any], crit: dict[str, Any],
                  monthly_volume: int | None) -> None:
    if f.get("opt2_setup_io_static") or f.get("setup_io_overlap"):
        reason = f.get("runner_min_unsized_reason") or "the proposed setup change has not been measured"
        f.update(wall_clock_p50_s=None, runner_min_saving=None, tier=2, realization="none",
                 sizing_basis="uncredited", wall_clock_unsized_reason=reason,
                 size_note=f"runner-minute effect: unsized ({reason})")
        _unsized_runner_min(f, reason)
        return
    if f.get("selection_sized_shards"):
        return  # A signed sample replay stays outside monthly or wall-clock credit.
    registered_sizer = _REGISTERED_SIZERS.get(f.get("pattern"))
    if registered_sizer is not None:
        registered_sizer(f, crit, monthly_volume)
        return
    if f.get("pattern") in _JOB_EXPANDING_EFFECT_PATTERNS:
        floor = f.get("runner_minute_setup_floor_s")
        if isinstance(floor, (int, float)) and floor > 0 and monthly_volume:
            f["runner_minute_effect"] = {
                "direction": "added_cost",
                "runner_min_per_month": round(float(floor) * monthly_volume / 60.0, 3),
                "runs_per_month": monthly_volume,
                "setup_floor_s": round(float(floor), 1),
                "assumed_shards": 2,
            }
        else:
            f["runner_minute_effect"] = {
                "direction": "unsized",
                "reason": "no measured repeated setup floor or monthly run volume",
                "assumed_shards": 2,
            }
    if f.get("mutable_shard_timings_static"):
        return  # Pinning a timing record does not establish a measured saving.
    if f.get("opt17_health_interval"):
        reason = "a shorter health interval was not benchmarked"
        f.update(wall_clock_p50_s=None, runner_min_saving=None, tier=2,
                 realization="none", size_note=f"runner-minute saving: unsized ({reason})")
        _unsized_runner_min(f, reason)
        return
    if f.get("positional_splitter_static"):
        f["wall_clock_p50_s"] = None
        f["runner_min_saving"] = None
        f["tier"] = 2
        f["realization"] = "none"
        f.setdefault(
            "size_note",
            "runner-minute saving: unsized (passing runs execute the same tests in "
            "the same shard jobs, so any saving comes from fewer shard timeouts and "
            "reruns, which no CI per-test timings measure yet); the wall-clock saving "
            "is unsized until CI per-test timings measure the imbalance",
        )
        f.setdefault(
            "runner_min_unsized_reason",
            "passing runs execute the same tests in the same shard jobs, so any "
            "saving comes from fewer shard timeouts and reruns, which no CI per-test "
            "timings measure yet",
        )
        return
    if f.get("source_test_build_repeat"):
        f["wall_clock_p50_s"] = None
        f["runner_min_saving"] = None
        f["tier"] = 2
        f["realization"] = "none"
        f.setdefault(
            "size_note",
            "runner-minute saving: unsized (static source proves the repeated "
            "build shape but no build duration or monthly execution count is measured)",
        )
        _unsized_runner_min(f, _OPT16_TEST_BUILD_UNSIZED)
        return
    if f.get("opt32_deploy_test_paths"):
        f["wall_clock_p50_s"] = 0.0
        f["runner_min_saving"] = None
        f["tier"] = 2
        f["realization"] = "none"
        f["size_note"] = (
            "runner-minute saving is not sized until test-only default-branch "
            "merge frequency and the deploy jobs' measured compute are available"
        )
        _unsized_runner_min(f, (
            "test-only default-branch merge frequency and the deploy jobs' "
            "measured compute were not available"))
        return
    if f.get("oversized_fixture_static"):
        f["wall_clock_p50_s"] = None
        f["runner_min_saving"] = None
        f["tier"] = 2
        f["realization"] = "none"
        f.setdefault(
            "size_note",
            "runner-minute saving: unsized (affected test duration and monthly "
            "run count were not measured)",
        )
        f.setdefault(
            "runner_min_unsized_reason",
            "affected test duration and monthly run count were not measured",
        )
        return
    if f.get("bun_install_cache_missing"):
        f["wall_clock_p50_s"] = None
        f["runner_min_saving"] = None
        f["tier"] = 2
        f["realization"] = "none"
        reason = "the proposed cache's hit rate and warm Bun install time have not been measured"
        f["size_note"] = f"runner-minute saving: unsized ({reason})"
        _unsized_runner_min(f, reason)
        return
    cache_confirmation = f.get("cache_log_confirmation")
    confirmed_miss_majority = (
        isinstance(cache_confirmation, dict)
        and int(cache_confirmation.get("misses") or 0)
        > int(cache_confirmation.get("hits") or 0)
    )
    if f.get("static_cache_lint") and not confirmed_miss_majority:
        f["wall_clock_p50_s"] = None
        f["runner_min_saving"] = None
        f["tier"] = 2
        f["realization"] = "none"
        f["size_note"] = ("workflow configuration proves the cache shape needs review; "
                          "credit no saving until this job's logs measure a miss and "
                          "the restore/build cost")
        _unsized_runner_min(f, (
            "this job's logs have not measured a cache miss or the restore/build "
            "cost"))
        return
    if f.get("sizing_basis") == "measured" and (
            "wall_clock_p50_s" in f or "runner_min_saving" in f):
        wc = f.get("wall_clock_p50_s")
        f.setdefault("tier", 1 if isinstance(wc, (int, float)) and wc > 0 else 2)
        f.setdefault("realization", "direct" if isinstance(wc, (int, float)) and wc > 0 else "none")
        f.setdefault("size_note", "")
        if not isinstance(f.get("runner_min_saving"), (int, float)):
            _unsized_runner_min(f, "the measuring detector produced no monthly "
                                   "runner-minute figure")
        return
    pat = f.get("pattern", "")
    cfg = _SIZING.get(pat)
    if cfg is None:
        f["wall_clock_p50_s"] = None
        f["runner_min_saving"] = None
        f["tier"] = 2
        f["realization"] = "none"
        f["size_note"] = "no sizing model wired for this pattern yet"
        _unsized_runner_min(f, "no sizing model is wired for this pattern yet")
        return

    long_pole = crit.get("long_pole_p50", 0.0)
    floor = crit.get("floor_p50", 0.0)
    model = cfg["model"]

    if isinstance(f.get("opt16_analysis_repeat"), dict):
        f["wall_clock_p50_s"] = None
        f["runner_min_saving"] = None
        f["tier"] = 2
        f["realization"] = "none"
        f["size_note"] = (
            "runner-minute saving: unsized (the combined run still performs the "
            "analysis once; time the separate runs and the combined run on the "
            "same commit before crediting minutes)")
        _unsized_runner_min(f, (
            "the combined run still performs the analysis once, and the separate "
            "and combined runs were not timed on the same commit"))
        return

    if _opt9_is_build_state(f):
        f["wall_clock_p50_s"] = None
        f["runner_min_saving"] = None
        f["tier"] = 2
        f["realization"] = "none"
        f["opt9_measure_before_after"] = True
        f["size_note"] = (
            "build-state and generated-output cache costs vary with restore, "
            "validation, and save overhead — measure before and after on the "
            "same workload before crediting seconds"
        )
        _unsized_runner_min(f, (
            "the cache's restore, validation and save overhead were not measured "
            "before and after on the same workload"))
        return

    if pat in _SERIAL_GATE_PATTERNS:
        model = "wall-clock-negative"

    if model == "direct":
        s = cfg.get("default_s", 0.0)
        rm = round(s * (monthly_volume or 0) / 60.0, 1) if monthly_volume else None
        own = _affected_job_p50(f, crit)
        affected = bool(f.get("affected_jobs"))
        if not long_pole:
            wc = 0.0
            note = ("no run timing sampled — can't measure the critical path; "
                    "runner-minute (bill) only, wall-clock unproven")
        elif own <= 0 and affected:
            wc = 0.0
            note = ("affected job's duration couldn't be resolved from sampled runs — "
                    "runner-minute (bill) only, wall-clock unproven")
        elif own > 0 and own <= floor:
            wc = 0.0
            note = ("affected job finishes below the cluster floor — "
                    "runner-minute (bill) only, no wall-clock")
        else:
            wc = min(s, max(long_pole - floor, 0.0))
            note = ""
        f["wall_clock_p50_s"] = round(wc, 1)
        f["runner_min_saving"] = rm
        f["tier"] = 1 if wc > 0 else 2
        f["realization"] = "direct" if wc > 0 else "none"
        f["size_note"] = note
        if rm is None:
            _unsized_runner_min(f, _NO_MONTHLY_VOLUME_REASON)

    elif model == "parallel-rebalance":
        own = _affected_job_p50(f, crit)
        affected = bool(f.get("affected_jobs"))
        if long_pole and own <= 0 and affected:
            wc = 0.0
            f["size_note"] = ("affected job's duration couldn't be resolved from "
                              "sampled runs — wall-clock unproven")
        elif long_pole and own > 0 and own <= floor:
            wc = 0.0
            f["size_note"] = ("affected job finishes at/below the cluster floor — not "
                              "the long pole; rebalancing it saves no wall-clock")
        else:
            base_p50 = own if own > 0 else long_pole  # no timing at all → nominal pole
            s = base_p50 / 2.0
            wc = min(s, max(long_pole - floor, 0.0))
            f["size_note"] = "parallelizes / rebalances the long pole"
        f["wall_clock_p50_s"] = round(wc, 1)
        f["runner_min_saving"] = 0.0
        f["tier"] = 1 if wc > 0 else 2
        f["realization"] = "direct" if wc > 0 else "none"

    elif model == "runner-min-only":
        measurement = f.get("path_filter_measurement") if pat == "OPT32" else None
        measurement_unavailable = (
            isinstance(measurement, dict)
            and measurement.get("status") == "unmeasured")
        rate = (measurement.get("hit_rate", 0.0)
                if isinstance(measurement, dict) else cfg.get("hit_rate", 0.0))
        cost_basis = cfg.get("cost_basis")
        if cfg.get("scope") == "job":
            per_run_s = _affected_job_p50(f, crit)
            unresolved = per_run_s <= 0 and bool(monthly_volume)
        elif cost_basis == "affected_jobs":
            per_run_s = _affected_jobs_p50_sum(f, crit)
            unresolved = (per_run_s <= 0 and bool(f.get("affected_jobs"))
                          and bool(monthly_volume))
        else:
            per_run_s = long_pole or 0.0
            unresolved = False
        f["wall_clock_p50_s"] = 0.0
        f["tier"] = 2
        f["realization"] = "none"
        if measurement_unavailable:
            reason = str(measurement.get("reason") or "unknown reason")
            f["runner_min_saving"] = None
            f["size_note"] = (
                "runner-minute (bill) only - hit rate not measured "
                f"({reason})")
            _unsized_runner_min(f, f"the path-filter hit rate was not measured ({reason})")
        elif unresolved and cost_basis == "affected_jobs":
            f["runner_min_saving"] = None
            f["size_note"] = ("whole-run cancel runner-minutes not sized — none of "
                              "the affected jobs' durations could be resolved from "
                              "sampled run timings; saving ≈ the affected jobs' own "
                              "minutes × superseded-run rate × volume")
            _unsized_runner_min(f, (
                "none of the affected jobs' durations could be resolved from "
                "sampled run timings"))
        elif unresolved:
            f["runner_min_saving"] = None
            f["size_note"] = ("per-job runner-minutes not sized — this finding "
                              "skips a single job, but that job's duration "
                              "couldn't be resolved from sampled run timings "
                              "(reusable-workflow caller or name-overridden job); "
                              "saving ≈ the job's own minutes × skip-rate × volume")
            _unsized_runner_min(f, (
                "the skipped job's duration could not be resolved from sampled "
                "run timings"))
        else:
            f["runner_min_saving"] = (
                round(rate * per_run_s * (monthly_volume or 0) / 60.0, 1)
                if monthly_volume else 0.0 if not rate else None)
            if f["runner_min_saving"] is None:
                _unsized_runner_min(f, _NO_MONTHLY_VOLUME_REASON)
            if cost_basis == "affected_jobs":
                rate_label = cfg.get("cost_basis_rate_label", "the superseded-run rate")
                f["size_note"] = (
                    "runner-minute (bill) only — at most the affected jobs' own "
                    f"compute × {rate_label}; re-grounded in the cost "
                    "spine's MEASURED billable compute when a spine is built")
            elif pat == "OPT32" and isinstance(measurement, dict):
                skipped = int(measurement.get("would_skip_prs") or 0)
                sampled = int(measurement.get("sampled_prs") or 0)
                f["size_note"] = (
                    "runner-minute (bill) only — modeled upper bound from the "
                    f"measured path-filter hit rate: {skipped} of {sampled} sampled PRs "
                    "would skip × the workflow's measured per-run job cost × monthly volume")
            else:
                f["size_note"] = cfg.get(
                    "note", "below the cluster floor — runner-minute (bill) only, no wall-clock")

    elif model == "wall-clock-negative":
        s = cfg.get("default_s", 0.0)
        rm = round(s * (monthly_volume or 0) / 60.0, 1) if (monthly_volume and s) else None
        f["wall_clock_p50_s"] = 0.0
        f["runner_min_saving"] = rm
        f["tier"] = 2
        f["realization"] = "none"
        f["wall_clock_negative"] = True
        f["size_note"] = ("serial-gate fix is wall-clock-NEGATIVE (build-once + "
                          "fan-out adds a serial gate) — prefer warming the cache "
                          "so each parallel copy stays cheap; runner-minute "
                          "(bill) saving only")
        if rm is None:
            _unsized_runner_min(f, _NO_MONTHLY_VOLUME_REASON if s else (
                "no per-run saving is modeled for this pattern"))

    elif model == "measured":
        f.setdefault("wall_clock_p50_s", None)
        f.setdefault("runner_min_saving", None)
        f.setdefault("tier", 2)
        f.setdefault("realization", "tail")
        f.setdefault("size_note", "")

    if pat in _EPHEMERAL_CACHE_SUSPECT:
        existing = f.get("size_note") or ""
        f["size_note"] = f"{existing}; {_EPHEMERAL_CAVEAT}" if existing else _EPHEMERAL_CAVEAT
        _demote_runner_min(f, _EPHEMERAL_RUNNER_MIN_CAVEAT)
        _unsized_runner_min(f, (
            "the cache writes to a working-dir path the next ephemeral runner "
            "discards, and no warm-versus-cold delta was measured"))
    if pat in _WALL_CLOCK_ONLY_NO_RUNNER_MIN:
        _demote_runner_min(f, (
            "removing a `needs:` edge changes WHEN a job starts (queue wait), "
            "not how long it runs — compute is unchanged, so there is no "
            "runner-minute saving (the wall-clock/queue effect is sized separately)"))
    if pat in _RUNNER_MIN_UPPER_BOUND:
        _demote_runner_min(f, (
            "gross upper bound — assumes every irrelevant run runs the full job "
            "and a `paths:` filter skips it; realizable only where the workflow's "
            "jobs don't ALREADY self-skip (via `if:` guards or an internal "
            "change-gate) and the trigger can be narrowed safely — verify per "
            "workflow before crediting"))
        measurement = f.get("path_filter_measurement")
        if (isinstance(measurement, dict) and measurement.get("status") != "unmeasured"
                and int(measurement.get("sampled_prs") or 0) > 0
                and int(measurement.get("would_skip_prs") or 0) == 0):
            f["runner_min_no_effect_reason"] = (
                f"none of the {int(measurement['sampled_prs'])} sampled PRs would "
                "skip under the path filter")
        else:
            _unsized_runner_min(f, (
                "the modeled figure is a gross upper bound, realizable only where "
                "the workflow's jobs do not already self-skip"))


def _cap_opt19_wall_clock(f: dict[str, Any], global_long_pole_p50: float) -> None:
    if f.get("pattern") != "OPT19":
        return
    wc = f.get("wall_clock_p50_s")
    if not wc or not global_long_pole_p50 or wc <= global_long_pole_p50:
        return
    f["wall_clock_uncapped_p50_s"] = wc
    f["wall_clock_p50_s"] = round(global_long_pole_p50, 1)
    prev = f.get("size_note") or ""
    note = (f"sleep total capped to the repo's longest measured job "
            f"({global_long_pole_p50:.0f}s) — can't save more wall-clock than the "
            f"slowest run takes")
    f["size_note"] = f"{prev}; {note}" if prev else note




def _derive_repo_visibility(repo_info: dict[str, Any] | None) -> str | None:
    info = repo_info or {}
    vis = info.get("visibility")
    if vis:
        return vis
    priv = info.get("private")
    if priv is not None:
        return "private" if priv else "public"
    return None


def _sizing_basis(pat: str) -> str | None:
    cfg = _SIZING.get(pat)
    if cfg is None:
        return None
    return "measured" if cfg.get("model") == "measured" else "modeled"


def _resolve_job_runner(job_key: str, job_runner: dict[str, str],
                        job_p50: dict[str, float]) -> str:
    if job_key in job_runner:
        return job_runner[job_key]
    prefix = job_key + " ("
    legs = [name for name in job_runner if name.startswith(prefix)]
    if not legs:
        return ""
    best = min(legs, key=lambda n: (-(job_p50.get(n) or 0.0), n))
    return job_runner[best]


def _stamp_sizing_basis(f: dict[str, Any]) -> None:
    if (f.get("sizing_basis") in {"measured", "modeled"}
            or f.get("opt17_health_interval") or f.get("opt2_setup_io_static")):
        return
    basis = _sizing_basis(f.get("pattern", ""))
    if basis is not None:
        f["sizing_basis"] = basis


def _stamp_tier2_neutrality(f: dict[str, Any], crit: dict[str, Any]) -> None:
    if isinstance(f.get("tier2_neutrality"), dict):
        return                      # detector-issued certificate; do not downgrade
    wc = f.get("wall_clock_p50_s")
    if wc not in (0, 0.0):
        return                      # positive lever, or UNKNOWN (None) — not certifiable
    if f.get("wall_clock_negative"):
        return                      # serial-gate fix ADDS merge wait — never neutral
    rm = f.get("runner_min_saving")
    if not isinstance(rm, (int, float)) or rm <= 0:
        return                      # no credited bill saving to certify
    if (_SIZING.get(f.get("pattern", "")) or {}).get("model") != "runner-min-only":
        return
    floor = crit.get("floor_p50") or 0.0
    own = _affected_job_p50_strict(f, crit)
    if not (floor > 0 and own > 0 and own < floor):
        return
    margin = round(floor - own, 1)
    if margin <= 0:                 # float-precision guard: margin must be strictly positive
        return
    f["tier2_neutrality"] = {
        "proof": "below_cluster_floor",
        "margin_s": margin,
        "ref": "per_workflow_timing[wf]: floor_p50 - affected_job_p50 (exact/matrix match)",
    }


def _tier2_sample_run_ids(f: dict[str, Any]) -> list[str]:
    pat = str(f.get("pattern") or "")
    if pat in {"OPT36", "OPT46"}:
        raw = f.get("tier2_sample_run_ids")
    else:
        return []
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _finite_float(v: object) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        out = float(v)
    else:
        try:
            out = float(str(v))
        except (TypeError, ValueError):
            return None
    return out if math.isfinite(out) else None


def _tier2_opt57_overlap_samples(f: dict[str, Any]) -> list[tuple[str, str, float]]:
    if str(f.get("pattern") or "") != "OPT57":
        return []
    burn = f.get("timeout_default_burn")
    if not isinstance(burn, dict):
        return []
    scale = _finite_float(burn.get("scale"))
    if scale is None or scale <= 0:
        return []
    job_key = str(burn.get("job_key") or "").strip()
    if not job_key:
        return []
    out: list[tuple[str, str, float]] = []
    samples = burn.get("samples")
    if not isinstance(samples, list):
        return []
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        rid = str(sample.get("run_id") or "").strip()
        waste_s = _finite_float(sample.get("waste_s"))
        if not rid or waste_s is None or waste_s <= 0:
            continue
        out.append((rid, f"OPT57:{rid}:{job_key}", (waste_s / 60.0) * scale))
    return out


def _tier2_runner_min_value(f: dict[str, Any]) -> float:
    v = f.get("runner_min_saving")
    if isinstance(v, (int, float)):
        return float(v)
    return 0.0


def _reconcile_tier2_overlap(findings: list[dict[str, Any]]) -> None:
    eligible = [f for f in findings
                if f.get("sizing_basis") == "measured" and f.get("tier2_neutrality")]
    if len(eligible) < 2:
        return                      # nothing can overlap yet
    ordered = sorted(
        eligible,
        key=lambda f: (-_tier2_runner_min_value(f),
                       str(f.get("pattern") or ""),
                       str(f.get("workflow_file") or "")),
    )
    used_run_ids: set[str] = set()
    used_job_keys: set[str] = set()
    used_job_minutes_by_run: dict[str, float] = {}
    for f in ordered:
        ids = _tier2_sample_run_ids(f)
        opt57_samples = _tier2_opt57_overlap_samples(f)
        rm = _tier2_runner_min_value(f)
        if (not ids and not opt57_samples) or rm <= 0:
            continue
        displaced_raw = 0.0
        overlap_count = 0
        if ids:
            per_sample = rm / len(ids)
            for rid in ids:
                job_overlap = used_job_minutes_by_run.get(rid, 0.0)
                if rid in used_run_ids:
                    displaced_raw += per_sample
                    overlap_count += 1
                elif job_overlap > 0:
                    displaced_raw += min(per_sample, job_overlap)
                    overlap_count += 1
        else:
            for rid, job_key, scaled_min in opt57_samples:
                if rid in used_run_ids or job_key in used_job_keys:
                    displaced_raw += scaled_min
                    overlap_count += 1
        if displaced_raw > 0:
            displaced = round(min(rm, displaced_raw), 1)
            kept = round(max(0.0, rm - displaced), 1)
            f["runner_min_saving"] = kept
            f["runner_min_overlap_s"] = round(
                float(f.get("runner_min_overlap_s") or 0.0) + displaced, 1)
            unit = "sampled run id(s)" if ids else "timeout sample(s)"
            f["tier2_overlap_note"] = (
                f"{overlap_count} {unit} already credited by a higher-ranked "
                "Tier-2 finding; displaced before section totals.")
        used_run_ids.update(ids)
        for rid, job_key, scaled_min in opt57_samples:
            used_job_keys.add(job_key)
            used_job_minutes_by_run[rid] = used_job_minutes_by_run.get(rid, 0.0) + scaled_min


def _whole_run_cancel_base_key(name: str) -> str:
    base = re.sub(r"\s*\([^()]*\)\s*$", "", str(name or "")).strip()
    return re.sub(r"[`*]", "", base).strip().lower()


_UNSET: Any = object()


def _spine_binds(spine: dict[str, Any] | None) -> bool:
    return (isinstance(spine, dict) and spine.get("render_ready") is True
            and isinstance(spine.get("rows"), list) and len(spine.get("rows")) > 0)


def _reground_whole_run_cancel_saving(
        findings: list[dict[str, Any]], spine: dict[str, Any] | None,
        index: "tuple[dict[tuple[str, str], float], dict[str, list[float]]] | None"
        = _UNSET) -> None:
    if index is _UNSET:
        index = _measured_billable_index(spine)
    if index is None:
        return
    by_wf_job, by_job = index
    all_index = _measured_billable_index(spine, all_runs=True)

    for f in findings:
        cfg = _SIZING.get(str(f.get("pattern") or "")) or {}
        if cfg.get("model") != "runner-min-only" or cfg.get("cost_basis") != "affected_jobs":
            continue
        saving = f.get("runner_min_saving")
        if not isinstance(saving, (int, float)) or isinstance(saving, bool) or saving <= 0:
            continue
        jobs = [str(j) for j in (f.get("affected_jobs") or []) if str(j).strip()]
        if not jobs:
            continue
        wf = str(f.get("workflow_file") or "")
        measured, matched, distinct = _measured_billable_for_jobs(wf, jobs, by_wf_job, by_job)
        if matched > 0 and measured <= 0 and _all_runs_excluded(
                wf, jobs, all_index, measured):
            _mark_all_runs_excluded(f)
            continue
        if matched == 0 or measured <= 0:
            f["runner_min_saving"] = None
            f["runner_min_basis"] = "unmeasured_no_spine_match"
            f["size_note"] = ("runner-minutes not sized — no affected job resolved "
                              "to a cost-spine row with measured billable compute, "
                              "so there is no measured basis to bound the saving")
            f["runner_min_unsized_reason"] = _NO_SPINE_MATCH_REASON
            continue
        rate = cfg.get("hit_rate", 0.0)
        f["runner_min_saving"] = round(rate * measured, 1)
        f["runner_min_basis"] = "measured_spine_billable"
        coverage = "" if matched == distinct else f" ({matched}/{distinct} affected jobs measured)"
        label = cfg.get("cost_basis_label", "the share reclaimed by cancelling superseded runs")
        f["size_note"] = (
            f"runner-minute (bill) only — at most ~{rate:.0%} of the affected jobs' "
            f"MEASURED monthly billable compute of completed job runs "
            f"({round(measured, 1):g} min/mo from the cost spine){coverage}, {label}")


def _all_runs_excluded(wf: str, jobs: "list[str]", all_index: Any,
                       completed: float, job_graph: Any = None) -> bool:
    if completed > 0 or all_index is None:
        return False
    a_wf_job, a_job = all_index
    every, matched, _distinct = _measured_billable_for_jobs(
        wf, jobs, a_wf_job, a_job, job_graph=job_graph)
    return matched > 0 and every > 0


_NO_SPINE_MATCH_REASON = (
    "no affected job resolved to a cost-spine row with measured billable compute")


def _mark_all_runs_excluded(f: dict[str, Any]) -> None:
    f["runner_min_saving"] = None
    f["runner_min_basis"] = "not_spine_derivable"
    f["runner_min_door_note"] = _ALL_RUNS_EXCLUDED_NOTE
    f["size_note"] = (
        (str(f.get("size_note") or "") + "; " if f.get("size_note") else "")
        + "runner-minutes not sized — " + _ALL_RUNS_EXCLUDED_NOTE)
    f["runner_min_unsized_reason"] = _ALL_RUNS_EXCLUDED_NOTE


