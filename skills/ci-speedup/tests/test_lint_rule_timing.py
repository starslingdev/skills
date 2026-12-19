"""Lint rule time uses the sampled step duration, not ESLint's relative column."""
import json
import shutil

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture


@pytest.mark.parametrize("shape", ["dominates", "relative-only", "two-tables", "no-profile",
                                   "oxlint-serial", "oxlint-parallel", "oxlint-no-profile"])
def test_eslint_rule_profile_from_one_sampled_step(tmp_path, monkeypatch, shape):
    fixture = tmp_path / "lint-rule-timing"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    workflow = fixture / "workflows" / "ci.yml"
    command = "npx eslint ." if shape == "no-profile" else "TIMING=1 npx eslint ."
    if shape.startswith("oxlint"):
        command = "npx oxlint ." if shape == "oxlint-no-profile" else (
            "npx oxlint --debug timings --threads 1 ." if shape == "oxlint-serial"
            else "npx oxlint --debug timings --threads 4 ."
        )
    workflow.write_text(workflow.read_text().replace("make test-32", command))
    response = fixture / "responses.json"
    data = json.loads(response.read_text())
    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            step, = job["steps"]
            step["name"] = "Run " + command
            timestamp = step["started_at"]
            amount = "220000.000" if shape != "relative-only" else "75000.000"
            table = ["Rule | Time (ms) | Relative", ":-----|----------:|--------:",
                     f"custom/large-pattern | {amount} | 78.0%",
                     "indent | 25000.000 | 12.0%"]
            if shape in ("oxlint-serial", "oxlint-parallel"):
                table = ["Rule timings:", "Rule  Time (ms)  Relative  Calls  Source",
                         "----  ---------  --------  -----  ------",
                         "eslint/no-unused-vars  220000.000  78.0%  100  native",
                         "eslint/no-debugger  25000.000  12.0%  100  native"]
            if shape in ("no-profile", "oxlint-no-profile"):
                table = []
            if shape == "two-tables":
                table *= 2
            lines = [f"##[group]Run {command}", command, "##[endgroup]", *table]
            data["logs"][str(job["id"])] = "\n".join(f"{timestamp} {line}" for line in lines)
    response.write_text(json.dumps(data))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.ok and not check.skipped] == []
    findings = [finding for finding in doc["findings"] if finding.get("pattern") == "OPT123"]
    if shape == "dominates":
        assert len(findings) == 1, "220 seconds of rule time dominates a 400-second ESLint step"
        assert findings[0]["lint_rule_timing"]["rule"] == "custom/large-pattern"
        assert findings[0]["runner_min_saving"] is None
        assert findings[0]["wall_clock_p50_s"] is None
        assert "55% of the captured ESLint step" in report
    elif shape == "oxlint-serial":
        assert len(findings) == 1, "native Oxlint rule time dominates a single-threaded step"
        assert findings[0]["lint_rule_timing"]["rule"] == "eslint/no-unused-vars"
        assert findings[0]["runner_min_saving"] is None
    else:
        assert findings == []
    if shape == "no-profile":
        assert "Set TIMING=1 on the existing ESLint invocation" in report
    if shape == "oxlint-no-profile":
        assert "Use Oxlint --debug timings" in report
