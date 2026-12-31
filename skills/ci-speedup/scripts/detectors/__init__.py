"""Pattern records loaded from the installed skill, never from the audited tree."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from importlib import import_module
import json
from pathlib import Path, PurePosixPath
import re
from types import MappingProxyType
from typing import Any

from installed_skill import indexed_pattern_files, inventory_covers


@dataclass(frozen=True)
class Pattern:
    id: str
    kind: str
    detect: Callable[..., Iterable[Any]]
    fix_meta: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    sizing: Mapping[str, Any] | Callable[..., None] | None = None
    absence_steps: bool = False
    log_guard: Callable[[list[str]], dict[str, Any] | None] | None = None
    raw_log_guard: Callable[[str], dict[str, Any] | None] | None = None


@dataclass(frozen=True)
class CollectedRuns:
    """Read-only inputs available once the collection and pole-log passes finish."""

    root: Path | None
    workflows: Mapping[str, Any]
    runs: Mapping[str, Any]
    jobs: Mapping[str, Any]
    volumes: Mapping[str, int]
    poles: tuple[dict[str, Any], ...]
    pole_logs: tuple[dict[str, Any], ...]
    # The scanner's per-workflow job graph (`workflow_job_graph`).
    graph: Mapping[str, Any] = field(default_factory=dict)
    # Fetches one sampled job's log; None when log collection is disabled.
    job_log: Callable[[dict[str, Any]], str | None] | None = None
    # Records a withheld check: (workflow, pattern ids, literal reason).
    withhold: Callable[[str, list[str], str], None] | None = None
    # True when the audited workflow files differ from the sampled runs' commit.
    tree_dirty: bool = False
    # Per workflow: (last-change boundary, content era by head SHA or None). A
    # workflow absent here, or with no boundary, has unclassifiable run eras.
    config_eras: Mapping[str, tuple[str | None, Mapping[str, str] | None]] = field(
        default_factory=dict)
    log_dir: Path | None = None
    package_state: Mapping[str, Any] = field(default_factory=dict)
    all_status_runs: Mapping[str, Any] = field(default_factory=dict)
    cached_jobs: Callable[[int], list[dict[str, Any]] | None] | None = None
    sample_jobs: Callable[[list[dict[str, Any]]], list[list[dict[str, Any]]]] | None = None
    default_branch: str | None = None
    # Whether anyone may bypass the merge queue; None when the list is unreadable.
    queue_bypass: Callable[[], bool | None] | None = None
    # A workflow's 30-day default-branch push-run count, or None when unread.
    push_volume: Callable[[str], int | None] | None = None
    # PR volume and cache inventory are read lazily, after a detector has proof to check.
    pr_volume: Callable[[str], int | None] | None = None
    cache_entries: Callable[[str], list[dict[str, Any]]] | None = None
    seeded_cache_readers: tuple[dict[str, Any], ...] = ()
    # Active workflows that proved personal ownership and Actions permissions.
    personal_fork_workflows: Mapping[str, dict[str, Any]] = field(default_factory=dict)


def _discover() -> dict[str, Pattern]:
    directory = Path(__file__).resolve().parent
    root = directory.parents[1]
    manifest = root / "install-manifest.json"
    inventory = json.loads(manifest.read_text(encoding="utf-8"))["files"]
    installed = set(inventory)
    patterns = indexed_pattern_files(root)
    entries: dict[str, Pattern] = {}
    for path in sorted(directory.glob("opt*.py")):
        match = re.fullmatch(r"opt([1-9]\d*)_[a-z0-9_]+", path.stem)
        relative = PurePosixPath("scripts", "detectors", path.name)
        if match is None or not inventory_covers(
                relative, installed, patterns, is_link=path.is_symlink()):
            continue
        if path.is_symlink():
            raise ValueError(f"detector module must be a regular file: {path.name}")
        pattern = getattr(import_module(f".{path.stem}", __name__), "PATTERN", None)
        if not isinstance(pattern, Pattern) or pattern.id != f"OPT{match[1]}":
            raise ValueError(f"detector module has an invalid pattern record: {path.name}")
        if pattern.id in entries:
            raise ValueError(f"{pattern.id} is registered twice")
        if (pattern.kind not in {"static", "per-file", "log", "measured"}
                or not callable(pattern.detect)
                or (pattern.absence_steps and pattern.kind not in {"static", "per-file"})):
            raise ValueError(f"{pattern.id} has an invalid detector kind, callable or absence policy")
        entries[pattern.id] = pattern
    return dict(sorted(entries.items(), key=lambda entry: int(entry[0][3:])))


PATTERNS = MappingProxyType(_discover())


def registered_mapping(values: Iterable[tuple[str, Any]]) -> dict[str, Any]:
    """Build a registry without silently replacing a duplicate key."""
    registry: dict[str, Any] = {}
    for key, value in values:
        if key in registry:
            raise ValueError(f"{key} is registered twice")
        registry[key] = value
    return registry


def append_collected_findings(findings: list[dict[str, Any]], context: CollectedRuns,
                              *, records: Mapping[str, Pattern] = PATTERNS) -> None:
    """Run collection detectors and assign ids once, independent of the detector."""
    patterns = [record for record in records.values() if record.kind == "measured"
                or (record.kind == "log" and context.pole_logs)]
    if not patterns:
        return
    next_id = max((int(fid[1:]) for finding in findings
                   for fid in [str(finding.get("id") or "")]
                   if fid.startswith("f") and fid[1:].isdigit()), default=0)
    for pattern in patterns:
        for finding in pattern.detect(context):
            next_id += 1
            findings.append({**finding, "id": f"f{next_id}", "pattern": pattern.id})
