"""Report a pytest fixture that rebuilds the web app for every test."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
from typing import Any

from . import CollectedRuns, Pattern

MIN_SETUP_S = 20.0
MIN_DOMINATED_TESTS = 5
_FILE_CAP = 4000  # report-defaults: internal
_MAX_SOURCE_BYTES = 512 * 1024  # report-defaults: internal
_LEADS_SHOWN = 3  # report-defaults: internal
_TITLE = "Test suite rebuilds the web app for every test"  # report-defaults: internal
_FIX = "build-stateless-app-parts-once-per-worker"  # report-defaults: internal
_ANCHOR = "opt119--test-suite-rebuilds-the-web-app-for-every-test"  # report-defaults: internal
_CONSTRUCTORS = frozenset({"FastAPI", "Flask", "Starlette"})  # report-defaults: internal
_FACTORIES = frozenset({
    "create_app", "build_app", "make_app", "create_application", "app_factory",
})  # report-defaults: internal
_REGISTRATIONS = frozenset({"include_router", "register_blueprint"})  # report-defaults: internal
_SKIP_DIRS = frozenset({
    "node_modules", "dist", "build", "out", "coverage", "vendor", "target",
    "__pycache__", "site-packages", "venv",
})  # report-defaults: internal
_SAFE_PATH = re.compile(r"[\w./-]+")  # report-defaults: internal
_SESSION = re.compile(r"^=+\s*test session starts\s*=+$")  # report-defaults: internal
_DURATIONS = re.compile(r"^=+\s*slowest (?:(?P<top>\d+) )?durations\s*=+$")  # report-defaults: internal
_ROW = re.compile(r"^(\d+(?:\.\d+)?)s\s+(setup|call|teardown)\s+(\S.*?)\s*$")  # report-defaults: internal
# Framed by `=` normally; `pytest -q` prints the same summary unframed.
_END = re.compile(r"^=*\s*(?P<counts>[^=]*?)\s+in \d+(?:\.\d+)?s(?: \([^()=]*\))?\s*=*$")  # report-defaults: internal
_PYTEST_COMMAND = re.compile(
    r"(?:^|[\s/])(?:pytest|py\.test)(?:\s|$)|\bpython[\d.]*\s+-m\s+pytest\b")  # report-defaults: internal
_EXECUTED = re.compile(r"\b(\d+) (?:passed|failed|xfailed|xpassed|errors?)\b")  # report-defaults: internal


@dataclass(frozen=True)
class Lead:
    path: str
    line: int
    fixture: str
    call: str
    autouse: bool


@dataclass(frozen=True)
class SetupShare:
    verdict: str  # "sized", "unsized" or "contradicted"
    dominated: int
    executed: int
    setup_s: float
    files: frozenset[str]


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _fixture(decorator: ast.expr) -> tuple[str | None, bool] | None:
    """`(scope, autouse)` for a pytest fixture decorator; scope None when computed."""
    call = decorator if isinstance(decorator, ast.Call) else None
    target = call.func if call else decorator
    if _name(target) != "fixture":
        return None
    if isinstance(target, ast.Attribute) and _name(target.value) not in {"pytest", "pytest_asyncio"}:
        return None
    scope: str | None = "function"
    autouse = False
    if call:
        if call.args:
            first = call.args[0]
            scope = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else None
        for keyword in call.keywords:
            if keyword.arg == "scope":
                value = keyword.value
                scope = value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None
            elif keyword.arg == "autouse":
                autouse = isinstance(keyword.value, ast.Constant) and keyword.value.value is True
            elif keyword.arg is None:
                scope = None  # `**options` may carry any scope
    return scope, autouse


def _body_nodes(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    """Nodes the fixture body runs when a test requests it. Decorators and default
    arguments run once at definition; nested functions, lambdas and classes are deferred."""
    nodes: list[ast.AST] = []
    pending: list[ast.AST] = list(function.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        nodes.append(node)
        pending.extend(ast.iter_child_nodes(node))
    return nodes


def _app_build(function: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    """The first per-call app construction in a fixture body, by name."""
    body = _body_nodes(function)
    for node in body:
        if isinstance(node, ast.Call) and (name := _name(node.func)) in _CONSTRUCTORS | _FACTORIES:
            return name
    for loop in body:
        if isinstance(loop, (ast.For, ast.AsyncFor, ast.While, ast.comprehension,
                             ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            for node in ast.walk(loop):
                if (node in body and isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in _REGISTRATIONS):
                    return node.func.attr
    return None


def _source_leads(text: str, rel: str) -> list[Lead]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        # CPython reports a source nested past its parser stack as MemoryError or
        # RecursionError, not SyntaxError; one such file must not end the audit.
        return []
    leads = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        marks = [mark for decorator in node.decorator_list if (mark := _fixture(decorator))]
        if len(marks) != 1 or marks[0][0] != "function":
            continue
        if call := _app_build(node):
            leads.append(Lead(rel, node.lineno, node.name, call, marks[0][1]))
    return leads


def _is_test_source(name: str) -> bool:
    return name == "conftest.py" or (name.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py")))


def fixture_leads(root: Path) -> tuple[list[Lead], list[str]]:
    """Per-test app builds in the repository's pytest sources, and every test source read."""
    leads: list[Lead] = []
    files: list[str] = []
    resolved_root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.startswith("."))
        for filename in sorted(filenames):
            if not _is_test_source(filename) or len(files) >= _FILE_CAP:
                continue
            path = Path(dirpath, filename)
            rel = path.relative_to(root).as_posix()
            try:
                if (path.is_symlink() or not path.resolve().is_relative_to(resolved_root)
                        or path.stat().st_size > _MAX_SOURCE_BYTES):
                    continue
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError, ValueError):
                continue
            files.append(rel)
            leads += _source_leads(text, rel)
    return leads, files


def _run_share(rows: dict[str, dict[str, float]], executed: int, complete: bool) -> SetupShare:
    # A test absent from the call rows ran its call faster than any row listed, so a
    # listed setup still exceeds it.
    dominated = {test: phases["setup"] for test, phases in rows.items()
                 if "setup" in phases and phases["setup"] > phases.get("call", 0.0)}
    setup_s = sum(dominated.values())
    all_setup = sum(phases.get("setup", 0.0) for phases in rows.values())
    all_call = sum(phases.get("call", 0.0) for phases in rows.values())
    if all_setup <= all_call:
        # Only a complete table (`--durations=0`) can contradict the lead: a top-N
        # table drops the many short setup rows a per-test rebuild produces.
        verdict = "contradicted" if complete else "unsized"
    elif (executed and 2 * len(dominated) > executed and len(dominated) >= MIN_DOMINATED_TESTS
          and setup_s >= MIN_SETUP_S):
        verdict = "sized"
    else:
        verdict = "unsized"
    files = frozenset(test.split("::", 1)[0] for test in dominated)
    return SetupShare(verdict, len(dominated), executed, setup_s, files)


def setup_share(body: list[str]) -> SetupShare | None:
    """Read each pytest run's `--durations` table against that run's own summary.

    None when no run printed a table. A step that runs pytest more than once is read
    run by run, never pooled: the sized run wins, and the step is contradicted only
    when every run with a table is."""
    shares: list[SetupShare] = []
    rows: dict[str, dict[str, float]] = {}
    in_table = seen = complete = False
    for line in body:
        if header := _DURATIONS.match(line):
            in_table = seen = True
            complete = header["top"] is None
            continue
        if (end := _END.match(line)) and _EXECUTED.search(end["counts"]):
            if seen:
                executed = sum(int(count) for count in _EXECUTED.findall(end["counts"]))
                shares.append(_run_share(rows, executed, complete))
            rows, in_table, seen = {}, False, False
            continue
        if in_table and (row := _ROW.match(line)):
            rows.setdefault(row[3], {})[row[2]] = float(row[1])
            continue
        if line.startswith("="):
            in_table = False
    if seen:  # a table with no summary after it: no run count to compare against
        shares.append(_run_share(rows, 0, complete))
    if not shares:
        return None
    order = {"sized": 0, "unsized": 1, "contradicted": 2}
    return min(shares, key=lambda share: order[share.verdict])


def _in_scope(lead: Lead, workdir: PurePosixPath) -> bool:
    """A lead the step can load: inside its working directory, or an ancestor conftest.py."""
    path = PurePosixPath(lead.path)
    if workdir == PurePosixPath(".") or workdir in path.parents:
        return True
    return path.name == "conftest.py" and (
        path.parent == PurePosixPath(".") or path.parent in workdir.parents
        or path.parent == workdir)


def _resolve_tests(root: Path, cwd: Path, tests: frozenset[str]) -> list[str]:
    """Each reported node path, resolved from the step's directory up to the repo root
    (pytest prints them relative to its rootdir). The nearest existing file wins."""
    resolved_root = root.resolve()
    chain = [cwd, *[parent for parent in cwd.parents if parent.is_relative_to(resolved_root)]]
    found = []
    for test in tests:
        for directory in chain:
            candidate = directory / test
            if candidate.is_file() and candidate.resolve().is_relative_to(resolved_root):
                found.append(candidate.resolve().relative_to(resolved_root).as_posix())
                break
    return found


def _covers(lead: Lead, test_files: Iterable[str]) -> bool:
    """A fixture reaches a test when it is in the test module or an ancestor conftest.py."""
    lead_path = PurePosixPath(lead.path)
    for test in test_files:
        if lead.path == test:
            return True
        if lead_path.name == "conftest.py":
            parent = lead_path.parent
            if parent == PurePosixPath(".") or parent in PurePosixPath(test).parents:
                return True
    return False


def _describe(leads: list[Lead]) -> str:
    named = []
    for lead in leads[:_LEADS_SHOWN]:
        where = f"`{lead.path}:{lead.line}` " if _SAFE_PATH.fullmatch(lead.path) else ""
        scope = "function scope, autouse" if lead.autouse else "function scope"
        named.append(f"{where}fixture `{lead.fixture}` ({scope}) calls `{lead.call}`")
    more = f" and {len(leads) - _LEADS_SHOWN} more" if len(leads) > _LEADS_SHOWN else ""
    return "; ".join(named) + more


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from blocking_path import _clean_log, _log_step_sections, _test_result_replay_share
    from .opt118_dom_environment import _declared_cwd
    from collect_runs import _new_finding
    from pytest_startup import strip_ansi

    if context.root is None or context.log_dir is None or not context.pole_logs:
        return
    leads, _files = fixture_leads(context.root)
    root = context.root.resolve()
    if not leads:
        return
    for entry in context.pole_logs:
        name = entry.get("file")
        try:
            raw = (context.log_dir / name).read_text(encoding="utf-8") if isinstance(name, str) else None
        except (OSError, UnicodeError):
            raw = None
        if not raw or (_test_result_replay_share(raw) or {}).get("replayed"):
            continue
        lines = [strip_ansi(line).strip() for line in _clean_log(raw)]
        for command, first, last in _log_step_sections(lines):
            body = lines[first + 1:last]
            if "install" in command.split() or not (
                    _PYTEST_COMMAND.search(command) or any(_SESSION.match(line) for line in body)):
                continue
            share = setup_share(body)
            if share is not None and share.verdict == "contradicted":
                continue  # this step's own timings contradict the lead; later steps still count
            # Only fixtures the step can load: an unresolved working directory could
            # pin another service's fixture on this step, so it withholds.
            cwd = _declared_cwd(context, entry, command)
            if cwd is None:
                continue
            workdir = PurePosixPath(cwd.relative_to(root).as_posix())
            reaching = [lead for lead in leads if _in_scope(lead, workdir)]
            if not reaching:
                continue
            sized = share is not None and share.verdict == "sized"
            if sized:
                tests = _resolve_tests(context.root, cwd, share.files)
                covering = [lead for lead in reaching if _covers(lead, tests)]
                sized = bool(covering)
                reaching = covering or reaching
            described = _describe(reaching)
            if sized:
                evidence = (
                    f"{described}. pytest `--durations` lists setup longer than the test call "
                    f"for {share.dominated} of {share.executed} tests; their setup rows sum to "
                    f"{share.setup_s:g}s, an uncredited ceiling: setup times every fixture, not "
                    "only the app build, and sums across parallel workers."
                )
                reason = ("setup time covers every fixture, not only the app build; no "
                          "before/after run of the same suite was measured")
            else:
                why = ("no `--durations` table or profile in this run" if share is None else
                       "the `--durations` table does not show setup dominating call time "
                       "across most tests")
                evidence = (f"{described}. Each test rebuilds the app's routes and schemas; "
                            f"saving unsized: {why}.")
                reason = f"{why}; profile one shard before crediting a saving"
            finding = _new_finding(
                "OPT119", "MEDIUM", _TITLE, entry["workflow_file"], entry["job"], evidence,
                _FIX, _ANCHOR, 0, realization="none",
            )
            finding["runner_min_unsized_reason"] = reason
            finding["wall_clock_unsized_reason"] = reason
            entry["detector_step_observation"] = "OPT119"
            yield finding
            break


PATTERN = Pattern(
    id="OPT119",
    kind="log",
    detect=detect,
    sizing={"model": "measured"},
)
