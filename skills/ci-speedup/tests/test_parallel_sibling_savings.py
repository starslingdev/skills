from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "scripts"
sys.path.insert(0, str(_SCRIPTS))

import blocking_path as bp  # noqa: E402
from wall_clock import WallClockContext, bound_measured_critical_path  # noqa: E402


def _verify_report():
    path = Path(__file__).with_name("verify_report.py")
    spec = importlib.util.spec_from_file_location("parallel_sibling_verify_report", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _population_result():
    populations = (
        *((0.05, (("pole", 600.0), ("shard-matrix", 690.0))) for _ in range(12)),
        *((0.05, (("pole", 600.0), ("next-check", 240.0))) for _ in range(8)),
    )
    ctx = WallClockContext(
        workflow=".github/workflows/ci.yml",
        pr_checks=populations[0][1],
        pr_check_populations=populations,
        own_check_names=frozenset({"pole"}),
        cluster_floor_lever=True,
    )
    return bound_measured_critical_path(500.0, ctx), populations


def _doc(reason: str, populations) -> dict:
    return {
        "repo": "example/project",
        "scanned_at": "2026-11-05T00:00:00Z",
        "data_sources": {"runs_sampled": 20, "jobs_sampled": 40,
                         "workflows_analyzed": 1},
        "pr_critical_path": {
            "sampled_pr_count": 20,
            "sample_target": 20,
            "sample_complete": True,
            "critical_path_check": "pole",
            "critical_path_s": 600.0,
            "check_present_n_pr": 20,
            "populations": [[share, [[name, duration] for name, duration in checks]]
                            for share, checks in populations],
            "checks": [
                {"name": "pole", "p50_s": 600.0, "present_on": 20,
                 "pole_n": 8, "workflow_file": ".github/workflows/ci.yml"},
                {"name": "shard-matrix", "p50_s": 690.0, "present_on": 12,
                 "pole_n": 12, "workflow_file": ".github/workflows/shards.yml"},
                {"name": "next-check", "p50_s": 240.0, "present_on": 8,
                 "pole_n": 0, "workflow_file": ".github/workflows/next.yml"},
            ],
            "poles": [{
                "check": "pole", "p50_s": 600.0,
                "workflow_file": ".github/workflows/ci.yml", "job": "pole",
                "dominant_step": "test", "dominant_p50_s": 500.0,
                "steps": [{"step": "test", "category": "test", "p50_s": 500.0}],
            }],
        },
        "findings": [{
            "id": "cluster", "pattern": "OPT73",
            "title": "Shared test step recurs across the cluster",
            "workflow_file": ".github/workflows/ci.yml",
            "affected_jobs": ["pole"],
            "evidence": "the `test` step recurs across the concurrent legs",
            "wall_clock_p50_s": 144.0,
            "wall_clock_uncapped_p50_s": 500.0,
            "wall_clock_derivation": [{
                "bound": "measured-critical-path", "from_s": 500.0,
                "to_s": 144.0, "reason": reason,
            }],
            "cluster_floor_lever": True,
            "cluster_legs_concurrent": True,
            "runner_min_saving": 100.0,
            "tier": 1,
            "realization": "direct",
        }],
    }


def _clock_seconds(value: str) -> float:
    match = re.fullmatch(r"(?:(\d+)h )?(?:(\d+)m )?(\d+)s", value.strip())
    assert match, value
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def test_parallel_sibling_saving_is_disclosed_per_sampled_pr(tmp_path):
    result, populations = _population_result()
    assert result.value == 144.0
    assert result.reason is not None
    assert "0 on 12 of 20 PRs where `shard-matrix` runs" in result.reason
    assert "up to 6m 00s on the other 8 of 20 PRs" in result.reason
    assert "maximum per-PR saving is 360s" in result.reason

    doc = _doc(result.reason, populations)
    report = bp.render(doc)
    bottom = next(line for line in report.splitlines() if "**Bottom line.**" in line)
    assert "0 on 12 of 20 PRs where `shard-matrix` runs" in report
    assert "up to 6m 00s on the other 8 of 20 PRs" in report
    rendered = re.search(r"biggest single measured win is \*\*~([^*]+)\*\*", bottom)
    assert rendered
    assert _clock_seconds(rendered.group(1)) <= 360.0

    findings_path = tmp_path / "findings.json"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    vr = _verify_report()
    checks = (
        vr.check_headline_cluster_lever_on_spine(report, findings_path),
        vr.check_headline_floor_presence_reconciled(report, findings_path),
    )
    assert all(check.ok for check in checks), [check.detail for check in checks]


def test_missing_sibling_observation_is_unknown_not_full_headroom():
    populations = (
        (0.5, (("pole", 600.0), ("known-floor", 240.0))),
        (0.5, (("pole", 600.0),)),
    )
    ctx = WallClockContext(
        pr_checks=populations[0][1],
        pr_check_populations=populations,
        own_check_names=frozenset({"pole"}),
    )
    result = bound_measured_critical_path(500.0, ctx)
    assert result.value == 180.0
    assert result.reason is not None
    assert "unknown on 1 of 2 PRs" in result.reason
    assert "up to 6m 00s on 1 of 2 PRs" in result.reason


def test_split_does_not_name_a_slow_check_that_misses_most_zero_saving_prs():
    pole = {
        "check": "pole", "p50_s": 600.0,
        "_cooccur": {"next-check": 8}, "_gating_n": 8,
    }
    candidates = [
        {"name": "pole", "p50_s": 600.0, "present_on": 20,
         "workflow_file": ".github/workflows/ci.yml"},
        {"name": "rare-slow", "p50_s": 690.0, "present_on": 4,
         "workflow_file": ".github/workflows/rare.yml"},
        {"name": "next-check", "p50_s": 240.0, "present_on": 8,
         "workflow_file": ".github/workflows/next.yml"},
    ]
    note = "\n".join(bp._floor_note(pole, candidates))
    assert "0 on 12 of 20 PRs where another check runs longer" in note
    assert "0 on 12 of 20 PRs where `rare-slow` runs" not in note


def test_measured_split_does_not_blame_one_check_for_unrelated_zero_saving_prs():
    populations = (
        *((0.1, (("pole", 600.0), ("blocker", 690.0))) for _ in range(2)),
        *((0.1, (("pole", 600.0), ("next-check", 240.0))) for _ in range(2)),
        *((0.1, (("other-path", 300.0),)) for _ in range(6)),
    )
    result = bound_measured_critical_path(500.0, WallClockContext(
        pr_checks=populations[0][1],
        pr_check_populations=populations,
        own_check_names=frozenset({"pole"}),
    ))
    assert result.reason is not None
    assert "0 on 8 of 10 PRs where another check runs longer" in result.reason
    assert "0 on 8 of 10 PRs where `blocker` runs" not in result.reason


def test_split_verification_does_not_bypass_presence_reconciliation(tmp_path):
    populations = (
        *((0.1, (("pole", 600.0), ("next-check", 240.0))) for _ in range(4)),
        *((0.1, (("other-path", 300.0),)) for _ in range(6)),
    )
    result = bound_measured_critical_path(500.0, WallClockContext(
        pr_checks=populations[0][1],
        pr_check_populations=populations,
        own_check_names=frozenset({"pole"}),
        cluster_floor_lever=True,
    ))
    assert result.reason is not None
    doc = _doc(result.reason, populations)
    cp = doc["pr_critical_path"]
    cp["sampled_pr_count"] = cp["sample_target"] = cp["check_present_n_pr"] = 10
    cp["checks"] = [
        {"name": "pole", "p50_s": 600.0, "present_on": 4, "pole_n": 4,
         "workflow_file": ".github/workflows/ci.yml"},
        {"name": "next-check", "p50_s": 240.0, "present_on": 4, "pole_n": 0,
         "workflow_file": ".github/workflows/next.yml"},
        {"name": "other-path", "p50_s": 300.0, "present_on": 6, "pole_n": 6,
         "workflow_file": ".github/workflows/other.yml"},
    ]
    doc["findings"][0]["wall_clock_p50_s"] = result.value
    doc["findings"][0]["wall_clock_derivation"][0]["to_s"] = result.value
    report = bp.render(doc)
    assert "Per-PR split:" in report
    reconciliation = ("ran on only 4/10 sampled PRs, so a typical PR finishes in "
                      "5m 00s")
    assert reconciliation in report
    report = report.replace(reconciliation, "")
    findings_path = tmp_path / "missing-presence-findings.json"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    check = _verify_report().check_headline_floor_presence_reconciled(
        report, findings_path)
    assert not check.ok, check.detail


def test_split_renderer_and_verifier_keep_absence_generic_with_same_floor_name(tmp_path):
    populations = (
        *((0.1, (("pole", 600.0), ("blocker", 690.0))) for _ in range(2)),
        *((0.1, (("blocker", 300.0),)) for _ in range(6)),
        *((0.1, (("pole", 600.0), ("next-check", 240.0))) for _ in range(2)),
    )
    result = bound_measured_critical_path(500.0, WallClockContext(
        pr_checks=populations[0][1],
        pr_check_populations=populations,
        own_check_names=frozenset({"pole"}),
        cluster_floor_lever=True,
    ))
    assert result.reason is not None
    assert "0 on 8 of 10 PRs where another check runs longer" in result.reason
    doc = _doc(result.reason, populations)
    cp = doc["pr_critical_path"]
    cp["sampled_pr_count"] = cp["sample_target"] = cp["check_present_n_pr"] = 10
    cp["checks"] = [
        {"name": "pole", "p50_s": 600.0, "present_on": 4, "pole_n": 2,
         "workflow_file": ".github/workflows/ci.yml"},
        {"name": "blocker", "p50_s": 300.0, "present_on": 8, "pole_n": 8,
         "workflow_file": ".github/workflows/blocker.yml"},
        {"name": "next-check", "p50_s": 240.0, "present_on": 2, "pole_n": 0,
         "workflow_file": ".github/workflows/next.yml"},
    ]
    doc["findings"][0]["wall_clock_p50_s"] = result.value
    doc["findings"][0]["wall_clock_derivation"][0]["to_s"] = result.value
    report = bp.render(doc)
    assert "slowest check a typical PR waits on" in report, report
    assert "Per-PR split: 0 on 8 of 10 PRs where another check runs longer" in report
    findings_path = tmp_path / "target-absence-findings.json"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    check = _verify_report().check_headline_floor_presence_reconciled(
        report, findings_path)
    assert check.ok and not check.skipped, check.detail


def _varying_floor_report(tmp_path: Path):
    populations = (
        *((0.05, (("pole", 600.0), ("shard-matrix", 690.0))) for _ in range(12)),
        *((0.05, (("pole", 600.0), ("next-check", 590.0))) for _ in range(8)),
    )
    ctx = WallClockContext(
        pr_checks=populations[0][1],
        pr_check_populations=populations,
        own_check_names=frozenset({"pole"}),
        cluster_floor_lever=True,
    )
    result = bound_measured_critical_path(500.0, ctx)
    assert result.value == 4.0 and result.reason is not None
    assert "maximum per-PR saving is 10s" in result.reason
    doc = _doc(result.reason, populations)
    doc["findings"][0]["wall_clock_p50_s"] = result.value
    doc["findings"][0]["wall_clock_derivation"][0]["to_s"] = result.value
    report = bp.render(doc)
    findings_path = tmp_path / "varying-floor-findings.json"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    return report, findings_path


def test_headline_never_exceeds_varying_per_pr_maximum(tmp_path):
    report, _findings_path = _varying_floor_report(tmp_path)
    bottom = next(line for line in report.splitlines() if "**Bottom line.**" in line)
    rendered = re.search(r"biggest single measured win is \*\*~([^*]+)\*\*", bottom)
    assert rendered
    assert _clock_seconds(rendered.group(1)) <= 10.0


def test_verifiers_actually_validate_the_varying_per_pr_split(tmp_path):
    report, findings_path = _varying_floor_report(tmp_path)
    vr = _verify_report()
    checks = (
        vr.check_headline_cluster_lever_on_spine(report, findings_path),
        vr.check_headline_floor_presence_reconciled(report, findings_path),
    )
    assert all(check.ok and not check.skipped for check in checks), [
        {"ok": check.ok, "skipped": check.skipped, "detail": check.detail}
        for check in checks
    ]


def test_split_denominator_includes_sampled_prs_where_the_pole_did_not_run():
    populations = (
        *((0.1, (("pole", 600.0), ("next-check", 240.0))) for _ in range(4)),
        *((0.1, (("pole", 600.0), ("blocker", 690.0))) for _ in range(2)),
        *((0.1, (("other-path", 300.0),)) for _ in range(4)),
    )
    result = bound_measured_critical_path(500.0, WallClockContext(
        pr_checks=populations[0][1],
        pr_check_populations=populations,
        own_check_names=frozenset({"pole"}),
    ))
    doc = _doc(result.reason or "", populations)
    cp = doc["pr_critical_path"]
    cp["sampled_pr_count"] = cp["sample_target"] = cp["check_present_n_pr"] = 10
    cp["checks"] = [
        {"name": "pole", "p50_s": 600.0, "present_on": 6,
         "pole_n": 4, "workflow_file": ".github/workflows/ci.yml"},
        {"name": "blocker", "p50_s": 690.0, "present_on": 2,
         "pole_n": 2, "workflow_file": ".github/workflows/blocker.yml"},
        {"name": "next-check", "p50_s": 240.0, "present_on": 4,
         "pole_n": 0, "workflow_file": ".github/workflows/next.yml"},
        {"name": "other-path", "p50_s": 300.0, "present_on": 4,
         "pole_n": 4, "workflow_file": ".github/workflows/other.yml"},
    ]
    report = bp.render(doc)
    split = next(line for line in report.splitlines() if "Per-PR split:" in line)
    assert "0 on 6 of 10 PRs" in split
    assert "up to 6m 00s on the other 4 of 10 PRs" in split


def test_matrix_shared_fix_counts_prs_where_a_different_leg_wins():
    populations = (
        *((0.1, (("unit (a)", 600.0), ("unit (b)", 590.0), ("lint", 240.0)))
          for _ in range(5)),
        *((0.1, (("unit (a)", 590.0), ("unit (b)", 600.0), ("lint", 240.0)))
          for _ in range(5)),
    )
    doc = _doc("matrix shared fix", populations)
    cp = doc["pr_critical_path"]
    cp["sampled_pr_count"] = cp["sample_target"] = cp["check_present_n_pr"] = 10
    cp["critical_path_check"] = "unit (a)"
    cp["critical_path_s"] = 600.0
    cp["checks"] = [
        {"name": "unit (a)", "p50_s": 600.0, "present_on": 10,
         "pole_n": 5, "workflow_file": ".github/workflows/ci.yml"},
        {"name": "unit (b)", "p50_s": 600.0, "present_on": 10,
         "pole_n": 5, "workflow_file": ".github/workflows/ci.yml"},
        {"name": "lint", "p50_s": 240.0, "present_on": 10,
         "pole_n": 0, "workflow_file": ".github/workflows/lint.yml"},
    ]
    cp["poles"] = [{
        "check": "unit (a)", "p50_s": 600.0,
        "workflow_file": ".github/workflows/ci.yml", "job": "unit",
        "dominant_step": "test", "dominant_p50_s": 500.0,
        "steps": [{"step": "test", "category": "test", "p50_s": 500.0}],
    }]
    doc["findings"] = []
    report = bp.render(doc)
    matrix_note = next(line for line in report.splitlines()
                       if "change that speeds *every* leg at once" in line)
    assert "up to 6m 00s on 10 of 10 PRs" in matrix_note
    assert "0 on 5 of 10 PRs" not in matrix_note


# The better-auth/better-auth shape (live eval, 2026-12-05): `e2e.yml` holds a
# plain job named `Integration test` AND a matrix job named
# `${{ matrix.packages }} Integration Test`. OPT25 groups the matrix legs by
# their shared suffix, so its `affected_jobs` is the family label
# `Integration Test`, which differs from the plain job only by case.
_E2E = ".github/workflows/e2e.yml"
_PRISMA = "@better-auth-test/prisma-adapter Integration Test"
_CHAIN_BOTTOM = (
    "> **Bottom line.** Long pole 1, `prisma-adapter Integration Test`, has P50 "
    "**3m 15s**. A typical PR waits **3m 49s** for the `prisma-adapter Integration "
    "Test` → `e2e` chain to finish - the members run in sequence, so fixing the "
    "whole chain is worth up to **~{win}** of merge wait before the next-longest "
    "competing path gates instead (median of the per-PR headroom; per-member "
    "headroom varies - see the drill-downs below).")
_SINGLE_BOTTOM = (
    "> **Bottom line.** A typical PR waits **3m 15s** for all checks to finish. "
    "The biggest single measured win is **~{win}** off the slowest fixable check, "
    "`prisma-adapter Integration Test`.")


def _homonym_matrix_split(bottom: str, *, prisma_s: float = 195.0):
    """Report text, `pr_critical_path` and findings for the homonym shape.

    The plain `Integration test` check runs 3s behind the prisma leg, while
    the prisma leg runs `prisma_s - 161` ahead of its slowest real sibling.
    Both poles' rendered splits are in the report, so only the bound on the
    Bottom-line win decides the verdict.
    """
    populations = [
        [0.1, [[_PRISMA, prisma_s], ["Integration test", 192.0], ["typecheck", 161.0]]]
        for _ in range(10)
    ]
    prisma_gap = bp._clock(prisma_s - 192.0)
    report = "\n".join([
        bottom,
        "",
        "## 🟠 Long pole 1: `e2e.yml` ▸ `prisma-adapter Integration Test` - 3m 15s",
        f"Per-PR split: up to {prisma_gap} on 10 of 10 PRs.",
        "## 🟠 Long pole 2: `e2e.yml` ▸ `Integration test` - 3m 12s",
        "Per-PR split: 0 on 10 of 10 PRs where `prisma-adapter Integration Test` runs.",
    ])
    cp = {
        "critical_path_check": _PRISMA,
        "populations": populations,
        "population_check_runs_complete": [True] * 10,
        "checks": [
            {"name": _PRISMA, "p50_s": prisma_s, "present_on": 10, "workflow_file": _E2E},
            {"name": "Integration test", "p50_s": 192.0, "present_on": 10,
             "workflow_file": _E2E},
            {"name": "typecheck", "p50_s": 161.0, "present_on": 10,
             "workflow_file": ".github/workflows/ci.yml"},
        ],
        # Per PR: the chain (prisma leg then the `e2e` gate job) against the
        # next-longest competing path. Median headroom: 34s.
        "chain_facts": [
            {"chain": [_PRISMA, "e2e"], "chain_s": 229.0, "runner_up_s": 195.0,
             "member_spans_s": {_PRISMA: 195.0, "e2e": 34.0}}
            for _ in range(10)
        ],
    }
    data = {
        "pr_critical_path": cp,
        "workflow_job_graph": {_E2E: {
            "integration": {"name": "Integration test"},
            "adapter-integration": {"name": "${{ matrix.packages }} Integration Test",
                                    "matrix": True},
        }},
        "findings": [{
            "id": "opt25", "pattern": "OPT25", "workflow_file": _E2E,
            "affected_jobs": ["Integration Test"], "wall_clock_p50_s": 33.5,
        }],
    }
    return report, cp, data


def test_chain_bottom_line_is_bounded_by_chain_headroom_not_a_homonym_check():
    """A chain Bottom line sizes the whole `needs:` chain against the next
    competing path. Its bound is that chain headroom (median per-PR
    `chain_s - runner_up_s`), never one check's per-PR sibling floor, and never
    a finding that only happens to sit within 0.5s of it. Live miss
    2026-12-05: the verifier bound ~34s to the plain `Integration test` check
    (3s of headroom) through OPT25's case-folded family label, stayed red, and
    the close correctly dropped the save option."""
    vr = _verify_report()
    report, cp, data = _homonym_matrix_split(_CHAIN_BOTTOM.format(win="34s"))
    check = vr._verify_per_pr_floor_split("split", report, cp, data)
    assert check is not None and check.ok, check and check.detail


def test_chain_bottom_line_above_its_chain_headroom_still_fails():
    vr = _verify_report()
    report, cp, data = _homonym_matrix_split(_CHAIN_BOTTOM.format(win="50s"))
    check = vr._verify_per_pr_floor_split("split", report, cp, data)
    assert check is not None and not check.ok
    assert "chain headroom" in check.detail


def test_affected_job_resolution_does_not_case_fold_onto_a_different_check():
    """`Integration Test` (OPT25's family label) is not the check
    `Integration test`. Case-folding them bound a single-check Bottom line to
    the wrong pole; the bound must come from the critical-path check."""
    vr = _verify_report()
    report, cp, data = _homonym_matrix_split(
        _SINGLE_BOTTOM.format(win="34s"), prisma_s=226.0)
    data["findings"][0]["wall_clock_p50_s"] = 34.0
    check = vr._verify_per_pr_floor_split("split", report, cp, data)
    assert check is not None and check.ok, check and check.detail
    # Still a live bound: a win past the prisma leg's 34s headroom fails.
    report, cp, data = _homonym_matrix_split(
        _SINGLE_BOTTOM.format(win="40s"), prisma_s=226.0)
    data["findings"][0]["wall_clock_p50_s"] = 40.0
    check = vr._verify_per_pr_floor_split("split", report, cp, data)
    assert check is not None and not check.ok


def _chain_bottom_with_commit_work(chain_win: str, work_saving_s: float) -> str:
    """The chain Bottom line as the renderer emits it when a queue/work commit
    wall is stamped: the chain framing is kept and the full-wait decomposition,
    with its own "biggest credited code finding removes **~X**" figure, is
    appended after it."""
    commit = bp._commit_wait_bottom_line(
        {"p50_s": 400.0, "queue_p50_s": 60.0},
        [{"pattern": "OPT25", "wall_clock_p50_s": work_saving_s}])
    prefix = "> **Bottom line.** "
    assert commit.startswith(prefix) and "biggest credited code finding" in commit
    return _CHAIN_BOTTOM.format(win=chain_win) + " " + commit[len(prefix):]


def test_chain_bottom_line_bound_reads_the_chain_figure_not_the_appended_work_win():
    """A correct ~34s chain claim passes even when the appended commit-work
    figure (50s) is larger than the chain headroom."""
    vr = _verify_report()
    report, cp, data = _homonym_matrix_split(_chain_bottom_with_commit_work("34s", 50.0))
    check = vr._verify_per_pr_floor_split("split", report, cp, data)
    assert check is not None and check.ok, check and check.detail


def test_chain_bottom_line_overclaim_is_not_masked_by_the_appended_work_win():
    """A ~50s chain claim over its 34s headroom fails even when the appended
    commit-work figure (20s) is within the headroom."""
    vr = _verify_report()
    report, cp, data = _homonym_matrix_split(_chain_bottom_with_commit_work("50s", 20.0))
    check = vr._verify_per_pr_floor_split("split", report, cp, data)
    assert check is not None and not check.ok
    assert "chain headroom" in check.detail and "50s" in check.detail


def _chain_member_pole_without_split(win: str):
    """Live eval 2026-12-05 (b19fe34): the stamped critical-path check is the
    chain's first member, so its pole renders the chain-stage note and no
    per-PR split, while a later pole renders its own split."""
    report, cp, data = _homonym_matrix_split(_CHAIN_BOTTOM.format(win=win))
    lines = [line for line in report.splitlines()
             if not line.startswith("Per-PR split: up to")]
    idx = lines.index(next(line for line in lines if "Long pole 1" in line))
    lines.insert(idx + 1, "> **What a change here can buy (wall-clock):** this is stage 1 "
                          "of the chain; fixing the whole chain is worth up to **~34s**.")
    return "\n".join(lines), cp, data


def test_chain_member_crown_without_its_own_split_is_bounded_by_chain_headroom():
    vr = _verify_report()
    report, cp, data = _chain_member_pole_without_split("34s")
    check = vr._verify_per_pr_floor_split("split", report, cp, data)
    assert check is not None and check.ok, check and check.detail


def test_chain_member_crown_without_its_own_split_still_fails_an_overclaim():
    vr = _verify_report()
    report, cp, data = _chain_member_pole_without_split("50s")
    check = vr._verify_per_pr_floor_split("split", report, cp, data)
    assert check is not None and not check.ok
    assert "chain headroom" in check.detail


def test_chain_member_crown_with_a_wrong_rendered_split_still_fails():
    """When the stamped chain member does render a split, it must still match."""
    vr = _verify_report()
    report, cp, data = _homonym_matrix_split(_CHAIN_BOTTOM.format(win="34s"))
    report = report.replace("Per-PR split: up to 3s on 10 of 10 PRs.",
                            "Per-PR split: up to 9s on 10 of 10 PRs.")
    check = vr._verify_per_pr_floor_split("split", report, cp, data)
    assert check is not None and not check.ok
    assert "disagrees with populations" in check.detail


def test_non_member_stamp_without_its_split_still_fails_under_a_chain_bottom_line():
    """Only a chain member is exempt from rendering its own split."""
    vr = _verify_report()
    report, cp, data = _chain_member_pole_without_split("34s")
    for fact in cp["chain_facts"]:
        fact["chain"] = ["other-stage", "e2e"]
    check = vr._verify_per_pr_floor_split("split", report, cp, data)
    assert check is not None and not check.ok
    assert "disagrees with populations" in check.detail
