"""Find sequential package publishes in a successful prerequisite of PR tests."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
import re
import shlex
from typing import Any
from urllib.parse import urlsplit

from . import CollectedRuns, Pattern

_TITLE = "Workspace packages publish one at a time before CI tests"  # report-defaults: internal
_FIX = "batch-temporary-workspace-publishes"  # report-defaults: internal
_ANCHOR = "opt132--workspace-packages-publish-one-at-a-time-before-ci-tests"  # report-defaults: internal
MAX_LOG_READS = 4  # report-defaults: tracked
_LOG_LIMIT = 2 * 1024 * 1024  # report-defaults: internal
_LOOP = re.compile(
    r'for (?P<var>[a-zA-Z_]\w*) in [^;&|\n]+;\s*do\s+'
    r'(?P<command>npm publish [^;&|\n]+)[;\n]\s*done'
)  # report-defaults: internal
_PACKAGE = re.compile(r"\+ ((?:@[a-z0-9._-]+/)?[a-z0-9._-]+)@[\w.+-]+")  # report-defaults: internal
_PUBLISH = re.compile(
    r"npm notice Publishing to (\S+) with tag \S+ and \S+ access"
)  # report-defaults: internal
_TEST = re.compile(
    r"^\s*(?:(?:npm|pnpm|yarn|bun) (?:run )?(?:test(?::[\w:-]+)?|e2e)"
    r"|(?:npx|pnpm exec) (?:playwright test|cypress run|vitest run)|pytest)(?:\s|$)",
    re.MULTILINE,
)  # report-defaults: internal
_RELEASE = re.compile(r"(?:^|[-_ /])(?:deploy|deployment|release|releases|production)(?:$|[-_ /])",
                      re.I)  # report-defaults: internal

PUBLISH_RAILS = (
    "Use this only for the temporary test registry and check package dependency order.",
    "Try bounded concurrency on the same runner. Prefer the pinned tool's own option "
    "if it supports one, then measure CPU and registry limits.",
    "Collect errors from every package and fail the step if any publish failed.",
    "Compare the published package names and versions before and after. Check whether "
    "prepack or other publish scripts rebuild shared files before deciding what can run once.",
)  # report-defaults: internal


def _publish_script(script: str) -> bool:
    if "$(" in script:
        return False
    if match := _LOOP.fullmatch(script):
        command = match["command"]
        package = {f'${match["var"]}', '${' + match["var"] + '}'}
    else:
        if "\n" in script:
            return False
        command, package = script, set()
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if any(token.startswith(("--dry-run", "--json", "--silent", "--parallel",
                             "--workspace-concurrency", "--batch")) or
           re.search(r"[;&|<>\x60]", token) for token in argv):
        return False
    has_registry = ("--registry" in argv or any(arg.startswith("--registry=") for arg in argv))
    if not has_registry:
        return False
    if package:
        return argv[:2] == ["npm", "publish"] and len(argv) > 2 and argv[2] in package
    return (bool(argv) and argv[0] == "pnpm" and "publish" in argv[1:3]
            and any(arg in {"-r", "--recursive"} for arg in argv[1:]))


def _local_registry(url: str, services: set[str], hosted: bool) -> str | None:
    try:
        parsed = urlsplit(url)
        if (parsed.scheme in {"http", "https"}
                and (parsed.hostname in services
                     or (hosted and parsed.hostname in {"localhost", "127.0.0.1", "::1"}))
                and not (parsed.username or parsed.password)):
            return url.rstrip("/")
    except ValueError:
        pass
    return None


def _serial_packages(raw: str, script: str, started: datetime, completed: datetime,
                     services: set[str], *, hosted: bool) -> int:
    from blocking_path import _cache_path_stamp, _clean_log, _log_step_sections

    lines = _clean_log(raw)
    raw_lines = raw.splitlines()
    declaration = script.splitlines()
    for command, first, stop in _log_step_sections(lines):
        if command != declaration[0]:
            continue
        section = lines[first + 1:stop]
        if "##[endgroup]" not in section:
            return 0
        end = first + 1 + section.index("##[endgroup]")
        echoed = lines[first + 1:end]
        runner = next((i for i, line in enumerate(echoed) if line.startswith("shell:")), len(echoed))
        if [line.strip() for line in echoed[:runner]] != [line.strip() for line in declaration]:
            return 0

        pending = registry = None
        previous = None
        # Actions step times may be truncated to whole seconds while log lines
        # keep fractional timestamps. Accept all of the reported final second.
        end_exclusive = (completed + timedelta(seconds=1)
                         if completed.microsecond == 0 else None)
        packages: set[str] = set()
        for index in range(end + 1, stop):
            line = lines[index].strip()
            publishing = _PUBLISH.fullmatch(line)
            published = _PACKAGE.fullmatch(line)
            if publishing is None and published is None:
                if line.startswith(("npm notice Publishing to ", "npm error ", "npm ERR! ")):
                    return 0
                continue
            stamp = _cache_path_stamp(raw_lines[index].split(" ", 1)[0])
            if (stamp is None or stamp < started or (previous is not None and stamp <= previous)
                    or (stamp >= end_exclusive if end_exclusive else stamp > completed)):
                return 0
            previous = stamp
            if publishing:
                target = _local_registry(publishing[1], services, hosted)
                if pending or target is None or (registry is not None and target != registry):
                    return 0
                pending, registry = stamp, target
            elif published:
                if not pending or published[1] in packages:
                    return 0
                packages.add(published[1])
                pending = None
        return len(packages) if pending is None else 0
    return 0


def _steps(job: dict) -> Iterable[dict]:
    for step in job.get("steps") or []:
        if isinstance(step, dict):
            yield step


def _is_test_job(job: Any) -> bool:
    return isinstance(job, dict) and any(isinstance(step.get("run"), str) and _TEST.search(step["run"])
               for step in _steps(job))


def _ancestors(job: str, graph: dict) -> set[str]:
    ancestors = set()
    pending = list(graph.get(job, {}).get("needs") or [])
    while pending:
        key = pending.pop()
        if key in graph and key not in ancestors:
            ancestors.add(key)
            pending.extend(graph[key].get("needs") or [])
    return ancestors


def _publishers(workflow: str, job: str, nodes: dict,
                declarations: dict) -> Iterable[tuple[str, dict, str]]:
    from collect_runs import (
        _name_template_is_degenerate, _name_template_regex, _static_matrix_leg_match,
    )

    gates = [key for key, node in nodes.items() if (node.get("name") or key) == job]
    if not gates:
        gates = [key for key, node in nodes.items() if
                 (not _name_template_is_degenerate(name := node.get("name") or key)
                  and _name_template_regex(name).fullmatch(job))
                 or _static_matrix_leg_match(name, node.get("matrix"), job)]
    if len(gates) != 1 or _RELEASE.search(Path(workflow).stem):
        return
    gate = gates[0]
    ancestors = _ancestors(gate, nodes)
    test_jobs = {key for key in ancestors | {gate}
                 if _is_test_job(declarations.get(key) or {}) and not _RELEASE.search(key)}
    publishers = set().union(*(_ancestors(key, nodes) for key in test_jobs))
    for key in sorted(publishers):
        declaration = declarations.get(key) or {}
        name = nodes[key]["name"]
        if (not isinstance(declaration, dict) or declaration.get("environment")
                or _RELEASE.search(key) or _RELEASE.search(name)):
            continue
        for step in _steps(declaration):
            script = step.get("run")
            if (isinstance(script, str) and not _RELEASE.search(str(step.get("name") or ""))
                    and _publish_script(script.strip())):
                yield name, declaration, script.strip()


def _service_registries(declaration: dict) -> set[str]:
    # Service aliases resolve inside the job container, unlike host jobs.
    if not declaration.get("container"):
        return set()
    services = declaration.get("services") or {}
    if not isinstance(services, dict):
        return set()
    return {name for name, service in services.items()
            if isinstance(service, dict) and re.fullmatch(
                r"verdaccio/verdaccio(?::[\w.-]+)?", str(service.get("image") or ""))}


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from blocking_path import _cache_path_stamp
    from collect_runs import _new_finding, _run_config_era
    from runner_pricing import hosted_job
    from .opt118_dom_environment import _read

    if context.log_dir is None or context.tree_dirty:
        return
    gates = {(pole.get("workflow_file"), pole.get("job")) for pole in context.poles
             if pole.get("required_reachable") is True and not pole.get("non_pr_step_drill")}
    captured = {entry["job_id"]: entry for entry in context.pole_logs}
    logs: dict[Any, str | None] = {}
    seen: set[tuple[str, str]] = set()
    reads = 0
    for entry in context.pole_logs:
        workflow, job = entry.get("workflow_file"), entry.get("job")
        if (workflow, job) not in gates:
            continue
        run = next((row for row in context.jobs.get(workflow, ())
                    if any(item.get("id") == entry["job_id"] for item in row)), ())
        if not run:
            continue
        measured_gate = next(item for item in run if item.get("id") == entry["job_id"])
        boundary, eras = context.config_eras.get(workflow) or (None, None)
        run_context = {"head_sha": measured_gate.get("_run_head_sha"),
                       "created_at": measured_gate.get("_run_created_at")}
        if not boundary or _run_config_era(run_context, boundary, eras) != "post":
            continue
        gate_started = _cache_path_stamp(measured_gate.get("started_at"))
        if gate_started is None:
            continue
        declarations = (context.workflows.get(workflow) or {}).get("jobs") or {}
        for name, declaration, script in _publishers(
                workflow, job, context.graph.get(workflow) or {}, declarations):
            if (workflow, name) in seen:
                continue
            candidates = [item for item in run if item.get("name") == name
                          and item.get("conclusion") == "success"]
            if len(candidates) != 1:
                continue
            upstream = candidates[0]
            jid = upstream.get("id")
            job_end = _cache_path_stamp(upstream.get("completed_at"))
            if not jid or job_end is None or gate_started < job_end:
                continue
            step_name = f"Run {script.splitlines()[0]}"
            names = {step.get("name") or step_name for step in _steps(declaration)
                     if isinstance(step.get("run"), str) and step["run"].strip() == script}
            measured = [step for step in _steps(upstream)
                        if step.get("name") in names
                        and step.get("conclusion") == "success"]
            if len(measured) != 1:
                continue
            start = _cache_path_stamp(measured[0].get("started_at"))
            end = _cache_path_stamp(measured[0].get("completed_at"))
            if start is None or end is None or end <= start:
                continue
            if jid not in logs:
                bundled = (captured.get(jid) or {}).get("file")
                path = context.log_dir / (bundled or f"predecessor-{jid}.log")
                logs[jid] = _read(context.log_dir, path, limit=_LOG_LIMIT)
                if logs[jid] is None and context.job_log and reads < MAX_LOG_READS:
                    reads += 1
                    logs[jid] = context.job_log(upstream)
            raw = logs[jid]
            if not raw or len(raw) > _LOG_LIMIT:
                continue
            count = _serial_packages(raw, script, start, end, _service_registries(declaration),
                                     hosted=hosted_job(upstream))
            if count < 2:
                continue
            seconds = (end - start).total_seconds()
            reason = "bounded concurrent publishing has not been measured on this runner"
            evidence = (f"The sampled test-registry step published {count} packages one at a time "
                        f"and took {seconds:g}s before the required tests could finish. "
                        "This is observed step time. The effect of batching remains uncredited.")
            finding = _new_finding("OPT132", "MEDIUM", _TITLE, workflow, name,
                                   evidence, _FIX, _ANCHOR, 0, realization="none")
            finding.update(runner_min_unsized_reason=reason, wall_clock_unsized_reason=reason)
            seen.add((workflow, name))
            yield finding


PATTERN = Pattern(id="OPT132", kind="log", detect=detect, sizing={"model": "measured"})
