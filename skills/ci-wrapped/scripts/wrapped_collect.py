"""Collect one account's CI year inside a small REST budget.

Phases, in priority order (a short budget loses the later ones first):

  1. card counts   per repo: total runs in the window. A capped repo is counted
                   month by month, and a capped month is estimated from narrow
                   windows counted under the cap (`wc.estimate_range`). An exact
                   repo then gets failed, scheduled, pull-request, dependabot,
                   succeeded, cancelled and renovate counts, busiest repo first;
                   a busier repo's shares come from its sampled listings
  2. PRs           merged PRs (search) and the account's avatar (one call)
  3. samples       runs' jobs, spread across repos (in proportion to their run
                   counts) and across months; one listing call per repo-month
                   supplies the candidates and that month's count. Where GitHub
                   answers GraphQL, the jobs are read 100 runs a request off the
                   runs' check suites (GraphQL points, no budget call), up to
                   1,000 runs, with one REST jobs read per workflow for its runner
                   labels; else one REST call a run, up to 250 runs
  4. extras        the remaining repo-months, for the month strip
  5. week          about 28 days, the same number of each weekday, counted
                   exactly in three local windows (the weekday, night and weekend)
  6. busiest day   the busiest month counted day by day when that is cheap;
                   else every day of the busiest months read in one short
                   window and the top days counted exactly, a day past the
                   count cap in windows; the calls for 5 and 6 (and the
                   top workflow's leading count) are held back from the samples

PR open-to-merge times and sizes are read with GraphQL only (`pr_stats`, up to
PR_STATS_REQUESTS requests, retries included); without GraphQL, or once GitHub refuses it, they
are left out.

With sling installed and able to read the organization (`wrapped_sling`), a
phase 0 reads sling's per repo-month runs, jobs and minutes first. A repo whose
sling run count for one recent month agrees with GitHub's (`sling_phase`) takes
its runs from sling for the months sling covers whole, and spends no GitHub
calls counting them; every figure records its source.

Everything is written to a ledger (a JSON dict). The renderer draws from the
ledger only, so every figure on the page can be traced to a reading here.
"""
from __future__ import annotations

import calendar
import heapq
import random
import re
from itertools import zip_longest
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Optional
from urllib.parse import quote

import wrapped_counts as wc
import wrapped_estimate as we
import wrapped_gh as wg
import wrapped_sling as ws
import wrapped_vendor_billing as wr_billing

FILTERS = [  # (key, query) in card priority order
    ("failed", "status=failure"),
    ("scheduled", "event=schedule"),
    ("pull_request", "event=pull_request"),
    ("dependabot", "actor=" + quote("dependabot[bot]")),
    ("succeeded", "status=success"),
    ("cancelled", "status=cancelled"),
    ("renovate", "actor=" + quote("renovate[bot]")),
]
SAMPLE_TARGET = 250
# Reading jobs through GraphQL: a run's check suite holds its jobs as check runs, so
# GQL_BATCH runs' jobs come back in one request (about one point of GraphQL's own
# hourly allowance) and the REST budget a jobs read cost goes to listing more of each
# month instead. Check runs carry no runner labels: one REST jobs read per workflow
# supplies them (GQL_LABEL_RESERVE is what the plan holds back for those per repo).
GQL_SAMPLE_TARGET = 1000
GQL_SAMPLE_STRETCHES = 8
GQL_BATCH = 100
GQL_PAGES = 10             # check-run pages read per suite (100 each), as the REST read reads 10 pages
GQL_MIN_POINTS = 200       # GraphQL reads stop when fewer points than this are left this hour
GQL_LABEL_RESERVE = 12
_CHECK_RUNS = ("checkRuns(first: 100{after}, filterBy: {{checkType: ALL}}) {{ totalCount "
               "pageInfo {{ hasNextPage endCursor }} nodes {{ name status conclusion startedAt completedAt }} }}")
GQL_PROBE = "query { rateLimit { cost remaining } }"
GQL_SUITES = ("query($ids: [ID!]!) { rateLimit { cost remaining } nodes(ids: $ids) { id ... on CheckSuite { "
              + _CHECK_RUNS.format(after="") + " } } }")
GQL_SUITE_PAGE = ("query($id: ID!, $after: String!) { rateLimit { cost remaining } node(id: $id) { id "
                  "... on CheckSuite { " + _CHECK_RUNS.format(after=", after: $after") + " } } }")
PR_RESERVE = 34           # 12 monthly merged-PR + 12 opened-PR searches + 10 agent-signal searches (REST; GraphQL: 1)
REPOS_PER_SEARCH = 20     # repo: qualifiers per search query (they OR together)
# Agent signals, each confirmed on real merged PRs (2026-12-15): the GitHub App
# logins coding agents open PRs as, and the footer Claude Code writes into a PR
# body ("\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)", or the
# older claude.ai/code link). GitHub search drops the emoji and the link when it
# matches a phrase (checked 2026-12-15: adding any part of the link to the phrase
# matches none of the PRs that carry the footer), so the search is the footer's
# words, and a PR body that quotes them in prose also counts. Codex, and Cursor and
# Copilot when they open PRs under the person's account, name their branches with a
# fixed prefix (`codex/`, `cursor/`, `copilot/`), the signal PR Arena counts them by;
# a person who names a branch that way by hand is counted as the agent. The searches
# are disjoint (each branch search excludes the app authors, the footer search
# excludes the app authors and the branch prefixes), so their counts add.
AGENT_APPS = ("copilot-swe-agent", "devin-ai-integration", "cursor", "claude", "google-labs-jules", "codegen-sh")
AGENT_BODY = "Generated with Claude Code"
AGENT_BRANCHES = ("codex/", "cursor/", "copilot/")
AGENT_NAMES = {"copilot-swe-agent": "GitHub Copilot", "devin-ai-integration": "Devin", "cursor": "Cursor",
               "codex/": "Codex", "cursor/": "Cursor", "copilot/": "GitHub Copilot", "claude": "Claude Code", "google-labs-jules": "Jules", "codegen-sh": "Codegen",
               "body": "Claude Code"}  # the GitHub App and the CLI's PR footer are both Claude Code
MONTH_READS = 3            # a capped month's own read and its two halves, before any window
SAMPLE_SHARE = 0.4         # of the allocation, held back from the card phase
PAGE = 100                 # runs per listing page
SAMPLE_STRETCHES = 4       # pages listed per sampled month, evenly spaced across it
RATE_MIN_S = 60            # a stretch shorter than this is read as this long
WORKERS = 8
STALE_DAYS = 60            # an owner's repos with no push this long before the window are not ranked
RANK_SPAN = timedelta(days=30)  # repos are ranked by runs in the window's last 30 days
RANK_READS = 3             # the 30-day read, then the last day, then the last hour while capped
RANK_MAX = 100             # the most recently pushed repos read when ranking
TOP_WORKFLOW_CANDIDATES = 3  # workflows counted exactly before the busiest is named
# The busiest day and the week: days counted exactly. HOLD_SHARE of what is left
# when the samples start (at most TOP_DIP + WEEK_CALLS + DAY_CALLS) is held back
# from them, so the whole run stays inside its budget on every path: TOP_DIP for
# the top workflow's leading count, WEEK_CALLS for the week, DAY_CALLS for the day.
DAY_CALLS = 50
WEEK_CALLS = 70
TOP_DIP = 15
HOLD_SHARE = 0.45
# The week: WEEK_ROUNDS days of each weekday, each drawn at random from its own
# stretch of the window (so the days spread across the year), counted exactly in
# three local windows (00-06, 06-22, 22-24) for the night share. Whole rounds only
# (one day of every weekday); under WEEK_MIN_ROUNDS, no weekday, night or weekend.
WEEK_ROUNDS = 4
WEEK_MIN_ROUNDS = 2
WEEK_WINDOWS = ((0, 6), (6, 22), (22, 24))
WEEK_BUSY_WINDOWS = ((0, 24),)  # a busy account's days, read whole: no night share to split for
WEEK_BUSY_FILL = 0.8  # a whole day is read in windows of about this share of the cap at its month's average
DAY_FILL = 0.6             # a day is read in windows sized to hold about this share of the cap
# The busiest day, weeks first, no sampled run used (so two seeds name the same day).
# Every local week (Monday to Sunday, local midnights in UTC, DST days 23h or 25h) of
# the window is counted in one call. With every week under the cap, a branch and
# bound finds the day: the largest exact interval is popped and split at a day
# boundary, one call a split (an exact parent's right half is the parent less its
# left), until the largest is a single day, which no other day can beat
# (`weeks_exact`). With weeks past the cap (a big repo), each such week is ranked by
# one probe of the same hours (WEEK_PROBE_FILL of the cap at its month's rate,
# centred on Thursday noon local; at the cap, read again at half width), GitHub's
# commit activity adds its DAY_HINTS busiest days (one call), and those days and
# the days of the top DAY_TOP_WEEKS weeks are counted exactly while the calls last. The
# phase is the run's last and takes every call left; the samples hold back at least its plan
# (`_day_plan`, DAY_HOLD_SHARE of the budget at most, one week's days at least).
#
# A repo with weeks past the cap is too big to count every week, so its days are ranked
# by workflow run numbers instead (`peak_by_counters`): each workflow numbers its runs,
# so the newest run number per workflow in one page of runs listed just before a local
# midnight is a snapshot, and the positive differences between two snapshots, summed
# over the workflows in both, stand in for the runs created between them, with no cap.
# The snapshots follow a fixed schedule (`staged_peak`): every month cut in twelve,
# every third cut read first; blocks scored against their month's median rate; the top
# PEAK_REFINE blocks read at every cut; then single days, PEAK_DISCOVERY snapshots in
# all. The top day is then counted exactly. The proxy only ranks: it is never shown,
# and a day whose exact count did not complete is not shown either. Tuned on one big
# repo's year (it found that year's 18,120-run day in 80 calls); on a synthetic year
# it missed 5 of 365 spike days with every run visible to the counters, and 157 of 365
# when a quarter of the spike was not (runs of workflows absent from a snapshot).
PEAK_DISCOVERY = 68
PEAK_REFINE = 4
# Wider rankings tried in turn, as (blocks refined, snapshots), while calls are left once
# every day of the last ranking is counted exactly. The run's cap is unchanged: only calls
# the run would otherwise leave unspent go here (on a 500-call run, mastra's year had 21
# left; better-auth's 165). Each one re-reads no snapshot (`_snapshot` keeps them).
PEAK_WIDEN = ((8, 150), (12, 300), (16, 400))
PEAK_SNAPSHOT_S = 3 * 3600   # hours before a snapshot's midnight that, all in zero months, need no call
SNAPSHOT_REACH_DAYS = 400    # a snapshot lists the newest runs this far back from its midnight
PEAK_VERIFY = 12             # calls planned for the exact count of the top day
# A capped repo's months from run-number counters (`_months_by_counters`): one snapshot at
# each UTC month boundary (shared with the busiest day's in a UTC run), a month's runs the rise of
# each workflow's run number across it. A workflow a snapshot page missed is looked up at
# that boundary (one call) for the busiest first, MONTH_FILL_CALLS a repo at most, else
# interpolated; a month the counters put under MONTH_EXACT_FILL of the cap is counted exactly.
MONTH_FILL_CALLS = 26
MONTH_NEW_READS = 6  # reads a workflow's runs in its first month may take (split under the cap)
COUNTER_MIN_MONTH = 0.5  # the counters only for a repo averaging this share of the cap a month or more
MONTH_EXACT_FILL = 0.8
MONTH_EXACT_MAX = 1.6  # under this many caps by the counters, a month's two halves are read for an exact count
DAY_TOP_WEEKS = 3
DAY_HINTS = 3
DAY_SPLITS = 20            # splits the branch and bound is planned for
DAY_SPAN_WEEKS = (4, 2, 1)  # weeks a ranked span may group, the most first
WEEK_SPLIT_READS = 7       # reads a week at the cap may take to be counted exactly (a one-day spike)
WEEK_PROBE_FILL = 0.5
DAY_HOLD_SHARE = 0.4
# PR open-to-merge and size: GraphQL search pages of merged PRs, every month of the
# window (so the median is not only the last month), PR_PAGE a month read PR_PART at a
# time: GitHub's search over PRs' sizes times out now and then, more often the more it
# is asked at once, and a request that fails is asked again (PR_TRIES in all). The
# PRs read are the same whichever requests failed on the way.
PR_STATS_REQUESTS = 60     # requests at most, retries included
PR_PAGE = 100
PR_PART = 50
PR_TRIES = 3
PR_STATS_FAILS = 6         # failed requests in all before the PR reads stop
# Whether CI was the last thing a merge waited on: BLOCKER_PRS merged PRs of the window,
# the most recently updated first (search cannot sort by merge time), BLOCKER_PART a GraphQL request, each with its last approval and the
# finish times of the check runs on its head commit. GraphQL points only, no budget call.
BLOCKER_PRS = 50
BLOCKER_PART = 10          # PRs a request: 100 check suites x 100 runs each must fit one
BLOCKER_REQUESTS = 6       # requests at most, retries included
BLOCKER_REVIEWS = 20       # approvals read a PR, newest last: one given after the merge must not hide the one before
BLOCKER_SUITES = 100       # check suites read a head commit: a busy repo has dozens, one per app and workflow
# A repo's runs come from sling only when sling's count for the check month is
# within max(COVERAGE_ABS runs, COVERAGE_REL of GitHub's count). The two sources
# legitimately differ by a few runs: a run GitHub lists that never started a job
# (awaiting approval, a startup failure) leaves no job for StarSling to see, and
# a run near the month's edge can land either side of it. A control plane that
# sees only some of the jobs (only its own runners', say) misses whole classes of
# runs, far more than 2%. Against a GitHub count that is itself an estimate (a
# month past the 2,500 cap), the estimator's own spread (a few percent from its
# windows) is allowed for: COVERAGE_REL_ESTIMATE.
COVERAGE_ABS = 5
COVERAGE_REL = 0.02
COVERAGE_REL_ESTIMATE = 0.10
# sling's jobs and minutes stand for the year only when its label rows name the runner
# label of all but this share of the sampled jobs' seconds (a job on a label sling has
# no rows for is a job it did not see)
JOB_LABEL_SLACK = 0.02
# A check count below this proves nothing: at 50 runs the 5-run allowance is already
# a tenth of the count, and below it a repo that sometimes runs off StarSling (sling
# counts only runs with a StarSling job) can match by chance, as 0 against 4 once did.
MIN_CHECK_RUNS = 50
# sling's two minute counts (`top --by repo` and `usage --group-by repo`) for the same
# repos and months; past this share apart, sling's jobs and minutes are not used.
SLING_MINUTES_REL = 0.05
FRESH_S = 3600  # a window ending this close to now: sling's month-to-date reads stand for its last month


class RepoUnreadable(Exception):
    """A repo the person named could not be read. The run stops rather than
    count the others as if they were everything that was asked for."""

    def __init__(self, names: list, why: str = ""):
        super().__init__("could not read " + ", ".join(names) + (f" ({why})" if why else ""))
        self.names = list(names)
        self.why = why


def window_for(year: Optional[int], last_12_months: bool, now: datetime) -> dict:
    if last_12_months:
        start = (now - timedelta(days=365)).replace(microsecond=0)
        end = now.replace(microsecond=0)
        label = "the last 12 months"
        slug = "last-12-months"
    else:
        y = year or now.year
        start = datetime(y, 1, 1, tzinfo=timezone.utc)
        end = min(datetime(y, 12, 31, 23, 59, 59, tzinfo=timezone.utc), now.replace(microsecond=0))
        label = str(y)
        slug = str(y)
    return {"start": start, "end": end, "label": label, "slug": slug}


def _sling_month_fits(gh: "wc.Figure", got: int, proved: int = 0) -> bool:
    """Whether sling's exact count for one month may stand in for GitHub's: never
    under a floor GitHub proved (`proved`: what the reads behind an estimate
    proved), and within the coverage check's tolerance of an estimate. An exact
    GitHub month is kept by the caller either way."""
    if got < proved:
        return False
    if gh.evidence == wc.FLOOR:
        return got >= gh.value
    if gh.evidence == wc.ESTIMATE:
        return abs(got - gh.value) <= max(COVERAGE_ABS, COVERAGE_REL_ESTIMATE * gh.value)
    if gh.evidence == wc.EXACT:
        return abs(got - gh.value) <= max(COVERAGE_ABS, COVERAGE_REL * gh.value)
    return True


def _proven(f: "wc.Figure") -> int:
    """The runs a GitHub figure proves at least: an exact count or a floor itself, an
    estimate (read only past the cap) the cap."""
    if f.evidence in (wc.EXACT, wc.FLOOR):
        return int(f.value)
    return wc.COUNT_CAP if f.evidence == wc.ESTIMATE else 0


def months_in(window: dict) -> list:
    """(key 'YYYY-MM', start, end) for every calendar month the window touches."""
    out = []
    cur = window["start"].replace(day=1, hour=0, minute=0, second=0)
    while cur <= window["end"]:
        y, m = wc.next_month(cur.year, cur.month)
        nxt = cur.replace(year=y, month=m)
        out.append((cur.strftime("%Y-%m"), max(cur, window["start"]),
                    min(nxt - timedelta(seconds=1), window["end"])))
        cur = nxt
    return out


def _blocker_times(n: dict) -> list:
    """[last approval, last check run finished, merged], each before the merge or None:
    a review or a check run that came after the merge is not what the merge waited on.
    A head commit with more check suites or runs than one page holds has no finish: the
    last run to finish may be on the page not read."""
    merged = n["mergedAt"]
    commits = [c for c in ((n.get("commits") or {}).get("nodes") or []) if isinstance(c, dict)]
    suites = [((c.get("commit") or {}).get("checkSuites")) or {} for c in commits]
    truncated = any((su.get("pageInfo") or {}).get("hasNextPage") for su in suites) or any(
        ((r.get("checkRuns") or {}).get("pageInfo") or {}).get("hasNextPage")
        for su in suites for r in (su.get("nodes") or []) if isinstance(r, dict))
    approvals = [r.get("submittedAt") for r in ((n.get("reviews") or {}).get("nodes") or [])
                 if isinstance(r, dict) and r.get("submittedAt") and r["submittedAt"] <= merged]
    done = [cr.get("completedAt")
            for c in ((n.get("commits") or {}).get("nodes") or []) if isinstance(c, dict)
            for su in ((((c.get("commit") or {}).get("checkSuites")) or {}).get("nodes") or []) if isinstance(su, dict)
            for cr in ((su.get("checkRuns") or {}).get("nodes") or [])
            if isinstance(cr, dict) and cr.get("completedAt") and cr["completedAt"] <= merged]
    return [max(approvals) if approvals else None, max(done) if done and not truncated else None, merged]

class Collector:
    def __init__(self, client, account: str, window: dict,
                 progress=lambda s: None, seed: int = 2026, sling: Optional[ws.Sling] = None,
                 now: Optional[datetime] = None, tz=None):
        self.c = client
        self.tz = tz or timezone.utc  # local days for the busiest day
        self._hold = {"top": 0, "week": 0, "day": 0}  # calls held back from the samples
        self.seed = seed
        self._months_cap: dict = {}  # GraphQL path: months a repo lists, so every planned repo fits
        self.account = account
        self.window = window
        self.progress = progress
        self.rng = random.Random(seed)
        self._snaps: dict = {}  # (repo, local date) -> run-number snapshot, shared by the months and the day
        self._month_proxy: dict = {}  # repo -> {month: runs by the counters}, kept beside exact months
        self._month_floor: dict = {}  # repo -> {month: runs GitHub's reads proved}, kept beside estimates
        self._sling_unfit: set = set()  # repos with a month sling's run count was not checked against or did not fit
        self._wf: dict = {}  # repo -> workflow tallies from the sampled month listings
        self._rises: dict = {}  # repo -> {workflow id: runs over the window by its run numbers}
        self._stretch_n = SAMPLE_STRETCHES  # pages listed per busy sampled month (more on the GraphQL path)
        self._keep = 0  # calls the listings leave for the repo's label reads (GraphQL path)
        self._reads = {"label_reads": 0, "rest_reads": 0}  # REST jobs reads on the GraphQL path
        self._avatar_url: Optional[str] = None  # the repo owner's, from the repo read
        self.sling = sling
        self.now = now or datetime.now(timezone.utc)
        self.card_stopped: Optional[str] = None  # the client's stop reason once the card counts are read
        self._sling_runs: dict = {}  # repo -> {month: sling cell}, for repos whose coverage check passed
        self._sling_reads: dict = {}
        self._sling_labels: Optional[set] = None  # runner labels sling has minutes for
        self._sling_labels_why: Optional[str] = None
        self._sling_whole: Optional[str] = "partial_repos"  # why sling cannot stand for every repo-month
        self._sling_cells: dict = {}  # month -> {repo: sling cell}
        self._sling_spans: dict = {}  # repo -> (first month sling covers whole, its sling months)
        self._sling_truncated: set = set()
        self._sling_failed: Optional[str] = None
        self.ledger: dict = {"account": {"name": account}, "window": {
            "start": wc.iso(window["start"]), "end": wc.iso(window["end"]),
            "label": window["label"], "slug": window["slug"]},
            "repos": [], "samples": [], "notes": []}

    # --- phase 0: the owner's repos, or the one repo -------------------------------------------------
    def resolve_account(self) -> Optional[str]:
        if not wg.valid_login(self.account):
            return None
        acct = wg.path_segment(self.account)
        res = self.c.get(f"orgs/{acct}")
        if res is not None and res.status == 200:
            plan = (res.body or {}).get("plan") or {}
            self.ledger["account"].update(kind="org", plan=plan.get("name"))
            self._avatar_url = (res.body or {}).get("avatar_url")
            return "org"
        res = self.c.get(f"users/{acct}")
        if res is not None and res.status == 200:
            plan = (res.body or {}).get("plan") or {}
            self.ledger["account"].update(kind="user", plan=plan.get("name"))
            self._avatar_url = (res.body or {}).get("avatar_url")
            return "user"
        return None

    def list_repos(self) -> list:
        kind = self.ledger["account"].get("kind")
        login = getattr(self.c, "identity", None)
        if not login:  # the client has not read the login yet
            me = self.c.get("user")
            login = (me.body or {}).get("login", "") if me is not None and me.status == 200 else ""
        own = (login or "").lower() == self.account.lower()
        acct = wg.path_segment(self.account)
        if kind == "org":
            base = f"orgs/{acct}/repos?type=all&sort=pushed&direction=desc&per_page=100"
        elif own:
            base = "user/repos?affiliation=owner&sort=pushed&direction=desc&per_page=100"
        else:
            base = f"users/{acct}/repos?type=owner&sort=pushed&direction=desc&per_page=100"
        cutoff = wc.iso(self.window["start"] - timedelta(days=STALE_DAYS))
        repos, skipped_stale, skipped_archived, archived_recent, complete = [], 0, 0, 0, False
        for page in range(1, 51):
            res = self.c.get(f"{base}&page={page}")
            if res is None or res.status != 200 or not isinstance(res.body, list):
                break
            stop = False
            for r in res.body:
                if r.get("archived"):
                    skipped_archived += 1
                    if (r.get("pushed_at") or "") >= cutoff:
                        archived_recent += 1  # may have run in the window before it was archived
                    continue
                if (r.get("pushed_at") or "") < cutoff:
                    skipped_stale += 1
                    stop = True
                    continue
                repos.append({"name": r["name"], "full_name": r["full_name"],
                              "private": bool(r.get("private")), "default_branch": r.get("default_branch")})
            if stop or len(res.body) < 100:
                complete = True
                break
        self.ledger["repo_list"] = {"complete": complete, "skipped_stale": skipped_stale,
                                    "skipped_archived": skipped_archived, "archived_recent": archived_recent,
                                    "listed": len(repos)}
        return repos

    def one_repo(self, row: dict) -> list:
        """The owner's one active repo, counted as `owner/repo` would count it."""
        owner = {"user": "User", "org": "Organization"}.get(self.ledger["account"].get("kind"))
        self.ledger["account"] = {"name": self.account, "kind": "repos", "owner_type": owner}
        self.ledger.pop("repo_list", None)
        return [row]

    def named_repo(self, full: str) -> list:
        """The one repo the card counts (owner/name), as a one-row list for `run`.
        Raises RepoUnreadable when it cannot be read."""
        if not wg.valid_repo(full):
            raise RepoUnreadable([full], "not a GitHub owner/name")
        owner, name = full.split("/")
        res = self.c.get(f"repos/{wg.path_segment(owner)}/{wg.path_segment(name)}")
        if res is None or res.status != 200 or not isinstance(res.body, dict):
            raise RepoUnreadable([full], "the API budget or GitHub's rate limit stopped the read" if res is None
                                 else f"GitHub answered {res.status}")
        b = res.body
        self._avatar_url = (b.get("owner") or {}).get("avatar_url")
        # the owner's type comes with the repo read: a personal account's repo never asks sling
        self.ledger["account"] = {"name": self.account, "kind": "repos",
                                  "owner_type": (b.get("owner") or {}).get("type")}
        return [{"name": b["name"], "full_name": b["full_name"], "private": bool(b.get("private")),
                 "default_branch": b.get("default_branch")}]

    def _recent_read(self, full: str, a: datetime, b: datetime) -> tuple:
        """(runs created in [a, b], the newest one's time) from one count read: the
        same request `_count` makes, so the two share the cache."""
        res = self.c.get(f"repos/{full}/actions/runs?created={wc.created_range(a, b)}&per_page=1")
        if res is None or res.status != 200 or not isinstance(res.body, dict):
            return None, None
        tc = res.body.get("total_count")
        runs = res.body.get("workflow_runs") or []
        return (tc if isinstance(tc, int) else None), (_when(runs[0].get("created_at")) if runs else None)

    def _recent_runs(self, full: str) -> dict:
        """One repo's runs over the window's last 30 days, as a 30-day figure. A read
        at GitHub's count cap narrows to the last day, then the last hour, both
        ending at the newest run listed, and the finest uncapped read is scaled to
        30 days (never below the cap the 30-day read proved), an estimate even when
        the hour is still capped. RANK_READS calls at most."""
        end = self.window["end"]
        start = max(self.window["start"], end - RANK_SPAN)
        span = (end - start).total_seconds()
        n, newest = self._recent_read(full, start, end)
        if n is None:
            return {"runs_30d": None, "evidence": wc.EXCLUDED}
        if n < wc.COUNT_CAP:
            return {"runs_30d": n, "evidence": wc.EXACT}
        last = min(newest or end, end)
        for width in (86400.0, 3600.0)[:RANK_READS - 1]:
            width = min(width, span)
            m, _ = self._recent_read(full, max(start, last - timedelta(seconds=width)), last)
            if m is None:
                break
            if m < wc.COUNT_CAP:
                return {"runs_30d": max(wc.COUNT_CAP, int(round(m * span / width))), "evidence": wc.ESTIMATE}
            n = int(round(m * span / width))  # still capped: this width's rate, at least
        # Capped at every width: the reads prove only 2,500 runs, so the rate scaled from
        # the finest one is an estimate for ranking (a burst would overstate it), never a floor.
        return {"runs_30d": max(n, wc.COUNT_CAP), "evidence": wc.ESTIMATE}

    def rank_repos(self, repos: list) -> list:
        """The repos busiest first by runs in the window's last 30 days (`_recent_runs`),
        ties by name; a repo whose count could not be read ranks last. Only the
        RANK_MAX most recently pushed repos are read; each repo's reads stand alone,
        so the order does not depend on which thread answered first."""
        picked = repos[:RANK_MAX]
        with ThreadPoolExecutor(WORKERS) as ex:
            got = list(ex.map(lambda r: self._recent_runs(r["full_name"]), picked))
        rows = [{"full_name": r["full_name"], "private": r["private"], **g} for r, g in zip(picked, got)]
        rows.sort(key=lambda r: (r["runs_30d"] is None, -(r["runs_30d"] or 0), r["full_name"].lower()))
        return rows

    # --- phase 0: sling ---------------------------------------------------------
    def _whole_months(self, fresh: bool = True) -> list:
        """Month keys sling's `--month` figures may stand for: those the window
        covers whole, and its last month when the window ends when sling's
        answers were read (its month-to-date read is then the window's part of
        it). A rerun keeps its first run's window and reads that run's cached
        answers, so their read times, not the rerun's clock, are what count:
        every answer used, the oldest and the newest, must be fresh."""
        times = (self.sling.read_times() if self.sling else []) or [None]
        reads = [datetime.fromtimestamp(t, timezone.utc) if t is not None else self.now for t in times]
        out = []
        for key, ms, me in months_in(self.window):
            nxt = (ms.replace(day=28) + timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0)
            starts = (ms.day, ms.hour, ms.minute, ms.second) == (1, 0, 0, 0)
            whole = starts and me >= nxt - timedelta(seconds=1)
            now_ok = fresh and starts and me == self.window["end"] \
                and all(abs((r - me).total_seconds()) <= FRESH_S for r in reads)
            if whole or now_ok:
                out.append(key)
        return out

    def _sling_record(self, source: str, reason: str, **kw) -> dict:
        rec = {"source": source, "reason": reason, "calls": self.sling.calls if self.sling else 0,
               "cap": self.sling.cap if self.sling else ws.SLING_CALL_CAP,
               "partial": bool(self.sling and self.sling.partial), "repos": {},
               "figures": {k: {"source": ws.SOURCE_GH, "reason": reason}
                           for k in ("runs", "jobs_minutes", "starsling_minutes")}}
        rec.update(kw)
        self.ledger["sling"] = rec
        return rec

    def _sling_figure(self, key: str, source: str, reason: str, **kw) -> None:
        self.ledger["sling"]["figures"][key] = dict({"source": source, "reason": reason}, **kw)

    def sling_phase(self, repos: list) -> None:
        """Ask sling, when it may answer, and read what it holds. No GitHub call:
        the coverage check (`sling_apply`) runs after the card counts, on the
        counts they read anyway."""
        if self.sling is None:
            self._sling_record(ws.SOURCE_GH, "not_asked")
            return
        names = [r["full_name"] for r in repos]
        acct = self.ledger["account"]
        kind = "user" if acct.get("owner_type") == "User" else acct.get("kind")
        source, reason = self.sling.decide(kind, names)
        if source != ws.SOURCE_SLING:
            self._sling_record(ws.SOURCE_GH, reason)
            self.progress(f"sling not used: {ws.REASON_LABELS[reason]}")
            return
        months = months_in(self.window)
        keys = [k for k, _a, _b in months]
        prev = (months[0][1].replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        usable = self._whole_months()
        reads = self.sling.read(self.account, names, [prev] + keys, usable)
        self._sling_reads = reads
        # a rerun that had to read some answers live reads them past the window's end
        usable = [m for m in usable if m in self._whole_months()]
        rec = self._sling_record(ws.SOURCE_SLING, reason, covered_from=None, check_month=None,
                                 tolerance={"abs": COVERAGE_ABS, "rel": COVERAGE_REL,
                                            "rel_estimate": COVERAGE_REL_ESTIMATE, "min_runs": MIN_CHECK_RUNS})
        cells, has_rows, failed = {}, {}, None
        for m in [prev] + keys:
            failure, rows = reads["repo"].get(m, ("read_failed", None))
            if failure or rows is None:
                failed = "call_cap" if failure == "call_cap" else "read_failed"
                break
            got, any_rows = ws.repo_cells(rows, self.account, names)
            if got is None:
                failed = "read_failed"
                break
            cells[m], has_rows[m] = got, any_rows
            if len(rows) >= ws.TOP_N:
                self._sling_truncated.add(m)
        if not failed and not any(has_rows.values()):
            failed = "no_rows"
        self._sling_cells, self._sling_failed = cells, failed
        allm = [prev] + keys
        for name in names if not failed else []:
            # A repo's first month in sling's data may start mid-month (the app installed
            # on it, or the repo added to the app, then): its months start the month after,
            # or at the window's start when the month before the window has its rows.
            start = next((m for m in allm if name in cells[m]), None)
            if start is None or allm.index(start) + 1 >= len(allm):
                self._sling_spans[name] = (None, [])
                continue
            frm = allm[allm.index(start) + 1]
            self._sling_spans[name] = (frm, [m for m in usable if m >= frm])
        froms = sorted(f for f, _m in self._sling_spans.values() if f)
        rec.update(covered_from=froms[0] if froms else None, calls=self.sling.calls, partial=self.sling.partial)

    def _sling_verdict(self, row: dict) -> dict:
        """Whether this repo's runs are all sling's to count, from the counts the
        card phase already read: a capped repo's newest whole month that GitHub
        counted or estimated, else an exact window total against sling's months
        summed. A count under MIN_CHECK_RUNS, or a sling count of 0, checks nothing."""
        name = row["full_name"]
        cells = self._sling_cells
        frm, mine = self._sling_spans.get(name, (None, []))
        keys = [k for k, _a, _b in months_in(self.window)]
        if not any(name in c for c in cells.values()):
            return {"source": ws.SOURCE_GH, "reason": "no_rows"}
        if not mine:
            return {"source": ws.SOURCE_GH, "reason": "before_sling_history"}
        if any(m in self._sling_truncated and name not in cells[m] for m in mine):
            return {"source": ws.SOURCE_GH, "reason": "rows_truncated"}
        runs = lambda m: int(cells[m].get(name, {}).get("runs") or 0)  # noqa: E731
        gh_months = self._month_counts(name)
        whole = set(self._whole_months(fresh=False))
        out = {"covered_from": frm}
        if gh_months:
            cands = [m for m in reversed(mine) if m in whole and m in gh_months
                     and gh_months[m]["evidence"] in (wc.EXACT, wc.ESTIMATE)]
            if not cands:
                return dict(out, source=ws.SOURCE_GH, reason="coverage_unchecked")
            m = cands[0]
            ref, got = F_(gh_months[m]), runs(m)
            out["check"] = {"month": m, "sling": got, "gh": ref.value, "gh_evidence": ref.evidence}
        else:
            ref = F_(row["counts"]["total"])
            if ref.evidence != wc.EXACT:
                return dict(out, source=ws.SOURCE_GH, reason="coverage_unchecked")
            if any(k not in mine for k in keys):
                return dict(out, source=ws.SOURCE_GH, reason="before_sling_history")
            got = sum(runs(k) for k in keys)
            out["check"] = {"month": "window", "sling": got, "gh": ref.value, "gh_evidence": ref.evidence}
        if ref.value < MIN_CHECK_RUNS or got <= 0:
            return dict(out, source=ws.SOURCE_GH, reason="coverage_unchecked")
        rel = COVERAGE_REL if ref.evidence == wc.EXACT else COVERAGE_REL_ESTIMATE
        if abs(got - ref.value) <= max(COVERAGE_ABS, rel * ref.value):
            return dict(out, source=ws.SOURCE_SLING, reason="sling_ready")
        return dict(out, source=ws.SOURCE_GH, reason="coverage_mismatch")

    def sling_apply(self) -> None:
        """After the card counts: each repo's verdict, and for a repo whose runs
        all run on StarSling, sling's exact count in every month GitHub did not
        count exactly (estimated, a floor, or not read). No GitHub call."""
        rec = self.ledger.get("sling") or {}
        if rec.get("source") != ws.SOURCE_SLING:
            return
        rows = self.ledger["repos"]
        if self._sling_failed:
            for r in rows:
                rec["repos"][r["full_name"]] = {"source": ws.SOURCE_GH, "reason": self._sling_failed}
            self._sling_figure("runs", ws.SOURCE_GH, self._sling_failed, repos_sling=0, repos=len(rows))
            return
        keys = [k for k, _a, _b in months_in(self.window)]
        mc = self.ledger.setdefault("month_counts", {})
        for row in rows:
            name = row["full_name"]
            v = self._sling_verdict(row)
            rec["repos"][name] = v
            if v["source"] != ws.SOURCE_SLING:
                continue
            mine = self._sling_spans[name][1]
            self._sling_runs[name] = {m: self._sling_cells[m].get(name, {"runs": 0, "jobs": 0, "runner_minutes": 0.0})
                                      for m in mine}
            had = mc.get(name) or {}
            if not had and sum(int(c["runs"]) for c in self._sling_runs[name].values()) \
                    != row["counts"]["total"]["value"]:
                # GitHub counted the window exactly in one read; sling's months, which leave
                # out runs that never started a job, would not add up to it. The months stay
                # GitHub's (month_strip), so the month table adds up to the total; sling
                # still stands for this repo's jobs and minutes.
                v["sling_months"] = 0
                row["counts"]["total"]["source"] = ws.SOURCE_GH
                continue
            new = dict(had)
            took = 0
            unfit = []  # months sling's count was not checked against, or did not fit
            for m in mine:
                got = int(self._sling_runs[name][m]["runs"])
                if had and m not in had:
                    unfit.append(m)  # GitHub never read it: nothing proves sling saw all its runs
                    continue
                if m in had and not _sling_month_fits(F_(had[m]), got, int(had[m].get("floor") or 0)):
                    unfit.append(m)  # one month's agreement says nothing of this one: GitHub's count stays
                    continue
                if m not in had or had[m]["evidence"] != wc.EXACT:
                    new[m] = _fig(wc.Figure(got, wc.EXACT), ws.SOURCE_SLING)
                    took += 1
            v["sling_months"] = took
            if unfit:
                v["unfit_months"] = unfit
                self._sling_unfit.add(name)
            mc[name] = {k: new[k] for k in sorted(new)}
            if had and took:  # a capped repo: its total is its months, now with sling's in them
                figs = [F_(mc[name][k]) for k in keys if k in mc[name]]
                if len(figs) == len(keys):
                    total = wc.add(*figs)
                else:
                    total = wc.Figure(sum(f.value if f.evidence in (wc.EXACT, wc.FLOOR) else wc.COUNT_CAP
                                          if f.evidence == wc.ESTIMATE else 0 for f in figs), wc.FLOOR)
                proven = max(_proven(F_(row["counts"]["total"])),
                             sum(max(int(f.get("floor") or 0), _proven(F_(f)) if f["evidence"] != wc.ESTIMATE else 0)
                                 for f in had.values()))
                if total.value < proven:
                    # never under what GitHub's own reads proved: its total stands
                    row["counts"]["total"]["source"] = ws.SOURCE_GH
                else:
                    row["counts"]["total"] = dict(_fig(total, ws.SOURCE_SLING), sling_months=took)
            else:
                row["counts"]["total"]["source"] = ws.SOURCE_GH
        rows.sort(key=lambda r: -r["counts"]["total"]["value"])
        # repos with a run figure on the page from sling (`_sling_runs` also holds the repos
        # whose months stayed GitHub's: their jobs and minutes are still sling's)
        n = sum(1 for v in rec["repos"].values() if v["source"] == ws.SOURCE_SLING and v.get("sling_months"))
        why = [v["reason"] if v["source"] != ws.SOURCE_SLING else "gh_exact" for v in rec["repos"].values()
               if not (v["source"] == ws.SOURCE_SLING and v.get("sling_months"))]
        self._sling_figure("runs", ws.SOURCE_SLING if n else ws.SOURCE_GH,
                           "sling_ready" if n else (max(set(why), key=why.count) if why else "no_rows"),
                           repos_sling=n, repos=len(rows))
        checks = [v["check"]["month"] for v in rec["repos"].values() if v.get("check")]
        rec["check_month"] = max(set(checks), key=checks.count) if checks else None
        self.progress(f"sling: runs for {n} of {len(rows)} repos (sling counts only StarSling-runner work)")

    def sling_figures(self) -> None:
        """StarSling-runner minutes for the counted repos (`usage --group-by repo`,
        whatever the coverage check said: those jobs ran on StarSling), and the
        runner labels sling reports, for the jobs-and-minutes check."""
        rec = self.ledger.get("sling") or {}
        if rec.get("source") != ws.SOURCE_SLING:
            return
        reads = self._sling_reads
        keys = [k for k, _a, _b in months_in(self.window)]
        usable = set(self._whole_months())
        names = [r["full_name"] for r in self.ledger["repos"]]
        why, ss = None, 0.0
        if any(k not in usable for k in keys):
            why = "partial_month"
        for m in keys:
            if why:
                break
            failure, rows = reads["usage"].get(m, ("read_failed", None))
            if failure or rows is None:
                why = failure if failure == "call_cap" else "read_failed"
                break
            ss += ws.repo_minutes(rows, names)
        if why:
            self._sling_figure("starsling_minutes", ws.SOURCE_GH, why)
        else:
            self._sling_figure("starsling_minutes", ws.SOURCE_SLING, "sling_ready", minutes=ss)
        labels, why_l = set(), None
        for m in keys:
            failure, rows = reads["label"].get(m, ("read_failed", None))
            if failure or rows is None:
                why_l = failure if failure == "call_cap" else "read_failed"
                break
            labels |= {r["key"].lower() for r in rows if isinstance(r.get("key"), str)
                       and ws.label_minutes([r])[1] > 0}
        self._sling_labels = None if why_l else labels
        self._sling_labels_why = why_l
        active = [r["full_name"] for r in self.ledger["repos"] if wc.has_runs(r)]
        if any(n not in self._sling_runs for n in active):
            self._sling_whole = "partial_repos"
        elif any(k not in self._sling_runs[n] for n in active for k in keys):
            self._sling_whole = "partial_month" if any(k not in usable for k in keys) else "before_sling_history"
        else:
            self._sling_whole = None
        rec["calls"], rec["partial"] = self.sling.calls, self.sling.partial

    def sling_jobs_minutes(self) -> None:
        """After the samples: jobs and runner minutes from sling, exact, only when
        every repo with runs took its runs from sling for every month, every cell
        carries both numbers, sling's two minute counts agree (`top --by repo`
        against `usage --group-by repo`, SLING_MINUTES_REL), and sling's runner
        labels cover the sampled jobs' labels (JOB_LABEL_SLACK). Matching run
        counts do not prove sling saw every job of a run."""
        rec = self.ledger.get("sling") or {}
        if rec.get("source") != ws.SOURCE_SLING:
            return
        why = self._sling_whole
        active = [r["full_name"] for r in self.ledger["repos"] if wc.has_runs(r)]
        if not why and any(n in self._sling_unfit for n in active):
            # a month whose runs sling's count does not cover: its jobs and minutes miss them too
            why = "coverage_mismatch"
        cells = [c for n in active for c in (self._sling_runs.get(n) or {}).values()] if not why else []
        if not why and any(c.get("jobs") is None or c.get("runner_minutes") is None for c in cells):
            why = "read_failed"
        if not why:
            ss = (rec["figures"].get("starsling_minutes") or {})
            if ss.get("source") != ws.SOURCE_SLING:
                why = ss.get("reason") or "read_failed"
            else:
                top = sum(c["runner_minutes"] for c in cells)
                if abs(top - ss["minutes"]) > SLING_MINUTES_REL * max(top, ss["minutes"], 1e-9):
                    why = "sling_inconsistent"
        if not why and self._sling_labels is None:
            why = self._sling_labels_why or "read_failed"
        if not why:
            secs = missed = 0.0
            for smp in self.ledger.get("samples") or []:
                if smp.get("repo") not in active:
                    continue
                for j in smp.get("jobs") or []:
                    secs += j["seconds"]
                    if not any(str(l).lower() in self._sling_labels for l in j.get("labels") or []):
                        missed += j["seconds"]
            if secs <= 0 or missed / secs > JOB_LABEL_SLACK:
                why = "jobs_coverage"
            rec["job_check"] = {"sampled_seconds": secs, "unmatched_seconds": missed}
        if why:
            self._sling_figure("jobs_minutes", ws.SOURCE_GH, why)
        else:
            self._sling_figure("jobs_minutes", ws.SOURCE_SLING, "sling_ready",
                               jobs=sum(c["jobs"] for c in cells), minutes=sum(c["runner_minutes"] for c in cells))
        rec["calls"] = self.sling.calls

    # --- phase 1: card counts -------------------------------------------------
    def _count(self, full: str, query: str, node: wc.Node, workflow_id: Optional[int] = None) -> Optional[int]:
        q = (query + "&") if query else ""
        base = f"repos/{full}/actions" + (f"/workflows/{workflow_id}" if workflow_id else "")
        res = self.c.get(f"{base}/runs?{q}created={wc.created_range(node.start, node.end)}&per_page=1")
        if res is None or res.status != 200 or not isinstance(res.body, dict):
            return None
        tc = res.body.get("total_count")
        return tc if isinstance(tc, int) else None

    def _tree(self, full: str, query: str, until: int) -> wc.Node:
        root = wc.Node(self.window["start"], self.window["end"])
        return wc.count_tree(root, lambda n: self._count(full, query, n),
                             lambda: self.c.can_spend() and self.c.spent < until)

    def _read_range(self, full: str, a: datetime, b: datetime) -> Optional[int]:
        return self._count(full, "", wc.Node(a, b))

    def _month_total(self, full: str, ms: datetime, me: datetime, can, per_s,
                     windows: int = wc.ESTIMATE_WINDOWS) -> Optional[wc.Figure]:
        """One month's runs: exact under the cap, exact from one split when both
        halves are, else estimated from narrow counted windows."""
        node = wc.Node(ms, me)
        node.reading = self._count(full, "", node) if can() else None
        if node.reading is None:
            return None
        if not node.capped:
            return node.figure()
        # what the reads prove, kept beside an estimate: sling's count never stands below it
        proved = lambda: self._month_floor.setdefault(full, {}).__setitem__(ms.strftime("%Y-%m"), node.floor())  # noqa: E731
        halves = node.split()
        for h in halves:
            h.reading = self._count(full, "", h) if can() else None
        proved()
        if all(h.reading is not None and not h.capped for h in halves):
            return node.figure()
        rates = self.ledger.setdefault("rates", {}).setdefault(full, [])
        est = wc.estimate_range(ms, me, lambda a, b: self._read_range(full, a, b), can,
                                random.Random(f"{full}{ms:%Y%m}"), windows=windows, per_s=per_s,
                                seen=lambda a, b, n: rates.append([wc.iso(a + (b - a) / 2),
                                                                   n / ((b - a).total_seconds() + 1)]))
        if est is None:
            return node.figure()
        # never below what the two halves proved (a capped half and an exact one add up)
        return wc.Figure(max(est.value, node.floor()), wc.ESTIMATE)

    def _repo_total(self, full: str, until: int, root: wc.Node, allot: int) -> tuple:
        """(Figure, {month: Figure} or None). A repo under the cap for the whole
        window is one exact read; a capped one is counted month by month, so the
        month bars and the total are the same reads.

        A capped repo reads its months from an allotment of `allot` reads, fixed
        before any month is read. Each month's window count comes from what is
        left of that allotment, counted by the repo's own reads: never from the
        client's spend, which cache hits and earlier calls move, so the same repo
        read twice gets the same windows and the same estimate."""
        glob = lambda: self.c.can_spend() and self.c.spent < until
        if root.reading is None or not root.capped:
            return root.figure(), None
        used = [0]

        def can() -> bool:  # each True is one read, charged to this repo's allotment
            if used[0] >= allot or not glob():
                return False
            used[0] += 1
            return True
        got = self._months_by_counters(full, can)
        if got is not None:
            return wc.add(*got.values()), got
        months, per_s = {}, None
        todo = list(reversed(months_in(self.window)))  # newest first: the busiest months
        for i, (key, ms, me) in enumerate(todo):
            # as many windows as this repo's allotment leaves for each month still to read
            left = max(0, allot - used[0]) // max(1, len(todo) - i)
            windows = max(wc.ESTIMATE_WINDOWS_MIN, min(wc.ESTIMATE_WINDOWS, left - MONTH_READS))
            fig = self._month_total(full, ms, me, can, per_s, windows)
            if fig is None:
                break
            months[key] = fig
            if fig.evidence in (wc.EXACT, wc.ESTIMATE) and fig.value:
                per_s = fig.value / ((me - ms).total_seconds() + 1)
        if len(months) < len(months_in(self.window)):
            # budget ran out: the months read are a floor under the window's runs. A
            # floor holds only what is known, so an estimated month adds the cap it
            # was read at, never its estimate (which may be above the truth).
            known = sum(f.value if f.evidence in (wc.EXACT, wc.FLOOR) else
                        wc.COUNT_CAP if f.evidence == wc.ESTIMATE else 0 for f in months.values())
            return wc.Figure(max(known, wc.COUNT_CAP), wc.FLOOR), months
        return wc.add(*months.values()), months

    def card_counts(self, repos: list, card_share: int) -> None:
        until = self.c.spent + card_share
        r = repos[0]
        row = {"name": r["name"], "full_name": r["full_name"], "private": r["private"], "counts": {}}
        full = row["full_name"]
        root = wc.Node(self.window["start"], self.window["end"])
        if self.c.can_spend() and self.c.spent < until:
            root.reading = self._count(full, "", root)
        fig, months = self._repo_total(full, until, root, max(0, card_share - 1))
        row["counts"]["total"] = _fig(fig)
        mc = self.ledger.setdefault("month_counts", {})
        if months:
            px = self._month_proxy.get(full) or {}
            fl = self._month_floor.get(full) or {}
            mc[full] = {
                k: dict(_fig(f), **({"proxy": px[k]} if k in px else {}),
                        **({"floor": fl[k]} if fl.get(k) and f.evidence == wc.ESTIMATE else {}))
                for k, f in sorted(months.items())}
        self.progress(f"counted runs in {full} ({self.c.spent} calls so far)")
        # the filter counts are exact reads; a total that is not exact gets its shares
        # from the sampled listings instead (estimate.card)
        exact = row["counts"]["total"]["evidence"] == wc.EXACT
        for key, query in FILTERS:
            if exact and row["counts"]["total"]["value"] > 0:
                row["counts"][key] = _fig(self._tree(full, query, until).figure())
            elif row["counts"]["total"]["value"] == 0:
                row["counts"][key] = {"value": 0, "evidence": wc.EXACT}  # 0 runs: 0 of everything
        self.ledger["repos"] = [row]

    # --- phase 2b: merged pull requests ----------------------------------------
    def _pr_scopes(self) -> list:
        """Search qualifiers for the repo this run counts."""
        names = [r["full_name"] for r in self.ledger["repos"]]
        return [" ".join(f"repo:{n}" for n in names[i:i + REPOS_PER_SEARCH])
                for i in range(0, len(names), REPOS_PER_SEARCH)]

    def _search_count(self, res) -> Optional[wc.Figure]:
        if res is None or res.status != 200 or not isinstance(res.body, dict):
            if res is not None and res.status == 422:
                self.ledger.setdefault("prs", {})["unsearchable"] = True
            return None
        tc = res.body.get("total_count")
        if not isinstance(tc, int):
            return None
        return wc.Figure(tc, wc.FLOOR if res.body.get("incomplete_results") else wc.EXACT)

    def merged_prs(self) -> None:
        """Merged and opened PRs per month (search total_count is exact past the
        1,000 items search will list), and how many merged PRs carry a confirmed
        agent signal. Every query goes out together: one GraphQL request where it
        answers, else one REST search each."""
        scopes = self._pr_scopes()
        prs = self.ledger.setdefault("prs", {})
        prs.update(scopes=scopes, months={}, opened_months={}, signals={"apps": list(AGENT_APPS), "branches": list(AGENT_BRANCHES),
                                                                           "body": AGENT_BODY})
        months = months_in(self.window)
        rng = f"merged:{wc.iso(self.window['start'])}..{wc.iso(self.window['end'])}"
        # one search per signal, all disjoint (by author, then by branch prefix, then the
        # footer with both excluded), so they rank the agents and add up to the total
        not_authors = " ".join(f"-author:app/{a}" for a in AGENT_APPS)
        not_heads = " ".join(f"-head:{b}" for b in AGENT_BRANCHES)
        signals = ([(a, f"author:app/{a}") for a in AGENT_APPS]
                   + [(b, f"head:{b} {not_authors}") for b in AGENT_BRANCHES]
                   + [("body", f'in:body "{AGENT_BODY}" {not_authors} {not_heads}')])
        groups = {}  # (kind, key) -> [query per scope]
        for key, ms, me in months:
            span = f"{wc.iso(ms)}..{wc.iso(me)}"
            groups[("months", key)] = [f"is:pr is:merged {s} merged:{span}" for s in scopes]
            groups[("opened_months", key)] = [f"is:pr {s} created:{span}" for s in scopes]
        for sig, qual in signals:
            groups[("signal", sig)] = [f"is:pr is:merged {s} {qual} {rng}" for s in scopes]
        got = self.c.search_counts([q for qs in groups.values() for q in qs])

        def total(kind, key):
            figs = [self._search_count(got.get(q)) for q in groups[(kind, key)]]
            return None if any(f is None for f in figs) else wc.add(*figs)

        for kind in ("months", "opened_months"):
            for key, _ms, _me in months:
                t = total(kind, key)
                prs[kind][key] = _fig(t) if t is not None else None
        by_signal = {sig: total("signal", sig) for sig, _ in signals}
        ok = all(f is not None for f in by_signal.values())
        prs["agents"] = _fig(wc.add(*by_signal.values())) if ok else None
        by_agent = defaultdict(list)
        for sig, f in by_signal.items():
            if f is not None:
                by_agent[AGENT_NAMES[sig]].append(f)
        prs["by_agent"] = {k: _fig(wc.add(*v)) for k, v in by_agent.items()} if ok else None
        self.org_prs(months)
        self.progress(f"counted merged and opened pull requests ({self.c.spent} calls so far)")

    def org_prs(self, months: list) -> None:
        """Merged and opened PRs per month across every repo of the repo's owner (`org:` or
        `user:`), for the story's PR screen. GraphQL only, at no budget call: a month it does
        not answer leaves the owner's figures out, and the screen counts the repo alone."""
        acct = self.ledger.get("account") or {}
        kind = {"Organization": "org", "User": "user"}.get(acct.get("owner_type"))
        names = [r["full_name"] for r in self.ledger.get("repos") or []]
        prs = self.ledger.setdefault("prs", {})
        prs.pop("owner", None)
        if kind is None or len(names) != 1:
            return
        owner = names[0].split("/")[0]
        scope = f"{kind}:{owner}"
        qs = {}
        for key, ms, me in months:
            span = f"{wc.iso(ms)}..{wc.iso(me)}"
            qs[("months", key)] = f"is:pr is:merged {scope} merged:{span}"
            qs[("opened_months", key)] = f"is:pr {scope} created:{span}"
        got = self.c.search_counts(list(qs.values()), rest=False)
        out = {"scope": kind, "login": owner, "months": {}, "opened_months": {}}
        for (k, key), q in qs.items():
            res = got.get(q)
            if res is None or res.status != 200 or not isinstance((res.body or {}).get("total_count"), int):
                return
            out[k][key] = _fig(wc.Figure(res.body["total_count"], wc.EXACT))
        prs["owner"] = out

    # --- phase 2c: the card's avatar ------------------------------------------
    def avatar(self) -> None:
        """One call: the account's avatar, embedded in the ledger as a data:
        URI (the page allows no outside image). Without it the card draws a
        monogram."""
        if self._avatar_url:
            uri = self.c.avatar(self._avatar_url)
            if uri:
                self.ledger["account"]["avatar"] = uri

    # --- phase 3: samples -----------------------------------------------------
    def _listing(self, full: str, start: datetime, end: datetime, per_page: int, page: int = 1) -> Optional[dict]:
        res = self.c.get(f"repos/{full}/actions/runs?created={wc.created_range(start, end)}&per_page={per_page}"
                         + (f"&page={page}" if page > 1 else ""))
        if res is None or res.status != 200 or not isinstance(res.body, dict):
            return None
        return res.body

    def _stretches(self, full: str, start: datetime, end: datetime, tc, first: list) -> list:
        """Completed runs from SAMPLE_STRETCHES stretches evenly spaced across the
        month from one random phase: at each point, the newest page of runs
        created before it. One stretch is a few minutes to a few days of runs, so
        a sample spread over the month sees its busy and quiet hours alike, where
        one random page saw only the hours it happened to land in. Each stretch
        is a list of runs; the month's first page stands for the whole month when
        it holds every run. Falls back to what was read when the budget runs out."""
        done = lambda runs: [r for r in runs if r.get("status") == "completed"]
        if not isinstance(tc, int) or tc <= PAGE:
            return [first]
        span = (end - start).total_seconds()
        step = span / self._stretch_n
        phase = step * self.rng.random()
        got = []
        for i in range(self._stretch_n):
            point = start + timedelta(seconds=phase + step * i)
            if not self._can_list():
                break
            body = self._listing(full, start, point, PAGE)
            if body is None:
                continue
            runs = done(body.get("workflow_runs") or [])
            if runs:
                got.append(runs)
        return got or [first]

    def _note_rate(self, full: str, runs: list) -> None:
        """A stretch's runs per second at its middle: the busiest day and hour weigh
        each spread point by how busy it was, not by how many start times it listed."""
        ts = sorted(t for t in (_when(r.get("created_at")) for r in runs) if t)
        if len(ts) < 2:
            return
        secs = max(RATE_MIN_S, (ts[-1] - ts[0]).total_seconds())
        mid = ts[0] + (ts[-1] - ts[0]) / 2
        self.ledger.setdefault("rates", {}).setdefault(full, []).append([wc.iso(mid), (len(ts) - 1) / secs])

    def _jobs(self, full: str, run_id: int) -> Optional[list]:
        """Every job of the run, all pages; None when any page cannot be read, so
        an incomplete run is never taken as a sample."""
        jobs, total, page = [], None, 1
        while True:
            res = self.c.get(f"repos/{full}/actions/runs/{run_id}/jobs?filter=all&per_page=100"
                             + (f"&page={page}" if page > 1 else ""))
            if res is None or res.status != 200 or not isinstance(res.body, dict):
                return None
            got = res.body.get("jobs")
            if not isinstance(got, list):
                return None
            jobs += got
            total = res.body.get("total_count") if isinstance(res.body.get("total_count"), int) else len(jobs)
            if len(jobs) >= total or not got or page >= 10:
                break
            page += 1
        return jobs if len(jobs) >= total else None

    def plan_samples(self, budget_left: int, gql: bool = False, stretches: Optional[int] = None) -> list:
        """(repo row, picks) busiest first, at least 2 picks per sampled repo.
        A pick costs one jobs read; each repo also spends listing calls per month
        it samples (min(picks, months)): the month's first page, and for a month
        with more runs than one page holds, SAMPLE_STRETCHES evenly spaced pages.
        A repo whose every month is already counted above a page skips the first
        pages (`_known_month`), so its months cost the stretches alone.
        The collector falls back to what it read when the budget runs short.
        gql: jobs come through GraphQL, so a pick costs no budget call; the
        target is GQL_SAMPLE_TARGET, a busy month is listed at
        GQL_SAMPLE_STRETCHES points (`stretches` overrides), and each repo holds
        GQL_LABEL_RESERVE calls for its label reads."""
        rows = [r for r in self.ledger["repos"] if r["counts"]["total"]["value"] > 0]
        n_months = len(months_in(self.window))
        total = sum(r["counts"]["total"]["value"] for r in rows) or 1
        target = GQL_SAMPLE_TARGET if gql else min(SAMPLE_TARGET, budget_left)
        stretches = stretches or (GQL_SAMPLE_STRETCHES if gql else SAMPLE_STRETCHES)
        plan, cost = [], 0
        keys = [m[0] for m in months_in(self.window)]

        def pm(r: dict) -> int:  # listing calls a sampled month costs, at most
            if all((self._known_month(r["full_name"], k) or {}).get("value", 0) > PAGE for k in keys):
                return stretches
            return 1 + stretches if r["counts"]["total"]["value"] > PAGE * n_months else 1
        # each later repo's two picks are kept back from an earlier repo's share (up to half
        # the budget), so a busy first repo does not leave the next ones unsampled
        least = [2 + pm(r) * min(2, n_months) for r in rows]
        for i, r in enumerate(rows):
            later, kept = 0, 0
            for x in least[i + 1:]:
                if kept + x > budget_left // 2:
                    break
                kept += x
            later = kept
            picks = max(2, round(target * r["counts"]["total"]["value"] / total))
            per_month = pm(r)
            if gql:
                lab = min(picks, GQL_LABEL_RESERVE)
                m = min(picks, n_months)
                room = budget_left - later - cost
                if per_month * m + lab > room:
                    # fewer months listed, so the repos after this one keep their share
                    m = (room - lab) // per_month
                    if m < 1:
                        m, lab = 1, room - per_month
                    if lab < 2:  # one month's listings and two label reads at the least
                        break
                self._months_cap[r["full_name"]] = m
                plan.append((r, picks))
                cost += per_month * m + lab
                continue
            need = picks + per_month * min(picks, n_months)
            if cost + need > budget_left - later:
                left = budget_left - later - cost
                # listings cost per month sampled, not per pick: past one pick a month, every
                # call left reads jobs
                picks = left - per_month * n_months if left - per_month * n_months >= n_months \
                    else left // (1 + per_month)
                if picks < 2:
                    break
                need = picks + per_month * min(picks, n_months)
            plan.append((r, picks))
            cost += need
        return plan

    def _month_counts(self, full: str) -> dict:
        """The run counts read for a repo, by month ({} before any were read)."""
        return (self.ledger.get("month_counts") or {}).get(full) or {}

    def _known_month(self, full: str, key: str) -> Optional[dict]:
        """The month's run count read before the samples (the card counts, sling), if any."""
        f = self._month_counts(full).get(key)
        return None if f is None or f.get("evidence") == wc.EXCLUDED else f

    def samples(self) -> None:
        """Each sampled repo: its months listed first (the month's first page, and
        SAMPLE_STRETCHES evenly spaced pages in a month with more runs than a page),
        which gives every workflow's share of the runs; then the jobs read are
        split across the workflows by share, at least two for any workflow with
        WORKFLOW_MIN_SHARE of the runs, each workflow's runs spread over the
        months. A run's minutes depend most on its workflow, so a rare long
        workflow is read in proportion, never left to chance."""
        months = months_in(self.window)
        self.ledger.setdefault("month_counts", {})
        mix_all = self.ledger.setdefault("workflow_mix", {})
        # the busiest day's calls come out of the sample, so the whole run fits its budget
        gql = self._gql_ready()
        self._hold_back(gql)
        self._stretch_n = GQL_SAMPLE_STRETCHES if gql else SAMPLE_STRETCHES
        plan = self.plan_samples(max(0, self.c.remaining() - self._held), gql=gql)
        if gql and len(plan) < len([r for r in self.ledger["repos"] if r["counts"]["total"]["value"] > 0]):
            # the wider listings do not fit every repo: list as the REST path does, so the
            # budget the jobs reads left reaches more repos instead of more of a few
            self._stretch_n = SAMPLE_STRETCHES
            plan = self.plan_samples(max(0, self.c.remaining() - self._held), gql=True,
                                     stretches=SAMPLE_STRETCHES)
        counts_later: list = []  # GraphQL path: (repo, row, minute weight, share) for _count_workflows
        for row, picks in plan:
            full = row["full_name"]
            n = min(picks, len(months), self._months_cap.get(full, len(months)))
            pool = defaultdict(list)  # workflow -> [(month, run)]
            mix = mix_all.setdefault(full, {})
            # GraphQL path: the listings leave this repo's label reads their calls, so no
            # run is read through GraphQL without its own workflow's runner labels
            self._keep = min(picks, GQL_LABEL_RESERVE) if gql else 0
            for mi in _spread(len(months), n):
                key, ms, me = months[mi]
                known = self._known_month(full, key)
                if known is not None and known["value"] == 0 and known["evidence"] == wc.EXACT:
                    # counted at exactly 0: nothing to list (the month keeps its empty start times)
                    self.ledger.setdefault("clock", {}).setdefault(full, {}).setdefault(key, [])
                    continue
                if not self._can_list():
                    break
                if known is not None and known["value"] > PAGE:
                    # counted above a page already: the stretches list the month, and its
                    # first page would only have repeated the count
                    tc, runs = int(known["value"]), []
                else:
                    body = self._listing(full, ms, me, PAGE)
                    if body is None:
                        continue
                    tc = body.get("total_count")
                    if isinstance(tc, int) and key not in self.ledger["month_counts"].get(full, {}):
                        self.ledger["month_counts"].setdefault(full, {})[key] = _fig(_month_fig(tc))
                    runs = [r for r in body.get("workflow_runs") or [] if r.get("status") == "completed"]
                stretches = self._stretches(full, ms, me, tc, runs)
                seen = set()
                for st in stretches:
                    # in a sparse month the stretches overlap: a run two of them list is
                    # tallied and timed once (its rate point still counts the stretch whole)
                    fresh = []
                    for r in st:
                        if r.get("id") is None or r.get("id") not in seen:
                            fresh.append(r)
                            seen.add(r.get("id"))
                    self._tally_workflows(full, fresh)
                    # start times for the busiest day, and each stretch's own rate: no extra calls
                    self.ledger.setdefault("clock", {}).setdefault(full, {}).setdefault(key, []).extend(
                        [str(r["created_at"]), r.get("event"), r.get("head_sha"), r.get("updated_at"), _bot(r)]
                        for r in fresh if r.get("created_at"))
                    if len(stretches) > 1:
                        self._note_rate(full, st)
                    for r in fresh:
                        name = _wf_key(r)
                        mix.setdefault(key, {})[name] = mix.get(key, {}).get(name, 0) + 1
                        pool[name].append((key, r))
            self._keep = 0
            share = wc.workflow_shares(mix, self.ledger["month_counts"].get(full, {}))
            order = {w: self._spread_runs(v, len(v)) for w, v in pool.items()}
            done = defaultdict(int)
            mins = defaultdict(list)
            got = 0

            def read(name: str, k: int) -> int:
                n = 0
                for key, run in order[name][done[name]:done[name] + k]:
                    if not self._can():
                        break
                    done[name] += 1
                    jobs = self._jobs(full, run["id"])
                    if jobs is None:
                        continue
                    smp = _sample(row, key, run, jobs)
                    self.ledger["samples"].append(smp)
                    mins[name].append(sum(j["seconds"] for j in smp["jobs"]) / 60)
                    n += 1
                return n

            labels: dict = {}  # workflow -> runner labels by job name, from its REST label read

            def read_round(alloc: list) -> int:
                """One round's picks, in the order `read` takes them: GraphQL in
                batches where it is on, REST for the rest."""
                batch = []
                for name, k in alloc:
                    take = order[name][done[name]:done[name] + k]
                    done[name] += len(take)
                    batch += [(name, key, run) for key, run in take]
                n = 0
                for (name, key, run), (jobs, how) in zip(batch, self._read_batch(full, batch, labels)):
                    if jobs is None:
                        continue
                    smp = _sample(row, key, run, jobs, how)
                    self.ledger["samples"].append(smp)
                    mins[name].append(sum(j["seconds"] for j in smp["jobs"]) / 60)
                    n += 1
                return n

            avail = {w: len(v) for w, v in pool.items()}
            # a pilot of two reads per workflow, then the rest where the minutes are
            if gql:
                got += read_round(_allocate(share, avail, picks, pilot=True))
            else:
                for name, k in _allocate(share, avail, picks, pilot=True):
                    got += read(name, k)
            # the exact counts are paid out of this repo's own remaining jobs reads (at most
            # a quarter of them), never out of the reads planned for the repos after it. On
            # the GraphQL path a jobs read costs no budget call, so there is no pick to pay
            # with: the counts wait until every repo is sampled and take what budget is left.
            cap = WORKFLOW_COUNTS * WORKFLOW_COUNT_CALLS
            if gql:
                counts_later.append((full, row, _minute_weight(share, mins), share))
                spent = 0
            else:
                spare = (picks - sum(done.values())) // WORKFLOW_COUNT_SHARE
                spent = self._count_workflows(full, row, _minute_weight(share, mins), share, min(spare, cap))
            left = picks - sum(done.values()) - spent
            room = {w: avail[w] - done[w] for w in avail}
            if gql:
                got += read_round(_allocate(_read_weight(share, mins), room, left))
            else:
                for name, k in _allocate(_read_weight(share, mins), room, left):
                    got += read(name, k)
            row["sampled_runs"] = got
        for full, row, weight, share in counts_later:
            self._count_workflows(full, row, weight, share, WORKFLOW_COUNTS * WORKFLOW_COUNT_CALLS)
        self._note_jobs_read(gql)
        self.progress(f"read jobs for {len(self.ledger['samples'])} sampled runs ({self.c.spent} calls so far"
                      + (f"; GraphQL: {self.c.gql_requests} requests, {self.c.gql_points} points" if gql else "")
                      + ")")

    def _can_list(self) -> bool:
        """A listing call fits: the budget has a call past the label reads and the
        busiest day's calls held back."""
        return self.c.can_spend() and self.c.remaining() > self._keep + self._held

    # --- jobs through GraphQL ---------------------------------------------------
    def _gql_points_ok(self) -> bool:
        left = self.c.gql_remaining
        if left is not None and left < GQL_MIN_POINTS:
            self.c.gql_off = self.c.gql_off or f"GraphQL points ran low ({left} left this hour)"
            return False
        return self.c.gql_available()

    def _gql_ready(self) -> bool:
        """GraphQL can read this run's jobs: a client, never refused this run, and
        points to spare. Asks GraphQL its points first when nothing has yet (one
        request, no budget call): a refusal here sends the samples to REST before
        they are planned, so the REST plan is the one that runs."""
        if not self.c.gql_available():
            return False
        if self.c.gql_remaining is None:
            self.c.gql(GQL_PROBE, {})
        return self._gql_points_ok()

    def _suite_runs(self, node) -> Optional[list]:
        """Every check run of one suite node, later pages read by cursor (up to
        GQL_PAGES pages); None when any page cannot be read, so the run goes to
        REST rather than count as a sample with jobs missing."""
        cr = node.get("checkRuns") if isinstance(node, dict) else None
        if not isinstance(cr, dict) or not isinstance(cr.get("totalCount"), int):
            return None
        total, nodes, pages = cr["totalCount"], list(cr.get("nodes") or []), 1
        info = cr.get("pageInfo") or {}
        while len(nodes) < total and info.get("hasNextPage") and info.get("endCursor") and pages < GQL_PAGES:
            if not self._gql_points_ok():
                return None
            res = self.c.gql(GQL_SUITE_PAGE, {"id": node.get("id"), "after": info["endCursor"]})
            nd = res.body["data"].get("node") if res is not None else None
            cr = nd.get("checkRuns") if isinstance(nd, dict) else None
            if not isinstance(cr, dict) or not cr.get("nodes"):
                # a page that fails once fails for the next suite too: stop asking
                self.c.gql_off = self.c.gql_off or "a later page of a suite's check runs could not be read"
                return None
            nodes += cr["nodes"]
            info = cr.get("pageInfo") or {}
            pages += 1
        return nodes if len(nodes) >= total else None

    def _gql_suites(self, runs: list) -> dict:
        """{run id: [check run]} for the runs whose suites GraphQL answered in
        full, GQL_BATCH suites a request. A request that fails turns GraphQL off
        for the run; the runs it held are left out, for REST."""
        out = {}
        for i in range(0, len(runs), GQL_BATCH):
            part = runs[i:i + GQL_BATCH]
            if not self._gql_points_ok():
                break
            res = self.c.gql(GQL_SUITES, {"ids": [r["check_suite_node_id"] for r in part]})
            nodes = res.body["data"].get("nodes") if res is not None else None
            if not isinstance(nodes, list) or len(nodes) != len(part):
                if res is not None:
                    self.c.gql_off = self.c.gql_off or "a GraphQL batch came back without its suites"
                break
            for run, node in zip(part, nodes):
                got = self._suite_runs(node)
                if got is not None:
                    out[run["id"]] = got
        return out

    def _read_batch(self, full: str, batch: list, labels: dict) -> list:
        """(jobs or None, how read) for each (workflow, month, run) of the batch.
        The first run of each workflow not yet label-read (a rerun when there is
        one) is read through REST, for its jobs' runner labels; the rest through
        GraphQL, each job taking the labels its name had in that workflow's REST
        read (the workflow's commonest labels for a name it did not have); a
        workflow whose label read failed has its runs read through REST, or not
        at all when the budget is gone, never with another workflow's labels. The
        REST-read runs go in the GraphQL batch too: a job count that differs
        between the two (a suite missing a rerun's earlier attempts, say) turns
        GraphQL off and the run's samples go to REST. A run GraphQL cannot read
        whole is read through REST while the budget lasts."""
        out: list = [(None, "rest")] * len(batch)
        firsts: dict = {}
        for i, (name, _key, run) in enumerate(batch):
            if name in labels:
                continue
            j = firsts.get(name)
            if j is None or ((batch[j][2].get("run_attempt") or 1) <= 1 < (run.get("run_attempt") or 1)):
                firsts[name] = i
        for name, i in sorted(firsts.items(), key=lambda x: x[1]):
            if not self._can():
                continue
            self._reads["label_reads"] += 1
            jobs = self._jobs(full, batch[i][2]["id"])
            if jobs is None:
                continue
            out[i] = (jobs, "rest")
            labels[name] = _label_map(jobs)
        asked = [run for (_n, _k, run) in batch if run.get("check_suite_node_id")]
        suites = self._gql_suites(asked) if self.c.gql_available() and asked else {}
        for i in firsts.values():
            rest, rid = out[i][0], batch[i][2]["id"]
            if rest is not None and rid in suites and len(suites[rid]) != len(rest):
                self.c.gql_off = self.c.gql_off or (
                    f"GraphQL job counts disagree with REST ({len(suites[rid])} against {len(rest)} on one run)")
                suites = {}
                break
        for i, (name, _key, run) in enumerate(batch):
            if out[i][0] is not None:
                continue
            if run["id"] in suites and name in labels:
                # only its own workflow's labels: another's (or none) would misprice the
                # jobs and could drop the 6-hour limit on a GitHub-hosted runner
                out[i] = ([_job_of(n, labels[name]) for n in suites[run["id"]] if isinstance(n, dict)], "graphql")
            elif self._can():
                self._reads["rest_reads"] += 1
                out[i] = (self._jobs(full, run["id"]), "rest")
        return out

    def _note_jobs_read(self, gql: bool) -> None:
        """Which way the sampled runs' jobs were read, and what it cost, for the
        page's method list: a run whose GraphQL was refused or off read fewer runs."""
        via = sum(1 for s in self.ledger["samples"] if s.get("read") == "graphql")
        why = self.c.gql_off or (None if self.c.graphql is not None else "no GraphQL client")
        self.ledger["jobs_read"] = {
            "path": "graphql" if via else "rest", "why": why, "graphql_runs": via,
            "label_reads": self._reads["label_reads"], "rest_reads": self._reads["rest_reads"],
            "graphql_requests": self.c.gql_requests, "graphql_points": self.c.gql_points,
            "graphql_remaining": self.c.gql_remaining}

    @property
    def _held(self) -> int:
        return sum(self._hold.values())

    def _hold_back(self, plan_day: bool = True) -> None:
        """Hold the top workflow's dip, the week's and the busiest day's calls back
        from the samples: HOLD_SHARE of what is left at most, shared in proportion."""
        want = TOP_DIP + WEEK_CALLS + DAY_CALLS
        total = min(want, int(HOLD_SHARE * self.c.remaining()))
        week, day = WEEK_CALLS * total // want, DAY_CALLS * total // want
        top = total - week - day
        # the busiest day's own plan (its week ranking and the top weeks' days): as many top
        # weeks as fit DAY_HOLD_SHARE of the budget, one at the least. From the budget and the
        # month counts only, never the calls spent: a rerun answered from the cache holds the same
        # On the REST-only path a sampled run costs a call, so there the samples keep their
        # calls and the day takes the old share (and what the run leaves over), except for a
        # repo whose days are ranked by run numbers, which needs its whole plan to name a day.
        if plan_day or self._day_plan(1) >= PEAK_DISCOVERY + PEAK_VERIFY:
            room = int(DAY_HOLD_SHARE * self.c.budget) - TOP_DIP - WEEK_CALLS
            plan = [self._day_plan(k) for k in range(DAY_TOP_WEEKS, 0, -1)]
            fit = [n for n in plan if n <= room]
            day = max(DAY_CALLS, fit[0] if fit else plan[-1])
        self._hold = {"top": top, "week": week, "day": day}

    def _can(self) -> bool:
        """A call the samples may make: inside the budget and short of the calls held for the busiest day."""
        return self.c.can_spend() and self.c.remaining() > self._held

    # --- phase 3b: the busiest day -------------------------------------------
    def _day_parts(self, full: str, day: date) -> int:
        """Windows a day is read in: as many as a busy day (1.5x the month's average)
        needs to stay near DAY_FILL of the cap, from the repo's month count."""
        mc = self._month_counts(full)
        got = mc.get(day.strftime("%Y-%m"))
        if got is None:
            return 1
        busy = 1.5 * int(got["value"]) / 30.0
        return max(1, -(-int(busy) // int(DAY_FILL * wc.COUNT_CAP)))

    def _day_is_zero(self, full: str, day: date) -> bool:
        """True when every UTC month the local day touches was counted exactly at 0
        (a local day can reach into the UTC month before or after its own)."""
        mc = self._month_counts(full)
        a = datetime(day.year, day.month, day.day, tzinfo=self.tz)
        b = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=self.tz) - timedelta(seconds=1)
        keys = {a.astimezone(timezone.utc).strftime("%Y-%m"), b.astimezone(timezone.utc).strftime("%Y-%m")}
        for k in keys:
            got = mc.get(k)
            if not got or got["evidence"] != wc.EXACT or int(got["value"]) != 0:
                return False
        return True

    def count_days(self, days: list, repos: list, calls: int, used: Optional[list] = None) -> dict:
        """{'YYYY-MM-DD': {value, evidence}} for each local day (midnight to midnight
        in self.tz), summed over `repos`, in order, within `calls`. A day is read in
        windows (`_day_parts`), each split again while it reads at the cap, so its
        count is exact; a day the calls run out on is a floor, and counting stops."""
        reads = [0]

        def can() -> bool:
            # reads, not calls spent: a rerun answered from the cache counts the same days
            if reads[0] >= calls or not self.c.can_spend():
                return False
            reads[0] += 1
            if used is not None:
                used[0] += 1
            return True
        out = {}
        for day in days:
            a = datetime(day.year, day.month, day.day, tzinfo=self.tz)
            b = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=self.tz)
            figs = []
            for full in repos:
                if self._day_is_zero(full, day):
                    continue
                parts = self._day_parts(full, day)
                step = (b - a) / parts
                for p in range(parts):
                    lo = (a + p * step).astimezone(timezone.utc).replace(microsecond=0)
                    hi = ((a + (p + 1) * step).astimezone(timezone.utc) - timedelta(seconds=1)).replace(microsecond=0)
                    node = wc.count_tree(wc.Node(lo, hi), lambda n: self._count(full, "", n), can)
                    figs.append(node.figure())
            fig = wc.add(*figs) if figs else wc.Figure(0, wc.EXACT)
            if any(f.evidence == wc.EXCLUDED for f in figs):
                fig = wc.Figure(fig.value, wc.FLOOR)
            if fig.evidence != wc.EXACT:
                if fig.value:
                    out[day.isoformat()] = _fig(fig)
                break
            out[day.isoformat()] = _fig(fig)
        return out

    def _local_weeks(self, first: date, last: date) -> list:
        """The window's local weeks, Monday to Sunday, each a list of its days inside [first, last]."""
        out, d = [], first - timedelta(days=first.weekday())
        while d <= last:
            out.append([d + timedelta(days=k) for k in range(7) if first <= d + timedelta(days=k) <= last])
            d += timedelta(days=7)
        return [w for w in out if w]

    def _day_spans(self, full: str, first: date, last: date, reads: Optional[int] = None) -> list:
        """The window's local weeks; grouped DAY_SPAN_WEEKS at a time (the fewest that
        fit) only when `reads` cannot rank every week and count a week's days, and the
        month counts put the wider spans under the cap."""
        weeks = self._local_weeks(first, last)
        live = lambda sp: not all(self._day_is_zero(full, d) for d in sp)  # noqa: E731
        options = []
        for n in DAY_SPAN_WEEKS:
            spans = [sum(weeks[i:i + n], []) for i in range(0, len(weeks), n)]
            peak = max(((self._week_rate(full, sp) or 0) * len(sp) * 86400 for sp in spans), default=0)
            options.append((n, spans, n == 1 or (peak and peak < 0.5 * wc.COUNT_CAP), n == 1 or peak < 0.9 * wc.COUNT_CAP))
        # single weeks by default: a wider span over the best day has to be split before
        # the bound can stop, so it saves reads only where nothing can be proved anyway
        pick = next(sp for n, sp, _ok, _under in options if n == 1)
        if reads is not None and sum(1 for sp in pick if live(sp)) + 14 > reads:
            # short of reads: wider spans, while they still look under the cap
            for n, sp, _ok, under in sorted(options):
                if under and len(sp) < len(pick) and sum(1 for x in sp if live(x)) + 14 <= reads:
                    pick = sp
                    break
        return pick

    def local_days_range(self, a: date, b: date) -> tuple:
        """(start, end) UTC, whole seconds, end inclusive (GitHub's `created=a..b`
        holds both ends): local midnight starting day `a` to the second before local
        midnight after day `b`, so a DST day is 23 or 25 hours."""
        lo = datetime.combine(a, datetime.min.time(), tzinfo=self.tz).astimezone(timezone.utc)
        hi = datetime.combine(b + timedelta(days=1), datetime.min.time(), tzinfo=self.tz).astimezone(timezone.utc)
        return lo.replace(microsecond=0), (hi - timedelta(seconds=1)).replace(microsecond=0)

    def _week_rate(self, full: str, week: list) -> Optional[float]:
        """Runs a second the month counts give `week` (its days' months), or None unread."""
        mc = self._month_counts(full)
        rates = []
        for d in week:
            got = mc.get(d.strftime("%Y-%m"))
            if got is None:
                return None
            ndays = calendar.monthrange(d.year, d.month)[1]
            rates.append(int(got["value"]) / (ndays * 86400))
        return sum(rates) / len(rates) if rates else None

    def _day_rows(self) -> list:
        return sorted((r for r in self.ledger.get("repos") or [] if r["counts"]["total"]["value"] > 0),
                      key=lambda r: -r["counts"]["total"]["value"])

    def _day_plan(self, k: int) -> int:
        """Calls the busiest day is expected to take: one a week (two where a week
        may sit at the cap), then DAY_SPLITS splits when every week looks under the
        cap, else the commit-activity read and `k` top weeks' days at the busiest
        month's cost a day."""
        rows = self._day_rows()
        first, last = whole_days(self.window, self.now, self.tz)
        if not rows or first is None:
            return 0
        full = rows[0]["full_name"]
        weeks = [w for w in self._day_spans(full, first, last) if not all(self._day_is_zero(full, d) for d in w)]
        rank, capped = 0, False
        for w in weeks:
            runs = (self._week_rate(full, w) or 0) * len(w) * 86400
            capped = capped or runs >= 0.7 * wc.COUNT_CAP
            rank += 1 if runs < 0.7 * wc.COUNT_CAP or runs >= 2 * wc.COUNT_CAP else 2
        if not capped:
            return rank + DAY_SPLITS
        if any((self._week_rate(full, w) or 0) * len(w) * 86400 >= wc.COUNT_CAP for w in weeks):
            return PEAK_DISCOVERY + PEAK_VERIFY  # ranked by run numbers (`_peak_day`)
        cost = max([self._day_parts(full, d) for w in weeks for d in w] or [1])
        return rank + 1 + k * 7 * cost

    def busiest_day(self) -> None:
        """The busiest local day, weeks first (see DAY_TOP_WEEKS): every week
        counted (`_rank_weeks`); with every one exact, the branch and bound
        (`_bound_day`) proves the busiest day (`weeks_exact`); else the likeliest
        days (the top weeks' and GitHub's commit activity's) are counted exactly.
        Every repo is summed when that fits, else the busiest repo alone, and the
        ledger says so. The phase is the run's last and takes every call left,
        counted in reads (`Client.reads_left`: cached REST answers count as the
        calls they first cost), so a rerun answered from the cache reads the same. No sampled run is used: two
        seeds make the same requests and name the same day."""
        rows = self._day_rows()
        if not rows:
            return
        first, last = whole_days(self.window, self.now, self.tz)
        if first is None:
            return
        # the run's last phase: it takes every read left, counted as a first run would have
        # them (cached reads included), so a rerun answered from the cache reads the same
        calls = self.c.reads_left()
        self._hold["day"] = 0
        if calls <= 0:
            return
        names = [r["full_name"] for r in rows]
        weeks = self._day_spans(names[0], first, last, calls)
        live = [w for w in weeks if not all(self._day_is_zero(names[0], d) for d in w)]
        # every repo when a count of every week in each, and the splits, fit; else the busiest
        scope, repos = ("account", names) if len(names) > 1 and len(names) * (len(live) + DAY_SPLITS) <= calls \
            else ("repo" if len(names) > 1 else "account", names[:1])
        before = self.c.spent
        reads = [0]

        def can() -> bool:
            if reads[0] >= calls or not self.c.can_spend():
                return False
            reads[0] += 1
            return True
        spare = min(14, calls // 4)  # reads kept for a week's days if the ranking runs long

        def rank_can() -> bool:
            return reads[0] < calls - spare and can()
        big = any((self._week_rate(names[0], w) or 0) * len(w) * 86400 >= wc.COUNT_CAP
                  for w in self._local_weeks(first, last))
        if big:
            return self._peak_day(names, first, last, calls, reads, can, before)
        counts, score, exact_all = self._rank_weeks(weeks, repos, rank_can)
        got, proved, hints = {}, False, []
        ranked = sorted((w for w in weeks if score.get(w[0], 0) > 0), key=lambda w: (-score[w[0]], w[0]))
        if exact_all and counts:
            # the top week's days stay affordable if the bound cannot finish
            keep = sum(self._day_parts(f, d) for f in repos for d in ranked[0]) if ranked else 0
            best, singles = self._bound_day(counts, repos, can, calls - reads[0] - keep)
            got.update({d.isoformat(): {"value": n, "evidence": wc.EXACT} for d, n in singles.items()})
            proved = best is not None
        if not proved:
            if not exact_all:
                hints = self._commit_hints(repos[0], first, last, can)
            top = ranked[:DAY_TOP_WEEKS]
            if top and len(top[0]) > 7:
                # a span of weeks: its own weeks ranked first (a read each), the top one's days counted
                inner = self._local_weeks(top[0][0], top[0][-1])
                _c, sc, _e = self._rank_weeks(inner, repos[:1], can, split=False)
                top = sorted(inner, key=lambda w: (-sc.get(w[0], 0), w[0]))
            days = [d for d in dict.fromkeys(hints + [d for w in top for d in w])
                    if d.isoformat() not in got]
            got.update(self.count_days(days, repos, calls - reads[0], reads))
        exact = [(d, v["value"]) for d, v in got.items() if v["evidence"] == wc.EXACT]
        top = max(exact, key=lambda dv: (dv[1], [-ord(ch) for ch in dv[0]])) if exact else None
        self.ledger["busiest_day"] = {
            "tz": tz_key(self.tz), "scope": scope, "repo": repos[0] if scope == "repo" else None,
            "repos": len(repos), "candidates": len(got), "calls": self.c.spent - before, "reads": reads[0],
            "scanned_month": None, "weeks_ranked": len(score), "weeks_counted": sum(1 for _ in counts),
            "span_days": max((len(w) for w in weeks), default=0),
            # every week counted exactly and the day proved by the branch and bound: no busier day can hide
            "weeks_exact": proved, "hints": [d.isoformat() for d in hints],
            "counted": [dict(v, day=d) for d, v in got.items()],
            "best": {"day": top[0], "value": top[1]} if top else None}
        self.progress(f"counted {len(score)} weeks and {len(got)} days for the busiest day "
                      f"({self.c.spent} calls so far)")

    def _snapshot(self, full: str, midnight: date, can) -> Optional[dict]:
        """{workflow id: newest run number} over one page of the newest runs created
        before local midnight starting `midnight` (the first row per workflow: GitHub
        lists newest first). {} without a call when the PEAK_SNAPSHOT_S before it lie
        in months counted at zero; None when the read failed or the calls ran out.
        Read once per repo and midnight: the months and the busiest day share it."""
        end = self._bound_utc(midnight)
        lo = (end - timedelta(seconds=PEAK_SNAPSHOT_S)).replace(microsecond=0)
        hi = (end - timedelta(seconds=1)).replace(microsecond=0)
        mc = self._month_counts(full)
        zero = lambda t: (mc.get(t.strftime("%Y-%m")) or {}).get("evidence") == wc.EXACT \
            and int(mc[t.strftime("%Y-%m")]["value"]) == 0  # noqa: E731
        if (full, end) not in self._snaps and zero(lo) and zero(hi):
            return {}
        return self._snapshot_at(full, end, can)

    def _snapshot_at(self, full: str, end: datetime, can) -> Optional[dict]:
        """`_snapshot` at the UTC instant `end` (whole seconds): the newest runs created
        before it. Read once per repo and instant."""
        if (full, end) in self._snaps:
            return self._snaps[(full, end)]  # read for the months already: no call twice
        hi = end - timedelta(seconds=1)
        if not can():
            return None
        # the newest PAGE runs before midnight, however far back (a quiet repo's last
        # hours may hold none); the zero months above are only a shortcut
        body = self._listing(full, (end - timedelta(days=SNAPSHOT_REACH_DAYS)).replace(microsecond=0), hi, PAGE)
        if body is None:
            return None
        out: dict = {}
        for r in body.get("workflow_runs") or []:
            wid, n = r.get("workflow_id"), r.get("run_number")
            if isinstance(wid, int) and isinstance(n, int) and wid not in out:
                out[wid] = n
        self._snaps[(full, end)] = out
        return out

    def _bound_utc(self, midnight: date) -> datetime:
        """Local midnight starting `midnight`, in UTC whole seconds."""
        return datetime.combine(midnight, datetime.min.time(), tzinfo=self.tz).astimezone(timezone.utc).replace(microsecond=0)

    def _number_at(self, full: str, wid: int, at: datetime, can) -> Optional[int]:
        """One workflow's newest run number before the UTC instant `at` (0 with no
        run in the SNAPSHOT_REACH_DAYS before it); None when the read failed or the
        calls ran out."""
        if not can():
            return None
        end = at - timedelta(seconds=1)
        res = self.c.get(f"repos/{full}/actions/workflows/{wid}/runs?created="
                         f"{wc.created_range(end - timedelta(days=SNAPSHOT_REACH_DAYS), end)}&per_page=1")
        if res is None or res.status != 200 or not isinstance(res.body, dict):
            return None
        rows = res.body.get("workflow_runs") or []
        n = rows[0].get("run_number") if rows else 0
        return n if isinstance(n, int) else None

    def _months_by_counters(self, full: str, can) -> Optional[dict]:
        """{month: Figure} for a repo past the count cap, from run-number counters: a
        snapshot (`_snapshot_at`) at each UTC month boundary, and each month the sum
        over workflows of the rise in their newest run number across it. A workflow
        missing from a boundary's page is looked up there (`_number_at`), busiest
        first, MONTH_FILL_CALLS at most, else interpolated by time between the
        boundaries that saw it. Estimates: a re-run adds no run number, and a workflow
        no snapshot saw adds nothing. A month the counters put under MONTH_EXACT_FILL
        of the cap is counted exactly instead (one call), the counter kept beside it
        as `proxy`. Months are UTC calendar months, as everywhere month_counts is read,
        the first from the window's start and the last to now. None when a snapshot
        could not be read: the caller counts the months another way. No seed enters."""
        # the window's own ends (its first hours and today's runs included), and each
        # UTC month start inside it: one segment per window month, the same months
        # (`months_in`) every other reader of month_counts uses
        start = self.window["start"].astimezone(timezone.utc).replace(microsecond=0)
        stop = (min(self.window["end"], self.now).astimezone(timezone.utc) + timedelta(seconds=1)).replace(microsecond=0)
        months = months_in(self.window)
        keys = [m[0] for m in months]
        bounds = [start] + [b for b in (ms.astimezone(timezone.utc).replace(microsecond=0) for _k, ms, _me in months[1:])
                            if start < b < stop] + [stop]
        if len(bounds) - 1 != len(keys):
            return None
        # the year's ends first: a repo whose average month sits well under the cap
        # counts its months exactly, a call each, for less than the snapshots cost
        ends = [self._snapshot_at(full, b, can) for b in (bounds[0], bounds[-1])]
        if any(e is None for e in ends):
            return None
        year = sum(max(0, n - ends[0].get(w, 0)) for w, n in ends[1].items())
        if year < COUNTER_MIN_MONTH * wc.COUNT_CAP * (len(bounds) - 1):
            return None
        snaps = []
        for b in bounds:
            got = self._snapshot_at(full, b, can)
            if got is None:
                return None
            snaps.append(dict(got))
        wids = sorted({w for sn in snaps for w in sn})
        t = [b.timestamp() for b in bounds]

        def rate(w):  # runs a second between the first and last boundary that saw w
            seen = [i for i, sn in enumerate(snaps) if w in sn]
            if len(seen) < 2:
                return snaps[seen[0]][w] / max(1.0, t[seen[0]] - t[0]) if seen else 0.0
            return (snaps[seen[-1]][w] - snaps[seen[0]][w]) / max(1.0, t[seen[-1]] - t[seen[0]])
        # look up the busiest workflows where a page missed them: every boundary after the
        # first that saw one, and the one before it (0 there: it started in that month)
        holes = []
        for w in wids:
            seen = [i for i, sn in enumerate(snaps) if w in sn]
            if seen[0] > 0:
                holes.append((-rate(w), seen[0] - 1, w))
            holes += [(-rate(w), i, w) for i in range(seen[0] + 1, len(snaps)) if w not in snaps[i]]
        filled = 0
        for _r, i, w in sorted(holes):
            if filled >= MONTH_FILL_CALLS:
                break
            n = self._number_at(full, w, bounds[i], can)
            filled += 1
            if n is None:
                break
            if n == 0 and (i + 1 >= len(snaps) or w not in snaps[i + 1]):
                continue  # no run in reach before this boundary and none seen after it
            if n == 0 and i + 1 < len(snaps) and all(w not in sn for sn in snaps[:i]):
                # no run listed before this boundary: a workflow new in the month, or one
                # whose earlier runs GitHub no longer lists. Its runs listed in the month
                # are what the month gets (one call), never its whole run number.
                node = wc.Node(bounds[i], bounds[i + 1] - timedelta(seconds=1))
                reads = [0]

                def fill_can() -> bool:
                    nonlocal filled
                    if reads[0] >= MONTH_NEW_READS or filled >= MONTH_FILL_CALLS or not can():
                        return False
                    reads[0] += 1
                    filled += 1
                    return True
                wc.count_tree(node, lambda nd, w=w: self._count(full, "", nd, w), fill_can)
                if node.reading is None:
                    continue
                # past the cap and not split under it: at least what was proved
                n = max(0, snaps[i + 1][w] - node.floor())
            snaps[i][w] = n
        for w in wids:  # what is still missing: by time between the boundaries that saw w
            seen = [i for i, sn in enumerate(snaps) if w in sn]
            for i in range(seen[0] + 1, seen[-1]):
                if w not in snaps[i]:
                    a = max(j for j in seen if j < i)
                    b = min(j for j in seen if j > i)
                    f = (t[i] - t[a]) / (t[b] - t[a])
                    snaps[i][w] = round(snaps[a][w] + f * (snaps[b][w] - snaps[a][w]))
        # each workflow's runs over the window, summed the same way as the months: the
        # top workflow is ranked by them, at no call
        self._rises[full] = {w: sum(max(0, snaps[i + 1][w] - snaps[i][w]) for i in range(len(snaps) - 1)
                                    if w in snaps[i] and w in snaps[i + 1]) for w in wids}
        out = {}
        for i in range(len(bounds) - 1):
            # a workflow missing at either end adds nothing: its number there is unknown
            n = sum(max(0, snaps[i + 1][w] - snaps[i][w]) for w in snaps[i].keys() & snaps[i + 1].keys())
            fig = wc.Figure(n, wc.ESTIMATE if n else wc.FLOOR)
            if n < MONTH_EXACT_MAX * wc.COUNT_CAP:
                # under the cap, or near it: the month read (and its two halves) may be exact
                node = wc.Node(bounds[i], bounds[i + 1] - timedelta(seconds=1))
                node.reading = self._count(full, "", node) if can() else None
                if node.reading is not None and node.capped:
                    halves = node.split()
                    for h in halves:
                        h.reading = self._count(full, "", h) if can() else None
                if node.reading is not None:
                    self._month_floor.setdefault(full, {})[keys[i]] = node.floor()
                if node.reading is not None and node.figure().evidence == wc.EXACT:
                    fig = node.figure()
                elif node.reading is not None and node.floor() > n:
                    fig = wc.Figure(node.floor(), wc.ESTIMATE)  # never below what the reads proved
            out[keys[i]] = (fig, n)
        self._month_proxy[full] = {k: n for k, (_f, n) in out.items()}
        return {k: f for k, (f, _n) in out.items()}

    def peak_by_counters(self, full: str, first: date, last: date, can,
                         refine: int = PEAK_REFINE, discovery: int = PEAK_DISCOVERY) -> list:
        """Local days ranked likeliest busiest first by the run-number proxy
        (`staged_peak` over `_snapshot`s). [] when a snapshot could not be read:
        a schedule with a hole ranks nothing."""
        segs, d = [], first
        while d <= last:
            nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
            segs.append((min(nxt, last + timedelta(days=1)) - d).days)
            d = nxt
        bounds = peak_bounds(segs)
        if not bounds:
            return []
        snaps: dict = {}
        failed = [False]

        def at(off: int) -> dict:
            if off not in snaps:
                got = None if failed[0] else self._snapshot(full, first + timedelta(days=off), can)
                if got is None:
                    failed[0] = True
                snaps[off] = got or {}
            return snaps[off]

        def delta(a: int, b: int) -> int:
            x, y = at(a), at(b)
            return sum(max(0, y[w] - x[w]) for w in x.keys() & y.keys())
        days, _used = staged_peak(bounds, delta, discovery, refine)
        if failed[0]:
            return []
        return [first + timedelta(days=off) for _s, off in days]

    def _peak_day(self, names: list, first: date, last: date, calls: int, reads: list, can, before: int) -> None:
        """The busiest day of a repo too big to count every week: its days ranked by
        run numbers (`peak_by_counters`, on the busiest repo), the top one counted
        exactly, then the next while the calls last; with every ranked day counted and
        calls left, a wider ranking (PEAK_WIDEN) puts forward more days to count. Only
        exact counts are kept; the page says "Biggest day we found" (never certified)."""
        full = names[0]
        ranked = self.peak_by_counters(full, first, last, can)
        got = self.count_days(ranked, [full], calls - reads[0], reads) if ranked else {}
        whole = bool(ranked) and len(got) == len(ranked) and all(v["evidence"] == wc.EXACT for v in got.values())
        for refine, discovery in PEAK_WIDEN:
            if not whole or reads[0] >= calls:
                break
            wider = self.peak_by_counters(full, first, last, can, refine, discovery)
            new = [d for d in wider if d.isoformat() not in got]
            more = self.count_days(new, [full], calls - reads[0], reads) if new else {}
            got.update(more)
            ranked = list(dict.fromkeys(ranked + wider))
            whole = bool(wider) and len(more) == len(new) and all(v["evidence"] == wc.EXACT for v in more.values())
        exact = [(d, v["value"]) for d, v in got.items() if v["evidence"] == wc.EXACT]
        top = max(exact, key=lambda dv: (dv[1], [-ord(ch) for ch in dv[0]])) if exact else None
        scope = "repo" if len(names) > 1 else "account"
        self.ledger["busiest_day"] = {
            "tz": tz_key(self.tz), "scope": scope, "repo": full if scope == "repo" else None,
            "repos": 1, "candidates": len(got), "calls": self.c.spent - before, "reads": reads[0],
            "scanned_month": None, "method": "run-numbers", "weeks_exact": False,
            "ranked_days": len(ranked),
            "counted": [dict(v, day=d) for d, v in got.items()],
            "best": {"day": top[0], "value": top[1]} if top else None}
        self.progress(f"ranked days by run numbers and counted {len(exact)} exactly ({self.c.spent} calls so far)")

    def _count_span(self, repos: list, a: date, b: date, can) -> Optional[int]:
        """Runs from local day `a` through `b` over `repos`, one read each; None when a
        read failed, was refused or reached the cap."""
        lo, hi = self.local_days_range(a, b)
        n = 0
        for full in repos:
            if all(self._day_is_zero(full, a + timedelta(days=k)) for k in range((b - a).days + 1)):
                continue
            if not can():
                return None
            got = self._count(full, "", wc.Node(lo, hi))
            if got is None or got >= wc.COUNT_CAP:
                return None
            n += got
        return n

    def _exact_span(self, repos: list, a: date, b: date, can) -> Optional[int]:
        """Like `_count_span`, but a read at the cap (a spike in a quiet repo's week) is
        halved until exact, WEEK_SPLIT_READS reads a repo at most; None when not exact."""
        lo, hi = self.local_days_range(a, b)
        n = 0
        for full in repos:
            if all(self._day_is_zero(full, a + timedelta(days=k)) for k in range((b - a).days + 1)):
                continue
            used = [0]

            def mine() -> bool:
                if used[0] >= WEEK_SPLIT_READS or not can():
                    return False
                used[0] += 1
                return True
            node = wc.count_tree(wc.Node(lo, hi), lambda nd, f=full: self._count(f, "", nd), mine)
            fig = node.figure()
            if fig.evidence != wc.EXACT:
                self._floor[a] = n + int(fig.value)  # what the reads proved, for the week's rank
                return None
            n += int(fig.value)
        return n

    def _rank_weeks(self, weeks: list, repos: list, can, split: bool = True) -> tuple:
        """({first day: (exact runs, last day)}, {first day: runs a second}, every week exact). Each
        week is counted in one read a repo; a week at the cap (or one the month
        counts put past twice the cap, not read whole) is ranked by `_probe_week`
        on the busiest repo instead. Weeks whose months were counted at zero cost nothing."""
        counts, score, exact = {}, {}, True
        self._floor: dict = {}
        for w in weeks:
            if all(self._day_is_zero(f, d) for f in repos for d in w):
                counts[w[0]], score[w[0]] = (0, w[-1]), 0.0
                continue
            lo, hi = self.local_days_range(w[0], w[-1])
            secs = (hi - lo).total_seconds() + 1
            r = self._week_rate(repos[0], w)
            n = None
            if exact and (r is None or r * secs < 2 * wc.COUNT_CAP):  # may be under the cap: count it
                n = self._exact_span(repos, w[0], w[-1], can) if split else self._count_span(repos, w[0], w[-1], can)
                if n is None and not split:  # at the cap: it holds at least that many
                    self._floor[w[0]] = wc.COUNT_CAP
            if n is not None:
                counts[w[0]], score[w[0]] = (n, w[-1]), n / secs
                continue
            if exact and not can():
                break
            exact = False
            got = self._probe_week(repos[0], w, r, can) if split else None
            # a week read whole at the cap is known to hold at least that many: a quiet
            # repo's spike week ranks by it, wherever in the week the probe looked
            floor = self._floor.pop(w[0], 0) / secs
            if got is not None or floor:
                score[w[0]] = max(got or 0.0, floor)
        if len(score) < len(weeks):
            exact = False
        return (counts if exact else {}), score, exact

    def _bound_day(self, counts: dict, repos: list, can, limit: int) -> tuple:
        """((day, runs) of the busiest day or None, {day: runs} of every single day
        resolved on the way), from exact week counts: the largest exact interval is
        split at a day boundary, its left half read (one read a repo) and its right
        half the parent less the left, until the largest interval is a single day,
        which no other day can beat. None when `limit` reads are used first."""
        heap = [(-n, a, b) for a, (n, b) in counts.items() if n > 0]
        heapq.heapify(heap)
        singles: dict = {}
        used = [0]

        def capped() -> bool:
            if used[0] >= limit:
                return False
            if not can():
                return False
            used[0] += 1
            return True
        while heap:
            neg, a, b = heapq.heappop(heap)
            if a == b:
                singles[a] = -neg  # a one-day week (the window's clipped ends) is a single too
                return (a, -neg), singles
            mid = a + timedelta(days=((b - a).days + 1) // 2 - 1)
            left = self._count_span(repos, a, mid, capped)
            if left is None:
                return None, singles
            right = -neg - left
            for (x, y, n) in ((a, mid, left), (mid + timedelta(days=1), b, right)):
                if x == y:
                    singles[x] = n
                heapq.heappush(heap, (-n, x, y))
        return None, singles

    def _commit_hints(self, full: str, first: date, last: date, can) -> list:
        """GitHub's commit activity on the default branch (one read): its DAY_HINTS
        busiest days (UTC days, taken as the local day of their noon), busiest
        first, inside the window. [] when GitHub is still computing it (202) or
        answers anything else: never asked twice."""
        if not can():
            return []
        res = self.c.get(f"repos/{full}/stats/commit_activity")
        if res is None or res.status != 200 or not isinstance(res.body, list):
            return []
        days = []
        for wk in res.body:
            if not isinstance(wk, dict) or not isinstance(wk.get("week"), int):
                continue
            for i, n in enumerate(wk.get("days") or []):
                if isinstance(n, int) and n > 0:
                    t = datetime.fromtimestamp(wk["week"], timezone.utc) + timedelta(days=i, hours=12)
                    d = t.astimezone(self.tz).date()
                    if first <= d <= last:
                        days.append((n, d))
        days.sort(key=lambda nd: (-nd[0], nd[1]))
        return [d for _n, d in days[:DAY_HINTS]]

    def _probe_week(self, full: str, week: list, rate: Optional[float], can) -> Optional[float]:
        """Runs a second in one window of `week`: WEEK_PROBE_FILL of the cap at the
        month's rate, centred on Thursday noon local (the week's middle day when it
        has no Thursday), read again at half width when it reads at the cap."""
        mid = week[min(3, len(week) - 1)] if week[0].weekday() == 0 else week[len(week) // 2]
        centre = datetime.combine(mid, datetime.min.time(), tzinfo=self.tz) + timedelta(hours=12)
        width = 86400.0 if not rate else max(float(RATE_MIN_S), min(86400.0, WEEK_PROBE_FILL * wc.COUNT_CAP / rate))
        secs = width
        for _ in range(2):
            if not can():
                return None
            lo = (centre - timedelta(seconds=width / 2)).astimezone(timezone.utc).replace(microsecond=0)
            hi = (centre + timedelta(seconds=width / 2)).astimezone(timezone.utc).replace(microsecond=0)
            n = self._read_range(full, lo, hi)
            if n is None:
                return None
            secs = (hi - lo).total_seconds() + 1
            if n < wc.COUNT_CAP or width <= RATE_MIN_S:
                return n / secs
            width = max(float(RATE_MIN_S), width / 2)
        return wc.COUNT_CAP / secs

    # --- phase 3c: the week, from days counted exactly -------------------------
    def week_days(self, first: date, last: date) -> list:
        """Rounds of local days to count, each round one day of every weekday: the
        days of each weekday are cut into WEEK_ROUNDS stretches, and one day is drawn
        at random from each (seeded), so a weekday's days spread across the window."""
        rng = random.Random(f"week-{self.seed}")
        by = {k: [] for k in range(7)}
        d = first
        while d <= last:
            by[d.weekday()].append(d)
            d += timedelta(days=1)
        picks = {}
        for k, days in by.items():
            n = len(days)
            if n < WEEK_ROUNDS:
                return []
            cuts = [days[n * i // WEEK_ROUNDS: n * (i + 1) // WEEK_ROUNDS] for i in range(WEEK_ROUNDS)]
            picks[k] = [rng.choice(c) for c in cuts]
            rng.shuffle(picks[k])  # a round is never all early or all late in the window
        return [[picks[k][r] for k in range(7)] for r in range(WEEK_ROUNDS)]

    def _week_parts(self, full: str, day: date, lo_h: int, hi_h: int) -> int:
        """Reads a window of a day starts in: the day's (`_day_parts`) by its hours. A
        whole day (a busy account's) is sized to its month's average day at
        WEEK_BUSY_FILL of the cap: a day past it is split further when read."""
        if hi_h - lo_h == 24:
            got = self._month_counts(full).get(day.strftime("%Y-%m"))
            avg = int(got["value"]) / 30.0 if got else 0
            return max(1, -(-int(avg) // int(WEEK_BUSY_FILL * wc.COUNT_CAP)))
        return max(1, round(self._day_parts(full, day) * (hi_h - lo_h) / 24 + 0.49))

    def _week_cost(self, day: date, repos: list, windows: tuple = WEEK_WINDOWS) -> int:
        """Calls a day's windows are expected to take across `repos`."""
        return sum(self._week_parts(full, day, lo, hi) for full in repos if not self._day_is_zero(full, day)
                   for lo, hi in windows)

    def week_sample(self) -> None:
        """The week's shape from days counted exactly: WEEK_ROUNDS rounds of one day
        per weekday (`week_days`), each day read in three local windows (WEEK_WINDOWS:
        midnight to 6am, 6am to 10pm, 10pm to midnight), every window split under the
        count cap as the busiest day's are. Every repo is counted when two rounds fit
        that way, else the busiest repo. Only whole rounds are kept; under
        WEEK_MIN_ROUNDS nothing is, and the page names no weekday, night or weekend.
        A busy account (`we.busy`) shows the weekend share only, so its days are read
        whole (one window, WEEK_BUSY_WINDOWS): a third of the calls or less."""
        rows = sorted((r for r in self.ledger["repos"] if r["counts"]["total"]["value"] > 0),
                      key=lambda r: -r["counts"]["total"]["value"])
        # what the samples left over goes to the busiest day first (the calls held for its
        # plan); the week takes up to WEEK_CALLS of the rest, or what its two rounds need when more
        left = self.c.remaining() - self._hold["day"]
        self._hold["week"] = 0
        first, last = whole_days(self.window, self.now, self.tz)
        if not rows or first is None or left <= 0:
            return
        rounds = self.week_days(first, last)
        if not rounds:
            return
        names = [r["full_name"] for r in rows]
        windows = WEEK_BUSY_WINDOWS if we.busy(self.ledger) else WEEK_WINDOWS
        need = lambda repos: sum(self._week_cost(d, repos, windows)  # noqa: E731
                                 for rnd in rounds[:WEEK_MIN_ROUNDS] for d in rnd)
        scope, repos = ("account", names) if need(names) <= min(WEEK_CALLS, left) else ("repo", names[:1])
        calls = min(left, max(WEEK_CALLS, need(repos)))
        if need(repos) > calls:
            return  # two whole rounds do not fit: fewer stats rather than noisy ones
        reads = [0]

        def can() -> bool:
            # reads, not calls spent: a rerun answered from the cache reads the same days
            if reads[0] >= calls or not self.c.can_spend():
                return False
            reads[0] += 1
            return True
        kept = []
        for rnd in rounds:
            if reads[0] + sum(self._week_cost(d, repos, windows) for d in rnd) > calls:
                break  # a round that cannot finish is not started
            got = []
            for day in rnd:
                parts = []
                for lo_h, hi_h in windows:
                    a = datetime.combine(day, datetime.min.time(), tzinfo=self.tz) + timedelta(hours=lo_h)
                    b = datetime.combine(day, datetime.min.time(), tzinfo=self.tz) + timedelta(hours=hi_h)
                    figs = []
                    for full in repos:
                        if self._day_is_zero(full, day):
                            continue
                        n = self._week_parts(full, day, lo_h, hi_h)
                        step = (b - a) / n
                        for p in range(n):
                            lo = (a + p * step).astimezone(timezone.utc).replace(microsecond=0)
                            hi = ((a + (p + 1) * step).astimezone(timezone.utc)
                                  - timedelta(seconds=1)).replace(microsecond=0)
                            node = wc.count_tree(wc.Node(lo, hi), lambda nd, f=full: self._count(f, "", nd), can)
                            figs.append(node.figure())
                    fig = wc.add(*figs) if figs else wc.Figure(0, wc.EXACT)
                    if fig.evidence != wc.EXACT or any(f.evidence != wc.EXACT for f in figs):
                        parts = None
                        break
                    parts.append(int(fig.value))
                if parts is None:
                    break
                got.append([day.isoformat()] + parts)
            if len(got) < len(rnd):
                break  # a round the calls ran out in is left out whole
            kept += got
        if len(kept) < WEEK_MIN_ROUNDS * 7:
            return
        self.ledger["week"] = {"tz": tz_key(self.tz), "scope": scope, "repos": repos,
                               "repo": repos[0] if scope == "repo" else None, "days": kept,
                               "calls": reads[0], "windows": [list(w) for w in windows]}
        self.progress(f"counted {len(kept)} days for the week's shape ({self.c.spent} calls so far)")

    # --- phase 2d: PR open-to-merge times and sizes (GraphQL only) -----------
    def ci_blocker(self) -> None:
        """For BLOCKER_PRS merged PRs of the window, the most recently updated first: when each merged, its
        last approval before the merge, and when the last check run on its head commit
        finished before the merge. Only those three times are kept: never a title, number,
        author or check name. Without GraphQL, or when no request answers, nothing is kept."""
        if not self.c.gql_available():
            return
        scopes = (self.ledger.get("prs") or {}).get("scopes") or self._pr_scopes()
        if not scopes:
            return
        rng = f"merged:{wc.iso(self.window['start'])}..{wc.iso(self.window['end'])}"
        query = ("query($q: String!, $after: String) { rateLimit { cost remaining } "
                 f"s0: search(query: $q, type: ISSUE, first: {BLOCKER_PART}, after: $after) {{ "
                 "pageInfo { hasNextPage endCursor } nodes { ... on PullRequest { mergedAt "
                 f"reviews(states: APPROVED, last: {BLOCKER_REVIEWS}) {{ nodes {{ submittedAt }} }} "
                 f"commits(last: 1) {{ nodes {{ commit {{ checkSuites(first: {BLOCKER_SUITES}) {{ pageInfo {{ hasNextPage }} nodes {{ "
                 "checkRuns(first: 100, filterBy: {status: COMPLETED}) { pageInfo { hasNextPage } "
                 "nodes { completedAt } } } } } } } } } } }")
        got, asked = [], 0
        for sc in scopes:
            after = None
            while len(got) < BLOCKER_PRS and asked < BLOCKER_REQUESTS and self.c.gql_available():
                asked += 1
                res = self.c.gql(query, {"q": f"is:pr is:merged {sc} {rng} sort:updated-desc",
                                         **({"after": after} if after else {})}, cache=True, soft=True)
                body = res.body if res is not None and isinstance(res.body, dict) else {}
                part = (body.get("data") or {}).get("s0") if isinstance(body.get("data"), dict) else None
                if not isinstance(part, dict) or not isinstance(part.get("nodes"), list):
                    continue
                for n in part["nodes"]:
                    if isinstance(n, dict) and n.get("mergedAt"):
                        got.append(_blocker_times(n))
                page = part.get("pageInfo") or {}
                if not page.get("hasNextPage") or not page.get("endCursor") or not part["nodes"]:
                    break
                after = page["endCursor"]
        if got:
            self.ledger["ci_blocker"] = {"prs": got[:BLOCKER_PRS], "requests": asked}

    def pr_stats(self) -> None:
        """Merged PRs' open and merge times and lines changed, from GraphQL search:
        for every month (and search scope), the PR_PAGE most recently merged, PR_PART
        a request, each request asked up to PR_TRIES times (GitHub's search over PR
        sizes can time out), PR_STATS_REQUESTS requests at most. A month whose pages
        could not all be read is named missing; PR_STATS_FAILS failures in all, or a
        refusal, end the reads. Such a failure never turns GraphQL off for the jobs
        reads, and spends no REST call. Only times, sizes, numbers and repos are
        kept: never a title or an author. A month merged_prs counted at exactly 0 is
        not asked. Without GraphQL, nothing is read and the stats stay off the page.
        Needs no login: without one, nothing is cached."""
        if not self.c.gql_available():
            return
        scopes = (self.ledger.get("prs") or {}).get("scopes") or self._pr_scopes()
        if not scopes:
            return
        months = months_in(self.window)
        query = ("query($q: String!, $after: String) { rateLimit { cost remaining } "
                 f"s0: search(query: $q, type: ISSUE, first: {PR_PART}, after: $after) {{ issueCount "
                 "pageInfo { hasNextPage endCursor } nodes { ... on PullRequest "
                 "{ number title createdAt mergedAt additions deletions repository { nameWithOwner } } } } }")
        prs, asked, fails = [], 0, 0
        titles = {}  # (repo, number) -> title; only the biggest PR's is kept
        read = defaultdict(int)  # month -> scope searches read whole
        counted = (self.ledger.get("prs") or {}).get("months") or {}
        for key, ms, me in months:
            f = counted.get(key)
            if f and f["value"] == 0 and f["evidence"] == wc.EXACT:
                read[key] += len(scopes)  # no PR merged that month (merged_prs): read whole, unasked
                continue
            for sc in scopes:
                q = f"is:pr is:merged {sc} merged:{wc.iso(ms)}..{wc.iso(me)}"
                got, after, whole = [], None, False
                while len(got) < PR_PAGE:
                    data = None
                    for _try in range(PR_TRIES):
                        if asked >= PR_STATS_REQUESTS or fails >= PR_STATS_FAILS or not self.c.gql_available():
                            break
                        asked += 1
                        # GraphQL points, no budget call; a refusal turns GraphQL off for the run,
                        # a timeout does not (soft)
                        # the first page has no cursor: `after` is left out, never sent empty
                        res = self.c.gql(query, {"q": q, **({"after": after} if after else {})},
                                         cache=True, soft=True)
                        body = res.body if res is not None and isinstance(res.body, dict) else {}
                        part = (body.get("data") or {}).get("s0") if isinstance(body.get("data"), dict) else None
                        if isinstance(part, dict) and isinstance(part.get("nodes"), list):
                            data = part
                            break
                        fails += 1
                    if data is None:
                        break
                    for n in data["nodes"]:
                        if isinstance(n, dict) and n.get("createdAt") and n.get("mergedAt"):
                            got.append([n["createdAt"], n["mergedAt"], int(n.get("additions") or 0),
                                        int(n.get("deletions") or 0), int(n.get("number") or 0),
                                        (n.get("repository") or {}).get("nameWithOwner") or ""])
                            if isinstance(n.get("title"), str):
                                titles[(got[-1][5], got[-1][4])] = n["title"]
                    page = data.get("pageInfo") or {}
                    if not page.get("hasNextPage") or not page.get("endCursor") or not data["nodes"]:
                        whole = True
                        break
                    after = page["endCursor"]
                else:
                    whole = True  # PR_PAGE read: the month's most recent are all in
                prs += got[:PR_PAGE]
                if whole:
                    read[key] += 1
        if prs:
            keys = [k for k, _ms, _me in months]
            whole = [k for k in keys if read[k] >= len(scopes)]
            self.ledger["pr_stats"] = {"prs": prs, "requests": asked, "all_months": len(whole) == len(keys),
                                       "per_month": PR_PAGE, "months": len(keys), "months_read": len(whole),
                                       "month_keys": keys, "missing": [k for k in keys if k not in whole]}
            big = max(prs, key=lambda p: (p[2] + p[3], -p[4]))  # as `we.pr_stats` picks it
            if (big[5], big[4]) in titles:
                self.ledger["pr_stats"]["biggest_title"] = titles[(big[5], big[4])]

    def _count_workflows(self, full: str, row: dict, weight: dict, share: dict, cap: int) -> int:
        """The runs of the workflows that carry most of the repo's minutes, counted
        over the window the way the card counts runs (a workflow's own run
        listing), while a count stays cheap. A workflow's share of the runs read
        off the listed pages swings a few points between samples (a 5% workflow
        read 4.4% on one and 5.2% on another), and when that workflow holds most
        of the minutes, the minutes swing with it; a counted workflow's runs are
        exact. Only exact counts are kept (`workflow_counts`). At most `cap` reads
        in all; returns the reads spent."""
        tot = sum(weight.values())
        calls = [0]
        runs = row["counts"]["total"]["value"]
        out = self.ledger.setdefault("workflow_counts", {}).setdefault(full, {})
        ranked = sorted((w for w in weight if w.startswith("id:")), key=lambda w: (-weight[w], w))
        for w in ranked[:WORKFLOW_COUNTS]:
            if not tot or weight[w] / tot < WORKFLOW_COUNT_MIN or share.get(w, 0) * runs > WORKFLOW_COUNT_MAX_RUNS:
                continue
            if calls[0] >= cap:
                break
            limit = min(cap, calls[0] + WORKFLOW_COUNT_CALLS)

            def can() -> bool:
                if calls[0] >= limit or not self._can():
                    return False
                calls[0] += 1
                return True
            wid = int(w[3:])
            node = wc.count_tree(wc.Node(self.window["start"], self.window["end"]),
                                 lambda n: self._count(full, "", n, wid), can)
            if node.reading is not None and node.exact():
                out[w] = _fig(node.figure())
        return calls[0]

    def _spread_runs(self, cands: list, k: int) -> list:
        """k of a workflow's listed runs, taking turns across the months, each month shuffled."""
        by_month = defaultdict(list)
        for key, run in cands:
            by_month[key].append((key, run))
        turns = [self.rng.sample(v, len(v)) for _k, v in sorted(by_month.items())]
        self.rng.shuffle(turns)
        return [x for turn in zip_longest(*turns) for x in turn if x is not None][:k]

    # --- phase 4: extras ------------------------------------------------------
    def month_strip(self) -> None:
        # the card's strip comes before the week and the busiest day: it may spend
        # the calls held back for them
        months = months_in(self.window)
        mc = self.ledger.setdefault("month_counts", {})
        for row in self.ledger["repos"]:
            if not wc.has_runs(row):
                continue
            full = row["full_name"]
            for key, ms, me in months:
                if key in mc.get(full, {}):
                    continue
                if not self.c.can_spend():
                    return
                body = self._listing(full, ms, me, 1)
                if body is not None and isinstance(body.get("total_count"), int):
                    mc.setdefault(full, {})[key] = _fig(_month_fig(body["total_count"]))
        # A month at GitHub's count cap is split like the total was, while the
        # budget lasts, so the bars and the total come from the same kind of read.
        for row in self.ledger["repos"]:
            full = row["full_name"]
            for key, ms, me in months:
                got = mc.get(full, {}).get(key)
                if not got or got["evidence"] != wc.FLOOR or not self.c.can_spend():
                    continue
                node = wc.Node(ms, me)
                node.reading = int(got["value"])
                t = wc.count_tree(node, lambda n: self._count(full, "", n), self.c.can_spend)
                mc[full][key] = _fig(t.figure())

    def _tally_workflows(self, full: str, runs: list) -> None:
        seen = self._wf.setdefault(full, {"seen": 0, "ids": {}})
        for r in runs:
            wid = r.get("workflow_id")
            if not isinstance(wid, int):
                continue
            seen["seen"] += 1
            slot = seen["ids"].setdefault(wid, {"n": 0, "name": r.get("name") or r.get("path") or ""})
            slot["n"] += 1
            # a run's `name` is its workflow's name, unless the workflow sets `run-name:`
            # (then it is the run's own title): the names are tallied to tell which
            names = slot.setdefault("names", {})
            nm = str(r.get("name") or "")
            names[nm] = names.get(nm, 0) + 1
            if r.get("path"):
                slot["path"] = str(r["path"])

    def _workflow_name(self, full: str, wid) -> str:
        """A workflow's own name: the name most of its listed runs carry when at least
        two do and they are half its runs or more, else its file's name (a workflow
        whose runs each carry a title, as `run-name:` gives them, is named by its file)."""
        slot = ((self._wf.get(full) or {}).get("ids") or {}).get(wid)
        if not slot:
            return ""
        names = slot.get("names") or {}
        top = max(names.items(), key=lambda kv: (kv[1], kv[0]), default=("", 0))
        if top[0] and top[1] >= 2 and top[1] * 2 >= slot["n"]:
            return top[0]
        path = slot.get("path") or ""
        stem = path.rsplit("/", 1)[-1]
        for ext in (".yml", ".yaml"):
            if stem.endswith(ext):
                stem = stem[: -len(ext)]
        return stem or top[0]

    def workflow_names(self) -> None:
        """Each listed workflow's own name (`_workflow_name`), by repo and workflow
        key, for the page: a run's title never names its workflow."""
        out = {}
        for full, t in self._wf.items():
            got = {f"id:{wid}": self._workflow_name(full, wid) for wid in t["ids"]}
            out[full] = {k: v for k, v in got.items() if v}
        self.ledger["workflow_names"] = out

    def top_workflow(self) -> None:
        """The workflow that ran most often, in TOP_DIP calls at most. On a repo
        whose months come from run numbers (`_months_by_counters`), the workflows
        the samples saw are ranked by their rise in run number over the window (no
        call, no seed): the leader is counted over the whole window, the same way
        the card counts runs, when that can finish in the calls, else its rise is
        named as an estimate. Otherwise the sampled month listings only rank
        candidates (each month's newest page can over-represent whatever ran last);
        the leading TOP_WORKFLOW_CANDIDATES are each counted over the window while
        the calls last, and the largest count is named."""
        reads = [0]

        def can() -> bool:
            # TOP_DIP at most, never the calls held for the week and the day
            if reads[0] >= TOP_DIP or not self.c.can_spend() \
                    or self.c.remaining() <= self._hold.get("week", 0) + self._hold.get("day", 0):
                return False
            reads[0] += 1
            return True

        def count(full, wid) -> wc.Figure:
            root = wc.count_tree(wc.Node(self.window["start"], self.window["end"]),
                                 lambda n: self._count(full, "", n, wid), can)
            return root.figure()
        best = None
        rises = sorted(((n, full, wid) for full, t in self._wf.items() for wid, n in self._rises.get(full, {}).items()
                        if wid in t["ids"] and n > 0), key=lambda x: (-x[0], x[1], x[2]))
        if rises:
            n, full, wid = rises[0]
            fig = wc.Figure(n, wc.ESTIMATE)
            # a count split under the cap costs about two calls a capped half: try it
            # only when it can finish in the calls
            if n * 2 <= wc.COUNT_CAP * TOP_DIP:
                got = count(full, wid)
                if got.evidence == wc.EXACT:
                    fig = got
            best = {"repo": full, "workflow_id": wid, "name": self._wf[full]["ids"][wid]["name"], "count": _fig(fig)}
        else:
            totals = {r["full_name"]: r["counts"]["total"]["value"] for r in self.ledger["repos"]}
            ranked = sorted(((totals.get(full, 0) * slot["n"] / t["seen"], full, wid, slot["name"])
                             for full, t in self._wf.items() if t["seen"] for wid, slot in t["ids"].items()),
                            key=lambda x: -x[0])
            for _, full, wid, name in ranked[:TOP_WORKFLOW_CANDIDATES]:
                fig = count(full, wid)
                if fig.evidence == wc.EXCLUDED:
                    continue
                if best is None or fig.value > best["count"]["value"]:
                    best = {"repo": full, "workflow_id": wid, "name": name, "count": _fig(fig)}
        self._hold["top"] = 0
        if best is not None:
            best["name"] = self._workflow_name(best["repo"], best["workflow_id"]) or best["name"]
            self.ledger["top_workflow"] = best

    def run(self, repos: list, card_share: int) -> dict:
        self.sling_phase(repos)  # sling reads only: no GitHub call
        self.card_counts(repos, card_share)
        self.card_stopped = self.c.stopped  # why the client stopped by the end of the card counts, if it did
        self.sling_apply()
        self.sling_figures()
        self.merged_prs()
        self.pr_stats()
        self.ci_blocker()
        self.avatar()
        self.samples()
        self.sling_jobs_minutes()
        self.month_strip()
        we.reconcile_totals(self.ledger, [m[0] for m in months_in(self.window)])
        self.top_workflow()
        self.workflow_names()
        self.week_sample()
        self.busiest_day()  # the calls the samples left; the card's strip and top workflow come first
        self.ledger["usage"] = {"budget": self.c.budget, "spent": self.c.spent,
                                "cached": self.c.cached, "stopped": self.c.stopped,
                                "graphql": {"requests": self.c.gql_requests, "points": self.c.gql_points,
                                            "remaining": self.c.gql_remaining, "off": self.c.gql_off}}
        return self.ledger


F_ = wc.Figure.from_dict


def _fig(f: wc.Figure, source: Optional[str] = None) -> dict:
    return f.to_dict(source)


def _month_fig(tc: int) -> wc.Figure:
    return wc.Figure(min(tc, wc.COUNT_CAP), wc.FLOOR if tc >= wc.COUNT_CAP else wc.EXACT)


_when = wc.parse_iso


WORKFLOW_MIN_SHARE = 0.01  # a workflow with this share of the runs gets at least two jobs reads
WORKFLOW_COUNTS = 3          # the workflows with the most minutes whose runs are counted exactly
WORKFLOW_COUNT_MIN = 0.10    # ... when they hold at least this share of the pilot's minutes
WORKFLOW_COUNT_CALLS = 7     # ... in at most this many count reads each
WORKFLOW_COUNT_MAX_RUNS = 3 * wc.COUNT_CAP  # ... and look small enough to count in that many
WORKFLOW_COUNT_SHARE = 4     # ... paid from at most 1/this of the repo's jobs reads left after the pilot


def _bot(run: dict) -> str:
    """The login of the bot that started a run ('' for a person: people stay unnamed)."""
    a = run.get("actor") or {}
    login = str(a.get("login") or "") if isinstance(a, dict) else ""
    return login if login and (a.get("type") == "Bot" or login.endswith("[bot]")) else ""


def _wall(run: dict) -> Optional[float]:
    """A run's wall time: from its start to its last update, when that is under a day."""
    a, b = _when(run.get("run_started_at") or run.get("created_at")), _when(run.get("updated_at"))
    if a is None or b is None:
        return None
    s = (b - a).total_seconds()
    return s if 0 < s <= 86400 else None


def peak_bounds(month_days_n: list) -> list:
    """Day offsets of the cuts: each month (its length in days, in order) cut in
    twelve at floor(j * days / 12), then the end. A month under 12 days joins the
    one before it (or after it, when it is first)."""
    lens = []
    for n in month_days_n:
        if n <= 0:
            continue
        if n < 12 and lens:
            lens[-1] += n
        elif lens and lens[-1] < 12:
            lens[-1] += n
        else:
            lens.append(n)
    out, start = [], 0
    for n in lens:
        out += [start + n * j // 12 for j in range(12)]
        start += n
    return out + [start] if lens else []


def staged_peak(bounds: list, delta, budget: int = PEAK_DISCOVERY, refine: int = PEAK_REFINE) -> tuple:
    """(days ranked likeliest first as (score, day offset), snapshots used) from the
    run-number proxy `delta(a, b)` between the snapshots at day offsets a and b:
    every third cut first (a month's four blocks, each scored as its proxy less
    (days - 1) times the month's median rate a day), the top PEAK_REFINE blocks at
    every cut, then the top sub-blocks' interior midnights while `budget` snapshots
    last. A fixed schedule: no seed enters it. Ties go to the earlier day."""
    used: set = set()

    def score(a, b, base):
        used.update((a, b))
        return delta(a, b) - (b - a - 1) * base

    ranked = lambda xs: sorted(xs, key=lambda x: (-x[0], x[1]))  # noqa: E731
    coarse = []
    for m in range(len(bounds) // 12):
        pts = list(range(m * 12, m * 12 + 12, 3))
        rates = []
        for i in pts:
            span = bounds[i + 3] - bounds[i]
            rates.append(delta(bounds[i], bounds[i + 3]) / span if span else 0.0)
        base = median(rates)
        for i in pts:
            coarse.append((score(bounds[i], bounds[i + 3], base), i, base))
    fine = []
    for _s, i, base in ranked(coarse)[:refine]:
        for j in range(i, i + 3):
            a, b = bounds[j], bounds[j + 1]
            if b > a:
                fine.append((score(a, b, base), a, b))
    days = []
    for _s, a, b in ranked(fine):
        if len(used) + b - a - 1 > budget:
            break
        days.extend((score(d, d + 1, 0), d) for d in range(a, b))
    return ranked(days), len(used)


def tz_key(tz) -> str:
    """A zone's name as the ledger keeps it: its IANA key, else UTC."""
    return getattr(tz, "key", None) or "UTC"


def whole_days(window: dict, now: datetime, tz) -> tuple:
    """(first, last) local dates wholly inside the window and before now; (None, None) when none."""
    end = min(window["end"], now)
    first = window["start"].astimezone(tz)
    first = first.date() if (first.hour, first.minute, first.second) == (0, 0, 0) else first.date() + timedelta(days=1)
    e = end.astimezone(tz)
    last = e.date() if (e.hour, e.minute, e.second) == (23, 59, 59) else e.date() - timedelta(days=1)
    return (first, last) if last >= first else (None, None)


def _wf_key(run: dict) -> str:
    """A run's workflow file: its id (two files can share a display name), else its name."""
    wid = run.get("workflow_id")
    return f"id:{wid}" if isinstance(wid, int) else str(run.get("name") or run.get("path") or "")


def _allocate(share: dict, avail: dict, picks: int, pilot: bool = False) -> list:
    """(workflow, jobs reads) by weight, never more than the workflow's listed
    runs. pilot: just two for each workflow at WORKFLOW_MIN_SHARE or more,
    busiest first, while picks last. Otherwise every pick by largest deficit
    against its weight's share of all picks."""
    names = sorted((w for w in share if avail.get(w)), key=lambda w: -share[w])
    got = {w: 0 for w in names}
    left = picks
    if pilot:
        for w in names:
            if share[w] >= WORKFLOW_MIN_SHARE and left > 0:
                got[w] = min(2, avail[w], left)
                left -= got[w]
        return [(w, got[w]) for w in names if got[w]]
    tot = sum(share[w] for w in names) or 1.0
    while left > 0:
        room = [w for w in names if got[w] < avail[w]]
        if not room:
            break
        w = max(room, key=lambda w: share[w] / tot * picks - got[w])
        got[w] += 1
        left -= 1
    return [(w, got[w]) for w in names if got[w]]


def _minute_weight(share: dict, mins: dict) -> dict:
    """Each workflow's share of the minutes, by its share of the runs and the
    mean minutes of its pilot reads (the pooled mean where it has none): the
    workflows counted exactly are the ones holding the minutes."""
    every = [m for v in mins.values() for m in v]
    pooled = sum(every) / len(every) if every else 1.0
    return {w: sh * max(sum(mins[w]) / len(mins[w]) if mins.get(w) else pooled, 1e-3)
            for w, sh in share.items()}


def _read_weight(share: dict, mins: dict) -> dict:
    """Each workflow's weight for the jobs reads: the larger of its share of the
    minutes and its share of the runs. The reads go where the minutes are, so a
    rare long workflow is timed often, and every workflow keeps at least half its
    share of the runs in reads, so a busy one whose pilot runs happened to be
    cancelled (0 minutes) is not left almost unread."""
    by_min = _minute_weight(share, mins)
    tm, ts = sum(by_min.values()) or 1.0, sum(share.values()) or 1.0
    return {w: max(by_min[w] / tm, share[w] / ts) for w in share}


def _spread(n: int, k: int) -> list:
    """k month indexes spread evenly over n months (repeats allowed past n)."""
    if n <= 0 or k <= 0:
        return []
    return [int((i + 0.5) * n / k) % n for i in range(k)]


def _seconds(job: dict) -> Optional[float]:
    return wr_billing._duration_s(job.get("started_at"), job.get("completed_at"))


# The longest a job can run: GitHub cancels a job on a GitHub-hosted runner at 6
# hours and one on a self-hosted runner at 5 days, so timestamps further apart
# than that (seen: 30 days on ubuntu-latest) are GitHub's bookkeeping, not runtime.
HOSTED_JOB_MAX_S = 6 * 3600
OTHER_JOB_MAX_S = 5 * 86400
_HOSTED_LABEL = re.compile(r"^(ubuntu|windows|macos)-", re.I)


def _job_limit(labels: list) -> int:
    hosted = any(isinstance(x, str) and _HOSTED_LABEL.match(x) for x in labels or [])
    return HOSTED_JOB_MAX_S if hosted and "self-hosted" not in (labels or []) else OTHER_JOB_MAX_S


def _label_map(jobs: list) -> dict:
    """A REST-read run's runner labels: by job name, and the labels most of its jobs ran on."""
    names = {}
    for j in jobs:
        if isinstance(j.get("name"), str) and j.get("labels"):
            names.setdefault(j["name"], list(j["labels"]))
    return {"names": names, "common": _common_labels([{"names": names}])}


def _common_labels(maps: list) -> list:
    """The labels the most job names ran on across the maps (ties: the first in
    sorted order, so the answer never depends on dict order)."""
    tally: dict = defaultdict(int)
    for m in maps:
        for labels in (m.get("names") or {}).values():
            tally[tuple(labels)] += 1
    if not tally:
        return []
    return list(min(tally, key=lambda t: (-tally[t], t)))


def _job_of(node: dict, lab: dict) -> dict:
    """A GraphQL check run as the job dict `_sample` reads: its name, conclusion
    and times, and the runner labels its name had in its workflow's REST read."""
    name = node.get("name")
    return {"name": name, "conclusion": (node.get("conclusion") or "").lower() or None,
            "status": (node.get("status") or "").lower() or None,
            "started_at": node.get("startedAt"), "completed_at": node.get("completedAt"),
            "labels": list(lab["names"].get(name) or lab["common"])}


def _sample(row: dict, month: str, run: dict, jobs: list, read: str = "rest") -> dict:
    out = []
    for j in jobs:
        if (j.get("conclusion") or "") == "skipped":
            continue
        if "runner_id" in j and not j.get("runner_id") and not j.get("runner_name"):
            continue  # no runner picked it up (GitHub cancels such a job after a day): it never ran
        secs = _seconds(j)
        if secs is None:
            continue
        secs = min(secs, _job_limit(j.get("labels") or []))
        out.append({"name": j.get("name"), "labels": j.get("labels") or [], "seconds": secs,
                    "day": (j.get("started_at") or "")[:10]})
    return {"repo": row["full_name"], "private": row["private"], "month": month,
            "workflow": run.get("name") or run.get("path"), "workflow_key": _wf_key(run), "event": run.get("event"),
            "conclusion": run.get("conclusion"), "run_id": run.get("id"), "read": read, "jobs": out, "wall": _wall(run)}


def plan_card_share(allocation: int) -> int:
    return max(0, allocation - PR_RESERVE - int(allocation * SAMPLE_SHARE))


# A run spends these before its card counts: /rate_limit and the login read.
RERUN_PRE_CALLS = 2
