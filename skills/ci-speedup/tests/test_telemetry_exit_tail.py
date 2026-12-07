"""OPT121 uses measured summaries and step ends on the drilled run."""

from datetime import datetime, timedelta
import json
import shutil

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture


@pytest.mark.parametrize("runner,summary", [
    ("pytest -q", ["================= 18 passed in 30.00s ================="]),
    ("pnpm vitest run", [" Test Files  2 passed (2)", " Tests  18 passed (18)",
                          " Duration 30s (transform 1s, tests 29s)"]),
    ("pnpm jest --ci", ["Test Suites: 2 passed, 2 total", "Tests: 18 passed, 18 total",
                         "Time: 30 s", "Ran all test suites."]),
    ("pytest -q", ["======= 18 passed, 2 warnings in 509.87s (0:08:29) ======="]),
])
def test_drilled_test_exit_tail_reports_both_timestamps(tmp_path, monkeypatch, runner, summary):
    findings, report = _replay(tmp_path, monkeypatch, runner, summary)
    assert len(findings) == 1, "expected an OPT121 finding from a timed test process exit tail"
    finding, = findings
    proof = finding["test_exit_tail"]
    assert proof["tail_s"] == 10
    assert proof["step_s"] == 40
    assert proof["exporter_warning"] is True
    assert proof["summary_at"] in report and proof["completed_at"] in report
    assert finding["runner_min_saving"] is None and finding["wall_clock_p50_s"] is None


@pytest.mark.parametrize("step_s,tail_s,case", [
    (40, 4, "under five seconds"),
    (80, 7, "under one tenth"),
    (40, 10, "unrelated output after tests"),
    (40, 10, "unrecognized summary"),
    (40, 10, "untimestamped summary"),
    (40, 10, "untimestamped work after tests"),
])
def test_insufficient_exit_tail_evidence_is_quiet(tmp_path, monkeypatch, step_s, tail_s, case):
    hits, _ = _replay(tmp_path, monkeypatch, "pytest -q", ["18 passed in 30.00s"],
                      step_s=step_s, tail_s=tail_s, case=case)
    assert hits == []


def test_five_second_ten_percent_boundary_is_a_lead_without_exporter_warning(tmp_path, monkeypatch):
    hits, report = _replay(tmp_path, monkeypatch, "pytest -q", ["18 passed in 45.00s"],
                           step_s=50, tail_s=5, case="no exporter warning")
    assert hits[0]["test_exit_tail"]["exporter_warning"] is False
    assert "cause is unclassified" in report


@pytest.mark.parametrize("env", [
    "OTEL_SDK_DISABLED: \"true\"",
    "OTEL_TRACES_EXPORTER: none",
    "DD_TRACE_ENABLED: \"false\"",
    "SENTRY_DSN: \"\"",
])
def test_disabled_exporter_without_warning_is_quiet(tmp_path, monkeypatch, env):
    hits, _ = _replay(tmp_path, monkeypatch, "pytest -q", ["18 passed in 30.00s"],
                      case="no exporter warning", env=env)
    assert hits == []


def _replay(tmp_path, monkeypatch, command, summary, *, step_s=40, tail_s=10, case="",
            env=None):
    fixture = tmp_path / "test-exit-tail"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    workflow = fixture / "workflows" / "ci.yml"
    text = workflow.read_text().replace("make test-32", command)
    if env is not None:
        text = text.replace("  t32:\n    needs: test\n", f"  t32:\n    needs: test\n    env:\n      {env}\n")
        assert env in text
    workflow.write_text(text)
    response_path = fixture / "responses.json"
    data = json.loads(response_path.read_text())

    def stamp(moment):
        return moment.isoformat().replace("+00:00", "Z")

    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            start = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
            end = start + timedelta(seconds=step_s)
            reported = end - timedelta(seconds=tail_s)
            job["completed_at"] = stamp(end)
            job["steps"][0].update(name=f"Run {command}", completed_at=stamp(end))
            # Keep the sampled job on the long pole while measuring a short test
            # step using the actual Jobs API step timestamps.
            job["started_at"] = stamp(start - timedelta(seconds=500))
            body = ["unrecognized test output"] if case == "unrecognized summary" else summary
            tail = [] if case == "no exporter warning" else [
                f"{stamp(end - timedelta(seconds=1))} ddtrace exporter failed to send traces: Connection refused"
            ]
            if case == "unrelated output after tests":
                tail.insert(0, f"{stamp(reported + timedelta(seconds=1))} Building deployment package")
            if case == "untimestamped work after tests":
                tail.insert(0, "Building deployment package")
            data["logs"][str(job["id"])] = "\n".join([
                f"{stamp(start)} ##[group]Run {command}",
                f"{stamp(start)} {command}",
                f"{stamp(start)} ##[endgroup]",
                *(line if case == "untimestamped summary" else f"{stamp(reported)} {line}" for line in body),
                *tail,
            ])
    response_path.write_text(json.dumps(data))
    scratch = tmp_path / "replay"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    return [row for row in doc["findings"] if row.get("pattern") == "OPT121"], report
