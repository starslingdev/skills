"""Read-only Actions exposure for workflows enabled on personal forks."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
import re
from typing import Any

from . import CollectedRuns, Pattern
from runner_pricing import RunnerClassifier


_TITLE = "Active Actions workflows on a personal fork can consume compute"  # report-defaults: internal
_FIX = "scope-actions-on-a-personal-fork"  # report-defaults: internal
_ANCHOR = "opt126--active-actions-workflows-on-a-personal-fork-can-consume-compute"  # report-defaults: internal
_DAILY_UTC = re.compile(r"(?:[0-5]?\d) (?:[01]?\d|2[0-3]) \* \* \*")  # report-defaults: internal
_LITERAL_BRANCH = re.compile(r"[A-Za-z0-9._/-]+")  # report-defaults: internal
_MATRIX_RUNNER = re.compile(r"\s*\$\{\{\s*matrix\.([\w-]+)\s*\}\}\s*")  # report-defaults: internal
_SHIPPING = re.compile(r"(?<![a-z0-9])(?:deploy|release|publish)(?![a-z0-9])", re.I)  # report-defaults: internal
_SECRET_USE = re.compile(r"\$\{\{\s*secrets(?:\.|\[)", re.I)  # report-defaults: internal
_OBSERVATION = "the audit has not established which fork runs can be removed"  # report-defaults: internal

FORK_ACTIONS_RAILS = (
    "Ask which CI checks this personal fork needs. Consider disabling Actions on the fork "
    "until CI is needed, disabling unwanted workflows, or narrowing their triggers.",
    "Before enabling or changing fork CI, audit inherited schedules, push branches, runner "
    "matrices, release jobs, environments and secrets. Review Dependabot schedules too.",
    "Keep needed checks. Ask the fork owner before changing Actions settings, editing "
    "workflows, or starting jobs. Do not copy secrets from the parent.",
)  # report-defaults: internal


def explicit_push_branches(doc: Mapping[str, Any]) -> set[str]:
    on = doc.get("on") or doc.get(True)
    push = on.get("push") if isinstance(on, dict) else None
    branches = push.get("branches") if isinstance(push, dict) else None
    if not isinstance(branches, list) or not all(isinstance(name, str) for name in branches):
        return set()
    # Negative patterns can override a literal inclusion. Do not infer absence
    # from a set whose effective inclusions we cannot establish.
    if any(name.startswith("!") for name in branches):
        return set()
    return {name for name in branches if _LITERAL_BRANCH.fullmatch(name)}


def _runner_legs(spec: dict) -> list[str] | None:
    """Resolve simple literal axes without guessing about dynamic matrices."""
    from scan import _opt102_matrix_legs

    runner = spec.get("runs-on")
    strategy = spec.get("strategy")
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    if not isinstance(runner, str):
        return None
    if matrix is not None and (
            not isinstance(matrix, dict) or not matrix or {"include", "exclude"} & matrix.keys()
            or not all(isinstance(axis, list) and axis and all(
                type(item) in (str, int, float) and ("$" + "{{") not in str(item) for item in axis
            ) for axis in matrix.values())):
        return None
    expression = _MATRIX_RUNNER.fullmatch(runner)
    labels = [
        leg.get(expression[1], "") if expression else runner for leg in _opt102_matrix_legs(spec)
    ]
    if not labels or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", label) for label in labels):
        return None
    return labels


def workflow_risks(doc: Mapping[str, Any], branch_names: set[str] | None,
                   *, classify: RunnerClassifier | None = None) -> dict:
    from collect_runs import _GHA_DEFAULT_JOB_TIMEOUT_S, _opt81_runner_class
    from scan import _on_schedules

    classify = classify or _opt81_runner_class
    schedules = [
        row for row in _on_schedules(doc.get("on") or doc.get(True))
        if isinstance(row, dict) and isinstance(row.get("cron"), str)
        and row["cron"].strip()
    ]
    jobs = doc.get("jobs")
    signals: list[str] = []
    if schedules:
        signals.append("scheduled triggers")
    if branch_names is not None and explicit_push_branches(doc) - branch_names:
        signals.append("push filters for branches absent from the fork")
    runner_risk = shipping = False
    model_legs: list[dict] = []
    model_complete = isinstance(jobs, dict) and bool(jobs)
    timeout_cap = int(_GHA_DEFAULT_JOB_TIMEOUT_S / 60)
    for key, job in (jobs.items() if isinstance(jobs, dict) else ()):
        if not isinstance(job, dict):
            model_complete = False
            continue
        releases = _SHIPPING.search(f"{key} {job.get('name') or ''}")
        shipping |= bool(releases and (job.get("environment")
                                       or _SECRET_USE.search(json.dumps(job, default=str))))
        labels = _runner_legs(job)
        classes = [classify(label) for label in labels or ()]
        # A fixed runner remains known even when the matrix cannot be sized.
        label = job.get("runs-on")
        literal_class = classify(label) if isinstance(label, str) and not labels else None
        runner_risk |= any(kind and (kind[0] == "github-larger"
                                     or kind[1] in {"macos", "windows"})
                           for kind in [*classes, literal_class])
        timeout = job.get("timeout-minutes", timeout_cap)
        if (not labels or type(timeout) is not int or not 0 < timeout <= timeout_cap
                or any(not kind or kind[0] not in {"github-standard", "github-slim"}
                       for kind in classes)):
            model_complete = False
            continue
        model_legs.extend({"label": label, "timeout_minutes": timeout} for label in labels)
    if runner_risk:
        signals.append("macOS, Windows, or larger-runner jobs")
    if shipping:
        signals.append("release, deploy, or publish jobs using secrets or an environment")
    if not signals:
        return {}
    return {
        "signals": signals,
        "daily_utc_schedules": (len(schedules) if schedules and all(
            not row.get("timezone") and _DAILY_UTC.fullmatch(str(row.get("cron")))
            for row in schedules) else None),
        "modeled_legs": model_legs if model_complete else None,
    }


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    for workflow, signals in sorted(context.personal_fork_workflows.items()):
        has_no_runs = context.all_status_runs.get(workflow) == [] and context.volumes.get(workflow) == 0
        yield {
            "title": _TITLE, "severity": "MEDIUM", "pattern_class": "data-driven",
            "workflow_file": workflow, "line": 0, "affected_jobs": [],
            "fix_strategy": _FIX, "catalog_anchor": _ANCHOR,
            "evidence": ("Repository metadata confirms a personally owned fork and GitHub "
                         "reports Actions and this workflow enabled. The workflow declares "
                         + ", ".join(signals["signals"]) + "."),
            "measured_signal": "repository and workflow Actions settings plus workflow YAML",
            "runner_min_saving": None, "runner_min_unsized_reason": _OBSERVATION,
            "personal_fork_actions": {**signals, "no_runs": has_no_runs},
        }


PATTERN = Pattern("OPT126", "measured", detect)
