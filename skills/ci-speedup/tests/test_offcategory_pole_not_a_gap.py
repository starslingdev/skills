"""A pole whose only log-detector match was demoted off-category is not a coverage gap.

ARCHITECTURE §12.4b: a demoted pole is NOT treated as a coverage gap (a
detector DID match its log), so it never pulls an LLM gap-fill, and render
declines `--analysis` for it ("a log detector matched a secondary off-category
cause"). The waterfall still printed the open coverage-gap note ("matched no
known root-cause pattern - no drill-down available; this is a coverage gap"),
so verify_report demanded the gap-fill the renderer refuses. The live
better-auth audit (hosted eval case 1, 2026-12-21) hit this on
`e2e.yml ▸ Integration test`: `turbo-partial-cache` (a `build` fix) matched a
`test`-dominant pole, and no agent action could make the report pass.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(_SCRIPTS))

import blocking_path as bp  # noqa: E402

_VERIFY = Path(__file__).resolve().parent / "verify_report.py"


def _vr():
    spec = importlib.util.spec_from_file_location(
        "ci_speedup_verify_report_offcategory_gap", _VERIFY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ci_speedup_verify_report_offcategory_gap"] = mod
    spec.loader.exec_module(mod)
    return mod


def _doc(timeline_steps: bool = False) -> tuple[dict, dict]:
    """A `test`-dominant pole whose captured log also carries an uncached
    `eslint` run, so the `eslint-no-cache` (`scan`) leaf matches and demotes."""
    pole = {
        "check": "Run Checks", "p50_s": 308.0, "workflow_file": "ci.yml", "job": "Run Checks",
        "dominant_category": "test", "dominant_step": "Run Checks/Lint/Test/Build",
        "dominant_p50_s": 300.0, "dominant_share": 0.974, "job_p50_s": 308.0,
        "steps": [{"step": "Run Checks/Lint/Test/Build", "category": "test", "p50_s": 300.0},
                  {"step": "Set up job", "category": "setup", "p50_s": 8.0}],
    }
    doc = {"pr_critical_path": {
        "critical_path_check": "Run Checks", "critical_path_s": 308.0,
        "checks": [{"name": "Run Checks", "p50_s": 308.0, "present_on": 6, "pole_n": 6,
                    "workflow_file": "ci.yml"}],
        "check_present_n_pr": 6,
        "populations": [[0.05, [["Run Checks", 308.0]]] for _ in range(6)],
        "poles": [pole],
    }, "findings": []}
    logs = {"Run Checks": (
        "> nx run-many --target=lint\n"
        "$ eslint . --ext .ts,.tsx,.js\n"
        "> nx affected --target=test\n"
        "PASS  src/foo.spec.ts (312 tests) 41200ms\n")}
    return doc, logs


def _timeline() -> dict:
    return {"Run Checks": {"job_dur_s": 308.0, "steps": [
        {"name": "Set up job", "start_s": 0.0, "dur_s": 8.0},
        {"name": "Run Checks/Lint/Test/Build", "start_s": 8.0, "dur_s": 300.0}]}}


def _assert_not_a_dead_end(out: str) -> None:
    vr = _vr()
    gap = vr.check_no_root_cause_pole_is_gap_filled(out)
    assert gap.ok, gap.detail
    rca = vr.check_rca_hands_off_never_prescribes(out)
    assert rca.ok, rca.detail
    assert "ci-speedup:offcategory-leaf" in out  # the secondary observation still renders
    assert "Secondary observation" in out


def test_demoted_offcategory_pole_is_not_rendered_as_a_coverage_gap():
    doc, logs = _doc()
    _assert_not_a_dead_end(bp.render(doc, logs))


def test_demoted_offcategory_pole_with_a_drilled_timeline_is_not_a_coverage_gap():
    doc, logs = _doc()
    _assert_not_a_dead_end(bp.render(doc, logs, steps=_timeline()))


def test_a_true_coverage_gap_still_says_so():
    # Positive control: with no detector match at all the open gap note stays.
    doc, _ = _doc()
    out = bp.render(doc, {"Run Checks": "> nx affected --target=test\nPASS 41200ms\n"})
    assert "ci-speedup:offcategory-leaf" not in out
    assert not _vr().check_no_root_cause_pole_is_gap_filled(out).ok
