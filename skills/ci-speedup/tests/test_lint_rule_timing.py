"""Lint rule time uses the sampled step duration, not ESLint's relative column."""
import json
import shutil
from pathlib import Path

import pytest

import blocking_path as bp
import summary

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture


@pytest.mark.parametrize("shape", ["dominates", "named-step", "relative-only", "two-tables",
                                   "no-profile", "oxlint-serial", "oxlint-parallel",
                                   "oxlint-no-profile",
                                   # Each guard below withholds a table that cannot be read
                                   # against the step's wall time.
                                   "eslint-concurrency", "eslint-isolated-config",
                                   "rules-exceed-step", "duplicate-rule", "oxlint-js-plugin"])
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
        if shape == "oxlint-js-plugin":
            command = "npx oxlint --debug timings --threads 1 ."
    if shape == "eslint-concurrency":
        # ESLint merges worker-thread rule totals into one table.
        command = "TIMING=1 npx eslint --concurrency auto ."
    if shape == "eslint-isolated-config":
        command = "TIMING=1 npx eslint --no-config-lookup ."
    # GitHub shows a named step under its `name:` in the job timeline, while the
    # log group header still reads `Run <first script line>`.
    replacement = (f"name: Lint\n        run: {command}" if shape == "named-step"
                   else f"run: {command}")
    workflow.write_text(workflow.read_text().replace("run: make test-32", replacement))
    response = fixture / "responses.json"
    data = json.loads(response.read_text())
    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            step, = job["steps"]
            step["name"] = "Lint" if shape == "named-step" else "Run " + command
            timestamp = step["started_at"]
            amount = "220000.000" if shape != "relative-only" else "75000.000"
            table = ["Rule | Time (ms) | Relative", ":-----|----------:|--------:",
                     f"custom/large-pattern | {amount} | 78.0%",
                     "indent | 25000.000 | 12.0%"]
            if shape == "rules-exceed-step":
                # 300s + 150s of rule time cannot fit a 400-second single-thread step.
                table[2:] = ["custom/large-pattern | 300000.000 | 66.7%",
                             "indent | 150000.000 | 33.3%"]
            if shape == "duplicate-rule":
                table[3] = "custom/large-pattern | 25000.000 | 12.0%"
            if shape in ("oxlint-serial", "oxlint-parallel", "oxlint-js-plugin"):
                table = ["Rule timings:", "Rule  Time (ms)  Relative  Calls  Source",
                         "----  ---------  --------  -----  ------",
                         "eslint/no-unused-vars  220000.000  78.0%  100  native",
                         "eslint/no-debugger  25000.000  12.0%  100  native"]
            if shape == "oxlint-js-plugin":
                table[4] = "custom/slow  25000.000  12.0%  100  js-plugin"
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
    if shape in ("dominates", "named-step"):
        assert len(findings) == 1, "220 seconds of rule time dominates a 400-second ESLint step"
        assert findings[0]["lint_rule_timing"]["rule"] == "custom/large-pattern"
        assert findings[0]["runner_min_saving"] is None
        assert findings[0]["wall_clock_p50_s"] is None
        assert "55% of the captured ESLint step" in report
        _assert_observation_covers_pole(doc, findings)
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
        # Under GITHUB_ACTIONS, Oxlint picks its github formatter, which prints no
        # timing table; only the default formatter prints it.
        assert "--format default" in report


def _assert_observation_covers_pole(doc, findings):
    """With OPT123 as the pole's only catalog match, the pole is not a coverage gap."""
    bundle = doc["data_bundle"]
    logs_dir = Path(bundle["logs_dir"])
    logs, steps = {}, {}
    for key, entry in zip(summary._render_keys(bundle["logs"]), bundle["logs"]):
        if "=" not in key and entry.get("file"):
            logs[key] = (logs_dir / entry["file"]).read_text()
            steps[key] = json.loads((logs_dir / entry["steps_file"]).read_text())
    alone = {**doc, "findings": findings}
    assert "t32" not in [pole.get("job") for pole, *_ in bp._gap_poles(alone, logs)]
    report = bp.render(alone, logs, steps=steps, captured_at="2026-02-01")
    section = report.split("**Catalog observation", 1)[1].split("\n## ", 1)[0]
    assert "NO CATALOG PATTERN MATCHED" not in section
    assert "this is a coverage gap, not a clean job" not in section
    assert "no known root-cause pattern matched" not in section
    # The phase-4a LLM gap-fill is for poles no detector recognized.
    analysis = {"cause": "a slow rule", "breakdown": [["lint", "6m"]], "evidence": ["X"],
                "prompt": "REPO: repo\ndo the thing"}
    filled = bp.render(alone, logs, steps=steps, captured_at="2026-02-01",
                       analyses={key: analysis for key in logs})
    assert "LLM root-cause analysis" not in filled
