"""The source-resolution lead for OPT13, grounded in a completed test run."""

from __future__ import annotations

from collections.abc import Iterable
import json
from pathlib import Path, PurePosixPath
import re
import shlex
from typing import Any

from . import CollectedRuns
from .opt118_dom_environment import _declared_cwd, _read
from .opt13_repeated_builds import _ancestors, _command

WORKSPACE_SOURCE_STRATEGY = "test-workspace-source"
WORKSPACE_SOURCE_RAILS = (
    "Map only workspace export entries to their matching source through the test runner "
    "resolver or an explicit export condition, so the tests still exercise the public API.",
    "Give child processes and worker threads the same resolution explicitly, or keep their "
    "suites on the built path.",
    "Keep a required built-output job that builds once for bundle, CLI, declaration and "
    "CommonJS checks, and make the required verdict wait for that job.",
    "Compare the collected test list before and after and show that each test runs in "
    "at least one of the two jobs. Measure source transforms before claiming a saving.",
)

_IMPORT = re.compile(
    r"""(?m)(?:^[ \t]*(?:(?:import|export)\b[\s\w{},*$]{1,1024}?\bfrom[ \t]+|import[ \t]+)"""
    r"""|\b(?:import|require)[ \t]*\([ \t]*)['"]([^'"\n]+)['"]"""
)  # report-defaults: internal
_PACKAGE = re.compile(r"(?:@[a-z0-9_.-]+/)?[a-z0-9_.-]+")  # report-defaults: internal
_SOURCE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")  # report-defaults: internal
_DIST = {"dist", "build", "lib"}  # report-defaults: internal
# An observed test suite named for a compiled deliverable stays on the built path.
_BUILT_SUITE = re.compile(r"(?i)(^|[/_.-])(?:dist|build|bundle|cli|dts|cjs|packaged)(?:$|[/_.-])")  # report-defaults: internal
_CAN_SOURCE = {"vitest", "jest", "bun", "tsx"}  # report-defaults: internal
_SOURCE_FILES_LIMIT = 120  # report-defaults: internal
_MATRIX_SHARD = re.compile(
    r"(?<=--shard=)\$\{\{\s*matrix\.[\w-]+\s*\}\}(?=/[1-9]\d*(?:\s|$))"
)  # report-defaults: internal


def _package_json(root: Path, path: Path) -> dict:
    try:
        value = json.loads(_read(root, path) or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _workspace_packages(root: Path) -> dict[str, tuple[Path, dict]]:
    from scan import _tal_parse_obj_text

    yaml_path = root / "pnpm-workspace.yaml"
    if yaml_path.exists():
        yaml_text = _read(root, yaml_path)
        config = _tal_parse_obj_text(yaml_text) if yaml_text else None
        patterns = config.get("packages") if isinstance(config, dict) else None
    else:
        patterns = _package_json(root, root / "package.json").get("workspaces")
        if isinstance(patterns, dict):
            patterns = patterns.get("packages")
    if not isinstance(patterns, list) or not all(isinstance(glob, str) for glob in patterns):
        return {}

    def matching(glob: str) -> set[Path]:
        relative = PurePosixPath(glob)
        if (not relative.parts or relative.is_absolute() or ".." in relative.parts
                or re.search(r"[{}\\]", glob)):
            raise ValueError("unreadable workspace pattern")
        return {package for package in root.glob(f"{glob}/package.json")
                if package.resolve().is_relative_to(root)
                and "node_modules" not in package.relative_to(root).parts}

    directories: set[Path] = set()
    excluded: set[Path] = set()
    try:
        for glob in patterns:
            (excluded if glob.startswith("!") else directories).update(matching(glob.lstrip("!")))
    except (OSError, ValueError, RuntimeError):
        return {}
    packages = {}
    ambiguous = set()
    for path in sorted(directories - excluded):
        manifest = _package_json(root, path)
        name = manifest.get("name")
        if isinstance(name, str) and _PACKAGE.fullmatch(name):
            if name in packages:
                ambiguous.add(name)
            packages[name] = (path.parent, manifest)
    return {name: value for name, value in packages.items() if name not in ambiguous}


def _entry(manifest: dict, subpath: str) -> str | None:
    exports = manifest.get("exports")
    if exports is None:
        output = manifest.get("main") if subpath == "." else None
    elif isinstance(exports, dict) and any(key.startswith(".") for key in exports):
        output = exports.get(subpath)
    else:
        output = exports if subpath == "." else None
    if isinstance(output, dict):
        if set(output) - {"default", "import", "require", "types"}:
            return None
        runtime = [output[key] for key in ("default", "import", "require") if key in output]
        if not runtime or not all(value == runtime[0] for value in runtime):
            return None
        output = runtime[0]
    return output if isinstance(output, str) else None


def _source_for(root: Path, directory: Path, entry: str) -> Path | None:
    path = PurePosixPath(entry)
    if (path.is_absolute() or ".." in path.parts or len(path.parts) < 2
            or path.parts[0] not in _DIST or path.suffix not in {".js", ".mjs", ".cjs"}):
        return None
    stem = directory / "src" / Path(*path.parts[1:]).with_suffix("")
    matches = [candidate for suffix in _SOURCE_SUFFIXES
               if (candidate := Path(str(stem) + suffix)).is_file()
               and candidate.resolve().is_relative_to(root)]
    return matches[0] if len(matches) == 1 else None


def _runner(command: str) -> tuple[str, list[str]] | None:
    if re.search(r"[;&|<>\x60$\n\r]", command):
        return None
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    if args[:2] == ["pnpm", "exec"]:
        args = args[2:]
    elif args[:1] in (["pnpm"], ["npx"], ["bunx"], ["yarn"]):
        args = args[1:]
    if not args or args[0] not in _CAN_SOURCE:
        return None
    runner, *rest = args
    if runner == "vitest" and rest[:1] == ["run"]:
        rest = rest[1:]
    if runner == "bun":
        if rest[:1] != ["test"]:
            return None
        rest = rest[1:]
    if runner == "tsx":
        if len(rest) != 2 or rest[0] != "--test":
            return None
        return runner, rest[1:]
    flags = {token for token in rest if token.startswith("-")}
    if any(not re.fullmatch(r"--shard=[1-9]\d*/[1-9]\d*|--runInBand|--run", flag)
           for flag in flags):
        return None
    return runner, rest


def _declared_command(spec: dict, logged: str) -> str | None:
    matches = []
    for step in spec.get("steps") or []:
        if (not isinstance(step, dict) or not isinstance(step.get("run"), str)
                or step.get("continue-on-error") not in (None, False)):
            continue
        run = step["run"].strip()
        if run == logged:
            matches.append(run)
        elif (shard := _MATRIX_SHARD.search(run)) and re.fullmatch(
                re.escape(run[:shard.start()]) + r"[1-9][0-9]*" + re.escape(run[shard.end():]),
                logged):
            matches.append(run)
    return matches[0] if len(matches) == 1 else None


def _tsx_resolution_is_default(root: Path, cwd: Path) -> bool:
    from scan import _tal_parse_obj_text

    for directory in (cwd, *cwd.parents):
        if not directory.is_relative_to(root):
            break
        path = directory / "tsconfig.json"
        if not path.exists() and not path.is_symlink():
            continue
        text = _read(root, path)
        config = _tal_parse_obj_text(text) if text else None
        if not isinstance(config, dict) or "extends" in config:
            return False
        options = config.get("compilerOptions", {})
        if not isinstance(options, dict) or "baseUrl" in options:
            return False
        paths = options.get("paths", {})
        return isinstance(paths, dict) and not paths
    return True


def _runner_is_source_capable(root: Path, cwd: Path, runner: str) -> bool:
    if runner == "tsx":
        return _tsx_resolution_is_default(root, cwd)
    texts = []
    for directory in {root, cwd}:
        for config in ("vitest.config", "vite.config", "jest.config", "bunfig"):
            for suffix in (*_SOURCE_SUFFIXES, ".json", ".toml"):
                path = directory / (config + suffix)
                if path.exists():
                    text = _read(root, path)
                    if text is None:
                        return False
                    texts.append(text)
        jest = _package_json(root, directory / "package.json").get("jest")
        if isinstance(jest, dict):
            texts.append(json.dumps(jest))
    from scan import _tal_strip_js_comments

    for text in texts:
        config = _tal_strip_js_comments(text)
        if (re.search(r"\b(?:alias|conditions|moduleNameMapper|resolver|projects|preload)\b", config)
                or any(reference not in {"vite", "vitest/config"} for reference in _imports(config))):
            return False  # an imported or re-exported config can supply its own resolution
    return (runner != "jest"
            or any(re.search(r"\b(?:transform|preset)\b[^\n]*(?:ts-jest|swc/jest|esbuild-jest)",
                             text) for text in texts))


def _test_files(runner: str, options: list[str], lines: list[str]) -> set[str]:
    from .opt115_dominant_test_file import _JEST_ROW, _VITEST_ROW

    if runner == "tsx":
        return set(options) if any(line.strip() == "# fail 0" for line in lines) else set()
    if runner == "bun":
        if not any(line.strip() == "0 fail" for line in lines):
            return set()
        return {match[1] for line in lines if (match := re.fullmatch(
            r"(?:##\[group\])?(\S+\.[cm]?[jt]sx?):", line.strip()))}
    expression = _VITEST_ROW if runner == "vitest" else _JEST_ROW
    paths = set()
    for line in lines:
        match = expression.match(line)
        if not match:
            continue
        if runner == "vitest":
            if match["mark"] == "↓":
                continue
            if match["mark"] not in {"✓", "✔", "√"}:
                return set()
            value = match["file"]
        else:
            if not line.lstrip().startswith("PASS "):
                return set()
            value = match["rest"]
        paths.add(value.split(" (", 1)[0].strip())
    return paths


def _imports(text: str) -> Iterable[str]:
    from collect_runs import _OPT13_SOURCE_LITERAL_RE

    literals = iter(_OPT13_SOURCE_LITERAL_RE.finditer(text))
    literal = next(literals, None)
    for match in _IMPORT.finditer(text):
        while literal is not None and literal.end() <= match.start():
            literal = next(literals, None)
        if literal is None or match.start() < literal.start():
            yield match[1]


def _declares_external_package(root: Path, importer: Path, name: str, workspace: Path) -> bool:
    """An explicit non-workspace binding takes priority over an equal package name."""
    for directory in importer.parents:
        manifest = _package_json(root, directory / "package.json")
        bindings = [values[name] for section in (
            "dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
            if isinstance(values := manifest.get(section), dict) and name in values]
        if bindings:
            for value in bindings:
                if not isinstance(value, str):
                    return True
                scheme, _, location = value.partition(":")
                if scheme in {"file", "link"} and (directory / location).resolve() != workspace.resolve():
                    return True
                if scheme in {"npm", "http", "https", "git", "github", "gitlab", "bitbucket"}:
                    return True
                if value.startswith("git+"):
                    return True
            return False
        if directory == root:
            break
    return False


def _source_packages(
    root: Path, cwd: Path, files: set[str], packages: dict[str, tuple[Path, dict]],
) -> list[dict[str, str]]:
    from collect_runs import (_OPT13_SOURCE_OUTPUT_RE, _opt13_call_loads_compiled_output,
                              _opt13_source_names_output)
    from scan import _tal_strip_js_comments

    proof: dict[str, dict[str, str]] = {}
    pending = [(cwd / file).resolve() for file in sorted(files)]
    checked: set[Path] = set()
    # Inspect local test helpers too: a public workspace import does not establish
    # source-only behavior if another module loads or launches built output.
    while pending:
        test = pending.pop()
        if test in checked:
            continue
        if (len(checked) >= _SOURCE_FILES_LIMIT or not test.is_relative_to(root)
                or _BUILT_SUITE.search(test.relative_to(root).as_posix())):
            return []
        checked.add(test)
        source = _read(root, test)
        if not source:
            return []
        text = _tal_strip_js_comments(source)
        if (_OPT13_SOURCE_OUTPUT_RE.search(text) or _opt13_call_loads_compiled_output(text)
                or _opt13_source_names_output(text)):
            return []
        for import_path in _imports(text):
            if import_path.startswith(("./", "../")):
                helper = test.parent / import_path
                suffix = helper.suffix
                if not suffix or suffix in _SOURCE_SUFFIXES:
                    candidates = [helper, *(helper.with_suffix(ext) for ext in _SOURCE_SUFFIXES)]
                    if not suffix:
                        candidates.extend(helper / f"index{ext}" for ext in _SOURCE_SUFFIXES)
                    matches = {path.resolve() for path in candidates if path.is_file()}
                    if len(matches) != 1:
                        return []
                    pending.extend(matches)
                continue
            parts = import_path.split("/")
            offset = 2 if import_path.startswith("@") else 1
            name = "/".join(parts[:offset])
            if name not in packages:
                continue
            directory, manifest = packages[name]
            if _declares_external_package(root, test, name, directory):
                return []
            subpath = "./" + "/".join(parts[offset:]) if len(parts) > offset else "."
            if not (entry := _entry(manifest, subpath)):
                return []
            source_path = _source_for(root, directory, entry)
            if source_path is None:
                return []
            pending.append(source_path.resolve())
            proof.setdefault(import_path, {
                "package": name, "test": test.relative_to(root).as_posix(),
                "source": source_path.relative_to(root).as_posix(),
            })
    return [proof[key] for key in sorted(proof)]


def _has_build_task(root: Path, package: tuple[Path, dict], runner: str) -> bool:
    directory, manifest = package
    scripts = manifest.get("scripts")
    build = scripts.get("build") if isinstance(scripts, dict) else None
    if isinstance(build, str) and build.strip():
        return True
    if runner == "nx":
        for project in (manifest.get("nx"), _package_json(root, directory / "project.json")):
            targets = project.get("targets") if isinstance(project, dict) else None
            if isinstance(targets, dict) and isinstance(targets.get("build"), dict):
                return True
    return False


def _build_before(root: Path, workflow: dict, nodes: dict, run: list[dict], test_job: dict,
                  test_node: str, test_command: str, logged_before: set[str],
                  packages: list[tuple[Path, dict]], *,
                  current_workflow: bool) -> tuple[str, str, float] | None:
    from collect_runs import _parse_dt, _step_span
    from scan import _script_working_directory

    test_start = _parse_dt(test_job.get("started_at"))
    if test_start is None:
        return None
    jobs = workflow["jobs"]
    upstream = sorted(_ancestors(test_node, nodes)) if current_workflow else []
    for key in [test_node, *upstream]:
        job = jobs.get(key)
        if not isinstance(job, dict) or job.get("continue-on-error") not in (None, False):
            continue
        name = str(job.get("name") or key)
        candidates = ([test_job] if key == test_node else
                      [item for item in run if item.get("name") == name
                       and item.get("conclusion") == "success"])
        if len(candidates) != 1:
            continue
        candidate = candidates[0]
        if key != test_node:
            finished = _parse_dt(candidate.get("completed_at"))
            if finished is None or finished > test_start:
                continue
        for step in job.get("steps") or []:
            if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                continue
            script = step["run"].strip()
            if key == test_node and script == test_command:
                break
            if key == test_node and script not in logged_before:
                continue
            match = _command(script)
            if (not match or match[0] not in {("turbo", "build"), ("pnpm", "-r", "build"),
                                               ("nx", "run-many")}
                    or step.get("continue-on-error") not in (None, False)
                    or PurePosixPath(_script_working_directory(job, step, workflow)).parts
                    or not all(_has_build_task(root, package, match[0][0]) for package in packages)):
                continue
            label = str(step.get("name") or f"Run {script}")
            measurements = [timed for timed in candidate.get("steps") or []
                            if timed.get("name") == label and
                            timed.get("conclusion") == "success"]
            if len(measurements) == 1 and (span := _step_span(measurements[0], candidate)):
                seconds = (span[1] - span[0]).total_seconds()
                if seconds > 0:
                    return name, label, seconds
    return None


def detect_workspace_source(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from blocking_path import (_clean_log, _log_step_sections, _matrix_base_raw,
                               _test_result_replay_share)
    from collect_runs import _new_finding, _run_config_era
    from .opt115_dominant_test_file import _BUN_FILE_GROUP

    if context.root is None or context.log_dir is None:
        return
    gates = {(pole.get("workflow_file"), pole.get("job")) for pole in context.poles
             if pole.get("required_reachable") is True and not pole.get("non_pr_step_drill")}
    root = context.root.resolve()
    packages = None
    for entry in context.pole_logs:
        workflow, job = entry.get("workflow_file"), entry.get("job")
        if (workflow, job) not in gates:
            continue
        declarations = context.workflows.get(workflow) or {}
        nodes = context.graph.get(workflow) or {}
        keys = [key for key, node in nodes.items() if node.get("name") == job]
        if not keys and (base := _matrix_base_raw(job)):
            keys = [key for key, node in nodes.items() if node.get("name") == base]
        if len(keys) != 1 or not isinstance(declarations.get("jobs"), dict):
            continue
        run = next((row for row in context.jobs.get(workflow, ())
                    if any(item.get("id") == entry["job_id"] for item in row)), ())
        test_job = next((item for item in run if item.get("id") == entry["job_id"]
                         and item.get("conclusion") == "success"), None)
        if test_job is None or not isinstance(entry.get("file"), str):
            continue
        boundary, by_head = context.config_eras.get(workflow) or (None, None)
        current_workflow = bool(boundary and _run_config_era({
            "head_sha": test_job.get("_run_head_sha"),
            "created_at": test_job.get("_run_created_at"),
        }, boundary, dict(by_head or {})) == "post")
        raw = _read(context.log_dir, context.log_dir / entry["file"], limit=2 * 1024 * 1024)
        if not raw or (_test_result_replay_share(raw) or {}).get("replayed"):
            continue
        lines = _clean_log(raw)
        sections = _log_step_sections(lines)
        for index, (command, first, stop) in enumerate(sections):
            if not (parsed := _runner(command)):
                continue
            runner, options = parsed
            spec = declarations["jobs"].get(keys[0])
            if not isinstance(spec, dict) or spec.get("continue-on-error") not in (None, False):
                continue
            declared = _declared_command(spec, command)
            cwd = _declared_cwd(context, entry, declared) if declared else None
            if cwd is None or not _runner_is_source_capable(root, cwd, runner):
                continue
            if runner == "bun":
                while stop < len(lines) and _BUN_FILE_GROUP.fullmatch(lines[stop]):
                    stop += 1
                    while stop < len(lines) and not lines[stop].startswith("##[group]"):
                        stop += 1
            body = lines[first + 1:stop]
            if "##[endgroup]" not in body:
                continue
            if packages is None:
                packages = _workspace_packages(root)
            files = _test_files(runner, options, body[body.index("##[endgroup]") + 1:])
            proof = _source_packages(root, cwd, files, packages)
            if not proof:
                continue
            package_ids = sorted({row["package"] for row in proof})
            build = _build_before(root, declarations, nodes, run, test_job, keys[0], declared,
                                  {header for header, *_ in sections[:index]},
                                  [packages[name] for name in package_ids],
                                  current_workflow=current_workflow)
            if build is None:
                continue
            producer, build_step, seconds = build
            package_names = ", ".join(f"`{name}`" for name in package_ids)
            reason = "the same tests have not been timed with source resolution and a built-output job"
            evidence = (f"Tests import {package_names} through compiled workspace entries with "
                        f"matching source entries. The build before the tests took {seconds:g}s "
                        "in this run. This is elapsed build time before source-transform cost.")
            finding = _new_finding("OPT13", "MEDIUM", "Tests resolve workspace imports through compiled output",
                                   workflow, job, evidence, WORKSPACE_SOURCE_STRATEGY,
                                   "opt13--build-step-in-jobs-that-dont-need-it", 0,
                                   realization="none")
            fact = {"build_job": producer, "build_step": build_step, "build_s": seconds,
                    "runner": runner, "packages": proof, "job_id": entry["job_id"]}
            entry["opt13_workspace_source"] = fact
            finding.update(opt13_workspace_source=fact, sizing_basis="measured",
                           runner_min_unsized_reason=reason, wall_clock_unsized_reason=reason)
            yield finding
            break
