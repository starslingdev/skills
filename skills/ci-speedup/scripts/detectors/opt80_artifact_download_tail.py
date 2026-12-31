"""OPT80's separate artifact-download timings and scoped log evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any

from . import CollectedRuns, Pattern

ARTIFACT_LOG_READ_CAP = 4
ARTIFACT_JOB_LIST_READ_CAP = 4

_DOWNLOAD = re.compile(r"actions/download-artifact@[^\s]+", re.I)  # report-defaults: internal
_CHUNK_TIMEOUT = re.compile(
    r"(?:(?:##\[(?:debug|error)\])?(?:response\.message: Artifact download failed: )?)"
    r"Blob storage chunk did not respond in [1-9]\d*ms\.?$"
)  # report-defaults: internal
_INTERRUPTED = frozenset({"cancelled", "timed_out"})  # report-defaults: internal
_JOB_PERMALINK = re.compile(
    r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[1-9][0-9]*/job/[1-9][0-9]*"
)  # report-defaults: internal
_FIX = (
    "Set a short `timeout-minutes` per attempt based on the slowest healthy transfer. "
    "Allow the first attempt to fail and retry only if the first attempt failed. "
    "Use the first step's failure outcome to gate the retry; a failed retry must fail the job. "
    "Keep the job time limit above both attempts and the downstream tests. Re-measure "
    "the slow and interrupted transfers as a separate tail."
)  # report-defaults: internal
_UNSIZED = "the runner time spent on a bounded retry has not been measured"  # report-defaults: internal


@dataclass
class ProbeBudget:
    logs_left: int
    job_lists_left: int


@dataclass(frozen=True)
class Download:
    job: dict[str, Any]
    step_start: datetime
    step_end: datetime
    seconds: float
    conclusion: str


def _download_jobs(workflow: dict[str, Any]) -> dict[str, str]:
    names = {}
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return names
    for key, job in jobs.items():
        if not isinstance(job, dict) or job.get("strategy"):
            continue
        steps = [step for step in job.get("steps") or [] if isinstance(step, dict)]
        downloads = [step for step in steps if _DOWNLOAD.fullmatch(str(step.get("uses") or ""))]
        # Multiple transfers may be retries of the same artifact. Keep the timing
        # attached to one unambiguous attempt.
        if len(downloads) != 1:
            continue
        step = downloads[0]
        name = str(job.get("name") or key)
        display = str(step.get("name") or f"Run {step['uses']}")
        if ("${{" not in name + display
                and sum(other.get("name") == display for other in steps) <= 1):
            names[name] = display
    return names


def _sample_jobs(context: CollectedRuns, workflow: str,
                 budget: ProbeBudget) -> list[list[dict[str, Any]]]:
    from collect_runs import _run_config_era

    boundary, eras = context.config_eras.get(workflow) or (None, None)
    successful = [
        run for run in context.runs.get(workflow, [])
        if not boundary or _run_config_era(run, boundary, eras) == "post"
    ]
    times = [str(run.get("created_at") or "") for run in successful if run.get("created_at")]
    if not times:
        return []
    successes = {str(run["id"]) for run in successful if run.get("id")}
    samples = [rows for rows in context.jobs.get(workflow, [])
               if rows and str(rows[0].get("_run_id")) in successes]
    if context.cached_jobs is None:
        return samples
    events = {run.get("event") for run in successful}
    oldest = min(times)
    ended = [
        run for run in context.all_status_runs.get(workflow, [])
        if run.get("id") and str(run["id"]) not in successes
        and run.get("status") == "completed"
        and run.get("conclusion") in (_INTERRUPTED | {"failure"})
        and run.get("event") in events and str(run.get("created_at") or "") >= oldest
        and (not boundary or _run_config_era(run, boundary, eras) == "post")
    ]
    missing = []
    for run in ended:
        rows = context.cached_jobs(run["id"])
        if rows is None:
            missing.append(run)
        elif rows:
            samples.append(rows)
    if context.sample_jobs is not None and budget.job_lists_left:
        selected = missing[:budget.job_lists_left]
        budget.job_lists_left -= len(selected)
        if selected:
            samples.extend(context.sample_jobs(selected))
    return samples


def _observation(job: dict[str, Any], display: str) -> Download | None:
    from collect_runs import _step_span

    matches = [step for step in job.get("steps") or []
               if isinstance(step, dict) and step.get("name") == display]
    if len(matches) != 1:
        return None
    step = matches[0]
    conclusion = step.get("conclusion")
    if conclusion not in (_INTERRUPTED | {"success"}):
        return None
    if conclusion == "cancelled" and job.get("conclusion") == "timed_out":
        conclusion = "timed_out"
    span = _step_span(step, job)
    if not span:
        return None
    start, end = span
    seconds = (end - start).total_seconds()
    return Download(job, start, end, seconds, conclusion)


def _stalled(download: Download, log: str) -> bool:
    from collect_runs import _opt80_log_line

    # Read the toolkit's explicit no-response timeout in this step's own window.
    # No raw line, file name or artifact text leaves this parser.
    for line in log.splitlines():
        record = _opt80_log_line(line)
        if record:
            when, message = record
            if (download.step_start <= when <= download.step_end
                    and _CHUNK_TIMEOUT.fullmatch(message)):
                return True
    return False


def _tail_finding(context: CollectedRuns, path: str, job_name: str,
                  observations: list[Download], budget: ProbeBudget) -> dict[str, Any] | None:
    from collect_runs import (
        _OPT80_MIN_SAMPLED_OCCURRENCES, _OPT80_MIN_TAIL_RUNS,
        _OPT80_TAIL_P95_ABS_S, _OPT80_TAIL_P95_MULTIPLE, _new_finding,
        _occurrence_runner_label, _percentile,
    )

    runners = {_occurrence_runner_label(row.job) for row in observations}
    completed = [row.seconds for row in observations if row.conclusion == "success"]
    if len(runners) != 1 or None in runners or len(completed) < _OPT80_MIN_SAMPLED_OCCURRENCES:
        return None
    p50 = _percentile(completed, 50)
    p95 = _percentile([row.seconds for row in observations], 95)
    floor = max(p50 * _OPT80_TAIL_P95_MULTIPLE, p50 + _OPT80_TAIL_P95_ABS_S)
    slow = [row for row in observations if row.seconds >= floor]
    if p95 < floor or len(slow) < _OPT80_MIN_TAIL_RUNS:
        return None
    log_checks = {}
    if context.job_log and budget.logs_left:
        probe = sorted(slow, key=lambda row: row.step_start, reverse=True)[:budget.logs_left]
        budget.logs_left -= len(probe)
        for row in probe:
            log = context.job_log(row.job)
            if not log:
                result = "unavailable"
            else:
                result = "confirmed_stall" if _stalled(row, log) else "no_stall_evidence"
            log_checks[row.job["id"]] = result
    attempts = []
    for row in observations:
        job_id = str(row.job["id"])
        url = row.job.get("html_url")
        permalink = (url if isinstance(url, str) and _JOB_PERMALINK.fullmatch(url)
                     and url.endswith(f"/job/{job_id}") else None)
        attempts.append({
            "job_id": job_id, "job_url": permalink, "seconds": row.seconds,
            "conclusion": row.conclusion, "log_check": log_checks.get(row.job["id"], "not_probed"),
        })
    confirmed = sum(result == "confirmed_stall" for result in log_checks.values())
    timed_out = sum(row.conclusion == "timed_out" for row in slow)
    cancelled = sum(row.conclusion == "cancelled" for row in slow)
    excess = sum(row.seconds - p50 for row in slow)
    evidence = (
        f"The artifact download took {p50:g}s at the median for completed transfers "
        f"and {p95:g}s at p95 across {len(observations)} timed attempts. "
        f"The slow tail spans {len(slow)} attempts, including {timed_out} timed out and "
        f"{cancelled} cancelled during the step. These attempts used {excess:g}s "
        f"({excess / 60:.2f} runner-minutes) above the completed median in this sample; "
        "interrupted attempts "
        "contribute only their observed time. This is tail time spent, separate from "
        "any median effect or credited saving."
    )
    if confirmed:
        evidence += (f" Evidence of a download stall: {confirmed} sampled logs "
                     "report a storage chunk timeout.")
    else:
        evidence += " The sampled timing does not establish why the downloads were slow."
    finding = _new_finding(
        "OPT80", "MEDIUM", "Artifact downloads have a slow tail", path, job_name,
        evidence, _FIX, "opt80--checkout-stalls-on-the-tail", 0,
        realization="none", size_note=f"runner-minute effect: unsized ({_UNSIZED})")
    finding.update(
        artifact_download_tail={
            "sampled_runs": len(observations), "p50_s": p50, "p95_s": p95,
            "slow_runs": len(slow), "timed_out_runs": timed_out, "cancelled_runs": cancelled,
            "log_confirmed_stalls": confirmed, "observed_excess_s": excess,
            "attempts": attempts,
        },
        runner_min_unsized_reason=_UNSIZED, wall_clock_unsized_reason=_UNSIZED,
        guardrail=_FIX,
    )
    return finding


def detect(context: CollectedRuns):
    if context.tree_dirty:
        return
    budget = ProbeBudget(logs_left=ARTIFACT_LOG_READ_CAP, job_lists_left=ARTIFACT_JOB_LIST_READ_CAP)
    for path, workflow in sorted(context.workflows.items()):
        candidates = _download_jobs(workflow)
        if not candidates:
            continue
        samples = _sample_jobs(context, path, budget)
        for name, display in sorted(candidates.items()):
            observations = {}
            for rows in samples:
                jobs = [job for job in rows if job.get("name") == name]
                if len(jobs) != 1 or not re.fullmatch(r"[1-9][0-9]*", str(jobs[0].get("id") or "")):
                    continue
                row = _observation(jobs[0], display)
                if row is not None:
                    observations[row.job["id"]] = row
            finding = _tail_finding(context, path, name, list(observations.values()), budget)
            if finding is not None:
                yield finding


PATTERN = Pattern(id="OPT80", kind="measured", detect=detect, sizing={"model": "measured"})
