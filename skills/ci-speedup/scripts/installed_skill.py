"""Local install inventory and release label. Never open an unexpected path."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import NamedTuple


MANIFEST_NAME = "install-manifest.json"
MANIFEST_FILES = "files"
_COPY_EXCLUSIONS = frozenset({".git", "__pycache__", "__pypackages__"})
# Folder metadata Finder and Explorer write into any directory a user browses.
# They are never skill files, so they are no sign of an older version.
_OS_METADATA = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})
_UNRELEASED = "+unreleased"
# The inventory covers only where a stale file can be run or read as guidance:
# the skill's top-level files plus these directories. tests/ (and its fixtures)
# is left out on purpose; a stale test file is inert in an install.
_INVENTORY_DIRS = frozenset({"scripts", "references", "evals"})
_FRAGMENT = re.compile(r"[a-z0-9_-]+\.(?:added|changed|fixed|removed)\.md")
_VERSION = r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|v?[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?)"
_HEADING = re.compile(rf"^## +(?:\[({_VERSION})\]|({_VERSION}))(?=\s|$)", re.M)
DETECTOR_DIRECTORY = "scripts/detectors/"
PATTERN_DIRECTORY = "references/patterns/"
_PATTERN_DOC = re.compile(r"opt([1-9]\d*)-[a-z0-9][a-z0-9_-]*\.md")
_DETECTOR_MODULE = re.compile(r"opt([1-9]\d*)_[a-z0-9_]+\.py")
_INDEXED_PATTERN = re.compile(r"^- OPT([1-9]\d*) — ", re.M)
_RETIRED_PATTERN = re.compile(r"^status:\s*(?:cut|removed)\s*$", re.M)
# The one detector module a pattern doc lets the loader import. Nothing else
# under scripts/detectors/ is imported, so an old module left by an upgrade or
# a stray file stays inert and is reported as extra.
_DECLARED_MODULE = re.compile(r"^detector_module:\s*(opt([1-9]\d*)_[a-z0-9_]+)\s*$", re.M)


class PatternDocument(NamedTuple):
    name: str
    active: bool
    module: str | None = None


def inventory_path(path: PurePosixPath) -> bool:
    """Whether the path belongs to the durable installer inventory."""
    if _COPY_EXCLUSIONS.intersection(path.parts) or path.name in _OS_METADATA:
        return False
    return len(path.parts) == 1 or path.parts[0] in _INVENTORY_DIRS


def _read_metadata(path: Path) -> str | None:
    try:
        if not path.is_symlink() and path.is_file():
            return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        pass
    return None


def inventory_entry(path: PurePosixPath) -> str:
    """Group independently shipped pattern files without hiding other paths."""
    parent = path.parent.as_posix() + "/"
    if parent == DETECTOR_DIRECTORY and (
            path.name == "__init__.py" or _DETECTOR_MODULE.fullmatch(path.name)):
        return parent
    if parent == PATTERN_DIRECTORY and _PATTERN_DOC.fullmatch(path.name):
        return parent
    return path.as_posix()


def indexed_pattern_files(root: Path) -> dict[str, PatternDocument]:
    directory = root / PATTERN_DIRECTORY
    if directory.is_symlink():
        return {}
    index = _read_metadata(directory / "INDEX.md") or ""
    indexed = set(_INDEXED_PATTERN.findall(index))
    files: dict[str, list[PatternDocument]] = {}
    for path in directory.glob("opt*.md"):
        match = _PATTERN_DOC.fullmatch(path.name)
        if match and match[1] in indexed and not path.is_symlink() and path.is_file():
            text = _read_metadata(path)
            frontmatter = text.split("\n---\n", 1)[0] if text else ""
            active = frontmatter.startswith("---\n") and not _RETIRED_PATTERN.search(frontmatter)
            declared = _DECLARED_MODULE.search(frontmatter)
            module = declared[1] if declared and declared[2] == match[1] else None
            files.setdefault(match[1], []).append(PatternDocument(path.name, active, module))
    return {pid: docs[0] for pid, docs in files.items() if len(docs) == 1}


def inventory_covers(path: PurePosixPath, entries: set[str],
                     patterns: dict[str, PatternDocument], *, is_link: bool = False) -> bool:
    if path.as_posix() in entries:
        return True
    entry = inventory_entry(path)
    if is_link or entry not in entries:
        return False
    if entry == DETECTOR_DIRECTORY:
        if path.name == "__init__.py":
            return True
        match = _DETECTOR_MODULE.fullmatch(path.name)
        doc = patterns.get(match[1]) if match else None
        return bool(doc and doc.active and doc.module == path.stem)
    if entry == PATTERN_DIRECTORY:
        match = _PATTERN_DOC.fullmatch(path.name)
        doc = patterns.get(match[1]) if match else None
        return bool(doc and doc.name == path.name)
    return False


def has_extra_files(root: Path) -> bool:
    """Compare installed path names only, without following directory links."""
    try:
        expected = json.loads(_read_metadata(root / MANIFEST_NAME) or "{}").get(
            MANIFEST_FILES)
    except (AttributeError, ValueError):
        return False
    # An unreadable or malformed inventory says nothing about extra files: stay quiet.
    if not isinstance(expected, list) or not expected or not all(
            isinstance(name, str) and name for name in expected):
        return False
    known = set(expected)
    patterns = indexed_pattern_files(root) if known & {
        DETECTOR_DIRECTORY, PATTERN_DIRECTORY} else {}
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if name not in _COPY_EXCLUSIONS]
        current = Path(directory)
        links = [name for name in dirs if (current / name).is_symlink()]
        for name in files + links:
            file = current / name
            path = PurePosixPath(file.relative_to(root).as_posix())
            if inventory_path(path) and not inventory_covers(
                    path, known, patterns, is_link=file.is_symlink()):
                return True
    return False


def latest_release(root: Path) -> str | None:
    """The newest dated or versioned release heading, ignoring Unreleased.

    An install taken between releases carries changes newer than that heading
    (bullets under ``## [Unreleased]`` or pending ``changelog.d`` fragments), so
    the label then ends in ``+unreleased`` instead of naming the release alone.
    """
    text = _read_metadata(root / "CHANGELOG.md") or ""
    heading = _HEADING.search(text)
    if not heading:
        return None
    label = heading[1] or heading[2]
    pending = re.search(r"^\s*[-*] ", text[:heading.start()], re.M) is not None
    if not pending:
        try:
            pending = any(_FRAGMENT.fullmatch(entry.name) and entry.is_file()
                          and not entry.is_symlink()
                          for entry in (root / "changelog.d").iterdir())
        except OSError:
            pending = False
    return label + _UNRELEASED if pending else label


def release_suffix(label: object) -> str:
    """Only render a release identifier, never arbitrary artifact text."""
    if not isinstance(label, str):
        return ""
    base, unreleased = (label[:-len(_UNRELEASED)], True) if label.endswith(
        _UNRELEASED) else (label, False)
    if re.fullmatch(_VERSION, base):
        return f" · latest release `{base}`" + (" plus unreleased changes" if unreleased else "")
    return ""
