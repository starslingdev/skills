"""ci-wrapped: what the real-GitHub eval of five busy repos on two seeds turned up.

- the week's shape skipped on a repo whose two rounds cost more than WEEK_CALLS,
  though the run ended with calls to spare;
- the busiest day picked from sampled runs, so two seeds named different days;
- PR stats lost to search timeouts (a whole run without them, and a biggest PR
  that depended on which months happened to time out);
- a workflow named slowest on three sampled runs.
"""
from __future__ import annotations

import random
import re

import pytest
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import wrapped_collect as col
import wrapped_counts as wc
import wrapped_estimate as we
import wrapped_fakegh as F
import wrapped_gh as wg
import wrapped_render as rend
from wrapped_gh import Response

wg.SEARCH_GAP_S = 0.0
wg.SEARCH_RETRY_S = 0

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)
WINDOW = col.window_for(2026, False, NOW)
LA = ZoneInfo("America/Los_Angeles")

# mastra-ai/mastra's month counts on the eval's seed a: about 1.6 million runs, none
# listed before March
MASTRA_MONTHS = {"2026-01": 0, "2026-02": 0, "2026-03": 55256, "2026-04": 73265, "2026-05": 120684,
                 "2026-06": 126427, "2026-07": 149609, "2026-08": 146052, "2026-09": 232343,
                 "2026-10": 267650, "2026-11": 294772, "2026-12": 147472}


def _months(counts: dict) -> dict:
    return {m: {"value": v, "evidence": wc.EXACT if v == 0 else wc.ESTIMATE} for m, v in counts.items()}


def _big_repo_collector(runs, spent: int, seed: int = 2026, graphql=None):
    """A collector at the end of the samples on a mastra-sized repo: the ledger says
    what the card counts found, the fake answers the day and window reads."""
    fake = F.FakeGitHub(repos={"mastra": {"runs": runs, "private": False}})
    c = wg.Client(budget=500, runner=fake, graphql=graphql, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=LA, seed=seed)
    C.ledger["repos"] = [{"name": "mastra", "full_name": "acme/mastra", "private": False,
                          "counts": {"total": {"value": sum(MASTRA_MONTHS.values()), "evidence": wc.ESTIMATE}}}]
    C.ledger["month_counts"] = {"acme/mastra": _months(MASTRA_MONTHS)}
    c.spent = spent
    C._hold = {"top": 0, "week": col.WEEK_CALLS, "day": col.DAY_CALLS}
    return C, c, fake


def _run(i, when, wid=1):
    return {"id": 70_000_000 + i, "created": when, "event": "push", "actor": "dev", "conclusion": "success",
            "name": "CI", "workflow_id": wid, "jobs": [{"name": "build", "labels": ["ubuntu-latest"], "seconds": 60}]}


# ------------------------------------------------------------ bug 2: the week ----
def test_the_week_is_counted_when_two_rounds_need_more_than_week_calls_but_the_run_has_them():
    # mastra on the eval: 171 calls left after the samples, two rounds needing about 84,
    # and the run ended at 430 of 500 with no weekday, night or weekend on the page
    runs = sorted((_run(i, datetime(2026, 3, 1, tzinfo=timezone.utc) + timedelta(minutes=97 * i))
                   for i in range(4000)), key=lambda r: r["created"], reverse=True)
    C, c, _fake = _big_repo_collector(runs, spent=500 - 171)
    C.week_sample()
    wk = we.week(C.ledger)
    assert wk is not None, "two rounds of the week fit the calls the run had left"
    assert wk["days"] >= 7 * col.WEEK_MIN_ROUNDS
    assert c.remaining() >= col.DAY_CALLS  # the busiest day keeps its own calls


def test_a_week_round_is_started_only_when_it_fits():
    runs = sorted((_run(i, datetime(2026, 3, 1, tzinfo=timezone.utc) + timedelta(minutes=97 * i))
                   for i in range(4000)), key=lambda r: r["created"], reverse=True)
    C, c, _fake = _big_repo_collector(runs, spent=500 - 171)
    C.week_sample()
    # every call the week spent went into a round it kept: none on a round cut short
    kept = {d[0] for d in C.ledger["week"]["days"]}
    reads = [u for u in _fake.calls if "created=" in u]
    for u in reads:
        lo = re.search(r"created=(\S+?)\.\.", u).group(1)
        day = datetime.fromisoformat(lo.replace("Z", "+00:00")).astimezone(LA).date().isoformat()
        assert day in kept, f"a read for {day}, a day no kept round holds"


# ------------------------------------------------------ bug 3: the busiest day ----
def _spiky_runs():
    """Background runs over October to mid-December, and one LA day (24 November)
    with four times the runs, the way mastra's and home-assistant's busiest day stood out."""
    rng = random.Random(41)
    start = datetime(2026, 10, 1, 8, tzinfo=timezone.utc)
    runs = [_run(i, start + timedelta(seconds=rng.randrange(75 * 86400))) for i in range(36_000)]
    a = datetime(2026, 11, 24, tzinfo=LA)
    runs += [_run(100_000 + i, a + timedelta(seconds=rng.randrange(86400))) for i in range(1000)]
    runs.sort(key=lambda r: r["created"], reverse=True)
    return runs


SPIKY = _spiky_runs()


def _sampled_rates(seed: int) -> list:
    """What a seed's sampled stretches saw: rate readings on random days, never the
    same days twice. Seed 1 happened to land on the spike day; seed 2 did not."""
    rng = random.Random(seed)
    out = []
    for _ in range(40):
        d = date(2026, 10, 1) + timedelta(days=rng.randrange(75))
        if d == date(2026, 11, 24):
            continue
        out.append([f"{d.isoformat()}T18:00:00Z", 0.10 + rng.random() * 0.05])
    if seed == 1:
        out.append(["2026-11-24T18:00:00Z", 0.5])
    return out


def _busiest(seed: int, spent: int):
    C, c, fake = _big_repo_collector(SPIKY, spent=spent, seed=seed)
    C.ledger["rates"] = {"acme/mastra": _sampled_rates(seed)}
    C.ledger["clock"] = {"acme/mastra": {}}
    C._hold = {"top": 0, "week": 0, "day": 500 - spent}
    C.busiest_day()
    return C.ledger.get("busiest_day"), c, fake


def test_two_seeds_name_the_same_busiest_day():
    # the eval: seed a counted 2026-11-24 (mastra 15,852, home-assistant 8,575); seed b never
    # tried that day and named a smaller one. The weeks-first method reads no sampled run.
    a, ca, fa = _busiest(1, 500 - 200)
    b, cb, fb = _busiest(2, 500 - 200)
    assert a["best"] and b["best"]
    assert a["best"] == b["best"] and a["counted"] == b["counted"]
    assert fa.calls == fb.calls  # the same requests, in the same order
    assert a["weeks_exact"] is False  # mastra's weeks are past the cap: ranked by probes, not counted
    assert ca.spent <= 500 and cb.spent <= 500


def _quiet_year_spike(spike=250):
    """About 20 runs a day over the year (every week under the cap), June at a quarter
    of that, and `spike` runs on 10 June (LA): June stays behind busier months."""
    rng = random.Random(77)
    runs = []
    for i in range(7_000):
        t = datetime(2026, 1, 1, 8, tzinfo=timezone.utc) + timedelta(seconds=rng.randrange(340 * 86400))
        if t.month == 6 and rng.random() < 0.75:
            continue
        runs.append(_run(i, t))
    a = datetime(2026, 6, 10, tzinfo=LA)
    runs += [_run(200_000 + i, a + timedelta(seconds=rng.randrange(86400))) for i in range(spike)]
    runs.sort(key=lambda r: r["created"], reverse=True)
    return runs


def _small_collector(runs, seed=2026, hold=120):
    fake = F.FakeGitHub(repos={"core": {"runs": runs}})
    c = wg.Client(budget=500, runner=fake, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=LA, seed=seed)
    C.ledger["repos"] = [{"name": "core", "full_name": "acme/core", "private": True,
                          "counts": {"total": {"value": len(runs), "evidence": wc.EXACT}}}]
    C.ledger["month_counts"] = {"acme/core": {
        key: {"value": sum(1 for r in runs if ms <= r["created"] <= me), "evidence": wc.EXACT}
        for key, ms, me in col.months_in(WINDOW)}}
    c.spent = 500 - hold
    C._hold = {"top": 0, "week": 0, "day": hold}
    return C, c, fake


def _truth_la(runs, day):
    a = datetime(day.year, day.month, day.day, tzinfo=LA)
    return sum(1 for r in runs if a <= r["created"] < a + timedelta(days=1))


def test_a_one_day_spike_in_a_quiet_month_is_found_exactly_in_80_calls():
    runs = _quiet_year_spike(250)
    C, c, fake = _small_collector(runs)
    mc = C.ledger["month_counts"]["acme/core"]
    assert mc["2026-06"]["value"] < max(v["value"] for v in mc.values())  # June is not the busiest month
    before = len(fake.calls)
    C.busiest_day()
    bd = C.ledger["busiest_day"]
    assert bd["best"] == {"day": "2026-06-10", "value": _truth_la(runs, date(2026, 6, 10))}
    assert bd["weeks_exact"] is True
    assert len(fake.calls) - before <= 80 and bd["calls"] <= 80


def test_two_seeds_make_the_same_requests_on_a_small_repo():
    runs = _quiet_year_spike(250)
    got = []
    for seed in (1, 2):
        C, c, fake = _small_collector(runs, seed=seed)
        C.busiest_day()
        got.append((fake.calls, C.ledger["busiest_day"]["best"]))
    assert got[0] == got[1]


def test_a_6000_run_day_across_a_split_midpoint_counts_exactly_once():
    day = date(2026, 6, 10)
    a = datetime(2026, 6, 10, tzinfo=LA)
    mid = a + timedelta(hours=12)
    runs = [_run(i, mid + timedelta(seconds=(i % 1200) - 600)) for i in range(6000)]  # within 10 minutes of noon
    runs += [_run(10_000 + i, a + timedelta(hours=1, seconds=7 * i)) for i in range(50)]
    runs.sort(key=lambda r: r["created"], reverse=True)
    C, c, fake = _small_collector(runs)
    got = C.count_days([day], ["acme/core"], calls=60)
    assert got["2026-06-10"] == {"value": 6050, "evidence": wc.EXACT}


def test_a_dst_day_is_23_or_25_hours():
    C, c, _f = _small_collector([_run(1, datetime(2026, 3, 1, tzinfo=timezone.utc))])
    for day, hours in ((date(2026, 3, 8), 23), (date(2026, 11, 1), 25), (date(2026, 6, 10), 24)):
        lo, hi = C.local_days_range(day, day)
        assert (hi - lo).total_seconds() + 1 == hours * 3600
        assert lo == datetime.combine(day, datetime.min.time(), tzinfo=LA).astimezone(timezone.utc)
    # a week holding the spring-forward day: 7 days less an hour, both ends inside
    lo, hi = C.local_days_range(date(2026, 3, 2), date(2026, 3, 8))
    assert (hi - lo).total_seconds() + 1 == 7 * 86400 - 3600


def test_the_branch_and_bound_splits_cost_one_read_each():
    runs = _quiet_year_spike(250)
    C, c, fake = _small_collector(runs)
    C.busiest_day()
    bd = C.ledger["busiest_day"]
    weeks = len([u for u in fake.calls if "created=" in u])
    # every read is a week or a left half: never both halves of an exact interval
    spans = [re.search(r"created=(\S+?)&", u).group(1) for u in fake.calls if "created=" in u]
    assert len(spans) == len(set(spans)) == bd["reads"] == weeks


def test_the_day_never_spends_past_the_budget():
    got, c, _f = _busiest(2, 500 - col.DAY_CALLS)
    assert c.spent <= 500


def test_the_label_says_busiest_only_when_every_week_was_counted():
    import wrapped_render as rend
    bd = {"day": "2026-06-10", "value": 1500, "tz": "UTC", "exact_of": 21, "weeks_ranked": 50, "weeks_counted": 3}
    assert rend.day_label(dict(bd, weeks_exact=True)) == "Busiest day"
    assert rend.day_label(dict(bd, weeks_exact=False)) == rend.DAY_FOUND_LABEL == "Biggest day we found"


# -------------------------------------------------- bugs 4 and 5: PR stats ----
def _prs():
    rng = random.Random(9)
    out = []
    for i in range(12 * 160):
        m = datetime(2026, 1, 2, tzinfo=timezone.utc) + timedelta(hours=4.4 * i)
        if m >= NOW:
            break
        out.append({"number": 5000 + i, "createdAt": (m - timedelta(hours=1 + i % 30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "mergedAt": m.strftime("%Y-%m-%dT%H:%M:%SZ"), "additions": rng.randrange(1, 400),
                    "deletions": rng.randrange(0, 200), "repository": {"nameWithOwner": "acme/web"}})
    out[300]["additions"], out[300]["deletions"] = 29_711, 10_108  # in February: the year's biggest PR
    return out


class TimeoutGql:
    """GitHub's PR search: merged PRs in the month, newest merged first, paged with
    `first`/`after`; the PR-stats requests numbered in `fail` time out (a 502)."""
    def __init__(self, prs, fail=()):
        self.prs, self.fail, self.asked = prs, set(fail), 0

    def __call__(self, query, variables):
        if "search(" not in query:
            return Response(status=200, headers={}, body={"data": {"rateLimit": {"cost": 0, "remaining": 5000}}})
        if "nodes" not in query:  # the card's PR counts
            data = {a: {"issueCount": 0} for a, _v in re.findall(r"(\w+):\s*search\(query:\s*\$(\w+)", query)}
            return Response(status=200, headers={}, body={"data": data})
        self.asked += 1
        if "after" in variables and variables["after"] in (None, "None", ""):
            # GitHub: a cursor that is not one GitHub gave is an error, beside no data
            return Response(status=200, headers={}, body={"data": {"s0": None}, "errors": [
                {"message": "`None` does not appear to be a valid cursor."}]})
        if self.asked in self.fail:
            return Response(status=502, headers={}, body={"message": "Something went wrong"})
        data = {"rateLimit": {"cost": 1, "remaining": 4000}}
        for alias, var in re.findall(r"(\w+):\s*search\(query:\s*\$(\w+)", query):
            lo, hi = re.search(r"merged:(\S+)\.\.(\S+)", variables[var]).groups()
            got = sorted((p for p in self.prs if lo <= p["mergedAt"] <= hi), key=lambda p: p["mergedAt"], reverse=True)
            first = int((re.search(rf"{alias}:\s*search\([^)]*first:\s*(\d+)", query) or re.search(r"first:\s*(\d+)", query)).group(1))
            after = 0
            m = re.search(rf"{alias}:\s*search\([^)]*after:\s*\$(\w+)", query)
            if m and variables.get(m.group(1)):
                after = int(variables[m.group(1)])
            page = got[after:after + first]
            more = after + first < min(len(got), 1000)
            data[alias] = {"issueCount": len(got), "nodes": page,
                           "pageInfo": {"hasNextPage": more, "endCursor": str(after + first) if more else None}}
        return Response(status=200, headers={}, body={"data": data})


def _pr_read(fail):
    gql = TimeoutGql(_prs(), fail)
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(100, 1)}})
    c = wg.Client(budget=500, runner=fake, graphql=gql, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=LA)
    C.ledger["repos"] = [{"name": "web", "full_name": "acme/web", "private": True,
                          "counts": {"total": {"value": 100, "evidence": wc.EXACT}}}]
    C.pr_stats()
    return C.ledger, c


def test_pr_stats_survive_two_timeouts_in_a_row():
    # langfuse seed b: the first two PR requests timed out, the reads stopped, and the page
    # had no PR stats at all
    led, c = _pr_read(fail=(1, 2))
    st = we.pr_stats(led)
    assert st is not None and st["months_read"] == st["months"] == 12
    assert c.gql_off is None


def test_the_biggest_pr_does_not_depend_on_which_requests_timed_out():
    # home-assistant: seed a lost January and February to timeouts and named a 12,076-line PR;
    # seed b read them and named the 39,819-line one
    a, _ = _pr_read(fail=(1, 2))
    b, _ = _pr_read(fail=(5, 6, 9))
    sa, sb = we.pr_stats(a), we.pr_stats(b)
    assert sa["biggest"] == sb["biggest"] and sa["biggest"]["lines"] == 39_819
    assert sorted(map(tuple, a["pr_stats"]["prs"])) == sorted(map(tuple, b["pr_stats"]["prs"]))
    assert sa["months_read"] == sb["months_read"] == 12


def test_pr_stats_need_no_rest_call():
    # the run's REST budget spent to the last call: the PR stats are GraphQL and still read
    gql = TimeoutGql(_prs())
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(100, 1)}})
    c = wg.Client(budget=500, runner=fake, graphql=gql, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=LA)
    C.ledger["repos"] = [{"name": "web", "full_name": "acme/web", "private": True,
                          "counts": {"total": {"value": 100, "evidence": wc.EXACT}}}]
    c.spent = c.budget
    C.pr_stats()
    assert we.pr_stats(C.ledger) is not None and c.spent == c.budget


# ------------------------------------------- bug 6: slowest workflow's runs ----
def _smp(key, name, wall, repo="a/x"):
    return {"repo": repo, "workflow_key": key, "workflow": name, "wall": wall,
            "jobs": [{"name": "j", "seconds": wall}]}


def test_a_workflow_needs_enough_sampled_runs_to_be_named_slowest_or_fastest():
    # mastra seed a: GitHub's CodeQL default setup ("CodeQL", its own workflow id) had 3
    # sampled runs at about 70 minutes and was named slowest; seed b sampled 2 of its runs
    # and named the repo's "codeql" workflow (another id) at 19 minutes
    samples = ([_smp("id:402978437", "CodeQL", 4200 + i) for i in range(3)]
               + [_smp("id:140769583", "codeql", 1100 + 10 * i) for i in range(20)]
               + [_smp("id:9", "Lint", 60 + i) for i in range(20)]
               + [_smp("id:8", "Bot", 2 + i) for i in range(4)])
    led = {"samples": samples, "workflow_names": {"a/x": {"id:402978437": "CodeQL", "id:140769583": "codeql",
                                                          "id:9": "Lint", "id:8": "Bot"}}}
    sp = we.workflow_speeds(led)
    assert sp["slowest"]["workflow"] == "codeql"
    assert sp["fastest"]["workflow"] == "Lint"
    assert min(sp["slowest"]["runs"], sp["fastest"]["runs"]) >= we.SPEED_MIN_SAMPLES >= 10


# ------------------------------------- big repos: days ranked by run numbers ----
ANCHORS = __import__("pathlib").Path(__file__).with_name("peak_anchors.json")
ORIGIN = date(2025, 12, 1)  # the experiment's year: December 2025 to November 2026, Los Angeles


def _months_from(origin, n=12):
    out, d = [], origin
    for _ in range(n):
        nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        out.append((nxt - d).days)
        d = nxt
    return out


def _replay(seed):
    """mastra-ai/mastra's year, replayed from the 68 snapshot pages and the 12 window counts
    a live run read: each page as (workflow id, run number) rows, newest first."""
    import json
    data = json.loads(ANCHORS.read_text())
    pages = list(data["snapshots"].items())
    random.Random(seed).shuffle(pages)  # the order answers arrive in must not matter
    counters = {}
    for key, rows in pages:
        first = {}
        for wid, n in rows:  # newest first: the first row per workflow is its newest run
            first.setdefault(wid, n)
        counters[(date.fromisoformat(key) - ORIGIN).days] = first
    asked = []

    def delta(a, b):
        asked.extend((a, b))
        x, y = counters[a], counters[b]
        return sum(max(0, y[w] - x[w]) for w in x.keys() & y.keys())
    days, used = col.staged_peak(col.peak_bounds(_months_from(ORIGIN)), delta)
    proxy, off = days[0]
    day = (ORIGIN + timedelta(days=off)).isoformat()
    chunks = data["verified"][day]
    assert all(n < wc.COUNT_CAP for n in chunks)  # every window exact: the day's count is exact
    return day, proxy, sum(chunks), used + len(chunks), asked


def test_the_run_number_search_finds_mastras_real_busiest_day_in_80_calls():
    a, b = _replay(1), _replay(2)
    assert a[:4] == ("2026-10-29", 17207, 18120, 80)
    assert a == b  # the same snapshots asked in the same order, whatever the seed


def _stress(capture, peak=18120):
    base = [5600 if (ORIGIN + timedelta(days=i)).weekday() < 5 else 2200 for i in range(365)]
    base[182:212] = [1000] * 30  # a quiet June
    for j, v in zip((31, 80, 138, 251, 316), (14559, 13500, 12500, 11500, 10500)):
        base[j] = v
    bounds = col.peak_bounds(_months_from(ORIGIN))
    miss = quiet = 0
    for i in range(365):
        seen = base[:]
        seen[i] += round((peak - seen[i]) * capture)  # the share of the spike the counters see
        days, used = col.staged_peak(bounds, lambda a, b: sum(seen[a:b]))
        assert used + col.PEAK_VERIFY <= 80
        miss += days[0][1] != i
        quiet += days[0][1] != i and 182 <= i < 212
    return miss, quiet


def test_the_run_number_search_on_a_synthetic_year():
    # one 18,120-run day placed on each of the 365 days in turn
    miss, quiet = _stress(1.0)
    assert miss <= 5 and quiet == 0  # every spike run visible to the counters: 5 misses, none in June
    miss, quiet = _stress(0.75)    # a quarter of the spike invisible: it misses far more often
    assert miss <= 157 and quiet <= 30


def test_a_big_repo_ranks_days_by_run_numbers_and_counts_the_top_one_exactly():
    got = []
    for seed in (1, 2):
        C, c, fake = _big_repo_collector(SPIKY, spent=500 - 100, seed=seed)
        C.ledger["rates"] = {"acme/mastra": _sampled_rates(seed)}
        C._hold = {"top": 0, "week": 0, "day": 100}
        before = len(fake.calls)
        C.busiest_day()
        bd = C.ledger["busiest_day"]
        got.append((fake.calls[before:], bd["best"]))
        assert bd["method"] == "run-numbers" and bd["weeks_exact"] is False
        assert bd["best"] == {"day": "2026-11-24", "value": _truth_la(SPIKY, date(2026, 11, 24))}
        assert bd["reads"] <= 100
    assert got[0] == got[1]  # two seeds, the same requests in the same order


@pytest.mark.parametrize("n", [2499, 2500, 2501])
def test_a_day_at_the_cap_boundary_counts_exactly(n):
    a = datetime(2026, 6, 10, tzinfo=LA)
    runs = sorted((_run(i, a + timedelta(seconds=(i * 86399) // n)) for i in range(n)),
                  key=lambda r: r["created"], reverse=True)
    C, c, fake = _small_collector(runs)
    got = C.count_days([date(2026, 6, 10)], ["acme/core"], calls=20)
    assert got["2026-06-10"] == {"value": n, "evidence": wc.EXACT}


# ------------------------------------------- busy repos drop the sample-thin stats ----
_THIN = ("Busiest weekday", "10pm and 6am", "Longest job", "Slowest workflow",
         "Fastest workflow", "mostly ", "The Night Shift")


@pytest.fixture(scope="module")
def small_and_busy():
    import copy
    from datetime import timezone as _tz
    import test_wrapped_stats as TS
    led = TS._stats_ledger()
    busy = copy.deepcopy(led)
    for r in busy["repos"]:  # the same sample, now a thin slice of a far bigger year
        r["counts"]["total"] = {"value": len(led["samples"]) * 1000, "evidence": "estimate"}
    return [rend.render_page(x, TS.MONTHS, len(TS.MONTHS), tz=_tz.utc) for x in (led, busy)]


def test_a_small_repo_shows_every_stat(small_and_busy):
    small, _busy = small_and_busy
    for words in _THIN[:-1]:
        assert words in small, words


def test_a_busy_repo_shows_none_of_the_sample_thin_stats(small_and_busy):
    _small, busy = small_and_busy
    for words in _THIN:
        assert words not in busy, words
    # what stays: the weekend share, what starts runs, the bots' share, the busiest day, PR stats
    for words in ('data-key="day"', 'data-key="big-pr"', "Runs on the weekend", "Runs started by bots"):
        assert words in busy, words
    assert "<b>Weekend.</b>" in busy and "Busiest weekday, night" not in busy


def test_the_busy_rule_splits_the_eval_accounts():
    def led(runs, samples):
        return {"repos": [{"counts": {"total": {"value": runs}}}], "samples": [{}] * samples}
    # better-auth, mastra, langfuse, home-assistant: busy; go-ethereum (~7,800 runs): not
    for runs in (305_141, 1_613_530, 615_218, 329_341):
        assert we.busy(led(runs, 1000))
    assert not we.busy(led(7856, 1000))
    assert not we.busy(led(0, 0))


# ------------------------------------------- a one-repo card's file is named for the repo ----
def test_a_one_repo_card_is_written_under_the_repos_name(tmp_path):
    # `--repos acme/web` then `--repos acme/api` wrote both to ci-wrapped-acme-2026.html
    import os
    import wrapped_cli as cli
    import test_wrapped as TW
    paths = []
    for name in ("web", "api"):
        fake = TW._pr_fake()
        fake.repos[name]["private"] = False  # public: a private repo's page is named for its owner
        c = wg.Client(budget=400, runner=fake, progress=lambda s: None)
        C = col.Collector(c, fake.account, TW.WINDOW)
        led = C.run(C.named_repo(f"{fake.account}/{name}"), col.plan_card_share(c.remaining()))
        paths.append(cli.write_page(led, str(tmp_path), False))
        assert os.path.basename(paths[-1]) == f"ci-wrapped-{fake.account.lower()}-{name}-{led['window']['slug']}.html"
    assert len(set(paths)) == 2 and all(os.path.isfile(p) for p in paths)


# ------------------------------------------- a busy account's week costs a call a day ----
def test_a_busy_repos_week_reads_whole_days():
    # a repo of ~440 runs a day: 28 days in three windows each cost 206 calls on
    # a live run; a busy account shows only the weekend share, so its days are read whole
    t0 = datetime(2026, 1, 1, 8, tzinfo=timezone.utc)
    runs = sorted((_run(i, t0 + timedelta(seconds=196 * i)) for i in range(160_000)),
                  key=lambda r: r["created"], reverse=True)
    C, c, _fake = _big_repo_collector(runs, spent=200)
    C.ledger["month_counts"] = {"acme/mastra": _months({f"2026-{m:02d}": 13_300 for m in range(1, 13)})}
    C.ledger["repos"][0]["counts"]["total"]["value"] = 160_000
    before = c.spent
    C.week_sample()
    wk = we.week(C.ledger)
    assert wk is not None and wk["days"] == 28
    assert c.spent - before <= 30, c.spent - before
    assert "night" not in wk and "weekday" not in wk and 0.2 < wk["weekend"] < 0.35


# ------------------------------------- a repo's total is the sum of its months ----
WHOLE_ACCOUNT_MONTHS = {  # a capped repo in a 22-repo --whole-account run: the month
    # reads ran out of calls at July, and the month strip filled the rest later
    "2026-01": (0, "exact"), "2026-02": (0, "exact"), "2026-03": (0, "exact"), "2026-04": (0, "exact"),
    "2026-05": (0, "exact"), "2026-06": (2500, "floor"), "2026-07": (2500, "floor"),
    "2026-08": (55336, "estimate"), "2026-09": (36435, "estimate"), "2026-10": (44063, "estimate"),
    "2026-11": (11720, "estimate"), "2026-12": (6772, "estimate")}


def _whole_account_ledger():
    led = {"account": {"name": "acme", "kind": "org"}, "window": {"label": "2026", "slug": "2026"},
           "repos": [{"name": "big", "full_name": "acme/big", "private": False,
                      "counts": {"total": {"value": 12500, "evidence": "floor"}}},
                     {"name": "small", "full_name": "acme/small", "private": False,
                      "counts": {"total": {"value": 900, "evidence": "exact"}}}],
           "month_counts": {"acme/big": {m: {"value": v, "evidence": e} for m, (v, e) in WHOLE_ACCOUNT_MONTHS.items()}}}
    return led


def test_a_repo_total_is_the_sum_of_its_months():
    led = _whole_account_ledger()
    months = sorted(WHOLE_ACCOUNT_MONTHS)
    c = we.card(led, months)
    want = sum(v for v, _e in WHOLE_ACCOUNT_MONTHS.values())
    big = next(r for r in led["repos"] if r["name"] == "big")["counts"]["total"]
    assert (big["value"], big["evidence"]) == (want, "estimate")
    # the account is never below its biggest repo
    assert c["runs"].value == want + 900 and c["runs"].evidence == wc.ESTIMATE


# --------------------------------- a capped repo's months from run-number counters ----
def _counter_year(seed=7):
    """A capped repo's year: five workflows at very different rates (two that the
    newest 100 rows before a midnight rarely show), growing month by month."""
    rng = random.Random(seed)
    rates = {11: 15, 12: 6, 13: 2, 14: 0.4, 15: 0.1}  # runs an hour at the year's start
    runs, i = [], 0
    # from noon UTC on January 31: every workflow has a run before the first month boundary
    t = datetime(2026, 1, 31, 12, tzinfo=timezone.utc)
    end = datetime(2026, 12, 14, tzinfo=timezone.utc)
    while t < end:
        grow = 1 + (t - datetime(2026, 2, 1, tzinfo=timezone.utc)).days / 120
        for wid, r in rates.items():
            for _ in range(int(r * grow) + (rng.random() < (r * grow) % 1)):
                i += 1
                runs.append(_run(i, t + timedelta(seconds=rng.randrange(3600)), wid))
        t += timedelta(hours=1)
    runs.sort(key=lambda r: r["created"], reverse=True)
    return runs


@pytest.fixture(scope="module")
def counter_runs():
    return _counter_year()


def _months_of(runs, seed, tz=LA):
    fake = F.FakeGitHub(repos={"big": {"runs": runs, "private": False}})
    c = wg.Client(budget=500, runner=fake, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=tz, seed=seed)
    C.card_counts(F.one_repo(C), 150)
    return C, c, fake


def test_a_capped_repos_months_come_from_run_numbers_and_hold_between_seeds(counter_runs):
    (Ca, ca, _), (Cb, cb, _) = _months_of(counter_runs, 1), _months_of(counter_runs, 2)
    ma, mb = Ca.ledger["month_counts"]["acme/big"], Cb.ledger["month_counts"]["acme/big"]
    assert ma == mb and ca.spent == cb.spent  # no seed enters the months
    assert ca.spent <= 1 + 13 + 26 + 13  # the whole read, snapshots, look-ups, small months
    truth = {}
    for r in counter_runs:
        k = r["created"].astimezone(timezone.utc).strftime("%Y-%m")  # UTC months, whatever the zone
        truth[k] = truth.get(k, 0) + 1
    for k, f in ma.items():
        if k == "2026-12":
            continue  # today is not a whole day yet
        if truth.get(k, 0) < 2000:  # MONTH_EXACT_FILL of the cap
            assert (f["value"], f["evidence"]) == (truth.get(k, 0), wc.EXACT), (k, f)
            continue
        assert abs(f["value"] - truth[k]) <= 0.03 * truth[k], (k, f, truth[k])
        assert f["evidence"] == wc.ESTIMATE and "proxy" in f
    tot = Ca.ledger["repos"][0]["counts"]["total"]
    assert tot["value"] == sum(f["value"] for f in ma.values())


def test_the_month_snapshots_are_not_read_again_for_the_busiest_day(counter_runs):
    # the months are cut at UTC midnight, so a UTC run's busiest-day search shares them
    C, c, fake = _months_of(counter_runs, 1, tz=timezone.utc)
    first, last = col.whole_days(C.window, C.now, C.tz)
    before = c.spent
    C.peak_by_counters("acme/big", first, last, lambda: True)
    months = sum(1 for k in C._snaps if k[1].day == 1 and k[1].hour == 0)
    assert months >= 11
    assert c.spent - before <= col.PEAK_DISCOVERY - months + 2


# ------------------------------------------------------- review findings: month counters ----
def test_the_month_counters_keep_the_windows_partial_days(counter_runs):
    # whole local days only had dropped the window's first hours (UTC midnight is 4pm the
    # day before in Los Angeles) and every run of today: the total fell short of the window
    late = [_run(9_000_000 + k, NOW - timedelta(hours=7) + timedelta(seconds=7 * k), 11) for k in range(3000)]
    runs = sorted(counter_runs + late, key=lambda r: r["created"], reverse=True)
    C, c, _fake = _months_of(runs, 1)
    truth = sum(1 for r in runs if WINDOW["start"] <= r["created"] <= min(WINDOW["end"], NOW))
    tot = C.ledger["repos"][0]["counts"]["total"]
    assert tot["value"] == truth, (tot, truth)


def test_the_month_counters_key_utc_months_like_every_other_month_reader():
    # month_counts keys are UTC months for the samples, the zero-day shortcut and the
    # month-by-month path; the counters had cut their months at local midnight, so in
    # Los Angeles a burst in the first UTC hours of June 1 was booked to May, and a
    # local month counted at exactly 0 made the samples skip a UTC month with runs
    t0 = datetime(2026, 1, 2, tzinfo=timezone.utc)
    busy = [_run(i, t0 + timedelta(seconds=900 * i), 11) for i in range(33_000)]
    june1 = datetime(2026, 6, 1, 0, 30, tzinfo=timezone.utc)  # May 31, 5:30pm in Los Angeles
    burst = [_run(60_000 + i, june1 + timedelta(seconds=5 * i), 12) for i in range(1000)]
    runs = sorted(busy + burst, key=lambda r: r["created"], reverse=True)
    C, _c, _fake = _months_of(runs, 1)
    assert C._month_proxy.get("acme/big"), "the counters path was not taken"
    mc = C.ledger["month_counts"]["acme/big"]
    utc = {}
    for r in runs:
        k = r["created"].astimezone(timezone.utc).strftime("%Y-%m")
        utc[k] = utc.get(k, 0) + 1
    for k in ("2026-05", "2026-06"):
        assert mc[k]["evidence"] == wc.EXACT and mc[k]["value"] == utc[k], (k, mc[k], utc[k])


def test_a_dormant_workflow_looked_up_at_the_last_boundary_does_not_crash():
    # a workflow last run in October 2025: in the first snapshot, never again, and no run
    # in the 400 days before the window's end
    t0 = datetime(2026, 1, 2, tzinfo=timezone.utc)
    busy = [_run(i, t0 + timedelta(seconds=900 * i), 11) for i in range(33_000)]
    old = [_run(50_000 + i, datetime(2025, 10, 1, tzinfo=timezone.utc) + timedelta(hours=i), 99) for i in range(120)]
    runs = sorted(busy + old, key=lambda r: r["created"], reverse=True)
    C, c, _fake = _months_of(runs, 1)
    assert C.ledger["repos"][0]["counts"]["total"]["value"] > 30_000


def test_a_one_day_week_that_wins_is_published():
    # the window's last week clipped to one day, the busiest: returned, never in `singles`
    C, _c, _fake = _big_repo_collector([], spent=0)
    d1, d7 = date(2026, 12, 14), date(2026, 12, 7)
    best, singles = C._bound_day({d1: (500, d1), d7: (300, date(2026, 12, 13))}, ["acme/mastra"],
                                 lambda: True, 10)
    assert best == (d1, 500) and singles.get(d1) == 500


def test_the_busiest_day_note_says_what_was_counted():
    bd = {"day": "2026-06-10", "value": 807, "exact_of": 3, "tz": "UTC", "scope": "account",
          "weeks_exact": True, "weeks_ranked": 50, "weeks_counted": 50}
    note = rend._busiest_day_note(bd)
    assert "every day of the top 50 weeks" not in note
    assert "50 weeks" in note and "3 " in note


def test_the_first_pr_page_sends_no_cursor(monkeypatch):
    # every PR-stats search on the real eval failed: the first page sent `after=None`, a
    # cursor GitHub rejects, and the fake never read the variable
    import subprocess
    sent = []

    def fake_run(args, **kw):
        sent.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="HTTP/2.0 200 OK\r\n\r\n{\"data\": {}}", stderr="")
    monkeypatch.setattr(wg.subprocess, "run", fake_run)
    wg.gh_graphql("query($q: String!, $after: String) { x }", {"q": "is:pr", "after": None})
    assert not any(a == "after=None" or a.startswith("after=") for a in sent[0]), sent[0]


def test_pr_stats_ask_the_first_page_without_a_cursor():
    led, _c = _pr_read(fail=())
    assert we.pr_stats(led) is not None and led["pr_stats"]["months_read"] == 12


# ------------------------------------- an incomplete account read is no bill ---
def _priced_ledger():
    jobs = [{"name": "t", "labels": ["ubuntu-latest"], "seconds": 600, "day": "2026-02-01"}]
    led = {"account": {"name": "acme"},
           "window": {"start": "2026-01-01T00:00:00Z", "label": "2026"},
           "repos": [{"full_name": "acme/a", "private": True,
                      "counts": {"total": {"value": 10_000, "evidence": wc.EXACT}}}],
           "samples": [{"repo": "acme/a", "private": True, "month": "2026-0%d" % (i + 1), "workflow": "CI",
                        "jobs": jobs} for i in range(2)]}
    return led


def test_a_repo_whose_total_was_never_read_compares_no_bill():
    led = _priced_ledger()
    led["repos"][0]["counts"]["total"] = {"value": 0, "evidence": wc.EXCLUDED}
    assert we.estimate(_priced_ledger(), 12, replicates=0)["comparable"]
    est = we.estimate(led, 12, replicates=0)
    assert not est["comparable"] and "did not answer the count" in rend._no_compare_note(est)


# ----------------------------------------- a failed copy shows the post text ---
_DOM = r"""
var els={},said={textContent:''};
function E(id){return els[id]||(els[id]={id:id,textContent:id==='post-text'?'the post':'',attrs:{},handlers:{},
  classList:{s:{},add:function(c){this.s[c]=1;},contains:function(c){return !!this.s[c];}},
  setAttribute:function(k,v){this.attrs[k]=v;},getAttribute:function(k){return this.attrs[k];},
  addEventListener:function(t,f){this.handlers[t]=f;}});}
els['share-said']=said;var picked=null;
var document={getElementById:E,querySelectorAll:function(){return [];},querySelector:function(){return {textContent:''};},
  createRange:function(){return {selectNodeContents:function(n){picked=n;}};}};
var window={getSelection:function(){return {removeAllRanges:function(){},addRange:function(){}};}};
var location={search:''};
var navigator=MODE==='none'?{}:{clipboard:{writeText:function(){return Promise.reject(new Error('denied'));}}};
"""


@pytest.mark.parametrize("mode", ["none", "denied"])
def test_a_failed_copy_reveals_and_selects_the_post_text(mode, tmp_path):
    # the story's card slot hides #post-text; "select the text below" must point at text
    # that is on screen, and a browser without navigator.clipboard must still get a message
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    js = (f"var MODE={mode!r};" + _DOM + rend.SHARE_JS +
          "\ntry{E('copy-text').handlers.click();}catch(e){console.log('THREW '+e.message);}"
          "\nsetTimeout(function(){console.log(JSON.stringify({said:said.textContent,"
          "shown:E('post-text').classList.contains('shown'),picked:picked&&picked.id}));},10);")
    f = tmp_path / "t.js"
    f.write_text(js)
    out = subprocess.run([node, str(f)], capture_output=True, text=True, timeout=20).stdout.strip().splitlines()
    assert not any(line.startswith("THREW") for line in out), out
    import json
    got = json.loads(out[-1])
    assert got["said"].startswith("Copy failed") and got["shown"] and got["picked"] == "post-text"


def test_the_story_slot_shows_a_revealed_post_text():
    import wrapped_story as story
    assert ".slot #post-text.shown{display:block}" in story.STORY_CSS


# ------------------------------- the busiest day takes the calls left over ---
def _uniform_year(per_day=6, seed=5):
    rng = random.Random(seed)
    start = datetime(2026, 1, 1, 8, tzinfo=timezone.utc)
    runs = [_run(i, start + timedelta(seconds=rng.randrange(340 * 86400))) for i in range(per_day * 340)]
    runs.sort(key=lambda r: r["created"], reverse=True)
    return runs


def test_a_small_repo_spends_the_calls_left_to_prove_its_busiest_day():
    # pallets/click and go-ethereum: every week counted exactly, then the proof stopped at
    # its ~63-call plan and the page said "Biggest day we found" with ~200 calls unused
    runs = _uniform_year()
    C, c, fake = _small_collector(runs, hold=250)
    C._hold["day"] = 0  # the samples kept nothing back: what is left is the run's last calls
    C.busiest_day()
    bd = C.ledger["busiest_day"]
    assert bd["weeks_exact"] is True, (bd["calls"], bd["best"])
    assert c.spent <= 500
    truth = max(_truth_la(runs, date(2026, 1, 1) + timedelta(days=k)) for k in range(340))
    assert bd["best"]["value"] == truth


def test_a_big_repo_counts_more_ranked_days_with_the_calls_left():
    # home-assistant, better-auth and langfuse ended with 42-60 calls unused and 2-3 days counted
    C, c, fake = _big_repo_collector(SPIKY, spent=500 - 160)
    C.ledger["rates"] = {"acme/mastra": []}
    C.ledger["clock"] = {"acme/mastra": {}}
    C._hold = {"top": 0, "week": 0, "day": col.DAY_CALLS}
    C.busiest_day()
    bd = C.ledger["busiest_day"]
    assert bd["reads"] >= 150 and len(bd["counted"]) >= 4 and c.spent <= 500, (bd["reads"], bd["counted"])


def test_a_cached_rerun_reads_the_same_days(tmp_path):
    runs = _uniform_year()
    got = []
    for _ in range(2):
        fake = F.FakeGitHub(repos={"core": {"runs": runs}})
        c = wg.Client(budget=500, runner=fake, cache_dir=str(tmp_path), progress=lambda s: None)
        c.identity = "someone"
        C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=LA)
        C.ledger["repos"] = [{"name": "core", "full_name": "acme/core", "private": True,
                              "counts": {"total": {"value": len(runs), "evidence": wc.EXACT}}}]
        C.ledger["month_counts"] = {"acme/core": {
            key: {"value": sum(1 for r in runs if ms <= r["created"] <= me), "evidence": wc.EXACT}
            for key, ms, me in col.months_in(WINDOW)}}
        c.budget = 260
        C._hold = {"top": 0, "week": 0, "day": 0}
        C.busiest_day()
        got.append(C.ledger["busiest_day"]["counted"])
    assert got[0] == got[1]


# ------------------------------------- a month with no merged PR is not searched ---
def _pr_stats_with(months_known: bool):
    prs = [p for p in _prs() if not p["mergedAt"].startswith(("2026-04", "2026-05", "2026-06"))]
    gql = TimeoutGql(prs)
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(100, 1)}})
    c = wg.Client(budget=500, runner=fake, graphql=gql, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=LA)
    C.ledger["repos"] = [{"name": "web", "full_name": "acme/web", "private": True,
                          "counts": {"total": {"value": 100, "evidence": wc.EXACT}}}]
    if months_known:  # merged_prs' month counts, as the search answers them
        C.ledger["prs"] = {"scopes": ["repo:acme/web"], "months": {
            k: {"value": sum(1 for p in prs if ms.strftime("%Y-%m-%dT%H:%M:%SZ") <= p["mergedAt"]
                             <= me.strftime("%Y-%m-%dT%H:%M:%SZ")), "evidence": wc.EXACT}
            for k, ms, me in col.months_in(WINDOW)}}
    C.pr_stats()
    return C.ledger["pr_stats"], gql.asked


def test_a_month_with_no_merged_pr_is_not_searched():
    known, asked = _pr_stats_with(True)
    unknown, asked_before = _pr_stats_with(False)
    assert known["prs"] == unknown["prs"] and known["months_read"] == unknown["months_read"] == 12
    assert asked == asked_before - 3, (asked, asked_before)  # April, May and June: no request


# ------------------------------------------- the top workflow's leading count ----
def _three_to_one_year(n=100_000):
    """A busy repo where one workflow ("CI") runs three times for every run of "Lint"."""
    runs = F.make_runs(n, 7, workflows=("CI", "CI", "CI", "Lint"))
    for r in runs:
        if r["name"] == "CI":
            r["workflow_id"] = 701
    return runs


def test_the_top_workflow_on_a_busy_repo_spends_its_15_calls_at_most():
    # mastra, home-assistant, better-auth, langfuse: the leading count split a 500k-run
    # workflow under the 2,500 cap until every call but the held ones was gone (~150-178)
    runs = _three_to_one_year()
    fake = F.FakeGitHub(repos={"mastra": {"runs": runs, "private": False}})
    c = wg.Client(budget=500, runner=fake, graphql=fake.graphql, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=LA, seed=2026)
    spent = {}
    real = C.top_workflow

    def timed():
        before = c.spent
        real()
        spent["top"] = c.spent - before
    C.top_workflow = timed
    led = C.run(F.one_repo(C), col.plan_card_share(c.remaining()))
    tw = led.get("top_workflow")
    truth = sum(1 for r in runs if r["workflow_id"] == 701 and r["created"] >= WINDOW["start"])
    assert spent["top"] <= col.TOP_DIP, (spent, tw)
    assert tw and tw["workflow_id"] == 701 and tw["count"]["evidence"] in (wc.EXACT, wc.ESTIMATE), tw
    assert abs(tw["count"]["value"] - truth) <= 0.1 * truth, (tw["count"], truth)
    assert c.spent <= 500


def _peak_stub(C, ranks, cost=1):
    """Ranking and counting stubbed on `C`: `ranks` maps (refine, discovery) to the days
    put forward; every day costs `cost` reads and counts to its day of the month."""
    asked = []

    def by_counters(full, first, last, can, refine=col.PEAK_REFINE, discovery=col.PEAK_DISCOVERY):
        asked.append((refine, discovery))
        return ranks.get((refine, discovery), [])

    def count_days(days, repos, calls, used=None):
        out = {}
        for d in days:
            if calls < cost:
                break
            calls -= cost
            used[0] += cost
            out[d.isoformat()] = {"value": d.day, "evidence": wc.EXACT}
        return out
    C.peak_by_counters, C.count_days = by_counters, count_days
    return asked


def test_calls_left_after_the_ranked_days_go_to_a_wider_ranking():
    # better-auth on run 12: every ranked day counted with 165 of 500 calls unspent
    C, c, _fake = _big_repo_collector(SPIKY, spent=400)
    first = [date(2026, 11, d) for d in (3, 4)]
    wide = first + [date(2026, 11, 28)]
    asked = _peak_stub(C, {(col.PEAK_REFINE, col.PEAK_DISCOVERY): first, col.PEAK_WIDEN[0]: wide})
    reads = [0]
    C._peak_day(["acme/mastra"], date(2026, 1, 1), date(2026, 12, 16), 10, reads, lambda: True, c.spent)
    bd = C.ledger["busiest_day"]
    assert bd["best"] == {"day": "2026-11-28", "value": 28}  # only the wider ranking put it forward
    assert bd["candidates"] == 3 and bd["ranked_days"] == 3
    assert asked[:2] == [(col.PEAK_REFINE, col.PEAK_DISCOVERY), col.PEAK_WIDEN[0]]
    assert reads[0] <= 10  # never past the calls the phase was given


def test_no_wider_ranking_when_the_calls_ran_out_on_the_ranked_days():
    # mastra on run 12: 21 calls left, not enough for every ranked day
    C, c, _fake = _big_repo_collector(SPIKY, spent=479)
    first = [date(2026, 10, d) for d in range(1, 8)]
    asked = _peak_stub(C, {(col.PEAK_REFINE, col.PEAK_DISCOVERY): first, col.PEAK_WIDEN[0]: first + [date(2026, 11, 30)]},
                       cost=3)
    reads = [0]
    C._peak_day(["acme/mastra"], date(2026, 1, 1), date(2026, 12, 16), 12, reads, lambda: True, c.spent)
    assert asked == [(col.PEAK_REFINE, col.PEAK_DISCOVERY)]
    assert C.ledger["busiest_day"]["candidates"] == 4 and reads[0] == 12


def test_a_run_two_stretches_list_is_recorded_once():
    # 120 runs in February: each stretch lists the newest page before its point, so in a
    # month this sparse the stretches overlap, and the start times, workflow tallies and
    # PR-wait inputs had taken each run once per stretch that listed it (193 for 120)
    feb = F.make_runs(120, 5, start=datetime(2026, 2, 5, tzinfo=timezone.utc), days=20)
    fake = F.FakeGitHub(repos={"web": {"runs": feb, "private": True}})
    c = wg.Client(budget=500, runner=fake, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=timezone.utc, seed=3)
    C.run(F.one_repo(C), col.plan_card_share(c.remaining()))
    clock = C.ledger["clock"]["acme/web"]["2026-02"]
    keys = [tuple(map(str, row)) for row in clock]
    assert len(keys) == len(set(keys)) and len(keys) <= 120, (len(keys), len(set(keys)))
    tally = C._wf["acme/web"]
    assert tally["seen"] <= 120, tally["seen"]
