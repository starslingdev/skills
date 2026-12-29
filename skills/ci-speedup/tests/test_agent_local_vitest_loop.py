"""Keep the local Vitest loop outside CI findings and runner-minute totals."""

from __future__ import annotations

import json
import shutil

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture


_HEADING = "## Local test loop for coding agents"


def _replay(tmp_path, monkeypatch, *, version, instructions="Run the suite locally.",
            instruction_name="AGENTS.md", catalog=None, package_dir=""):
    fixture = tmp_path / "agent-loop"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    package = fixture / package_dir
    package.mkdir(parents=True, exist_ok=True)
    (package / "package.json").write_text(json.dumps({"devDependencies": {"vitest": version}}))
    if instructions is not None:
        path = fixture / instruction_name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(instructions)
    if catalog:
        (fixture / "pnpm-workspace.yaml").write_text(catalog)
    scratch = tmp_path / "report"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    return doc, report


@pytest.mark.parametrize(("version", "catalog"), [
    ("5.1.0", None), ("^5.1", None), ("~5.2.0", None), (">=6.0.0", None),
    ("catalog:", "catalog:\n  vitest: ^5.1.3\n"),
])
def test_report_offers_the_local_loop_in_its_own_section(tmp_path, monkeypatch, version, catalog):
    doc, report = _replay(tmp_path, monkeypatch, version=version, catalog=catalog)
    assert _HEADING in report, "an eligible Vitest repo with agent instructions needs a local-loop suggestion"
    before, after = report.split(_HEADING, 1)
    assert "--since-last-run" not in before
    assert "`vitest run --since-last-run`" in after
    assert "`vitest run`" in after and "before finishing" in after
    assert "merge base" in after and "merge queue" in after
    assert "*Unsized" in after
    assert all("--since-last-run" not in json.dumps(finding) for finding in doc["findings"])


@pytest.mark.parametrize(("version", "instructions"), [
    ("^5.0.9", "Run tests."),
    ("^5.1.0-beta.2", "Run tests."),
    ("latest", "Run tests."),
    ("^4.0.0 || ^6.0.0", "Run tests."),
    ("catalog:missing", "Run tests."),
    (5.1, "Run tests."),
    ("^5.1.0", None),
    ("^5.1.0", "Use `vitest run --since-last-run` locally."),
])
def test_unproven_or_redundant_local_loop_is_omitted(tmp_path, monkeypatch, version, instructions):
    doc, report = _replay(tmp_path, monkeypatch, version=version, instructions=instructions,
                          instruction_name="CLAUDE.md")
    assert _HEADING not in report
    assert not doc.get("agent_local_vitest_loop")


def test_the_suggestion_does_not_change_the_cost_spine_or_findings(tmp_path, monkeypatch):
    a, b = (tmp_path / name for name in ("before", "after"))
    a.mkdir()
    b.mkdir()
    suggested, _ = _replay(a, monkeypatch, version="^5.1.0")
    present, _ = _replay(b, monkeypatch, version="^5.1.0", instructions="Use --since-last-run.")
    assert suggested["runner_minute_spine"] == present["runner_minute_spine"]
    assert suggested["findings"] == present["findings"]



def test_workspace_advice_names_only_the_eligible_package(tmp_path, monkeypatch):
    _, report = _replay(tmp_path, monkeypatch, version="^5.1.0", package_dir="packages/widget",
                       instruction_name=".github/copilot-instructions.md")
    assert "`packages/widget` declares Vitest `^5.1.0`" in report
    assert "uses `.github/copilot-instructions.md`" in report
