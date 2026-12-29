"""A timing cluster offers a lead to confirm in the tests' source."""

import json
from pathlib import Path
import shutil

import pytest

from detectors.opt19_test_timer_cadence import (
    TimedTest, _clusters, _json_sets, _pytest_sets, _source_sites, _test_path)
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
    assert "Possible interval in the test or a direct import" in report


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


def test_replayed_test_results_do_not_make_a_cadence_finding(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, shape="replayed")
    assert findings == []


def test_test_names_from_the_log_are_redacted(tmp_path, monkeypatch):
    token = "ghp_" + "A1b2C3d4E5" * 4
    findings, report = _replay(tmp_path, monkeypatch, runner="jest", shape=f"title:{token}")
    assert len(findings) == 1
    assert token not in json.dumps(findings) and token not in report


_DURATIONS_HEADER = "=" * 10 + " slowest durations " + "=" * 10


@pytest.mark.parametrize("summary", [
    "==== 3 passed, 1 failed in 20.20s ====",
    "==== 3 passed, 1 xfailed in 20.20s ====",
    "==== 3 passed, 1 error in 20.20s ====",
    "==== no tests ran in 0.01s ====",
])
def test_pytest_durations_need_a_clean_executed_summary(summary):
    rows = ["5.01s call tests/t.py::a", "5.02s call tests/t.py::b", "10.03s call tests/t.py::c"]
    assert list(_pytest_sets([_DURATIONS_HEADER, *rows, summary])) == []
    assert [len(found) for found in _pytest_sets(
        [_DURATIONS_HEADER, *rows, "==== 3 passed in 20.20s ===="])] == [3]


def test_pytest_setup_and_teardown_rows_are_not_test_calls():
    rows = list(_pytest_sets([_DURATIONS_HEADER, "5.01s setup tests/t.py::a",
                              "5.02s teardown tests/t.py::b", "10.03s call tests/t.py::c",
                              "==== 3 passed in 20.20s ===="]))
    assert rows == [[TimedTest("tests/t.py", "c", 10.03)]]


def test_json_report_keeps_only_passed_cases_of_a_successful_run():
    def report(success, status):
        return json.dumps({"success": success, "testResults": [{"name": "t.test.ts", "assertionResults": [
            {"fullName": "a", "status": "passed", "duration": 5010},
            {"fullName": "b", "status": status, "duration": 5020}]}]})
    assert [len(rows) for rows in _json_sets([report(True, "passed")])] == [2]
    assert [len(rows) for rows in _json_sets([report(True, "failed")])] == [1]
    assert list(_json_sets([report(False, "passed")])) == []


@pytest.mark.parametrize("seconds", [
    (5.01, 5.02, 5.03),        # one interval, no longer multiple
    (5.01, 10.02),             # two tests
    (5.01, 5.12, 10.03),       # one row 120ms off the interval
    (0.97, 2.01, 3.02),        # the one-interval row is under a second
])
def test_clusters_need_three_aligned_tests_and_a_longer_multiple(tmp_path, seconds):
    (tmp_path / "t.py").write_text("", encoding="utf-8")
    rows = [TimedTest("t.py", f"test_{index}", value) for index, value in enumerate(seconds)]
    assert list(_clusters(rows, tmp_path, tmp_path)) == []
    aligned = [TimedTest("t.py", f"test_{index}", value)
               for index, value in enumerate((5.01, 5.02, 10.03))]
    assert [(cadence, len(found)) for _, cadence, found in _clusters(aligned, tmp_path, tmp_path)] == [(5, 3)]


def test_clusters_count_each_test_name_once(tmp_path):
    (tmp_path / "t.py").write_text("", encoding="utf-8")
    rows = [TimedTest("t.py", "test_a", 5.01), TimedTest("t.py", "test_a", 5.02),
            TimedTest("t.py", "test_b", 10.03)]
    assert list(_clusters(rows, tmp_path, tmp_path)) == []


def test_test_paths_stay_unambiguous_and_never_climb(tmp_path):
    for relative in ("tests/t.py", "pkg/tests/t.py"):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text("", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    assert _test_path(tmp_path, tmp_path / "sub", "../tests/t.py") is None
    assert _test_path(tmp_path, tmp_path, "/runner/pkg/tests/t.py") is None
    assert _test_path(tmp_path, tmp_path, "/runner/work/other/t.py") is None
    assert _test_path(tmp_path, tmp_path, "tests/t.py") == (tmp_path / "tests/t.py").resolve()


def test_source_sites_name_only_timed_constants_of_the_observed_size(tmp_path):
    test = tmp_path / "t.test.ts"
    test.write_text("\n".join((
        "const RETRY_COUNT_MS = 5000;",       # not a timer name
        "const HEARTBEAT_INTERVAL = 5;",      # no unit
        "const POLL_INTERVAL_MS = 3000;",     # another size
        "const LEASE_TIMEOUT_MS = 5_000;",
    )) + "\n", encoding="utf-8")
    assert _source_sites(tmp_path, test, 5) == [
        {"file": "t.test.ts", "line": 4, "name": "LEASE_TIMEOUT_MS"}]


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
        elif shape == "replayed":
            text = "\n".join(f"web:test: cache hit, replaying logs {n:016x}" for n in range(3)) + "\n" + text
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
            for title, ms in ((shape[len("title:"):] if shape.startswith("title:") else "first", 5010),
                              ("lease", 5020), ("two events", 10030))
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


def test_fractional_cadence_matches_a_direct_import(tmp_path):
    test_file = tmp_path / "test_heartbeat.py"
    test_file.write_text("from heartbeat import LEASE_INTERVAL_S\n", encoding="utf-8")
    (tmp_path / "heartbeat.py").write_text("LEASE_INTERVAL_S = 1.5\n", encoding="utf-8")
    rows = [TimedTest(test_file.name, f"case_{i}", seconds)
            for i, seconds in enumerate((1.51, 1.52, 3.03))]
    cluster = next(iter(_clusters(rows, tmp_path, tmp_path)), None)
    assert cluster is not None, "fractional timer intervals must remain eligible"
    path, cadence, matched = cluster
    assert cadence == 1.5
    assert len(matched) == len(rows)
    assert _source_sites(tmp_path, path, cadence) == [
        {"file": "heartbeat.py", "line": 1, "name": "LEASE_INTERVAL_S"}]
