"""The runner-minute cost guardrails bind whatever the timing source (issue #565).

The guardrails are: default reports recommend only net-neutral runner-minute
changes (`--bmf` opts in), the 5% runner-minute budget, and runner-size moves
held back. They live in the data pass and the renderer, so:

* a findings document whose timings came from `sling` goes through the SAME
  admission, budget and held-back logic as a `gh` one: the timing source only
  adds a labelled stamp, never a second path (the renders below differ only in
  the Timing source row);
* when neither pipeline runs (no sling, no gh, a partial hand analysis), SKILL.md
  tells the agent the rules still bind it;
* the phase-1 static-only continuation names the guardrails that mode loses.
"""
from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

import pytest

_SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SKILL / "scripts"))
sys.path.insert(0, str(_SKILL / "tests"))

import blocking_path as bp  # noqa: E402
import collect_runs as cr  # noqa: E402
import sling_source as ss  # noqa: E402

REPO = "demo/repo"


def _doc() -> dict:
    opt24 = {
        "id": "opt24-shard", "pattern": "OPT24", "severity": "HIGH",
        "title": "Long Test Job Without Sharding",
        "workflow_file": ".github/workflows/other.yml",
        "affected_jobs": ["slow-test"], "runner_min_saving": 0,
        "wall_clock_p50_s": 90.0,
    }
    opt83 = {
        "id": "opt83-added-cost", "pattern": "OPT83",
        "title": "Split independent checks",
        "workflow_file": ".github/workflows/ci.yml", "affected_jobs": ["test"],
        "runner_minute_effect": {"direction": "added_cost", "runner_min_per_run": 1.5},
        "independent_steps": {
            "kind": "opt83_separate_jobs", "job": "test", "yaml_job": "test",
            "ceiling_s": 90.0, "setup_s": 30.0, "moved_step": "integration tests",
            "steps": [{"step": "unit tests", "p50_s": 120.0},
                      {"step": "integration tests", "p50_s": 110.0}]},
    }
    return {
        "repo": REPO, "scanned_at": "2026-12-05T00:00:00Z",
        "pr_critical_path": {
            "sampled_pr_count": 10, "sample_target": 10, "sample_complete": True,
            "critical_path_check": "test", "critical_path_s": 300.0,
            "check_present_n_pr": 10,
            "checks": [
                {"name": "test", "p50_s": 300.0, "present_on": 10,
                 "workflow_file": ".github/workflows/ci.yml"},
                {"name": "slow-test", "p50_s": 180.0, "present_on": 10,
                 "workflow_file": ".github/workflows/other.yml"}],
            "populations": [[0.1, [["test", 300.0], ["slow-test", 180.0]]]
                            for _ in range(10)],
            "poles": [{"check": "test", "job": "test", "p50_s": 300.0,
                       "workflow_file": ".github/workflows/ci.yml",
                       "steps": [{"step": "unit tests", "category": "test",
                                  "p50_s": 120.0},
                                 {"step": "integration tests", "category": "test",
                                  "p50_s": 110.0}]}],
        },
        "findings": [opt24, opt83],
    }


class _Runner:
    """A signed-in sling that reads the repository (documented shapes only)."""

    def __call__(self, argv):
        cmd = argv[1]
        if cmd == "whoami":
            return 0, json.dumps({"identity": {"userId": "u"}})
        if cmd == "runs":
            return 0, json.dumps({"runs": [{"run_url":
                                            f"https://github.com/{REPO}/actions/runs/1"}]})
        if cmd == "top":
            return 0, json.dumps({"rows": [{"key": "CI", "repo": REPO,
                                            "p50_ms": 300000, "runner_minutes": 900}]})
        return 0, json.dumps({"level": "repo", "repo": REPO, "phases": [
            {"phase": "queue_wait", "label": "ubuntu-latest", "p50_ms": 1000}],
            "critical_path": {"path": ["test"], "runs": 10, "path_runs": 10}})


def _stamped(source: str) -> dict:
    doc = _doc()
    if source == "sling":
        cr._stamp_timing_sources(doc, cr.GhClient(), REPO,
                                 {".github/workflows/ci.yml": {"name": "CI"}},
                                 runner=_Runner(), which=lambda _n: "/bin/sling")
        assert doc["timing_sources"]["timing_source"] == "sling"
        assert "sling_timings" in doc
    else:
        cr._stamp_timing_sources(doc, cr.GhClient(), REPO, {},
                                 runner=_Runner(), which=lambda _n: None)
        assert doc["timing_sources"]["timing_source"] == "gh"
    return doc


def _without_timing_row(report: str) -> str:
    return "\n".join(ln for ln in report.splitlines()
                     if not ln.startswith("| Timing source |"))


def test_stamping_the_source_never_touches_findings_or_measurements():
    for source in ("sling", "gh"):
        doc = _stamped(source)
        bare = _doc()
        assert {k: v for k, v in doc.items()
                if k not in ("timing_sources", "sling_timings")} == bare


@pytest.mark.parametrize("bmf", [False, True])
def test_sling_and_gh_sourced_documents_render_identically_but_for_the_label(bmf):
    gh_report = bp.render(copy.deepcopy(_stamped("gh")), bmf=bmf)
    sling_report = bp.render(copy.deepcopy(_stamped("sling")), bmf=bmf)
    assert _without_timing_row(gh_report) == _without_timing_row(sling_report)
    if not bmf:
        # The added-minute levers (OPT24 sharding, OPT83 separate jobs) are held
        # back by default from BOTH sources.
        for report in (gh_report, sling_report):
            assert "enabled=false held=2" in report
            assert "OPT24" not in report


def test_runner_size_and_added_minute_findings_hold_back_from_either_source():
    opt81 = {"pattern": "OPT81", "faster_runner": {"half": "A2"}}
    opt24 = {"pattern": "OPT24", "runner_minute_effect": {
        "direction": "unsized", "reason": "the repeated setup floor is unavailable"}}
    for source in ("sling", "gh"):
        doc = _stamped(source)
        doc["findings"] += [opt81, opt24]
        assert [bp._bmf_held_back(f) for f in doc["findings"][-2:]] == [True, True]


def test_minute_budget_admits_the_same_set_from_either_source():
    reports = {s: bp.render(copy.deepcopy(_stamped(s)), minute_budget=5.0)
               for s in ("sling", "gh")}
    assert _without_timing_row(reports["sling"]) == _without_timing_row(reports["gh"])


# --- SKILL.md ------------------------------------------------------------------------

_SKILL_TEXT = (_SKILL / "SKILL.md").read_text(encoding="utf-8")


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_fallback_section_binds_the_cost_rules_without_sling_or_gh():
    flat = _flat(_SKILL_TEXT)
    assert "**The cost rules bind every timing source.**" in flat
    for rule in ("only net-neutral runner-minute changes by default",
                 "the 5% runner-minute budget",
                 "runner-size changes held back unless priced",
                 "ask the owner before anything that adds cost"):
        assert rule in flat, rule
    assert "partial hand analysis" in flat


def test_static_only_gate_names_the_guardrails_it_loses():
    flat = _flat(_SKILL_TEXT)
    assert ("static-only loses the measured cost guardrails (the net-neutral "
            "certificate, the 5% budget and the held-back list)") in flat


def test_skill_names_the_sling_first_timing_source():
    flat = _flat(_SKILL_TEXT)
    assert "`sling`" in flat and "Timing source" in flat
