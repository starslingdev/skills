"""Report confirmed jsdom setup work on a captured test step."""

from __future__ import annotations

from collections.abc import Iterable
import json
from pathlib import Path
import re
import shlex
from typing import Any

from . import CollectedRuns, Pattern

MIN_ENVIRONMENT_S = 20.0
_MAX_SOURCE_BYTES = 256 * 1024  # report-defaults: internal
_TITLE = "Test files repeatedly create a jsdom environment"  # report-defaults: internal
_FIX = "compare-alternate-dom-test-environments"  # report-defaults: internal
_ANCHOR = "opt118--test-files-repeatedly-create-a-jsdom-environment"  # report-defaults: internal
_WITHHELD = "jsdom-environment-withheld"  # report-defaults: internal
_COMMAND = re.compile(
    r"^(?:(?:pnpm|yarn|bunx|npx)\s+(?:exec\s+)?|npm\s+exec\s+--\s+)?"
    r"(?P<tool>vitest|jest)(?:\s|$)"
)  # report-defaults: internal
_PACKAGE_SCRIPT = re.compile(
    r"(?:(?:pnpm|yarn)\s+(?:run\s+)?|npm\s+(?:run\s+)?)"
    r"([a-zA-Z0-9_.:-]+)"
)  # report-defaults: internal
_FILE = re.compile(r"^\s*[✓×]\s+(?P<file>[\w./-]+\.[cm]?[jt]sx?)\s+\(\d+ tests?\b")  # report-defaults: internal
_FILE_RESULT = re.compile(r"^\s*[✓×❯↓]\s+\S.*\(\d+ tests?\b")  # report-defaults: internal
_FILE_TOTAL = re.compile(r"^\s*Test Files\s.*\((\d+)\)\s*$")  # report-defaults: internal
_DOCBLOCK = re.compile(r"(?m)^[ \t]*(?://|/\*+|\*)\s*@vitest-environment\s+(\w[\w-]*)\b")  # report-defaults: internal


def _read(root: Path, path: Path, limit: int | None = _MAX_SOURCE_BYTES) -> str | None:
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(root.resolve()) or not resolved.is_file():
            return None
        with resolved.open("rb") as source:
            content = source.read() if limit is None else source.read(limit + 1)
        return content.decode("utf-8-sig") if limit is None or len(content) <= limit else None
    except (OSError, UnicodeError, RuntimeError):
        return None


def _literal_environment(text: str, tool: str) -> str | None:
    from scan import _tal_balanced, _tal_strip_js_comments

    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        owner = payload.get("test", {}) if tool == "vitest" else payload
        ambiguous = {"projects", "extends", "preset", "environmentMatchGlobs"}
        if not isinstance(owner, dict) or ambiguous & (payload.keys() | owner.keys()):
            return None
        key = "environment" if tool == "vitest" else "testEnvironment"
        value = owner.get(key, "node")
        return value if isinstance(value, str) else None

    source = _tal_strip_js_comments(text)
    header = re.search(r"\b(?:export\s+default|module\.exports\s*=)\s*(?:defineConfig\s*\(\s*)?", source)
    if not header:
        return None
    value = _tal_balanced(source, header.end())
    if (not value.startswith("{") or not value.endswith("}") or re.search(
            r"\.\.\.|\b(?:projects|preset|extends|environmentMatchGlobs)\b|[,{]\s*\[", value)):
        return None
    # The exported object is only the answer when nothing else in the file can change
    # it: a later `module.exports.testEnvironment = ...`, `Object.assign(module.exports,
    # ...)` or any other mention of the key outside the object withholds.
    start = source.find(value, header.end())
    outside = source[:header.start()] + source[start + len(value):]
    key = "environment" if tool == "vitest" else "testEnvironment"
    if re.search(rf"\b{key}\b|\bmodule\.exports\b|\bexports\s*\.", outside):
        return None
    if tool == "vitest":
        test = re.search(r"""(?:^|[,{])\s*["']?test["']?\s*:\s*""", value)
        if not test:
            return "node"
        value = _tal_balanced(value, test.end())
        if not value.startswith("{") or not value.endswith("}"):
            return None
    members = list(re.finditer(rf"""[{{,]\s*["']?{key}["']?\s*:\s*""", value))
    if not members:
        return "node"
    if len(members) != 1:
        return None
    match = re.match(r"""(["'])([\w-]+)\1\s*[,}]""", value[members[0].end():])
    return match[2] if match else None


def _config(root: Path, cwd: Path, tool: str, args: list[str]) -> tuple[str | None, str]:
    from scan import _VITEST_RESOLVE_EXTS

    flags = {arg.split("=", 1)[0] for arg in args}
    # Any command-line environment, project or browser selection overrides the config file.
    if flags & {
        "--project", "--projects", "--selectProjects", "--root", "--rootDir", "--workspace",
        "--environment", "--env", "--testEnvironment", "--dom",
    } or any(flag == "--browser" or flag.startswith("--browser.") for flag in flags):
        return None, ""
    explicit = []
    for index, arg in enumerate(args):
        key, sep, value = arg.partition("=")
        if key in {"--config", "-c"}:
            explicit.append(value if sep else args[index + 1] if index + 1 < len(args) else "")
    if len(explicit) > 1 or (explicit and (not explicit[0] or explicit[0].startswith("-"))):
        return None, ""
    if tool == "vitest" and any((cwd / f"{stem}{ext}").exists()
            for stem in ("vitest.workspace", "vitest.projects") for ext in _VITEST_RESOLVE_EXTS):
        return None, ""
    if explicit:
        choices = [cwd / explicit[0]]
    else:
        groups = ("vitest.config", "vite.config") if tool == "vitest" else ("jest.config",)
        choices = []
        for stem in groups:
            choices = [cwd / f"{stem}{ext}" for ext in _VITEST_RESOLVE_EXTS
                       if (cwd / f"{stem}{ext}").exists() or (cwd / f"{stem}{ext}").is_symlink()]
            if choices:
                break
    if len(choices) > 1:
        return None, ""
    if choices:
        path = choices[0]
        text = _read(root, path)
        return (_literal_environment(text, tool), path.name) if text is not None else (None, "")
    if cwd != root:
        return None, ""  # a workspace command may select an ancestor's config
    if tool == "jest" and (cwd / "package.json").exists():
        try:
            data = json.loads(_read(root, cwd / "package.json") or "")
            jest = data.get("jest", {}) if isinstance(data, dict) else None
        except ValueError:
            return None, ""
        return _literal_environment(json.dumps(jest), tool), "package.json"
    return "node", "runner default"


def _declared_cwd(context: CollectedRuns, entry: dict, command: str) -> Path | None:
    from scan import _script_working_directory
    from workflow_steps import job_leaf_steps

    root = context.root
    workflow = context.workflows.get(entry["workflow_file"]) or {}
    jobs = workflow.get("jobs") or {}
    if root is None or not isinstance(jobs, dict):
        return None
    keys = [job for job_id, job in jobs.items() if isinstance(job, dict)
            and job.get("name", job_id) == entry["job"]]
    if not keys:
        # A matrix leg is captured as `test (18, ubuntu)`; resolve it to the one matrix
        # job whose literal name (or id) is that base, or whose templated name reduces to it.
        from blocking_path import _matrix_base_raw

        base = _matrix_base_raw(str(entry["job"]))
        keys = [job for job_id, job in jobs.items() if base and isinstance(job, dict)
                and isinstance(job.get("strategy"), dict) and "matrix" in job["strategy"]
                and (str(job.get("name", job_id)) == base
                     or ("${{" in str(job.get("name", ""))
                         and _matrix_base_raw(str(job["name"])) == base))]
    if len(keys) != 1:
        return None
    steps = [step for step in job_leaf_steps(keys[0]) if str(step.get("run") or "").strip() == command]
    if len(steps) != 1:
        return None
    relative = _script_working_directory(keys[0], steps[0], workflow)
    if not isinstance(relative, str) or re.search(r"[$`;&|<>]", relative):
        return None
    cwd = (root / relative).resolve()
    return cwd if cwd.is_relative_to(root.resolve()) else None


def _package_script(root: Path, cwd: Path, name: str) -> str:
    text = _read(root, cwd / "package.json")
    if text is None:
        return ""
    try:
        package = json.loads(text)
    except ValueError:
        return ""
    scripts = package.get("scripts") if isinstance(package, dict) else None
    script = scripts.get(name) if isinstance(scripts, dict) else None
    if not isinstance(script, str) or re.search(r"[$`;&|<>\n\r]", script):
        return ""
    return script.strip()


def _confirmed(cwd: Path, root: Path, environment: str, body: list[str]) -> bool:
    results = [line for line in body if _FILE_RESULT.match(line)]
    paths = {match["file"] for line in results if (match := _FILE.match(line))}
    totals = [int(match[1]) for line in body if (match := _FILE_TOTAL.match(line))]
    # Every reported file must be one we can read: a skipped path (a space, the failed-file
    # marker) or a file count the listed lines do not cover may hold the measured work.
    if len(paths) != len(results) or (totals and totals != [len(paths)]):
        return False
    if not paths:
        return environment == "jsdom"
    for path in paths:
        text = _read(root, cwd / path)
        if text is None:
            if environment != "jsdom":
                return False
            continue
        prefix = re.match(r"(?:\s|//[^\n]*|/\*[\s\S]*?\*/)*", text)[0]
        docs = set(_DOCBLOCK.findall(prefix))
        if (docs or {environment}) != {"jsdom"}:
            return False
    return True


def _withhold(entry: dict[str, Any], reason: str) -> None:
    entry["detector_withheld_leaf"] = {
        "fix_key": _WITHHELD, "unit_label": f"DOM environment estimate withheld because {reason}.",
        "deeper": [],
    }


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from blocking_path import _clean_log, _log_step_sections, _test_result_replay_share, _vitest_duration
    from collect_runs import _new_finding

    if context.root is None or context.log_dir is None:
        return
    for entry in context.pole_logs:
        name = entry.get("file")
        raw = _read(context.log_dir, context.log_dir / name, limit=None) if isinstance(name, str) else None
        if not raw or (_test_result_replay_share(raw) or {}).get("replayed"):
            continue
        lines = _clean_log(raw)
        for command, first, last in _log_step_sections(lines):
            if re.search(r"[$`;&|<>]", command):
                continue
            cwd = None
            invocation = command
            match = _COMMAND.match(invocation)
            if match is None and (script := _PACKAGE_SCRIPT.fullmatch(command)):
                cwd = _declared_cwd(context, entry, command)
                invocation = _package_script(context.root, cwd, script[1]) if cwd else ""
                match = _COMMAND.match(invocation)
            if match is None:
                continue
            tool = match["tool"]
            body = lines[first + 1:last]
            try:
                args = shlex.split(invocation[match.end():])
            except ValueError:
                continue
            if set(args) & {"--help", "--version", "list", "bench", "related", "--listTests"}:
                continue
            if tool == "vitest":
                duration_lines = [line for line in body if line.lstrip().startswith("Duration ")]
                timing = _vitest_duration(duration_lines[0]) if len(duration_lines) == 1 else None
                if timing is None or timing["environment"] is None:
                    if duration_lines:
                        _withhold(entry, "the Vitest duration summary could not be matched to one run")
                    continue
                env_s = timing["environment"]
                if env_s < MIN_ENVIRONMENT_S or env_s <= timing["tests"]:
                    continue
            else:
                if not any(line.startswith(("PASS ", "FAIL ", "Test Suites:")) for line in body):
                    continue
                env_s = None
            cwd = cwd or _declared_cwd(context, entry, command)
            environment, config = _config(context.root, cwd, tool, args) if cwd else (None, "")
            if environment is None:
                _withhold(entry, "the test environment configuration was unreadable or computed")
                continue
            if tool == "vitest":
                if not _confirmed(cwd, context.root, environment, body):
                    continue
                evidence = (
                    f"Vitest reported {env_s:g}s of jsdom environment work versus {timing['tests']:g}s of tests. "
                    f"The reported environment phase is an uncredited {env_s:g}s ceiling; work can overlap "
                    "across workers and some setup remains under either environment."
                )
                reason = "the log times the current environment only; no paired runner-minute benchmark was measured"
            else:
                if environment != "jsdom":
                    continue
                evidence = f"The drilled Jest step selects jsdom in `{config}`. Jest does not report test-environment phase time."
                reason = "Jest does not report test-environment phase time"
            finding = _new_finding(
                "OPT118", "MEDIUM", _TITLE, entry["workflow_file"], entry["job"], evidence,
                _FIX, _ANCHOR, 0, realization="none",
            )
            finding["runner_min_unsized_reason"] = reason
            finding["wall_clock_unsized_reason"] = reason
            entry.pop("detector_withheld_leaf", None)
            entry["detector_step_observation"] = "OPT118"
            yield finding
            break


PATTERN = Pattern(
    id="OPT118",
    kind="log",
    detect=detect,
    sizing={"model": "measured"},
)
