"""Runner cost quotes use published SKUs, visibility, and whole job minutes."""

from decimal import Decimal
import importlib
from pathlib import Path

import pytest


@pytest.mark.parametrize(("label", "visibility", "seconds", "expected"), [
    ("ubuntu-latest", "private", 61, ("actions_linux", "0.006", 2, "0.012")),
    ("ubuntu-24.04-8core", "private", 61, ("linux_8_core", "0.022", 2, "0.044")),
    ("ubuntu-latest", "public", 61, ("actions_linux", "0", 2, "0")),
    ("ubuntu-24.04-8core", "public", 61, ("linux_8_core", "0.022", 2, "0.044")),
    ("ubuntu-24.04-arm-8core", "internal", 59, ("linux_8_core_arm", "0.014", 1, "0.014")),
    ("macos-14-xlarge", "public", 120, ("macos_xl", "0.102", 2, "0.204")),
])
def test_quote_uses_the_billing_sku_and_rounds_each_job(label, visibility, seconds, expected):
    quote = _quote(label, visibility, seconds, github_hosted=True)
    assert quote is not None, "expected a priced GitHub-hosted job"
    sku, rate, minutes, cost = expected
    assert (quote.sku, quote.usd_per_minute, quote.billed_minutes, quote.usd) == (
        sku, Decimal(rate), minutes, Decimal(cost))


@pytest.mark.parametrize(("label", "visibility", "seconds", "github_hosted"), [
    ("ubuntu-latest", "", 60, True),
    ("ubuntu-latest", "private", 60, False),
    ("self-hosted ubuntu-latest", "private", 60, True),
    ("linux-custom-8", "private", 60, True),
    ("ubuntu-24.04-6core", "private", 60, True),
    ("ubuntu-latest", "private", float("nan"), True),
    ("ubuntu-latest", "private", -1, True),
])
def test_unproved_price_is_unavailable(label, visibility, seconds, github_hosted):
    assert _quote(label, visibility, seconds, github_hosted=github_hosted) is None


def _quote(label, visibility, seconds, *, github_hosted):
    # The pre-feature outcome on main is always unavailable.
    spec = importlib.util.find_spec("runner_pricing")
    if spec is None:
        return None
    module = importlib.import_module(spec.name)
    return module.quote_job(label, visibility, seconds, github_hosted=github_hosted)


def _priced_report_fixture():
    from test_bmf_opt_in import _budget_doc, _budget_finding
    from test_opt81_faster_runner import _a1, _alt_runs

    candidates = []
    for fid, label, after in (
        ("within", "ubuntu-24.04-4core", 300),
        ("over", "ubuntu-24.04-8core", 240),
        ("unknown", "starsling-ubuntu-24.04-8", 240),
    ):
        runs = _alt_runs(slow=(480,) * 9, fast=(after,) * 8, fast_label=label)
        findings, *_ = _a1(runs)
        row, = findings
        row["id"] = fid
        row["workflow_file"] = f".github/workflows/{fid}.yml"
        row["faster_runner"]["workflow_file"] = row["workflow_file"]
        for sample in row["faster_runner"]["rows"]:
            sample["github_hosted"] = not sample["label"].startswith("starsling-")
        candidates.append(row)
    extra = _budget_finding("existing", wall_s=120, monthly_cost=30)
    doc = _budget_doc([*candidates, extra])
    doc.update(repo_visibility="private", runner_pricing_version=1)
    doc["runner_minute_spine"]["rows"] = [{
        "workflow_file": ".github/workflows/ci.yml",
        "job_name": "existing",
        "runner_label": "ubuntu-latest",
        "github_hosted": True,
        "sampled_workflow_run_count": 20,
        "completed_billable_equiv_min_per_month": 1000,
    }]
    doc["per_workflow_monthly_volume"] = {
        finding["workflow_file"]: 10 for finding in candidates
    }
    return doc


def test_priced_runner_move_shares_the_report_budget(tmp_path):
    import json

    import blocking_path as bp
    from test_opt81_faster_runner import _load_verify_report

    doc = _priced_report_fixture()
    evidence = tmp_path / "findings.json"
    evidence.write_text(json.dumps(doc), encoding="utf-8")
    report = bp.render(doc)
    assert "Runner-dollar budget" in report
    admissions = report.split("Runner-dollar budget admissions", 1)[1].split("\n## ", 1)[0]
    assert "`within`" in admissions and "`existing`" in admissions
    assert "`over`" not in admissions and "`unknown`" not in admissions
    assert "$0.30" in report
    verifier = _load_verify_report()
    guard = verifier.check_bmf_runner_minute_filter
    assert guard(report, evidence).ok
    assert verifier.check_no_rate_derived_dollars(report, evidence).ok
    comparison = verifier.check_opt81_runner_comparison_rederived
    assert comparison(report, evidence).ok
    assert not comparison(report.replace("within 4 billed minutes", "within 5 billed minutes", 1),
                          evidence).ok
    assert not verifier.check_no_rate_derived_dollars(
        report + "\nThe old runner-minute spine saves $1.00.\n", evidence).ok
    assert "Published GitHub rates: $0.006/billed min before and $0.012/billed min after" in report
    assert "the new runner must finish within 4 billed minutes" in report
    forged = report.replace("used=0.3 limit=0.3", "used=0.31 limit=0.3", 1)
    assert forged != report and not guard(forged, evidence).ok


def test_every_priced_report_handoff_states_the_cost_rule(tmp_path):
    import json
    import re

    import blocking_path as bp

    doc = _priced_report_fixture()
    job = {"check": "existing", "job": "existing", "p50_s": 300.0,
           "workflow_file": ".github/workflows/ci.yml"}
    doc["pr_critical_path"] = {
        "sampled_pr_count": 10, "sample_target": 10, "sample_complete": True,
        "critical_path_check": "existing", "critical_path_s": 300.0,
        "check_present_n_pr": 10, "poles": [job],
        "checks": [{**job, "name": "existing", "present_on": 10}],
        "populations": [[0.1, [["existing", 300.0]]] for _ in range(10)],
    }
    report = bp.render(doc)
    prompts = re.findall(
        r"^#### 🤖 Prompt for your coding agent[^\n]*\n\s*```text\n(.*?)\n```",
        report, flags=re.MULTILINE | re.DOTALL)
    assert prompts
    for prompt in prompts:
        assert "Runner-dollar budget" in prompt
        assert "before and after" in prompt
        assert "ask the owner" in prompt
        # A prompt is pasted into a coding agent on its own, without the report
        # header, so it must state the budget itself.
        assert ("The shared budget is 5% of measured monthly compute: $0.30 per month, "
                "$0.30 of it used by the admitted findings.") in prompt
    from test_opt81_faster_runner import _load_verify_report

    evidence = tmp_path / "findings.json"
    evidence.write_text(json.dumps(doc), encoding="utf-8")
    guard = _load_verify_report().check_bmf_runner_minute_filter
    assert guard(report, evidence).ok
    assert not guard(report.replace("Runner-dollar budget for this fix", "Check later", 1),
                     evidence).ok
    assert not guard(report.replace("$0.30 per month, ", "$3.00 per month, ", 1), evidence).ok


def test_a_prompt_states_the_budget_without_a_priced_basis():
    import re

    import blocking_path as bp
    from test_bmf_opt_in import _budget_doc, _budget_finding

    doc = _budget_doc([_budget_finding("existing", wall_s=120, monthly_cost=30)])
    doc.update(runner_pricing_version=1)
    job = {"check": "existing", "job": "existing", "p50_s": 300.0,
           "workflow_file": ".github/workflows/ci.yml"}
    doc["pr_critical_path"] = {
        "sampled_pr_count": 10, "sample_target": 10, "sample_complete": True,
        "critical_path_check": "existing", "critical_path_s": 300.0,
        "check_present_n_pr": 10, "poles": [job],
        "checks": [{**job, "name": "existing", "present_on": 10}],
        "populations": [[0.1, [["existing", 300.0]]] for _ in range(10)],
    }
    pattern = r"^#### 🤖 Prompt for your coding agent[^\n]*\n\s*```text\n(.*?)\n```"
    minutes = re.findall(pattern, bp.render(doc), flags=re.MULTILINE | re.DOTALL)
    assert minutes and all(
        "The shared budget is 5% of measured monthly runner minutes: +50 runner-min/mo, "
        "+30 of it used by the admitted findings." in prompt for prompt in minutes)
    shown = re.findall(pattern, bp.render(doc, bmf=True), flags=re.MULTILINE | re.DOTALL)
    assert shown and all("The shared budget is 5% of measured monthly runner cost." in prompt
                         for prompt in shown)


def test_after_push_cost_flags_a_runner_move_over_budget():
    from before_after import compare_push_cohorts
    from test_before_after_engine import _cohort, _job

    before, after = [], []
    for index in range(2):
        old = _cohort("base", f"b{index}", 48, position=index + 1,
                      jobs=[_job("test", 0, 48, tests=["a", "b"], github_hosted=True)])
        new = _cohort("fix", f"a{index}", 24, position=index + 1,
                      jobs=[_job("test", 0, 24, tests=["a", "b"],
                                 runner_label="ubuntu-24.04-8core", github_hosted=True)])
        before.append({**old, "repo_visibility": "private"})
        after.append({**new, "repo_visibility": "private"})
    result = compare_push_cohorts(before, after, changed_files=[".github/workflows/ci.yml"])
    assert "runner_dollar_cost" in result, "after-push verification must report priced cost"
    cost = result["runner_dollar_cost"]
    assert cost["before_usd_per_run"] == 0.006
    assert cost["after_usd_per_run"] == 0.022
    assert cost["over_budget"] is True


@pytest.mark.parametrize("hosted", [True, False])
def test_pipeline_budgets_only_observed_hosted_compute(tmp_path, monkeypatch, hosted):
    import json
    import shutil

    from test_e2e_fixture_set import FIXTURE_ROOT, FixtureClient, run_fixture

    fixture = tmp_path / "price-replay"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    recorded = fixture / "responses.json"
    data = json.loads(recorded.read_text(encoding="utf-8"))
    if hosted:
        for jobs in data["jobs"].values():
            for job in jobs:
                job["runner_group_name"] = "GitHub Actions"
    recorded.write_text(json.dumps(data), encoding="utf-8")
    original_json = FixtureClient._json

    def repo_visibility(client, endpoint, allow_missing=False):
        answer = original_json(client, endpoint, allow_missing=allow_missing)
        if endpoint == f"repos/{data['repo']}":
            answer["visibility"] = "private"
        return answer

    monkeypatch.setattr(FixtureClient, "_json", repo_visibility)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert doc["runner_pricing_version"] == 1
    assert ("<!-- ci-speedup:dollar-budget " in report) is hosted
    assert [check for check in checks if not check.ok and not check.skipped] == []
    import subprocess
    import sys

    output = scratch / fixture.name
    verifier = Path(__file__).with_name("verify_report.py")
    isolated = subprocess.run(
        [sys.executable, "-I", str(verifier), "--report", str(output / "report.md"),
         "--findings", str(output / "findings.json")],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert isolated.returncode == 0, isolated.stdout + isolated.stderr


def _opt21_doc(downstream_label):
    finding = {
        "id": "edge", "pattern": "OPT21", "workflow_file": ".github/workflows/ci.yml",
        "affected_jobs": ["test"], "wall_clock_p50_s": 60.0,
        "opt21_edge_sizing": {"extra_runner_min_per_run": 2.0,
                              "dependency_sampled_runs": 20,
                              "downstream_jobs": ["deploy", "test"]},
    }
    rows = [
        {"workflow_file": ".github/workflows/ci.yml", "job_name": "test",
         "runner_label": "ubuntu-latest", "github_hosted": True},
        {"workflow_file": ".github/workflows/ci.yml", "job_name": "deploy",
         "runner_label": downstream_label, "github_hosted": True},
    ]
    doc = {"repo_visibility": "private", "runner_pricing_version": 1,
           "runner_minute_spine": {"rows": rows}}
    return finding, doc


def test_opt21_downstream_minutes_are_priced_across_every_downstream_job():
    """An OPT21 edge's extra minutes cover the dependent and every job after it,
    so one cheap dependent's rate must not price a costlier downstream job."""
    from runner_pricing import quote_other_added_minutes

    finding, doc = _opt21_doc("macos-latest")
    assert quote_other_added_minutes(finding, doc, 40.0) is None
    finding, doc = _opt21_doc("ubuntu-latest")
    assert quote_other_added_minutes(finding, doc, 40.0) == Decimal("0.240")
    del finding["opt21_edge_sizing"]["downstream_jobs"]
    assert quote_other_added_minutes(finding, doc, 40.0) is None


def test_opt21_edge_stamp_names_its_downstream_jobs():
    import collect_runs as cr

    finding = {"pattern": "OPT21", "workflow_file": ".github/workflows/ci.yml",
               "affected_jobs": ["test"], "opt21_needs": ["lint"], "evidence": ""}
    graph = {
        "lint": {"name": "lint", "needs": []},
        "test": {"name": "test", "needs": ["lint"]},
        "ship": {"name": "deploy", "needs": ["test"]},
        "build": {"name": "build", "needs": []},
    }
    crit = {"job_p50": {"lint": 100.0, "test": 400.0, "deploy": 50.0, "build": 400.0}}
    cr._cite_chain_in_opt21_evidence(
        [finding], None, {".github/workflows/ci.yml": graph},
        {".github/workflows/ci.yml": crit},
        {".github/workflows/ci.yml": [[{"name": "lint", "conclusion": "failure"}]]})
    assert finding["opt21_edge_sizing"]["downstream_jobs"] == ["deploy", "test"]


# --------------------------------------------------------------------------- #
# Mutation-killing pins: each test below goes red under a named mutant of the
# pricing, budget or after-push code that the acceptance fixtures above let live.
# --------------------------------------------------------------------------- #

# GitHub's published per-minute rates (docs.github.com/en/billing/reference/
# actions-runner-pricing, read 2026-12-19). A rate edit must change this pin too.
_PUBLISHED_RATES = {
    "actions_linux": "0.006", "actions_linux_arm": "0.005", "actions_linux_slim": "0.002",
    "actions_macos": "0.062", "actions_windows": "0.010", "actions_windows_arm": "0.010",
    "linux_2_core_advanced": "0.006", "linux_4_core": "0.012", "linux_8_core": "0.022",
    "linux_16_core": "0.042", "linux_32_core": "0.082", "linux_64_core": "0.162",
    "linux_96_core": "0.252", "windows_4_core": "0.022", "windows_8_core": "0.042",
    "windows_16_core": "0.082", "windows_32_core": "0.162", "windows_64_core": "0.322",
    "windows_96_core": "0.552", "macos_l": "0.077", "linux_2_core_arm": "0.005",
    "linux_4_core_arm": "0.008", "linux_8_core_arm": "0.014", "linux_16_core_arm": "0.026",
    "linux_32_core_arm": "0.050", "linux_64_core_arm": "0.098", "windows_2_core_arm": "0.008",
    "windows_4_core_arm": "0.014", "windows_8_core_arm": "0.026", "windows_16_core_arm": "0.050",
    "windows_32_core_arm": "0.098", "windows_64_core_arm": "0.194", "macos_xl": "0.102",
}


def test_rate_table_matches_the_published_page():
    from runner_pricing import rate_table

    assert rate_table() == {sku: Decimal(rate) for sku, rate in _PUBLISHED_RATES.items()}


@pytest.mark.parametrize(("label", "sku"), [
    ("ubuntu-slim", "actions_linux_slim"),
    ("ubuntu-24.04-arm", "actions_linux_arm"),
    ("windows-latest", "actions_windows"),
    ("windows-11-arm", "actions_windows_arm"),
    ("macos-latest", "actions_macos"),
    ("macos-13", "actions_macos"),
    ("ubuntu-latest-2-cores", "linux_2_core_advanced"),
    ("ubuntu-24.04-arm-2-cores", "linux_2_core_arm"),
    ("windows-latest-8-cores", "windows_8_core"),
    ("windows-11-arm-16-cores", "windows_16_core_arm"),
    ("macos-14-large", "macos_l"),
])
def test_every_label_family_maps_to_its_billing_sku(label, sku):
    quote = _quote(label, "private", 60, github_hosted=True)
    assert quote is not None and quote.sku == sku
    assert quote.usd_per_minute == Decimal(_PUBLISHED_RATES[sku])


@pytest.mark.parametrize(("job", "hosted"), [
    ({"runner_group_name": "GitHub Actions", "labels": ["ubuntu-latest"]}, True),
    ({"runner_group_name": "GitHub Actions", "labels": ["self-hosted", "ubuntu-latest"]}, False),
    ({"runner_group_name": "Default", "labels": ["ubuntu-latest"]}, False),
    ({"labels": ["ubuntu-latest"]}, False),
])
def test_hosted_job_needs_the_platform_group_and_no_self_hosted_label(job, hosted):
    from runner_pricing import hosted_job

    assert hosted_job(job) is hosted


def _move(before_s, after_s, *, after_label="ubuntu-24.04-4core", wall_s=120.0):
    rows = ([{"label": "ubuntu-latest", "duration_s": s, "github_hosted": True}
             for s in before_s]
            + [{"label": after_label, "duration_s": s, "github_hosted": True}
               for s in after_s])
    return {
        "id": "move", "pattern": "OPT81", "workflow_file": ".github/workflows/move.yml",
        "wall_clock_p50_s": wall_s,
        "faster_runner": {"kind": "opt81_measured", "slow": {"label": "ubuntu-latest"},
                          "fast": {"label": after_label}, "rows": rows},
    }


def test_an_even_sample_prices_the_lower_middle_before_and_the_upper_middle_after():
    from runner_pricing import quote_runner_move

    doc = {"repo_visibility": "private",
           "per_workflow_monthly_volume": {".github/workflows/move.yml": 10}}
    quote = quote_runner_move(_move((240, 300, 360, 420), (120, 180, 240, 300)), doc)
    assert (quote.before.billed_minutes, quote.after.billed_minutes) == (5, 4)
    assert quote.comparison_samples == 4


def _dollar_budget_doc(findings, *, extra_rows=()):
    return {
        "repo": "demo/repo", "scanned_at": "2026-11-21T00:00:00Z",
        "repo_visibility": "private", "runner_pricing_version": 1,
        "per_workflow_monthly_volume": {".github/workflows/move.yml": 10},
        "runner_minute_spine": {
            "totals": {"completed_billable_equiv_min_per_month": 1000.0},
            "rows": [{"workflow_file": ".github/workflows/ci.yml", "job_name": "existing",
                      "runner_label": "ubuntu-latest", "github_hosted": True,
                      "sampled_workflow_run_count": 20,
                      "completed_billable_equiv_min_per_month": 1000},
                     *extra_rows],
        },
        "findings": findings,
    }


def test_a_cheaper_runner_move_does_not_fund_other_added_cost():
    import blocking_path as bp
    from test_bmf_opt_in import _budget_finding

    cheaper = _move((480,) * 5, (180,) * 5)  # 8 x $0.006 before, 3 x $0.012 after
    # 60 runner-min/mo at $0.006 is $0.36, over the $0.30 allowance on its own.
    costly = _budget_finding("existing", wall_s=120, monthly_cost=60)
    admitted, used, limit, _total = bp._minute_budget_admissions(
        _dollar_budget_doc([cheaper, costly]), 5.0)
    assert [row["finding"]["id"] for row in admitted] == ["move"]
    assert admitted[0]["cost"] == pytest.approx(-0.12)
    assert (used, limit) == (0.0, pytest.approx(0.30))


def test_an_added_minute_finding_on_an_unpriced_runner_stays_held_in_dollars():
    import blocking_path as bp
    from test_bmf_opt_in import _budget_finding

    # 0.1 runner-min/mo would fit under the $0.30 allowance if read as dollars.
    unpriced = _budget_finding("selfhosted", wall_s=120, monthly_cost=0.1)
    row = {"workflow_file": ".github/workflows/ci.yml", "job_name": "selfhosted",
           "runner_label": "linux-custom-8", "sampled_workflow_run_count": 20,
           "completed_billable_equiv_min_per_month": 50}
    admitted, *_ = bp._minute_budget_admissions(
        _dollar_budget_doc([unpriced], extra_rows=[row]), 5.0)
    assert admitted == []


def test_verifier_rejects_a_minute_budget_marker_over_a_priced_basis(tmp_path):
    import json

    import blocking_path as bp
    from test_opt81_faster_runner import _load_verify_report

    doc = _priced_report_fixture()
    evidence = tmp_path / "findings.json"
    evidence.write_text(json.dumps(doc), encoding="utf-8")
    report = bp.render(doc)
    forged = report.replace("<!-- ci-speedup:dollar-budget ", "<!-- ci-speedup:minute-budget ", 1)
    assert forged != report
    check = _load_verify_report().check_bmf_runner_minute_filter(forged, evidence)
    assert not check.ok and "currency" in check.detail


def _push_cost(before_jobs, after_jobs, **kwargs):
    from before_after import compare_push_cohorts
    from test_before_after_engine import _cohort

    before = [{**_cohort("base", f"b{i}", 48, position=i + 1, jobs=before_jobs),
               "repo_visibility": "private"} for i in range(2)]
    after = [{**_cohort("fix", f"a{i}", 24, position=i + 1, jobs=after_jobs),
              "repo_visibility": "private"} for i in range(2)]
    return compare_push_cohorts(before, after, changed_files=[".github/workflows/ci.yml"],
                                **kwargs)["runner_dollar_cost"]


def test_after_push_cost_applies_the_budget_it_is_given():
    from test_before_after_engine import _job

    old = [_job("test", 0, 48, github_hosted=True)]
    new = [_job("test", 0, 24, runner_label="ubuntu-24.04-8core", github_hosted=True)]
    assert _push_cost(old, new)["over_budget"] is True
    generous = _push_cost(old, new, runner_cost_budget_pct=400.0)
    assert generous["allowed_increase_usd_per_run"] == pytest.approx(0.024)
    assert generous["over_budget"] is False


def test_after_push_cost_is_unavailable_for_unpriced_or_different_jobs():
    from test_before_after_engine import _job

    old = [_job("test", 0, 48, github_hosted=True)]
    unpriced = _push_cost(old, [_job("test", 0, 24, runner_label="linux-custom-8",
                                     github_hosted=True)])
    assert unpriced["available"] is False and "rate" in unpriced["reason"]
    renamed = _push_cost(old, [_job("tests", 0, 24, github_hosted=True)])
    assert renamed["available"] is False and "differ" in renamed["reason"]


def test_cli_passes_the_runner_budget_to_after_push_verification(tmp_path, monkeypatch):
    import json

    from test_before_after_trigger import SCRIPTS

    spec = importlib.util.spec_from_file_location("ci_speedup_run_cost", SCRIPTS / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    baseline = tmp_path / "findings.json"
    baseline.write_text(json.dumps({"verification_baseline": []}))
    observed = {}

    def fake_advance(client, **kwargs):
        observed.update(kwargs)
        return {"status": "complete", "verdict": {}}

    monkeypatch.setattr(module, "advance_verification", fake_advance)
    monkeypatch.setattr(module, "GhVerificationClient", object)
    assert module.main(["--root", str(tmp_path), "--out", str(baseline), "--repo", "o/r",
                        "--verify-branch", "fix", "--minute-budget", "7.5"]) == 0
    assert observed["runner_cost_budget_pct"] == 7.5
