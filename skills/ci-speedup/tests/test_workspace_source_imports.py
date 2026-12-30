"""OPT13 through collection and full report verification."""
from datetime import datetime, timedelta
import json

import pytest

import test_app_rebuild_per_test as fixtures


def _run(tmp_path, monkeypatch, *, entry="src/index.ts", command="pnpm vitest run",
         build="pnpm turbo run build", imported="@fixture/core", dependency=False, extras=None, matrix=False, output=None, build_timed=True,
         workflow_change="2026-01-20T00:00:00Z"):
    test_file = "tests/core.test.ts"
    layout = {
        "package.json": json.dumps({"workspaces": ["packages/*"]}),
        "packages/core/package.json": json.dumps(
            {"name": "@fixture/core", "exports": {".": "./dist/index.js"}}),
        "packages/core/src/index.ts": "export const answer = 42;\n" if entry else None,
        test_file: f"import {{ answer }} from '{imported}';\n",
        **(extras or {}),
    }
    run_fixture = fixtures.run_fixture

    def replay(path, monkeypatch, scratch):
        recorded = path / "responses.json"
        data = json.loads(recorded.read_text())
        if workflow_change:
            data["commits_by_path"] = [{
                "commit": {"committer": {"date": workflow_change}}, "sha": "workflow-edited",
            }]
        for jobs in data["jobs"].values():
            for job in jobs:
                measured = ((dependency and job["name"] == "test")
                            or (not dependency and job["name"] == "t32"))
                if not measured:
                    continue
                start = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
                end = (start + timedelta(seconds=30 if build_timed else 0)).isoformat().replace("+00:00", "Z")
                job["steps"][0].update(name=f"Run {build}", completed_at=end, conclusion="success")
                if not dependency:
                    job["steps"].append({
                        "name": f"Run {command}", "started_at": end,
                        "completed_at": job["completed_at"], "conclusion": "success",
                    })
        recorded.write_text(json.dumps(data))
        workflow = path / "workflows" / "ci.yml"
        yaml = workflow.read_text()
        if dependency:
            yaml = yaml.replace("      - run: make test\n", f"      - run: {build}\n", 1)
        if matrix:
            yaml = yaml.replace("--shard=1/4", "--shard=${{ matrix.shard }}/4").replace(
                "  t32:\n", "  t32:\n    name: t32\n    strategy: {matrix: {shard: [1, 2, 3, 4]}}\n")
        workflow.write_text(yaml)
        return run_fixture(path, monkeypatch, scratch)

    monkeypatch.setattr(fixtures, "run_fixture", replay)
    steps = [(command, output or [f" ✓ {test_file} (1 test)"])]
    if not dependency:
        steps.insert(0, (build, ["Tasks: 2 successful, 2 total"]))
    _, report, doc = fixtures._replay(
        tmp_path, monkeypatch, steps=steps, layout=layout,
    )
    return [f for f in doc["findings"] if f["fix_strategy"] == "test-workspace-source"], report


@pytest.mark.parametrize("dependency", [False, True])
def test_measured_build_before_source_capable_tests_is_an_uncredited_lead(
        tmp_path, monkeypatch, dependency):
    findings, report = _run(tmp_path, monkeypatch, dependency=dependency)
    assert len(findings) == 1, "OPT13 should identify a measured build before workspace source tests"
    assert "@fixture/core" in report and "30s" in report
    assert "built-output" in report and "test list" in report
    assert findings[0]["runner_min_saving"] is None
    assert findings[0]["wall_clock_p50_s"] is None


@pytest.mark.parametrize("overrides", [
    {"entry": None},
    {"imported": "../packages/core/dist/index.js"},
    {"command": "pnpm vitest run --project=bundle"},
    {"build": "pnpm run lint"},
    {"build_timed": False},
    {"extras": {"vitest.config.ts": "export default {resolve: {alias: existing}};"}},
    {"extras": {
        "tests/core.test.ts": "import '@fixture/core';\nimport './bundle-runner';",
        "tests/bundle-runner.ts": "import '../packages/core/dist/index.js';",
    }},
])
def test_missing_source_or_built_output_suite_stays_quiet(tmp_path, monkeypatch, overrides):
    findings, _ = _run(tmp_path, monkeypatch, **overrides)
    assert findings == []


def test_pnpm_workspace_subpath_with_a_literal_shard_matrix(tmp_path, monkeypatch):
    findings, report = _run(
        tmp_path, monkeypatch, command="pnpm vitest run --shard=1/4", matrix=True,
        imported="@fixture/core/sub", extras={
            "package.json": "{}",
            "pnpm-workspace.yaml": "packages:\n  - packages/*\n",
            "packages/core/package.json": json.dumps({
                "name": "@fixture/core", "exports": {"./sub": "./dist/sub.js"},
            }),
            "packages/core/src/sub.ts": "export const answer = 42;\n",
        },
    )
    assert len(findings) == 1
    assert "@fixture/core" in report
    assert findings[0]["opt13_workspace_source"]["packages"][0]["source"] == "packages/core/src/sub.ts"


def test_verifier_rejects_a_claimed_saving_until_the_source_path_is_benchmarked(tmp_path, monkeypatch):
    import verify_report

    _run(tmp_path, monkeypatch)
    path = tmp_path / "replay/app-rebuild/findings.json"
    original = path.read_text()
    doc = json.loads(original)
    finding = next(row for row in doc["findings"] if row.get("opt13_workspace_source"))
    finding["wall_clock_p50_s"] = 10
    path.write_text(json.dumps(doc))
    proof = verify_report.check_opt13_build_in_script_provenance(path)
    assert not proof.ok and "credits an unbenchmarked workspace-source replacement" in proof.detail
    path.write_text(original)
    assert verify_report.check_opt13_build_in_script_provenance(path).ok


@pytest.mark.parametrize("command,output,extras", [
    ("bun test",
     ["bun test v1.3.11", "##[group]tests/core.test.ts:", "✓ answer",
      "##[endgroup]", "1 pass", "0 fail", "Ran 1 test across 1 file. [20ms]"], {}),
    ("pnpm jest --runInBand",
     ["PASS tests/core.test.ts", "Test Suites: 1 passed, 1 total"],
     {"jest.config.js": "module.exports = {preset: 'ts-jest'};"}),
    ("pnpm exec tsx --test tests/core.test.ts",
     ["TAP version 13", "ok 1 - answer", "1..1", "# pass 1", "# fail 0"], {}),
])
def test_source_capable_runner_must_show_the_test_it_ran(tmp_path, monkeypatch, command, output, extras):
    findings, _ = _run(tmp_path, monkeypatch, command=command, output=output, extras=extras)
    assert len(findings) == 1


def test_jest_without_a_readable_source_transform_stays_quiet(tmp_path, monkeypatch):
    findings, _ = _run(
        tmp_path, monkeypatch, command="pnpm jest --runInBand",
        output=["PASS tests/core.test.ts", "Test Suites: 1 passed, 1 total"],
    )
    assert not findings


def test_text_that_only_mentions_a_workspace_import_is_not_a_test_import(tmp_path, monkeypatch):
    findings, _ = _run(tmp_path, monkeypatch, extras={
        "tests/core.test.ts": """const example = "require('@fixture/core')";""",
    })
    assert not findings, "an import-shaped string does not load a workspace package"


@pytest.mark.parametrize("boundary", ["2026-01-29T00:00:00Z", None])
def test_upstream_build_needs_the_sampled_workflow_era(tmp_path, monkeypatch, boundary):
    findings, _ = _run(tmp_path, monkeypatch, dependency=True, workflow_change=boundary)
    assert not findings, "today's needs edge cannot prove that an older sampled run waited"
