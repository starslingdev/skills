"""Personal-fork Actions exposure is collected and verified against fork evidence."""

from __future__ import annotations

import json
import shutil

import pytest

import test_e2e_fixture_set as fixtures


_WORKFLOW = ".github/workflows/nightly.yml"
_SCHEDULE_MATRIX = """on:
  schedule:
    - cron: '0 3 * * *'
jobs:
  tests:
    strategy:
      matrix:
        os: [macos-14, ubuntu-latest]
    runs-on: ${{ matrix.os }}
    timeout-minutes: 10
    steps:
      - run: make test
"""


def _audit(tmp_path, monkeypatch, *, fork=True, owner="User", permissions=True,
           workflow=_SCHEDULE_MATRIX, history=False, visibility="private",
           active=True, branches=(), extra_workflow=None):
    root = tmp_path / "fork"
    shutil.copytree(fixtures.FIXTURE_ROOT / "serial-chain", root)
    (root / "workflows/nightly.yml").write_text(workflow, encoding="utf-8")
    responses = root / "responses.json"
    recorded = json.loads(responses.read_text(encoding="utf-8"))
    started, completed = "2026-01-29T03:00:00Z", "2026-01-29T03:02:00Z"
    run = {"id": 2001, "head_sha": "fake", "run_attempt": 1, "event": "schedule",
           "head_branch": "main", "status": "completed", "conclusion": "success",
           "created_at": started, "run_started_at": started, "updated_at": completed}
    job = {"id": 20010, "run_id": 2001, "name": "tests (macos-14)", "status": "completed",
           "conclusion": "success", "labels": ["macos-14"],
           "runner_group_name": "GitHub Actions", "started_at": started,
           "completed_at": completed}
    recorded["workflows"].append({"id": 202, "path": _WORKFLOW, "runs": [run] if history else []})
    if history:
        recorded["jobs"]["2001"] = [job]
    if extra_workflow is not None:
        (root / "workflows/second.yml").write_text(extra_workflow, encoding="utf-8")
        recorded["workflows"].append(
            {"id": 203, "path": ".github/workflows/second.yml", "runs": []})
    responses.write_text(json.dumps(recorded), encoding="utf-8")
    permissions_reads = []

    class Client(fixtures.FixtureClient):
        def _json(self, endpoint, allow_missing=False):
            repo = self.recorded["repo"]
            if endpoint == f"repos/{repo}":
                return {"default_branch": "main", "fork": fork, "visibility": visibility,
                        "owner": {"type": owner}}
            if endpoint == f"repos/{repo}/actions/permissions":
                permissions_reads.append(endpoint)
                return {"enabled": permissions} if permissions is not None else None
            if endpoint == f"repos/{repo}/branches?per_page=100":
                return [{"name": name} for name in branches]
            response = super()._json(endpoint, allow_missing)
            if endpoint.startswith(f"repos/{repo}/actions/workflows?"):
                for row in response["workflows"]:
                    row["state"] = "active" if active or row["path"] != _WORKFLOW else "disabled_manually"
            return response

    monkeypatch.setattr(fixtures, "FixtureClient", Client)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    findings, report, checks = fixtures.run_fixture(root, monkeypatch, scratch)
    failed = [(c.name, c.detail) for c in checks if not c.skipped and not c.ok]
    assert failed == []
    return ([f for f in findings["findings"] if f["pattern"] == "OPT126"],
            report, permissions_reads, scratch / root.name / "findings.json")


def test_enabled_personal_fork_reports_the_scheduled_matrix_without_claiming_savings(
        tmp_path, monkeypatch):
    findings, report, calls, findings_path = _audit(tmp_path, monkeypatch)
    assert len(findings) == 1
    assert len(calls) == 1
    [finding] = findings
    assert not finding.get("runner_min_saving")
    assert not finding.get("wall_clock_p50_s")
    assert "600 runner minutes" in report and "modeled" in report.lower()
    assert "$20.40" in report
    prompt = next(block for block in report.split("```") if "Pattern: OPT126" in block)
    assert "Dependabot" in prompt and "disabling Actions" in prompt
    assert "No reduction in runner minutes" in prompt and "cloud-bill cut" not in prompt
    altered = report.replace("$20.40", "$20.41")
    assert not fixtures.vr.check_no_rate_derived_dollars(altered, findings_path).ok


@pytest.mark.parametrize("overrides,probes", [
    ({"fork": False}, 0), ({"owner": "Organization"}, 0), ({"permissions": False}, 1),
    ({"permissions": None}, 1), ({"active": False}, 1),
], ids=["not-a-fork", "organization", "disabled-actions", "unknown-actions", "disabled-workflow"])
def test_nonqualifying_forks_are_not_flagged(tmp_path, monkeypatch, overrides, probes):
    findings, report, calls, _ = _audit(tmp_path, monkeypatch, **overrides)
    assert findings == [] and "OPT126" not in report
    assert len(calls) == probes


@pytest.mark.parametrize("visibility,price", [("private", "$0.12"), ("public", "$0.00")])
def test_history_uses_fork_jobs_and_existing_rates(tmp_path, monkeypatch, visibility, price):
    findings, report, _, _ = _audit(tmp_path, monkeypatch, history=True, visibility=visibility)
    assert len(findings) == 1
    assert "2 runner minutes" in report
    assert price in report
    assert "modeled maximum" not in report
    assert not findings[0].get("runner_min_saving")


def test_unbounded_schedule_declares_why_it_withholds(tmp_path, monkeypatch):
    workflow = _SCHEDULE_MATRIX.replace("0 3 * * *", "0 3 * * 1")
    findings, report, _, _ = _audit(tmp_path, monkeypatch, workflow=workflow)
    assert len(findings) == 1
    assert "schedule could not be bounded" in report
    assert "modeled maximum" not in report


@pytest.mark.parametrize("workflow,branches,present", [
    ("on: {push: {branches: [release]}}\n"
     "jobs: {check: {runs-on: ubuntu-latest, steps: [{run: make test}]}}",
     ("main",), True),
    ("on: {push: {branches: [release]}}\n"
     "jobs: {check: {runs-on: ubuntu-latest, steps: [{run: make test}]}}",
     ("main", "release"), False),
    ("on: {push: {branches: [release]}}\n"
     "jobs: {check: {runs-on: ubuntu-latest, steps: [{run: make test}]}}",
     (), False),
    ("on: [workflow_dispatch]\n"
     "jobs: {publish: {runs-on: ubuntu-latest, environment: production, steps: [{run: make ship}]}}",
     ("main",), True),
    ("on: [workflow_dispatch]\n"
     "jobs: {publish: {runs-on: ubuntu-latest, steps: [{run: make test}]}}",
     ("main",), False),
    ("on: [workflow_dispatch]\n"
     "jobs: {check: {runs-on: windows-latest, steps: [{run: make test}]}}",
     ("main",), True),
], ids=["absent-push-branch", "existing-push-branch", "unknown-branches",
        "protected-publish", "harmless-name", "windows-runner"])
def test_qualifying_configurations_require_positive_signals(
        tmp_path, monkeypatch, workflow, branches, present):
    findings, report, _, _ = _audit(tmp_path, monkeypatch, workflow=workflow, branches=branches)
    assert bool(findings) is present
    assert ("OPT126" in report) is present


@pytest.mark.parametrize("workflow,signal", [
    ("on: [workflow_dispatch]\njobs:\n  check:\n    runs-on: windows-latest\n"
     "    strategy: {matrix: {os: [a, b], exclude: [{os: a}]}}\n"
     "    steps: [{run: make test}]",
     "macOS, Windows, or larger-runner jobs"),
    ("on: {push: {branches: [main, 'release/**', maintenance]}}\n"
     "jobs: {check: {runs-on: ubuntu-latest, steps: [{run: make test}]}}",
     "push filters for branches absent from the fork"),
], ids=["fixed-runner-with-complex-matrix", "mixed-literal-and-glob-filters"])
def test_literal_risks_do_not_depend_on_modeling_the_entire_configuration(
        tmp_path, monkeypatch, workflow, signal):
    findings, _, _, _ = _audit(tmp_path, monkeypatch, workflow=workflow, branches=("main",))
    assert len(findings) == 1
    assert signal in findings[0]["personal_fork_actions"]["signals"]
    assert findings[0]["runner_min_saving"] is None


def test_each_fork_exposure_names_its_workflow(tmp_path, monkeypatch):
    findings, report, _, _ = _audit(
        tmp_path, monkeypatch, extra_workflow=_SCHEDULE_MATRIX.replace("10", "5"))
    assert len(findings) == 2
    rows = [line for line in report.splitlines() if line.startswith("**Fork compute exposure:**")]
    assert len(rows) == 2
    assert any("600 runner minutes" in line and _WORKFLOW in line for line in rows)
    assert any("300 runner minutes" in line and ".github/workflows/second.yml" in line for line in rows)
