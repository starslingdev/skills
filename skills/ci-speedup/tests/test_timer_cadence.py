"""A timing cluster offers a lead to confirm in the tests' source."""

import json
from pathlib import Path
import shutil

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture

_TIMINGS = Path(__file__).parent / "fixtures" / "test-timer-cadence" / "pytest.txt"


@pytest.mark.parametrize("runner", ["pytest", "bun", "jest", "vitest"])
def test_timed_cadence_surfaces_test_and_imported_interval(tmp_path, monkeypatch, runner):
    findings, report = _replay(tmp_path, monkeypatch, runner=runner)
    assert len(findings) == 1, "three measured test calls align with a five-second cadence"
    row, = findings
    proof = row["real_timer_cadence"]
    assert proof["cadence_s"] == 5
    assert sorted(test["seconds"] for test in proof["tests"]) == [5.01, 5.02, 10.03]
    assert any(site["file"] in ("heartbeat.py", "heartbeat.ts") for site in proof["source"])
    assert row["wall_clock_p50_s"] is None and row["runner_min_saving"] is None
    assert "inject the clock or cadence" in report.lower()
    assert "5s cadence" in report and "heartbeat" in report


@pytest.mark.parametrize("shape", ["irregular", "missing-summary", "separate-suites", "unsafe-path"])
def test_unclassified_timings_do_not_make_a_cadence_finding(tmp_path, monkeypatch, shape):
    findings, _ = _replay(tmp_path, monkeypatch, shape=shape)
    assert findings == []


def test_failed_bun_run_does_not_present_cadence_as_an_optimization(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, runner="bun", shape="failed")
    assert findings == []


def test_bun_on_github_actions_groups_each_file_and_still_surfaces_the_cadence(
        tmp_path, monkeypatch):
    # Bun 1.5.0 under GITHUB_ACTIONS=true wraps each file in `::group::<file>:`,
    # which the downloaded job log renders as `##[group]<file>:`.
    findings, _ = _replay(tmp_path, monkeypatch, runner="bun", shape="gha-groups")
    assert len(findings) == 1, "Bun's per-file log groups hide the measured cadence"
    assert findings[0]["real_timer_cadence"]["test_file"] == "tests/heartbeat.test.ts"


@pytest.mark.parametrize("runner", ["jest", "vitest"])
def test_multi_line_step_that_prints_the_json_report_surfaces_the_cadence(
        tmp_path, monkeypatch, runner):
    findings, _ = _replay(tmp_path, monkeypatch, runner=runner, shape="printed-file")
    assert len(findings) == 1, "a multi-line step that prints the JSON report was skipped"
    assert findings[0]["real_timer_cadence"]["cadence_s"] == 5


def test_multi_line_step_that_changes_directory_withholds(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, runner="jest", shape="cd-printed-file")
    assert findings == []


def _timings(runner, shape):
    if runner == "pytest":
        text = _TIMINGS.read_text(encoding="utf-8")
        if shape == "irregular":
            text = text.replace("10.03s", "11.31s").replace("5.02s", "6.19s").replace("5.01s", "4.62s")
        elif shape == "missing-summary":
            text = "\n".join(text.splitlines()[:-1])
        elif shape == "separate-suites":
            header, *rows, footer = text.splitlines()
            text = "\n".join(line for row in rows for line in (header, row, footer))
        elif shape == "unsafe-path":
            text = text.replace("tests/test_heartbeat.py", "../../test_heartbeat.py")
        return "pytest --durations=0", text
    if runner == "bun":
        output = (
            "bun test v1.5.0 (1234567)\n\n"
            "tests/heartbeat.test.ts:\n"
            "(pass) first event [5010.00ms]\n"
            "(pass) lease expires [5020.00ms]\n"
            "(pass) two events [10030.00ms]\n\n"
            "3 pass\n0 fail\nRan 3 tests across 1 file. [20.20s]\n"
        )
        if shape == "gha-groups":
            output = output.replace("tests/heartbeat.test.ts:\n", "##[group]tests/heartbeat.test.ts:\n")
            output = output.replace("[10030.00ms]\n\n", "[10030.00ms]\n\n##[endgroup]\n\n")
        return "bun test", output.replace("0 fail", "1 fail") if shape == "failed" else output
    command = "jest --json" if runner == "jest" else "vitest run --reporter=json"
    report = json.dumps({"success": True, "numTotalTests": 3, "testResults": [{
        "name": "/ci-checkout/tests/heartbeat.test.ts",
        "assertionResults": [
            {"title": title, "fullName": title, "status": "passed", "duration": ms}
            for title, ms in (("first", 5010), ("lease", 5020), ("two events", 10030))
        ],
    }]})
    if shape in ("printed-file", "cd-printed-file"):
        # Jest writes the report with --outputFile; Vitest 5's JSON reporter writes
        # .vitest/json/output.json by default and prints only where it wrote it.
        written = "results.json" if runner == "jest" else ".vitest/json/output.json"
        run = f"jest --json --outputFile={written}" if runner == "jest" else command
        lines = [run, f"cat {written}"]
        if shape == "cd-printed-file":
            lines.insert(0, "cd tests")
        return "\n".join(lines), f"JSON report written to /ci-checkout/{written}\n{report}"
    return command, report


def _replay(tmp_path, monkeypatch, *, runner="pytest", shape=""):
    fixture = tmp_path / "timer-cadence"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    tests = fixture / "tests"
    tests.mkdir()
    (tests / "test_heartbeat.py").write_text(
        "from heartbeat import LEASE_INTERVAL_S\n\n"
        "def test_first_event():\n    assert LEASE_INTERVAL_S > 0\n", encoding="utf-8")
    (fixture / "heartbeat.py").write_text("LEASE_INTERVAL_S = 5\n", encoding="utf-8")
    (tests / "heartbeat.test.ts").write_text(
        'import { HEARTBEAT_INTERVAL_MS } from "../heartbeat";\n', encoding="utf-8")
    (fixture / "heartbeat.ts").write_text(
        "export const HEARTBEAT_INTERVAL_MS = 5_000;\n", encoding="utf-8")
    command, output = _timings(runner, shape)
    workflow = fixture / "workflows" / "ci.yml"
    script = command.splitlines()
    block = command if len(script) == 1 else "|\n" + "".join(f"          {line}\n" for line in script)
    workflow.write_text(workflow.read_text().replace("make test-32", block.rstrip("\n")))
    response = fixture / "responses.json"
    data = json.loads(response.read_text())
    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            step, = job["steps"]
            step["name"] = "Run " + script[0]
            timestamp = step["started_at"]
            lines = [f"##[group]Run {script[0]}", *script, "shell: /usr/bin/bash -e {0}",
                     "##[endgroup]", *output.splitlines()]
            data["logs"][str(job["id"])] = "\n".join(f"{timestamp} {line}" for line in lines)
    response.write_text(json.dumps(data))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.ok and not check.skipped] == []
    return [row for row in doc["findings"] if row.get("real_timer_cadence")], report
