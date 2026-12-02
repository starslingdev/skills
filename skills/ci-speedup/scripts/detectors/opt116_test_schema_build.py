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
_DB_HINT = re.compile(r"(?:\bmigrat(?:e|ion)|\b(?:test[-_ ]?db|schema|database)\b)", re.I)  # report-defaults: internal
_DDL = re.compile(
    r"(?:\s*CREATE\s+TABLE\s+[a-z_][a-z0-9_]*\s*\(\s*[a-z_][a-z0-9_]*"
    r"\s+(?:INTEGER|BIGINT|TEXT|BOOLEAN)"
    r"(?:\s*,\s*[a-z_][a-z0-9_]*\s+(?:INTEGER|BIGINT|TEXT|BOOLEAN))*\s*\)\s*;)+\s*",
    re.I,
)  # report-defaults: internal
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
    starts = [(index, row, match.group("db") or "")
              for index, row in enumerate(rows)
              if (match := _CREATE.fullmatch(row[1]))]
    if not starts:
        return None, ""
    first_index, first, _db = starts[0]
    applies = [(index, row) for index, row in enumerate(rows[first_index + 1:], first_index + 1)
               if _APPLY.search(row[1])]
    if not applies or applies[-1][0] <= starts[-1][0]:
        return None, "the log did not show the last migration completing"
    if any(row[2] is None for row in [*[r for _, r, _ in starts],
                                        *[r for _, r in applies]]):
        return None, "the database setup boundaries lack log timestamps"
    last = applies[-1][1]
    seconds = (last[2] - first[2]).total_seconds()
    if seconds <= 0:
        return None, "the database setup timestamps do not give a forward interval"
    workers = {db for _, _, db in starts if _WORKER.search(db)}
    return {
        "seconds": seconds, "start_line": first[0], "end_line": last[0],
        "migrations": len(applies), "worker_databases": len(workers) if len(workers) > 1 else 0,
        "source": "inline",
    }, ""


def _guard(text: str) -> dict[str, Any] | None:
    from blocking_path import _log_step_sections

    if not _DB_HINT.search(text) and "Creating test database" not in text:
        return None
    clean, rows = _stamped(text)
    for command, first, last in _log_step_sections(clean):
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


def _dedicated(context: CollectedRuns, workflow: str, job: str, name: str,
               rows: list, seconds: float) -> dict[str, Any] | None:
    from collect_runs import (
        _opt79_yaml_step_display, _opt83_match_yaml_job, _resolve_run_leaves,
    )

    doc = context.workflows.get(workflow) or {}
    hit = _opt83_match_yaml_job(doc.get("jobs") or {}, job)
    if hit is None:
        return None
    spec = hit[1]
    matching = [step for step in spec.get("steps") or []
                if _opt79_yaml_step_display(step) == name and step.get("run")]
    if len(matching) != 1 or len(rows) < 2:
        return None
    step = matching[0]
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
    matches, sql = _schema_command(resolved.leaves[0]["tokens"])
    if not matches:
        return None
    applies = [row for row in rows if _APPLY.search(row[1])]
    last = applies[-1] if applies else rows[-1]
    return {
        "seconds": seconds, "start_line": rows[0][0], "end_line": last[0],
        "migrations": len(applies), "worker_databases": 0, "source": "dedicated",
        "snapshot_input": _snapshot_input(context.root, wd, sql),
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
        + ". This is an uncredited saving ceiling. Benchmark restore or cloning "
          "on this runner class; keep migrations and test isolation covered."
    )


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    if context.log_dir is None:
        return
    from blocking_path import (
        _fence_safe, _log_step_sections, _strip_emdashes, _test_result_replay_share,
    )
    from collect_runs import _new_finding, _OPT84_MIN_STEP_S, _OPT84_TEST_MIN_SHARE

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
        for command, first, last in _log_step_sections(clean):
            # The stage belongs to a uniquely timed step in this job.
            name = f"Run {command}"
            steps = [step for step in timeline.get("steps", []) if step.get("name") == name]
            if len(steps) != 1:
                continue
            step_seconds = float(steps[0]["dur_s"])
            if step_seconds < floor:
                continue
            fact = _dedicated(context, entry["workflow_file"], entry["job"], name,
                              rows[first:last], step_seconds)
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
