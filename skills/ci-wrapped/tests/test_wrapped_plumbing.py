"""ci-wrapped plumbing: the gh client, the CLI's exits and the collector's inputs."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone

import pytest

import wrapped_collect as col
import wrapped_counts as wc
import wrapped_fakegh as F
import wrapped_gh as wg


# The fake answers search instantly; GitHub's spacing would only slow the suite.
wg.SEARCH_GAP_S = 0.0
wg.SEARCH_RETRY_S = 0

SKILL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)
WINDOW = col.window_for(2026, False, NOW)
REAL_CLIENT = wg.Client


def _cli(monkeypatch, runner):
    """wrapped_cli with gh "installed", the clock pinned and every call answered by `runner`."""
    import wrapped_cli as cli

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(cli.wg, "Client", lambda **kw: REAL_CLIENT(
        runner=runner, sleep=lambda s: None, **kw))
    return cli


def _pages(out):
    return [f for f in os.listdir(out) if f.endswith(".html")]


def _rate_limited(fake, hit):
    def runner(path):
        if hit(path):
            fake.calls.append(path)
            return wg.Response(status=429, headers={"retry-after": "901"},
                               body={"message": "API rate limit exceeded"})
        return fake(path)
    return runner


# ------------------------------------------------ 1. rate limit exits ---
def test_a_rate_limit_before_the_card_counts_writes_no_page(tmp_path, monkeypatch, capsys):
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(40, 3)}})
    cli = _cli(monkeypatch, _rate_limited(fake, lambda p: "/actions/runs" in p))
    out = tmp_path / "out"
    out.mkdir()
    code = cli.main(["acme", "--out", str(out), "--cache-dir", str(tmp_path / "cache"), "--tz", "UTC"])
    err = capsys.readouterr().err
    assert code == 4 and code == cli.EXIT_QUOTA
    assert _pages(out) == []
    assert "rate limit" in err and "no page" in err and "resets" in err


def test_a_rate_limit_after_the_card_counts_still_writes_the_page(tmp_path, monkeypatch):
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(40, 3)}})
    cli = _cli(monkeypatch, _rate_limited(fake, lambda p: p.endswith("/jobs") or "/jobs?" in p))
    out = tmp_path / "out"
    out.mkdir()
    assert cli.main(["acme", "--out", str(out), "--cache-dir", str(tmp_path / "cache"), "--tz", "UTC"]) == 0
    assert len(_pages(out)) == 1


# ------------------------------------------- 2. cache keyed by login ---
BILL_PATH = "organizations/acme/settings/billing/usage?year=2026&month=1"


def test_the_cache_never_answers_one_login_with_anothers_response(tmp_path):
    calls = []

    def runner(path):
        calls.append(path)
        return wg.Response(status=200, headers={}, body={"usageItems": [{"who": len(calls)}]})
    alice = wg.Client(budget=5, runner=runner, cache_dir=str(tmp_path))
    alice.identity = "alice"
    assert alice.get(BILL_PATH).body == {"usageItems": [{"who": 1}]}
    bob = wg.Client(budget=5, runner=runner, cache_dir=str(tmp_path))
    bob.identity = "bob"
    assert bob.get(BILL_PATH).body == {"usageItems": [{"who": 2}]}
    assert len(calls) == 2
    again = wg.Client(budget=5, runner=runner, cache_dir=str(tmp_path))
    again.identity = "alice"
    assert again.get(BILL_PATH).body == {"usageItems": [{"who": 1}]} and len(calls) == 2


# ------------------------------------- 3. an unreadable named repo ---
def test_an_unreadable_named_repo_stops_the_run_and_names_it(tmp_path, monkeypatch, capsys):
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(40, 3)}})
    cli = _cli(monkeypatch, fake)
    out = tmp_path / "out"
    out.mkdir()
    code = cli.main(["acme/missing", "--out", str(out),
                     "--cache-dir", str(tmp_path / "cache"), "--tz", "UTC"])
    err = capsys.readouterr().err
    assert code == 2 and _pages(out) == []
    assert "acme/missing" in err


def test_a_repo_whose_actions_cannot_be_read_stops_the_run_instead_of_a_zero(tmp_path, monkeypatch, capsys):
    # the repo reads, but its Actions answer 403: the run had exited 0 with "0 workflow runs"
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(40, 3)}})

    def runner(path):
        if "/actions/" in path:
            fake.calls.append(path)
            return wg.Response(status=403, headers={}, body={"message": "Resource not accessible by integration"})
        return fake(path)
    cli = _cli(monkeypatch, runner)
    out = tmp_path / "out"
    out.mkdir()
    code = cli.main(["acme/web", "--out", str(out), "--cache-dir", str(tmp_path / "cache"), "--tz", "UTC"])
    io = capsys.readouterr()
    assert "0 workflow runs" not in io.out
    assert code == cli.EXIT_USAGE and _pages(out) == []
    assert "acme/web" in io.err and "Actions" in io.err


@pytest.mark.parametrize("args", [["--repos", "acme/web,acme/api"], ["acme", "--repos", "acme/web,acme/api"],
                                  ["--repos", ","]])
def test_more_than_one_repo_is_a_usage_error_before_any_call(tmp_path, monkeypatch, capsys, args):
    # ci-wrapped counts one repo at a time: a list is refused, never split one budget across
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(40, 3)}, "api": {"runs": F.make_runs(40, 4)}})
    cli = _cli(monkeypatch, fake)
    code = cli.main(args + ["--out", str(tmp_path), "--cache-dir", str(tmp_path / "cache"), "--tz", "UTC"])
    assert code == cli.EXIT_USAGE == 2
    assert "takes one repo: owner/repo" in capsys.readouterr().err
    assert fake.calls == [] and _pages(tmp_path) == []


@pytest.mark.parametrize("flag", [["--whole-account"], ["--top", "3"], ["--accept-request-estimate"]])
def test_the_account_flags_are_gone(tmp_path, monkeypatch, flag):
    cli = _cli(monkeypatch, F.FakeGitHub(repos={"web": {"runs": F.make_runs(40, 3)}}))
    with pytest.raises(SystemExit) as e:
        _main(cli, flag, tmp_path)
    assert e.value.code == 2


def test_named_repo_raises_on_an_unreadable_repo():
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(40, 3)}})
    C = col.Collector(wg.Client(budget=50, runner=fake, progress=lambda s: None), "acme", WINDOW)
    with pytest.raises(col.RepoUnreadable) as e:
        C.named_repo("acme/missing")
    assert e.value.names == ["acme/missing"]


# ------------------------------------ 5. the top workflow's ranking ---
def _run(i, created, wid, name):
    return {"id": 9_000_000 + i, "created": created, "event": "push", "actor": "dev", "conclusion": "success",
            "name": name, "workflow_id": wid, "jobs": [{"name": "j", "labels": ["ubuntu-latest"], "seconds": 60}]}


def test_the_top_workflow_is_the_one_with_more_runs_not_more_newest_runs():
    """March: the newest 100 runs are "Docs", the 300 before them "CI". June has 40
    "CI". Ranked on the sampled first pages, "Docs" (100) beats "CI" (40); counted,
    "CI" has 340 runs to "Docs" 100."""
    mar = datetime(2026, 3, 1, tzinfo=timezone.utc)
    runs = [_run(i, mar + timedelta(hours=i), 1, "CI") for i in range(300)]
    runs += [_run(300 + i, mar + timedelta(hours=400 + i), 2, "Docs") for i in range(100)]
    jun = datetime(2026, 6, 1, tzinfo=timezone.utc)
    runs += [_run(400 + i, jun + timedelta(hours=i), 1, "CI") for i in range(40)]
    runs.sort(key=lambda r: r["created"], reverse=True)
    fake = F.FakeGitHub(repos={"web": {"runs": runs}})
    c = wg.Client(budget=400, runner=fake, progress=lambda s: None)
    C = col.Collector(c, "acme", WINDOW)
    ledger = C.run(F.one_repo(C), col.plan_card_share(c.remaining()))
    assert ledger["top_workflow"]["name"] == "CI"
    assert ledger["top_workflow"]["count"] == {"value": 340, "evidence": wc.EXACT}


# ---------------------------------------------- 6. default timezone ---
def test_the_default_zone_is_the_machines_named_zone_and_keeps_dst(monkeypatch):
    import wrapped_cli as cli
    monkeypatch.setenv("TZ", "America/New_York")
    tz = cli.resolve_tz(None)
    assert getattr(tz, "key", None) == "America/New_York"
    assert datetime(2026, 7, 1, 23, tzinfo=timezone.utc).astimezone(tz).hour == 19
    assert datetime(2026, 1, 15, 23, tzinfo=timezone.utc).astimezone(tz).hour == 18


def test_the_zone_is_read_off_the_localtime_link(tmp_path):
    import wrapped_cli as cli
    target = tmp_path / "usr" / "share" / "zoneinfo" / "Europe" / "Berlin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"")
    link = tmp_path / "localtime"
    link.symlink_to(target)
    assert cli.local_zone_name(environ={}, localtime=str(link), timezone_file=str(tmp_path / "none")) == "Europe/Berlin"
    (tmp_path / "timezone").write_text("Asia/Tokyo\n")
    assert cli.local_zone_name(environ={}, localtime=str(tmp_path / "none"),
                               timezone_file=str(tmp_path / "timezone")) == "Asia/Tokyo"


def test_an_unknown_machine_zone_falls_back_to_utc_and_says_so(monkeypatch, capsys):
    import wrapped_cli as cli
    monkeypatch.setattr(cli, "local_zone_name", lambda **kw: None)
    notes = []
    tz = cli.resolve_tz(None, note=notes.append)
    assert getattr(tz, "key", None) == "UTC"
    assert notes and "UTC" in notes[0]


# ----------------------------------- 7 + 11. ASK offers what can succeed ---
def _ask_options(err):
    line = next(ln for ln in err.splitlines() if ln.startswith("ASK:"))
    opts = re.findall(r"`([^`]+)`", line)
    if not opts:  # the pre-fix wording
        opts = re.findall(r"(--top \d+|--accept-request-estimate)", line)
    return line, [o.split() for o in opts]


def _main(cli, extra, tmp_path):
    return cli.main(["acme", "--out", str(tmp_path), "--cache-dir", str(tmp_path / "cache"), "--tz", "UTC"] + extra)


def test_a_quota_too_small_for_any_option_exits_with_the_reset_not_an_ask(tmp_path, monkeypatch, capsys):
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(60, 1)}}, remaining=8)
    cli = _cli(monkeypatch, fake)
    code = _main(cli, [], tmp_path)
    err = capsys.readouterr().err
    assert "ASK:" not in err and code == 4 == cli.EXIT_QUOTA
    assert "quota" in err and "resets" in err


# ---------------------------------------- 8. every call is budgeted ---
def test_every_api_call_counts_against_the_stated_budget(tmp_path, monkeypatch, capsys):
    fake = F.FakeGitHub(repos={"r00": {"runs": F.make_runs(9_000, 1)}})
    cli = _cli(monkeypatch, fake)
    assert _main(cli, ["--repos", "acme/r00"], tmp_path) == 0
    assert len(fake.calls) <= wg.DEFAULT_CAP == 500
    ledger = json.load(open(os.path.join(tmp_path, "ledger-acme-r00-2026.json")))
    assert ledger["usage"]["spent"] == len(fake.calls)


# ------------------------------------ 9. account and repo validation ---
@pytest.mark.parametrize("args", [["pallets#demo"], ["acme?x=1"], ["../acme"], ["--repos", "acme/web#x"],
                                  ["--repos", "acme/../x"], ["--repos", "acme"]])
def test_names_github_would_not_allow_are_refused_before_any_call(tmp_path, monkeypatch, capsys, args):
    fake = F.FakeGitHub(account="pallets", repos={"web": {"runs": F.make_runs(40, 3)}})
    cli = _cli(monkeypatch, fake)
    code = cli.main(args + ["--out", str(tmp_path), "--cache-dir", str(tmp_path / "cache"), "--tz", "UTC"])
    assert code == 2
    assert "not a GitHub" in capsys.readouterr().err
    assert [p for p in fake.calls if p != "rate_limit"] == []


def test_the_collector_escapes_and_refuses_bad_names():
    fake = F.FakeGitHub(account="pallets", repos={"web": {"runs": F.make_runs(40, 3)}})
    C = col.Collector(wg.Client(budget=50, runner=fake, progress=lambda s: None), "pallets#demo", WINDOW)
    assert C.resolve_account() is None and fake.calls == []
    assert wg.path_segment("a b/c#d") == "a%20b%2Fc%23d"
    assert wg.valid_login("pallets") and wg.valid_login("a-b-1")
    assert not any(wg.valid_login(x) for x in ("", "-a", "a-", "a#b", "a/b", "a" * 40))
    assert wg.valid_repo("acme/web.site_2-x") and not wg.valid_repo("acme/..") and not wg.valid_repo("acme/a b")


# ---------------------------------- 10. nothing private ships in installs ---
def test_no_shipped_file_names_a_private_repo_or_maintainer_steps():
    banned = re.compile(r"maintainers/|rate-archive|to refresh|refresh:", re.I)
    for dirpath, _, files in os.walk(SKILL):
        if os.sep + "tests" in dirpath[len(SKILL):]:
            continue
        for f in files:
            if f.endswith((".py", ".md", ".json")):
                text = open(os.path.join(dirpath, f), encoding="utf-8").read()
                assert not banned.search(text), (os.path.join(dirpath, f), banned.search(text).group(0))


# ------------------------------------------- a floor never holds an estimate ---
def test_a_budget_cut_total_is_a_floor_built_from_known_runs_not_estimates():
    """Every month is capped and estimated high; the budget lasts two months. The
    total is a floor ("+", never above the true count), so it may hold only what
    is known: each capped month holds at least the cap, not its estimate."""
    class Stub:
        spent = 0

        def can_spend(self):
            return True
    c = col.Collector(Stub(), "acme", WINDOW)
    c._count = lambda full, q, node, wid=None: wc.COUNT_CAP  # every read is at the cap
    left = {"months": 2}

    def month_total(full, ms, me, can, per_s, windows=None):
        if not left["months"]:
            return None  # the budget ran out
        left["months"] -= 1
        return wc.Figure(40_000, wc.ESTIMATE)
    c._month_total = month_total
    c._months_by_counters = lambda full, can: None  # no run-number snapshot read: the month-by-month path
    root = wc.Node(WINDOW["start"], WINDOW["end"])
    root.reading = wc.COUNT_CAP  # the repo's total read at the cap
    fig, months = c._repo_total("acme/core", 10_000, root, 10_000)
    assert fig.evidence == wc.FLOOR
    assert fig.value <= 2 * wc.COUNT_CAP, fig  # not 80,000+: that could be above the truth
    assert fig.value >= wc.COUNT_CAP
    assert [f.evidence for f in months.values()] == [wc.ESTIMATE, wc.ESTIMATE]  # bars keep their "~"


def test_a_month_estimate_never_falls_below_what_its_halves_proved():
    """One half reads at the cap, the other 2,400 exactly: the month holds at least
    4,900 runs, whatever the narrow windows estimate."""
    class Stub:
        spent = 0

        def can_spend(self):
            return True
    c = col.Collector(Stub(), "acme", WINDOW)
    ms, me = datetime(2026, 6, 1, tzinfo=timezone.utc), datetime(2026, 6, 30, 23, 59, 59, tzinfo=timezone.utc)
    mid = ms + timedelta(seconds=int((me - ms).total_seconds()) // 2)

    def count(full, q, node, wid=None):
        if node.start == ms and node.end == me:
            return wc.COUNT_CAP
        if node.start == ms and node.end == mid:
            return wc.COUNT_CAP  # the busy first half
        if node.end == me and node.start == mid + timedelta(seconds=1):
            return 2400
        return 10  # narrow windows that miss the burst
    c._count = count
    fig = c._month_total("acme/core", ms, me, lambda: True, None)
    assert fig.evidence == wc.ESTIMATE and fig.value >= wc.COUNT_CAP + 2400, fig


def _share_ledger():
    # June: 10,000 runs, every sampled one a pull request; July: 1,000, every one a push
    pr = [["2026-06-0%dT10:00:00Z" % (1 + i % 9), "pull_request", "s%d" % i, "2026-06-01T10:05:00Z"] for i in range(100)]
    push = [["2026-07-0%dT10:00:00Z" % (1 + i % 9), "push", "p%d" % i, "2026-07-01T10:05:00Z"] for i in range(100)]
    return {"month_counts": {"acme/core": {"2026-06": {"value": 10_000, "evidence": wc.ESTIMATE},
                                           "2026-07": {"value": 1_000, "evidence": wc.EXACT}}},
            "clock": {"acme/core": {"2026-06": pr, "2026-07": push}}}


def test_estimated_pr_runs_weight_each_months_share_by_its_count():
    import wrapped_estimate as we
    got = we._estimated_pr_runs(_share_ledger(), ["2026-06", "2026-07"])
    assert got == pytest.approx(10_000), got  # not 5,500 from one pooled share


def test_a_late_ci_start_is_not_called_githubs_history_horizon():
    """Merged PRs all year, CI from July: on December 15 July is well inside the run
    history GitHub lists, so January to June are quiet months, not unlisted ones."""
    import wrapped_estimate as we
    months = ["2026-%02d" % m for m in range(1, 13)]
    strip = [(m, wc.Figure(0 if m < "2026-07" else 500, wc.EXACT)) for m in months]
    ledger = {"read_at": "2026-12-15T10:00:00Z",
              "prs": {"months": {m: {"value": 40, "evidence": wc.EXACT} for m in months}}}
    assert we.history_from(ledger, months, strip) is None
    # a March start on the same day sits at the horizon: still not listed
    strip = [(m, wc.Figure(0 if m < "2026-03" else 500, wc.EXACT)) for m in months]
    assert we.history_from(ledger, months, strip) == "2026-03"


RECENT = datetime(2026, 11, 14, tzinfo=timezone.utc)  # the last month before the pinned clock


# ----------------------------------- pick one repo: the busiest, or the person's choice ---
def test_an_org_with_several_repos_asks_which_repo_busiest_first(tmp_path, monkeypatch, capsys):
    # Counting a whole org split one call budget across every repo, so a busy repo's
    # months were sampled thinly and moved between runs. The run now asks for one repo.
    fake = F.FakeGitHub(repos={"quiet": {"runs": F.make_runs(40, 1)},
                               "busy": {"runs": F.make_runs(900, 2, days=30, start=RECENT)},
                               "mid": {"runs": F.make_runs(200, 3, days=30, start=RECENT)}})
    cli = _cli(monkeypatch, fake)
    code = _main(cli, [], tmp_path)
    err = capsys.readouterr().err
    assert code == cli.EXIT_ASK, err
    line, opts = _ask_options(err)
    assert opts[0] == ["--repos", "acme/busy", "--busiest"], line
    assert ["--repos", "acme/mid"] in opts and "--whole-account" not in err and "--top" not in err, line
    assert all(o[0] == "--repos" and len(o) == 2 and "," not in o[1] for o in opts[1:]), line
    assert _pages(tmp_path) == []


def test_the_chosen_repo_gets_the_whole_budget_and_the_card(tmp_path, monkeypatch, capsys):
    fake = F.FakeGitHub(repos={"quiet": {"runs": F.make_runs(40, 1)},
                               "busy": {"runs": F.make_runs(900, 2, days=30, start=RECENT)}})
    cli = _cli(monkeypatch, fake)
    assert _main(cli, [], tmp_path) == cli.EXIT_ASK
    capsys.readouterr()
    assert _main(cli, ["--repos", "acme/busy", "--busiest"], tmp_path) == 0
    pages = _pages(tmp_path)
    page = open(tmp_path / pages[0], encoding="utf-8").read()
    # a private repo: the page says whose busiest repo it is, never its name
    assert len(pages) == 1 and "Busiest repo in @acme" in page and "acme/busy" not in page


def test_an_account_with_one_active_repo_runs_without_asking(tmp_path, monkeypatch):
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(40, 3)}})
    cli = _cli(monkeypatch, fake)
    assert _main(cli, [], tmp_path) == 0


def test_ranking_orders_by_recent_runs_even_past_the_count_cap():
    # Two repos both over GitHub's 2,500 cap in a month must still rank apart.
    fake = F.FakeGitHub(repos={"huge": {"runs": F.make_runs(20_000, 5, days=30, start=RECENT)},
                               "big": {"runs": F.make_runs(6_000, 6, days=30, start=RECENT)},
                               "small": {"runs": F.make_runs(50, 7, days=30, start=RECENT)}})
    c = wg.Client(budget=500, runner=fake, progress=lambda s: None)
    C = col.Collector(c, fake.account, col.window_for(2026, False, NOW))
    assert C.resolve_account()
    ranked = C.rank_repos(C.list_repos())
    assert [r["full_name"] for r in ranked] == ["acme/huge", "acme/big", "acme/small"], ranked
    assert c.spent <= 3 + 3 * 3  # the account reads plus at most three counts a repo


def test_an_account_whose_one_active_repo_is_listed_gets_the_one_repo_card(tmp_path, monkeypatch):
    # The listing found one repo, so the card is that repo's, exactly as `--repos owner/name`
    # would make it: titled owner/name, the repo's own budget (no account bill read).
    def run(extra, out):
        fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(40, 3)}}, bill={})
        cli = _cli(monkeypatch, fake)
        out.mkdir()
        assert cli.main(extra + ["--out", str(out), "--cache-dir", str(out / "cache"), "--tz", "UTC"]) == 0
        page = open(out / _pages(out)[0], encoding="utf-8").read()
        ledger = json.load(open(out / "ledger-acme-web-2026.json", encoding="utf-8"))
        return fake, page, ledger
    fake, page, ledger = run(["acme"], tmp_path / "listed")
    _named, _npage, nledger = run(["--repos", "acme/web"], tmp_path / "named")
    title = re.search(r"<title>([^<]*)</title>", page).group(1)
    # a private repo: the one active repo is the busiest; a named one is just a repo
    assert title.endswith("· @acme") and "Busiest repo in @acme" in page, title
    assert "A repo in @acme" in _npage and "acme/web" not in _npage
    assert ledger["account"]["kind"] == nledger["account"]["kind"] == "repos"
    assert ledger["repos"] == nledger["repos"]
    assert not [p for p in fake.calls if "/settings/billing/" in p]


def test_a_burst_capped_down_to_the_hour_is_not_ranked_as_a_floor():
    # 3,000 runs in one hour read 2,500 at every width: the hour proves 2,500, not
    # 1,800,000 over 30 days, so the scaled rate must not be shown as a "+" minimum.
    runs = F.make_runs(3000, 9, days=1, start=RECENT)
    for i, r in enumerate(runs):
        r["created"] = datetime(2026, 12, 14, 12, tzinfo=timezone.utc) + timedelta(seconds=i % 3600)
    runs.sort(key=lambda r: r["created"], reverse=True)  # GitHub lists newest first
    fake = F.FakeGitHub(repos={"burst": {"runs": runs}})
    c = wg.Client(budget=500, runner=fake, progress=lambda s: None)
    C = col.Collector(c, fake.account, col.window_for(2026, False, NOW))
    assert C.resolve_account()
    (row,) = C.rank_repos(C.list_repos())
    assert not (row["evidence"] == wc.FLOOR and row["runs_30d"] > wc.COUNT_CAP), row


def test_a_ranking_cut_short_by_the_budget_names_no_default(tmp_path, monkeypatch, capsys):
    # Repos the budget left unread would sort last, so "the busiest" could be wrong.
    fake = F.FakeGitHub(repos={f"r{i}": {"runs": F.make_runs(40 + i, i, days=30, start=RECENT)}
                               for i in range(8)}, remaining=20)
    cli = _cli(monkeypatch, fake)
    code = _main(cli, [], tmp_path)
    err = capsys.readouterr().err
    assert "ASK:" not in err and code == cli.EXIT_QUOTA, err


def test_a_chosen_repo_never_asks_again(tmp_path, monkeypatch, capsys):
    fake = F.FakeGitHub(repos={"busy": {"runs": F.make_runs(900, 2, days=30, start=RECENT)}},
                        remaining=100)
    cli = _cli(monkeypatch, fake)
    code = _main(cli, ["--repos", "acme/busy"], tmp_path)
    err = capsys.readouterr().err
    assert code != cli.EXIT_ASK and "ASK:" not in err, err


# ------------------------------------- a read made twice in one run is paid once ---
def _twice(cache_dir=None, identity=None):
    calls = []

    def runner(path):
        calls.append(path)
        return wg.Response(status=200, headers={}, body={"total_count": 7, "workflow_runs": []})
    c = wg.Client(budget=10, runner=runner, cache_dir=cache_dir, sleep=lambda s: None, progress=lambda s: None)
    c.identity = identity
    first = c.get("repos/acme/web/actions/runs?per_page=1")
    first.body["total_count"] = 99  # a caller changing its answer leaves the cached one alone
    again = c.get("repos/acme/web/actions/runs?per_page=1")
    c.search("repo:acme/web is:pr")
    c.search("repo:acme/web is:pr")
    return c, calls, again


def test_a_read_made_twice_without_a_disk_cache_is_paid_once():
    c, calls, again = _twice()
    assert len(calls) == 2, calls  # one listing and one search, each once
    assert again.body["total_count"] == 7
    assert (c.spent, c.cached, c.rest_cached) == (2, 2, 2)


def test_a_hit_from_memory_counts_as_a_disk_hit_would(tmp_path):
    mem, _, _ = _twice()
    disk, _, _ = _twice(str(tmp_path), "someone")
    assert (mem.spent, mem.cached, mem.rest_cached, mem.reads_left()) == \
        (disk.spent, disk.cached, disk.rest_cached, disk.reads_left())


# ------------------------------------- a month counted already is not listed again ---
def _sample_run(known: bool):
    # eight busy months (Jan-Aug, about 750 runs each), then four counted at exactly 0
    runs = F.make_runs(6000, 41, days=243, workflows=("CI", "Lint"))
    fake = F.FakeGitHub(repos={"core": {"private": True, "runs": runs}})
    c = wg.Client(budget=3000, runner=fake, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, seed=1)
    if not known:  # the old reading: every sampled month's first page listed
        C._known_month = lambda full, key: None
    led = C.run(F.one_repo(C), col.plan_card_share(c.remaining()))
    month_pages = [p for p in fake.calls if "/actions/runs?created=" in p and "per_page=100" in p]
    return led, month_pages


def test_a_month_counted_before_the_samples_is_not_listed_again():
    led, pages = _sample_run(known=True)
    old, old_pages = _sample_run(known=False)
    assert [(s["month"], s["run_id"]) for s in led["samples"]] == \
        [(s["month"], s["run_id"]) for s in old["samples"]]  # the same picks, the RNG drawn in the same order
    assert led["workflow_mix"] == old["workflow_mix"] and led["month_counts"] == old["month_counts"]
    assert len(pages) < len(old_pages), (len(pages), len(old_pages))
    first = lambda ps: [p for p in ps if "T00:00:00Z..2026-" in p and "T23:59:59Z&per_page=100" in p]  # noqa: E731
    assert not first(pages) and first(old_pages)


def test_the_page_and_its_ledger_are_saved_together_under_home_by_default(tmp_path, monkeypatch, capsys):
    # one folder the person can find again: ~/ci-wrapped/<owner>-<repo>/, the page and the
    # ledger side by side (the agent's scratch folder is cleared, the cache is not theirs)
    fake = F.FakeGitHub(repos={"web": {"runs": F.make_runs(40, 3)}})
    cli = _cli(monkeypatch, fake)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert cli.main(["--repos", "acme/web", "--cache-dir", str(tmp_path / "cache"), "--tz", "UTC"]) == 0
    folder = tmp_path / "home" / "ci-wrapped" / "acme-web"
    names = sorted(os.listdir(folder))
    assert [n for n in names if n.endswith(".html")] and "ledger-acme-web-2026.json" in names, names
    out = capsys.readouterr().out
    assert "page: " + str(folder) in out and "ledger: " + str(folder / "ledger-acme-web-2026.json") in out
