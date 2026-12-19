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
    from test_opt81_faster_runner import _load_verify_report

    evidence = tmp_path / "findings.json"
    evidence.write_text(json.dumps(doc), encoding="utf-8")
    guard = _load_verify_report().check_bmf_runner_minute_filter
    assert guard(report, evidence).ok
    assert not guard(report.replace("Runner-dollar budget for this fix", "Check later", 1),
                     evidence).ok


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

