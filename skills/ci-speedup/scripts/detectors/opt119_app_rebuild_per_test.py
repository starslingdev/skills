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
_DURATIONS = re.compile(r"^=+\s*slowest (?:\d+ )?durations\s*=+$")  # report-defaults: internal
_ROW = re.compile(r"^(\d+(?:\.\d+)?)s\s+(setup|call|teardown)\s+(\S.*?)\s*$")  # report-defaults: internal
_END = re.compile(r"^=+\s*(?P<counts>[^=]*?)\s+in \d+(?:\.\d+)?s(?: \([^()=]*\))?\s*=+$")  # report-defaults: internal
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


def _app_build(function: ast.AST) -> str | None:
    """The first per-call app construction in a fixture body, by name."""
    for node in ast.walk(function):
        if isinstance(node, ast.Call) and (name := _name(node.func)) in _CONSTRUCTORS | _FACTORIES:
            return name
    for loop in ast.walk(function):
        if isinstance(loop, (ast.For, ast.AsyncFor, ast.While, ast.comprehension,
                             ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            for node in ast.walk(loop):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in _REGISTRATIONS):
                    return node.func.attr
    return None


def _source_leads(text: str, rel: str) -> list[Lead]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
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


def setup_share(body: list[str]) -> SetupShare | None:
    """Read a pytest `--durations` table; None when the step printed none."""
    rows: dict[str, dict[str, float]] = {}
    executed = 0
    in_table = False
    seen = False
    for line in body:
        if _DURATIONS.match(line):
            in_table = seen = True
            continue
        if in_table and (row := _ROW.match(line)):
            rows.setdefault(row[3], {})[row[2]] = float(row[1])
            continue
        if line.startswith("="):
            in_table = False
            if end := _END.match(line):
                executed = sum(int(count) for count in _EXECUTED.findall(end["counts"]))
    if not seen:
        return None
    # A test absent from the call rows ran its call faster than any row listed, so a
    # listed setup still exceeds it.
    dominated = {test: phases["setup"] for test, phases in rows.items()
                 if "setup" in phases and phases["setup"] > phases.get("call", 0.0)}
    setup_s = sum(dominated.values())
    all_setup = sum(phases.get("setup", 0.0) for phases in rows.values())
    all_call = sum(phases.get("call", 0.0) for phases in rows.values())
    if all_setup <= all_call:
        verdict = "contradicted"
    elif (executed and 2 * len(dominated) > executed and len(dominated) >= MIN_DOMINATED_TESTS
          and setup_s >= MIN_SETUP_S):
        verdict = "sized"
    else:
        verdict = "unsized"
    files = frozenset(test.split("::", 1)[0] for test in dominated)
    return SetupShare(verdict, len(dominated), executed, setup_s, files)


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


def _repo_files(listed: frozenset[str], files: list[str]) -> list[str]:
    return [rel for rel in files for test in listed
            if rel == test or rel.endswith("/" + test)]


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
    from collect_runs import _new_finding
    from pytest_startup import strip_ansi

    if context.root is None or context.log_dir is None or not context.pole_logs:
        return
    leads, files = fixture_leads(context.root)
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
        for _command, first, last in _log_step_sections(lines):
            body = lines[first + 1:last]
            if not any(_SESSION.match(line) for line in body):
                continue
            share = setup_share(body)
            if share is not None and share.verdict == "contradicted":
                break
            sized = share is not None and share.verdict == "sized"
            reaching = leads
            if sized:
                reaching = [lead for lead in leads
                            if _covers(lead, _repo_files(share.files, files))]
                sized = bool(reaching)
                reaching = reaching or leads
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
