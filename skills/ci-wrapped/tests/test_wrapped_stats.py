"""ci-wrapped: the year's fun stats (busiest day counted exactly, the clock, what
starts runs, the longest job, fastest and slowest workflow, PR open-to-merge and
the biggest PR) and the metric names set under every headline number."""
from __future__ import annotations

import os
import random
import json
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import wrapped_collect as col
import wrapped_counts as wc
import wrapped_estimate as we
import wrapped_fakegh as F
import wrapped_gh as wg
import wrapped_render as rend
import wrapped_story as story
from wrapped_gh import Response

wg.SEARCH_GAP_S = 0.0
wg.SEARCH_RETRY_S = 0

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)
WINDOW = col.window_for(2026, False, NOW)
MONTHS = [m[0] for m in col.months_in(WINDOW)]
UTC = ZoneInfo("UTC")


def _collector(fake, budget=500, tz=UTC, graphql=None):
    c = wg.Client(budget=budget, runner=fake, graphql=graphql, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=tz)
    return C, c


def _spike_runs(n_bg, day, n_day, seed=5):
    """n_bg runs spread over the year, plus n_day runs on one UTC day."""
    runs = F.make_runs(n_bg, seed, days=340)
    rng = random.Random(seed + 1)
    base = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    for i in range(n_day):
        runs.append({"id": 9_000_000_000 + i, "created": base + timedelta(seconds=rng.randrange(86400)),
                     "event": "push", "actor": "dev", "conclusion": "success", "name": "CI",
                     "workflow_id": seed * 100 + 1, "jobs": [{"name": "build", "labels": ["ubuntu-latest"],
                                                              "seconds": 60}]})
    runs.sort(key=lambda r: r["created"], reverse=True)
    return runs


def _truth(runs, day, tz=timezone.utc):
    a = datetime(day.year, day.month, day.day, tzinfo=tz)
    b = a + timedelta(days=1)
    return sum(1 for r in runs if a <= r["created"] < b)


# ------------------------------------------------------- busiest day ----
def test_a_day_over_the_count_cap_is_split_into_windows_and_counted_exactly():
    spike = date(2026, 6, 10)
    runs = _spike_runs(4000, spike, 6200)
    fake = F.FakeGitHub(repos={"core": {"runs": runs}})
    C, c = _collector(fake)
    C.ledger["repos"] = [{"name": "core", "full_name": "acme/core", "private": True,
                          "counts": {"total": {"value": 10200, "evidence": wc.EXACT}}}]
    got = C.count_days([spike, date(2026, 6, 11)], ["acme/core"], calls=40)
    want = _truth(runs, spike)
    assert want > wc.COUNT_CAP
    assert got[spike.isoformat()] == {"value": want, "evidence": wc.EXACT}
    day_reads = [u for u in fake.calls if "created=2026-06-10" in u]
    assert len(day_reads) >= 2  # read in windows: no single read can hold a day past the cap


def test_counting_days_stops_at_its_call_cap_and_never_claims_a_partial_day():
    spike = date(2026, 6, 10)
    runs = _spike_runs(4000, spike, 6200)
    fake = F.FakeGitHub(repos={"core": {"runs": runs}})
    C, c = _collector(fake)
    C.ledger["repos"] = [{"name": "core", "full_name": "acme/core", "private": True,
                          "counts": {"total": {"value": 10200, "evidence": wc.EXACT}}}]
    before = c.spent
    got = C.count_days([date(2026, 6, 11), spike], ["acme/core"], calls=2)
    assert c.spent - before <= 2
    assert got.get("2026-06-11", {}).get("evidence") == wc.EXACT
    assert spike.isoformat() not in got or got[spike.isoformat()]["evidence"] != wc.EXACT



def test_a_local_day_reaching_into_a_quiet_utc_month_still_counts_its_runs():
    # 1 July in Tokyo starts at 15:00 UTC on 30 June: a repo with runs in those hours
    # and none in July (UTC) must not be skipped for July's zero
    tokyo = ZoneInfo("Asia/Tokyo")
    base = datetime(2026, 6, 30, 16, tzinfo=timezone.utc)
    runs = [{"id": 8_000_000 + i, "created": base + timedelta(minutes=5 * i), "event": "push", "actor": "dev",
             "conclusion": "success", "name": "CI", "workflow_id": 1,
             "jobs": [{"name": "build", "labels": ["ubuntu-latest"], "seconds": 60}]} for i in range(40)]
    runs.sort(key=lambda r: r["created"], reverse=True)
    fake = F.FakeGitHub(repos={"core": {"runs": runs}})
    C, c = _collector(fake, tz=tokyo)
    C.ledger["repos"] = [{"name": "core", "full_name": "acme/core", "private": True,
                          "counts": {"total": {"value": 40, "evidence": wc.EXACT}}}]
    C.ledger["month_counts"] = {"acme/core": {"2026-06": {"value": 40, "evidence": wc.EXACT},
                                              "2026-07": {"value": 0, "evidence": wc.EXACT}}}
    got = C.count_days([date(2026, 7, 1)], ["acme/core"], calls=10)
    assert got["2026-07-01"] == {"value": _truth(runs, date(2026, 7, 1), tokyo), "evidence": wc.EXACT}
    assert got["2026-07-01"]["value"] == 40

def _whole_run(fake, budget=500, tz=UTC, graphql=None):
    C, c = _collector(fake, budget, tz, graphql)
    led = C.run(F.one_repo(C), col.plan_card_share(c.remaining()))
    return led, c


@pytest.fixture(scope="module")
def spike_case():
    spike = date(2026, 9, 16)
    runs = _spike_runs(30_000, spike, 7000, seed=8)
    fake = F.FakeGitHub(repos={"core": {"runs": runs}, "docs": {"runs": F.make_runs(400, 9)}})
    led, c = _whole_run(fake)
    return led, c, runs, spike, fake


def test_the_busiest_day_is_counted_exactly_and_the_run_stays_in_budget(spike_case):
    led, c, runs, spike, _fake = spike_case
    bd = led["busiest_day"]
    assert c.spent <= c.budget == 500
    assert 0 < bd["calls"] <= col.DAY_HOLD_SHARE * c.budget
    assert bd["tz"] == "UTC" and bd["best"]
    best = bd["best"]
    counted = [d for d in bd["counted"] if d["evidence"] == wc.EXACT]
    assert len(counted) >= 3
    # every exact count is the true count of that day, over every repo the day counted
    for d in counted:
        day = date.fromisoformat(d["day"])
        truth = _truth(runs, day) + (_truth(F.make_runs(400, 9), day) if bd["scope"] == "account" else 0)
        assert d["value"] == truth, d
    assert best["value"] == max(d["value"] for d in counted)
    assert best["day"] == spike.isoformat()  # the spike's month is the busiest; its days are candidates


def test_the_sample_shrinks_to_make_room_for_the_day_counts(spike_case):
    led, c, *_ = spike_case
    # the day phase ran after the samples, inside the same budget
    assert led["busiest_day"]["calls"] >= 10
    assert led["usage"]["spent"] <= led["usage"]["budget"]


def test_busiest_day_is_deterministic_for_a_seed():
    def one():
        fake = F.FakeGitHub(repos={"core": {"runs": _spike_runs(20_000, date(2026, 5, 5), 3000, seed=3)}})
        return _whole_run(fake)[0]["busiest_day"]
    a, b = one(), one()
    assert a == b


def test_the_busiest_day_follows_the_timezone():
    # 3,000 runs between 02:00 and 05:00 UTC on 2026-04-08: in Los Angeles that is the 7th
    runs = F.make_runs(3000, 4, days=340)
    base = datetime(2026, 4, 8, 2, tzinfo=timezone.utc)
    rng = random.Random(1)
    runs += [{"id": 8_000_000 + i, "created": base + timedelta(seconds=rng.randrange(3 * 3600)), "event": "push",
              "actor": "dev", "conclusion": "success", "name": "CI", "workflow_id": 401,
              "jobs": [{"name": "b", "labels": ["ubuntu-latest"], "seconds": 30}]} for i in range(3000)]
    runs.sort(key=lambda r: r["created"], reverse=True)
    la = ZoneInfo("America/Los_Angeles")
    fake = F.FakeGitHub(repos={"core": {"runs": runs}})
    C, c = _collector(fake, tz=la)
    C.ledger["repos"] = [{"name": "core", "full_name": "acme/core", "private": True,
                          "counts": {"total": {"value": 6000, "evidence": wc.EXACT}}}]
    got = C.count_days([date(2026, 4, 7)], ["acme/core"], calls=20)
    assert got["2026-04-07"]["value"] == _truth(runs, date(2026, 4, 7), la)
    assert got["2026-04-07"]["value"] >= 3000


def test_a_partial_count_shows_the_best_exact_day_found_and_says_so():
    led = {"busiest_day": {"tz": "UTC", "scope": "repo", "repo": "a/x", "candidates": 15, "calls": 50,
                           "counted": [{"day": "2026-06-10", "value": 9812, "evidence": wc.EXACT},
                                       {"day": "2026-06-11", "value": 2500, "evidence": wc.FLOOR}],
                           "best": {"day": "2026-06-10", "value": 9812}}}
    bd = we.busiest_day(led)
    assert bd["value"] == 9812 and bd["exact_of"] == 1 and bd["candidates"] == 15
    page_bits = rend._busiest_day_tile(bd)
    # the exact count is the figure (printed whole), the day under its name
    assert page_bits["value"] == "9,812" and "Jun 10" in page_bits["sub"]
    note = rend._busiest_day_note(dict(bd, tz_label="UTC"))
    assert "busiest of the 1 likeliest days counted" in note


# -------------------------------------------------- what starts runs ----
def test_what_starts_runs_by_event_and_bots():
    stamps = ([["2026-03-01T00:00:00Z", "pull_request", "s", "u", ""]] * 50
              + [["2026-03-01T00:00:00Z", "push", "s", "u", ""]] * 20
              + [["2026-03-01T00:00:00Z", "schedule", "s", "u", "github-actions[bot]"]] * 10
              + [["2026-03-01T00:00:00Z", "pull_request", "s", "u", "dependabot[bot]"]] * 15
              + [["2026-03-01T00:00:00Z", "workflow_dispatch", "s", "u", ""]] * 3
              + [["2026-03-01T00:00:00Z", "release", "s", "u", ""]] * 2)
    led = {"repos": [{"full_name": "a/x", "counts": {"total": {"value": 100, "evidence": wc.EXACT}}}],
           "month_counts": {"a/x": {"2026-03": {"value": 100, "evidence": wc.EXACT}}}, "clock": {"a/x": {"2026-03": stamps}}}
    s = we.starts(led)
    ev = dict(s["events"])
    assert ev["pull_request"] == pytest.approx(0.65) and ev["push"] == pytest.approx(0.2)
    assert ev["schedule"] == pytest.approx(0.1) and ev["workflow_dispatch"] == pytest.approx(0.03)
    assert ev["other"] == pytest.approx(0.02)
    assert s["bots"] == pytest.approx(0.25) and s["bot_names"][0] == "Dependabot"
    # an older ledger with no actor recorded names no bot share
    old = {**led, "clock": {"a/x": {"2026-03": [x[:4] for x in stamps]}}}
    assert we.starts(old)["bots"] is None


def test_the_collector_records_who_started_each_listed_run():
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(300, 2, bot_share=0.3)}})
    led, _ = _whole_run(fake)
    stamps = [s for st in led["clock"]["acme/web"].values() for s in st]
    assert any(len(s) >= 5 and s[4] == "dependabot[bot]" for s in stamps)
    assert all(len(s) >= 5 and s[4] in ("", "dependabot[bot]") for s in stamps)  # people stay unnamed


# -------------------------------------------- longest job, workflows ----
def _smp(wf, jobs, wall, repo="a/x"):
    return {"repo": repo, "month": "2026-03", "workflow": wf, "workflow_key": wf, "event": "push",
            "jobs": [{"name": n, "labels": ["ubuntu-latest"], "seconds": s, "day": "2026-03-01"} for n, s in jobs],
            "wall": wall}


def test_longest_job_and_fastest_and_slowest_workflow():
    n = we.SPEED_MIN_SAMPLES
    led = {"samples": [_smp("CI", [("test", 600), ("lint", 40)], 700) for _ in range(n)]
           + [_smp("Nightly", [("e2e", 7200)], 7300) for _ in range(n)]
           + [_smp("Labeler", [], 3) for _ in range(n + 2)]  # every job skipped: never the fastest
           + [_smp("Zero", [("noop", 0)], 0) for _ in range(n + 2)]  # zero-length: never the fastest
           + [_smp("Docs", [("build", 90)], 120) for _ in range(n - 1)]}  # under the minimum
    lj = we.longest_job(led)
    assert (lj["job"], lj["workflow"], lj["seconds"]) == ("e2e", "Nightly", 7200)
    sp = we.workflow_speeds(led)
    assert sp["slowest"]["workflow"] == "Nightly" and sp["slowest"]["seconds"] == 7300
    assert sp["fastest"]["workflow"] == "CI" and sp["fastest"]["seconds"] == 700
    assert sp["workflows"] == 2


def test_a_sample_records_the_runs_wall_time():
    fake = F.FakeGitHub(repos={"web": {"runs": [dict(r, wall=420) for r in F.make_runs(200, 3)]}})
    led, _ = _whole_run(fake)
    assert led["samples"] and all(s["wall"] == 420 for s in led["samples"])


# --------------------------------------------- PR open-to-merge, size ----
def _pr_nodes(n, seed, start, step_h=7):
    rng = random.Random(seed)
    out = []
    for i in range(n):
        m = start + timedelta(hours=step_h * i)
        out.append({"number": 1000 + i, "createdAt": (m - timedelta(hours=1 + i % 9)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "mergedAt": m.strftime("%Y-%m-%dT%H:%M:%SZ"), "additions": rng.randrange(1, 300),
                    "deletions": rng.randrange(0, 100), "title": "SECRET TITLE", "author": {"login": "someperson"},
                    "repository": {"nameWithOwner": "acme/web"}})
    return out


class GqlPages:
    """A GraphQL endpoint for the PR-stats search: each aliased search answers
    the PRs merged in its range, up to 100, from a fixed list."""
    def __init__(self, prs, refuse=False, fallback=None):
        self.prs, self.refuse, self.calls, self.fallback = prs, refuse, 0, fallback

    def __call__(self, query, variables):
        self.calls += 1
        if self.refuse:
            return Response(status=403, headers={}, body={
                "message": "GitHub GraphQL is not available from Claude Code sessions."})
        if self.fallback is not None and "search(" not in query:  # the jobs reads and the points probe
            return self.fallback(query, variables)
        data = {}
        for alias, var in re.findall(r"(\w+):\s*search\(query:\s*\$(\w+)", query):
            q = variables[var]
            m = re.search(r"merged:(\S+)\.\.(\S+)", q)
            if "nodes" not in query:  # a count search (the card's PR counts): the same PRs, merged in range
                plain = m and "is:merged" in q and "author:" not in q and "in:body" not in q  # no agent signal
                data[alias] = {"issueCount": sum(1 for p in self.prs if plain
                                                 and m.group(1) <= p["mergedAt"] <= m.group(2))}
                continue
            lo, hi = m.group(1), m.group(2)
            got = [p for p in self.prs if lo <= p["mergedAt"] <= hi]
            got.sort(key=lambda p: p["mergedAt"], reverse=True)
            data[alias] = {"issueCount": len(got), "nodes": got[:100]}
        for alias in re.findall(r"(\w+):\s*(?:organization|user)\(login", query):
            data[alias] = {"id": "O"}
        return Response(status=200, headers={}, body={"data": data})


def test_pr_median_and_biggest_pr_from_graphql_pages():
    prs = _pr_nodes(150, 1, datetime(2026, 2, 1, tzinfo=timezone.utc)) \
        + _pr_nodes(150, 2, datetime(2026, 10, 1, tzinfo=timezone.utc))
    prs[7]["additions"], prs[7]["deletions"] = 9000, 1234
    prs[7]["title"] = "Rewrite the\nscheduler"
    for k, p in enumerate(prs[150:]):
        p["number"] = 2000 + k  # one repo's PR numbers are unique
    gql = GqlPages(prs)
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(100, 1)}})
    C, c = _collector(fake, graphql=gql)
    C.ledger["repos"] = [{"name": "web", "full_name": "acme/web", "private": True,
                          "counts": {"total": {"value": 100, "evidence": wc.EXACT}}}]
    C.pr_stats()
    st = we.pr_stats(C.ledger)
    assert gql.calls <= col.PR_STATS_REQUESTS
    read = C.ledger["pr_stats"]["prs"]
    assert {p[0][:7] for p in read} >= {"2026-02", "2026-10"}  # spread across months, not only the last
    hours = sorted((datetime.fromisoformat(p[1].replace("Z", "+00:00"))
                    - datetime.fromisoformat(p[0].replace("Z", "+00:00"))).total_seconds() / 3600 for p in read)
    assert st["median_hours"] == pytest.approx(we._median(hours))
    assert st["read"] == len(read) and st["read"] > 100
    assert st["biggest"]["lines"] == 10234 and st["biggest"]["number"] == 1007
    led_text = repr(C.ledger)
    # the biggest PR's title only, read in the same search; no other title, no author
    assert C.ledger["pr_stats"]["biggest_title"] == "Rewrite the\nscheduler"
    assert st["biggest"]["title"] == "Rewrite the\nscheduler"
    assert "SECRET TITLE" not in led_text and "someperson" not in led_text


def test_a_graphql_refusal_leaves_the_pr_stats_off_after_one_attempt():
    gql = GqlPages([], refuse=True)
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(300, 1)}})
    led, c = _whole_run(fake, graphql=gql)
    assert gql.calls == 1  # the card's PR counts tried once; nothing retried GraphQL after the refusal
    assert c.gql_off
    assert we.pr_stats(led) is None
    page = rend.render_page(led, MONTHS, len(MONTHS))
    assert "open to merge" not in page.lower() and "biggest pr" not in page.lower()



def _pr_collector(gql, cache_dir=None):
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(100, 1)}})
    c = wg.Client(budget=500, runner=fake, graphql=gql, cache_dir=cache_dir, progress=lambda s: None)
    c.identity = "someone"
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=UTC)
    C.ledger["repos"] = [{"name": "web", "full_name": "acme/web", "private": True,
                          "counts": {"total": {"value": 100, "evidence": wc.EXACT}}}]
    return C, c


def test_a_rerun_reads_the_pr_pages_from_the_cache(tmp_path):
    prs = _pr_nodes(150, 1, datetime(2026, 2, 1, tzinfo=timezone.utc))
    gql = GqlPages(prs)
    C1, c1 = _pr_collector(gql, str(tmp_path))
    C1.pr_stats()
    first = gql.calls
    assert first >= 1
    C2, c2 = _pr_collector(gql, str(tmp_path))
    spent = c2.spent
    C2.pr_stats()
    assert gql.calls == first  # the rerun asked GraphQL nothing
    assert c2.spent == spent
    assert C2.ledger["pr_stats"] == C1.ledger["pr_stats"]


def test_pr_months_the_requests_did_not_reach_are_named_on_the_page():
    prs = _pr_nodes(300, 1, datetime(2026, 1, 3, tzinfo=timezone.utc), step_h=26)
    gql = GqlPages(prs)
    C, c = _pr_collector(gql)
    # ten search scopes a month: 120 searches (each one page), of which the requests reach the first months
    reach = col.PR_STATS_REQUESTS // 10
    C.ledger["prs"] = {"scopes": [f"repo:acme/r{i}" for i in range(10)]}
    C.pr_stats()
    ps = C.ledger["pr_stats"]
    assert gql.calls == col.PR_STATS_REQUESTS
    assert ps["all_months"] is False and ps["months_read"] == reach and ps["months"] == len(MONTHS)
    st = we.pr_stats(C.ledger)
    assert (st["months_read"], st["months"]) == (reach, len(MONTHS))
    led = dict(C.ledger)
    page = rend.render_page(led, MONTHS, len(MONTHS), tz=UTC)
    text = re.sub(r"<[^>]+>", " ", page)
    assert "from each month of the window" not in text
    first_missing = datetime(2026, reach + 1, 1).strftime("%B")
    assert f"{reach} of the window" in text and f"{first_missing} to December were not read" in text
    assert f"{reach} of 12 months" in text  # the story's screen says so too

def test_without_a_graphql_client_the_pr_stats_are_skipped():
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(100, 1)}})
    C, c = _collector(fake)
    C.ledger["repos"] = []
    C.pr_stats()
    assert we.pr_stats(C.ledger) is None and c.spent <= 3


# ------------------------------------------------ the page ----
def _stats_ledger():
    fake = F.FakeGitHub(repos={"web": {"runs": [dict(r, wall=200 + (r["id"] % 900))
                                                for r in F.make_runs(3000, 6, bot_share=0.2,
                                                                     workflows=("CI", "Nightly", "Lint"))]}})
    prs = _pr_nodes(120, 3, datetime(2026, 3, 1, tzinfo=timezone.utc))
    return _whole_run(fake, graphql=GqlPages(prs, fallback=fake.graphql))[0]


@pytest.fixture(scope="module")
def stats_page():
    led = _stats_ledger()
    page = rend.render_page(led, MONTHS, len(MONTHS), tz=UTC)
    return led, page


def test_the_story_has_its_ten_screens_and_every_stat_a_report_row(stats_page):
    led, page = stats_page
    keys = re.findall(r'data-key="([a-z-]+)"', page)
    assert keys == ["intro", "prs", "minutes", "wait", "runs", "day", "big-pr", "ad", "card"], keys
    assert "hour" not in keys
    rep = re.search(r'<section class="report">.*</section>', page, re.S).group(0)
    for words in (rend.day_label(we.busiest_day(led)), "Busiest weekday", "10pm", "weekend", "pull request",
                  "Longest job", "Slowest workflow", "Fastest workflow", "open to merge", "Biggest PR"):
        assert words.lower() in rep.lower(), words


def test_only_the_biggest_prs_title_reaches_the_page_and_never_the_card(stats_page):
    led, page = stats_page
    assert "someperson" not in page  # no author, anywhere
    shot = lambda pg: re.search(r'<section class="scr[^"]*" data-key="big-pr".*?</section>', pg, re.S).group(0)  # noqa: E731
    # a private repo's biggest PR shows no title at all; a public one's, on its story screen only
    assert any(r["private"] for r in led["repos"]) and "SECRET TITLE" not in page
    public = json.loads(json.dumps(led))
    for r in public["repos"]:
        r["private"] = False
    pub = rend.render_page(public, MONTHS, len(MONTHS), tz=UTC)
    assert '<span class="prt">SECRET TITLE</span>' in shot(pub)
    card = re.search(r'<section class="card".*?</section>', pub, re.S).group(0)
    assert "SECRET TITLE" not in card
    anon = rend.render_page(led, MONTHS, len(MONTHS), anonymous=True, tz=UTC)
    assert "SECRET TITLE" not in anon


def test_estimates_say_about_and_exact_counts_print_whole(stats_page):
    led, page = stats_page
    bd = led["busiest_day"]["best"]
    assert f"{bd['value']:,}" in page
    rep = re.search(r'<section class="report">.*</section>', page, re.S).group(0)
    night = re.search(r'<div class="rstat">(?:(?!</div>).)*10pm and 6am.*?</div>', rep, re.S).group(0)
    assert '<i class="mk">~</i>' in night
    assert "UTC" in rep


def test_there_is_no_busiest_hour_anywhere(stats_page):
    led, page = stats_page
    assert "busiest hour" not in page.lower() and 'data-key="hour"' not in page
    assert "hour" not in (we.card(led, MONTHS).get("week") or {})


def test_the_page_stays_self_contained_with_the_new_stats(stats_page):
    _led, page = stats_page
    assert page.count("<script") == 1
    assert not re.search(r'src\s*=\s*"(https?:)?//', page)
    assert not re.search(r"url\((?!data:)", page)


# ------------------------------------- the metric name under every number ----
def _numbers_have_labels(html: str, num_re: str):
    """Every headline number element is followed straight away by a metric label."""
    hits = list(re.finditer(num_re, html, re.S))
    assert hits
    for m in hits:
        rest = html[m.end():]
        assert re.match(r'\s*<(p|span) class="metric"[^>]*>[^<]+', rest), rest[:160]


def test_every_card_number_has_its_metric_name_under_it(stats_page):
    _led, page = stats_page
    card = re.search(r'<section class="card".*?</section>', page, re.S).group(0)
    _numbers_have_labels(card, r'<b class="num"[^>]*>.*?</b>')
    level = re.search(r'<div class="level">.*?</div>', card, re.S).group(0)
    _numbers_have_labels(level, r'<b class="lvl">.*?</b>')


def test_every_story_figure_has_its_metric_name_under_it(stats_page):
    _led, page = stats_page
    st = re.search(r'<div class="story" id="story" hidden>.*?<section class="scr t-card"', page, re.S).group(0)
    _numbers_have_labels(st, r'<p class="(?:sfig|sname|sline)"[^>]*>.*?</p>')


def test_report_stat_tiles_have_their_metric_name_under_them(stats_page):
    _led, page = stats_page
    rep = re.search(r'<section class="report">.*</section>', page, re.S).group(0)
    _numbers_have_labels(rep, r'<b class="rnum">.*?</b>')


def _mastra_sized(graphql: bool):
    """One busy repo (100,000 runs over the year, four workflows, 900 merged PRs),
    on the GraphQL path or the REST-only one."""
    rng = random.Random(11)
    prs = []
    for _ in range(900):
        m = datetime(2026, 1, 2, tzinfo=timezone.utc) + timedelta(seconds=rng.randrange(340 * 86400))
        prs.append({"merged": m, "created": m - timedelta(hours=rng.randrange(1, 90)), "author": "dev", "body": "",
                    "additions": rng.randrange(1, 900), "deletions": rng.randrange(0, 400)})
    fake = F.FakeGitHub(repos={"mastra": {"runs": F.make_runs(100_000, 7, workflows=("CI", "Lint", "E2E", "Docs")),
                                          "prs": prs}})
    led, c = _whole_run(fake, graphql=fake.graphql if graphql else None)
    return led, c, fake


@pytest.mark.parametrize("graphql", [True, False], ids=["graphql", "rest-only"])
def test_a_busy_repo_fits_the_busiest_day_in_the_rest_budget_on_both_paths(graphql):
    led, c, fake = _mastra_sized(graphql)
    rest_calls = len(fake.calls)
    assert c.spent <= c.budget == 500 and rest_calls <= 500  # every REST call, label reads and day counts included
    bd = we.busiest_day(led)
    # the day is the run's last phase: it takes every call left, and never more
    assert bd and bd["value"] > 0 and 0 < led["busiest_day"]["calls"] and c.spent <= c.budget
    wk = we.week(led)  # the week's days counted exactly too, inside the same budget
    assert wk and wk["days"] >= 14 and led["week"]["calls"] <= col.WEEK_CALLS
    assert led["samples"]
    if graphql:
        assert led["jobs_read"]["path"] == "graphql" and we.pr_stats(led) is not None
        assert 1 <= led["pr_stats"]["requests"] <= col.PR_STATS_REQUESTS
    else:
        assert c.gql_requests == 0 and "pr_stats" not in led



# ------------------------------- weekday, night and weekend from counted days ----
WEEK_WEIGHT = (1.0, 3.0, 1.0, 1.0, 1.0, 0.3, 0.3)  # Tuesday leads; weekends are quiet
NIGHT = 0.25  # of each day's runs start 22:00-06:00 UTC


def _weekly_runs(seed=3, per_day=60):
    rng = random.Random(seed)
    runs, i = [], 0
    day = datetime(2026, 1, 1, tzinfo=timezone.utc)
    while day < datetime(2026, 12, 10, tzinfo=timezone.utc):
        n = int(per_day * WEEK_WEIGHT[day.weekday()])
        for k in range(n):
            if k < round(n * NIGHT):
                sec = rng.choice((rng.randrange(0, 6 * 3600), rng.randrange(22 * 3600, 86400)))
            else:
                sec = rng.randrange(6 * 3600, 22 * 3600)
            i += 1
            runs.append({"id": 7_000_000 + i, "created": day + timedelta(seconds=sec), "event": "push",
                         "actor": "dev", "conclusion": "success", "name": "CI", "workflow_id": 301,
                         "jobs": [{"name": "build", "labels": ["ubuntu-latest"], "seconds": 60}]})
        day += timedelta(days=1)
    runs.sort(key=lambda r: r["created"], reverse=True)
    return runs


def _week_of(seed):
    fake = F.FakeGitHub(repos={"core": {"runs": _weekly_runs()}})
    c = wg.Client(budget=500, runner=fake, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=UTC, seed=seed)
    led = C.run(F.one_repo(C), col.plan_card_share(c.remaining()))
    return led, c


def test_weekday_night_and_weekend_come_from_counted_days_and_hold_between_seeds(monkeypatch):
    # this year's sample is thin enough to be busy (`we.busy`), which reads only the weekend:
    # the full week is what is checked here
    monkeypatch.setattr(we, "BUSY_SAMPLE_SHARE", 0.0)
    (la, ca), (lb, cb) = _week_of(1), _week_of(2)
    wa, wb = we.week(la), we.week(lb)
    assert wa and wb
    assert wa["weekday"] == wb["weekday"] == 1  # Tuesday, on both seeds
    truth_weekend = (WEEK_WEIGHT[5] + WEEK_WEIGHT[6]) / sum(WEEK_WEIGHT)
    for w in (wa, wb):
        assert w["days"] >= 14 and w["calls"] <= col.WEEK_CALLS
        assert abs(w["night"] - NIGHT) < 0.04 and abs(w["weekend"] - truth_weekend) < 0.04
    assert abs(wa["night"] - wb["night"]) < 0.04 and abs(wa["weekend"] - wb["weekend"]) < 0.04
    assert ca.spent <= 500 and cb.spent <= 500


def test_the_weekday_days_are_spread_across_every_weekday():
    led, _ = _week_of(5)
    days = [date.fromisoformat(d[0]) for d in led["week"]["days"]]
    per = [sum(1 for d in days if d.weekday() == k) for k in range(7)]
    assert min(per) >= 2 and max(per) - min(per) <= 1
    assert len({d.month for d in days}) >= 6  # spread across the year, not bunched


# ----------------------------------------------------- PR stats on a real run ----
class FlakyGql(GqlPages):
    """GitHub's search over 100 merged PRs a month sometimes times out (a 502, or
    gh failing): the first PR-stats request fails, the rest answer."""
    def __init__(self, prs, fail_first=1, fallback=None):
        super().__init__(prs, fallback=fallback)
        self.pr_asks = 0
        self.fail_first = fail_first

    def __call__(self, query, variables):
        if "nodes {" in query and "search(" in query:
            self.pr_asks += 1
            if self.pr_asks <= self.fail_first:
                self.calls += 1
                return Response(status=0, headers={}, body={})
        return super().__call__(query, variables)


def test_a_failed_pr_request_skips_its_months_and_leaves_graphql_on():
    prs = _pr_nodes(300, 1, datetime(2026, 1, 3, tzinfo=timezone.utc), step_h=26)
    gql = FlakyGql(prs)
    C, c = _pr_collector(gql)
    C.pr_stats()
    ps = C.ledger.get("pr_stats")
    assert ps and len(ps["prs"]) > 100  # the later months were still read
    assert c.gql_off is None  # the sampled jobs can still be read through GraphQL


def test_pr_stats_are_read_without_a_login_or_a_cache():
    prs = _pr_nodes(150, 1, datetime(2026, 2, 1, tzinfo=timezone.utc))
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(100, 1)}})
    c = wg.Client(budget=500, runner=fake, graphql=GqlPages(prs), cache_dir=None, progress=lambda s: None)
    c.identity = None  # as on Actions with GITHUB_TOKEN: no login, so no cache
    C = col.Collector(c, fake.account, WINDOW, now=NOW, tz=UTC)
    C.ledger["account"] = {"name": "acme", "kind": "org"}
    C.ledger["repos"] = [{"name": "web", "full_name": "acme/web", "private": True,
                          "counts": {"total": {"value": 100, "evidence": wc.EXACT}}}]
    C.pr_stats()
    assert we.pr_stats(C.ledger)["read"] >= 100


# ------------------------------------------- workflow names, never run titles ----
def test_a_workflow_is_named_by_its_workflow_never_by_a_run_title():
    runs = F.make_runs(3000, 4, workflows=("CI", "Lint"))
    for r in runs:
        r["wall"] = 120 + r["id"] % 600
        if r["name"] == "Lint":  # a workflow with `run-name:` titles each run
            r["name"] = f"PR #{r['id'] % 9000}"
            r["path"] = ".github/workflows/pr-check.yml"
    fake = F.FakeGitHub(repos={"web": {"runs": runs}})
    led, _ = _whole_run(fake)
    c = we.card(led, MONTHS)
    page = rend.render_page(led, MONTHS, len(MONTHS), tz=UTC)
    names = {c["speeds"]["slowest"]["workflow"], c["speeds"]["fastest"]["workflow"]}
    assert names == {"CI", "pr-check"}, names
    assert not re.search(r"PR #\d+", page)



def test_a_ledger_without_workflow_names_never_names_a_workflow_by_a_run_title():
    smp = lambda name, key, wall: {"repo": "a/x", "workflow": name, "workflow_key": key, "wall": wall,  # noqa: E731
                                   "jobs": [{"name": "j", "seconds": 60}]}
    n = we.SPEED_MIN_SAMPLES
    led = {"samples": [smp("CI", "id:1", 100 + 10 * i) for i in range(n)]
           + [smp(f"PR #{i}", "id:2", 900 + i) for i in range(n)]}
    # the titled workflow has no name to show, so it is left out, and one workflow is no ranking
    assert we.workflow_speeds(led) is None
    led["samples"] += [smp("Lint", "id:3", 40 + i) for i in range(n)]
    sp = we.workflow_speeds(led)
    assert (sp["fastest"]["workflow"], sp["slowest"]["workflow"]) == ("Lint", "CI")

# ---------------------------------------------------------- what starts runs ----
def test_every_common_event_has_a_plain_name_and_everything_else_never_leads():
    mix = [("issue_comment", 45), ("pull_request", 22), ("workflow_run", 12), ("pull_request_target", 8),
           ("push", 4), ("schedule", 3), ("merge_group", 2), ("dynamic", 2), ("workflow_dispatch", 1),
           ("release", 1)]
    stamps = [["2026-03-01T00:00:00Z", e, "s", "u", ""] for e, n in mix for _ in range(n)]
    led = {"repos": [{"full_name": "a/x", "counts": {"total": {"value": 100, "evidence": wc.EXACT}}}],
           "month_counts": {"a/x": {"2026-03": {"value": 100, "evidence": wc.EXACT}}},
           "clock": {"a/x": {"2026-03": stamps}}}
    st = we.starts(led)
    ev = dict(st["events"])
    assert st["events"][0][0] == "issue_comment"
    assert ev["pull_request"] == pytest.approx(0.30)  # pull_request_target counted with pull requests
    assert ev["other"] == pytest.approx(0.01)
    words = {k: rend.EVENT_WORDS[k] for k, _v in st["events"]}
    assert words["issue_comment"] == "comments on PRs and issues"
    assert words["workflow_run"] == "other workflows finishing" and words["merge_group"] == "the merge queue"
    assert "everything else" not in words["dynamic"]


def test_everything_else_is_never_the_headline_even_when_largest():
    stamps = ([["2026-03-01T00:00:00Z", "release", "s", "u", ""]] * 60
              + [["2026-03-01T00:00:00Z", "push", "s", "u", ""]] * 40)
    led = {"repos": [{"full_name": "a/x", "counts": {"total": {"value": 100, "evidence": wc.EXACT}}}],
           "month_counts": {}, "clock": {"a/x": {"2026-03": stamps}}}
    st = we.starts(led)
    assert st["events"][0][0] != "other" and st["events"][-1][0] == "other"


# ------------------------------------------------------------ the card ----
@pytest.fixture(scope="module")
def full_card():
    """A card where every panel has a value: merged PRs (some by an agent), a top
    workflow, a busiest month and a busiest day."""
    rng = random.Random(4)
    prs = []
    for i in range(400):
        m = datetime(2026, 1, 5, tzinfo=timezone.utc) + timedelta(seconds=rng.randrange(330 * 86400))
        prs.append({"merged": m, "created": m - timedelta(hours=rng.randrange(1, 60)),
                    "author": "app/claude" if i % 9 == 0 else "dev", "body": "", "additions": 5, "deletions": 1})
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(6000, 8, workflows=("CI", "Lint")), "prs": prs}})
    led, _ = _whole_run(fake, graphql=fake.graphql)
    c = we.card(led, MONTHS)
    c["busiest"] = ("2026-11", wc.Figure(94000, wc.ESTIMATE))
    c["busiest_day"] = {"day": "2026-11-03", "value": 4321, "scope": "account", "tz": "UTC", "exact_of": 9,
                        "candidates": 9}
    return c


def test_the_card_keeps_its_ci_runs_figure_when_every_panel_has_a_value(full_card):
    card = rend.render_card(full_card, "acme", "2026")
    labels = re.findall(r'<span class="metric">(.*?)</span>', card)
    assert "PRs merged in 2026" in labels and "Top workflow" in labels, labels
    assert "CI runs in 2026" in labels, labels


def test_a_small_agent_share_never_reads_zero_percent_in_the_pill(full_card):
    c = dict(full_card)
    c["prs"] = dict(c["prs"], agents={"count": wc.Figure(22, wc.FLOOR), "pct": 0, "top": "Claude Code"})
    c["active_repos"] = wc.Figure(0, wc.EXACT)  # one repo: the pill carries the PR count and agent share
    pill = rend._pill(c)
    assert "by agents" in pill and "0%+" not in pill, pill


# ------------------------------------------------------------ StarSling's slide ----
import wrapped_rates as wr

GITHUB, SELF_HOSTED = wr.GITHUB, wr.SELF_HOSTED
_YEAR_MIN = {"monthly": {"minutes_total": 100_000}}


def test_a_repo_already_on_starsling_gets_the_thank_you():
    est = {"on_starsling": True, "already_starsling_minutes": 40_000}
    ad = story.ad_screen(_YEAR_MIN, est, None, "acme", "2026")
    assert ad["kind"] == "thanks"
    assert "Thanks for running on StarSling" in ad["body"] and "Move the rest of your CI" in ad["body"]
    assert "~28 days" in ad["body"] and "~40%" in ad["body"]
    assert "$" not in ad["body"]


def test_a_clear_priced_saving_shows_the_receipt_in_dollars():
    est = {"comparable": True, "saving": 1234.0, "saving_pct": 0.62, "current_net": 2000.0,
           "starsling": 766.0, "free_github": 144.0, "free_blacksmith": 0.0}
    ad = story.ad_screen(_YEAR_MIN, est, {"range": (900.0, 1500.0)}, "acme", "2026")
    assert ad["kind"] == "pitch"
    assert "$2,144" in ad["body"] and "GitHub Free credit" in ad["body"] and "$144" in ad["body"]
    assert "Blacksmith" not in ad["body"]
    assert '<i class="mk">~</i>$1,200' in ad["body"] and "62% less" in ad["body"]
    assert 'data-copy="' in ad["body"]


def test_a_saving_whose_range_spans_zero_falls_back_to_speed():
    est = {"comparable": True, "saving": 50.0, "saving_pct": 0.05, "current_net": 1000.0, "starsling": 950.0,
           "providers": {GITHUB: [{"runtime_min": 100_000}]}, "public_free_minutes": 0}
    ad = story.ad_screen(_YEAR_MIN, est, {"range": (-200.0, 300.0)}, "acme", "2026")
    assert "$" not in ad["body"] and f"{story.SPEEDUP}× faster" in ad["body"]
    assert "CI compute, 2026" in ad["body"]  # all of it GitHub-hosted


def test_mostly_self_hosted_ci_gets_no_slide():
    est = {"providers": {GITHUB: [{"runtime_min": 500}], SELF_HOSTED: [{"runtime_min": 99_500}]},
           "public_free_minutes": 0}
    assert story.ad_screen(_YEAR_MIN, est, None, "acme", "2026") is None
    assert story.ad_screen(_YEAR_MIN, None, None, "acme", "2026") is None


def test_the_intro_names_the_repo_under_the_year():
    page = rend.render_page(_stats_ledger(), MONTHS, len(MONTHS), tz=timezone.utc)
    intro = re.search(r'<section class="scr t-intro".*?</section>', page, re.S).group(0)
    assert "Your year in CI" in intro and 'class="ifit irepo"' in intro
    assert 'class="slogo"' in page and "CI Wrapped" in page


def test_a_public_repo_on_paid_runners_gets_the_dollar_receipt():
    """Public repos pay for Blacksmith and larger runners: those get the receipt, as in the report."""
    est = {"comparable": True, "all_public": True, "saving": 3400.0, "saving_pct": 0.16, "current_net": 21_120.0,
           "starsling": 17_695.0, "free_blacksmith": 240.0,
           "providers": {GITHUB: [{"runtime_min": 100_000}]}, "public_free_minutes": 0}
    ad = story.ad_screen(_YEAR_MIN, est, {"range": (2000.0, 4000.0)}, "acme", "2026")
    assert '<i class="mk">~</i>$3,400' in ad["body"] and "Blacksmith free minutes" in ad["body"]


def test_a_public_repo_that_pays_nothing_gets_the_speed_slide():
    est = {"comparable": False, "all_public": True, "saving": 0.0, "current_net": 0.0, "starsling": 0.0,
           "providers": {}, "public_free_minutes": 100_000, "public_offered_minutes": 100_000}
    ad = story.ad_screen(_YEAR_MIN, est, None, "acme", "2026")
    assert "$" not in ad["body"] and f"{story.SPEEDUP}× faster" in ad["body"]


def test_ci_on_its_own_runners_gets_the_published_speed_and_no_computed_one():
    rows = {SELF_HOSTED: [{"runtime_min": 99_000, "runner_type": "self-hosted"}],
            wr.OTHER: [{"runtime_min": 500, "runner_type": "some-vendor-4cpu"}],
            GITHUB: [{"runtime_min": 500, "runner_type": "linux_2_core", "on_starsling": True}]}
    ad = story.ad_screen(_YEAR_MIN, {"providers": rows, "public_free_minutes": 0}, None, "go-ethereum", "2026")
    assert ad["kind"] == "own"
    assert "Hand <span class=\"nw\">go-ethereum</span>’s runners to StarSling." in ad["body"]
    # 99,000 of 100,000 sampled runtime minutes, of the year's 100,000: 68.75 days
    assert '<p class="adlab">CI compute on your own runners</p><p class="adfig"><i class="mk">~</i>69<' in ad["body"]
    assert f"StarSling Runners: up to {story.SPEEDUP}× faster than GitHub-hosted" in ad["body"]
    assert "~8 hours" in ad["body"] and ">8 h<" in ad["body"]  # 500 GitHub-hosted minutes
    assert "as little as" not in ad["body"] and "$" not in ad["body"]


def test_another_providers_runners_are_not_called_your_own():
    rows = {wr.OTHER: [{"runtime_min": 99_000, "runner_type": "some-vendor-4cpu"}],
            GITHUB: [{"runtime_min": 1_000, "runner_type": "linux_2_core", "on_starsling": True}]}
    assert story.ad_screen(_YEAR_MIN, {"providers": rows, "public_free_minutes": 0}, None, "a", "2026") is None


def test_a_pitch_never_reads_as_if_the_repo_already_ran_on_starsling():
    est = {"providers": {GITHUB: [{"runtime_min": 100_000, "on_starsling": True}]}, "public_free_minutes": 0}
    ad = story.ad_screen(_YEAR_MIN, est, None, "click", "2026")
    assert "year, if it ran on StarSling Runners." in ad["body"]
    assert "year, on StarSling Runners." not in ad["body"]


def test_the_busiest_months_count_stays_centred_after_it_animates_in():
    """The count's entry animation ends on `transform:none`, so it cannot centre with transform."""
    rule = re.search(r"\.sbars \.pkv\{([^}]*)\}", story.STORY_CSS).group(1)
    assert "transform" not in rule and "translate:-50%" in rule, rule


def test_the_speed_slide_counts_only_compute_starsling_offers():
    """StarSling Runners are Linux x64: Windows, macOS and ARM compute gets no speed claim."""
    win = {"runtime_min": 90_000, "on_starsling": False, "runner_type": "windows_2_core"}
    lin = {"runtime_min": 10_000, "on_starsling": True, "runner_type": "linux_2_core"}
    est = {"providers": {GITHUB: [win]}, "public_free_minutes": 0}
    assert story.ad_screen(_YEAR_MIN, est, None, "acme", "2026") is None
    est = {"providers": {GITHUB: [win, lin]}, "public_free_minutes": 0}
    ad = story.ad_screen(_YEAR_MIN, est, None, "acme", "2026")
    assert "~7 days" in ad["body"] and "~69 days" not in ad["body"], ad["body"]  # 10,000 of 100,000 minutes


def test_public_minutes_count_toward_speed_only_on_shapes_starsling_offers():
    import wrapped_estimate as we
    jobs = [{"name": "m", "labels": ["macos-latest"], "seconds": 600, "day": "2026-02-01"},
            {"name": "l", "labels": ["ubuntu-latest"], "seconds": 600, "day": "2026-02-01"}]
    led = {"account": {"name": "acme"}, "window": {"start": "2026-01-01T00:00:00Z", "label": "2026"},
           "repos": [{"full_name": "acme/a", "private": False,
                      "counts": {"total": {"value": 100, "evidence": wc.EXACT}}}],
           "samples": [{"repo": "acme/a", "private": False, "month": "2026-0%d" % (i + 1), "workflow": "CI",
                        "jobs": jobs} for i in range(2)]}
    est = we.estimate(led, 12)
    assert est["public_free_minutes"] == pytest.approx(2000)
    assert est["public_offered_minutes"] == pytest.approx(1000)


def test_the_receipt_says_at_least_when_the_report_does():
    """Pooled allowances make the saving a floor: the report says "at least", and so does the slide."""
    est = {"comparable": True, "saving": 1234.0, "saving_pct": 0.62, "current_net": 2000.0, "starsling": 766.0,
           "free_github": 144.0, "free_blacksmith": 0.0, "free_pooled": True}
    ad = story.ad_screen(_YEAR_MIN, est, {"range": (900.0, 1500.0), "pct": 0.62}, "acme", "2026")
    assert "Back in 2026 · at least 62% less" in ad["body"]
    est["free_pooled"] = False
    ad = story.ad_screen(_YEAR_MIN, est, {"range": (900.0, 1500.0), "pct": 0.62}, "acme", "2026")
    assert "Back in 2026 · 62% less" in ad["body"] and "at least" not in ad["body"]


def test_the_own_runners_receipt_counts_every_github_hosted_minute():
    """The receipt subtracts GitHub-hosted compute from the year's: Windows and macOS minutes
    are GitHub-hosted too, even though the speed slide leaves them out."""
    rows = {SELF_HOSTED: [{"runtime_min": 97_000, "runner_type": "self-hosted"}],
            GITHUB: [{"runtime_min": 2_400, "runner_type": "windows_2_core", "on_starsling": False},
                     {"runtime_min": 600, "runner_type": "linux_2_core", "on_starsling": True}]}
    ad = story.ad_screen(_YEAR_MIN, {"providers": rows, "public_free_minutes": 0}, None, "acme", "2026")
    assert ad["kind"] == "own"
    # 3,000 GitHub-hosted minutes of 100,000: 2.08 days, not the 600 Linux minutes' 10 hours
    assert "On GitHub-hosted runners</span><span class=\"dots\"></span><span class=\"rv\">~2 days<" in ad["body"]


def test_the_own_runners_bars_fit_when_github_hosted_is_the_larger():
    """Windows jobs on GitHub's runners can outweigh the repo's own runners without earning the
    speed slide (it counts Linux x64 only): both bars then scale to the larger, never past 1."""
    import re
    rows = {SELF_HOSTED: [{"runtime_min": 30_000, "runner_type": "self-hosted"}],
            GITHUB: [{"runtime_min": 70_000, "runner_type": "windows_2_core", "on_starsling": False}]}
    ad = story.ad_screen(_YEAR_MIN, {"providers": rows, "public_free_minutes": 0}, None, "acme", "2026")
    assert ad["kind"] == "own"
    widths = [float(w) for w in re.findall(r"--w:([0-9.]+)", ad["body"])]
    assert len(widths) == 2 and max(widths) == 1.0 and all(0 < w <= 1 for w in widths)


def _video_frames(page, tmp_path):
    """The page's ?video=1 mode stepped frame by frame in headless Chromium (video_probe.js),
    a real-time pause each frame as a recording's screenshot takes."""
    import json as _json
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node or subprocess.run([node, "-e", "require('playwright')"], capture_output=True).returncode:
        if os.environ.get("CI"):  # CI installs Playwright for this test: a skip there is a hole
            pytest.fail("CI has no node or no Playwright for Node")
        pytest.skip("needs node and playwright")
    f = tmp_path / "page.html"
    f.write_text(page, encoding="utf-8")
    out = subprocess.run([node, os.path.join(os.path.dirname(__file__), "video_probe.js"), str(f)],
                         capture_output=True, text=True, timeout=300)
    return [_json.loads(x) for x in out.stdout.splitlines() if x.strip()]


def test_every_video_screen_holds_its_time_and_lands_its_numbers(stats_page, tmp_path):
    _led, page = stats_page
    lines = _video_frames(page, tmp_path)
    assert lines and "seconds" in lines[0], lines[:1]
    assert lines[0]["moved"] == 0, lines[0]  # the first frame is time zero, not wherever real time got to
    frames = lines[1:]
    runs = []  # (key, frames held, the count-ups on its last frame, its first frame)
    for fr in frames:
        if runs and runs[-1][0] == fr["key"]:
            runs[-1][1] += 1
            runs[-1][2] = fr["cu"]
        else:
            runs.append([fr["key"], 1, fr["cu"], fr["cu"]])
    keys = [r[0] for r in runs]
    assert keys == ["prs", "minutes", "wait", "runs", "day", "big-pr", "card"], keys
    want = {"prs": 105, "big-pr": 105, "card": 150}
    for key, held, last, first in runs:
        assert abs(held - want.get(key, 75)) <= 1, (key, held)
        for text, keep in last:
            assert text == keep, (key, text, keep)  # landed on the page's own value
        for text, keep in first:
            if key != "card" and any(ch.isdigit() for ch in keep) and keep.strip("~+≤ ") not in ("0",):
                assert text != keep, (key, "shows its final number on its first frame", text)
    assert lines[0]["seconds"] == 22  # one 2.5s screen fewer: the stats ledger measures no CI-blocker figure
