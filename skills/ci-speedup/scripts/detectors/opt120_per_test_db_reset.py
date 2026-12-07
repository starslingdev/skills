"""Find per-test database reset work and use measured teardown where available."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path
import os
import re
from typing import Any

from . import CollectedRuns, Pattern
from .opt115_dominant_test_file import _read_capture
from .opt118_dom_environment import _read

_TITLE = "Tests reset the database with per-case truncation or flush"  # report-defaults: internal
_FIX = "keep-test-isolation-with-cheaper-database-resets"  # report-defaults: internal
_ANCHOR = "opt120--tests-reset-the-database-with-per-case-truncation-or-flush"  # report-defaults: internal
_TEARDOWN = re.compile(r"^([0-9]+(?:\.[0-9]+)?)s\s+teardown\s+(\S+::\S+)$")  # report-defaults: internal
_PASSED = re.compile(r"^=*\s*(\d+) passed(?:, \d+ warnings?)? in [0-9.]+s\s*=*$")  # report-defaults: internal
_TRUNCATE = re.compile(r"^\s*TRUNCATE\s+(?:TABLE\s+)?[\w\"\x60]", re.I)  # report-defaults: internal
_JS_HOOK = re.compile(r"\bafterEach\s*\(\s*(?:async\s+)?(?:\([^)]*\)\s*=>|function\s*\([^)]*\))\s*(\{)")  # report-defaults: internal
_JS_SQL = re.compile(r"\b(?:query|execute|raw)\s*\(\s*[`'\"\x60]\s*TRUNCATE\s+", re.I)  # report-defaults: internal
_PROFILE_ROW = re.compile(
    r"^\s*\d+(?:/\d+)?\s+[0-9.]+\s+[0-9.]+\s+([0-9.]+)\s+[0-9.]+\s+"
    r"(.+\.py):\d+\((\w+)\)\s*$"
)  # report-defaults: internal
_RAILS_RESET = re.compile(
    r"\b(?:after|around)\s*\(\s*:(?:each|example)\s*\)"
    r"\s*(?:\{|do\b)\s*DatabaseCleaner\.clean(?:ing)?\b"
)  # report-defaults: internal


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _sql(node: ast.AST) -> str:
    if isinstance(node, ast.Call) and _name(node.func) == "text" and node.args:
        return _sql(node.args[0])
    if isinstance(node, ast.JoinedStr) and node.values:
        return _sql(node.values[0])
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _calls(nodes: list[ast.AST]) -> Iterable[ast.Call]:
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Call):
            yield node
        yield from _calls(list(ast.iter_child_nodes(node)))


def _resets(statements: list[ast.stmt]) -> bool:
    for call in _calls(statements):
        if not call.args:
            continue
        operation = _name(call.func)
        if operation == "call_command" and _sql(call.args[0]).casefold() == "flush":
            return True
        if operation in {"execute", "executemany", "exec_driver_sql"} and _TRUNCATE.match(_sql(call.args[0])):
            return True
    return False


def _python_resets(text: str) -> list[tuple[str, bool]]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, RecursionError, ValueError):
        return []
    results = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                call = decorator if isinstance(decorator, ast.Call) else None
                if _name(call.func if call else decorator) != "fixture":
                    continue
                args = {kw.arg: kw.value for kw in call.keywords} if call else {}
                scope = args.get("scope", ast.Constant(value="function"))
                if isinstance(scope, ast.Constant) and scope.value == "function" and _resets(node.body):
                    auto = args.get("autouse")
                    results.append((node.name, isinstance(auto, ast.Constant) and auto.value is True))
        elif isinstance(node, ast.ClassDef):
            if any(_name(base) == "TransactionTestCase" for base in node.bases):
                results.append((node.name, False))
            for method in node.body:
                if (isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and method.name in {"tearDown", "asyncTearDown"} and _resets(method.body)):
                    results.append((method.name, False))
    return results


def _scope_sources(root: Path, runners: set[str]) -> Iterable[tuple[Path, str, bool]]:
    from scan import _OPT19_SKIP_DIRS, _tal_balanced, _tal_strip_js_comments

    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in _OPT19_SKIP_DIRS)
        for name in sorted(files):
            path = Path(folder) / name
            relative = path.relative_to(root)
            under_tests = bool(set(relative.parts[:-1]) & {"tests", "test", "spec"})
            if "python" in runners and (
                    name == "conftest.py" or (name.endswith(".py") and under_tests)):
                source = _read(root, path)
                if source:
                    for fixture, auto in _python_resets(source):
                        yield relative, fixture, auto and name == "conftest.py"
            elif "js" in runners and re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", name):
                source = _read(root, path)
                if not source:
                    continue
                clean = _tal_strip_js_comments(source)
                if any(_JS_SQL.search(_tal_balanced(clean, hit.start(1)))
                       for hit in _JS_HOOK.finditer(clean)):
                    yield relative, "afterEach", False
            elif "ruby" in runners and under_tests and name.endswith(".rb"):
                source = _read(root, path)
                if source:
                    clean = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
                    if re.search(r"(?m)^\s*DatabaseCleaner\.strategy\s*=\s*:truncation\b", clean) and _RAILS_RESET.search(clean):
                        yield relative, "DatabaseCleaner per-example cleanup", False


def _measured_teardown(lines: list[str], scope: Path) -> tuple[int, float] | None:
    counts = [int(hit[1]) for line in lines if (hit := _PASSED.fullmatch(line.strip()))]
    timings = {}
    for line in lines:
        hit = _TEARDOWN.fullmatch(line.strip())
        if not hit:
            continue
        test = Path(hit[2].split("::", 1)[0])
        if (test.is_absolute() or ".." in test.parts or hit[2] in timings
                or scope not in test.parents):
            return None
        timings[hit[2]] = float(hit[1])
    if len(counts) != 1 or counts[0] != len(timings) or len(timings) < 2:
        return None
    total = round(sum(timings.values()), 4)
    return (counts[0], total) if 0 < total < float("inf") else None


def _profiled_reset(lines: list[str], path: Path, function: str) -> float | None:
    if not any(line.split()[:5] == ["ncalls", "tottime", "percall", "cumtime", "percall"]
               for line in lines):
        return None
    matches = []
    for line in lines:
        row = _PROFILE_ROW.fullmatch(line)
        if row is None or row[3] != function:
            continue
        if row[2] != path.as_posix() and not row[2].endswith("/" + path.as_posix()):
            continue
        try:
            seconds = float(row[1])
        except ValueError:
            return None
        if 0 < seconds < float("inf"):
            matches.append(seconds)
    return matches[0] if len(matches) == 1 else None


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from collect_runs import _new_finding

    if context.root is None or context.log_dir is None:
        return
    matches_by_runner: dict[str, list[tuple[Path, str, bool]]] = {}
    for entry in context.pole_logs:
        lines, _steps = _read_capture(context.log_dir, entry)
        commands = [line for line in lines if line.startswith("##[group]Run ")]
        runner = next((
            label for label, marker in (
                ("python", r"\b(?:pytest|unittest)\b"),
                ("js", r"\b(?:vitest|jest|bun test)\b"),
                ("ruby", r"\brspec\b"),
            ) if any(re.search(marker, command) for command in commands)
        ), None)
        if runner is None:
            continue
        if runner not in matches_by_runner:
            matches_by_runner[runner] = list(_scope_sources(context.root, {runner}))
        matches = matches_by_runner[runner]
        if not matches:
            continue
        measure = None
        profile_s = None
        if len(matches) == 1 and runner == "python":
            path, function, auto = matches[0]
            profile_s = _profiled_reset(lines, path, function)
            if profile_s is None and auto:
                measure = _measured_teardown(lines, path.parent)
        evidence = (
            "Test source has a per-case cleanup hook that truncates tables, runs a database "
            "flush, or enables database truncation between test cases."
        )
        facts: dict[str, Any] = {"source_count": len(matches)}
        if profile_s is not None:
            facts["profiled_reset_hook_s"] = profile_s
            evidence += (
                f" A cProfile row measures {profile_s:g}s of cumulative time in the "
                "matched reset hook. The hook may include other work, so the "
                "time is a ceiling."
            )
        elif measure:
            count, total = measure
            facts.update(test_count=count, measured_teardown_s=total)
            evidence += (
                f" The captured pytest duration table records {total:g}s of teardown across "
                f"all {count} tests. This is a ceiling for reset work because teardown "
                "can include other operations."
            )
        else:
            evidence += " Reset sizing is unsized because there is no complete, attributable teardown timing."
        finding = _new_finding(
            "OPT120", "MEDIUM", _TITLE, entry["workflow_file"], entry["job"], evidence,
            _FIX, _ANCHOR, 0, realization="none",
        )
        reason = ("the hook timing does not establish the cost of the replacement"
                  if measure or profile_s is not None
                  else "there is no complete, attributable test teardown timing")
        finding.update(db_reset=facts, runner_min_unsized_reason=reason,
                       wall_clock_unsized_reason=reason, sizing_basis="uncredited")
        entry.setdefault("detector_step_observation", "OPT120")
        yield finding


PATTERN = Pattern(id="OPT120", kind="log", detect=detect)
