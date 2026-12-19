"""Required checks disclose substantial secondary work without crediting a cause."""
from datetime import datetime, timedelta
import json
import shutil
from pathlib import Path

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture, vr


def _replay(tmp_path, monkeypatch, *, external=False, large_fourth=False):
    fixture = tmp_path / "secondary-steps"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    response = fixture / "responses.json"
    data = json.loads(response.read_text())
    if external:
        data["required_checks"] = []
    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            start = datetime.fromisoformat(job["started_at"])
            steps = []
            for name, seconds in (("Run make test-32", 288 if large_fourth else 300),
                                  ("Run pip install ./local", 60),
                                  ("Run cargo build", 30),
                                  ("Run tiny diagnostics", 22 if large_fourth else 10)):
                end = start + timedelta(seconds=seconds)
                steps.append({"name": name, "started_at": start.isoformat(),
                              "completed_at": end.isoformat(), "conclusion": "success"})
                start = end
            job["steps"] = steps
    response.write_text(json.dumps(data))
    workflow = fixture / "workflows" / "ci.yml"
    workflow.write_text(workflow.read_text().replace(
        "      - run: make test-32\n",
        "      - run: make test-32\n      - run: pip install ./local\n"
        "      - run: cargo build\n      - run: echo tiny diagnostics\n"))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.ok and not check.skipped] == []
    files = scratch / fixture.name
    return doc, report, files


def test_secondary_steps_use_required_pole_timings(tmp_path, monkeypatch):
    _, report, _ = _replay(tmp_path, monkeypatch)
    rows = [line for line in report.splitlines() if line.startswith("- **Unexplained duration**")]
    assert len(rows) == 2, "report two secondary timings from the required check"
    assert "Run pip install ./local" in rows[0] and "60s" in rows[0] and "15%" in rows[0]
    assert "Run cargo build" in rows[1] and "30s" in rows[1]
    assert "Hypothesis" in rows[0] and "Experiment" in rows[0]
    assert all("saving" not in row for row in rows)


def test_unknown_required_set_does_not_add_observations(tmp_path, monkeypatch):
    _, report, _ = _replay(tmp_path, monkeypatch, external=True)
    assert "- **Unexplained duration**" not in report


def test_verifier_rejects_unsupported_causal_statement(tmp_path, monkeypatch):
    _, report, files = _replay(tmp_path, monkeypatch)
    needle = "Hypothesis: the cache state may change dependency install time."
    assert needle in report, "the report should show a testable hypothesis"
    mutated = report.replace(needle, "This took longer because the cache missed.", 1)
    report_path = files / "report.md"
    checks = vr.run_checks(mutated, report_path, files / "findings.json",
                           Path(__file__).resolve().parents[3])
    assert any(check.name == "secondary step observations" and not check.ok for check in checks)


def test_fourth_step_stays_out_even_when_above_floor(tmp_path, monkeypatch):
    _, report, _ = _replay(tmp_path, monkeypatch, large_fourth=True)
    rows = [line for line in report.splitlines() if line.startswith("- **Unexplained duration**")]
    assert len(rows) == 2
    assert all("tiny diagnostics" not in row for row in rows)
