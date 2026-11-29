"""ci-secure emits repository-relative POSIX paths, even on Windows.

``str(path.relative_to(root))`` uses the OS separator, so a scan on Windows
recorded ``.github\\workflows\\x.yml`` in findings, coverage gaps, pins and
config-fact evidence. GitHub API paths and the report use ``/``, so those
values mis-matched as dedupe keys and rendered with Windows separators. Same
bug class as ci-speedup / ci-score in #496 (#506).

The test simulates Windows by making ``Path.relative_to`` hand back a
``PureWindowsPath`` for files the scan reads under the audited root, then
asserts nothing the scan emits carries a backslash.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path, PureWindowsPath

import pytest

_SKILL = Path(__file__).resolve().parents[1]
_TESTS_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, _TESTS_DIR)
try:
    from _scan_import import load_scan  # noqa: E402
finally:
    try:
        sys.path.remove(_TESTS_DIR)
    except ValueError:                          # pragma: no cover - defensive
        pass

pytest.importorskip("yaml")
scan = load_scan()

_PIN = "b4ffde65f46336ab88eb53be808477a3936bae11"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


def test_scan_emits_posix_paths_when_relative_to_uses_windows_separators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(tmp_path, ".github/workflows/triage.yml", (
        "on:\n"
        "  pull_request_target:\n"
        "jobs:\n"
        "  triage:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        f"      - uses: actions/checkout@{_PIN}\n"
        '      - run: echo "${{ github.event.pull_request.title }}"\n'
    ))
    _write(tmp_path, ".github/workflows/broken.yml", "on: push\nmatrix: [a, b\n")
    _write(tmp_path, ".github/CODEOWNERS", "*.md @docs\n")

    root = tmp_path.resolve()
    workflows = root / ".github"
    relative_to = Path.relative_to

    def windows_relative_to(path, base, *args, **kwargs):
        relative = relative_to(path, base, *args, **kwargs)
        if len(relative.parts) > 1 and workflows in Path(path).resolve().parents:
            return PureWindowsPath(*relative.parts)
        return relative

    monkeypatch.setattr(Path, "relative_to", windows_relative_to)
    catalog = scan.load_catalog(_SKILL / "references" / "security-patterns.md")
    result = scan.scan(catalog, tmp_path)

    triage = ".github/workflows/triage.yml"
    assert any(f.get("workflow_file") == triage for f in result["findings"])
    gaps = {g["workflow_file"] for g in result.get("scan_incomplete", [])}
    assert ".github/workflows/broken.yml" in gaps

    leaked = sorted({s for s in _strings(result)
                     if ".github\\" in s or "workflows\\" in s})
    assert leaked == [], json.dumps(leaked[:5], indent=2)
