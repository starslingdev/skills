"""Locate repeated Playwright UI login in a captured merge-gating test step."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import shlex
from statistics import median
from typing import Any

from . import CollectedRuns, Pattern

_TITLE = "Playwright logs in through the UI for each test"  # report-defaults: internal
_FIX = "reuse-playwright-authenticated-state"  # report-defaults: internal
_ANCHOR = "opt130--playwright-logs-in-through-the-ui-for-each-test"  # report-defaults: internal
_REPORT_BYTES = 2 * 1024 * 1024  # report-defaults: internal
_CONFIG_NAMES = ("playwright.config.ts", "playwright.config.js", "playwright.config.mts",
                 "playwright.config.mjs", "playwright.config.cts", "playwright.config.cjs")  # report-defaults: internal
_TEST_FILE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")  # report-defaults: internal
_COMMAND = re.compile(
    r"^(?:(?:npx|pnpm|yarn|bunx|bun)\s+(?:exec\s+|x\s+)?|npm\s+exec\s+--\s+)?"
    r"playwright\s+test(?:\s|$)"
)  # report-defaults: internal
_RUN_SUMMARY = re.compile(r"^Running [1-9]\d* tests? using [1-9]\d* workers?\b")  # report-defaults: internal
_CONFIG_EXPORT = re.compile(
    r"\b(?:export\s+default|module\.exports\s*=)\s*(?:defineConfig\s*\(\s*)?(?=\{)"
)  # report-defaults: internal
_TEST_DIR = re.compile(r"""(?:[,{])\s*["']?testDir["']?\s*:\s*""")  # report-defaults: internal
_PROJECTS = re.compile(r"""[,{]\s*["']?projects["']?\s*:\s*""")  # report-defaults: internal
_WHITESPACE = re.compile(r"\s*")  # report-defaults: internal
_UNRESOLVED_CONFIG = re.compile(
    r"""\.\.\.|\bstorageState\b|\b(?:testIgnore|testMatch|globalSetup|grep|grepInvert)\b|[,{]\s*\["""
    r"""|[,{]\s*["']?use["']?\s*:\s*(?![\s{])"""
)  # report-defaults: internal
_IMPORT = re.compile(
    r"""\bimport\s*\{[^}]*\btest\b[^}]*\}\s*from\s*['"]@playwright/test['"]"""
)  # report-defaults: internal
_STRING = r"""(?:"[^"\\\n]*"|'[^'\\\n]*')"""  # report-defaults: internal
_CALLBACK = re.compile(
    rf"\btest(?:\.(?P<kind>beforeEach|step|describe(?:\.(?:serial|parallel))?))?\s*\(\s*"
    rf"(?:(?P<title>{_STRING})\s*,\s*)?(?:async\s*)?\([^()]*\)\s*=>\s*(?=\{{)"
)  # report-defaults: internal
_GROUP = re.compile(r"\btest\.describe(?:\.(?!configure\b)\w+)*\s*\(")  # report-defaults: internal
_NAVIGATE = re.compile(
    rf"\{{\s*await\s+page\.goto\(\s*(?P<url>{_STRING})\s*\)\s*;?\s*"
)  # report-defaults: internal
_LOGIN_ROUTE = re.compile(
    r"(?:^|/)(?:log-?in|sign-?in)(?:[/#?]|$)", re.I,
)  # report-defaults: internal
_FILL = re.compile(
    rf"await\s+page\.(?:(?:getByLabel|getByPlaceholder|getByTestId|locator)"
    rf"\(\s*(?P<locator>{_STRING})\s*\)\.fill\(\s*"
    rf"|fill\(\s*(?P<selector>{_STRING})\s*,\s*)[^()\n]+\)\s*;?\s*"
)  # report-defaults: internal
_LOGIN_FIELD = re.compile(r"\b(?:user(?:name)?|email|e-mail|account)\b", re.I)  # report-defaults: internal
_PASSWORD_FIELD = re.compile(r"\b(?:password|passwd)\b", re.I)  # report-defaults: internal

LOGIN_REUSE_RAILS = (
    "Keep a test that exercises the real login from a fresh signed-out context.",
    "Save Playwright storageState in a setup project for read-only tests. Use a separate "
    "account and state per worker when tests mutate user data, and isolate state by role.",
    "Keep the session file out of artifacts and out of the repository. Ignore the state "
    "directory and exclude it from artifact globs. Refresh expired state.",
    "Compare the same suite before and after before crediting a wall-clock or runner-minute saving.",
)  # report-defaults: internal


@dataclass(frozen=True)
class LoginLead:
    path: Path
    line: int
    named_steps: dict[str, str]
    hook: bool


def _cli(command: str) -> tuple[str | None, bool] | None:
    """One direct Playwright invocation with no test-selection overrides."""
    match = _COMMAND.match(command)
    if not match:
        return None
    try:
        parts = iter(shlex.split(command[match.end():]))
    except ValueError:
        return None
    config, json_reporter = None, False
    for arg in parts:
        key, sep, value = arg.partition("=")
        if key in {"--forbid-only", "--fully-parallel", "--quiet"} and not sep:
            continue
        if key not in {"--config", "-c", "--reporter", "--workers", "--retries", "--timeout",
                       "--max-failures"}:
            return None  # a filter or an unclassified option can change the selected tests
        value = value if sep else next(parts, "")
        if not value or value.startswith("-"):
            return None
        if key in {"--config", "-c"}:
            if config is not None:
                return None
            config = value
        elif key == "--reporter":
            json_reporter = value == "json"
    return config, json_reporter


def _literal_projects(config: str) -> bool:
    """Each project must be inspectable in this config, even inside an array."""
    from scan import _tal_balanced

    for field in _PROJECTS.finditer(config):
        start = field.end()
        if not config.startswith("[", start):
            return False
        array = _tal_balanced(config, start)
        if not array.endswith("]") or not re.match(r"\s*[,}]", config[start + len(array):]):
            return False
        cursor = _WHITESPACE.match(array, 1).end()
        while cursor < len(array) - 1:
            if array[cursor] != "{":
                return False
            item = _tal_balanced(array, cursor)
            cursor = _WHITESPACE.match(array, cursor + len(item)).end()
            if cursor == len(array) - 1:
                break
            if cursor == len(array) or array[cursor] != ",":
                return False
            cursor = _WHITESPACE.match(array, cursor + 1).end()
    return True


def _test_root(root: Path, cwd: Path, config: str | None) -> Path | None:
    from scan import _tal_balanced, _tal_strip_js_comments, _tal_value
    from .opt118_dom_environment import _read

    paths = [cwd / config] if config else [
        cwd / name for name in _CONFIG_NAMES
        if (cwd / name).exists() or (cwd / name).is_symlink()
    ]
    if not paths:
        return cwd if cwd == root else None
    if len(paths) != 1 or (text := _read(root, paths[0])) is None:
        return None
    source = _tal_strip_js_comments(text)
    export = _CONFIG_EXPORT.search(source)
    if export is None or _UNRESOLVED_CONFIG.search(source):
        return None
    value = _tal_balanced(source, export.end())
    if (not value.endswith("}") or not _literal_projects(value)
            or not re.fullmatch(r"\s*\)?\s*;?\s*", source[export.end() + len(value):])):
        return None
    dirs = list(_TEST_DIR.finditer(value))
    if len(dirs) > 1:
        return None
    test_dir = paths[0].parent
    if dirs:
        kind, literal = _tal_value(value, dirs[0].end())
        if kind != "string":
            return None
        test_dir /= literal[1:-1]
    try:
        test_dir = test_dir.resolve()
    except (OSError, RuntimeError):
        return None
    return test_dir if test_dir.is_relative_to(root) and test_dir.is_dir() else None


def _login(body: str) -> bool:
    """Match two direct credential fills after a literal login navigation."""
    nav = _NAVIGATE.match(body)
    if not nav or not _LOGIN_ROUTE.search(nav["url"][1:-1]):
        return False
    fields = set()
    pos = nav.end()
    for _ in range(2):
        fill = _FILL.match(body, pos)
        if fill is None:
            return False
        selector = (fill["locator"] or fill["selector"])[1:-1]
        if _PASSWORD_FIELD.search(selector):
            fields.add("password")
        elif _LOGIN_FIELD.search(selector):
            fields.add("user")
        pos = fill.end()
    return fields == {"user", "password"}


def _source_lead(path: Path, text: str) -> LoginLead | None:
    from scan import _tal_balanced, _tal_strip_js_comments
    from .opt120_per_test_db_reset import _string_mask

    source = _tal_strip_js_comments(text)
    if not _IMPORT.search(source) or re.search(r"\bstorageState\b", source):
        return None
    strings = _string_mask(source)
    tests: list[tuple[int, str]] = []
    direct: dict[str, tuple[int, str]] = {}
    hooks: list[tuple[int, int, str]] = []
    groups: dict[int, tuple[int, int]] = {}
    for callback in _CALLBACK.finditer(source):
        if strings[callback.start()] or callback["kind"] == "step":
            continue
        kind = callback["kind"]
        title = (callback["title"] or "")[1:-1]
        block = _tal_balanced(source, callback.end())
        if not block.endswith("}"):
            return None
        if kind and kind.startswith("describe"):
            groups[callback.start()] = (callback.end(), callback.end() + len(block))
            continue
        if kind is None:
            if not title:
                continue
            tests.append((callback.start(), title))
        inner = re.match(r"\{\s*await\s+", block)
        step = _CALLBACK.match(block, inner.end()) if inner else None
        named = ""
        if step and step["kind"] == "step":
            block = _tal_balanced(block, step.end())
            named = (step["title"] or "")[1:-1]
        if _login(block):
            line = source.count("\n", 0, callback.start()) + 1
            if kind == "beforeEach":
                hooks.append((callback.start(), line, named))
            else:
                direct[title] = (line, named)
    if (any(not strings[match.start()] and match.start() not in groups
            for match in _GROUP.finditer(source))
            or len(tests) != len({title for _, title in tests}) or len(tests) < 2):
        return None
    for offset, line, step_name in hooks:
        start, end = min((span for span in groups.values() if span[0] <= offset < span[1]),
                         key=lambda span: span[1] - span[0], default=(0, len(source)))
        covered = [title for pos, title in tests if start <= pos < end]
        if len(covered) >= 2:
            # Multiple hooks can report the same named login for a single test.
            named_steps = dict.fromkeys(covered, step_name) if len(hooks) == 1 else {}
            return LoginLead(path, line, named_steps, True)
    if len(direct) >= 2 and len(direct) * 2 > len(tests):
        return LoginLead(path, min(line for line, _ in direct.values()),
                         {title: step for title, (_, step) in direct.items()}, False)
    return None


def _reporter(lines: list[str]) -> dict | None:
    """One native Playwright JSON report after the Actions command echo."""
    if "##[endgroup]" not in lines:
        return None
    text = "\n".join(lines[lines.index("##[endgroup]") + 1:]).strip()
    if len(text) > _REPORT_BYTES:
        return None
    try:
        report = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if (isinstance(report, dict) and isinstance(report.get("config"), dict)
            and isinstance(report.get("stats"), dict) and isinstance(report.get("suites"), list)):
        return report
    return None


def _report_specs(report: dict) -> Iterable[dict]:
    pending = list(report["suites"])
    while pending:
        suite = pending.pop()
        if not isinstance(suite, dict):
            continue
        if isinstance(suite.get("suites"), list):
            pending.extend(suite["suites"])
        if isinstance(suite.get("specs"), list):
            yield from (spec for spec in suite["specs"] if isinstance(spec, dict))


def _login_times(specs: list[dict], leads: list[LoginLead], test_root: Path) -> list[float]:
    """Seconds for unique successful, non-retried tests with a matching named step."""
    by_file = {lead.path.relative_to(test_root).as_posix(): lead.named_steps for lead in leads}
    observed: dict[tuple[str, str, str], float | None] = {}
    for spec in specs:
        file, title = spec.get("file"), spec.get("title")
        if not isinstance(file, str) or not isinstance(title, str):
            continue
        name = by_file.get(file, {}).get(title)
        if not name:
            continue
        tests = spec.get("tests")
        for test in tests if isinstance(tests, list) else []:
            if not isinstance(test, dict) or test.get("expectedStatus") != "passed":
                continue
            results = test.get("results")
            if not isinstance(results, list) or len(results) != 1:
                continue
            run = results[0]
            if not isinstance(run, dict) or run.get("status") != "passed" or run.get("retry") != 0:
                continue
            raw_steps = run.get("steps")
            if not isinstance(raw_steps, list):
                continue
            steps = [step for step in raw_steps if isinstance(step, dict)
                     and step.get("title") == name and not step.get("error")]
            if len(steps) != 1:
                continue
            duration, elapsed = steps[0].get("duration"), run.get("duration")
            if not (type(duration) in (int, float) and type(elapsed) in (int, float)
                    and 0 < duration <= elapsed):
                continue
            try:
                if not math.isfinite(elapsed):
                    continue
                seconds = duration / 1000
            except OverflowError:
                continue
            key = file, title, str(test.get("projectId", ""))
            observed[key] = seconds if key not in observed else None
    return [seconds for seconds in observed.values() if seconds is not None]


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from blocking_path import _clean_log, _log_step_sections, _test_result_replay_share
    from collect_runs import _new_finding
    from secret_redaction import redact_secrets
    from .opt118_dom_environment import _declared_cwd, _read, _walk
    from .opt119_app_rebuild_per_test import _SAFE_PATH

    if context.root is None or context.log_dir is None or context.tree_dirty:
        return
    gates = {(pole.get("workflow_file"), pole.get("job")) for pole in context.poles
             if pole.get("required_reachable") is True and not pole.get("non_pr_step_drill")}
    root = context.root.resolve()
    sources: dict[Path, list[LoginLead]] = {}
    for entry in context.pole_logs:
        workflow, job = entry.get("workflow_file"), entry.get("job")
        if (workflow, job) not in gates or not isinstance(entry.get("file"), str):
            continue
        raw = _read(context.log_dir, context.log_dir / entry["file"], limit=_REPORT_BYTES)
        if not raw or (_test_result_replay_share(raw) or {}).get("replayed"):
            continue
        lines = _clean_log(raw)
        for command, first, last in _log_step_sections(lines):
            cli = _cli(command)
            if cli is None or (cwd := _declared_cwd(context, entry, command)) is None:
                continue
            config, json_reporter = cli
            test_root = _test_root(root, cwd, config)
            if test_root is None:
                continue
            body = lines[first + 1:last]
            report = _reporter(body) if json_reporter else None
            if report is None and not any(_RUN_SUMMARY.match(line) for line in body):
                continue
            if test_root not in sources:
                sources[test_root] = [
                    lead for path in _walk(test_root, _TEST_FILE.search)
                    if (source := _read(root, path)) and (lead := _source_lead(path, source))
                ]
            leads = sources[test_root]
            specs = list(_report_specs(report)) if report is not None else []
            if report is not None:
                files = {spec["file"] for spec in specs if isinstance(spec.get("file"), str)}
                leads = [lead for lead in leads if lead.path.relative_to(test_root).as_posix() in files]
            if not leads:
                continue
            timing = _login_times(specs, leads, test_root)
            lead = leads[0]
            location = redact_secrets(lead.path.relative_to(root).as_posix())
            source_note = "a beforeEach hook" if lead.hook else "most tests in the file"
            where = f"`{location}:{lead.line}`" if _SAFE_PATH.fullmatch(location) else "Test source"
            evidence = f"{where} shows direct UI login in {source_note}."
            if len(timing) >= 2:
                evidence += (f" The Playwright JSON reporter lists {len(timing)} timed logins at a "
                             f"median of {median(timing):g}s each. This is observed setup, uncredited "
                             "until the same suite is measured with isolated, reused state.")
                reason = "the before/after effect of reusing authenticated state was not measured"
            else:
                reason = "no captured login-step timings for repeated logins in this run"
                evidence += f" The improvement remains uncredited: {reason}."
            finding = _new_finding("OPT130", "MEDIUM", _TITLE, workflow, job, evidence,
                                   _FIX, _ANCHOR, 0, realization="none")
            finding.update(runner_min_unsized_reason=reason, wall_clock_unsized_reason=reason)
            entry["detector_step_observation"] = "OPT130"
            yield finding
            break


PATTERN = Pattern(id="OPT130", kind="log", detect=detect, sizing={"model": "measured"})
