"""Correlate first-use download APIs with their test step output."""
from __future__ import annotations

import ast
import io
import json
from collections.abc import Iterable
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from posixpath import normpath
import re
import tokenize
from typing import Any

from . import CollectedRuns, Pattern
from .opt118_dom_environment import _declared_cwd, _package_script, _read, _walk

_INSTALL = re.compile(r"(?i)^INSTALL\s+([a-z][a-z0-9_]{0,63})\s*;?$")  # report-defaults: internal
_DUCKDB_FOLDER = "~/.duckdb/extensions"  # report-defaults: internal
_FIX = "cache-first-use-test-download"  # report-defaults: internal
_PYTEST = re.compile(r"^(?:python3? -m )?pytest(?:\s+-[qv]+)*$")  # report-defaults: internal
_PY_TEST_FILE = re.compile(r"^(?:conftest|test_.*|.*_test)\.py$")  # report-defaults: internal
_MONGO_FOLDER = "~/.cache/mongodb-binaries"  # report-defaults: internal
_JS_TEST_FILE = re.compile(r"^(?:.+\.(?:test|spec)|(?:test-)?setup)\.[cm]?[jt]sx?$")  # report-defaults: internal
_JS_TEST = re.compile(r"^(?:(?:pnpm|npx|bunx|yarn) (?:exec )?)?(?:vitest(?: run)?|jest)$")  # report-defaults: internal
_SCRIPT_TEST = re.compile(r"^(?:pnpm|yarn|bun|npm) (?:run )?test$")  # report-defaults: internal
_DUCKDB_IMPORT = re.compile(
    r"""(?m)^\s*import (\w+) from ['"]duckdb['"];?\s*$"""
)  # report-defaults: internal
_MONGO_IMPORT = re.compile(
    r"""(?m)^\s*import\s*\{\s*MongoMemoryServer\s*\}\s*from\s*['"]mongodb-memory-server['"];?\s*$"""
)  # report-defaults: internal
_MONGO_VERSION = re.compile(
    r"""\bMongoMemoryServer\.create\(\s*\{\s*binary:\s*\{\s*version:\s*['"](\d+\.\d+\.\d+)['"]\s*,?\s*\}\s*,?\s*\}\s*\)"""
)  # report-defaults: internal
_CACHE_PREFIX = re.compile(r"^(?:~|\$HOME|\$\{HOME\})/")  # report-defaults: internal
_DUCKDB_STORAGE_OVERRIDE = re.compile(
    r"""\b(?:set|reset)\s+(?:(?:global|local)\s+)?extension_directory\b"""
    r"""|\bextension_directory\b['"]?\s*[:=]""", re.I,
)  # report-defaults: internal


def _has_storage_override(text: str, *, python: bool) -> bool:
    if not _DUCKDB_STORAGE_OVERRIDE.search(text):
        return False
    if python:
        try:
            tokens = tokenize.generate_tokens(io.StringIO(text).readline)
            code = tokenize.untokenize(token for token in tokens if token.type != tokenize.COMMENT)
        except (SyntaxError, tokenize.TokenError):
            return True  # A possible override in malformed source cannot be classified.
    else:
        from scan import _tal_strip_js_comments

        code = _tal_strip_js_comments(text)
    return bool(_DUCKDB_STORAGE_OVERRIDE.search(code))


def _declared_host_home(job: dict) -> str | None:
    """Recognize a literal standard hosted runner's home for absolute cache paths."""
    label = str(job.get("runs-on") or "")
    if re.fullmatch(r"ubuntu-(?:latest|\d{2}\.\d{2})(?:-arm)?", label):
        return PurePosixPath("/", "home", "runner").as_posix()
    if re.fullmatch(r"macos-(?:latest|\d+)(?:-intel)?", label):
        return PurePosixPath("/", "Users", "runner").as_posix()
    return None


def _python_extensions(text: str) -> set[tuple[str, int]]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, RecursionError, ValueError):
        return set()
    modules = {
        name.asname or name.name
        for node in tree.body if isinstance(node, ast.Import)
        for name in node.names if name.name == "duckdb"
    }
    found = set()
    for call in ast.walk(tree):
        if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute)
                or not isinstance(call.func.value, ast.Name)
                or call.func.value.id not in modules or not call.args):
            continue
        arg = call.args[0]
        if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
            continue
        if call.func.attr in {"sql", "execute"} and (match := _INSTALL.fullmatch(arg.value.strip())):
            found.add((match[1].lower(), call.lineno))
        if call.func.attr == "install_extension" and not call.keywords:
            if match := _INSTALL.fullmatch("INSTALL " + arg.value):
                found.add((match[1].lower(), call.lineno))
    return found


def _js_assets(text: str) -> set[tuple[str, str, int]]:
    from scan import _tal_strip_js_comments

    source = _tal_strip_js_comments(text)
    assets = set()
    if match := _DUCKDB_IMPORT.search(source):
        module = re.escape(match[1])
        owners = re.findall(rf"(?m)^\s*const (\w+) = new {module}\.Database\(", source)
        for owner in owners:
            for statement in re.finditer(
                rf"""\b{re.escape(owner)}\.(?:run|exec)\(\s*['"]([^'"\n]+)['"]""", source
            ):
                if install := _INSTALL.fullmatch(statement[1].strip()):
                    line = source.count("\n", 0, statement.start()) + 1
                    assets.add((_DUCKDB_FOLDER, install[1].lower(), line))
    if _MONGO_IMPORT.search(source):
        for match in _MONGO_VERSION.finditer(source):
            assets.add((_MONGO_FOLDER, match[1], source.count("\n", 0, match.start()) + 1))
    return assets


def _cache_unproven(workflow: dict, job: dict, steps: list[dict], folder: str) -> bool:
    from scan import _cache_action_steps, _is_self_hosted, _resolved_cache_env_path

    if job.get("container") or job.get("uses") or _is_self_hosted(job):
        return True  # the test environment may already have its extension files
    home_overrides = ({"DUCKDB_EXTENSION_DIRECTORY"} if folder == _DUCKDB_FOLDER else {
        "MONGOMS_DOWNLOAD_DIR", "MONGOMS_SYSTEM_BINARY", "MONGOMS_PREFER_GLOBAL_PATH",
        "MONGOMS_RUNTIME_DOWNLOAD",
    })
    for scope in (workflow, job, *steps):
        env = scope.get("env")
        if isinstance(env, dict) and any(
            name in env for name in home_overrides | {"HOME"}
        ):
            return True
    home = _declared_host_home(job)
    target = f"{home}{folder[1:]}" if home else folder
    for step in _cache_action_steps({"steps": steps}):
        if str(step.get("uses") or "").lower().startswith("actions/cache/save@"):
            continue  # saving a cache never restores a file for this job
        with_args = step.get("with") or {}
        if not isinstance(with_args, dict) or not isinstance(with_args.get("path"), str):
            return True
        for entry in with_args["path"].splitlines():
            entry = entry.strip()
            if not entry or entry.startswith("!"):
                continue
            value = _resolved_cache_env_path(entry, workflow, job, step)
            if value is None or "$" in _CACHE_PREFIX.sub("", value):
                return True
            path = _CACHE_PREFIX.sub("~/", value)
            if path.startswith("~/"):
                path = f"{home}{path[1:]}" if home else path
            elif not path.startswith("/"):
                # The cache action resolves relative patterns in the workspace.
                # Those globs cannot establish a restore into a home folder.
                continue
            elif home is None:
                return True  # an absolute path may contain the unknown home
            path = normpath(path)
            if (path in {"/", target} or target.startswith(path + "/")
                    or path.startswith(target + "/") or fnmatchcase(target, path)):
                return True
    return False


def _job_steps(context: CollectedRuns, entry: dict, command: str) -> tuple[dict, dict, list] | None:
    from blocking_path import _matrix_base_raw
    from workflow_steps import job_leaf_steps

    workflow = context.workflows.get(entry["workflow_file"]) or {}
    jobs = workflow.get("jobs") or {}
    if not isinstance(jobs, dict):
        return None
    name = entry["job"]
    base = _matrix_base_raw(name)
    matches = [job for key, job in jobs.items() if isinstance(job, dict)
               and (job.get("name", key) == name
                    or base and job.get("name", key) == base
                    and isinstance(job.get("strategy"), dict) and "matrix" in job["strategy"])]
    if len(matches) != 1:
        return None
    job = matches[0]
    steps = list(job_leaf_steps(job))
    indexes = [i for i, step in enumerate(steps) if step.get("run") == command]
    if len(indexes) != 1:
        return None
    return workflow, job, steps[:indexes[0] + 1]


def _transfer(body: list[str], raw_lines: list[str], folder: str,
              asset: str) -> tuple[str, float | None]:
    from blocking_path import _cache_path_stamp

    name = re.escape(asset)
    if folder == _DUCKDB_FOLDER:
        failure = re.compile(rf"""\bFailed to download extension\s+["']{name}["']""", re.I)
        return ("download failure", None) if any(failure.search(line) for line in body) else ("", None)
    progress = re.compile(rf'^Downloading MongoDB "{name}": (\d+(?:\.\d+)?)%')
    marks = [(i, float(match[1])) for i, line in enumerate(body) if (match := progress.match(line))]
    if not marks:
        return "", None
    duration = None
    percentages = [pct for _, pct in marks]
    if (percentages[0] == 0 and percentages[-1] == 100
            and percentages.count(0) == percentages.count(100) == 1
            and percentages == sorted(percentages)):
        start, end = (_cache_path_stamp(raw_lines[i].partition(" ")[0])
                      for i in (marks[0][0], marks[-1][0]))
        if start is not None and end is not None and end > start:
            duration = (end - start).total_seconds()
    return "download", duration


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from blocking_path import _clean_log, _log_step_sections, _test_result_replay_share
    from collect_runs import _new_finding
    from secret_redaction import redact_secrets
    from .opt119_app_rebuild_per_test import _SAFE_PATH

    if context.root is None or context.log_dir is None or context.tree_dirty:
        return
    root = context.root.resolve()
    sources: dict[tuple[Path, bool], dict[tuple[str, str], tuple[Path, int]]] = {}
    best: dict[tuple[str, str, str, str],
               tuple[tuple[bool, bool], dict[str, Any], dict[str, Any]]] = {}
    for entry in context.pole_logs:
        name = entry.get("file")
        if not isinstance(name, str):
            continue
        raw = _read(context.log_dir, context.log_dir / name, limit=2 * 1024 * 1024)
        if not raw or (_test_result_replay_share(raw) or {}).get("replayed"):
            continue
        lines = _clean_log(raw)
        raw_lines = raw.splitlines()
        for command, first, last in _log_step_sections(lines):
            python = bool(_PYTEST.fullmatch(command))
            package_script = bool(_SCRIPT_TEST.fullmatch(command))
            if not (python or package_script or _JS_TEST.fullmatch(command)):
                continue
            cwd = _declared_cwd(context, entry, command)
            definition = _job_steps(context, entry, command)
            if cwd is None or definition is None:
                continue
            if package_script and not _JS_TEST.fullmatch(_package_script(context.root, cwd, "test")):
                continue
            key = cwd, python
            if key not in sources:
                locations: dict[tuple[str, str], tuple[Path, int]] = {}
                custom_duckdb_storage = False
                for path in _walk(cwd, (_PY_TEST_FILE if python else _JS_TEST_FILE).fullmatch):
                    text = _read(root, path)
                    if not text:
                        continue
                    custom_duckdb_storage |= _has_storage_override(text, python=python)
                    assets = (
                        {(_DUCKDB_FOLDER, extension, line)
                         for extension, line in _python_extensions(text)}
                        if python else _js_assets(text))
                    for folder, asset, line in sorted(assets):
                        locations.setdefault((folder, asset), (path, line))
                if custom_duckdb_storage:
                    locations = {asset: location for asset, location in locations.items()
                                 if asset[0] != _DUCKDB_FOLDER}
                sources[key] = locations
            for (folder, asset), (source_path, line) in sorted(sources[key].items()):
                safe_name = redact_secrets(asset)
                identity = (entry["workflow_file"], entry["job"], folder, asset)
                if safe_name != asset or _cache_unproven(*definition, folder):
                    continue
                if folder == _MONGO_FOLDER:
                    try:
                        package = json.loads(_read(context.root, cwd / "package.json") or "{}")
                    except ValueError:
                        continue
                    config = package.get("config") or {} if isinstance(package, dict) else {}
                    if not isinstance(config, dict) or "mongodbMemoryServer" in config:
                        continue
                observed, duration = _transfer(
                    lines[first + 1:last], raw_lines[first + 1:last], folder, asset)
                strength = (bool(observed), duration is not None)
                if identity in best and best[identity][0] >= strength:
                    continue
                label = ("DuckDB extension" if folder == _DUCKDB_FOLDER else "MongoDB binary")
                evidence = f"Test source requests {label} `{safe_name}`. Cache `{folder}`."
                if observed:
                    evidence += f" The test step logged a {observed} naming this file."
                    if duration is not None:
                        evidence += f" Its recorded transfer took {duration:g}s, an uncredited observation."
                        reason = "the cost of restoring the cached file has not been benchmarked"
                    elif observed == "download failure":
                        reason = "the log reports a failed download without the normal transfer time"
                    else:
                        reason = "no complete start and finish times for this download were captured"
                else:
                    reason = "no captured download or download failure for it"
                    evidence += f" Check whether it downloads during tests: {reason}."
                finding = _new_finding(
                    "OPT133", "MEDIUM", "Test code requests a first-use download",
                    entry["workflow_file"], entry["job"], evidence, _FIX,
                    "opt133--test-code-requests-a-first-use-download", 0, realization="none")
                finding.update(runner_min_unsized_reason=reason, wall_clock_unsized_reason=reason)
                location = source_path.relative_to(root).as_posix()
                safe_location = redact_secrets(location)
                if safe_location == location and _SAFE_PATH.fullmatch(safe_location):
                    finding["first_use_download_source"] = {"path": safe_location, "line": line}
                best[identity] = strength, entry, finding
    for _, entry, finding in best.values():
        observations = entry.setdefault("detector_step_observations", [])
        if "OPT133" not in observations:
            observations.append("OPT133")
        yield finding


PATTERN = Pattern(id="OPT133", kind="log", detect=detect, sizing={"model": "measured"})
