"""Measure database setup in a dedicated step or in ordinary Django logs."""

from __future__ import annotations

from collections.abc import Iterable
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from . import CollectedRuns, Pattern

_TITLE = "The Test Database Is Rebuilt From an Empty Schema on Every Run"  # report-defaults: internal
_ANCHOR = "opt116--the-test-database-is-rebuilt-from-an-empty-schema-on-every-run"  # report-defaults: internal
_CREATE = re.compile(
    r"""^Creating test database for alias ['"][\w.-]+['"](?:\s+\(['"](?P<db>[\w.-]+)['"]\))?\.{3}$"""
)  # report-defaults: internal
_APPLY = re.compile(
    r"(?:^Applying [\w.-]+\s*\.{3}\s+OK$|"
    r"^INFO\s+\[alembic\.runtime\.migration\]\s+Running upgrade\s|"
    r"^==\s+[\w]+.+: migrated \([\d.]+s\)\s+=+$)"
)  # report-defaults: internal
_WORKER = re.compile(r"_gw[0-9]+$")  # report-defaults: internal
_SUITE_END = re.compile(
    r"^(?:Ran \d+ tests? in [\d.]+s|Destroying test database for alias\b)")  # report-defaults: internal
_PM_SCRIPT = re.compile(r"^(?:npm|pnpm|yarn|bun) run (\S+)$")  # report-defaults: internal
_RUNNER_TASK = re.compile(r"(?:lerna|turbo|nx) run (\S+) \((.+)\)")  # report-defaults: internal
_NX_TARGET = re.compile(r"nx run ([@\w./-]+:[\w.-]+)")  # report-defaults: internal
_DB_HINT = re.compile(r"(?:\bmigrat(?:e|ion)|\b(?:test[-_ ]?db|schema|database)\b)", re.I)  # report-defaults: internal
_DDL = re.compile(
    r"(?:\s*CREATE\s+TABLE\s+[a-z_][a-z0-9_]*\s*\(\s*[a-z_][a-z0-9_]*"
    r"\s+(?:INTEGER|BIGINT|TEXT|BOOLEAN)"
    r"(?:\s*,\s*[a-z_][a-z0-9_]*\s+(?:INTEGER|BIGINT|TEXT|BOOLEAN))*\s*\)\s*;)+\s*",
    re.I,
)  # report-defaults: internal
# A later step that runs a test suite: the migrated database is a test fixture,
# not the job's deliverable (a migration-validation or deploy job stays quiet).
_TEST_RUN = re.compile(
    r"(?:^|[\s;&|/(])(?:pytest|py\.test|tox|nox|rspec|jest|vitest|mocha|phpunit|"
    r"(?:go|cargo|mix|dotnet|make) test|manage\.py test|(?:rails|rake) (?:test|spec)|"
    r"(?:npm|pnpm|yarn|bun)(?: run)? test)(?![\w-])",
    re.M,
)  # report-defaults: internal
# A database service container is created empty for each job, so migrating it
# replays the history from an empty schema.
_DB_IMAGE = re.compile(
    r"^(?:[\w.-]+/)*(?:postgres|postgis|mysql|mariadb|percona|mongo|mssql|sqlserver|"
    r"cockroach|timescaledb)[\w.-]*(?::[\w.-]+)?$",
    re.I,
)  # report-defaults: internal
# A guarded leaf needs a setup step long enough to matter (OPT84's absolute floor).
_GUARD_MIN_S = 20.0
_RECIPE = (
    "First, load the framework schema or squash settled migrations. Then consider "
    "database reuse on persistent runners with a schema-sensitive key. For parallel "
    "workers, build once and clone per worker from a template. Keep per-test isolation "
    "unchanged. A migration or schema change must still apply migrations to the "
    "saved state or run the full build from empty. Keep a full from-empty migration "
    "run on the default branch."
)  # report-defaults: internal


def _stamped(text: str):
    from blocking_path import _cache_path_stamp, _clean_log

    raw_lines = text.splitlines()
    clean = _clean_log(text)
    return clean, [(line, clean_line.strip(), _cache_path_stamp(line.split(" ", 1)[0]))
                   for line, clean_line in zip(raw_lines, clean)]


def _inline(rows: list) -> tuple[dict[str, Any] | None, str]:
    """Each test database build in the step, measured on its own.

    A build runs from a creation line to its last migration. A suite's end
    (`Ran N tests`, `Destroying test database`) or a second creation of a
    database already built opens a new build, so test time between two suites
    is never counted as setup."""
    builds: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    ended = False
    for index, row in enumerate(rows):
        if match := _CREATE.fullmatch(row[1]):
            key = match.group("db") or row[1]
            if current is None or ended or key in current["keys"]:
                current = {"start": row, "keys": set(), "creates": [], "applies": []}
                builds.append(current)
                ended = False
            current["keys"].add(key)
            current["creates"].append(row)
            current["last_create"] = index
        elif current is not None and _SUITE_END.match(row[1]):
            ended = True
        elif current is not None and not ended and _APPLY.search(row[1]):
            current["applies"].append(row)
            current["last_apply"] = index
    if not builds:
        return None, ""
    for build in builds:
        if not build["applies"] or build["last_apply"] <= build["last_create"]:
            return None, "the log did not show the last migration completing"
    if any(row[2] is None for build in builds
           for row in [*build["creates"], *build["applies"]]):
        return None, "the database setup boundaries lack log timestamps"
    spans = [(build["applies"][-1][2] - build["start"][2]).total_seconds() for build in builds]
    if any(span <= 0 for span in spans):
        return None, "the database setup timestamps do not give a forward interval"
    workers = {key for build in builds for key in build["keys"] if _WORKER.search(key)}
    return {
        "seconds": sum(spans), "start_line": builds[0]["start"][0],
        "end_line": builds[-1]["applies"][-1][0],
        "migrations": sum(len(build["applies"]) for build in builds),
        "worker_databases": len(workers) if len(workers) > 1 else 0,
        "builds": len(builds), "source": "inline",
    }, ""


def _guard(text: str) -> dict[str, Any] | None:
    from blocking_path import _log_step_sections

    if not _DB_HINT.search(text) and "Creating test database" not in text:
        return None
    clean, rows = _stamped(text)
    for command, first, last in _log_step_sections(clean):
        # The step ends where the next step's log group opens. Without that
        # boundary the duration is unknown, and the explanation stays.
        start = rows[first][2]
        end = next((row[2] for row in rows[last:]
                    if row[1].startswith(("##[group]Run ", "##[group]Post "))), None)
        if start is not None and end is not None and (
                end - start).total_seconds() < _GUARD_MIN_S:
            continue  # a short step: nothing worth withholding
        _fact, reason = _inline(rows[first:last])
        if not reason and _DB_HINT.search(command) and command.startswith(
                ("./", "bash ", "sh ")):
            reason = "the schema-build script could not be followed"
        if not reason:
            continue
        return {
            "fix_key": "test-schema-build-withheld",
            "unit_label": f"Schema-build estimate withheld in Run {command}: {reason}",
            "guarded_step": f"Run {command}",
            "guarded_reason": f"Schema-build estimate withheld because {reason}.",
            "deeper": [],
        }
    return None


def _from_empty(tokens: list[str]) -> bool:
    """A schema command that itself creates or resets the database it builds."""
    tool, *args = tokens
    tool = tool.rsplit("/", 1)[-1]
    if tool in {"rails", "rake"}:
        return bool({"db:create", "db:setup", "db:reset", "db:schema:load"} & set(args))
    return tool == "prisma" and args[:2] == ["migrate", "reset"]


def _unwrapped(tokens: list[str]) -> list[str]:
    """The command under `bundle exec`, `npx` and similar wrappers, as `_schema_command` reads it."""
    from collect_runs import _opt84_wrapped

    while tokens and (wrapped := _opt84_wrapped(tokens)) is not None:
        if wrapped[0] != "expand" or len(wrapped[1]) >= len(tokens):
            return []
        tokens = wrapped[1]
    return tokens


def _schema_command(tokens: list[str]) -> tuple[bool, str | None]:
    from collect_runs import _opt84_wrapped

    if not tokens:
        return False, None
    tool, *args = tokens
    tool = tool.rsplit("/", 1)[-1]
    if any(arg in {"--plan", "--check", "--fake", "--fake-initial", "--dry-run", "--help"}
           for arg in args):
        return False, None
    python = re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", tool)
    if python and args[:2] == ["manage.py", "migrate"]:
        return True, None
    if tool == "manage.py" and args[:1] == ["migrate"]:
        return True, None
    if (wrapped := _opt84_wrapped(tokens)) is not None:
        if wrapped[0] == "expand" and len(wrapped[1]) < len(tokens):
            return _schema_command(wrapped[1])
        return False, None
    if tool == "psql" and "-f" in args:
        n = args.index("-f") + 1
        sql = args[n] if n < len(args) else ""
        matches = sql.endswith(".sql")
        return matches, sql if matches and args == ["-f", sql] else None
    if tool == "migrate":
        return "-path" in args and bool(args) and args[-1] == "up", None
    if tool == "prisma":
        return tuple(args[:2]) in {("migrate", "deploy"), ("migrate", "reset")}, None
    commands = {
        "alembic": {"upgrade"}, "rails": {"db:create", "db:migrate", "db:schema:load",
                                         "db:prepare", "db:setup"},
        "knex": {"migrate:latest"}, "sequelize": {"db:migrate"}, "flyway": {"migrate"},
        "liquibase": {"update"}, "goose": {"up"}, "dbmate": {"up"},
    }
    return bool(args and args[0] in commands.get(tool, ())), None


def _snapshot_input(root: Path | None, wd: str, sql: str | None) -> str:
    if root is None or sql is None or Path(sql).is_absolute():
        return ""
    try:
        candidate = root / wd / sql
        if candidate.is_symlink():
            return ""
        candidate = candidate.resolve()
        relative = candidate.relative_to(root.resolve()).as_posix()
        # Only a closed, literal DDL input is proven here. Includes, SQL
        # functions, fixture imports, expressions and model code fall outside.
        if not candidate.is_file() or candidate.stat().st_size > 64 * 1024 or not _DDL.fullmatch(
                candidate.read_text(encoding="utf-8")):
            return ""
    except (OSError, UnicodeError, ValueError):
        return ""
    return relative


def _db_service(spec: dict[str, Any]) -> bool:
    services = spec.get("services")
    if not isinstance(services, dict):
        return False
    for service in services.values():
        image = service.get("image") if isinstance(service, dict) else service
        if isinstance(image, str) and "${{" not in image and _DB_IMAGE.match(image.strip()):
            return True
    return False


def _yaml_step(steps: list, command: str) -> tuple[int | None, bool]:
    """The YAML step whose `run:` opened the log group `Run <command>`.

    `(index, ambiguous)`: GitHub captions a script step's log group with its
    first `run:` line even when the step has a `name:`, which is what the
    timeline shows."""
    from collect_runs import _opt79_yaml_step_command

    caption = "Run " + " ".join(command.split())
    hits = [index for index, step in enumerate(steps)
            if isinstance(step, dict) and step.get("run")
            and _opt79_yaml_step_command(step) == caption]
    return (hits[0] if len(hits) == 1 else None), len(hits) > 1


def _hooked(context: CollectedRuns, wd: str, chain: list) -> bool:
    """Whether a followed package script may run unmeasured hook work.

    npm runs `pre<script>` and `post<script>` from the package.json that owns
    the script: the nearest one at or above the working directory. Only that
    file's hooks count. A chain step whose owner cannot be resolved is
    treated as hooked, so the step time is withheld."""
    from collect_runs import _rl_effective_scripts

    scripts = context.package_state.get("package_scripts") or {}
    unreadable = frozenset(context.package_state.get("package_scripts_unreadable") or [])
    complete = context.package_state.get("truncated") is False
    current = wd
    for entry in map(str, chain):
        # Task runners (lerna, turbo, Nx) name the package they run the script
        # in; the script runs through the package manager there, hooks included.
        if moved := _RUNNER_TASK.fullmatch(entry):
            name, current = moved.group(1), ("" if moved.group(2) == "." else moved.group(2))
            table = scripts.get(current)
        elif project := _NX_TARGET.fullmatch(entry):
            from collect_runs import _rl_nx_script_target

            target = (_rl_nx_script_target(context.root, project.group(1), scripts)
                      if context.root is not None else None)
            if target is None:
                return True
            current, name = target
            table = scripts.get(current)
        elif script := _PM_SCRIPT.fullmatch(entry):
            name = script.group(1)
            table = _rl_effective_scripts(current, scripts, unreadable, complete)
        else:
            return True
        if not isinstance(table, dict) or name not in table:
            return True
        if f"pre{name}" in table or f"post{name}" in table:
            return True
    return False


def _dedicated(context: CollectedRuns, doc: dict[str, Any], spec: dict[str, Any],
               index: int, rows: list, seconds: float) -> dict[str, Any] | None:
    from collect_runs import _resolve_run_leaves

    steps = spec.get("steps") or []
    step = steps[index]
    if len(rows) < 2:
        return None
    # The rebuild claim needs a test suite after the build in this job.
    if not any(isinstance(later, dict) and _TEST_RUN.search(str(later.get("run") or ""))
               for later in steps[index + 1:]):
        return None
    raw_wd = step.get("working-directory")
    if raw_wd is None:
        for container in (spec, doc):
            raw_wd = ((container.get("defaults") or {}).get("run") or {}).get("working-directory")
            if raw_wd is not None:
                break
    wd = str(raw_wd or "")
    if Path(wd).is_absolute() or ".." in Path(wd).parts or "${{" in wd:
        return None
    resolved = _resolve_run_leaves(
        step["run"], wd, context.package_state.get("package_scripts") or {},
        frozenset(context.package_state.get("package_scripts_unreadable") or []),
        walk_complete=context.package_state.get("truncated") is False,
        nx_project_root=context.root,
    )
    if resolved.unresolved or len(resolved.leaves) != 1:
        return None
    leaf = resolved.leaves[0]
    # A task runner that may run a configured target instead of the named
    # script has not proven which command ran.
    if (leaf.get("task_runner") or {}).get("selection_unknown"):
        return None
    if _hooked(context, wd, leaf.get("chain") or []):
        return None
    tokens = leaf["tokens"]
    matches, sql = _schema_command(tokens)
    if not matches:
        return None
    # Positive evidence that the build starts from empty: the job's own database
    # service, or a command that creates or resets the database. A migration
    # against a database the job did not create is ordinary migration work.
    unwrapped = _unwrapped(tokens)
    if not (_db_service(spec) or (unwrapped and _from_empty(unwrapped))):
        return None
    applies = [row for row in rows if _APPLY.search(row[1])]
    last = applies[-1] if applies else rows[-1]
    return {
        "seconds": seconds, "start_line": rows[0][0], "end_line": last[0],
        "migrations": len(applies), "worker_databases": 0, "source": "dedicated",
        # The SQL path is relative to where the command ran, which a task
        # runner can move; an unknown directory offers no snapshot.
        "snapshot_input": (_snapshot_input(context.root, leaf["wd"], sql)
                           if isinstance(leaf.get("wd"), str) else ""),
    }


def _size(finding: dict[str, Any], _critical_path: dict, _volume: int | None) -> None:
    fact = finding["test_schema_build"]
    finding["sizing_basis"] = "modeled"
    finding["modeled_step_saving_ceiling_s"] = fact["seconds"]
    finding["runner_min_unsized_reason"] = (
        "database restore or template-clone time was not benchmarked on this runner class")
    finding["size_note"] = (
        f"Measured schema build: {fact['seconds']:.1f}s. "
        f"{fact['migrations']} migration applications observed"
        + (f" across {fact['worker_databases']} worker databases"
           if fact["worker_databases"] else "")
        + (f" in {fact['builds']} separate builds" if fact.get("builds", 1) > 1 else "")
        + ". This is an uncredited saving ceiling. Benchmark restore or cloning "
          "on this runner class; keep migrations and test isolation covered."
    )


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    if context.log_dir is None:
        return
    from blocking_path import (
        _fence_safe, _log_step_sections, _strip_emdashes, _test_result_replay_share,
    )
    from collect_runs import (
        _new_finding, _opt79_yaml_step_display, _opt83_match_yaml_job,
        _OPT84_MIN_STEP_S, _OPT84_TEST_MIN_SHARE,
    )

    for entry in context.pole_logs:
        if not entry.get("file") or not entry.get("steps_file"):
            continue
        try:
            text = (context.log_dir / entry["file"]).read_text(encoding="utf-8")
            timeline = json.loads(
                (context.log_dir / entry["steps_file"]).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(timeline, dict) or (_test_result_replay_share(text) or {}).get("replayed"):
            continue
        clean, rows = _stamped(text)
        pole_seconds = float(entry["duration_s"])
        floor = max(_OPT84_MIN_STEP_S, _OPT84_TEST_MIN_SHARE * pole_seconds)
        doc = context.workflows.get(entry["workflow_file"]) or {}
        hit = _opt83_match_yaml_job(doc.get("jobs") or {}, entry["job"])
        spec = hit[1] if hit is not None else {}
        yaml_steps = spec.get("steps") if isinstance(spec.get("steps"), list) else []
        for command, first, last in _log_step_sections(clean):
            # Join the log group to its timed step through the workflow step:
            # the timeline shows a step's `name:`, the log group its command.
            index, ambiguous = _yaml_step(yaml_steps, command)
            if ambiguous:
                continue
            name = (_opt79_yaml_step_display(yaml_steps[index]) if index is not None
                    else "Run " + " ".join(command.split()))
            steps = [step for step in timeline.get("steps", []) if step.get("name") == name]
            if len(steps) != 1:
                continue
            step_seconds = float(steps[0]["dur_s"])
            if step_seconds < floor:
                continue
            fact = (_dedicated(context, doc, spec, index, rows[first:last], step_seconds)
                    if index is not None else None)
            if fact is None:
                fact, _reason = _inline(rows[first:last])
            if fact is None or not floor <= fact["seconds"] <= step_seconds:
                continue
            fact["seconds"] = round(fact["seconds"], 1)
            fact["step"] = name
            fact["job_id"] = entry["job_id"]
            for boundary in ("start_line", "end_line"):
                raw_line = fact[boundary]
                fact[f"{boundary}_sha256"] = hashlib.sha256(raw_line.encode()).hexdigest()
                fact[boundary] = _strip_emdashes(_fence_safe(raw_line))
            snapshot = fact.get("snapshot_input")
            recipe = _RECIPE
            if snapshot:
                recipe += (" Consider a dump or service image keyed on the complete literal "
                           f"schema input `{snapshot}`; rebuild on misses.")
            else:
                recipe += (" Withhold snapshots until every schema and fixture input can "
                           "be enumerated.")
            evidence = (
                f"The captured database setup takes {fact['seconds']:.1f}s; "
                f"{fact['migrations']} migration applications observed."
            )
            finding = _new_finding("OPT116", "HIGH", _TITLE, entry["workflow_file"],
                                   entry["job"], evidence, recipe, _ANCHOR, 0,
                                   realization="none")
            finding["test_schema_build"] = fact
            yield finding


PATTERN = Pattern(
    id="OPT116",
    kind="log",
    detect=detect,
    sizing=_size,
    raw_log_guard=_guard,
)
