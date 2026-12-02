"""Detect a file that controls a parallel Vitest or Jest step."""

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
    r"(?P<runner>vitest|jest)(?:\s|$)"
)  # report-defaults: internal
_FILE = r"(?P<file>(?:\./)?[\w./-]+\.(?:test|spec)\.[cm]?[jt]sx?)"  # report-defaults: internal
_TIME = r"(?P<seconds>[0-9]+(?:\.[0-9]+)?)"  # report-defaults: internal
_VITEST_ROW = re.compile(rf"^\s*✓\s+{_FILE}\s+\([0-9]+\s+tests?[^)]*\)\s+{_TIME}\s*(?P<unit>ms|s)\s*$")  # report-defaults: internal
_JEST_ROW = re.compile(rf"^\s*PASS\s+{_FILE}\s+\({_TIME}\s*(?P<unit>ms|s)\)\s*$")  # report-defaults: internal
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


def _sessions(lines: list[str]):
    from blocking_path import _log_step_sections

    for command, first, last in _log_step_sections(lines):
        if not (match := _COMMAND_RE.match(command)):
            continue
        reporter = _VITEST_ROW if match.group("runner") == "vitest" else _JEST_ROW
        files: dict[str, float] = {}
        for line in lines[first + 1:last]:
            if row := reporter.fullmatch(line):
                name = row.group("file").removeprefix("./")
                seconds = float(row.group("seconds"))
                if row.group("unit") == "ms":
                    seconds /= 1000
                if name in files:
                    files = {}  # Multiple reports for one path do not prove one file run.
                    break
                files[name] = seconds
        yield command, _workers(command), files


def _guard(lines: list[str]) -> dict[str, Any] | None:
    for _command, workers, files in _sessions(lines):
        if workers is not None and workers < MIN_PARALLEL_WORKERS:
            continue
        if workers is None:
            reason = "the test step did not show a literal worker count"
        elif len(files) < MIN_TIMED_FILES:
            reason = "the reporter did not show distinct, comparable file timings"
        else:
            continue
        return {"fix_key": _WITHHELD, "unit_label": f"File imbalance withheld: {reason}",
                "deeper": []}
    return None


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
        for command, workers, files in sessions:
            if workers is None or workers < MIN_PARALLEL_WORKERS:
                continue
            if len(files) < MIN_TIMED_FILES or any(
                    not (0 < seconds < float("inf")) for seconds in files.values()):
                continue
            matching = [step for step in steps if step.get("name") == f"Run {command}"]
            if len(matching) != 1 or sum(cmd == command for cmd, *_ in sessions) != 1:
                continue
            step_s = float(matching[0]["dur_s"])
            ordered = sorted(files.items(), key=lambda pair: (-pair[1], pair[0]))
            (_name, slowest), (_, next_file) = ordered[:2]
            if (not (0 < slowest <= step_s)
                    or slowest < step_s * MIN_STEP_SHARE
                    or slowest < next_file * MIN_NEXT_FILE_RATIO):
                continue
            # Splitting cannot remove serial setup or beat either packing floor.
            # The default reporters only time whole files, so the individual
            # test-case floor is unknown. Keep this as a per-observation ceiling.
            packing_floor = sum(files.values()) / workers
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
                "total_file_s": sum(files.values()),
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
