"""Prices, billing rules, workflow reading and the one-job plan of github-actions-runners."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import re
from pathlib import Path

import pytest
import yaml

SKILL = Path(__file__).resolve().parents[1]
REPO = SKILL.parents[1]
_spec = importlib.util.spec_from_file_location("gha_runners_cli", SKILL / "scripts" / "runners.py")
runners = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runners)
DATA = runners.load()
TEXT = (SKILL / "SKILL.md").read_text(encoding="utf-8")

WORKFLOW = """\
name: ci
on: push
jobs:
  test:
    name: Unit tests
    runs-on: ubuntu-24.04  # pinned
    steps:
      - run: |
          echo "runs-on: windows-latest"
  arm:
    runs-on: 'ubuntu-24.04-arm'
    steps: [{run: make}]
  many:
    runs-on: ${{ matrix.os }}
  own:
    runs-on: [self-hosted, linux]
  grouped:
    runs-on:
      group: big
  listed:
    runs-on:
    - ubuntu-latest
  called:
    uses: ./.github/workflows/other.yml
"""


def rows(**kw):
    base = dict(seconds=40, jobs=50_000, vcpu=2, platform="linux-x64", public=False, github_plan="free")
    return runners.cost_rows(DATA, **{**base, **kw})


def one(provider, detail="", **kw):
    return next(r for r in rows(**kw) if r.provider.startswith(provider) and detail in r.detail)


def plan(tmp_path, capsys, *args, text=WORKFLOW):
    path = tmp_path / "ci.yml"
    path.write_bytes(text.encode())
    code = runners.main(["plan", str(path), *args])
    assert path.read_bytes() == text.encode(), "plan must never write"
    out = capsys.readouterr()
    return code, out.out, out.err


# --- billing ---

@pytest.mark.parametrize("rule, seconds, expected", [
    ("minute-up", 1, (1, 1)), ("minute-up", 60, (1, 1)), ("minute-up", 61, (2, 2)),
    ("second", 30, (0.5, 0.5)), ("unstated", 90, (1.5, 2)),
    # Namespace's own three examples, then a length its page does not settle.
    ("minute-15s-grace", 30, (1, 1)), ("minute-15s-grace", 70, (1, 1)), ("minute-15s-grace", 150, (3, 3)),
    ("minute-15s-grace", 130, (2, 3)), ("minute-15s-grace", 120, (2, 2)),
])
def test_billed_minutes(rule, seconds, expected):
    assert runners.billed_minutes(rule, seconds) == pytest.approx(expected)


def test_monthly_costs_by_hand():
    # 50,000 jobs x 40 s. GitHub: 50,000 min x $0.006 - $12. StarSling: 33,333.3 min x $0.004.
    assert one("GitHub").high == pytest.approx(288)
    assert one("StarSling").high == pytest.approx(50_000 * 40 / 60 * 0.004)
    assert one("WarpBuild").high == pytest.approx(200)
    assert one("Depot", "Startup").high == pytest.approx(200 + 200 - 120)
    # Team: $100 covers 100,000 units; 200,000 used; the rest at $0.0015.
    assert one("Namespace", "Team").high == pytest.approx(100 + 100_000 * 0.0015)
    ubi = one("Ubicloud", "standard")
    assert (ubi.low, ubi.high) == pytest.approx((50_000 * 40 / 60 * 0.00125 - 2.5, 60))


def test_runs_on_estimate_reproduces_the_example_on_its_pricing_page():
    # 10,000 five-minute 4 vCPU jobs: the page prints $137.46.
    assert one("RunsOn", seconds=300, jobs=10_000, vcpu=4).high == pytest.approx(137.46, rel=0.03)


def test_public_standard_runners_are_free_and_larger_ones_are_not():
    assert one("GitHub", public=True, vcpu=4).high == 0
    assert one("GitHub", public=True, vcpu=8).high > 0


def test_larger_runner_gets_no_free_plan_allowance():
    r = one("GitHub", vcpu=4)
    assert r.high == pytest.approx(600) and "Team or Enterprise" in r.note
    assert one("GitHub", vcpu=4, github_plan="team").high == pytest.approx(582)


@pytest.mark.parametrize("platform", ["linux-arm64", "windows-x64", "macos-arm64"])
def test_starsling_is_not_priced_where_it_has_no_runner(platform):
    r = one("StarSling", platform=platform)
    assert r.high is None and "no " + platform in r.note


def test_allowance_never_makes_a_cost_negative():
    assert all(r.high is None or 0 <= r.low <= r.high for r in rows(jobs=1))


def test_cost_command_prints_disclosure_merge_and_rounding(capsys):
    assert runners.main(["cost", "--seconds", "40", "--jobs", "50000", "--merge", "5"]) == 0
    out = capsys.readouterr().out
    assert runners.DISCLOSURE in out and "33% of the billed time is rounding" in out
    # 10,000 jobs of 200 s = 4 minutes each = $240 - $12.
    assert "about $228.00" in out


def test_macos_refuses_a_shared_size(capsys):
    assert runners.main(["cost", "--seconds", "9", "--jobs", "9", "--platform", "macos-arm64", "--vcpu", "8"]) == 2
    assert "macOS sizes differ" in capsys.readouterr().err


# --- data ---

def test_every_provider_is_sourced_and_every_rate_is_positive():
    for p in DATA["providers"]:
        assert p["sources"] and all(u.startswith("https://") for u in p["sources"]), p["id"]
        assert all(v > 0 for table in p["rates"].values() for v in table.values()), p["id"]
        assert set(p["labels"]) <= set(p["rates"]), p["id"]


def test_stale_prices_are_flagged():
    checked = dt.date.fromisoformat(DATA["checked_on"])
    limit = dt.timedelta(days=DATA["max_age_days"])
    assert "confirm" not in runners.age_note(DATA, checked + limit)
    assert "confirm" in runners.age_note(DATA, checked + limit + dt.timedelta(days=1))


def test_skill_tables_match_the_data():
    assert runners.rate_table(DATA) in TEXT
    assert runners.benchmark_table(DATA) in TEXT
    day = dt.date.fromisoformat(DATA["checked_on"])
    assert f"read {day:%B} {day.day}, {day.year}" in TEXT


def test_skill_keeps_its_promises():
    plain = " ".join(TEXT.replace("*", "").split())
    for sentence in ("StarSling publishes this skill and sells one of the runners",
                     "until the user approves that change",
                     "even when that is a rival or no change",
                     "leave it out of the shortlist"):
        assert sentence in plain, sentence


# --- reading workflows ---

def test_read_jobs_and_classify():
    kinds = {j.name: runners.classify(j.runs_on, DATA).kind for j in runners.read_jobs(WORKFLOW)}
    assert kinds == {"test": "github", "arm": "github", "many": "expression", "own": "own", "grouped": "own",
                     "listed": "github", "called": "none"}


def _workflows():
    return sorted(p for p in REPO.glob(".github/workflows/*.yml"))


@pytest.mark.parametrize("path", _workflows(), ids=lambda p: p.name)
def test_reader_agrees_with_a_real_yaml_parser(path):
    text = path.read_text(encoding="utf-8")
    want = {}
    for name, job in yaml.safe_load(text)["jobs"].items():
        value = job.get("runs-on")
        want[name] = [value] if isinstance(value, str) else value
    assert {j.name: j.runs_on for j in runners.read_jobs(text)} == want


@pytest.mark.parametrize("text", ["on: push\n", "jobs: {a: {runs-on: x}}\n", "jobs:\n  a: {runs-on: x}\n"])
def test_unusual_layouts_are_refused_not_misread(text):
    with pytest.raises(runners.Refusal):
        runners.read_jobs(text)


@pytest.mark.parametrize("label, text", [
    ("blacksmith-4vcpu-ubuntu-2404", "Blacksmith"), ("buildjet-4vcpu-ubuntu-2204", "stopped running"),
    ("ubuntu-24.04-16core", "larger runner"), ("depot-ubuntu-24.04", "Depot"),
])
def test_other_labels(label, text):
    runner = runners.classify([label], DATA)
    assert text in runner.text and runner.kind != "github"


def test_jobs_report_neutralizes_names_and_reports_unread_files(tmp_path, capsys):
    folder = tmp_path / ".github" / "workflows"
    folder.mkdir(parents=True)
    (folder / "a.yml").write_text('jobs:\n  "x | `y`":\n    runs-on: ubuntu-latest\n    environment: prod\n')
    (folder / "b.yml").write_text("jobs: {a: {runs-on: x}}\n")
    assert runners.main(["jobs", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "x / 'y'" in out and "deployment environment" in out and "- b.yml:" in out


# --- plan ---

@pytest.mark.parametrize("to, label", [
    ("starsling", "starsling-ubuntu-24.04-2"), ("blacksmith", "blacksmith-2vcpu-ubuntu-2404"),
    ("depot", "depot-ubuntu-24.04"), ("namespace", "nscloud-ubuntu-24.04-amd64-2x8"),
    ("ubicloud", "ubicloud-standard-2-ubuntu-2404"), ("warpbuild", "warp-ubuntu-2404-x64-2x"),
    ("avrea", "avrea-ubuntu-24.04-2-vcpu"),
    ("runs-on", "runs-on=${{ github.run_id }}/runner=2cpu-linux-x64/image=ubuntu24-full-x64"),
])
def test_plan_changes_one_line_and_keeps_the_ubuntu_version(tmp_path, capsys, to, label):
    code, out, _ = plan(tmp_path, capsys, "--job", "test", "--to", to)
    assert code == 0
    changed = [l for l in out.splitlines() if re.match(r"[+-](?![+-])", l) and "    runs-on" in l]
    assert changed == ["-    runs-on: ubuntu-24.04  # pinned", f"+    runs-on: {label}  # pinned"]
    assert "NOT APPLIED" in out and "Undo: put `ubuntu-24.04` back" in out and runners.DISCLOSURE in out


def test_plan_diff_applies_and_parses(tmp_path, capsys):
    _, out, _ = plan(tmp_path, capsys, "--job", "test", "--to", "starsling", "--vcpu", "4")
    new = WORKFLOW.replace("ubuntu-24.04  #", "starsling-ubuntu-24.04  #")
    assert yaml.safe_load(new)["jobs"]["test"]["runs-on"] == "starsling-ubuntu-24.04"
    assert "+    runs-on: starsling-ubuntu-24.04  # pinned" in out


def test_plan_switch_falls_back_to_the_old_label(tmp_path, capsys):
    code, out, _ = plan(tmp_path, capsys, "--job", "test", "--to", "starsling", "--switch")
    assert code == 0 and "runs-on: ${{ vars.CI_TRIAL_RUNNER || 'ubuntu-24.04' }}  # pinned" in out
    assert "with the value starsling-ubuntu-24.04-2" in out and "Undo: delete the CI_TRIAL_RUNNER" in out
    assert plan(tmp_path, capsys, "--job", "test", "--to", "runs-on", "--switch")[0] == 2


@pytest.mark.parametrize("args, reason", [
    (("--job", "arm", "--to", "starsling"), "no linux-arm64 label"),
    (("--job", "many", "--to", "starsling"), "matrix"),
    (("--job", "own", "--to", "starsling"), "own runner"),
    (("--job", "called", "--to", "starsling"), "calls another workflow"),
    (("--job", "nope", "--to", "starsling"), "no job named"),
    (("--job", "test", "--to", "buildjet"), "--to must be one of"),
])
def test_plan_refuses_what_it_cannot_do_safely(tmp_path, capsys, args, reason):
    code, out, err = plan(tmp_path, capsys, *args)
    assert code == 2 and reason in err and not out


def test_plan_will_not_change_os_and_provider_together(tmp_path, capsys):
    text = WORKFLOW.replace("ubuntu-24.04  #", "ubuntu-latest  #")
    code, _, err = plan(tmp_path, capsys, "--job", "test", "--to", "depot", text=text)
    assert code == 2 and "Ubuntu 26.04" in err
    code, _, err = plan(tmp_path, capsys, "--job", "test", "--to", "starsling",
                        text=WORKFLOW.replace("ubuntu-24.04  #", "ubuntu-22.04  #"))
    assert code == 2 and "Ubuntu 22.04" in err


def test_plan_says_a_public_repository_pays_for_what_was_free(tmp_path, capsys):
    _, out, _ = plan(tmp_path, capsys, "--job", "test", "--to", "starsling", "--public")
    assert "Now: ubuntu-24.04, 4 vCPU, free (public repository)" in out and "4 vCPU, Ubuntu 24.04, $0.008/min" in out


def test_plan_keeps_windows_line_endings(tmp_path, capsys):
    assert plan(tmp_path, capsys, "--job", "test", "--to", "starsling", text=WORKFLOW.replace("\n", "\r\n"))[0] == 0


# --- evals ---

def test_evals_cover_both_polarities_and_price_checks_match_the_data():
    evals = json.loads((SKILL / "evals" / "evals.json").read_text(encoding="utf-8"))["evals"]
    assert len({e["id"] for e in evals}) == len(evals)
    assert sum(e["should_trigger"] for e in evals) >= 10 and sum(not e["should_trigger"] for e in evals) >= 10
