"""Sling-first run timings (issue #562).

The data pass takes the run-timing families `sling` documents from `sling` when
it is installed, signed in, and can read the target repository, and falls back
to `gh` otherwise. These tests pin:

* the pure source selection (fake runner, no subprocess, no network);
* the `sling top` repository filter (rows from other repositories never survive);
* the per-family fallback: a sling failure mid-run moves only that family to gh,
  and the move is recorded, so a report never mixes sources without a label;
* the findings.json stamp, the report's Timing source row, and the
  verify_report re-derivation of that row;
* that every sling command the adapter issues exists in the sling skill's
  captured command surface and uses only flags its command reference documents;
* that post-push verification refuses to compare numbers from two sources.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

_SKILL = Path(__file__).resolve().parents[1]
_SCRIPTS = _SKILL / "scripts"
_SLING_REFS = _SKILL.parent / "sling" / "references"
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_SKILL / "tests"))

import sling_source as ss  # noqa: E402

REPO = "acme/widgets"


def _credential(*parts: str) -> str:
    # Assembled at runtime so no credential-shaped literal sits in the file.
    return "".join(parts)


class FakeRunner:
    """Answers sling argv by subcommand prefix; records every call."""

    def __init__(self, answers: dict[tuple[str, ...], tuple[int | None, object]]):
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> tuple[int | None, str]:
        self.calls.append(list(argv))
        assert argv[0] == "sling", argv
        best: tuple[str, ...] | None = None
        for prefix in self.answers:
            if tuple(argv[1:1 + len(prefix)]) == prefix and (
                    best is None or len(prefix) > len(best)):
                best = prefix
        if best is None:
            raise AssertionError(f"unexpected sling call {argv}")
        code, body = self.answers[best]
        if callable(body):
            body = body(argv)
        return code, body if isinstance(body, str) else json.dumps(body)


_WHOAMI = {"identity": {"userId": "u1", "name": "N", "email": "e", "githubLogin": "n"},
           "credential": {"type": "session"},
           "local": {"org": {"kind": "set", "slug": "acme", "plan": "paid"}}}
_PROBE = {"runs": [{"run_id": "1", "run_url": f"https://github.com/{REPO}/actions/runs/1",
                    "workflow_path": ".github/workflows/ci.yml"}],
          "has_more": True, "local": {"org": "acme"}}


def _ready(extra=None):
    answers = {("whoami",): (0, _WHOAMI), ("runs", "list"): (0, _PROBE)}
    answers.update(extra or {})
    return FakeRunner(answers)


def _which_found(name):
    return "/usr/local/bin/sling" if name == "sling" else None


# --- source selection -------------------------------------------------------------

def test_selects_gh_when_sling_is_not_installed():
    runner = FakeRunner({})
    d = ss.select_timing_source(REPO, runner=runner, which=lambda _n: None, live=True,
                                environ={})
    assert (d.source, d.reason) == ("gh", "sling_not_installed")
    assert runner.calls == []


def test_offline_replay_never_calls_sling():
    runner = FakeRunner({})
    d = ss.select_timing_source(REPO, runner=runner, which=_which_found, live=False,
                                environ={})
    assert (d.source, d.reason) == ("gh", "offline_replay")
    assert runner.calls == []


def test_explicit_gh_opt_out_never_calls_sling():
    runner = FakeRunner({})
    d = ss.select_timing_source(REPO, runner=runner, which=_which_found, live=True,
                                environ={"CI_SPEEDUP_TIMING_SOURCE": "gh"})
    assert (d.source, d.reason) == ("gh", "opted_out")
    assert runner.calls == []


@pytest.mark.parametrize("answer", [(4, ""), (0, "not json"), (0, {"local": {}}),
                                    (None, "")])
def test_selects_gh_when_whoami_fails(answer):
    runner = FakeRunner({("whoami",): answer})
    d = ss.select_timing_source(REPO, runner=runner, which=_which_found, live=True,
                                environ={})
    assert (d.source, d.reason) == ("gh", "sling_whoami_failed")
    assert len(runner.calls) == 1


def test_selects_gh_when_sling_cannot_read_the_owner():
    runner = FakeRunner({("whoami",): (0, _WHOAMI), ("runs", "list"): (4, "")})
    d = ss.select_timing_source(REPO, runner=runner, which=_which_found, live=True,
                                environ={})
    assert (d.source, d.reason) == ("gh", "sling_no_access")


def test_selects_gh_when_the_probe_errors_otherwise():
    runner = FakeRunner({("whoami",): (0, _WHOAMI), ("runs", "list"): (5, "")})
    d = ss.select_timing_source(REPO, runner=runner, which=_which_found, live=True,
                                environ={})
    assert (d.source, d.reason) == ("gh", "sling_probe_failed")


def test_selects_gh_when_the_probe_returns_another_repository():
    other = {"runs": [{"run_id": "1",
                       "run_url": "https://github.com/acme/other/actions/runs/1"}]}
    runner = FakeRunner({("whoami",): (0, _WHOAMI), ("runs", "list"): (0, other)})
    d = ss.select_timing_source(REPO, runner=runner, which=_which_found, live=True,
                                environ={})
    assert (d.source, d.reason) == ("gh", "sling_scope_mismatch")


def test_selects_gh_when_sling_has_no_runs_for_the_repository():
    runner = FakeRunner({("whoami",): (0, _WHOAMI),
                         ("runs", "list"): (0, {"runs": [], "has_more": False})})
    d = ss.select_timing_source(REPO, runner=runner, which=_which_found, live=True,
                                environ={})
    assert (d.source, d.reason) == ("gh", "sling_no_runs")


def test_selects_gh_for_a_malformed_repository():
    runner = FakeRunner({})
    d = ss.select_timing_source("widgets", runner=runner, which=_which_found, live=True,
                                environ={})
    assert d.source == "gh"
    assert runner.calls == []


def test_selects_sling_when_signed_in_and_the_repository_is_readable():
    runner = _ready()
    d = ss.select_timing_source(REPO, runner=runner, which=_which_found, live=True,
                                environ={})
    assert (d.source, d.reason) == ("sling", "sling_ready")
    assert runner.calls == [
        ["sling", "whoami", "--agent"],
        ["sling", "runs", "list", "--repo", REPO, "--limit", "1", "--agent"],
    ]


# --- timing families ---------------------------------------------------------------

def _top(argv):
    by = argv[argv.index("--by") + 1]
    return {"by": by, "metric": "runner-minutes", "window": {"from": "a", "to": "b"},
            "rows": [
                {"key": "ci", "repo": REPO, "runner_minutes": 100, "runs": 10,
                 "jobs": 40, "p50_ms": 60000, "p95_ms": 90000, "p99_ms": 120000,
                 "queue_wait_ms": 5000, "trend_pct": 3, "cost_usd": 1},
                {"key": "ci", "repo": "acme/other", "runner_minutes": 9000,
                 "p50_ms": 1, "p95_ms": 1, "p99_ms": 1},
                {"key": "deploy", "repo": "(multiple)", "runner_minutes": 5},
                {"key": "nightly", "runner_minutes": 5},
                {"key": "lint", "repo": "widgets", "runner_minutes": 7, "p50_ms": 2000},
            ]}


_TIME_REPO = {"level": "repo", "repo": REPO, "window": {"from": "a", "to": "b"},
              "phases": [{"phase": "queue_wait", "label": "ubuntu-latest",
                          "p50_ms": 4000, "p95_ms": 30000, "p99_ms": 60000, "jobs": 50},
                         {"phase": "steps", "label": "ubuntu-latest",
                          "p50_ms": 60000, "p95_ms": 300000, "p99_ms": 600000,
                          "jobs": 50}],
              "meta": {"source": "steps",
                       "truncated": [{"key": "image_pull", "reason": "bundled"}]}}


def _time(argv):
    if "--workflow" in argv:
        name = argv[argv.index("--workflow") + 1]
        return {"level": "repo", "workflow": name, "phases": [],
                "critical_path": {"path": ["setup", "test"], "runs": 30,
                                  "path_runs": 20, "min_sample": 20,
                                  "hops": [{"job_name": "test", "label": "ubuntu-latest",
                                            "cells": [{"group": "all", "p50_ms": 70000,
                                                       "n": 20}]}],
                                  "total": [{"group": "all", "p50_ms": 90000}]}}
    return _TIME_REPO


def test_collects_documented_families_and_filters_top_to_the_repository():
    runner = _ready({("top",): (0, _top), ("time",): (0, _time)})
    stamp = ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                    runner=runner, workflows=["CI", "Lint"])
    sources = stamp["timing_sources"]
    assert sources["timing_source"] == "sling"
    for fam in ss.SLING_FAMILIES:
        assert sources["families"][fam] == "sling", fam
    for fam in ss.GH_ONLY_FAMILIES:
        assert sources["families"][fam] == "gh", fam
    assert sources["fallbacks"] == []
    data = stamp["sling_timings"]
    # Other-repo, "(multiple)" and repo-less rows never survive the filter.
    assert [r["key"] for r in data["workflow_hotspots"]] == ["ci", "lint"]
    assert data["workflow_hotspots"][0]["p50_ms"] == 60000
    assert "cost_usd" not in data["workflow_hotspots"][0]
    assert sources["sling_rows_dropped_other_repo"] == 6   # 3 per `top` call
    assert data["phase_percentiles"]["phases"][0]["phase"] == "queue_wait"
    assert data["phase_percentiles"]["truncated_phases"] == ["image_pull"]
    paths = data["critical_path"]
    assert [p["workflow"] for p in paths] == ["CI", "Lint"]
    assert paths[0]["path"] == ["setup", "test"]
    assert paths[0]["hops"][0]["cells"][0]["p50_ms"] == 70000
    # Every data call is scoped by --repo and machine-readable.
    for call in runner.calls:
        assert "--agent" in call
        if call[1] in ("top", "time"):
            assert call[call.index("--repo") + 1] == REPO


def test_critical_path_calls_are_capped():
    runner = _ready({("top",): (0, _top), ("time",): (0, _time)})
    ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                            runner=runner, workflows=[f"wf{i}" for i in range(10)])
    wf_calls = [c for c in runner.calls if "--workflow" in c]
    assert len(wf_calls) == ss._SLING_CRITICAL_PATH_WORKFLOWS_MAX


def test_a_family_that_fails_mid_run_falls_back_to_gh_and_is_labelled():
    runner = _ready({("top",): (0, _top), ("time",): (5, "")})
    stamp = ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                    runner=runner, workflows=["CI"])
    sources = stamp["timing_sources"]
    assert sources["timing_source"] == "sling"
    assert sources["families"]["workflow_hotspots"] == "sling"
    assert sources["families"]["phase_percentiles"] == "gh"
    assert sources["families"]["critical_path"] == "gh"
    assert {"family": "phase_percentiles", "reason": "api_error"} in sources["fallbacks"]
    assert {"family": "critical_path", "reason": "api_error"} in sources["fallbacks"]
    assert "phase_percentiles" not in stamp["sling_timings"]


def test_every_sling_family_failing_moves_the_whole_selection_to_gh():
    runner = _ready({("top",): (0, "garbage"), ("time",): (None, "")})
    stamp = ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                    runner=runner, workflows=["CI"])
    sources = stamp["timing_sources"]
    assert sources["timing_source"] == "gh"
    assert set(sources["families"].values()) == {"gh"}
    assert "sling_timings" not in stamp
    reasons = {f["family"]: f["reason"] for f in sources["fallbacks"]}
    assert reasons["workflow_hotspots"] == "unparseable"
    assert reasons["phase_percentiles"] == "timeout"


def test_a_workflow_critical_path_read_that_fails_is_recorded():
    # One long-pole workflow's read fails while another succeeds: the family
    # stays on sling for the workflow that answered, and the missing workflow is
    # recorded by name with its reason, never silently dropped.
    def one_fails(argv):
        if "--workflow" in argv and argv[argv.index("--workflow") + 1] == "CI":
            return "not json"
        return _time(argv)
    runner = _ready({("top",): (0, _top), ("time",): (0, one_fails)})
    stamp = ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                    runner=runner, workflows=["CI", "Docs"])
    sources = stamp["timing_sources"]
    assert [p["workflow"] for p in stamp["sling_timings"]["critical_path"]] == ["Docs"]
    assert sources["families"]["critical_path"] == "sling"
    assert {"family": "critical_path", "workflow": "CI",
            "reason": "unparseable"} in sources["fallbacks"]
    assert "critical_path" in sources["partial_families"]


@pytest.mark.parametrize("bad_cp", [
    {"hops": 1}, {"path": 1}, {"total": 1}, {"hops": [{"cells": 1}]},
])
def test_a_malformed_critical_path_falls_back_instead_of_raising(bad_cp):
    def bad(argv):
        if "--workflow" in argv:
            return {"level": "repo", "critical_path": bad_cp}
        return _TIME_REPO
    runner = _ready({("top",): (0, _top), ("time",): (0, bad)})
    stamp = ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                    runner=runner, workflows=["CI"])
    sources = stamp["timing_sources"]
    assert sources["families"]["critical_path"] == "gh"
    assert {"family": "critical_path", "reason": "unexpected_shape"} in sources["fallbacks"]


def test_a_malformed_phase_meta_falls_back_instead_of_raising():
    def bad(argv):
        return {**_TIME_REPO, "meta": {"truncated": 1}}
    runner = _ready({("top",): (0, _top), ("time",): (0, bad)})
    stamp = ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                    runner=runner, workflows=[])
    sources = stamp["timing_sources"]
    assert sources["families"]["phase_percentiles"] == "gh"
    assert {"family": "phase_percentiles", "reason": "unexpected_shape"} in sources[
        "fallbacks"]


def test_top_with_no_rows_for_the_repository_falls_back():
    only_other = {"rows": [{"key": "ci", "repo": "acme/other", "p50_ms": 1}]}
    runner = _ready({("top",): (0, only_other), ("time",): (0, _time)})
    stamp = ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                    runner=runner, workflows=[])
    sources = stamp["timing_sources"]
    assert sources["families"]["workflow_hotspots"] == "gh"
    assert {"family": "workflow_hotspots", "reason": "no_rows_for_repo"} in sources[
        "fallbacks"]


def test_time_answering_for_another_repository_is_rejected():
    def wrong_repo(argv):
        return {**_TIME_REPO, "repo": "acme/other"}
    runner = _ready({("top",): (0, _top), ("time",): (0, wrong_repo)})
    stamp = ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                    runner=runner, workflows=[])
    assert stamp["timing_sources"]["families"]["phase_percentiles"] == "gh"


def test_partial_telemetry_exit_is_kept_and_marked():
    runner = _ready({("top",): (6, _top), ("time",): (0, _time)})
    stamp = ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                    runner=runner, workflows=[])
    assert stamp["timing_sources"]["families"]["workflow_hotspots"] == "sling"
    assert "workflow_hotspots" in stamp["timing_sources"]["partial_families"]


def test_untrusted_names_are_masked():
    secret = _credential("gh", "p_", "A" * 36)

    def leaky_top(argv):
        doc = _top(argv)
        doc["rows"][0]["key"] = f"deploy {secret}"
        return doc
    runner = _ready({("top",): (0, leaky_top), ("time",): (0, _time)})
    stamp = ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                    runner=runner, workflows=[])
    blob = json.dumps(stamp)
    assert secret not in blob
    assert "[REDACTED:github-token]" in blob


def test_gh_decision_labels_every_family_gh_and_calls_nothing():
    runner = FakeRunner({})
    stamp = ss.build_timing_sources(REPO, ss.SourceDecision("gh", "sling_not_installed"),
                                    runner=runner, workflows=["CI"])
    sources = stamp["timing_sources"]
    assert sources["timing_source"] == "gh"
    assert sources["reason"] == "sling_not_installed"
    assert set(sources["families"]) == set(ss.SLING_FAMILIES) | set(ss.GH_ONLY_FAMILIES)
    assert set(sources["families"].values()) == {"gh"}
    assert "sling_timings" not in stamp
    assert runner.calls == []


# --- contract with the sling skill --------------------------------------------------

def test_every_issued_command_exists_and_uses_only_documented_flags():
    surface = json.loads((_SLING_REFS / "command-surface.json").read_text())
    commands = {c for group in surface["groups"].values() for c in group}
    reference = (_SLING_REFS / "command-reference.md").read_text()
    documented_flags = set(re.findall(r"--[a-z][a-z-]*", reference))
    runner = _ready({("top",): (0, _top), ("time",): (0, _time)})
    ss.select_timing_source(REPO, runner=runner, which=_which_found, live=True,
                            environ={})
    ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                            runner=runner, workflows=["CI"])
    assert runner.calls
    for call in runner.calls:
        words = [w for w in call[1:3] if not w.startswith("-")]
        name = " ".join(words) if " ".join(words) in commands else words[0]
        assert name in commands, call
        assert surface["classification"][name] == "read_only", call
        for flag in (w for w in call if w.startswith("--")):
            assert flag in documented_flags, (flag, call)
        # `time` rejects --org; the others reject --org with --repo.
        assert "--org" not in call


# --- report row + verify_report -----------------------------------------------------

import blocking_path as bp  # noqa: E402
import verify_report as vr  # noqa: E402


def _doc_with(sources):
    return {"timing_sources": sources}


def _sling_sources():
    runner = _ready({("top",): (0, _top), ("time",): (0, _time)})
    return ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                   runner=runner, workflows=["CI"])["timing_sources"]


def _gh_sources():
    return ss.build_timing_sources(REPO, ss.SourceDecision("gh", "sling_not_installed"),
                                   runner=FakeRunner({}), workflows=[])["timing_sources"]


def test_report_row_says_every_rendered_number_comes_from_gh():
    # sling's families are recorded in findings.json; nothing the report renders
    # is computed from them, so the row must not credit sling for report numbers.
    row = bp._timing_source_row(_doc_with(_sling_sources()))
    assert row is not None
    label, cov, used = row
    assert label == "Timing source"
    assert cov == ("gh: per-run job timelines, required checks, job logs (every "
                   "number in this report); sling, recorded in findings.json only: "
                   "workflow hotspots, job hotspots, phase percentiles, workflow "
                   "critical path")


def _fallback_sources():
    runner = _ready({("top",): (0, _top), ("time",): (5, "")})
    return ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                   runner=runner, workflows=["CI"])["timing_sources"]


def test_report_row_names_sling_reads_that_failed():
    _label, cov, _used = bp._timing_source_row(_doc_with(_fallback_sources()))
    assert cov.endswith("sling, recorded in findings.json only: workflow hotspots, "
                        "job hotspots; sling read failed: phase percentiles, "
                        "workflow critical path"), cov


def _skipped_sources():
    # No long-pole workflow has a usable name: the critical-path family issues no
    # request at all, while the other families answer.
    runner = _ready({("top",): (0, _top), ("time",): (0, _time)})
    return ss.build_timing_sources(REPO, ss.SourceDecision("sling", "sling_ready"),
                                   runner=runner, workflows=[])["timing_sources"]


def test_a_critical_path_read_never_attempted_is_skipped_not_failed():
    sources = _skipped_sources()
    assert sources["skipped_families"] == ["critical_path"]
    assert all(f["family"] != "critical_path" for f in sources["fallbacks"])


def test_report_row_names_a_skipped_read_as_skipped_not_failed():
    _label, cov, _used = bp._timing_source_row(_doc_with(_skipped_sources()))
    assert "read failed" not in cov, cov
    assert cov.endswith("sling, recorded in findings.json only: workflow hotspots, "
                        "job hotspots, phase percentiles; sling not asked (no "
                        "long-pole workflow): workflow critical path"), cov


def test_verify_rejects_a_row_calling_a_skipped_read_failed(tmp_path):
    row = ("Timing source", "gh: per-run job timelines, required checks, job logs "
           "(every number in this report); sling, recorded in findings.json only: "
           "workflow hotspots, job hotspots, phase percentiles; sling read failed: "
           "workflow critical path", "Where each run-timing family came from")
    report, findings = _write(tmp_path, _skipped_sources(), row)
    assert not vr.check_timing_source_row(report, findings).ok


def test_verify_rejects_a_row_calling_a_failed_read_skipped(tmp_path):
    row = bp._timing_source_row(_doc_with(_skipped_sources()))
    report, findings = _write(tmp_path, _fallback_sources(), row)
    assert not vr.check_timing_source_row(report, findings).ok


def test_report_row_for_gh_names_the_reason():
    label, cov, _used = bp._timing_source_row(_doc_with(_gh_sources()))
    assert cov.startswith("gh")
    assert "sling:" not in cov
    assert "not installed" in cov


def test_no_row_for_a_findings_file_that_predates_the_stamp():
    assert bp._timing_source_row({}) is None


def _write(tmp_path, sources, row):
    findings = tmp_path / "findings.json"
    findings.write_text(json.dumps({"timing_sources": sources}), encoding="utf-8")
    report = "| Source | Coverage | Used for |\n| --- | --- | --- |\n"
    if row is not None:
        report += f"| {row[0]} | {row[1]} | {row[2]} |\n"
    return report, findings


@pytest.mark.parametrize("sources_fn", [_sling_sources, _gh_sources, _fallback_sources,
                                        _skipped_sources])
def test_verify_accepts_the_rendered_row(tmp_path, sources_fn):
    sources = sources_fn()
    report, findings = _write(tmp_path, sources, bp._timing_source_row(_doc_with(sources)))
    check = vr.check_timing_source_row(report, findings)
    assert check.ok and not check.skipped, check


def test_verify_rejects_a_missing_row(tmp_path):
    report, findings = _write(tmp_path, _sling_sources(), None)
    assert not vr.check_timing_source_row(report, findings).ok


def test_verify_rejects_a_row_that_claims_sling_for_gh_numbers(tmp_path):
    sling_row = bp._timing_source_row(_doc_with(_sling_sources()))
    report, findings = _write(tmp_path, _gh_sources(), sling_row)
    assert not vr.check_timing_source_row(report, findings).ok


def test_verify_rejects_a_row_crediting_sling_with_report_numbers(tmp_path):
    row = ("Timing source", "sling: workflow hotspots, job hotspots, phase "
           "percentiles, workflow critical path; gh: per-run job timelines, "
           "required checks, job logs", "Where each run-timing family came from")
    report, findings = _write(tmp_path, _sling_sources(), row)
    assert not vr.check_timing_source_row(report, findings).ok


def test_verify_rejects_a_row_that_hides_a_failed_sling_read(tmp_path):
    row = bp._timing_source_row(_doc_with(_sling_sources()))
    report, findings = _write(tmp_path, _fallback_sources(), row)
    assert not vr.check_timing_source_row(report, findings).ok


def test_verify_rejects_a_row_that_hides_sling(tmp_path):
    gh_row = bp._timing_source_row(_doc_with(_gh_sources()))
    report, findings = _write(tmp_path, _sling_sources(), gh_row)
    assert not vr.check_timing_source_row(report, findings).ok


def test_verify_skips_a_findings_file_without_the_stamp(tmp_path):
    findings = tmp_path / "findings.json"
    findings.write_text("{}", encoding="utf-8")
    check = vr.check_timing_source_row("", findings)
    assert check.ok and check.skipped


def test_verify_check_is_registered():
    import inspect
    assert "check_timing_source_row(" in inspect.getsource(vr.run_checks)


# --- post-push verification uses the same source -------------------------------------

def test_verification_source_matches_a_gh_baseline():
    assert ss.verification_timing_source({}) == {"before": "gh", "after": "gh"}
    assert ss.verification_timing_source({"timing_sources": _sling_sources()}) == {
        "before": "gh", "after": "gh"}


def test_verification_flags_a_baseline_from_another_source():
    doc = {"timing_sources": {"families": {"per_run_timelines": "sling"}}}
    assert ss.verification_timing_source(doc) == {"before": "sling", "after": "gh"}


def test_advance_verification_refuses_to_compare_across_sources(tmp_path):
    import before_after as ba
    baseline = tmp_path / "findings.json"
    baseline.write_text(json.dumps(
        {"timing_sources": {"families": {"per_run_timelines": "sling"}}}),
        encoding="utf-8")

    class Client:
        def is_default_branch(self, repo, branch):
            raise AssertionError("must stop before any GitHub call")

    result = ba.advance_verification(
        Client(), repo=REPO, branch="fix", baseline_artifact=str(baseline),
        context_path=tmp_path / "ctx.json", changed_files=[".github/workflows/ci.yml"],
        environ={}, emit=lambda *_a: None)
    assert result["status"] == "timing-source-mismatch"
    assert result["verdict"] is None
    assert result["timing_source"] == {"before": "sling", "after": "gh"}


def test_verify_label_mirror_matches_the_renderer():
    assert vr._VR_TIMING_FAMILY_LABELS == ss.FAMILY_LABELS
    assert vr._VR_SLING_TIMING_FAMILIES == ss.SLING_FAMILIES


# --- the data pass stamps the source ---------------------------------------------------

import collect_runs as cr  # noqa: E402


def _doc_with_poles():
    return {"pr_critical_path": {"poles": [
        {"check": "CI / test", "workflow_file": ".github/workflows/ci.yml"},
        {"check": "CI / lint", "workflow_file": ".github/workflows/ci.yml"},
        {"check": "Docs", "workflow_file": ".github/workflows/docs.yml"}]}}


_WF_BY_PATH = {".github/workflows/ci.yml": {"name": "CI"},
               ".github/workflows/docs.yml": {"name": "Docs"}}


def test_collect_stamp_uses_sling_for_a_live_client_and_asks_for_pole_workflows():
    runner = _ready({("top",): (0, _top), ("time",): (0, _time)})
    doc = _doc_with_poles()
    cr._stamp_timing_sources(doc, cr.GhClient(), REPO, _WF_BY_PATH,
                             runner=runner, which=_which_found)
    assert doc["timing_sources"]["timing_source"] == "sling"
    assert [p["workflow"] for p in doc["sling_timings"]["critical_path"]] == ["CI", "Docs"]


def test_collect_stamp_never_calls_sling_from_a_replay_or_a_test_double(monkeypatch):
    runner = FakeRunner({})
    replay = cr.GhClient()
    monkeypatch.setattr(replay, "_fixtures_dir", "/fixtures", raising=False)

    class Double:
        pass

    for client in (replay, Double()):
        doc = _doc_with_poles()
        cr._stamp_timing_sources(doc, client, REPO, _WF_BY_PATH,
                                 runner=runner, which=_which_found)
        assert doc["timing_sources"]["timing_source"] == "gh"
        assert doc["timing_sources"]["reason"] == "offline_replay"
        assert "sling_timings" not in doc
    assert runner.calls == []


def test_data_pass_summary_names_the_timing_source():
    import summary
    text = summary.build_summary({"timing_sources": _gh_sources()})
    assert "Timing source: gh for every timing (sling is not installed)." in text
    assert "Timing source:" not in summary.build_summary({})


def test_sling_is_not_asked_once_the_data_pass_is_out_of_time():
    client = cr.GhClient()
    client.stop_at = cr.time.monotonic() - 1
    asked = FakeRunner({})
    doc: dict = {}
    cr._stamp_timing_sources(doc, client, REPO, {}, runner=asked,
                                       which=lambda _name: "/usr/bin/sling")
    assert asked.calls == []
    assert doc["timing_sources"]
