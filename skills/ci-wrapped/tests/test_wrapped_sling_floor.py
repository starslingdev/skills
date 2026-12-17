"""sling never makes a run, job or minute figure exact below what GitHub proved:
wrapped_cli.main end to end against the fake GitHub and FakeSling."""
from __future__ import annotations

import glob
import json
from datetime import datetime, timezone

import pytest

import wrapped_cli as cli
import wrapped_counts as wc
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


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def _moved(seed=21):
    """6,000 October runs on GitHub's runners, then 100 November runs on StarSling's
    (and a few StarSling runs all along, so sling's history covers the year)."""
    runs = F.make_runs(6000, seed, start=datetime(2026, 10, 1, tzinfo=timezone.utc), days=30,
                       labels=("ubuntu-latest",), job_seconds=(60, 60)) + \
        F.make_runs(100, seed + 1, start=datetime(2026, 11, 1, tzinfo=timezone.utc), days=29, labels=SS,
                    job_seconds=(3600, 3600)) + \
        F.make_runs(300, seed + 2, start=EARLY, days=405, labels=SS)
    for r in runs:
        r["jobs"] = r["jobs"][:1]
    runs.sort(key=lambda r: r["created"], reverse=True)
    return F.FakeGitHub(repos={"core": {"runs": runs}})


def _run(tmp_path, monkeypatch, fake, remaining=5000):
    fake.remaining = remaining
    monkeypatch.setattr(cli, "datetime", _Clock)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli.wg, "Client", lambda **kw: REAL_CLIENT(runner=fake, sleep=lambda s: None, **kw))
    monkeypatch.setattr(cli.ws, "run_sling", FakeSling(fake))
    out = tmp_path / "out"
    rc = cli.main(["acme/core", "--year", "2026", "--tz", "UTC", "--out", str(out), "--cache-dir", str(out / "cache")])
    assert rc == 0
    return json.load(open(glob.glob(str(out / "ledger-*-2026.json"))[0], encoding="utf-8"))


def _in(r, a, b):
    return a <= r["created"] <= b


def exact_below_github_floor(ledger, fake):
    """Every figure labelled exact that sits under what a GitHub read of the same range
    proves (min(runs, the 2,500 cap), less the runs no job of which started, which sling
    never sees): [] when there is none."""
    out = []
    end = min(NOW, datetime.fromisoformat(ledger["window"]["end"].replace("Z", "+00:00")))
    for row in ledger["repos"]:
        runs = fake.repos[row["full_name"].split("/")[1]]["runs"]
        tot = row["counts"]["total"]
        if tot["evidence"] == wc.EXACT:
            inside = [r for r in runs if _in(r, START, end)]
            floor = min(len(inside), wc.COUNT_CAP) - sum(1 for r in inside if not r["jobs"])
            if tot["value"] < floor:
                out.append(("total", tot["value"], floor))
        for m, f in ((ledger.get("month_counts") or {}).get(row["full_name"]) or {}).items():
            if f["evidence"] != wc.EXACT:
                continue
            inside = [r for r in runs if r["created"].strftime("%Y-%m") == m and _in(r, START, end)]
            floor = min(len(inside), wc.COUNT_CAP) - sum(1 for r in inside if not r["jobs"])
            if f["value"] < floor:
                out.append((m, f["value"], floor))
    return out


@pytest.mark.parametrize("remaining", [124, 5000])  # 62 calls (half the quota), and the full 500
def test_runs_moved_to_starsling_never_read_exact_below_what_github_proved(tmp_path, monkeypatch, remaining):
    fake = _moved()
    ledger = _run(tmp_path, monkeypatch, fake, remaining)
    assert exact_below_github_floor(ledger, fake) == []
    tot = ledger["repos"][0]["counts"]["total"]
    assert tot["value"] >= wc.COUNT_CAP, tot


def test_a_month_that_fails_the_coverage_check_keeps_jobs_and_minutes_off_sling(tmp_path, monkeypatch):
    # October's 6,000 one-minute jobs ran on GitHub's runners: sling's job and minute totals
    # (100 jobs, 6,000 minutes) had stood for the repo, exact
    fake = _moved()
    ledger = _run(tmp_path, monkeypatch, fake)
    jm = ledger["sling"]["figures"]["jobs_minutes"]
    assert jm["source"] == ws.SOURCE_GH, jm


def test_the_floor_check_catches_an_exact_figure_under_a_github_floor():
    # the general check above, fed a ledger with the shape the bug wrote
    fake = _moved()
    led = {"window": {"end": "2026-12-15T10:00:00Z"},
           "repos": [{"full_name": "acme/core", "counts": {"total": {"value": 100, "evidence": wc.EXACT}}}],
           "month_counts": {"acme/core": {"2026-10": {"value": 0, "evidence": wc.EXACT}}}}
    got = exact_below_github_floor(led, fake)
    assert ("total", 100, wc.COUNT_CAP) in got and ("2026-10", 0, wc.COUNT_CAP) in got
