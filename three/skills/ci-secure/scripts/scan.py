#!/usr/bin/env python3

from __future__ import annotations

import argparse
import datetime as _dt
import fnmatch
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Literal, TypedDict, get_args

Severity = Literal["HIGH", "MEDIUM", "LOW", "MANUAL"]
Detector = Literal[
    "regex",
    "yaml-path",
    "yaml-path-absent",
    "yaml-on-trigger",
    "yaml-run-injection",
    "yaml-job-correlated",       # two predicates that must coexist on one job
    "yaml-workflow-correlated",  # two predicates that must coexist at workflow scope
    "repo-file-check",           # reads a file outside .github/workflows/
    "gh-impostor-sha",           # the one NETWORK-GATED detector: verifies each
    "manual",                    # documentation-only: never scanned. Coverage
]


class Finding(TypedDict):
    id: str
    pattern: str
    severity: Severity
    title: str
    workflow_file: str
    line: int
    affected_jobs: list[str]
    workflow_activity: dict[str, Any]
    evidence: str
    fix_strategy: str
    fix_recipe_anchor: str


class FindingExtra(Finding, total=False):
    attacker_scenario: str | dict[str, Any]
    actions_can_approve_prs: dict[str, str]
    fix_guidance: str
    audit_id: str
    audit_url: str
    evidence_kind: str

try:
    import yaml  # PyYAML
except ImportError:
    print(
        "ERROR: PyYAML is required. Install with: pip install pyyaml",
        file=sys.stderr,
    )
    sys.exit(1)


class _StableSafeLoader(yaml.SafeLoader):

    def flatten_mapping(self, node: Any) -> None:
        merge: list[tuple[Any, Any]] = []
        index = 0
        while index < len(node.value):
            key_node, value_node = node.value[index]
            if key_node.tag == "tag:yaml.org,2002:merge":
                del node.value[index]
                if isinstance(value_node, yaml.MappingNode):
                    sources = [value_node]
                elif isinstance(value_node, yaml.SequenceNode):
                    sources = list(value_node.value)
                    if not all(isinstance(src, yaml.MappingNode)
                               for src in sources):
                        bad = next(src for src in sources
                                   if not isinstance(src, yaml.MappingNode))
                        raise yaml.constructor.ConstructorError(
                            "while constructing a mapping", node.start_mark,
                            "expected a mapping for merging, but found "
                            f"{bad.id}", bad.start_mark,
                        )
                else:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping", node.start_mark,
                        "expected a mapping or list of mappings for merging, "
                        f"but found {value_node.id}", value_node.start_mark,
                    )

                for source in reversed(sources):
                    self.flatten_mapping(source)
                    merge.extend(source.value)
            elif key_node.tag == "tag:yaml.org,2002:value":
                key_node.tag = "tag:yaml.org,2002:str"
                index += 1
            else:
                index += 1
        if merge:
            node.value = merge + node.value


def _stable_safe_load(text: str) -> Any:
    loader = _StableSafeLoader(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from config import (  # noqa: E402
    ACTIVITY_RUN_LIMIT,
    DORMANT_DAYS,
    setup_logging,
)

logger = setup_logging(__name__)


_PATTERN_HEADING = re.compile(r"^###\s+(P\d+(?:\.\d+)?)\s+", re.MULTILINE)
_PATTERN_HEADING_FULL = re.compile(r"^###\s+(.+?)\s*$", re.MULTILINE)
_METADATA_BLOCK = re.compile(
    r"<!--\s*METADATA\s*(.*?)\s*-->",
    re.DOTALL,
)
_SLUG_KEEP = re.compile(r"[^a-z0-9 \-_]")


_VALID_SEVERITIES = frozenset(get_args(Severity))
_VALID_DETECTORS = frozenset(get_args(Detector))


@dataclass(frozen=True)
class CatalogEntry:
    pattern: str
    severity: Severity
    detector: Detector
    affected_files: list[str]
    fix_strategy: str
    title_template: str
    match: str | None = None
    yaml_path: str | None = None
    yaml_value: str | None = None
    trigger_keys: list[str] | None = None
    correlation: str | None = None
    file_check: str | None = None
    anchor: str = ""

    def __post_init__(self) -> None:
        if self.severity not in _VALID_SEVERITIES:
            raise ValueError(
                f"Pattern {self.pattern}: unknown severity {self.severity!r}"
            )
        if self.detector not in _VALID_DETECTORS:
            raise ValueError(
                f"Pattern {self.pattern}: unknown detector {self.detector!r}"
            )
        if self.detector in ("regex", "yaml-run-injection") and not self.match:
            raise ValueError(
                f"Pattern {self.pattern}: {self.detector} detector requires match"
            )
        if (
            self.detector in ("yaml-path", "yaml-path-absent")
            and not self.yaml_path
        ):
            raise ValueError(
                f"Pattern {self.pattern}: {self.detector} requires yaml_path"
            )
        if self.detector == "yaml-on-trigger" and not self.trigger_keys:
            raise ValueError(
                f"Pattern {self.pattern}: yaml-on-trigger requires trigger_keys"
            )
        if (
            self.detector
            in ("yaml-job-correlated", "yaml-workflow-correlated")
            and not self.correlation
        ):
            raise ValueError(
                f"Pattern {self.pattern}: {self.detector} requires correlation"
            )
        if self.detector == "repo-file-check" and not self.file_check:
            raise ValueError(
                f"Pattern {self.pattern}: repo-file-check requires file_check"
            )

    @property
    def affected_globs(self) -> list[str]:
        return [g.strip() for g in self.affected_files if g.strip()]


def _parse_metadata_block(body: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        out[key.strip()] = value.strip().strip('"')
    return out


def _github_slug(heading_text: str) -> str:
    text = heading_text.lower()
    text = _SLUG_KEEP.sub("", text)
    return text.replace(" ", "-")


def _anchor_for(pattern: str, heading_text: str) -> str:
    return _github_slug(heading_text)


class CoverageError(RuntimeError):
    pass


def load_catalog(catalog_path: Path) -> list[CatalogEntry]:
    if not catalog_path.exists():
        raise FileNotFoundError(f"Catalog not found at {catalog_path}")

    text = catalog_path.read_text(encoding="utf-8")

    headings: list[tuple[str, int]] = [
        (m.group(1), m.start()) for m in _PATTERN_HEADING.finditer(text)
    ]
    if not headings:
        raise ValueError(f"No pattern headings found in {catalog_path}")

    section_bounds: list[tuple[str, int, int]] = []
    for i, (pattern, start) in enumerate(headings):
        end = headings[i + 1][1] if i + 1 < len(headings) else len(text)
        section_bounds.append((pattern, start, end))

    entries: list[CatalogEntry] = []
    for pattern_id, start, end in section_bounds:
        section = text[start:end]
        heading_match = _PATTERN_HEADING_FULL.search(section)
        heading_text = heading_match.group(1).strip() if heading_match else pattern_id
        m = _METADATA_BLOCK.search(section)
        if not m:
            raise ValueError(
                f"Pattern {pattern_id}: no METADATA block — the section cannot "
                f"be scanned"
            )
        meta = _parse_metadata_block(m.group(1))
        if meta.get("pattern") and meta["pattern"] != pattern_id:
            raise ValueError(
                f"Pattern {pattern_id}: heading mismatches METADATA pattern "
                f"{meta['pattern']}"
            )

        affected_files = [
            g.strip()
            for g in (meta.get("affected_files") or "").split(",")
            if g.strip()
        ]
        trigger_keys: list[str] | None = None
        raw_trigger_keys = meta.get("trigger_keys")
        if raw_trigger_keys:
            trigger_keys = [k.strip() for k in raw_trigger_keys.split(",") if k.strip()]

        try:
            entries.append(
                CatalogEntry(
                    pattern=pattern_id,
                    severity=meta.get("severity", "MANUAL"),
                    detector=meta["detector"],
                    affected_files=affected_files,
                    fix_strategy=meta.get("fix_strategy", ""),
                    title_template=meta.get(
                        "title_template", "Finding in {basename}"
                    ),
                    match=meta.get("match"),
                    yaml_path=meta.get("yaml_path"),
                    yaml_value=meta.get("yaml_value"),
                    trigger_keys=trigger_keys,
                    correlation=meta.get("correlation"),
                    file_check=meta.get("file_check"),
                    anchor=_anchor_for(pattern_id, heading_text),
                )
            )
        except KeyError as e:
            raise ValueError(
                f"Pattern {pattern_id}: METADATA missing required key {e}"
            ) from e

    return _validate_catalog_dispatch(entries)


def discover_workflow_files(root: Path, globs: list[str]) -> list[Path]:
    seen: set[Path] = set()
    wf_dir_on_disk = root / ".github" / "workflows"
    wf_dir_expected = root.resolve() / ".github" / "workflows"
    try:
        wf_dir = wf_dir_on_disk.resolve()
        wf_dir_is_trustworthy = (wf_dir == wf_dir_expected)
    except (OSError, RuntimeError):
        wf_dir = None
        wf_dir_is_trustworthy = False
    root_pattern = glob.escape(str(root))
    for pattern in globs:
        for match in glob.glob(os.path.join(root_pattern, pattern), recursive=True):
            match_path = Path(match)
            if not wf_dir_is_trustworthy:
                _record_dropped_match(
                    match_path,
                    "resolves outside .github/workflows/ (.github/ or "
                    ".github/workflows/ itself is a symlink, or is part of "
                    "a symlink loop)",
                    kind=_KIND_FILE_NOT_READ)
                continue
            try:
                p = match_path.resolve(strict=True)
            except FileNotFoundError:
                _record_dropped_match(
                    match_path, "symlink target does not exist",
                    kind=_KIND_FILE_NOT_READ)
                continue
            except (OSError, RuntimeError):
                _record_dropped_match(
                    match_path, "symlink loop — could not be resolved",
                    kind=_KIND_FILE_NOT_READ)
                continue
            try:
                p.relative_to(wf_dir)
            except ValueError:
                _record_dropped_match(
                    match_path,
                    "symlink target outside .github/workflows/",
                    kind=_KIND_FILE_NOT_READ)
                continue
            if p.is_file():
                seen.add(p)
    return sorted(seen)


def all_workflow_files(root: Path) -> list[Path]:
    return discover_workflow_files(
        root,
        [
            ".github/workflows/*.yml", ".github/workflows/*.yaml",
            ".github/workflows/.*.yml", ".github/workflows/.*.yaml",
        ],
    )


def _undiscovered_workflows(root: Path, discovered: list[Path]) -> list[str]:
    wf_dir = root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return []
    found = {p.resolve() for p in discovered}
    skipped = {
        Path(d["file"]).name for d in _DROPPED_MATCHES
        if d.get("kind") == _KIND_FILE_NOT_READ
        and Path(d["file"]).parent.resolve() == wf_dir.resolve()
    }
    try:
        listed = sorted(
            p for p in wf_dir.iterdir()
            if p.is_file() and p.suffix in (".yml", ".yaml")
        )
    except OSError as e:
        logger.warning("could not list %s: %s", wf_dir, e)
        return []
    return [
        p.name for p in listed
        if p.resolve() not in found and p.name not in skipped
    ]


@dataclass(frozen=True)
class RawHit:
    line: int
    evidence: str
    match_text: str
    derived: bool = False
    derived_note: str | None = None
    severity_override: Severity | None = None
    attacker_scenario: str | None = None
    fix_strategy_override: str | None = None
    fix_guidance: str | None = None


_CONTEXT_PATH_RE = re.compile(
    r"\b(?P<path>(?:inputs|client_payload|repository_dispatch\.client_payload|"
    r"github\.event)(?:(?:\.[A-Za-z_][A-Za-z0-9_-]*)|"
    r"(?:\s*\[\s*(?:'[^']+'|\"[^\"]+\")\s*\]))+)",
)
_CONTEXT_BRACKET_KEY_RE = re.compile(
    r"\s*\[\s*(?:'(?P<single>[^']+)'|\"(?P<double>[^\"]+)\")\s*\]",
)


def _normalize_context_brackets(text: str) -> str:
    def _replace_path(match: re.Match[str]) -> str:
        path = match.group("path")

        def _replace_key(key_match: re.Match[str]) -> str:
            key = key_match.group("single") or key_match.group("double") or ""
            return "." + re.sub(r"[^A-Za-z0-9_]", "_", key)

        dotted = _CONTEXT_BRACKET_KEY_RE.sub(_replace_key, path)
        return " " * (len(path) - len(dotted)) + dotted

    pieces: list[str] = []
    cursor = 0
    while True:
        opening = text.find("${{", cursor)
        if opening < 0:
            pieces.append(text[cursor:])
            break
        closing = text.find("}}", opening + 3)
        if closing < 0:
            pieces.append(text[cursor:])
            break
        pieces.append(text[cursor:opening])
        expression = text[opening:closing + 2]
        pieces.append(_CONTEXT_PATH_RE.sub(_replace_path, expression))
        cursor = closing + 2
    return "".join(pieces)


def detect_regex(file_path: Path, pattern: str, *,
                 normalize_context_brackets: bool = False) -> Iterator[RawHit]:
    content = _read_text_safe(file_path)
    if not content:
        return
    match_content = (
        _normalize_context_brackets(content)
        if normalize_context_brackets else content
    )
    lines = content.splitlines()
    compiled = re.compile(pattern, re.MULTILINE)
    for m in compiled.finditer(match_content):
        line_no = content.count("\n", 0, m.start()) + 1
        idx = line_no - 1
        start = max(0, idx - 1)
        stop = min(len(lines), idx + 2)
        evidence_lines = []
        for i in range(start, stop):
            marker = " <-- here" if i == idx else ""
            evidence_lines.append(f"{i + 1:>4}: {lines[i]}{marker}")
        yield RawHit(
            line=line_no,
            evidence="\n".join(evidence_lines),
            match_text=m.group(0),
        )


def _walk_yaml_path(node: Any, parts: list[str]) -> Iterator[Any]:
    if not parts:
        yield node
        return
    head, *rest = parts
    if isinstance(node, dict):
        if head == "*":
            for v in node.values():
                yield from _walk_yaml_path(v, rest)
        elif head in node:
            yield from _walk_yaml_path(node[head], rest)
    elif isinstance(node, list) and head == "*":
        for item in node:
            yield from _walk_yaml_path(item, rest)


def _read_text_safe(file_path: Path) -> str:
    try:
        return file_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        logger.warning("Could not read %s: %s", file_path, e)
        return ""


_PARSE_FAILURES_LOGGED: set[str] = set()


def _parse_yaml_text(text: str, file_path: Path, quiet: bool = False) -> Any:
    try:
        return _stable_safe_load(text)
    except yaml.YAMLError as e:
        key = str(file_path)
        if not quiet and key not in _PARSE_FAILURES_LOGGED:
            _PARSE_FAILURES_LOGGED.add(key)
            logger.warning("YAML parse error in %s: %s", file_path, e)
        else:
            logger.debug("YAML parse error in %s (already reported)", file_path)
        return None


def _probe_scannability(file_path: Path) -> str | None:
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return f"unreadable — not scanned for any pattern ({e})"
    try:
        doc = _stable_safe_load(text)
    except yaml.YAMLError as e:
        detail = " ".join(str(e).split())
        return (
            "YAML parse error — not scanned for any YAML-based pattern "
            f"(regex patterns still ran): {detail}"
        )
    if doc is not None and not isinstance(doc, dict):
        return (
            f"top-level YAML is a {type(doc).__name__}, not a workflow mapping "
            "— no YAML-based pattern was evaluated (regex patterns still ran)"
        )
    return None


def _find_line_for_top_level_key(lines: list[str], key: str) -> int | None:
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*:")
    for i, line in enumerate(lines, start=1):
        if pattern.match(line):
            return i
    return None


def detect_yaml_path(
    file_path: Path, yaml_path: str, value_filter: str | None = None
) -> Iterator[RawHit]:
    text = _read_text_safe(file_path)
    if not text:
        return
    doc = _parse_yaml_text(text, file_path)
    if doc is None:
        return
    parts = [p for p in yaml_path.split(".") if p]
    matches = list(_walk_yaml_path(doc, parts))
    if not matches:
        return
    if value_filter is not None:
        wanted = value_filter.strip().lower()
        if not any(str(leaf).strip().lower() == wanted for leaf in matches):
            return
    lines = text.splitlines()
    top_key = parts[0] if parts else ""
    located = _find_line_for_top_level_key(lines, top_key) if top_key else None
    if located is None:
        line_no = 1
        evidence = f"(matched yaml path) {yaml_path}"
    else:
        line_no = located
        end = min(len(lines), line_no + 5)
        evidence = "\n".join(
            f"{i + 1:>4}: {lines[i]}" for i in range(line_no - 1, end)
        )
    yield RawHit(
        line=line_no,
        evidence=evidence,
        match_text=yaml_path,
    )


def _get_on_node(doc: Any) -> Any:
    if not isinstance(doc, dict):
        return None
    if "on" in doc:
        return doc["on"]
    if True in doc:
        return doc[True]
    return None


def _on_trigger_names(on_node: Any) -> list[str]:
    if isinstance(on_node, str):
        return [on_node]
    if isinstance(on_node, list):
        return [str(item) for item in on_node if isinstance(item, str)]
    if isinstance(on_node, dict):
        return [str(key) for key in on_node.keys() if isinstance(key, str)]
    return []


def detect_yaml_on_trigger(
    file_path: Path, danger_keys: list[str]
) -> Iterator[RawHit]:
    text = _read_text_safe(file_path)
    if not text:
        return
    doc = _parse_yaml_text(text, file_path)
    if doc is None:
        return
    on_node = _get_on_node(doc)
    if on_node is None:
        return
    triggers = _on_trigger_names(on_node)
    danger_set = set(danger_keys)
    hit_keys = sorted(set(triggers) & danger_set)
    if not hit_keys:
        return
    lines = text.splitlines()
    for trigger in hit_keys:
        pattern = re.compile(rf"^\s+{re.escape(trigger)}\s*:")
        located: int | None = None
        for i, line in enumerate(lines, start=1):
            if pattern.match(line):
                located = i
                break
        if located is None:
            located = _find_line_for_top_level_key(lines, "on") or 1
            evidence = f"on: includes {trigger}"
        else:
            idx = located - 1
            start = max(0, idx - 1)
            stop = min(len(lines), idx + 2)
            evidence = "\n".join(
                f"{i + 1:>4}: {lines[i]}{' <-- here' if i == idx else ''}"
                for i in range(start, stop)
            )
        yield RawHit(line=located, evidence=evidence, match_text=trigger)


_SAFE_EXPR_SUFFIXES = (
    ".number", ".id", ".commits",
    ".sha", ".head_sha", ".merge_commit_sha",
    ".fork", ".merged",
    ".author_association",
    ".login",
)

_ATTACKER_FILLED_PREFIXES = (
    "github.event.client_payload.",
    "github.event.inputs.",
    "inputs.",
)


_KIND_UNANCHORED = "unanchored-run-step"
_KIND_NOT_SCANNED = "not-scanned"
_KIND_SUPPRESSED = "suppressed"
_KIND_FILE_NOT_READ = "file-not-read"
_KIND_PARALLEL_GROUP = "parallel-group"

_DROPPED_MATCHES: list[dict[str, str]] = []


def _record_dropped_match(file_path: Path, reason: str,
                          kind: str = _KIND_UNANCHORED) -> None:
    _DROPPED_MATCHES.append(
        {"file": str(file_path), "reason": reason, "kind": kind})


def _repo_relative(path: str, root: Path) -> str:
    p = Path(path)
    candidate = p.parent.resolve() / p.name
    try:
        return candidate.relative_to(root.resolve()).as_posix()
    except ValueError:
        return os.path.relpath(str(path), str(root)).replace(os.sep, "/")


def _is_shape_safe_expression(snippet: str) -> bool:
    expr = snippet.strip()
    if not expr.startswith("${{"):
        return False
    expr = expr[3:]
    if expr.endswith("}}"):
        expr = expr[:-2]
    expr = expr.strip()
    operands = [p.strip() for p in expr.split("||")]
    return all(_is_shape_safe_operand(p) for p in operands if p)


_LITERAL_OPERAND_RE = re.compile(r"""^(?:'[^']*'|"[^"]*"|-?\d+(?:\.\d+)?)$""")


def _is_shape_safe_operand(expr: str) -> bool:
    if _LITERAL_OPERAND_RE.match(expr):
        return True
    if expr.startswith(_ATTACKER_FILLED_PREFIXES):
        return False
    if not expr.startswith("github."):
        return False
    return expr.endswith(_SAFE_EXPR_SUFFIXES)


def detect_yaml_run_injection(
    file_path: Path, pattern: str, *, normalize_context_brackets: bool = False,
) -> Iterator[RawHit]:
    text = _read_text_safe(file_path)
    if not text:
        return
    doc = _parse_yaml_text(text, file_path)
    if not isinstance(doc, dict):
        return
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return
    compiled = re.compile(pattern)
    match_text = (
        _normalize_context_brackets(text)
        if normalize_context_brackets else text
    )
    lines = text.splitlines()
    triggers = _on_trigger_names(_get_on_node(doc))
    job_nodes = _job_nodes(text)
    seen_runs: set[int] = set()
    unanchored_reported = False
    for job_key, job in jobs.items():
        if not isinstance(job, dict):
            continue
        leaves = list(_iter_job_steps(job))
        nodes = list(_iter_step_nodes(
            _node_keys(job_nodes[job_key]).get("steps")
            if job_key in job_nodes else None))
        if len(nodes) != len(leaves):
            nodes = []                      # unpaired: anchor nothing
        for k, job_step in enumerate(leaves):
            step = job_step.step
            run_text = step.get("run")
            if not isinstance(run_text, str):
                continue
            run_node = _node_keys(nodes[k]).get("run") if nodes else None
            if not isinstance(run_node, yaml.ScalarNode) \
                    or id(run_node) in seen_runs:
                run_node = None
            if run_node is None:
                if not unanchored_reported:
                    unanchored_reported = True
                    logger.warning(
                        "yaml-run-injection: %s has run: step(s) whose shell "
                        "text could not be anchored to a raw run: line "
                        "(YAML anchor/alias expansion) — those steps were "
                        "NOT scanned for injection sinks; review them "
                        "manually", file_path,
                    )
                    _record_dropped_match(
                        file_path,
                        "a run: step's shell text could not be anchored to a "
                        "raw run: line (YAML anchor/alias expansion yields "
                        "more parsed steps than the file has run: tokens) — "
                        "it was NOT scanned for injection sinks; review the "
                        "step manually",
                    )
                continue
            seen_runs.add(id(run_node))
            search_cursor = run_node.start_mark.index
            run_end = run_node.end_mark.index
            match_run_text = (
                _normalize_context_brackets(run_text)
                if normalize_context_brackets else run_text
            )
            for m in compiled.finditer(match_run_text):
                snippet = m.group(0)
                if _is_shape_safe_expression(snippet):
                    logger.debug(
                        "yaml-run-injection: %s in %s is a GitHub-generated "
                        "value-shape-safe field — not an injection sink",
                        snippet, file_path,
                    )
                    continue
                idx = match_text.find(snippet, search_cursor, run_end)
                if idx < 0:
                    logger.warning(
                        "yaml-run-injection: snippet %r matched the parsed "
                        "run: scalar but not the raw file text (likely a "
                        "folded scalar) in %s — this match is NOT reported; "
                        "verify the step manually",
                        snippet,
                        file_path,
                    )
                    _record_dropped_match(
                        file_path,
                        f"a template expression ({snippet}) matched inside a "
                        "run: step but could not be located in the raw file "
                        "(folded scalar) — it is NOT reported; review the step "
                        "manually",
                    )
                    continue
                search_cursor = idx + 1
                line_no = text[:idx].count("\n") + 1
                lidx = line_no - 1
                start = max(0, lidx - 1)
                stop = min(len(lines), lidx + 2)
                evidence = "\n".join(
                    f"{i + 1:>4}: {lines[i]}"
                    f"{' <-- here' if i == lidx else ''}"
                    for i in range(start, stop)
                )
                gate = "" if job_step.gated else _gate_note(
                    job, triggers, dead_field_only=True,
                )
                yield RawHit(
                    line=line_no,
                    evidence=evidence,
                    match_text=snippet,
                    derived_note=gate.strip() or None,
                )


def detect_yaml_path_absent(
    file_path: Path, yaml_path: str
) -> Iterator[RawHit]:
    text = _read_text_safe(file_path)
    if not text:
        return
    doc = _parse_yaml_text(text, file_path)
    if doc is None:
        return
    parts = [p for p in yaml_path.split(".") if p]
    matches = list(_walk_yaml_path(doc, parts))
    if any(m is not None for m in matches):
        return
    yield RawHit(
        line=1,
        evidence=f"(missing) {yaml_path}",
        match_text=yaml_path,
        derived=True,
    )


def affected_jobs_for(file_path: Path) -> list[str]:
    text = _read_text_safe(file_path)
    if not text:
        return []
    doc = _parse_yaml_text(text, file_path)
    if doc is None:
        return []
    if not isinstance(doc, dict):
        logger.debug("Workflow %s did not parse to a mapping", file_path)
        return []
    jobs = doc.get("jobs")
    if jobs is None:
        return []
    if not isinstance(jobs, dict):
        logger.debug("Workflow %s has non-mapping jobs:", file_path)
        return []
    return sorted(str(k) for k in jobs.keys())


def job_line_ranges(file_path: Path) -> list[tuple[str, int, int]] | None:
    text = _read_text_safe(file_path)
    if not text:
        return None
    try:
        root = yaml.compose(text)
    except yaml.YAMLError:
        return None
    if not isinstance(root, yaml.MappingNode):
        return None
    for key, value in root.value:
        if getattr(key, "value", None) != "jobs":
            continue
        if not isinstance(value, yaml.MappingNode):
            return None
        jobs_end = value.end_mark.line + 1
        _lines = text.splitlines()
        if 1 <= jobs_end <= len(_lines) and _lines[jobs_end - 1][:1].strip():
            jobs_end -= 1
        raw = [
            (str(jk.value), jk.start_mark.line + 1, jv.end_mark.line + 1)
            for jk, jv in value.value
            if hasattr(jk, "value")
        ]
        raw.sort(key=lambda r: r[1])
        clipped: list[tuple[str, int, int]] = []
        for i, (name, start, end) in enumerate(raw):
            if i + 1 < len(raw):
                end = min(end, raw[i + 1][1] - 1)
            else:
                end = min(end, jobs_end)
            clipped.append((name, start, max(start, end)))
        return clipped
    return []


def job_at_line(
    ranges: list[tuple[str, int, int]] | None, line: int
) -> str | None:
    for name, start, end in ranges or []:
        if start <= line <= end:
            return name
    return None


def _is_workflow_call_only(file_path: Path) -> bool:
    text = _read_text_safe(file_path)
    if not text:
        return False
    doc = _parse_yaml_text(text, file_path, quiet=True)
    if not isinstance(doc, dict):
        return False
    return set(_on_trigger_names(_get_on_node(doc))) == {"workflow_call"}


def fetch_workflow_activity(
    repo: str, workflow_basename: str, workflow_call_only: bool = False,
) -> dict[str, Any]:
    logger.debug("fetching activity for %s/%s", repo, workflow_basename)
    try:
        from gh_utils import GitHubAPIError, run_gh_api  # noqa: E402
    except ImportError as e:
        logger.warning(
            "gh_utils unavailable; skipping activity enrichment: %s", e
        )
        return {"status": "unavailable", "reason": "gh_utils unavailable"}

    endpoint = (
        f"repos/{repo}/actions/workflows/{workflow_basename}/runs"
        f"?per_page={ACTIVITY_RUN_LIMIT}"
    )
    try:
        raw = run_gh_api(endpoint, quiet_not_found=True)
    except GitHubAPIError as e:
        is_not_found = "HTTP 404" in str(e) or "Not Found" in str(e)
        (logger.debug if is_not_found else logger.warning)(
            "gh API %s for %s/%s activity: %s",
            "404 — no tracked workflow runs" if is_not_found else "failed",
            repo, workflow_basename, e,
        )
        return {"status": "unavailable", "reason": f"gh API error: {e}"}

    try:
        body = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.warning(
            "gh returned non-JSON for %s/%s activity: %s",
            repo,
            workflow_basename,
            e,
        )
        return {"status": "unavailable", "reason": "gh returned non-JSON"}

    runs = body.get("workflow_runs") or []
    if workflow_call_only and not runs:
        logger.debug(
            "%s/%s is `workflow_call`-only with no registered runs — activity "
            "unknown (runs are attributed to the calling workflow)",
            repo, workflow_basename,
        )
        return {
            "status": "unavailable",
            "reusable_workflow": True,
            "reason": (
                "reusable workflow (`on: workflow_call` only) — GitHub "
                "attributes its runs to the calling workflow, so its own run "
                "history is empty whether or not it executes"
            ),
        }
    now = _dt.datetime.now(_dt.timezone.utc)
    cutoff_30d = now - _dt.timedelta(days=30)
    cutoff_dormant = now - _dt.timedelta(days=DORMANT_DAYS)

    runs_30d = 0
    last_run: str | None = None
    last_run_dt: _dt.datetime | None = None
    skipped_runs = 0
    for run in runs:
        created = run.get("created_at")
        if not created:
            skipped_runs += 1
            continue
        try:
            created_dt = _dt.datetime.fromisoformat(created.replace("Z", "+00:00"))
        except ValueError:
            skipped_runs += 1
            continue
        if last_run_dt is None or created_dt > last_run_dt:
            last_run_dt = created_dt
            last_run = created
        if created_dt >= cutoff_30d:
            runs_30d += 1

    if skipped_runs:
        logger.warning(
            "Skipped %d runs with missing/unparseable created_at for %s/%s",
            skipped_runs,
            repo,
            workflow_basename,
        )

    dormant = last_run_dt is None or last_run_dt < cutoff_dormant
    activity = {
        "runs_30d": runs_30d,
        "last_run": last_run,
        "dormant": dormant,
    }
    logger.debug(
        "  activity: %s runs, last %s",
        activity.get("runs_30d"), activity.get("last_run"),
    )
    return activity


def _git_commit_sha(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            sha = result.stdout.strip()
            return sha if sha else None
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


_GIT_REPO_SELECT_ENV = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
})


def _workflow_files_absent_from_tree(root: Path) -> list[str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_SELECT_ENV}
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-tree", "-r", "--name-only", "-z",
             "HEAD", "--", ".github/workflows"],
            capture_output=True, text=True, timeout=10, env=env,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    absent = []
    for rel in result.stdout.split("\0"):
        rel = rel.strip()
        if not rel or not rel.endswith((".yml", ".yaml")):
            continue
        if not (root / rel).is_file():
            absent.append(rel)
    if absent:
        logger.warning(
            "coverage gap: %d workflow file(s) in the audited commit are absent "
            "from the working tree (partial/sparse checkout) and were NOT scanned",
            len(absent),
        )
    return sorted(absent)


def _skill_commit_sha() -> str | None:
    return _git_commit_sha(_THIS_DIR)


def _skill_tree_dirty() -> bool:
    skill_dir = _THIS_DIR.parent  # skills/ci-secure/
    try:
        result = subprocess.run(
            ["git", "-C", str(skill_dir), "status", "--porcelain", "--", "."],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return False
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    for raw in result.stdout.splitlines():
        path = raw[3:].strip()  # porcelain v1: "XY <path>", relative to skill_dir
        if " -> " in path:  # rename: take the destination
            path = path.split(" -> ", 1)[1]
        path = path.strip('"')  # git quotes paths with spaces/special chars
        if not path or path.startswith("reports/"):
            continue
        return True
    return False


def _repo_tree_dirty(root: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True, text=True, timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    return bool(result.stdout.strip())


def _path_matches_any_glob(rel_path: str, globs: list[str]) -> bool:
    for g in globs:
        if fnmatch.fnmatch(rel_path, g):
            return True
    return False




def _job_step_uses_prefixes(job: dict[str, Any], prefixes: tuple[str, ...]) -> list[int]:
    hits: list[int] = []
    for i, step in enumerate(_job_steps(job), start=1):
        uses = step.get("uses", "")
        if isinstance(uses, str) and any(uses.startswith(p) for p in prefixes):
            hits.append(i)
    return hits


def _job_uses_cache(job: dict[str, Any]) -> bool:
    if _job_step_uses_prefixes(
        job,
        ("actions/cache@", "actions/cache/", "pnpm/action-setup", "gradle/actions/setup-gradle"),
    ):
        return True
    for step in _job_steps(job):
        uses = step.get("uses", "")
        if not isinstance(uses, str):
            continue
        if any(
            uses.startswith(p)
            for p in (
                "actions/setup-node@",
                "actions/setup-python@",
                "actions/setup-go@",
                "actions/setup-java@",
                "actions/setup-ruby@",
                "actions/setup-dotnet@",
            )
        ):
            with_block = step.get("with") or {}
            if isinstance(with_block, dict) and with_block.get("cache"):
                return True
    return False


def _walk_jobs(doc: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return
    for job_name, job in jobs.items():
        if isinstance(job, dict):
            yield str(job_name), job


_PARALLEL_KEY = "parallel"
_PARALLEL_CONTROL_KEYS = frozenset({"wait", "wait-all", "cancel"})


@dataclass(frozen=True)
class _JobStep:
    step: dict[str, Any]
    path: tuple[int, ...]               # 0-based index at each nesting level
    in_parallel_group: bool
    background: bool
    group: dict[str, Any] | None        # innermost enclosing `parallel:` entry
    groups: tuple[dict[str, Any], ...] = ()
    background_id: Any = None

    @property
    def gated(self) -> bool:
        return self.step.get("if") is not None or any(
            g.get("if") is not None for g in self.groups)

    @property
    def group_continue_on_error(self) -> bool:
        return any(g.get("continue-on-error") is True for g in self.groups)

    @property
    def label(self) -> str:
        return ".".join(str(i + 1) for i in self.path)


@dataclass
class _StepWalkStats:
    in_parallel: int = 0
    control: int = 0
    background: int = 0
    malformed: list[tuple[str, str]] | None = None


_GROUP_NOT_A_LIST = "not-a-list"
_GROUP_TOO_DEEP = "too-deep"
_GROUP_ALSO_A_STEP = "also-a-step"
_GROUP_ALSO_A_STEP_NOT_A_LIST = "also-a-step-not-a-list"
_GROUP_ALSO_A_STEP_TOO_DEEP = "also-a-step-too-deep"
_GROUP_CHILD_NOT_A_STEP = "child-not-a-step"
_GROUP_UNKNOWN_KEY = "unknown-key"
_STEP_BACKGROUND_EXPRESSION = "background-expression"

_GROUP_KNOWN_KEYS = frozenset({_PARALLEL_KEY, "if", "name", "id",
                               "continue-on-error", "background"})


def _may_run_in_background(entry: dict[str, Any]) -> bool:
    return "background" in entry and entry["background"] is not False


def _note_background_expression(stats: _StepWalkStats | None,
                                 path: tuple[int, ...],
                                 entry: dict[str, Any]) -> None:
    value = entry.get("background")
    if isinstance(value, str) and "${{" in value:
        _note_malformed(stats, path, _STEP_BACKGROUND_EXPRESSION)


def _is_parallel_group(step: dict[str, Any]) -> bool:
    return _PARALLEL_KEY in step and "run" not in step and "uses" not in step


def _is_step_with_group(step: dict[str, Any]) -> bool:
    return _PARALLEL_KEY in step and ("run" in step or "uses" in step)


def _note_malformed(stats: _StepWalkStats | None, path: tuple[int, ...],
                    shape: str) -> None:
    if stats is not None:
        if stats.malformed is None:
            stats.malformed = []
        stats.malformed.append((".".join(str(n + 1) for n in path), shape))


def _is_control_step(step: dict[str, Any]) -> bool:
    return ("run" not in step and "uses" not in step
            and _PARALLEL_KEY not in step
            and any(k in step for k in _PARALLEL_CONTROL_KEYS))


def _iter_job_steps(
    job: Any, stats: _StepWalkStats | None = None,
) -> Iterator[_JobStep]:
    steps = job.get("steps") if isinstance(job, dict) else None
    if isinstance(steps, list):
        yield from _iter_step_list(steps, (), (), stats, 0,
                                   _WalkGuard({id(steps)}))


_WALK_MAX_ENTRIES = 10_000
_GROUP_CYCLE = "cycle"
_GROUP_OVER_BUDGET = "over-budget"


@dataclass
class _WalkGuard:
    on_path: set[int]
    entries: int = 0
    over_budget_noted: bool = False

    def blocked(self, children: Any) -> str | None:
        if id(children) in self.on_path:
            return _GROUP_CYCLE
        if self.entries >= _WALK_MAX_ENTRIES:
            return _GROUP_OVER_BUDGET
        return None


def _note_blocked(stats: _StepWalkStats | None, path: tuple[int, ...],
                  guard: _WalkGuard, why: str) -> None:
    if why == _GROUP_OVER_BUDGET:
        if guard.over_budget_noted:         # one note per walk, not thousands
            return
        guard.over_budget_noted = True
    _note_malformed(stats, path, why)


def _iter_step_list(
    steps: list[Any], prefix: tuple[int, ...],
    groups: tuple[dict[str, Any], ...], stats: _StepWalkStats | None,
    depth: int, guard: _WalkGuard,
) -> Iterator[_JobStep]:
    group = groups[-1] if groups else None
    for i, step in enumerate(steps):
        guard.entries += 1
        path = prefix + (i,)
        if not isinstance(step, dict):
            if group is not None:
                _note_malformed(stats, path, _GROUP_CHILD_NOT_A_STEP)
            continue
        if _is_parallel_group(step):
            if any(k not in _GROUP_KNOWN_KEYS for k in step):
                _note_malformed(stats, path, _GROUP_UNKNOWN_KEY)
            _note_background_expression(stats, path, step)
            children = step.get(_PARALLEL_KEY)
            if not isinstance(children, list):
                _note_malformed(stats, path, _GROUP_NOT_A_LIST)
            elif depth >= _WALK_MAX_DEPTH:
                _note_malformed(stats, path, _GROUP_TOO_DEEP)
            elif (why := guard.blocked(children)) is not None:
                _note_blocked(stats, path, guard, why)
            else:
                guard.on_path.add(id(children))
                yield from _iter_step_list(children, path, groups + (step,),
                                           stats, depth + 1, guard)
                guard.on_path.discard(id(children))
            continue
        if _is_control_step(step):
            if stats is not None:
                stats.control += 1
            continue
        _note_background_expression(stats, path, step)
        own_background = _may_run_in_background(step)
        background_id = step.get("id") if own_background else next(
            (g.get("id") for g in reversed(groups)
             if _may_run_in_background(g)), None)
        background = own_background or any(
            _may_run_in_background(g) for g in groups)
        if stats is not None:
            stats.in_parallel += group is not None
            stats.background += own_background and group is None
        yield _JobStep(step=step, path=path, in_parallel_group=group is not None,
                       background=background, group=group, groups=groups,
                       background_id=background_id)
        if _is_step_with_group(step):
            children = step.get(_PARALLEL_KEY)
            if not isinstance(children, list):
                _note_malformed(stats, path, _GROUP_ALSO_A_STEP_NOT_A_LIST)
            elif depth >= _WALK_MAX_DEPTH:
                _note_malformed(stats, path, _GROUP_ALSO_A_STEP_TOO_DEEP)
            elif (why := guard.blocked(children)) is not None:
                _note_blocked(stats, path, guard, why)
            else:
                _note_malformed(stats, path, _GROUP_ALSO_A_STEP)
                guard.on_path.add(id(children))
                yield from _iter_step_list(children, path, groups + (step,),
                                           stats, depth + 1, guard)
                guard.on_path.discard(id(children))


def _job_steps(job: Any) -> list[dict[str, Any]]:
    return [s.step for s in _iter_job_steps(job)]


@dataclass(frozen=True)
class _StepTiming:
    top: int                    # index of the top-level `steps:` entry
    grouped: bool               # a child of a `parallel:` group
    until: int | None


def _joins_all(control: dict[str, Any]) -> bool:
    return "wait-all" in control and control["wait-all"] in (None, True)


def _step_timing(job_step: _JobStep, steps: list[Any]) -> _StepTiming:
    top = job_step.path[0]
    until: int | None = None
    if job_step.background:
        until = len(steps)
        sid = job_step.background_id
        for j in range(top + 1, len(steps)):
            s = steps[j]
            if not (isinstance(s, dict) and _is_control_step(s)):
                continue
            waits = s.get("wait")
            waits = waits if isinstance(waits, list) else [waits]
            if _joins_all(s) or (
                    sid is not None and str(sid) in [str(w) for w in waits]):
                until = j
                break
    return _StepTiming(top, job_step.in_parallel_group, until)


def _steps_concurrent(a: _StepTiming, b: _StepTiming) -> bool:
    if a.top > b.top:
        a, b = b, a
    if a.top == b.top:
        return a.grouped and b.grouped
    return a.until is not None and b.top < a.until


def _job_step_timings(job: Any) -> list[tuple[_JobStep, _StepTiming]]:
    steps = job.get("steps") if isinstance(job, dict) else None
    if not isinstance(steps, list):
        return []
    return [(s, _step_timing(s, steps)) for s in _iter_job_steps(job)]


@dataclass(frozen=True)
class _StepSpan:
    job: str
    start_line: int
    end_line: int
    timing: _StepTiming


def _step_spans(text: str,
                unmatched: list[str] | None = None) -> list[_StepSpan]:
    if "parallel" not in text and "background" not in text:
        return []
    try:
        doc = _stable_safe_load(text)
    except yaml.YAMLError:
        return []
    if not (isinstance(doc, dict) and isinstance(doc.get("jobs"), dict)):
        return []
    job_nodes = _job_nodes(text)
    out: list[_StepSpan] = []
    for name, job in doc["jobs"].items():
        timings = _job_step_timings(job)
        if not any(t.grouped or t.until is not None for _, t in timings):
            continue
        job_node = job_nodes.get(name)
        nodes = list(_iter_step_nodes(
            _node_keys(job_node).get("steps")
            if isinstance(job_node, yaml.MappingNode) else None))
        if len(nodes) != len(timings):
            if unmatched is not None:
                unmatched.append(str(name))
            continue
        for (_, timing), node in zip(timings, nodes):
            out.append(_StepSpan(str(name), node.start_mark.line + 1,
                                 node.end_mark.line + 1, timing))
    return out


def _lines_concurrent(spans: list[_StepSpan], a: int, b: int) -> bool:
    def _at(line: int) -> _StepSpan | None:
        return next((s for s in reversed(spans)
                     if s.start_line <= line <= s.end_line), None)
    sa, sb = _at(a), _at(b)
    return (sa is not None and sb is not None and sa is not sb
            and sa.job == sb.job and _steps_concurrent(sa.timing, sb.timing))


def _iter_step_nodes(steps_node: Any, depth: int = 0,
                     guard: _WalkGuard | None = None) -> Iterator[Any]:
    if not isinstance(steps_node, yaml.SequenceNode):
        return
    if guard is None:
        guard = _WalkGuard({id(steps_node)})

    def _descend(children: Any) -> Iterator[Any]:
        if not isinstance(children, yaml.SequenceNode) \
                or depth >= _WALK_MAX_DEPTH or guard.blocked(children):
            return
        guard.on_path.add(id(children))
        yield from _iter_step_nodes(children, depth + 1, guard)
        guard.on_path.discard(id(children))

    for node in steps_node.value:
        guard.entries += 1
        if not isinstance(node, yaml.MappingNode):
            continue
        keys = _node_keys(node)
        if _PARALLEL_KEY in keys and "run" not in keys and "uses" not in keys:
            yield from _descend(keys[_PARALLEL_KEY])
            continue
        if "run" not in keys and "uses" not in keys \
                and any(k in keys for k in _PARALLEL_CONTROL_KEYS):
            continue
        yield node
        if _PARALLEL_KEY in keys:
            yield from _descend(keys[_PARALLEL_KEY])


def _node_keys(node: Any, key: Any = None,
               _path: frozenset[int] = frozenset()) -> dict[Any, Any]:
    if key is None:
        key = _scalar_key
    path = _path | {id(node)}
    own: dict[Any, Any] = {}
    merged: dict[Any, Any] = {}
    for k, v in node.value:
        if getattr(k, "tag", "") == _MERGE_TAG:
            sources = v.value if isinstance(v, yaml.SequenceNode) else [v]
            for src in sources:
                if isinstance(src, yaml.MappingNode) and id(src) not in path:
                    for mk, mv in _node_keys(src, key, path).items():
                        merged.setdefault(mk, mv)
        else:
            own[key(k)] = v
    merged.update(own)
    return merged


_MERGE_TAG = "tag:yaml.org,2002:merge"


def _scalar_key(k: Any) -> Any:
    return getattr(k, "value", None)


def _job_nodes(text: str) -> dict[Any, Any]:
    try:
        root = yaml.compose(text)
    except yaml.YAMLError:
        return {}
    jobs = _node_keys(root).get("jobs") if isinstance(
        root, yaml.MappingNode) else None
    if not isinstance(jobs, yaml.MappingNode):
        return {}
    loader = yaml.SafeLoader("")

    def _key(k: Any) -> Any:
        try:
            key = loader.construct_object(k, deep=True)
            hash(key)
            return key
        except Exception:                       # unhashable or unconstructable
            return None

    merged = _node_keys(jobs, _key)
    merged.pop(None, None)
    return merged


_NOT_READ_AS_STEPS = ("was not read as steps; some raw-text checks may still "
                      "have matched inside it — review it manually")
_GROUP_GAP_SENTENCE = {
    _GROUP_NOT_A_LIST: (
        "is a `parallel:` group whose value is not a list of steps, so it "
        + _NOT_READ_AS_STEPS),
    _GROUP_TOO_DEEP: (
        "is a `parallel:` group nested more than {depth} groups "
        "deep, so it " + _NOT_READ_AS_STEPS),
    _GROUP_ALSO_A_STEP: (
        "is a `parallel:` group that also carries `run:`/`uses:`, which "
        "GitHub does not accept; its own command and its child steps were "
        "scanned, but review it manually"),
    _GROUP_ALSO_A_STEP_NOT_A_LIST: (
        "is a step that also carries `parallel:`, which GitHub does not "
        "accept; its own command was scanned, but its `parallel:` value is "
        "not a list of steps, so that value " + _NOT_READ_AS_STEPS),
    _GROUP_ALSO_A_STEP_TOO_DEEP: (
        "is a step that also carries `parallel:`, which GitHub does not "
        "accept; its own command was scanned, but it sits more than {depth} "
        "groups deep, so its `parallel:` value " + _NOT_READ_AS_STEPS),
    _GROUP_CHILD_NOT_A_STEP: (
        "is an entry of a `parallel:` group that is not a step (a mapping), "
        "so it " + _NOT_READ_AS_STEPS),
    _GROUP_UNKNOWN_KEY: (
        "is a `parallel:` group carrying a key other than `parallel:`, "
        "`if:`, `name:`, `id:`, `continue-on-error:` or `background:`; its "
        "child steps were scanned, but what that key does to them was not "
        "modelled — review it manually"),
    _GROUP_CYCLE: (
        "is a `parallel:` group whose steps are, through a YAML alias, a list "
        "that already holds this group, so it was not entered again; it "
        + _NOT_READ_AS_STEPS),
    _GROUP_OVER_BUDGET: (
        f"is where the walk of this job passed {_WALK_MAX_ENTRIES:,} step "
        "entries (YAML aliases can repeat one group many times), so this "
        "group and every later group in the job " + _NOT_READ_AS_STEPS),
    _STEP_BACKGROUND_EXPRESSION: (
        "has a `background:` value chosen at run time; it was scanned, and "
        "treated as running in the background until a top-level `wait:` "
        "naming it or `wait-all:` — review it manually"),
}


def _parallel_step_stats(
    file_path: Path,
) -> tuple[_StepWalkStats, list[str]]:
    stats = _StepWalkStats()
    gaps: list[str] = []
    text = _read_text_safe(file_path)
    doc = _parse_yaml_text(text, file_path, quiet=True) if text else None
    for job_name, job in _walk_jobs(doc):
        before = len(stats.malformed or [])
        for _ in _iter_job_steps(job, stats):
            pass
        for label, shape in (stats.malformed or [])[before:]:
            gaps.append(f"jobs.{job_name} step {label} "
                        + _GROUP_GAP_SENTENCE[shape].format(
                            depth=_WALK_MAX_DEPTH))
    unmatched: list[str] = []
    if text:
        _step_spans(text, unmatched)
    for job_name in unmatched:
        gaps.append(
            f"jobs.{job_name} holds `parallel:` or background steps whose "
            "source lines could not be found, so which of its steps may run "
            "at the same time was not modelled and the order-dependent "
            "checks fell back to declaration order — review it manually")
    return stats, gaps


def _job_line_in_text(text: str, job_name: str) -> int:
    pattern = re.compile(rf"^[ \t]+{re.escape(job_name)}\s*:", re.MULTILINE)
    m = pattern.search(text)
    if not m:
        return 1
    return text.count("\n", 0, m.start()) + 1


_CREDENTIAL_DIR_COMPONENTS = {
    ".aws", ".ssh", ".kube", ".docker", ".gnupg", ".azure", ".gcloud",
}
_CREDENTIAL_BASENAMES = {
    ".npmrc", ".netrc", ".pypirc", "credentials", "credentials.json", ".env",
}
_CREDENTIAL_BASENAME_GLOBS = (
    "*.pem", "*.key", "id_rsa", "id_rsa*", "id_ed25519", "id_ed25519*",
    "service-account*.json", "*.p12", "*.pfx",
)
_CACHE_UPLOAD_PREFIXES = (
    "actions/cache@", "actions/cache/save@", "actions/cache/restore@",
    "actions/upload-artifact@", "actions/upload-pages-artifact@",
)


def _path_is_credential_bearing(path_line: str) -> bool:
    p = path_line.strip().strip('"').strip("'")
    if not p:
        return False
    components = [c for c in re.split(r"[\\/]+", p) if c not in ("", "~", ".")]
    if not components:
        return False
    if any(c.lower() in _CREDENTIAL_DIR_COMPONENTS for c in components):
        return True
    base = components[-1].lower()
    if base in _CREDENTIAL_BASENAMES:
        return True
    return any(fnmatch.fnmatch(base, g) for g in _CREDENTIAL_BASENAME_GLOBS)


def _correlation_credential_file_in_cache_or_artifact(
    file_path: Path,
) -> Iterator[RawHit]:
    text = _read_text_safe(file_path)
    if not text:
        return
    doc = _parse_yaml_text(text, file_path)
    if not isinstance(doc, dict):
        return
    for job_name, job in _walk_jobs(doc):
        for step in _job_steps(job):
            uses = step.get("uses", "")
            if not isinstance(uses, str) or not any(
                uses.startswith(p) for p in _CACHE_UPLOAD_PREFIXES
            ):
                continue
            with_block = step.get("with") or {}
            if not isinstance(with_block, dict):
                continue
            raw_path = with_block.get("path")
            if not isinstance(raw_path, str):
                continue
            hit_line = next(
                (
                    pl.strip() for pl in raw_path.splitlines()
                    if _path_is_credential_bearing(pl)
                ),
                None,
            )
            if hit_line is not None:
                line = _job_line_in_text(text, job_name)
                yield RawHit(
                    line=line,
                    evidence=(
                        f"{line:>4}: jobs.{job_name} caches/uploads "
                        f"credential-bearing path `{hit_line}` <-- here"
                    ),
                    match_text=hit_line,
                    derived=True,
                )




_RUN_KEY_PREFIX = r"""[ \t]*(?:-[ \t]+)?["']?run["']?[ \t]*:[ \t]*"""
_CMD_START = (
    r"(?:^(?:" + _RUN_KEY_PREFIX + r")?[ \t]*"
    r"|(?<=[\n;&|()])[ \t]*"
    r"|(?<=\{)[ \t]+)"
)
_CMD_WRAPPERS = (
    "!", "if", "while", "until", "then", "else", "do",
    "sudo", "command", "time", "nice", "ionice", "exec", "env",
    "xvfb-run", "nohup", "setsid", "stdbuf", "timeout", "retry",
)
_NOT_ONE_QUOTED_WORD = (
    r"(?!\"[^\"]*\"(?![^\s;&|]))(?!'[^']*'(?![^\s;&|]))"
)
_CMD_WRAPPER_ALT = "|".join(re.escape(w) for w in _CMD_WRAPPERS)
_WRAPPER_OPT_VALUE = (
    r"(?!(?:" + _CMD_WRAPPER_ALT + r")[ \t])"
    r"(?!export[ \t]+[A-Za-z_][A-Za-z0-9_]*=)"
    r"(?!(?:[A-Za-z_][A-Za-z0-9_]*=[^\s;&|]*|\d[\w.]*)[ \t]+(?![ \t\d-]))"
    r"[^-\s;&|][^\s;&|]*"
)
_CMD_PREFIX = (
    r"(?:"
    r"(?:" + _CMD_WRAPPER_ALT + r")"
    r"(?:[ \t]+-[\w-]*(?:[ \t]+" + _WRAPPER_OPT_VALUE + r")?){0,16}"
    r"(?:[ \t]+\d[\w.]*)?[ \t]+"
    r"|(?:export[ \t]+)?[A-Za-z_][A-Za-z0-9_]*="
    r"(?:\"[^\"]*\"|'[^']*'|" + _NOT_ONE_QUOTED_WORD + r"[^\s;&|]*)[ \t]+"
    r"){0,64}"
)
_YARN_OPT_VALUE = (
    r"(?:\"[^\"]*\"|'[^']*'|" + _NOT_ONE_QUOTED_WORD + r"[^\s;&|]+)"
)
_INSTALL_DIR_VALUE = (
    r"(?:\"[^\"]*\"|'[^']*'|" + _NOT_ONE_QUOTED_WORD
    + r"(?:\$\{\{[^}\n]*\}\}|\$(?!\{\{)|[^\s;&|$])+)"
)
_INSTALL_CMD_RE = re.compile(
    _CMD_START + _CMD_PREFIX +
    r"(?<![\w./-])(?P<cmd>"
    r"npm(?:\s+--prefix(?:=" + _INSTALL_DIR_VALUE + r"|[ \t]+"
    r"(?!-[\w-]+(?:=[^\s;&|]+)?(?![^\s;&|]))" + _INSTALL_DIR_VALUE
    + r")){0,1}\s+(?:ci|install|i)(?![\w-])"
    r"|pnpm(?:\s+(?:-C|--dir)(?:=" + _INSTALL_DIR_VALUE + r"|[ \t]+"
    r"(?!-[\w-]+(?:=[^\s;&|]+)?(?![^\s;&|]))" + _INSTALL_DIR_VALUE
    + r")){0,1}\s+(?:install|i)(?![\w-])"
    r"|yarn(?:\s+--cwd(?:=" + _INSTALL_DIR_VALUE + r"|[ \t]+"
    r"(?!-[\w-]+(?:=[^\s;&|]+)?(?![^\s;&|]))" + _INSTALL_DIR_VALUE
    + r")){0,1}\s+install(?![\w-])"
    r"|yarn(?!\s+-{0,2}(?:version|help|[vV]|h)(?![\w-]))"
    r"(?:\s+-[\w-]+(?:=" + _INSTALL_DIR_VALUE + r"|[ ]"
    r"(?!-[\w-]+(?:=[^\s;&|]+)?(?![^\s;&|]))" + _INSTALL_DIR_VALUE + r")?){0,32}"
    r"\s*(?:$|[\n;&|])"
    r")",
    re.MULTILINE,
)
_OPTIONED_INSTALL_MANAGER_RE = re.compile(
    _CMD_START + _CMD_PREFIX + r"(?<![\w./-])(?P<cmd>npm|pnpm|yarn)(?=[ \t]+-)",
    re.MULTILINE,
)
_IGNORE_SCRIPTS_RE = re.compile(r"--ignore-scripts(?![\w-])")

_GLOBAL_FLAGS = {"-g", "--global"}
_INSTALL_VALUE_FLAGS = {
    "-C", "--cwd", "--dir", "--prefix", "--filter", "-F", "--filter-prod",
    "--registry", "--network-timeout", "--network-concurrency",
    "--cache-folder", "--modules-folder", "--mutex", "--store-dir",
    "--modules-dir", "--lockfile-dir", "--virtual-store-dir", "--reporter",
    "--loglevel", "--config", "--userconfig", "--cache", "--workspace",
    "--use-yarnrc", "--resolution-mode", "--package-import-method",
    "--node-linker", "--public-hoist-pattern", "--omit", "--include",
}
_INSTALL_BOOLEAN_FLAGS = {
    "--save", "-S", "--save-dev", "-D", "--save-prod", "-P", "--save-optional",
    "-O", "--save-exact", "-E", "--save-peer", "--no-save", "--production",
    "--legacy-peer-deps", "--force", "-f", "--ignore-scripts", "--no-audit",
    "--no-fund", "--dry-run", "--global-style", "--package-lock-only",
    "--prefer-offline", "--prefer-online", "--offline", "--audit", "--fund",
    "--strict-peer-deps", "--install-links", "--foreground-scripts",
    "--verbose", "--silent", "-s", "--quiet", "--json", "--long", "--parseable",
    "--no-package-lock", "--no-bin-links",
    "--frozen-lockfile", "--no-frozen-lockfile", "--prod", "--dev",
    "--shamefully-hoist", "--lockfile-only", "--fix-lockfile", "--recursive",
    "-r", "-w", "--workspace-root", "--no-optional", "--ignore-workspace",
    "--strict-peer-dependencies", "--no-strict-peer-dependencies",
    "--side-effects-cache", "--no-verify-store-integrity",
    "--immutable", "--frozen-lockfile", "--ignore-optional",
    "--ignore-engines", "--check-files", "--non-interactive", "--pure-lockfile",
    "--no-lockfile", "--immutable-cache", "--inline-builds", "--ignore-platform",
}
_PKG_SPEC_RE = re.compile(
    r"^(?:(?:git\+|https?://|file:|link:|github:|npm:|workspace:).+"
    r"|(?:@[A-Za-z0-9._-]+/)?[A-Za-z0-9._-]+(?:@[^\s]+)?)$"
)
_INSTALL_SUBCOMMANDS = {
    "npm": {"ci", "install", "i"},
    "pnpm": {"install", "i"},
    "yarn": {"install"},
}
_INFORMATION_FLAGS = {"-h", "--help", "-v", "-V", "--version"}
_MANAGER_VALUE_FLAGS = {"npm": {"-w"}}


def _takes_value(manager: str, flag: str) -> bool | None:
    if flag in _MANAGER_VALUE_FLAGS.get(manager, ()):
        return True
    if flag in _INSTALL_VALUE_FLAGS:
        return True
    if flag in _INSTALL_BOOLEAN_FLAGS:
        return False
    return None


def _qualifying_install(command: str) -> list[str] | None:
    for segment in _install_command_segments(command):
        tokens = _tree_install_argv(segment)
        if tokens is not None:
            return tokens
    return None


def _install_manager(command: str) -> str | None:
    tokens = _qualifying_install(command)
    return tokens[0] if tokens else None


_INSTALL_DIRECTORY_FLAGS = {
    "npm": {"--prefix", "-C"},
    "pnpm": {"-C", "--dir"},
    "yarn": {"--cwd"},
}
_UNVERIFIABLE_INSTALL_PIN_DIR = "\x00unverifiable-install-pin-dir"


def _cli_option_value(tokens: list[str], index: int) -> tuple[str | None, int]:
    if index >= len(tokens) or tokens[index].startswith("-"):
        return None, index
    return _join_expression_tokens(tokens, index + 1, tokens[index])


def _join_expression_tokens(
    tokens: list[str], index: int, first: str,
) -> tuple[str, int]:
    parts = [first]
    opened = first.rfind("${{") > first.rfind("}}")
    while opened and index < len(tokens):
        part = tokens[index]
        parts.append(part)
        start, end = part.rfind("${{"), part.rfind("}}")
        if start >= 0 or end >= 0:
            opened = start > end
        index += 1
    return " ".join(parts), index


def _install_directory_flag(command: str) -> tuple[bool, str | None]:
    tokens = _qualifying_install(command)
    if not tokens:
        return False, None
    manager = tokens[0]
    flags = _INSTALL_DIRECTORY_FLAGS.get(manager, set())
    present = False
    value = None
    i = 1
    while i < len(tokens):
        token = tokens[i]
        matched = next((flag for flag in flags
                        if token == flag or token.startswith(flag + "=")), None)
        if matched is None:
            i += 1
            continue
        present = True
        if token == matched:
            value, i = _cli_option_value(tokens, i + 1)
            continue
        value, i = _join_expression_tokens(
            tokens, i + 1, token[len(matched) + 1:])
    return present, value


def _tree_install_argv(segment: str) -> list[str] | None:
    direct = _INSTALL_CMD_RE.search(segment)
    m = direct or _OPTIONED_INSTALL_MANAGER_RE.search(segment)
    if m is None or _IGNORE_SCRIPTS_RE.search(segment):
        return None
    tail = segment[m.start("cmd"):]
    try:
        tokens = shlex.split(tail, comments=False)
    except ValueError:
        tokens = tail.split()
    if not tokens or tokens[0] not in _INSTALL_SUBCOMMANDS:
        return None
    manager = tokens[0]
    i = 1
    while i < len(tokens) and tokens[i].startswith("-"):
        flag, eq, _ = tokens[i].partition("=")
        if flag in _GLOBAL_FLAGS or flag in _INFORMATION_FLAGS:
            return None
        if eq:
            _, i = _join_expression_tokens(tokens, i + 1, tokens[i])
            continue
        arity = _takes_value(manager, flag)
        if arity:
            value, i = _cli_option_value(tokens, i + 1)
            if value is None:
                return None
        elif arity is False:
            i += 1
        elif (i + 1 < len(tokens) and not tokens[i + 1].startswith("-")
              and tokens[i + 1].rstrip(")")
              not in _INSTALL_SUBCOMMANDS[manager]):
            i += 2
        else:
            i += 1
    if i == len(tokens):
        return tokens if manager == "yarn" and direct is not None else None
    subcommand = tokens[i].rstrip(")")
    if subcommand not in _INSTALL_SUBCOMMANDS[manager]:
        return None
    i += 1
    positionals_can_exclude = subcommand != "ci" and "${{" not in tail
    while i < len(tokens):
        tok = tokens[i]
        if tok in _GLOBAL_FLAGS:
            return None
        if tok.startswith("-"):
            if "=" in tok or _takes_value(manager, tok) is False:
                i += 1
                continue
            if i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
                i += 2
                continue
            i += 1
            continue
        if positionals_can_exclude and _PKG_SPEC_RE.match(tok):
            return None
        i += 1
    return tokens
_SECRET_REF_RE = re.compile(r"secrets\.([A-Za-z_][A-Za-z0-9_-]*)")
_GITHUB_TOKEN_NAMES = {"github_token", "githubtoken"}


def _job_secret_refs(job: Any, doc: Any = None) -> list[str]:
    if not isinstance(job, dict):
        return []
    scopes: list[Any] = [job]
    if isinstance(doc, dict) and doc.get("env") is not None:
        scopes.append({"env": doc.get("env")})
    blob_parts: list[str] = []
    for scope in scopes:
        try:
            blob_parts.append(
                yaml.safe_dump(scope, default_flow_style=False, sort_keys=False)
            )
        except yaml.YAMLError:      # pragma: no cover - defensive
            blob_parts.append(str(scope))
    blob = "\n".join(blob_parts)
    names = []
    for name in _SECRET_REF_RE.findall(blob):
        if name.lower() in _GITHUB_TOKEN_NAMES:
            continue
        if name not in names:
            names.append(name)
    if isinstance(job.get("secrets"), str) and job["secrets"].strip() == "inherit":
        names.append("<secrets: inherit>")
    return names


def _write_scopes(perms: Any) -> list[str]:
    if isinstance(perms, str):
        return ["write-all"] if perms.strip() == "write-all" else []
    if not isinstance(perms, dict):
        return []
    return [
        str(k) for k, v in perms.items()
        if isinstance(v, str) and v.strip().lower() == "write"
    ]


def _job_effective_write_scopes(doc: dict[str, Any], job: dict[str, Any]) -> list[str]:
    if "permissions" in job:
        return _write_scopes(job.get("permissions"))
    return _write_scopes(doc.get("permissions"))


def _strip_shell_comment(line: str) -> str:
    out: list[str] = []
    for ch, is_syntax in _shell_scan(line):
        if is_syntax and ch == "#" and (not out or out[-1].isspace()):
            break
        out.append(ch)
    return "".join(out)


def _shell_scan(text: str) -> Iterator[tuple[str, bool]]:
    quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote != "'" and ch == "\\" and i + 1 < n:
            yield ch, False
            yield text[i + 1], False
            i += 2
            continue
        if quote:
            yield ch, False
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            yield ch, False
            i += 1
            continue
        yield ch, True
        i += 1


def _install_command_segments(command: str) -> list[str]:
    marked = list(_shell_scan(command))
    segments: list[str] = []
    current: list[str] = []
    i = 0
    while i < len(marked):
        ch, is_syntax = marked[i]
        if is_syntax and ch in ";&|":
            segments.append("".join(current))
            current = []
            nxt = marked[i + 1] if i + 1 < len(marked) else None
            i += 2 if nxt and nxt[1] and nxt[0] == ch else 1
            continue
        current.append(ch)
        i += 1
    segments.append("".join(current))
    return segments


def _shell_commands(lines: list[str]) -> Iterator[tuple[int, str, str]]:
    idx = 0
    while idx < len(lines):
        first = idx
        parts: list[str] = []
        while True:
            stripped = _strip_shell_comment(lines[idx])
            parts.append(stripped.rstrip().rstrip("\\"))
            if stripped.rstrip().endswith("\\") and idx + 1 < len(lines):
                idx += 1
                continue
            break
        yield first + 1, lines[first], " ".join(parts)
        idx += 1


def _is_unprotected_install(command: str) -> bool:
    return _qualifying_install(command) is not None


def _scalar_has_unprotected_install(scalar: str) -> bool:
    return any(
        _is_unprotected_install(cmd)
        for _line, _raw, cmd in _shell_commands(scalar.splitlines())
    )


_RUN_KEY_LINE_RE = re.compile(r"""^(\s*)(?:-\s+)?["']?run["']?\s*:\s*(.*)$""")
_BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?\d*\s*(#.*)?$")


def _run_scalar_line_numbers(text: str) -> set[int]:
    shell: set[int] = set()
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = _RUN_KEY_LINE_RE.match(lines[i])
        if m is None:
            i += 1
            continue
        indent = len(m.group(1))
        rest = m.group(2).strip()
        if rest and not _BLOCK_SCALAR_RE.match(rest):
            shell.add(i + 1)
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if not nxt.strip():
                    break
                if len(nxt) - len(nxt.lstrip()) <= indent:
                    break
                shell.add(j + 1)
                j += 1
            i = j
            continue
        j = i + 1
        while j < len(lines):
            nxt = lines[j]
            if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent:
                break
            if nxt.strip():
                shell.add(j + 1)
            j += 1
        i = j
    return shell


def _run_scalar_starts(text: str) -> set[int]:
    starts: set[int] = set()
    lines = text.splitlines()
    shell = _run_scalar_line_numbers(text)
    for i, line in enumerate(lines):
        m = _RUN_KEY_LINE_RE.match(line)
        if m is None:
            continue
        rest = m.group(2).strip()
        if rest and not _BLOCK_SCALAR_RE.match(rest):
            starts.add(i + 1)             # inline scalar: the key's own line
            continue
        for j in range(i + 1, len(lines) + 1):   # block scalar: its first body line
            if j + 1 in shell:
                starts.add(j + 1)
                break
    return starts


_HEREDOC_OPEN_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _heredoc_delimiter(command: str) -> str | None:
    syntax = [is_syntax for _ch, is_syntax in _shell_scan(command)]
    for match in _HEREDOC_OPEN_RE.finditer(command):
        at = match.start()
        if at + 1 < len(syntax) and syntax[at] and syntax[at + 1]:
            return match.group(2)
    return None


def _install_line(
    text: str, job_range: tuple[int, int] | None
) -> tuple[int, str, str] | None:
    found = _install_lines(text, job_range)
    return found[0] if found else None


def _install_lines(
    text: str, job_range: tuple[int, int] | None
) -> list[tuple[int, str, str]]:
    lines = text.splitlines()
    shell_lines = _run_scalar_line_numbers(text)
    start, end = job_range if job_range else (1, len(lines))
    out = []
    for line_no, raw, cmd in _shell_commands(lines):
        if line_no < start or line_no > min(end, len(lines)):
            continue
        if line_no not in shell_lines:
            continue
        if _is_unprotected_install(cmd):
            out.append((line_no, raw, cmd))
    return out


_PACKAGE_MANAGER_PIN_RE = re.compile(
    r"\"packageManager\"\s*:\s*\"(npm|pnpm|yarn)@((\d+)[^\"+]*)"
)
_ALLOWLIST_KEY_RE = re.compile(r"(allowBuilds|onlyBuiltDependencies)")
_ALLOWLIST_DISABLE_RE = re.compile(
    r"(allowBuilds|onlyBuiltDependencies)\s*(?:\[\s*\])?\s*[:=]\s*"
    r"(?:false|\[\s*\]|\{\s*\})"
)
_COMMENT_TAIL_RE = re.compile(r"(?:^|\s)#.*$")
_ALLOWLIST_TARGET = r"[^\s'\"]*(?:pnpm-workspace\.ya?ml|package\.json|\.npmrc)"
_ALLOWLIST_WRITE_RES = (
    re.compile(r"\b(?:yq|sed|perl|dasel|sponge|crudini)\b.*"
               r"(?:^|\s)(?:-i|--in-?place)(?:=\S*)?(?:\s+\S+)*?\s+"
               + _ALLOWLIST_TARGET + r"(?:\s|$)"),
    re.compile(r"(?:>>?\s*|\|\s*tee\s+(?:-a\s+)?)" + _ALLOWLIST_TARGET),
    re.compile(r"pnpm\s+config\s+set\s+\S*"
               r"(?:allowBuilds|onlyBuiltDependencies)"),
)
_INERT_PRINT_RE = re.compile(r"^(?:echo|printf)\b(?![^>]*(?:>|\|\s*tee\b))")


def _writes_the_build_allowlist(code: str) -> bool:
    return any(r.search(code) for r in _ALLOWLIST_WRITE_RES)


def _repo_root_for_workflow(file_path: Path) -> Path | None:
    parts = file_path.resolve().parts
    if len(parts) < 4 or parts[-2] != "workflows" or parts[-3] != ".github":
        return None
    return Path(*parts[:-3])


def _package_manager_pin(root: Path | None) -> tuple[str, int, str] | None:
    if root is None:
        return None
    try:
        blob = (root / "package.json").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = _PACKAGE_MANAGER_PIN_RE.search(blob)
    if m is None:
        return None
    return m.group(1), int(m.group(3)), m.group(2)


_STATIC_CD_RE = re.compile(
    r"^cd\s+(\"[^\"$`]+\"|'[^']+'|[^\s;&|<>$`\"']+)\s*$")


def _segments_before_install(
    text: str,
    job_range: tuple[int, int] | None,
    candidates: list[tuple[int, str, str]],
    ordinal: int,
) -> list[tuple[int, str]]:
    lines = text.splitlines()
    shell_lines = _run_scalar_line_numbers(text)
    start, end = job_range if job_range else (1, len(lines))
    out: list[tuple[int, str]] = []
    seen = 0
    for line_no, _raw, cmd in _shell_commands(lines):
        if line_no < start or line_no > min(end, len(lines)):
            continue
        if line_no not in shell_lines:
            continue
        if not _is_unprotected_install(cmd):
            out.extend(
                (line_no, seg) for seg in _install_command_segments(cmd))
            continue
        counted = False
        for seg in _install_command_segments(cmd):
            if not counted and _tree_install_argv(seg) is not None:
                if seen == ordinal:
                    return out
                seen += 1
                counted = True  # one candidate per line, as `_install_lines`
                continue
            out.append((line_no, seg))
    return out


def _install_pin_directory(
    text: str,
    doc: dict,
    job: Any,
    job_name: str,
    job_range: tuple[int, int] | None,
    candidates: list[tuple[int, str, str]],
    ordinal: int,
    marks: list[Any] | None,
    include_flag: bool = True,
) -> str | None:
    install_line = candidates[ordinal][0]
    step = max(
        (m for m in (marks or [])
         if m.job == job_name and m.run_line is not None
         and m.start_line <= install_line <= m.end_line),
        key=lambda m: m.run_line,
        default=None,
    )
    if step is not None and step.working_directory:
        if _EXPRESSION_TOKEN_RE.search(step.working_directory):
            return None
        base = _resolve_path(".", step.working_directory)
        if os.path.isabs(base):
            return None
    else:
        base = _default_working_directory(doc, job)
        if base.startswith(_OPAQUE_DIR) or os.path.isabs(base):
            return None
    if step is not None:
        for cmd_line, cmd in _segments_before_install(
                text, job_range, candidates, ordinal):
            if cmd_line < step.run_line:
                continue
            run_key = _RUN_KEY_LINE_RE.match(cmd)
            if run_key is not None:
                cmd = run_key.group(2)
            stripped = _command_after_assignments(cmd).strip()
            if stripped != "cd" and not stripped.startswith("cd "):
                continue
            m = _STATIC_CD_RE.match(stripped)
            if m is None:
                return None
            target = m.group(1)
            if len(target) > 1 and target[0] in "\"'" and target[-1] == target[0]:
                target = target[1:-1]
            if target == "-":  # `cd -` goes to $OLDPWD — unknowable here.
                return None
            if target.startswith("/") or _RUNNER_ABSOLUTE_RE.match(target):
                return None
            base = _resolve_path(base, target)
    flag_present, flag_dir = _install_directory_flag(candidates[ordinal][2])
    if flag_present and include_flag:
        if (not flag_dir or _EXPRESSION_TOKEN_RE.search(flag_dir)
                or "$" in flag_dir or "`" in flag_dir):
            return _UNVERIFIABLE_INSTALL_PIN_DIR
        if (flag_dir.startswith("~")
                or flag_dir.startswith("/")
                or _RUNNER_ABSOLUTE_RE.match(flag_dir)):
            return None
        base = _resolve_path(base, flag_dir)
    if base == ".." or base.startswith("../"):
        return None
    return base


def _package_manager_pin_at(
    root: Path | None, rel_dir: str | None
) -> tuple[tuple[str, int, str] | None, str | None]:
    if root is None:
        return None, None
    if rel_dir == _UNVERIFIABLE_INSTALL_PIN_DIR:
        return None, rel_dir
    if rel_dir and rel_dir != ".":
        root_res = root.resolve()
        candidate = (root_res / rel_dir).resolve()
        manifest = (candidate / "package.json").resolve()
        if (candidate != root_res and root_res in candidate.parents
                and manifest != root_res and root_res in manifest.parents):
            pin = _package_manager_pin(candidate)
            if pin is not None:
                return pin, rel_dir
    return _package_manager_pin(root), None


def _pin_phrase(pin: tuple[str, int, str], origin: str | None) -> str:
    if origin:
        return (f"the installed package (`{origin}`) pins "
                f"`{pin[0]}@{pin[2]}` via its `packageManager`")
    return f"this repo pins `{pin[0]}@{pin[2]}` via `packageManager`"


def _pnpm_build_allowlist(root: Path | None) -> str | None:
    if root is None:
        return None

    def _verdict(value: Any) -> str | None:
        if isinstance(value, dict):
            return "permissive" if any(value.values()) else "restrictive"
        if isinstance(value, list):
            return "permissive" if value else "restrictive"
        return None

    for name in ("pnpm-workspace.yaml", "pnpm-workspace.yml"):
        try:
            text = (root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            doc = _stable_safe_load(text)
        except yaml.YAMLError:
            return None
        if not isinstance(doc, dict):
            break
        for key in ("allowBuilds", "onlyBuiltDependencies"):
            if key in doc:
                verdict = _verdict(doc.get(key))
                if verdict is not None:
                    return verdict
        break

    try:
        blob = (root / "package.json").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        pkg = json.loads(blob)
    except json.JSONDecodeError:
        return None
    if not isinstance(pkg, dict):
        return None
    pnpm_cfg = pkg.get("pnpm")
    if not isinstance(pnpm_cfg, dict):
        return None
    for key in ("onlyBuiltDependencies", "allowBuilds"):
        if key in pnpm_cfg:
            return _verdict(pnpm_cfg.get(key))
    return None


def _allowlist_writes(
    text: str, job_range: tuple[int, int] | None
) -> list[tuple[int, bool, str]]:
    lines = text.splitlines()
    shell_lines = _run_scalar_line_numbers(text)
    start, end = job_range if job_range else (1, len(lines))
    writes: list[tuple[int, bool, str]] = []
    for idx in range(max(start, 1), min(end, len(lines)) + 1):
        if idx not in shell_lines:
            continue
        raw = lines[idx - 1]
        for whole in _pipeline_command_segments(_COMMENT_TAIL_RE.sub("", raw)):
            seg = _command_after_assignments(whole)
            if not seg.strip():
                logger.debug(
                    "P14.25: line %d assigns allowlist-shaped text but runs "
                    "no command — not a mitigation: %s", idx, raw.strip(),
                )
                continue
            if not _ALLOWLIST_KEY_RE.search(seg):
                continue
            if not _writes_the_build_allowlist(seg):
                logger.debug(
                    "P14.25: line %d mentions a build allowlist but does not "
                    "write it — not a mitigation: %s", idx, raw.strip(),
                )
                continue
            if _INERT_PRINT_RE.match(seg.strip()):
                logger.debug(
                    "P14.25: line %d only PRINTS an allowlist mutation — not "
                    "a mitigation: %s", idx, raw.strip(),
                )
                continue
            writes.append(
                (idx, bool(_ALLOWLIST_DISABLE_RE.search(seg)), raw.strip(),
                 seg)
            )
    return writes


def _allowlist_write_rel_target(
    seg: str,
    line_no: int,
    doc: dict,
    job: Any,
    job_name: str,
    marks: list[Any] | None,
) -> str | None:
    if _ALLOWLIST_WRITE_RES[2].search(seg):
        raw_target = ".npmrc"
    else:
        m = re.search(_ALLOWLIST_TARGET, seg)
        if m is None:
            return None
        raw_target = m.group(0)
    step = max(
        (mk for mk in (marks or [])
         if mk.job == job_name and mk.run_line is not None
         and mk.start_line <= line_no <= mk.end_line),
        key=lambda mk: mk.run_line,
        default=None,
    )
    if step is not None and step.working_directory:
        if _EXPRESSION_TOKEN_RE.search(step.working_directory):
            return None
        base = _resolve_path(".", step.working_directory)
        if os.path.isabs(base):
            return None
    else:
        base = _default_working_directory(doc, job)
        if base.startswith(_OPAQUE_DIR) or os.path.isabs(base):
            return None
    rel = _resolve_path(base, raw_target)
    if os.path.isabs(rel) or rel == ".." or rel.startswith("../"):
        return None
    return rel


def _install_workspace_config_dir(root: Path | None, install_rel: str) -> str:
    if root is None:
        return install_rel
    root_res = root.resolve()
    d = install_rel
    while True:
        cand = root_res if d == "." else (root_res / d).resolve()
        if (cand == root_res or root_res in cand.parents) and any(
                (cand / n).is_file()
                for n in ("pnpm-workspace.yaml", "pnpm-workspace.yml")):
            return d
        if d == ".":
            break
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent or "."
    return install_rel


def _allowlist_write_covers(
    target_rel: str | None, install_rel: str, config_dir: str
) -> bool:
    if target_rel is None:
        return False
    parent, _, name = target_rel.rpartition("/")
    parent = parent or "."
    if name in ("pnpm-workspace.yaml", "pnpm-workspace.yml", ".npmrc"):
        return parent in (install_rel, config_dir)
    if name == "package.json":
        return parent == config_dir
    return False


def _builds_disabled_at(
    writes: list[tuple[int, bool, str, ...]], install_line: int,
    concurrent: Callable[[int, int], bool] | None = None,
) -> str | None:
    def _racing(w: tuple[int, bool, str, ...]) -> bool:
        return concurrent is not None and concurrent(w[0], install_line)
    if any(_racing(w) and not w[1] for w in writes):
        return None
    prior = [w for w in writes if w[0] < install_line and not _racing(w)]
    if prior and prior[-1][1]:
        return prior[-1][2]
    return None


_SHELL_SEGMENT_RE = re.compile(r"(?:;|&&|\|\||&(?!&))")
_QUOTED_RUN_RE = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
_LEADING_ASSIGNMENT_RE = re.compile(
    r"^\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*="
    r"(?:'[^']*'|\"(?:\\.|[^\"\\])*\"|\S*)\s*"
)


def _command_after_assignments(segment: str) -> str:
    prev = None
    out = segment
    while out != prev:
        prev = out
        out = _LEADING_ASSIGNMENT_RE.sub("", out, count=1)
    return out


def _pipeline_command_segments(line: str) -> list[str]:
    masked = _QUOTED_RUN_RE.sub(lambda m: "x" * len(m.group(0)), line)
    out, prev = [], 0
    for m in _SHELL_SEGMENT_RE.finditer(masked):
        out.append(line[prev:m.start()])
        prev = m.end()
    out.append(line[prev:])
    return [s for s in out if s.strip()]


def _manager_condition_note(
    manager: str | None,
    command: str,      # every `run:` scalar in the job, joined
    pin: tuple[str, int, str] | None,
    allowlist: str | None,
    pin_origin: str | None = None,
) -> str:
    target_pin_unverifiable = pin_origin == _UNVERIFIABLE_INSTALL_PIN_DIR
    if manager == "npm":
        pinned = re.search(r"(?<![\w.-])npm@[\^~]?(\d+)", command)
        if pinned:
            version = (
                f"this job installs npm {pinned.group(1)} explicitly, and that "
                f"major still runs them"
            )
        elif pin and pin[0] == "npm":
            version = (
                _pin_phrase(pin, pin_origin)
                + ", and that major "
                + ("does not run them by default" if pin[1] >= 12
                   else "still runs them")
            )
        else:
            version = (
                "the target packageManager pin cannot be verified because "
                "its directory is dynamic, so confirm it before treating "
                "this as closed" if target_pin_unverifiable else
                "the npm major your runner resolves is not visible in this "
                "YAML, so confirm it before treating this as closed"
            )
        return (
            "npm runs dependency `preinstall`/`install`/`postinstall` scripts "
            "by default through npm 11; npm v12 (announced 2026-06-09, shipped "
            f"2026-07-08) turns them off by default — {version}."
        )
    if manager == "pnpm":
        base = (
            "pnpm 9 and earlier run dependency lifecycle scripts by default; "
            "pnpm 10 and later block them unless the package is allow-listed "
            "in `onlyBuiltDependencies` / `allowBuilds`"
        )
        signals: list[str] = []
        if pin and pin[0] == "pnpm":
            signals.append(_pin_phrase(pin, pin_origin))
        elif target_pin_unverifiable and allowlist in (
                "permissive", "restrictive"):
            signals.append(
                "the target packageManager pin cannot be verified because "
                "its directory is dynamic"
            )
        if allowlist == "permissive":
            signals.append(
                "and its committed allowlist still permits at least one "
                "package to build, so scripts run for those"
            )
        elif allowlist == "restrictive":
            signals.append(
                "and its committed allowlist permits nothing to build — but a "
                "committed file is not the file at install time, so confirm no "
                "step rewrites it"
            )
        if signals:
            return base + " — " + " ".join(signals) + "."
        if target_pin_unverifiable:
            return (
                base + " — the target packageManager pin cannot be verified "
                "because its directory is dynamic, so confirm it before "
                "treating this as closed."
            )
        return (
            base + " — which major your runner resolves is not visible in this "
            "YAML, so confirm it before treating this as closed."
        )
    if manager == "yarn":
        if pin and pin[0] == "yarn":
            era = (
                "Classic, which runs them" if pin[1] < 2
                else "Berry, where the `enableScripts` setting governs them"
            )
            return (
                "Yarn Classic (1.x) runs dependency lifecycle scripts by "
                "default; Yarn Berry (2+) is governed by its `enableScripts` "
                f"setting — {_pin_phrase(pin, pin_origin)}, i.e. {era}."
            )
        if target_pin_unverifiable:
            return (
                "Yarn Classic (1.x) runs dependency lifecycle scripts by "
                "default; Yarn Berry (2+) is governed by its `enableScripts` "
                "setting — the target packageManager pin cannot be verified "
                "because its directory is dynamic, so confirm it before "
                "treating this as closed."
            )
        return (
            "Yarn Classic (1.x) runs dependency lifecycle scripts by default; "
            "Yarn Berry (2+) is governed by its `enableScripts` setting — "
            "which line your runner resolves is not visible in this YAML, so "
            "confirm it before treating this as closed."
        )
    return (      # pragma: no cover - defensive
        "whether the install runs dependency lifecycle scripts depends on the "
        "package manager version and configuration your runner resolves."
    )


def _job_run_texts(job: Any) -> list[str]:
    return [s["run"] for s in _job_steps(job) if isinstance(s.get("run"), str)]


def _correlation_install_scripts_in_privileged_job(
    file_path: Path,
) -> Iterator[RawHit]:
    text = _read_text_safe(file_path)
    if not text:
        return
    doc = _parse_yaml_text(text, file_path)
    if not isinstance(doc, dict):
        return
    ranges = {name: (start, end) for name, start, end in job_line_ranges(file_path)}
    root = _repo_root_for_workflow(file_path)
    allowlist = _pnpm_build_allowlist(root)
    marks = _step_marks(text)

    def _pin_for_install(
        job: Any,
        job_name: str,
        candidates: list[tuple[int, str, str]],
        ordinal: int,
    ) -> tuple[tuple[str, int, str] | None, str | None]:
        rel = _install_pin_directory(
            text, doc, job, job_name, ranges.get(job_name),
            candidates, ordinal, marks)
        return _package_manager_pin_at(root, rel)

    def _launch_pin_for_install(
        job: Any,
        job_name: str,
        candidates: list[tuple[int, str, str]],
        ordinal: int,
    ) -> tuple[tuple[str, int, str] | None, str | None] | None:
        if not _install_directory_flag(candidates[ordinal][2])[0]:
            return None
        rel = _install_pin_directory(
            text, doc, job, job_name, ranges.get(job_name),
            candidates, ordinal, marks, include_flag=False)
        return _package_manager_pin_at(root, rel)

    def _pnpm10_everywhere(
        job: Any,
        job_name: str,
        candidates: list[tuple[int, str, str]],
        ordinal: int,
    ) -> bool:
        pins = [_pin_for_install(job, job_name, candidates, ordinal)]
        launch = _launch_pin_for_install(job, job_name, candidates, ordinal)
        if launch is not None:
            pins.append(launch)
        return all(p[0] and p[0][0] == "pnpm" and p[0][1] >= 10
                   for p in pins)
    for job_name, job in _walk_jobs(doc):
        runs = _job_run_texts(job)
        if not any(_scalar_has_unprotected_install(r) for r in runs):
            continue
        secrets = _job_secret_refs(job, doc)
        writes = _job_effective_write_scopes(doc, job)
        if not secrets and not writes:
            continue
        candidates = _install_lines(text, ranges.get(job_name))
        found = candidates[0] if candidates else None
        if found is None:
            _DROPPED_MATCHES.append({
                "kind": _KIND_UNANCHORED,
                "file": str(file_path),
                "reason": (
                    f"P14.25: jobs.{job_name} runs a script-executing install "
                    f"but the command line could not be located in the raw "
                    f"file (folded scalar?) — this match is NOT reported"
                ),
            })
            continue
        line, raw, command = found
        manager = _install_manager(command)

        exposed_ordinal = 0
        if any(_install_manager(c[2]) == "pnpm" for c in candidates):
            allowlist_writes = _allowlist_writes(text, ranges.get(job_name))
            spans = _step_spans(text)
            placed_writes = [
                (ln, dis, verb,
                 _allowlist_write_rel_target(
                     seg, ln, doc, job, job_name, marks))
                for ln, dis, verb, seg in allowlist_writes
            ]

            def _covering_writes(install_rel: str | None) -> list:
                if install_rel == _UNVERIFIABLE_INSTALL_PIN_DIR:
                    return []
                if install_rel is None or install_rel == ".":
                    return placed_writes
                cfg_dir = _install_workspace_config_dir(root, install_rel)
                return [w for w in placed_writes
                        if _allowlist_write_covers(w[3], install_rel, cfg_dir)]

            exposed = next(
                ((i, c) for i, c in enumerate(candidates)
                 if _install_manager(c[2]) != "pnpm"
                 or not _pnpm10_everywhere(job, job_name, candidates, i)
                 or _builds_disabled_at(
                     _covering_writes(_install_pin_directory(
                         text, doc, job, job_name, ranges.get(job_name),
                         candidates, i, marks)),
                     c[0],
                     lambda a, b: _lines_concurrent(spans, a, b)) is None),
                None,
            )
            if exposed is None:
                logger.debug(
                    "P14.25: %s jobs.%s disables dependency builds before "
                    "every install whose own pin carries the allowlist "
                    "mechanism — not a finding",
                    file_path, job_name,
                )
                continue
            exposed_ordinal, (line, raw, command) = exposed
            manager = _install_manager(command)
        pin, pin_origin = _pin_for_install(job, job_name, candidates,
                                           exposed_ordinal)
        launch = _launch_pin_for_install(job, job_name, candidates,
                                         exposed_ordinal)
        launch_note = ""
        if (launch is not None and launch[0] and launch[0] != pin
                and pin is not None and pin[0] == manager
                and launch[0][0] == manager):
            where = f"`{launch[1]}`" if launch[1] else "the repo root"
            launch_note = (
                f" The install is launched from {where}, which pins "
                f"`{launch[0][0]}@{launch[0][2]}`; Corepack resolves the "
                "version from the launch directory, not from the install's "
                "directory option, so confirm which of the two pins runs."
            )

        payoff_parts = []
        if secrets:
            payoff_parts.append(
                "the job's environment carries secret(s) "
                + ", ".join(f"`{s}`" for s in secrets[:5])
                + (" …" if len(secrets) > 5 else "")
            )
        if writes:
            payoff_parts.append(
                "the job holds write scope(s) "
                + ", ".join(f"`{w}`" for w in sorted(writes))
            )
        yield RawHit(
            line=line,
            evidence=f"{line:>4}: {raw}  <-- here",
            match_text=raw.strip(),
            derived_note=(
                f"jobs.{job_name} runs this dependency-tree install where "
                f"lifecycle scripts execute UNLESS the package manager's "
                f"version or configuration disables them, and "
                + " and ".join(payoff_parts)
                + " — so a compromised dependency's install script executes "
                "holding them. "
                + _manager_condition_note(
                    manager, "\n".join(runs), pin, allowlist, pin_origin,
                )
                + launch_note
            ),
        )


_REMOTE_PIPE_TO_SHELL = (
    r"(?:(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:bash|sh)\b"
    r"|\b(?:bash|sh)\s+<\(\s*(?:curl|wget)\b"
    r"|\bdeno\s+run\b[^\n]*https?://)"
)

_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_ABBREV_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,39}$")

_CLONE_VALUE_OPTS = {
    "-b", "--branch", "--revision", "--depth", "-o", "--origin", "-u",
    "--upload-pack", "--reference", "--reference-if-able",
    "--separate-git-dir", "--template", "-c", "--config", "-j", "--jobs",
    "--filter", "--shallow-since", "--shallow-exclude", "--server-option",
    "--bundle-uri",
}
_INTERPRETERS = {
    "python", "python2", "python3", "node", "nodejs", "bash", "sh", "zsh",
    "ksh", "ruby", "perl", "php", "pwsh", "powershell",
}
_INLINE_SCRIPT_FLAGS = {
    "-c", "-m", "-e", "-E", "-", "-pe", "-ne", "-p", "-n", "-ape", "-lpe",
    "--eval", "--exec",
}
_SOURCE_CMDS = {"source", "."}
_PIP_VALUE_OPTS = {
    "-r", "--requirement", "-t", "--target", "-c", "--constraint",
    "-i", "--index-url", "--extra-index-url", "-f", "--find-links",
    "--prefix", "--root", "--src", "--upgrade-strategy", "--no-binary",
    "--only-binary", "--platform", "--python-version", "--implementation",
    "--abi", "--cache-dir", "--log", "--proxy", "--retries", "--timeout",
    "--exists-action", "--cert", "--client-cert", "--report", "--config-settings",
}
_LEADING_WRAPPERS = {"sudo", "command", "exec", "time", "nohup", "env"}
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_OPAQUE_DIR = "\x00wd:"
_EXPR_TOKEN_TEXT: dict[str, str] = {}
_EXPR_TEXT_TOKEN: dict[str, str] = {}


def _expression_token(text: str) -> str:
    key = " ".join(text.split())
    token = _EXPR_TEXT_TOKEN.get(key)
    if token is None:
        token = f"$EXPR{len(_EXPR_TEXT_TOKEN)}\x00"
        _EXPR_TEXT_TOKEN[key] = token
        _EXPR_TOKEN_TEXT[token] = key
    return token


_EXPR_TOKEN_RENDER_RE = re.compile(r"\$EXPR\d+\x00")


def _reset_expression_tokens() -> None:
    _EXPR_TEXT_TOKEN.clear()
    _EXPR_TOKEN_TEXT.clear()


def _as_written(path: str) -> str:
    shown = path.replace(_OPAQUE_DIR, "")
    return _EXPR_TOKEN_RENDER_RE.sub(
        lambda m: _EXPR_TOKEN_TEXT.get(m.group(0), m.group(0)), shown)
_CHAIN_RELEVANT_RE = re.compile(
    r"\b(?:git|cd|source|pip|pip3|python[0-9.]*|node|nodejs|bash|sh|zsh|ksh"
    r"|ruby|perl|php|pwsh|powershell)\b"
    r"|\bgh\s+(?:extensions?|ext)\s"
    r"|(?:^|[;&|])\s*\.{0,2}/?[\w.@-]+/[\w./@-]+"
    r"|(?:^|[;&|])\s*(?:\.|source)\s+\S*/")
_UNPARSED_CD_RE = re.compile(r"(?:^|[;&|]\s*)\s*cd\s")
_EXPRESSION_TOKEN_RE = re.compile(r"\$\{\{.*?\}\}", re.S)
_COMMAND_SUBSTITUTION_RE = re.compile(r"\$\((?:[^()]|\([^()]*\))*\)", re.S)


def _shell_tokens(segment: str) -> list[str]:
    try:
        collapsed = _SELF_REPO_EXPRESSION_RE.sub(_SELF_REPO_TOKEN, segment)
        collapsed = _EXPRESSION_TOKEN_RE.sub(
            lambda m: _expression_token(m.group(0)), collapsed)
        return shlex.split(_COMMAND_SUBSTITUTION_RE.sub("$SUBST", collapsed),
                           comments=False, posix=True)
    except ValueError:
        return []


def _strip_command_prefix(tokens: list[str]) -> list[str]:
    i = 0
    while i < len(tokens) and (
        _ASSIGNMENT_RE.match(tokens[i]) or tokens[i] in _LEADING_WRAPPERS
    ):
        i += 1
    return tokens[i:]


_RUNNER_ABSOLUTE_RE = re.compile(
    r"^\$\{?(?:GITHUB_WORKSPACE|HOME|RUNNER_TEMP|RUNNER_WORKSPACE"
    r"|RUNNER_TOOL_CACHE|GITHUB_ACTION_PATH)\}?/")


def _resolve_path(cwd: str, path: str) -> str:
    if path.startswith("/") or _RUNNER_ABSOLUTE_RE.match(path):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(cwd, path))


_LEADING_SHELL_VAR_RE = re.compile(r"^\$\{?[A-Za-z_][A-Za-z0-9_]*\}?(?:/|$)")


def _leading_unresolved_var(path: str) -> bool:
    if "\x00" in path or _RUNNER_ABSOLUTE_RE.match(path):
        return False
    if path.startswith(_SELF_REPO_TOKEN) or path.startswith("$SUBST"):
        return False
    return bool(_LEADING_SHELL_VAR_RE.match(path))


def _under(dest: str, path: str) -> bool:
    if dest == ".":
        return not path.startswith("/")
    return path == dest or path.startswith(dest + "/")


def _clone_destination(url: str, dest: str | None) -> str | None:
    if dest:
        return dest
    if not url or "$" in url:
        return None
    base = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    if base.endswith(".git"):
        base = base[: -len(".git")]
    return base or None


@dataclass(frozen=True)
class _RemoteFetch:
    line: int
    raw: str
    dest: str
    ref: str | None      # None = the remote's default branch (HEAD)
    pos: int
    source: str | None = None


def _ref_description(ref: str | None) -> str:
    if ref is None:
        return "the remote's default branch (HEAD)"
    if _ABBREV_SHA_RE.match(ref):
        return f"`{ref}` (an ABBREVIATED commit id git re-resolves at fetch time)"
    return f"`{_as_written(ref)}`"


def _git_subcommand(tokens: list[str]) -> tuple[str | None, str | None, list[str]]:
    i, gdir = 1, None
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens):
            gdir = tokens[i + 1]
            i += 2
            continue
        if tok in ("-c", "--namespace", "--git-dir", "--work-tree") and i + 1 < len(tokens):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok, gdir, tokens[i + 1:]
    return None, gdir, []


def _parse_clone(args: list[str]) -> tuple[str | None, str | None, str | None]:
    ref: str | None = None
    positionals: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok.startswith("--") and "=" in tok:
            name, _, value = tok.partition("=")
            if name in ("--branch", "--revision"):
                ref = value
            i += 1
            continue
        if tok in _CLONE_VALUE_OPTS:
            if i + 1 < len(args):
                if tok in ("-b", "--branch", "--revision"):
                    ref = args[i + 1]
                i += 2
                continue
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        positionals.append(tok)
        i += 1
    url = positionals[0] if positionals else None
    dest = positionals[1] if len(positionals) > 1 else None
    return url, dest, ref


_GITHUB_SLUG_RE = re.compile(
    r"github\.com[/:]([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+?)(?:\.git)?(?:[/?#]|$)")
_SELF_REPO_EXPRESSION_RE = re.compile(r"\$\{\{\s*github\.repository\s*\}\}")
_SELF_REPO_TOKEN = "$SELF_REPO"
_SELF_REPO_SLUG_RE = re.compile(
    r"[/@]"
    r"(?:\$\{\{\s*github\.repository\s*\}\}|\$SELF_REPO"
    r"|\$GITHUB_REPOSITORY\b|\$\{GITHUB_REPOSITORY\})"
    r"(?:\.git)?(?:[/?#]|$)")


@lru_cache(maxsize=64)
def _origin_slug(root: str) -> str | None:
    try:
        text = (Path(root) / ".git" / "config").read_text(
            encoding="utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return None
    section = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            section = stripped
            continue
        if section != '[remote "origin"]' or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        if key.strip() != "url":
            continue
        match = _GITHUB_SLUG_RE.search(value.strip())
        return f"{match.group(1)}/{match.group(2)}" if match else None
    return None


def _is_self_clone(url: str, file_path: Path) -> bool:
    if not url:
        return False
    if _SELF_REPO_SLUG_RE.search(url):
        return True
    match = _GITHUB_SLUG_RE.search(url)
    if not match:
        return False
    parents = file_path.resolve().parents
    if len(parents) < 3:
        return False
    slug = _origin_slug(str(parents[2]))
    cloned = f"{match.group(1)}/{match.group(2)}"
    return slug is not None and slug.lower() == cloned.lower()


def _is_remote_url(token: str) -> bool:
    return "://" in token or "@" in token or "$" in token


def _executed_path(tokens: list[str]) -> str | None:
    if not tokens:
        return None
    cmd = tokens[0]
    rest = tokens[1:]
    if cmd in _SOURCE_CMDS:
        return rest[0] if rest and not rest[0].startswith("-") else None
    if cmd in ("pip", "pip3") or (
        cmd in _INTERPRETERS and rest[:2] == ["-m", "pip"]
    ):
        args = rest[2:] if rest[:2] == ["-m", "pip"] else rest
        if "install" not in args:
            return None
        skip_next = False
        for i, tok in enumerate(args):
            if skip_next:
                skip_next = False
                continue
            if tok == "-e" and i + 1 < len(args):
                return args[i + 1]          # editable install: it runs setup.py
            if tok in _PIP_VALUE_OPTS:
                skip_next = True
                continue
            if tok.startswith("-") or tok == "install":
                continue
            if tok.startswith("./") or tok.startswith("../") or "/" in tok:
                return tok
        return None
    if cmd in _INTERPRETERS:
        return _interpreter_executed_path(cmd, rest)
    if "/" in cmd and not cmd.startswith("-"):
        return cmd
    return None


_INLINE_LETTER_FLAGS = {
    "perl": set("ce"), "ruby": set("ce"), "node": set("ep"), "nodejs": set("ep"),
    "php": set("r"), "python": set("c"), "python2": set("c"), "python3": set("c"),
    "bash": set("c"), "sh": set("c"), "zsh": set("c"), "ksh": set("c"),
}
_INLINE_LONG_FLAGS = {
    "--eval", "--exec", "--command", "-command", "-encodedcommand", "-c",
}
_INTERPRETER_VALUE_OPTS = {"-W"}
_SHELL_VALUE_OPTS = {
    "bash": {"-o", "-O"}, "zsh": {"-o", "-O"}, "ksh": {"-o", "-O"},
    "sh": {"-o"},
}
_MODULE_FLAGS = {"-m"}


def _interpreter_executed_path(cmd: str, rest: list[str]) -> str | None:
    letters = _INLINE_LETTER_FLAGS.get(cmd, set())
    value_opts = _INTERPRETER_VALUE_OPTS | _SHELL_VALUE_OPTS.get(cmd, set())
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "-":
            return None                      # the program comes from stdin
        if tok.startswith("<<"):
            return None                      # …from a here-doc
        if not tok.startswith("-"):
            return tok                       # the first operand IS the file
        low = tok.lower()
        if low in _INLINE_LONG_FLAGS or low.startswith("--eval="):
            return None
        if tok in _MODULE_FLAGS:
            return None                      # a module name is not a path
        if tok in value_opts:
            i += 2                           # the value is not the program
            continue
        if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            if letters & set(tok[1:]):
                return None                  # `-c`, `-lc`, `-lane`, `-pe`, …
        i += 1
    return None


def _job_shell_commands(
    text: str, job_range: tuple[int, int] | None,
    gap: Callable[[str], None] | None = None,
) -> list[tuple[int, str, str, bool]]:
    lines = text.splitlines()
    shell_lines = _run_scalar_line_numbers(text)
    step_starts = _run_scalar_starts(text)
    inline_values = _inline_run_values(text)
    start, end = job_range if job_range else (1, len(lines))
    out: list[tuple[int, str, str, bool]] = []
    heredoc: str | None = None
    for line_no, raw, cmd in _shell_commands(lines):
        if line_no < start or line_no > min(end, len(lines)):
            continue
        if line_no not in shell_lines:
            continue
        if line_no in step_starts:
            if heredoc is not None and gap is not None:
                gap(f"a here-doc opened with `{heredoc}` was never closed "
                    f"before the step ended, so the rest of that step was NOT "
                    f"scanned for a mutable fetch executed out of")
            heredoc = None            # a body cannot outlive its own step
        if heredoc is not None:
            if raw.strip() == heredoc:
                heredoc = None
            continue
        key = _RUN_KEY_LINE_RE.match(cmd)
        if key and key.group(2) and not _BLOCK_SCALAR_RE.match(key.group(2).strip()):
            cmd = inline_values.get(line_no, key.group(2))
        out.append((line_no, raw, cmd, line_no in step_starts))
        opened = _heredoc_delimiter(cmd)
        if opened:
            heredoc = opened
    if heredoc is not None and gap is not None:
        gap(f"a here-doc opened with `{heredoc}` was never closed before the "
            f"job ended, so the rest of that step was NOT scanned for a "
            f"mutable fetch executed out of")
    return out


_STEP_ITEM_RE = re.compile(r"^(\s*)-\s")
_WORKING_DIR_RE = re.compile(r"^\s*working-directory\s*:\s*(.+?)\s*$")


@dataclass(frozen=True)
class _StepMark:
    job: str
    run_line: int | None        # 1-based line the `run:` VALUE starts on
    uses_line: int | None       # 1-based line the `uses:` VALUE starts on
    working_directory: str | None
    uses: str | None            # the action the step runs, verbatim
    start_line: int             # 1-based first line of the step itself
    end_line: int               # 1-based last line of the step
    run_value: str | None = None      # the `run:` scalar, as the PARSER read it
    run_end_line: int | None = None   # 1-based line the `run:` VALUE ends on


def _step_marks(text: str) -> list[_StepMark] | None:
    try:
        root = yaml.compose(text)
    except yaml.YAMLError:
        return None
    if not isinstance(root, yaml.MappingNode):
        return None

    def _child(node: Any, key: str) -> Any:
        if not isinstance(node, yaml.MappingNode):
            return None
        for k, v in node.value:
            if getattr(k, "value", None) == key:
                return v
        return None

    jobs = _child(root, "jobs")
    if not isinstance(jobs, yaml.MappingNode):
        return None
    out: list[_StepMark] = []
    for job_key, job_node in jobs.value:
        for step in _iter_step_nodes(_child(job_node, "steps")):
            run = _child(step, "run")
            uses = _child(step, "uses")
            wd = _child(step, "working-directory")
            out.append(_StepMark(
                job=str(getattr(job_key, "value", "")),
                run_line=(run.start_mark.line + 1) if run is not None else None,
                uses_line=(uses.start_mark.line + 1) if uses is not None else None,
                working_directory=(str(wd.value)
                                   if wd is not None and hasattr(wd, "value")
                                   else None),
                uses=(str(uses.value)
                      if uses is not None and hasattr(uses, "value") else None),
                start_line=step.start_mark.line + 1,
                end_line=step.end_mark.line + 1,
                run_value=(str(run.value)
                           if run is not None and hasattr(run, "value")
                           else None),
                run_end_line=(run.end_mark.line + 1) if run is not None else None,
            ))
    return out


def _step_working_directories(text: str) -> dict[int, str]:
    marks = _step_marks(text)
    if marks is None:
        return {}
    starts = sorted(_run_scalar_starts(text))
    out: dict[int, str] = {}
    for mark in marks:
        if mark.run_line is None or mark.working_directory is None:
            continue
        start_line = next(
            (s for s in starts
             if mark.run_line <= s <= mark.end_line), None)
        if start_line is not None:
            out[start_line] = mark.working_directory.strip()
    return out


def _inline_run_values(text: str) -> dict[int, str]:
    marks = _step_marks(text)
    if marks is None:
        return {}
    starts = sorted(_run_scalar_starts(text))
    out: dict[int, str] = {}
    for mark in marks:
        if (mark.run_line is None or mark.run_value is None
                or mark.run_end_line != mark.run_line):
            continue
        start_line = next(
            (s for s in starts if mark.run_line <= s <= mark.end_line), None)
        if start_line is not None:
            out[start_line] = mark.run_value
    return out


def _default_working_directory(doc: dict, job: Any) -> str:
    def _of(node: Any) -> str | None:
        if not isinstance(node, dict):
            return None
        run = (node.get("defaults") or {}).get("run") \
            if isinstance(node.get("defaults"), dict) else None
        value = run.get("working-directory") if isinstance(run, dict) else None
        return str(value) if isinstance(value, (str, int, float)) else None

    written = _of(job)
    if written is None:
        written = _of(doc)
    if not written:
        return "."
    if _EXPRESSION_TOKEN_RE.search(written):
        return _opaque_dir(written)
    return _resolve_path(".", written)


def _opaque_dir(written: str) -> str:
    canonical = _EXPRESSION_TOKEN_RE.sub(
        lambda m: "${{ " + " ".join(m.group(0)[3:-2].split()) + " }}", written)
    return _OPAQUE_DIR + " ".join(canonical.split())


_CHECKOUT_USES_RE = re.compile(r"^\s*-?\s*uses\s*:\s*['\"]?actions/checkout[@'\"]")


def _checkout_fetches(
    job: Any, text: str, job_range: tuple[int, int] | None, file_path: Path,
    gap: Callable[[str], None] | None = None,
) -> list[_RemoteFetch]:
    steps = _job_steps(job)
    if not steps:
        return []
    lines = text.splitlines()
    start, end = job_range if job_range else (1, len(lines))
    marks = _step_marks(text) or []
    at_lines = [m.uses_line for m in marks
                if m.uses_line is not None and start <= m.uses_line <= end
                and (m.uses or "").startswith("actions/checkout")]
    out: list[_RemoteFetch] = []
    index = -1
    for step in steps:
        uses = step.get("uses")
        if not (isinstance(uses, str) and uses.startswith("actions/checkout")):
            continue
        index += 1
        mark_line = at_lines[index] if index < len(at_lines) else start
        with_block = step.get("with")
        if not isinstance(with_block, dict):
            continue
        repository = with_block.get("repository")
        if not isinstance(repository, str) or not repository.strip():
            continue                                   # your own code
        if _is_self_clone(repository, file_path) or \
                _is_self_clone(f"github.com/{repository.strip()}", file_path):
            continue
        if _EXPRESSION_TOKEN_RE.search(repository):
            if gap is not None:
                gap(f"an `actions/checkout` on line {mark_line} takes its "
                    f"`repository:` from `{repository.strip()}`, computed at "
                    f"run time, so whether it fetches a third party was NOT "
                    f"established")
            continue
        ref = with_block.get("ref")
        ref = str(ref).strip() if isinstance(ref, (str, int)) else None
        if ref and _FULL_SHA_RE.match(ref):
            if gap is not None:
                gap(f"an `actions/checkout` of `{repository}` on line "
                    f"{mark_line} is pinned to a full commit id, so it is "
                    f"deliberately not reported",
                    kind=_KIND_SUPPRESSED)
            continue                                   # immutable, as pinned
        path = with_block.get("path")
        path = str(path).strip() if isinstance(path, (str, int)) else None
        if path and _EXPRESSION_TOKEN_RE.search(path):
            if gap is not None:
                gap(f"an `actions/checkout` of `{repository}` on line "
                    f"{mark_line} uses a `path:` computed at run time, so what "
                    f"executes out of it was NOT checked")
            continue
        if ref and _EXPRESSION_TOKEN_RE.search(ref):
            if gap is not None:
                gap(f"an `actions/checkout` of `{repository}` on line "
                    f"{mark_line} uses a `ref:` computed at run time, so "
                    f"whether it is pinned was NOT established")
            continue
        line = mark_line
        out.append(_RemoteFetch(
            line=line,
            raw=lines[line - 1] if line - 1 < len(lines) else "",
            dest=_resolve_path(".", path) if path else ".",
            ref=ref,
            pos=-1,                       # a YAML step: ordered by line, below
            source=repository.strip(),
        ))
    return out


def _mutable_fetch_executions(
    text: str, job_range: tuple[int, int] | None,
    gap: Callable[[str], None] | None = None,
    file_path: Path | None = None,
    base_cwd: str = ".",
    extra_fetches: list[_RemoteFetch] | None = None,
) -> list[tuple[_RemoteFetch, int, str]]:
    fetches: dict[str, _RemoteFetch] = {
        f.dest: f for f in reversed(extra_fetches or [])}
    shadowed: dict[str, list[_RemoteFetch]] = {}
    pending_fetch_head: dict[str, _RemoteFetch] = {}
    pinned: dict[str, list[int]] = {}
    named_remotes: dict[str, str] = {}
    executions: list[tuple[int, int, str, str]] = []
    unresolved_execs: list[tuple[int, str]] = []
    command_lines: list[tuple[int, int]] = []
    cwd = base_cwd
    skip_step = False
    pos = 0
    step_dirs = _step_working_directories(text)
    for line_no, _raw, command, new_step in _job_shell_commands(
            text, job_range, gap):
        if new_step:
            step_dir = step_dirs.get(line_no)
            skip_step = False
            if step_dir is not None and _EXPRESSION_TOKEN_RE.search(step_dir):
                cwd = _opaque_dir(step_dir)
            elif step_dir:
                cwd = _resolve_path(".", step_dir)
            else:
                cwd = base_cwd
        if skip_step:
            continue
        scope_cwds: dict[tuple[int, ...], str] = {(): cwd}

        def _cwd_for_scope(scope: tuple[int, ...]) -> str:
            if scope not in scope_cwds:
                scope_cwds[scope] = _cwd_for_scope(scope[:-1])
            return scope_cwds[scope]

        for segment, scope in _commands_in_execution_order(command):
            pos += 1
            if not segment.strip():
                continue
            segment_cwd = _cwd_for_scope(scope)
            command_lines.append((pos, line_no))
            tokens = _strip_command_prefix(_shell_tokens(segment))
            if not tokens:
                if _CHAIN_RELEVANT_RE.search(segment):
                    if gap is not None:
                        gap(f"a command on line {line_no} could not be parsed "
                            f"as shell and mentions a fetch or an execution, "
                            f"so it was NOT checked — review it by hand")
                    if not scope and _UNPARSED_CD_RE.search(segment):
                        skip_step = True
                        break
                continue
            if tokens[0] == "cd" and len(tokens) > 1 and not tokens[1].startswith("-"):
                scope_cwds[scope] = _resolve_path(segment_cwd, tokens[1])
                if not scope:
                    cwd = scope_cwds[scope]
                continue
            if tokens[0] == "git":
                sub, gdir, args = _git_subcommand(tokens)
                base = (_resolve_path(segment_cwd, gdir)
                        if gdir else segment_cwd)
                if sub == "remote" and args[:1] == ["add"]:
                    positionals = [a for a in args[1:] if not a.startswith("-")]
                    if (len(positionals) >= 2
                            and _is_remote_url(positionals[1])
                            and not (file_path is not None
                                     and _is_self_clone(positionals[1],
                                                        file_path))):
                        named_remotes[positionals[0]] = positionals[1]
                    continue
                if sub == "clone":
                    url, dest_written, ref = _parse_clone(args)
                    if file_path is not None and _is_self_clone(url or "",
                                                                file_path):
                        continue
                    dest_written = _clone_destination(url or "", dest_written)
                    if not dest_written:
                        if gap is not None:
                            gap(f"a `git clone` on line {line_no} has no "
                                f"visible destination directory, so whether "
                                f"anything executes out of it was NOT checked")
                        continue
                    dest = _resolve_path(base, dest_written)
                    if ref and _FULL_SHA_RE.match(ref):
                        pinned.setdefault(dest, []).append(pos)
                        if gap is not None:
                            gap(f"a clone into `{_as_written(dest)}` on line {line_no} is "
                                f"pinned to a full commit id, so it is "
                                f"deliberately not reported",
                                kind=_KIND_SUPPRESSED)
                        continue
                    prev = fetches.get(dest)
                    if prev is not None:
                        shadowed.setdefault(dest, []).append(prev)
                    fetches[dest] = _RemoteFetch(line_no, _raw, dest, ref, pos)
                    continue
                if sub == "fetch":
                    positionals = [a for a in args if not a.startswith("-")]
                    if not positionals:
                        continue
                    if not (_is_remote_url(positionals[0])
                            or positionals[0] in named_remotes):
                        continue
                    ref = positionals[1] if len(positionals) > 1 else None
                    if ref and _FULL_SHA_RE.match(ref):
                        pinned.setdefault(base, []).append(pos)
                        continue
                    pending_fetch_head.setdefault(
                        base, _RemoteFetch(line_no, _raw, base, ref, pos))
                    continue
                if sub in ("checkout", "reset", "switch", "merge", "rebase"):
                    if any(_FULL_SHA_RE.match(a) for a in args):
                        pinned.setdefault(base, []).append(pos)
                    if any("FETCH_HEAD" in a for a in args):
                        held = pending_fetch_head.get(base)
                        if held is not None:
                            fetches.setdefault(base, held)
                    continue
                continue
            path = _executed_path(tokens)
            if path:
                if _leading_unresolved_var(path):
                    unresolved_execs.append((line_no, path))
                    continue
                executions.append((pos, line_no,
                                   _resolve_path(segment_cwd, path), path))

    if fetches and gap is not None:
        for line_no, path in unresolved_execs:
            gap(f"an execution on line {line_no} runs a path beginning with a "
                f"shell variable (`{_as_written(path)}`) whose value is not "
                f"visible in this YAML, so whether it runs out of a fetched "
                f"tree was NOT checked — review it by hand")

    spans = _step_spans(text)
    pos_line = dict(command_lines)

    def _racing(a: int, b: int) -> bool:
        return _lines_concurrent(spans, a, b)

    pairs: list[tuple[_RemoteFetch, int, str]] = []
    for dest, fetch in fetches.items():
        candidates = [fetch, *reversed(shadowed.get(dest, ()))]
        fired: tuple[_RemoteFetch, int, str] | None = None
        suppressed_line: int | None = None
        for cand in candidates:
            hit = next(
                (
                    (at, line, written)
                    for at, line, resolved, written in executions
                    if ((line > cand.line if cand.pos < 0 else at > cand.pos)
                        or _racing(cand.line, line))
                    and _under(dest, resolved)
                ),
                None,
            )
            if hit is None:
                continue
            window_start = cand.pos
            if window_start < 0:
                window_start = next(
                    (at for at, line in command_lines if line > cand.line),
                    hit[0] + 1) - 1
            pin_at = next((p for p in pinned.get(dest, ())
                           if window_start < p < hit[0]
                           and not _pin_races(pos_line.get(p),
                                              (hit[1], cand.line), _racing,
                                              bool(spans))),
                          None)
            if pin_at is not None:
                suppressed_line = cand.line
                continue
            fired = (cand, hit[1], hit[2])
            break
        if fired is not None:
            pairs.append(fired)
        elif suppressed_line is not None and gap is not None:
            gap(f"a fetch into `{_as_written(dest)}` on line {suppressed_line} was pinned to "
                f"a full commit id before anything ran from it, so it is "
                f"deliberately not reported",
                kind=_KIND_SUPPRESSED)
    return sorted(pairs, key=lambda p: p[0].line)


_GH_EXTENSION_GROUPS = frozenset({"extension", "extensions", "ext"})
_GH_EXTENSION_VALUE_OPTS = frozenset({"--pin"})
_GH_BUILTIN_COMMANDS = frozenset({
    "alias", "api", "attestation", "auth", "browse", "cache", "codespace",
    "completion", "config", "extension", "gist", "gpg-key", "help", "issue",
    "label", "org", "pr", "project", "release", "repo", "ruleset", "run",
    "search", "secret", "ssh-key", "status", "variable", "version", "workflow",
})


@dataclass(frozen=True)
class _GhExtensionInstall:
    line: int
    raw: str
    repo: str            # as written: OWNER/REPO, HOST/OWNER/REPO or a URL
    name: str | None     # the command it installs; None when not knowable
    ref: str | None      # None = the latest release (no `--pin`)
    pos: int


def _gh_extension_command(tokens: list[str]) -> tuple[str, list[str]] | None:
    if len(tokens) >= 3 and tokens[0] == "gh" and tokens[1] in _GH_EXTENSION_GROUPS:
        return tokens[2], tokens[3:]
    return None


def _parse_gh_extension_install(
    args: list[str],
) -> tuple[str | None, str | None]:
    target: str | None = None
    pin: str | None = None
    i = 0
    while i < len(args):
        tok = args[i]
        if tok.startswith("--pin="):
            pin = tok.split("=", 1)[1]
        elif tok in _GH_EXTENSION_VALUE_OPTS:
            if i + 1 < len(args):
                pin = args[i + 1]
            i += 1
        elif not tok.startswith("-") and target is None:
            target = tok
        i += 1
    return target, pin


def _gh_extension_is_local(target: str) -> bool:
    return target == "." or target.startswith(("./", "../", "/", "~"))


def _gh_extension_name(target: str) -> str | None:
    if "$" in target or "\x00" in target:
        return None
    base = target.rstrip("/").rsplit("/", 1)[-1]
    if base.endswith(".git"):
        base = base[: -len(".git")]
    if base.startswith("gh-"):
        base = base[len("gh-"):]
    return base or None


def _inert_flags(text: str) -> list[bool]:
    flags: list[bool] = []
    quote: str | None = None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote != "'" and ch == "\\" and i + 1 < n:
            flags += [False, True]
            i += 2
            continue
        if quote:
            flags.append(quote == "'")
            if ch == quote:
                quote = None
        else:
            if ch in "'\"":
                quote = ch
            flags.append(ch == "'")
        i += 1
    return flags


_ANY_SUBSTITUTION_RE = re.compile(
    _COMMAND_SUBSTITUTION_RE.pattern + r"|`(?:[^`\\]|\\.)*`", re.S)


def _commands_in_execution_order(
    command: str,
) -> list[tuple[str, tuple[int, ...]]]:
    def _ordered(
        text: str,
        scope: tuple[int, ...],
    ) -> list[tuple[str, tuple[int, ...]]]:
        inert = _inert_flags(text)
        subs: list[tuple[str, bool]] = []
        pieces: list[str] = []
        at = 0
        while True:
            match = _ANY_SUBSTITUTION_RE.search(text, at)
            if match is None:
                break
            runs = not inert[match.start()]
            backtick = match.group(0).startswith("`")
            if backtick and not runs:
                pieces.append(text[at:match.start() + 1])
                at = match.start() + 1
                continue
            pieces.append(text[at:match.start()] + "$SUBST")
            subs.append((match.group(0)[1:-1] if backtick
                         else match.group(0)[2:-1], runs))
            at = match.end()
        pieces.append(text[at:])
        collapsed = "".join(pieces)
        pending = iter(subs)
        out: list[tuple[str, tuple[int, ...]]] = []
        child = 0
        for segment in _install_command_segments(collapsed):
            for _ in range(segment.count("$SUBST")):
                sub = next(pending, None)
                if sub is not None and sub[1]:
                    child += 1
                    out.extend(_ordered(sub[0], scope + (child,)))
            out.append((segment, scope))
        return out

    return _ordered(command, ())


def _gh_extension_executions(
    text: str, job_range: tuple[int, int] | None,
    gap: Callable[..., None] | None = None,
    file_path: Path | None = None,
) -> list[tuple[_GhExtensionInstall, int, str]]:
    installs: list[_GhExtensionInstall] = []
    invocations: list[tuple[int, int, str, str]] = []
    pos = 0
    for line_no, raw, command, _new_step in _job_shell_commands(text, job_range):
        for segment, _scope in _commands_in_execution_order(command):
            pos += 1
            tokens = _strip_command_prefix(_shell_tokens(segment))
            if not tokens or tokens[0] != "gh" or len(tokens) < 2:
                continue
            ext = _gh_extension_command(tokens)
            if ext is None:
                invocations.append((pos, line_no, tokens[1],
                                    f"gh {tokens[1]}"))
                continue
            sub, args = ext
            if sub == "exec" and args and not args[0].startswith("-"):
                invocations.append((pos, line_no, args[0],
                                    f"gh {tokens[1]} exec {args[0]}"))
                continue
            if sub != "install":
                continue
            target, pin = _parse_gh_extension_install(args)
            if not target or _gh_extension_is_local(target):
                continue
            if "://" in target:
                slug_url = target
            elif target.count("/") >= 2:            # HOST/OWNER/REPO
                slug_url = "https://" + target
            else:                                   # OWNER/REPO
                slug_url = "https://github.com/" + target
            if file_path is not None and _is_self_clone(slug_url, file_path):
                continue
            if pin and _FULL_SHA_RE.match(pin):
                if gap is not None:
                    gap(f"a GitHub CLI extension `{_as_written(target)}` on "
                        f"line {line_no} is pinned to a full commit id, so it "
                        f"is deliberately not reported", kind=_KIND_SUPPRESSED)
                continue
            name = _gh_extension_name(target)
            if name in _GH_BUILTIN_COMMANDS:
                continue
            installs.append(_GhExtensionInstall(
                line_no, raw, target, name, pin, pos))

    spans = _step_spans(text)
    pairs: list[tuple[_GhExtensionInstall, int, str]] = []
    for idx, inst in enumerate(installs):
        until = next((later.pos for later in installs[idx + 1:]
                      if later.name == inst.name), None)
        hit = None
        if inst.name is not None:
            hit = next(
                ((line, written) for at, line, name, written in invocations
                 if name == inst.name
                 and (at > inst.pos or _lines_concurrent(spans, inst.line, line))
                 and (until is None or at < until)),
                None,
            )
        if hit is not None:
            pairs.append((inst, hit[0], hit[1]))
        elif until is None and gap is not None:
            gap(f"a GitHub CLI extension `{_as_written(inst.repo)}` is "
                f"installed at a mutable reference on line {inst.line}, but "
                f"no run of it is visible in this job, so whether it executes "
                f"was NOT checked — review the job by hand")
    return pairs


def _gh_extension_ref_description(ref: str | None) -> str:
    if ref is None:
        return "its latest release (no `--pin`)"
    if _ABBREV_SHA_RE.match(ref) and not ref.isdigit():
        return (f"`{ref}` (an ABBREVIATED commit id: the GitHub CLI resolves "
                f"it when the job installs the extension, and a binary "
                f"extension reads it as a release tag name, so it names no "
                f"one fixed commit)")
    return f"`{_as_written(ref)}`"


_RELEASE_LOOKUP_ATTEMPTS = 3
_RELEASE_LOOKUP_BACKOFF_S = 1.0
_GITHUB_HOSTS = ("github.com", "www.github.com")


@dataclass
class _ReleaseLookupState:
    enabled: bool = False
    skip_reason: str = ""
    root: Path | None = None
    cache: dict[tuple[str, str], tuple[str, str]] | None = None
    reached: list[tuple[str, str, str]] | None = None


_RELEASE_LOOKUP = _ReleaseLookupState(cache={}, reached=[])


def _reset_release_lookup(enabled: bool, skip_reason: str,
                          root: Path | None) -> None:
    global _RELEASE_LOOKUP
    _RELEASE_LOOKUP = _ReleaseLookupState(
        enabled=enabled, skip_reason=skip_reason, root=root,
        cache={}, reached=[])


def _extension_repo_slug(target: str) -> str | None:
    t = target
    if "://" in t:
        t = t.split("://", 1)[1]
    parts = [p for p in t.rstrip("/").split("/") if p]
    if len(parts) == 3 and parts[0].lower() in _GITHUB_HOSTS:
        parts = parts[1:]
    if len(parts) != 2:
        return None
    owner, repo = parts
    if repo.endswith(".git"):
        repo = repo[: -len(".git")]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or \
            not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
        return None
    return f"{owner}/{repo}"


def _gh_release_immutability(slug: str, tag: str) -> tuple[str, str]:
    from urllib.parse import quote
    from gh_utils import check_auth_error, check_rate_limit_error  # noqa: E402
    endpoint = f"repos/{slug}/releases/tags/{quote(tag, safe='')}"
    last = "the lookup did not complete"
    for attempt in range(_RELEASE_LOOKUP_ATTEMPTS):
        if attempt:
            time.sleep(_RELEASE_LOOKUP_BACKOFF_S * attempt)
        try:
            result = subprocess.run(
                ["gh", "api", endpoint, "--hostname", "github.com"],
                capture_output=True, text=True, timeout=30,
            )
        except FileNotFoundError:
            return "unknown", "gh is not installed"
        except OSError:
            return "unknown", "gh could not be run"
        except subprocess.TimeoutExpired:
            last = "the GitHub API timed out"
            continue
        logger.debug("gh api %s — exit=%s, response %d bytes", endpoint,
                     result.returncode, len(result.stdout or ""))
        if result.returncode == 0:
            try:
                body = json.loads(result.stdout or "{}")
            except ValueError:
                return "unknown", "the release response was not JSON"
            if not isinstance(body, dict):
                return "unknown", "the release response was not an object"
            if body.get("tag_name") != tag or body.get("draft") is True:
                return "unknown", ("the release response did not describe "
                                   "the published release at this tag")
            flag = body.get("immutable")
            if flag is True:
                return "immutable", ""
            if flag is False:
                return "mutable", ""
            return "unknown", "the release response carried no `immutable` field"
        stderr = result.stderr or ""
        if "HTTP 404" in stderr or "Not Found" in stderr:
            return "not_release", ""
        if check_rate_limit_error(stderr)[0]:
            return "unknown", "GitHub API rate limit reached"
        if check_auth_error(stderr):
            return "unknown", "gh authentication failed (run gh auth login)"
        last = "the GitHub API returned an error"
    return "unknown", f"{last} ({_RELEASE_LOOKUP_ATTEMPTS} attempts)"


def _release_lookup(inst: "_GhExtensionInstall",
                    file_path: Path) -> tuple[str, str]:
    state = _RELEASE_LOOKUP
    assert inst.ref is not None
    shown_ref = _as_written(inst.ref)
    shown_repo = _as_written(inst.repo)
    try:
        rel = (str(file_path.relative_to(state.root)) if state.root
               else file_path.name)
    except ValueError:
        rel = file_path.name
    label = f"{shown_repo}@{shown_ref} ({rel}:{inst.line})"
    slug = _extension_repo_slug(inst.repo)
    if not state.enabled:
        verdict, reason = "unknown", state.skip_reason
    elif "$EXPR" in inst.ref or "\x00" in inst.ref or "$" in inst.ref:
        verdict, reason = ("unknown", "the pin is set at run time, so the "
                           "release it names cannot be looked up")
    elif slug is None:
        verdict, reason = ("unknown", "the extension is not hosted on "
                           "github.com")
    else:
        key = (slug.lower(), inst.ref)
        assert state.cache is not None
        if key not in state.cache:
            state.cache[key] = _gh_release_immutability(slug, inst.ref)
        verdict, reason = state.cache[key]
    assert state.reached is not None
    state.reached.append((label, verdict, reason))
    return verdict, reason


def _release_lookup_status() -> tuple[str | None, list[str]]:
    state = _RELEASE_LOOKUP
    reached = state.reached or []
    if not reached:
        return None, []
    n = len(reached)
    if not state.enabled:
        return (f"skipped: {state.skip_reason} (release-immutability lookup "
                f"did NOT run; {n} tag-pinned GitHub CLI extension install(s) "
                f"kept as findings)"), []
    immutable = sum(1 for _, v, _ in reached if v == "immutable")
    unknown = [(label, reason) for label, v, reason in reached
               if v == "unknown"]
    kept = n - immutable
    if unknown:
        return (f"partial: {n - len(unknown)} of {n} tag-pinned GitHub CLI "
                f"extension install(s) looked up, {immutable} immutable (not "
                f"reported), {len(unknown)} UNVERIFIED — kept as findings"), \
            [f"{label} — {reason}" for label, reason in unknown]
    return (f"ran: {n} tag-pinned GitHub CLI extension install(s) looked up, "
            f"{immutable} immutable (not reported), {kept} reported"), []


def _pin_races(pin_line: int | None, lines: tuple[int, ...],
               racing: Callable[[int, int], bool], concurrency: bool) -> bool:
    if pin_line is None:
        return concurrency
    return any(racing(pin_line, ln) for ln in lines)


def _correlation_unverified_remote_code_execution(
    file_path: Path,
) -> Iterator[RawHit]:
    yield from detect_yaml_run_injection(file_path, _REMOTE_PIPE_TO_SHELL)

    text = _read_text_safe(file_path)
    if not text:
        return
    doc = _parse_yaml_text(text, file_path)
    if not isinstance(doc, dict):
        return
    ranges = {name: (s, e) for name, s, e in (job_line_ranges(file_path) or [])}
    for job_name, _job in _walk_jobs(doc):
        job_range = ranges.get(job_name)
        if job_range is None:
            _DROPPED_MATCHES.append({
                "kind": _KIND_UNANCHORED,
                "file": str(file_path),
                "reason": (
                    f"P14.24: jobs.{job_name} could not be located in the raw "
                    f"file, so its shell was NOT scanned for a mutable fetch "
                    f"executed out of — review the job manually"
                ),
            })
            continue
        def _gap(reason: str, _job: str = job_name,
                 kind: str = _KIND_NOT_SCANNED) -> None:
            _DROPPED_MATCHES.append({
                "file": str(file_path),
                "reason": f"P14.24: jobs.{_job}: {reason}",
                "kind": kind,
            })

        for fetch, exec_line, exec_path in _mutable_fetch_executions(
            text, job_range, _gap, file_path,
            _default_working_directory(doc, _job),
            _checkout_fetches(_job, text, job_range, file_path, _gap),
        ):
            yield RawHit(
                line=fetch.line,
                evidence=f"{fetch.line:>4}: {fetch.raw}  <-- here",
                match_text=(f"fetch into {_as_written(fetch.dest)} at "
                            f"{_as_written(fetch.ref or 'HEAD')}"),
                derived_note=(
                    (f"jobs.{job_name} checks out `{fetch.source}` at "
                     if fetch.source else
                     f"jobs.{job_name} fetches remote code at ")
                    + f"{_ref_description(fetch.ref)} into "
                      f"`{_as_written(fetch.dest)}` — a "
                    f"MUTABLE reference, so what lands in the tree is whatever "
                    f"the other side serves at the moment the job runs — and "
                    f"then executes `{_as_written(exec_path)}` from it at "
                    f"line {exec_line}. "
                    f"A full 40-character commit id is the only reference that "
                    f"cannot change under you."
                ),
            )

        for inst, exec_line, invoked in _gh_extension_executions(
            text, job_range, _gap, file_path,
        ):
            pin = inst.ref or None
            ref_text = _gh_extension_ref_description(pin)
            observed = ""
            offline = " (not visible offline)"
            if pin is not None and not _ABBREV_SHA_RE.match(pin):
                verdict, _reason = _release_lookup(inst, file_path)
                if verdict == "immutable":
                    _gap(f"a GitHub CLI extension `{_as_written(inst.repo)}` "
                         f"on line {inst.line} is pinned to release tag "
                         f"`{_as_written(inst.ref)}`, which GitHub reports as "
                         f"an immutable release (its tag and assets cannot "
                         f"change), so it is deliberately not reported",
                         kind=_KIND_SUPPRESSED)
                    continue
                if verdict in ("mutable", "not_release"):
                    offline = ""             # the scan did look
                if verdict == "mutable":
                    observed = (" GitHub reports this release is NOT "
                                "immutable, so its tag can be moved.")
                elif verdict == "not_release":
                    observed = (" GitHub returned no published release at "
                                "this tag: it may be a branch, a bare tag or "
                                "a repository this scan cannot see, and "
                                "nothing shows it is locked.")
            yield RawHit(
                line=inst.line,
                evidence=f"{inst.line:>4}: {inst.raw}  <-- here",
                match_text=(f"gh extension {_as_written(inst.repo)} at "
                            f"{_as_written(inst.ref or 'latest release')}"),
                derived_note=(
                    f"jobs.{job_name} installs the GitHub CLI extension "
                    f"`{_as_written(inst.repo)}` at {ref_text} — a MUTABLE "
                    f"reference, so what is installed is whatever that "
                    f"repository's owner publishes under it at the moment the "
                    f"job runs — and then runs it as `{invoked}` at line "
                    f"{exec_line}. For a script extension, a full "
                    f"40-character commit id passed to `--pin` cannot change "
                    f"under you; a binary extension's `--pin` names a release "
                    f"tag, which is fixed only when that release is published "
                    f"as immutable{offline} — otherwise download "
                    f"the release asset, verify its digest and run the local "
                    f"copy." + observed
                ),
            )


def _correlation_untrusted_trigger_writes_cache(
    file_path: Path,
) -> Iterator[RawHit]:
    text = _read_text_safe(file_path)
    if not text:
        return
    doc = _parse_yaml_text(text, file_path)
    if not isinstance(doc, dict):
        return
    on_node = _get_on_node(doc)
    triggers = _on_trigger_names(on_node) if on_node is not None else []
    if "pull_request_target" not in triggers:
        return
    for job_name, job in _walk_jobs(doc):
        if _job_uses_cache(job):
            line = _job_line_in_text(text, job_name)
            yield RawHit(
                line=line,
                evidence=(
                    f"{line:>4}: workflow runs on `pull_request_target` AND "
                    f"jobs.{job_name} writes the shared cache <-- here"
                    + _gate_note(job, triggers)
                ),
                match_text=job_name,
                derived=True,
            )


_TRIGGER_EVENT_OBJECTS: dict[str, frozenset[str]] = {
    "issues": frozenset({"issue", "label"}),
    "issue_comment": frozenset({"issue", "comment"}),
    "pull_request": frozenset({"pull_request", "label"}),
    "pull_request_target": frozenset({"pull_request", "label"}),
    "pull_request_review": frozenset({"pull_request", "review"}),
    "pull_request_review_comment": frozenset({"pull_request", "comment"}),
    "push": frozenset({"head_commit", "commits", "pusher"}),
    "discussion": frozenset({"discussion"}),
    "discussion_comment": frozenset({"discussion", "comment"}),
    "workflow_run": frozenset({"workflow_run", "workflow"}),
    "workflow_dispatch": frozenset({"inputs"}),
    "repository_dispatch": frozenset({"client_payload"}),
    "release": frozenset({"release"}),
    "fork": frozenset({"forkee"}),
    "label": frozenset({"label"}),
    "milestone": frozenset({"milestone"}),
    "deployment": frozenset({"deployment", "workflow", "workflow_run"}),
    "deployment_status": frozenset({
        "deployment", "deployment_status", "workflow", "workflow_run",
        "check_run",
    }),
    "check_run": frozenset({"check_run"}),
    "check_suite": frozenset({"check_suite"}),
    "registry_package": frozenset({"registry_package"}),
    "schedule": frozenset(),
}

_GATE_CHECKED_OBJECTS = frozenset({
    "pull_request", "issue", "comment", "discussion", "workflow_run",
    "head_commit", "release", "client_payload", "review", "forkee",
})

_GATE_EVENT_REF_RE = re.compile(r"github\.event\.([a-zA-Z_][a-zA-Z_0-9]*)")

_JSON_NUMBER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")

_GATE_LONE_COMPARISON_RE = re.compile(
    r"^\s*(?:\$\{\{\s*)?"
    r"github\.event\.(?P<obj>[a-zA-Z_][a-zA-Z_0-9]*)"
    r"(?:\.[a-zA-Z_][a-zA-Z_0-9]*)*"
    r"\s*(?P<op>==|!=)\s*"
    r"(?P<lit>'[^']*'|\"[^\"]*\")"
    r"\s*(?:\}\}\s*)?$"
)


_QUOTED_SPAN_RE = re.compile(r"'[^']*'|\"[^\"]*\"")


def _strip_quoted(condition: str) -> str:
    return _QUOTED_SPAN_RE.sub(lambda m: " " * len(m.group(0)), condition)


def _inert_gate_objects(condition: str, triggers: list[str]) -> list[str]:
    if not triggers:
        return []
    populated: set[str] = set()
    for trigger in triggers:
        if trigger not in _TRIGGER_EVENT_OBJECTS:
            return []
        populated |= _TRIGGER_EVENT_OBJECTS[trigger]
    referenced = {
        m.group(1)
        for m in _GATE_EVENT_REF_RE.finditer(_strip_quoted(condition))
    }
    return sorted(
        (referenced & _GATE_CHECKED_OBJECTS) - populated
    )


def _dead_comparison_verdict(condition: str, dead: list[str]) -> str:
    match = _GATE_LONE_COMPARISON_RE.match(condition)
    if match is None or match.group("obj") not in dead:
        return ""
    literal = match.group("lit")[1:-1]
    if not literal:
        return ""
    if _JSON_NUMBER_RE.fullmatch(literal) and float(literal) == 0:
        return ""
    return "open" if match.group("op") == "!=" else "closed"


def _gate_note(
    job: Any,
    triggers: list[str],
    dead_field_only: bool = False,
) -> str:
    if not isinstance(job, dict):
        return ""
    condition = job.get("if")
    if condition is None or isinstance(condition, (dict, list)):
        return ""
    text = " ".join(str(condition).split())
    if not text:
        return ""
    dead = _inert_gate_objects(text, triggers)
    if dead:
        names = ", ".join(f"`github.event.{obj}`" for obj in dead)
        trigger_list = ", ".join(f"`{t}`" for t in sorted(set(triggers)))
        plural = len(dead) > 1
        lookup = (
            f"\n      this job carries a gate condition: {text} — it reads "
            f"{names}, which no trigger this workflow declares "
            f"({trigger_list}) ever populates, so "
            + ("those comparisons are" if plural else "that comparison is")
            + " against an empty value"
        )
        verdict = _dead_comparison_verdict(text, dead)
        if verdict == "open":
            return (
                f"{lookup} and " + ("are" if plural else "is")
            + " always true: the gate is INERT — it does "
                f"not restrict who reaches this job"
            )
        if verdict == "closed":
            return (
                f"{lookup} and " + ("are" if plural else "is")
            + " always false: the gate is INERT as a trust "
                f"control — rather than restricting who reaches this job it "
                f"blocks every run of it, so this job never runs under any "
                f"trigger the workflow declares"
            )
        return (
            f"{lookup} and therefore always "
            + ("evaluate" if plural else "evaluates")
            + " the same way, whoever triggered the workflow. What "
            f"the gate as a whole then does — including whether a fixed term "
            f"decides it outright — depends on the rest of the condition, "
            f"which is not evaluated here — verify it"
        )
    if dead_field_only:
        return ""
    return (
        f"\n      this job carries a gate condition: {text} — the finding "
        f"stands only if that gate can be bypassed; verify it"
    )


def _attacker_head_ref(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    needles = (
        "github.event.pull_request.head",   # .sha / .ref / .repo.full_name
        "github.head_ref",
        "github.event.workflow_run.head",   # _sha / _branch / _commit
        "refs/pull/",                       # refs/pull/N/merge|head — the PR's
    )
    return any(n in value for n in needles)


_SELF_REPOSITORY_ACTION_PREFIX = "$/"
_LOCAL_ACTION_PREFIXES = ("./", _SELF_REPOSITORY_ACTION_PREFIX)


def _executes_from_tree(step: dict[str, Any]) -> bool:
    uses = step.get("uses")
    return "run" in step or (
        isinstance(uses, str) and uses.startswith(_LOCAL_ACTION_PREFIXES))


def _is_self_repository_action(step: dict[str, Any]) -> bool:
    uses = step.get("uses")
    return (isinstance(uses, str) and "run" not in step
            and uses.startswith(_SELF_REPOSITORY_ACTION_PREFIX))


def _job_checkout_head_then_executes(
    job: dict[str, Any],
) -> tuple[int, str, bool, bool] | None:
    checkout_idx: int | None = None
    ref_text = ""
    for i, step in enumerate(_job_steps(job)):
        uses = step.get("uses")
        if isinstance(uses, str) and uses.startswith("actions/checkout"):
            with_block = step.get("with")
            if isinstance(with_block, dict):
                for key in ("ref", "repository"):
                    if _attacker_head_ref(with_block.get(key)):
                        checkout_idx = i
                        ref_text = str(with_block.get(key))
                        break
        if checkout_idx is not None and i > checkout_idx:
            if _executes_from_tree(step):
                return (checkout_idx, ref_text, False,
                        _is_self_repository_action(step))
    timed = _job_step_timings(job)
    for i, (c, c_timing) in enumerate(timed):
        uses, with_block = c.step.get("uses"), c.step.get("with")
        if not (isinstance(uses, str) and uses.startswith("actions/checkout")
                and isinstance(with_block, dict)):
            continue
        ref = next((with_block.get(k) for k in ("ref", "repository")
                    if _attacker_head_ref(with_block.get(k))), None)
        if ref is None:
            continue
        for e, e_timing in timed:
            if e is not c and _executes_from_tree(e.step) \
                    and _steps_concurrent(c_timing, e_timing):
                return i, str(ref), True, _is_self_repository_action(e.step)
    return None


def _correlation_untrusted_checkout_executes(file_path: Path) -> Iterator[RawHit]:
    text = _read_text_safe(file_path)
    if not text:
        return
    doc = _parse_yaml_text(text, file_path)
    if not isinstance(doc, dict):
        return
    on_node = _get_on_node(doc)
    triggers = set(_on_trigger_names(on_node)) if on_node is not None else set()
    if not triggers & _UNTRUSTED_TRIGGERS:
        return
    trig = sorted(triggers & _UNTRUSTED_TRIGGERS)[0]
    for job_name, job in _walk_jobs(doc):
        hit = _job_checkout_head_then_executes(job)
        if hit is None:
            continue
        _, ref_text, concurrent, self_repository = hit
        line = _job_line_in_text(text, job_name)
        then = ("and a step that may run after or alongside it executes "
                "from the tree" if concurrent
                else "then executes from the tree")
        if self_repository:
            then += (" (a `$/` action: it runs in the working directory, "
                     "which now holds the fork's checked-out tree; its "
                     "definition comes from the running commit, which on "
                     "`pull_request_target`/`workflow_run` is the base "
                     "repository's)")
        yield RawHit(
            line=line,
            evidence=(
                f"{line:>4}: job `{job_name}` on `{trig}` checks out "
                f"`{ref_text}` {then} <-- here"
                + _gate_note(job, sorted(triggers))
            ),
            match_text=job_name,
            derived=True,
        )


_UNTRUSTED_TRIGGERS = frozenset(
    {
        "pull_request_target",
        "issue_comment",
        "workflow_run",
        "issues",
        "pull_request_review",
        "pull_request_review_comment",
        "discussion",
        "discussion_comment",
        "fork",
        "watch",
        "repository_dispatch",
    }
)


_WALK_MAX_DEPTH = 64


def _walk_pull_requests_write(
    node: Any,
    path: tuple[str, ...] = (),
    depth: int = 0,
) -> Iterator[tuple[str, ...]]:
    if depth > _WALK_MAX_DEPTH:
        logger.warning(
            "_walk_pull_requests_write: recursion depth cap (%d) exceeded "
            "at path %r — stopping descent; deeper `pull-requests: write` "
            "declarations (if any) will not be reported",
            _WALK_MAX_DEPTH,
            path,
        )
        return
    if isinstance(node, dict):
        permissions = node.get("permissions")
        if isinstance(permissions, str) \
                and permissions.strip().lower() == "write-all":
            yield path + ("permissions",)
        if (
            "pull-requests" in node
            and isinstance(node["pull-requests"], str)
            and node["pull-requests"].lower() == "write"
        ):
            yield path + ("pull-requests",)
        for k, v in node.items():
            yield from _walk_pull_requests_write(
                v, path + (str(k),), depth + 1
            )
    elif isinstance(node, list):
        for i, item in enumerate(node):
            yield from _walk_pull_requests_write(
                item, path + (str(i),), depth + 1
            )


def _find_pull_requests_write_line(lines: list[str]) -> int | None:
    key_re = re.compile(r"^\s*pull-requests\s*:\s*(.*?)\s*(?:#.*)?$")
    for i, line in enumerate(lines, start=1):
        m = key_re.match(line)
        if not m:
            continue
        value = m.group(1)
        if value:
            if value.strip().strip('"').strip("'").lower() == "write":
                return i
            continue
        for j in range(i, len(lines)):
            nxt = lines[j].strip()
            if not nxt or nxt.startswith("#"):
                continue
            if nxt.strip().strip('"').strip("'").lower() == "write":
                return i
            break
    return None


def _p1418_grants_pr_write(permissions: Any) -> bool:
    if isinstance(permissions, str):
        return permissions.strip().lower() == "write-all"
    if not isinstance(permissions, dict):
        return False
    value = permissions.get("pull-requests")
    return isinstance(value, str) and value.strip().lower() == "write"


def _p1418_write_scoped_jobs(doc: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    workflow_write = _p1418_grants_pr_write(doc.get("permissions"))
    scoped: list[tuple[str, dict[str, Any]]] = []
    for name, job in _walk_jobs(doc):
        if "permissions" in job:
            has_write = _p1418_grants_pr_write(job.get("permissions"))
        else:
            has_write = workflow_write
        if has_write:
            scoped.append((name, job))
    return scoped


_P1418_COSMETIC_CALL_RE = re.compile(
    r"^\s*(?:await\s+)?(?:github\.)?(?:rest\.)?issues\."
    r"(?:addLabels|createComment)\s*\(",
    re.I,
)


def _p1418_js_lstrip(line: str) -> str:
    stripped = line.lstrip()
    while stripped.startswith("\ufeff"):
        stripped = stripped[1:].lstrip()
    return stripped


def _p1418_is_one_cosmetic_call(script: str) -> bool:
    if "${{" in script or "`" in script:
        return False
    if any(_p1418_js_lstrip(line).startswith("-->")
           for line in script.splitlines()):
        return False
    match = _P1418_COSMETIC_CALL_RE.match(script)
    if match is None:
        return False
    opening = match.end() - 1
    depth = 0
    quote: str | None = None
    escaped = False
    for index in range(opening, len(script)):
        char = script[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char == "/" or script.startswith("<!--", index):
            return False
        if char in ("'", '"', "`"):
            quote = char
        elif char == "(":
            depth += 1
            if depth > 1:
                return False
        elif char == ")":
            depth -= 1
            if depth == 0:
                return not script[index + 1:].strip().strip(";").strip()
            if depth < 0:
                return False
    return False


def _p1418_script_risk(script: str) -> str | None:
    for expression in re.findall(r"\$\{\{.*?\}\}", script, re.S):
        lowered = expression.lower()
        if ("github.event.pull_request." in lowered or "github.head_ref" in lowered) \
                and not _is_shape_safe_expression(expression):
            return "executes attacker-controlled PR text"
    flattened = re.sub(r"[\s.\[\]'\"]+", ".", script.lower())
    if "pulls.createreview" in flattened \
            or re.search(r"/pulls/[^'\"\s]+/reviews\b", script, re.I):
        return "review API"
    if "pulls.merge" in flattened \
            or re.search(r"/pulls/[^'\"\s]+/merge\b", script, re.I):
        return "merge API"
    return None


def _correlation_pr_write_and_untrusted_trigger(
    file_path: Path,
) -> Iterator[RawHit]:
    text = _read_text_safe(file_path)
    if not text:
        return
    doc = _parse_yaml_text(text, file_path)
    if not isinstance(doc, dict):
        return
    on_node = _get_on_node(doc)
    triggers = set(_on_trigger_names(on_node)) if on_node is not None else set()
    untrusted = triggers & _UNTRUSTED_TRIGGERS
    if not untrusted:
        return
    pr_write_paths = list(_walk_pull_requests_write(doc))
    if not pr_write_paths:
        return
    sample_scope = ".".join(pr_write_paths[0])
    line = _find_pull_requests_write_line(text.splitlines()) or _find_line_for_top_level_key(
        text.splitlines(), "permissions"
    ) or 1
    risk_reasons: list[str] = []
    scoped_jobs = _p1418_write_scoped_jobs(doc)
    if not scoped_jobs:
        return
    all_scoped_jobs_cosmetic = bool(scoped_jobs)
    for _job_name, job in scoped_jobs:
        steps = _job_steps(job)
        job_is_cosmetic = len(steps) == 1
        if not steps:
            job_is_cosmetic = False
        for step in steps:
            uses = step.get("uses")
            with_block = step.get("with")
            if isinstance(uses, str) and uses.startswith("actions/checkout") \
                    and isinstance(with_block, dict) \
                    and any(_attacker_head_ref(with_block.get(key))
                            for key in ("ref", "repository")):
                risk_reasons.append("checks out attacker-head PR code")
            run = step.get("run")
            if isinstance(run, str) and re.search(
                r"\$\{\{\s*(?:github\.event\.pull_request\.(?!number\b|id\b|commits\b|sha\b|head_sha\b|merge_commit_sha\b|fork\b|merged\b|author_association\b)|github\.head_ref\b)",
                run,
            ):
                risk_reasons.append("executes attacker-controlled PR text")
            script = with_block.get("script") if isinstance(with_block, dict) else None
            action_id = uses.split("@", 1)[0].lower() if isinstance(uses, str) else ""
            is_github_script = (
                action_id == "actions/github-script"
                and isinstance(script, str)
            )
            if is_github_script:
                specific_risk = _p1418_script_risk(script)
                if specific_risk:
                    risk_reasons.append(specific_risk)
                if not _p1418_is_one_cosmetic_call(script):
                    job_is_cosmetic = False
            else:
                job_is_cosmetic = False
        all_scoped_jobs_cosmetic = all_scoped_jobs_cosmetic and job_is_cosmetic

    risk_reasons = list(dict.fromkeys(risk_reasons))
    if not risk_reasons and not all_scoped_jobs_cosmetic:
        risk_reasons.append(
            "workflow is not limited to label/comment-only github-script automation"
        )
    if risk_reasons:
        profile = "; HIGH because " + ", ".join(risk_reasons)
        severity_override: Severity | None = None
        attacker_scenario = None
        fix_strategy_override = None
        fix_guidance = None
    else:
        profile = (
            "; MEDIUM hygiene: no checkout, no PR-code execution, and no "
            "review/merge API"
        )
        severity_override = "MEDIUM"
        attacker_scenario = (
            "A pull request author can influence cosmetic label or comment "
            "automation, but this workflow does not execute PR content or "
            "call review or merge APIs."
        )
        fix_strategy_override = "limit-cosmetic-pr-automation"
        fix_guidance = (
            "Keep the job limited to cosmetic labeling or commenting; remove "
            "`pull-requests: write` if it is unused, and do not add PR-head "
            "checkout, PR-controlled execution, or review/merge API calls."
        )

    yield RawHit(
        line=line,
        evidence=(
            f"{line:>4}: workflow triggers on {sorted(untrusted)} AND "
            f"grants `pull-requests: write` at scope `{sample_scope}`"
            f"{profile} <-- here"
        ),
        match_text=sample_scope,
        derived=True,
        severity_override=severity_override,
        attacker_scenario=attacker_scenario,
        fix_strategy_override=fix_strategy_override,
        fix_guidance=fix_guidance,
    )


_Correlation = Callable[[Path], Iterator[RawHit]]

_JOB_CORRELATIONS: dict[str, _Correlation] = {
    "credential-file-in-cache-or-artifact": _correlation_credential_file_in_cache_or_artifact,
    "install-scripts-in-privileged-job": _correlation_install_scripts_in_privileged_job,
    "unverified-remote-code-execution": _correlation_unverified_remote_code_execution,
}
_WORKFLOW_CORRELATIONS: dict[str, _Correlation] = {
    "untrusted-trigger-writes-cache": _correlation_untrusted_trigger_writes_cache,
    "pr-write-and-untrusted-trigger": _correlation_pr_write_and_untrusted_trigger,
    "untrusted-checkout-executes": _correlation_untrusted_checkout_executes,
}




_FILE_CHECKS: dict[str, _Correlation] = {
}


def _validate_catalog_dispatch(entries: list[CatalogEntry]) -> list[CatalogEntry]:
    for entry in entries:
        if entry.detector == "yaml-job-correlated":
            if entry.correlation not in _JOB_CORRELATIONS:
                raise ValueError(
                    f"Pattern {entry.pattern}: unknown correlation "
                    f"{entry.correlation!r} for {entry.detector}"
                )
        elif entry.detector == "yaml-workflow-correlated":
            if entry.correlation not in _WORKFLOW_CORRELATIONS:
                raise ValueError(
                    f"Pattern {entry.pattern}: unknown correlation "
                    f"{entry.correlation!r} for {entry.detector}"
                )
        elif entry.detector == "repo-file-check":
            if entry.file_check not in _FILE_CHECKS:
                raise ValueError(
                    f"Pattern {entry.pattern}: unknown file_check "
                    f"{entry.file_check!r} for {entry.detector}"
                )
    return entries


def _prefetch_activity(
    repo: str, workflow_files: list[Path], root: Path, max_workers: int = 12,
) -> dict[str, dict[str, Any]]:
    if not workflow_files:
        return {}

    def _one(wf: Path) -> tuple[str, dict[str, Any]]:
        rel = str(wf.relative_to(root))
        try:
            return rel, fetch_workflow_activity(
                repo, wf.name, workflow_call_only=_is_workflow_call_only(wf),
            )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
            logger.warning("activity prefetch failed for %s: %s", rel, e)
            return rel, {"status": "unavailable", "reason": str(e)}

    workers = min(max_workers, len(workflow_files))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return dict(ex.map(_one, workflow_files))


_USES_SHA_LINE_RE = re.compile(
    r"^\s*(?:-\s*)?uses\s*:\s*[\"']?"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/[^@\s\"']+)?@([0-9a-fA-F]{40})\b"
)


def _strip_yaml_comment(line: str) -> str:
    idx = line.find("#")
    return line if idx < 0 else line[:idx]


_PIN_VALUE_RE = re.compile(
    r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/[^@\s]+)?@([0-9a-fA-F]{40})$"
)


def _walk_uses_values(node: Any, depth: int = 0) -> Iterator[str]:
    if depth > _WALK_MAX_DEPTH:
        logger.warning(
            "_walk_uses_values: recursion depth cap (%d) exceeded — stopping "
            "descent; deeper `uses:` pins (if any) will NOT be collected or "
            "impostor-checked",
            _WALK_MAX_DEPTH,
        )
        return
    if isinstance(node, dict):
        value = node.get("uses")
        if isinstance(value, str):
            yield value.strip()
        for child in node.values():
            yield from _walk_uses_values(child, depth + 1)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_uses_values(item, depth + 1)


def _sha_line_candidates(text: str, sha: str) -> list[int]:
    lines = text.splitlines()
    hits = [i for i, line in enumerate(lines, start=1)
            if sha in _strip_yaml_comment(line).lower()]
    if hits:
        return hits
    return [i for i, line in enumerate(lines, start=1) if sha in line.lower()]


def _collect_sha_pins(
    root: Path, workflow_files: list[Path]
) -> list[tuple[str, int, str, str]]:
    pins: list[tuple[str, int, str, str]] = []
    for wf in workflow_files:
        text = _read_text_safe(wf)
        if not text:
            continue
        rel = str(wf.relative_to(root))
        doc = _parse_yaml_text(text, wf)
        if not isinstance(doc, dict):
            for lineno, line in enumerate(text.splitlines(), start=1):
                m = _USES_SHA_LINE_RE.match(_strip_yaml_comment(line))
                if m:
                    pins.append((rel, lineno, m.group(1), m.group(2).lower()))
            continue
        used_lines: dict[str, int] = {}
        for value in _walk_uses_values(doc):
            m = _PIN_VALUE_RE.match(value)
            if not m:
                continue
            sha = m.group(2).lower()
            candidates = _sha_line_candidates(text, sha)
            idx = used_lines.get(sha, 0)
            lineno = candidates[min(idx, len(candidates) - 1)] if candidates else 1
            used_lines[sha] = idx + 1
            pins.append((rel, lineno, m.group(1), sha))
    return pins


_LOCKFILE_REL = ".github/workflows/actions.lock"
_LOCK_COMMIT_RE = re.compile(r"\Asha1-[0-9a-f]{40}\Z")
_LOCK_VERSIONS = ("v0.0.2", "v0.0.3")  # the versions ci-score accepts (GitHub's docs show v0.0.3)
_LOCK_WORKFLOW_KEY_RE = re.compile(r"\A\.github/workflows/[^/]+\Z")
_LOCK_SHA40_RE = re.compile(r"\A[0-9a-f]{40}\Z")


class _StrictLockLoader(yaml.SafeLoader):
    pass


def _lock_no_duplicate_keys(loader: yaml.SafeLoader, node: Any,
                            deep: bool = False) -> Any:
    seen: set[Any] = set()
    for key_node, _value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            dup = key in seen
            seen.add(key)
        except TypeError:
            raise yaml.YAMLError("unhashable mapping key")
        if dup:
            raise yaml.YAMLError(f"duplicated key {key!r}")
    return loader.construct_mapping(node, deep=deep)


_StrictLockLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _lock_no_duplicate_keys)


def _lock_ref_key(text: Any) -> str | None:
    if not isinstance(text, str) or "@" not in text:
        return None
    action, _, ref = text.partition("@")
    return f"{action.strip().lower()}@{ref.strip()}"


def _load_action_lockfile(root: Path) -> tuple[str, dict[str, set[str]]]:
    bad: tuple[str, dict[str, set[str]]] = ("invalid", {})
    wf_dir = root / ".github" / "workflows"
    try:
        names = os.listdir(wf_dir)
    except OSError:
        return "absent", {}
    if "actions.lock" not in names:
        return ("invalid", {}) if any(n.lower() == "actions.lock" for n in names) \
            else ("absent", {})
    path = wf_dir / "actions.lock"
    if path.is_symlink() or not path.is_file():
        return bad
    try:
        loader = _StrictLockLoader(path.read_text(encoding="utf-8"))
        try:
            doc = loader.get_single_data()
        finally:
            loader.dispose()
    except (OSError, ValueError, yaml.YAMLError):
        return bad
    if not isinstance(doc, dict) or set(doc) - {"version", "workflows", "dependencies"}:
        return bad
    wfs, deps = doc.get("workflows"), doc.get("dependencies")
    if (doc.get("version") not in _LOCK_VERSIONS
            or not isinstance(wfs, dict) or not isinstance(deps, dict)):
        return bad
    valid: set[str] = set()
    nested: set[str] = set()
    for key, entry in deps.items():
        k = _lock_ref_key(key)
        if (k is None or not isinstance(entry, dict)
                or not isinstance(entry.get("ref"), str)
                or not (isinstance(entry.get("commit"), str)
                        and _LOCK_COMMIT_RE.match(entry["commit"]))
                or not all(isinstance(entry.get(f), int)
                           and not isinstance(entry.get(f), bool)
                           for f in ("owner_id", "repo_id"))):
            return bad
        key_ref = key.partition("@")[2].strip()
        if _LOCK_SHA40_RE.match(key_ref):
            if entry["commit"] != f"sha1-{key_ref}":
                return bad
        elif entry["ref"] != key_ref:
            return bad
        uses = entry.get("uses", [])
        if not isinstance(uses, list) or any(_lock_ref_key(u) is None for u in uses):
            return bad
        valid.add(k)
        nested.update(_lock_ref_key(u) for u in uses)
    per_workflow: dict[str, set[str]] = {}
    for wf, refs in wfs.items():
        if (not isinstance(wf, str) or not isinstance(refs, list)
                or not _LOCK_WORKFLOW_KEY_RE.match(wf)
                or os.path.normpath(wf) != wf or wf in per_workflow):
            return bad
        keys = [_lock_ref_key(r) for r in refs]
        if any(k is None or k not in valid for k in keys):
            return bad
        per_workflow[wf] = set(keys)
    if not nested <= valid:
        return bad
    return "valid", per_workflow


def _lock_step_uses(doc: Any) -> Iterator[str]:
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return
    for job in jobs.values():
        steps = job.get("steps") if isinstance(job, dict) else None
        if not isinstance(steps, list):
            continue
        for step in steps:
            if isinstance(step, dict) and isinstance(step.get("uses"), str):
                yield step["uses"].strip()


def _lockfile_display_path(root: Path, state: str) -> str:
    if state != "invalid":
        return _LOCKFILE_REL
    try:
        names = os.listdir(root / ".github" / "workflows")
    except OSError:
        return _LOCKFILE_REL
    if "actions.lock" in names:
        return _LOCKFILE_REL
    variants = sorted(n for n in names if n.lower() == "actions.lock")
    return f".github/workflows/{variants[0]}" if variants else _LOCKFILE_REL


def _action_lockfile_summary(root: Path,
                             workflow_files: list[Path]) -> dict[str, Any]:
    state, per_workflow = _load_action_lockfile(root)
    covered = 0
    covered_workflows: list[str] = []
    if state == "valid":
        for wf in workflow_files:
            rel = _repo_relative(str(wf), root)
            locked = per_workflow.get(rel)
            if not locked:
                continue
            text = _read_text_safe(wf)
            doc = _parse_yaml_text(text, wf, quiet=True) if text else None
            if not isinstance(doc, dict):
                continue  # an unparseable workflow is already a coverage gap
            n = 0
            for value in _lock_step_uses(doc):
                k = _lock_ref_key(value)
                if (k is None or value.startswith(("./", "docker://"))
                        or _LOCK_SHA40_RE.match(k.rpartition("@")[2].lower())):
                    continue
                if k in locked:
                    n += 1
            if n:
                covered += n
                covered_workflows.append(rel)
    logger.debug("action lockfile: state=%s, %d reference(s) in %d workflow(s)",
                 state, covered, len(covered_workflows))
    return {
        "path": _lockfile_display_path(root, state),
        "state": state,
        "covered_references": covered,
        "covered_workflows": covered_workflows,
    }


@lru_cache(maxsize=None)
def _gh_repo_visible(repo: str) -> bool:
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}", "--silent",
             "--hostname", "github.com"],
            capture_output=True, text=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False
    return result.returncode == 0


_SHA40_RE = re.compile(r"[0-9a-f]{40}")

_MAX_TAG_PEEL_DEPTH = 5


def _gh_commit_probe(repo: str, sha: str) -> bool | None:
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/commits/{sha}", "--silent",
             "--hostname", "github.com"],
            capture_output=True, text=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    if result.returncode == 0:
        return True
    stderr = result.stderr or ""
    if "HTTP 404" in stderr or "Not Found" in stderr or "HTTP 422" in stderr:
        return False
    logger.debug("impostor check inconclusive for %s@%s: %s", repo, sha, stderr.strip())
    return None


def _gh_peel_tag_object(repo: str, sha: str) -> tuple[str | None, bool]:
    seen: set[str] = set()
    current = sha
    for _ in range(_MAX_TAG_PEEL_DEPTH):
        if current in seen:
            logger.debug(
                "tag peel cycled at %s@%s — unresolved, not an absence",
                repo, current,
            )
            return None, False
        seen.add(current)
        try:
            result = subprocess.run(
                ["gh", "api", f"repos/{repo}/git/tags/{current}",
                 "--hostname", "github.com"],
                capture_output=True, text=True, timeout=30,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return None, False
        if result.returncode != 0:
            stderr = result.stderr or ""
            definitive = (
                "HTTP 404" in stderr or "Not Found" in stderr
                or "HTTP 422" in stderr
            )
            if not definitive:
                logger.debug(
                    "tag peel inconclusive for %s@%s: %s",
                    repo, current, stderr.strip(),
                )
            return None, definitive
        try:
            obj = (json.loads(result.stdout or "{}") or {}).get("object") or {}
            target_type = obj.get("type")
            target_sha = obj.get("sha")
        except (ValueError, TypeError, AttributeError):
            return None, False
        if not isinstance(target_sha, str) or not _SHA40_RE.fullmatch(target_sha):
            return None, False
        if target_type == "commit":
            return target_sha, True
        if target_type != "tag":
            logger.debug(
                "tag %s@%s targets a %r — unresolved, not an absence",
                repo, current, target_type,
            )
            return None, False
        current = target_sha
    logger.debug(
        "tag peel exceeded depth %d for %s@%s — unresolved, not an absence",
        _MAX_TAG_PEEL_DEPTH, repo, sha,
    )
    return None, False


def _gh_commit_in_repo(repo: str, sha: str) -> bool | None:
    verdict = _gh_commit_probe(repo, sha)
    if verdict is not False:
        return verdict
    if not _gh_repo_visible(repo):
        logger.debug(
            "impostor check inconclusive for %s@%s: repo not visible to this "
            "gh identity (private or nonexistent) — not flagged", repo, sha,
        )
        return None
    peeled, answered = _gh_peel_tag_object(repo, sha)
    if peeled is None:
        return False if answered else None
    logger.debug(
        "%s@%s is an annotated tag object peeling to %s — re-probing that commit",
        repo, sha, peeled,
    )
    return _gh_commit_probe(repo, peeled)


def _impostor_sha_findings(
    entry: "CatalogEntry", root: Path, workflow_files: list[Path]
) -> tuple[list[tuple[str, RawHit]], str, list[str]]:
    pins = _collect_sha_pins(root, workflow_files)
    if not pins:
        return [], "ran: no sha-pinned actions found", []
    unique = sorted({(repo, sha) for _, _, repo, sha in pins})
    verdicts: dict[tuple[str, str], bool | None] = {}
    for repo, sha in unique:
        verdicts[(repo, sha)] = _gh_commit_in_repo(repo, sha)
    hits: list[tuple[str, RawHit]] = []
    unverified: list[str] = []
    unknowns = sum(1 for v in verdicts.values() if v is None)
    for rel, lineno, repo, sha in pins:
        verdict = verdicts[(repo, sha)]
        if verdict is False:
            hits.append((rel, RawHit(
                line=lineno,
                evidence=(
                    f"{lineno:>4}: uses: {repo}@{sha[:12]}… — commit NOT found in "
                    f"the canonical repo (fork-only or dangling object) <-- here"
                ),
                match_text=f"{repo}@{sha[:12]}",
                derived=True,
            )))
        elif verdict is None:
            unverified.append(f"{repo}@{sha[:12]}… ({rel}:{lineno})")
    verified = len(unique) - unknowns
    if unknowns:
        status = (
            f"partial: {verified} of {len(unique)} unique pin(s) verified, "
            f"{len(hits)} flagged, {unknowns} UNVERIFIED (network/rate-limit) "
            f"— not treated as clean"
        )
    else:
        status = f"ran: {len(unique)} unique pin(s) verified, {len(hits)} flagged"
    return hits, status, unverified


def _dedupe_occurrences(findings: list[Finding]) -> list[Finding]:
    seen: dict[tuple[str, str, int], Finding] = {}
    texts: dict[str, list[str]] = {}
    kept: list[Finding] = []
    for f in findings:
        key = (f["pattern"], f["workflow_file"], f["line"])
        match_text = str(f.pop("_match_text", "") or "")
        if key in seen:
            logger.debug("dropping duplicate occurrence %s at %s:%s", *key)
            bucket = texts[id(seen[key])]
            if match_text and match_text not in bucket:
                bucket.append(match_text)
            note = str(f.get("derived_note") or "")
            kept_note = str(seen[key].get("derived_note") or "")
            if note and note not in kept_note:
                seen[key]["derived_note"] = f"{kept_note} ALSO: {note}"
            continue
        seen[key] = f
        texts[id(f)] = [match_text] if match_text else []
        f["id"] = f"f{len(kept) + 1}"
        kept.append(f)
    for f in kept:
        found = texts.get(id(f)) or []
        if len(found) > 1:
            f["evidence"] = str(f.get("evidence") or "").replace(
                " <-- here", " <-- here: " + ", ".join(found), 1
            )
    return kept


_DEFAULT_GH_SKIP_REASON = "gh not authenticated (run gh auth login)"


def _gh_unavailable_reason() -> str:
    if shutil.which("gh") is None:
        return "gh not installed (install the GitHub CLI)"
    return _DEFAULT_GH_SKIP_REASON


def scan(
    catalog: list[CatalogEntry],
    root: Path,
    repo: str | None = None,
    gh_impostor: bool = False,
    gh_skip_reason: str = _DEFAULT_GH_SKIP_REASON,
) -> dict[str, Any]:
    try:
        return _scan_once(catalog, root, repo, gh_impostor, gh_skip_reason)
    finally:
        _reset_release_lookup(False, _DEFAULT_GH_SKIP_REASON, None)


def _scan_once(
    catalog: list[CatalogEntry],
    root: Path,
    repo: str | None,
    gh_impostor: bool,
    gh_skip_reason: str,
) -> dict[str, Any]:
    _DROPPED_MATCHES.clear()
    _reset_expression_tokens()
    _reset_release_lookup(gh_impostor, gh_skip_reason, root)
    _PARSE_FAILURES_LOGGED.clear()
    workflow_files = all_workflow_files(root)
    missed = _undiscovered_workflows(root, workflow_files)
    if missed:
        raise CoverageError(
            f"{len(missed)} workflow file(s) exist under {root}/.github/workflows "
            f"but were not discovered ({', '.join(missed[:5])}) — the scan would "
            f"report clean on files it never opened"
        )
    if not workflow_files:
        raise CoverageError(
            f"no workflow files found under {root}/.github/workflows — there is "
            f"nothing to scan, so every check would pass vacuously. This is a "
            f"coverage failure, not a clean repo"
        )
    logger.debug(
        "scan starting: %d catalog entries, %d workflow files under %s",
        len(catalog), len(workflow_files), root,
    )

    parallel_steps: dict[str, Any] = {
        "steps_scanned": 0, "control_steps": 0, "background_steps": 0,
        "workflows": [],
    }
    for wf in workflow_files:
        stats, gaps = _parallel_step_stats(wf)
        parallel_steps["steps_scanned"] += stats.in_parallel
        parallel_steps["control_steps"] += stats.control
        parallel_steps["background_steps"] += stats.background
        if stats.in_parallel or stats.control or stats.background:
            parallel_steps["workflows"].append(_repo_relative(str(wf), root))
        for reason in gaps:
            _record_dropped_match(wf, reason, kind=_KIND_PARALLEL_GROUP)

    _scan_start_epoch = time.time()
    _t_scan_start = time.monotonic()
    findings: list[Finding] = []
    finding_seq = 0
    activity_cache: dict[str, dict[str, Any]] = {}
    _t_enrich_start = time.monotonic()
    if repo:
        activity_cache = _prefetch_activity(repo, workflow_files, root)
    _enrich_s = time.monotonic() - _t_enrich_start

    gh_checks: dict[str, str] = {}
    gh_check_details: dict[str, dict[str, Any]] = {}
    for entry in catalog:
        if entry.detector != "gh-impostor-sha":
            continue
        if not gh_impostor:
            gh_checks[entry.pattern] = (
                f"skipped: {gh_skip_reason} (network-gated check did NOT run)"
            )
            continue
        pin_hits, status, unverified = _impostor_sha_findings(
            entry, root, workflow_files
        )
        gh_checks[entry.pattern] = status
        if unverified:
            gh_check_details[entry.pattern] = {"unverified": unverified}
        for rel, hit in pin_hits:
            finding_seq += 1
            findings.append({
                "id": f"f{finding_seq}",
                "pattern": entry.pattern,
                "severity": entry.severity,
                "title": entry.title_template.format(
                    basename=rel.rsplit("/", 1)[-1], pattern=entry.pattern,
                    severity=entry.severity, match_text=hit.match_text,
                ),
                "workflow_file": rel,
                "line": hit.line,
                "affected_jobs": [],
                "workflow_activity": activity_cache.get(rel, {}),
                "evidence": hit.evidence,
                "evidence_kind": "derived" if hit.derived else "source",
                "fix_strategy": entry.fix_strategy,
                "fix_recipe_anchor": entry.anchor,
            })

    for entry in catalog:
        if entry.detector != "repo-file-check":
            continue
        assert entry.file_check, "validated in __post_init__"
        check_fn = _FILE_CHECKS.get(entry.file_check)
        if check_fn is None:
            logger.warning(
                "Pattern %s: unknown file_check %r — skipping",
                entry.pattern, entry.file_check,
            )
            continue
        hits = list(check_fn(root))
        for hit in hits:
            finding_seq += 1
            findings.append({
                "id": f"f{finding_seq}",
                "pattern": entry.pattern,
                "severity": entry.severity,
                "title": entry.title_template.format(
                    basename="(repo)", pattern=entry.pattern,
                    severity=entry.severity, match_text=hit.match_text,
                ),
                "workflow_file": "(repo-wide)",
                "line": hit.line,
                "affected_jobs": [],
                "workflow_activity": {},
                "evidence": hit.evidence,
                "evidence_kind": "derived" if hit.derived else "source",
                "fix_strategy": entry.fix_strategy,
                "fix_recipe_anchor": entry.anchor,
            })

    for entry in catalog:
        if entry.detector in ("repo-file-check", "gh-impostor-sha"):
            continue  # already handled above
        if entry.detector == "manual":
            continue
        if not entry.affected_globs:
            continue

        candidates = [
            f for f in workflow_files
            if _path_matches_any_glob(
                str(f.relative_to(root)),
                entry.affected_globs,
            )
        ]
        logger.debug(
            "evaluating %s (%s) against %d candidate file(s)",
            entry.pattern, entry.detector, len(candidates),
        )

        for wf in candidates:
            rel = str(wf.relative_to(root))
            basename = wf.name

            if entry.detector == "regex":
                assert entry.match is not None  # validated in __post_init__
                hits = list(detect_regex(
                    wf, entry.match,
                    normalize_context_brackets=entry.pattern == "P14.15",
                ))
            elif entry.detector == "yaml-path":
                assert entry.yaml_path is not None
                hits = list(
                    detect_yaml_path(wf, entry.yaml_path, entry.yaml_value)
                )
            elif entry.detector == "yaml-path-absent":
                assert entry.yaml_path is not None
                hits = list(detect_yaml_path_absent(wf, entry.yaml_path))
            elif entry.detector == "yaml-on-trigger":
                assert entry.trigger_keys is not None
                hits = list(detect_yaml_on_trigger(wf, entry.trigger_keys))
            elif entry.detector == "yaml-run-injection":
                assert entry.match is not None
                hits = list(detect_yaml_run_injection(
                    wf, entry.match,
                    normalize_context_brackets=entry.pattern == "P14.10",
                ))
            elif entry.detector == "yaml-job-correlated":
                assert entry.correlation, "validated in __post_init__"
                corr_fn = _JOB_CORRELATIONS.get(entry.correlation)
                if corr_fn is None:
                    logger.warning(
                        "Pattern %s: unknown correlation %r — skipping",
                        entry.pattern, entry.correlation,
                    )
                    continue
                hits = list(corr_fn(wf))
            elif entry.detector == "yaml-workflow-correlated":
                assert entry.correlation, "validated in __post_init__"
                wcorr_fn = _WORKFLOW_CORRELATIONS.get(entry.correlation)
                if wcorr_fn is None:
                    logger.warning(
                        "Pattern %s: unknown correlation %r — skipping",
                        entry.pattern, entry.correlation,
                    )
                    continue
                hits = list(wcorr_fn(wf))
            else:
                continue

            logger.debug(
                "  %s: %d hit(s) on %s", entry.pattern, len(hits), rel,
            )
            if not hits:
                continue

            jobs = affected_jobs_for(wf)
            job_ranges = job_line_ranges(wf)
            if repo:
                if rel not in activity_cache:
                    activity_cache[rel] = fetch_workflow_activity(
                        repo, basename,
                        workflow_call_only=_is_workflow_call_only(wf),
                    )
                activity = activity_cache[rel]
            else:
                activity = {}

            for hit in hits:
                finding_seq += 1
                if job_ranges is None:
                    hit_jobs = jobs
                    jobs_note: str | None = (
                        "job attribution unavailable — this workflow's YAML "
                        "line marks could not be composed, so every job is "
                        "listed; this is not a claim that the finding is "
                        "workflow-scope"
                    )
                else:
                    containing_job = job_at_line(job_ranges, hit.line)
                    hit_jobs = [containing_job] if containing_job else jobs
                    jobs_note = None
                fmt_vars = {
                    "basename": basename,
                    "pattern": entry.pattern,
                    "severity": hit.severity_override or entry.severity,
                    "match_text": hit.match_text,
                }
                try:
                    title = entry.title_template.format(**fmt_vars)
                except (KeyError, IndexError) as e:
                    logger.warning(
                        "Pattern %s has bad title_template %r: %s",
                        entry.pattern,
                        entry.title_template,
                        e,
                    )
                    title = f"{entry.pattern} hit in {basename}"

                findings.append({
                    "id": f"f{finding_seq}",
                    "pattern": entry.pattern,
                    "severity": hit.severity_override or entry.severity,
                    "title": title,
                    "workflow_file": rel,
                    "line": hit.line,
                    "affected_jobs": hit_jobs,
                    **({"affected_jobs_note": jobs_note} if jobs_note else {}),
                    "workflow_activity": activity,
                    "evidence": hit.evidence,
                    **({"derived_note": hit.derived_note}
                       if hit.derived_note else {}),
                    "evidence_kind": "derived" if hit.derived else "source",
                    "fix_strategy": (
                        hit.fix_strategy_override or entry.fix_strategy
                    ),
                    **({"attacker_scenario": hit.attacker_scenario}
                       if hit.attacker_scenario else {}),
                    **({"fix_guidance": hit.fix_guidance}
                       if hit.fix_guidance else {}),
                    "fix_recipe_anchor": entry.anchor,
                    "_match_text": hit.match_text,
                })

    findings = _dedupe_occurrences(findings)

    scan_incomplete: list[dict[str, str]] = []
    for wf in workflow_files:
        reason = _probe_scannability(wf)
        if reason is not None:
            rel = str(wf.relative_to(root))
            logger.warning("coverage gap: %s — %s", rel, reason)
            scan_incomplete.append({"workflow_file": rel, "reason": reason})
    for rel in _workflow_files_absent_from_tree(root):
        scan_incomplete.append({
            "workflow_file": rel,
            "reason": "present in the audited commit but absent from the scanned "
                      "working tree (partial or sparse checkout) — never read, so "
                      "its absence from the findings is NOT a pass",
        })
    if any(f.get("pattern") == "P14.18" for f in findings):
        approval = _pr_approval_setting(repo)
        for f in findings:
            if f.get("pattern") == "P14.18":
                f["actions_can_approve_prs"] = dict(approval)  # type: ignore[typeddict-unknown-key]

    lookup_status, lookup_unverified = _release_lookup_status()
    if lookup_status is not None:
        gh_checks["P14.24"] = lookup_status
        if lookup_unverified:
            gh_check_details["P14.24"] = {"unverified": lookup_unverified}

    dropped_matches: list[dict[str, str]] = []
    coverage_notes: list[dict[str, str]] = []
    suppressed_findings: list[dict[str, str]] = []
    _by_kind = {
        _KIND_UNANCHORED: dropped_matches,
        _KIND_NOT_SCANNED: coverage_notes,
        _KIND_PARALLEL_GROUP: coverage_notes,
        _KIND_SUPPRESSED: suppressed_findings,
    }
    for dropped in _DROPPED_MATCHES:
        rel = _repo_relative(dropped["file"], root)
        kind = dropped.get("kind", _KIND_UNANCHORED)
        if kind == _KIND_FILE_NOT_READ:
            logger.warning("coverage gap: %s — %s", rel, dropped["reason"])
            gap = {"workflow_file": rel, "reason": dropped["reason"]}
            if gap not in scan_incomplete:
                scan_incomplete.append(gap)
            continue
        if kind != _KIND_SUPPRESSED:
            logger.warning("coverage gap (%s): %s — %s", kind, rel,
                           dropped["reason"])
        else:
            logger.debug("suppressed finding: %s — %s", rel, dropped["reason"])
        entry = {"workflow_file": rel, "reason": dropped["reason"]}
        if kind == _KIND_PARALLEL_GROUP:
            entry["scope"] = _KIND_PARALLEL_GROUP
        bucket = _by_kind.get(kind, dropped_matches)
        if entry not in bucket:
            bucket.append(entry)

    logger.debug(
        "scan complete: %d findings, %d coverage gap(s), %d dropped match(es)",
        len(findings), len(scan_incomplete), len(dropped_matches),
    )
    _total_s = time.monotonic() - _t_scan_start
    logger.debug(
        "Timing: scan_total=%.1fs activity_enrich=%.1fs (concurrent) over %d workflow(s)",
        _total_s, _enrich_s, len(workflow_files),
    )
    return {
        "scanned_at": _dt.datetime.now(_dt.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "scanned_workflows": len(workflow_files),
        "repo_root": str(root),
        "repo": repo,
        "commit_sha": _git_commit_sha(root),
        "repo_tree_dirty": _repo_tree_dirty(root),
        "skill_commit_sha": _skill_commit_sha(),
        "skill_tree_dirty": _skill_tree_dirty(),
        "timings": {
            "run_start_epoch": round(_scan_start_epoch, 3),
            "activity_enrich_s": round(_enrich_s, 2),
            "scan_total_s": round(_total_s, 2),
        },
        "gh_checks": gh_checks,
        "gh_check_details": gh_check_details,
        "catalog_patterns_evaluated": sorted(e.pattern for e in catalog),
        "findings": findings,
        "scan_incomplete": scan_incomplete,
        "dropped_matches": dropped_matches,
        "coverage_notes": coverage_notes,
        "parallel_steps": parallel_steps,
        "action_lockfile": _action_lockfile_summary(root, workflow_files),
        "suppressed_findings": suppressed_findings,
        "security_score": _compute_security_score(root, workflow_files,
                                                  scan_incomplete, repo),
    }


def _fetch_workflow_permissions(repo: str) -> dict[str, Any]:
    from gh_utils import check_prereqs, run_gh_api  # noqa: E402
    if not check_prereqs():
        raise RuntimeError("gh is unavailable or not signed in (run gh auth login)")
    body = json.loads(run_gh_api(
        f"repos/{repo}/actions/permissions/workflow",
        quiet_not_found=True, quiet_forbidden=True))
    if not isinstance(body, dict):
        raise RuntimeError("the API returned something other than an object")
    return body


def _pr_approval_setting(repo: str | None) -> dict[str, str]:
    if not repo:
        return {"state": "unread", "detail": (
            "this scan had no repository to read the setting from (it needs "
            "gh signed in and a GitHub remote)")}
    try:
        body = _fetch_workflow_permissions(repo)
    except Exception as exc:                                  # noqa: BLE001
        reason = " ".join(str(exc).split())[:200]
        return {"state": "unread",
                "detail": f"the setting could not be read ({reason})"}
    value = body.get("can_approve_pull_request_reviews")
    if value is True:
        return {"state": "true",
                "detail": "read from the repository's Actions settings"}
    if value is False:
        return {"state": "false",
                "detail": "read from the repository's Actions settings"}
    return {"state": "unread", "detail": (
        "the API answered without a `can_approve_pull_request_reviews` value")}


def _compute_security_score(
    root: Path, workflow_files: list[Path],
    scan_incomplete: list[dict[str, str]],
    repo: str | None = None,
) -> dict[str, Any]:
    try:
        import config_facts
        return config_facts.compute_config_facts(root, workflow_files,
                                                 scan_incomplete, repo=repo)
    except Exception as exc:                                  # noqa: BLE001
        logger.warning("security_score unavailable: %r", exc)
        return {"facts": [], "score": None, "passed": 0, "scored_count": 0,
                "applicable_count": 0, "unmeasured": [], "not_applicable": [],
                "constants": {"rule": "100 * passed / scored; pass/fail only, "
                                      "no weights, no partial credit"},
                "reason": f"config-facts layer failed: {exc!r} — no config "
                          "fact could be checked", "registered": None,
                "release_path": [],
                "push_access": {
                    "status": "not_checked",
                    "reason": "the config-facts layer failed",
                    "environments": [],
                    "inventory": {"status": "not_checked",
                                  "repo_secrets": None, "org_secrets": None,
                                  "high_value": [],
                                  "reason": "the config-facts layer failed"},
                    "tier1_gap": "", "credential_note": ""}}


def _default_catalog_path() -> Path:
    return _THIS_DIR.parent / "references" / "security-patterns.md"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan a repo's GitHub Actions workflows for security findings.",
    )
    parser.add_argument(
        "--catalog",
        type=Path,
        default=_default_catalog_path(),
        help="Path to security-patterns.md (default: bundled catalog).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="Repo root to scan (default: cwd).",
    )
    parser.add_argument(
        "--repo",
        type=str,
        default=None,
        help="owner/repo to enrich findings with workflow activity (optional).",
    )
    parser.add_argument(
        "--gh-impostor",
        choices=["auto", "on", "off"],
        default="auto",
        help=(
            "The P14.11 impostor-SHA check and P14.24's release-"
            "immutability lookup need the GitHub API. auto (default): run "
            "iff gh is authenticated; on: require it (error if gh "
            "unavailable); off: skip (recorded loudly in gh_checks)."
        ),
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    if not (root / ".github" / "workflows").is_dir():
        print(
            f"ERROR: no .github/workflows directory under {root}",
            file=sys.stderr,
        )
        return 1

    if args.repo:
        from gh_utils import validate_repo_format  # noqa: E402
        ok, err = validate_repo_format(args.repo)
        if not ok:
            print(f"ERROR: --repo: {err}", file=sys.stderr)
            return 2

    try:
        catalog = load_catalog(args.catalog)
    except (FileNotFoundError, ValueError) as e:
        print(
            f"ERROR: the pattern catalog is broken — {e}\n"
            f"       This is a COVERAGE FAILURE, not a clean scan: the "
            f"affected chain would never be evaluated. Reinstall the skill "
            f"(or fix {args.catalog}) and re-run.",
            file=sys.stderr,
        )
        return 1

    gh_skip_reason = _gh_unavailable_reason()
    if args.gh_impostor == "on":
        from gh_utils import check_prereqs  # noqa: E402
        if not check_prereqs():
            print(
                f"ERROR: --gh-impostor=on but {gh_skip_reason}",
                file=sys.stderr,
            )
            return 2
        gh_impostor = True
    elif args.gh_impostor == "auto":
        from gh_utils import check_prereqs  # noqa: E402
        gh_impostor = check_prereqs()
    else:
        gh_impostor = False
        gh_skip_reason = "disabled via --gh-impostor=off"

    try:
        result = scan(
            catalog, root, repo=args.repo, gh_impostor=gh_impostor,
            gh_skip_reason=gh_skip_reason,
        )
    except CoverageError as e:
        print(f"ERROR: coverage failure — {e}", file=sys.stderr)
        return 1
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
