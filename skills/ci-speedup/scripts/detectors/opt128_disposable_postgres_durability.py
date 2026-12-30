"""Spot unbenchmarked durability overhead on a disposable Postgres test gate."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
import re
import shlex
from typing import Any
from urllib.parse import urlsplit

from . import CollectedRuns, Pattern
from .opt116_test_schema_build import _TEST_RUN, _inline, _stamped
from .opt115_dominant_test_file import _read_capture
from runner_pricing import hosted_job

TITLE = "Disposable Postgres keeps full durability on a database test gate"  # report-defaults: internal
_FIX = "benchmark-disposable-postgres-durability"  # report-defaults: internal
_IMAGE = re.compile(
    r"(?:(?:docker\.io|index\.docker\.io)/)?(?:library/)?postgres"
    r"(?::[\w.-]+)?(?:@sha256:[a-f0-9]{64})?", re.I,
)  # report-defaults: internal
_DURABILITY = re.compile(
    r"\b(?:fsync|synchronous_commit|full_page_writes|config_file|postgresql\.conf)\b"
    r"|\bALTER\s+SYSTEM\b", re.I,
)  # report-defaults: internal
_DB_TEST_SCOPE = re.compile(r"(?<![\w])(?:postgres(?:ql)?|database|db)(?![\w])", re.I)  # report-defaults: internal
_POSTGRES_SCOPE = re.compile(r"(?<![\w])postgres(?:ql)?(?![\w])", re.I)  # report-defaults: internal
_DB_TEST_EXCLUSION = re.compile(
    r"(?:\bnot\s+|!)" + _DB_TEST_SCOPE.pattern
    + r"|(?<!\S)--(?:ignore(?:-glob)?|deselect)(?=[=\s]|$)", re.I,
)  # report-defaults: internal
_SHIPPING = re.compile(r"(?<![a-z0-9])(?:deploy|publish|release)(?![a-z0-9])", re.I)  # report-defaults: internal
_ENV_KEYS = frozenset({
    "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_HOST_AUTH_METHOD", "PGDATA",
})  # report-defaults: internal
_DB_URL_KEYS = frozenset({"DATABASE_URL", "DB_URL", "TEST_DATABASE_URL"})  # report-defaults: internal
_DB_HOST_KEYS = frozenset({"PGHOST", "PGHOSTADDR", "DB_HOST", "POSTGRES_HOST"})  # report-defaults: internal
_DB_ASSIGNMENT = re.compile(
    r"\b(?:" + "|".join(sorted(_DB_URL_KEYS | _DB_HOST_KEYS | {"PGOPTIONS"})) + r")="
)  # report-defaults: internal
_DOCKER_REMOTE_KEYS = frozenset({"DOCKER_CONTEXT", "DOCKER_HOST"})  # report-defaults: internal
_DOCKER_CONTEXT_USE = re.compile(r"\bdocker[ \t]+context[ \t]+use(?=\s|$)")  # report-defaults: internal
_HEALTH_OPTIONS = frozenset({
    "--health-cmd", "--health-interval", "--health-timeout", "--health-retries",
    "--health-start-period", "--health-start-interval",
})  # report-defaults: internal
_DOCKER_OPTIONS = _HEALTH_OPTIONS | {"--name", "--env", "-e", "--publish", "-p"}  # report-defaults: internal
_DOCKER_SWITCHES = frozenset({"--rm", "--detach", "-d"})  # report-defaults: internal
MIN_CAPTURED_DB_SHARE = 0.5

POSTGRES_DURABILITY_RAILS = (
    "Use only a disposable CI database. Never change durability on a database that holds "
    "real data or outlives the job.",
    "Keep a migration job with default durability if the repository needs to validate "
    "migrations under normal crash-safety settings.",
    "Benchmark before and after on the same commit with the same test selection and fixture "
    "data. The audit has not measured what the runner or developer would save.",
)  # report-defaults: internal


def _container_env_known(env: object) -> bool:
    return isinstance(env, dict) and all(
        key in _ENV_KEYS and not _DURABILITY.search(str(value))
        for key, value in env.items()
    )


def _options(words: list[str], valued: frozenset[str] | set[str],
             switches: frozenset[str]) -> tuple[dict[str, list[str]], list[str]] | None:
    """Read only known options before the first positional argument."""
    options: dict[str, list[str]] = {}
    index = 0
    while index < len(words) and words[index].startswith("-"):
        name, equals, value = words[index].partition("=")
        index += 1
        if name in switches and not equals:
            options[name] = []
            continue
        if name not in valued:
            return None
        if not equals:
            if index == len(words):
                return None
            value = words[index]
            index += 1
        if not value:
            return None
        options.setdefault(name, []).append(value)
    return options, words[index:]


def _service_container(services: object) -> tuple[bool, str | None]:
    if not isinstance(services, dict):
        return False, None
    candidates = [(name, spec) for name, spec in services.items() if isinstance(spec, dict)
                  and _IMAGE.fullmatch(str(spec.get("image") or ""))]
    if not candidates:
        return False, None
    if len(candidates) != 1:
        return True, None
    name, spec = candidates[0]
    if (set(spec) - {"image", "env", "ports", "options"} or not _container_env_known(spec.get("env", {}))):
        return True, None
    options = str(spec.get("options") or "")
    if _DURABILITY.search(options):
        return True, None
    try:
        parsed = _options(shlex.split(options), _HEALTH_OPTIONS, frozenset())
    except ValueError:
        return True, None
    return True, str(name) if parsed and not parsed[1] else None


def _docker_container(command: str) -> tuple[bool, str | None]:
    """Require a literal official Postgres image in a standalone workflow command."""
    if not re.match(r"^\s*docker\s+(?:container\s+)?run\b", command):
        return False, None
    try:
        words = shlex.split(re.sub(r"\\\r?\n", " ", command))
    except ValueError:
        return True, None
    index = 3 if words[1] == "container" else 2
    parsed = _options(words[index:], _DOCKER_OPTIONS, _DOCKER_SWITCHES)
    if parsed is None:
        return True, None
    options, payload = parsed
    if not payload or not _IMAGE.fullmatch(payload[0]):
        return False, None
    env = options.get("--env", []) + options.get("-e", [])
    explicit_env = {value.split("=", 1)[0]: value.split("=", 1)[1] for value in env if "=" in value}
    if (len(payload) != 1 or "--rm" not in options or not {"--detach", "-d"} & options.keys()
            or len(explicit_env) != len(env) or not _container_env_known(explicit_env)):
        return True, None
    return True, (options.get("--name") or [""])[0]


def _local_connection(doc: dict, job: dict, step: dict, aliases: set[str]) -> tuple[bool, bool]:
    """Check declared database endpoints, without copying values into findings."""
    env: dict[str, Any] = {}
    for scope in (doc, job, step):
        values = scope.get("env", {})
        if not isinstance(values, dict):
            return False, False
        env.update(values)
    endpoints = [(key, value) for key, value in env.items()
                 if key in _DB_URL_KEYS or key in _DB_HOST_KEYS]
    if "PGOPTIONS" in env:
        return False, False
    script = str(step.get("run") or "")
    shell_assignments = _DB_ASSIGNMENT.findall(script)
    if shell_assignments:
        try:
            shell = shlex.shlex(script, posix=True, punctuation_chars=True)
            shell.whitespace_split = True
            assignments = [word.split("=", 1) for word in shell if _DB_ASSIGNMENT.match(word)]
        except ValueError:
            return False, False
        # Nested shell code and expansions are not evaluated here.
        if len(assignments) != len(shell_assignments):
            return False, False
        endpoints.extend(assignments)
    for key, value in endpoints:
        if key == "PGOPTIONS" or not isinstance(value, str):
            return False, False
        if key in _DB_URL_KEYS:
            try:
                url = urlsplit(value)
                host = url.hostname if url.scheme in {"postgres", "postgresql"} else None
            except ValueError:
                return False, False
        else:
            host = value
        if not host or host.lower() not in aliases:
            return False, False
    return True, bool(endpoints)


def _captured_setup(context: CollectedRuns, workflow: str, name: str, step: str,
                    caption: str) -> tuple[float, float] | None:
    from blocking_path import _log_step_sections

    if context.log_dir is None:
        return None
    for entry in context.pole_logs:
        if entry.get("workflow_file") != workflow or entry.get("job") != name:
            continue
        file = entry.get("file")
        steps_file = entry.get("steps_file")
        if not all(isinstance(f, str) and Path(f).name == f for f in (file, steps_file)):
            continue
        if any((context.log_dir / f).is_symlink() for f in (file, steps_file)):
            continue
        clean, steps = _read_capture(context.log_dir, entry)
        matches = [item for item in steps if item["name"] == step]
        groups = [(start, end) for observed, start, end in _log_step_sections(clean)
                  if "Run " + " ".join(observed.split()) == caption]
        if len(matches) != 1 or len(groups) != 1:
            continue
        captured = matches[0].get("dur_s")
        if not isinstance(captured, (int, float)) or captured <= 0:
            continue
        try:
            _, rows = _stamped((context.log_dir / file).read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            continue
        first, last = groups[0]
        fact, _ = _inline(rows[first:last])
        if fact and captured * MIN_CAPTURED_DB_SHARE <= fact["seconds"] <= captured:
            return round(fact["seconds"], 1), round(captured, 1)
    return None


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from collect_runs import (
        _catalog_anchor, _new_finding, _opt79_yaml_step_command, _opt79_yaml_step_display,
        _opt83_match_yaml_job, _run_config_era,
    )

    if context.tree_dirty:
        return
    for pole in context.poles:
        workflow, name = pole.get("workflow_file"), pole.get("job")
        if not workflow or not name or pole.get("required_reachable") is not True:
            continue
        doc = context.workflows.get(workflow) or {}
        jobs = doc.get("jobs")
        match = _opt83_match_yaml_job(jobs, name) if isinstance(jobs, dict) else None
        if match is None:
            continue
        key, job = match
        if job.get("environment") or _SHIPPING.search(f"{Path(workflow).stem} {key} {name}"):
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        dominant = pole.get("dominant_step")
        picks = [step for step in steps if _opt79_yaml_step_display(step) == dominant]
        seconds = pole.get("dominant_p50_s")
        if not dominant or len(picks) != 1 or not isinstance(seconds, (int, float)) or seconds <= 0:
            continue
        selected = picks[0]
        command = str(selected.get("run") or "")
        caption = _opt79_yaml_step_command(selected)
        if not _TEST_RUN.search(command) or any(
                _DURABILITY.search(str(step.get("run") or "") + str(step.get("env") or ""))
                for step in steps if isinstance(step, dict)):
            continue
        if _DURABILITY.search(str(doc.get("env") or "") + str(job.get("env") or "")):
            continue
        samples = [sample for run in context.jobs.get(workflow, ()) for sample in run
                   if sample.get("name") == name]
        boundary, content_era = context.config_eras.get(workflow) or (None, None)
        by_head = dict(content_era or {})
        # The current file proves which database the job starts only for runs of that file.
        if boundary and (not samples or any(_run_config_era(
                {"head_sha": sample.get("_run_head_sha"),
                 "created_at": sample.get("_run_created_at")}, boundary, by_head) != "post"
                for sample in samples)):
            continue

        service_seen, service = _service_container(job.get("services"))
        earlier = steps[:steps.index(selected)]
        docker = []
        for step in earlier:
            if not isinstance(step, dict):
                continue
            seen, alias = _docker_container(str(step.get("run") or ""))
            if seen:
                remote = any(
                    isinstance(scope.get("env"), dict) and _DOCKER_REMOTE_KEYS.intersection(scope["env"])
                    for scope in (doc, job, step)
                )
                docker.append(None if step.get("if") or remote else alias)
        if service_seen and service is not None and not docker:
            source, alias = "GitHub Actions service", service
        elif not service_seen and len(docker) == 1 and docker[0] is not None:
            # Docker --rm removes the container on exit, not when a job finishes.
            # Only a proven GitHub-hosted VM gives this detached container a
            # lifetime bounded by the CI job without requiring a cleanup step.
            if not samples or not all(hosted_job(sample) for sample in samples):
                continue
            if any(_DOCKER_CONTEXT_USE.search(str(step.get("run") or ""))
                   for step in earlier if isinstance(step, dict)):
                continue  # the selected daemon's lifetime is unknown
            source, alias = "job-local Docker container", docker[0]
        else:
            continue

        valid, local = _local_connection(
            doc, job, selected, {"localhost", "127.0.0.1", "::1", alias.lower()})
        if not valid:
            continue
        hint = f"{dominant} {command}"
        if (not _DB_TEST_EXCLUSION.search(hint)
                and _DB_TEST_SCOPE.search(hint) and (local or _POSTGRES_SCOPE.search(hint))):
            measured = f"The required job's dominant database test step has a median of {seconds:g}s."
        elif local and caption and (setup := _captured_setup(context, workflow, name, dominant, caption)):
            measured = f"The captured test step spent {setup[0]:g}s of {setup[1]:g}s in database setup."
        else:
            continue
        evidence = (f"The workflow uses disposable Postgres in a {source} with no declared "
                    f"durability changes. {measured}")
        finding = _new_finding(
            "OPT128", "MEDIUM", TITLE, workflow, name, evidence, _FIX,
            _catalog_anchor("OPT128", TITLE), 0, realization="none",
        )
        reason = "the effect of changing durability was not benchmarked"
        finding.update(
            sizing_basis="uncredited", runner_min_unsized_reason=reason,
            wall_clock_unsized_reason=reason, disposable_postgres={"source": source},
        )
        yield finding


PATTERN = Pattern("OPT128", "measured", detect)
