"""Report confirmed jsdom setup work on a captured test step."""

from __future__ import annotations

from collections.abc import Iterable
import json
import os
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

# Computed-style selector matching in the TESTS phase (getComputedStyle -> jsdom
# matchesDontThrow / nwsapi). A profile sizes it; without one it is an unsized lead.
MIN_PROFILE_SHARE = 0.25
MIN_PROFILE_STYLE_S = 5.0
MIN_LEAD_TESTS_S = 30.0
MIN_LEAD_ROLE_QUERIES = 100
_MAX_PROFILE_BYTES = 64 * 1024 * 1024  # report-defaults: internal
_MAX_PROFILES = 16  # report-defaults: internal
_MAX_WALK_FILES = 50_000  # report-defaults: internal
_SKIP_DIRS = frozenset({".git", "node_modules"})  # report-defaults: internal
_STYLE_FUNCTIONS = frozenset({"getComputedStyle", "matchesDontThrow"})  # report-defaults: internal
_TEST_SOURCE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")  # report-defaults: internal
_ROLE_QUERY = re.compile(r"\b(?:get|query|find)(?:All)?ByRole\s*\(")  # report-defaults: internal
_SETUP_FILES = re.compile(r"""(?:^|[,{])\s*["']?setupFiles["']?\s*:\s*""")  # report-defaults: internal
# Names quoted into the report are repository text: only plain path characters pass.
_SAFE_NAME = r"[\w@~.][\w./@~-]{0,199}"  # report-defaults: internal
_STRING = re.compile(rf"""^(["'])({_SAFE_NAME})\1$""")  # report-defaults: internal
_STYLESHEET_IMPORT = re.compile(
    rf"""(?m)^\s*(?:import\s*|require\s*\(\s*)(["'])({_SAFE_NAME}\.(?:css|scss|sass|less))\1""")  # report-defaults: internal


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
        # An explicit `--config` keeps its path relative to the working directory, so a
        # later read of the same file finds it where the runner did.
        name = explicit[0] if explicit else path.name
        return (_literal_environment(text, tool), name) if text is not None else (None, "")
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


def _declared_cwd(context: CollectedRuns, entry: dict, command: str,
                  script: list[str] | None = None) -> Path | None:
    """The working directory of the one step whose `run` is `command`.

    A multi-line `run: |` step logs only its first line in the `Run` header; pass
    the echoed script lines as `script` to match that step by its whole body."""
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
    def _body(run: Any) -> list[str]:
        return [line.strip() for line in str(run or "").splitlines() if line.strip()]

    wanted = [line.strip() for line in script if line.strip()] if script is not None else None
    steps = [step for step in job_leaf_steps(keys[0])
             if (_body(step.get("run")) == wanted if wanted is not None
                 else str(step.get("run") or "").strip() == command)]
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
        if (not raw or (_test_result_replay_share(raw) or {}).get("replayed")
                or entry.get("detector_step_observation") == "OPT118"):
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


def _walk(top: Path, keep) -> list[Path]:
    """Files under `top` that `keep` accepts, skipping VCS and dependency trees."""
    found: list[Path] = []
    seen = 0
    for directory, subdirs, files in os.walk(top):
        subdirs[:] = sorted(d for d in subdirs if d not in _SKIP_DIRS)
        for name in sorted(files):
            seen += 1
            if seen > _MAX_WALK_FILES:
                return found
            if keep(name):
                found.append(Path(directory) / name)
    return found


def _profile_split(text: str) -> tuple[float, float, frozenset[str]] | None:
    """(computed-style seconds, sampled seconds, frame URLs) of a jsdom `.cpuprofile`.

    Time is attributed to the sample it follows (Chrome DevTools format). A sample
    counts as computed style when its node or any ancestor is jsdom's
    `getComputedStyle` / `matchesDontThrow` or a frame inside `nwsapi`. A profile
    with no jsdom frame is not a jsdom test process and is ignored, and so is any
    profile whose fields have the wrong types or whose call tree has a cycle: a
    file in the checkout must never stop or hang the audit.
    """
    try:
        profile = json.loads(text)
    except ValueError:
        return None
    if not isinstance(profile, dict):
        return None
    raw_nodes, samples, deltas = (profile.get(key) for key in ("nodes", "samples", "timeDeltas"))
    if (not isinstance(raw_nodes, list) or not raw_nodes or not isinstance(samples, list)
            or not isinstance(deltas, list) or not samples or len(samples) != len(deltas)):
        return None
    nodes: dict[int, tuple[str, str]] = {}
    parent: dict[int, int] = {}
    for node in raw_nodes:
        call = node.get("callFrame") if isinstance(node, dict) else None
        children = node.get("children", []) if isinstance(node, dict) else None
        node_id = node.get("id") if isinstance(node, dict) else None
        if (type(node_id) is not int or node_id in nodes or not isinstance(call, dict)
                or not isinstance(children, list)
                or any(type(child) is not int for child in children)):
            return None
        nodes[node_id] = (str(call.get("functionName") or ""), str(call.get("url") or ""))
        for child in children:
            if child in parent:
                return None
            parent[child] = node_id
    if not any("/jsdom/" in url for _, url in nodes.values()):
        return None
    styled: dict[int, bool] = {}

    def is_style(node_id: int) -> bool | None:
        chain: list[int] = []
        on_chain: set[int] = set()
        current: int | None = node_id
        while current in nodes and current not in styled:
            if current in on_chain:
                return None  # a cycle in the call tree
            chain.append(current)
            on_chain.add(current)
            current = parent.get(current)
        flag = styled.get(current, False) if current is not None else False
        for item in reversed(chain):
            function, url = nodes[item]
            flag = flag or (function in _STYLE_FUNCTIONS and "/jsdom/" in url) or "/nwsapi/" in url
            styled[item] = flag
        return flag

    style = total = 0.0
    for index, node_id in enumerate(samples):
        delta = deltas[index + 1] if index + 1 < len(deltas) else 0
        if (type(node_id) is not int or node_id not in nodes
                or type(delta) not in (int, float) or delta < 0):
            return None
        flag = is_style(node_id)
        if flag is None:
            return None
        if nodes[node_id][0] == "(idle)":
            continue
        total += delta / 1e6
        if flag:
            style += delta / 1e6
    if total <= 0:
        return None
    return style, total, frozenset(url for _, url in nodes.values() if url)


def _profiles(root: Path) -> list[tuple[str, float, float, frozenset[str]]]:
    """Every readable jsdom CPU profile in the checkout: (path, style s, sampled s, URLs)."""
    read = []
    for path in _walk(root, lambda name: name.endswith(".cpuprofile"))[:_MAX_PROFILES]:
        try:
            if path.is_symlink() or path.stat().st_size > _MAX_PROFILE_BYTES:
                continue
        except OSError:
            continue
        text = _read(root, path, limit=_MAX_PROFILE_BYTES)
        split = _profile_split(text) if text is not None else None
        if split is not None:
            read.append((path.relative_to(root).as_posix(), *split))
    return read


def _step_test_files(tool: str, body: list[str]) -> set[str]:
    """The test files the step's reporter lists, relative to the runner's root."""
    if tool == "vitest":
        return {match["file"] for line in body if (match := _FILE.match(line))}
    return {match[1] for line in body
            if (match := re.match(r"^(?:PASS|FAIL)\s+([\w./-]+\.[cm]?[jt]sx?)\b", line))}


def _matching_profiles(profiles, root: Path, cwd: Path, files: set[str]):
    """Profiles that ran one of this step's own test files: a frame URL ending in the
    file's repository path. A profile of another package's tests says nothing here."""
    try:
        prefix = cwd.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return []
    suffixes = tuple("/" + (f"{prefix}/{name}" if prefix != "." else name)
                     for name in (file.removeprefix("./") for file in files))
    if not suffixes:
        return []
    return [row for row in profiles if any(url.endswith(suffixes) for url in row[3])]


def _setup_stylesheets(root: Path, cwd: Path, config: str) -> tuple[str, str] | None:
    """(setup file, stylesheet) for the first global stylesheet a literal setup file imports."""
    from scan import _tal_strip_js_comments, _tal_value

    text = _read(root, cwd / config) if config not in ("", "runner default", "package.json") else None
    if text is None:
        return None
    source = _tal_strip_js_comments(text)
    found = list(_SETUP_FILES.finditer(source))
    if len(found) != 1:
        return None
    kind, value = _tal_value(source, found[0].end())
    if kind == "string":
        items = [value.strip()]
    elif kind == "array_of_strings":
        items = [part.strip() for part in value.strip()[1:-1].split(",") if part.strip()]
    else:
        return None
    names = [match[2] for item in items if (match := _STRING.match(item))]
    if not names or len(names) != len(items):
        return None
    for name in names:
        setup = _read(root, cwd / name)
        sheet = _STYLESHEET_IMPORT.search(_tal_strip_js_comments(setup or ""))
        if sheet:
            return name.removeprefix("./"), sheet[2]
    return None


def _testing_library(root: Path, cwd: Path) -> bool:
    for directory in dict.fromkeys((cwd, root)):
        try:
            package = json.loads(_read(root, directory / "package.json") or "")
        except ValueError:
            continue
        if isinstance(package, dict) and any(
                isinstance(deps, dict) and any(str(key).startswith("@testing-library/") for key in deps)
                for deps in (package.get(section) for section in
                             ("dependencies", "devDependencies", "peerDependencies"))):
            return True
    return False


def _role_queries(root: Path, cwd: Path) -> tuple[int, int]:
    """(Testing Library `*ByRole` calls, files calling them) across the test sources;
    calls inside comments do not run and are not counted."""
    from scan import _tal_strip_js_comments

    calls = files = 0
    for path in _walk(cwd, lambda name: bool(_TEST_SOURCE.search(name))):
        count = len(_ROLE_QUERY.findall(_tal_strip_js_comments(_read(root, path) or "")))
        calls += count
        files += bool(count)
    return calls, files


def _phases(line: str) -> dict[str, float] | None:
    """Every phase in Vitest's duration summary, including any printed after
    `environment` (`prepare`), which `_vitest_duration` does not return."""
    inner = re.search(r"\bDuration +\S+ \(([^()]*)\)", line)
    if inner is None:
        return None
    scale = {"ms": 0.001, "s": 1.0, "m": 60.0}
    phases: dict[str, float] = {}
    for part in inner[1].split(","):
        match = re.fullmatch(r"\s*([a-z]+) ([0-9]+(?:\.[0-9]+)?)(ms|s|m)\s*", part)
        if match is None or match[1] in phases:
            return None
        phases[match[1]] = float(match[2]) * scale[match[3]]
    return phases if "tests" in phases else None


def _environment_dominated(lines: list[str]) -> bool:
    """True when a Vitest step in the log has an environment phase large enough, and
    larger than its tests phase, for the measured environment finding to claim it."""
    from blocking_path import _vitest_duration

    for line in lines:
        if line.lstrip().startswith("Duration "):
            timing = _vitest_duration(line)
            if (timing is not None and timing["environment"] is not None
                    and timing["environment"] >= MIN_ENVIRONMENT_S
                    and timing["environment"] > timing["tests"]):
                return True
    return False


def _computed_style_finding(context: CollectedRuns, entry: dict, tool: str, cwd: Path,
                            config: str, timing: dict | None,
                            profiles: list[tuple[str, float, float, frozenset[str]]]
                            ) -> dict[str, Any] | None:
    from collect_runs import _new_finding

    root = context.root
    tests = timing["tests"] if timing else None
    measured = (f" Vitest timed {tests:g}s in the tests phase, where this work lands."
                if tests is not None else "")
    if profiles:
        style = sum(row[1] for row in profiles)
        total = sum(row[2] for row in profiles)
        share = style / total
        if share < MIN_PROFILE_SHARE or style < MIN_PROFILE_STYLE_S:
            return None
        names = ", ".join(f"`{row[0]}`" if re.fullmatch(_SAFE_NAME, row[0]) else "an unnamed profile"
                          for row in profiles)
        evidence = (
            f"CPU profiles of jsdom test processes that ran this step's test files ({names}) "
            f"attribute {style:.1f}s of {total:.1f}s sampled CPU ({share:.0%}) to computed-style "
            "selector matching (`getComputedStyle`, jsdom `matchesDontThrow`, `nwsapi`). The "
            "profiles are files in the checkout, not captured by the analyzed runs, so their "
            "age is unknown; re-profile one shard to confirm the share still holds." + measured
            + " The profiled share is an uncredited ceiling on the CPU this work could "
            "touch, not a forecast; Testing Library role and visibility queries call "
            "`getComputedStyle`, and jsdom matches stylesheet rules on every call.")
        reason = ("the profile sizes the computed-style share of profiled CPU only; no "
                  "before/after run of the fix was measured")
        severity = "MEDIUM"
    else:
        if tool != "vitest" or timing is None:
            return None
        phases = list(timing["phases"].values())
        if tests < MIN_LEAD_TESTS_S or 2 * tests < sum(phases):
            return None
        sheet = _setup_stylesheets(root, cwd, config)
        if sheet is None or not _testing_library(root, cwd):
            return None
        calls, files = _role_queries(root, cwd)
        if calls < MIN_LEAD_ROLE_QUERIES:
            return None
        evidence = (
            f"Vitest timed {tests:g}s in the tests phase of {sum(phases):g}s summed phases; "
            f"the suite calls Testing Library `*ByRole` queries {calls} times across "
            f"{files} test file{'s' if files != 1 else ''}, and the setup file "
            f"`{sheet[0]}` imports the global stylesheet `{sheet[1]}`. Each role query "
            "checks visibility through `getComputedStyle`, which jsdom answers by "
            "matching stylesheet rules. This is an unsized lead: profile one test shard "
            "(`--cpu-prof`) to confirm computed-style selector matching is the cost "
            "before changing anything.")
        reason = "no CPU profile of a test shard measured the computed-style share"
        severity = "LOW"
    finding = _new_finding("OPT118", severity, _TITLE, entry["workflow_file"], entry["job"],
                           evidence, _FIX, _ANCHOR, 0, realization="none")
    finding["runner_min_unsized_reason"] = reason
    finding["wall_clock_unsized_reason"] = reason
    return finding


def detect_computed_style(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    """Report jsdom computed-style selector matching on a drilled jsdom test step."""
    from blocking_path import _clean_log, _log_step_sections, _test_result_replay_share, _vitest_duration

    if context.root is None or context.log_dir is None:
        return
    profiles: list[tuple[str, float, float, frozenset[str]]] | None = None
    for entry in context.pole_logs:
        name = entry.get("file")
        raw = _read(context.log_dir, context.log_dir / name, limit=None) if isinstance(name, str) else None
        if not raw or (_test_result_replay_share(raw) or {}).get("replayed"):
            continue
        lines = _clean_log(raw)
        # One OPT118 finding per job: a step the log measures as environment-dominated
        # keeps that measured finding rather than yielding to a computed-style one.
        if _environment_dominated(lines):
            continue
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
            timing = None
            if tool == "vitest":
                duration_lines = [line for line in body if line.lstrip().startswith("Duration ")]
                timing = _vitest_duration(duration_lines[0]) if len(duration_lines) == 1 else None
                phases = _phases(duration_lines[0]) if timing is not None else None
                # The tests phase must dominate every reported phase, including any
                # printed after `environment`; an environment-dominated run is the
                # environment finding's.
                if (timing is None or phases is None or timing["tests"] <= 0
                        or timing["tests"] < max(phases.values())):
                    continue
                timing = {**timing, "phases": phases}
            elif not any(line.startswith(("PASS ", "FAIL ", "Test Suites:")) for line in body):
                continue
            cwd = cwd or _declared_cwd(context, entry, command)
            environment, config = _config(context.root, cwd, tool, args) if cwd else (None, "")
            if environment is None or (tool == "jest" and environment != "jsdom"):
                continue
            if tool == "vitest" and not _confirmed(cwd, context.root, environment, body):
                continue
            if profiles is None:
                profiles = _profiles(context.root)
            matched = _matching_profiles(profiles, context.root, cwd, _step_test_files(tool, body))
            finding = _computed_style_finding(context, entry, tool, cwd, config, timing, matched)
            if finding is not None:
                entry.pop("detector_withheld_leaf", None)
                entry["detector_step_observation"] = "OPT118"
                yield finding
                break


def _detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    yield from detect_computed_style(context)
    yield from detect(context)


PATTERN = Pattern(
    id="OPT118",
    kind="log",
    detect=_detect,
    sizing={"model": "measured"},
)
