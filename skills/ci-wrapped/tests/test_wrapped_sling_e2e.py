"""ci-wrapped's sling path end to end: wrapped_cli.main against the fake GitHub,
with sling answered from replay fixtures (CI_WRAPPED_SLING_FIXTURES) recorded
off wrapped_fakesling.FakeSling, so the real `run_sling` replay seam, exit
handling and JSON parsing are what run.

The organization holds the four shapes a StarSling customer has:
  engine  every job on StarSling runners, November past GitHub's count cap
  api     every job on StarSling runners, a few runs GitHub lists that never
          started a job (sling never sees those), under the cap
  web     some jobs on StarSling runners, some on GitHub-hosted ones
  docs    no StarSling runner at all
"""
from __future__ import annotations

import glob
import json
import os
import re
from collections import Counter
from datetime import datetime, timezone

import pytest

import wrapped_cli as cli
import wrapped_fakegh as F
import wrapped_gh as wg
import wrapped_sling as ws
from wrapped_fakesling import FakeSling

wg.SEARCH_GAP_S = 0.0
wg.SEARCH_RETRY_S = 0

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
EARLY = datetime(2025, 11, 1, tzinfo=timezone.utc)
SS = ("starsling-ubuntu-24.04",)
REAL_CLIENT = wg.Client
REAL_RUN_SLING = ws.run_sling


def _org(extra=None):
    engine = F.make_runs(600, 7, start=EARLY, days=405, labels=SS, workflows=("CI", "Lint", "Deploy")) + \
        F.make_runs(6000, 8, start=datetime(2026, 11, 1, tzinfo=timezone.utc), days=29, labels=SS)
    engine.sort(key=lambda r: r["created"], reverse=True)
    api = F.make_runs(400, 11, start=EARLY, days=405, labels=SS)
    for r in api[::60]:
        r["jobs"] = []  # a startup failure: GitHub lists the run, no job ever reached a runner
    prs = [{"merged": datetime(2026, m, 10, tzinfo=timezone.utc), "author": "dev"} for m in range(1, 13)]
    repos = {"engine": {"runs": engine, "prs": prs},
             "api": {"runs": api},
             "web": {"runs": F.make_runs(500, 3, start=EARLY, days=405, labels=("ubuntu-latest",) + SS)},
             "docs": {"runs": F.make_runs(300, 5, start=EARLY, days=405, labels=("ubuntu-latest",))}}
    repos.update(extra or {})
    return F.FakeGitHub(repos=repos)


def _truth(fake, name, month=None):
    return sum(1 for r in fake.repos[name]["runs"] if START <= r["created"] <= NOW
               and (month is None or r["created"].strftime("%Y-%m") == month))


def _ss_minutes(fake, name):
    return sum(j["seconds"] for r in fake.repos[name]["runs"] if START <= r["created"] <= NOW
               for j in r["jobs"] if j["labels"][0].startswith("starsling-")) / 60


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def _cli(monkeypatch, fake):
    monkeypatch.setattr(cli, "datetime", _Clock)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli.wg, "Client", lambda **kw: REAL_CLIENT(runner=fake, sleep=lambda s: None, **kw))


def _record(fake, fixdir, **kw):
    """A sling runner that answers from FakeSling and writes each answer as a replay fixture."""
    s = FakeSling(fake, **kw)

    def run(argv, timeout):
        code, out, err = s(argv, timeout)
        with open(os.path.join(fixdir, ws.fixture_name(argv) + ".json"), "w", encoding="utf-8") as fh:
            json.dump({"exit": code, "stdout": out, "stderr": err}, fh)
        return code, out, err
    run.calls = s.calls
    return run


def _main(tmp_path, args, tag):
    out = tmp_path / tag
    rc = cli.main(args + ["--sling", "--year", "2026", "--tz", "UTC", "--out", str(out), "--cache-dir", str(out / "cache")])
    ledger = json.load(open(glob.glob(str(out / "ledger-*-2026.json"))[0], encoding="utf-8")) \
        if rc == 0 else None
    page = open(glob.glob(str(out / "*.html"))[0], encoding="utf-8").read() if rc == 0 else ""
    return rc, ledger, page


def _replayed(tmp_path, monkeypatch, args, edit=None, fake=None, **kw):
    """Record the fixtures once, apply `edit` to them, then run again from the fixtures alone."""
    fake = fake or _org()
    fixdir = tmp_path / "fixtures"
    fixdir.mkdir(exist_ok=True)
    _cli(monkeypatch, fake)
    rec = _record(fake, str(fixdir), **kw)
    monkeypatch.setattr(cli.ws, "run_sling", rec)
    rc, _l, _p = _main(tmp_path, args, "recorded")
    assert rc == 0
    if edit:
        edit(str(fixdir))
    monkeypatch.setattr(cli.ws, "run_sling", REAL_RUN_SLING)
    monkeypatch.setenv(ws.FIXTURES_ENV, str(fixdir))
    rc, ledger, page = _main(tmp_path, args, "replayed")
    assert rc == 0
    return fake, ledger, page, rec.calls


def _text(page):
    t = re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t)).replace("&#x27;", "'").replace("&quot;", '"')


def _screen(page, key):
    m = re.search(rf'<section class="scr[^"]*" data-key="{key}".*?</section>', page, flags=re.S)
    return _text(m.group(0)) if m else None


def _set(fixdir, pattern, rec):
    hit = glob.glob(os.path.join(fixdir, pattern))
    assert hit, pattern
    for p in hit:
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(rec, fh)


# ------------------------------------------------- the default one-repo card ---
def test_one_repo_card_on_starsling_takes_slings_exact_counts(tmp_path, monkeypatch):
    fake, ledger, page, calls = _replayed(tmp_path, monkeypatch, ["--repos", "acme/engine"])
    sl = ledger["sling"]
    assert sl["source"] == "sling" and sl["calls"] <= ws.SLING_CALL_CAP
    row = ledger["repos"][0]
    assert row["counts"]["total"] == dict(row["counts"]["total"], value=_truth(fake, "engine"), evidence="exact")
    # the bars, the month table and the busiest month all read the same counts as the headline
    mc = ledger["month_counts"]["acme/engine"]
    assert sum(v["value"] for v in mc.values()) == row["counts"]["total"]["value"]
    assert mc["2026-11"] == {"value": _truth(fake, "engine", "2026-11"), "evidence": "exact", "source": "sling"}
    day = Counter(r["created"].strftime("%Y-%m-%d") for r in fake.repos["engine"]["runs"]
                  if START <= r["created"] <= NOW).most_common(1)[0]
    assert ledger["busiest_day"]["best"] == {"day": day[0], "value": day[1]}
    # jobs and minutes: sling's, exact, on the card and in the story alike
    jm = sl["figures"]["jobs_minutes"]
    assert jm["source"] == "sling" and jm["minutes"] == pytest.approx(_ss_minutes(fake, "engine"))
    assert "Already on StarSling" in _text(page)
    assert "dollar" not in _text(page).split("See the full report")[0].lower()


def test_the_story_shows_slings_exact_minutes_as_the_card_does(tmp_path, monkeypatch):
    fake, ledger, page, _c = _replayed(tmp_path, monkeypatch, ["--repos", "acme/engine"])
    exact = f"{int(round(_ss_minutes(fake, 'engine'))):,}"
    card = _text(page.split('<main>', 1)[1].split('class="report"', 1)[0])
    assert exact in card
    scr = _screen(page, "minutes")
    assert scr is not None and exact in scr and "~" not in scr


def test_a_one_repo_card_asks_sling_for_that_repo(tmp_path, monkeypatch):
    _f, ledger, _p, calls = _replayed(tmp_path, monkeypatch, ["--repos", "acme/engine"])
    reads = [c for c in calls if c[1] in ("top", "usage")]
    assert reads and all("--repo" in c and c[c.index("--repo") + 1] == "acme/engine" for c in reads)
    assert not any("--org" in c for c in reads)
    probe = [c for c in calls if c[1:3] == ["runs", "list"]]
    assert probe and probe[0][probe[0].index("--repo") + 1] == "acme/engine"


def test_a_one_repo_card_in_an_org_with_many_starsling_repos(tmp_path, monkeypatch):
    """`top --by repo` answers 100 rows at most: read org-wide, a quiet repo in an org with
    more than 100 busier StarSling repos is cut off every month and loses sling's counts."""
    busy = {f"busy{i:03d}": {"runs": F.make_runs(150, 100 + i, start=EARLY, days=405, labels=SS)}
            for i in range(101)}
    small = {"small": {"runs": F.make_runs(80, 99, start=EARLY, days=405, labels=SS, job_seconds=(30, 60))}}
    fake = F.FakeGitHub(repos=dict(busy, **small))
    for r in fake.repos["small"]["runs"]:
        r["jobs"] = r["jobs"][:1]
    _f, ledger, _p, _c = _replayed(tmp_path, monkeypatch, ["--repos", "acme/small"], fake=fake)
    v = ledger["sling"]["repos"]["acme/small"]
    assert v["source"] == "sling", v
    assert ledger["sling"]["figures"]["runs"]["source"] == "sling"


# ------------------------------------------------------ already on StarSling ---
def test_an_account_on_starsling_sees_its_starsling_minutes(tmp_path, monkeypatch):
    fake, ledger, page, _c = _replayed(tmp_path, monkeypatch, ["--repos", "acme/web"])
    ss = ledger["sling"]["figures"]["starsling_minutes"]
    assert ss["source"] == "sling"
    report = _text(page.split('class="report"', 1)[1])
    assert "Already on StarSling" in report
    assert f"{int(round(_ss_minutes(fake, 'web'))):,} runner minutes ran on StarSling runners" in report
    card = page.split('<main>', 1)[1].split('class="report"', 1)[0]
    assert "$" not in _text(card)


# ------------------------------------------------- degrading to GitHub only ---
@pytest.mark.parametrize("case,edit,reason", [
    ("no access", lambda d: _set(d, "sling_runs_list_*", {
        "exit": 4, "stdout": "", "stderr": 'You don\'t have access to org "acme". Run `sling login`.'}),
     "sling_no_access"),
    ("signed out", lambda d: _set(d, "sling_whoami.json", {
        "exit": 4, "stdout": "", "stderr": "Not signed in. Run `sling login`."}), "sling_whoami_failed"),
    ("not installed", lambda d: open(os.path.join(d, "ABSENT"), "w").close(), "sling_not_installed"),
    ("probe timeout", lambda d: _set(d, "sling_runs_list_*", {"timeout": True}), "sling_probe_failed"),
])
def test_without_sling_every_figure_is_githubs(tmp_path, monkeypatch, case, edit, reason):
    fake, ledger, page, _c = _replayed(tmp_path, monkeypatch, ["--repos", "acme/engine"], edit=edit)
    sl = ledger["sling"]
    assert sl["source"] == "gh" and sl["reason"] == reason
    assert all(v["source"] == "gh" for v in sl["figures"].values())
    assert "source" not in ledger["month_counts"]["acme/engine"]["2026-11"]
    text = _text(page)
    if reason == "sling_not_installed":
        assert not re.search(r"\bsling\b", text.split("Method and sources", 1)[1])
    else:
        assert f"was not used: {ws.REASON_LABELS[reason]}. Every figure is from GitHub." in text


def test_a_partial_answer_is_used_and_said(tmp_path, monkeypatch):
    def partial(d):
        for p in glob.glob(os.path.join(d, "sling_top_*")) + glob.glob(os.path.join(d, "sling_usage_*")):
            rec = json.load(open(p, encoding="utf-8"))
            rec.update(exit=6, stderr="partial telemetry")
            json.dump(rec, open(p, "w", encoding="utf-8"))
    fake, ledger, page, _c = _replayed(tmp_path, monkeypatch, ["--repos", "acme/engine"], edit=partial)
    assert ledger["sling"]["partial"] is True and ledger["sling"]["figures"]["runs"]["source"] == "sling"
    assert "partial telemetry on some reads (exit 6)" in _text(page)


def test_one_timed_out_month_costs_only_its_figure(tmp_path, monkeypatch):
    fake, ledger, page, _c = _replayed(
        tmp_path, monkeypatch, ["--repos", "acme/engine"],
        edit=lambda d: _set(d, "sling_usage_--group-by_repo_--month_2026-06_*", {"timeout": True}))
    figs = ledger["sling"]["figures"]
    assert figs["starsling_minutes"] == {"source": "gh", "reason": "read_failed"}
    assert figs["runs"]["source"] == "sling"
    assert "runner minutes on StarSling runners (the sling read for this figure failed)" in _text(page)


@pytest.mark.parametrize("coverage,runs_floor", [(0.5, False), (1.0, True)])
def test_sampled_starsling_minutes_need_the_coverage_the_card_minutes_need(coverage, runs_floor):
    """Without sling's figure, the sampled StarSling minutes are scaled to the counted runs:
    a year total only when the samples cover enough of the year and the run count is not a floor."""
    import wrapped_render as rend
    ledger = {"window": {"label": "2026"}, "sling": {"figures": {}}}
    est = {"on_starsling": True, "already_starsling_minutes": 5000.0, "coverage": coverage,
           "runs_floor": runs_floor}
    html = rend._on_starsling_section(ledger, est)
    assert "Already on StarSling" in html and "nothing to compare" in html
    assert "runner minutes ran on StarSling runners" not in html
    ok = rend._on_starsling_section(ledger, dict(est, coverage=1.0, runs_floor=False))
    assert "About 5,000 runner minutes ran on StarSling runners in 2026" in ok


# ------------------------------------------------- a rerun keeps sling's answers ---
def test_a_rerun_after_an_hour_reads_the_sling_answers_its_pinned_window_read(tmp_path, monkeypatch):
    """A rerun within a day reuses the first run's window, so it must read the sling
    answers that window was read with: asked again, sling's month-to-date reads now
    cover time past the window's end, and the StarSling minutes were dropped."""
    fake = _org()
    clock = {"now": NOW}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    _cli(monkeypatch, fake)
    monkeypatch.setattr(cli, "datetime", Clock)
    rec = FakeSling(fake)
    monkeypatch.setattr(cli.ws, "run_sling", rec)
    cache = tmp_path / "cache"

    def run(tag):
        out = tmp_path / tag
        rc = cli.main(["--sling", "--repos", "acme/web", "--year", "2026", "--tz", "UTC", "--out", str(out),
                       "--cache-dir", str(cache)])
        assert rc == 0
        return json.load(open(glob.glob(str(out / "ledger-*-2026.json"))[0], encoding="utf-8"))

    first = run("first")["sling"]
    assert first["figures"]["starsling_minutes"]["source"] == "sling"
    asked = len(rec.calls)
    clock["now"] = datetime(2026, 12, 15, 11, 26, tzinfo=timezone.utc)  # 86 minutes later
    again = run("again")["sling"]
    assert again["figures"]["starsling_minutes"] == first["figures"]["starsling_minutes"]
    assert again["figures"] == first["figures"] and again["calls"] == first["calls"]
    assert len(rec.calls) == asked  # every answer came from the cache


def test_a_rerun_that_reads_sling_live_still_drops_its_month_to_date_minutes(tmp_path, monkeypatch):
    """Without the first run's sling answers, the rerun asks sling now: its
    month-to-date reads cover time past the pinned window's end, so they stand
    for no figure, as before."""
    fake = _org()
    clock = {"now": NOW}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    _cli(monkeypatch, fake)
    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(cli.ws, "run_sling", FakeSling(fake))
    cache = tmp_path / "cache"

    def run(tag):
        rc = cli.main(["--sling", "--repos", "acme/web", "--year", "2026", "--tz", "UTC", "--out", str(tmp_path / tag),
                       "--cache-dir", str(cache)])
        assert rc == 0
        return json.load(open(glob.glob(str(tmp_path / tag / "ledger-*-2026.json"))[0], encoding="utf-8"))["sling"]

    assert run("first")["figures"]["starsling_minutes"]["source"] == "sling"
    gone = glob.glob(str(cache / "**" / "sling-*.json"), recursive=True)
    assert gone
    for p in gone:
        os.remove(p)
    clock["now"] = datetime(2026, 12, 15, 11, 26, tzinfo=timezone.utc)
    assert run("again")["figures"]["starsling_minutes"] == {"source": "gh", "reason": "partial_month"}


def test_a_rerun_whose_cached_month_to_date_read_came_late_drops_it(tmp_path, monkeypatch):
    """Every cached answer must have been read within the hour of the window's end,
    not only the oldest: a month-to-date read that a retry cached 86 minutes later
    covers time past the window, so a rerun that finds it in the cache drops it too."""
    fake = _org()
    clock = {"now": NOW}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    _cli(monkeypatch, fake)
    monkeypatch.setattr(cli, "datetime", Clock)
    rec = FakeSling(fake)
    monkeypatch.setattr(cli.ws, "run_sling", rec)
    cache = tmp_path / "cache"

    def run(tag):
        rc = cli.main(["--sling", "--repos", "acme/web", "--year", "2026", "--tz", "UTC", "--out", str(tmp_path / tag),
                       "--cache-dir", str(cache)])
        assert rc == 0
        return json.load(open(glob.glob(str(tmp_path / tag / "ledger-*-2026.json"))[0], encoding="utf-8"))["sling"]

    assert run("first")["figures"]["starsling_minutes"]["source"] == "sling"
    late = datetime(2026, 12, 15, 11, 26, tzinfo=timezone.utc).timestamp()
    moved = 0
    for path in glob.glob(str(cache / "**" / "sling-*.json"), recursive=True):
        with open(path, encoding="utf-8") as fh:
            entry = json.load(fh)
        if any("2026-12" in str(a) for a in entry["argv"]):  # December's month-to-date read
            entry["at"] = late
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(entry, fh)
            moved += 1
    assert moved
    asked = len(rec.calls)
    clock["now"] = datetime(2026, 12, 15, 11, 40, tzinfo=timezone.utc)
    assert run("again")["figures"]["starsling_minutes"] == {"source": "gh", "reason": "partial_month"}
    assert len(rec.calls) == asked  # every answer came from the cache


def test_another_repo_run_within_the_day_gets_its_own_window(tmp_path, monkeypatch):
    """The window is pinned so a rerun of the same repo hits the cache. Another repo
    in the same organization has nothing cached to reuse: pinned to the first repo's
    window, its live sling reads ran past that window's end and its StarSling
    minutes were dropped."""
    fake = _org()
    clock = {"now": NOW}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    _cli(monkeypatch, fake)
    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(cli.ws, "run_sling", FakeSling(fake))
    cache = tmp_path / "cache"

    def run(repo, tag):
        rc = cli.main(["--sling", "--repos", repo, "--year", "2026", "--tz", "UTC", "--out", str(tmp_path / tag),
                       "--cache-dir", str(cache)])
        assert rc == 0
        name = repo.split("/")[1]
        return json.load(open(glob.glob(str(tmp_path / tag / f"ledger-*{name}-2026.json"))[0], encoding="utf-8"))

    run("acme/engine", "engine")
    later = datetime(2026, 12, 15, 11, 26, tzinfo=timezone.utc)
    clock["now"] = later
    web = run("acme/web", "web")
    assert web["window"]["end"] == "2026-12-15T11:26:00Z"
    assert web["sling"]["figures"]["starsling_minutes"]["source"] == "sling"
