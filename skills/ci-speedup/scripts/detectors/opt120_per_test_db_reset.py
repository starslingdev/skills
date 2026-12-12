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
_JS_HOOK = re.compile(r"(?<![\w$])(?:after|before)Each\s*\(")  # report-defaults: internal
_JS_SQL = re.compile(
    r"(?:(?<![\w$])(?:query|execute|raw|\$?executeRaw(?:Unsafe)?)\s*\(\s*(?:sql\s*)?"
    r"|(?<![\w$])\$executeRaw\s*|(?<![\w$])sql\s*)[\x60'\"]\s*TRUNCATE\s",
    re.I,
)  # report-defaults: internal
_JS_TEST = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")  # report-defaults: internal
_JS_CONFIG = re.compile(r"^(?:vitest|vite|jest)\.config\.[cm]?[jt]s$")  # report-defaults: internal
_JS_SETUP_KEY = re.compile(
    r"""\bsetupFiles(?:AfterEnv)?["']?\s*:\s*(\[[^\]]*\]|["'][^"'\n]+["'])"""
)  # report-defaults: internal
_PY_TEST = re.compile(r"^(?:test_\w*|\w+_test|tests|conftest)\.py$")  # report-defaults: internal
_RUNNERS = (
    ("python", re.compile(r"\b(?:pytest|unittest)\b|\bmanage\.py\s+test\b|\bdjango-admin\s+test\b")),
    ("js", re.compile(r"\b(?:vitest|jest|bun test)\b")),
    ("ruby", re.compile(r"\brspec\b")),
)  # report-defaults: internal
_TOOL = {"python": {"pytest", "unittest", "test"}, "js": {"vitest", "jest", "test"},
         "ruby": {"rspec"}}  # report-defaults: internal
_VALUE_OPTIONS = {
    "-k", "-m", "-c", "-p", "-o", "-n", "-t", "--rootdir", "--confcutdir", "--basetemp",
    "--junitxml", "--junit-xml", "--cov", "--cov-report", "--cov-config", "--dist",
    "--durations", "--deselect", "--ignore-glob", "--config", "--project", "--reporter",
    "--shard", "--testNamePattern", "--maxWorkers", "--environment", "--outputFile",
    "--settings", "--pattern", "--tag", "--format", "--out", "--seed", "--require",
}  # report-defaults: internal
_PROFILE_ROW = re.compile(
    r"^\s*\d+(?:/\d+)?\s+[0-9.]+\s+[0-9.]+\s+([0-9.]+)\s+[0-9.]+\s+"
    r"(.+\.py):\d+\((\w+)\)\s*$"
)  # report-defaults: internal
_RAILS_RESET = re.compile(
    r"\b(?:(?:append|prepend)_)?(?:after|around)\b\s*"
    r"(?:\(\s*(?::(?:each|example))?\s*\)|:(?:each|example)\b)?"
    r"\s*(?:\{|do\b)(?:\s*\|[^|\n]*\|)?\s*DatabaseCleaner\.clean(?:ing)?\b"
)  # report-defaults: internal
_RAILS_STRATEGY = re.compile(
    r"(?m)^\s*DatabaseCleaner(?:\[[^\]\n]*\])?\.strategy\s*=\s*:truncation\b"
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


def _string_mask(text: str) -> bytearray:
    """1 at each offset inside a JavaScript string or template literal (comment-free text)."""
    mask, i, n = bytearray(len(text)), 0, len(text)
    while i < n:
        if text[i] in "'\"\x60":
            quote, start = text[i], i
            i += 1
            while i < n and text[i] != quote:
                i += 2 if text[i] == "\\" else 1
            mask[start:min(i + 1, n)] = b"\x01" * (min(i + 1, n) - start)
        i += 1
    return mask


def _call_region(text: str, mask: bytearray, start: int) -> str:
    """The argument text of the call whose `(` is at `start`, skipping string contents."""
    depth = 0
    for index in range(start, len(text)):
        if mask[index]:
            continue
        depth += {"(": 1, ")": -1}.get(text[index], 0)
        if depth == 0:
            return text[start:index + 1]
    return text[start:]


def _js_resets(source: str) -> bool:
    from scan import _tal_strip_js_comments

    clean = _tal_strip_js_comments(source)
    mask = _string_mask(clean)
    for hook in _JS_HOOK.finditer(clean):
        if mask[hook.start()]:
            continue
        opening = hook.end() - 1
        region = _call_region(clean, mask, opening)
        if any(not mask[opening + call.start()] for call in _JS_SQL.finditer(region)):
            return True
    return False


def _js_setup_files(root: Path) -> set[Path]:
    """Files a Jest or Vitest config literally names as per-run setup files."""
    from scan import _OPT19_SKIP_DIRS

    found: set[Path] = set()
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in _OPT19_SKIP_DIRS)
        for name in files:
            if not (_JS_CONFIG.match(name) or name == "package.json"):
                continue
            text = _read(root, Path(folder) / name) or ""
            for value in _JS_SETUP_KEY.findall(text):
                for literal in re.findall(r"""["']([^"'\n]+)["']""", value):
                    literal = literal.replace("<rootDir>/", "")
                    target = (Path(folder) / literal).resolve()
                    if target.is_relative_to(root.resolve()) and target.is_file():
                        found.add(target.relative_to(root.resolve()))
    return found


def _scope_sources(root: Path, runner: str) -> Iterable[tuple[Path, str, bool, bool]]:
    """`(path, hook, autouse conftest, shared)` for every per-test reset in test code.

    A shared source (a conftest, a Ruby helper or support file, a JavaScript setup
    file) applies to every test below its directory rather than only to itself."""
    from scan import _OPT19_SKIP_DIRS

    setup = _js_setup_files(root) if runner == "js" else set()
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in _OPT19_SKIP_DIRS)
        for name in sorted(files):
            path = Path(folder) / name
            relative = path.relative_to(root)
            under_tests = bool(set(relative.parts[:-1]) & {"tests", "test", "spec"})
            if runner == "python" and (_PY_TEST.match(name) or (name.endswith(".py") and under_tests)):
                source = _read(root, path)
                for fixture, auto in _python_resets(source) if source else []:
                    yield relative, fixture, auto and name == "conftest.py", name == "conftest.py"
            elif runner == "js" and (_JS_TEST.search(name) or relative in setup):
                source = _read(root, path)
                if source and _js_resets(source):
                    yield relative, "afterEach", False, relative in setup
            elif runner == "ruby" and under_tests and name.endswith(".rb"):
                source = _read(root, path)
                if source:
                    clean = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
                    if _RAILS_STRATEGY.search(clean) and _RAILS_RESET.search(clean):
                        shared = name.endswith("_helper.rb") or "support" in relative.parts
                        yield relative, "DatabaseCleaner per-example cleanup", False, shared


def _selections(root: Path, cwd: Path, command: str, runner: str) -> list[Any]:
    """One `(selected paths or None, ignored paths, JS filters)` per test invocation.

    Each shell segment that runs the runner is one invocation; a segment that only
    installs the runner selects nothing. An unreadable command line selects everything
    (`[None]`)."""
    import shlex

    try:
        tokens = shlex.split(command)
    except ValueError:
        return [None]
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in {"&&", "||", ";", "|"}:
            segments.append([])
            continue
        segments[-1].append(token.rstrip(";"))
        if token.endswith(";"):
            segments.append([])
    root_path = root.resolve()
    out: list[Any] = []
    for segment in segments:
        start = next((i for i, token in enumerate(segment)
                      if token.rsplit("/", 1)[-1] in _TOOL[runner]), None)
        if start is None or {"install", "add", "i"} & set(segment[:start]):
            continue
        args = segment[start + 1:]
        selected: list[Path] = []
        ignored: list[Path] = []
        filters: list[str] = []
        index = 0
        while index < len(args):
            arg = args[index]
            index += 1
            key, sep, value = arg.partition("=")
            if key == "--ignore":
                if not sep:
                    value = args[index] if index < len(args) else ""
                    index += 1
                ignored.append((cwd / value).resolve())
                continue
            if arg.startswith("-"):
                index += 1 if arg in _VALUE_OPTIONS else 0
                continue
            if runner == "js":
                if arg not in {"run", "watch", "dev"}:
                    filters.append(arg)
                continue
            candidate = (cwd / re.split(r"::|:(?=\d+$)", arg)[0]).resolve()
            if candidate.is_relative_to(root_path) and candidate.exists():
                selected.append(candidate)
        out.append((
            [p.relative_to(root_path) for p in selected] or None,
            [p.relative_to(root_path) for p in ignored if p.is_relative_to(root_path)],
            filters,
        ))
    return out


def _applies(source: Path, shared: bool, cwd: Path, selection, runner: str) -> bool:
    """Whether the job's test command loads the source's reset hook."""
    inside = cwd == source.parent or cwd in source.parents
    if not inside and not (shared and (source.parent == cwd or source.parent in cwd.parents)):
        return False
    if selection is None:
        return True
    selected, ignored, filters = selection
    if any(path == source or path in source.parents for path in ignored):
        return False
    if runner == "js":
        return shared or not filters or any(f in source.relative_to(cwd).as_posix() for f in filters)
    if selected is None:
        return True
    return any(
        path == source or path in source.parents
        or (shared and (runner == "ruby" or source.parent == path or source.parent in path.parents))
        for path in selected
    )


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
    from .opt118_dom_environment import _declared_cwd

    root = context.root.resolve()
    sources_by_runner: dict[str, list[tuple[Path, str, bool, bool]]] = {}
    for entry in context.pole_logs:
        lines, _steps = _read_capture(context.log_dir, entry)
        commands = [line[len("##[group]Run "):].strip() for line in lines
                    if line.startswith("##[group]Run ")]
        runner, marker = next(((label, marker) for label, marker in _RUNNERS
                               if any(marker.search(command) for command in commands)), (None, None))
        if runner is None:
            continue
        if runner not in sources_by_runner:
            sources_by_runner[runner] = list(_scope_sources(context.root, runner))
        # Keep only the reset hooks the job's own test commands load: the command's
        # working directory, selected paths, ignored paths and (for JS) file filters.
        matches = []
        for command in (c for c in commands if marker.search(c)):
            declared = _declared_cwd(context, entry, command)
            cwd = declared if declared is not None else root
            cwd_rel = cwd.relative_to(root)
            for selection in _selections(root, cwd, command, runner):
                matches.extend(
                    (path, hook, auto) for path, hook, auto, shared in sources_by_runner[runner]
                    if (path, hook, auto) not in matches
                    and _applies(path, shared, cwd_rel, selection, runner))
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
