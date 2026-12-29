"""OPT19 timing evidence for tests that may share a production cadence."""
from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
import json
import math
from pathlib import Path, PurePosixPath
import re
from typing import Any

from secret_redaction import redact_secrets

from . import CollectedRuns, Pattern
from .opt119_app_rebuild_per_test import _DURATIONS, _END, _EXECUTED, _ROW

MIN_MATCHED_TESTS = 3
MIN_CADENCE_S = 1
CADENCE_TOLERANCE_S = 0.05
_MAX_SOURCE_CHARS = 128 * 1024  # report-defaults: internal
_MAX_JSON_CHARS = 512 * 1024  # report-defaults: internal
_MAX_JSON_BLOCKS = 16  # report-defaults: internal
_MAX_TESTS_SHOWN = 8
_TITLE = "Test durations align with a repeating interval"  # report-defaults: internal
_COMMAND = re.compile(r"\b(pytest|bun\s+test|jest|vitest)\b")  # report-defaults: internal
# Under GITHUB_ACTIONS Bun wraps each file in `::group::<file>:`, which the job log
# renders as `##[group]<file>:` (`\x23` keeps the marker comment readable).
_BUN_FILE = re.compile(r"^(?:\x23\x23\[group\])?(\S+\.(?:ts|tsx|js|jsx|mts|mjs|cts|cjs)):$")  # report-defaults: internal
_CHANGES_DIRECTORY = re.compile(r"(?:^|[;&|(]\s*)(?:cd|pushd)(?:\s|$)")  # report-defaults: internal
_BUN_RESULT = re.compile(r"^\(pass\)\s+(.+?)\s+\[(\d+(?:\.\d+)?)(ms|s)\]$")  # report-defaults: internal
_BUN_END = re.compile(r"^Ran \d+ tests? across \d+ files?\.")  # report-defaults: internal
_JS_IMPORT = re.compile(r"""(?:\bfrom\s+|\b(?:import|require)\s*\(\s*)['"](\.[^'"\n]+)['"]""")  # report-defaults: internal
_ASSIGNMENT = re.compile(
    r"^\s*(?:export\s+)?(?:(?:const|let|var)\s+)?(?P<name>[A-Za-z_]\w*)"
    r"(?:\s*:\s*[^=]+)?\s*=\s*(?P<value>\d[\d_]*(?:\.\d+)?)\s*;?\s*(?:(?://|#).*)?$"
)  # report-defaults: internal


@dataclass(frozen=True)
class TimedTest:
    file: str
    name: str
    seconds: float


def _pytest_sets(lines: list[str]) -> Iterable[list[TimedTest]]:
    rows = None
    for line in lines:
        if _DURATIONS.match(line):
            rows = []
        elif rows is not None and (summary := _END.match(line)) and _EXECUTED.search(summary["counts"]):
            if not re.search(r"\b(?:failed|xfailed|errors?)\b", summary["counts"]):
                yield rows
            rows = None
        elif rows is not None and (row := _ROW.match(line)) and row[2] == "call":
            path, sep, name = row[3].partition("::")
            if sep:
                rows.append(TimedTest(path, name, float(row[1])))


def _bun_sets(lines: list[str]) -> Iterable[list[TimedTest]]:
    rows = None
    path = None
    passed = False
    for line in lines:
        if line.startswith("bun test v"):
            rows, path, passed = [], None, False
        elif rows is not None and line == "0 fail":
            passed = True
        elif rows is not None and _BUN_END.match(line):
            if passed:
                yield rows
            rows, path = None, None
        elif rows is not None and (file_header := _BUN_FILE.match(line)):
            path = file_header[1]
        elif rows is not None and path and (row := _BUN_RESULT.match(line)):
            seconds = float(row[2]) / (1000 if row[3] == "ms" else 1)
            rows.append(TimedTest(path, row[1], seconds))


def _json_sets(lines: list[str]) -> Iterable[list[TimedTest]]:
    text = "\n".join(lines)
    decoder = json.JSONDecoder()
    for start in islice(re.finditer(r"(?m)^[ \t]*\{", text), _MAX_JSON_BLOCKS):
        try:
            result, _ = decoder.raw_decode(text[start.end() - 1:start.end() - 1 + _MAX_JSON_CHARS])
        except (ValueError, RecursionError):
            continue
        if not isinstance(result, dict) or result.get("success") is not True:
            continue
        suites = result.get("testResults")
        if not isinstance(suites, list):
            continue
        rows = []
        for suite in suites:
            if not isinstance(suite, dict) or not isinstance(suite.get("name"), str):
                continue
            cases = suite.get("assertionResults")
            if not isinstance(cases, list):
                continue
            for case in cases:
                if not isinstance(case, dict) or case.get("status") != "passed":
                    continue
                name = case.get("fullName") or case.get("title")
                duration = case.get("duration")
                if (isinstance(name, str) and isinstance(duration, (int, float))
                        and not isinstance(duration, bool) and 0 < duration < math.inf):
                    rows.append(TimedTest(suite["name"], name, duration / 1000))
        yield rows


def _source_path(root: Path, candidate: Path) -> Path | None:
    try:
        resolved = candidate.resolve()
        if resolved.is_relative_to(root) and resolved.is_file() and not candidate.is_symlink():
            return resolved
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _test_path(root: Path, cwd: Path, file: str) -> Path | None:
    path = PurePosixPath(file)
    if ".." in path.parts or not re.fullmatch(r"[A-Za-z0-9_./-]+", file):
        return None
    if path.is_absolute():
        if local := _source_path(root, Path(file)):
            return local
        # Native JSON reports normally name a remote runner path. Only use a
        # unique repository-relative suffix with at least one directory.
        matches = {match for index in range(1, len(path.parts) - 1)
                   if (match := _source_path(root, root.joinpath(*path.parts[index:])))}
        return next(iter(matches)) if len(matches) == 1 else None
    for parent in (cwd, *cwd.parents):
        if parent.is_relative_to(root) and (resolved := _source_path(root, parent / file)):
            return resolved
    return None


def _read_source(path: Path) -> str:
    try:
        with path.open(encoding="utf-8") as stream:
            return stream.read(_MAX_SOURCE_CHARS)
    except (OSError, UnicodeError):
        return ""


def _imports(root: Path, path: Path, source: str) -> Iterable[Path]:
    if path.suffix == ".py":
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = (root.joinpath(*name.name.split(".")) for name in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                parents = (path.parent, *path.parent.parents)
                if node.level > len(parents):
                    continue
                base = parents[node.level - 1] if node.level else root
                modules = (base.joinpath(*node.module.split(".")),)
            else:
                continue
            for module in modules:
                for target in (module.with_suffix(".py"), module / "__init__.py"):
                    if resolved := _source_path(root, target):
                        yield resolved
    else:
        for match in _JS_IMPORT.finditer(source):
            imported = path.parent / match[1]
            for target in (imported, *(imported.with_suffix(ext) for ext in (".ts", ".js", ".tsx", ".jsx"))):
                if resolved := _source_path(root, target):
                    yield resolved
                    break


def _source_sites(root: Path, test: Path, cadence: float) -> list[dict[str, Any]]:
    source = _read_source(test)
    sites = []
    for path in dict.fromkeys([test, *_imports(root, test, source)]):
        text = source if path == test else _read_source(path)
        for line_no, line in enumerate(text.splitlines(), 1):
            field = _ASSIGNMENT.fullmatch(line)
            if not field:
                continue
            name = field["name"]
            lowered = name.lower()
            if not any(part in lowered for part in ("interval", "cadence", "timeout", "lease", "heartbeat", "poll")):
                continue
            amount = float(field["value"].replace("_", ""))
            if lowered.endswith(("ms", "millis", "milliseconds")):
                amount /= 1000
            elif not lowered.endswith(("_s", "sec", "secs", "seconds")):
                continue
            if amount == cadence:
                sites.append({"file": path.relative_to(root).as_posix(), "line": line_no, "name": name})
    return sites[:_MAX_TESTS_SHOWN]


def _clusters(
    rows: list[TimedTest], root: Path, cwd: Path,
) -> Iterable[tuple[Path, float, list[TimedTest]]]:
    by_file: dict[Path, dict[str, TimedTest]] = defaultdict(dict)
    resolved: dict[str, Path | None] = {}
    for row in rows:
        if not math.isfinite(row.seconds) or row.seconds < MIN_CADENCE_S:
            continue
        if row.file not in resolved:
            resolved[row.file] = _test_path(root, cwd, row.file)
        if path := resolved[row.file]:
            by_file[path].setdefault(row.name, row)
    for path, tests in by_file.items():
        # Prefer the simplest period that explains the same observed tests.
        # Try decimal precision in order so a 5.01s call can still support 5s.
        periods = dict.fromkeys(
            rounded
            for precision in (0, 1, 2, 3)
            for seconds in sorted({row.seconds for row in tests.values()}, reverse=True)
            if (rounded := round(seconds, precision)) >= MIN_CADENCE_S
            and abs(rounded - seconds) <= CADENCE_TOLERANCE_S
        )
        seen = set()
        for cadence in periods:
            matching = [row for row in tests.values()
                        if abs(round(row.seconds / cadence) * cadence - row.seconds) <= CADENCE_TOLERANCE_S]
            members = tuple(row.name for row in matching)
            multiples = {round(row.seconds / cadence) for row in matching}
            if len(matching) >= MIN_MATCHED_TESTS and 1 in multiples and len(multiples) > 1 and members not in seen:
                seen.add(members)
                yield path, cadence, matching


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from blocking_path import _clean_log, _log_step_sections, _test_result_replay_share
    from collect_runs import _new_finding

    from .opt118_dom_environment import _declared_cwd

    if context.root is None or context.log_dir is None:
        return
    root = context.root.resolve()
    for entry in context.pole_logs:
        filename = entry.get("file")
        if not isinstance(filename, str) or Path(filename).name != filename:
            continue
        try:
            path = context.log_dir / filename
            if path.is_symlink():
                continue
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if (_test_result_replay_share(raw) or {}).get("replayed"):
            continue
        lines = [line.strip() for line in _clean_log(raw)]
        best = None
        sections = _log_step_sections(lines)
        starts = [first for command, first, last in sections]
        for command, first, last in sections:
            # A step's own output can open log groups (Bun does, per file), so the
            # step runs to the next step header, not to the next group.
            last = next((start for start in starts if start > first), len(lines))
            echoed = lines[first + 1:last]
            end = next((index for index, line in enumerate(echoed)
                        if line.startswith(("shell: ", "##[endgroup]"))), 0)
            script = echoed[:end] or [command]
            runners = {" ".join(match[1].split()) for line in script
                       for match in _COMMAND.finditer(line)}
            # A script that changes directory reports test paths from somewhere
            # the step's declared directory does not name.
            if not runners or any(_CHANGES_DIRECTORY.search(line) for line in script):
                continue
            cwd = (_declared_cwd(context, entry, command) if len(script) == 1
                   else _declared_cwd(context, entry, command, script))
            if cwd is None:
                continue
            body = lines[first + 1:last]
            parsers = dict.fromkeys(
                _pytest_sets if name == "pytest" else _bun_sets if name == "bun test" else _json_sets
                for name in sorted(runners))
            for parser in parsers:
                for rows in parser(body):
                    for cluster in _clusters(rows, root, cwd):
                        if best is None or (len(cluster[2]), cluster[1]) > (len(best[2]), best[1]):
                            best = cluster
        if best is None:
            continue
        test, cadence, matched = best
        sites = _source_sites(root, test, cadence)
        source = test.relative_to(root).as_posix()
        evidence = (
            f"{len(matched)} test calls in `{source}` cluster at multiples of a {cadence:g}s cadence. "
            "Confirm the waiting code before changing the clock."
        )
        row = _new_finding(
            "OPT19", "HIGH", _TITLE, entry["workflow_file"], entry["job"], evidence,
            "inject-test-clock-or-cadence",
            "opt19--test-source-sleep-dominance-includes-playwright-waitfortimeout", 0,
            realization="none",
        )
        reason = "test timings alone do not isolate the wait or measure the proposed change"
        row.update(sizing_basis="measured", wall_clock_unsized_reason=reason,
                   runner_min_unsized_reason=reason, real_timer_cadence={
                       "cadence_s": cadence, "matched_count": len(matched), "test_file": source,
                       "tests": [{"name": redact_secrets(test.name), "seconds": test.seconds}
                                 for test in matched[:_MAX_TESTS_SHOWN]],
                       "source": sites,
                   })
        entry["detector_timer_cadence_observation"] = True
        yield row


# Preserve the measurements from the static sleep scanner and existing Go route.
PATTERN = Pattern(id="OPT19", kind="log", detect=detect, sizing={"model": "measured"})
