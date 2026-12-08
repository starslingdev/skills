"""The drilled-log DOM environment finding, collected and fully verified."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import shutil

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture


def _replay(tmp_path, monkeypatch, *, runner="vitest", config="'jsdom'",
            tests_s=9, env_s=28, docblock=False, malformed=False, package_script=False, extra="", tail="", config_suffix="", phase="import", files=None,
            prepare=None):
    fixture = tmp_path / "dom-environment"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    command = ("pnpm vitest run" if runner == "vitest" else "pnpm jest --ci") + extra
    if package_script:
        (fixture / "package.json").write_text(json.dumps({"scripts": {"test": command}}))
        command = "pnpm test"
    workflow = fixture / "workflows" / "ci.yml"
    workflow.write_text(workflow.read_text().replace("make test-32", command))
    if runner == "vitest":
        source = "import { defineConfig } from 'vitest/config';\nexport default defineConfig({test: {%s}});"
        (fixture / "vitest.config.ts").write_text((source % (f"environment: {config}" if config else "")) + config_suffix)
    else:
        (fixture / "jest.config.cjs").write_text(f"module.exports = {{testEnvironment: {config}}};{config_suffix}")
    (fixture / "src").mkdir()
    if docblock:
        (fixture / "src" / "widget.test.ts").write_text("// @vitest-environment jsdom\n")
    if prepare is not None:
        prepare(fixture)

    response_path = fixture / "responses.json"
    data = json.loads(response_path.read_text())
    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            start = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
            end = (start + timedelta(seconds=510)).isoformat().replace("+00:00", "Z")
            job["completed_at"] = end
            job["steps"][0].update(name=f"Run {command}", completed_at=end)
            summary = (
                f" Duration 45s (transform 1s, setup 1s, {phase} 3s, tests {tests_s}s, "
                f"environment {env_s}{'sec' if malformed else 's'}{tail})"
            )
            file_lines = files or [" ✓ src/widget.test.ts (2 tests) 9s"]
            reporter = [" RUN  v3.2.4 /tmp/fixture-project", *file_lines,
                        f" Test Files  {len(file_lines)} passed ({len(file_lines)})", summary
                        ] if runner == "vitest" else [
                        "PASS src/widget.test.ts", "Test Suites: 1 passed, 1 total"]
            data["logs"][str(job["id"])] = "\n".join([
                f"{job['started_at']} ##[group]Run {command}",
                f"{job['started_at']} {command}",
                f"{job['started_at']} ##[endgroup]",
                *(f"{end} {line}" for line in reporter),
            ])
    response_path.write_text(json.dumps(data))
    scratch = tmp_path / "replay"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    hits = [row for row in doc["findings"] if row.get("pattern") == "OPT118"]
    return hits, report, doc


@pytest.mark.parametrize("config,docblock", [("'jsdom'", False), ("'node'", True)])
def test_vitest_jsdom_dominates_the_measured_test_step(tmp_path, monkeypatch, config, docblock):
    findings, report, _ = _replay(tmp_path, monkeypatch, config=config, docblock=docblock)
    assert len(findings) == 1, "a confirmed jsdom environment dominating a Vitest run must produce OPT118"
    assert findings[0]["runner_min_saving"] is None
    assert findings[0]["wall_clock_p50_s"] is None
    assert "28s" in report and "uncredited" in report
    assert "OPT118" in report


@pytest.mark.parametrize("variant", [
    {"config": "'happy-dom'"},
    {"config": "process.env.TEST_ENV"},
    {"tests_s": 30},
    {"env_s": 19},
    {"malformed": True},
])
def test_environment_without_matching_evidence_is_withheld(tmp_path, monkeypatch, variant):
    findings, report, doc = _replay(tmp_path, monkeypatch, **variant)
    assert not findings
    if variant.get("malformed") or variant.get("config") == "process.env.TEST_ENV":
        assert any(log.get("detector_withheld_leaf", {}).get("fix_key") == "jsdom-environment-withheld"
                   for log in doc["data_bundle"]["logs"] if log["job"] == "t32")
        assert "DOM environment estimate withheld" in report


def test_jest_is_a_static_observation_only(tmp_path, monkeypatch):
    findings, report, _ = _replay(tmp_path, monkeypatch, runner="jest")
    assert len(findings) == 1
    assert findings[0]["runner_min_saving"] is None
    assert findings[0]["wall_clock_p50_s"] is None
    assert "Jest does not report test-environment phase time" in report



def test_reads_the_config_for_a_resolved_package_script(tmp_path, monkeypatch):
    findings, report, _ = _replay(tmp_path, monkeypatch, package_script=True)
    assert len(findings) == 1
    assert "28s of jsdom environment work" in report


@pytest.mark.parametrize("runner,extra", [
    ("jest", " --testEnvironment=node"),
    ("jest", " --testEnvironment node"),
    ("vitest", " --dom"),
    ("vitest", " --browser"),
])
def test_a_command_line_environment_override_is_not_reported_as_jsdom(tmp_path, monkeypatch, runner, extra):
    findings, _, _ = _replay(tmp_path, monkeypatch, runner=runner, extra=extra)
    assert not findings, f"{extra.strip()} selects another environment; jsdom advice would be wrong"


def test_the_observation_renders_inside_its_own_pole_section(tmp_path, monkeypatch):
    findings, report, _ = _replay(tmp_path, monkeypatch)
    assert len(findings) == 1
    note = report.index("**Catalog observation")
    heading = report.rindex("\n## ", 0, note)
    section = report[heading:report.index("\n", heading + 1)]
    assert "Long pole" in section and "t32" in section, (
        f"OPT118 note sits under {section!r}, not under the t32 pole it describes")


@pytest.mark.parametrize("captured,declared,expected", [
    ("test (18, ubuntu)", {"test": {"strategy": {"matrix": {"node": [18]}}}}, "web"),
    ("Unit (18)", {"unit": {"name": "Unit (${{ matrix.node }})", "strategy": {"matrix": {"node": [18]}}}}, "web"),
    # Two matrix jobs reduce to the same base: ambiguous, never guess.
    ("test (18)", {"test": {"strategy": {"matrix": {"node": [18]}}},
                   "other": {"name": "test (${{ matrix.os }})", "strategy": {"matrix": {"os": ["a"]}}}}, None),
    # A plain job named like the base is not a matrix leg of it.
    ("test (18)", {"test": {}}, None),
])
def test_a_matrix_leg_resolves_to_its_declared_job(tmp_path, captured, declared, expected):
    from detectors import CollectedRuns
    from detectors.opt118_dom_environment import _declared_cwd

    (tmp_path / "web").mkdir()
    jobs = {job_id: {**job, "defaults": {"run": {"working-directory": "web"}},
                     "steps": [{"run": "pnpm vitest run"}]} for job_id, job in declared.items()}
    context = CollectedRuns(root=tmp_path, workflows={"ci.yml": {"jobs": jobs}}, runs={}, jobs={},
                            volumes={}, poles=(), pole_logs=())
    cwd = _declared_cwd(context, {"workflow_file": "ci.yml", "job": captured}, "pnpm vitest run")
    assert cwd == (tmp_path / expected if expected else None)


def test_a_later_summary_phase_does_not_hide_the_environment_time(tmp_path, monkeypatch):
    findings, report, _ = _replay(tmp_path, monkeypatch, tail=", prepare 81ms")
    assert len(findings) == 1, "a phase printed after `environment` must not withhold the measured time"
    assert "DOM environment estimate withheld" not in report


@pytest.mark.parametrize("runner,config_suffix", [
    ("jest", "\nmodule.exports.testEnvironment = process.env.TEST_ENV || 'node';"),
    ("jest", "\nObject.assign(module.exports, {testEnvironment: 'node'});"),
    ("jest", "\nexports.testEnvironment = 'node';"),
    ("vitest", "\nprocess.env.CI && (globalThis.environment = 'node');"),
])
def test_a_config_that_changes_its_environment_later_is_withheld(tmp_path, monkeypatch, runner, config_suffix):
    findings, report, _ = _replay(tmp_path, monkeypatch, runner=runner, config_suffix=config_suffix)
    assert not findings, "a later assignment can select another environment; never confirm jsdom"
    assert "DOM environment estimate withheld" in report


def test_the_native_collect_phase_name_is_read(tmp_path, monkeypatch):
    findings, report, _ = _replay(tmp_path, monkeypatch, phase="collect")
    assert len(findings) == 1, "Vitest's `collect` summary must time the environment like `import`"
    assert "DOM environment estimate withheld" not in report


@pytest.mark.parametrize("other", [
    " ❯ src/other.test.ts (1 test | 1 failed) 4s",
    " ✓ src/other widget.test.ts (1 test) 4s",
])
def test_every_reported_file_must_be_confirmed_jsdom(tmp_path, monkeypatch, other):
    findings, _, _ = _replay(tmp_path, monkeypatch, config="'node'", docblock=True,
                             files=[" ✓ src/widget.test.ts (2 tests) 9s", other])
    assert not findings, "an unread file under a Node default may hold the measured environment work"
