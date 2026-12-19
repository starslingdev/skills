"""Required checks disclose substantial secondary work without crediting a cause."""
from datetime import datetime, timedelta
import json
import shutil
from pathlib import Path

from test_e2e_fixture_set import FIXTURE_ROOT, bp, run_fixture, vr


def _replay(tmp_path, monkeypatch, *, external=False, large_fourth=False,
            third="Run eslint .", third_s=30):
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
                                  (third, third_s),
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
        f"      - run: {third[len('Run '):]}\n      - run: echo tiny diagnostics\n"))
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
    assert "Run eslint ." in rows[1] and "30s" in rows[1]
    assert "Hypothesis" in rows[0] and "Experiment" in rows[0]
    assert all("saving" not in row for row in rows)


def test_unknown_required_set_does_not_add_observations(tmp_path, monkeypatch):
    _, report, _ = _replay(tmp_path, monkeypatch, external=True)
    assert "- **Unexplained duration**" not in report


def test_verifier_rejects_unsupported_causal_statement(tmp_path, monkeypatch):
    _, report, files = _replay(tmp_path, monkeypatch)
    needle = "Hypothesis: the cache state may change dependency install time."
    assert needle in report, "the report should show a testable hypothesis"
    mutated = report.replace(needle, needle + " This took longer because the cache missed.", 1)
    check = vr.check_secondary_step_observations(mutated, files / "findings.json")
    assert not check.ok and "claims a cause" in check.detail
    assert vr.check_secondary_step_observations(report, files / "findings.json").ok


def test_verifier_requires_a_hypothesis_and_its_experiment(tmp_path, monkeypatch):
    _, report, files = _replay(tmp_path, monkeypatch)
    mutated = report.replace(" Experiment: compare the same lockfile", " Then compare the same lockfile", 1)
    check = vr.check_secondary_step_observations(mutated, files / "findings.json")
    assert not check.ok and "lacks a hypothesis" in check.detail


def test_verifier_rejects_a_row_for_a_member_of_the_dominant_lever(tmp_path):
    findings = tmp_path / "findings.json"
    pole = _pole([("Run make test", "build", 300), ("Run npm ci", "install", 60),
                  ("Run cargo build", "build", 40)], "Run make test + 1 more build step", "build")
    findings.write_text(json.dumps({"required_checks": ["ci"], "required_checks_complete": True,
                                    "pr_critical_path": {"poles": [pole]}}))
    hypothesis, experiment = vr._VR_SECONDARY_STEP_WORDING[0]
    tail = f" Hypothesis: {hypothesis} Experiment: {experiment}"
    ok = f"- **Unexplained duration** `Run npm ci` takes 60s at p50 (15% of the job p50).{tail}"
    lever = f"- **Unexplained duration** `Run cargo build` takes 40s at p50 (10% of the job p50).{tail}"
    assert vr.check_secondary_step_observations(ok, findings).ok
    assert not vr.check_secondary_step_observations(lever, findings).ok


def test_fourth_step_stays_out_even_when_above_floor(tmp_path, monkeypatch):
    _, report, _ = _replay(tmp_path, monkeypatch, large_fourth=True)
    rows = [line for line in report.splitlines() if line.startswith("- **Unexplained duration**")]
    assert len(rows) == 2
    assert all("tiny diagnostics" not in row for row in rows)


def _pole(steps, dominant_step, dominant_category):
    return {"check": "ci", "job_p50_s": float(sum(p for _n, _c, p in steps)),
            "dominant_step": dominant_step, "dominant_category": dominant_category,
            "steps": [{"step": n, "category": c, "p50_s": float(p)} for n, c, p in steps]}


def test_member_of_the_dominant_aggregate_is_not_a_secondary_step(tmp_path, monkeypatch):
    # `Run cargo build` is a build step, so it is inside the dominant aggregate
    # (`Run make test-32 + 1 more build step`) the pole already drills.
    doc, report, _ = _replay(tmp_path, monkeypatch, third="Run cargo build")
    assert "Run make test-32 + 1 more build step" in json.dumps(doc)
    rows = [line for line in report.splitlines() if line.startswith("- **Unexplained duration**")]
    assert len(rows) == 1 and "Run pip install ./local" in rows[0]


def test_boilerplate_in_the_dominant_category_does_not_hide_the_lead():
    # The crown skips boilerplate: `Setup toolchain` leads the setup category even though
    # `Set up job` is longer, so the lead must not be rendered as a secondary step.
    pole = _pole([("Set up job", "setup", 120), ("Setup toolchain", "setup", 100),
                  ("Run npm ci", "install", 60), ("Run npm test", "test", 50)],
                 "Setup toolchain", "setup")
    rows = bp._secondary_step_observations(pole)
    assert all("Setup toolchain" not in row for row in rows), rows
    assert any("Set up job" in row for row in rows)


def test_step_below_five_percent_stays_out(tmp_path, monkeypatch):
    # 18s of a 388s job is 4.6%: inside the three longest steps, below the floor.
    _, report, _ = _replay(tmp_path, monkeypatch, third_s=18)
    rows = [line for line in report.splitlines() if line.startswith("- **Unexplained duration**")]
    assert len(rows) == 1 and "Run pip install ./local" in rows[0]


def test_verifier_rederives_the_printed_timing(tmp_path, monkeypatch):
    _, report, files = _replay(tmp_path, monkeypatch)
    needle = "takes 60s at p50 (15% of the job p50)"
    assert needle in report
    mutated = report.replace(needle, "takes 45s at p50 (11% of the job p50)", 1)
    checks = vr.run_checks(mutated, files / "report.md", files / "findings.json",
                           Path(__file__).resolve().parents[3])
    assert any(check.name == "secondary step observations" and not check.ok for check in checks)


def test_verifier_limits_mirror_the_renderer():
    assert vr._VR_SECONDARY_STEP_LIMIT == bp._SECONDARY_STEP_LIMIT
    assert vr._VR_SECONDARY_STEP_MIN_SHARE == bp._SECONDARY_STEP_MIN_SHARE


def test_verifier_rejects_a_cause_stated_as_the_hypothesis(tmp_path, monkeypatch):
    # Greptile #629: "caused this" names no banned phrase, so only the renderer's fixed
    # hypothesis wording may pass.
    _, report, files = _replay(tmp_path, monkeypatch)
    needle = "Hypothesis: the cache state may change dependency install time."
    mutated = report.replace(needle, "Hypothesis: cache misses caused this delay.", 1)
    check = vr.check_secondary_step_observations(mutated, files / "findings.json")
    assert not check.ok, check.detail


def test_verifier_wording_mirrors_the_renderer():
    for category in ("install", "build"):
        pole = _pole([("Run make test", "test", 300), ("Run step", category, 60)],
                     "Run make test", "test")
        [row, _blank] = bp._secondary_step_observations(pole)
        assert row.split(" Hypothesis: ", 1)[1] in {
            f"{hypothesis} Experiment: {experiment}"
            for hypothesis, experiment in vr._VR_SECONDARY_STEP_WORDING}
