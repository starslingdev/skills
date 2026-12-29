"""Detect a file that controls a parallel Vitest, Jest, or Bun step."""

from __future__ import annotations

from collections.abc import Iterable
import json
from pathlib import Path
import re
import shlex
from typing import Any

from . import CollectedRuns, Pattern

MIN_STEP_SHARE = 0.7
MIN_NEXT_FILE_RATIO = 2
MIN_PARALLEL_WORKERS = 2
MIN_TIMED_FILES = 2

_COMMAND_RE = re.compile(
    r"^(?:(?:pnpm|yarn|npx|bunx)\s+(?:exec\s+)?|npm\s+exec\s+--\s+)?"
    r"(?P<runner>vitest|jest|bun\s+test)(?:\s|$)"
)  # report-defaults: internal
_TIME = r"(?P<seconds>[0-9]+(?:\.[0-9]+)?)\s*(?P<unit>ms|s)"  # report-defaults: internal
_SOURCE = r"\S(?:.*\S)?\.[cm]?[jt]sx?"  # report-defaults: internal
# Jest prints `PASS|FAIL <path>` and, only for a file over its slow-test threshold,
# ` (<time>)`; `--logHeapUsage` adds `, <n> MB heap size` inside the same brackets.
_JEST_ROW = re.compile(r"^\s*(?:PASS|FAIL)\s+(?P<rest>\S.*?)\s*$")  # report-defaults: internal
_JEST_TAIL = re.compile(r"^(?P<file>.+?)\s+\((?P<detail>[^()]*)\)$")  # report-defaults: internal
_JEST_HEAP = re.compile(r"[0-9]+(?:\.[0-9]+)?\s*[KMG]B heap size")  # report-defaults: internal
# Vitest prints one row per file, `<mark> <path> (<n> tests[ | ...]) <time>`.
_VITEST_ROW = re.compile(
    r"^\s*(?P<mark>[✓✔√❯×✗↓])\s+(?P<file>\S.*?)\s+\([0-9]+\s+tests?\b[^()]*\)"
    r"(?P<tail>.*)$")  # report-defaults: internal
_VITEST_TAIL = re.compile(
    rf"^(?:\s+{_TIME})?(?:\s+[0-9]+(?:\.[0-9]+)?\s*MB heap used)?\s*$")  # report-defaults: internal
# Bun's per-file result group under GitHub Actions (`::group::src/a.test.ts:`).
_BUN_FILE_GROUP = re.compile(
    rf"##\[group\](?!Run ){_SOURCE}:"
)  # report-defaults: internal
_WITHHELD = "dominant-test-file-withheld"  # report-defaults: internal
_TITLE = "One Test File Sets a Parallel Test Step's Wall Time"  # report-defaults: internal
_RECIPE = (
    "Split the cases in the slow file across smaller files and move shared case bodies "
    "into a helper. For generated suites, try dealing the cases across more files "
    "than workers. Keep the worker count and shared service load unchanged. Verify "
    "that each case owns its schema, key prefix, or temporary directory. If moving "
    "cases changes module sharing, enable per-file isolation and remeasure."
)  # report-defaults: internal


def _workers(command: str) -> int | None:
    if re.search(r"[$`;&|<>\\]", command):
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if {"--runInBand", "-i", "--no-file-parallelism",
            "--file-parallelism=false", "--fileParallelism=false"} & set(tokens):
        return 1
    values = []
    options = {"--max-workers", "--maxWorkers", "-w"}
    for index, token in enumerate(tokens):
        option, equals, value = token.partition("=")
        if (option in {"--file-parallelism", "--fileParallelism"} and not equals
                and tokens[index + 1:index + 2] == ["false"]):
            return 1
        if option in options:
            if not equals:
                value = tokens[index + 1] if index + 1 < len(tokens) else ""
            values.append(value)
    if len(values) != 1 or not re.fullmatch(r"[0-9]{1,5}", values[0]):
        return None
    return int(values[0])


def _seconds(match: re.Match[str]) -> float:
    seconds = float(match.group("seconds"))
    return seconds / 1000 if match.group("unit") == "ms" else seconds


def _jest_row(line: str) -> tuple[str, float | None] | bool:
    """`(file, seconds or None)` for a Jest result row, False when the row is not a
    result row, True when it is one this parser cannot read."""
    if not (row := _JEST_ROW.match(line)):
        return False
    rest, seconds = row.group("rest"), None
    if tail := _JEST_TAIL.match(rest):
        rest = tail.group("file")
        for part in (piece.strip() for piece in tail.group("detail").split(",")):
            if timed := re.fullmatch(_TIME, part):
                if seconds is not None:
                    return True
                seconds = _seconds(timed)
            elif not _JEST_HEAP.fullmatch(part):
                return True
    if not re.fullmatch(_SOURCE, rest):
        return True
    return rest.removeprefix("./"), seconds


def _vitest_row(line: str) -> tuple[str, float | None] | bool:
    if not (row := _VITEST_ROW.match(line)):
        return False
    tail = _VITEST_TAIL.match(row.group("tail"))
    if tail is None or not re.fullmatch(_SOURCE, row.group("file")):
        return True
    if tail.group("seconds") is None:
        # A skipped file did not run; any other file row without a time is unread.
        # Like Jest's untimed fast files, it is no longer than any timed file.
        return (row.group("file"), None) if row.group("mark") == "↓" else True
    return row.group("file").removeprefix("./"), _seconds(tail)


def _script(lines: list[str], first: int, last: int) -> list[str]:
    """The step's logical script lines: GitHub echoes the `run:` text under the
    `##[group]Run` header until `shell:` or `##[endgroup]`. Backslash continuations
    are joined, so a multi-line invocation reads as one command."""
    echoed: list[str] = []
    for line in lines[first + 1:last]:
        if line.startswith(("shell: ", "##[endgroup]")):
            break
        echoed.append(line)
    logical: list[str] = []
    pending = ""
    for line in echoed:
        text = line.strip()
        if text.endswith("\\"):
            pending += text[:-1].rstrip() + " "
            continue
        logical.append(pending + text)
        pending = ""
    if pending:
        logical.append(pending.strip())
    return [line for line in logical if line]


def _bun_file_times(command: str, script: list[str],
                    output: list[str]) -> tuple[int | None, dict[str, float]]:
    """Read Bun's whole-file timing JSON from the same step that refreshed it."""
    options = re.fullmatch(
        r"bun test (?P<flags>(?:--[\w.-]+(?:=[\w./-]+)?\s*)+)", command)
    if not options:
        return None, {}
    flags = options["flags"].split()
    paths = [flag.split("=", 1)[1] for flag in flags if flag.startswith("--timings=")]
    if (len(paths) != 1 or "--update-timings" not in flags
            or script != [command, f"cat {paths[0]}"]):
        return None, {}
    banners = [match for line in output if (match := re.fullmatch(
        r"bun test v[\d.]+(?: \([0-9a-f]+\))? ([1-9]\d{0,4})[x×] PARALLEL", line))]
    if len(banners) != 1:
        return None, {}
    workers = int(banners[0][1])
    summaries = [(index, int(match[1])) for index, line in enumerate(output)
                 if (match := re.fullmatch(
                     r"Ran \d+ tests? across (\d+) files?\. \[[^\]]+\]", line.strip()))]
    if len(summaries) != 1:
        return workers, {}
    end, count = summaries[0]
    results = output[:end]
    files = [match[1].removeprefix("./") for line in results
             if (match := re.fullmatch(rf"(?:##\[group\])?({_SOURCE}):", line))]
    if len(files) != count or len(set(files)) != count:
        return workers, {}
    if [line.strip() for line in results if re.fullmatch(r"\s*\d+ fail\s*", line)] != ["0 fail"]:
        return workers, {}
    try:
        record = json.loads("\n".join(output[end + 1:]))
    except ValueError:
        return workers, {}
    if (not isinstance(record, dict) or record.get("version") != 1
            or not isinstance(table := record.get("files"), dict)):
        return workers, {}
    times = {}
    for file in files:
        ms = table.get(file)
        if type(ms) is not int or not 0 < ms <= 6 * 60 * 60 * 1000:
            return workers, {}
        times[file] = ms / 1000
    return workers, times


def _sessions(lines: list[str]):
    """`(header, workers, files, complete)` per test step. `files` maps each result
    row's file to its seconds (None when Jest left a fast file untimed); `complete`
    is False when a row could not be read or a file was reported twice."""
    from blocking_path import _log_step_sections

    for header, first, last in _log_step_sections(lines):
        script = _script(lines, first, last) or [header]
        commands = [cmd for cmd in script if _COMMAND_RE.match(cmd)]
        if not commands:
            continue
        runner = _COMMAND_RE.match(commands[0]).group("runner")
        if runner.startswith("bun"):
            # End the GitHub script group before reading runtime test output.
            output = lines[first + 1:last]
            if "##[endgroup]" not in output:
                continue
            start = first + 2 + output.index("##[endgroup]")
            # Under GitHub Actions Bun wraps each file in `::group::<file>:`, which
            # the shared splitter reads as the end of the step. Only a group that is
            # not one of Bun's file groups ends this step's output here.
            end = next((index for index in range(start, len(lines))
                        if lines[index].startswith("##[group]")
                        and not _BUN_FILE_GROUP.fullmatch(lines[index])), len(lines))
            workers, times = _bun_file_times(commands[0], script, lines[start:end])
            if times:
                yield header, workers, times, True
            continue
        workers = _workers(commands[0]) if len(commands) == 1 else None
        parse = _vitest_row if runner == "vitest" else _jest_row
        files: dict[str, float | None] = {}
        complete = True
        for line in lines[first + 1:last]:
            if (row := parse(line)) is False:
                continue
            if row is True or row[0] in files:
                complete = False
                continue
            files[row[0]] = row[1]
        yield header, workers, files, complete


def _timed(files: dict[str, float | None]) -> list[tuple[str, float]]:
    return sorted(((name, seconds) for name, seconds in files.items()
                   if seconds is not None), key=lambda pair: (-pair[1], pair[0]))


def _guard(lines: list[str]) -> dict[str, Any] | None:
    for _header, workers, files, complete in _sessions(lines):
        if workers is not None and workers < MIN_PARALLEL_WORKERS:
            continue
        if workers is None:
            reason = "the test step did not show one literal worker count"
        elif not complete:
            reason = "a file result row could not be read, so the file set is incomplete"
        elif len(_timed(files)) < MIN_TIMED_FILES:
            reason = "the reporter did not show distinct, comparable file timings"
        else:
            continue
        return {"fix_key": _WITHHELD, "unit_label": f"File imbalance withheld: {reason}",
                "deeper": []}
    return None


def _timeline_names(workflow: Any, job_name: str, header: str) -> set[str]:
    """The timeline display names the step under `##[group]Run <header>` can carry.

    GitHub names an unnamed `run:` step `Run <first script line>`, and a named one
    by its `name:`. The captured job's steps whose script starts with the header
    give the candidates; a templated name cannot be matched and yields none, so
    the step is not joined. Without a job step to read, the default name stands."""
    from collect_runs import _opt83_match_yaml_job

    wanted = " ".join(header.split())
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    job = _opt83_match_yaml_job(jobs, job_name) if isinstance(jobs, dict) else None
    names: set[str] = set()
    for step in (job[1].get("steps") or []) if job else ():
        run = step.get("run") if isinstance(step, dict) else None
        first = next((line for line in str(run or "").splitlines() if line.strip()), "")
        if not isinstance(run, str) or " ".join(first.split()) != wanted:
            continue
        name = step.get("name")
        if name is None:
            names.add(f"Run {wanted}")
        elif not isinstance(name, str) or "${{" in name:
            return set()
        else:
            names.add(" ".join(name.split()))
    return names or {f"Run {wanted}"}


def _read_capture(directory: Path, entry: dict[str, Any]) -> tuple[list[str], list[dict]]:
    from blocking_path import _clean_log, _test_result_replay_share

    log_name = entry.get("file")
    steps_name = entry.get("steps_file")
    if not isinstance(log_name, str) or not isinstance(steps_name, str):
        return [], []
    try:
        log = (directory / log_name).read_text(encoding="utf-8")
        timeline = json.loads((directory / steps_name).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return [], []
    if not isinstance(timeline, dict) or (_test_result_replay_share(log) or {}).get("replayed"):
        return [], []
    return _clean_log(log), timeline.get("steps", [])


def _size(finding: dict[str, Any], _critical_path: dict, _volume: int | None) -> None:
    model = finding["parallel_test_file"]
    ideal_saving = model["file_s"] - model["total_file_s"] / model["workers"]
    ideal_wall = model["step_s"] - ideal_saving
    finding["sizing_basis"] = "modeled"
    finding["modeled_step_saving_ceiling_s"] = round(ideal_saving, 1)
    finding["runner_min_unsized_reason"] = (
        "only the captured step was sized; recurrence across the month was not measured")
    finding["size_note"] = (
        f"Modeled runner-second saving: at most {ideal_saving:.1f}s per "
        f"matching run, zero added with {model['workers']} unchanged workers. "
        f"Keeping observed overhead, ideal redistribution puts the step at "
        f"{ideal_wall:.1f}s before accounting for the longest indivisible case. "
        "The split takes at least total file time divided by workers or the "
        "longest single case, whichever is longer. This log does not time "
        "individual cases. Retest with the same cases and workers."
    )


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    if context.log_dir is None:
        return

    from collect_runs import _measured_evidence, _new_finding

    for entry in context.pole_logs:
        lines, steps = _read_capture(context.log_dir, entry)
        sessions = list(_sessions(lines))
        for header, workers, files, complete in sessions:
            if workers is None or workers < MIN_PARALLEL_WORKERS or not complete:
                continue
            ordered = _timed(files)
            if len(ordered) < MIN_TIMED_FILES or any(
                    not (0 < seconds < float("inf")) for _, seconds in ordered):
                continue
            names = _timeline_names(context.workflows.get(entry.get("workflow_file")),
                                    str(entry.get("job") or ""), header)
            matching = [step for step in steps if step.get("name") in names]
            if len(matching) != 1 or sum(head == header for head, *_ in sessions) != 1:
                continue
            step_s = float(matching[0]["dur_s"])
            (_name, slowest), (_, next_file) = ordered[:2]
            if (not (0 < slowest <= step_s)
                    or slowest < step_s * MIN_STEP_SHARE
                    or slowest < next_file * MIN_NEXT_FILE_RATIO):
                continue
            # Splitting cannot remove serial setup or beat either packing floor.
            # The default reporters only time whole files, so the individual
            # test-case floor is unknown. Keep this as a per-observation ceiling.
            # Untimed rows (Jest's fast files, Vitest's skipped files) only add to
            # the total, so leaving them out keeps this floor low and the saving
            # a ceiling.
            total_file_s = sum(seconds for _, seconds in ordered)
            packing_floor = total_file_s / workers
            saving_s = slowest - packing_floor
            if saving_s <= 0:
                continue
            measured = _measured_evidence(
                ["File", "Observed wall"],
                [[f"`{name}`", f"{seconds:g}s"] for name, seconds in ordered],
                f"Longest file took {slowest:g}s ({slowest / step_s:.0%} of the "
                f"{step_s:g}s step) with {workers} workers. The next file took {next_file:g}s.")
            finding = _new_finding(
                "OPT115", "MEDIUM", _TITLE, entry["workflow_file"], entry["job"],
                measured["summary"], _RECIPE,
                "opt115--one-test-file-sets-a-parallel-test-steps-wall-time", 0,
                realization="none", measured_evidence=measured,
            )
            finding["parallel_test_file"] = {
                "step_s": step_s, "workers": workers, "file_s": slowest,
                "total_file_s": total_file_s,
            }
            yield finding
            break


PATTERN = Pattern(
    id="OPT115",
    kind="log",
    detect=detect,
    sizing=_size,
    log_guard=_guard,
)
