"""OPT13 through collection and full report verification."""
from datetime import datetime, timedelta
import json

import pytest

import test_app_rebuild_per_test as fixtures


def _run(tmp_path, monkeypatch, *, entry="src/index.ts", command="pnpm vitest run",
         build="pnpm turbo run build", imported="@fixture/core", dependency=False, extras=None, matrix=False, output=None, build_timed=True,
         workflow_change="2026-01-20T00:00:00Z", tolerates_failure=None, build_workdir=None):
    test_file = "tests/core.test.ts"
    layout = {
        "package.json": json.dumps({"workspaces": ["packages/*"]}),
        "packages/core/package.json": json.dumps(
            {"name": "@fixture/core", "exports": {".": "./dist/index.js"},
             "scripts": {"build": "tsc -p tsconfig.build.json"}}),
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
        if build_workdir:
            yaml = yaml.replace(f"      - run: {build}\n",
                                f"      - run: {build}\n        working-directory: {build_workdir}\n", 1)
        if tolerates_failure == "step":
            yaml = yaml.replace(f"      - run: {command}\n",
                                f"      - run: {command}\n        continue-on-error: true\n")
        if tolerates_failure == "job":
            yaml = yaml.replace("  t32:\n", "  t32:\n    continue-on-error: true\n")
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
                "scripts": {"build": "tsc -p tsconfig.build.json"},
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
     ["TAP version 13", "ok 1 - answer", "1..1", "# pass 1", "# fail 0"],
     {"tsconfig.json": '{"compilerOptions":{"strict":true,"paths":{}}}'}),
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



def test_explicit_registry_alias_cannot_be_resolved_to_workspace_source(tmp_path, monkeypatch):
    findings, _ = _run(tmp_path, monkeypatch, extras={
        "package.json": json.dumps({
            "workspaces": ["packages/*"],
            "devDependencies": {"@fixture/core": "npm:@fixture/released-core@1.0.0"},
        }),
    })
    assert not findings, "the consumer declares a registry alias, not the same-named workspace package"


@pytest.mark.parametrize("tolerates_failure", ["step", "job"])
def test_a_tolerated_build_output_suite_failure_does_not_prove_source_only(
        tmp_path, monkeypatch, tolerates_failure):
    findings, _ = _run(
        tmp_path, monkeypatch, dependency=tolerates_failure == "job",
        tolerates_failure=tolerates_failure,
        output=[" ✓ tests/core.test.ts (1 test)",
                " ❯ tests/bundle.test.ts (1 test | 1 failed)",
                " Test Files  1 failed | 1 passed (2)"],
        extras={"tests/bundle.test.ts": "import '../packages/core/dist/index.js';"},
    )
    assert not findings, "the passing test row does not cover the failed built-output suite"



def test_a_mapped_source_whose_dependency_loads_the_bundle_stays_built(
        tmp_path, monkeypatch):
    findings, _ = _run(tmp_path, monkeypatch, extras={
        "packages/core/src/index.ts": "export { answer } from './worker';",
        "packages/core/src/worker.ts": "export { answer } from '../dist/worker.js';",
        "packages/core/dist/worker.js": "export const answer = 42;",
    })
    assert not findings, "the mapped source still reads an output produced by the build"


def test_a_shared_vitest_config_may_alias_the_workspace_package_already(
        tmp_path, monkeypatch):
    findings, _ = _run(tmp_path, monkeypatch, extras={
        "vitest.config.ts": "export { default } from './config/shared';",
        "config/shared.ts": "export default {resolve:{alias:{'@fixture/core':'./packages/core/src'}}};",
    })
    assert not findings, "a shared resolver can already route the import to source"


@pytest.mark.parametrize("dependency", [False, True])
def test_a_build_in_a_separate_workspace_is_not_time_spent_building_test_imports(
        tmp_path, monkeypatch, dependency):
    findings, _ = _run(tmp_path, monkeypatch, dependency=dependency,
                       build_workdir="tooling", extras={
                           "tooling/package.json": '{"workspaces":["tasks/*"]}',
                       })
    assert not findings, "the recursive build was run in a different workspace"


def test_a_recursive_build_must_include_a_task_for_the_imported_package(tmp_path, monkeypatch):
    findings, _ = _run(tmp_path, monkeypatch, extras={
        "packages/core/package.json": json.dumps({
            "name": "@fixture/core", "exports": {".": "./dist/index.js"},
        }),
    })
    assert not findings, "the imported package has no build task in the measured workspace"


@pytest.mark.parametrize("config", [
    {"compilerOptions": {"paths": {"@fixture/core": ["./packages/core/src/index.ts"]}}},
    {"extends": "./config/tsconfig.json"},
])
def test_tsx_does_not_guess_through_direct_or_inherited_path_aliases(tmp_path, monkeypatch, config):
    findings, _ = _run(
        tmp_path, monkeypatch, command="pnpm exec tsx --test tests/core.test.ts",
        output=["TAP version 13", "ok 1 - answer", "1..1", "# pass 1", "# fail 0"],
        extras={"tsconfig.json": json.dumps(config),
                "config/tsconfig.json": json.dumps(
                    {"compilerOptions": {"paths": {
                        "@fixture/core": ["../packages/core/src/index.ts"],
                    }}})},
    )
    assert not findings, "tsx can already resolve the workspace package through its TypeScript config"
