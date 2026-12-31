"""Identify duplicate builds using workflow declarations and matched run steps."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import PurePosixPath
import re
import shlex
from statistics import median
from typing import Any

from . import CollectedRuns, Pattern


@dataclass(frozen=True)
class BuildStep:
    node: str
    name: str
    label: str
    directory: str
    target: tuple[str, ...]
    cache_mode: str
    # Declared env that can change build output; cache-control keys excluded.
    environment: tuple[tuple[str, str], ...] = ()
    # Runner, container and the checkout/setup steps before the build; None
    # when a matrix expression makes a leg's value unreadable from the file.
    context: str | None = ""


@dataclass(frozen=True)
class TimedBuild:
    job: dict[str, Any]
    started: datetime
    finished: datetime

    @property
    def seconds(self) -> float:
        return (self.finished - self.started).total_seconds()


# Remote-cache access mode and credentials: a reader and its writer differ here
# by design. The cache's location (team, API server) is compared like any
# other env, since a different location is a different cache.
_CACHE_CONTROL_ENV = frozenset({
    "TURBO_CACHE", "TURBO_TOKEN", "TURBO_REMOTE_ONLY", "NX_CLOUD_ACCESS_TOKEN",
})  # report-defaults: internal


def _command(command: str) -> tuple[tuple[str, ...], str] | None:
    """Return a build identity and an explicit cache mode for a literal invocation."""
    if re.search(r"[\n\r;&|<>$\x60]", command):
        return None
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    if args[:2] == ["pnpm", "exec"]:
        args = args[2:]
    elif (args[:1] in (["pnpm"], ["npx"]) and args[1:2] in (["turbo"], ["nx"], ["tsc"])):
        args = args[1:]

    if args[:2] == ["turbo", "run"]:
        args = [args[0], *args[2:]]
    if args[:2] == ["nx", "run-many"]:
        target = ("nx", "run-many")
    else:
        base = next((prefix for prefix in (
            ("turbo", "build"), ("npm", "run", "build"), ("pnpm", "-r", "build"),
            ("pnpm", "--recursive", "build"), ("tsc", "-b"), ("tsc", "--build"),
        ) if tuple(args[:len(prefix)]) == prefix), None)
        if base is None:
            return None
        target = {("pnpm", "--recursive", "build"): ("pnpm", "-r", "build"),
                  ("tsc", "--build"): ("tsc", "-b")}.get(base, base)

    raw = iter(args[len(target):])
    selectors: set[str] = set()
    cache = ""
    nx_build = False
    for argument in raw:
        switch, equals, value = argument.partition("=")
        if target[0] == "turbo" and argument == "--remote-only":
            # This switch excludes local caching. It does not grant or restrict
            # remote writes, so an explicit read-only cache mode is still needed.
            continue
        if target[0] == "turbo" and switch in {"-F", "--filter", "--cache"}:
            value = value if equals else next(raw, "")
            if not value or value.startswith("-"):
                return None
            if switch in {"-F", "--filter"}:
                selectors.add("--filter=" + value)
            elif not cache:
                cache = value
            else:
                return None
        elif target[0] == "nx" and switch in {"-t", "--target", "--targets", "-p", "--projects"}:
            value = value if equals else next(raw, "")
            if not value or value.startswith("-"):
                return None
            if switch in {"-t", "--target", "--targets"}:
                if value != "build" or nx_build:
                    return None
                nx_build = True
            else:
                selectors.update("--project=" + project for project in value.split(",") if project)
        elif target[0] == "tsc" and not argument.startswith("-"):
            selectors.add(argument)
        else:
            return None
    if target[0] == "nx" and not nx_build:
        return None
    return (*target, *sorted(selectors)), cache


def _directory(*scopes: dict[str, Any]) -> str | None:
    directory: str = "."
    for scope in scopes:
        if "working-directory" in scope:
            directory = scope["working-directory"]
    if not isinstance(directory, str) or re.search(r"[$\x60%\\]", directory):
        return None
    path = PurePosixPath(directory)
    if path.is_absolute() or ".." in path.parts:
        return None
    return str(path)


def _build_context(job: dict[str, Any], steps: list[dict[str, Any]]) -> str | None:
    """Inputs outside the command that change what a build produces."""
    setup = []
    for step in steps:
        uses = step.get("uses")
        if isinstance(uses, str):
            name = uses.split("@", 1)[0].lower()
            if name == "actions/checkout" or "setup" in name.rsplit("/", 1)[-1]:
                setup.append([uses, step.get("with") or {}])
    signature = json.dumps([job.get("runs-on"), job.get("container"), setup],
                           sort_keys=True, default=str)
    return None if "${{" in signature and "matrix." in signature else signature


def _run_defaults(scope: dict[str, Any]) -> dict[str, Any] | None:
    defaults = scope.get("defaults", {})
    if not isinstance(defaults, dict):
        return None
    run = defaults.get("run", {})
    return run if isinstance(run, dict) else None


def _build_steps(workflow: dict[str, Any]) -> dict[str, BuildStep]:
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return {}
    builds = {}
    workflow_defaults = _run_defaults(workflow)
    if workflow_defaults is None:
        return builds
    for node, job in jobs.items():
        if (not isinstance(job, dict) or job.get("uses")
                or job.get("continue-on-error") not in (None, False)):
            continue
        steps = job.get("steps")
        if not isinstance(steps, list) or any(not isinstance(step, dict) for step in steps):
            continue
        job_defaults = _run_defaults(job)
        if job_defaults is None:
            continue
        matches = []
        for index, step in enumerate(steps):
            command = step.get("run")
            if not isinstance(command, str) or step.get("if"):
                continue
            parsed = _command(command.strip())
            if parsed is None:
                continue
            target, mode = parsed
            directory = _directory(workflow_defaults, job_defaults, step)
            scopes = [scope.get("env", {}) for scope in (workflow, job, step)]
            if directory is None or any(not isinstance(env, dict) for env in scopes):
                continue
            environment = {key: value for env in scopes for key, value in env.items()}
            if target[0] == "turbo":
                mode = str(mode or environment.get("TURBO_CACHE") or "")
            elif target[0] == "nx":
                token = str(environment.get("NX_CLOUD_ACCESS_TOKEN") or "")
                named = re.fullmatch(
                    r"\$\{\{\s*secrets\.NX_CLOUD_(READ_ONLY|READ_WRITE)_TOKEN\s*\}\}", token)
                if named:
                    mode = "remote:r" if named[1] == "READ_ONLY" else "remote:rw"
            declared = tuple(sorted((str(key), str(value)) for key, value in environment.items()
                                    if str(key) not in _CACHE_CONTROL_ENV))
            matches.append(BuildStep(str(node), str(job.get("name") or node),
                                     str(step.get("name") or f"Run {command.strip()}"),
                                     directory, target, mode, declared,
                                     _build_context(job, steps[:index])))
        if len(matches) == 1:
            builds[str(node)] = matches[0]
    return builds


def _ancestors(node: str, graph: Mapping[str, Any]) -> set[str]:
    seen = {node}
    pending = list(graph.get(node, {}).get("needs") or [])
    while pending:
        parent = pending.pop()
        if parent not in seen:
            seen.add(parent)
            pending.extend(graph.get(parent, {}).get("needs") or [])
    seen.remove(node)
    return seen


def _remote_read_only(mode: str) -> bool:
    modes = {part.strip() for part in mode.split(",")}
    return "remote:r" in modes and modes <= {"remote:r", "local:r", "local:rw"}


def _cache_counts(log: str, target: tuple[str, ...]) -> tuple[int, int] | None:
    active = False
    counts = []
    for line in log.splitlines():
        header = re.search(r"##\[group\]Run (.*)$", line)
        if header:
            command = _command(header[1])
            active = command is not None and command[0] == target
        if active:
            turbo = re.search(r"\bCached:\s+(\d+) cached,\s+(\d+) total\s*$", line)
            nx = re.search(r"\bNx read the output from the cache instead of running the command "
                           r"for (\d+) out of (\d+) tasks?\.?\s*$", line)
            cache = turbo or nx
            if cache:
                hit, total = map(int, cache.groups())
                if total > 0 and 0 <= hit <= total:
                    counts.append((hit, total))
    return counts[0] if len(counts) == 1 else None


# At most this many repeated executions are checked for a per-execution cache
# proof when the builds' environments differ; later ones are not counted.
_OPT13_CACHE_PROOF_LOG_CAP = 8

_ENV_DIFFERS = (
    "the repeated build sets different environment variables than its "
    "dependency's build and its log does not show every task cached")  # report-defaults: internal
_READER_ENV_DIFFERS = (
    "the read-only build sets different environment variables than its "
    "writer's build, so its cache misses may not come from ordering")  # report-defaults: internal
_CONTEXT_DIFFERS = (
    "the two builds differ in runner, container, checkout or setup steps, or a matrix "
    "expression hides them")  # report-defaults: internal
_STALE_CONFIG = (
    "no sampled build ran on the current workflow configuration")  # report-defaults: internal
_TRIGGERS_UNREADABLE = "the workflow trigger declarations could not be read"  # report-defaults: internal


def _triggers(workflow: Mapping[str, Any]) -> Any:
    # PyYAML reads a bare `on:` key as the boolean True.
    return workflow.get("on", workflow.get(True))


def _completed(job: Mapping[str, Any]) -> datetime | None:
    try:
        return datetime.fromisoformat(str(job.get("completed_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def _gating_runs(rows_by_run: Mapping[int, list[TimedBuild]],
                 run_jobs: list[list[dict[str, Any]]]) -> int | None:
    """Count runs where a repeating leg finished last; None if any end is unreadable."""
    gating = 0
    for index, rows in rows_by_run.items():
        ends = [_completed(job) for job in run_jobs[index]]
        own = [_completed(row.job) for row in rows]
        if any(end is None for end in ends + own):
            return None
        if max(own) >= max(ends):
            gating += 1
    return gating


def measure_builds(
    workflows: Mapping[str, Any],
    graph: Mapping[str, Any],
    runs: Mapping[str, Any],
    observe: Callable[[str, BuildStep, list[dict[str, Any]]], Iterable[TimedBuild]],
    job_log: Callable[[dict[str, Any]], str | None],
    withheld: Callable[[str, str], None],
) -> Iterable[tuple[str, BuildStep, dict[str, Any]]]:
    memo: dict[tuple[Any, tuple[str, ...]], tuple[int, int] | None] = {}

    def counts(job: dict[str, Any], target: tuple[str, ...]) -> tuple[int, int] | None:
        # Keep only the parsed counts; each log is released once it is read.
        key = (job.get("id") if job.get("id") is not None else id(job), target)
        if key not in memo:
            memo[key] = _cache_counts(job_log(job) or "", target)
        return memo[key]

    steps = {wf: _build_steps(doc) for wf, doc in workflows.items()}
    matching: dict[tuple[tuple[str, ...], str], list[tuple[str, BuildStep]]] = defaultdict(list)
    for wf, builds in steps.items():
        for build in builds.values():
            matching[(build.target, build.directory)].append((wf, build))

    for candidates in matching.values():
        if len(candidates) < 2:
            continue
        observations = {
            (wf, step.node): [tuple(observe(wf, step, run)) for run in runs.get(wf, [])]
            for wf, step in candidates
        }
        for wf, build in candidates:
            ancestors = _ancestors(build.node, graph.get(wf, {}))
            parents = [step for path, step in candidates if path == wf and step.node in ancestors]
            by_run = observations[(wf, build.node)]
            reported = False
            for parent in parents:
                repeated_by_run = {
                    index: [row for row in target
                            if all(p.finished <= row.started for p in upstream)]
                    for index, (target, upstream) in enumerate(
                        zip(by_run, observations[(wf, parent.node)])) if upstream
                }
                repeated_by_run = {index: rows for index, rows in repeated_by_run.items() if rows}
                if not repeated_by_run:
                    continue
                if build.context is None or build.context != parent.context:
                    withheld(wf, _CONTEXT_DIFFERS)
                    continue
                unchecked = 0
                if parent.environment != build.environment:
                    # Different env can mean different output. Count only the
                    # executions whose own log shows every task restored, and
                    # check at most the cap; later executions are not counted.
                    ordered = [(index, row) for index in sorted(repeated_by_run)
                               for row in repeated_by_run[index]]
                    unchecked = max(0, len(ordered) - _OPT13_CACHE_PROOF_LOG_CAP)
                    proven: dict[int, list[TimedBuild]] = defaultdict(list)
                    for index, row in ordered[:_OPT13_CACHE_PROOF_LOG_CAP]:
                        found = counts(row.job, parent.target)
                        if found is not None and found[0] == found[1]:
                            proven[index].append(row)
                    repeated_by_run = dict(proven)
                    if not repeated_by_run:
                        withheld(wf, _ENV_DIFFERS)
                        continue
                rows = [row for index in sorted(repeated_by_run) for row in repeated_by_run[index]]
                fact = _fact("repeat_after_needs", rows, parent, wf, counts)
                fact["cache_proof_unchecked"] = unchecked
                gating = _gating_runs(repeated_by_run, list(runs.get(wf, [])))
                fact["gating_runs"] = gating
                fact["on_gating_path"] = gating == len(repeated_by_run)
                yield wf, build, fact
                reported = True
                break
            if reported or not _remote_read_only(build.cache_mode):
                continue
            unknown: str | None = None
            for other, producer in candidates:
                if other == wf or "remote:rw" not in producer.cache_mode.split(","):
                    continue
                ours, theirs = _triggers(workflows[wf]), _triggers(workflows[other])
                if not ours or not theirs:
                    unknown = unknown or _TRIGGERS_UNREADABLE
                    continue
                if ours != theirs:
                    continue
                producers = defaultdict(list)
                for producer_run in observations[(other, producer.node)]:
                    for row in producer_run:
                        if key := _run_key(row.job):
                            producers[key].append(row)
                early = [
                    row for target in by_run for row in target
                    if (key := _run_key(row.job)) in producers
                    and row.started < min(writer.finished for writer in producers[key])
                ]
                if not early:
                    continue
                if build.context is None or build.context != producer.context:
                    unknown = unknown or _CONTEXT_DIFFERS
                    continue
                if producer.environment != build.environment:
                    unknown = unknown or _READER_ENV_DIFFERS
                    continue
                fact = _fact("cold_read_only_sibling", early, producer, other, counts)
                if fact["cache_misses"] is None:
                    unknown = unknown or ""
                elif fact["cache_misses"] > 0:
                    fact["on_gating_path"] = False
                    yield wf, build, fact
                    break
            else:
                if unknown is not None:
                    withheld(wf, unknown)


def _run_key(job: dict[str, Any]) -> tuple[str, str, str] | None:
    sha = job.get("_run_head_sha")
    event = job.get("_run_event")
    branch = str(job.get("_run_pr_number") or job.get("_run_head_branch") or "")
    return (sha, event, branch) if sha and event and branch else None


def _fact(kind: str, rows: list[TimedBuild], producer: BuildStep, workflow: str,
          counts_for: Callable[[dict[str, Any], tuple[str, ...]], tuple[int, int] | None],
          ) -> dict[str, Any]:
    typical = median(row.seconds for row in rows)
    per_run: dict[Any, float] = defaultdict(float)
    for row in rows:
        per_run[row.job.get("_run_id")] += row.seconds
    representative = min(rows, key=lambda row: abs(row.seconds - typical))
    counts = counts_for(representative.job, producer.target)
    misses = counts[1] - counts[0] if counts else None
    return {
        "kind": kind,
        "producer_job": producer.name,
        "producer_workflow": workflow,
        "step_p50_s": round(typical, 1),
        "sampled_steps": len(rows),
        "sampled_step_seconds": [row.seconds for row in rows],
        # Every repeating leg in one run adds up: a 4-shard matrix pays four builds.
        "sampled_run_step_seconds": [per_run[run] for run in sorted(per_run, key=str)],
        "run_step_p50_s": round(median(per_run.values()), 1),
        "sampled_run_ids": sorted({row.job["_run_id"] for row in rows
                                   if row.job.get("_run_id")}),
        "cache_state": ("cache-restore only" if misses == 0 else
                        "cache misses measured" if misses is not None else "unmeasured"),
        "cache_misses": misses,
        "representative_url": representative.job.get("html_url") or "",
    }


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    """Report repeated and cold read-only builds from the sampled run steps."""
    if context.tree_dirty:
        return
    # Load collector primitives at dispatch time; collect_runs registers itself
    # under its module name, so a script run shares its run-time globals.
    from collect_runs import (
        _OUTPUT_MATRIX_CURRENT_HEADS, _link, _measured_evidence, _name_template_is_degenerate,
        _name_template_regex, _new_finding, _output_matrix_matches, _run_config_era,
        _static_matrix_leg_match, _step_span,
    )

    from .workspace_source import detect_workspace_source

    yield from detect_workspace_source(context)

    workflows, graph, volumes = context.workflows, context.graph, context.volumes
    stale: set[str] = set()
    counted: set[str] = set()

    def current(wf, job):
        # The build inputs come from today's workflow file, so only a run that
        # executed that configuration (content first, timestamp fallback) counts.
        boundary, content_era = context.config_eras.get(wf) or (None, None)
        if not boundary:
            return False
        run = {"head_sha": job.get("_run_head_sha"), "created_at": job.get("_run_created_at")}
        return _run_config_era(run, boundary, dict(content_era or {})) == "post"

    def observe(wf, build, run):
        output_matrix = _output_matrix_matches(
            workflows[wf], run, _OUTPUT_MATRIX_CURRENT_HEADS.get(wf))
        nodes = graph.get(wf) or {}
        for job in run:
            if job.get("conclusion") != "success":
                continue
            name = str(job.get("name") or "")
            match = output_matrix.get(id(job))
            if match is not None:
                mapped = match[0] == build.node
            else:
                owners = [key for key, node in nodes.items()
                          if not node.get("output_named_matrix")
                          and ((node.get("name") or key) == name
                               or (not _name_template_is_degenerate(node.get("name") or key)
                                   and _name_template_regex(node.get("name") or key).match(name))
                               or _static_matrix_leg_match(node.get("name") or key,
                                                           node.get("matrix"), name))]
                mapped = owners == [build.node]
            if not mapped:
                continue
            steps = [step for step in job.get("steps") or []
                     if step.get("name") == build.label
                     and step.get("conclusion") == "success"]
            if len(steps) == 1 and (span := _step_span(steps[0], job)) is not None:
                if span[1] > span[0]:
                    if not current(wf, job):
                        stale.add(wf)
                        continue
                    counted.add(wf)
                    yield TimedBuild(job, *span)

    def log_for(job):
        # measure_builds memoizes parsed cache counts, never the log text.
        return None if context.job_log is None else context.job_log(job)

    def withheld(wf, reason):
        if context.withhold is not None:
            context.withhold(wf, ["OPT13"], reason or (
                "no recognizable task-cache counts in the sampled read-only build log"
                if context.job_log is not None
                else "log collection was disabled for the read-only build check"))

    for wf, build, fact in measure_builds(workflows, graph, context.jobs, observe, log_for,
                                          withheld):
        elapsed = fact["step_p50_s"]
        cache_state = fact["cache_state"]
        producer = f"`{fact['producer_job']}` in `{fact['producer_workflow']}`"
        if fact["kind"] == "repeat_after_needs":
            why = f"`{build.name}` runs the same build after its dependency {producer}."
            fix = ("Keep one validation build. Download its artifact for built-output tests, "
                   "or run the source-only suites against source. Explicitly keep built-output "
                   "tests on the built path, including bundles, CJS, declarations and CLIs.")
        else:
            why = (f"`{build.name}` starts its read-only-cache build before {producer} "
                   f"has finished. Its build log records {fact['cache_misses']} missed tasks.")
            fix = ("Benchmark the same build after the writer finishes. Consider moving the "
                   "reader beside that build and wiring an explicit dependency. Keep built-output "
                   "tests on the built path, including bundles, CJS, declarations and CLIs.")
        runs = volumes.get(wf)
        # The per-run total sums every repeating leg observed in that run, so a
        # sharded matrix is counted leg by leg rather than as one build.
        per_run = median(fact["sampled_run_step_seconds"])
        monthly = (round(per_run * runs / 60.0, 1)
                   if isinstance(runs, int) and runs > 0 and fact["sampled_run_ids"] else None)
        effect = (f"runner-minute saving: at most {monthly:g} min/mo ({fact['run_step_p50_s']:g}s "
                  "of build steps per workflow run at the median, uncredited ceiling)"
                  if monthly is not None else
                  "runner-minute saving: unsized (30-day workflow volume unavailable)")
        if fact["kind"] != "repeat_after_needs":
            wall = ("Ordering the reader after the writer can lengthen its workflow, so no "
                    "wall-clock saving is claimed.")
        elif fact["on_gating_path"]:
            wall = (f"`{build.name}` finished last in all {fact['gating_runs']} sampled runs, "
                    "so the step bounds the wall-clock saving before artifact or restore costs.")
        else:
            wall = ("Another job finished after it in a sampled run, so no wall-clock saving "
                    "is claimed.")
        reason = ("the before/after workflow has not measured the artifact or "
                  "cache restore cost against the same build work")
        url = fact.get("representative_url")
        cache_note = (f" The representative log confirms {cache_state}."
                      if cache_state != "unmeasured" else "")
        if fact.get("cache_proof_unchecked"):
            cache_note += (f" {fact['cache_proof_unchecked']} further executions were not "
                           "checked for a cache proof and are not counted.")
        evidence = (f"{why} The build step takes {_link(elapsed, url)} at the median "
                    f"across {fact['sampled_steps']} executions.{cache_note} "
                    f"{wall} {effect}")
        measured = _measured_evidence(
            ["Job", "Build-step median", "Execution count", "Representative run"],
            [[f"`{build.name}`", f"{elapsed:g}s", str(fact["sampled_steps"]),
              f"[job log]({url})" if url else "captured job"]],
            evidence, "Benchmark the replacement with the same built-output coverage.",
        )
        finding = _new_finding(
            "OPT13", "MEDIUM", "Build Step in Jobs That Don't Need It", wf, build.name,
            evidence, fix, "opt13--build-step-in-jobs-that-dont-need-it", 0,
            size_note=f"runner-minute saving: unsized ({reason})",
            realization="none", measured_evidence=measured,
        )
        del finding["id"]
        finding.update(sizing_basis="measured", opt13_workflow_build=fact,
                       runner_min_unsized_reason=reason,
                       opt13_wall_clock_ceiling_s=elapsed if fact["on_gating_path"] else None,
                       opt13_runner_min_ceiling=monthly, workflow_runs_30d=runs)
        yield finding
    for wf in sorted(stale - counted):
        if context.withhold is not None:
            context.withhold(wf, ["OPT13"], _STALE_CONFIG)


# Per-run placeholder for an OPT13 row that reaches the shared sizing pass
# without measured axes; detector-issued rows keep their measured values.
_OPT13_STATIC_FALLBACK_S = 90.0

PATTERN = Pattern(
    id="OPT13",
    kind="measured",
    detect=detect,
    sizing={"model": "direct", "default_s": _OPT13_STATIC_FALLBACK_S},
)
