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
from types import SimpleNamespace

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


def _triage_workflow(root: Path) -> None:
    _write(root, ".github/workflows/triage.yml", (
        "on:\n"
        "  pull_request_target:\n"
        "jobs:\n"
        "  triage:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        f"      - uses: actions/checkout@{_PIN}\n"
        '      - run: echo "${{ github.event.pull_request.title }}"\n'
    ))


@pytest.fixture
def windows_relative_to(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``Path.relative_to`` returns a ``PureWindowsPath`` under ``.github/``."""
    workflows = tmp_path.resolve() / ".github"
    relative_to = Path.relative_to

    def patched(path, base, *args, **kwargs):
        relative = relative_to(path, base, *args, **kwargs)
        if len(relative.parts) > 1 and workflows in Path(path).resolve().parents:
            return PureWindowsPath(*relative.parts)
        return relative

    monkeypatch.setattr(Path, "relative_to", patched)


def test_scan_emits_posix_paths_when_relative_to_uses_windows_separators(
    tmp_path: Path, windows_relative_to: None,
) -> None:
    _triage_workflow(tmp_path)
    _write(tmp_path, ".github/workflows/broken.yml", "on: push\nmatrix: [a, b\n")
    _write(tmp_path, ".github/CODEOWNERS", "*.md @docs\n")

    catalog = scan.load_catalog(_SKILL / "references" / "security-patterns.md")
    result = scan.scan(catalog, tmp_path)

    triage = ".github/workflows/triage.yml"
    assert any(f.get("workflow_file") == triage for f in result["findings"])
    gaps = {g["workflow_file"] for g in result.get("scan_incomplete", [])}
    assert ".github/workflows/broken.yml" in gaps

    leaked = sorted({s for s in _strings(result)
                     if ".github\\" in s or "workflows\\" in s})
    assert leaked == [], json.dumps(leaked[:5], indent=2)


def test_sha_pins_carry_posix_paths(
    tmp_path: Path, windows_relative_to: None,
) -> None:
    # A plain scan never reaches the pin check (it is gated on gh_impostor),
    # so call the collector directly.
    _triage_workflow(tmp_path)
    workflow = tmp_path / ".github" / "workflows" / "triage.yml"

    pins = scan._collect_sha_pins(tmp_path, [workflow])

    assert [(rel, repo, sha) for rel, _, repo, sha in pins] == [
        (".github/workflows/triage.yml", "actions/checkout", _PIN),
    ]


def test_prefetched_activity_reaches_findings_with_posix_keys(
    tmp_path: Path, windows_relative_to: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The prefetch cache and the detector loop must agree on the key: a
    # backslash key misses the cache and fetches the workflow a second time.
    _triage_workflow(tmp_path)
    activity = {"runs_30d": 3, "last_run": "2026-11-30T00:00:00Z", "dormant": False}
    calls: list[str] = []

    def fake_fetch(repo, basename, workflow_call_only=False):
        calls.append(basename)
        return dict(activity)

    monkeypatch.setattr(scan, "fetch_workflow_activity", fake_fetch)
    # `repo` also turns on the branch-protection config fact: keep it offline.
    import config_facts  # scan imports it lazily, from the same scripts/ dir
    monkeypatch.setattr(config_facts, "_gh_utils",
                        lambda: SimpleNamespace(check_prereqs=lambda: False))
    catalog = scan.load_catalog(_SKILL / "references" / "security-patterns.md")
    result = scan.scan(catalog, tmp_path, repo="owner/repo")

    triage = [f for f in result["findings"]
              if f.get("workflow_file") == ".github/workflows/triage.yml"]
    assert triage
    assert all(f.get("workflow_activity") == activity for f in triage)
    assert calls == ["triage.yml"]
