"""Measure post-summary time in the captured test step."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
import re
from typing import Any

from . import CollectedRuns, Pattern

MIN_TAIL_S = 5.0
MIN_TAIL_SHARE = 0.10
_TITLE = "Test process stays open after its final summary"  # report-defaults: internal
_FIX = "confirm-and-remove-unused-test-exporter"  # report-defaults: internal
_ANCHOR = "opt121--test-process-stays-open-after-its-final-summary"  # report-defaults: internal

_PYTEST_SUMMARY = re.compile(
    r"^=*[ \t]*(?:\d+\s+(?:passed|failed|skipped|xfailed|xpassed|deselected|warnings?|errors?)"
    r",?\s+)+in\s+\d+(?:\.\d+)?s(?:\s+\(\d+(?::\d{2}){1,2}\))?[ \t]*=*$"
)  # report-defaults: internal
_JS_TESTS = re.compile(r"^Tests(?::\s+|\s{2,})\d+\s+(?:passed|failed|skipped)\b")  # report-defaults: internal
_JS_END = re.compile(r"^(?:Time:\s+\d+(?:\.\d+)?\s*s\b|Duration\s+\d)")  # report-defaults: internal
# Lines a runner or package manager prints after the summary as it exits.
_FOOTER = re.compile(
    r"^(?:Ran all test suites\b.*|(?:\S+\s+)?Done in \d+(?:\.\d+)?m?s\.?)$"
)  # report-defaults: internal
# Test-time switches that turn the exporter off (issue #571's list).
_DISABLES = {
    "OTEL_SDK_DISABLED": {"true", "1"},
    "OTEL_TRACES_EXPORTER": {"none"},
    "DD_TRACE_ENABLED": {"false", "0"},
    "SENTRY_DSN": {""},
}  # report-defaults: internal
_EXPORTER = re.compile(
    r"\b(?:opentelemetry|otel|otlp|ddtrace|datadog|sentry(?:_sdk)?|(?:span|trace|telemetry) exporter)\b",
    re.I,
)  # report-defaults: internal
_RETRY = re.compile(
    r"connect(?:ion)? refused|timed out|timeout|failed to (?:send|export|flush)|retrying|"
    r"unavailable|ECONNREFUSED|ETIMEDOUT", re.I,
)  # report-defaults: internal


def _summaries(records: list[tuple[datetime, str]]) -> list[int]:
    indices = []
    js_summary = False
    for position, (_, line) in enumerate(records):
        if _PYTEST_SUMMARY.fullmatch(line):
            indices.append(position)
        if _JS_TESTS.match(line):
            js_summary = True
        if js_summary and _JS_END.match(line):
            js_summary = False
            indices.append(position)
    return indices


def _tail_proof(records: list[tuple[datetime, str]], start: datetime,
                end: datetime) -> dict[str, Any] | None:
    step_s = (end - start).total_seconds()
    summaries = _summaries(records)
    if not summaries or step_s <= 0:
        return None
    index = summaries[-1]
    summary_at = records[index][0]
    tail_s = (end - summary_at).total_seconds()
    if tail_s < MIN_TAIL_S or tail_s < MIN_TAIL_SHARE * step_s:
        return None
    warning = False
    for _, line in records[index + 1:]:
        if line.startswith(("##[endgroup]", "##[debug]")) or _FOOTER.match(line):
            continue
        if _EXPORTER.search(line) and _RETRY.search(line):
            warning = True
        else:
            # Active work after the summary can explain the gap on its own.
            return None
    # A wrapper emitting several independent results can continue with work
    # that has no output. Without an exporter warning, its last printed result
    # does not establish the beginning of the final process's shutdown phase.
    if not warning and len(summaries) > 1:
        return None
    return {
        "summary_at": summary_at.isoformat().replace("+00:00", "Z"),
        "completed_at": end.isoformat().replace("+00:00", "Z"),
        "step_s": step_s,
        "tail_s": tail_s,
        "exporter_warning": warning,
    }


def _exporter_disabled(context: CollectedRuns, entry: dict[str, Any]) -> bool:
    """True when the workflow or the drilled job sets a test-time exporter disable."""
    workflow = context.workflows.get(entry.get("workflow_file")) or {}
    if not isinstance(workflow, dict):
        return False
    scopes = [workflow.get("env")]
    jobs = workflow.get("jobs")
    for job_id, job in (jobs.items() if isinstance(jobs, dict) else ()):
        if isinstance(job, dict) and str(job.get("name", job_id)) == str(entry.get("job")):
            scopes.append(job.get("env"))
            scopes.extend(step.get("env") for step in job.get("steps") or ()
                          if isinstance(step, dict))
    for env in scopes:
        if not isinstance(env, dict):
            continue
        for key, off in _DISABLES.items():
            value = env.get(key)
            if value is not None and str(value).strip().lower() in off:
                return True
    return False


def _captured_job(context: CollectedRuns, entry: dict[str, Any]) -> dict[str, Any] | None:
    job_id = entry.get("job_id")
    if job_id is None:
        return None
    return next((
        job for jobs in context.jobs.get(entry.get("workflow_file"), ())
        for job in jobs if str(job.get("id")) == str(job_id)
    ), None)


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from blocking_path import _clean_log, _test_result_replay_share
    from collect_runs import _new_finding, _opt80_log_records, _step_category, _step_span

    if context.log_dir is None:
        return
    for entry in context.pole_logs:
        name = entry.get("file")
        if not isinstance(name, str) or Path(name).name != name:
            continue
        job = _captured_job(context, entry)
        if job is None:
            continue
        try:
            path = context.log_dir / name
            if path.is_symlink():
                continue
            log = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if (_test_result_replay_share(log) or {}).get("replayed"):
            continue
        captured, untimestamped, _ = _opt80_log_records(log)
        if untimestamped:
            # A dropped line could be work or a later summary inside the tail.
            continue
        disabled = _exporter_disabled(context, entry)
        clean = [(stamp, line.strip()) for stamp, raw in captured
                 for line in _clean_log(raw) if line.strip()]
        proved = []
        for step in job.get("steps") or ():
            if (_step_category(str(step.get("name") or "")) != "test"
                    or step.get("conclusion") not in (None, "success")):
                continue
            span = _step_span(step, job)
            if span is None:
                continue
            start, end = span
            records = [(ts, line) for ts, line in clean if start <= ts <= end]
            if any(previous > ts for (previous, _), (ts, _) in zip(records, records[1:])):
                continue
            proof = _tail_proof(records, start, end)
            if proof is not None and (proof["exporter_warning"] or not disabled):
                proved.append(proof)
        if not proved:
            continue
        proof = max(proved, key=lambda candidate: candidate["tail_s"])
        gap = proof["tail_s"]
        cause = ("The tail contains an exporter connection or retry warning."
                 if proof["exporter_warning"] else
                 "The cause is unclassified. Profile shutdown before changing telemetry settings.")
        evidence = (
            f"The final test summary was at {proof['summary_at']} and the step ended at "
            f"{proof['completed_at']}. The gap was {gap:g}s of a {proof['step_s']:g}s test step. "
            + cause
        )
        finding = _new_finding(
            "OPT121", "MEDIUM", _TITLE, entry["workflow_file"], entry["job"], evidence,
            _FIX, _ANCHOR, 0, realization="none",
        )
        reason = "the captured gap has no paired benchmark and does not measure recurrence"
        finding.update(
            test_exit_tail=proof, runner_min_unsized_reason=reason,
            wall_clock_unsized_reason=reason, sizing_basis="uncredited",
        )
        entry.setdefault("detector_step_observation", "OPT121")
        yield finding


PATTERN = Pattern(id="OPT121", kind="log", detect=detect)
