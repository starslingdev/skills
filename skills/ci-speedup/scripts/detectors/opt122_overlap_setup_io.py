"""Detect a measured opportunity to overlap bounded setup I/O on one runner."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
import re
from typing import Any

from . import CollectedRuns, Pattern

MIN_IO_STEP_S = 5
TITLE = "Setup I/O runs before an independent install"  # report-defaults: internal
FIX = "overlap-setup-io"  # report-defaults: internal

# report-defaults: internal — syntax recognizers, not sizing cutoffs.
_RUSTUP = re.compile(
    r"rustup\s+(?:target\s+add|toolchain\s+install)\s+[a-zA-Z0-9][\w.-]*"
)  # report-defaults: internal
_APT = re.compile(
    r"(?:sudo\s+)?apt-get\s+update\s*&&\s*(?:sudo\s+)?apt-get\s+install"
    r"(?:\s+(?:-y|--yes|--no-install-recommends))*\s+(?:jq|unzip|ca-certificates)"
)  # report-defaults: internal
_PULL = re.compile(r"docker\s+(?:image\s+)?pull\s+[a-zA-Z0-9][\w./:@-]*")  # report-defaults: internal
_INSTALL = re.compile(r"npm\s+ci\s+--ignore-scripts")  # report-defaults: internal
_PLAIN_STEP_KEYS = {"name", "run", "id"}  # report-defaults: internal
SETUP_IO_RAILS = (
    "Consider starting the setup I/O while the independent installation runs, after its prerequisites.",
    "Wait for the background command and check its exit status before use. "
    "A background step that dies must fail the job.",
    "Keep container startup and readiness checks in the foreground. If caching a toolchain, "
    "require a validity check for the exact toolchain or target and fall back to the download.",
)  # report-defaults: internal


def setup_download(command: str) -> str | None:
    """The narrow literal commands shared by OPT2 and the measured overlap."""
    if len(command.splitlines()) != 1:
        return None
    if _RUSTUP.fullmatch(command):
        return "Rust toolchain download"
    if _APT.fullmatch(command):
        return "APT index refresh and package install"
    if _PULL.fullmatch(command):
        return "image pull"
    return None


def _by_name(steps: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    found = [step for step in steps if step.get("name") == name]
    return found[0] if len(found) == 1 else None


def _opportunities(
    workflow: dict[str, Any], job: dict[str, Any], log: str, display_job: str,
) -> Iterable[tuple[list[str], float, float]]:
    from collect_runs import (
        _opt79_yaml_step_display, _opt80_log_records, _opt83_match_yaml_job,
        _step_category, _step_span,
    )

    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return
    match = _opt83_match_yaml_job(jobs, display_job)
    if match is None:
        return
    _, spec = match
    if any(obj.get("env") or obj.get("defaults") for obj in (workflow, spec)):
        return
    if spec.get("container") or spec.get("services"):
        return
    yaml_steps = spec.get("steps")
    measured = job.get("steps")
    if not isinstance(yaml_steps, list) or not isinstance(measured, list):
        return
    if not all(isinstance(step, dict) for step in (*yaml_steps, *measured)):
        return
    names = [_opt79_yaml_step_display(step) for step in yaml_steps]
    records, _, _ = _opt80_log_records(log)
    command_times: dict[str, list[datetime]] = {}
    prefix = "##[group]Run "
    for timestamp, raw in records:
        if raw.startswith(prefix):
            command_times.setdefault(raw[len(prefix):].strip(), []).append(timestamp)
    def timed(step: dict[str, Any], command: str) -> tuple[datetime, datetime] | None:
        if set(step) - _PLAIN_STEP_KEYS:
            return None
        name = _opt79_yaml_step_display(step)
        if not name or names.count(name) != 1:
            return None
        category = _step_category(name)
        # Native unnamed steps may have no display category. Command
        # classification still establishes the kind of work they ran.
        if category not in ("setup", "install") and not (
                category == "other" and name.startswith("Run ")):
            return None
        row = _by_name(measured, name)
        if row is None or row.get("conclusion") != "success":
            return None
        span = _step_span(row, job)
        if span and any(span[0] <= time <= span[1] for time in command_times.get(command, [])):
            if (span[1] - span[0]).total_seconds() >= MIN_IO_STEP_S:
                return span
        return None

    for index, install in enumerate(yaml_steps):
        install_cmd = str(install.get("run") or "").strip()
        if not _INSTALL.fullmatch(install_cmd) or not (install_span := timed(install, install_cmd)):
            continue
        first_start, install_end = install_span
        kinds = []
        setup_s = 0.0
        for setup in reversed(yaml_steps[:index]):
            command = str(setup.get("run") or "").strip()
            kind = setup_download(command)
            # Installing new trust roots can change the package registry
            # connection for the other arm. Keep that work in order.
            if kind is None or command.rsplit(maxsplit=1)[-1] == "ca-certificates":
                break
            span = timed(setup, command)
            if span is None or span[1] > first_start:
                break
            setup_s += (span[1] - span[0]).total_seconds()
            kinds.append(kind)
            first_start = span[0]
        if kinds:
            yield list(reversed(kinds)), setup_s, (install_end - install_span[0]).total_seconds()


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from collect_runs import _catalog_anchor, _new_finding

    if context.log_dir is None or context.tree_dirty:
        return
    for entry in context.pole_logs:
        path_name = entry.get("file")
        workflow = entry.get("workflow_file")
        job_name = entry.get("job")
        if not isinstance(path_name, str) or Path(path_name).name != path_name:
            continue
        doc = context.workflows.get(workflow)
        if not isinstance(doc, dict) or not isinstance(job_name, str) or entry.get("job_id") is None:
            continue
        job = next((job for jobs in context.jobs.get(workflow, ()) for job in jobs
                    if str(job.get("id")) == str(entry["job_id"])), None)
        if job is None:
            continue
        try:
            path = context.log_dir / path_name
            if path.is_symlink():
                continue
            log = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        best = max(_opportunities(doc, job, log, job_name), default=None,
                   key=lambda item: min(item[1:]))
        if best is None:
            continue
        kinds, setup_s, install_s = best
        ceiling = min(setup_s, install_s)
        setup_types = ", ".join(dict.fromkeys(kinds))
        evidence = (
            f"Setup I/O ({setup_types}) took {setup_s:g}s before a separate "
            f"{install_s:g}s dependency install in the drilled job. "
            f"Possible overlap is at most {ceiling:g}s in this capture, before contention."
        )
        finding = _new_finding(
            "OPT122", "MEDIUM", TITLE, workflow, job_name, evidence,
            FIX, _catalog_anchor("OPT122", TITLE), 0, realization="none",
        )
        reason = "overlap and contention have not been measured on the same runner"
        finding.update(
            pattern_class="structural", risk="MEDIUM", sizing_basis="uncredited",
            guardrail=" ".join(SETUP_IO_RAILS[1:]),
            rollout="Compare the same test and setup workload on the same runner, with the same pass criteria.",
            runner_min_unsized_reason=reason, wall_clock_unsized_reason=reason,
            setup_io_overlap={"setup_s": setup_s, "install_s": install_s, "ceiling_s": ceiling},
        )
        entry["detector_setup_io_observation"] = True
        yield finding


PATTERN = Pattern(id="OPT122", kind="log", detect=detect)
