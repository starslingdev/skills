"""Find Docker builds that send `.git` or `node_modules` with a broad build context.

The static half reads the workflow, the Dockerfile and the `.dockerignore` the
build uses. It proves the shape, not a cost, so it stays an unsized
observation. The measured half reads BuildKit's `transferring context` line
from a captured job log on a required check and admits the finding only when
that transfer is a measurable share of the build step.
"""
from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import re
import shlex
from typing import Any

from . import Pattern

MIN_TRANSFER_S = 3
MIN_STEP_SHARE = 0.1
TITLE = "Docker build context includes .git or node_modules"  # report-defaults: internal
_STATIC_REASON = "no captured build log measured the context transfer"  # report-defaults: internal
_MEASURED_REASON = (
    "the build has not been timed with those paths excluded")  # report-defaults: internal
_SEGMENT = re.compile(r"[;&|()\n]")  # report-defaults: internal
_GLOBAL_FLAGS = {"-g", "--global", "--location=global"}  # report-defaults: internal
_YARN_NON_INSTALL_FLAGS = {"-v", "--version", "-h", "--help"}  # report-defaults: internal
_BUILD = re.compile(r"\bdocker\s+(?:buildx\s+)?build\b")  # report-defaults: internal
_DIR_CHANGE = re.compile(r"(?:^|[\s;&|(])(?:cd|pushd)\s")  # report-defaults: internal
_TRANSFER = re.compile(
    r"^#(\d+) transferring context: (\d+(?:\.\d+)?[kMG]?B) (\d+(?:\.\d+)?)s(?: done)?$"
)  # report-defaults: internal
_STEP_TIMESTAMP_PRECISION_S = 1  # report-defaults: internal


def _segments(run: str) -> list[list[str]]:
    """The whitespace tokens of each shell command in a `run` script."""
    commands = []
    for part in _SEGMENT.split(run):
        tokens = part.split()
        while tokens and re.match(r"^[A-Za-z_]\w*=", tokens[0]):
            tokens = tokens[1:]  # an inline `NAME=value` setting
        if tokens:
            commands.append(tokens)
    return commands


def _installs_dependencies(run: str) -> bool:
    """Whether a command installs the project's packages into `node_modules`."""
    for tokens in _segments(run):
        tool, rest = tokens[0], tokens[1:]
        if _GLOBAL_FLAGS & set(rest):
            continue
        if tool == "npm" and rest[:1] in (["ci"], ["install"], ["i"]):
            return True
        if tool == "pnpm" and rest[:1] in (["install"], ["i"]):
            return True
        if tool == "bun" and rest[:1] == ["install"]:
            return True
        if tool == "yarn" and (rest[:1] == ["install"] or all(
                token.startswith("-") and token not in _YARN_NON_INSTALL_FLAGS
                for token in rest)):
            return True
    return False


def _removes(run: str, name: str) -> bool:
    """Whether a command deletes the top-level `name`."""
    return any(tokens[0] == "rm" and any(
        token.removeprefix("./").rstrip("/") == name for token in tokens[1:])
        for tokens in _segments(run))


def _built_stages(instructions: list[tuple[str, str]]) -> set[int]:
    """The stages a build with no `--target` runs: the last one and what it
    reads through `FROM <stage>` or `--from=<stage>`."""
    names: dict[str, int] = {}
    needs: list[list[str]] = []
    for keyword, body in instructions:
        if keyword == "FROM":
            words = [word for word in body.split() if not word.startswith("--")]
            if len(words) >= 3 and words[1].lower() == "as":
                names[words[2].lower()] = len(needs)
            needs.append([words[0].lower()] if words else [])
        elif needs and keyword in {"COPY", "ADD", "RUN"}:
            needs[-1] += [ref.lower() for ref in re.findall(r"--(?:mount=[^\s]*?)?from=([^\s,]+)", body)]
    if not needs:
        return set()
    built, todo = set(), [len(needs) - 1]
    while todo:
        index = todo.pop()
        if index in built:
            continue
        built.add(index)
        for ref in needs[index]:
            target = names.get(ref, int(ref) if ref.isdigit() else None)
            if target is not None and target < len(needs):
                todo.append(target)
    return built


def _broad_copies(text: str) -> list[str]:
    """COPY/ADD instructions that copy the whole context (`.` or `./`)."""
    from scan import _opt102_dockerfile_instructions

    instructions = _opt102_dockerfile_instructions("\n" + text)
    built = _built_stages(instructions)
    found, stage = [], -1
    for keyword, body in instructions:
        if keyword == "FROM":
            stage += 1
        if keyword not in {"COPY", "ADD"} or stage not in built:
            continue
        joined = re.sub(r"\\\s*\n\s*", " ", body).strip()
        if re.search(r"(?:^|\s)--from(?:=|\s)", joined):
            continue
        operands = re.sub(r"^(?:--[^\s]+\s+)+", "", joined)
        try:
            values = (json.loads(operands) if operands.startswith("[")
                      else shlex.split(operands))
        except (ValueError, json.JSONDecodeError):
            continue
        if not isinstance(values, list) or len(values) < 2:
            continue
        if any(str(source) in {".", "./"} for source in values[:-1]):
            found.append(f"{keyword} {joined}")
    return found


def _excluded(lines: list[str], name: str) -> bool | None:
    """Whether a `.dockerignore` excludes the top-level `name`. None when a
    negation could re-include part of it."""
    excluded = False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pattern = line[1:].strip() if negated else line
        while pattern.startswith("./"):
            pattern = pattern[2:]
        pattern = pattern.strip("/")
        if negated:
            if name in pattern or pattern in {"*", "**"}:
                return None
            continue
        if _matches_top_level(pattern, name):
            excluded = True
    return excluded


def _glob_regex(pattern: str) -> str:
    """Docker's `.dockerignore` glob as a regex: `**` spans directories,
    `*` and `?` stay inside one path segment."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "[" and (end := pattern.find("]", i + 1)) > i + 1:
            out.append("[" + pattern[i + 1:end] + "]")
            i = end + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return "".join(out)


def _matches_top_level(pattern: str, name: str) -> bool:
    """Whether `pattern` excludes the top-level directory `name` or every
    file inside it."""
    candidates = [pattern]
    for suffix in ("/**", "/*"):
        if pattern.endswith(suffix):
            candidates.append(pattern[:-len(suffix)])
    try:
        return any(re.fullmatch(_glob_regex(c), name) for c in candidates if c)
    except re.error:
        return False


def _effective_cwd(step: dict, job: dict, doc: dict) -> str:
    for scope in (step, (job.get("defaults") or {}).get("run") or {},
                  (doc.get("defaults") or {}).get("run") or {}):
        if isinstance(scope, dict) and scope.get("working-directory"):
            return str(scope["working-directory"])
    return "."


def _present(steps: list, index: int, job: dict, doc: dict, root: Path,
             context: Path) -> list[str]:
    """The top-level directories earlier steps leave in the context."""
    from scan import _run, _uses

    present = []
    earlier = [step for step in steps[:index] if isinstance(step, dict)]

    def in_context(step: dict) -> bool:
        cwd = _effective_cwd(step, job, doc)
        return ("${{" not in cwd and not Path(cwd).is_absolute()
                and not _DIR_CHANGE.search(_run(step)) and (root / cwd).resolve() == context)

    def removed_after(position: int, name: str) -> bool:
        return any(_removes(_run(step), name) and in_context(step)
                   for step in earlier[position + 1:])

    if context == root:
        checkouts = [position for position, step in enumerate(earlier)
                     if re.match(r"^actions/checkout@", _uses(step)) and not (
                         isinstance(step.get("with"), dict) and step["with"].get("path"))]
        if checkouts and not removed_after(checkouts[-1], ".git"):
            present.append(".git")
    if (context / "package.json").is_file():
        for position in range(len(earlier) - 1, -1, -1):
            step = earlier[position]
            cwd = _effective_cwd(step, job, doc)
            if "${{" in cwd or Path(cwd).is_absolute():
                continue
            if (_installs_dependencies(_run(step)) and not _DIR_CHANGE.search(_run(step))
                    and (root / cwd).resolve() == context):
                if not removed_after(position, "node_modules"):
                    present.append("node_modules")
                break
    return present


def detect(doc, raw):
    import scan
    from scan import (Hit, _jobs_from_doc, _line_of_in_job, _opt102_resolved_dockerfile,
                      _opt102_step_build_config, _run)

    if scan._OPT102_ROOT is None:
        return
    root = scan._OPT102_ROOT.resolve()
    for job_name, job in _jobs_from_doc(doc).items():
        steps = job.get("steps") if isinstance(job, dict) else None
        if not isinstance(steps, list):
            continue
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            build = _opt102_step_build_config(step, job, doc)
            if build is None:
                continue
            config, marker = build
            if marker == "docker/build-push-action@" and "context" not in config:
                continue  # the action builds from the Git context, not the checkout
            run = _run(step)
            if run and _DIR_CHANGE.search(run[:_BUILD.search(run).start()]):
                continue
            if config.get("target"):
                continue  # an unselected stage's COPY never reads the context
            paths = _opt102_resolved_dockerfile(
                root, config, env={}, matrix={}, inputs={}, outputs={})
            if paths is None:
                continue
            dockerfile, context = paths
            if not context.is_dir():
                continue
            try:
                copies = _broad_copies(dockerfile.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if not copies:
                continue
            present = _present(steps, index, job, doc, root, context)
            if not present:
                continue
            ignore = next((path for path in (dockerfile.with_name(dockerfile.name + ".dockerignore"),
                                             context / ".dockerignore") if path.is_file()), None)
            try:
                lines = ignore.read_text(encoding="utf-8", errors="replace").splitlines() if ignore else []
            except OSError:
                continue
            verdicts = {name: _excluded(lines, name) for name in present}
            if any(verdict is None for verdict in verdicts.values()):
                continue
            unexcluded = [name for name in present if not verdicts[name]]
            if not unexcluded:
                continue
            from collect_runs import _opt79_yaml_step_display

            ignore_rel = ignore.relative_to(root).as_posix() if ignore else None
            context_rel = context.relative_to(root).as_posix() or "."
            names = " and ".join(f"`{name}`" for name in unexcluded)
            where = (f"`{ignore_rel}` does not exclude {names}" if ignore_rel
                     else f"the context `{context_rel}` has no `.dockerignore`, so {names} "
                          "go into it")
            evidence = (
                f"job `{job_name}` builds `{dockerfile.relative_to(root).as_posix()}` with "
                f"context `{context_rel}`; {where}, and `{copies[0]}` copies the whole "
                "context. The build sends those files to the builder before its first step "
                "and copies them into the image. No captured log measured the transfer.")
            yield Hit(
                line=_line_of_in_job(raw, str(job_name), marker),
                affected_jobs=[str(job_name)],
                evidence=evidence,
                match_text=context_rel,
                facts={"runner_min_unsized_reason": _STATIC_REASON,
                       "wall_clock_unsized_reason": _STATIC_REASON,
                       "docker_build_context": {
                           "step": _opt79_yaml_step_display(step),
                           "context": context_rel,
                           "dockerfile": dockerfile.relative_to(root).as_posix(),
                           "dockerignore": ignore_rel,
                           "unexcluded": unexcluded,
                           "copy": copies[0],
                           # BuildKit restarts its step IDs per build, so one
                           # step's transfers cannot be tied to this build.
                           **({"multiple_builds": True}
                              if len(_BUILD.findall(run)) > 1 else {}),
                       }},
            )
            break


def _transfer(log: str, start, finish) -> tuple[str, float] | None:
    """The single BuildKit context transfer inside one step span."""
    from collect_runs import _opt80_log_records

    records, _, _ = _opt80_log_records(log)
    finish = finish + timedelta(seconds=_STEP_TIMESTAMP_PRECISION_S)
    last: dict[str, tuple[str, float]] = {}
    for when, line in records:
        if start <= when <= finish and (match := _TRANSFER.match(line)):
            last[match[1]] = (match[2], float(match[3]))
    return next(iter(last.values())) if len(last) == 1 else None


def ground(findings: list[dict[str, Any]], pole_logs: list[dict[str, Any]], data_dir: Path,
           workflows: dict[str, Any], jobs_by_workflow: dict[str, list],
           required: frozenset[str]) -> None:
    """Attach the measured context transfer from existing captured logs."""
    from collect_runs import _opt83_match_yaml_job, _step_span

    candidates = [f for f in findings if f.get("pattern") == "OPT129"
                  and isinstance(f.get("docker_build_context"), dict)]
    if not candidates or not required:
        return
    for entry in pole_logs:
        workflow, job_name = entry.get("workflow_file"), entry.get("job")
        path_name = entry.get("file")
        if entry.get("check") not in required or not isinstance(path_name, str):
            continue
        if Path(path_name).name != path_name:
            continue
        jobs = (workflows.get(workflow) or {}).get("jobs")
        match = _opt83_match_yaml_job(jobs, str(job_name)) if isinstance(jobs, dict) else None
        if match is None:
            continue
        matching = [f for f in candidates if f.get("workflow_file") == workflow
                    and f.get("affected_jobs") == [match[0]]
                    and "measured" not in f["docker_build_context"]
                    and not f["docker_build_context"].get("multiple_builds")]
        if len(matching) != 1:
            continue
        finding = matching[0]
        fact = finding["docker_build_context"]
        job = next((job for run in jobs_by_workflow.get(workflow, []) for job in run
                    if job.get("id") == entry.get("job_id")), None)
        if job is None or job.get("conclusion") != "success":
            continue
        rows = [step for step in job.get("steps") or []
                if step.get("name") == fact.get("step") and step.get("conclusion") == "success"]
        if len(rows) != 1 or (span := _step_span(rows[0], job)) is None:
            continue
        try:
            path = data_dir / path_name
            if path.is_symlink():
                continue
            log = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        measured = _transfer(log, *span)
        if measured is None:
            continue
        size, seconds = measured
        step_s = (span[1] - span[0]).total_seconds()
        if seconds < MIN_TRANSFER_S or step_s <= 0 or seconds < MIN_STEP_SHARE * step_s:
            continue
        fact["measured"] = {"size": size, "transfer_s": seconds, "step_s": step_s,
                            "check": entry.get("check")}
        signal = (f"In the captured run of required check `{entry.get('check')}`, BuildKit "
                  f"transferred a {size} build context in {seconds:g}s, "
                  f"{seconds / step_s:.0%} of the {step_s:g}s `{fact.get('step')}` step.")
        finding["evidence"] = finding["evidence"].replace(
            " No captured log measured the transfer.", " " + signal)
        finding["measured_signal"] = signal
        finding["runner_min_unsized_reason"] = _MEASURED_REASON
        finding["wall_clock_unsized_reason"] = _MEASURED_REASON


def _size(finding, _critical_path, _volume):
    """Credit nothing: the trimmed context's own transfer has not been timed."""
    measured = (finding.get("docker_build_context") or {}).get("measured")
    reason = _MEASURED_REASON if measured else _STATIC_REASON
    finding.update(wall_clock_p50_s=None, runner_min_saving=None, tier=2,
                   realization="none", runner_min_unsized_reason=reason,
                   wall_clock_unsized_reason=reason,
                   sizing_basis="measured" if measured else "uncredited")
    if measured:
        finding["size_note"] = (
            f"measured context transfer {measured['transfer_s']:g}s ({measured['size']}) is "
            f"the ceiling; saving unsized ({reason})")
    else:
        finding["size_note"] = f"uncredited: {reason}"


PATTERN = Pattern(id="OPT129", kind="static", detect=detect, sizing=_size)
