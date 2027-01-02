#!/usr/bin/env python3
"""ci-speedup static scanner.

Parses the catalog at `references/patterns/` (one file per pattern), applies each
declared static detector against every workflow YAML in the target repo's
`.github/workflows/`, and emits a JSON document describing the matches. The
data-driven patterns (METADATA `class: data-driven`, `detector: manual`)
are skipped here — they're fired by `collect_runs.py` against real gh
run/job timings + logs.

Output contract: a finding dict with these required keys:
    id, pattern, severity, title, workflow_file, line, affected_jobs,
    workflow_activity, evidence, subject, fix_strategy, fix_recipe_anchor

`pattern` MUST be an OPT-id declared in the catalog. The scanner refuses to
emit anything else.

CLI:
    scan.py --root <repo-root> [--out <path>] [--catalog <path>]
            [--skill-commit-sha <sha>] [--commit-sha <sha>] [--repo OWNER/NAME]

Exit codes:
    0  success (zero or more findings emitted)
    1  scanner error (missing workflows dir, catalog parse failure, …)
    2  invalid arguments
"""
from __future__ import annotations

import argparse
import contextlib
import functools
import json
import logging
import os
import posixpath
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("scan")

SCAN_INCOMPLETE_KINDS = frozenset({
    "workflow-unreadable", "workflow-unparseable", "workflow-not-mapping",
    "parallel-group-unread", "symlink-out-of-tree", "no-workflows-dir",
    "opt19-file-cap", "opt19-source-unreadable", "opt113-file-cap",
    "opt113-source-unreadable", "turbo-unreadable",
    "opt25-source-unreadable",
})

INSTANCE_GRANULAR = frozenset({"OPT23"})

_SCAN_ROOT: Path | None = None


def _confine_scan_reads(fn):
    @functools.wraps(fn)
    def wrapped(root: Path, catalog_path: Path,
                default_branch: str | None = None) -> dict[str, Any]:
        global _SCAN_ROOT
        previous_root = _SCAN_ROOT
        _SCAN_ROOT = root.resolve()
        try:
            return fn(root, catalog_path, default_branch)
        finally:
            _SCAN_ROOT = previous_root
    return wrapped


def _inside_scan_root(path: Path) -> bool:
    if _SCAN_ROOT is None:
        return True
    try:
        path.resolve(strict=True).relative_to(_SCAN_ROOT.resolve(strict=True))
        return True
    except (OSError, ValueError):
        return False


def _out_of_tree_symlinks(root: Path) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames
                       if d not in {".git", "node_modules", "dist", "build",
                                    "out", "coverage", "vendor", "target",
                                    "__pycache__"}]
        for name in [*dirnames, *filenames]:
            path = Path(dirpath, name)
            if path.is_symlink() and not _inside_scan_root(path):
                records.append({
                    "path": path.relative_to(root).as_posix(),
                    "kind": "symlink-out-of-tree",
                    "reason": "symlink resolves outside the scanned tree",
                })
        dirnames[:] = [d for d in dirnames if not Path(dirpath, d).is_symlink()]
    return records

try:
    import yaml
except ImportError:  # pragma: no cover — surfaced loudly if missing
    print("ERROR: PyYAML is required — install it with "
          "`python3 -m pip install pyyaml` (or `pip install pyyaml`)",
          file=sys.stderr)
    sys.exit(1)

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from workflow_steps import (  # noqa: E402
    effective_if,
    job_leaf_steps,
    job_walk,
    MALFORMED_KINDS,
    parallel_steps_stats,
    parallel_steps_used,
)
from shell_prefix import SHELL_PREFIX_SRC  # noqa: E402  (one source for three detectors)

sys.modules.setdefault("scan", sys.modules[__name__])

from detectors import (  # noqa: E402
    PATTERNS as _REGISTERED_PATTERNS,
    registered_mapping,
)



_HEADING_RE = re.compile(r"^### (OPT\d+) — (.+?)$", re.M)
_METADATA_RE = re.compile(r"<!-- METADATA\n(.*?)\n-->", re.S)


@dataclass(frozen=True)
class CatalogEntry:
    pattern: str            # e.g. "OPT23"
    impact: str             # HIGH / MEDIUM / LOW
    finding_class: str      # static | data-driven | structural
    detector: str           # yaml-path | yaml-path-absent | regex | … | manual
    affected_files: str     # glob pattern
    fix_strategy: str       # kebab-case slug
    title_template: str     # human-readable; may contain {basename} / {job}
    anchor: str             # link target in the rendered catalog
    match: str = ""
    yaml_path: str = ""
    yaml_value: str = ""
    wf_name_filter: str = ""   # only fire when the workflow filename matches this regex
    wf_name_exclude: str = ""  # skip when the workflow filename matches this regex


def _slug_anchor(opt_id: str, title: str) -> str:
    raw = f"{opt_id.lower()}--{title.lower()}"
    raw = re.sub(r"[^\w\s-]", "", raw)
    return re.sub(r"\s", "-", raw)


_PATTERN_H1_RE = re.compile(r"^# (OPT\d+) — (.+?)$", re.M)
_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_INDEX_LINE_RE = re.compile(r"^- (OPT\d+) — ", re.M)
PATTERN_FILE_KEYS = ("category", "status", "aliases", "alias_note", "detector_module")


def parse_pattern_file(path: Path) -> tuple[dict, str, str, str]:
    text = path.read_text(encoding="utf-8")
    fm = _FRONTMATTER_RE.match(text)
    if not fm:
        raise ValueError(f"{path}: no YAML frontmatter")
    meta = yaml.safe_load(fm.group(1))
    if not isinstance(meta, dict):
        raise ValueError(f"{path}: frontmatter is not a mapping")
    rest = text[fm.end():]
    h1 = _PATTERN_H1_RE.search(rest)
    if not h1 or rest[:h1.start()].strip():
        raise ValueError(f"{path}: the first line after the frontmatter is not `# OPT<n> — Title`")
    return meta, h1.group(1), h1.group(2).strip(), rest[h1.end():]


def pattern_files(directory: Path) -> list[Path]:
    index = directory / "INDEX.md"
    ids = _INDEX_LINE_RE.findall(index.read_text(encoding="utf-8")) if index.is_file() else []
    listed = [p for i in ids for p in sorted(directory.glob(f"{i.lower()}-*.md"))[:1]]
    listed = list(dict.fromkeys(listed))
    rest = sorted((p for p in directory.glob("opt*.md")
                   if p not in listed and re.match(r"opt\d+-", p.name)),
                  key=lambda p: int(re.match(r"opt(\d+)", p.name).group(1)))
    return listed + rest


def _entry(opt_id: str, title: str, meta: dict) -> CatalogEntry:
    return CatalogEntry(
        pattern=meta.get("pattern", opt_id),
        impact=meta.get("impact", "MEDIUM").upper(),
        finding_class=meta.get("class", "static"),
        detector=meta.get("detector", "manual"),
        affected_files=meta.get("affected_files", ""),
        fix_strategy=meta.get("fix_strategy", ""),
        title_template=meta.get("title_template", title),
        anchor=_slug_anchor(opt_id, title),
        match=meta.get("match", ""),
        yaml_path=meta.get("yaml_path", ""),
        yaml_value=meta.get("yaml_value", ""),
        wf_name_filter=meta.get("wf_name_filter", ""),
        wf_name_exclude=meta.get("wf_name_exclude", ""),
    )


def load_catalog(path: Path) -> list[CatalogEntry]:
    if path.is_dir():
        entries = []
        for p in pattern_files(path):
            fm, opt_id, title, _ = parse_pattern_file(p)
            meta = {k: str(v) for k, v in fm.items()
                    if k not in PATTERN_FILE_KEYS and v is not None}
            entries.append(_entry(opt_id, title, meta))
        return entries
    text = path.read_text(encoding="utf-8")
    entries: list[CatalogEntry] = []
    heads = list(_HEADING_RE.finditer(text))
    for i, h in enumerate(heads):
        opt_id, title = h.group(1), h.group(2).strip()
        block_end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        block = text[h.end():block_end]
        m = _METADATA_RE.search(block)
        if not m:
            continue
        meta = dict(
            (k.strip(), v.strip().strip('"'))
            for k, v in (
                line.split(":", 1)
                for line in m.group(1).splitlines() if ":" in line
            )
        )
        entries.append(_entry(opt_id, title, meta))
    return entries



@dataclass
class Hit:
    line: int = 0
    affected_jobs: list[str] = field(default_factory=list)
    evidence: str = ""
    match_text: str = ""    # short identifier (e.g. the matched value)
    snippet: str = ""
    facts: dict[str, Any] = field(default_factory=dict)


def _raw_line(raw: str, line: int) -> str:
    if line and line > 0:
        lines = raw.splitlines()
        if line <= len(lines):
            return lines[line - 1].rstrip()
    return ""


def _block_lines(raw: str, start_line: int, max_lines: int = 12) -> str:
    lines = raw.splitlines()
    if not (start_line and 0 < start_line <= len(lines)):
        return ""
    head = lines[start_line - 1]
    base_indent = len(head) - len(head.lstrip())
    out = [head.rstrip()]
    for ln in lines[start_line:]:
        if not ln.strip():
            continue
        if (len(ln) - len(ln.lstrip())) <= base_indent:
            break
        out.append(ln.rstrip())
        if len(out) >= max_lines:
            break
    return "\n".join(out)



def _line_of(raw: str, needle: str) -> int:
    for i, ln in enumerate(raw.splitlines(), 1):
        if needle in ln:
            return i
    return 0


def _line_of_in_job(raw: str, job_name: str, needle: str) -> int:
    lines = raw.splitlines()
    jobs_at = next(
        (i for i, ln in enumerate(lines) if re.match(r"^jobs:\s*(#.*)?$", ln)), None)
    if jobs_at is None:
        return 0
    indent = None
    for i in range(jobs_at + 1, len(lines)):
        ln = lines[i]
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        m = re.match(r"^(\s+)\S", ln)
        indent = len(m.group(1)) if m else None
        break
    if not indent:
        return 0
    header = re.compile(rf"^\s{{{indent}}}([A-Za-z0-9_.-]+):\s*(#.*)?$")
    start = None
    for i in range(jobs_at + 1, len(lines)):
        m = header.match(lines[i])
        if m and m.group(1) == job_name:
            start = i
            break
    if start is None:
        return 0
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if header.match(lines[j]):
            end = j
            break
    for k in range(start, end):
        if needle in lines[k]:
            return k + 1
    return 0


def _line_of_nth_in_job(raw: str, job_name: str, needle: str, occurrence: int) -> int:
    lines = raw.splitlines()
    jobs_at = next(
        (i for i, ln in enumerate(lines) if re.match(r"^jobs:\s*(#.*)?$", ln)), None)
    if jobs_at is None:
        return 0
    indent = None
    for i in range(jobs_at + 1, len(lines)):
        ln = lines[i]
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        m = re.match(r"^(\s+)\S", ln)
        indent = len(m.group(1)) if m else None
        break
    if not indent:
        return 0
    header = re.compile(rf"^\s{{{indent}}}([A-Za-z0-9_.-]+):\s*(#.*)?$")
    start = None
    for i in range(jobs_at + 1, len(lines)):
        m = header.match(lines[i])
        if m and m.group(1) == job_name:
            start = i
            break
    if start is None:
        return 0
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if header.match(lines[j]):
            end = j
            break
    count = 0
    for k in range(start, end):
        if lines[k].lstrip().startswith("#"):
            continue
        if needle in lines[k]:
            count += 1
            if count == occurrence:
                return k + 1
    return 0  # Not enough occurrences


def _jobs_from_doc(doc: dict) -> dict[str, dict]:
    jobs = doc.get("jobs") or {}
    return jobs if isinstance(jobs, dict) else {}



_GIT_HISTORY_RE = re.compile(
    r"auto-?changeset|changeset(s)?[ -](version|publish|cli)|changesets/action|"
    r"changelog|release-please|"
    r"git\s+(fetch|show|log|describe|rev-list|rev-parse|tag)|"
    r"git\s+(pull|rebase|merge|cherry-pick)\b|"
    r"git\s+diff\b.*(\.\.\.|origin/)|"
    r"git\s+diff\b[^\n|]*\.sha\b|"
    r"git\s+diff\b(?:(?!\s--\s|>)[^\n|])*\$[({]?[A-Za-z_0-9]|"
    r"git\s+cat-file\b(?![^\n|;&]*\bHEAD(?![~^]))|"
    r"fetch-tags|--tags|"
    r"dorny/paths-filter|tj-actions/changed-files|"
    r"nx\s+affected|--affected|lerna\b.*--since|\[origin/|\.\.\.[A-Za-z]",
    re.I)
_HISTORY_JOB_NAME_RE = re.compile(
    r"changeset|changelog|release|version|snapshot|publish", re.I)

_GIT_HISTORY_LOCAL_ACTIONS: set[str] = set()
_GIT_HISTORY_LOCAL_SCRIPTS: set[str] = set()
_GIT_PARENT_DEPTH_LOCAL_SCRIPTS: dict[str, int] = {}

_LOCAL_USES_PREFIXES = ("./", "$/")


def _is_local_uses(uses: str) -> bool:
    return uses.startswith(_LOCAL_USES_PREFIXES)


_LINE_CONTINUATION_RE = re.compile(r"\\\n[ \t]*")
_INLINE_TOOL_PREFIX = (
    r"(?:^|[\n;&|])\s*(?:(?:env|sudo|time)\s+)*"
    r"(?:(?:npx|bunx|yarn|pnpm\s+exec)\s+)?"
)
_INLINE_HISTORY_OPERAND_RE = re.compile(
    _INLINE_TOOL_PREFIX
    + r"(?:pnpm|turbo)\b[^\n;&|]*--filter(?:=|\s+)[^\n;&|]*\.\.\.\[[^\]\n]+\]|"
    + _INLINE_TOOL_PREFIX
    + r"(?:jest|vitest|eslint|nx|lerna|turbo)\b[^\n;&|]*"
      r"--(?:changedSince|changed|diffBase|base|since)(?:=|\s+)['\"]?[^\s'\"]+",
    re.I,
)
_INLINE_PARENT_ONLY_OPERAND_RE = re.compile(
    _INLINE_TOOL_PREFIX
    + r"(?:pnpm|turbo)\b[^\n;&|]*--filter(?:=|\s+)"
      r"['\"]?\.\.\.\[\s*HEAD(?:~\d+|\^\d*)+\s*\]['\"]?|"
    + _INLINE_TOOL_PREFIX
    + r"(?:jest|vitest|eslint|nx|lerna|turbo)\b[^\n;&|]*"
      r"--(?:changedSince|changed|diffBase|base|since)(?:=|\s+)"
      r"['\"]?HEAD(?:~\d+|\^\d*)+['\"]?",
    re.I,
)


def _has_git_history_op(text: str) -> bool:
    joined = _LINE_CONTINUATION_RE.sub(" ", text)
    joined = _INLINE_PARENT_ONLY_OPERAND_RE.sub("", joined)
    return bool(_GIT_HISTORY_RE.search(joined)
                or _INLINE_HISTORY_OPERAND_RE.search(joined))


_FIRST_PARTY_SCRIPT_RE = re.compile(
    r"(?:^|[\n;&|])\s*(?:(?:if|then|while|until|!|exec|time|sudo|env)\s+|"
    r"[A-Za-z_][A-Za-z_0-9]*=[^\s;&|]+\s+)*(?:"
    r"(?P<direct>(?:\./|\$GITHUB_WORKSPACE/|\$\{\{\s*github\.workspace\s*\}\}/)[^\s;&|]+)|"
    r"(?:bash|sh|python(?:\d+(?:\.\d+)?)?|node)"
    r"(?!\s+-(?:m|c)\b)(?:\s+-(?!-?(?:m|c)\b)\S+)*\s+"
    r"(?P<interpreter>(?!-)(?:\./)?[^\s;&|]+)"
    r")(?=[\s;&|]|$)",
    re.M,
)
_SCRIPT_GIT_HISTORY_RE = re.compile(
    r"(?:^|[\n;&|(`]|\b(?:if|then|while|until)\s+)\s*[@+-]?\s*(?:shell\s+)?(?:"
    r"git\s+(?:rev-list|describe|merge-base)\b|"
    r"git\s+log\b[^\n|;&]*\.\.\.?|"
    r"git\s+diff\b(?:(?!\s--\s|>)[^\n|;&])*(?:\.\.\.?|\borigin/|\brefs/|HEAD[~^]|\.sha\b|\$[({]?[A-Za-z_0-9])|"
    r"git\s+fetch\b[^\n|;&]*(?:--unshallow\b|--depth(?:=|\s)|--tags\b)|"
    r"(?:npx\s+|pnpm\s+|yarn\s+)?changesets?\b|"
    r"(?:dorny/paths-filter|tj-actions/changed-files)\b"
    r")",
    re.I | re.M,
)
_SCRIPT_SHELL_CALL_RE = re.compile(
    r"(?:execSync|exec|os\.system|subprocess\.(?:run|call|check_call|"
    r"check_output|Popen))\s*\(\s*(['\"])(?P<command>git\s+.*?)\1",
    re.I,
)
_SCRIPT_LITERAL_CALL_RE = re.compile(
    r"subprocess\.(?:run|call|check_call|check_output|Popen)\s*\(\s*\[(?P<python>[^\]\n]*)\]|"
    r"(?:spawn|spawnSync|execFile|execFileSync)\s*\(\s*['\"]git['\"]\s*,\s*\[(?P<node>[^\]\n]*)\]",
    re.I,
)
_SCRIPT_LITERAL_ARG_RE = re.compile(r"(['\"])(.*?)\1")
_SCRIPT_COMMENT_LINE_RE = re.compile(r"^\s*(?:#|//).*$", re.M)
_SCRIPT_GIT_ARGS_RE = re.compile(
    r"^git\s+(?:rev-list|describe|merge-base)\b|"
    r"^git\s+log\b.*\.\.\.?|"
    r"^git\s+diff\b(?:(?!\s--\s|>).)*(?:\.\.\.?|\borigin/|\brefs/|HEAD[~^]|\.sha\b|\$[({]?[A-Za-z_0-9])|"
    r"^git\s+fetch\b.*(?:--unshallow\b|--depth(?:=|\s)|--tags\b)",
    re.I,
)
_SCRIPT_MAX_BYTES = 1024 * 1024
_MAKE_CALL_RE = re.compile(r"(?:^|[\n;&|])\s*(?:env\s+)?make(?:\s|$)", re.M)
_SNAPCRAFT_CALL_RE = re.compile(r"(?:^|[\n;&|])\s*snapcraft(?:\s|$)", re.M)
_BUILD_TOOL_SCRIPT_REFS = {"Makefile", "snap/snapcraft.yaml"}
_SCRIPT_PARENT_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:HEAD|[A-Za-z0-9_./-]+)"
    r"(?P<chain>(?:~\d+|\^\d*)+)",
    re.I,
)
_SCRIPT_PARENT_PART_RE = re.compile(r"~(\d+)|\^(\d*)")


def _first_party_script_refs(text: str) -> set[str]:
    joined = _LINE_CONTINUATION_RE.sub(" ", text)
    refs = {ref.strip("'\"") for match in _FIRST_PARTY_SCRIPT_RE.finditer(joined)
            if (ref := (match.group("direct") or match.group("interpreter")))}
    normalized = set()
    for ref in refs:
        ref = re.sub(r"^\$GITHUB_WORKSPACE/", "$/", ref)
        ref = re.sub(r"^\$\{\{\s*github\.workspace\s*\}\}/", "$/", ref)
        normalized.add(ref)
    if _MAKE_CALL_RE.search(joined):
        normalized.add("Makefile")
    if _SNAPCRAFT_CALL_RE.search(joined):
        normalized.add("snap/snapcraft.yaml")
    return normalized


def _script_working_directory(job: dict, step: dict,
                              workflow: dict | None = None) -> str:
    defaults = job.get("defaults")
    run_defaults = defaults.get("run") if isinstance(defaults, dict) else None
    workflow_defaults = workflow.get("defaults") if isinstance(workflow, dict) else None
    workflow_run = (workflow_defaults.get("run")
                    if isinstance(workflow_defaults, dict) else None)
    workflow_inherited = (workflow_run.get("working-directory")
                          if isinstance(workflow_run, dict) else None)
    inherited = (run_defaults.get("working-directory")
                 if isinstance(run_defaults, dict) else workflow_inherited)
    value = step.get("working-directory", inherited)
    return str(value).strip() if value not in (None, "") else "."


def _script_ref_key(ref: str, working_directory: str) -> str:
    if ref.startswith("$/"):
        return ref
    return ref if working_directory in ("", ".") else f"{working_directory}\0{ref}"


def _script_key_parts(key: str) -> tuple[str, str]:
    working_directory, separator, ref = key.partition("\0")
    return (working_directory, ref) if separator else (".", working_directory)


def _local_script_path(root: Path, key: str) -> "Path | None":
    working_directory, ref = _script_key_parts(key)
    root_relative = ref.startswith("$/")
    candidate = root / (ref[2:] if ref.startswith(("./", "$/")) else ref)
    if working_directory != "." and not root_relative:
        candidate = root / working_directory / (ref[2:] if ref.startswith("./") else ref)
    try:
        root_n = os.path.realpath(root)
        candidate_n = os.path.realpath(candidate)
        if os.path.commonpath([root_n, candidate_n]) != root_n:
            return None
    except ValueError:
        return None
    return candidate


def _read_local_script(root: Path, key: str) -> "str | None":
    path = _local_script_path(root, key)
    if path is None:
        return None
    try:
        if path.stat().st_size > _SCRIPT_MAX_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None


def _has_script_git_history_op(text: str) -> bool:
    without_comments = _SCRIPT_COMMENT_LINE_RE.sub("", text)
    joined = _LINE_CONTINUATION_RE.sub(" ", without_comments)
    if _SCRIPT_GIT_HISTORY_RE.search(joined):
        return True
    for match in _SCRIPT_SHELL_CALL_RE.finditer(joined):
        if _SCRIPT_GIT_ARGS_RE.search(match.group("command")):
            return True
    for match in _SCRIPT_LITERAL_CALL_RE.finditer(joined):
        raw = match.group("python") or match.group("node") or ""
        args = [value for _quote, value in _SCRIPT_LITERAL_ARG_RE.findall(raw)]
        if match.group("python") is not None:
            if not args or args.pop(0).lower() != "git":
                continue
        command = "git " + " ".join(args)
        if _SCRIPT_GIT_ARGS_RE.search(command):
            return True
    return False


def _script_parent_depth(text: str) -> int:
    without_comments = _SCRIPT_COMMENT_LINE_RE.sub("", text)
    distances = []
    for match in _SCRIPT_PARENT_REF_RE.finditer(without_comments):
        distance = 0
        for tilde, caret in _SCRIPT_PARENT_PART_RE.findall(match.group("chain")):
            distance += int(tilde or caret or "1")
        distances.append(distance)
    return max(distances, default=0) + 1 if distances else 0


def _inline_parent_operand_depth(text: str) -> int:
    return max(
        (_script_parent_depth(match.group(0))
         for match in _INLINE_PARENT_ONLY_OPERAND_RE.finditer(text)),
        default=0,
    )


def _local_script_needs_history(root: Path, key: str) -> bool:
    text = _read_local_script(root, key)
    return text is None or _has_script_git_history_op(text)


def _index_local_git_scripts(root: Path,
                             parsed: list[tuple[str, dict, str]]) -> set[str]:
    refs: set[str] = set()
    for _rel, doc, _raw in parsed:
        for job in _jobs_from_doc(doc).values():
            if not isinstance(job, dict):
                continue
            for step in _steps(job):
                working_directory = _script_working_directory(job, step, doc)
                for ref in _first_party_script_refs(str(step.get("run") or "")):
                    refs.add(_script_ref_key(ref, working_directory))
    refs = {ref for ref in refs
            if (_script_key_parts(ref)[1] not in _BUILD_TOOL_SCRIPT_REFS
                or ((_local_script_path(root, ref) or Path()).is_file()))}
    global _GIT_PARENT_DEPTH_LOCAL_SCRIPTS
    history_refs = {ref for ref in refs if _local_script_needs_history(root, ref)}
    parent_depths: dict[str, int] = {}
    for ref in refs - history_refs:
        text = _read_local_script(root, ref)
        depth = _script_parent_depth(text or "")
        if depth:
            parent_depths[ref] = depth
    _GIT_PARENT_DEPTH_LOCAL_SCRIPTS = parent_depths
    return history_refs


def _job_parent_checkout_depth(job: dict, workflow: dict | None = None) -> int:
    depth = _inline_parent_operand_depth(_job_run_blob(job))
    for step in _steps(job):
        working_directory = _script_working_directory(job, step, workflow)
        for ref in _first_party_script_refs(str(step.get("run") or "")):
            key = _script_ref_key(ref, working_directory)
            depth = max(depth, _GIT_PARENT_DEPTH_LOCAL_SCRIPTS.get(key, 0))
    return depth


_NESTED_LOCAL_USES_RE = re.compile(r"['\"]?uses['\"]?:\s*['\"]?((?:\./|\$/)[^\s'\"#]+)")
_MAX_LOCAL_ACTION_DEPTH = 16


def _local_ref_path(root: Path, ref: str) -> "Path | None":
    base = root / ref[2:]  # strip leading "./" or "$/"
    try:
        root_n = os.path.realpath(root)
        base_n = os.path.realpath(base)
        if os.path.commonpath([root_n, base_n]) != root_n:
            return None
    except ValueError:
        return None
    return base


def _read_local_history_file(root: Path, ref: str) -> "str | None":
    base = _local_ref_path(root, ref)
    if base is None:
        return None
    candidates = [base] if base.suffix in (".yml", ".yaml") else [
        base / "action.yml", base / "action.yaml"]
    for cand in candidates:
        try:
            return cand.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):   # ValueError: an embedded NUL byte
            continue
    return None


def _local_action_needs_history(root: Path, ref: str) -> bool:
    seen: set[str] = set()
    queue: list[tuple[str, int]] = [(ref, 0)]
    while queue:
        cur, depth = queue.pop()
        if cur in seen:
            continue
        seen.add(cur)
        if depth > _MAX_LOCAL_ACTION_DEPTH:
            return True
        text = _read_local_history_file(root, cur)
        if (text is None or _has_git_history_op(text)
                or _inline_parent_operand_depth(text)):
            return True
        queue += [(m.split("@")[0].strip(), depth + 1)
                  for m in _NESTED_LOCAL_USES_RE.findall(text)]
    return False


def _index_local_git_actions(root: Path, parsed: list[tuple[str, dict, str]]) -> set[str]:
    refs: set[str] = set()
    for _rel, doc, _raw in parsed:
        for job in _jobs_from_doc(doc).values():
            if not isinstance(job, dict):
                continue
            for s in _steps(job):
                u = _uses(s).split("@")[0].strip()
                if _is_local_uses(u):
                    refs.add(u)
    return {ref for ref in refs if _local_action_needs_history(root, ref)}


def _job_needs_git_history(job: dict, job_name: str = "",
                           workflow: dict | None = None) -> bool:
    blob = _job_run_blob(job)
    uses_blob = "\n".join(_uses(s) for s in _steps(job))
    if _has_git_history_op(blob) or _has_git_history_op(uses_blob):
        return True
    if _GIT_HISTORY_LOCAL_ACTIONS:
        for s in _steps(job):
            if _uses(s).split("@")[0].strip() in _GIT_HISTORY_LOCAL_ACTIONS:
                return True
    if _GIT_HISTORY_LOCAL_SCRIPTS:
        for step in _steps(job):
            working_directory = _script_working_directory(job, step, workflow)
            for ref in _first_party_script_refs(str(step.get("run") or "")):
                if _script_ref_key(ref, working_directory) in _GIT_HISTORY_LOCAL_SCRIPTS:
                    return True
    return bool(_HISTORY_JOB_NAME_RE.search(job_name))


_OPT28_JUSTIFY_LOOKBACK = 6

_OPT28_JUSTIFY_RE = re.compile(
    r"\b(?:rev-list|rev-parse|merge-base|describe|blame|history|ancestors?|"
    r"changelog|tags?|log)\b|"
    r"\bfetch(?!-depth)\b|"
    r"\bshallow\s+clone\b",
    re.I)


def _opt28_history_justification(raw: str, line: int | None) -> str | None:
    if not line:
        return None
    lines = raw.splitlines()
    idx = line - 1  # 0-based index of the matched `fetch-depth: 0` line
    if idx < 0 or idx >= len(lines):
        return None
    step_marker_idx = None
    for i in range(idx, -1, -1):
        text = lines[i]
        if not text.strip():
            continue
        if re.match(r"^\s*-\s", text):
            step_marker_idx = i
            break
    if step_marker_idx is None:
        return None
    marker = lines[step_marker_idx]
    marker_indent = len(marker) - len(marker.lstrip())

    for i in range(idx - 1, max(0, idx - _OPT28_JUSTIFY_LOOKBACK) - 1, -1):
        text = lines[i]
        stripped = text.strip()

        if not stripped:
            break  # a blank line ends the region

        if not stripped.startswith("#"):
            if i >= step_marker_idx:
                continue
            break

        if i < step_marker_idx and len(text) - len(text.lstrip()) > marker_indent:
            break

        if _OPT28_JUSTIFY_RE.search(stripped):
            return stripped.lstrip("#").strip()

    return None


def _detect_opt28(doc: dict, raw: str) -> list[Hit]:
    on = doc.get("on") or doc.get(True)
    if not _on_includes(on, ("pull_request", "push", "workflow_call")):
        return []
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        if _job_needs_git_history(job, job_name, doc):
            continue  # depth:0 is load-bearing here — removing it breaks the job
        checkout_index = 0  # Track which checkout step this is (1-based)
        for step in _steps(job):
            uses = str(step.get("uses") or "")
            if not uses.startswith("actions/checkout"):
                continue
            depth = (step.get("with") or {}).get("fetch-depth")
            if str(depth) == "0":
                checkout_index += 1
                line = _line_of_nth_in_job(raw, job_name, "fetch-depth: 0", checkout_index)
                if _opt28_history_justification(raw, line):
                    continue
                parent_depth = _job_parent_checkout_depth(job, doc)
                detail = (f"parent-only history reads need `fetch-depth: {parent_depth}`"
                          if parent_depth else "no git-history operation found in the job")
                hits.append(Hit(
                    line=line,
                    affected_jobs=[job_name],
                    evidence=f"job `{job_name}` uses `{uses}` with `fetch-depth: 0` "
                             f"({detail})",
                    match_text=job_name,
                ))
    return hits



_LFS_RUN_RE = re.compile(r"git\s+lfs\s+(pull|fetch)\b", re.I)
_LOCAL_USES_RE = re.compile(r"['\"]?uses['\"]?:\s*['\"]?((?:\./|\$/)[^\s'\"#]+)")

_SUBMODULE_PATHS: list[str] = []
_LFS_PATH_HINTS: list[str] = []
_LOCAL_ACTION_TEXT: dict[str, "str | None"] = {}


def _read_repo_file(root: Path, name: str) -> str:
    if not _inside_scan_root(root / name):
        return ""
    try:
        return (root / name).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


_RUST_COVERAGE_COMMAND_RE = re.compile(
    r"(?:^|[\s;&|])cargo\s+(?:\+[^\s;&|]+\s+)?(?:llvm-cov|tarpaulin)\b",
    re.IGNORECASE)


def _fallback_cargo_profiles(text: str) -> dict[str, Any] | None:
    profiles: dict[str, Any] = {"dev": {}, "test": {}}
    section: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        header = re.fullmatch(r"\[\s*([^]]+)\s*\]", line)
        if header:
            name = header.group(1).strip()
            if name in {"profile.dev", "profile.test"}:
                section = name.rsplit(".", 1)[-1]
            elif name.startswith(("profile.dev.", "profile.test.")):
                profiles.setdefault("package_override", True)
                section = None
            else:
                section = None
            continue
        if section is None:
            continue
        assignment = re.fullmatch(r"([\w-]+)\s*=\s*(.+)", line)
        if assignment is None:
            return None
        key, raw_value = assignment.groups()
        if key not in {"debug", "opt-level"}:
            continue
        value = raw_value.strip()
        if value in {"false", "true"}:
            parsed: Any = value == "true"
        elif re.fullmatch(r"\d+", value):
            parsed = int(value)
        elif re.fullmatch(r"(['\"])(?:0|1|2|3|s|z|none|false)\1", value,
                          re.IGNORECASE):
            parsed = value[1:-1]
        else:
            return None
        profiles[section][key] = parsed
    return profiles


def _cargo_profiles(text: str) -> dict[str, Any] | None:
    try:
        import tomllib
    except ImportError:  # Python 3.9/3.10: keep the shipped scanner dependency-free.
        return _fallback_cargo_profiles(text)
    try:
        cargo = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, TypeError):
        return None
    profiles = cargo.get("profile") if isinstance(cargo, dict) else None
    return profiles if isinstance(profiles, dict) else {}


def _read_rust_coverage_profile(
    root: Path, parsed: list[tuple[str, dict, str]],
) -> dict[str, Any] | None:
    jobs: dict[str, dict[str, dict[str, Any]]] = {}
    for rel, doc, _raw in parsed:
        workflow_jobs = doc.get("jobs") if isinstance(doc, dict) else None
        if not isinstance(workflow_jobs, dict):
            continue
        for job_key, job in workflow_jobs.items():
            if not isinstance(job, dict):
                continue
            workflow_defaults = doc.get("defaults") if isinstance(doc.get("defaults"), dict) else {}
            workflow_run_defaults = (workflow_defaults.get("run")
                                     if isinstance(workflow_defaults.get("run"), dict) else {})
            job_defaults = job.get("defaults") if isinstance(job.get("defaults"), dict) else {}
            job_run_defaults = (job_defaults.get("run")
                                if isinstance(job_defaults.get("run"), dict) else {})
            workflow_env = doc.get("env") if isinstance(doc.get("env"), dict) else {}
            job_env = job.get("env") if isinstance(job.get("env"), dict) else {}
            coverage_steps = []
            for step in _steps(job):
                command = step.get("run")
                if not isinstance(command, str) or not _RUST_COVERAGE_COMMAND_RE.search(command):
                    continue
                step_env = step.get("env") if isinstance(step.get("env"), dict) else {}
                profile_env = {
                    str(key).upper() for env in (workflow_env, job_env, step_env)
                    for key in env if str(key).upper().startswith("CARGO_PROFILE_")}
                if (step.get("working-directory")
                        or job_run_defaults.get("working-directory")
                        or workflow_run_defaults.get("working-directory")
                        or re.search(r"(?:^|\s)--manifest-path(?:=|\s)", command)
                        or re.search(r"(?:^|\s)(?:--release|--profile(?:=|\s))", command)
                        or re.search(r"(?:^|[\n;&|])\s*cd\s+", command)
                        or "${{" in command
                        or profile_env
                        or re.search(r"\bCARGO_PROFILE_[A-Z0-9_]+\s*=", command)):
                    continue
                name = str(step.get("name") or "").strip()
                if not name:
                    first_line = next((line.strip() for line in command.splitlines()
                                       if line.strip()), "")
                    name = f"Run {first_line}" if first_line else ""
                if name:
                    coverage_steps.append(name)
            if coverage_steps:
                jobs.setdefault(rel, {})[str(job_key)] = {
                    "job_name": str(job.get("name") or job_key),
                    "steps": coverage_steps,
                }
    if not jobs:
        return None

    cargo_path = root / "Cargo.toml"
    if not _inside_scan_root(cargo_path) or not cargo_path.is_file():
        return {"status": "unreadable", "eligible": False, "jobs": jobs}
    cargo_text = _read_repo_file(root, "Cargo.toml")
    if not cargo_text.strip():
        return {"status": "unreadable", "eligible": False, "jobs": jobs}
    profiles = _cargo_profiles(cargo_text)
    if profiles is None:
        return {"status": "unreadable", "eligible": False, "jobs": jobs}
    dev = profiles.get("dev") if isinstance(profiles.get("dev"), dict) else {}
    test = profiles.get("test") if isinstance(profiles.get("test"), dict) else {}

    package_overrides = bool(
        profiles.get("package_override")
        or (isinstance(dev.get("package"), dict) and dev["package"])
        or (isinstance(test.get("package"), dict) and test["package"]))
    if package_overrides:
        return {"status": "package-overrides", "eligible": False, "jobs": jobs}

    debug = test.get("debug", dev.get("debug"))
    opt_level = test.get("opt-level", dev.get("opt-level"))
    debug_disabled = debug is False or debug == 0 or (
        isinstance(debug, str) and debug.casefold() in {"0", "false", "none"})
    optimized = opt_level not in (None, 0, "0")
    return {
        "status": "configured" if (debug is not None or opt_level is not None) else "defaults",
        "eligible": not (debug_disabled or optimized),
        "effective_profile": "test",
        "debug": debug,
        "opt_level": opt_level,
        "jobs": jobs,
    }


def _parse_gitmodules(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        m = re.match(r"\s*path\s*=\s*(.+?)\s*(?:#.*)?$", line)
        if not m:
            continue
        val = m.group(1).strip()
        if len(val) > 1 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        val = re.sub(r"^\./", "", val).strip("/")
        if val:
            out.append(val)
    return sorted(set(out))


def _parse_lfs_attributes(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        if "filter=lfs" not in fields[1:]:
            continue
        pat = fields[0]
        if pat.startswith("*.") and len(pat) > 2:
            out.append(pat[1:])            # "*.psd" -> ".psd"
            continue
        literal = re.split(r"[\*\?\[]", pat)[0].strip("/")
        if literal:
            out.append(literal)
    return sorted(set(out))


def _read_local_action(root: Path, ref: str) -> "str | None":
    base = _local_ref_path(root, ref)
    if base is None:
        return None
    candidates = [base] if base.suffix in (".yml", ".yaml") else [
        base / "action.yml", base / "action.yaml"]
    for cand in candidates:
        try:
            if _local_ref_path(root, "./" + os.path.relpath(cand, root)) is None:
                continue
            return cand.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):   # ValueError: an embedded NUL byte
            continue
    return None


def _index_local_action_text(root: Path,
                             parsed: list[tuple[str, dict, str]]) -> dict[str, "str | None"]:
    refs: set[str] = set()
    for _rel, doc, _raw in parsed:
        for job in _jobs_from_doc(doc).values():
            if not isinstance(job, dict):
                continue
            for s in _steps(job):
                u = _uses(s).split("@")[0].strip()
                if _is_local_uses(u):
                    refs.add(u)
    out: dict[str, "str | None"] = {}
    for ref in refs:
        parts: list[str] = []
        seen: set[str] = set()
        queue: list[str] = [ref]
        unreadable = False
        while queue:
            cur = queue.pop()
            if cur in seen:
                continue        # a cycle terminates instead of spinning
            seen.add(cur)
            text = _read_local_action(root, cur)
            if text is None:
                unreadable = True
                break
            parts.append(text)
            queue += [m.split("@")[0].strip() for m in _LOCAL_USES_RE.findall(text)]
        out[ref] = None if unreadable else "\n".join(parts)
    return out


def _job_payload_blob(job: dict, doc: dict | None = None,
                      raw: str = "") -> "str | None":
    parts: list[str] = [str(job.get("name") or "")]
    for block in ("env", "defaults", "strategy"):
        vals = job.get(block)
        if vals is not None:
            parts.append(_yaml_text(vals))
    for s, s_if in _steps_with_if(job):
        parts.append(_run(s))
        parts.append(str(s.get("working-directory") or ""))
        parts.append(str(s.get("name") or ""))
        parts.append(str(s_if or ""))
        uses = _uses(s)
        parts.append(uses)
        for block in ("with", "env"):
            vals = s.get(block)
            if isinstance(vals, dict):
                parts += [str(v) for v in vals.values()]
        ref = uses.split("@")[0].strip()
        if _is_local_uses(ref):
            text = _LOCAL_ACTION_TEXT.get(ref)
            if text is None:
                return None     # unreadable local action — can't prove it unread
            if (re.search(r"docker/build-push-action@", text, re.IGNORECASE)
                    or re.search(r"\bdocker\s+(?:buildx\s+)?build\b", text,
                                 re.IGNORECASE)):
                return None
            parts.append(text)
    image_payload = (_opt102_job_image_payload(doc, raw, job)
                     if doc is not None else [])
    if image_payload is None:
        return None
    parts.extend(image_payload)
    return "\n".join(parts)


def _yaml_text(node: Any) -> str:
    if isinstance(node, dict):
        return "\n".join(f"{k}\n{_yaml_text(v)}" for k, v in node.items())
    if isinstance(node, (list, tuple)):
        return "\n".join(_yaml_text(v) for v in node)
    return str(node)


def _payload_line(raw: str, job_name: str, key: str, accepted: tuple[str, ...]) -> int:
    for value in accepted:
        for cased in (value, value.upper(), value.capitalize()):
            for lit in (cased, f'"{cased}"', f"'{cased}'"):
                line = _line_of_in_job(raw, job_name, f"{key}: {lit}")
                if line:
                    return line
    return 0


def _detect_opt76(doc: dict, raw: str) -> list[Hit]:
    if not (_SUBMODULE_PATHS or _LFS_PATH_HINTS):
        return []   # nothing declared in the repo — no path to prove unread
    on = doc.get("on") or doc.get(True)
    if not _on_includes(on, ("pull_request", "push", "workflow_call")):
        return []
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        blob = _job_payload_blob(job, doc, raw)
        if blob is None:
            continue    # fail closed
        blob_l = blob.lower()
        reads_submodule = any(p.lower() in blob_l for p in _SUBMODULE_PATHS)
        reads_lfs_path = any(h.lower() in blob_l for h in _LFS_PATH_HINTS)
        flagged: set[str] = set()
        for step in _steps(job):
            if not _uses(step).startswith("actions/checkout"):
                continue
            with_ = step.get("with")
            if not isinstance(with_, dict):
                with_ = {}
            if str(with_.get("repository") or "").strip():
                continue
            sub = str(with_.get("submodules", "")).lower()
            line = (_payload_line(raw, job_name, "submodules", ("true", "recursive"))
                    if sub in ("true", "recursive") else 0)
            if (_SUBMODULE_PATHS and line and not reads_submodule
                    and "submodule" not in flagged):
                flagged.add("submodule")
                paths = ", ".join(f"`{p}`" for p in _SUBMODULE_PATHS)
                hits.append(Hit(
                    line=line,
                    affected_jobs=[job_name],
                    evidence=(
                        f"job `{job_name}` checks out with `submodules: {sub}`, and no "
                        f"step in the job, local action, or resolved Dockerfile "
                        f"references the submodule path(s) declared in `.gitmodules`: "
                        f"{paths}"),
                    match_text=job_name,
                    snippet=_raw_line(raw, line),
                ))
            lfs_line = (_payload_line(raw, job_name, "lfs", ("true",))
                        if str(with_.get("lfs", "")).lower() == "true" else 0)
            if (_LFS_PATH_HINTS and lfs_line and not reads_lfs_path
                    and "lfs" not in flagged):
                flagged.add("lfs")
                line = lfs_line
                hints = ", ".join(f"`{h}`" for h in _LFS_PATH_HINTS)
                hits.append(Hit(
                    line=line,
                    affected_jobs=[job_name],
                    evidence=(
                        f"job `{job_name}` checks out with `lfs: true`, and no step in "
                        f"the job, local action, or resolved Dockerfile references "
                        f"the LFS-tracked path(s) in `.gitattributes`: {hints}"),
                    match_text=job_name,
                    snippet=_raw_line(raw, line),
                ))
        if _LFS_PATH_HINTS and not reads_lfs_path and "lfs" not in flagged:
            matched = next(
                (m.group(0) for m in (_LFS_RUN_RE.search(_run(s)) for s in _steps(job))
                 if m),
                None,
            )
            if matched:
                flagged.add("lfs")
                line = (_line_of_in_job(raw, job_name, matched)
                        or _line_of_in_job(raw, job_name, "git lfs"))
                hints = ", ".join(f"`{h}`" for h in _LFS_PATH_HINTS)
                hits.append(Hit(
                    line=line,
                    affected_jobs=[job_name],
                    evidence=(
                        f"job `{job_name}` runs `git lfs` to download LFS objects, and "
                        f"no step in the job, local action, or resolved Dockerfile "
                        f"references the LFS-tracked path(s) in `.gitattributes`: {hints}"),
                    match_text=job_name,
                    snippet=_raw_line(raw, line),
                ))
    return hits



def _matrix_axis_keys(strategy: dict) -> list[str]:
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    if not isinstance(matrix, dict):
        return []
    return [k for k in matrix if k not in ("include", "exclude")]


_SHARD_AXIS_RE = re.compile(r"shard|chunk|split|partition", re.IGNORECASE)  # (a later module-level rebinding used to win at import time; inlined here so shard detection is byte-for-byte unchanged)


def _matrix_is_shard_indexed(strategy: dict) -> bool:
    return any(_SHARD_AXIS_RE.search(k) for k in _matrix_axis_keys(strategy))


def _detect_opt35(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        strategy = job.get("strategy") or {}
        if not (isinstance(strategy, dict) and strategy.get("fail-fast") is False):
            continue
        if not _matrix_is_shard_indexed(strategy):
            continue  # diagnostic matrix → fail-fast:false is correct, not a finding
        line = _line_of_in_job(raw, job_name, "fail-fast: false")
        hits.append(Hit(
            line=line,
            affected_jobs=[job_name],
            evidence=(f"job `{job_name}` runs a shard-indexed matrix with "
                      f"`strategy.fail-fast: false` — a failed shard leaves the "
                      f"other (identical) shards running"),
            match_text=job_name,
        ))
    return hits



_PR_PUSH_RE = re.compile(r"\b(pull_request|push)\b")


_RELEASE_NAME_RE = re.compile(r"release|publish|deploy|version|tag|snapshot", re.I)
_RELEASE_OP_RE = re.compile(
    r"changeset(s)?[ -](publish|version|cli)|changesets/action|npm\s+publish|"
    r"pnpm\s+publish|yarn\s+publish|gh\s+release|docker\s+push|"
    r"git\s+push.*--tags|softprops/action-gh-release|pypi|twine\s+upload", re.I)


def _is_release_like(doc: dict) -> bool:
    if _RELEASE_NAME_RE.search(str(doc.get("name") or "")):
        return True
    for job in _jobs_from_doc(doc).values():
        if not isinstance(job, dict):
            continue
        if _RELEASE_OP_RE.search(_job_run_blob(job)):
            return True
        if any(_RELEASE_OP_RE.search(_uses(s)) for s in _steps(job)):
            return True
    return False


def _is_aggregator_job(job: dict) -> bool:
    if not isinstance(job, dict):
        return False
    steps = _steps(job)
    if any("alls-green" in _uses(s) for s in steps):
        return True
    try:
        text = yaml.safe_dump(job)
    except yaml.YAMLError:
        text = str(job)
    if re.search(r"(?:to|from)JSON\(\s*needs\s*\)", text):
        return True
    return bool(job.get("needs")) and len(steps) <= 1


def _all_jobs_have_concurrency(doc: dict) -> bool:
    real = [j for j in _jobs_from_doc(doc).values()
            if isinstance(j, dict) and not _is_aggregator_job(j)]
    return bool(real) and all("concurrency" in j for j in real)


def _detect_opt45(doc: dict, raw: str) -> list[Hit]:
    on = doc.get("on") or doc.get(True)  # PyYAML reads `on:` as bool True
    triggers = [t for t in ("pull_request", "push") if _on_includes(on, (t,))]
    if not triggers:
        return []
    if "concurrency" in doc or _all_jobs_have_concurrency(doc):
        return []  # already protected (top-level or per-job)
    if _is_release_like(doc):
        return []  # cancelling a superseded release run is unsafe — not a finding
    on_line, block = _on_block(raw)
    trig = "/".join(triggers)
    return [Hit(
        line=on_line or 1,
        affected_jobs=list(_jobs_from_doc(doc).keys()),
        evidence=(f"workflow triggers on {trig} but declares no `concurrency:` "
                  f"(top-level or per-job) — superseded runs keep occupying a "
                  f"runner"),
        match_text="(workflow)",
        snippet=block,
    )]



_OPT91_XCODEBUILD_RE = re.compile(r"(?:^|\s)(?:xcrun\s+)?xcodebuild(?:\s|$)", re.I)
_OPT91_GENERIC_SIM_RE = re.compile(
    r"generic\s*/\s*platform\s*=\s*[^'\"\n]*(?:iOS|tvOS|watchOS|visionOS)?\s*Simulator",
    re.I,
)
_OPT91_ONE_ARCH = frozenset({"arm64", "x86_64"})
_OPT91_HOST_ARCH_RE = re.compile(
    r"\$\(\s*uname\s+-m\s*\)|\$\{\{[^}]*runner\.arch[^}]*\}\}", re.I)
_OPT91_COMPILE_ACTIONS = frozenset({"build", "test", "archive", "analyze", "build-for-testing"})
_OPT91_SIMULATOR_ACTIONS = frozenset({"build", "test", "build-for-testing"})
_OPT91_VALUE_OPTIONS = frozenset(o.lower() for o in (
    "-project", "-workspace", "-scheme", "-target", "-configuration", "-sdk",
    "-destination", "-destination-timeout", "-derivedDataPath",
    "-resultBundlePath", "-resultBundleVersion", "-archivePath", "-xcconfig",
    "-testPlan", "-toolchain", "-arch", "-jobs", "-xctestrun",
    "-testProductsPath", "-exportPath", "-exportOptionsPlist",
    "-clonedSourcePackagesDirPath", "-packageCachePath",
    "-parallel-testing-enabled", "-parallel-testing-worker-count",
    "-maximum-concurrent-test-simulator-destinations",
    "-maximum-parallel-testing-workers", "-enableCodeCoverage",
    "-test-iterations", "-only-test-configuration", "-skip-test-configuration",
    "-test-timeouts-enabled", "-default-test-execution-time-allowance",
    "-maximum-test-execution-time-allowance", "-collect-test-diagnostics",
    "-authenticationKeyPath", "-authenticationKeyID",
    "-authenticationKeyIssuerID", "-localizationPath", "-exportLanguage",
    "-packageDependencySchemePolicy", "-defaultPackageRegistryURL",
    "-scmProvider", "-only-testing", "-skip-testing"))
_OPT91_NON_COMPILING_OPTIONS = frozenset(o.lower() for o in (
    "-version", "-list", "-showsdks", "-showdestinations", "-showBuildSettings",
    "-showBuildSettingsForIndex", "-showTestPlans", "-resolvePackageDependencies",
    "-exportArchive", "-exportNotarizedApp", "-exportLocalizations",
    "-importLocalizations", "-create-xcframework", "-checkFirstLaunchStatus",
    "-runFirstLaunch", "-dry-run", "-n"))
_OPT91_INDEX_CONSUMER_RE = re.compile(
    r"\bperiphery\b|index[-_ ]?store|Index\.noindex|IndexStoreDB|/DataStore\b",
    re.I)
_OPT91_INDEX_SETTING_RE = re.compile(r"COMPILER_INDEX_STORE_ENABLE", re.I)
_OPT91_SETTING_RE = re.compile(
    r"^\s*(?P<key>COMPILER_INDEX_STORE_ENABLE|ARCHS|EXCLUDED_ARCHS)"
    r"(?:\[[^\]]*\])?\s*=\s*(?P<value>[^;\n]*)", re.M)
_OPT91_REPO_FILE_CAP = 2000
_OPT91_REPO_FILE_BYTES = 8_000_000
_OPT91_UNSIZED_REASON = (
    "no matched before/after builds isolate these settings, and this static "
    "check does not read the workflow's run volume")


def _opt91_repo_settings(root: Path | None) -> dict[str, bool]:
    result = {"index_off": False, "arch_set": False}
    if root is None:
        return result
    skipped = {".git", "node_modules", "vendor", "Pods", "Carthage", "build",
               "DerivedData", ".build"}
    seen = 0
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in skipped]
        for filename in filenames:
            if not (filename.endswith(".xcconfig") or filename == "project.pbxproj"):
                continue
            seen += 1
            path = Path(directory) / filename
            try:
                if seen > _OPT91_REPO_FILE_CAP:
                    raise OSError("too many Xcode settings files")
                if path.is_symlink() or path.stat().st_size > _OPT91_REPO_FILE_BYTES:
                    raise OSError("unreadable Xcode settings file")
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return {"index_off": True, "arch_set": True}
            for match in _OPT91_SETTING_RE.finditer(text):
                key = match.group("key")
                value = match.group("value").strip().strip('"').strip()
                if key == "COMPILER_INDEX_STORE_ENABLE":
                    if value.upper() != "YES":
                        result["index_off"] = True
                elif key == "EXCLUDED_ARCHS":
                    if value:
                        result["arch_set"] = True
                elif value and "ARCHS_STANDARD" not in value:
                    result["arch_set"] = True
    return result


def _opt91_xcode_invocations(run: str) -> list[str]:
    normalized = re.sub(r"\\\s*\n", " ", run)
    return [
        segment.strip()
        for segment in re.split(r"\r?\n|&&|\|\||;", normalized)
        if _OPT91_XCODEBUILD_RE.search(segment)
    ]


def _opt91_parse(invocation: str) -> dict[str, Any] | None:
    try:
        tokens = shlex.split(invocation)
    except ValueError:
        return None
    try:
        start = next(i for i, t in enumerate(tokens)
                     if t.rsplit("/", 1)[-1] == "xcodebuild") + 1
    except StopIteration:
        return None
    actions: set[str] = set()
    options: dict[str, str] = {}
    settings: dict[str, str] = {}
    i = start
    while i < len(tokens):
        token = tokens[i]
        low = token.lower()
        if token in {"|", ">", ">>", "2>&1"}:
            break
        if low.startswith("-"):
            if low in _OPT91_VALUE_OPTIONS and i + 1 < len(tokens):
                options[low] = tokens[i + 1]
                i += 2
                continue
            options[low.split(":", 1)[0]] = ""
        elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?=.*", token):
            key, value = token.split("=", 1)
            settings[key.split("[", 1)[0].upper()] = value
        elif low in _OPT91_COMPILE_ACTIONS:
            actions.add(low)
        i += 1
    return {"actions": actions, "options": options, "settings": settings}


def _opt91_env(job: dict, step: dict, doc: dict) -> dict[str, str]:
    result: dict[str, str] = {}
    for owner in (doc, job, step):
        env = owner.get("env") if isinstance(owner, dict) else None
        if isinstance(env, dict):
            result.update({str(key): str(value) for key, value in env.items()})
    return result


def _opt91_arch_state(value: str | None) -> str:
    if value is None:
        return "absent"
    text = value.strip().strip("'\"").strip()
    if _OPT91_HOST_ARCH_RE.fullmatch(text):
        return "one"
    if "$" in text:
        return "unknown"
    words = text.split()
    if len(words) == 1 and words[0].lower() in _OPT91_ONE_ARCH:
        return "one"
    return "many"


def _opt91_index_state(value: str | None) -> str:
    if value is None:
        return "on"
    text = value.strip().strip("'\"").strip().upper()
    if "$" in text:
        return "unknown"
    return "on" if text in {"YES", "DEFAULT"} else "off"


def _opt91_unoptimized(parsed: dict[str, Any]) -> bool:
    configuration = parsed["options"].get("-configuration")
    if configuration is None:
        return "archive" not in parsed["actions"]
    return "$" not in configuration and "debug" in configuration.lower()


def _detect_opt91_xcode_ci(doc: dict, raw: str,
                           repo_settings: dict[str, bool] | None = None
                           ) -> list[Hit]:
    repo_settings = repo_settings or {"index_off": False, "arch_set": False}
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        steps = _steps(job)
        index_consumed = any(
            _OPT91_INDEX_CONSUMER_RE.search(_OPT91_INDEX_SETTING_RE.sub(
                "", f"{_run(step) or ''}\n{step.get('uses') or ''}"))
            for step in steps if isinstance(step, dict))
        job_issues: set[str] = set()
        first_step = ""
        for step in steps:
            run = _run(step)
            if not run:
                continue
            env = _opt91_env(job, step, doc)
            for invocation in _opt91_xcode_invocations(run):
                parsed = _opt91_parse(invocation)
                if parsed is None or not parsed["actions"]:
                    continue
                if set(parsed["options"]) & _OPT91_NON_COMPILING_OPTIONS:
                    continue
                if "-xcconfig" in parsed["options"] or "XCODE_XCCONFIG_FILE" in env:
                    continue
                settings = parsed["settings"]
                issues: set[str] = set()
                index_value = settings.get(
                    "COMPILER_INDEX_STORE_ENABLE",
                    env.get("COMPILER_INDEX_STORE_ENABLE"))
                if (_opt91_index_state(index_value) == "on"
                        and (index_value is not None
                             or not repo_settings["index_off"])
                        and _opt91_unoptimized(parsed)
                        and not index_consumed):
                    issues.add("index")
                arch_value = settings.get("ARCHS", env.get("ARCHS"))
                excluded = settings.get("EXCLUDED_ARCHS", env.get("EXCLUDED_ARCHS"))
                generic_sim = bool(
                    parsed["actions"] & _OPT91_SIMULATOR_ACTIONS
                    and "archive" not in parsed["actions"]
                    and _OPT91_GENERIC_SIM_RE.search(invocation)
                    and "-arch" not in parsed["options"]
                    and not (excluded or "").strip())
                arch_state = _opt91_arch_state(arch_value)
                if generic_sim and (
                        arch_state == "many"
                        or (arch_state == "absent" and not repo_settings["arch_set"])):
                    issues.add("architecture")
                if issues:
                    job_issues.update(issues)
                    if not first_step:
                        first_step = str(step.get("name") or "Run xcodebuild")
        if not job_issues:
            continue
        issue_text = " and ".join(
            part for key, part in (
                ("index", "writes an index store (Xcode's Debug default) that no "
                          "step in the job reads"),
                ("architecture", "uses a generic simulator destination without one "
                                 "host architecture"),
            ) if key in job_issues
        )
        fixes = []
        if "index" in job_issues:
            fixes.append("set `COMPILER_INDEX_STORE_ENABLE=NO`")
        if "architecture" in job_issues:
            fixes.append("set `ARCHS` to the host simulator architecture")
        line = _line_of_in_job(raw, job_name, "xcodebuild")
        hits.append(Hit(
            line=line,
            affected_jobs=[job_name],
            evidence=(
                f"job `{job_name}` step `{first_step}` {issue_text}. "
                f"{' and '.join(fixes)} for CI build/test work; keep generic "
                "destinations for archive/release builds. Runner-minute effect: "
                "saving (part of the build's compile time, not the whole step); "
                f"runner-minute saving: unsized ({_OPT91_UNSIZED_REASON})."
            ),
            match_text=job_name,
            snippet=_block_lines(raw, line),
            facts={"fix_strategy": "xcode-ci-build-shape",
                   "runner_min_unsized_reason": _OPT91_UNSIZED_REASON},
        ))
    return hits



_OPT46_ALWAYS_RE = re.compile(r"\balways\s*\(\s*\)", re.I)
_OPT46_CANCELLED_RE = re.compile(r"\bcancelled\s*\(\s*\)", re.I)
_OPT46_NEEDS_RESULT_RE = re.compile(
    r"needs(?:\.\*|\.[A-Za-z_][\w-]*|\[['\"][^'\"]+['\"]\])?\.result|"
    r"(?:to|from)JSON\s*\(\s*needs\s*\)",
    re.I,
)
_OPT46_RESULT_COMMANDS = frozenset({
    "echo", "printf", "test", "[", "[[", "exit", "set", "true", "false", ":",
    "jq", "case", "esac", "for", "done", "fi"})
_OPT46_SHELL_KEYWORDS = frozenset({"if", "elif", "then", "else", "do", "!"})
_OPT46_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=\S*")


def _opt46_result_only_script(run: str) -> bool:
    script = run.replace("\\\n", " ")
    if "$(" in script or "`" in script:
        return False
    for raw_line in script.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"", "''", line)
        line = re.sub(r"\[\[.*?\]\]", "[[ ]]", line)
        for command in re.split(r"&&|\|\||;;|[;|]", line):
            words = command.split()
            while words and (words[0] in _OPT46_SHELL_KEYWORDS
                             or _OPT46_ASSIGNMENT_RE.fullmatch(words[0])):
                words.pop(0)
            if words and words[0] not in _OPT46_RESULT_COMMANDS:
                return False
    return True


def _opt46_cancellation_enabled(doc: dict) -> bool:
    concurrency = doc.get("concurrency")
    if not isinstance(concurrency, dict):
        return False
    value = concurrency.get("cancel-in-progress")
    if value is True:
        return True
    if not isinstance(value, str):
        return False
    compact = re.sub(r"\s+", "", value).lower()
    return compact not in {"", "false", "${{false}}"}


def _opt46_result_only_step(step: dict) -> bool:
    uses, run = _uses(step), _run(step)
    try:
        step_text = yaml.safe_dump(step)
    except yaml.YAMLError:
        return False
    if uses:
        return "alls-green" in uses and bool(_OPT46_NEEDS_RESULT_RE.search(step_text))
    if not run or not _OPT46_NEEDS_RESULT_RE.search(step_text):
        return False
    return _opt46_result_only_script(run)


def _opt46_check_context(job_name: str, job: dict) -> str | None:
    if isinstance(job.get("strategy"), dict) and job["strategy"].get("matrix"):
        return None
    name = job.get("name", job_name)
    if not isinstance(name, str) or not name.strip() or "${{" in name:
        return None
    return name.strip()


def _detect_opt46_cancelled_aggregate(doc: dict, raw: str) -> list[Hit]:
    if not _opt46_cancellation_enabled(doc):
        return []
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict) or not job.get("needs"):
            continue
        condition = str(job.get("if") or "")
        if (not _OPT46_ALWAYS_RE.search(condition)
                or _OPT46_CANCELLED_RE.search(condition)):
            continue
        executable = [step for step in _steps(job) if _run(step) or _uses(step)]
        if not executable or not all(_opt46_result_only_step(step) for step in executable):
            continue
        line = _line_of_in_job(raw, job_name, f"{job_name}:")
        hits.append(Hit(
            line=line,
            affected_jobs=[job_name],
            evidence=(
                f"aggregate job `{job_name}` uses `if: always()` only to evaluate "
                "dependency results while the workflow cancels superseded runs, so it "
                "can still acquire a runner after cancellation."
            ),
            match_text=job_name,
            snippet=_block_lines(raw, line),
            facts={
                "opt46_check_context": _opt46_check_context(job_name, job),
                "runner_min_unsized_reason": (
                    "the aggregate's compute on cancelled runs is not measured from "
                    "the workflow file"),
            },
        ))
    return hits



_ON_LINE_RE = re.compile(r"^(['\"]?on['\"]?\s*:.*)$", re.M)


def _on_block(raw: str) -> tuple[int, str]:
    m = _ON_LINE_RE.search(raw)
    if not m:
        return 0, ""
    line = raw.count("\n", 0, m.start()) + 1
    return line, _block_lines(raw, line)


_OPT32_TEST_DIR_NAMES = frozenset({"test", "tests", "__tests__", "spec", "specs"})
_OPT32_PATH_SCAN_DIR_CAP = 10_000
_OPT32_SOURCE_READ_CAP = 5_000
_OPT32_SOURCE_BYTES = 512 * 1024
_OPT32_TEST_FILE_RE = re.compile(
    r"(?:^test_.+\.py$|_test\.[A-Za-z0-9]+$|\.(?:test|spec)\.[A-Za-z0-9]+$"
    r"|_spec\.rb$|^conftest\.py$|Tests?\.(?:java|kt|cs|swift)$)")
_OPT32_PACKAGE_MANIFESTS = frozenset({
    "package.json", "pyproject.toml", "setup.py", "setup.cfg", "go.mod",
    "Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts", "Gemfile",
    "deno.json", "jsr.json"})
_OPT32_JS_SPEC_RE = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*|\bexport\s[^'"\n]*?from\s*)"""
    r"""['"](\.{1,2}/[^'"\n]*)['"]""")
_OPT32_PY_IMPORT_RE = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w., ]+))", re.M)
_OPT32_QUOTED_RE = re.compile(r"""['"`]([^'"`\n]+)['"`]""")


def _opt32_gh_glob_regex(pattern: str) -> re.Pattern[str] | None:
    pattern = pattern.strip().lstrip("/")
    if not pattern or any(c in pattern for c in "[]{}+\\"):
        return None
    out: list[str] = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if pattern.startswith("**", i):
                i += 2
                if i < len(pattern) and pattern[i] == "/":
                    out.append("(?:.*/)?")
                    i += 1
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out))


def _opt32_repo_shape(root: Path) -> tuple[dict[str, list[str]], list[str]] | None:
    ignored = {".git", ".hg", ".svn", "node_modules", "vendor", ".venv",
               "venv", "dist", "build", ".cache"}
    tests: dict[str, list[str]] = {}
    packaged: set[str] = set()
    sources: list[str] = []
    visited = 0
    for base, dirs, files in os.walk(root, followlinks=False):
        visited += 1
        if visited > _OPT32_PATH_SCAN_DIR_CAP:
            return None
        dirs[:] = [name for name in dirs if name not in ignored and not name.startswith(".")]
        try:
            rel_dir = Path(base).relative_to(root)
        except ValueError:
            return None
        parts = rel_dir.parts
        test_at = next((i for i, part in enumerate(parts)
                        if part.lower() in _OPT32_TEST_DIR_NAMES), None)
        if test_at is None:
            sources.extend((rel_dir / name).as_posix() for name in files)
            continue
        test_dir = Path(*parts[:test_at + 1]).as_posix()
        if test_at == len(parts) - 1 and _OPT32_PACKAGE_MANIFESTS & set(files):
            packaged.add(test_dir)
        named = [(rel_dir / name).as_posix() for name in files
                 if _OPT32_TEST_FILE_RE.search(name)]
        if named:
            tests.setdefault(test_dir, []).extend(named)
    for test_dir in packaged:
        tests.pop(test_dir, None)
    return tests, sources


def _opt32_references_test_dir(text: str, source: str, test_dir: str) -> bool | None:
    name = test_dir.rsplit("/", 1)[-1]
    src_dir = Path(source).parent
    for spec in _OPT32_JS_SPEC_RE.findall(text):
        resolved = os.path.normpath((src_dir / spec).as_posix()).replace(os.sep, "/")
        if resolved == test_dir or resolved.startswith(test_dir + "/"):
            return True
    if source.endswith(".py"):
        for frm, imp in _OPT32_PY_IMPORT_RE.findall(text):
            mods = [frm] if frm else [m.strip().split(" ")[0] for m in imp.split(",")]
            if any(name in mod.split(".") for mod in mods if mod):
                return True
        return False
    for quoted in _OPT32_QUOTED_RE.findall(text):
        if quoted.startswith(("http://", "https://")):
            continue
        segs = quoted.split("/")
        if len(segs) > 1 and name in segs and "*" not in quoted:
            return True
    return False


def _detect_opt32_deploy_test_paths(
    doc: dict, raw: str, root: Path, default_branch: str | None,
) -> list[Hit]:
    if not default_branch or not _is_release_like(doc):
        return []
    on = doc.get("on") or doc.get(True)
    if not isinstance(on, dict) or "push" not in on:
        return []
    push = on.get("push")
    if not isinstance(push, dict) or not _opt96_push_runs_on(push, default_branch):
        return []
    raw_paths = push.get("paths")
    if not isinstance(raw_paths, list) or "paths-ignore" in push:
        return []
    paths = [str(pattern) for pattern in raw_paths if isinstance(pattern, str)]
    if len(paths) != len(raw_paths) or not paths or any("${{" in p for p in paths):
        return []
    compiled: list[tuple[bool, str, re.Pattern[str]]] = []
    for pattern in paths:
        rx = _opt32_gh_glob_regex(pattern[1:] if pattern.startswith("!") else pattern)
        if rx is None:
            return []  # unsupported glob: what the filter selects is unknown
        compiled.append((pattern.startswith("!"), pattern, rx))

    def final_positive(file_path: str) -> str:
        selected, positive = False, ""
        for negative, pattern, rx in compiled:
            if rx.fullmatch(file_path):
                selected = not negative
                if not negative:
                    positive = pattern
        return positive if selected else ""

    shape = _opt32_repo_shape(root)
    if shape is None:
        return []
    tests, sources = shape
    offenders: dict[str, tuple[str, str]] = {}
    for test_dir, files in tests.items():
        for file_path in files:
            positive = final_positive(file_path)
            if positive:
                offenders.setdefault(test_dir, (file_path, positive))
                break
    if not offenders:
        return []

    selected_sources = [s for s in sources if final_positive(s)]
    if len(selected_sources) > _OPT32_SOURCE_READ_CAP:
        return []
    for source in selected_sources:
        try:
            with open(root / source, "rb") as fh:
                text = fh.read(_OPT32_SOURCE_BYTES).decode("utf-8", "replace")
        except OSError:
            return []
        for test_dir in list(offenders):
            if _opt32_references_test_dir(text, source, test_dir) is not False:
                offenders.pop(test_dir)
        if not offenders:
            return []

    test_dir, (example, positive) = sorted(offenders.items())[0]
    exclusions = ", ".join(f"`'!{d}/**'`" for d in sorted(offenders))
    line = _line_of(raw, positive)  # anchor:workflow-level (push paths gate every deploy job)
    return [Hit(
        line=line,
        affected_jobs=list(_jobs_from_doc(doc).keys()),
        evidence=(
            f"default-branch deploy/release path `{positive}` also selects test file "
            f"`{example}`. Add the negated pattern {exclusions} after the last "
            "positive glob that selects it, in the same `paths:` list (`paths` and "
            "`paths-ignore` cannot both be set for one event). No non-test file "
            "the filter selects imports from that directory. Runner-minute effect: "
            "saving the deploy jobs' compute on test-only default-branch merges; "
            "not sized until those merges' frequency and the affected jobs' "
            "measured compute are available."
        ),
        match_text="(workflow)",
        snippet=_on_block(raw)[1],
        facts={
            "opt32_deploy_test_paths": True,
            "non_pr_lane": True,
            "fix_strategy": "deploy-path-test-exclusion",
            "title": "Deploy path filter includes test-only changes",
        },
    )]


def _detect_opt32(doc: dict, raw: str, root: Path | None = None,
                  default_branch: str | None = None) -> list[Hit]:
    deploy_path_hits = (_detect_opt32_deploy_test_paths(
        doc, raw, root, default_branch) if root is not None else [])
    on = doc.get("on") or doc.get(True)
    triggers = []
    for t in ("pull_request", "push"):
        if not _on_includes(on, (t,)):
            continue
        if t == "pull_request" and not _pr_trigger_runs_every_pr(on):
            continue
        triggers.append(t)
    if not triggers:
        return deploy_path_hits
    if _on_has_paths_filter(on):
        return deploy_path_hits
    if "dorny/paths-filter" in raw or "tj-actions/changed-files" in raw:
        return deploy_path_hits
    if re.search(r"\bhas_code\b|\bchanges\b\s*:|outputs:\s*\n.*\b(changed|affected)\b",
                 raw):
        if re.search(r"if:\s*.*needs\.[\w-]*(changes|detect)[\w-]*\.outputs", raw):
            return deploy_path_hits
    on_line, block = _on_block(raw)
    trig = "/".join(triggers)
    note = (" NOTE: if this workflow is a REQUIRED status check, add a per-job "
            "`dorny/paths-filter` gate that returns a neutral pass — a "
            "workflow-level `paths:` filter would strand the required check on "
            "excluded PRs." if "pull_request" in triggers else "")
    return deploy_path_hits + [Hit(
        line=on_line or 1,
        affected_jobs=list(_jobs_from_doc(doc).keys()),
        evidence=(f"workflow triggers on {trig} but declares no "
                  f"`paths:`/`paths-ignore:` filter (the `on:` block below has "
                  f"no `paths:` key).{note}"),
        match_text="(workflow)",
        snippet=block,
    )]



def _detect_opt36(doc: dict, raw: str) -> list[Hit]:
    on = doc.get("on") or doc.get(True)
    schedules = _on_schedules(on)
    hits: list[Hit] = []
    for entry in schedules:
        cron = (entry or {}).get("cron")
        if not isinstance(cron, str):
            continue
        parts = cron.split()
        if len(parts) < 1:
            continue
        minute = parts[0]
        triggers_per_hour, why = _minute_field_frequency(minute)
        if triggers_per_hour > 1:
            hits.append(Hit(
                line=_line_of(raw, cron),  # anchor:workflow-level (schedule gates ALL jobs; `cron` is the unique schedule identity)
                affected_jobs=list(_jobs_from_doc(doc).keys()),
                evidence=(f"`schedule.cron: '{cron}'` fires {triggers_per_hour}× "
                          f"per hour ({why})"),
                match_text=cron,
            ))
    return hits


def _minute_field_frequency(minute: str) -> tuple[int, str]:
    if minute == "*":
        return 60, "every minute"
    m = re.fullmatch(r"(\*|\d+|\d+-\d+)/(\d+)", minute)
    if m:
        base, step = m.group(1), int(m.group(2))
        if step <= 0:
            return 0, "invalid step"
        if base == "*":
            return 60 // step, f"every {step} minute(s)"
        if "-" in base:
            a, b = (int(x) for x in base.split("-"))
            if b < a:
                return 0, f"empty range {a}-{b}"
            return (b - a) // step + 1, f"every {step} min from {a}-{b}"
        start = int(base)
        return (59 - start) // step + 1, f"every {step} min from {start}"
    if "," in minute:
        toks = [t.strip() for t in minute.split(",") if t.strip()]
        return len(toks), f"explicit list of {len(toks)} minute(s)"
    m = re.fullmatch(r"(\d+)-(\d+)", minute)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return max(b - a + 1, 0), f"range {a}-{b}"
    return 1, "fixed minute"



_SLEEP_RE = re.compile(
    r"^\s*(?:[\w./-]*\s+)?sleep\s+(\d+)",  # bash `sleep 30`, plain
)


_DOCKER_CONTEXT_RE = re.compile(
    r"\b(docker\s+compose|docker\s+run|docker-compose|services:\s*$)\b",
    re.IGNORECASE | re.MULTILINE,
)


_OPT17_MIN_HEALTH_INTERVAL_S = 5
_OPT17_DIRECTORY_CHANGE_RE = re.compile(
    r"(?:^|[\s;&|(])(?:cd|pushd|popd|chdir|Set-Location)(?=\s|$|[;&|)])")


def _opt17_health_seconds(value: Any) -> float | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    units = {"h": 3600, "m": 60, "s": 1, "ms": .001,
             "us": 1e-6, "µs": 1e-6, "μs": 1e-6, "ns": 1e-9}
    parts = re.findall(r"([0-9]+(?:\.[0-9]+)?)(ms|us|µs|μs|ns|h|m|s)", value)
    if not parts or "".join(number + unit for number, unit in parts) != value:
        return None
    return sum(float(number) * units[unit] for number, unit in parts)


def _opt17_service_interval(options: Any) -> float | None:
    if not isinstance(options, str):
        return None
    try:
        args = iter(shlex.split(options))
    except ValueError:
        return None
    intervals = []
    probe = False
    for token in args:
        key, equals, value = token.partition("=")
        if key == "--no-healthcheck" and value != "false":
            return None
        if key == "--health-cmd":
            probe = bool(value) if equals else bool(next(args, ""))
        elif key == "--health-interval":
            intervals.append(value if equals else next(args, ""))
        elif not equals and key in {
            "--health-cmd", "--health-retries", "--health-timeout", "--health-start-period",
            "--health-start-interval", "--env", "-e", "--label", "-l", "--name", "--hostname",
            "--volume", "-v", "--mount", "--publish", "-p", "--network",
        }:
            next(args, None)
    return _opt17_health_seconds(intervals[0]) if probe and len(intervals) == 1 else None


def _opt17_compose_intervals(root: Path, cwd: str, command: str
                             ) -> list[tuple[str, float]]:
    import yaml

    if (not command.lstrip().startswith(("docker ", "docker-compose "))
            or cwd.startswith("/") or re.search(r"[$`;&|<>\\]", command + cwd)):
        return []
    try:
        tokens = shlex.split(command, comments=True)
    except ValueError:
        return []
    if tokens[:2] == ["docker", "compose"]:
        args = tokens[2:]
    elif tokens[:1] == ["docker-compose"]:
        args = tokens[1:]
    else:
        return []
    base = root / cwd
    explicit = args[:1] in (["-f"], ["--file"]) and len(args) >= 2
    names = [args[1]] if explicit else [
        "compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml"]
    args = args[2:] if explicit else args
    if args[:1] != ["up"] or "--wait" not in args[1:]:
        return []
    operands = []
    rest = iter(args[1:])
    for token in rest:
        if token in {"-d", "--detach", "--wait", "--no-build"}:
            continue
        if token == "--wait-timeout" and next(rest, "").isdigit():
            continue
        if re.fullmatch(r"[\w.][\w.-]*", token):
            operands.append(token)
        else:
            return []
    paths = [base / name for name in names if (base / name).is_file()]
    if (len(paths) != 1 or not _inside_scan_root(paths[0])
            or (base / ".env").exists() or (not explicit and any(
                (base / name).exists() for name in (
                    "compose.override.yaml", "compose.override.yml",
                    "docker-compose.override.yaml", "docker-compose.override.yml")))):
        return []
    try:
        text = _read_config_text(paths[0])
        config = yaml.safe_load(text) if text else None
    except (OSError, ValueError, yaml.YAMLError):
        return []
    services = config.get("services") if isinstance(config, dict) and "include" not in config else None
    if not isinstance(services, dict) or set(operands) - services.keys():
        return []
    intervals = []
    for name in operands or services:
        service = services[name]
        if not isinstance(service, dict) or "extends" in service or (
                service.get("profiles") and not operands):
            continue
        health = service.get("healthcheck")
        if not isinstance(health, dict) or health.get("disable", False) is not False:
            continue
        test = health.get("test")
        if not test or isinstance(test, list) and test[:1] == ["NONE"]:
            continue  # No probe in the file: any image HEALTHCHECK is not visible.
        interval = _opt17_health_seconds(health.get("interval"))
        if interval is not None:
            intervals.append((str(name), interval))
    return intervals


def _opt17_health_hits(doc: dict, raw: str, lanes: list[str], root: Path,
                       default_branch: str) -> list[Hit]:
    events = set(lanes) & {"pull_request", "pull_request_target", "merge_group"}
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        reachable = {event for event in events if _opt96_condition_allows(
            job.get("if"), event, default_branch)}
        if not reachable:
            continue
        seen: set[tuple[str, str, float]] = set()

        def add(source: str, service: str, seconds: float | None, line: int) -> None:
            if seconds is None or seconds < _OPT17_MIN_HEALTH_INTERVAL_S:
                return
            key = (source, service, seconds)
            if key in seen:
                return
            seen.add(key)
            finding = {"source": source, "service": service, "interval_s": seconds}
            platform = "GitHub Actions" if source == "actions" else "Docker Compose"
            hits.append(Hit(
                line=line, affected_jobs=[job_name],
                evidence=f"The {platform} service health probe is scheduled every {seconds:g}s.",
                match_text=f"{job_name}#{source}-health-probe-{len(seen)}",
                facts={"title": "Service readiness may wait for a slow health probe",
                       "opt17_health_interval": finding, "realization": "none",
                       "wall_clock_unsized_reason":
                           "a shorter health interval was not benchmarked",
                       "runner_min_unsized_reason":
                           "a shorter health interval was not benchmarked"},
            ))

        services = job.get("services")
        if isinstance(services, dict):
            for name, service in services.items():
                if isinstance(service, dict):
                    add("actions", str(name), _opt17_service_interval(service.get("options")),
                        _line_of_in_job(raw, job_name, f"{name}:"))
        for step in _steps(job):
            if not any(_opt96_condition_allows(step.get("if"), event, default_branch)
                       for event in reachable):
                continue
            if any(isinstance(env, dict) and {"COMPOSE_FILE", "COMPOSE_PROFILES"} & env.keys()
                   for env in (doc.get("env"), job.get("env"), step.get("env"))):
                continue
            cwd = _script_working_directory(job, step, doc)
            for line in _run(step).splitlines():
                if _OPT17_DIRECTORY_CHANGE_RE.search(line):
                    break  # Later lines run from a directory the scan cannot follow.
                for service, interval in _opt17_compose_intervals(root, cwd, line):
                    add("compose", service, interval, _line_of_in_job(raw, job_name, line.strip()))
    return hits


def _detect_opt17(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        job_has_services = isinstance(job.get("services"), dict) and job.get("services")
        steps = _steps(job)
        run_blobs = " ".join(
            s.get("run") for s in steps if isinstance(s.get("run"), str)
        )
        if not (job_has_services or _DOCKER_CONTEXT_RE.search(run_blobs)):
            continue  # no docker context → sleep is for something else
        for step in steps:
            run = step.get("run")
            if not isinstance(run, str):
                continue
            for ln in run.splitlines():
                m = _SLEEP_RE.match(ln)
                if m and int(m.group(1)) >= 5:
                    secs = int(m.group(1))
                    hits.append(Hit(
                        line=_line_of_in_job(raw, job_name, ln.strip()),
                        affected_jobs=[job_name],
                        evidence=f"job `{job_name}` step runs `sleep {secs}` (sleep-based readiness wait for the job's docker service)",
                        match_text=f"{job_name}#sleep{secs}",
                    ))
    return hits



def _on_includes(on: Any, triggers: tuple[str, ...]) -> bool:
    if isinstance(on, str):
        return on in triggers
    if isinstance(on, list):
        return any(t in triggers for t in on)
    if isinstance(on, dict):
        return any(t in on for t in triggers)
    return False


def _on_has_paths_filter(on: Any) -> bool:
    if not isinstance(on, dict):
        return False
    present = [k for k in ("pull_request", "push") if k in on]
    if not present:
        return False
    for key in present:
        cfg = on.get(key)
        if not (isinstance(cfg, dict) and ("paths" in cfg or "paths-ignore" in cfg)):
            return False  # this trigger runs unfiltered
    return True


def _pr_trigger_has_paths(on: Any) -> bool:
    if not isinstance(on, dict):
        return False
    cfg = on.get("pull_request")
    return isinstance(cfg, dict) and ("paths" in cfg or "paths-ignore" in cfg)


_PR_LIFECYCLE_TYPES = frozenset({"opened", "synchronize", "reopened"})
_PR_LABEL_IF_RE = re.compile(r"github\.event\.(label\b|pull_request\.labels)", re.IGNORECASE)
_PR_ACTION_IF_RE = re.compile(
    r"github\.event\.action\s*==\s*['\"]?([a-z_]+)"
    r"|['\"]([a-z_]+)['\"]\s*==\s*github\.event\.action", re.IGNORECASE)


def _pr_trigger_runs_every_pr(on: Any) -> bool:
    if not _on_includes(on, ("pull_request",)):
        return False
    if isinstance(on, dict):
        cfg = on.get("pull_request")
        if isinstance(cfg, dict):
            types = cfg.get("types")
            if types is not None:
                tset = {types} if isinstance(types, str) else set(types or [])
                if not (tset & _PR_LIFECYCLE_TYPES):
                    return False
    return True


def _job_runs_on_every_pr(on: Any, job: dict) -> bool:
    if not _pr_trigger_runs_every_pr(on):
        return False
    jif = job.get("if")
    if isinstance(jif, str):
        if _PR_LABEL_IF_RE.search(jif):
            return False                         # gated to a specific label
        m = _PR_ACTION_IF_RE.search(jif)
        if m:
            act = (m.group(1) or m.group(2) or "").lower()
            if act and act not in _PR_LIFECYCLE_TYPES:
                return False                     # gated to a SPECIFIC non-lifecycle activity
    return True


def _on_schedules(on: Any) -> list[dict]:
    if not isinstance(on, dict):
        return []
    sched = on.get("schedule")
    return sched if isinstance(sched, list) else []



def _steps(job: dict) -> list[dict]:
    return job_leaf_steps(job)


def _steps_with_if(job: dict) -> list[tuple[dict, str | None]]:
    return [(leaf.step, effective_if(leaf)) for leaf in job_walk(job).leaves]


def _uses(step: dict) -> str:
    return str(step.get("uses") or "")


_OPT102_ROOT: Path | None = None
_OPT102_COMPILE_RE = re.compile(
    r"(?:^|&&|\|\||[;|]|\bthen\b|\bdo\b)\s*"
    r"(?:--mount=[^\s;&|]+\s+)*"
    + SHELL_PREFIX_SRC +  # `KEY=value` / env / sudo / time prefixes, see shell_prefix.py
    r"(?:go\s+(?:build|install)|xx-go\b|cargo\s+(?:build|install)|"
    r"cargo\s+chef\s+cook|xx-cargo\b|(?:npm|pnpm|yarn)\s+(?:run\s+)?build|"
    r"cmake\s+(?:--build|-G)|ninja(?:\s|$)|meson\s+compile|node-gyp\b|"
    r"pip\s+wheel\b|(?:\./)?mvnw?\b[^\n;&|]*\b(?:compile|package|install)\b|"
    r"dotnet\s+(?:build|publish)|"
    r"gradle\w*\s+.*\bbuild|make(?:\s|$))",
    re.IGNORECASE | re.MULTILINE,
)
_OPT102_BUILDPLATFORM_RE = re.compile(
    r"--platform=\$(?:\{BUILDPLATFORM\}|BUILDPLATFORM\b)", re.IGNORECASE)


def _opt102_workflow_rel(root: Path, raw: str) -> str | None:
    for path in sorted((root / ".github/workflows").glob("*.y*ml")):
        try:
            if not _inside_scan_root(path):
                continue
            if path.read_text(encoding="utf-8", errors="replace") == raw:
                return path.relative_to(root).as_posix()
        except OSError:
            continue
    return None


def _opt102_caller_inputs(root: Path, callee: str | None) -> dict[str, str]:
    if not callee:
        return {}
    values: dict[str, set[str]] = {}
    for path in sorted((root / ".github/workflows").glob("*.y*ml")):
        try:
            if not _inside_scan_root(path):
                continue
            caller = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        for spec in _jobs_from_doc(caller).values():
            if not isinstance(spec, dict):
                continue
            uses = str(spec.get("uses") or "").removeprefix("./")
            if uses != callee:
                continue
            for key, value in (spec.get("with") or {}).items():
                if isinstance(value, (str, int, float)) and "${{" not in str(value):
                    values.setdefault(str(key), set()).add(str(value))
    return {key: next(iter(found)) for key, found in values.items() if len(found) == 1}


def _opt102_matrix_legs(job: dict) -> list[dict[str, str]]:
    matrix = ((job.get("strategy") or {}).get("matrix")
              if isinstance(job.get("strategy"), dict) else None)
    if not isinstance(matrix, dict):
        return [{}]
    if any(isinstance(value, list) and not value for key, value in matrix.items()
           if key not in {"include", "exclude"}):
        return []
    axes = [(str(key), [str(v) for v in value]) for key, value in matrix.items()
            if key not in {"include", "exclude"} and isinstance(value, list) and value]
    combinations = 1
    for _key, values in axes:
        combinations *= len(values)
        if combinations > 256:
            return []
    legs = [{}] if axes else []
    for key, values in axes:
        legs = [{**leg, key: value} for leg in legs for value in values]
    exclude = matrix.get("exclude")
    if isinstance(exclude, list):
        omitted = [{str(k): str(v) for k, v in row.items()}
                   for row in exclude if isinstance(row, dict)]
        legs = [leg for leg in legs
                if not any(all(leg.get(key) == value for key, value in row.items())
                           for row in omitted)]
    include = matrix.get("include")
    if isinstance(include, list):
        if len(include) > 256:
            return []
        if not axes:
            return [{str(k): str(v) for k, v in row.items()}
                    for row in include if isinstance(row, dict)]
        axis_keys = {key for key, _values in axes}
        for row in include:
            if not isinstance(row, dict):
                continue
            values = {str(k): str(v) for k, v in row.items()}
            matched = [leg for leg in legs
                       if all(key not in axis_keys or leg.get(key) == value
                              for key, value in values.items())]
            if matched:
                for leg in matched:
                    leg.update(values)
            else:
                legs.append(values)
    return legs or ([{}] if not axes and not isinstance(include, list) else [])


def _opt102_resolve(value: Any, *, env: dict[str, str], matrix: dict[str, str],
                    inputs: dict[str, str], outputs: dict[str, str]) -> str | None:
    text = str(value or "")
    lookups = {**{f"matrix.{k}": v for k, v in matrix.items()},
               **{f"inputs.{k}": v for k, v in inputs.items()},
               **{f"env.{k}": v for k, v in env.items()}, **outputs}
    def expr(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        return lookups.get(key, match.group(0))
    text = re.sub(r"\$\{\{\s*([^}]+?)\s*\}\}", expr, text)
    text = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
                  lambda m: env.get(m.group(1), m.group(0)), text)
    text = re.sub(r"\$([A-Za-z_][A-Za-z0-9_]*)",
                  lambda m: env.get(m.group(1), m.group(0)), text)
    return None if "${{" in text or re.search(r"\$[{A-Za-z_]", text) else text.strip()


def _opt102_x64_runner(value: Any, matrix: dict[str, str]) -> tuple[bool, str]:
    raw = str(value or "")
    conditional = re.fullmatch(
        r"\s*\$\{\{\s*matrix\.([\w-]+)\s*&&\s*['\"]([^'\"]+)['\"]\s*"
        r"\|\|\s*['\"]([^'\"]+)['\"]\s*\}\}\s*", raw)
    if conditional:
        condition = matrix.get(conditional.group(1))
        if condition is None:
            return False, ""
        truthy = str(condition).strip().lower() not in {"", "0", "false", "null"}
        resolved = conditional.group(2) if truthy else conditional.group(3)
        low = resolved.lower()
        hosted = low in {"ubuntu-latest", "ubuntu-24.04", "ubuntu-22.04", "ubuntu-20.04"}
        note = " (hosted x64 fallback of the runs-on expression)" if not truthy else ""
        return hosted and "arm" not in low, note
    resolved = _opt102_resolve(raw, env={}, matrix=matrix, inputs={}, outputs={})
    if not resolved:
        return False, ""
    low = resolved.lower()
    hosted = low in {"ubuntu-latest", "ubuntu-24.04", "ubuntu-22.04", "ubuntu-20.04"}
    return hosted and "arm" not in low, ""


_OPT102_DOCKERFILE_INSTRUCTIONS = {
    "ADD", "ARG", "CMD", "COPY", "ENTRYPOINT", "ENV", "EXPOSE", "FROM",
    "HEALTHCHECK", "LABEL", "MAINTAINER", "ONBUILD", "RUN", "SHELL",
    "STOPSIGNAL", "USER", "VOLUME", "WORKDIR",
}


def _opt102_dockerfile_instructions(stage: str) -> list[tuple[str, str]]:
    lines = stage.splitlines()[1:]
    out: list[tuple[str, str]] = []
    index = 0
    while index < len(lines):
        match = re.match(r"^\s*([A-Za-z]+)\s+(.*)$", lines[index])
        if not match or match.group(1).upper() not in _OPT102_DOCKERFILE_INSTRUCTIONS:
            index += 1
            continue
        keyword, body = match.group(1).upper(), match.group(2)
        parts = [body]
        delimiters = (re.findall(r"<<-?\s*['\"]?([A-Za-z_][\w.-]*)", body)
                      if keyword == "RUN" else [])
        index += 1
        if delimiters:
            pending = list(delimiters)
            while index < len(lines):
                line = lines[index]
                parts.append(line)
                index += 1
                if pending and line.strip() == pending[0]:
                    pending.pop(0)
                    if not pending:
                        break
        else:
            while parts[-1].rstrip().endswith("\\") and index < len(lines):
                parts.append(lines[index])
                index += 1
        out.append((keyword, "\n".join(parts)))
    return out


def _opt102_step_build_config(
        step: dict, job: dict, workflow: dict | None = None,
) -> tuple[dict[str, Any], str] | None:
    if re.match(r"^docker/build-push-action@", _uses(step)):
        with_ = step.get("with") or {}
        config = ({str(key): value for key, value in with_.items()
                   if str(key) in {"context", "file", "platforms", "target"}}
                  if isinstance(with_, dict) else {})
        return config, "docker/build-push-action@"
    run = str(step.get("run") or "")
    raw_build = re.search(r"\bdocker\s+(?:buildx\s+)?build\b", run)
    if not raw_build:
        return None
    config = _opt102_raw_build_config(run, raw_build)
    workflow_defaults = ((workflow or {}).get("defaults") or {})
    workflow_run_defaults = (
        workflow_defaults.get("run") or {}
        if isinstance(workflow_defaults, dict) else {})
    defaults = job.get("defaults") or {}
    run_defaults = defaults.get("run") or {} if isinstance(defaults, dict) else {}
    config["working_directory"] = (
        step.get("working-directory")
        or (run_defaults.get("working-directory")
            if isinstance(run_defaults, dict) else None)
        or (workflow_run_defaults.get("working-directory")
            if isinstance(workflow_run_defaults, dict) else None)
        or ".")
    return config, "docker build"


def _opt102_resolved_dockerfile(
        root: Path, config: dict[str, Any], *, env: dict[str, str],
        matrix: dict[str, str], inputs: dict[str, str], outputs: dict[str, str],
) -> tuple[Path, Path] | None:
    resolved = {
        key: _opt102_resolve(config.get(key, default), env=env, matrix=matrix,
                             inputs=inputs, outputs=outputs)
        for key, default in (("context", "."), ("file", "Dockerfile"),
                             ("working_directory", "."))
    }
    if any(value is None or not value for value in resolved.values()):
        return None
    context = str(resolved["context"])
    dockerfile = str(resolved["file"])
    working_directory = str(resolved["working_directory"])
    if ("://" in context or any(Path(value).is_absolute()
                                  for value in (context, dockerfile,
                                                working_directory))):
        return None
    base = (root / working_directory).resolve()
    context_path = (base / context).resolve()
    candidate = (base / dockerfile if "file" in config
                 else context_path / dockerfile).resolve()
    try:
        candidate.relative_to(root)
        context_path.relative_to(root)
    except ValueError:
        return None
    return candidate, context_path


def _opt102_copy_sources(candidate: Path, context: Path, root: Path) -> list[str] | None:
    try:
        text = candidate.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    sources: list[str] = []
    for keyword, body in _opt102_dockerfile_instructions("\n" + text):
        if keyword not in {"COPY", "ADD"}:
            continue
        joined = re.sub(r"\\\s*\n\s*", " ", body).strip()
        if re.search(r"(?:^|\s)--from(?:=|\s)", joined):
            continue
        operands = re.sub(r"^(?:--[^\s]+\s+)+", "", joined)
        try:
            if operands.startswith("["):
                values = json.loads(operands)
                raw_sources = (values[:-1] if isinstance(values, list)
                               and len(values) >= 2
                               and all(isinstance(value, str) for value in values)
                               else [])
            else:
                tokens = shlex.split(operands)
                values = [token for token in tokens if not token.startswith("--")]
                raw_sources = values[:-1]
        except (ValueError, json.JSONDecodeError):
            return None
        if not raw_sources:
            return None
        for raw_source in raw_sources:
            source = str(raw_source).lstrip("/")
            if (not source or "://" in source or "$" in source
                    or any(char in source for char in "*?[")):
                return None
            resolved = (context / source).resolve()
            try:
                relative = resolved.relative_to(root)
            except ValueError:
                return None
            sources.append(relative.as_posix() or ".")
    return sources


def _opt102_path_covers(source: str, declared: str) -> bool:
    source_parts = tuple(
        part.casefold() for part in Path(source).parts if part != ".")
    declared_parts = tuple(
        part.casefold() for part in Path(declared.strip("/")).parts)
    return not source_parts or declared_parts[:len(source_parts)] == source_parts


def _opt102_source_has_lfs_hint(root: Path, source: str,
                                hint: str) -> bool | None:
    path = root / source
    if path.is_file():
        return path.name.casefold().endswith(hint.casefold())
    if not path.is_dir():
        return False
    for index, candidate in enumerate(path.rglob("*")):
        if index >= 5_000:
            return None
        if (candidate.is_file()
                and candidate.name.casefold().endswith(hint.casefold())):
            return True
    return False


def _opt102_job_image_payload(doc: dict, raw: str, job: dict) -> list[str] | None:
    if _OPT102_ROOT is None:
        return []
    root = _OPT102_ROOT.resolve()
    rel = _opt102_workflow_rel(root, raw)
    caller_inputs = _opt102_caller_inputs(root, rel)
    raw_workflow_env = doc.get("env") or {}
    workflow_env = ({str(k): str(v) for k, v in raw_workflow_env.items()}
                    if isinstance(raw_workflow_env, dict) else {})
    raw_job_env = job.get("env") or {}
    env = {**workflow_env, **({str(k): str(v) for k, v in raw_job_env.items()}
                             if isinstance(raw_job_env, dict) else {})}
    payload: set[str] = set()
    if not any(_opt102_step_build_config(step, job, doc) is not None
               for step in _steps(job)):
        return []
    for matrix in _opt102_matrix_legs(job):
        outputs: dict[str, str] = {}
        for step in _steps(job):
            run = str(step.get("run") or "")
            if (len(re.findall(r"\bdocker\s+(?:buildx\s+)?build\b", run,
                               re.IGNORECASE)) > 1
                    or re.search(r"--build-context(?:=|\s)", run)
                    or (isinstance(step.get("with"), dict)
                        and "build-contexts" in step["with"])):
                return None
            raw_step_env = step.get("env") or {}
            step_env = {**env, **({str(k): str(v) for k, v in raw_step_env.items()}
                                 if isinstance(raw_step_env, dict) else {})}
            resolved_env = {
                key: (_opt102_resolve(value, env=step_env, matrix=matrix,
                                      inputs=caller_inputs, outputs=outputs) or value)
                for key, value in step_env.items()
            }
            build = _opt102_step_build_config(step, job, doc)
            if build is not None:
                config, marker = build
                if marker == "docker/build-push-action@" and "context" not in config:
                    continue
                paths = _opt102_resolved_dockerfile(
                    root, config, env=resolved_env, matrix=matrix,
                    inputs=caller_inputs, outputs=outputs)
                if paths is None:
                    return None
                candidate, context = paths
                sources = _opt102_copy_sources(candidate, context, root)
                if sources is None:
                    return None
                for declared in _SUBMODULE_PATHS:
                    if any(_opt102_path_covers(source, declared) for source in sources):
                        payload.add(declared)
                for hint in _LFS_PATH_HINTS:
                    if any(source == "." for source in sources):
                        payload.add(hint)
                        continue
                    if not hint.startswith("."):
                        if any(_opt102_path_covers(source, hint) for source in sources):
                            payload.add(hint)
                        continue
                    for source in sources:
                        matched = _opt102_source_has_lfs_hint(root, source, hint)
                        if matched is None:
                            return None
                        if matched:
                            payload.add(hint)
                            break
            step_id = str(step.get("id") or "")
            if step_id:
                run = str(step.get("run") or "")
                for key, value in re.findall(
                        r"echo\s+['\"]?([A-Za-z_][\w-]*)=([^'\"\s]+).*GITHUB_OUTPUT",
                        run):
                    resolved_value = _opt102_resolve(
                        value, env=resolved_env, matrix=matrix,
                        inputs=caller_inputs, outputs=outputs)
                    if resolved_value is not None:
                        outputs[f"steps.{step_id}.outputs.{key}"] = resolved_value
    return sorted(payload)


def _opt102_source_flag(text: str) -> bool | None:
    values = re.findall(
        r"(?i)(?:SKIP\w*PREBUILT\w*|npm_config_build_from_source)"
        r"\s*(?:=|\s)\s*['\"]?([^\s'\"]+)", text)
    if not values:
        return None
    return values[-1].lower() in {"1", "true", "yes", "on"}


def _opt102_risky_stage(candidate: Path, target: str) -> tuple[str, str] | None:
    try:
        docker_text = candidate.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    raw_stages = [stage for stage in re.split(r"(?im)(?=^\s*FROM\s+)", docker_text)
                  if re.match(r"(?i)^\s*FROM\s+", stage)]
    stages: list[tuple[str, str, set[str]]] = []
    aliases: dict[str, int] = {}
    on_build_platform: list[bool] = []
    for stage in raw_stages:
        clean = "\n".join(line for line in stage.splitlines()
                          if not line.lstrip().startswith("#"))
        header = clean.splitlines()[0].strip()
        match = re.match(r"(?i)^FROM(?:\s+--\S+)*\s+(\S+)(?:\s+AS\s+(\S+))?", header)
        if not match:
            continue
        refs = {match.group(1)} | set(re.findall(
            r"(?im)^\s*COPY\b[^\n]*?--from=([^\s]+)", clean))
        base = aliases.get(match.group(1).lower())
        on_build_platform.append(bool(_OPT102_BUILDPLATFORM_RE.search(header)
                                      or (base is not None and on_build_platform[base])))
        stages.append((header, clean, refs))
        if match.group(2):
            aliases[match.group(2).lower()] = len(stages) - 1
    if not stages:
        return None
    selected = aliases.get(target.lower()) if target else len(stages) - 1
    if selected is None:
        return None
    reachable, pending = set(), [selected]
    while pending:
        index = pending.pop()
        if index in reachable or index >= len(stages):
            continue
        reachable.add(index)
        for ref in stages[index][2]:
            ref_index = (int(ref) if ref.isdigit() and int(ref) < len(stages)
                         else aliases.get(ref.lower()))
            if ref_index is not None:
                pending.append(ref_index)
    for index in sorted(reachable):
        header, clean, _refs = stages[index]
        source_install = False
        risky = False
        for keyword, body in _opt102_dockerfile_instructions(clean):
            if keyword in {"ARG", "ENV"}:
                flag = _opt102_source_flag(body)
                if flag is not None:
                    source_install = flag
            elif keyword == "RUN":
                inline_source = _opt102_source_flag(body) is True
                if (_OPT102_COMPILE_RE.search(body)
                        or ((source_install or inline_source) and re.search(
                            r"\bnpm\s+(?:ci|install)\b", body, re.I))):
                    risky = True
                    break
        if risky and not on_build_platform[index]:
            return header, clean
    return None


def _opt102_raw_build_config(run: str, match: re.Match[str]) -> dict[str, Any]:
    command = run[match.start():]
    command = re.split(r"&&|;|(?<!\\)\n", command, maxsplit=1)[0]
    expressions: list[str] = []

    def protect(found: re.Match[str]) -> str:
        expressions.append(found.group(0))
        return f"__OPT102_EXPR_{len(expressions) - 1}__"
    protected = re.sub(r"\$\{\{.*?\}\}", protect, command)
    try:
        tokens = shlex.split(protected)
    except ValueError:
        return {}
    tokens = [re.sub(
        r"__OPT102_EXPR_(\d+)__", lambda found: expressions[int(found.group(1))], token)
        for token in tokens]
    try:
        build_at = tokens.index("build", 1)
    except ValueError:
        return {}
    args = tokens[build_at + 1:]
    config: dict[str, Any] = {"platforms": "", "context": "."}
    value_options = {
        "--add-host", "--annotation", "--attest", "--build-arg", "--builder",
        "--cache-from", "--cache-to", "--file", "-f", "--iidfile", "--label",
        "--metadata-file", "--network", "--output", "-o", "--platform",
        "--progress", "--secret", "--ssh", "--tag", "-t", "--target", "--ulimit",
    }
    positional: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token.startswith("--platform="):
            config["platforms"] = token.split("=", 1)[1]
        elif token.startswith("--file="):
            config["file"] = token.split("=", 1)[1]
        elif token in value_options and index + 1 < len(args):
            if token == "--platform":
                config["platforms"] = args[index + 1]
            elif token in {"--file", "-f"}:
                config["file"] = args[index + 1]
            elif token == "--target":
                config["target"] = args[index + 1]
            index += 1
        elif not token.startswith("-"):
            positional.append(token)
        index += 1
    if positional:
        config["context"] = positional[-1]
    return config


def _detect_opt102(doc: dict, raw: str) -> list[Hit]:
    if _OPT102_ROOT is None:
        return []
    root = _OPT102_ROOT.resolve()
    jobs = doc.get("jobs") or {}
    if not isinstance(jobs, dict):
        return []
    rel = _opt102_workflow_rel(root, raw)
    caller_inputs = _opt102_caller_inputs(root, rel)
    raw_workflow_env = doc.get("env") or {}
    workflow_env = ({str(k): str(v) for k, v in raw_workflow_env.items()}
                    if isinstance(raw_workflow_env, dict) else {})
    hits: list[Hit] = []
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        for matrix in _opt102_matrix_legs(job):
            x64, runner_note = _opt102_x64_runner(job.get("runs-on"), matrix)
            if not x64:
                continue
            raw_job_env = job.get("env") or {}
            env = {**workflow_env, **({str(k): str(v) for k, v in raw_job_env.items()}
                                     if isinstance(raw_job_env, dict) else {})}
            outputs: dict[str, str] = {}
            for step in _steps(job):
                raw_step_env = step.get("env") or {}
                step_env = {**env, **({str(k): str(v) for k, v in raw_step_env.items()}
                                     if isinstance(raw_step_env, dict) else {})}
                resolved_env = {k: (_opt102_resolve(v, env=step_env, matrix=matrix,
                                                   inputs=caller_inputs, outputs=outputs) or v)
                                for k, v in step_env.items()}
                run = str(step.get("run") or "")
                build = _opt102_step_build_config(step, job, doc)
                if build is not None:
                    config, marker = build
                    resolved = {}
                    for key, value in config.items():
                        if isinstance(value, list):
                            parts = [_opt102_resolve(item, env=resolved_env, matrix=matrix,
                                                     inputs=caller_inputs, outputs=outputs)
                                     for item in value]
                            resolved[key] = (None if any(item is None for item in parts)
                                             else ",".join(str(item) for item in parts))
                        else:
                            resolved[key] = _opt102_resolve(
                                value, env=resolved_env, matrix=matrix,
                                inputs=caller_inputs, outputs=outputs)
                    if any(value is None for value in resolved.values()):
                        config = None
                    else:
                        platforms = [p.strip().lower() for p in re.split(
                            r"[,\n]", str(resolved.get("platforms") or "")) if p.strip()]
                        foreign = [p for p in platforms
                                   if p.startswith("linux/") and p != "linux/amd64"]
                        if foreign:
                            target = str(resolved.get("target") or "")
                            paths = _opt102_resolved_dockerfile(
                                root, resolved, env={}, matrix={}, inputs={}, outputs={})
                            if paths is not None:
                                candidate, _context = paths
                                risky = _opt102_risky_stage(candidate, target)
                                if risky is not None:
                                    dockerfile_rel = candidate.relative_to(root).as_posix()
                                    line = _line_of_in_job(raw, str(job_name), marker)
                                    hits.append(Hit(
                                        line=line, affected_jobs=[str(job_name)],
                                        evidence=(f"job `{job_name}` builds {', '.join(foreign)} "
                                                  f"from `{dockerfile_rel}`; "
                                                  f"compile stage `{risky[0]}` has no "
                                                  f"build-platform signal{runner_note}"),
                                        match_text=dockerfile_rel,
                                        snippet=_raw_line(raw, line)))
                step_id = str(step.get("id") or "")
                if step_id:
                    for key, value in re.findall(
                            r"echo\s+['\"]?([A-Za-z_][\w-]*)=([^'\"\s]+).*GITHUB_OUTPUT", run):
                        resolved_value = _opt102_resolve(
                            value, env=resolved_env, matrix=matrix,
                            inputs=caller_inputs, outputs=outputs)
                        if resolved_value is not None:
                            outputs[f"steps.{step_id}.outputs.{key}"] = resolved_value
    return hits



_OPT114_TRUE = frozenset({"1", "true", "yes", "on"})
_OPT114_FALSE = frozenset({"0", "false", "no", "off"})
_OPT114_LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json")
_OPT114_NPM_COMMAND_RE = re.compile(
    r"^(?:--mount=\S+\s+)*(?P<prefix>(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)"
    r"npm\s+(?P<verb>ci|install|i|prune)\b(?P<args>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_OPT114_CONFIG_SET_RE = re.compile(
    r"^npm\s+(?:config\s+)?set\s+audit(?:\s*=\s*|\s+)(?P<value>\S+)", re.I)
_OPT114_DIR_CHANGE_RE = re.compile(
    r"(?:^|[;&|(\n]|\bthen\b|\bdo\b|\belse\b)\s*(?:cd|pushd)\b", re.I)


def _opt114_audit_value(value: Any) -> str:
    text = str(value).strip().strip("'\"").lower()
    if text in _OPT114_TRUE:
        return "on"
    if text in _OPT114_FALSE:
        return "off"
    return "unknown"


def _opt114_shell_code(text: str) -> str:
    text = re.sub(r"\\[ \t]*\n[ \t]*", " ", text)
    lines = text.split("\n")
    kept: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        kept.append(line)
        index += 1
        for delimiter in re.findall(r"<<-?\s*['\"]?([A-Za-z_][\w.-]*)", line):
            while index < len(lines) and lines[index].strip() != delimiter:
                index += 1
            index += 1
    code = "\n".join(kept)
    code = re.sub(r"'[^'\n]*'", "''", code)
    return re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', code)


def _opt114_npm_commands(text: str) -> list[tuple[str, str, str]]:
    commands: list[tuple[str, str, str]] = []
    for raw_segment in re.split(r"&&|\|\||;|\n|\|", _opt114_shell_code(text)):
        segment = raw_segment.strip()
        match = _OPT114_NPM_COMMAND_RE.match(segment)
        if not match:
            continue
        args = match.group("args")
        if re.search(r"(?:^|\s)(?:-g|--global)(?:\s|=|$)", args):
            continue
        verb = match.group("verb").lower()
        verb = "install" if verb == "i" else verb
        audit = ""
        for name, value in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=(\S*)",
                                      match.group("prefix")):
            if name.lower() == "npm_config_audit":
                audit = _opt114_audit_value(value)
        flag = re.search(r"(?:^|\s)--(no-)?audit(?:=(\S+))?(?=\s|$)", args, re.I)
        if flag:
            if flag.group(1):
                audit = "off"
            elif flag.group(2) is not None:
                audit = _opt114_audit_value(flag.group(2))
            else:
                audit = "on"
        commands.append((verb, segment, audit))
    return commands


def _opt114_env_audit(env: Any) -> str:
    if not isinstance(env, dict):
        return "" if env in (None, "") else "unknown"
    for key, value in env.items():
        if str(key).lower() == "npm_config_audit":
            return _opt114_audit_value(value)
    return ""


def _opt114_npmrc_audit(text: str) -> str:
    state = ""
    for match in re.finditer(r"(?im)^\s*audit\s*=\s*([^\s#;]*)", text):
        state = _opt114_audit_value(match.group(1))
    return state


def _opt114_host_npmrc_blocks(root: Path, directory: Path) -> bool:
    try:
        relative = directory.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return True
    for index in range(len(relative.parts) + 1):
        candidate = root / Path(*relative.parts[:index]) / ".npmrc"
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if _opt114_npmrc_audit(text) not in ("", "on"):
            return True
    return False


def _opt114_host_lockfiles(root: Path, directory: Path) -> list[str]:
    found: list[str] = []
    for name in _OPT114_LOCKFILES:
        path = directory / name
        if path.is_file():
            try:
                found.append(path.resolve().relative_to(root.resolve()).as_posix())
            except (OSError, ValueError):
                continue
    return found


def _opt114_host_audits(doc: dict, job: dict, root: Path
                        ) -> list[tuple[str | None, list[str]]]:
    audits: list[tuple[str | None, list[str]]] = []
    for step, condition in _steps_with_if(job):
        if _opt102_step_build_config(step, job, doc) is not None:
            continue
        run = _run(step)
        if not run:
            continue
        step_env = _opt114_env_audit(step.get("env"))
        if step_env not in ("", "on"):
            continue
        workdir = _script_working_directory(job, step, doc)
        if "${{" in workdir or Path(workdir).is_absolute():
            continue
        code = _opt114_shell_code(run)
        if _OPT114_DIR_CHANGE_RE.search(code):
            continue
        directory = (root / workdir).resolve()
        try:
            directory.relative_to(root)
        except ValueError:
            continue
        if _opt114_host_npmrc_blocks(root, directory):
            continue
        lockfiles = _opt114_host_lockfiles(root, directory)
        if not lockfiles:
            continue
        for verb, command, audit in _opt114_npm_commands(run):
            if verb != "ci" or audit not in ("", "on"):
                continue
            if re.search(r"(?:^|\s)(?:--prefix|-C|--workspaces?|-w|--ws)(?:\s|=|$)",
                         command):
                continue
            audits.append((condition, lockfiles))
            break
    return audits


def _opt114_job_blocks(doc: dict, job: dict) -> bool:
    if job_walk(job).malformed_groups:
        return True
    for env in (doc.get("env"), job.get("env")):
        if _opt114_env_audit(env) not in ("", "on"):
            return True
    for step in _steps(job):
        code = _opt114_shell_code(_run(step))
        for segment in re.split(r"&&|\|\||;|\n|\|", code):
            if _OPT114_CONFIG_SET_RE.match(segment.strip()):
                return True
        if re.search(r"(?i)npm_config_audit", _run(step)) and "GITHUB_ENV" in _run(step):
            return True
    return False


def _opt114_copy_sources(body: str, context: Path, root: Path
                         ) -> tuple[list[str], list[Path]] | None:
    joined = re.sub(r"\\\s*\n\s*", " ", body).strip()
    operands = re.sub(r"^(?:--\S+\s+)+", "", joined)
    try:
        if operands.startswith("["):
            values = json.loads(operands)
            if not (isinstance(values, list) and len(values) >= 2
                    and all(isinstance(value, str) for value in values)):
                return None
        else:
            values = [token for token in shlex.split(operands)
                      if not token.startswith("--")]
    except (ValueError, json.JSONDecodeError):
        return None
    if len(values) < 2:
        return None
    destination = values[-1]
    sources: list[str] = []
    npmrcs: list[Path] = []
    for raw_source in values[:-1]:
        source = str(raw_source).lstrip("/") or "."
        if "://" in source or "$" in source:
            return None
        if any(char in source for char in "*?["):
            try:
                matches = sorted(context.glob(source))
            except (OSError, ValueError, NotImplementedError):
                return None
        else:
            matches = [context / source]
        for match in matches:
            resolved = match.resolve()
            try:
                relative = resolved.relative_to(root)
            except ValueError:
                return None
            sources.append(relative.as_posix() or ".")
            if resolved.is_dir():
                if (resolved / ".npmrc").exists():
                    npmrcs.append(resolved / ".npmrc")
            elif resolved.name == ".npmrc" or destination.rstrip("/").endswith(".npmrc"):
                npmrcs.append(resolved)
    return sources, npmrcs


def _opt114_image_npm_commands(text: str, context: Path, root: Path,
                               target: str = "") -> list[tuple[str, str, list[str]]] | None:
    raw_stages = [stage for stage in re.split(r"(?im)(?=^\s*FROM\s+)", text)
                  if re.match(r"(?i)^\s*FROM\s+", stage)]
    stages: list[tuple[str, int | None, set[str]]] = []
    aliases: dict[str, int] = {}
    for stage in raw_stages:
        clean = "\n".join(line for line in stage.splitlines()
                          if not line.lstrip().startswith("#"))
        header = clean.splitlines()[0].strip()
        match = re.match(r"(?i)^FROM(?:\s+--\S+)*\s+(\S+)(?:\s+AS\s+(\S+))?", header)
        if not match:
            return None
        base_ref = match.group(1).lower()
        base = (aliases.get(base_ref) if base_ref in aliases
                else (int(base_ref) if base_ref.isdigit()
                      and int(base_ref) < len(stages) else None))
        refs = set(re.findall(r"(?im)^\s*(?:COPY|RUN)\b[^\n]*?--from=([^\s,]+)", clean))
        stages.append((clean, base, {ref.lower() for ref in refs}))
        if match.group(2):
            aliases[match.group(2).lower()] = len(stages) - 1
    if not stages:
        return None
    if target:
        if "${{" in target or "$" in target:
            return None
        selected = aliases.get(target.lower())
        if selected is None:
            return None
    else:
        selected = len(stages) - 1
    reachable: set[int] = set()
    pending = [selected]
    while pending:
        index = pending.pop()
        if index in reachable:
            continue
        reachable.add(index)
        _clean, base, refs = stages[index]
        if base is not None:
            pending.append(base)
        for ref in refs:
            ref_index = (int(ref) if ref.isdigit() and int(ref) < len(stages)
                         else aliases.get(ref))
            if ref_index is not None:
                pending.append(ref_index)

    end_state: dict[int, tuple[str, list[str]]] = {}
    found: list[tuple[str, str, list[str]]] = []
    for index, (clean, base, _refs) in enumerate(stages):
        audit, copied = (end_state[base] if base is not None and base in end_state
                         else ("on", []))
        copied = list(copied)
        for keyword, body in _opt102_dockerfile_instructions(clean):
            if keyword in {"ENV", "ARG"}:
                for name, value in re.findall(
                        r"(?i)\b(npm_config_audit)(?:(?:=|\s+)(\S+))?", body):
                    if keyword == "ARG" and not value:
                        audit = "unknown"
                    else:
                        audit = _opt114_audit_value(value or "")
            elif keyword in {"COPY", "ADD"}:
                if re.search(r"(?:^|\s)--from(?:=|\s)", body):
                    if "npmrc" in body.lower():
                        audit = "unknown"
                    continue
                parsed = _opt114_copy_sources(body, context, root)
                if parsed is None:
                    audit = "unknown"
                    continue
                sources, npmrcs = parsed
                copied.extend(sources)
                for npmrc in npmrcs:
                    try:
                        state = _opt114_npmrc_audit(
                            npmrc.read_text(encoding="utf-8", errors="replace"))
                    except OSError:
                        state = "unknown"
                    if state:
                        audit = state
            elif keyword == "RUN":
                if re.search(r"--mount=[^\s]*type=secret[^\s]*npmrc", body, re.I):
                    audit = "unknown"
                code = _opt114_shell_code(body)
                for segment in re.split(r"&&|\|\||;|\n|\|", code):
                    setting = _OPT114_CONFIG_SET_RE.match(segment.strip())
                    if setting:
                        audit = _opt114_audit_value(setting.group("value"))
                        continue
                    for verb, command, own in _opt114_npm_commands(segment):
                        effective = own or audit
                        if effective == "on" and index in reachable:
                            found.append((verb, command, list(copied)))
        end_state[index] = (audit, copied)
    return found


def _detect_opt114(doc: dict, raw: str) -> list[Hit]:
    if _OPT102_ROOT is None:
        return []
    root = _OPT102_ROOT.resolve()
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict) or _opt114_job_blocks(doc, job):
            continue
        host_audits = _opt114_host_audits(doc, job, root)
        if not host_audits:
            continue
        for step, condition in _steps_with_if(job):
            build = _opt102_step_build_config(step, job, doc)
            if build is None:
                continue
            lockfiles = sorted({lock for host_condition, locks in host_audits
                                if host_condition is None
                                or " ".join(str(host_condition).split())
                                == " ".join(str(condition or "").split())
                                for lock in locks})
            if not lockfiles:
                continue
            config, marker = build
            paths = _opt102_resolved_dockerfile(
                root, config, env={}, matrix={}, inputs={}, outputs={})
            if paths is None:
                continue
            candidate, context = paths
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            repeated = _opt114_image_npm_commands(
                text, context, root, str(config.get("target") or ""))
            if not repeated:
                continue
            shared = [lock for lock in lockfiles
                      if any(any(_opt102_path_covers(source, lock) for source in copied)
                             for _verb, _command, copied in repeated)]
            verbs = sorted({verb for verb, _command, copied in repeated
                            if any(_opt102_path_covers(source, lock)
                                   for source in copied for lock in shared)})
            if not shared or not verbs:
                continue
            line = _line_of_in_job(raw, str(job_name), marker)
            rel = candidate.relative_to(root).as_posix()
            hits.append(Hit(
                line=line,
                affected_jobs=[str(job_name)],
                evidence=(
                    f"job `{job_name}` keeps host `npm ci` audit reporting for "
                    f"`{shared[0]}`, but `{rel}` installs from that same lockfile and "
                    f"repeats the default advisory lookup in "
                    f"{', '.join(f'`npm {verb}`' for verb in verbs)}; add "
                    "`--no-audit` to those image-layer install/prune commands only. "
                    "Runner-minute effect: saving — removes repeated advisory wait "
                    "from the same image-build runner; unsized because this static "
                    "scan has no measured Docker-layer duration or 30-day job count."
                ),
                match_text=rel,
                snippet=_raw_line(raw, line),
            ))
            break
    return hits


_OPT89_COMPILE_RE = re.compile(
    r"(?:^|&&|\|\||[;|]|\bthen\b|\bdo\b)\s*"
    + SHELL_PREFIX_SRC +  # `KEY=value` / env / sudo / time prefixes, see shell_prefix.py
    r"(?:"
    r"(?:\./)?configure\b|make(?:\s|$)|cmake(?:\s|$)|ninja(?:\s|$)|"
    r"cargo\s+(?:build|install)\b|go\s+(?:build|install)\b|"
    r"(?:\./)?mvnw?\b[^\n;&|]*\b(?:compile|package|install)\b|"
    r"(?:\./)?gradlew?\b[^\n;&|]*\b(?:build|assemble|compile\w*)\b|"
    r"(?:gcc|g\+\+|clang|clang\+\+|cc|c\+\+)\b)",
    re.IGNORECASE | re.MULTILINE,
)
_OPT89_FOREIGN_ARCH_RE = re.compile(
    r"(?:^|[/_-])(?:aarch64|arm64|arm(?:/v\d+|v\d+)?|riscv64|s390x|ppc64le)(?:$|[/_-])",
    re.IGNORECASE,
)
_OPT89_DOCKER_RUN_PLATFORM_RE = re.compile(
    r"\bdocker\s+run\b[^\n]*?--platform(?:=|\s+)"
    r"\s*(?P<platform>\$\{\{[^}]+\}\}|[^\s;&|]+)",
    re.IGNORECASE,
)
_OPT89_CONTAINER_IMAGE_RE = re.compile(
    r"^(?:arm64v8|arm32v\d+|aarch64|riscv64|s390x|ppc64le)/",
    re.IGNORECASE,
)


def _opt89_compile_signal(command: str) -> str | None:
    for match in _OPT89_COMPILE_RE.finditer(command):
        segment = command[match.start():]
        segment = re.sub(r"^(?:&&|\|\||[;|])\s*", "", segment).strip()
        segment = re.split(r"&&|\|\||[;|]|\n", segment, maxsplit=1)[0]
        low = segment.lower()
        if re.search(r"\b(?:make|ninja)\b", low):
            try:
                tokens = shlex.split(segment)
            except ValueError:
                continue
            tool_at = next((i for i, token in enumerate(tokens)
                            if Path(token).name.lower() in {"make", "gmake", "ninja"}), None)
            if tool_at is not None:
                targets: list[str] = []
                skip_value = False
                for token in tokens[tool_at + 1:]:
                    if skip_value:
                        skip_value = False
                        continue
                    if token in {"-C", "--directory", "-f", "--file", "-j", "--jobs"}:
                        skip_value = True
                    elif not token.startswith("-") and "=" not in token:
                        targets.append(token.lower())
                test_targets = {"test", "tests", "check", "checks", "ctest", "verify"}
                literal_targets = [
                    target for target in targets
                    if not re.search(r"\$(?:\{|[A-Za-z_])|\$\{\{", target)
                ]
                if targets and not literal_targets:
                    continue
                if literal_targets and all(
                        target in test_targets for target in literal_targets):
                    continue
        if (re.search(r"\bcmake\b", low)
                and re.search(r"\bcmake\s+(?:--version|--help|-e)\b", low)):
            continue
        if (re.search(r"\b(?:gcc|g\+\+|clang|clang\+\+|cc|c\+\+)\b", low)
                and re.search(r"\s(?:--version|-v)\s*$", low)):
            continue
        if re.search(r"(?:\./)?configure\s+(?:--help|--version)\s*$", low):
            continue
        return re.sub(
            r"^(?:&&|\|\||[;|])\s*", "", match.group(0)).strip()
    return None


def _opt89_resolve_known_expressions(
        command: str, matrix: dict[str, str]) -> str:
    return re.sub(
        r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}",
        lambda match: matrix.get(match.group(1), match.group(0)),
        command,
    )


def _opt89_resolve_known_env_expressions(
        command: str, env: dict[str, str], matrix: dict[str, str]) -> str:
    command = _opt89_resolve_known_expressions(command, matrix)
    resolved_env = {
        key: _opt89_resolve_known_expressions(str(value), matrix)
        for key, value in env.items()
    }
    command = re.sub(
        r"\$\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}",
        lambda match: resolved_env.get(match.group(1), match.group(0)), command)
    return _opt89_resolve_known_expressions(command, matrix)


def _opt89_resolve_known_shell_env(command: str, env: dict[str, str]) -> str:
    command = re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
        lambda match: env.get(match.group(1), match.group(0)), command)
    return re.sub(
        r"\$([A-Za-z_][A-Za-z0-9_]*)",
        lambda match: env.get(match.group(1), match.group(0)), command)


def _opt89_resolve_host_shell_env(command: str, env: dict[str, str]) -> str:
    pieces: list[str] = []
    index = 0
    quote = ""
    variable_re = re.compile(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'" and index + 1 < len(command):
            pieces.append(command[index:index + 2])
            index += 2
            continue
        if char in {"'", '"'}:
            if not quote:
                quote = char
            elif quote == char:
                quote = ""
            pieces.append(char)
            index += 1
            continue
        if char == "$" and quote != "'":
            match = variable_re.match(command, index)
            if match is not None:
                name = match.group(1) or match.group(2)
                pieces.append(env.get(name, match.group(0)))
                index = match.end()
                continue
        pieces.append(char)
        index += 1
    return "".join(pieces)


def _opt89_mask_host_single_quotes(command: str) -> str:
    pieces: list[str] = []
    quote = ""
    index = 0
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'" and index + 1 < len(command):
            pieces.append(command[index:index + 2])
            index += 2
            continue
        if char in {"'", '"'}:
            if not quote:
                quote = char
            elif quote == char:
                quote = ""
            pieces.append(char)
        elif quote == "'":
            pieces.append("\n" if char == "\n" else " ")
        else:
            pieces.append(char)
        index += 1
    return "".join(pieces)


def _opt89_command_env(
    command: str, env: dict[str, str], *, docker_options: bool = True,
) -> dict[str, str]:
    effective = dict(env)
    assignment_re = re.compile(
        r"(?:^|[;&|]\s*|\bexport\s+)"
        r"([A-Za-z_][A-Za-z0-9_]*)=([^\s;&|]+)\s*"
        r"(?=;|&&|\|\||\n|$)",
        re.MULTILINE,
    )
    docker_env_re = re.compile(
        r"(?:--env(?:=|\s+)|-e(?:=|\s*)?)"
        r"([A-Za-z_][A-Za-z0-9_]*)=([^\s;&|]+)"
    )
    patterns = ((assignment_re, docker_env_re) if docker_options
                else (assignment_re,))
    for pattern in patterns:
        for match in pattern.finditer(command):
            value = match.group(2)
            if "$" in value:
                effective.pop(match.group(1), None)
            else:
                effective[match.group(1)] = value.strip("'\"")
    return effective


def _opt89_docker_env(
    command: str, host_env: dict[str, str],
) -> tuple[dict[str, str], bool]:
    propagated: dict[str, str] = {}
    try:
        tokens = shlex.split(_LINE_CONTINUATION_RE.sub(" ", command))
        index = tokens.index("run", tokens.index("docker") + 1) + 1
    except (ValueError, IndexError):
        return propagated, False
    value_options = {
        "--add-host", "--cap-add", "--cpus", "--device", "--env-file",
        "--entrypoint", "--hostname", "-h", "--memory", "-m", "--mount",
        "--name", "--network", "--platform", "--user", "-u", "--volume",
        "-v", "--workdir", "-w",
    }
    specs: list[str] = []
    env_file = False
    while index < len(tokens):
        token = tokens[index]
        if token == "--env-file":
            env_file = True
            index += 2
            continue
        if token.startswith("--env-file="):
            env_file = True
            index += 1
            continue
        if token in {"--env", "-e"}:
            if index + 1 >= len(tokens):
                break
            specs.append(tokens[index + 1])
            index += 2
            continue
        if token.startswith("--env="):
            specs.append(token.removeprefix("--env="))
            index += 1
            continue
        if token.startswith("-e") and len(token) > 2:
            specs.append(token[2:].removeprefix("="))
            index += 1
            continue
        if token in value_options:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        break
    for spec in specs:
        match = re.fullmatch(
            r"([A-Za-z_][A-Za-z0-9_]*)(?:=(.*))?", spec)
        if match is None:
            continue
        name, value = match.group(1), match.group(2)
        if value is None:
            if name in host_env:
                propagated[name] = host_env[name]
            continue
        resolved = _opt89_resolve_known_shell_env(value, host_env)
        if "$" not in resolved:
            propagated[name] = resolved.strip("'\"")
    return propagated, env_file


def _opt89_resolve_docker_payload_env(
    payload: str, host_env: dict[str, str], container_env: dict[str, str], *,
    env_file: bool = False,
) -> str:
    def value(name: str, original: str) -> str:
        if name in container_env:
            return container_env[name]
        if env_file:
            return original
        if name in host_env:
            return ""
        return original

    payload = re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
        lambda match: value(match.group(1), match.group(0)), payload)
    return re.sub(
        r"\$([A-Za-z_][A-Za-z0-9_]*)",
        lambda match: value(match.group(1), match.group(0)), payload)


def _opt89_resolve_known_env(
        command: str, env: dict[str, str], matrix: dict[str, str]) -> str:
    resolved_env = {
        key: _opt89_resolve_known_env_expressions(str(value), env, matrix)
        for key, value in env.items()
    }
    command = _opt89_resolve_known_env_expressions(command, env, matrix)
    return _opt89_resolve_known_shell_env(
        command, _opt89_command_env(command, resolved_env))


def _opt89_action_env(value: object, env: dict[str, str],
                      matrix: dict[str, str]) -> dict[str, str]:
    if not isinstance(value, str):
        return {}
    try:
        parsed = yaml.safe_load(value)
    except yaml.YAMLError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        str(key): _opt89_resolve_known_env_expressions(str(item), env, matrix)
        for key, item in parsed.items()
        if not isinstance(item, (dict, list))
    }


def _opt89_collapse_expressions(command: str) -> str:
    pieces: list[str] = []
    cursor = 0
    while (opening := command.find("${{", cursor)) >= 0:
        pieces.append(command[cursor:opening])
        index = opening + 3
        quote = ""
        while index < len(command) - 1:
            char = command[index]
            if quote:
                if char == "\\" and index + 1 < len(command):
                    index += 2
                    continue
                if char == quote:
                    quote = ""
            elif char in {"'", '"'}:
                quote = char
            elif command.startswith("}}", index):
                pieces.append("__OPT89_EXPRESSION__")
                cursor = index + 2
                break
            index += 1
        else:
            pieces.append(command[opening:])
            return "".join(pieces)
    pieces.append(command[cursor:])
    return "".join(pieces)


def _opt89_docker_payload(command: str) -> str:
    command = _LINE_CONTINUATION_RE.sub(" ", command)
    command = _opt89_collapse_expressions(command)
    try:
        tokens = shlex.split(command.splitlines()[0])
    except ValueError:
        return ""
    try:
        index = tokens.index("run", tokens.index("docker") + 1) + 1
    except (ValueError, IndexError):
        return ""
    value_options = {
        "--add-host", "--cap-add", "--cpus", "--device", "--env", "-e",
        "--env-file", "--entrypoint", "--hostname", "-h", "--memory", "-m",
        "--mount", "--name", "--network", "--platform", "--user", "-u",
        "--volume", "-v", "--workdir", "-w",
    }
    while index < len(tokens):
        token = tokens[index]
        if token in value_options:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        payload = tokens[index + 1:]
        stop = next((i for i, token in enumerate(payload)
                     if token in {"&&", "||", ";", "|"}), len(payload))
        payload = payload[:stop]
        if (len(payload) >= 3 and Path(payload[0]).name in {"sh", "bash", "dash"}
                and re.fullmatch(r"-[a-z]*c[a-z]*", payload[1])):
            payload = payload[2:]
        return " ".join(payload)
    return ""


def _opt89_docker_platform(command: str, matrix: dict[str, str]) -> str | None:
    match = _OPT89_DOCKER_RUN_PLATFORM_RE.search(command)
    if match is None:
        return None
    platform = _opt102_resolve(
        match.group("platform"), env={}, matrix=matrix, inputs={}, outputs={})
    if not platform or not re.fullmatch(
            r"linux/(?:aarch64|arm64|arm/v\d+|riscv64|s390x|ppc64le)",
            platform, re.IGNORECASE):
        return None
    return platform.lower()


def _opt89_qemu_supports(platforms: set[str], platform: str) -> bool:
    if "all" in platforms:
        return True
    arch = platform.removeprefix("linux/").lower()
    aliases = {"aarch64": "arm64"}
    family = "arm" if arch.startswith("arm/") else aliases.get(arch, arch)
    return arch in platforms or family in platforms


def _opt89_foreign_container(job: dict, matrix: dict[str, str]) -> str | None:
    container = job.get("container")
    if isinstance(container, str):
        image, options = container, ""
    elif isinstance(container, dict):
        image = str(container.get("image") or "")
        options = str(container.get("options") or "")
    else:
        return None
    image = _opt102_resolve(image, env={}, matrix=matrix, inputs={}, outputs={}) or ""
    options = _opt102_resolve(options, env={}, matrix=matrix, inputs={}, outputs={}) or ""
    platform = re.search(
        r"--platform(?:=|\s+)(linux/(?:aarch64|arm64|arm/v\d+|riscv64|s390x|ppc64le))\b",
        options,
        re.IGNORECASE,
    )
    if platform:
        return platform.group(1).lower()
    if _OPT89_CONTAINER_IMAGE_RE.search(image):
        return image.split("/", 1)[0].lower()
    return None


def _detect_opt89(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    workflow_env = ({str(key): str(value) for key, value in doc["env"].items()}
                    if isinstance(doc.get("env"), dict) else {})
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        job_hit = False
        for matrix in _opt102_matrix_legs(job):
            if not _opt102_x64_runner(job.get("runs-on"), matrix)[0]:
                continue
            qemu_platforms: set[str] | None = None
            container_arch = _opt89_foreign_container(job, matrix)
            action_occurrence = docker_occurrence = 0
            container_occurrences: dict[str, int] = {}
            job_env = dict(workflow_env)
            if isinstance(job.get("env"), dict):
                job_env.update({str(key): str(value)
                                for key, value in job["env"].items()})
            for step in _steps(job):
                uses = _uses(step)
                run = _run(step)
                normalized_run = _LINE_CONTINUATION_RE.sub(" ", run)
                with_ = step.get("with") or {}
                if uses.startswith("uraimo/run-on-arch-action@"):
                    action_occurrence += 1
                if re.search(r"\bdocker\s+run\b", normalized_run):
                    docker_occurrence += 1
                first_line = run.splitlines()[0].strip() if run else ""
                if first_line:
                    container_occurrences[first_line] = (
                        container_occurrences.get(first_line, 0) + 1)
                if uses.startswith("docker/setup-qemu-action@"):
                    configured = (str(with_.get("platforms") or "all")
                                  if isinstance(with_, dict) else "all")
                    configured = _opt102_resolve(
                        configured, env={}, matrix=matrix, inputs={}, outputs={}) or ""
                    if configured:
                        qemu_platforms = {
                            value.strip().lower() for value in configured.split(",")
                            if value.strip()
                        }

                arch = ""
                command = ""
                marker = ""
                occurrence = 1
                mechanism = ""
                step_env = dict(job_env)
                if isinstance(step.get("env"), dict):
                    step_env.update({str(key): str(value)
                                     for key, value in step["env"].items()})
                if uses.startswith("uraimo/run-on-arch-action@") and isinstance(with_, dict):
                    arch = (_opt102_resolve(
                        with_.get("arch"), env={}, matrix=matrix, inputs={}, outputs={})
                        or "").lower()
                    command = _opt89_resolve_known_env_expressions(
                        str(with_.get("run") or ""), step_env, matrix)
                    action_env = _opt89_action_env(
                        with_.get("env"), step_env, matrix)
                    command = _opt89_resolve_known_shell_env(
                        command, _opt89_command_env(command, action_env))
                    marker = "uraimo/run-on-arch-action@"
                    occurrence = action_occurrence
                    mechanism = "run-on-arch action"
                    if not _OPT89_FOREIGN_ARCH_RE.search(arch):
                        continue
                elif (qemu_platforms is not None
                      and (platform := _opt89_docker_platform(
                          normalized_run, matrix)) is not None
                      and _opt89_qemu_supports(
                          qemu_platforms, platform)):
                    arch = platform
                    expanded = _opt89_resolve_known_env_expressions(
                        run, step_env, matrix)
                    resolved_step_env = {
                        key: _opt89_resolve_known_env_expressions(
                            str(value), step_env, matrix)
                        for key, value in step_env.items()
                    }
                    host_env = _opt89_command_env(
                        _opt89_mask_host_single_quotes(expanded),
                        resolved_step_env)
                    docker_start = re.search(r"\bdocker\s+run\b", expanded, re.I)
                    if docker_start is not None:
                        host_env.update(_opt89_command_env(
                            expanded[:docker_start.start()], resolved_step_env,
                            docker_options=False))
                    expanded = _opt89_resolve_host_shell_env(expanded, host_env)
                    payload = _opt89_docker_payload(expanded)
                    docker_env, env_file = _opt89_docker_env(expanded, host_env)
                    container_env = _opt89_command_env(
                        payload, docker_env,
                        docker_options=False)
                    command = _opt89_resolve_docker_payload_env(
                        payload, host_env, container_env,
                        env_file=env_file)
                    marker = "docker run"
                    occurrence = docker_occurrence
                    mechanism = "QEMU-backed docker run"
                elif container_arch and run:
                    arch = container_arch
                    command = _opt89_resolve_known_env(run, step_env, matrix)
                    marker = first_line
                    occurrence = container_occurrences[first_line]
                    mechanism = "foreign-architecture job container"
                else:
                    continue

                signal = _opt89_compile_signal(command)
                if signal is None:
                    continue
                line = _line_of_nth_in_job(
                    raw, str(job_name), marker, occurrence)
                hits.append(Hit(
                    line=line,
                    affected_jobs=[str(job_name)],
                    evidence=(f"job `{job_name}` compiles via `{signal}` inside a "
                              f"{mechanism} for `{arch}` on a hosted x64 runner"),
                    match_text=signal,
                    snippet=_block_lines(raw, line),
                    facts={"opt89_emulated_container": {
                        "architecture": arch,
                        "compile_signal": signal,
                        "mechanism": mechanism,
                    }},
                ))
                job_hit = True
                break
            if job_hit:
                break
    return hits


def _run(step: dict) -> str:
    r = step.get("run")
    return r if isinstance(r, str) else ""


def _job_run_blob(job: dict) -> str:
    return "\n".join(_run(s) for s in _steps(job))


def _runs_on_labels(job: dict) -> list[str]:
    ro = job.get("runs-on")
    if isinstance(ro, str):
        return [ro]
    if isinstance(ro, list):
        return [str(x) for x in ro]
    if isinstance(ro, dict):  # {group:, labels:}
        labels = ro.get("labels")
        if isinstance(labels, list):
            return [str(x) for x in labels]
        if isinstance(labels, str):
            return [labels]
    return []


def _is_self_hosted(job: dict) -> bool:
    return any("self-hosted" in label for label in _runs_on_labels(job))


_TEST_NAME_RE = re.compile(
    r"\b(test|tests|e2e|integration|playwright|cypress|spec)\b", re.I)



_PW_INSTALL_RE = re.compile(r"playwright\s+install", re.I)
_PW_TEST_RE = re.compile(r"playwright\s+test|@playwright/test|playwright\.config", re.I)
_PKG_SCRIPT_RE = re.compile(
    r"(?:^|[\s&;|])(?:pnpm|npm|yarn|bun)\s+(?:run\s+|exec\s+|--filter[= ]\S+\s+)?"
    r"[\w:.-]+", re.I)
_KNOWN_NON_PW = re.compile(
    r"^(?:pnpm|npm|yarn|bun)\s+(?:run\s+)?"
    r"(install|i|ci|build|lint|format|typecheck|type-check|tsc)\b", re.I)


def _detect_opt1(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        blob = _job_run_blob(job)
        uses_blob = "\n".join(_uses(s) for s in _steps(job))
        if not _PW_INSTALL_RE.search(blob):
            continue
        if _PW_TEST_RE.search(blob) or _PW_TEST_RE.search(uses_blob):
            continue  # Playwright is referenced directly → used
        runs_unknown_script = any(
            _PKG_SCRIPT_RE.search(ln) and not _KNOWN_NON_PW.match(ln.strip())
            for ln in blob.splitlines())
        if runs_unknown_script:
            continue  # can't prove the install is unused — don't flag
        hits.append(Hit(
            line=_line_of_in_job(raw, job_name, "playwright install"),
            affected_jobs=[job_name],
            evidence=(f"job `{job_name}` installs Playwright browsers but no "
                      f"step runs `playwright test` or any package script "
                      f"that could"),
            match_text=job_name,
        ))
    return hits



def _detect_opt2(doc: dict, raw: str) -> list[Hit]:
    from detectors.opt122_overlap_setup_io import setup_download

    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        leaves = job_walk(job).leaves
        candidates = sorted(leaves, key=lambda leaf: not _PW_INSTALL_RE.search(_run(leaf.step)))
        for leaf in candidates:
            command = _run(leaf.step).strip()
            if _PW_INSTALL_RE.search(command):
                what = "playwright install"
            elif not leaf.step.get("if") and setup_download(command) in (
                "Rust toolchain download", "APT index refresh and package install"
            ):
                what = command
            else:
                continue
            if any("actions/cache" in _uses(prior.step)
                   and not (leaf.group is not None and prior.group == leaf.group)
                   for prior in leaves[:leaf.index]):
                continue
            if what == "playwright install":
                evidence = (f"job `{job_name}` runs `playwright install` with no "
                            "preceding `actions/cache` step keyed on the Playwright version")
            else:
                evidence = (f"job `{job_name}` runs `{what}` without a visible "
                            "presence check or preceding cache restore")
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, what), affected_jobs=[job_name],
                evidence=evidence, match_text=job_name,
                facts={"opt2_setup_io_static": True} if what != "playwright install" else {},
            ))
            break
    return hits



_PNPM_INSTALL_RE = re.compile(r"\bpnpm\s+(install|i|ci)\b", re.I)


def _detect_opt5(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        leaves = job_walk(job).leaves
        steps = [lf.step for lf in leaves]
        pnpm_setup_idx = node_setup_idx = cache_idx = None
        node_cache_val = ""
        pnpm_setup_cache = False  # pnpm/action-setup with `cache: true`
        for i, s in enumerate(steps):
            u = _uses(s)
            if u.startswith("pnpm/action-setup"):
                pnpm_setup_idx = i
                if (s.get("with") or {}).get("cache") in (True, "true"):
                    pnpm_setup_cache = True
            elif u.startswith("actions/setup-node"):
                node_setup_idx = i
                node_cache_val = str((s.get("with") or {}).get("cache") or "")
            elif u.startswith("actions/cache"):
                cache_idx = i
        uses_pnpm = pnpm_setup_idx is not None or bool(
            _PNPM_INSTALL_RE.search(_job_run_blob(job)))
        if not uses_pnpm:
            continue
        if pnpm_setup_cache:
            continue
        reasons: list[str] = []
        if (node_setup_idx is not None and pnpm_setup_idx is not None
                and node_setup_idx < pnpm_setup_idx):
            g = leaves[node_setup_idx].group
            if g is not None and leaves[pnpm_setup_idx].group == g:
                reasons.append("`actions/setup-node` and `pnpm/action-setup` run side "
                               "by side in one `parallel:` group (store path "
                               "unavailable for the cache key)")
            else:
                reasons.append("`actions/setup-node` runs before `pnpm/action-setup` "
                               "(store path unavailable for the cache key)")
        if (node_setup_idx is not None and node_cache_val.lower() != "pnpm"
                and cache_idx is None):
            reasons.append("`actions/setup-node` has no `cache: 'pnpm'` and no "
                           "`actions/cache` wraps the pnpm store")
        if node_setup_idx is None and cache_idx is None and pnpm_setup_idx is not None:
            reasons.append("pnpm install with no store caching "
                           "(no `cache: 'pnpm'`, no `actions/cache`)")
        if reasons:
            hits.append(Hit(
                line=(_line_of_in_job(raw, job_name, "setup-node")
                      or _line_of_in_job(raw, job_name, "pnpm/action-setup") or 1),
                affected_jobs=[job_name],
                evidence=f"job `{job_name}`: " + "; ".join(reasons),
                match_text=job_name,
            ))
    return hits



_OPT9_TOOLS: tuple[tuple[str, "re.Pattern[str]", "re.Pattern[str]"], ...] = (
    ("prettier", re.compile(r"(?:^|[\s/&;|])(?:npx |pnpm |yarn |bunx )?prettier\b"),
     re.compile(r"--cache\b")),
    ("eslint", re.compile(r"(?:^|[\s/&;|])(?:npx |pnpm |yarn |bunx )?eslint\b"),
     re.compile(r"--cache\b")),
    ("tsc", re.compile(r"(?:^|[\s/&;|])(?:npx |pnpm |yarn |bunx )?tsc\b"),
     re.compile(r"--incremental\b|--build\b|(?:^|\s)-b\b")),
)

_OPT9_JEST_COMMAND_RE = re.compile(
    r"(?:^|[\n;&|])\s*@?(?:npx |pnpm(?:\s+exec)? |yarn |bunx )?jest\b", re.I)
_OPT9_MAKE_TARGET_RE = re.compile(
    r"(?:^|[\n;&|])\s*make\s+(?!-)([A-Za-z0-9_.-]+)(?=\s|$)", re.M)
_OPT9_JEST_CONFIG_RE = re.compile(
    r"^(?:jest\.config\.(?:js|cjs|mjs|ts|cts|mts)|jest\.config)$", re.I)


def _opt9_make_recipe(base: Path, command: str) -> tuple[str, Path] | None:
    match = _OPT9_MAKE_TARGET_RE.search(command)
    if match is None:
        return None
    path = base / "Makefile"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    target = re.escape(match.group(1))
    header = re.search(rf"(?m)^{target}\s*:[^\n]*\n", text)
    if header is None:
        return None
    recipe: list[str] = []
    for line in text[header.end():].splitlines():
        if line.startswith("\t"):
            recipe.append(line[1:])
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        break
    return ("\n".join(recipe), path.parent) if recipe else None


def _opt9_resolved_cache_path(root: Path, base: Path, value: str,
                              *, actions_path: bool) -> Path | None:
    raw = value.strip()
    if actions_path:
        raw = _normalized_actions_expression(raw)
        workspace = "${{github.workspace}}"
        if raw == workspace:
            raw = str(root)
        elif raw.startswith(workspace + "/"):
            raw = str(root / raw[len(workspace) + 1:])
    else:
        raw = raw.replace("<rootDir>", str(base))
    if (not raw or "${{" in raw or raw.startswith("~")
            or "$" in raw or any(char in raw for char in "*?[]")):
        return None
    path = Path(raw)
    try:
        return (path if path.is_absolute() else
                (root if actions_path else base) / path).resolve()
    except OSError:
        return None


def _opt9_cache_action_paths(job: dict, step: dict) -> list[str]:
    prior: list[dict] = []
    for candidate in _steps(job):
        if candidate is step:
            break
        condition_value = candidate.get("if")
        condition = str(condition_value or "").strip().casefold()
        if (condition_value is False
                or condition in {"false", "${{ false }}", "${{false}}"}):
            continue
        uses = _uses(candidate)
        if (re.search(r"(?:^|/)cache/save@", uses, re.I) is None
                and _CACHE_ACTION_RE.search(uses)):
            prior.append(candidate)
    paths: list[str] = []
    for cache_step in prior:
        values = (cache_step.get("with")
                  if isinstance(cache_step.get("with"), dict) else {})
        paths.extend(str(values.get("path") or "").splitlines())
    return [path.strip() for path in paths if path.strip()]


_OPT9_JEST_NOTES_CACHE: dict[
    tuple[int, int, int], dict[str, list[str]]
] = {}


def _read_opt9_jest_notes(doc: dict, job: dict, step: dict) -> dict[str, list[str]]:
    root = Path(_OPT102_ROOT or ".").resolve()
    working = _script_working_directory(job, step, doc)
    base = (root / working).resolve()
    try:
        base.relative_to(root)
    except (OSError, ValueError):
        return {}
    command = _run(step)
    recipe = _opt9_make_recipe(base, command)
    expanded = recipe[0] if recipe is not None else command
    base = recipe[1] if recipe is not None else base
    if not _OPT9_JEST_COMMAND_RE.search(expanded):
        return {}
    cd = re.search(r"(?:^|[;&|])\s*cd\s+([^\s;&|]+)\s*&&", expanded)
    if cd is not None:
        candidate = (base / cd.group(1).strip("'\"")).resolve()
        try:
            if os.path.commonpath([str(root), str(candidate)]) == str(root):
                base = candidate
            else:
                return {}
        except ValueError:
            return {}
    paths, truncated, _manifests = _vitest_config_files(
        root, lambda name: bool(_OPT9_JEST_CONFIG_RE.match(name)))
    config: Path | None = None
    cursor = base
    while True:
        here = [path for path in paths if path.parent == cursor]
        if len(here) > 1:
            return {}
        if here:
            config = here[0]
            break
        if cursor == root:
            break
        parent = cursor.parent
        try:
            parent.relative_to(root)
        except (OSError, ValueError):
            break
        if parent == cursor:
            break
        cursor = parent
    if truncated or config is None:
        return {}
    try:
        text = _read_config_text(config)
    except OSError:
        return {}
    if text is None:
        return {}
    text = _tal_strip_js_comments(text)
    concurrency_notes: list[str] = []
    max_workers = re.search(
        r"\bmaxWorkers\s*:\s*(['\"]?)(\d+(?:\.\d+)?)(%)?\1", text)
    if max_workers is not None and (
            max_workers.group(3) == "%" and float(max_workers.group(2)) < 100
            or max_workers.group(3) is None):
        concurrency_notes.append(
            f"Jest maxWorkers is {max_workers.group(2)}{max_workers.group(3) or ''}; "
            "OPT88 says to measure this CPU-bound worker cap on the actual runner "
            "before changing it, with no saving credited")
    provider = re.search(
        r"\bcoverageProvider\s*:\s*(['\"])(v8|babel)\1", text, re.I)
    coverage_notes: list[str] = []
    if provider is not None:
        coverage_notes.append(
            f"Jest coverage provider is `{provider.group(2).lower()}`; compare providers "
            "on the same commit, re-baseline thresholds, and verify the consumer; "
            "no provider-switch saving is credited without matched measurements")
    cache_dir = re.search(
        r"\bcacheDirectory\s*:\s*(['\"])([^'\"]+)\1", text)
    configured = cache_dir.group(2) if cache_dir is not None else "<Jest default cache>"
    disabled = bool(
        re.search(r"(?:^|[\s;&|])--no-cache\b|--cache(?:=|\s+)false\b", expanded, re.I)
        or re.search(r"\bcache\s*:\s*false\b", text, re.I)
    )
    root_dir = re.search(r"\brootDir\s*:\s*(['\"])([^'\"]+)\1", text)
    config_root = (_opt9_resolved_cache_path(
        root, config.parent, root_dir.group(2), actions_path=False)
        if root_dir is not None else config.parent)
    expected = (_opt9_resolved_cache_path(root, config_root or config.parent, configured,
                                          actions_path=False)
                if cache_dir is not None else None)
    cached_paths = [
        resolved
        for path in _opt9_cache_action_paths(job, step)
        if (resolved := _opt9_resolved_cache_path(
            root, root, path, actions_path=True)) is not None
    ]
    persisted = bool(expected and any(
        cached == expected or cached in expected.parents for cached in cached_paths))
    cache_notes: list[str] = []
    if disabled:
        cache_notes.append(
            "Jest result caching is disabled; remove `--no-cache`/`cache: false` "
            "before persisting an explicit cacheDirectory")
    elif not persisted:
        cache_notes.append(
            f"Jest cache directory is not persisted across runners (`{configured}`); "
            "keep Jest's default cache enabled and persist a small explicit cacheDirectory "
            "with a rolling primary key and stable restore prefix")
    return {
        "cache": cache_notes,
        "concurrency": concurrency_notes,
        "coverage": coverage_notes,
    }


def _opt9_jest_notes(doc: dict, job: dict, step: dict) -> dict[str, list[str]]:
    key = (id(doc), id(job), id(step))
    if key not in _OPT9_JEST_NOTES_CACHE:
        _OPT9_JEST_NOTES_CACHE[key] = _read_opt9_jest_notes(doc, job, step)
    return _OPT9_JEST_NOTES_CACHE[key]


def _detect_opt9(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        flagged: set[str] = set()
        for s in _steps(job):
            for line in _run(s).splitlines():
                for tool, cmd_re, cache_re in _OPT9_TOOLS:
                    if tool in flagged:
                        continue
                    if cmd_re.search(line) and not cache_re.search(line):
                        flagged.add(tool)
                        hits.append(Hit(
                            line=_line_of_in_job(raw, job_name, line.strip()),
                            affected_jobs=[job_name],
                            evidence=(f"job `{job_name}` runs `{tool}` without its "
                                      f"cache flag (`{line.strip()[:80]}`)"),
                            match_text=f"{job_name}#{tool}",
                        ))
            jest_notes = _opt9_jest_notes(doc, job, s)
            cache_notes = jest_notes.get("cache", [])
            if cache_notes and "jest" not in flagged:
                flagged.add("jest")
                hits.append(Hit(
                    line=_line_of_in_job(raw, job_name, _run(s).splitlines()[0].strip()),
                    affected_jobs=[job_name],
                    evidence=f"job `{job_name}`: " + "; ".join(cache_notes),
                    match_text=f"{job_name}#jest",
                    facts={"jest_static_notes": cache_notes,
                           "static_cache_lint": True,
                           "cache_family": "jest"},
                ))
    return hits


def _bun_workspace_test(command: str) -> bool:
    return bool(re.fullmatch(
            r"""bun\s+(?:run\s+)?(?:--filter[=\s]+|-F\s+)(?:'\*'|"\*")\s+test""",
            command.strip()))


def _bun_serial_files(tokens: list[str]) -> bool:
    if tokens[:2] != ["bun", "test"]:
        return False
    value_options = {"--max-concurrency", "--shard", "--timings", "--timeout"}
    switches = {"--concurrent", "--isolate", "--no-isolate", "--coverage",
                "--update-timings"}
    arguments = iter(tokens[2:])
    for token in arguments:
        flag, equals, value = token.partition("=")
        if flag in value_options:
            value = value if equals else next(arguments, "")
            if not value or value.startswith("-") or "$" in value:
                return False
        elif token not in switches:
            return False
    return True


def _opt88_bun_signal(doc: dict, job: dict, step: dict, package_state: dict) -> str | None:
    from collect_runs import _opt81_runner_class, _resolve_run_leaves

    condition = step.get("if")
    if condition is False or (isinstance(condition, str)
                              and _normalized_actions_expression(condition)
                              in {"false", "${{false}}"}):
        return None
    run = _run(step).strip()
    if _bun_workspace_test(run):
        return "workspace"
    labels = _runs_on_labels(job)
    runner = _opt81_runner_class(" ".join(labels)) if len(labels) == 1 else None
    if not runner or not runner[3].isdigit() or int(runner[3]) <= 2:
        return None
    if not re.match(r"(?:bun|npm|pnpm|yarn)\s", run):
        return None
    if re.search(r"[$`;&|<>\\\n]", run):
        return None
    cwd = _opt16_norm_dir(_script_working_directory(job, step, doc))
    if cwd is None or "$" in cwd:
        return None
    scripts = package_state.get("package_scripts") or {}
    unreadable = frozenset(package_state.get("package_scripts_unreadable") or ())
    try:
        tokens = shlex.split(run)
    except ValueError:
        return None
    if _bun_serial_files(tokens):
        return "files"
    if not re.fullmatch(r"(?:bun|npm|pnpm|yarn)\s+run\s+[\w:-]+|(?:npm|pnpm|yarn)\s+test", run):
        return None

    def stop(tokens, _wd, _runner, _chain):
        return ("files",) if _bun_serial_files(tokens) else None

    run = re.sub(r"^(npm|pnpm|yarn)\s+test$", r"\1 run test", run)
    resolved = _resolve_run_leaves(run, cwd, scripts, unreadable, stop=stop)
    return resolved.verdict[0] if resolved.verdict else None


def _detect_opt88(doc: dict, raw: str, *, package_state: dict | None = None) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        for step in _steps(job):
            signal = _opt88_bun_signal(doc, job, step, package_state or {})
            if signal:
                if signal == "files":
                    evidence = ("Bun test has no file-worker flag on a runner labelled for "
                                "more than two cores. Check the installed Bun version and "
                                "measure file workers with the same test cases and isolation. "
                                "Before keeping a parallel flag, confirm that the tests do not "
                                "share state, files, ports or external keys.")
                else:
                    evidence = ("Bun's workspace filter runs package test scripts and waits "
                                "only on dependencies, so independent packages may already "
                                "overlap. Check the job log for package suites that wait on "
                                "others, and confirm that they do not share state, files, ports "
                                "or external keys before measuring explicit parallel mode.")
                hits.append(Hit(
                    line=_line_of_in_job(raw, job_name, _run(step).strip()),
                    affected_jobs=[job_name],
                    evidence=evidence,
                    match_text=f"{job_name}#bun-{signal}",
                    facts={"bun_concurrency": signal, "realization": "none",
                           "runner_min_unsized_reason":
                               "the effect of changing Bun concurrency was not measured"},
                ))
                break
            notes = _opt9_jest_notes(doc, job, step)
            concurrency = notes.get("concurrency", [])
            if not concurrency:
                continue
            command = _run(step)
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, command.splitlines()[0].strip()),
                affected_jobs=[job_name],
                evidence=f"job `{job_name}`: " + "; ".join(concurrency),
                match_text=f"{job_name}#jest-max-workers",
                facts={"jest_concurrency_notes": concurrency},
            ))
            break
    return hits


def _jest_coverage_notes(
    parsed: list[tuple[str, dict, str]],
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for rel, doc, _raw in parsed:
        for job_name, job in _jobs_from_doc(doc).items():
            if not isinstance(job, dict):
                continue
            for step in _steps(job):
                coverage = _opt9_jest_notes(doc, job, step).get("coverage", [])
                if not coverage:
                    continue
                out.append({
                    "workflow_file": rel,
                    "job": job_name,
                    "note": coverage[0],
                })
                break
    return out



_IF_TOKEN_RE = re.compile(
    r"\s*(?:(?P<op>&&|\|\||==|!=|\(|\))"
    r"|(?P<str>'(?:[^']|'')*')"
    r"|(?P<path>[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*|\[\d+\])*))")
_IF_DNF_CAP = 64
_IF_RUN_WIDE_ROOTS = ("github", "inputs", "vars")
_IF_PER_JOB_GITHUB = ("github.job", "github.action")


def _if_path_is_run_wide(path: str) -> bool:
    root = re.split(r"[.\[]", path, maxsplit=1)[0]
    if root not in _IF_RUN_WIDE_ROOTS:
        return False
    return not any(path == p or path.startswith(p) for p in _IF_PER_JOB_GITHUB)


def _if_literal_may_be_number(lit: str) -> bool:
    t = lit.strip()
    if not t:
        return True
    try:
        float(t)
        return True
    except ValueError:
        pass
    try:
        int(t, 0)
        return True
    except ValueError:
        return False


class _IfUnparsed(Exception):
    pass


def _if_dnf(expr: object) -> list[frozenset] | None:
    if not isinstance(expr, str):
        return None
    s = expr.strip()
    if not s.isascii():
        return None
    m = re.fullmatch(r"\$\{\{(.*)\}\}", s, re.S)
    if m:
        s = m.group(1).strip()
    toks: list[tuple[str, str]] = []
    pos = 0
    while pos < len(s):
        if s[pos:].strip() == "":
            break
        t = _IF_TOKEN_RE.match(s, pos)
        if not t or t.end() == pos:
            return None
        kind = t.lastgroup or ""
        toks.append((kind, t.group(kind)))
        pos = t.end()
    i = 0

    def peek() -> tuple[str, str]:
        return toks[i] if i < len(toks) else ("", "")

    def take() -> tuple[str, str]:
        nonlocal i
        if i >= len(toks):
            raise _IfUnparsed
        i += 1
        return toks[i - 1]

    def operand() -> tuple[str, str]:
        kind, val = take()
        if kind == "path":
            if peek() == ("op", "("):
                raise _IfUnparsed  # a function call
            if not _if_path_is_run_wide(val.lower()):
                raise _IfUnparsed  # same text, possibly a different value per job
            return ("path", val.lower())
        if kind == "str":
            return ("str", val[1:-1].replace("''", "'").lower())
        raise _IfUnparsed

    def prim() -> list[frozenset]:
        if peek() == ("op", "("):
            take()
            out = disj()
            if take() != ("op", ")"):
                raise _IfUnparsed
            return out
        lhs = operand()
        kind, op = take()
        if kind != "op" or op not in ("==", "!="):
            raise _IfUnparsed
        rhs = operand()
        if lhs[0] == rhs[0] == "str":
            raise _IfUnparsed
        return [frozenset({(op, tuple(sorted((lhs, rhs))))})]

    def conj() -> list[frozenset]:
        out = prim()
        while peek() == ("op", "&&"):
            take()
            right = prim()
            out = [a | b for a in out for b in right]
            if len(out) > _IF_DNF_CAP:
                raise _IfUnparsed
        return out

    def disj() -> list[frozenset]:
        out = conj()
        while peek() == ("op", "||"):
            take()
            out = out + conj()
            if len(out) > _IF_DNF_CAP:
                raise _IfUnparsed
        return out

    try:
        dnf = disj()
    except (_IfUnparsed, RecursionError):  # pathological nesting = cannot prove
        return None
    return dnf if i == len(toks) and dnf else None


def _atoms_contradict(a: tuple, b: tuple) -> bool:
    (op_a, ops_a), (op_b, ops_b) = a, b
    if ops_a == ops_b and op_a != op_b:
        return True
    if op_a == op_b == "==":
        lit_a = [o for o in ops_a if o[0] == "str"]
        lit_b = [o for o in ops_b if o[0] == "str"]
        path_a = [o for o in ops_a if o[0] == "path"]
        path_b = [o for o in ops_b if o[0] == "path"]
        return (len(lit_a) == len(lit_b) == 1 and path_a == path_b
                and lit_a[0] != lit_b[0]
                and not (_if_literal_may_be_number(lit_a[0][1])
                         and _if_literal_may_be_number(lit_b[0][1])))
    return False


def _jobs_mutually_exclusive(job_a: dict, job_b: dict) -> bool:
    da = _if_dnf(job_a.get("if") if isinstance(job_a, dict) else None)
    db = _if_dnf(job_b.get("if") if isinstance(job_b, dict) else None)
    if not da or not db:
        return False
    return all(any(_atoms_contradict(x, y) for x in ca for y in cb)
               for ca in da for cb in db)


def _co_running(jobs: dict, names: list[str]) -> list[str]:
    return [n for n in names
            if any(m != n and not _jobs_mutually_exclusive(jobs.get(n) or {},
                                                           jobs.get(m) or {})
                   for m in names)]



_INSTALL_RE = re.compile(
    r"\b(pnpm\s+(install|i|ci)|npm\s+(ci|install)|yarn(\s+install)?|"
    r"bun\s+install|pip\s+install|poetry\s+install|uv\s+sync)\b", re.I)
_MATRIX_SETUP_BUILD_RE = re.compile(
    r"\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?build\b|"
    r"\b(?:make|cmake\s+--build|cargo\s+build|go\s+build|"
    r"gradle\w*\s+build|bazel\s+build)\b", re.I)


def _matrix_axis_feeds_shard(job: dict, key: object) -> bool:
    key_text = str(key)
    if _SHARD_AXIS_RE.search(key_text):
        return True
    if key_text.casefold() != "index":
        return False
    matrix_ref = (
        rf"matrix(?:\.{re.escape(key_text)}|"
        rf"\[\s*['\"]{re.escape(key_text)}['\"]\s*\])"
    )
    return re.search(
        rf"--shard(?:=|\s+)[\"']?[^\s\"']*"
        rf"\$\{{\{{\s*{matrix_ref}\s*\}}\}}"
        rf"[^\s\"']*[\"']?",
        _job_run_blob(job),
        re.IGNORECASE,
    ) is not None


def _matrix_shard_leg_count(job: dict) -> int | None:
    strategy = job.get("strategy") if isinstance(job.get("strategy"), dict) else {}
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    if not isinstance(matrix, dict):
        return None
    shard_keys = set()
    for key in matrix:
        key_text = str(key)
        if key_text in {"include", "exclude"}:
            continue
        if _matrix_axis_feeds_shard(job, key_text):
            shard_keys.add(key_text)
    include = matrix.get("include")
    if isinstance(include, list):
        shard_keys.update(
            str(key) for row in include if isinstance(row, dict) for key in row
            if _matrix_axis_feeds_shard(job, key))
    if not shard_keys:
        return None
    legs = _opt102_matrix_legs(job)
    if not legs:
        return None
    projected = {
        tuple((key, leg[key]) for key in sorted(shard_keys) if key in leg)
        for leg in legs
        if any(key in leg for key in shard_keys)
    }
    return len(projected) if projected else None


def _artifact_selector(step: dict, *, upload: bool) -> tuple[str, str]:
    values = step.get("with") if isinstance(step.get("with"), dict) else {}
    name = str(values.get("name") or ("artifact" if upload else "")).strip()
    pattern = str(values.get("pattern") or "").strip() if not upload else ""
    return name, pattern


def _artifact_selector_matches(
        upload_name: str, download_name: str, download_pattern: str) -> bool:
    if download_name:
        return download_name == upload_name
    if not download_pattern:
        return True  # actions/download-artifact without a selector downloads all
    pattern_re = re.escape(download_pattern).replace(r"\*", ".*").replace(r"\?", ".")
    return re.fullmatch(pattern_re, upload_name) is not None


_OPT110_GH_DOWNLOAD_RE = re.compile(
    r"\bgh\s+run\s+download\b([^\n;&|]*)", re.IGNORECASE)
_OPT110_DYNAMIC_RE = re.compile(r"\$\{\{|\$\(|\$[A-Za-z_{]")


def _opt110_dynamic(value: str) -> bool:
    return _OPT110_DYNAMIC_RE.search(value) is not None


def _opt110_gh_downloads(script: str) -> tuple[list[tuple[str, str]], bool]:
    selectors: list[tuple[str, str]] = []
    unreadable = False
    for match in _OPT110_GH_DOWNLOAD_RE.finditer(script):
        try:
            args = shlex.split(match.group(1), comments=True, posix=True)
        except ValueError:
            unreadable = True
            continue
        names: list[str] = []
        patterns: list[str] = []
        index = 0
        while index < len(args):
            token = args[index]
            value = ""
            target: list[str] | None = None
            if token in ("-n", "--name"):
                target = names
                index += 1
                value = args[index] if index < len(args) else ""
            elif token.startswith("--name="):
                target, value = names, token.split("=", 1)[1]
            elif token in ("-p", "--pattern"):
                target = patterns
                index += 1
                value = args[index] if index < len(args) else ""
            elif token.startswith("--pattern="):
                target, value = patterns, token.split("=", 1)[1]
            if target is not None:
                if not value or _opt110_dynamic(value):
                    unreadable = True
                else:
                    target.append(value)
            index += 1
        if names or patterns:
            selectors.extend((name, "") for name in names)
            selectors.extend(("", pattern) for pattern in patterns)
        elif not unreadable:
            selectors.append(("", ""))
    return selectors, unreadable


def _opt110_step_blob(step: dict) -> str:
    values = step.get("with") if isinstance(step.get("with"), dict) else {}
    env = step.get("env") if isinstance(step.get("env"), dict) else {}
    return "\n".join((
        str(step.get("name") or ""),
        _uses(step),
        _run(step),
        json.dumps(values, sort_keys=True),
        json.dumps(env, sort_keys=True),
    ))


_OPT110_DIAGNOSTIC_RE = re.compile(
    r"(?:^|[\s./_-])(?:allure|coverage|junit|reports?|results?|logs?|traces?|"
    r"screenshots?|videos?|diagnostics?|debug|dumps?|crash(?:es)?|core|sarif|"
    r"profiles?|benchmarks?|bench|snapshots?|diffs?|playwright|cypress)"
    r"(?:$|[\s./_-])",
    re.IGNORECASE,
)
_OPT110_RUN_STATUS_IF_RE = re.compile(
    r"\b(?:failure|always|cancelled)\s*\(", re.IGNORECASE)
_OPT110_ARTIFACT_API_RE = re.compile(
    r"(?:list\w*Artifacts|downloadArtifact|getArtifact|/actions/artifacts|"
    r"/actions/runs/\S*/artifacts|\bgh\s+api\b[^\n]*artifacts)",
    re.IGNORECASE,
)


def _opt110_on_events(doc: dict) -> Any:
    return doc.get("on") or doc.get(True)


def _opt110_tag_triggered(on: Any) -> bool:
    if not isinstance(on, dict):
        return False
    push = on.get("push")
    if isinstance(push, dict) and ("tags" in push or "tags-ignore" in push):
        return True
    return "release" in on


def _opt110_job_ships(job_name: str, job: dict) -> bool:
    if job.get("environment"):
        return True
    if _RELEASE_NAME_RE.search(f"{job_name}\n{job.get('name') or ''}"):
        return True
    if _RELEASE_OP_RE.search(_job_run_blob(job)):
        return True
    return any(_RELEASE_OP_RE.search(_uses(s)) for s in _steps(job))


def _opt110_upload_withheld(step: dict, name: str, paths: list[str]) -> bool:
    if _OPT110_RUN_STATUS_IF_RE.search(str(step.get("if") or "")):
        return True
    identity = "\n".join([str(step.get("name") or ""), name, *paths])
    return bool(_OPT110_DIAGNOSTIC_RE.search(identity)
                or _RELEASE_NAME_RE.search(identity)
                or name == "github-pages")


def _opt110_local_action_may_download(root: Path | None, uses: str) -> bool:
    if root is None:
        return True
    base = root / uses.split("@", 1)[0].removeprefix("./").rstrip("/")
    for candidate in (base / "action.yml", base / "action.yaml"):
        if candidate.is_file():
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return True
            return bool(re.search(r"download-artifact|deploy-pages", text, re.I)
                        or _OPT110_GH_DOWNLOAD_RE.search(text)
                        or _OPT110_ARTIFACT_API_RE.search(text))
    return True


def _literal_tar_inputs(command: str) -> tuple[str, str] | None:
    if "\n" in command.strip():
        return None
    try:
        args = shlex.split(command, comments=True)
    except ValueError:
        return None
    if len(args) not in {4, 6} or args[0] != "tar" or args[1] not in {"-cf", "-czf", "-cjf", "-cJf"}:
        return None
    archive = _artifact_workspace_path(args[2])
    base = "."
    if len(args) == 6:
        if args[3] != "-C":
            return None
        base = _artifact_workspace_path(args[4])
    source = _artifact_workspace_path(args[-1])
    if not archive or not base or not source:
        return None
    source = posixpath.normpath(posixpath.join(base, source))
    if _artifact_path_contains(source, archive):
        return None  # tar may warn or omit its own output when writing inside its input
    return archive, source


def _artifact_workspace_path(value: str) -> str | None:
    if value == ".":
        return "."
    value = (value[2:] if value.startswith("./") else value).rstrip("/")
    parts = value.split("/")
    if not all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) for part in parts):
        return None
    return value


def _artifact_path_contains(root: str, path: str) -> bool:
    return root == "." or path == root or path.startswith(root + "/")


def _detect_opt110_duplicate_artifact_content(
    parsed: list[tuple[str, dict, str]],
) -> list[tuple[str, str, Hit]]:
    hits: list[tuple[str, str, Hit]] = []
    reason = "the upload or transfer with only the consumed form has not been timed"
    for workflow, doc, raw in parsed:
        if _is_release_like(doc) or _opt110_tag_triggered(_opt110_on_events(doc)):
            continue
        for name, job in _jobs_from_doc(doc).items():
            if not isinstance(job, dict) or _opt110_job_ships(name, job):
                continue
            steps = _steps(job)
            for create, upload in zip(steps, steps[1:]):
                if not _uses(upload).lower().startswith("actions/upload-artifact@"):
                    continue
                if (create.get("if") or upload.get("if") or create.get("continue-on-error")
                        or create.get("working-directory")
                        or any(isinstance(scope.get("defaults"), dict)
                               and scope["defaults"].get("run") for scope in (doc, job))):
                    continue
                paths = upload.get("with")
                if not isinstance(paths, dict) or not isinstance(paths.get("path"), str):
                    continue
                roots = [_artifact_workspace_path(line.strip())
                         for line in paths["path"].splitlines() if line.strip()]
                tar = _literal_tar_inputs(_run(create))
                if not tar or not roots or any(root is None for root in roots):
                    continue
                archive, source = tar
                if not all(any(_artifact_path_contains(root, path) for root in roots)
                           for path in (archive, source)):
                    continue
                line = _line_of_in_job(raw, name, "upload-artifact") or 1
                hits.append(("OPT110", workflow, Hit(
                    line=line, affected_jobs=[name], match_text=archive,
                    evidence=(f"The upload includes both the archive `{archive}` and its source "
                              f"`{source}`. Confirm how downstream jobs, people and external "
                              "consumers use it, then upload only the form consumers read."),
                    facts={
                        "artifact_duplicate_content": True,
                        "title": "An artifact upload contains both an archive and its source",
                        "fix_strategy": "upload-only-the-consumed-artifact-form",
                        "runner_min_unsized_reason": reason,
                        "wall_clock_unsized_reason": reason,
                        "size_note": f"runner-minute effect: unsized ({reason})",
                    },
                )))
    return hits


def _detect_opt110_unused_artifacts(
        parsed: list[tuple[str, dict, str]],
        root: Path | None = None) -> list[tuple[str, str, Hit]]:
    uploads: list[dict[str, Any]] = []
    downloads: list[tuple[str, str]] = []
    release_blobs: list[str] = []
    unreadable_download = False

    for rel, doc, raw in parsed:
        release_like = _is_release_like(doc)
        on = _opt110_on_events(doc)
        producer_withheld = (release_like or _opt110_tag_triggered(on)
                             or _on_includes(on, ("workflow_call",)))
        for job_name, job in _jobs_from_doc(doc).items():
            if not isinstance(job, dict):
                continue
            job_uses = str(job.get("uses") or "")
            if job_uses and not job_uses.startswith("./"):
                return []  # an external reusable workflow may download anything
            job_withheld = producer_withheld or _opt110_job_ships(job_name, job)
            for step in _steps(job):
                uses = _uses(step).lower()
                values = step.get("with") if isinstance(step.get("with"), dict) else {}
                if _OPT110_ARTIFACT_API_RE.search(_opt110_step_blob(step)):
                    return []  # selects artifacts by run, not by literal name
                if uses.startswith("./") and _opt110_local_action_may_download(
                        root, _uses(step)):
                    return []
                if "actions/upload-artifact" in uses:
                    name, _ = _artifact_selector(step, upload=True)
                    if not name or _opt110_dynamic(name):
                        continue
                    paths = [
                        line.strip() for line in str(values.get("path") or "").splitlines()
                        if line.strip() and not line.lstrip().startswith("!")
                        and not _opt110_dynamic(line.strip())
                    ]
                    step_id = str(step.get("id") or "")
                    if (job_withheld or _opt110_upload_withheld(step, name, paths)
                            or (step_id and re.search(
                                rf"steps\.{re.escape(step_id)}\.outputs\.artifact",
                                raw))):
                        continue
                    line = (_line_of_in_job(raw, job_name, "upload-artifact")
                            or _line_of_in_job(raw, job_name, name) or 1)
                    uploads.append({
                        "workflow": rel,
                        "job": job_name,
                        "name": name,
                        "paths": paths,
                        "line": line,
                        "snippet": _block_lines(raw, line),
                    })
                    continue
                if "actions/download-artifact" in uses:
                    name, pattern = _artifact_selector(step, upload=False)
                    if _opt110_dynamic(name) or _opt110_dynamic(pattern):
                        unreadable_download = True
                    else:
                        downloads.append((name, pattern))
                elif "deploy-pages" in uses:
                    downloads.append((str(values.get("artifact_name") or "github-pages"), ""))
                elif "artifact" in uses and "upload" not in uses:
                    name = str(values.get("name") or "").strip()
                    if name and not _opt110_dynamic(name):
                        downloads.append((name, ""))
                    else:
                        unreadable_download = True
                shell_downloads, shell_unreadable = _opt110_gh_downloads(_run(step))
                downloads.extend(shell_downloads)
                unreadable_download = unreadable_download or shell_unreadable
                if release_like:
                    blob = _opt110_step_blob(step)
                    operation = "\n".join((
                        str(step.get("name") or ""), _uses(step), _run(step)))
                    if (_RELEASE_OP_RE.search(blob)
                            or _RELEASE_NAME_RE.search(operation)):
                        release_blobs.append(blob)

    if unreadable_download:
        return []

    hits: list[tuple[str, str, Hit]] = []
    for upload in uploads:
        name = str(upload["name"])
        if any(_artifact_selector_matches(name, dl_name, dl_pattern)
               for dl_name, dl_pattern in downloads):
            continue
        if any(path in blob for path in upload["paths"] for blob in release_blobs):
            continue
        job_name = str(upload["job"])
        hits.append(("OPT110", str(upload["workflow"]), Hit(
            line=int(upload["line"]),
            affected_jobs=[job_name],
            evidence=(
                f"job `{job_name}` uploads artifact `{name}`, but no workflow "
                "downloads that name and no release or deploy step references its "
                "uploaded path; a human or external API consumer is unverified outside "
                "this repository. Confirm retention and external consumers, then drop "
                "the upload or reuse it where another job rebuilds the same output "
                "(OPT14). Runner-minute effect: saving the upload step's measured "
                "compute; not sized until that step is timed."
            ),
            match_text=name,
            snippet=str(upload["snippet"]),
        )))
    return hits


_REPORT_ARTIFACT_RE = re.compile(
    r"(?:^|[\s./_-])(?:allure|coverage|junit|reports?|results?|"
    r"test[-_]?(?:reports?|results?))(?:$|[\s./_-])",
    re.IGNORECASE,
)


def _is_report_artifact(step: dict) -> bool:
    values = step.get("with") if isinstance(step.get("with"), dict) else {}
    paths = [
        line.strip() for line in str(values.get("path") or "").splitlines()
        if line.strip()
    ]
    path_is_report = [bool(_REPORT_ARTIFACT_RE.search(path)) for path in paths]
    if any(path_is_report):
        return all(path_is_report)
    identity = "\n".join((
        str(step.get("name") or ""),
        str(values.get("name") or ""),
    ))
    return _REPORT_ARTIFACT_RE.search(identity) is not None


def _jobs_with_build_handoff(jobs: dict[str, Any]) -> set[str]:
    producers: list[tuple[str, str]] = []
    for job_name, job in jobs.items():
        if not isinstance(job, dict) or not _MATRIX_SETUP_BUILD_RE.search(
                _job_run_blob(job)):
            continue
        for step in _steps(job):
            if "upload-artifact" not in _uses(step):
                continue
            if _is_report_artifact(step):
                continue
            upload_name, _ = _artifact_selector(step, upload=True)
            if upload_name:
                producers.append((job_name, upload_name))

    consumers: set[str] = set()
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        for step in _steps(job):
            if "download-artifact" not in _uses(step):
                continue
            download_name, download_pattern = _artifact_selector(step, upload=False)
            matched_producers = {
                producer for producer, upload_name in producers
                if producer != job_name and _artifact_selector_matches(
                    upload_name, download_name, download_pattern)
            }
            if matched_producers:
                consumers.add(job_name)
                break
    return consumers


def _opt14_setup_state(
    doc: dict,
) -> tuple[list[str], dict[str, int], dict[str, list[str]], set[str]]:
    setup_jobs: list[str] = []
    matrix_setup_legs: dict[str, int] = {}
    matrix_setup_repeated: dict[str, list[str]] = {}
    jobs = _jobs_from_doc(doc)
    handoff_jobs = _jobs_with_build_handoff(jobs)
    has_upload = has_download = False
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        steps = _steps(job)
        has_upload = has_upload or any(
            "upload-artifact" in _uses(step) for step in steps)
        has_download = has_download or any(
            "download-artifact" in _uses(step) for step in steps)
        has_checkout = any(_uses(s).startswith("actions/checkout") for s in steps)
        has_install = bool(_INSTALL_RE.search(_job_run_blob(job))) or any(
            _uses(s).startswith("actions/setup-node") and (s.get("with") or {}).get("cache")
            for s in steps)
        if has_checkout and has_install:
            setup_jobs.append(job_name)
            conditioned_steps = _steps_with_if(job)
            repeats_checkout = any(
                _uses(step).startswith("actions/checkout") and cond is None
                for step, cond in conditioned_steps)
            repeats_install = any(
                _INSTALL_RE.search(_run(step)) and cond is None
                for step, cond in conditioned_steps)
            repeats_build = any(
                _MATRIX_SETUP_BUILD_RE.search(_run(step)) and cond is None
                for step, cond in conditioned_steps)
            shard_legs = _matrix_shard_leg_count(job)
            if (shard_legs is not None and shard_legs >= 2 and repeats_checkout
                    and (repeats_install or repeats_build)):
                matrix_setup_legs[job_name] = shard_legs
                repeated = ["checkout"]
                if repeats_install:
                    repeated.append("install")
                if repeats_build:
                    repeated.append("build")
                matrix_setup_repeated[job_name] = repeated
    ordinary_setup_jobs = (
        set() if has_upload and has_download
        else set(_co_running(jobs, setup_jobs)))
    setup_jobs = sorted(
        ordinary_setup_jobs | (set(matrix_setup_legs) - handoff_jobs))
    return setup_jobs, matrix_setup_legs, matrix_setup_repeated, handoff_jobs


def _detect_opt14(doc: dict, raw: str) -> list[Hit]:
    setup_jobs, matrix_setup_legs, matrix_setup_repeated, _handoff_jobs = (
        _opt14_setup_state(doc))
    if len(setup_jobs) >= 2:
        evidence = (f"{len(setup_jobs)} jobs each run checkout + dependency "
                    f"install with no `actions/upload-artifact` / "
                    f"`download-artifact` handoff: {', '.join(setup_jobs)}")
        return [Hit(
            line=1,
            affected_jobs=setup_jobs,
            evidence=evidence,
            match_text="(workflow)",
            facts=({
                "matrix_setup_legs": {
                    job: count for job, count in matrix_setup_legs.items()
                    if job in setup_jobs},
                "matrix_setup_repeated": {
                    job: repeated for job, repeated in matrix_setup_repeated.items()
                    if job in setup_jobs},
            } if any(job in setup_jobs for job in matrix_setup_legs) else {}),
        )]
    return []



_OPT16_EXPENSIVE_RE = re.compile(
    r"\b(pnpm\s+(run\s+)?build|pnpm\s+(run\s+)?test|pnpm\s+install|"
    r"npm\s+run\s+build|npm\s+(ci|install)|yarn\s+(build|install)|"
    r"bun\s+install|turbo\s+run|tsc\b|make\b|cargo\s+(build|test)|"
    r"go\s+build|gradle\b|mvn\b|webpack|vite\s+build|next\s+build)\b", re.I)


_MANIFEST_MUTATION_RE = re.compile(
    r"changeset(s)?[ -]?(cli\s+)?version|npm\s+version|pnpm\s+version|"
    r"\bversion\b.*package\.json|git\s+(pull|merge|checkout|rebase)|"
    r"apply.*patch", re.I)


_OPT16_KNIP_VALUE_SELECTORS = {"--include", "--reporter", "--format", "--output"}
_OPT16_KNIP_BOOLEAN_SELECTORS = {
    "--binaries", "--class-members", "--dependencies", "--dev-dependencies",
    "--duplicates", "--enum-members", "--exports", "--files",
    "--include-entry-exports", "--namespace-members", "--ns-exports",
    "--ns-types", "--optional-peer-dependencies", "--types", "--unlisted",
    "--unresolved",
}


_OPT16_SHELL_OPERATORS = {"&&", "||", ";", "|", "&"}


def _opt16_analysis_signature(command: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    try:
        tokens = shlex.split(command, comments=True)
    except ValueError:
        return None
    tool_index = next((index for index, token in enumerate(tokens)
                       if re.fullmatch(r"knip(?:@[^\s]+)?", token)), None)
    if tool_index is None:
        return None

    scope: list[str] = []
    selectors: list[str] = []
    index = 0
    in_knip = False
    while index < len(tokens):
        token = tokens[index]
        name, equals, value = token.partition("=")
        if index == tool_index:
            in_knip = True
        elif token in _OPT16_SHELL_OPERATORS:
            in_knip = False
        if not in_knip or index == tool_index:
            scope.append(token)
            index += 1
            continue
        if name in {"--fix", "--fix-type", "--allow-remove-files"}:
            return None  # Knip rewrites the tree; later runs see other files.
        if token in {">", ">>"} and index + 1 < len(tokens):
            selectors.append(f"{token}{tokens[index + 1]}")  # report destination
            index += 2
            continue
        if name in _OPT16_KNIP_VALUE_SELECTORS:
            if equals:
                selectors.append(f"{name}={value}")
                index += 1
                continue
            if index + 1 >= len(tokens) or tokens[index + 1].startswith("-"):
                return None
            selectors.append(f"{name}={tokens[index + 1]}")
            index += 2
            continue
        if token in _OPT16_KNIP_BOOLEAN_SELECTORS:
            selectors.append(token)
            index += 1
            continue
        scope.append(token)
        index += 1
    if not selectors:
        return None
    return tuple(scope), tuple(selectors)


_OPT16_CONDITIONAL_RE = re.compile(r"\|\||(?:^|[\s;(])(?:if|elif|else|case|until|while)\b")


def _opt16_norm_dir(value: Any) -> str | None:
    import posixpath
    text = str(value or "").strip().replace("\\", "/")
    if "${{" in text or text.startswith(("/", "~")):
        return None
    text = posixpath.normpath(text) if text else ""
    if text == ".." or text.startswith("../"):
        return None
    return "" if text == "." else text


def _opt16_analysis_repeat_hit(job_name: str, job: dict, doc: dict, raw: str,
                               steps: list, mutation_idxs: set[int],
                               package_scripts: dict[str, Any] | None) -> Hit | None:
    import collect_runs as _cr  # lazy: the resolver lives with OPT82/OPT84

    tal = package_scripts if isinstance(package_scripts, dict) else {}
    scripts_by_dir = {str(k): v for k, v in (tal.get("package_scripts") or {}).items()
                      if isinstance(v, dict)}
    scripts_unreadable = frozenset(str(d) for d in
                                   (tal.get("package_scripts_unreadable") or []))
    walk_complete = tal.get("truncated") is False

    def _defaults_wd(owner: Any) -> Any:
        d = owner.get("defaults") if isinstance(owner, dict) else None
        r = d.get("run") if isinstance(d, dict) else None
        return r.get("working-directory") if isinstance(r, dict) else None

    default_wd = _defaults_wd(job)
    if default_wd is None:
        default_wd = _defaults_wd(doc)
    knip_in_scripts = any("knip" in str(body) for scripts in scripts_by_dir.values()
                          for body in scripts.values())
    groups: dict[tuple, list[tuple[int, str, tuple[str, ...]]]] = {}
    for i, step in enumerate(steps):
        if not isinstance(step, dict) or not isinstance(step.get("run"), str):
            continue
        run = re.sub(r"\\[ \t]*\r?\n[ \t]*", " ", step["run"])
        if "knip" not in run and not knip_in_scripts:
            continue
        wd = _opt16_norm_dir(step.get("working-directory", default_wd))
        if wd is None:
            continue
        res = _cr._resolve_run_leaves(run, wd, scripts_by_dir, scripts_unreadable,
                                      walk_complete=walk_complete)
        if any(u.get("kind") == "cd" for u in res.unresolved):
            continue  # the project scope after a directory change is unknown
        runs = []
        for leaf in res.leaves:
            if leaf.get("wd") is None:
                continue
            sig = _opt16_analysis_signature(shlex.join(leaf.get("tokens") or []))
            if sig is not None:
                runs.append((leaf, sig))
        if not runs:
            continue
        if len(runs) > 1:
            bodies = [run]
            for leaf, _sig in runs:
                eff = _cr._rl_effective_scripts(str(leaf.get("wd") or ""), scripts_by_dir,
                                                scripts_unreadable, walk_complete) or {}
                for link in leaf.get("chain") or []:
                    bodies.append(str(eff.get(str(link).split()[-1], "")))
            if any(_OPT16_CONDITIONAL_RE.search(b) for b in bodies):
                runs = runs[:1]
        step_if = str(step.get("if") or "")
        first_line = next((ln.strip() for ln in step["run"].splitlines() if ln.strip()), "")
        for leaf, (scope, selectors) in runs:
            groups.setdefault((scope, str(leaf.get("wd") or ""), step_if), []).append(
                (i, first_line, selectors))
    for (_scope, wd, _if), invocations in groups.items():
        selector_sets = {selectors for _i, _line, selectors in invocations}
        if len(invocations) < 2 or len(selector_sets) < 2:
            continue
        idxs = sorted({i for i, _line, _sel in invocations})
        if any(idxs[0] <= mi <= idxs[-1] for mi in mutation_idxs):
            continue
        where = (f"{len(idxs)} separate steps" if len(idxs) > 1
                 else "one step")
        wd_note = f" (working-directory `{wd}`)" if wd else ""
        return Hit(
            line=_line_of_in_job(raw, job_name, invocations[0][1]),
            affected_jobs=[job_name],
            evidence=(f"job `{job_name}` runs the same Knip analysis "
                      f"{len(invocations)} times in {where} with only report/include "
                      f"selectors changed{wd_note}; run it once and split or "
                      "filter the combined report, keeping each selection's "
                      "pass/fail policy"),
            match_text=job_name,
            facts={"opt16_analysis_repeat": {"tool": "knip", "runs": len(invocations),
                                             "steps": len(idxs)}},
        )
    return None


def _detect_opt16(doc: dict, raw: str,
                  package_scripts: dict[str, Any] | None = None) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        steps = _steps(job)
        mutation_idxs = {i for i, s in enumerate(steps)
                         if _MANIFEST_MUTATION_RE.search(_run(s))}
        key_to_steps: dict[tuple[str, str], list[int]] = {}
        for i, s in enumerate(steps):
            wd = str(s.get("working-directory") or "")
            seen_in_step: set[str] = set()
            for ln in _run(s).splitlines():
                c = ln.strip()
                if len(c) < 8 or not _OPT16_EXPENSIVE_RE.search(c):
                    continue
                if c in seen_in_step:
                    continue
                seen_in_step.add(c)
                key_to_steps.setdefault((c, wd), []).append(i)
        found = False
        for (cmd, wd), idxs in key_to_steps.items():
            if len(idxs) < 2:
                continue
            if any(idxs[0] <= mi <= idxs[-1] for mi in mutation_idxs):
                continue
            wd_note = f" (working-directory `{wd}`)" if wd else ""
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, cmd),
                affected_jobs=[job_name],
                evidence=(f"job `{job_name}` runs the same command in "
                          f"{len(idxs)} separate steps{wd_note}: `{cmd[:80]}`"),
                match_text=job_name,
            ))
            found = True
            break  # one finding per job is enough
        if found:
            continue

        hit = _opt16_analysis_repeat_hit(
            job_name, job, doc, raw, steps, mutation_idxs, package_scripts)
        if hit is not None:
            hits.append(hit)
    return hits



_COMPOSE_UP_ALL_RE = re.compile(
    r"docker(?:-|\s)compose\s+up((?:\s+(?:-{1,2}[\w=./-]+|\d+))*)\s*$",
    re.I | re.M)


def _detect_opt18(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        if _COMPOSE_UP_ALL_RE.search(_job_run_blob(job)):
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, "compose up"),
                affected_jobs=[job_name],
                evidence=(f"job `{job_name}` runs `docker compose up` with no "
                          f"service argument — starts every service even if the "
                          f"test needs one"),
                match_text=job_name,
            ))
    return hits




_OPT21_SETUP_USES_RE = re.compile(
    r"^(?:actions/checkout|actions/cache(?:/restore)?|[\w-][\w.-]*/setup-[\w.-]+|"
    r"[\w-][\w.-]*/action-setup)(?:@|$)", re.I)
_OPT21_SETUP_LINE_RE = re.compile(
    r"^(?:(?:python3?\s+-m\s+)?pip3?\s+install\b|npm\s+(?:ci|install)\b|"
    r"pnpm\s+install\b|yarn(?:\s+install)?\b(?!\s+\w)|bun\s+install\b|"
    r"uv\s+(?:sync|pip\s+install)\b|poetry\s+install\b|bundle\s+install\b|"
    r"go\s+mod\s+download\b|git\s+fetch\b|corepack\s+enable\b|"
    r"pre-commit\s+install\b|"
    r"echo\s.*>>\s*\"?\$\{?GITHUB_(?:OUTPUT|ENV|PATH)\b)", re.I)
_OPT21_CHECK_LINE_RE = re.compile(
    r"^(?:(?:uv\s+run|poetry\s+run|pipx\s+run|npx|pnpm\s+exec|yarn\s+exec|"
    r"bunx|python3?\s+-m)\s+(?:-{1,2}\w[\w-]*(?:=\S+|\s+[^-\s]\S*)?\s+)*)?"
    r"(?:pre-commit\s+run|prek\s+run|"
    r"uv\s+lock\s+--(?:check|locked)|poetry\s+(?:check|lock\s+--check)|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:lint|format[:-]check|fmt[:-]check|"
    r"check[:-]format|typecheck|type-check|check[:-]types|lint:\S+)(?![\w:.-])|"
    r"\S*scripts/lint(?![\w-])|"
    r"make\s+(?:lint|check-format|format-check|fmt-check)(?![\w:.-])|"
    r"eslint|ruff\s+(?:check|format\s+--check)|flake8|pylint|black\s+--check|"
    r"isort\s+(?:--check|-c)|prettier\s+(?:--check|-c)|mypy|pyright|"
    r"tsc\s+--noEmit|actionlint|shellcheck|yamllint|markdownlint\S*|"
    r"golangci-lint|gofmt\s+-l|cargo\s+fmt\b.*--check|cargo\s+clippy|"
    r"stylelint|biome\s+(?:check|lint|ci)|codespell|typos|"
    r"git\s+diff\s+--exit-code)\b", re.I)
_OPT21_GO_RUN_CHECK_RE = re.compile(
    r"^(?!.*(?:\|\||&&|[|;&`]|[$<>]\())"
    r"go\s+run\s+(?!(?:\./)?cmd/)\S+\.go\s+"
    r"(?:lint|check(?:[-:._][\w:.-]*)?)(?:\s+\S+)*\s*$", re.I)
_OPT21_CHECK_NAME_RE = re.compile(
    r"^(?:check(?!\s*-?\s*out)|verify|validate|lint|ensure|require|assert|audit)\b",
    re.I)
_OPT21_INLINE_SCRIPT_RE = re.compile(
    r"^(?:(?:uv\s+run|poetry\s+run|pipx\s+run)\s+(?:-{1,2}\w[\w-]*(?:=\S+|\s+[^-\s]\S*)?\s+)*)?"
    r"(?:python3?|node|ruby|perl)\s+(?:-\w+\s+)*-[ce]\s", re.I)
_OPT21_SHELL_CHECK_RE = re.compile(
    r"^(?:\[\[?\s.*\]\]?|test\s.*|"
    r"[A-Za-z_]\w*=(?:\"?\$\(git\s+(?:remote|rev-parse|show|diff)\b[^`$]*\)\"?|[^$`|&;]*)|"
    r"git\s+(?:remote|rev-parse|diff|status|ls-files)\b[^|]*|"
    r"git\s+show\s+\S+\s*\|\s*python3?(?:\s+-\w+)*\s+-)$")
_OPT21_EXIT_NONZERO_RE = re.compile(r"\s*\|\|\s*exit\s+[1-9]\d*\s*$")
_OPT21_CANNOT_FAIL_RE = re.compile(r"\|\|\s*(?:true\b|:(?!\S)|exit\s+0\b)")
_OPT21_NOT_A_GATE_RE = re.compile(
    r"\b(?:pytest|jest|vitest|mocha|playwright|cypress|tox|nox|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|build|e2e|deploy|publish|release)|"
    r"(?:cargo|go|dotnet|mvn|gradle|bazel|make)\s+(?:test|build|install|publish|"
    r"deploy|run|package)|gradlew|mvnw|python3?\s+-m\s+build|"
    r"docker\s+(?:build|push|compose)|buildx|twine|gh\s+release|kubectl|helm|"
    r"terraform\s+apply|serverless|vercel|netlify|wrangler|deploy|publish|"
    r"scripts/(?:build|test|deploy|release|publish))\b", re.I)
_OPT21_RUNS_REGARDLESS_RE = re.compile(r"\b(?:always|failure|cancelled)\s*\(", re.I)


def _opt21_run_lines(run: str) -> list[str]:
    out: list[str] = []
    for ln in run.splitlines():
        for part in re.split(r"&&|;", ln):
            part = part.strip()
            if part and not part.startswith("#") and not re.match(r"set\s+[-+]", part):
                out.append(part)
    return out


def _opt21_step_kind(step: dict) -> str:
    if step.get("continue-on-error") not in (None, False):
        return "other"
    uses = _uses(step)
    run = _run(step)
    if uses and not run:
        return "setup" if _OPT21_SETUP_USES_RE.match(uses) else "other"
    if not run or uses:
        return "other"
    if "shell" in step:
        return "other"
    if re.search(r"(?m)^\s*set\s+\+(?:e\b|o\s+errexit\b)", run):
        return "other"
    lines = _opt21_run_lines(run)
    work_lines = [ln for ln in lines if not _OPT21_GO_RUN_CHECK_RE.match(ln)]
    if (_OPT21_NOT_A_GATE_RE.search("\n".join(work_lines))
            or _OPT21_CANNOT_FAIL_RE.search(run)
            or "--exit-zero" in run):
        return "other"
    if (_OPT21_CHECK_NAME_RE.match(str(step.get("name") or "").strip())
            and _opt21_is_scripted_check(run)):
        return "check"
    if not lines:
        return "other"
    kinds = []
    for ln in lines:
        if "|" in ln:
            return "other"
        if _OPT21_CHECK_LINE_RE.match(ln) or _OPT21_GO_RUN_CHECK_RE.match(ln):
            kinds.append("check")
        elif _OPT21_SETUP_LINE_RE.match(ln):
            kinds.append("setup")
        else:
            return "other"
    return "check" if "check" in kinds else "setup"


def _opt21_is_scripted_check(run: str) -> bool:
    lines = [ln.strip() for ln in run.splitlines()]
    lines = [ln for ln in lines
             if ln and not ln.startswith("#") and not re.match(r"set\s+[-+]", ln)]
    if not lines:
        return False
    for ln in lines:
        if _OPT21_INLINE_SCRIPT_RE.match(ln):
            continue
        for part in _opt21_run_lines(_OPT21_EXIT_NONZERO_RE.sub("", ln)):
            if not (_OPT21_CHECK_LINE_RE.match(part)
                    or _OPT21_GO_RUN_CHECK_RE.match(part)
                    or _OPT21_SETUP_LINE_RE.match(part)
                    or _OPT21_SHELL_CHECK_RE.match(part)):
                return False
    return True


def _opt21_is_check_only_gate(job: Any) -> bool:
    if not isinstance(job, dict):
        return False
    if any(k in job for k in ("outputs", "services", "container", "environment",
                              "uses", "needs", "defaults")):
        return False
    if job.get("continue-on-error") not in (None, False):
        return False
    raw = job.get("steps")
    if not isinstance(raw, list) or any(
            not isinstance(s, dict) or "wait" in s or "cancel" in s for s in raw):
        return False
    if job_walk(job).malformed_groups:
        return False
    kinds = []
    for step, cond in _steps_with_if(job):
        kind = _opt21_step_kind(step)
        kinds.append("setup" if kind == "check" and cond else kind)
    return "other" not in kinds and "check" in kinds


def _detect_opt21(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    jobs = _jobs_from_doc(doc)
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        needs = job.get("needs")
        if isinstance(needs, str):
            needs = [needs]
        if not isinstance(needs, list) or not needs:
            continue
        try:
            job_text = yaml.safe_dump(job)
        except yaml.YAMLError:
            job_text = str(job)
        uses_outputs = bool(re.search(
            r"needs\.[\w-]+|needs\[\s*['\"][\w.-]+['\"]\s*\]|"
            r"(?:to|from)JSON\(\s*needs\s*\)|alls-green", job_text))
        downloads = any("download-artifact" in _uses(s) for s in _steps(job))
        cheap_gate = (
            not _OPT21_RUNS_REGARDLESS_RE.search(str(job.get("if") or ""))
            and all(_opt21_is_check_only_gate(jobs.get(str(n))) for n in needs))
        if cheap_gate and not uses_outputs and not downloads:
            logger.debug("OPT21 not flagged: job %s needs only check-only gates %s",
                         job_name, needs)
        if not uses_outputs and not downloads and not cheap_gate:
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, "needs:"),
                affected_jobs=[job_name],
                evidence=(f"job `{job_name}` declares `needs: {needs}` but "
                          f"references no `needs.*.outputs` and downloads no "
                          f"artifact from them — verify the dependency isn't a "
                          f"required gate before removing"),
                match_text=job_name,
                facts={"opt21_needs": [str(need) for need in needs]},
            ))
    return hits



def _detect_opt27(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        n = sum(1 for s in _steps(job) if _uses(s).startswith("actions/setup-node"))
        if n > 1:
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, "actions/setup-node"),
                affected_jobs=[job_name],
                evidence=f"job `{job_name}` calls `actions/setup-node` {n} times",
                match_text=job_name,
            ))
    return hits



_MERGE_GROUP_REF_RE = re.compile(r"merge_group|github\.event_name", re.I)


def _detect_opt29(doc: dict, raw: str) -> list[Hit]:
    on = doc.get("on") or doc.get(True)
    if not _on_includes(on, ("merge_group",)):
        return []
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict) or "if" in job:
            continue
        step_skips = any(
            cond is not None and _MERGE_GROUP_REF_RE.search(cond)
            for _s, cond in _steps_with_if(job))
        if step_skips:
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, f"{job_name}:"),
                affected_jobs=[job_name],
                evidence=(f"job `{job_name}` skips steps on `merge_group` via "
                          f"step-level `if:` but has no job-level `if:` — the "
                          f"runner is still provisioned"),
                match_text=job_name,
            ))
    return hits



_COMMENT_BODY_GUARD_RE = re.compile(
    r"github\.event\.comment\.body|context\.payload\.comment\.body", re.I)
_COMMENT_AUTHOR_GUARD_RE = re.compile(
    r"github\.(?:event\.(?:comment\.(?:user(?:\.(?:login|type))?|author_association)|"
    r"sender(?:\.(?:login|type))?)|(?:triggering_)?actor)|"
    r"context\.(?:payload\.(?:comment\.(?:user(?:\.(?:login|type))?|author_association)|"
    r"sender(?:\.(?:login|type))?)|actor)", re.I)
_COMMENT_EARLY_RETURN_RE = re.compile(
    r"\bif\b(?:(?!\b(?:await|else)\b)[\s\S]){0,300}?"
    r"(?:\breturn\b|\bexit\s+0\b|\bprocess\.exit\s*\(\s*0\s*\))",
    re.I,
)


def _comment_guard_dimensions(text: str) -> set[str]:
    dimensions: set[str] = set()
    if _COMMENT_BODY_GUARD_RE.search(text):
        dimensions.add("body")
    if _COMMENT_AUTHOR_GUARD_RE.search(text):
        dimensions.add("author")
    return dimensions


_COMMENT_ALIAS_RE = re.compile(
    r"(?:\b(?:const|let|var)\s+)?\b([A-Za-z_$][\w$]*)\s*=\s*[\"']?(?:\$\{\{\s*)?"
    r"((?:github\.|context\.)[\w.]+)")


def _opt108_rejection_dimensions(script: str, env: dict) -> set[str]:
    aliases: dict[str, set[str]] = {}
    for name, value in (env or {}).items():
        dims = _comment_guard_dimensions(str(value))
        if dims:
            aliases[str(name)] = dims
            aliases[f"process.env.{name}"] = dims
    for m in _COMMENT_ALIAS_RE.finditer(script):
        dims = _comment_guard_dimensions(m.group(2))
        if dims:
            aliases[m.group(1)] = dims
    dimensions: set[str] = set()
    for m in _COMMENT_EARLY_RETURN_RE.finditer(script):
        text = m.group(0)
        dimensions.update(_comment_guard_dimensions(text))
        for name, dims in aliases.items():
            if re.search(r"(?<![\w$.])\$?\{?" + re.escape(name) + r"(?![\w$])", text):
                dimensions.update(dims)
    return dimensions


def _opt108_setup_only(step: dict) -> bool:
    uses, run = _uses(step), _run(step)
    if uses and not run:
        return bool(_OPT21_SETUP_USES_RE.match(uses))
    if run and not uses:
        commands = _opt21_run_lines(run)
        return bool(commands) and all(
            "|" not in command and _OPT21_SETUP_LINE_RE.match(command)
            for command in commands
        )
    return False


def _detect_opt108(doc: dict, raw: str) -> list[Hit]:
    on = doc.get("on") or doc.get(True)
    if not _on_includes(on, ("issue_comment", "pull_request_review_comment")):
        return []
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        job_if = str(job.get("if") or "")
        job_dimensions = _comment_guard_dimensions(job_if)
        step_dimensions: list[set[str]] = []
        for step, step_if in _steps_with_if(job):
            dimensions: set[str] = set()
            if step_if:
                dimensions.update(_comment_guard_dimensions(step_if))
            with_values = step.get("with") if isinstance(step.get("with"), dict) else {}
            script = "\n".join((_run(step), str(with_values.get("script") or "")))
            step_env = step.get("env") if isinstance(step.get("env"), dict) else {}
            dimensions.update(_opt108_rejection_dimensions(script, step_env))
            if (_run(step) or _uses(step)) and (
                    dimensions or not _opt108_setup_only(step)):
                step_dimensions.append(dimensions)
        inner_dimensions = (
            set.intersection(*step_dimensions)
            if step_dimensions and all(step_dimensions)
            else set()
        )
        if not inner_dimensions or inner_dimensions.issubset(job_dimensions):
            continue
        line = _line_of_in_job(raw, job_name, f"{job_name}:")
        hits.append(Hit(
            line=line,
            affected_jobs=[job_name],
            evidence=(
                f"comment-triggered job `{job_name}` filters comment body or author "
                "only inside a step and has no equivalent job-level `if:`; move the "
                "same admission condition to the job while preserving every accepted "
                "command and actor. Runner-minute effect: saving the affected job's "
                "measured compute on rejected comments; not sized until matching short "
                "successful runs confirm the rejected share."
            ),
            match_text=job_name,
            snippet=_block_lines(raw, line),
        ))
    return hits



_OPT111_REVIEW_USES_RE = re.compile(
    r"(?:^|/)(?:[^/@]*-)?(?:code[-_]?review(?:er)?|pr[-_]?review|pull[-_]?request[-_]?review|"
    r"reviewer|ai[-_]?pr[-_]?reviewer)(?:[-_/]|@|$)|"
    r"(?:coderabbit|greptile|claude-code-action|pr-agent)",
    re.I,
)
_OPT111_NOT_A_REVIEW_USES_RE = re.compile(
    r"assign|lottery|remind|request[-_]?review|notif|label", re.I)
_OPT111_REVIEW_RUN_RE = re.compile(
    r"\bgh\s+pr\s+review\b|/pulls?/[^\s]+/reviews?\b|"
    r"\b(?:create|submit|publish|post)[-_ ]?(?:pull[-_ ]request|pr|code)?[-_ ]?review\b",
    re.I,
)
_OPT111_APPROVE_RE = re.compile(
    r"gh\s+pr\s+review\b[^\n]*\s(?:--approve|-a)\b|"
    r"\bevent\b\W{0,4}\s*[=:]\s*['\"]?APPROVE\b",
    re.I,
)
_OPT111_NON_APPROVE_EVENT_RE = re.compile(
    r"\bREQUEST_CHANGES\b|\bevent\b\W{0,4}\s*[=:]\s*['\"]?COMMENT\b|"
    r"gh\s+pr\s+review\b[^\n]*\s(?:--comment|-c|--request-changes|-r)\b",
    re.I,
)
_OPT111_REST_WRITE_RE = re.compile(
    r"(?:-X|--method)[\s=]*['\"]?POST\b|\s(?:-[fF]|--(?:raw-)?field|--input|-d|--data)[\s=]",
    re.I,
)
_OPT111_QUIET_RE = re.compile(
    r"\b(?:quiet[-_ ]?(?:period|window)|debounc(?:e|ed|ing)|"
    r"wait[-_ ]?(?:for[-_ ])?(?:quiet|settled|stable)[-_ ]?(?:head|push|window)?)\b",
    re.I,
)
_OPT111_SLEEP_RE = re.compile(r"(?:^|[;&|]\s*)sleep\s+(\d+)([smh]?)\b", re.I | re.M)
_OPT111_ACTION_EQ_RE = re.compile(
    r"github\.event\.action\s*==\s*['\"]([a-z_]+)['\"]|"
    r"['\"]([a-z_]+)['\"]\s*==\s*github\.event\.action",
    re.I,
)
_OPT111_ACTION_NE_SYNC_RE = re.compile(
    r"github\.event\.action\s*!=\s*['\"]synchronize['\"]|"
    r"['\"]synchronize['\"]\s*!=\s*github\.event\.action",
    re.I,
)
_OPT111_EVENT_EQ_RE = re.compile(
    r"github\.event_name\s*==\s*['\"]([a-z_]+)['\"]|"
    r"['\"]([a-z_]+)['\"]\s*==\s*github\.event_name",
    re.I,
)


def _opt111_workflow_synchronizes(on: Any) -> bool:
    if not _on_includes(on, ("pull_request",)):
        return False
    if not isinstance(on, dict):
        return True
    cfg = on.get("pull_request")
    if not isinstance(cfg, dict) or "types" not in cfg:
        return True
    types = cfg.get("types")
    values = {types} if isinstance(types, str) else set(types or [])
    return "synchronize" in values


_OPT111_EXPLICIT_OR_GATE_RE = re.compile(
    r"github\.event\.(?:comment|review|issue|label|inputs)\b|"
    r"(?<![\w.])(?:inputs|steps|needs)\.",
    re.I,
)


def _opt111_job_synchronizes(job: dict) -> bool:
    condition = job.get("if")
    if condition is None or isinstance(condition, bool):
        return condition is not False
    if not isinstance(condition, str):
        return False
    if _OPT111_EXPLICIT_OR_GATE_RE.search(condition):
        return False
    if "github.event_name" in condition:
        events = {
            (match.group(1) or match.group(2) or "").lower()
            for match in _OPT111_EVENT_EQ_RE.finditer(condition)
        }
        if "pull_request" not in events:
            return False
    if "github.event.action" not in condition:
        return True
    if _OPT111_ACTION_NE_SYNC_RE.search(condition):
        return False
    actions = {
        (match.group(1) or match.group(2) or "").lower()
        for match in _OPT111_ACTION_EQ_RE.finditer(condition)
    }
    return "synchronize" in actions


def _opt111_review_step(step: dict) -> bool:
    uses = _uses(step)
    run = _run(step)
    with_values = step.get("with") if isinstance(step.get("with"), dict) else {}
    script = str(with_values.get("script") or "")
    if uses:
        action = uses.split("@", 1)[0]
        if (_OPT111_REVIEW_USES_RE.search(uses)
                and not _OPT111_NOT_A_REVIEW_USES_RE.search(action)):
            return True
    text = "\n".join((run, script))
    if _OPT111_APPROVE_RE.search(text) and not _OPT111_NON_APPROVE_EVENT_RE.search(text):
        return False
    return any(
        _opt111_review_command(line) for line in _opt111_logical_lines(text)
    )


def _opt111_logical_lines(text: str) -> list[str]:
    return re.sub(r"\\\n\s*", " ", text).splitlines()


def _opt111_review_command(line: str) -> bool:
    match = _OPT111_REVIEW_RUN_RE.search(line)
    if not match or _OPT111_APPROVE_RE.search(line):
        return False
    if match.group(0).lower().startswith("/pull"):
        return bool(_OPT111_REST_WRITE_RE.search(line))
    return True


def _opt111_quiet_step(step: dict) -> bool:
    text = "\n".join((str(step.get("name") or ""), _uses(step), _run(step)))
    if _OPT111_QUIET_RE.search(text):
        return True
    for match in _OPT111_SLEEP_RE.finditer(_run(step)):
        value = int(match.group(1))
        unit = match.group(2).lower()
        seconds = value * (3600 if unit == "h" else 60 if unit == "m" else 1)
        if seconds >= 60:
            return True
    return False


def _opt111_upstream_quiet(jobs: dict, job: dict) -> bool:
    seen: set[str] = set()
    pending = list(_opt111_needs(job))
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        upstream = jobs.get(name)
        if not isinstance(upstream, dict):
            continue
        label = f"{name} {upstream.get('name') or ''}"
        if _OPT111_QUIET_RE.search(label) or any(
                _opt111_quiet_step(step) for step in _steps(upstream)):
            return True
        pending.extend(_opt111_needs(upstream))
    return False


def _opt111_needs(job: dict) -> list[str]:
    needs = job.get("needs")
    if isinstance(needs, str):
        return [needs]
    if isinstance(needs, list):
        return [n for n in needs if isinstance(n, str)]
    return []


def _detect_opt111(doc: dict, raw: str) -> list[Hit]:
    on = doc.get("on") or doc.get(True)
    if not _opt111_workflow_synchronizes(on):
        return []
    hits: list[Hit] = []
    jobs = _jobs_from_doc(doc)
    for job_name, job in jobs.items():
        if not isinstance(job, dict) or not _opt111_job_synchronizes(job):
            continue
        if _opt111_upstream_quiet(jobs, job):
            continue
        steps = _steps(job)
        review_indexes = [
            i for i, step in enumerate(steps)
            if _opt111_review_step(step) and _opt111_job_synchronizes(step)
        ]
        if not review_indexes:
            continue
        first_review = min(review_indexes)
        if any(_opt111_quiet_step(step) for step in steps[:first_review]):
            continue
        line = _line_of_in_job(raw, job_name, f"{job_name}:")
        hits.append(Hit(
            line=line,
            affected_jobs=[job_name],
            evidence=(
                f"automated review job `{job_name}` runs on pull-request `synchronize` "
                "without a quiet window, so fix-up pushes can re-review the whole pull "
                "request. Review once on open or ready-for-review, debounce head updates "
                "outside the runner, or require an explicit re-review command while "
                "preserving the current review policy. Runner-minute effect: saving the "
                "review job's measured compute on superseded automatic re-reviews; "
                "runner-minute saving: unsized (static finding: the scan samples none of "
                "the review job's runs, so neither the count of superseded automatic "
                "reviews nor their billed minutes is measured)."
            ),
            match_text=job_name,
            snippet=_block_lines(raw, line),
        ))
    return hits



_OPT109_HEALTHY_TERMS = frozenset({"always()", "!cancelled()"})
_OPT109_FAILURE_GATE_RE = re.compile(
    r"(?<!!)\bfailure\s*\(\s*\)|(?<!!)\bcancelled\s*\(\s*\)|"
    r"(?<!!)contains\s*\(\s*needs\.\*\.result\s*,\s*['\"](?:failure|cancelled)['\"]\s*\)|"
    r"\.result\s*==\s*['\"](?:failure|cancelled)['\"]",
    re.I,
)
_OPT109_MUTATION_RE = re.compile(
    r"--edit-last|--delete|\b(?:delete|edit|update|minimi[sz]e|hide|clear|remove|"
    r"resolve)\w*\b",
    re.I,
)
_OPT109_STATUS_FN_RE = re.compile(r"\b(?:always|cancelled|failure)\s*\(\s*\)", re.I)
_OPT109_SCRIPT_WORD_RE = re.compile(r"(?:report|summar|comment|notif)", re.I)
_OPT109_REPORT_USES_RE = re.compile(
    r"(?:comment|notify|notification|slack|discord|teams|report|summary)", re.I)
_OPT109_REPORT_LINE_RES = (
    re.compile(r"^(?:echo|printf|cat|tee)\b", re.I),
    re.compile(r"^[{}](?:\s*>>?\s*\"?\$\{?GITHUB_STEP_SUMMARY\}?\"?)?$"),
    re.compile(r"^gh\s+(?:pr|issue)\s+comment\b", re.I),
    re.compile(r"^curl\b.*(?:hooks\.slack\.com|discord(?:app)?\.com/api/webhooks|"
               r"\$\{?\w*WEBHOOK\w*\}?)", re.I),
    re.compile(r"^(?:if|elif)\s+\[\[?\s.*\]\]?$|^(?:then|else|fi|exit\s+0)$"),
)
_OPT109_SCRIPT_RE = re.compile(
    r"^(?:(?:node|python3?|bash|sh|bun|deno\s+run|npx\s+tsx|tsx|ruby|pwsh)\s+)?"
    r"(\.{0,2}/?[\w./-]+\.(?:m?js|cjs|ts|py|sh|rb|ps1))(?:\s|$)",
    re.I,
)
_OPT109_ASSIGN_RE = re.compile(r"^(?:export\s+)?[A-Za-z_]\w*=")


def _opt109_needs(job: dict) -> set[str]:
    if not isinstance(job, dict):
        return set()
    needs = job.get("needs")
    if isinstance(needs, str):
        return {needs}
    if isinstance(needs, list):
        return {str(item) for item in needs if isinstance(item, str)}
    return set()


def _opt109_condition_terms(condition: str) -> list[str] | None:
    text = condition.strip()
    wrapped = re.fullmatch(r"\$\{\{(.*)\}\}", text, re.S)
    if wrapped:
        text = wrapped.group(1)
    text = re.sub(r"\s+", "", text).lower()
    if not text or "||" in text:
        return None
    return text.split("&&")


def _opt109_runs_on_healthy(condition: str) -> bool:
    terms = _opt109_condition_terms(condition)
    return bool(terms) and "always()" in terms and set(terms) <= _OPT109_HEALTHY_TERMS


def _opt109_shell_lines(run: str) -> list[str]:
    kept: list[str] = []
    terminator = None
    for line in run.splitlines():
        if terminator is not None:
            if line.strip() == terminator:
                terminator = None
            continue
        opened = re.search(r"<<-?\s*['\"]?(\w+)['\"]?", line)
        if opened:
            terminator = opened.group(1)
        kept.append(line)
    return _opt21_run_lines("\n".join(kept))


def _opt109_report_line(command: str) -> bool:
    if "$(" in command or "`" in command:
        return False
    if any(regex.search(command) for regex in _OPT109_REPORT_LINE_RES):
        return True
    if _OPT109_ASSIGN_RE.match(command):
        return True
    script = _OPT109_SCRIPT_RE.match(command)
    return bool(script and _OPT109_SCRIPT_WORD_RE.search(script.group(1).rsplit("/", 1)[-1]))


def _opt109_report_step(step: dict) -> bool:
    uses, run = _uses(step), _run(step)
    with_values = step.get("with") if isinstance(step.get("with"), dict) else {}
    text = "\n".join([run, *(str(v) for v in with_values.values())])
    if _OPT109_MUTATION_RE.search(text):
        return False
    if run and not uses:
        commands = _opt109_shell_lines(run)
        return bool(commands) and all(_opt109_report_line(c) for c in commands)
    if uses and not run:
        if re.match(r"actions/github-script(?:@|$)", uses, re.I):
            script = str(with_values.get("script") or "")
            calls = re.findall(r"\.(\w+)\s*\(", script)
            return (bool(re.search(r"\bcreateComment\b|\bcore\.summary\b", script))
                    and all(c in {"createComment", "addRaw", "addHeading", "addTable",
                                  "addList", "addLink", "write", "info", "warning",
                                  "error", "notice", "join", "map", "filter",
                                  "stringify"} for c in calls))
        return bool(_OPT109_REPORT_USES_RE.search(uses))
    return False


def _opt109_closure(start: str, edges: dict[str, set[str]]) -> set[str]:
    seen: set[str] = set()
    stack = list(edges.get(start, ()))
    while stack:
        name = stack.pop()
        if name not in seen:
            seen.add(name)
            stack.extend(edges.get(name, ()))
    return seen


def _opt109_gate_advice(reporter: str, gates: list[str], jobs: dict) -> str:
    if not gates:
        return (
            "Any required aggregate gate that later reads this job must accept "
            f"`needs.{reporter}.result` of `success` or `skipped`; every workload "
            "check must be `success`."
        )
    named = ", ".join(f"`{g}`" for g in gates)
    guarded = all(
        _OPT109_STATUS_FN_RE.search(str((jobs.get(g) or {}).get("if") or "")) for g in gates)
    reads_success = []
    for gate in gates:
        job = jobs.get(gate) or {}
        text = "\n".join([str(job.get("if") or ""),
                          *(_run(step) for step in _steps(job))])
        if re.search(r"(?:==|!=|=)\s*['\"]?(?:success|skipped)\b|"
                     r"contains\s*\(\s*needs\.\*\.result\s*,\s*['\"]skipped", text, re.I):
            reads_success.append(f"`{gate}`")
    advice = (
        f"{named} needs this reporter: {'keep' if guarded else 'add'} `if: always()` "
        "on it (without a status function a skipped need skips the gate, and a "
        "skipped job reports success to a required check), accept "
        f"`needs.{reporter}.result` of `success` or `skipped`, and require "
        "every workload check to be `success` (for example fail when "
        "`contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')`, "
        "which a skipped reporter passes)."
    )
    if reads_success:
        advice += (f" {', '.join(reads_success)} currently compares a result against "
                   "`success` or `skipped`; change that comparison for the reporter.")
    return advice


