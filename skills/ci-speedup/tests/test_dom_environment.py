"""The drilled-log DOM environment finding, collected and fully verified."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import shutil

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture


def _replay(tmp_path, monkeypatch, *, runner="vitest", config="'jsdom'",
            tests_s=9, env_s=28, docblock=False, malformed=False, package_script=False):
    fixture = tmp_path / "dom-environment"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    command = "pnpm vitest run" if runner == "vitest" else "pnpm jest --ci"
    if package_script:
        (fixture / "package.json").write_text(json.dumps({"scripts": {"test": command}}))
        command = "pnpm test"
    workflow = fixture / "workflows" / "ci.yml"
    workflow.write_text(workflow.read_text().replace("make test-32", command))
    if runner == "vitest":
        source = "import { defineConfig } from 'vitest/config';\nexport default defineConfig({test: {%s}});"
        (fixture / "vitest.config.ts").write_text(source % (f"environment: {config}" if config else ""))
    else:
        (fixture / "jest.config.cjs").write_text(f"module.exports = {{testEnvironment: {config}}};")
    (fixture / "src").mkdir()
    if docblock:
        (fixture / "src" / "widget.test.ts").write_text("// @vitest-environment jsdom\n")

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
                f" Duration 45s (transform 1s, setup 1s, import 3s, tests {tests_s}s, "
                f"environment {env_s}{'sec' if malformed else 's'})"
            )
            reporter = [" RUN  v3.2.4 /tmp/fixture-project", " ✓ src/widget.test.ts (2 tests) 9s",
                        " Test Files  1 passed (1)", summary] if runner == "vitest" else [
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
    assert "Jest does not report test-environment phase time" in report



def test_reads_the_config_for_a_resolved_package_script(tmp_path, monkeypatch):
    findings, report, _ = _replay(tmp_path, monkeypatch, package_script=True)
    assert len(findings) == 1
    assert "28s of jsdom environment work" in report
