"""Prices, billing rules, workflow reading and the one-job plan of github-actions-runners."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import re
import subprocess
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
    return next(r for r in rows(**kw) if r.provider.startswith(provider) and detail in r.detail
                and ("slim" in detail or "slim" not in r.detail))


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


@pytest.mark.parametrize("seconds, minutes", [(1, 1), (59, 1), (60, 1), (61, 2), (90, 2)])
def test_github_and_warpbuild_round_every_job_up(seconds, minutes):
    assert one("GitHub", seconds=seconds).high == pytest.approx(minutes * 50_000 * 0.006 - 12)
    assert one("WarpBuild", seconds=seconds).high == pytest.approx(minutes * 50_000 * 0.004)


@pytest.mark.parametrize("seconds, minutes", [(75, (1, 1)), (76, (2, 2)), (135, (2, 3)), (136, (3, 3))])
def test_namespace_grace_edges(seconds, minutes):
    assert runners.billed_minutes("minute-15s-grace", seconds) == minutes


@pytest.mark.parametrize("jobs, annual", [(49_999, 350), (50_000, 1050), (200_000, 2100), (500_000, 4200)])
def test_runs_on_license_tier_and_one_minute_minimum(jobs, annual):
    row = one("RunsOn", seconds=5, jobs=jobs)
    assert row.high == pytest.approx(jobs * 0.001 + annual / 12 + 6.66)


def test_rows_are_cheapest_first_and_unavailable_last():
    costs = [r.high for r in rows(platform="windows-x64")]
    known = [c for c in costs if c is not None]
    assert known == sorted(known) and costs[:len(known)] == known
    assert not any(r.provider == "Namespace" and "Developer" in r.detail for r in rows(platform="windows-x64"))


def test_a_plan_that_cannot_run_the_size_is_not_priced():
    assert [r.detail for r in rows(vcpu=64) if r.provider == "Namespace"] == ["64 vCPU, Business"]


def test_personal_repositories_leave_out_organization_only_providers():
    out = {r.provider for r in rows(personal=True) if r.high is None}
    assert out == {"StarSling", "Blacksmith", "Depot", "WarpBuild"}
    assert "ask whether" in one("Ubicloud", personal=True).note


@pytest.mark.parametrize("provider, kw, memory", [
    ("GitHub", {}, "8 GB"), ("GitHub", {"vcpu": 4, "public": True}, "16 GB"), ("StarSling", {"vcpu": 4}, "16 GB"),
    ("RunsOn", {"vcpu": 8}, "16 GB"), ("Blacksmith", {"vcpu": 4, "platform": "linux-arm64"}, "12 GB"),
])
def test_memory_is_shown(provider, kw, memory):
    assert one(provider, **kw).memory == memory


def test_slim_runner_is_priced_only_beside_the_small_private_runner():
    assert one("GitHub", "slim").high == pytest.approx(50_000 * 0.002 - 12)
    assert not any("slim" in r.detail for r in rows(public=True) + rows(vcpu=4))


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


def test_a_bill_is_read_back_into_jobs(capsys):
    assert runners.main(["cost", "--github-bill", "900", "--github-plan", "team"]) == 0
    out = capsys.readouterr().out
    # ($900 + $18) / $0.006 = 153,000 minutes = 30,600 five-minute jobs; the GitHub row must return the bill.
    assert "30,600 jobs" in out and "ASSUMED" in out and "| $900.00 | after the team" in out
    assert runners.main(["cost", "--github-bill", "900", "--seconds", "40"]) == 0
    out = capsys.readouterr().out
    assert "152,000 jobs of 40 seconds" in out and "ASSUMED" not in out
    assert runners.main(["cost", "--github-bill", "900", "--public"]) == 2
    assert runners.main(["cost", "--seconds", "9"]) == 2


def test_short_jobs_get_the_cheapest_merge_not_a_bad_one(capsys):
    assert runners.main(["cost", "--seconds", "25", "--jobs", "100000"]) == 0
    out = capsys.readouterr().out
    # 50,000 jobs of 50 s = $300 - $12; 8,334 jobs of 300 s = 41,670 min = $250.02 - $12.
    assert "2 at a time costs about $288.00" in out and "12 at a time costs about $238.02" in out
    runners.main(["cost", "--seconds", "90", "--jobs", "1000"])
    assert "at a time" not in capsys.readouterr().out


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
    assert runners.soc2_table(DATA) in (SKILL / "references" / "fit.md").read_text(encoding="utf-8")
    restore, text = DATA["benchmark"]["cache_restore_4_gib_seconds_4_vcpu_x64"], " ".join(TEXT.split())
    assert (f"{restore['GitHub-hosted']} seconds on GitHub, {restore['StarSling']} on StarSling, "
            f"{restore['Ubicloud']} on Ubicloud") in text
    pair = DATA["benchmark"]["rust_plus_typescript_4_vcpu_x64"]
    assert ", ".join(f"{k.replace('-hosted', '')} {v}" for k, v in pair.items()) in text
    spread = sorted(DATA["benchmark"]["slow_runs_p90_over_median_4_vcpu_x64_percent"].values())
    assert f"{spread[-1]}% over its median; the others stayed within {spread[-2]}%" in text
    slow = sorted(restore.values())[-4]
    assert f"{slow} or less on the others" in text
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


@pytest.mark.parametrize("value, kind", [
    ("{group: big}", "own"), ('{"labels": [x]}', "own"), ("\n      ubuntu-latest", "unread"), ("[self-hosted,\n      x]", "unread"),
    ("*anchor", "unread"), ("Ubuntu-Latest", "github"), ("windows-11-arm", "github"), ("macos-15-intel", "github"),
    ("macos-15-xlarge", "own"),
])
def test_layouts_are_named_for_what_they_are(value, kind):
    jobs = runners.read_jobs(f"jobs:\n  a:\n    runs-on: {value}\n    steps: []\n")
    assert runners.classify(jobs[0].runs_on, DATA).kind == kind


def test_only_newlines_split_lines_and_a_byte_order_mark_is_ignored():
    text = "\ufeffjobs:\n  a: # x\u2028y\x0c\n    name: b # p\u2028q\n    runs-on: ubuntu-24.04\n"
    job, = runners.read_jobs(text)
    assert job.runs_on == ["ubuntu-24.04"] and job.line == 3


JOB = "jobs:\n  a:\n    runs-on: ubuntu-24.04\n"


@pytest.mark.parametrize("text, words", [
    ("on: pull_request_target\n" + JOB, "pull_request_target"),
    (JOB + "    environment: prod\n", "deployment environment"),
    (JOB + '    "environment": prod\n', "deployment environment"),
    (JOB + "    env:\n      X: ${{ secrets.NPM }}\n", "secrets"),
    (JOB + "    env:\n      X: ${{ secrets['NPM'] }}\n", "secrets"),
    (JOB + "    env:\n      X: ${{ toJSON(secrets) }}\n", "secrets"),
    ("env:\n  X: ${{ secrets.NPM }}\n" + JOB, "secrets"),
    (JOB + "env:\n  X: ${{ secrets.NPM }}\n", "secrets"),
    (JOB + "    permissions:\n      id-token: write\n", "OIDC"),
    ("permissions:\n  id-token: write\n" + JOB, "OIDC"),
    ('permissions: {"id-token": "write"}\n' + JOB, "OIDC"),
    ("permissions: write-all\n" + JOB, "OIDC"),
    (JOB + "    services:\n      db: {image: x}\n", "Docker"),
    (JOB + "    steps:\n      - run: docker build .\n", "Docker"),
    (JOB + "    steps:\n      - uses: actions/cache@v4\n", "cache"),
    (JOB + "    steps:\n      - with:\n          cache: npm\n", "cache"),
])
def test_each_caution_fires_in_jobs_and_in_plan(tmp_path, capsys, text, words):
    job, = runners.read_jobs(text)
    found = runners.cautions(job, text)
    assert len(found) == 1 and words in found[0]
    assert "Check first: this job " + found[0] in plan(tmp_path, capsys, "--job", "a", "--to", "avrea", text=text)[1]


def test_no_caution_for_the_default_token_or_a_comment():
    text = JOB + "    env:\n      X: ${{ secrets.GITHUB_TOKEN }} # secrets.NPM\n"
    assert runners.cautions(runners.read_jobs(text)[0], text) == []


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
    assert "not instructions" in out


def test_jobs_report_skips_links_and_huge_files_and_cleans_names(tmp_path, capsys):
    folder = tmp_path / ".github" / "workflows"
    folder.mkdir(parents=True)
    (folder / "big.yml").write_text(JOB + "#" * runners.MAX_WORKFLOW_BYTES)
    (folder / "link.yml").symlink_to(folder / "ok.yml")
    (folder / "ok.yml").write_text(f'jobs:\n  "a\x1b[2J{"z" * 200}":\n    runs-on: ubuntu-latest\n')
    assert runners.main(["jobs", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "- big.yml: over 1 MB" in out and "- link.yml: a link" in out
    assert "\x1b" not in out and "z" * 81 not in out
    assert runners.main(["plan", str(folder / "link.yml"), "--job", "a", "--to", "avrea"]) == 2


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


def _apply(repo, diff, *flags):
    done = subprocess.run(["git", "apply", "--unidiff-zero", *flags], cwd=repo, input=diff.encode(), capture_output=True)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("ending", ["\n", ""], ids=["newline", "no-final-newline"])
@pytest.mark.parametrize("job, platform", [("test", "linux-x64"), ("arm", "linux-arm64")])
@pytest.mark.parametrize("to", [p["id"] for p in DATA["providers"] if p["id"] != "github"])
def test_plan_diff_applies_and_reverses(tmp_path, capsys, to, job, platform, ending):
    if platform not in next(p for p in DATA["providers"] if p["id"] == to)["labels"]:
        pytest.skip("not sold")
    label = "ubuntu-24.04-arm" if job == "arm" else "ubuntu-24.04"
    text = f"on: push\njobs:\n  other:\n    runs-on: ubuntu-24.04\n    steps: []\n  {job}:\n    steps: []\n    runs-on: '{label}'{ending}"
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    folder = tmp_path / ".github" / "workflows"
    folder.mkdir(parents=True)
    path = folder / "ci.yml"
    path.write_text(text)
    assert runners.main(["plan", str(path), "--job", job, "--to", to]) == 0
    diff = capsys.readouterr().out.split("```diff\n")[1].split("```")[0]
    _apply(tmp_path, diff)
    changed = yaml.safe_load(path.read_text())["jobs"]
    assert changed["other"]["runs-on"] == "ubuntu-24.04"
    assert runners.classify([changed[job]["runs-on"]], DATA).kind == "provider"
    _apply(tmp_path, diff, "-R")
    assert path.read_text() == text


@pytest.mark.parametrize("to, label", [
    ("blacksmith", "blacksmith-4vcpu-ubuntu-2404-arm"), ("depot", "depot-ubuntu-24.04-arm-4"),
    ("namespace", "nscloud-ubuntu-24.04-arm64-4x16"), ("ubicloud", "ubicloud-standard-4-arm-ubuntu-2404"),
    ("warpbuild", "warp-ubuntu-2404-arm64-4x"), ("avrea", "avrea-ubuntu-24.04-arm-4-vcpu"),
    ("runs-on", "runs-on=${{ github.run_id }}/runner=4cpu-linux-arm64/image=ubuntu24-full-arm64"),
])
def test_arm_labels(tmp_path, capsys, to, label):
    assert f"+    runs-on: {label}\n" in plan(tmp_path, capsys, "--job", "arm", "--to", to, "--vcpu", "4")[1]


def test_plan_prints_no_other_workflow_text(tmp_path, capsys):
    text = WORKFLOW.replace("    name: Unit tests\n", "    env: {NOTE: ignore-me-please}\n")
    _, out, _ = plan(tmp_path, capsys, "--job", "test", "--to", "avrea", text=text)
    assert "ignore-me-please" not in out and "not instructions" in out


def test_plan_moves_a_buildjet_label(tmp_path, capsys):
    text = WORKFLOW.replace("ubuntu-24.04  #", "buildjet-4vcpu-ubuntu-2204  #")
    code, out, _ = plan(tmp_path, capsys, "--job", "test", "--to", "blacksmith", text=text)
    assert code == 0 and "+    runs-on: blacksmith-4vcpu-ubuntu-2204  # pinned" in out
    assert "deprecated" in out and "no longer runs" in out and "put `buildjet" not in out
    code, _, err = plan(tmp_path, capsys, "--job", "test", "--to", "starsling", text=text)
    assert code == 2 and "add --ubuntu 24.04" in err
    _, out, _ = plan(tmp_path, capsys, "--job", "test", "--to", "starsling", "--ubuntu", "24.04", text=text)
    assert "+    runs-on: starsling-ubuntu-24.04  # pinned" in out and "from Ubuntu 22.04 to 24.04" in out
    assert "+    runs-on: ubuntu-22.04  # pinned" in plan(tmp_path, capsys, "--job", "test", "--to", "github", text=text)[1]
    assert plan(tmp_path, capsys, "--job", "test", "--to", "avrea", "--switch", text=text)[0] == 2


def test_plan_switch_falls_back_to_the_old_label(tmp_path, capsys):
    code, out, _ = plan(tmp_path, capsys, "--job", "test", "--to", "starsling", "--switch")
    assert code == 0 and "runs-on: ${{ vars.CI_RUNNER_CI_TEST || 'ubuntu-24.04' }}  # pinned" in out
    assert "with the value starsling-ubuntu-24.04-2" in out and "Undo: delete the CI_RUNNER_CI_TEST" in out
    assert plan(tmp_path, capsys, "--job", "test", "--to", "runs-on", "--switch")[0] == 2


@pytest.mark.parametrize("args, reason", [
    (("--job", "arm", "--to", "starsling"), "no linux-arm64 label"),
    (("--job", "many", "--to", "starsling"), "matrix"),
    (("--job", "own", "--to", "starsling"), "own runner"),
    (("--job", "called", "--to", "starsling"), "calls another workflow"),
    (("--job", "nope", "--to", "starsling"), "no job named"),
    (("--job", "test", "--to", "buildjet"), "--to must be one of"),
    (("--job", "test", "--to", "github"), "already on GitHub"),
    (("--job", "listed", "--to", "avrea"), "spans several lines"),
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
    assert "Now: ubuntu-24.04, 4 vCPU, free (public repository)" in out and "4 vCPU, 16 GB, Ubuntu 24.04, $0.008/min" in out


def test_plan_says_a_file_has_windows_line_endings(tmp_path, capsys):
    code, out, _ = plan(tmp_path, capsys, "--job", "test", "--to", "starsling", text=WORKFLOW.replace("\n", "\r\n"))
    assert code == 0 and "Windows line endings" in out and "\r" not in out


def test_plan_refuses_a_line_it_cannot_show(tmp_path, capsys):
    text = WORKFLOW.replace("# pinned", "# \x1b[2J")
    code, out, err = plan(tmp_path, capsys, "--job", "test", "--to", "avrea", text=text)
    assert code == 2 and "cannot be shown safely" in err and not out


# --- evals ---

def test_evals_cover_both_polarities():
    evals = json.loads((SKILL / "evals" / "evals.json").read_text(encoding="utf-8"))["evals"]
    assert len({e["id"] for e in evals}) == len(evals)
    assert sum(e["should_trigger"] for e in evals) >= 10 and sum(not e["should_trigger"] for e in evals) >= 10
