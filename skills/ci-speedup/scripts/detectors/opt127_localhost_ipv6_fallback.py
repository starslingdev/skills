"""Read IPv6 loopback refusals that fall back to IPv4 in a drilled test step."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
import re
from typing import Any

from . import CollectedRuns, Pattern

TITLE = "Tests reach localhost over IPv6 before an IPv4-only service"  # report-defaults: internal
FIX = "align-loopback-address"  # report-defaults: internal
_ANCHOR = "opt127--tests-reach-localhost-over-ipv6-before-an-ipv4-only-service"  # report-defaults: internal

# A refused or timed-out connect to `::1:<port>`, as Node, Go and libpq print it.
# Each shape needs an error code AND a port next to the address, so a test that
# only names `::1` (an IPv6 parsing assertion, a listen line) never matches.
_IPV6_FAILURES = (
    re.compile(r"\bconnect\s+(?:ECONNREFUSED|ETIMEDOUT)\s+::1:(\d{1,5})\b"),
    re.compile(r"\bdial tcp \[::1\]:(\d{1,5}): (?:connect: )?(?:connection refused|i/o timeout)\b"),
    re.compile(r"\(::1\), port (\d{1,5}) failed: (?:Connection refused|timeout expired)\b"),
)  # report-defaults: internal
# A later line on the same port over IPv4 that is not itself an error.
_IPV4_ERROR = re.compile(
    r"ECONNREFUSED|ETIMEDOUT|EHOSTUNREACH|refused|time(?:d)?\s*out|timeout|fail|error|unable|cannot",
    re.I,
)  # report-defaults: internal
# A server announcing the address it serves on names the address without any
# client having reached it.
_IPV4_LISTEN = re.compile(
    r"\b(?:listen(?:s|ing)?|bound|bind(?:ing)?|serving|server\s+(?:is\s+)?(?:running|started)"
    r"|running\s+(?:at|on)|started\s+(?:at|on)|available\s+(?:at|on))\b",
    re.I,
)  # report-defaults: internal
_LOCALHOST = re.compile(r"\blocalhost\b", re.I)  # report-defaults: internal
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")  # report-defaults: internal
LOCALHOST_RAILS = (
    "Confirm the stall before changing anything: on the same commit and runner, time "
    "the affected tests with the client pointed at `localhost` and again at `127.0.0.1`, "
    "with identical collected and passed test counts.",
    "If the timing differs, make the client and the server agree on the loopback address. "
    "Binding the service on both loopback addresses and giving the client an explicit "
    "address are both options; choose what fits the repo.",
    "If the comparison shows no difference, report that and stop.",
)  # report-defaults: internal
_UNSIZED = ("the log shows the IPv6 attempts failing before an IPv4 connection but does "
            "not time them against an IPv4-only run")  # report-defaults: internal


def _port(raw: str) -> int | None:
    port = int(raw)
    return port if 0 < port < 65536 else None


def _ipv6_failure_port(line: str) -> int | None:
    for pattern in _IPV6_FAILURES:
        if match := pattern.search(line):
            return _port(match[1])
    return None


def _ipv4_success(line: str, port: int) -> bool:
    if _IPV4_ERROR.search(line) or _IPV4_LISTEN.search(line):
        return False
    return re.search(rf"(?<![\d.])127\.0\.0\.1:{port}(?!\d)", line) is not None


def _fallback_proof(records: list[tuple[datetime, str]]) -> dict[str, Any] | None:
    """IPv6 loopback failures on a port, each port later reached on IPv4."""
    first_failure: dict[int, int] = {}
    failures: dict[int, int] = {}
    for position, (_, line) in enumerate(records):
        port = _ipv6_failure_port(line)
        if port is not None:
            first_failure.setdefault(port, position)
            failures[port] = failures.get(port, 0) + 1
    proved: dict[int, int] = {}
    for port, start in first_failure.items():
        success = next((position for position, (_, line) in enumerate(records)
                        if position > start and _ipv4_success(line, port)), None)
        if success is not None:
            proved[port] = success
    if not proved:
        return None
    ports = sorted(proved)
    return {
        "ports": ports,
        "ipv6_failures": sum(failures[port] for port in ports),
        "first_failure_at": _stamp(min(records[first_failure[port]][0] for port in ports)),
        "ipv4_success_at": _stamp(min(records[proved[port]][0] for port in ports)),
    }


def _stamp(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _localhost_env(context: CollectedRuns, entry: dict[str, Any],
                   step_names: set[str]) -> list[str]:
    """Env keys in the workflow, the job or its test steps whose value names `localhost`."""
    from collect_runs import _opt79_yaml_step_display, _opt83_match_yaml_job

    workflow = context.workflows.get(entry.get("workflow_file")) or {}
    if not isinstance(workflow, dict):
        return []
    scopes = [workflow.get("env")]
    jobs = workflow.get("jobs")
    # A matrix leg (`test (18)`) and an unnamed multi-line step (`Run <first line>`)
    # are matched the way GitHub names them.
    match = _opt83_match_yaml_job(jobs, str(entry.get("job"))) if isinstance(jobs, dict) else None
    if match is not None:
        _, job = match
        scopes.append(job.get("env"))
        for step in job.get("steps") or ():
            if isinstance(step, dict) and _opt79_yaml_step_display(step) in step_names:
                scopes.append(step.get("env"))
    keys = {str(key) for env in scopes if isinstance(env, dict)
            for key, value in env.items()
            if isinstance(value, str) and _LOCALHOST.search(value)
            and _ENV_KEY.fullmatch(str(key))}
    return sorted(keys)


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
        if (_test_result_replay_share(log) or {}).get("cached_lines"):
            # Replayed output describes an earlier run's connections, and its lines
            # carry this run's timestamps, so one replayed task withholds the log.
            continue
        captured, _, _ = _opt80_log_records(log)
        clean = [(stamp, line.strip()) for stamp, raw in captured
                 for line in _clean_log(raw) if line.strip()]
        best: tuple[dict[str, Any], str] | None = None
        for step in job.get("steps") or ():
            step_name = str(step.get("name") or "")
            if (_step_category(step_name) != "test"
                    or step.get("conclusion") not in (None, "success")):
                continue
            span = _step_span(step, job)
            if span is None:
                continue
            start, end = span
            proof = _fallback_proof([(ts, line) for ts, line in clean if start <= ts <= end])
            if proof is not None and (best is None
                                      or proof["ipv6_failures"] > best[0]["ipv6_failures"]):
                best = proof, step_name
        if best is None:
            continue
        proof, step_name = best
        proof["config_localhost"] = _localhost_env(context, entry, {step_name})
        ports = ", ".join(str(port) for port in proof["ports"])
        evidence = (
            f"The drilled test step logged {proof['ipv6_failures']} refused or timed-out "
            f"connection(s) to the IPv6 loopback address `::1` on port {ports}, first at "
            f"{proof['first_failure_at']}, then reached `127.0.0.1` on the same port at "
            f"{proof['ipv4_success_at']} and passed."
        )
        if proof["config_localhost"]:
            keys = ", ".join(f"`{key}`" for key in proof["config_localhost"])
            evidence += f" The job's environment names `localhost` in {keys}."
        finding = _new_finding(
            "OPT127", "MEDIUM", TITLE, entry["workflow_file"], entry["job"], evidence,
            FIX, _ANCHOR, 0, realization="none",
        )
        finding.update(
            localhost_ipv6_fallback=proof, runner_min_unsized_reason=_UNSIZED,
            wall_clock_unsized_reason=_UNSIZED, sizing_basis="uncredited",
            guardrail=LOCALHOST_RAILS[0],
        )
        entry["detector_localhost_ipv6_observation"] = True
        yield finding


def _size(finding: dict[str, Any], _critical_path: Any, _volume: Any) -> None:
    """Credit nothing: the log shows the fallback, not its cost."""
    reason = finding.get("runner_min_unsized_reason") or _UNSIZED
    finding.update(wall_clock_p50_s=None, runner_min_saving=None, tier=2,
                   realization="none", sizing_basis="uncredited",
                   runner_min_unsized_reason=reason, wall_clock_unsized_reason=reason,
                   size_note=f"uncredited: {reason}")


PATTERN = Pattern(id="OPT127", kind="log", detect=detect, sizing=_size)
