"""Short PR gate windows and per-check sample counts (#533 part A, #544).

The renderer and the standalone verifier are exercised on small findings
documents: a sample whose newest PR runs fall within a day must carry the
warning, a multi-day one must not, and the per-check table must name every
shown check's counts and disclose the rows it hides.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))

import blocking_path as bp  # noqa: E402
import collect_runs as cr  # noqa: E402
from gate_frequency_contract import GATE_SHORT_SAMPLE_DAYS  # noqa: E402

_VR_SPEC = importlib.util.spec_from_file_location(
    "gate_sample_coverage_verify_report", HERE / "verify_report.py")
vr = importlib.util.module_from_spec(_VR_SPEC)
assert _VR_SPEC.loader is not None
sys.modules[_VR_SPEC.name] = vr
_VR_SPEC.loader.exec_module(vr)


def _diag(first: str, last: str) -> dict:
    return {"target": 100, "complete": False, "fetch_failures": 0, "fetched": 8,
            "required_checks_repo_published": [], "required_suite_scoped": True,
            "span_first": first, "span_last": last}


def _cp(first: str, last: str, checks: list[dict] | None = None, total: int = 8) -> dict:
    cp = {
        **cr._sampling_provenance_fields(_diag(first, last)),
        "sampled_pr_count": total, "sample_target": 100,
        "sample_span_first": first, "sample_span_last": last,
        "check_present_n_pr": total, "gate_min_count_for_ranking": 5,
        "checks": checks if checks is not None else [
            {"name": "test", "present_on": 8, "pole_n": 6},
            {"name": "lint", "present_on": 3, "pole_n": 2},
        ],
    }
    return cp


def _report(cp: dict) -> str:
    row = f"| **PR gate sample** | 8 of 100 PRs sampled: target met{bp._gate_sample_window_note(cp)} |"
    return "\n".join(["# r", "", "| Field | Value |", "| --- | --- |", row, "",
                      *bp._gate_check_sample_table(cp), ""])


def _check(tmp_path: Path, cp: dict, report: str):
    findings = tmp_path / "findings.json"
    findings.write_text(json.dumps({"pr_critical_path": cp}))
    return vr.check_gate_sample_coverage(report, findings)


def test_collector_stamps_the_elapsed_window_without_new_reads():
    fields = cr._sampling_provenance_fields(
        _diag("2026-11-01T10:00:00Z", "2026-11-05T10:00:00Z"))
    assert fields["gate_sample_coverage"] == {
        "elapsed_s": 4 * 24 * 3600.0, "short_window_days": GATE_SHORT_SAMPLE_DAYS}
    # Reversed or missing timestamps record no window rather than a negative one.
    assert "gate_sample_coverage" not in cr._sampling_provenance_fields(
        _diag("2026-11-05T10:00:00Z", "2026-11-01T10:00:00Z"))
    assert "gate_sample_coverage" not in cr._sampling_provenance_fields(_diag("", ""))


@pytest.mark.parametrize(("first", "last", "span"), [
    ("2026-11-01T10:00:00Z", "2026-11-01T12:00:00Z", "2.0 hours"),
    ("2026-11-01T00:00:00Z", "2026-11-03T23:00:00Z", "2.9 days"),
])
def test_a_short_window_warns_and_names_its_runs(tmp_path, first, last, span):
    cp = _cp(first, last)
    report = _report(cp)
    assert (f"**Short sample window:** the newest PR runs on the sampled commits were "
            f"triggered within {span} of one another, under 3 days.") in report
    assert _check(tmp_path, cp, report).ok
    stripped = report.replace(bp._gate_sample_window_note(cp), "")
    rejected = _check(tmp_path, cp, stripped)
    assert not rejected.ok and "window warning" in rejected.detail


def test_a_multi_day_window_does_not_warn(tmp_path):
    cp = _cp("2026-11-01T10:00:00Z", "2026-11-05T10:00:00Z")
    report = _report(cp)
    assert "Short sample window" not in report
    assert _check(tmp_path, cp, report).ok
    forged = report.replace(
        "target met |",
        "target met — ⚠️ **Short sample window:** the newest PR runs on the sampled "
        "commits were triggered within 4.0 days of one another, under 3 days. |")
    rejected = _check(tmp_path, cp, forged)
    assert not rejected.ok and "window warning" in rejected.detail


def test_the_cutoff_comes_from_the_report_default_not_the_findings(tmp_path):
    # A findings stamp that lowers the cutoff cannot hide a two-day window's warning.
    cp = _cp("2026-11-01T10:00:00Z", "2026-11-03T10:00:00Z")
    cp["gate_sample_coverage"]["short_window_days"] = 1
    report = _report(cp)
    assert "Short sample window" not in report
    rejected = _check(tmp_path, cp, report)
    assert not rejected.ok and "cutoff" in rejected.detail


def test_each_check_names_its_sample_count_and_low_confidence(tmp_path):
    cp = _cp("2026-11-01T10:00:00Z", "2026-11-05T10:00:00Z")
    report = _report(cp)
    assert "> | `test` | 75% (6/8) | 8/8 |  |" in report
    assert "> | `lint` | 25% (2/8) | 3/8 | low confidence: ran on fewer than 5 commits |" in report
    mutated = report.replace("| 3/8 |", "| 5/8 |")
    rejected = _check(tmp_path, cp, mutated)
    assert not rejected.ok and "'lint'" in rejected.detail


def test_the_table_is_capped_with_the_hidden_count(tmp_path):
    checks = [{"name": f"job {i}", "present_on": 20, "pole_n": i % 3} for i in range(15)]
    cp = _cp("2026-11-01T10:00:00Z", "2026-11-05T10:00:00Z", checks, total=20)
    report = _report(cp)
    rows = [line for line in report.splitlines() if line.startswith("> | `job ")]
    assert len(rows) == bp._GATE_COVERAGE_ROWS_CAP
    # Most often last first, so every hidden check finished last no more often.
    assert all("| 0% (0/20) |" not in row for row in rows[:10])
    assert "> _+3 more checks not shown;" in report
    assert _check(tmp_path, cp, report).ok
    rejected = _check(tmp_path, cp, report.replace("> _+3 more checks not shown;", "> _"))
    assert not rejected.ok and "hides 3 row(s)" in rejected.detail


def test_the_low_confidence_minimum_comes_from_the_report_default(tmp_path):
    # A findings stamp that lowers the minimum cannot drop a three-commit check's label.
    cp = _cp("2026-11-01T10:00:00Z", "2026-11-05T10:00:00Z")
    cp["gate_min_count_for_ranking"] = 1
    report = _report(cp)
    assert "low confidence" not in report
    rejected = _check(tmp_path, cp, report)
    assert not rejected.ok and "minimum" in rejected.detail


def test_rows_beyond_the_shown_set_are_rejected(tmp_path):
    cp = _cp("2026-11-01T10:00:00Z", "2026-11-05T10:00:00Z")
    report = _report(cp)
    extra = "> | `lint` | 25% (2/8) | 3/8 | low confidence: ran on fewer than 5 commits |"
    forged = report.replace(extra, extra + "\n> | `ghost` | 90% (7/8) | 8/8 |  |")
    rejected = _check(tmp_path, cp, forged)
    assert not rejected.ok and "rows" in rejected.detail
    duplicated = report.replace(extra, extra + "\n" + extra)
    assert not _check(tmp_path, cp, duplicated).ok
