"""A `needs:` chain member's floor note is bounded by the chain headroom.

The live better-auth audit (hosted eval case 1, 2026-12-21) rendered the
chain member `Integration test` (stage 1/2 of `Integration test` → `e2e`)
with "up to **~23s** on the sampled PRs where this check gates", while the
stamped chain facts put the chain headroom (median per-PR chain_s −
runner_up_s) at ~6s. verify_report cell 3d failed the report.

Cause: `_floor_note`'s exact per-PR floor branch runs before the chain-member
branch and did not exclude chain members. It measures each PR's saving down to
the longest OTHER check on that PR, which counts the serial `needs:` partner
(`e2e`) as a concurrent sibling. The docstring's contract is that a chain
member renders the chain-stage story, and that a member whose note the
aggregate guards suppress stays suppressed (cell 7). The member reached the
per-PR branch only because a slower universal sibling (`test (22.x)`) put the
aggregate binding floor above its P50, the case where the note is suppressed.

The fixture mirrors that shape with synthetic names and numbers.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(_SCRIPTS))

import blocking_path as bp  # noqa: E402

_VERIFY = Path(__file__).resolve().parent / "verify_report.py"

_WF_E2E = ".github/workflows/e2e.yml"
_WF_CI = ".github/workflows/ci.yml"


def _vr():
    spec = importlib.util.spec_from_file_location(
        "ci_speedup_verify_report_chain_member_floor", _VERIFY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ci_speedup_verify_report_chain_member_floor"] = mod
    spec.loader.exec_module(mod)
    return mod


def _doc() -> dict:
    """`Integration test` → `e2e` chain (100s + 48s) beside a universal 150s
    `test (22.x)`. Chain headroom per PR is 6s. On one PR `Integration test`
    ran 130s and finished last ahead of a 107s `test (22.x)`, so the
    concurrent-sibling arithmetic (130 − 107) would claim 23s, while the
    aggregate floor (`test (22.x)` at 150s) sits above the member's P50."""
    n = 20
    facts = [{"sha": f"s{i}", "chain": ["Integration test", "e2e"],
              "member_spans_s": {"Integration test": 100.0, "e2e": 48.0},
              "chain_s": 148.0, "co_longest_n": 1, "runner_up_s": 142.0,
              "chain_win_s": 6.0, "makespan_s": 150.0} for i in range(n)]
    populations = [[0.05, [["Integration test", 100.0], ["e2e", 48.0],
                           ["test (22.x)", 150.0]]] for _ in range(n - 1)]
    populations.append([0.05, [["Integration test", 130.0], ["e2e", 48.0],
                               ["test (22.x)", 107.0]]])
    checks = [
        {"name": "test (22.x)", "p50_s": 150.0, "present_on": n, "pole_n": n - 1,
         "workflow_file": _WF_CI},
        {"name": "Integration test", "p50_s": 100.0, "present_on": n, "pole_n": 1,
         "workflow_file": _WF_E2E},
        {"name": "e2e", "p50_s": 48.0, "present_on": n, "pole_n": 0,
         "workflow_file": _WF_E2E},
    ]
    poles = [
        {"check": "test (22.x)", "p50_s": 150.0, "workflow_file": _WF_CI,
         "job": "test", "dominant_step": "Test", "dominant_p50_s": 120.0,
         "steps": [{"step": "Test", "category": "test", "p50_s": 120.0}]},
        {"check": "Integration test", "p50_s": 100.0, "workflow_file": _WF_E2E,
         "job": "integration", "dominant_step": "Integration", "dominant_p50_s": 70.0,
         "steps": [{"step": "Integration", "category": "test", "p50_s": 70.0}]},
    ]
    return {
        "repo": "o/r", "scanned_at": "2026-12-21T00:00:00Z",
        "data_sources": {"runs_sampled": 100, "jobs_sampled": 300, "workflows_analyzed": 2},
        "pr_critical_path": {
            "sampled_pr_count": n, "sample_target": n, "sample_complete": True,
            "critical_path_check": "test (22.x)", "critical_path_s": 150.0,
            "check_present_n_pr": n,
            "checks": checks, "poles": poles,
            "populations": populations,
            "population_check_runs_complete": [True] * n,
            "chain_facts": facts,
            "chain_summary": {"modal_chain": ["Integration test", "e2e"],
                              "chain_p50_s": 148.0, "chain_win_p50_s": 6.0,
                              "runner_up_p50_s": 142.0, "makespan_p50_s": 150.0,
                              "divergence_pct": -1.33, "modal_n": n, "n": n},
        },
        "findings": [],
    }


def _section(report: str, check: str) -> str:
    start = report.index(f"▸ `{check}`")
    end = report.find("\n## ", start)
    return report[start:end if end != -1 else len(report)]


def test_chain_member_floor_note_never_exceeds_the_chain_headroom(tmp_path: Path):
    doc = _doc()
    report = bp.render(doc)
    rp = tmp_path / "report.md"
    fp = tmp_path / "findings.json"
    rp.write_text(report, encoding="utf-8")
    fp.write_text(json.dumps(doc), encoding="utf-8")
    (tmp_path / "report.md.claims.json").write_text(
        json.dumps(bp._LAST_CLAIMS.to_json()), encoding="utf-8")

    check = _vr().check_headline_chain_matches_stamp(report, fp, rp)
    assert check.ok, check.detail

    member = _section(report, "Integration test")
    assert "gate chain" in member  # the member is drilled with its chain-stage role
    assert "on the sampled PRs where this check gates" not in member, member
    assert "up to **~23s**" not in member, member


def test_chain_member_floor_note_skips_the_concurrent_per_pr_split():
    pole = {"check": "Integration test", "p50_s": 100.0, "workflow_file": _WF_E2E,
            "_chain_member": {"win_s": 6.0, "stage": 1, "len": 2,
                              "label": "`Integration test` → `e2e`",
                              "members": ["Integration test", "e2e"]}}
    candidates = [
        {"name": "Integration test", "p50_s": 100.0, "present_on": 20,
         "workflow_file": _WF_E2E},
        {"name": "e2e", "p50_s": 48.0, "present_on": 20, "workflow_file": _WF_E2E},
        {"name": "test (22.x)", "p50_s": 150.0, "present_on": 20, "workflow_file": _WF_CI},
    ]
    cp = _doc()["pr_critical_path"]
    pole["_per_pr_floor"] = bp._pole_per_pr_floor(cp, "Integration test")
    pole["_cooccur"], pole["_gating_n"] = bp._pole_cooccurrence(cp, "Integration test")
    assert pole["_per_pr_floor"]["max_saving_s"] == 23.0
    # A slower universal sibling suppresses the note (cell 7); the per-PR
    # concurrent split must not bring it back for a serialized member.
    assert bp._floor_note(pole, candidates) == []
    # A non-member pole with the same evidence keeps the per-PR split.
    plain = {k: v for k, v in pole.items() if k != "_chain_member"}
    note = "\n".join(bp._floor_note(plain, candidates))
    assert "up to **~23s** on the sampled PRs where this check gates" in note
