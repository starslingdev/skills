"""Sling-first run timings for the data pass (issue #562).

When the `sling` CLI is installed, signed in (`sling whoami`), and can read the
target repository's organization, the data pass records the run-timing
families `sling` documents in findings.json (`sling_timings`). Every number the
report renders is still computed from `gh` (see `GH_ONLY_FAMILIES`), and the
report's Timing source row says so. Without sling, every family stays on `gh`.

Only the families whose JSON shape the sling skill's verified command reference
(`skills/sling/references/command-reference.md`) documents are taken from
`sling`:

* `workflow_hotspots` / `job_hotspots`: `sling top --by workflow|job --repo`,
  p50/p95/p99, queue wait, run and job counts per workflow or job. `sling top`
  ranks across the active organization, so rows whose `repo` is not the target
  repository are dropped here and counted, even though `--repo` is passed
  (sling ignores flags it does not know, so a filter is never assumed).
* `phase_percentiles`: `sling time --repo`, p50/p95/p99 per runner phase
  (queue wait, checkout, steps, teardown) per runner label.
* `critical_path`: `sling time --repo --workflow`, the workflow's dominant
  critical path hop by hop.

Everything else stays on `gh` and is labelled that way (`GH_ONLY_FAMILIES`):
the per-run job timelines the spine, the long poles, the step drill-down, the
config-era disclosure and post-push verification are computed from (sling's
documented job rows carry no start or finish timestamps), branch protection and
rulesets for required checks, and raw job logs for the gap-fill.

Every sling call is read-only, scoped by `--repo`, and run with `--agent`. Any
failure (non-zero exit other than 6, timeout, unparseable or unexpected JSON, a
response for another repository) moves only that family to `gh` and records the
reason, so a report never mixes sources without a label. Sling output is
untrusted data, exactly like gh output: names are masked with the same
credential masking as job-log evidence, only documented numeric fields are kept,
and nothing from sling is rendered into the report or an agent prompt; the
report renders only fixed family labels.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from secret_redaction import redact_secrets

logger = logging.getLogger(__name__)

SOURCE_SLING = "sling"
SOURCE_GH = "gh"

# Families sling can supply (documented shapes), in report order.
SLING_FAMILIES: tuple[str, ...] = (
    "workflow_hotspots", "job_hotspots", "phase_percentiles", "critical_path")
# Families that always come from gh, with why sling cannot supply them yet.
GH_ONLY_FAMILIES: dict[str, str] = {
    "per_run_timelines": (
        "per-run job start/finish times behind the long poles, step drill-down, "
        "config-era disclosure and post-push verification; sling's documented job "
        "rows carry durations, not start and finish timestamps"),
    "required_checks": "branch protection and rulesets; sling has no such read",
    "job_logs": "raw job logs for the gap-fill",
}

# Human labels for the report's Timing source row (fixed vocabulary only).
FAMILY_LABELS: dict[str, str] = {
    "workflow_hotspots": "workflow hotspots",
    "job_hotspots": "job hotspots",
    "phase_percentiles": "phase percentiles",
    "critical_path": "workflow critical path",
    "per_run_timelines": "per-run job timelines",
    "required_checks": "required checks",
    "job_logs": "job logs",
}
REASON_LABELS: dict[str, str] = {
    "sling_ready": "sling signed in and reads this repository",
    "sling_not_installed": "sling is not installed",
    "offline_replay": "offline replay",
    "opted_out": "gh requested",
    "invalid_repo": "no owner/repo to scope sling to",
    "sling_whoami_failed": "sling is not signed in",
    "sling_no_access": "sling cannot read this organization",
    "sling_probe_failed": "sling could not list this repository's runs",
    "sling_scope_mismatch": "sling answered for another repository",
    "sling_no_runs": "sling has no runs for this repository",
    "sling_families_failed": "every sling timing read failed",
}

# A family whose read was never attempted (no long-pole workflow had a usable
# name) is skipped, not failed: it is recorded apart from the fallbacks, and the
# report row names it apart from the failed reads.
_SKIPPED_REASONS = frozenset({"no_workflows"})
SKIPPED_LABEL = "sling not asked (no long-pole workflow)"

_SLING_WINDOW_DAYS = 30  # report-defaults: internal
_SLING_CRITICAL_PATH_WORKFLOWS_MAX = 3  # report-defaults: internal
_SLING_TIMEOUT_S = 60  # report-defaults: internal
# Exit 6 is "partial telemetry, result still emitted" in sling's exit-code table.
_SLING_PARTIAL_EXIT = 6  # report-defaults: internal
# sling's exit-code table, by failure reason.
_EXIT_REASONS: dict[int, str] = {
    2: "usage", 3: "not_found", 4: "auth", 5: "api_error", 7: "rate_limited"}  # report-defaults: internal

_TOP_FIELDS = ("p50_ms", "p95_ms", "p99_ms", "queue_wait_ms", "runner_minutes",
               "runs", "jobs")
_PHASE_FIELDS = ("p50_ms", "p95_ms", "p99_ms", "jobs")

Runner = Callable[[list[str]], "tuple[int | None, str]"]


@dataclass(frozen=True)
class SourceDecision:
    source: str
    reason: str


def run_sling(argv: list[str]) -> "tuple[int | None, str]":
    """Run one read-only sling command; (exit code, stdout). None on timeout or
    when the binary cannot be started. stderr is discarded, never stored."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True,
                           timeout=_SLING_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None, ""
    return r.returncode, r.stdout or ""


def _parse(code: "int | None", out: str) -> "tuple[dict[str, Any] | None, str | None, bool]":
    """(payload, failure reason, partial)."""
    if code is None:
        return None, "timeout", False
    partial = code == _SLING_PARTIAL_EXIT
    if code != 0 and not partial:
        return None, _EXIT_REASONS.get(code, "error"), False
    try:
        doc = json.loads(out)
    except (TypeError, ValueError):
        return None, "unparseable", False
    if not isinstance(doc, dict):
        return None, "unexpected_shape", False
    return doc, None, partial


def _same_repo(value: Any, repo: str) -> bool:
    if not isinstance(value, str) or value == "(multiple)":
        return False
    want = repo.lower()
    got = value.strip().lower()
    return got == want or ("/" not in got and got == want.split("/", 1)[1])


def _text(value: Any) -> str:
    return redact_secrets(str(value))[:200]


def _dicts(value: Any) -> list[dict[str, Any]]:
    """The dict items of a documented list field; raises on any other shape so
    the caller records the family as `unexpected_shape` and falls back."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise _Shape
    return [v for v in value if isinstance(v, dict)]


class _Shape(ValueError):
    """A sling response whose nested fields are not the documented shape."""


def _numbers(row: Mapping[str, Any], fields: Iterable[str]) -> dict[str, float]:
    return {k: row[k] for k in fields
            if isinstance(row.get(k), (int, float)) and not isinstance(row.get(k), bool)}


def select_timing_source(repo: "str | None", *, runner: Runner = run_sling,
                         which: Callable[[str], "str | None"] = shutil.which,
                         live: bool = True,
                         environ: "Mapping[str, str] | None" = None) -> SourceDecision:
    """sling when installed, signed in, and able to read `repo`; else gh.

    `sling whoami` proves a session. It cannot prove access to the repository's
    owner: sling reports only on organizations its GitHub App is installed on,
    and a data command for any other one exits 4. So a one-row, `--repo`-scoped
    `sling runs list` follows it, and its rows must belong to `repo`."""
    setting = os.getenv if environ is None else environ.get
    if not live:
        return SourceDecision(SOURCE_GH, "offline_replay")
    if str(setting("CI_SPEEDUP_TIMING_SOURCE") or "").strip().lower() == SOURCE_GH:
        return SourceDecision(SOURCE_GH, "opted_out")
    if not repo or repo.count("/") != 1 or not all(repo.split("/")):
        return SourceDecision(SOURCE_GH, "invalid_repo")
    if not which("sling"):
        return SourceDecision(SOURCE_GH, "sling_not_installed")
    whoami, failure, _ = _parse(*runner(["sling", "whoami", "--agent"]))
    if failure or not isinstance((whoami or {}).get("identity"), dict):
        return SourceDecision(SOURCE_GH, "sling_whoami_failed")
    code, out = runner(["sling", "runs", "list", "--repo", repo, "--limit", "1",
                        "--agent"])
    probe, failure, _ = _parse(code, out)
    if failure == "auth":
        return SourceDecision(SOURCE_GH, "sling_no_access")
    if failure or not isinstance((probe or {}).get("runs"), list):
        return SourceDecision(SOURCE_GH, "sling_probe_failed")
    runs = [r for r in probe["runs"] if isinstance(r, dict)]
    if not runs:
        return SourceDecision(SOURCE_GH, "sling_no_runs")
    prefix = f"https://github.com/{repo}/".lower()
    for run in runs:
        url = run.get("run_url")
        if isinstance(url, str) and not url.lower().startswith(prefix):
            return SourceDecision(SOURCE_GH, "sling_scope_mismatch")
    return SourceDecision(SOURCE_SLING, "sling_ready")


def _top_family(repo: str, by: str, runner: Runner, window: str
                ) -> "tuple[list[dict[str, Any]] | None, str | None, bool, int]":
    doc, failure, partial = _parse(*runner(
        ["sling", "top", "--by", by, "--repo", repo, "--window", window, "--agent"]))
    if failure:
        return None, failure, False, 0
    rows = doc.get("rows")
    if not isinstance(rows, list):
        return None, "unexpected_shape", False, 0
    kept: list[dict[str, Any]] = []
    dropped = 0
    for row in rows:
        if not isinstance(row, dict) or not _same_repo(row.get("repo"), repo):
            dropped += 1
            continue
        kept.append({"key": _text(row.get("key")), **_numbers(row, _TOP_FIELDS)})
    if not kept:
        return None, "no_rows_for_repo", False, dropped
    return kept, None, partial, dropped


def _phase_family(repo: str, runner: Runner, window: str
                  ) -> "tuple[dict[str, Any] | None, str | None, bool]":
    doc, failure, partial = _parse(*runner(
        ["sling", "time", "--repo", repo, "--window", window, "--agent"]))
    if failure:
        return None, failure, False
    if doc.get("repo") is not None and not _same_repo(doc.get("repo"), repo):
        return None, "scope_mismatch", False
    phases = doc.get("phases")
    if doc.get("level") != "repo" or not isinstance(phases, list):
        return None, "unexpected_shape", False
    kept = [{"phase": _text(p.get("phase")), "label": _text(p.get("label")),
             **_numbers(p, _PHASE_FIELDS)}
            for p in phases if isinstance(p, dict)]
    meta = doc.get("meta") if isinstance(doc.get("meta"), dict) else {}
    try:
        truncated = [_text(t.get("key")) for t in _dicts(meta.get("truncated"))
                     if t.get("key") is not None]
    except _Shape:
        return None, "unexpected_shape", False
    return {"phases": kept, "truncated_phases": truncated}, None, partial


def _critical_path_one(name: str, cp: Mapping[str, Any]) -> dict[str, Any]:
    """One workflow's critical path, documented fields only; raises `_Shape`
    when a nested field is not the documented list."""
    path = cp.get("path")
    if path is not None and not isinstance(path, list):
        raise _Shape
    hops = [{"job_name": _text(hop.get("job_name")), "label": _text(hop.get("label")),
             "cells": [{"group": _text(c.get("group")), **_numbers(c, ("p50_ms", "n"))}
                       for c in _dicts(hop.get("cells"))]}
            for hop in _dicts(cp.get("hops"))]
    return {
        "workflow": _text(name),
        "path": [_text(p) for p in (path or [])],
        **_numbers(cp, ("runs", "path_runs", "min_sample")),
        "hops": hops,
        "total": [{"group": _text(t.get("group")), **_numbers(t, ("p50_ms",))}
                  for t in _dicts(cp.get("total"))],
    }


def _critical_path_family(repo: str, workflows: list[str], runner: Runner, window: str
                          ) -> "tuple[list[dict[str, Any]] | None, str | None, bool, list[dict[str, str]]]":
    """(paths, failure, partial, missing). `missing` names each workflow whose
    read failed while another answered, so a dropped workflow is recorded."""
    paths: list[dict[str, Any]] = []
    missing: list[dict[str, str]] = []
    any_partial = False
    last_failure: "str | None" = None
    for name in workflows[:_SLING_CRITICAL_PATH_WORKFLOWS_MAX]:
        doc, failure, partial = _parse(*runner(
            ["sling", "time", "--repo", repo, "--workflow", name, "--window", window,
             "--agent"]))
        cp = (doc or {}).get("critical_path")
        if not failure and not isinstance(cp, dict):
            failure = "unexpected_shape"
        if not failure:
            try:
                paths.append(_critical_path_one(name, cp))
            except _Shape:
                failure = "unexpected_shape"
        if failure:
            last_failure = failure
            missing.append({"workflow": _text(name), "reason": failure})
            continue
        any_partial = any_partial or partial
    if not paths:
        return None, last_failure or "no_workflows", False, []
    return paths, None, any_partial or bool(missing), missing


def build_timing_sources(repo: str, decision: SourceDecision, *,
                         runner: Runner = run_sling,
                         workflows: "Iterable[str]" = ()) -> dict[str, Any]:
    """The findings.json stamp: `timing_sources` (always) and `sling_timings`
    (only when at least one family came from sling)."""
    families = {f: SOURCE_GH for f in SLING_FAMILIES}
    families.update({f: SOURCE_GH for f in GH_ONLY_FAMILIES})
    fallbacks: list[dict[str, str]] = []
    partial: list[str] = []
    skipped: list[str] = []
    data: dict[str, Any] = {}
    dropped = 0
    source, reason = decision.source, decision.reason
    if source == SOURCE_SLING:
        window = f"{_SLING_WINDOW_DAYS}d"
        results: dict[str, "tuple[Any, str | None, bool]"] = {}
        for fam, by in (("workflow_hotspots", "workflow"), ("job_hotspots", "job")):
            rows, failure, part, n = _top_family(repo, by, runner, window)
            dropped += n
            results[fam] = (rows, failure, part)
        results["phase_percentiles"] = _phase_family(repo, runner, window)
        *cp_result, cp_missing = _critical_path_family(
            repo, [w for w in workflows if isinstance(w, str) and w], runner, window)
        results["critical_path"] = tuple(cp_result)
        # A long-pole workflow whose read failed while another answered: the
        # family stays on sling for the rest, and the missing one is recorded.
        fallbacks.extend({"family": "critical_path", **m} for m in cp_missing)
        for fam in SLING_FAMILIES:
            value, failure, part = results[fam]
            if failure in _SKIPPED_REASONS:
                skipped.append(fam)
                logger.debug("sling %s not asked: %s", fam, failure)
                continue
            if failure is not None:
                fallbacks.append({"family": fam, "reason": failure})
                logger.debug("sling %s fell back to gh: %s", fam, failure)
                continue
            families[fam] = SOURCE_SLING
            data[fam] = value
            if part:
                partial.append(fam)
        if not data:
            source, reason = SOURCE_GH, "sling_families_failed"
    stamp: dict[str, Any] = {"timing_sources": {
        "timing_source": source,
        "reason": reason,
        "families": families,
        "gh_only_reasons": dict(GH_ONLY_FAMILIES),
        "fallbacks": fallbacks,
        "partial_families": partial,
        "skipped_families": skipped,
        "sling_rows_dropped_other_repo": dropped,
        "window_days": _SLING_WINDOW_DAYS if decision.source == SOURCE_SLING else None,
    }}
    if data:
        stamp["sling_timings"] = data
    return stamp


def timing_source_cell(sources: Mapping[str, Any]) -> str:
    """The Coverage cell of the report's Timing source row, from fixed labels.

    Every number the report renders is computed from gh's per-run job timelines,
    required checks and job logs: the sling families are recorded in
    findings.json (`sling_timings`) and never feed a rendered number, so the row
    never credits sling with one. A sling read that failed is named too, and a
    read that was never attempted is named as not asked, never as failed."""
    families = sources.get("families") if isinstance(sources.get("families"), dict) else {}
    on_sling = [FAMILY_LABELS[f] for f in SLING_FAMILIES
                if families.get(f) == SOURCE_SLING]
    if not on_sling:
        why = REASON_LABELS.get(str(sources.get("reason")), "sling not used")
        return f"gh for every timing ({why})"
    on_gh = [FAMILY_LABELS[f] for f in GH_ONLY_FAMILIES]
    skipped_set = {f for f in (sources.get("skipped_families") or [])
                   if f in SLING_FAMILIES}
    failed = [FAMILY_LABELS[f] for f in SLING_FAMILIES
              if families.get(f) != SOURCE_SLING and f not in skipped_set]
    skipped = [FAMILY_LABELS[f] for f in SLING_FAMILIES
               if families.get(f) != SOURCE_SLING and f in skipped_set]
    cell = (f"gh: {', '.join(on_gh)} (every number in this report); "
            f"sling, recorded in findings.json only: {', '.join(on_sling)}")
    if failed:
        cell += f"; sling read failed: {', '.join(failed)}"
    if skipped:
        cell += f"; {SKIPPED_LABEL}: {', '.join(skipped)}"
    return cell


def verification_timing_source(baseline_doc: Any) -> dict[str, str]:
    """The per-run timing source of the audit being verified, and of the
    verification itself. Verification samples per-run job timelines, which only
    gh supplies, so `after` is gh; a baseline from before this stamp existed was
    gh too."""
    before = SOURCE_GH
    if isinstance(baseline_doc, dict):
        sources = baseline_doc.get("timing_sources")
        families = sources.get("families") if isinstance(sources, dict) else None
        if isinstance(families, dict) and families.get("per_run_timelines"):
            before = str(families["per_run_timelines"])
    return {"before": before, "after": SOURCE_GH}
