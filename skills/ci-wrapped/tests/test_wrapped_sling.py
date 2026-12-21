"""ci-wrapped's optional sling path: when it is used, when it is declined, and
what each figure records as its source. No real sling binary is ever run: every
test injects a runner (wrapped_fakesling.FakeSling over the fake GitHub's runs)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote, urlparse

import pytest

import wrapped_collect as col
import wrapped_estimate as we
import wrapped_fakegh as F
import wrapped_gh as wg
import wrapped_render as rend
import wrapped_sling as ws
from wrapped_fakesling import FakeSling

wg.SEARCH_GAP_S = 0.0
wg.SEARCH_RETRY_S = 0

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)
WINDOW = col.window_for(2026, False, NOW)
MONTHS = [m[0] for m in col.months_in(WINDOW)]
EARLY = datetime(2025, 11, 1, tzinfo=timezone.utc)  # runs before the window: sling's history covers January
SEEN = lambda name: "/usr/bin/sling"  # noqa: E731
GONE = lambda name: None  # noqa: E731


SS = ("starsling-ubuntu-24.04",)


def _gh(kind="org", labels=SS, workflows=("CI", "Lint")):
    prs = [{"merged": datetime(2026, m, 10, tzinfo=timezone.utc), "author": "dev"} for m in range(1, 13)]
    return F.FakeGitHub(kind=kind, repos={
        "web": {"runs": F.make_runs(420, 3, start=EARLY, days=405, labels=labels, workflows=workflows),
                "prs": prs}})


def _sling(runner, which=SEEN, **kw):
    return ws.Sling(runner=runner, which=which, environ=kw.pop("environ", {}), **kw)


def _big(seed=7):
    """A year of quiet runs, then November past GitHub's cap twice over (its halves capped too),
    every job on a StarSling runner."""
    runs = F.make_runs(200, seed, start=EARLY, days=405, labels=SS) + \
        F.make_runs(9000, seed + 1, start=datetime(2026, 11, 1, tzinfo=timezone.utc), days=29, labels=SS)
    runs.sort(key=lambda r: r["created"], reverse=True)
    return runs


def _ss_minutes(fake, names):
    return sum(j["seconds"] for k in names for r in fake.repos[k]["runs"]
               if WINDOW["start"] <= r["created"] <= WINDOW["end"]
               for j in r["jobs"] if j["labels"][0].startswith("starsling-")) / 60


def _run(fake, sling, budget=500):
    c = wg.Client(budget=budget, runner=fake, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, sling=sling, now=NOW)
    repos = F.one_repo(C)
    return C.run(repos, col.plan_card_share(c.remaining())), c


def _truth(fake, name, month=None):
    return sum(1 for r in fake.repos[name]["runs"] if WINDOW["start"] <= r["created"] <= WINDOW["end"]
               and (month is None or r["created"].strftime("%Y-%m") == month))


def _total_reads(fake):
    """The unfiltered run-count reads (per_page=1, no status/event/actor): repo -> created ranges."""
    out = {}
    for p in fake.calls:
        u = urlparse(p)
        q = {k: unquote(v[0]) for k, v in parse_qs(u.query).items()}
        if u.path.endswith("/actions/runs") and q.get("per_page") == "1" and set(q) == {"created", "per_page"}:
            out.setdefault(u.path.split("/")[2], []).append(q["created"])
    return out


# ------------------------------------------------------- declined up front ---
def test_not_installed_never_runs_sling():
    fake = _gh()
    s = FakeSling(fake)
    ledger, _ = _run(fake, _sling(s, which=GONE))
    assert ledger["sling"]["source"] == "gh" and ledger["sling"]["reason"] == "sling_not_installed"
    assert s.calls == []


def test_a_repo_owned_by_a_personal_account_never_asks_sling():
    # sling covers organizations: a user's repo ran whoami and a probe for nothing
    fake = _gh(kind="user")
    s = FakeSling(fake)
    ledger, _ = _run(fake, _sling(s))
    assert ledger["sling"]["source"] == "gh" and ledger["sling"]["reason"] == "not_an_org"
    assert s.calls == []
    org = _gh()  # an organization's repo still asks
    s = FakeSling(org)
    _run(org, _sling(s))
    assert s.calls


def test_a_failed_whoami_keeps_every_figure_on_gh():
    fake = _gh()
    s = FakeSling(fake, overrides={"whoami": (4, "", "Not signed in. Run `sling login`.")})
    ledger, _ = _run(fake, _sling(s))
    assert ledger["sling"]["reason"] == "sling_whoami_failed"
    assert [c[1] for c in s.calls] == ["whoami"]
    assert all(r["counts"]["total"].get("source", "gh") == "gh" for r in ledger["repos"])


def test_exit_4_naming_the_org_is_no_access():
    fake = _gh()
    s = FakeSling(fake, overrides={"runs list": (4, "", 'You don\'t have access to org "acme". Run `sling login`.')})
    ledger, _ = _run(fake, _sling(s))
    assert ledger["sling"]["reason"] == "sling_no_access"
    assert not any(c[1] in ("top", "usage") for c in s.calls)


def test_a_probe_answering_for_another_repo_is_a_scope_mismatch():
    fake = _gh()
    s = FakeSling(fake, run_url_repo="other/elsewhere")
    ledger, _ = _run(fake, _sling(s))
    assert ledger["sling"]["reason"] == "sling_scope_mismatch"
    assert not any(c[1] in ("top", "usage") for c in s.calls)


@pytest.mark.parametrize("how", ["env", "flag"])
def test_the_opt_out_never_runs_sling(how):
    fake = _gh()
    s = FakeSling(fake)
    sl = _sling(s, environ={"CI_WRAPPED_SOURCE": "gh"}) if how == "env" else _sling(s, no_sling=True)
    ledger, _ = _run(fake, sl)
    assert ledger["sling"]["reason"] == "opted_out"
    assert s.calls == []


def test_the_cli_flag_reaches_the_collector(tmp_path, monkeypatch):
    import wrapped_cli as cli
    fake = _gh()
    s = FakeSling(fake)
    real_client = wg.Client
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli.wg, "Client", lambda **kw: real_client(runner=fake, sleep=lambda s: None, **kw))
    monkeypatch.setattr(cli.ws, "run_sling", s)
    rc = cli.main(["acme/web", "--year", "2026", "--no-sling", "--out", str(tmp_path),
                   "--cache-dir", str(tmp_path / "c")])
    assert rc == 0
    assert s.calls == []
    ledger = json.load(open(tmp_path / "ledger-acme-web-2026.json", encoding="utf-8"))
    assert ledger["sling"]["reason"] == "opted_out"


def test_sling_is_off_unless_asked_for(tmp_path, monkeypatch):
    # sling's counts undercounted real repos (partial-year StarSling minutes taken as the
    # year's): until that is fixed, every figure comes from GitHub unless --sling asks
    import wrapped_cli as cli
    fake = _gh()
    s = FakeSling(fake)
    real_client = wg.Client
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli.wg, "Client", lambda **kw: real_client(runner=fake, sleep=lambda s: None, **kw))
    monkeypatch.setattr(cli.ws, "run_sling", s)
    rc = cli.main(["acme/web", "--year", "2026", "--out", str(tmp_path), "--cache-dir", str(tmp_path / "c")])
    assert rc == 0 and s.calls == []
    ledger = json.load(open(tmp_path / "ledger-acme-web-2026.json", encoding="utf-8"))
    assert ledger["sling"]["reason"] == "opted_out"


# ------------------------------------------------------- coverage passes ---
def test_every_run_on_starsling_so_runs_come_from_sling():
    fake = _gh()
    ledger, _ = _run(fake, _sling(FakeSling(fake)))
    sl = ledger["sling"]
    assert sl["source"] == "sling" and sl["reason"] == "sling_ready"
    for row in ledger["repos"]:
        v = sl["repos"][row["full_name"]]
        assert v["source"] == "sling" and v["check"]["gh"] == _truth(fake, row["name"])
        assert row["counts"]["total"]["value"] == _truth(fake, row["name"])
        for m in MONTHS:
            got = ledger["month_counts"][row["full_name"]][m]
            assert got["value"] == _truth(fake, row["name"], m) and got["source"] == "sling"
    # jobs and minutes: sling's, exact, since every sampled job ran on a label sling reports
    assert sl["figures"]["jobs_minutes"]["source"] == "sling"
    c = we.card(ledger, MONTHS)
    m = we.monthly(ledger, MONTHS, c, we.estimate(ledger, len(MONTHS), replicates=0))
    assert m["exact"] and m["minutes_total"] == pytest.approx(_ss_minutes(fake, fake.repos))
    assert sl["calls"] <= ws.SLING_CALL_CAP


def test_top_asks_at_most_the_100_rows_sling_allows():
    fake = _gh()
    s = FakeSling(fake)
    ledger, _ = _run(fake, _sling(s))
    ns = [int(c[c.index("-n") + 1]) for c in s.calls if c[1] == "top"]
    assert ns and max(ns) <= 100
    assert ledger["sling"]["figures"]["runs"]["source"] == "sling"


def test_the_sling_path_spends_no_github_calls():
    """The coverage check reads nothing from GitHub: the card's counts, filters
    included, are the same reads a gh-only run makes, and the run spends no more."""
    def build():
        return _gh()
    gh_fake, sl_fake = build(), build()
    gh_ledger, gh_c = _run(gh_fake, None)
    sl_ledger, sl_c = _run(sl_fake, _sling(FakeSling(sl_fake)))
    assert sl_c.spent <= gh_c.spent
    keys = lambda led: {r["full_name"]: sorted(r["counts"]) for r in led["repos"]}  # noqa: E731
    assert keys(sl_ledger) == keys(gh_ledger)
    assert "pull_request" in keys(sl_ledger)["acme/web"]


def test_a_capped_month_takes_slings_exact_count_when_it_agrees():
    fake = _gh()
    fake.repos = {"big": {"runs": _big()}}
    ledger, _ = _run(fake, _sling(FakeSling(fake)))
    nov = ledger["month_counts"]["acme/big"]["2026-11"]
    assert nov == {"value": _truth(fake, "big", "2026-11"), "evidence": "exact", "source": "sling"}
    big = next(r for r in ledger["repos"] if r["name"] == "big")
    assert big["counts"]["total"]["value"] == _truth(fake, "big")
    assert big["counts"]["total"]["evidence"] == "exact" and big["counts"]["total"]["source"] == "sling"
    assert ledger["sling"]["repos"]["acme/big"]["check"]["gh_evidence"] == "estimate"


def test_the_report_names_what_came_from_sling():
    fake = _gh()
    ledger, _ = _run(fake, _sling(FakeSling(fake)))
    page = rend.render_page(ledger, MONTHS, len(MONTHS))
    assert "From sling" in page and "workflow runs" in page
    assert "no GitHub API calls" not in page


def test_exit_6_partial_is_still_used_and_recorded():
    fake = _gh()
    ledger, _ = _run(fake, _sling(FakeSling(fake, exit_code=6)))
    assert ledger["sling"]["source"] == "sling" and ledger["sling"]["partial"] is True
    assert ledger["sling"]["figures"]["runs"]["source"] == "sling"


def test_a_repo_added_to_the_app_later_keeps_its_earlier_months_on_gh():
    fake = _gh()
    ledger, _ = _run(fake, _sling(FakeSling(fake, since_by_repo={"web": "2026-07"})))
    mc = ledger["month_counts"]["acme/web"]
    assert mc["2026-03"].get("source", "gh") == "gh" and mc["2026-07"].get("source", "gh") == "gh"
    assert mc["2026-03"]["value"] == _truth(fake, "web", "2026-03") > 0
    web = ledger["repos"][0]
    assert web["counts"]["total"]["value"] == _truth(fake, "web")


def test_runs_per_pr_is_not_exact_when_sling_reaches_past_githubs_horizon():
    """GitHub lists no run before April; sling has the whole year. The
    pull-request count is GitHub's, so it cannot be set against a year of PRs."""
    fake = _gh()
    fake.repos["big"] = {"runs": _big()}
    fake.history_start = datetime(2026, 4, 1, tzinfo=timezone.utc)
    ledger, _ = _run(fake, _sling(FakeSling(fake)))
    assert ledger["sling"]["figures"]["runs"]["source"] == "sling"
    c = we.card(ledger, MONTHS)
    per_pr = c["prs"]["per_pr"]
    assert per_pr is None or per_pr[1] == "estimate"


# -------------------------------------------------------- coverage fails ---
def test_runs_off_starsling_keep_the_runs_on_gh_and_starsling_minutes_on_sling():
    """An org that runs some jobs on StarSling: sling counts only the runs with a StarSling job."""
    fake = _gh(labels=("ubuntu-latest", "starsling-ubuntu-24.04"))
    ledger, _ = _run(fake, _sling(FakeSling(fake)))
    sl = ledger["sling"]
    for row in ledger["repos"]:
        assert sl["repos"][row["full_name"]]["source"] == "gh"
        assert sl["repos"][row["full_name"]]["reason"] == "coverage_mismatch"
        assert row["counts"]["total"]["value"] == _truth(fake, row["name"])
        assert row["counts"]["total"].get("source", "gh") == "gh"
    assert sl["figures"]["runs"]["source"] == "gh"
    assert sl["figures"]["jobs_minutes"]["source"] == "gh"
    ss = sl["figures"]["starsling_minutes"]
    assert ss["source"] == "sling" and ss["minutes"] == pytest.approx(_ss_minutes(fake, fake.repos))
    page = rend.render_page(ledger, MONTHS, len(MONTHS))
    assert "runner minutes on StarSling runners" in page
    assert ws.REASON_LABELS["coverage_mismatch"] in page


def test_a_small_count_never_passes_the_check():
    """sling saw one StarSling run in December 2025 and none since; GitHub lists
    four ubuntu runs in November. Four runs prove nothing about coverage."""
    fake = _gh()
    one = F.make_runs(1, 21, start=datetime(2025, 12, 5, tzinfo=timezone.utc), days=1, labels=SS)
    four = F.make_runs(4, 22, start=datetime(2026, 11, 2, tzinfo=timezone.utc), days=20,
                       labels=("ubuntu-latest",))
    fake.repos = {"tiny": {"runs": sorted(one + four, key=lambda r: r["created"], reverse=True)}}
    ledger, _ = _run(fake, _sling(FakeSling(fake)))
    assert ledger["sling"]["repos"]["acme/tiny"]["reason"] == "coverage_unchecked"
    tiny = next(r for r in ledger["repos"] if r["name"] == "tiny")
    assert tiny["counts"]["total"]["value"] == 4


# ------------------------------------------------- per-figure fallbacks ---
def test_the_call_cap_reason_only_when_the_cap_was_hit():
    fake = _gh()
    s = FakeSling(fake)
    ledger, _ = _run(fake, _sling(s, cap=10))
    assert len(s.calls) <= 10 and ledger["sling"]["calls"] <= 10
    assert ledger["sling"]["figures"]["runs"]["reason"] == "call_cap"
    ledger, _ = _run(fake, _sling(FakeSling(fake)))
    assert all(f["reason"] != "call_cap" for f in ledger["sling"]["figures"].values())


def test_the_busiest_workflow_never_comes_from_sling():
    fake = _gh()
    s = FakeSling(fake)
    ledger, _ = _run(fake, _sling(s))
    assert not any(c[1] == "top" and "workflow" in c for c in s.calls)
    assert (ledger.get("top_workflow") or {}).get("source", "gh") == "gh"
    assert "top_workflow" not in ledger["sling"]["figures"]


def test_malformed_repo_usage_falls_back_for_starsling_minutes_only():
    fake = _gh()
    ledger, _ = _run(fake, _sling(FakeSling(fake, overrides={"usage --group-by repo": (0, "not json", "")})))
    figs = ledger["sling"]["figures"]
    assert figs["starsling_minutes"]["source"] == "gh" and figs["starsling_minutes"]["reason"] == "read_failed"
    assert figs["runs"]["source"] == "sling"


def test_malformed_repo_rows_put_the_runs_back_on_gh():
    fake = _gh()
    ledger, _ = _run(fake, _sling(FakeSling(fake, overrides={"top --by repo": (0, "{\"rows\": 7}", "")})))
    figs = ledger["sling"]["figures"]
    assert figs["runs"]["source"] == "gh" and figs["runs"]["reason"] == "read_failed"
    for row in ledger["repos"]:
        assert row["counts"]["total"]["value"] == _truth(fake, row["name"])


def test_a_timeout_is_a_failed_read_not_a_crash():
    import subprocess
    fake = _gh()
    s = FakeSling(fake, overrides={"usage --group-by label": subprocess.TimeoutExpired(["sling"], 1)})
    ledger, _ = _run(fake, _sling(s))
    assert ledger["sling"]["figures"]["jobs_minutes"]["source"] == "gh"
    assert ledger["sling"]["figures"]["runs"]["source"] == "sling"


def test_matching_runs_do_not_make_partial_job_minutes_exact():
    """Every run has one StarSling job and one GitHub-hosted job: the run counts
    agree, sling's labels are starsling-* only, the samples hold ubuntu-latest."""
    fake = _gh()
    for r in fake.repos.values():
        for run in r["runs"]:
            run["jobs"] = [{"name": "a", "labels": ["starsling-ubuntu-24.04"], "seconds": 60},
                           {"name": "b", "labels": ["ubuntu-latest"], "seconds": 600}]
    ledger, _ = _run(fake, _sling(FakeSling(fake)))
    sl = ledger["sling"]
    assert sl["figures"]["runs"]["source"] == "sling"
    assert sl["figures"]["jobs_minutes"] == dict(sl["figures"]["jobs_minutes"], source="gh", reason="jobs_coverage")


def test_slings_own_minutes_disagreeing_keep_jobs_and_minutes_on_gh():
    fake = _gh()
    ledger, _ = _run(fake, _sling(FakeSling(fake, top_minutes_factor=1.76)))
    jm = ledger["sling"]["figures"]["jobs_minutes"]
    assert jm["source"] == "gh" and jm["reason"] == "sling_inconsistent"


def test_missing_minutes_are_unavailable_not_zero():
    fake = _gh()
    ledger, _ = _run(fake, _sling(FakeSling(fake, drop_fields=("runner_minutes",))))
    figs = ledger["sling"]["figures"]
    assert figs["runs"]["source"] == "sling"
    assert figs["jobs_minutes"]["source"] == "gh" and figs["jobs_minutes"]["reason"] == "read_failed"


def test_sling_calls_are_logged_at_debug_without_their_bodies(caplog):
    import logging
    fake = _gh()
    with caplog.at_level(logging.DEBUG, logger="ci-wrapped"):
        _run(fake, _sling(FakeSling(fake)))
    lines = [r.getMessage() for r in caplog.records if r.name == "ci-wrapped" and "sling" in r.getMessage()]
    assert any("top --by repo" in l and "exit 0" in l and "bytes" in l for l in lines)
    assert not any("--agent" in l or '"rows"' in l for l in lines)


def test_sling_names_are_untrusted_text():
    assert ws.clean_text("ci\x1b[31m\nbuild" + "x" * 300) == ("ci[31m build" + "x" * 300)[:100]


def test_one_agreeing_month_never_replaces_another_months_github_count_with_a_smaller_one():
    # November ran on StarSling and agrees; October ran 6,000 runs on GitHub's runners,
    # which sling never counts. One month's agreement had put sling's handful of October
    # runs on the page as exact, under the 2,500 GitHub had already proved
    oct_ = F.make_runs(6000, 11, start=datetime(2026, 10, 1, tzinfo=timezone.utc), days=30,
                       labels=("ubuntu-latest",))
    fake = _gh()
    fake.repos = {"big": {"runs": sorted(_big() + oct_, key=lambda r: r["created"], reverse=True)}}
    ledger, _ = _run(fake, _sling(FakeSling(fake)))
    mc = ledger["month_counts"]["acme/big"]
    assert mc["2026-11"].get("source") == "sling"  # the month that agreed still takes sling's count
    octo = mc["2026-10"]
    assert octo.get("source", "gh") == "gh" and octo["value"] >= 2500, octo
    big = next(r for r in ledger["repos"] if r["name"] == "big")["counts"]["total"]
    assert big["value"] >= _truth(fake, "big", "2026-10") * 0.5 and big["evidence"] != "exact", big
