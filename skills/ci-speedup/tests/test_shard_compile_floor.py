from __future__ import annotations

import base64
import importlib.util
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import blocking_path as bp  # noqa: E402
import collect_runs as cr  # noqa: E402


_VR_SPEC = importlib.util.spec_from_file_location(
    "shard_compile_verify_report", HERE / "verify_report.py")
vr = importlib.util.module_from_spec(_VR_SPEC)
assert _VR_SPEC.loader is not None
sys.modules[_VR_SPEC.name] = vr
_VR_SPEC.loader.exec_module(vr)


_WORKFLOW = ".github/workflows/tests.yml"
_SHA = "sample-sha"


def _iso(seconds: int) -> str:
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return moment.isoformat().replace("+00:00", "Z")


def _job(name: str, run_id: int, duration_s: int, ordinal: int) -> dict:
    job_id = run_id * 10 + ordinal
    return {
        "id": job_id,
        "run_id": run_id,
        "name": name,
        "conclusion": "success",
        "labels": ["ubuntu-latest"],
        "html_url": f"https://github.com/example/project/actions/runs/{run_id}",
        "started_at": _iso(0),
        "completed_at": _iso(duration_s),
        "steps": [{
            "name": "Run tests",
            "conclusion": "success",
            "started_at": _iso(0),
            "completed_at": _iso(duration_s),
        }],
    }


class _Client:
    gave_up = False

    def __init__(self) -> None:
        self.queries = 0
        self.errors = 0

    def available(self) -> bool:
        return True

    def json(self, endpoint: str, allow_missing: bool = False):
        self.queries += 1
        if endpoint.startswith("repos/o/r/actions/workflows?"):
            return {"workflows": [{
                "id": 1, "path": _WORKFLOW, "name": "tests", "state": "active",
            }]}
        match = re.match(r"repos/o/r/actions/workflows/1/runs\?(.*)", endpoint)
        if match:
            if re.search(r"per_page=1(?![0-9])", match.group(1)):
                return {"total_count": 12}
            return {"workflow_runs": [
                {
                    "id": run_id,
                    "event": "pull_request",
                    "head_sha": f"{_SHA}-{run_id}",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": _iso(0),
                    "run_started_at": _iso(0),
                    "updated_at": _iso(3000),
                }
                for run_id in (101, 102)
            ]}
        match = re.match(r"repos/o/r/actions/runs/(101|102)/jobs", endpoint)
        if match:
            run_id = int(match.group(1))
            return {"jobs": [
                _job("cargo tests", run_id, 3000, 1),
                _job("go tests", run_id, 2900, 2),
                _job("jest tests", run_id, 2800, 3),
            ]}
        if re.match(r"repos/o/r/commits/[^/]+/check-runs", endpoint):
            return {"check_runs": [
                {"name": "cargo tests", "started_at": _iso(0), "completed_at": _iso(3000)},
                {"name": "go tests", "started_at": _iso(0), "completed_at": _iso(2900)},
                {"name": "jest tests", "started_at": _iso(0), "completed_at": _iso(2800)},
            ]}
        if endpoint == "repos/o/r":
            return {"default_branch": "main"}
        if endpoint == "repos/o/r/rulesets?includes_parents=true":
            return []
        if endpoint == "repos/o/r/branches/main/protection/required_status_checks":
            return {"contexts": ["cargo tests"]}
        if endpoint == f"repos/o/r/contents/{_WORKFLOW}":
            workflow = """\
on: pull_request
jobs:
  cargo-tests:
    name: cargo tests
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --locked
  go-tests:
    name: go tests
    needs: cargo-tests
    runs-on: ubuntu-latest
    steps:
      - run: go test ./...
  jest-tests:
    name: jest tests
    needs: go-tests
    runs-on: ubuntu-latest
    steps:
      - run: npx jest
"""
            return {"content": base64.b64encode(workflow.encode()).decode()}
        return None

    def text(self, endpoint: str, allow_missing: bool = False):
        self.queries += 1
        job_id = int(endpoint.split("/")[-2])
        ordinal = job_id % 10
        if ordinal == 1:
            return "\n".join([
                "$ cargo test --locked",
                "Finished `test` profile [unoptimized + debuginfo] target(s) in 49m 50s",
                "test result: ok. 42 passed; 0 failed; finished in 7.05s",
            ])
        if ordinal == 2:
            return "$ go test ./...\nok example/project 2000.0s"
        return "$ npx jest\nTests: 42 passed, 42 total"


class _DynamicExpiredClient(_Client):
    def json(self, endpoint: str, allow_missing: bool = False):
        if endpoint == f"repos/o/r/contents/{_WORKFLOW}":
            self.queries += 1
            workflow = """\
on: pull_request
jobs:
  cargo-tests:
    name: cargo tests (${{ matrix.os }})
    strategy:
      matrix:
        os: [ubuntu-latest]
    runs-on: ${{ matrix.os }}
    steps:
      - run: cargo test --locked
  go-tests:
    name: go tests
    needs: cargo-tests
    runs-on: ubuntu-latest
    steps:
      - run: go test ./...
  jest-tests:
    name: jest tests
    needs: go-tests
    runs-on: ubuntu-latest
    steps:
      - run: npx jest
"""
            return {"content": base64.b64encode(workflow.encode()).decode()}
        return super().json(endpoint, allow_missing)

    def text(self, endpoint: str, allow_missing: bool = False):
        self.queries += 1
        return ""


class _SeparateBuildClient(_Client):
    def json(self, endpoint: str, allow_missing: bool = False):
        response = super().json(endpoint, allow_missing)
        if re.match(r"repos/o/r/actions/runs/(101|102)/jobs", endpoint):
            cargo = response["jobs"][0]
            cargo["steps"] = [
                {
                    "name": "Build",
                    "conclusion": "success",
                    "started_at": _iso(0),
                    "completed_at": _iso(1200),
                },
                {
                    "name": "Run tests",
                    "conclusion": "success",
                    "started_at": _iso(1200),
                    "completed_at": _iso(3000),
                },
            ]
        return response
    def text(self, endpoint: str, allow_missing: bool = False):
        job_id = int(endpoint.split("/")[-2])
        if job_id % 10 != 1:
            return super().text(endpoint, allow_missing)
        self.queries += 1
        return "\n".join([
            f"{_iso(0)} $ cargo build --locked",
            f"{_iso(1190)} Finished `dev` profile [unoptimized + debuginfo] target(s) in 19m 50s",
            f"{_iso(1200)} $ cargo test --locked",
            f"{_iso(2990)} Finished `test` profile [unoptimized + debuginfo] target(s) in 29m 50s",
            f"{_iso(2995)} test result: ok. 42 passed; 0 failed; finished in 5.00s",
        ])


class _SeparateBuildExpiredClient(_SeparateBuildClient):
    def text(self, endpoint: str, allow_missing: bool = False):
        self.queries += 1
        return ""


class _BalancedGoPackagesClient(_Client):
    """A long Go step whose time is spread across packages is not shard advice."""

    def text(self, endpoint: str, allow_missing: bool = False):
        job_id = int(endpoint.split("/")[-2])
        if job_id % 10 != 2:
            return super().text(endpoint, allow_missing)
        self.queries += 1
        return "\n".join([
            "$ go test ./...",
            "ok example/project/api 960.0s",
            "ok example/project/store 950.0s",
            "ok example/project/cli 940.0s",
        ])


class _SeparateSetupGoClient(_Client):
    """A Go shard candidate with checkout/setup outside the test step."""

    def json(self, endpoint: str, allow_missing: bool = False):
        response = super().json(endpoint, allow_missing)
        if re.match(r"repos/o/r/actions/runs/(101|102)/jobs", endpoint):
            go = response["jobs"][1]
            go["steps"] = [
                {
                    "name": "Checkout",
                    "conclusion": "success",
                    "started_at": _iso(0),
                    "completed_at": _iso(300),
                },
                {
                    "name": "Run tests",
                    "conclusion": "success",
                    "started_at": _iso(300),
                    "completed_at": _iso(2900),
                },
            ]
        return response

    def text(self, endpoint: str, allow_missing: bool = False):
        job_id = int(endpoint.split("/")[-2])
        if job_id % 10 != 2:
            return super().text(endpoint, allow_missing)
        self.queries += 1
        return "\n".join([
            f"{_iso(300)} $ go test ./...",
            f"{_iso(2500)} ok example/project 2000.0s",
        ])


def _finding(doc: dict, job: str) -> dict:
    return next(
        finding for finding in doc["findings"]
        if finding.get("pattern") == "OPT24" and job in finding.get("affected_jobs", [])
    )


def test_collect_excludes_repeated_compile_from_sharding_credit_and_report_verifies(
        monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cr, "GhClient", _Client)
    doc = cr.collect({
        "repo": "o/r",
        "skill_commit_sha": "installed:unversioned",
        "workflow_job_graph": {
            _WORKFLOW: {
                "cargo-tests": {"name": "cargo tests", "needs": []},
                "go-tests": {"name": "go tests", "needs": ["cargo-tests"]},
                "jest-tests": {"name": "jest tests", "needs": ["go-tests"]},
            },
        },
        "findings": [],
    }, "o/r", max_runs=2, shallow_runs=2)

    cargo = _finding(doc, "cargo tests")
    assert cargo["wall_clock_p50_s"] <= 5.0, (
        "the 49m50s compile repeats on every shard, so it is not shardable payload")
    assert "49m 50s" in cargo["measured_evidence"]["note"]
    effect = cargo["runner_minute_effect"]
    assert effect == {
        "direction": "added_cost",
        "runner_min_per_month": 598.0,
        "runs_per_month": 12,
        "setup_floor_s": 2990.0,
        "assumed_shards": 2,
    }

    go = _finding(doc, "go tests")
    assert go["go_dominant_package"] == "example/project"
    assert go["wall_clock_p50_s"] == 1000.0
    assert go["go_shard_extra_runner_s"] == 900.0

    jest = _finding(doc, "jest tests")
    assert jest["wall_clock_p50_s"] == 1400.0

    report = bp.render(doc, captured_at="2026-11-07T00:00:00Z", bmf=True)
    assert "+598 runner-min/month" in report
    assert "assumes 2 shards" in report
    assert "scales as (N-1)" in report
    assert "| test compile log probe | 3 job log(s) read |" in report
    findings_path = tmp_path / "findings.json"
    report_path = tmp_path / "report.md"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    report_path.write_text(report, encoding="utf-8")
    assert bp._LAST_CLAIMS is not None
    report_path.with_name(report_path.name + ".claims.json").write_text(
        json.dumps(bp._LAST_CLAIMS.to_json()), encoding="utf-8")
    failures = [check for check in vr.run_checks(
        report, report_path, findings_path, skill_repo=None)
        if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
    assert "List the tests in `example/project` with `go test -list`" in report
    assert "Runner-minute effect: added cost of ~15m 00s per run" in report
    opt24 = report.split("<summary><strong>OPT24", 1)[1].split("</details>", 1)[0]
    # The partition covers only the dominant package; every other package the
    # step tested must still run, exactly once, or the split drops validation.
    assert "every other package the step tests in exactly one leg" in opt24
    assert "same build tags and flags" in opt24
    # Sharding adds runner minutes; the prompt must not call it a bill cut.
    assert "a cloud-bill cut" not in opt24

    missing_probe_row = report.replace(
        "| test compile log probe | 3 job log(s) read | "
        "Separating repeated pre-test compilation from shardable test work |\n", "")
    failures = [check for check in vr.run_checks(
        missing_probe_row, report_path, findings_path, skill_repo=None)
        if not check.skipped and not check.ok]
    assert any("test compile" in check.detail for check in failures)


def _collect_and_verify(monkeypatch, tmp_path: Path, client_type: type[_Client]) -> dict:
    monkeypatch.setattr(cr, "GhClient", client_type)
    doc = cr.collect({
        "repo": "o/r",
        "skill_commit_sha": "installed:unversioned",
        "workflow_job_graph": {
            _WORKFLOW: {
                "cargo-tests": {"name": "cargo tests", "needs": []},
                "go-tests": {"name": "go tests", "needs": ["cargo-tests"]},
                "jest-tests": {"name": "jest tests", "needs": ["go-tests"]},
            },
        },
        "findings": [],
    }, "o/r", max_runs=2, shallow_runs=2)
    report = bp.render(doc, captured_at="2026-11-07T00:00:00Z", bmf=True)
    findings_path = tmp_path / "findings.json"
    report_path = tmp_path / "report.md"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    report_path.write_text(report, encoding="utf-8")
    assert bp._LAST_CLAIMS is not None
    report_path.with_name(report_path.name + ".claims.json").write_text(
        json.dumps(bp._LAST_CLAIMS.to_json()), encoding="utf-8")
    failures = [check for check in vr.run_checks(
        report, report_path, findings_path, skill_repo=None)
        if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
    return doc


def test_dynamic_matrix_name_with_expired_log_holds_back_compile_credit(
        monkeypatch, tmp_path: Path) -> None:
    doc = _collect_and_verify(monkeypatch, tmp_path, _DynamicExpiredClient)
    cargo = _finding(doc, "cargo tests")
    assert cargo["wall_clock_p50_s"] == 0.0
    assert cargo["pre_test_floor_unmeasured"] is True
    assert cargo["runner_minute_effect"]["direction"] == "unsized"


def test_measured_setup_with_unreadable_compile_floor_stays_unsized(
        monkeypatch, tmp_path: Path) -> None:
    doc = _collect_and_verify(monkeypatch, tmp_path, _SeparateBuildExpiredClient)
    cargo = _finding(doc, "cargo tests")
    assert cargo["runner_minute_effect"]["direction"] == "unsized"
    assert cargo["pre_test_floor_unmeasured"] is True


def test_separate_build_compile_is_not_subtracted_from_test_payload_twice(
        monkeypatch, tmp_path: Path) -> None:
    doc = _collect_and_verify(monkeypatch, tmp_path, _SeparateBuildClient)
    cargo = _finding(doc, "cargo tests")
    assert cargo["wall_clock_p50_s"] == 0.0
    assert cargo["pre_test_floor_s"] == 1790.0
    assert cargo["runner_minute_effect"] == {
        "direction": "added_cost",
        "runner_min_per_month": 598.0,
        "runs_per_month": 12,
        "setup_floor_s": 2990.0,
        "assumed_shards": 2,
    }


def test_go_per_run_and_monthly_cost_share_one_setup_floor(
        monkeypatch, tmp_path: Path) -> None:
    # The Go floor is the job duration minus the summed package test time
    # (2900s - 2000s), which already contains the 300s checkout step.  Adding
    # the separate setup again would bill that checkout twice per extra shard.
    doc = _collect_and_verify(monkeypatch, tmp_path, _SeparateSetupGoClient)
    go = _finding(doc, "go tests")
    effect = go["runner_minute_effect"]

    assert go["runner_minute_setup_floor_s"] == 900.0
    assert go["go_shard_extra_runner_s"] == 900.0
    assert effect == {
        "direction": "added_cost",
        "runner_min_per_month": 180.0,
        "runs_per_month": 12,
        "setup_floor_s": 900.0,
        "assumed_shards": 2,
    }
    assert (go["go_shard_extra_runner_s"] * effect["runs_per_month"] / 60.0
            == effect["runner_min_per_month"])

    report = bp.render(doc, captured_at="2026-11-07T00:00:00Z", bmf=True)
    assert "Runner-minute effect: added cost of ~15m 00s per run" in report
    findings_path = tmp_path / "separate-setup-findings.json"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    inconsistent = report.replace(
        "added cost of ~15m 00s per run", "added cost of ~20m 00s per run")
    check = vr.check_wall_clock_runner_minute_effects(inconsistent, findings_path)
    assert not check.ok
    assert "per-run cost 20m 00s" in check.detail


class _OverlappingSeparateSetupGoClient(_SeparateSetupGoClient):
    """Go packages ran concurrently, so job time minus package time is no floor."""

    def text(self, endpoint: str, allow_missing: bool = False):
        job_id = int(endpoint.split("/")[-2])
        if job_id % 10 != 2:
            return super().text(endpoint, allow_missing)
        self.queries += 1
        return "\n".join([
            f"{_iso(300)} $ go test ./...",
            f"{_iso(2500)} ok example/project 2000.0s",
            f"{_iso(2600)} ok example/project/util 1000.0s",
        ])


def test_go_unmeasurable_floor_leaves_monthly_cost_unsized_too(
        monkeypatch, tmp_path: Path) -> None:
    # The per-run line is unsized because the repeated floor is not measurable;
    # pricing the monthly line on the checkout step alone would state a second,
    # smaller base for the same extra shard.
    doc = _collect_and_verify(monkeypatch, tmp_path, _OverlappingSeparateSetupGoClient)
    go = _finding(doc, "go tests")
    assert "go_shard_extra_runner_s" not in go
    assert go["go_shard_extra_runner_unsized_reason"]
    assert "runner_minute_setup_floor_s" not in go
    assert go["runner_minute_effect"]["direction"] == "unsized"


def test_fractional_shard_cost_is_positive_and_report_amount_is_verified(
        tmp_path: Path) -> None:
    doc = {
        "runner_minute_effect_schema": 1,
        "findings": [{
            "pattern": "OPT24",
            "runner_minute_effect": {
                "direction": "added_cost",
                "runner_min_per_month": 0.2,
                "runs_per_month": 12,
                "setup_floor_s": 1.0,
                "assumed_shards": 2,
            },
        }],
    }
    findings_path = tmp_path / "findings.json"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    good = ("Runner-minute effect: +0.2 runner-min/month added cost; assumes 2 "
            "shards and a measured 1s repeated setup floor across 12 runs/month; "
            "scales as (N−1) with N shards.")
    assert vr.check_wall_clock_runner_minute_effects(good, findings_path).ok
    bad = good.replace("+0.2 runner-min/month", "+999999 runner-min/month")
    assert not vr.check_wall_clock_runner_minute_effects(bad, findings_path).ok


def test_small_positive_shard_cost_does_not_round_to_zero(tmp_path: Path) -> None:
    finding = {"pattern": "OPT24"}
    finding["runner_minute_setup_floor_s"] = 1.0
    cr._size_finding(finding, {}, 2)
    assert finding["runner_minute_effect"]["runner_min_per_month"] > 0
    doc = {"runner_minute_effect_schema": 1, "findings": [finding]}
    findings_path = tmp_path / "findings.json"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    report = bp._finding_runner_minute_effect_line(finding)
    assert vr.check_wall_clock_runner_minute_effects(report, findings_path).ok


def test_large_fractional_shard_cost_keeps_displayed_precision(tmp_path: Path) -> None:
    finding = {"pattern": "OPT24", "runner_minute_setup_floor_s": 60.1}
    cr._size_finding(finding, {}, 1201)
    assert finding["runner_minute_effect"]["runner_min_per_month"] == 1203.002
    doc = {"runner_minute_effect_schema": 1, "findings": [finding]}
    findings_path = tmp_path / "findings.json"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    report = bp._finding_runner_minute_effect_line(finding)
    assert "+1203.002 runner-min/month" in report
    assert vr.check_wall_clock_runner_minute_effects(report, findings_path).ok


def test_uncredited_shard_cost_prompt_does_not_promise_a_speedup() -> None:
    finding = {
        "pattern": "OPT24",
        "affected_jobs": ["tests"],
        "wall_clock_p50_s": 0.0,
        "runner_minute_effect": {"direction": "added_cost"},
    }
    prompt = bp._build_generic_agent_prompt(
        {"check": "tests", "job": "tests", "workflow_file": "ci.yml", "p50_s": 300},
        [], None, "o/r", "abcdef0", 1, 1, None, data_driven=[finding],
    )
    assert "shrinks this pole's wall time" not in prompt
    assert "no wall-clock saving is credited" in prompt


def test_mixed_shard_group_discloses_unknown_cost_beside_measured_subtotal() -> None:
    line = bp._group_runner_minute_effect_line([
        {"pattern": "OPT24", "runner_minute_effect": {
            "direction": "added_cost", "runner_min_per_month": 10.0,
            "runs_per_month": 12, "setup_floor_s": 50.0,
            "assumed_shards": 2,
        }},
        {"pattern": "OPT25", "runner_minute_effect": {
            "direction": "unsized", "reason": "setup floor unavailable",
            "assumed_shards": 2,
        }},
    ])
    assert "+10 runner-min/month measured subtotal" in line
    assert "1 additional split is not sized" in line


def test_shard_group_ignores_unrelated_unsized_findings() -> None:
    line = bp._group_runner_minute_effect_line([
        {"pattern": "OPT24", "runner_minute_effect": {
            "direction": "added_cost", "runner_min_per_month": 10.0,
            "runs_per_month": 12, "setup_floor_s": 50.0,
            "assumed_shards": 2,
        }},
        {"pattern": "OPT81"},
    ])
    assert "+10 runner-min/month added cost" in line
    assert "additional split" not in line


def test_long_go_step_without_one_dominant_package_stays_quiet(
        monkeypatch, tmp_path: Path) -> None:
    doc = _collect_and_verify(monkeypatch, tmp_path, _BalancedGoPackagesClient)
    assert not [
        finding for finding in doc["findings"]
        if finding.get("pattern") == "OPT24"
        and "go tests" in finding.get("affected_jobs", [])
    ]


class _OverlappingGoPackagesClient(_Client):
    """Parallel packages: summed package time exceeds the job's wall time."""

    def text(self, endpoint: str, allow_missing: bool = False):
        job_id = int(endpoint.split("/")[-2])
        if job_id % 10 != 2:
            return super().text(endpoint, allow_missing)
        self.queries += 1
        return "\n".join([
            "$ go test ./...",
            "ok example/project/api 500.0s",
            "ok example/project/store 500.0s",
            "ok example/project/cli 2000.0s",
        ])


def test_overlapping_go_package_times_leave_the_added_cost_unsized(
        monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cr, "GhClient", _OverlappingGoPackagesClient)
    doc = cr.collect({
        "repo": "o/r",
        "skill_commit_sha": "installed:unversioned",
        "workflow_job_graph": {
            _WORKFLOW: {
                "cargo-tests": {"name": "cargo tests", "needs": []},
                "go-tests": {"name": "go tests", "needs": ["cargo-tests"]},
                "jest-tests": {"name": "jest tests", "needs": ["go-tests"]},
            },
        },
        "findings": [],
    }, "o/r", max_runs=2, shallow_runs=2)
    go = _finding(doc, "go tests")
    assert go["go_dominant_package"] == "example/project/cli"
    assert go["wall_clock_p50_s"] == 1000.0
    # 3000s of package time inside a 2900s job: the packages overlapped, so
    # job time minus package time is not the floor the second leg repeats.
    assert "go_shard_extra_runner_s" not in go
    assert "overlap" in go["go_shard_extra_runner_unsized_reason"]
    assert "adds about 0s" not in go["evidence"]
    report = bp.render(doc, captured_at="2026-11-07T00:00:00Z", bmf=True)
    findings_path = tmp_path / "findings.json"
    report_path = tmp_path / "report.md"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    report_path.write_text(report, encoding="utf-8")
    assert bp._LAST_CLAIMS is not None
    report_path.with_name(report_path.name + ".claims.json").write_text(
        json.dumps(bp._LAST_CLAIMS.to_json()), encoding="utf-8")
    failures = [check for check in vr.run_checks(
        report, report_path, findings_path, skill_repo=None)
        if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
    assert "List the tests in `example/project/cli` with `go test -list`" in report
    assert ("Runner-minute effect: added cost per run for the assumed two-shard "
            "split, unsized (") in report
    assert "added cost of ~0s" not in report


_PRESHARDED_GO_WORKFLOWS = {
    "matrix-index": """\
on: pull_request
jobs:
  go-tests:
    name: go tests
    runs-on: ubuntu-latest
    strategy:
      matrix:
        part: [0, 1]
    steps:
      - run: go test -race -run "$(cat parts/${{ matrix.part }}.txt)" ./internal/cli
""",
    "matrix-pattern-env": """\
on: pull_request
jobs:
  go-tests:
    name: go tests
    runs-on: ubuntu-latest
    strategy:
      matrix:
        include:
          - tests: '^(TestA|TestB)$'
          - tests: '^(TestC|TestD)$'
    steps:
      - env:
          TESTS: ${{ matrix.tests }}
        run: go test -race -run "$TESTS" ./internal/cli
""",
}


def _presharded_go_client(workflow: str) -> type[_Client]:
    class _PreshardedGoClient(_Client):
        def json(self, endpoint: str, allow_missing: bool = False):
            match = re.match(r"repos/o/r/actions/runs/(101|102)/jobs", endpoint)
            if match:
                self.queries += 1
                run_id = int(match.group(1))
                return {"jobs": [
                    _job("go tests (0)", run_id, 1900, 1),
                    _job("go tests (1)", run_id, 1900, 2),
                ]}
            if re.match(r"repos/o/r/commits/[^/]+/check-runs", endpoint):
                self.queries += 1
                return {"check_runs": []}
            if endpoint == f"repos/o/r/contents/{_WORKFLOW}":
                self.queries += 1
                return {"content": base64.b64encode(workflow.encode()).decode()}
            return super().json(endpoint, allow_missing)

        def text(self, endpoint: str, allow_missing: bool = False):
            self.queries += 1
            return "$ go test -race ./internal/cli\nok example/project/internal/cli 1500.0s"

    return _PreshardedGoClient


def test_go_job_already_split_by_matrix_run_expression_stays_quiet(
        monkeypatch, tmp_path: Path) -> None:
    for shape, workflow in _PRESHARDED_GO_WORKFLOWS.items():
        monkeypatch.setattr(cr, "GhClient", _presharded_go_client(workflow))
        doc = cr.collect({
            "repo": "o/r",
            "skill_commit_sha": "installed:unversioned",
            "workflow_job_graph": {
                _WORKFLOW: {"go-tests": {"name": "go tests", "needs": []}},
            },
            "findings": [],
        }, "o/r", max_runs=2, shallow_runs=2)
        assert not [
            finding for finding in doc["findings"]
            if finding.get("pattern") == "OPT24"
        ], shape


def test_shard_guidance_names_the_repeated_runner_minute_floor() -> None:
    assert "add roughly" in bp._SHARD_RUNNER_MINUTE_LINE
    assert "pre-test" in bp._SHARD_RUNNER_MINUTE_LINE


def test_cargo_log_leaf_passes_the_compile_floor_to_the_agent_prompt() -> None:
    lines = [
        "$ cargo test --locked",
        "Finished `test` profile [unoptimized + debuginfo] target(s) in 49m 50s",
    ]
    for index, seconds in enumerate((100, 80, 60, 40), 1):
        lines += [
            f"Running tests/case_{index}.rs (target/debug/deps/case_{index}-abcd)",
            "test result: ok. 8 passed; 0 failed; 0 ignored; 0 measured; "
            f"0 filtered out; finished in {seconds}.00s",
        ]
    leaf = bp._parse_log("\n".join(lines))
    assert leaf is not None and leaf["fix_key"] == "cargo-test-shard"
    assert leaf["pre_test_floor_s"] == 2990.0

    prompt = bp._build_agent_prompt(
        leaf,
        {
            "workflow_file": _WORKFLOW,
            "check": "cargo tests",
            "job": "cargo tests",
            "p50_s": 3000.0,
        },
        [], None, "o/r", None, 2, 2,
    )
    assert "Measured pre-test compile floor: 49m 50s" in prompt
    assert "Every added shard repeats that floor" in prompt



class _UnknownVolumeSeparateSetupGoClient(_SeparateSetupGoClient):
    """The per-run floor is measured, but the monthly run count is not."""

    def json(self, endpoint: str, allow_missing: bool = False):
        match = re.match(r"repos/o/r/actions/workflows/1/runs\?(.*)", endpoint)
        if match and re.search(r"per_page=1(?![0-9])", match.group(1)):
            self.queries += 1
            return None
        return super().json(endpoint, allow_missing)


def test_go_per_run_cost_verifies_when_monthly_volume_is_unmeasured(
        monkeypatch, tmp_path: Path) -> None:
    # An unsized monthly line has no floor to compare against, but the rendered
    # per-run amount is still the finding's own measured floor; the verifier
    # must ground it in that floor rather than reject the report.
    doc = _collect_and_verify(
        monkeypatch, tmp_path, _UnknownVolumeSeparateSetupGoClient)
    go = _finding(doc, "go tests")
    assert go["go_shard_extra_runner_s"] == 900.0
    assert go["runner_minute_effect"]["direction"] == "unsized"


def test_the_log_budget_goes_to_the_largest_savings_and_names_the_rest():
    plan = [(float(i), "a.yml" if i % 2 else "b.yml", f"t{i}", {"id": i}) for i in range(6)]
    kept, unread = cr._opt24_trim_probe_plan(plan, 4)
    assert [job["id"] for job in kept] == [5, 4, 3, 2]
    assert unread == {"a.yml": {"t1"}, "b.yml": {"t0"}}
    assert cr._opt24_trim_probe_plan(plan, 6)[1] == {}
    # A critical-path check is read on top of the budget, however small its saving.
    kept, unread = cr._opt24_trim_probe_plan(plan, 1, {("b.yml", "t0")})
    assert [job["id"] for job in kept] == [0, 5]
    assert "t0" not in unread["b.yml"]


def test_a_job_whose_log_the_budget_left_unread_is_listed_without_a_saving():
    runs = [[{"id": i, "name": "unit tests", "conclusion": "success",
              "started_at": "2026-01-01T00:00:00Z", "completed_at": "2026-01-01T00:10:00Z",
              "html_url": f"https://example.invalid/{i}"}] for i in range(4)]
    credited, = cr._detect_opt24_long_test_no_sharding("ci.yml", runs, 0, logs_by_job_id={})
    assert credited["wall_clock_p50_s"] == 300.0
    unread, = cr._detect_opt24_long_test_no_sharding(
        "ci.yml", runs, 0, logs_by_job_id={}, unprobed_bases={"unit tests"})
    assert unread["wall_clock_p50_s"] == 0.0
    assert "log was not read" in unread["evidence"]
    assert "log was not read" in unread["wall_clock_unsized_reason"]
    assert "critical path by ~0s" not in unread["measured_evidence"]["note"]


def test_collect_with_a_spent_log_budget_reports_what_it_left_unread(
        monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cr, "GhClient", _Client)
    monkeypatch.setattr(cr, "_OPT79_REPO_LOG_BUDGET", 1)
    doc = cr.collect({
        "repo": "o/r",
        "skill_commit_sha": "installed:unversioned",
        "workflow_job_graph": {
            _WORKFLOW: {
                "cargo-tests": {"name": "cargo tests", "needs": []},
                "go-tests": {"name": "go tests", "needs": ["cargo-tests"]},
                "jest-tests": {"name": "jest tests", "needs": ["go-tests"]},
            },
        },
        "findings": [],
    }, "o/r", max_runs=2, shallow_runs=2)
    stamp = doc["data_sources"]["shard_compile_probe_logs"]
    # The critical-path check is read on top of the one log the budget allows. That log
    # goes to the longer Go job, although its repeated work is unknown before the read.
    assert stamp == {"planned": 2, "returned": 2, "beyond_budget": 1}
    assert [p["job"] for p in doc["pr_critical_path"]["poles"]] == ["cargo tests"]
    assert "49m 50s" in _finding(doc, "cargo tests")["measured_evidence"]["note"]
    assert _finding(doc, "go tests")["wall_clock_p50_s"] == 1000.0
    jest = _finding(doc, "jest tests")
    assert jest["wall_clock_p50_s"] == 0.0
    assert "log was not read" in jest["wall_clock_unsized_reason"]
    report = bp.render(doc, captured_at="2026-11-07T00:00:00Z", bmf=True)
    findings_path = tmp_path / "findings.json"
    report_path = tmp_path / "report.md"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    report_path.write_text(report, encoding="utf-8")
    assert bp._LAST_CLAIMS is not None
    report_path.with_name(report_path.name + ".claims.json").write_text(
        json.dumps(bp._LAST_CLAIMS.to_json()), encoding="utf-8")
    failures = [check for check in vr.run_checks(
        report, report_path, findings_path, skill_repo=None)
        if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
    assert "1 more left unread by the log budget" in report
    # The row is checked against the findings in both directions.
    for wrong in ("11 more left unread", "0 more left unread"):
        assert vr._compile_probe_count_violation(
            report.replace("1 more left unread", wrong), findings_path)[0]


def test_the_log_budget_holds_when_every_long_job_is_a_pr_check(monkeypatch) -> None:
    names = [f"jest tests {chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(40)]

    class _ManyChecksClient(_Client):
        def json(self, endpoint: str, allow_missing: bool = False):
            match = re.match(r"repos/o/r/actions/runs/(101|102)/jobs", endpoint)
            if match:
                self.queries += 1
                run_id = int(match.group(1)) * 10
                return {"jobs": [_job(name, run_id, 1000 + i, i)
                                 for i, name in enumerate(names)]}
            if re.match(r"repos/o/r/commits/[^/]+/check-runs", endpoint):
                self.queries += 1
                return {"check_runs": [
                    {"name": name, "started_at": _iso(0), "completed_at": _iso(1000 + i)}
                    for i, name in enumerate(names)]}
            if endpoint.endswith("required_status_checks"):
                self.queries += 1
                return {"contexts": names}
            return super().json(endpoint, allow_missing)

    monkeypatch.setattr(cr, "GhClient", _ManyChecksClient)
    doc = cr.collect({
        "repo": "o/r", "skill_commit_sha": "installed:unversioned",
        "workflow_job_graph": {_WORKFLOW: {
            name.replace(" ", "-"): {"name": name, "needs": []} for name in names}},
        "findings": [],
    }, "o/r", max_runs=2, shallow_runs=2)
    stamp = doc["data_sources"]["shard_compile_probe_logs"]
    assert len(doc["pr_critical_path"]["poles"]) > cr._OPT79_REPO_LOG_BUDGET
    assert cr._OPT79_REPO_LOG_BUDGET <= stamp["planned"] <= (
        cr._OPT79_REPO_LOG_BUDGET + cr._DRILL_DISTINCT_MATRICES), stamp
    assert stamp["planned"] + stamp["beyond_budget"] == len(names)
