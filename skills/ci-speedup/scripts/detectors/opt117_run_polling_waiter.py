"""Jobs that hold a runner while polling the status of another Actions run."""

from __future__ import annotations

from collections.abc import Iterable
import math
import re
from typing import Any

from . import CollectedRuns, Pattern

MIN_MEASURED_RUNS = 3
DOMINANT_WAIT_SHARE = 0.5
MAX_FAILURE_JOB_PROBES = 4

_TITLE = "Job holds a runner while polling another run"  # report-defaults: internal
_FIX_STRATEGY = "replace-run-polling-with-completion-handoff"  # report-defaults: internal
_ANCHOR = "opt117--job-holds-a-runner-while-polling-another-run"  # report-defaults: internal
_SHELL_LOOP = re.compile(
    r"(?ms)^[ \t]*(?:while|until|for)\b[^\n]*"
    r"(?:;[ \t]*do[ \t]*\n|\n[ \t]*do[ \t]*\n)(.*?)^[ \t]*done\b"
)  # report-defaults: internal
_SHELL_CALL = re.compile(r"^[ \t]*(?:[A-Za-z_]\w*=\$\()?((?:gh|curl)\s+[^\n]+)")  # report-defaults: internal
_API_ROUTE = r"/(?:actions/runs(?:[/\s?\"']|$)|check-runs(?:[\s?\"']|$))"  # report-defaults: internal
_COMPLETION_TEST = re.compile(
    r"(?m)^\s*(?:if\s+)?(?:\[|test\s|case\s).*(?:completed|status|conclusion)"
)  # report-defaults: internal
_JS_POLL = re.compile(
    r"(?m)^[ \t]*(?:const\s+\w+\s*=\s*|const\s+\{[^\n}]+\}\s*=\s*)?"
    r"await\s+github\.rest\.(?:actions\.(?:getWorkflowRun|listWorkflowRuns|"
    r"listWorkflowRunsForRepo)|checks\.(?:get|listForRef))\s*\("
)  # report-defaults: internal


def _shell_status_call(line: str) -> bool:
    match = _SHELL_CALL.match(line)
    if not match:
        return False
    command = match[1]
    if re.search(r"(?:^|\s)(?:--help|-h|--version)(?:\s|$)", command):
        return False
    if re.match(r"gh\s+run\s+(?:view|list)\b", command):
        return True
    method = re.search(r"(?:^|\s)(?:-X\s*|--(?:request|method)(?:\s+|=))([A-Za-z]+)", command)
    if method and method[1].upper() != "GET":
        return False
    # Data flags can turn an implicit GET into a POST.
    if re.search(r"(?:^|\s)(?:-f|-F|-d|--(?:raw-field|field|data[\w-]*|input))(?:[=\s]|$)", command):
        return False
    routes = rf"(?:^|[\s\"'])(?:/?repos|https://api\.github\.com/repos)/[^\s\"']+{_API_ROUTE}"
    return bool(re.match(r"(?:gh\s+api|curl)\b", command) and re.search(routes, command)
                and (not command.startswith("curl") or "https://api.github.com/" in command))


def _is_shell_wait(script: str) -> bool:
    # A here-document may contain an inert copy of the same script.
    if "<<" in script or "${{" in script:
        return False
    lines = [line for line in script.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if len(lines) == 1 and re.match(r"^\s*gh\s+run\s+watch\s+[^;&|]+$", lines[0]):
        return not re.search(r"\s(?:--help|-h|--version)(?:\s|$)", lines[0])
    for loop in _SHELL_LOOP.finditer("\n".join(lines)):
        body = loop[1]
        if (_COMPLETION_TEST.search(body) and re.search(r"\b(?:break|return|exit)\b", body)
                and re.search(r"(?m)^\s*sleep\s+\S+", body)
                and any(_shell_status_call(line) for line in body.splitlines())):
            return True
    return False


def _is_js_wait(script: str) -> bool:
    if "/*" in script or "${{" in script or "`" in script:
        return False
    loops = re.finditer(
        r"(?ms)^([ \t]*)(?:while|for)\s*\([^\n]*\)\s*\{[ \t]*\n(.*?)^\1\}",
        script,
    )
    return any(
        _JS_POLL.search(body)
        and re.search(r"(?m)^\s*if\s*\([^\n]*(?:status|conclusion|completed)", body)
        and re.search(r"(?m)^\s*(?:if\b[^\n]*\s+)?(?:break|return)\b", body)
        and re.search(r"(?m)^\s*await\s+(?:sleep\s*\(|new\s+Promise\([^\n]*setTimeout\s*\()", body)
        for _, body in (loop.groups() for loop in loops)
    )


def _step_name(step: dict[str, Any]) -> str:
    if isinstance(step.get("name"), str):
        return step["name"]
    source = step.get("run") or step.get("uses")
    return f"Run {source.strip().splitlines()[0]}" if isinstance(source, str) and source.strip() else ""


def _poll_steps(workflow: dict, job: dict) -> Iterable[tuple[str, str]]:
    from workflow_steps import job_walk

    defaults = workflow.get("defaults") or {}
    job_defaults = job.get("defaults") or {}
    workflow_run = defaults.get("run") if isinstance(defaults, dict) else None
    job_run = job_defaults.get("run") if isinstance(job_defaults, dict) else None
    shell = ((job_run.get("shell") if isinstance(job_run, dict) else None)
             or (workflow_run.get("shell") if isinstance(workflow_run, dict) else None))
    runner = job.get("runs-on")
    # The command parser below handles POSIX shells. Per-step shells override it.
    posix_default = isinstance(runner, str) and runner.startswith(("ubuntu-", "macos-"))
    walk = job_walk(job)
    if walk.groups or walk.background or walk.malformed_groups:
        return
    leaves = walk.leaves
    names = [_step_name(leaf.step) for leaf in leaves]
    for leaf, name in zip(leaves, names):
        if not name or "${{" in name or names.count(name) != 1:
            continue
        step = leaf.step
        command = step.get("run")
        step_shell = step.get("shell") or shell
        posix = posix_default if step_shell is None else step_shell in ("sh", "bash")
        if isinstance(command, str) and posix and _is_shell_wait(command):
            yield name, "shell polling"
        action = step.get("uses")
        args = step.get("with") or {}
        script = args.get("script") if isinstance(args, dict) else None
        if (isinstance(action, str) and action.startswith("actions/github-script@")
                and isinstance(script, str) and _is_js_wait(script)):
            yield name, "github-script polling"


def _observations(runs: list, job_name: str, step_name: str, timeout: Any) -> tuple[list, int]:
    from collect_runs import _billable_equiv_min, _job_duration_s, _step_duration_s

    samples = []
    timeouts = 0
    for jobs in runs:
        jobs = [job for job in jobs if job.get("name") == job_name]
        if len(jobs) != 1:
            continue
        job = jobs[0]
        job_seconds = _job_duration_s(job)
        billed = _billable_equiv_min(job)
        steps = [step for step in job.get("steps") or [] if step.get("name") == step_name]
        if not (job_seconds and billed and len(steps) == 1):
            continue
        seconds = _step_duration_s(steps[0], job)
        if not seconds or seconds > job_seconds:
            continue
        conclusion = job.get("conclusion")
        at_timeout = (
            conclusion == "timed_out"
            or (conclusion in {"failure", "cancelled"} and isinstance(timeout, int) and billed == timeout)
        )
        timeouts += int(at_timeout)
        dominant = seconds / job_seconds > DOMINANT_WAIT_SHARE
        # Use the original billing boundary after removing the wait. Never claim
        # cancelled or failed attempts would have completed under the new trigger.
        recoverable = billed - math.ceil((job_seconds - seconds) / 60) if (
            dominant and conclusion == "success" and steps[0].get("conclusion") == "success"
        ) else 0
        samples.append((dominant, recoverable))
    return samples, timeouts


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from collect_runs import _new_finding

    for path, workflow in context.workflows.items():
        volume = context.volumes.get(path)
        completed = {
            run["id"]: run for run in context.all_status_runs.get(path, ())
            if run.get("status") == "completed" and isinstance(run.get("id"), int)
        }
        runs = None
        jobs = workflow.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                continue
            name = job.get("name", job_id)
            if not isinstance(name, str) or "${{" in name or job.get("strategy"):
                continue
            candidates = list(_poll_steps(workflow, job))
            if len(candidates) != 1:
                continue
            step, method = candidates[0]
            if runs is None:
                runs = context.jobs.get(path) or []
                if completed and context.cached_jobs:
                    cached = {run_id: context.cached_jobs(run_id) for run_id in completed}
                    runs = [payload for payload in cached.values() if payload is not None]
                    if context.sample_jobs:
                        missing_failures = [
                            run for run_id, run in completed.items()
                            if cached[run_id] is None
                            and run.get("conclusion") in {"timed_out", "failure", "cancelled"}
                        ][:MAX_FAILURE_JOB_PROBES]
                        if missing_failures:
                            runs += context.sample_jobs(missing_failures)
            samples, timeouts = _observations(runs, name, step, job.get("timeout-minutes"))
            dominant = sum(is_dominant for is_dominant, _ in samples)
            if samples and dominant <= len(samples) * DOMINANT_WAIT_SHARE:
                continue

            evidence = f"`{name}` holds a runner in step `{step}` ({method}) while reading another Actions run's status."
            if samples:
                evidence += f" The wait dominated {dominant} of {len(samples)} timed job occurrences."
            if timeouts:
                jobs_label = "job" if timeouts == 1 else "jobs"
                evidence += f" {timeouts} sampled {jobs_label} timed out or ended at the configured timeout."
            saving = None
            reason = f"fewer than {MIN_MEASURED_RUNS} sampled runs have matching job and polling-step timings"
            note = ""
            if len(samples) >= MIN_MEASURED_RUNS:
                reason = "the completed-run population was unavailable"
            if len(samples) >= MIN_MEASURED_RUNS and completed:
                reason = "the workflow's 30-day run count was unavailable"
                if volume:
                    modeled = round(sum(minutes for _, minutes in samples) / len(completed) * volume, 1)
                    if modeled:
                        saving = modeled
                        note = (
                            f"Modeled from {len(completed)} sampled completed workflow runs before any measured-compute cap: "
                            f"{modeled:g} runner-min/month saved, 0 runner-min/month added, "
                            f"{modeled:g} runner-min/month net saving. Assumes an event handoff to the "
                            "unchanged follow-up job with no extra job. Timeout and failed jobs contribute "
                            "no saving."
                        )
                    else:
                        reason = "the sampled successful waits did not change the rounded minutes billed"
            finding = _new_finding(
                "OPT117", "MEDIUM", _TITLE, path, name, evidence + (" " + note if note else ""),
                _FIX_STRATEGY, _ANCHOR, 0,
                rm=saving, size_note=note, realization="none",
            )
            finding["sizing_basis"] = "modeled"
            finding["wall_clock_unsized_reason"] = "the event handoff's effect on required-check completion has not been measured"
            if saving is None:
                finding["runner_min_unsized_reason"] = reason
            yield finding


PATTERN = Pattern(
    id="OPT117",
    kind="measured",
    detect=detect,
    sizing={"model": "measured", "cap_to_measured_compute": True},
)
