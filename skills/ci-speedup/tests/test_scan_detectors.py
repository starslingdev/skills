"""Oracle tests for the ci-speedup static scanner.

Each test writes a minimal workflow (or repo tree) to a tmp dir and runs
``scripts/scan.py`` as a subprocess — mirroring real invocation — then asserts
which catalog patterns fired. Every detector gets self-contained positive AND
negative coverage so a regression that breaks a branch is caught by ``pytest``,
not the next worked-example run.

Run from the repo root:

    pytest -v skills/ci-speedup/tests/test_scan.py
"""

from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
from pathlib import Path, PureWindowsPath

import pytest

import scan

_SKILL_DIR = Path(__file__).resolve().parents[1]
_SCAN_SCRIPT = _SKILL_DIR / "scripts" / "scan.py"


def _have_yaml() -> bool:
    return subprocess.run(
        [sys.executable, "-c", "import yaml"], capture_output=True, text=True,
    ).returncode == 0


def _scan(root: Path, default_branch: str | None = None) -> dict:
    if not _have_yaml():
        pytest.skip("PyYAML not installed in the test runner")
    command = [sys.executable, str(_SCAN_SCRIPT), "--root", str(root)]
    if default_branch:
        command.extend(["--default-branch", default_branch])
    result = subprocess.run(
        command,
        capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def _write_workflow(root: Path, name: str, content: str) -> None:
    wf_dir = root / ".github" / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / name).write_text(content, encoding="utf-8")


def _patterns(data: dict) -> set[str]:
    return {f["pattern"] for f in data["findings"]}


def _scan_one(tmp_path: Path, content: str, name: str = "ci.yml") -> set[str]:
    _write_workflow(tmp_path, name, content)
    return _patterns(_scan(tmp_path))


def test_scan_emits_posix_workflow_paths(tmp_path, monkeypatch):
    _write_workflow(tmp_path, "ci.yml", """name: CI
on: push
jobs:
  unit:
    runs-on: ubuntu-latest
    steps:
      - run: npx playwright install --with-deps
      - run: vitest run
""")
    workflow = tmp_path / ".github/workflows/ci.yml"
    relative_to = Path.relative_to

    def windows_workflow_relative_to(path, root, *args, **kwargs):
        relative = relative_to(path, root, *args, **kwargs)
        if path == workflow and root == tmp_path:
            return PureWindowsPath(*relative.parts)
        return relative

    monkeypatch.setattr(Path, "relative_to", windows_workflow_relative_to)
    result = scan.scan(tmp_path, _SKILL_DIR / "references" / "patterns")
    finding = next(f for f in result["findings"] if f["pattern"] == "OPT1")
    assert finding["workflow_file"] == ".github/workflows/ci.yml"
    assert list(result["workflow_job_graph"]) == [".github/workflows/ci.yml"]


# =============================================================================
# Phase 2b — job-correlated detectors
# =============================================================================

def test_opt1_unnecessary_playwright_install(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  unit:
    runs-on: ubuntu-latest
    steps:
      - run: npx playwright install --with-deps
      - run: vitest run
"""
    assert "OPT1" in _scan_one(tmp_path, pos)


def test_opt1_negative_when_playwright_test_runs(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  e2e:
    runs-on: ubuntu-latest
    steps:
      - run: npx playwright install --with-deps
      - run: npx playwright test
"""
    assert "OPT1" not in _scan_one(tmp_path, neg)


def test_opt2_uncached_playwright(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  e2e:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npx playwright install
      - run: npx playwright test
"""
    fired = _scan_one(tmp_path, pos)
    assert "OPT2" in fired


def test_opt2_negative_with_preceding_cache(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  e2e:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/cache@v4
        with:
          path: ~/.cache/ms-playwright
          key: pw-${{ hashFiles('pnpm-lock.yaml') }}
      - run: npx playwright install
      - run: npx playwright test
"""
    assert "OPT2" not in _scan_one(tmp_path, neg)


def test_opt1_opt2_same_step_reconciled_not_double_counted(tmp_path: Path):
    """A job that runs `playwright install`, never USES Playwright, and has no
    preceding cache trips BOTH OPT1 (remove the unused install) AND OPT2 (cache
    the same install) on the IDENTICAL step. Their remedies are mutually
    exclusive — OPT1's premise (unused) negates OPT2's remedy (cache for reuse) —
    and each independently credits the same install seconds / runner-minutes, so
    rendering both double-counts the saving. The scanner must reconcile to the
    decisive removal (OPT1) and drop OPT2 on that one step, crediting it once."""
    pos = """name: CI
on: [pull_request]
jobs:
  server:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npx playwright install --with-deps
      - run: vitest run
"""
    _write_workflow(tmp_path, "engine_pr_test.yml", pos)
    findings = _scan(tmp_path)["findings"]
    opt1 = [f for f in findings if f["pattern"] == "OPT1"]
    opt2 = [f for f in findings if f["pattern"] == "OPT2"]
    assert len(opt1) == 1, "OPT1 (the decisive removal) must survive"
    # The contradictory OPT2 win on the SAME physical step must be reconciled away
    # so the same install cost is not credited twice.
    same_step = [
        f for f in opt2
        if (f["workflow_file"], f["line"], tuple(f["affected_jobs"]))
        == (opt1[0]["workflow_file"], opt1[0]["line"], tuple(opt1[0]["affected_jobs"]))
    ]
    assert same_step == [], (
        "OPT2 must not double-count the same `playwright install` step OPT1 already "
        f"owns; got OPT2 findings on the identical step: {same_step}")
    # The reconciliation is recorded on the keeper, not silently dropped.
    assert "OPT2" in (opt1[0].get("reconciled_with") or [])


def test_opt2_distinct_step_survives_when_opt1_fires_elsewhere(tmp_path: Path):
    """Reconciliation is keyed on the exact step: an OPT2 on a job that genuinely
    USES Playwright (so OPT1 never fires there) must NOT be dropped just because
    OPT1 fired on a different job/step in the same repo."""
    pos = """name: CI
on: [pull_request]
jobs:
  unused:
    runs-on: ubuntu-latest
    steps:
      - run: npx playwright install --with-deps
      - run: vitest run
  e2e:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npx playwright install
      - run: npx playwright test
"""
    _write_workflow(tmp_path, "ci.yml", pos)
    findings = _scan(tmp_path)["findings"]
    opt2_e2e = [f for f in findings
                if f["pattern"] == "OPT2" and f["affected_jobs"] == ["e2e"]]
    assert opt2_e2e, "OPT2 on the genuinely-using `e2e` job must survive reconciliation"
    assert any(f["pattern"] == "OPT1" and f["affected_jobs"] == ["unused"]
               for f in findings), "OPT1 should still fire on the unused-install job"


def test_opt5_setup_node_no_pnpm_cache(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: pnpm/action-setup@v4
      - uses: actions/setup-node@v4
        with:
          node-version: 20
      - run: pnpm install
"""
    assert "OPT5" in _scan_one(tmp_path, pos)


def test_opt5_wrong_order(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-node@v4
        with:
          node-version: 20
          cache: pnpm
      - uses: pnpm/action-setup@v4
      - run: pnpm install
"""
    assert "OPT5" in _scan_one(tmp_path, pos)


def test_opt5_negative_well_configured(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: pnpm/action-setup@v4
      - uses: actions/setup-node@v4
        with:
          node-version: 20
          cache: pnpm
      - run: pnpm install
"""
    assert "OPT5" not in _scan_one(tmp_path, neg)


def test_opt9_eslint_no_cache(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npx eslint .
"""
    assert "OPT9" in _scan_one(tmp_path, pos)


def test_opt9_negative_with_cache_flag(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npx eslint . --cache --cache-location ./node_modules/.cache/eslint
"""
    assert "OPT9" not in _scan_one(tmp_path, neg)


def _write_jest_make_project(tmp_path: Path, *, max_workers: str = '"50%"',
                             provider: str = '"v8"', persist: bool = False,
                             cache_path: str = "frontend/.cache/jest",
                             cache_uses: str = "actions/cache@v4",
                             cache_before: bool = True, cache_if: str = "",
                             recipe: str = "cd frontend && npx jest --coverage",
                             cache_directory: str = "'<rootDir>/.cache/jest'",
                             extra_config: str = "") -> dict:
    condition = f"\n        if: {cache_if}" if cache_if else ""
    cache_step = f"""
      - uses: {cache_uses}{condition}
        with:
          path: {cache_path}
          key: jest-${{ github.sha }}
          restore-keys: jest-
""" if persist else ""
    before = cache_step if cache_before else ""
    after = cache_step if not cache_before else ""
    workflow = f"""name: CI
on: pull_request
jobs:
  frontend:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
{before}      - run: make test_frontend_ci
{after}
"""
    _write_workflow(tmp_path, "ci.yml", workflow)
    (tmp_path / "Makefile").write_text(
        f"test_frontend_ci:\n\t{recipe}\n")
    frontend = tmp_path / "frontend"
    frontend.mkdir(exist_ok=True)
    (frontend / "package.json").write_text('{"scripts":{"test":"jest"}}')
    (frontend / "jest.config.js").write_text(
        "module.exports = {\n"
        f"  {extra_config}\n"
        f"  maxWorkers: {max_workers},\n"
        f"  coverageProvider: {provider},\n"
        f"  cacheDirectory: {cache_directory},\n"
        "};\n")
    return _scan(tmp_path)


def test_opt9_follows_one_make_recipe_and_reads_jest_config(tmp_path: Path):
    result = _write_jest_make_project(tmp_path)
    cache = _finding(result, "OPT9")
    assert cache is not None
    assert "cache directory is not persisted" in cache["evidence"]
    concurrency = _finding(result, "OPT88")
    assert concurrency is not None
    evidence = concurrency["evidence"]
    assert "maxWorkers" in evidence and "OPT88" in evidence
    coverage = result["jest_coverage_notes"]
    assert len(coverage) == 1
    assert "coverage provider" in coverage[0]["note"]
    assert "no provider-switch saving is credited" in coverage[0]["note"]


def test_opt9_jest_notes_have_independent_negative_controls(tmp_path: Path):
    persisted_scan = _write_jest_make_project(tmp_path, persist=True)
    assert _finding(persisted_scan, "OPT9") is None
    persisted = _finding(persisted_scan, "OPT88")
    assert persisted is not None
    assert "maxWorkers" in persisted["evidence"]
    assert "coverage provider" in persisted_scan["jest_coverage_notes"][0]["note"]
    assert "no provider-switch saving is credited" in (
        persisted_scan["jest_coverage_notes"][0]["note"])

    provider_only = _write_jest_make_project(
        tmp_path / "provider-only", persist=True, max_workers="undefined")
    assert _finding(provider_only, "OPT9") is None
    assert _finding(provider_only, "OPT88") is None
    assert "coverage provider" in provider_only["jest_coverage_notes"][0]["note"]

    trailing_slash_scan = _write_jest_make_project(
        tmp_path, persist=True, cache_path="frontend/.cache/jest/")
    assert _finding(trailing_slash_scan, "OPT9") is None
    assert _finding(trailing_slash_scan, "OPT88") is not None

    full_workers_scan = _write_jest_make_project(
        tmp_path, max_workers='"100%"')
    assert _finding(full_workers_scan, "OPT9") is not None
    assert _finding(full_workers_scan, "OPT88") is None

    no_provider_scan = _write_jest_make_project(
        tmp_path, provider='undefined')
    no_provider = _finding(no_provider_scan, "OPT88")
    assert no_provider is not None
    assert "coverage provider" not in no_provider["evidence"]
    assert "jest_coverage_notes" not in no_provider_scan


def test_jest_config_discovery_is_shared_across_note_routes(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _write_jest_make_project(tmp_path, persist=True)
    sys.path.insert(0, str(_SKILL_DIR / "scripts"))
    import scan  # noqa: E402

    calls = 0
    original = scan._vitest_config_files

    def counted(*args, **kwargs):
        nonlocal calls
        predicate = args[1] if len(args) > 1 else kwargs.get("is_config")
        if (callable(predicate) and predicate("jest.config.js")
                and not predicate("vitest.config.js")):
            calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(scan, "_vitest_config_files", counted)
    scan.scan(tmp_path, _SKILL_DIR / "references" / "patterns")

    assert calls == 1


def test_opt9_jest_cache_paths_are_ordered_and_compared_by_containment(tmp_path: Path):
    parent = _write_jest_make_project(
        tmp_path / "parent", persist=True, cache_path="frontend/.cache")
    assert _finding(parent, "OPT9") is None
    assert _finding(parent, "OPT88") is not None

    workspace = _write_jest_make_project(
        tmp_path / "workspace", persist=True,
        cache_path="${{ github.workspace }}/frontend/.cache/jest")
    assert _finding(workspace, "OPT9") is None
    assert _finding(workspace, "OPT88") is not None

    for name, options in (
        ("unrelated", {"cache_path": "backup/frontend/.cache/jest"}),
        ("late", {"cache_before": False}),
        ("save-only", {"cache_uses": "actions/cache/save@v4"}),
        ("disabled-step", {"cache_if": "false"}),
    ):
        finding = _finding(_write_jest_make_project(
            tmp_path / name, persist=True, **options), "OPT9")
        assert finding is not None
        assert "cache directory is not persisted" in finding["evidence"], name


def test_opt9_jest_disabled_comments_provider_and_root_dir(tmp_path: Path):
    for name, options in (
        ("cli-off", {"recipe": "cd frontend && npx jest --no-cache",
                     "persist": True, "max_workers": "undefined",
                     "provider": "undefined"}),
        ("config-off", {"extra_config": "cache: false,", "persist": True,
                        "max_workers": "undefined", "provider": "undefined"}),
    ):
        finding = _finding(_write_jest_make_project(tmp_path / name, **options), "OPT9")
        assert finding is not None
        assert "result caching is disabled" in finding["evidence"]

    babel = _write_jest_make_project(tmp_path / "babel", provider='"babel"')
    assert "coverage provider is `babel`" in babel["jest_coverage_notes"][0]["note"]

    comments = _finding(_write_jest_make_project(
        tmp_path / "comments", persist=True, max_workers="undefined",
        provider="undefined", extra_config="// maxWorkers: 2,"), "OPT9")
    assert comments is None

    rooted = _finding(_write_jest_make_project(
        tmp_path / "rooted", persist=True, max_workers="undefined",
        provider="undefined", extra_config="rootDir: 'src',"), "OPT9")
    assert rooted is not None
    assert "cache directory is not persisted" in rooted["evidence"]

    outside = _finding(_write_jest_make_project(
        tmp_path / "outside", persist=True, cache_path="/tmp/jest-review-cache",
        cache_directory="'/tmp/jest-review-cache'", max_workers="undefined",
        provider="undefined"), "OPT9")
    assert outside is None


def test_opt9_jest_uses_effective_working_directory_and_nearest_config(tmp_path: Path):
    project = tmp_path / "working"
    frontend = project / "frontend"
    frontend.mkdir(parents=True)
    _write_workflow(project, "ci.yml", """name: CI
on: pull_request
jobs:
  frontend:
    runs-on: ubuntu-latest
    defaults:
      run:
        working-directory: frontend
    steps:
      - run: make test
""")
    (frontend / "Makefile").write_text("test:\n\tnpx jest\n")
    (frontend / "jest.config.js").write_text(
        "module.exports = { maxWorkers: '50%' };\n")
    finding = _finding(_scan(project), "OPT88")
    assert finding is not None and "OPT88" in finding["evidence"]

    nested = tmp_path / "nested"
    (nested / "frontend").mkdir(parents=True)
    _write_workflow(nested, "ci.yml", """name: CI
on: pull_request
jobs:
  frontend:
    runs-on: ubuntu-latest
    steps:
      - run: npx jest
""")
    (nested / "frontend/jest.config.js").write_text(
        "module.exports = { maxWorkers: '50%' };\n")
    assert _finding(_scan(nested), "OPT9") is None

    parent = tmp_path / "parent-config"
    (parent / "frontend/tests").mkdir(parents=True)
    _write_workflow(parent, "ci.yml", """name: CI
on: pull_request
jobs:
  frontend:
    runs-on: ubuntu-latest
    steps:
      - run: npx jest
        working-directory: frontend/tests
""")
    (parent / "frontend/jest.config.js").write_text(
        "module.exports = { maxWorkers: '50%' };\n")
    finding = _finding(_scan(parent), "OPT88")
    assert finding is not None and "OPT88" in finding["evidence"]

    echoed = tmp_path / "echoed"
    (echoed / "frontend").mkdir(parents=True)
    _write_workflow(echoed, "ci.yml", """name: CI
on: pull_request
jobs:
  frontend:
    runs-on: ubuntu-latest
    steps:
      - run: make test
""")
    (echoed / "Makefile").write_text("test:\n\t@echo 'npx jest'\n")
    (echoed / "jest.config.js").write_text(
        "module.exports = { maxWorkers: '50%' };\n")
    assert _finding(_scan(echoed), "OPT9") is None

    outside_cd = _finding(_write_jest_make_project(
        tmp_path / "outside-cd", recipe="cd ../outside && npx jest"), "OPT9")
    assert outside_cd is None


def test_opt14_repeated_setup_no_artifact(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pnpm install
      - run: pnpm lint
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pnpm install
      - run: pnpm test
"""
    assert "OPT14" in _scan_one(tmp_path, pos)


def test_opt14_negative_with_real_handoff(tmp_path: Path):
    """A real handoff = upload in the producer AND download in the consumer."""
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pnpm install
      - run: pnpm build
      - uses: actions/upload-artifact@v4
        with:
          name: dist
          path: dist
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pnpm install
      - uses: actions/download-artifact@v4
        with:
          name: dist
      - run: pnpm test
"""
    assert "OPT14" not in _scan_one(tmp_path, neg)


@pytest.mark.parametrize("build_command", (
    "npx tsc -p .",
    "vite build",
    "mvn package",
))
def test_opt14_ordinary_build_handoff_accepts_unlisted_build_commands(
        build_command: str):
    raw = f"""name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm ci
      - run: {build_command}
      - uses: actions/upload-artifact@v4
        with: {{name: dist, path: dist}}
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm ci
      - uses: actions/download-artifact@v4
        with: {{name: dist}}
      - run: npm test
"""

    assert scan._detect_opt14(scan.yaml.safe_load(raw), raw) == []


def test_opt14_upload_only_does_not_suppress(tmp_path: Path):
    """An upload-only step (e.g. a coverage report) is NOT a setup handoff —
    the two setup jobs still duplicate install, so OPT14 must still fire."""
    pos = """name: CI
on: push
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pnpm install
      - run: pnpm lint
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pnpm install
      - run: pnpm test
      - uses: actions/upload-artifact@v4
        with:
          name: coverage
          path: coverage
"""
    assert "OPT14" in _scan_one(tmp_path, pos)


def test_opt110_upload_without_a_repository_consumer_is_unverified_waste(
        tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: npm run build:runtime
      - uses: actions/upload-artifact@v4
        with:
          name: dist-runtime-build
          path: dist/runtime.tar.gz
"""
    _write_workflow(tmp_path, "ci.yml", workflow)

    findings = [
        row for row in _scan(tmp_path)["findings"] if row["pattern"] == "OPT110"
    ]
    assert len(findings) == 1
    finding = findings[0]
    assert finding["affected_jobs"] == ["build"]
    assert "dist-runtime-build" in finding["evidence"]
    assert "unverified outside this repository" in finding["evidence"]
    assert "Runner-minute effect: saving" in finding["evidence"]


def test_opt110_matching_download_action_is_a_consumer(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/upload-artifact@v4
        with: {name: dist, path: dist}
  test:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - uses: actions/download-artifact@v4
        with: {name: dist}
      - run: npm test
"""
    assert "OPT110" not in _scan_one(tmp_path, workflow)


def test_opt110_cross_workflow_gh_download_is_a_consumer(tmp_path: Path):
    _write_workflow(tmp_path, "build.yml", """name: Build
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/upload-artifact@v4
        with: {name: worker-bundle, path: dist/worker.tgz}
""")
    _write_workflow(tmp_path, "deploy.yml", """name: Deploy
on: workflow_dispatch
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - run: gh run download "$RUN_ID" --name worker-bundle
      - run: ./deploy worker-bundle
""")
    assert "OPT110" not in _patterns(_scan(tmp_path))


def test_opt110_different_download_name_does_not_confirm_consumption(
        tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/upload-artifact@v4
        with: {name: runtime-bundle, path: dist/runtime.tgz}
  test:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - uses: actions/download-artifact@v4
        with: {name: coverage-report}
"""
    _write_workflow(tmp_path, "ci.yml", workflow)
    findings = [
        row for row in _scan(tmp_path)["findings"] if row["pattern"] == "OPT110"
    ]
    assert len(findings) == 1
    assert "runtime-bundle" in findings[0]["evidence"]


def test_opt110_release_step_using_the_uploaded_path_is_a_consumer(
        tmp_path: Path):
    workflow = """name: Release
on:
  push:
    tags: ['v*']
jobs:
  release:
    runs-on: ubuntu-latest
    steps:
      - run: npm run build:runtime
      - uses: actions/upload-artifact@v4
        with: {name: runtime-bundle, path: dist/runtime.tgz}
      - uses: softprops/action-gh-release@v2
        with:
          files: dist/runtime.tgz
"""
    assert "OPT110" not in _scan_one(tmp_path, workflow, "release.yml")


def test_opt110_dynamic_download_selector_holds_back_the_finding(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/upload-artifact@v4
        with: {name: runtime-bundle, path: dist/runtime.tgz}
  consume:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - uses: actions/download-artifact@v4
        with: {name: '${{ inputs.artifact }}'}
"""
    assert "OPT110" not in _scan_one(tmp_path, workflow)


_OPT110_BUILD = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: npm run build
"""
_OPT110_UPLOAD = """      - uses: actions/upload-artifact@v4
        with: {name: %s, path: %s}
"""

# Shapes whose artifact may have a consumer the repository scan cannot rule
# out (a person reading diagnostics, a release or deploy, an external reusable
# workflow or API client). Each must stay quiet: the finding is withheld.
_OPT110_OUTSIDE_CONSUMER_SHAPES = {
    "failure_diagnostic": _OPT110_BUILD + """      - if: failure()
        uses: actions/upload-artifact@v4
        with: {name: browser-trace, path: traces/}
""",
    "always_logs": _OPT110_BUILD + """      - if: ${{ always() }}
        uses: actions/upload-artifact@v4
        with: {name: e2e-logs, path: logs/}
""",
    "diagnostic_name": _OPT110_BUILD + _OPT110_UPLOAD % (
        "playwright-report", "playwright-report/"),
    "deploy_pages": _OPT110_BUILD + _OPT110_UPLOAD % ("github-pages", "site.tar")
    + """  deploy:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - uses: actions/deploy-pages@v4
""",
    "third_party_download": _OPT110_BUILD + _OPT110_UPLOAD % ("bundle", "dist")
    + """  use:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - uses: dawidd6/action-download-artifact@v6
        with: {workflow: ci.yml}
""",
    "external_reusable_workflow": _OPT110_BUILD
    + _OPT110_UPLOAD % ("bundle", "dist") + """  e2e:
    needs: build
    uses: example-org/shared/.github/workflows/e2e.yml@v1
""",
    "workflow_call_producer": """name: Build
on: workflow_call
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: npm run build
""" + _OPT110_UPLOAD % ("bundle", "dist"),
    "artifact_url_output": _OPT110_BUILD + """      - id: up
        uses: actions/upload-artifact@v4
        with: {name: preview-build, path: dist}
      - run: echo "${{ steps.up.outputs.artifact-url }}" >> "$GITHUB_STEP_SUMMARY"
""",
    "artifacts_api_client": _OPT110_BUILD + _OPT110_UPLOAD % ("bundle", "dist")
    + """  fetch:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - uses: actions/github-script@v7
        with:
          script: |
            await github.rest.actions.listWorkflowRunArtifacts({owner: 'o', repo: 'r', run_id: 1});
""",
    "deploy_environment_job": """name: CI
on: push
jobs:
  ship:
    runs-on: ubuntu-latest
    environment: production
    steps:
      - run: npm run build
""" + _OPT110_UPLOAD % ("site-build", "dist"),
    "release_named_artifact": _OPT110_BUILD + _OPT110_UPLOAD % (
        "release-binaries", "out/"),
    "tag_release_workflow": """name: Build
on:
  push:
    tags: ['v*']
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: npm run build
""" + _OPT110_UPLOAD % ("runtime-bundle", "dist"),
    "local_action_downloads": _OPT110_BUILD + _OPT110_UPLOAD % ("bundle", "dist")
    + """  use:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: ./.github/actions/fetch-build
""",
}


@pytest.mark.parametrize("shape", sorted(_OPT110_OUTSIDE_CONSUMER_SHAPES))
def test_opt110_possible_outside_consumer_withholds_the_finding(
        tmp_path: Path, shape: str):
    action = tmp_path / ".github" / "actions" / "fetch-build" / "action.yml"
    action.parent.mkdir(parents=True)
    action.write_text("""name: fetch build
runs:
  using: composite
  steps:
    - uses: actions/download-artifact@v4
      with: {path: dist}
""")
    _write_workflow(tmp_path, "ci.yml", _OPT110_OUTSIDE_CONSUMER_SHAPES[shape])
    assert "OPT110" not in _patterns(_scan(tmp_path))


def test_opt110_unrelated_local_action_keeps_the_finding(tmp_path: Path):
    action = tmp_path / ".github" / "actions" / "setup" / "action.yml"
    action.parent.mkdir(parents=True)
    action.write_text("""name: setup
runs:
  using: composite
  steps:
    - run: npm ci
      shell: bash
""")
    _write_workflow(tmp_path, "ci.yml", """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/setup
      - run: npm run build:runtime
      - uses: actions/upload-artifact@v4
        with: {name: dist-runtime-build, path: dist/runtime.tar.gz}
""")
    assert "OPT110" in _patterns(_scan(tmp_path))


def test_opt16_within_job_duplicate(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm run build:packages
      - run: pnpm run build:packages
"""
    assert "OPT16" in _scan_one(tmp_path, pos)


def test_opt16_negative_distinct_commands(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm run build:packages
      - run: pnpm run test:packages
"""
    assert "OPT16" not in _scan_one(tmp_path, neg)


@pytest.mark.parametrize(("command", "filename", "config"), [
    ("pnpm exec vitest run", "vitest.config.ts",
     "export default defineConfig({ test: { sequence: { shuffle: false } } })"),
    ("npx jest", "jest.config.cjs", "module.exports = {testEnvironment: 'node'}"),
])
def test_opt25_builtin_runner_shards_warn_without_a_sequencer(
    tmp_path: Path, command: str, filename: str, config: str,
):
    _write_workflow(tmp_path, "ci.yml", f"""on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        shard: [1, 2]
    steps:
      - run: {command} --shard=${{{{ matrix.shard }}}}/2
""")
    (tmp_path / filename).write_text(config, encoding="utf-8")
    rows = [row for row in _scan(tmp_path)["findings"]
            if row["pattern"] == "OPT25" and row.get("positional_splitter_static")]
    assert len(rows) == 1
    assert rows[0]["affected_jobs"] == ["test"]
    assert "per-file durations" in rows[0]["fix_strategy"]
    assert rows[0]["runner_min_saving"] is None


@pytest.mark.parametrize(("specifier", "comparator", "expected"), [
    ("./sequencer.js", "b.path.length - a.path.length", True),
    ("./sequencer.js", "timings[b.path] - timings[a.path]", False),
    ("./sequencer.js", "cost(b) - cost(a)", False),
    ("@example/ci-sequencer", "", False),
    ("./missing.js", "", False),
])
def test_opt25_builtin_shards_follow_readable_sequencer_sort(
    tmp_path: Path, specifier: str, comparator: str, expected: bool,
):
    _write_workflow(tmp_path, "ci.yml", """on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        shard: [1/2, 2/2]
    steps:
      - run: vitest run --shard "${{ matrix.shard }}"
""")
    (tmp_path / "vitest.config.ts").write_text(
        f"import Sequencer from {specifier!r};\n"
        "export default defineConfig({test: {sequence: {sequencer: Sequencer}}})",
        encoding="utf-8",
    )
    if comparator:
        (tmp_path / "sequencer.js").write_text(
            "const cost = (test) => timings[test.path];\n"
            "export default class Sequencer {\n"
            "  shard(tests, options) {\n"
            f"    const files = tests.sort((a, b) => {comparator});\n"
            "    return files.slice(options.shardIndex, options.shardCount);\n"
            "  }\n}\n", encoding="utf-8",
        )
    rows = [row for row in _scan(tmp_path)["findings"]
            if row["pattern"] == "OPT25" and row.get("positional_splitter_static")]
    assert bool(rows) is expected


@pytest.mark.parametrize("run", [
    "npx jest --shard 1/2 --testSequencer @example/ci",
    "vitest run --shard=${{ inputs.shard }}",
    "echo vitest run --shard=1/2",
    "vitest list --shard=1/2",
])
def test_opt25_builtin_shards_withhold_ambiguous_commands(tmp_path: Path, run: str):
    _write_workflow(tmp_path, "ci.yml", f"""on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        shard: [1, 2]
    steps:
      - run: {run}
""")
    assert not [row for row in _scan(tmp_path)["findings"] if row["pattern"] == "OPT25"]


_OPT25_GREEDY_PACKER = """class Sequencer {
  shard(tests, { shardIndex, shardCount }) {
    const items = tests.map((test) => ({ test, w: durations[test.path] ?? 1 }));
    items.sort((x, y) => y.w - x.w || x.test.path.localeCompare(y.test.path));
    const loads = Array(shardCount).fill(0);
    const mine = [];
    for (const item of items) {
      const lightest = loads.indexOf(Math.min(...loads));
      loads[lightest] += item.w;
      if (lightest === shardIndex - 1) mine.push(item.test);
    }
    return mine;
  }
}
module.exports = Sequencer;
"""


@pytest.mark.parametrize("files", [
    # A preset can set testSequencer; an unread package preset is unclassified.
    {"jest.config.js": "module.exports = { preset: '@example/jest-preset' }"},
    {"package.json": json.dumps({"jest": {"preset": "@example/jest-preset"}})},
    # A greedy packer reads recorded times outside the comparator's own field.
    {"jest.config.js": "module.exports = { testSequencer: './sequencer.js' }",
     "sequencer.js": _OPT25_GREEDY_PACKER},
])
def test_opt25_builtin_shards_withhold_unread_preset_or_measured_packer(
    tmp_path: Path, files: dict[str, str],
):
    _write_workflow(tmp_path, "ci.yml", """on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        shard: [1, 2]
    steps:
      - run: npx jest --shard=${{ matrix.shard }}/2
""")
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert not [row for row in _scan(tmp_path)["findings"] if row["pattern"] == "OPT25"]


@pytest.mark.parametrize("run", [
    "npm test -- --shard=${{ matrix.shard }}/2",
    "npm t -- --shard=${{ matrix.shard }}/2",
    "pnpm test --shard=${{ matrix.shard }}/2",
    "yarn test --shard=${{ matrix.shard }}/2",
])
def test_opt25_builtin_shards_follow_the_test_script_shorthand(tmp_path: Path, run: str):
    _write_workflow(tmp_path, "ci.yml", f"""on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        shard: [1, 2]
    steps:
      - run: {run}
""")
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "jest"}, "jest": {"preset": "ts-jest"}}),
        encoding="utf-8")
    rows = [row for row in _scan(tmp_path)["findings"]
            if row["pattern"] == "OPT25" and row.get("positional_splitter_static")]
    assert len(rows) == 1


def test_opt25_finds_sorted_positional_shard_splitter(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "test-shard.py").write_text('''\
def select_tests(listing, shard, count):
    names = sorted(set(listing.splitlines()))
    return names[shard::count]
''', encoding="utf-8")
    findings = [row for row in _scan(tmp_path)["findings"]
                if row.get("pattern") == "OPT25"
                and row.get("positional_splitter_static")]
    assert findings, "expected sorted positional splitter guidance"
    finding = findings[0]
    assert "stable hash" in finding.get("fix_strategy", ""), finding
    assert "fewer shard timeouts and reruns" in finding.get("runner_min_unsized_reason", ""), finding
    assert "neutral" not in finding.get("size_note", ""), finding


def test_opt25_positional_splitter_keeps_stable_hash_partition_quiet(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "test-shard.py").write_text('''\
import hashlib
def select_tests(listing, shard, count):
    names = sorted(set(listing.splitlines()))
    return [name for name in names
            if int(hashlib.sha256(name.encode()).hexdigest(), 16) % count == shard]
''', encoding="utf-8")
    findings = [row for row in _scan(tmp_path)["findings"]
                if row.get("pattern") == "OPT25"
                and row.get("positional_splitter_static")]
    assert findings == [], findings


_OPT25_TIMING_SORTED_SPLITTERS = {
    "python-key-duration": ("scripts/shard.py", '''\
def pick(tests, durations, shard, count):
    names = sorted(tests, key=lambda name: -durations[name])
    return names[shard::count]
'''),
    "python-in-place-key": ("scripts/shard.py", '''\
def pick(tests, durations, shard, count):
    tests.sort(key=lambda name: durations.get(name, 0), reverse=True)
    return tests[shard::count]
'''),
    "python-multiline-key": ("scripts/shard.py", '''\
def pick(tests, durations, shard, count):
    names = sorted(
        tests,
        key=lambda name: -durations[name],
    )
    return names[shard::count]
'''),
    "js-timing-comparator": ("scripts/test-shard.mjs", '''\
const files = listed.slice().sort((a, b) => timings[b] - timings[a]);
export const mine = files.filter((_, index) => index % total === shard);
'''),
    # Compound identifiers: the measured word is one part of a snake_case or
    # camelCase name, which is how real planners name a loaded timings map.
    "python-loaded-weights-map": ("scripts/shard.py", '''\
import json
weights_map = json.load(open("test-weights.json"))
def pick(tests, shard, count):
    names = sorted(tests, key=lambda name: weights_map[name])
    return names[shard::count]
'''),
    "python-get-default-compound": ("scripts/shard.py", '''\
def pick(tests, test_durations, shard, count):
    names = sorted(tests, key=lambda name: test_durations.get(name, 1.0))
    return names[shard::count]
'''),
    "python-bound-get-times": ("scripts/shard.py", '''\
def pick(tests, test_times, shard, count):
    names = sorted(tests, key=test_times.get, reverse=True)
    return names[shard::count]
'''),
    "python-named-key-function": ("scripts/shard.py", '''\
import json
WEIGHTS = json.load(open("test-weights.json"))
def cost(name):
    return WEIGHTS.get(name, 1)
def pick(tests, shard, count):
    names = sorted(tests, key=cost, reverse=True)
    return names[shard::count]
'''),
    "js-camel-timings": ("scripts/test-shard.mjs", '''\
const files = listed.slice().sort((a, b) => testTimings[b] - testTimings[a]);
export const mine = files.filter((_, index) => index % total === shard);
'''),
    "js-duration-map-default": ("scripts/test-shard.mjs", '''\
const files = listed.slice().sort((a, b) => (durationMap[b] ?? 0) - (durationMap[a] ?? 0));
export const mine = files.filter((_, index) => index % total === shard);
'''),
    "js-named-comparator": ("scripts/test-shard.mjs", '''\
function byCost(a, b) {
  return weights[b] - weights[a];
}
const files = listed.slice().sort(byCost);
export const mine = files.filter((_, index) => index % total === shard);
'''),
    "js-duration-field": ("scripts/test-shard.mjs", '''\
const files = listed.slice().sort((a, b) => b.durationMs - a.durationMs);
export const mine = files.filter((_, index) => index % total === shard);
'''),
}


@pytest.mark.parametrize("case", sorted(_OPT25_TIMING_SORTED_SPLITTERS))
def test_opt25_positional_splitter_keeps_timing_sorted_stride_quiet(
        tmp_path: Path, case: str):
    """A list sorted by measured duration and dealt round-robin is already a
    timing-based splitter: inserting a test does not reorder by name."""
    rel, source = _OPT25_TIMING_SORTED_SPLITTERS[case]
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    hits, incomplete = scan._detect_opt25_positional_splitters(tmp_path)
    assert hits == [] and incomplete == [], hits


_OPT25_NAME_SORTED_SPLITTERS = {
    "js-default-sort": ("scripts/test-shard.mjs", '''\
const files = listed.slice().sort();
export const mine = files.filter((_, index) => index % total === shard);
'''),
    "js-locale-compare": ("scripts/test-shard.mjs", '''\
const files = listed.slice().sort((a, b) => a.localeCompare(b));
export const mine = files.filter((_, index) => index % total === shard);
'''),
    "github-scripts-python": (".github/scripts/shard.py", '''\
def pick(listing, shard, count):
    names = sorted(listing)
    return names[shard::count]
'''),
    "python-key-str-lower": ("scripts/shard.py", '''\
def pick(listing, shard, count):
    names = sorted(listing, key=str.lower)
    return names[shard::count]
'''),
    "python-key-len": ("scripts/shard.py", '''\
def pick(listing, shard, count):
    names = sorted(listing, key=len)
    return names[shard::count]
'''),
    "js-name-length": ("scripts/test-shard.mjs", '''\
const files = listed.slice().sort((a, b) => a.length - b.length);
export const mine = files.filter((_, index) => index % total === shard);
'''),
    "python-lambda-name-tuple": ("scripts/shard.py", '''\
def pick(listing, shard, count):
    names = sorted(listing, key=lambda name: (len(name), name))
    return names[shard::count]
'''),
    "python-named-name-key": ("scripts/shard.py", '''\
def by_name(name):
    return name.lower()
def pick(listing, shard, count):
    names = sorted(listing, key=by_name)
    return names[shard::count]
'''),
    "js-named-locale-comparator": ("scripts/test-shard.mjs", '''\
function compare(a, b) {
  return a.localeCompare(b);
}
const files = listed.slice().sort(compare);
export const mine = files.filter((_, index) => index % total === shard);
'''),
}


@pytest.mark.parametrize("case", sorted(_OPT25_NAME_SORTED_SPLITTERS))
def test_opt25_finds_name_sorted_positional_splitter_shapes(tmp_path: Path, case: str):
    rel, source = _OPT25_NAME_SORTED_SPLITTERS[case]
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    hits, _incomplete = scan._detect_opt25_positional_splitters(tmp_path)
    assert [(pattern, source_path) for pattern, source_path, _hit in hits] == [
        ("OPT25", rel)]
    facts = hits[0][2].facts
    assert "exactly one shard" in facts["fix_strategy"], facts


@pytest.mark.parametrize("rel,source", [
    ("scripts/shard.py", '''\
from planner import by_cost
def pick(tests, shard, count):
    names = sorted(tests, key=by_cost)
    return names[shard::count]
'''),
    ("scripts/shard.py", '''\
import planner
def pick(tests, shard, count):
    names = sorted(tests, key=planner.order)
    return names[shard::count]
'''),
    ("scripts/test-shard.mjs", '''\
import { compareTests } from "./planner.mjs";
const files = listed.slice().sort(compareTests);
export const mine = files.filter((_, index) => index % total === shard);
'''),
])
def test_opt25_positional_splitter_withholds_unread_sort_key(
        tmp_path: Path, rel: str, source: str):
    """A key defined outside the file cannot be classified: it may read
    measured timings or derive from the name. The scan withholds the warning
    instead of guessing."""
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    hits, _incomplete = scan._detect_opt25_positional_splitters(tmp_path)
    assert hits == [], hits


def test_opt16_finds_same_binary_built_in_separate_go_tests(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    tests = tmp_path / "internal" / "cli"
    tests.mkdir(parents=True)
    (tests / "contract_test.go").write_text(r'''package cli
import ("os/exec"; "path/filepath"; "testing")
func TestConfigContract(t *testing.T) {
    out := filepath.Join(t.TempDir(), "crabbox")
    cmd := exec.Command("go", "build", "-o", out, "./cmd/crabbox")
    _ = cmd.Run()
}
func TestHelpContract(t *testing.T) {
    out := filepath.Join(t.TempDir(), "crabbox")
    cmd := exec.Command("go", "build", "-o", out, "./cmd/crabbox")
    _ = cmd.Run()
}
func TestVersionContract(t *testing.T) {
    out := filepath.Join(t.TempDir(), "crabbox")
    cmd := exec.Command("go", "build", "-o", out, "./cmd/crabbox")
    _ = cmd.Run()
}
''', encoding="utf-8")
    findings = [row for row in _scan(tmp_path)["findings"]
                if row.get("pattern") == "OPT16"]
    assert findings, "expected repeated test-local binary builds"
    finding = findings[0]
    assert finding.get("source_test_build_repeat") is True, finding
    assert "3 tests" in finding.get("evidence", ""), finding
    assert "runner-minute saving: unsized" in finding.get("size_note", ""), finding


def test_opt16_test_binary_detector_keeps_shared_or_distinct_builds_quiet(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    tests = tmp_path / "internal" / "cli"
    tests.mkdir(parents=True)
    (tests / "contract_test.go").write_text(r'''package cli
import ("os/exec"; "path/filepath"; "sync"; "testing")
var buildOnce sync.Once
func sharedBinary(t *testing.T) string {
    out := filepath.Join(t.TempDir(), "crabbox")
    buildOnce.Do(func() { _ = exec.Command("go", "build", "-o", out, "./cmd/crabbox").Run() })
    return out
}
func TestConfigContract(t *testing.T) { _ = sharedBinary(t) }
func TestHelpContract(t *testing.T) { _ = sharedBinary(t) }
func TestDifferentTargets(t *testing.T) {
    out := filepath.Join(t.TempDir(), "worker")
    _ = exec.Command("go", "build", "-o", out, "./cmd/worker").Run()
}
''', encoding="utf-8")
    findings = [row for row in _scan(tmp_path)["findings"]
                if row.get("pattern") == "OPT16"
                and row.get("source_test_build_repeat")]
    assert findings == [], findings


@pytest.mark.parametrize("tool, verb, output_flag, target", [
    ("go", "build", "-o", "./cmd/tool"),
    ("cargo", "build", "--target-dir", "--bin=tool"),
    ("vite", "build", "--outDir", "web/tool"),
])
def test_opt16_test_binary_detector_covers_supported_build_tools(
        tmp_path: Path, tool: str, verb: str, output_flag: str, target: str):
    root = tmp_path / tool
    _write_workflow(root, "ci.yml", "name: x\non: push\njobs: {}\n")
    tests = root / "pkg"
    tests.mkdir(parents=True)
    call = f'exec.Command("{tool}", "{verb}", "{output_flag}", out, "{target}").Run()'
    (tests / "build_test.go").write_text(f'''package pkg
import ("os/exec"; "path/filepath"; "testing")
func TestOne(t *testing.T) {{
    out := filepath.Join(t.TempDir(), "tool")
    _ = {call}
}}
func TestTwo(t *testing.T) {{
    out := filepath.Join(t.TempDir(), "tool")
    _ = {call}
}}
''', encoding="utf-8")
    findings = [row for row in _scan(root)["findings"]
                if row.get("pattern") == "OPT16"
                and row.get("source_test_build_repeat")]
    assert findings, f"expected repeated {tool} test build"


_OPT16_GO_HEADER = ('package cli\nimport ("os"; "os/exec"; "path/filepath"; '
                    '"testing")\n')


def _opt16_source_findings(root: Path, files: dict[str, str]) -> list[dict]:
    _write_workflow(root, "ci.yml", "name: x\non: push\njobs: {}\n")
    pkg = root / "internal" / "cli"
    pkg.mkdir(parents=True)
    for name, text in files.items():
        (pkg / name).write_text(text, encoding="utf-8")
    return [row for row in _scan(root)["findings"]
            if row.get("pattern") == "OPT16"
            and row.get("source_test_build_repeat")]


def _opt16_pair(first: str, second: str) -> str:
    return (_OPT16_GO_HEADER
            + "func TestA(t *testing.T) {\n" + first + "\n}\n"
            + "func TestB(t *testing.T) {\n" + second + "\n}\n")


_OPT16_OUT = '    out := filepath.Join(t.TempDir(), "x")\n'


@pytest.mark.parametrize("case, first, second", [
    # Build inputs on a continuation line are part of the identity.
    ("multiline-tags",
     _OPT16_OUT + '    _ = exec.Command("go", "build",\n'
                  '        "-tags", "integration", "-o", out, "./cmd/x").Run()',
     _OPT16_OUT + '    _ = exec.Command("go", "build",\n'
                  '        "-tags", "e2e", "-o", out, "./cmd/x").Run()'),
    # A different GOOS in the command environment is a different binary.
    ("cmd-env-goos",
     _OPT16_OUT + '    cmd := exec.Command("go", "build", "-o", out, "./cmd/x")\n'
                  '    cmd.Env = append(os.Environ(), "GOOS=linux")\n    _ = cmd.Run()',
     _OPT16_OUT + '    cmd := exec.Command("go", "build", "-o", out, "./cmd/x")\n'
                  '    cmd.Env = append(os.Environ(), "GOOS=windows")\n    _ = cmd.Run()'),
    # Process environment set by the test (GOARCH) changes the build.
    ("setenv-goarch",
     '    t.Setenv("GOARCH", "arm64")\n' + _OPT16_OUT
     + '    _ = exec.Command("go", "build", "-o", out, "./cmd/x").Run()',
     '    t.Setenv("GOARCH", "amd64")\n' + _OPT16_OUT
     + '    _ = exec.Command("go", "build", "-o", out, "./cmd/x").Run()'),
    # A local variable argument cannot be compared statically: withhold.
    ("local-ldflags",
     '    ldflags := "-X main.version=1"\n' + _OPT16_OUT
     + '    _ = exec.Command("go", "build", "-ldflags", ldflags, "-o", out, "./cmd/x").Run()',
     '    ldflags := "-X main.version=2"\n' + _OPT16_OUT
     + '    _ = exec.Command("go", "build", "-ldflags", ldflags, "-o", out, "./cmd/x").Run()'),
    # A different working directory builds a different module/package.
    ("cmd-dir",
     _OPT16_OUT + '    cmd := exec.Command("go", "build", "-o", out, ".")\n'
                  '    cmd.Dir = "testdata/a"\n    _ = cmd.Run()',
     _OPT16_OUT + '    cmd := exec.Command("go", "build", "-o", out, ".")\n'
                  '    cmd.Dir = "testdata/b"\n    _ = cmd.Run()'),
    # `go run` of a generator is not a reusable built binary.
    ("go-run",
     '    dir := t.TempDir()\n'
     '    _ = exec.Command("go", "run", "./cmd/gen", "-o", filepath.Join(dir, "a.json")).Run()',
     '    dir := t.TempDir()\n'
     '    _ = exec.Command("go", "run", "./cmd/gen", "-o", filepath.Join(dir, "a.json")).Run()'),
    # `npm run test` is not a build.
    ("npm-run-test",
     '    dir := t.TempDir()\n'
     '    _ = exec.Command("npm", "run", "test", "--", "--outfile", dir).Run()',
     '    dir := t.TempDir()\n'
     '    _ = exec.Command("npm", "run", "test", "--", "--outfile", dir).Run()'),
    # The temp dir and output flag belong to another command, not the build.
    ("unrelated-output-flag",
     '    dir := t.TempDir()\n    _ = exec.Command("go", "build", "./...").Run()\n'
     '    _ = exec.Command("tar", "-o", dir).Run()',
     '    dir := t.TempDir()\n    _ = exec.Command("go", "build", "./...").Run()\n'
     '    _ = exec.Command("tar", "-o", dir).Run()'),
    # Commented-out builds are not executed.
    ("commented-out",
     _OPT16_OUT + '    // _ = exec.Command("go", "build", "-o", out, "./cmd/x").Run()',
     _OPT16_OUT + '    // _ = exec.Command("go", "build", "-o", out, "./cmd/x").Run()'),
])
def test_opt16_test_binary_detector_withholds_differing_or_unclassifiable_builds(
        tmp_path: Path, case: str, first: str, second: str):
    findings = _opt16_source_findings(
        tmp_path, {"build_test.go": _opt16_pair(first, second)})
    assert findings == [], (case, findings)


def test_opt16_test_binary_detector_separates_exclusive_build_constraints(
        tmp_path: Path):
    """Tests that can never share one test process are not one finding."""
    body = (_OPT16_OUT
            + '    _ = exec.Command("go", "build", "-o", out, "./cmd/x").Run()\n')
    files = {
        "a_linux_test.go": _OPT16_GO_HEADER + "func TestA(t *testing.T) {\n" + body + "}\n",
        "b_windows_test.go": _OPT16_GO_HEADER + "func TestB(t *testing.T) {\n" + body + "}\n",
    }
    assert _opt16_source_findings(tmp_path, files) == []


def test_opt16_test_binary_detector_fires_on_multiline_call_with_same_dir(
        tmp_path: Path):
    """Same inputs split over lines, same package-level working dir: one finding."""
    body = (_OPT16_OUT
            + '    cmd := exec.Command(\n        "go", "build", "-o", out, "./cmd/x",\n    )\n'
            + '    cmd.Dir = repoRoot\n    _ = cmd.Run()')
    findings = _opt16_source_findings(
        tmp_path, {"build_test.go": _opt16_pair(body, body)
                   + 'var repoRoot = "../.."\n'})
    assert len(findings) == 1, findings
    assert "2 tests" in findings[0]["evidence"], findings


def test_opt16_repeated_analysis_with_different_report_flags(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  deadcode:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm exec knip --config config/knip.config.ts --production --include dependencies
      - run: pnpm exec knip --config config/knip.config.ts --production --include files,exports
"""
    _write_workflow(tmp_path, "ci.yml", workflow)
    findings = [finding for finding in _scan(tmp_path)["findings"]
                if finding["pattern"] == "OPT16"]
    assert len(findings) == 1
    assert "run it once and split or filter the combined report" in findings[0]["evidence"]
    assert findings[0]["opt16_analysis_repeat"] == {"tool": "knip", "runs": 2, "steps": 2}


def _knip_scripts_repo(tmp_path: Path, json_script: str, md_script: str) -> str:
    (tmp_path / "package.json").write_text(json.dumps({
        "name": "fixture", "private": True,
        "scripts": {"knip:json": json_script, "knip:md": md_script},
    }), encoding="utf-8")
    return """name: CI
on: pull_request
jobs:
  deadcode:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm knip:json && pnpm knip:md
"""


def test_opt16_report_flag_variant_follows_package_scripts(tmp_path: Path):
    workflow = _knip_scripts_repo(
        tmp_path, "knip --reporter json > a.json", "knip --reporter markdown > b.md")
    _write_workflow(tmp_path, "ci.yml", workflow)
    findings = [finding for finding in _scan(tmp_path)["findings"]
                if finding["pattern"] == "OPT16"]
    assert len(findings) == 1
    assert findings[0]["opt16_analysis_repeat"] == {"tool": "knip", "runs": 2, "steps": 1}


@pytest.mark.parametrize(
    "json_script, md_script",
    [
        # Different workspaces are different analyses.
        ("knip --workspace packages/api --reporter json > a.json",
         "knip --workspace packages/web --reporter markdown > b.md"),
        # The second report runs only when the first command fails.
        ("knip --reporter json > a.json || knip --reporter markdown > b.md",
         "echo done"),
    ],
)
def test_opt16_report_flag_variant_package_scripts_over_other_scopes_stay_quiet(
        tmp_path: Path, json_script: str, md_script: str):
    workflow = _knip_scripts_repo(tmp_path, json_script, md_script)
    assert "OPT16" not in _scan_one(tmp_path, workflow)


def test_opt16_report_flag_variant_reads_continued_lines(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  deadcode:
    runs-on: ubuntu-latest
    steps:
      - run: |
          pnpm exec knip \\
            --config knip.config.ts \\
            --include dependencies
      - run: |
          pnpm exec knip \\
            --config knip.config.ts \\
            --include files,exports
"""
    assert "OPT16" in _scan_one(tmp_path, workflow)


def test_opt16_report_flag_variant_counts_report_redirection_as_output(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  deadcode:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm exec knip --reporter json > knip.json
      - run: pnpm exec knip --reporter markdown > knip.md
"""
    assert "OPT16" in _scan_one(tmp_path, workflow)


@pytest.mark.parametrize(
    "first, second",
    [
        # Flags after `&&` belong to another command, not to Knip.
        ("pnpm exec knip --include files && pnpm exec eslint . --format json",
         "pnpm exec knip --include files && pnpm exec eslint . --format stylish"),
        # `--fix` rewrites the tree, so the next run analyzes other files.
        ("pnpm exec knip --fix --include exports",
         "pnpm exec knip --fix --include files"),
    ],
)
def test_opt16_report_flag_variant_ignores_other_commands_and_fixes(
        tmp_path: Path, first: str, second: str):
    workflow = ("name: CI\non: pull_request\njobs:\n  deadcode:\n"
                "    runs-on: ubuntu-latest\n    steps:\n"
                f"      - run: {first}\n      - run: {second}\n")
    assert "OPT16" not in _scan_one(tmp_path, workflow)


@pytest.mark.parametrize(
    "steps",
    [
        # Mutually exclusive conditions: only one Knip run executes per event.
        (
            "      - if: github.event_name == 'pull_request'\n"
            "        run: pnpm exec knip --reporter github-actions\n"
            "      - if: github.event_name == 'push'\n"
            "        run: pnpm exec knip --reporter json\n"
        ),
        # A `cd` earlier in the step changes the project scope.
        (
            "      - run: |\n"
            "          cd packages/api\n"
            "          pnpm exec knip --include dependencies\n"
            "      - run: |\n"
            "          cd packages/web\n"
            "          pnpm exec knip --include files\n"
        ),
    ],
)
def test_opt16_report_flag_variant_withholds_unproven_shared_runs(
        tmp_path: Path, steps: str):
    workflow = ("name: CI\non: [push, pull_request]\njobs:\n  deadcode:\n"
                "    runs-on: ubuntu-latest\n    steps:\n" + steps)
    assert "OPT16" not in _scan_one(tmp_path, workflow)


@pytest.mark.parametrize(
    "commands",
    [
        (
            "pnpm exec knip --config config/knip.config.ts --production --include dependencies",
            "pnpm exec knip --config config/knip.scripts.config.ts --production --include exports",
        ),
        (
            "pnpm exec knip --config config/knip.config.ts --production --include dependencies",
            "pnpm exec knip --config config/knip.config.ts --include files",
        ),
        (
            "pnpm exec eslint packages/api --format stylish",
            "pnpm exec eslint packages/web --format json",
        ),
    ],
)
def test_opt16_report_flag_variant_keeps_distinct_analysis_scopes_quiet(
        tmp_path: Path, commands: tuple[str, str]):
    first, second = commands
    workflow = f"""name: CI
on: pull_request
jobs:
  analysis:
    runs-on: ubuntu-latest
    steps:
      - run: {first}
      - run: {second}
"""
    assert "OPT16" not in _scan_one(tmp_path, workflow)


def test_opt16_one_combined_analysis_stays_quiet(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  deadcode:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm exec knip --config config/knip.config.ts --production --include dependencies,files,exports
"""
    assert "OPT16" not in _scan_one(tmp_path, workflow)


def test_opt18_not_auto_emitted(tmp_path: Path):
    """OPT18 is NOT auto-emitted as a finding: which services a job needs can't
    be determined from the workflow YAML (it needs docker-compose.yml + the test
    code), so a naive auto-fix could drop a service the tests require. It is
    surfaced as a manual-review checklist item instead — never a scan finding."""
    pos = """name: CI
on: push
jobs:
  it:
    runs-on: ubuntu-latest
    steps:
      - run: docker compose up -d --wait --wait-timeout 60
      - run: pnpm test:integration
"""
    assert "OPT18" not in _scan_one(tmp_path, pos)


def test_opt21_unnecessary_needs(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo build
  test:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - run: pnpm test
"""
    assert "OPT21" in _scan_one(tmp_path, pos)


def test_opt21_negative_uses_outputs(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    outputs:
      ver: ${{ steps.v.outputs.ver }}
    steps:
      - id: v
        run: echo "ver=1" >> $GITHUB_OUTPUT
  test:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - run: echo ${{ needs.build.outputs.ver }}
"""
    assert "OPT21" not in _scan_one(tmp_path, neg)


def test_opt21_negative_bracket_indexed_needs(tmp_path: Path):
    # `needs['issue-link-nudge'].outputs` (bracket form, required for hyphenated
    # job keys) IS a needs reference — OPT21 must not flag it (mastra complexity
    # regression).
    neg = """name: triage
on: pull_request
jobs:
  issue-link-nudge:
    runs-on: ubuntu-latest
    outputs:
      needs_issue: ${{ steps.x.outputs.needs_issue }}
    steps:
      - id: x
        run: echo "needs_issue=false" >> $GITHUB_OUTPUT
  complexity:
    needs: issue-link-nudge
    if: ${{ needs['issue-link-nudge'].outputs.needs_issue == 'false' }}
    runs-on: ubuntu-latest
    steps:
      - run: echo score
"""
    assert "OPT21" not in _scan_one(tmp_path, neg)


# --- OPT21 cheap-gate carve-out ---------------------------------------------
# A job that `needs:` a check-only job (lint / pre-commit / format / lockfile
# check) is a deliberate cheap gate: the expensive job never starts when the
# cheap check fails. OPT21 must not flag (and so must not credit) that wait.
# Every needed job has to be a check-only gate; anything the vocabulary cannot
# classify keeps the finding (fail closed).

def _opt21_jobs(tmp_path: Path, content: str) -> list[str]:
    _write_workflow(tmp_path, "ci.yml", content)
    return sorted(j for f in _scan(tmp_path)["findings"]
                  if f["pattern"] == "OPT21" for j in f["affected_jobs"])


def test_opt21_not_flagged_on_a_pre_commit_gate(tmp_path: Path):
    # openai/whisper test.yml shape: the matrix test job waits on a job that
    # only runs `pre-commit run --all-files`.
    content = """name: test
on: [push, pull_request]
jobs:
  pre-commit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Fetch base branch
        run: git fetch origin ${{ github.base_ref }}
      - uses: actions/setup-python@v5
        with:
          python-version: "3.9"
      - name: Get pip cache dir
        id: pip-cache
        run: |
          echo "dir=$(pip cache dir)" >> $GITHUB_OUTPUT
      - name: pip/pre-commit cache
        uses: actions/cache@v4
        with:
          path: ~/.cache/pre-commit
          key: pre-commit-${{ hashFiles('**/.pre-commit-config.yaml') }}
      - name: pre-commit
        run: |
          pip install --upgrade pre-commit
          pre-commit install --install-hooks
          pre-commit run --all-files
  whisper-test:
    needs: pre-commit
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pip3 install .["dev"]
      - run: pytest -vv
"""
    assert _opt21_jobs(tmp_path, content) == []


def test_opt21_not_flagged_on_a_lockfile_check_gate(tmp_path: Path):
    # openai/openai-python ci.yml shape: lint, build and test all wait on a
    # short `dependency-locks` job that only verifies the lockfile.
    content = """name: CI
on: [push, pull_request]
jobs:
  dependency-locks:
    timeout-minutes: 10
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - name: Verify dependency source provenance before installing tools
        run: |
          python -I -c 'import tomllib, pathlib; assert tomllib.loads(pathlib.Path("uv.lock").read_text())'
      - name: Set up uv
        uses: astral-sh/setup-uv@v6
      - name: Verify dependency groups and committed lock
        run: |
          uv run --no-project python -c 'import tomllib'
          uv lock --check
  lint:
    needs: dependency-locks
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: uv sync --locked
      - run: ./scripts/lint
  build:
    needs: dependency-locks
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: ./scripts/build
  test:
    needs: dependency-locks
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: ./scripts/test
"""
    assert _opt21_jobs(tmp_path, content) == []


_OPT21_LINT_GATE = """  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
      - run: npm ci
      - run: npm run lint
"""


@pytest.mark.parametrize(("command", "flagged"), [
    ("go run build/ci.go lint", False),
    ("go run build/ci.go check-generated", False),
    ("go run ./cmd/server", True),
    ("go run cmd/server.go lint", True),
    ("go run cmd/server/main.go lint", True),
    ("go run build/ci.go checkout", True),
    ("go run build/ci.go checkpoint", True),
    ("go run build/ci.go lint && make test", True),
    ("go run build/ci.go lint || true", True),
    ("golangci-lint run", False),
])
def test_opt21_go_run_lint_script_and_golangci_lint_are_check_gates(
        tmp_path: Path, command: str, flagged: bool) -> None:
    content = f"""name: CI
on: pull_request
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - run: {command}
  test:
    needs: gate
    runs-on: ubuntu-latest
    steps:
      - run: make test
"""
    assert ("test" in _opt21_jobs(tmp_path, content)) is flagged


@pytest.mark.parametrize("command", [
    "go run build/ci.go lint || make test",
    "go run build/ci.go lint & make test",
    "go run build/ci.go lint $(go test ./...)",
    "go run build/ci.go lint <(make test)",
    "go run build/ci.go lint >(go test ./...)",
])
def test_opt21_check_named_go_lint_with_hidden_work_is_not_a_gate(
        tmp_path: Path, command: str) -> None:
    content = f"""name: CI
on: pull_request
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - name: Check lint
        run: {command}
  test:
    needs: gate
    runs-on: ubuntu-latest
    steps:
      - run: make test
"""
    assert _opt21_jobs(tmp_path, content) == ["test"]


def test_opt21_go_lint_with_errexit_disabled_is_not_a_gate(tmp_path: Path) -> None:
    content = """name: CI
on: pull_request
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - name: Check lint
        run: |
          set +e
          go run build/ci.go lint
          echo done=yes >> "$GITHUB_OUTPUT"
  test:
    needs: gate
    runs-on: ubuntu-latest
    steps:
      - run: make test
"""
    assert _opt21_jobs(tmp_path, content) == ["test"]


@pytest.mark.parametrize("run", [
    "go run build/ci.go lint || make test",
    "go run build/ci.go lint & make test",
    "go run build/ci.go lint $(go test ./...)",
    "go run build/ci.go lint <(make test)",
    "go run build/ci.go lint >(go test ./...)",
    "set +e\ngo run build/ci.go lint\necho done=yes >> \"$GITHUB_OUTPUT\"",
])
def test_opt21_step_kind_rejects_go_lint_that_can_hide_work_or_failure(
        run: str) -> None:
    assert scan._opt21_step_kind({"name": "Check lint", "run": run}) == "other"


@pytest.mark.parametrize("dep_job", [
    pytest.param("""  dep:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm ci
      - run: npm run build
      - uses: actions/upload-artifact@v4
        with:
          name: dist
          path: dist
""", id="build-job-uploading-an-unused-artifact"),
    pytest.param("""  dep:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pip install -e .
      - run: pytest
""", id="test-job"),
    pytest.param("""  dep:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: ./scripts/do-something
""", id="unclassifiable-step"),
    pytest.param("""  dep:
    runs-on: ubuntu-latest
    outputs:
      ok: ${{ steps.l.outputs.ok }}
    steps:
      - uses: actions/checkout@v4
      - id: l
        run: npm run lint
""", id="gate-declaring-outputs"),
    pytest.param("""  dep:
    runs-on: ubuntu-latest
    continue-on-error: true
    steps:
      - uses: actions/checkout@v4
      - run: npm run lint
""", id="gate-that-cannot-fail"),
])
def test_opt21_still_flags_a_wait_on_a_non_gate(tmp_path: Path, dep_job: str):
    content = ("name: CI\non: pull_request\njobs:\n" + dep_job +
               """  e2e:
    needs: dep
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
""")
    assert _opt21_jobs(tmp_path, content) == ["e2e"]


# A check-style step NAME must not turn a full test or build run into a gate:
# flags before the subcommand, and test runners outside the npm/cargo/go set.
@pytest.mark.parametrize("name,run", [
    ("Verify", "mvn -B verify"),
    ("Check", "make check"),
    ("Validate", "pnpm -r test"),
    ("Check flake", "nix flake check"),
    ("Verify", "bundle exec rspec"),
    ("Check", "ctest --output-on-failure"),
    ("Check", "python -m unittest discover"),
    ("Verify", "./ci/run_all_tests.sh"),
])
def test_opt21_still_flags_a_test_run_under_a_check_name(tmp_path: Path, name: str, run: str):
    content = f"""name: CI
on: pull_request
jobs:
  dep:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: {name}
        run: {run}
  e2e:
    needs: dep
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
"""
    assert _opt21_jobs(tmp_path, content) == ["e2e"]


# A gate that cannot fail, whose only check is conditional, or whose steps
# could not all be read gates nothing the detector can vouch for.
@pytest.mark.parametrize("gate_steps", [
    pytest.param("""      - uses: actions/checkout@v4
      - run: ruff check . || true
""", id="check-that-cannot-fail"),
    pytest.param("""      - uses: actions/checkout@v4
      - name: Lint
        run: eslint . || exit 0
""", id="check-named-step-that-cannot-fail"),
    pytest.param("""      - uses: actions/checkout@v4
      - run: npm run lint
        if: github.event_name == 'push'
""", id="only-check-is-conditional"),
    pytest.param("""      - uses: actions/checkout@v4
      - npm run deploy
      - run: npm run lint
""", id="unreadable-step"),
    pytest.param("""      - uses: actions/checkout@v4
      - parallel: npm run deploy
      - run: npm run lint
""", id="unreadable-parallel-group"),
    pytest.param("""      - uses: actions/checkout@v4
      - run: npm run lint-and-build
""", id="script-name-only-starting-with-lint"),
    pytest.param("""      - uses: actions/checkout@v4
      - run: npm run lint
      - run: ./scripts/do-something
""", id="check-beside-an-unclassifiable-step"),
    pytest.param("""      - uses: actions/checkout@v4
      - uses: someorg/deploy-action@v1
      - run: npm run lint
""", id="check-beside-a-non-setup-action"),
    pytest.param("""      - uses: actions/checkout@v4
      - run: npm run lint
        continue-on-error: true
""", id="check-step-that-cannot-fail"),
    pytest.param("""      - uses: actions/checkout@v4
      - run: npm ci
""", id="setup-only-no-check"),
    pytest.param("""      - uses: actions/checkout@v4
      - name: Verify build
        run: npm run build
""", id="check-named-build"),
])
def test_opt21_still_flags_a_wait_on_a_gate_it_cannot_vouch_for(tmp_path: Path, gate_steps: str):
    content = ("name: CI\non: pull_request\njobs:\n  dep:\n    runs-on: ubuntu-latest\n"
               "    steps:\n" + gate_steps + """  e2e:
    needs: dep
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
""")
    assert _opt21_jobs(tmp_path, content) == ["e2e"]


@pytest.mark.parametrize("extra", [
    "    services:\n      pg:\n        image: postgres\n",
    "    container: node:20\n",
    "    environment: production\n",
])
def test_opt21_still_flags_a_wait_on_a_lint_job_with_job_level_extras(tmp_path: Path, extra: str):
    gate = _OPT21_LINT_GATE.replace("    runs-on: ubuntu-latest\n",
                                    "    runs-on: ubuntu-latest\n" + extra, 1)
    content = ("name: CI\non: pull_request\njobs:\n" + gate + """  e2e:
    needs: lint
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
""")
    assert _opt21_jobs(tmp_path, content) == ["e2e"]


@pytest.mark.parametrize("cond", ["failure()", "cancelled()", "${{ !cancelled() }}"])
def test_opt21_still_flags_a_gate_wait_under_a_result_condition(tmp_path: Path, cond: str):
    content = ("name: CI\non: pull_request\njobs:\n" + _OPT21_LINT_GATE +
               f"""  e2e:
    needs: lint
    if: {cond}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
""")
    assert _opt21_jobs(tmp_path, content) == ["e2e"]


@pytest.mark.parametrize("needs", ["[lint, typecheck]", "[typecheck, lint]"])
def test_opt21_not_flagged_on_two_gates(tmp_path: Path, needs: str):
    content = ("name: CI\non: pull_request\njobs:\n" + _OPT21_LINT_GATE +
               f"""  typecheck:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npx tsc --noEmit
  e2e:
    needs: {needs}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
""")
    assert _opt21_jobs(tmp_path, content) == []


def test_opt21_still_flags_a_wait_on_a_missing_or_empty_job(tmp_path: Path):
    content = """name: CI
on: pull_request
jobs:
  empty:
    runs-on: ubuntu-latest
    steps: []
  a:
    needs: ghost
    runs-on: ubuntu-latest
    steps:
      - run: npm test
  b:
    needs: empty
    runs-on: ubuntu-latest
    steps:
      - run: npm test
"""
    assert sorted(_opt21_jobs(tmp_path, content)) == ["a", "b"]


def test_opt21_gate_suppression_leaves_a_debug_trace(tmp_path: Path):
    import os
    _write_workflow(tmp_path, "ci.yml", "name: CI\non: pull_request\njobs:\n" +
                    _OPT21_LINT_GATE + """  e2e:
    needs: lint
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
""")
    result = subprocess.run(
        [sys.executable, str(_SCAN_SCRIPT), "--root", str(tmp_path)],
        capture_output=True, text=True, check=True,
        env={**os.environ, "STARSLING_LOG_LEVEL": "DEBUG"},
    )
    assert "OPT21" not in _patterns(json.loads(result.stdout))
    assert re.search(r"OPT21 not flagged: job e2e\b", result.stderr)


# More work dressed as a check: flags before the build verb, a check piped or
# chained into other work, a hyphenated script name, a lint that cannot fail,
# runners and scripts outside the check vocabulary, and job or step shapes
# that change what runs (a local composite action, a custom shell).
@pytest.mark.parametrize("step", [
    pytest.param("- name: Lint and test\n        run: make -j4 test", id="make-flag-then-test"),
    pytest.param("- name: Check\n        run: go -C sub test ./...", id="go-flag-then-test"),
    pytest.param("- name: Check\n        run: npm --prefix web test", id="npm-flag-then-test"),
    pytest.param("- name: Check\n        run: cargo +nightly build --release",
                 id="cargo-toolchain-then-build"),
    pytest.param("- name: Check it compiles\n        run: cmake -B build && cmake --build build -j",
                 id="cmake-build"),
    pytest.param("- name: Check\n        run: gradle --no-daemon check", id="gradle-check"),
    pytest.param("- run: eslint . | ./heavy.sh", id="lint-piped-into-other-work"),
    pytest.param("- run: pre-commit run --all-files || ./run-integration-tests.sh",
                 id="lint-or-other-work"),
    pytest.param("- run: ./scripts/lint-and-test.sh", id="lint-and-test-script"),
    pytest.param("- run: make lint-and-test", id="make-lint-and-test"),
    pytest.param("- run: flake8 --exit-zero .", id="lint-with-exit-zero"),
    pytest.param("- name: Check everything\n        run: cargo nextest run", id="named-check-runs-nextest"),
    pytest.param("- name: Verify\n        run: make", id="named-check-runs-bare-make"),
    pytest.param("- name: Check build\n        run: make -j4", id="named-check-runs-make-j4"),
    pytest.param("- name: Check\n        run: turbo run test", id="named-check-runs-turbo"),
    pytest.param("- name: Ensure\n        run: ./scripts/e2e.sh", id="named-check-runs-e2e-script"),
    pytest.param("- name: Check\n        run: bash ci/run_tests.sh", id="named-check-runs-test-script"),
    pytest.param("- name: Check types\n        run: tsc -b", id="named-check-runs-tsc-build"),
    pytest.param("- name: Validate\n        run: terraform plan", id="named-check-runs-terraform-plan"),
    pytest.param("- uses: ./setup-and-test\n      - run: npm run lint", id="local-composite-action"),
    pytest.param("- run: ruff check .\n        shell: bash -c 'pytest' {0}", id="custom-shell"),
])
def test_opt21_still_flags_a_wait_on_work_dressed_as_a_check(tmp_path: Path, step: str):
    content = ("name: CI\non: pull_request\njobs:\n  dep:\n    runs-on: ubuntu-latest\n"
               "    steps:\n      - uses: actions/checkout@v4\n      " + step + "\n" +
               """  e2e:
    needs: dep
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
""")
    assert _opt21_jobs(tmp_path, content) == ["e2e"]


@pytest.mark.parametrize("gate", [
    pytest.param("    steps:\n      - wait: all\n      - run: ruff check .\n", id="control-step"),
    pytest.param("    defaults:\n      run:\n        shell: bash -c 'pytest' {0}\n"
                 "    steps:\n      - run: ruff check .\n", id="job-default-shell"),
])
def test_opt21_still_flags_a_wait_on_a_gate_whose_steps_are_not_plain(tmp_path: Path, gate: str):
    content = ("name: CI\non: pull_request\njobs:\n  dep:\n    runs-on: ubuntu-latest\n" +
               gate + """  e2e:
    needs: dep
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
""")
    assert _opt21_jobs(tmp_path, content) == ["e2e"]


def test_opt21_still_flags_a_wait_through_a_gate_that_waits_on_a_build(tmp_path: Path):
    # `e2e` really waits for `build` through the gate, so the gate is not cheap.
    content = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: make build
  lint:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: ruff check .
  e2e:
    needs: lint
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
"""
    assert _opt21_jobs(tmp_path, content) == ["e2e", "lint"]


@pytest.mark.parametrize("prefix", ["      - run: ", "      - name: Verify\n        run: "])
def test_opt21_gate_classification_stays_fast_on_a_long_flag_run(tmp_path: Path, prefix: str):
    # A runner prefix followed by many flags and an unknown command must not
    # send the check-line or inline-script regex into exponential backtracking.
    import time
    flags = " ".join(f"--flag{i}" for i in range(16))
    content = ("name: CI\non: pull_request\njobs:\n  dep:\n    runs-on: ubuntu-latest\n"
               "    steps:\n" + prefix + "uv run " + flags + " python zzz\n" + """  e2e:
    needs: dep
    runs-on: ubuntu-latest
    steps:
      - run: npm test
""")
    t0 = time.monotonic()
    assert _opt21_jobs(tmp_path, content) == ["e2e"]
    assert time.monotonic() - t0 < 5


def test_opt21_still_flags_a_job_needing_a_gate_and_an_unused_build(tmp_path: Path):
    content = ("name: CI\non: pull_request\njobs:\n" + _OPT21_LINT_GATE +
               """  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm ci
      - run: npm run build
  e2e:
    needs: [lint, build]
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
""")
    assert _opt21_jobs(tmp_path, content) == ["e2e"]


def test_opt21_still_flags_a_gate_wait_the_job_runs_through(tmp_path: Path):
    # `if: always()` runs the job whether the gate passed or failed, so the
    # edge gates nothing: it is pure ordering, still an OPT21 candidate.
    content = ("name: CI\non: pull_request\njobs:\n" + _OPT21_LINT_GATE +
               """  e2e:
    needs: lint
    if: always()
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
""")
    assert _opt21_jobs(tmp_path, content) == ["e2e"]


def test_opt21_not_flagged_on_a_lint_gate(tmp_path: Path):
    content = ("name: CI\non: pull_request\njobs:\n" + _OPT21_LINT_GATE +
               """  e2e:
    needs: lint
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
""")
    assert _opt21_jobs(tmp_path, content) == []


def test_opt27_duplicate_setup_node(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  release:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-node@v4
        with:
          node-version: 18
      - uses: actions/setup-node@v4
        with:
          node-version: 20
"""
    assert "OPT27" in _scan_one(tmp_path, pos)


def test_opt27_negative_single(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-node@v4
"""
    assert "OPT27" not in _scan_one(tmp_path, neg)


def test_opt29_merge_group_step_skip(tmp_path: Path):
    pos = """name: CI
on:
  pull_request:
  merge_group:
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - if: github.event_name != 'merge_group'
        run: pnpm test
"""
    assert "OPT29" in _scan_one(tmp_path, pos)


def test_opt29_negative_job_level_if(tmp_path: Path):
    neg = """name: CI
on:
  merge_group:
jobs:
  test:
    if: github.event_name != 'merge_group'
    runs-on: ubuntu-latest
    steps:
      - run: pnpm test
"""
    assert "OPT29" not in _scan_one(tmp_path, neg)


def test_opt108_comment_filter_inside_step_still_starts_a_runner(tmp_path: Path):
    workflow = """name: Comment command
on:
  issue_comment:
    types: [created]
jobs:
  react:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/github-script@v7
        with:
          script: |
            const body = context.payload.comment.body;
            if (!body.includes('/')) return;
            await react(body);
"""
    _write_workflow(tmp_path, "comment.yml", workflow)

    finding = next(
        row for row in _scan(tmp_path)["findings"] if row["pattern"] == "OPT108"
    )
    assert finding["affected_jobs"] == ["react"]
    assert "job-level `if:`" in finding["evidence"]
    assert "Runner-minute effect: saving" in finding["evidence"]


def test_opt108_comment_filter_at_job_level_skips_the_runner(tmp_path: Path):
    workflow = """name: Comment command
on:
  issue_comment:
    types: [created]
jobs:
  react:
    if: contains(github.event.comment.body, '/')
    runs-on: ubuntu-latest
    steps:
      - uses: actions/github-script@v7
        with:
          script: |
            const body = context.payload.comment.body;
            if (!body.includes('/')) return;
            await react(body);
"""
    assert "OPT108" not in _scan_one(tmp_path, workflow, "comment.yml")


def test_opt111_automated_review_runs_on_every_pr_push(tmp_path: Path):
    workflow = """name: Automated review
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Review pull request
        uses: example/automated-code-review@v2
"""
    _write_workflow(tmp_path, "review.yml", workflow)

    findings = [
        row for row in _scan(tmp_path)["findings"] if row["pattern"] == "OPT111"
    ]
    assert len(findings) == 1
    finding = findings[0]
    assert finding["affected_jobs"] == ["review"]
    assert "synchronize" in finding["evidence"]
    assert "quiet window" in finding["evidence"]
    assert "explicit re-review" in finding["evidence"]
    assert "Runner-minute effect: saving" in finding["evidence"]
    assert (
        "runner-minute saving: unsized (static finding: the scan samples none of "
        "the review job's runs" in finding["evidence"]
    )
    assert "+" not in finding["evidence"]


def test_opt111_review_once_with_explicit_rereview_stays_quiet(tmp_path: Path):
    workflow = """name: Automated review
on:
  pull_request:
    types: [opened, ready_for_review]
  issue_comment:
    types: [created]
jobs:
  review:
    if: >-
      github.event_name == 'pull_request' ||
      contains(github.event.comment.body, '@reviewer re-review')
    runs-on: ubuntu-latest
    steps:
      - name: Review pull request
        uses: example/automated-code-review@v2
"""
    assert "OPT111" not in _scan_one(tmp_path, workflow, "review.yml")


def test_opt111_explicit_comment_review_job_does_not_inherit_sync_trigger(
        tmp_path: Path):
    workflow = """name: Automated review
on: [pull_request, issue_comment]
jobs:
  review:
    if: >-
      github.event_name == 'issue_comment' &&
      contains(github.event.comment.body, '@reviewer re-review')
    runs-on: ubuntu-latest
    steps:
      - name: Review pull request
        uses: example/automated-code-review@v2
"""
    assert "OPT111" not in _scan_one(tmp_path, workflow, "review.yml")


def test_opt111_non_review_job_on_synchronize_stays_quiet(tmp_path: Path):
    workflow = """name: CI
on:
  pull_request:
    types: [opened, synchronize]
jobs:
  tests:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm test
"""
    assert "OPT111" not in _scan_one(tmp_path, workflow)


def test_opt111_review_after_a_quiet_window_stays_quiet(tmp_path: Path):
    workflow = """name: Automated review
on: pull_request
jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - name: Wait for a quiet window
        run: sleep 10m
      - name: Review pull request
        uses: example/automated-code-review@v2
"""
    assert "OPT111" not in _scan_one(tmp_path, workflow, "review.yml")


def test_opt111_unreadable_event_guard_holds_back_the_finding(tmp_path: Path):
    workflow = """name: Automated review
on: pull_request
jobs:
  review:
    if: contains(fromJSON(vars.REVIEW_EVENTS), github.event.action)
    runs-on: ubuntu-latest
    steps:
      - name: Review pull request
        uses: example/automated-code-review@v2
"""
    assert "OPT111" not in _scan_one(tmp_path, workflow, "review.yml")


@pytest.mark.parametrize("step", [
    'run: gh pr review --approve "$PR_URL"',
    "run: gh api repos/$REPO/pulls/$PR/reviews --jq 'length'",
    """uses: actions/github-script@v7
        with:
          script: |
            await github.rest.pulls.createReview({pull_number, event: 'APPROVE'})""",
    """uses: actions/github-script@v7
        with:
          script: |
            await github.rest.pulls.createReview({
              pull_number,
              event: 'APPROVE',
            })""",
])
def test_opt111_approval_or_review_read_is_not_an_automated_review(
        tmp_path: Path, step: str):
    workflow = f"""name: Approvals
on: pull_request
jobs:
  approvals:
    runs-on: ubuntu-latest
    steps:
      - {step}
"""
    assert "OPT111" not in _scan_one(tmp_path, workflow, "approve.yml")


def test_opt111_posted_comment_review_from_a_command_fires(tmp_path: Path):
    workflow = """name: Automated review
on: pull_request
jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - run: |
          body="$(./scripts/review.sh)"
          gh api -X POST repos/$REPO/pulls/$PR/reviews -f event=COMMENT -f body="$body"
"""
    assert "OPT111" in _scan_one(tmp_path, workflow, "review.yml")


def test_opt111_step_guard_reviewing_only_on_open_stays_quiet(tmp_path: Path):
    workflow = """name: Automated review
on: pull_request
jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - if: github.event.action == 'opened' || github.event.action == 'ready_for_review'
        uses: example/automated-code-review@v2
"""
    assert "OPT111" not in _scan_one(tmp_path, workflow, "review.yml")


@pytest.mark.parametrize("guard", [
    "contains(github.event.comment.body, '/review')",
    "github.event.label.name == 'ai-review'",
    "steps.gate.outputs.review == 'true'",
])
def test_opt111_explicit_trigger_or_unread_gate_holds_back(
        tmp_path: Path, guard: str):
    workflow = f"""name: Automated review
on:
  pull_request:
    types: [opened, synchronize, labeled]
  issue_comment:
    types: [created]
jobs:
  review:
    if: {guard}
    runs-on: ubuntu-latest
    steps:
      - uses: example/automated-code-review@v2
"""
    assert "OPT111" not in _scan_one(tmp_path, workflow, "review.yml")
    step_guarded = workflow.replace(f"    if: {guard}\n", "").replace(
        "      - uses: example/automated-code-review@v2",
        f"      - id: gate\n        run: ./gate.sh\n"
        f"      - if: {guard}\n        uses: example/automated-code-review@v2")
    assert "OPT111" not in _scan_one(tmp_path, step_guarded, "review.yml")


def test_opt111_step_guard_admitting_synchronize_still_fires(tmp_path: Path):
    workflow = """name: Automated review
on: pull_request
jobs:
  review:
    if: github.event.pull_request.draft == false
    runs-on: ubuntu-latest
    steps:
      - if: github.event.action == 'opened' || github.event.action == 'synchronize'
        uses: anthropics/claude-code-action@v1
"""
    assert "OPT111" in _scan_one(tmp_path, workflow, "review.yml")


def test_opt111_quiet_window_in_an_upstream_job_stays_quiet(tmp_path: Path):
    workflow = """name: Automated review
on: pull_request
concurrency:
  group: review-${{ github.event.pull_request.number }}
  cancel-in-progress: true
jobs:
  settle:
    runs-on: ubuntu-latest
    steps:
      - run: sleep 300
  prepare:
    needs: settle
    runs-on: ubuntu-latest
    steps:
      - run: echo ready
  review:
    needs: [prepare]
    runs-on: ubuntu-latest
    steps:
      - uses: example/automated-code-review@v2
"""
    assert "OPT111" not in _scan_one(tmp_path, workflow, "review.yml")


@pytest.mark.parametrize("action", [
    "example/auto-assign-reviewer-by-files@v1",
    "example/reviewer-lottery@v3",
    "example/pr-review-reminder@v1",
])
def test_opt111_reviewer_assignment_action_is_not_a_review(
        tmp_path: Path, action: str):
    workflow = f"""name: Assign reviewers
on: pull_request
jobs:
  assign:
    runs-on: ubuntu-latest
    steps:
      - uses: {action}
"""
    assert "OPT111" not in _scan_one(tmp_path, workflow, "assign.yml")


def test_opt111_ai_codereviewer_action_fires(tmp_path: Path):
    workflow = """name: Automated review
on: pull_request
jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: example/ai-codereviewer@main
"""
    assert "OPT111" in _scan_one(tmp_path, workflow, "review.yml")


_OPT114_LOCK = '{"lockfileVersion": 3, "packages": {}}\n'


def _write_opt114_repo(tmp_path: Path, workflow_steps: str, files: dict[str, str], *,
                       on: str = "pull_request", job_extra: str = "",
                       workflow_extra: str = "") -> None:
    """A repository with one CI job whose steps are ``workflow_steps``."""
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    _write_workflow(tmp_path, "image.yml", f"""name: Image CI
on: {on}
{workflow_extra}jobs:
  image:
    runs-on: ubuntu-latest
{job_extra}    steps:
      - uses: actions/checkout@v4
{workflow_steps}""")


def _write_opt114_fixture(tmp_path: Path, docker_commands: str, *, host: str = "npm ci") -> None:
    """Host ``npm ci`` and the image install read the same root lockfile."""
    _write_opt114_repo(tmp_path, f"""      - run: {host}
      - uses: docker/build-push-action@v6
        with:
          context: .
          file: Dockerfile
""", {
        "package.json": "{}\n",
        "package-lock.json": _OPT114_LOCK,
        "Dockerfile": ("FROM node:22\nWORKDIR /app\n"
                       "COPY package.json package-lock.json ./\n" + docker_commands),
    })


def _opt114_findings(tmp_path: Path) -> list[dict]:
    return [row for row in _scan(tmp_path)["findings"] if row["pattern"] == "OPT114"]


def test_opt114_docker_npm_audit_repeats_host_advisory_lookup(tmp_path: Path):
    _write_opt114_fixture(
        tmp_path,
        "RUN npm ci\nRUN npm run build && npm prune --omit=dev\n",
    )

    findings = _opt114_findings(tmp_path)
    assert len(findings) == 1, findings
    finding = findings[0]
    assert finding["affected_jobs"] == ["image"]
    assert "npm ci" in finding["evidence"]
    assert "npm prune" in finding["evidence"]
    assert "Runner-minute effect: saving" in finding["evidence"]
    assert "unsized" in finding["evidence"]


@pytest.mark.parametrize(
    ("docker_commands", "host"),
    [
        ("RUN npm ci --no-audit\nRUN npm prune --omit=dev --no-audit\n", "npm ci"),
        ("RUN npm ci\nRUN npm prune --omit=dev\n", "npm ci --no-audit"),
        ("RUN npm ci\nRUN npm prune --omit=dev\n", "pnpm install"),
        ("RUN NPM_CONFIG_AUDIT=$AUDIT npm ci\n", "npm ci"),
        ("RUN npm ci\n", "NPM_CONFIG_AUDIT=$NPM_AUDIT npm ci"),
    ],
)
def test_opt114_stays_silent_without_duplicate_audit_reporting(
    tmp_path: Path, docker_commands: str, host: str,
):
    _write_opt114_fixture(tmp_path, docker_commands, host=host)

    assert "OPT114" not in _patterns(_scan(tmp_path))


def test_opt114_host_install_in_image_context_directory_fires(tmp_path: Path):
    # The host install and the image both read worker/package-lock.json.
    _write_opt114_repo(tmp_path, """      - run: npm ci
        working-directory: worker
      - uses: docker/build-push-action@v6
        with:
          context: worker
""", {
        "worker/package.json": "{}\n",
        "worker/package-lock.json": _OPT114_LOCK,
        "worker/Dockerfile": ("FROM node:22\nCOPY package*.json ./\nRUN npm ci\n"),
    })

    assert [row["affected_jobs"] for row in _opt114_findings(tmp_path)] == [["image"]]


def test_opt114_inherited_working_directory_npmrc_disables_host_audit(tmp_path: Path):
    # `defaults.run.working-directory: app` puts the bare host `npm ci` under
    # app/.npmrc, which turns audit off: the image lookup is the only report.
    _write_opt114_repo(tmp_path, """      - run: npm ci
      - run: docker build -f ../Dockerfile ..
""", {
        "app/package.json": "{}\n",
        "app/package-lock.json": _OPT114_LOCK,
        "app/.npmrc": "audit=false\n",
        "Dockerfile": ("FROM node:22\nCOPY app/package.json app/package-lock.json ./\n"
                       "RUN npm ci\n"),
    }, job_extra="    defaults:\n      run:\n        working-directory: app\n")

    assert _opt114_findings(tmp_path) == []


@pytest.mark.parametrize("host_step", [
    "      - run: cd tools && npm ci\n",
    "      - run: npm ci --prefix tools\n",
    "      - run: npm ci\n        working-directory: ${{ matrix.dir }}\n",
])
def test_opt114_unresolved_host_install_directory_withholds(tmp_path: Path, host_step: str):
    _write_opt114_repo(tmp_path, host_step + """      - uses: docker/build-push-action@v6
        with:
          context: .
""", {
        "package.json": "{}\n",
        "package-lock.json": _OPT114_LOCK,
        "tools/package.json": "{}\n",
        "tools/package-lock.json": _OPT114_LOCK,
        "Dockerfile": "FROM node:22\nCOPY package*.json ./\nRUN npm ci\n",
    })

    assert _opt114_findings(tmp_path) == []


def test_opt114_conditional_host_install_does_not_cover_every_build(tmp_path: Path):
    # Push builds run the image install but skip the host audit.
    _write_opt114_repo(tmp_path, """      - run: npm ci
        if: github.event_name == 'pull_request'
      - uses: docker/build-push-action@v6
        with:
          context: .
""", {
        "package.json": "{}\n",
        "package-lock.json": _OPT114_LOCK,
        "Dockerfile": "FROM node:22\nCOPY package*.json ./\nRUN npm ci\n",
    }, on="[push, pull_request]")

    assert _opt114_findings(tmp_path) == []


def test_opt114_host_and_build_under_the_same_condition_fire(tmp_path: Path):
    _write_opt114_repo(tmp_path, """      - run: npm ci
        if: github.event_name == 'pull_request'
      - uses: docker/build-push-action@v6
        if: github.event_name == 'pull_request'
        with:
          context: .
""", {
        "package.json": "{}\n",
        "package-lock.json": _OPT114_LOCK,
        "Dockerfile": "FROM node:22\nCOPY package*.json ./\nRUN npm ci\n",
    }, on="[push, pull_request]")

    assert len(_opt114_findings(tmp_path)) == 1


def test_opt114_image_with_separate_lockfile_is_not_a_duplicate(tmp_path: Path):
    # Host `npm ci` audits the root tools; the image installs worker's own lockfile.
    _write_opt114_repo(tmp_path, """      - run: npm ci
      - uses: docker/build-push-action@v6
        with:
          context: worker
""", {
        "package.json": "{}\n",
        "package-lock.json": _OPT114_LOCK,
        "worker/package.json": "{}\n",
        "worker/package-lock.json": _OPT114_LOCK,
        "worker/Dockerfile": "FROM node:22\nCOPY package*.json ./\nRUN npm ci\n",
    })

    assert _opt114_findings(tmp_path) == []


def test_opt114_host_heredoc_text_is_not_an_install(tmp_path: Path):
    _write_opt114_repo(tmp_path, """      - run: |
          cat <<'EOF'
          npm ci
          EOF
      - uses: docker/build-push-action@v6
        with:
          context: .
""", {
        "package.json": "{}\n",
        "package-lock.json": _OPT114_LOCK,
        "Dockerfile": "FROM node:22\nCOPY package*.json ./\nRUN npm ci\n",
    })

    assert _opt114_findings(tmp_path) == []


@pytest.mark.parametrize("docker_run", [
    "RUN cat > /usr/local/bin/setup.sh <<'EOF'\nnpm ci\nEOF\n",
    "RUN echo 'npm ci; npm prune' > /notes.txt\n",
])
def test_opt114_image_text_that_is_not_run_stays_quiet(tmp_path: Path, docker_run: str):
    _write_opt114_fixture(tmp_path, docker_run)

    assert _opt114_findings(tmp_path) == []


def test_opt114_unselected_stage_install_stays_quiet(tmp_path: Path):
    _write_opt114_repo(tmp_path, """      - run: npm ci
      - uses: docker/build-push-action@v6
        with:
          context: .
          target: runtime
""", {
        "package.json": "{}\n",
        "package-lock.json": _OPT114_LOCK,
        "Dockerfile": ("FROM node:22 AS dev\nCOPY package*.json ./\nRUN npm ci\n"
                       "FROM node:22-slim AS runtime\nCOPY server.js ./\n"
                       "FROM dev AS test\nRUN npm test\n"),
    })

    assert _opt114_findings(tmp_path) == []


def test_opt114_unrelated_stage_audit_setting_does_not_hide_selected_stage(
    tmp_path: Path,
):
    _write_opt114_fixture(tmp_path, (
        "RUN npm ci\n"
        "FROM node:22 AS tools\nENV NPM_CONFIG_AUDIT=false\nRUN npm install -g x\n"
        "FROM node:22-slim AS runtime\nCOPY --from=0 /app /app\n"
    ))

    findings = _opt114_findings(tmp_path)
    assert len(findings) == 1, findings
    assert "`npm ci`" in findings[0]["evidence"]
    assert "npm install" not in findings[0]["evidence"]


@pytest.mark.parametrize(("docker_commands", "fires"), [
    # A setting that reaches the image before the install turns its audit off.
    ("COPY docker.npmrc ./.npmrc\nRUN npm ci\n", False),
    ("ENV NPM_CONFIG_AUDIT=false\nRUN npm ci\n", False),
    ("ARG NPM_CONFIG_AUDIT\nRUN npm ci\n", False),
    ("RUN npm config set audit false && npm ci\n", False),
    # A setting applied only after the install does not cover it.
    ("RUN npm ci\nENV NPM_CONFIG_AUDIT=false\n", True),
])
def test_opt114_image_audit_settings_follow_docker_order(
    tmp_path: Path, docker_commands: str, fires: bool,
):
    _write_opt114_fixture(tmp_path, docker_commands)
    (tmp_path / "docker.npmrc").write_text("audit=false\n", encoding="utf-8")

    assert bool(_opt114_findings(tmp_path)) is fires


def test_opt114_context_npmrc_not_copied_into_image_does_not_reach_it(tmp_path: Path):
    # The Dockerfile copies only the manifests, so worker/.npmrc never applies
    # inside the image: its `npm ci` still audits.
    (tmp_path / "worker").mkdir()
    (tmp_path / "worker" / ".npmrc").write_text("audit=false\n", encoding="utf-8")
    (tmp_path / "worker" / "package-lock.json").write_text(_OPT114_LOCK, encoding="utf-8")
    dockerfile = "FROM node:22\nCOPY package-lock.json ./\nRUN npm ci\n"

    commands = scan._opt114_image_npm_commands(
        dockerfile, tmp_path / "worker", tmp_path)

    assert [(verb, copied) for verb, _command, copied in commands] == [
        ("ci", ["worker/package-lock.json"])]
    copied_npmrc = scan._opt114_image_npm_commands(
        "FROM node:22\nCOPY . .\nRUN npm ci\n", tmp_path / "worker", tmp_path)
    assert copied_npmrc == []


def test_opt109_always_failure_reporter_runs_on_healthy_prs(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  test:
    runs-on: ubuntu-latest
    steps:
      - run: npm test
  failure-report:
    needs: [lint, test]
    if: always() && !cancelled()
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          sparse-checkout: scripts/ci-pr-failure-report.mjs
      - name: Classify completed PR failures
        run: node scripts/ci-pr-failure-report.mjs
  gate:
    needs: [lint, test, failure-report]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: test "${{ needs.failure-report.result }}" != failure
"""
    _write_workflow(tmp_path, "ci.yml", workflow)

    findings = [
        row for row in _scan(tmp_path)["findings"] if row["pattern"] == "OPT109"
    ]
    assert len(findings) == 1
    finding = findings[0]
    assert finding["affected_jobs"] == ["failure-report"]
    assert "failure() || cancelled()" in finding["evidence"]
    assert "`needs.failure-report.result` of `success` or `skipped`" in finding["evidence"]
    assert "runner-minute saving: unsized (it saves the reporter's compute" in finding["evidence"]


def test_opt109_failure_only_reporter_stays_quiet(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  test:
    runs-on: ubuntu-latest
    steps:
      - run: npm test
  failure-report:
    needs: [lint, test]
    if: failure() || cancelled()
    runs-on: ubuntu-latest
    steps:
      - run: echo "Check the failed jobs" >> "$GITHUB_STEP_SUMMARY"
"""
    assert "OPT109" not in _scan_one(tmp_path, workflow)


def test_opt109_needs_result_guard_stays_quiet(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  test:
    runs-on: ubuntu-latest
    steps:
      - run: npm test
  failure-report:
    needs: [lint, test]
    if: >-
      always() && !cancelled() &&
      (contains(needs.*.result, 'failure') ||
      contains(needs.*.result, 'cancelled'))
    runs-on: ubuntu-latest
    steps:
      - name: Summarize failures
        run: echo "Check the failed jobs" >> "$GITHUB_STEP_SUMMARY"
"""
    assert "OPT109" not in _scan_one(tmp_path, workflow)


def test_opt109_always_job_with_real_work_is_not_a_reporter(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  test:
    runs-on: ubuntu-latest
    steps:
      - run: npm test
  cleanup-and-report:
    needs: [lint, test]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: npm run cleanup-resources
      - run: echo "Check the failed jobs" >> "$GITHUB_STEP_SUMMARY"
"""
    assert "OPT109" not in _scan_one(tmp_path, workflow)


_OPT109_CHECKS = """name: CI
on: pull_request
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  test:
    runs-on: ubuntu-latest
    steps:
      - run: npm test
"""


def _opt109_findings(tmp_path: Path, workflow: str) -> list[dict]:
    _write_workflow(tmp_path, "ci.yml", workflow)
    data = _scan(tmp_path)
    # A quiet negative must be quiet because the waste is absent, never because
    # the fixture failed to parse.
    assert data["scan_incomplete"] == []
    return [row for row in data["findings"] if row["pattern"] == "OPT109"]


def test_opt109_mixed_run_block_with_real_work_is_not_a_reporter(tmp_path: Path):
    # One `run:` block that cleans up and then appends a summary does real work.
    workflow = _OPT109_CHECKS + """  failure-report:
    needs: [lint, test]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: |
          npm run cleanup-resources
          echo "Check the failed jobs" >> "$GITHUB_STEP_SUMMARY"
"""
    assert _opt109_findings(tmp_path, workflow) == []


def test_opt109_results_reporter_without_failure_scope_stays_quiet(tmp_path: Path):
    # A job that posts every run's results is wanted on green runs too.
    workflow = _OPT109_CHECKS + """  results-comment:
    needs: [lint, test]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: gh pr comment "$PR" --body "lint ${{ needs.lint.result }}, test ${{ needs.test.result }}"
"""
    assert _opt109_findings(tmp_path, workflow) == []


def test_opt109_failure_gated_steps_identify_a_reporter(tmp_path: Path):
    workflow = _OPT109_CHECKS + """  notify:
    needs: [lint, test]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - if: contains(needs.*.result, 'failure')
        run: gh pr comment "$PR" --body "A required check failed"
"""
    findings = _opt109_findings(tmp_path, workflow)
    assert [row["affected_jobs"] for row in findings] == [["notify"]]


def test_opt109_direct_result_comparison_guard_stays_quiet(tmp_path: Path):
    workflow = _OPT109_CHECKS + """  failure-report:
    needs: [lint, test]
    if: always() && (needs.lint.result == 'failure' || needs.test.result == 'failure')
    runs-on: ubuntu-latest
    steps:
      - run: echo "Check the failed jobs" >> "$GITHUB_STEP_SUMMARY"
"""
    assert _opt109_findings(tmp_path, workflow) == []


def test_opt109_reporter_clearing_stale_failure_comment_stays_quiet(tmp_path: Path):
    # On a green rerun this job edits the earlier failure comment; skipping it
    # would leave a stale failure report behind.
    workflow = _OPT109_CHECKS + """  failure-report:
    needs: [lint, test]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: gh pr comment "$PR" --edit-last --body "Checks ${{ needs.test.result }}"
"""
    assert _opt109_findings(tmp_path, workflow) == []


def test_opt109_shared_setup_upstream_is_covered_transitively(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  setup:
    runs-on: ubuntu-latest
    steps:
      - run: npm ci
  lint:
    needs: setup
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  test:
    needs: setup
    runs-on: ubuntu-latest
    steps:
      - run: npm test
  failure-report:
    needs: [lint, test]
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - run: echo "Check the failed jobs" >> "$GITHUB_STEP_SUMMARY"
"""
    findings = _opt109_findings(tmp_path, workflow)
    assert [row["affected_jobs"] for row in findings] == [["failure-report"]]


def test_opt109_reporter_missing_an_independent_check_stays_quiet(tmp_path: Path):
    workflow = _OPT109_CHECKS + """  docs:
    runs-on: ubuntu-latest
    steps:
      - run: npm run docs
  failure-report:
    needs: [lint, test]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: echo "Check the failed jobs" >> "$GITHUB_STEP_SUMMARY"
"""
    assert _opt109_findings(tmp_path, workflow) == []


def test_opt109_evidence_says_how_the_downstream_gate_accepts_the_skip(tmp_path: Path):
    workflow = _OPT109_CHECKS + """  failure-report:
    needs: [lint, test]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: echo "Check the failed jobs" >> "$GITHUB_STEP_SUMMARY"
  gate:
    needs: [lint, test, failure-report]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: test "${{ needs.failure-report.result }}" = success
"""
    [finding] = _opt109_findings(tmp_path, workflow)
    evidence = finding["evidence"]
    # The gate is named, keeps a status function, and accepts `skipped` from the
    # reporter only while every workload check must still succeed.
    assert "`gate`" in evidence
    assert "keep `if: always()`" in evidence
    assert "`needs.failure-report.result` of `success` or `skipped`" in evidence
    assert "every workload check to be `success`" in evidence
    assert "a skipped job reports success" in evidence
    # Its current success-only comparison is called out as the line to change.
    assert "currently compares a result against `success`" in evidence
    # The gate waits on the reporter, so the skip also shortens the healthy path.
    assert "healthy path to `gate`" in evidence
    assert "runner-minute saving: unsized (" in evidence


def test_opt109_gate_without_status_function_is_told_to_add_one(tmp_path: Path):
    workflow = _OPT109_CHECKS + """  failure-report:
    needs: [lint, test]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: echo "Check the failed jobs" >> "$GITHUB_STEP_SUMMARY"
  gate:
    needs: [lint, test, failure-report]
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
"""
    [finding] = _opt109_findings(tmp_path, workflow)
    assert "`gate` needs this reporter: add `if: always()`" in finding["evidence"]


def test_opt109_aggregate_gate_that_fails_the_run_is_not_a_reporter(tmp_path: Path):
    # A gate that exits non-zero is the required check itself, not a reporter.
    workflow = _OPT109_CHECKS + """  fail-if-any-check-failed:
    needs: [lint, test]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: |
          if [[ "${{ contains(needs.*.result, 'failure') }}" == "true" ]]; then
            echo "A required check failed"
            exit 1
          fi
"""
    assert _opt109_findings(tmp_path, workflow) == []


def test_opt109_cancelled_exclusion_is_preserved_in_the_recommendation(tmp_path: Path):
    workflow = _OPT109_CHECKS + """  failure-report:
    needs: [lint, test]
    if: always() && !cancelled()
    runs-on: ubuntu-latest
    steps:
      - run: echo "Check the failed jobs" >> "$GITHUB_STEP_SUMMARY"
"""
    [finding] = _opt109_findings(tmp_path, workflow)
    assert "use `if: failure()`" in finding["evidence"]


def test_opt108_unrelated_job_author_guard_does_not_cover_body_filter(tmp_path: Path):
    workflow = """name: Comment command
on: pull_request_review_comment
jobs:
  react:
    if: github.actor != 'automation[bot]'
    runs-on: ubuntu-latest
    steps:
      - if: contains(github.event.comment.body, '/review')
        run: node scripts/review.mjs
"""
    assert "OPT108" in _scan_one(tmp_path, workflow, "review-comment.yml")


def test_opt108_ordinary_return_value_is_not_a_comment_rejection(tmp_path: Path):
    workflow = """name: Comment recorder
on: issue_comment
jobs:
  record:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/github-script@v7
        with:
          script: |
            function commentBody() {
              return context.payload.comment.body;
            }
            await record(commentBody());
"""
    assert "OPT108" not in _scan_one(tmp_path, workflow, "comment.yml")


def test_opt108_setup_before_filtered_handler_still_fires(tmp_path: Path):
    workflow = """name: Comment command
on: issue_comment
jobs:
  react:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
      - run: npm ci
      - uses: actions/github-script@v7
        with:
          script: |
            const body = context.payload.comment.body;
            if (!body.includes('/')) return;
            await react(body);
"""
    assert "OPT108" in _scan_one(tmp_path, workflow, "comment.yml")


def test_opt108_setup_alone_with_unfiltered_work_stays_quiet(tmp_path: Path):
    workflow = """name: Comment recorder
on: issue_comment
jobs:
  record:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: node scripts/record-comment.mjs
      - if: contains(github.event.comment.body, '/react')
        run: node scripts/react.mjs
"""
    assert "OPT108" not in _scan_one(tmp_path, workflow, "comment.yml")


def test_opt108_chained_setup_and_required_work_stays_quiet(tmp_path: Path):
    workflow = """name: Comment recorder
on: issue_comment
jobs:
  record:
    runs-on: ubuntu-latest
    steps:
      - run: npm ci && node scripts/record-comment.mjs
      - if: contains(github.event.comment.body, '/react')
        run: node scripts/react.mjs
"""
    assert "OPT108" not in _scan_one(tmp_path, workflow, "comment.yml")


def test_opt108_early_return_unrelated_to_the_comment_stays_quiet(tmp_path: Path):
    workflow = """name: Comment recorder
on: issue_comment
jobs:
  record:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/github-script@v7
        with:
          script: |
            const body = context.payload.comment.body;
            if (!process.env.TOKEN) return;
            await record(body);
"""
    assert "OPT108" not in _scan_one(tmp_path, workflow, "comment.yml")


def test_opt108_shell_exit_on_env_aliased_comment_body_fires(tmp_path: Path):
    workflow = """name: Comment command
on: issue_comment
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - env:
          BODY: ${{ github.event.comment.body }}
        run: |
          if [[ "$BODY" != /deploy* ]]; then exit 0; fi
          ./deploy.sh
"""
    assert "OPT108" in _scan_one(tmp_path, workflow, "comment.yml")


def test_opt108_job_sender_guard_covers_step_author_filter(tmp_path: Path):
    workflow = """name: Comment command
on: issue_comment
jobs:
  cmd:
    if: github.event.sender.type != 'Bot'
    runs-on: ubuntu-latest
    steps:
      - if: github.event.comment.user.type != 'Bot'
        run: node run.mjs
"""
    assert "OPT108" not in _scan_one(tmp_path, workflow, "comment.yml")


def test_opt108_step_author_association_filter_fires(tmp_path: Path):
    workflow = """name: Comment command
on: issue_comment
jobs:
  cmd:
    runs-on: ubuntu-latest
    steps:
      - if: github.event.comment.author_association == 'MEMBER'
        run: node run.mjs
"""
    assert "OPT108" in _scan_one(tmp_path, workflow, "comment.yml")


def test_opt108_unreadable_parallel_group_holds_the_finding_back(tmp_path: Path):
    """The unread group may hold work every comment needs, so "every step is
    filtered" cannot be known for the job."""
    workflow = """name: Comment recorder
on: issue_comment
jobs:
  record:
    runs-on: ubuntu-latest
    steps:
      - parallel:
          run: node scripts/record-comment.mjs
      - if: contains(github.event.comment.body, '/react')
        run: node scripts/react.mjs
"""
    _write_workflow(tmp_path, "comment.yml", workflow)
    data = _scan(tmp_path)
    assert "OPT108" not in _patterns(data)
    gaps = [g for g in data["scan_incomplete"] if g["path"] == ".github/workflows/comment.yml"]
    assert gaps and "job_has_an_unreadable_parallel_group" in gaps[0]["reason"], gaps


def test_opt108_optional_reaction_does_not_make_required_job_skippable(tmp_path: Path):
    workflow = """name: Comment recorder
on: issue_comment
jobs:
  record:
    runs-on: ubuntu-latest
    steps:
      - run: node scripts/record-comment.mjs
      - if: contains(github.event.comment.body, '/react')
        run: node scripts/react.mjs
"""
    assert "OPT108" not in _scan_one(tmp_path, workflow, "comment.yml")


def test_opt108_setup_before_filtered_handler_still_reports(tmp_path: Path):
    workflow = """name: Comment command
on: issue_comment
jobs:
  react:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/github-script@v7
        with:
          script: |
            const body = context.payload.comment.body;
            if (!body.includes('/')) return;
            await react(body);
"""
    assert "OPT108" in _scan_one(tmp_path, workflow, "comment.yml")


def test_opt31_conditional_setup(tmp_path: Path):
    pos = """name: CI
on: pull_request
jobs:
  web:
    runs-on: ubuntu-latest
    steps:
      - run: npx playwright install --with-deps chromium
      - if: env.CLERK_SECRET_KEY != ''
        run: npx playwright test smoke
"""
    assert "OPT31" in _scan_one(tmp_path, pos)


def test_opt31_negative_install_also_gated(tmp_path: Path):
    neg = """name: CI
on: pull_request
jobs:
  web:
    runs-on: ubuntu-latest
    steps:
      - if: env.CLERK_SECRET_KEY != ''
        run: npx playwright install --with-deps chromium
      - if: env.CLERK_SECRET_KEY != ''
        run: npx playwright test smoke
"""
    assert "OPT31" not in _scan_one(tmp_path, neg)


def test_opt31_needs_result_check_after_setup_pays_setup_on_failure(
        tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  coverage-core:
    runs-on: ubuntu-latest
    steps:
      - run: go test ./... -coverprofile=core.out
  coverage-cli:
    runs-on: ubuntu-latest
    steps:
      - run: go test ./cmd/... -coverprofile=cli.out
  coverage:
    needs: [coverage-core, coverage-cli]
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-go@v6
        with: {go-version: '1.26'}
      - name: Require all coverage producers
        env:
          CORE_RESULT: ${{ needs['coverage-core'].result }}
          CLI_RESULT: ${{ needs['coverage-cli'].result }}
        run: |
          printf 'core=%s cli=%s\\n' "${CORE_RESULT:-missing}" "${CLI_RESULT:-missing}"
          [[ "${CORE_RESULT:-}" == success && "${CLI_RESULT:-}" == success ]]
      - run: go tool cover -func=core.out
"""
    _write_workflow(tmp_path, "ci.yml", workflow)

    findings = [
        row for row in _scan(tmp_path)["findings"] if row["pattern"] == "OPT31"
    ]
    assert len(findings) == 1
    finding = findings[0]
    assert finding["affected_jobs"] == ["coverage"]
    assert "before checkout and toolchain setup" in finding["evidence"]
    assert "Runner-minute effect: saving" in finding["evidence"]


def test_opt31_needs_result_check_first_stays_quiet(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  coverage:
    needs: [coverage-core, coverage-cli]
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - name: Require all coverage producers
        env:
          CORE_RESULT: ${{ needs['coverage-core'].result }}
          CLI_RESULT: ${{ needs['coverage-cli'].result }}
        run: '[[ "$CORE_RESULT" == success && "$CLI_RESULT" == success ]]'
      - uses: actions/checkout@v4
      - uses: actions/setup-go@v6
"""
    assert "OPT31" not in _scan_one(tmp_path, workflow)


def test_opt31_needs_check_that_runs_a_repository_script_stays_quiet(
        tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  gate:
    needs: [test]
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - env:
          TEST_RESULT: ${{ needs.test.result }}
        run: ./scripts/check-result "$TEST_RESULT"
"""
    assert "OPT31" not in _scan_one(tmp_path, workflow)


def test_opt31_needs_check_that_cannot_fail_the_job_stays_quiet(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  gate:
    needs: [test]
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - continue-on-error: true
        env:
          TEST_RESULT: ${{ needs.test.result }}
        run: 'test "$TEST_RESULT" = success'
"""
    assert "OPT31" not in _scan_one(tmp_path, workflow)


def test_opt31_setup_already_gated_on_needs_success_stays_quiet(tmp_path: Path):
    workflow = """name: CI
on: pull_request
jobs:
  gate:
    needs: [test]
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - if: needs.test.result == 'success'
        uses: actions/checkout@v4
      - env:
          TEST_RESULT: ${{ needs.test.result }}
        run: 'test "$TEST_RESULT" = success'
"""
    assert "OPT31" not in _scan_one(tmp_path, workflow)


_OPT31_MOVE_UNSAFE_GATE = """name: CI
on: pull_request
%(wfextra)sjobs:
  gate:
    needs: [test]
    if: ${{ always() }}
    runs-on: ubuntu-latest
%(jobextra)s    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-go@v6
%(between)s      - name: Gate
%(stepextra)s        env:
          R: ${{ needs.test.result }}
        run: |
%(run)s
"""

_OPT31_MOVE_UNSAFE_CASES = {
    # Each gate reads something checkout, setup or an earlier step provides,
    # so moving it first could change the job's verdict.
    "file-test": dict(run='          [[ "$R" == success && -f go.mod ]]'),
    "then-runs-script": dict(run=(
        '          if [ "$R" = success ]; then ./scripts/report.sh; fi\n'
        '          test "$R" = success')),
    "and-runs-tool": dict(
        run='          test "$R" = success && go tool cover -func=c.out'),
    "pipe-to-script": dict(run='          echo "$R" | ./check'),
    "command-substitution": dict(
        run='          [[ "$(cat VERSION)" == 1 && "$R" == success ]]'),
    "input-redirect": dict(run='          test "$R" = success < input.txt'),
    "step-working-directory": dict(
        stepextra="        working-directory: app\n",
        run='          test "$R" = success'),
    "job-default-working-directory": dict(
        jobextra="    defaults:\n      run:\n        working-directory: app\n",
        run='          test "$R" = success'),
    "workflow-default-shell": dict(
        wfextra="defaults:\n  run:\n    shell: pwsh\n",
        run='          test "$R" = success'),
    "step-custom-shell": dict(
        stepextra="        shell: pwsh\n", run='          test "$R" = success'),
    "variable-from-earlier-step": dict(
        between='      - run: echo "WANT=success" >> "$GITHUB_ENV"\n',
        run='          test "$R" = "$WANT"'),
}


def _opt31_move_unsafe_workflow(**parts: str) -> str:
    fields = {"wfextra": "", "jobextra": "", "between": "", "stepextra": ""}
    fields.update(parts)
    return _OPT31_MOVE_UNSAFE_GATE % fields


def test_opt31_move_unsafe_fixture_fires_when_gate_is_builtin_only(
        tmp_path: Path):
    workflow = _opt31_move_unsafe_workflow(
        stepextra="        shell: bash\n",
        run=('          set -euo pipefail\n'
             '          printf \'%s\\n\' "$R" >> "$GITHUB_STEP_SUMMARY"\n'
             '          [ "$R" = success ] || { echo "test: $R" >&2; exit 1; }'))
    assert "OPT31" in _scan_one(tmp_path, workflow)


@pytest.mark.parametrize("case", sorted(_OPT31_MOVE_UNSAFE_CASES))
def test_opt31_needs_check_that_reads_setup_state_stays_quiet(
        tmp_path: Path, case: str):
    workflow = _opt31_move_unsafe_workflow(**_OPT31_MOVE_UNSAFE_CASES[case])
    assert "OPT31" not in _scan_one(tmp_path, workflow), case


def test_opt33_no_draft_gate_on_matrix(tmp_path: Path):
    pos = """name: CI
on: pull_request
jobs:
  adapters:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        adapter: [prisma, drizzle, kysely]
    steps:
      - run: pnpm test
"""
    assert "OPT33" in _scan_one(tmp_path, pos)


def test_opt33_line_anchors_on_the_jobs_own_header(tmp_path: Path):
    """OPT33's `line` must point at the flagged job's OWN `job_name:` header, not
    the file-global first substring match. A `test` job preceded by another job
    whose `runs-on: ubuntu-latest` contains the substring `test` ('la-test')
    must not be mis-anchored to that earlier line (s2-streamstore/cachey)."""
    content = """name: CI
on: pull_request
jobs:
  conventional-commit:
    runs-on: ubuntu-latest
    steps:
      - run: echo hi
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        go: ['1.21', '1.22']
    steps:
      - run: go test ./...
"""
    _write_workflow(tmp_path, "ci.yml", content)
    data = _scan(tmp_path)
    f = [x for x in data["findings"] if x["pattern"] == "OPT33"]
    assert f, "OPT33 should fire on the matrix `test` job"
    lines = content.splitlines()
    # The flagged job is `test` — its header `  test:` is on this 1-based line.
    test_header = next(i for i, ln in enumerate(lines, 1)
                       if ln.strip() == "test:")
    assert f[0]["line"] == test_header, (
        f"OPT33 line {f[0]['line']} should anchor on the `test:` header "
        f"(line {test_header}), not the earlier `ubuntu-latest` line")


def _line_containing(content: str, needle: str, after: int = 0) -> int:
    """1-based line number of the first line containing `needle` after line
    `after` (exclusive). Helper for the wrong-job line-anchor regressions."""
    return next(i for i, ln in enumerate(content.splitlines(), 1)
                if i > after and needle in ln)


def _header_line(content: str, job: str) -> int:
    """1-based line of the `<job>:` block header — an EXACT stripped match, so
    `scan` doesn't collide with `gated-scan` (substring traps)."""
    return next(i for i, ln in enumerate(content.splitlines(), 1)
                if ln.strip() == f"{job}:")


def test_opt21_needs_line_anchors_on_the_flagged_job(tmp_path: Path):
    """OPT21 (orphan `needs:`) must anchor on the FLAGGED job's own `needs:`, not
    the file-global first `needs:` line. A multi-job workflow has many; pointing
    at the wrong job is the OPT33/OPT29 wrong-job hazard in another detector."""
    content = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    outputs:
      x: ${{ steps.s.outputs.x }}
    steps:
      - id: s
        run: echo "x=1" >> "$GITHUB_OUTPUT"
  consume:
    needs: [build]
    runs-on: ubuntu-latest
    steps:
      - run: echo "${{ needs.build.outputs.x }}"
  orphan:
    needs: [build]
    runs-on: ubuntu-latest
    steps:
      - run: echo done
"""
    _write_workflow(tmp_path, "ci.yml", content)
    f = _finding(_scan(tmp_path), "OPT21")
    assert f and f["affected_jobs"] == ["orphan"], "OPT21 should flag only `orphan`"
    first_needs = _line_containing(content, "needs:")            # consume's (file-global)
    orphan_at = _header_line(content, "orphan")
    orphan_needs = _line_containing(content, "needs:", after=orphan_at)
    assert f["line"] == orphan_needs, (
        f"OPT21 line {f['line']} should anchor on orphan's `needs:` (line "
        f"{orphan_needs}), not the file-global first (line {first_needs})")
    assert f["line"] != first_needs


def test_opt27_setup_node_line_anchors_on_the_flagged_job(tmp_path: Path):
    """OPT27 (duplicate `setup-node`) must anchor on the flagged job's own
    `setup-node`, not an earlier job's single use."""
    content = """name: CI
on: pull_request
jobs:
  early:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-node@v4
      - run: npm ci
  dup:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-node@v4
      - uses: actions/setup-node@v4
      - run: npm ci
"""
    _write_workflow(tmp_path, "ci.yml", content)
    f = _finding(_scan(tmp_path), "OPT27")
    assert f and f["affected_jobs"] == ["dup"], "OPT27 should flag only `dup`"
    first_setup = _line_containing(content, "actions/setup-node")   # early's
    dup_at = _header_line(content, "dup")
    dup_setup = _line_containing(content, "actions/setup-node", after=dup_at)
    assert f["line"] == dup_setup and f["line"] != first_setup, (
        f"OPT27 line {f['line']} should anchor on dup's setup-node (line "
        f"{dup_setup}), not early's (line {first_setup})")


def test_opt39_language_line_anchors_on_the_flagged_job(tmp_path: Path):
    """OPT39 (ungated `language` matrix scanner) must anchor on the flagged job's
    own `language:` line, not an earlier, gated scanner job's."""
    content = """name: CI
on: pull_request
jobs:
  gated-scan:
    runs-on: ubuntu-latest
    if: ${{ matrix.language != 'go' }}
    strategy:
      matrix:
        language: [python]
    steps:
      - uses: github/codeql-action/analyze@v3
  scan:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        language: [python, javascript]
    steps:
      - uses: github/codeql-action/analyze@v3
"""
    _write_workflow(tmp_path, "ci.yml", content)
    f = _finding(_scan(tmp_path), "OPT39")
    assert f and f["affected_jobs"] == ["scan"], "OPT39 should flag only `scan`"
    # The detector's needle is `language` (no colon); under the pre-fix scanner
    # the file-global match was gated-scan's `if: matrix.language` line (earlier
    # still). The load-bearing assertion is that the anchor lands on scan's own
    # `language:` line — that alone is red against the bug.
    scan_at = _header_line(content, "scan")
    scan_language = _line_containing(content, "language:", after=scan_at)
    bug_anchor = _line_containing(content, "language")               # gated-scan's `if:`
    assert f["line"] == scan_language and f["line"] != bug_anchor, (
        f"OPT39 line {f['line']} should anchor on scan's `language:` (line "
        f"{scan_language}), not a gated-scan line (file-global was {bug_anchor})")


def test_opt39_push_only_workflow_does_not_claim_every_pr(tmp_path: Path):
    """A `language` matrix scanner on a PUSH-only / schedule-only workflow runs on ZERO
    PRs — OPT39's "every language leg runs on every PR" claim is false, so it must not
    fire (mirrors the OPT33 `on:`-gate; the claim was previously emitted blindly)."""
    content = """name: CodeQL
on:
  push:
    branches: [main]
  schedule:
    - cron: '0 0 * * 1'
jobs:
  scan:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        language: [python, javascript]
    steps:
      - uses: github/codeql-action/analyze@v3
"""
    _write_workflow(tmp_path, "codeql.yml", content)
    assert _finding(_scan(tmp_path), "OPT39") is None, (
        "OPT39 must not fire on a push/schedule-only workflow (runs on no PR)")


def test_opt39_paths_filtered_pr_scopes_the_every_pr_wording(tmp_path: Path):
    """A `pull_request` with a `paths:` filter does not run on EVERY PR — OPT39 must
    scope its wording to the filtered paths, never bare "every PR"."""
    content = """name: CodeQL
on:
  pull_request:
    paths: ['src/**']
jobs:
  scan:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        language: [python, javascript]
    steps:
      - uses: github/codeql-action/analyze@v3
"""
    _write_workflow(tmp_path, "codeql.yml", content)
    f = _finding(_scan(tmp_path), "OPT39")
    assert f, "OPT39 still fires on a PR-triggered ungated language matrix"
    assert "filtered `paths:`" in f["evidence"]
    assert "on every PR regardless" not in f["evidence"]


def test_line_anchor_handles_four_space_job_indent(tmp_path: Path):
    """`_line_of_in_job` detects the job-header indent rather than assuming two
    spaces — a four-space-indented workflow (valid YAML) must still anchor a
    per-job finding inside its own block, not fall back to the file-global match.
    Here `orphan`'s OPT21 `needs:` must land in orphan's block, not on the first
    `needs:` in the file (`consume`'s)."""
    content = """name: CI
on: pull_request
jobs:
    build:
        runs-on: ubuntu-latest
        outputs:
            x: ${{ steps.s.outputs.x }}
        steps:
            - id: s
              run: echo x=1 >> "$GITHUB_OUTPUT"
    consume:
        needs: [build]
        runs-on: ubuntu-latest
        steps:
            - run: echo "${{ needs.build.outputs.x }}"
    orphan:
        needs: [build]
        runs-on: ubuntu-latest
        steps:
            - run: echo done
"""
    _write_workflow(tmp_path, "ci.yml", content)
    f = _finding(_scan(tmp_path), "OPT21")
    assert f and f["affected_jobs"] == ["orphan"], "OPT21 should flag only `orphan`"
    first_needs = _line_containing(content, "needs:")               # consume's (file-global)
    orphan_at = _header_line(content, "orphan")
    orphan_needs = _line_containing(content, "needs:", after=orphan_at)
    assert f["line"] == orphan_needs and f["line"] != first_needs, (
        f"OPT21 line {f['line']} should anchor on orphan's `needs:` (line "
        f"{orphan_needs}) under 4-space indent, not the file-global first "
        f"(line {first_needs})")


def test_line_of_in_job_falls_back_to_zero_not_another_job(tmp_path: Path):
    """When the needle is NOT inside the flagged job's block — a quoted/differently
    spaced variant, or a job key the header regex can't match — `_line_of_in_job`
    must return 0 (renders filename-only, no snippet), NEVER the file-global first
    match, which would cite a DIFFERENT job and paste its YAML as the evidence
    snippet. (PR #88 review.)"""
    import importlib.util
    name = "ci_speedup_scan_anchor"
    spec = importlib.util.spec_from_file_location(name, _SCAN_SCRIPT)
    scan = importlib.util.module_from_spec(spec)
    sys.modules[name] = scan  # register first: scan.py's @dataclass resolves __module__ here
    spec.loader.exec_module(scan)
    raw = """name: CI
on: pull_request
jobs:
  other:
    runs-on: ubuntu-latest
    steps:
      - run: echo "needs: in a string"
  flagged:
    runs-on: ubuntu-latest
    steps:
      - run: echo done
"""
    # `needs:` appears only in `other` — the file-global search WOULD find it...
    assert scan._line_of(raw, "needs:") != 0
    # ...but it is not in `flagged`'s block, so we refuse to cite another job.
    assert scan._line_of_in_job(raw, "flagged", "needs:") == 0
    # An unmatchable job key (header regex rejects it → `start is None`) also → 0.
    assert scan._line_of_in_job(raw, "no such job", "needs:") == 0
    # In-block resolution is unaffected.
    assert scan._line_of_in_job(raw, "other", "needs:") == _line_containing(raw, "needs:")


def test_opt33_negative_with_draft_gate(tmp_path: Path):
    neg = """name: CI
on: pull_request
jobs:
  adapters:
    if: github.event.pull_request.draft == false
    runs-on: ubuntu-latest
    strategy:
      matrix:
        adapter: [prisma, drizzle]
    steps:
      - run: pnpm test
"""
    assert "OPT33" not in _scan_one(tmp_path, neg)


def test_opt36_mn_step_not_false_positive(tmp_path: Path):
    """`30/30` fires only at minute 30 = once/hour → OPT36 must NOT fire
    (regression for the off-by-one in the M/N frequency formula)."""
    neg = """name: cron
on:
  schedule:
    - cron: '30/30 * * * *'
jobs:
  j:
    runs-on: ubuntu-latest
    steps:
      - run: echo hi
"""
    assert "OPT36" not in _scan_one(tmp_path, neg, name="cron.yml")


def test_opt36_truly_frequent_fires(tmp_path: Path):
    pos = """name: cron
on:
  schedule:
    - cron: '*/5 * * * *'
jobs:
  j:
    runs-on: ubuntu-latest
    steps:
      - run: echo hi
"""
    assert "OPT36" in _scan_one(tmp_path, pos, name="cron.yml")


def test_opt39_multilang_matrix_no_filter(tmp_path: Path):
    pos = """name: CodeQL
on: pull_request
jobs:
  analyze:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        language: [javascript, python]
    steps:
      - uses: github/codeql-action/init@v3
        with:
          languages: ${{ matrix.language }}
      - uses: github/codeql-action/analyze@v3
"""
    assert "OPT39" in _scan_one(tmp_path, pos, name="codeql.yml")


def test_opt39_negative_with_paths_filter(tmp_path: Path):
    neg = """name: CodeQL
on: pull_request
jobs:
  changes:
    runs-on: ubuntu-latest
    steps:
      - uses: dorny/paths-filter@v3
  analyze:
    needs: changes
    runs-on: ubuntu-latest
    strategy:
      matrix:
        language: [javascript, python]
    steps:
      - uses: github/codeql-action/init@v3
        with:
          languages: ${{ matrix.language }}
"""
    assert "OPT39" not in _scan_one(tmp_path, neg, name="codeql.yml")


_OPT39_SINGLE_LANGUAGE_GO = """
name: CI
on:
  pull_request:
  push:
    branches: [main]
jobs:
  go-test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-go@v5
        with:
          go-version-file: go.mod
      - run: go test ./...
"""

_OPT39_NODE_LANE = """
  web-test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
      - run: npm test
"""


def test_opt39_per_language_job_without_change_gate(tmp_path: Path):
    workflow = """
name: Go contract
on:
  pull_request:
jobs:
  go-contract:
    name: Go contracts
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-go@v6
        with:
          go-version-file: go.mod
      - run: go test ./contracts/...
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "contract.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    finding = _finding(_scan(tmp_path), "OPT39")

    assert finding is not None, (
        "OPT39 should flag a pull-request Go job with no language-path gate")
    assert finding["affected_jobs"] == ["go-contract"]
    assert finding["opt39_languages"] == ["go"]
    assert "go toolchain" in finding["evidence"]


def _opt39_recipe_jobs_yaml() -> str:
    text = (_SKILL_DIR / "references" / "patterns"
            / "opt39-multi-language-matrix-without-path-filter.md").read_text(
                encoding="utf-8")
    fix = text[text.index("**Fix**:"):]
    start = fix.index("```yaml\n") + len("```yaml\n")
    return fix[start:fix.index("\n```", start)]


def test_opt39_recipe_example_fails_open_and_counts_as_a_path_gate(tmp_path: Path):
    """The catalog's own fix must be safe and must silence the finding.

    Each lane runs unless the selector succeeded and proved it untouched, and a
    repository that adopts the example verbatim is recognized as gated.
    """
    jobs = _opt39_recipe_jobs_yaml()
    lane_conditions = re.findall(r"^    if: (.+)$", jobs, re.M)
    lane_conditions = [c for c in lane_conditions if "needs.changes" in c]
    assert len(lane_conditions) == 2
    for condition in lane_conditions:
        assert "!cancelled()" in condition
        assert "needs.changes.result != 'success'" in condition
        assert "!= 'false'" in condition
    assert "|| 'true'" in jobs
    assert "continue-on-error: true" in jobs

    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    workflow = "name: CI\non:\n  pull_request:\n" + jobs + "\n"
    (path / "ci.yml").write_text(workflow, encoding="utf-8")
    assert _finding(_scan(tmp_path), "OPT39") is None

    # Control: the same lanes without their gates are the waste OPT39 reports.
    ungated = re.sub(r"^    if: \$\{\{ !cancelled\(\).*\n", "", workflow, flags=re.M)
    assert ungated != workflow
    (path / "ci.yml").write_text(ungated, encoding="utf-8")
    flagged = [f for f in _scan(tmp_path)["findings"] if f.get("pattern") == "OPT39"]
    assert sorted(j for f in flagged for j in f["affected_jobs"]) == [
        "go-contract", "rust-contract"]


def _opt39_run_recipe_aggregate(results: dict[str, str],
                                outputs: dict[str, str]) -> int:
    """Run the recipe's `ci-ok` script as GitHub would for one set of outcomes."""
    import yaml

    jobs = yaml.safe_load(_opt39_recipe_jobs_yaml())["jobs"]
    aggregate = jobs["ci-ok"]
    needs = aggregate["needs"]
    needs = [needs] if isinstance(needs, str) else list(needs)

    def value(expression: str) -> str:
        expression = expression.strip()
        if expression == "join(needs.*.result, ' ')":
            return " ".join(results[name] for name in needs)
        match = re.fullmatch(r"needs\.([\w-]+)\.result", expression)
        if match and match.group(1) in needs:
            return results[match.group(1)]
        match = re.fullmatch(r"needs\.changes\.outputs\.(\w+)", expression)
        if match and "changes" in needs:
            return outputs.get(match.group(1), "")
        if match:  # `changes` is not a need: GitHub leaves the context empty
            return ""
        raise AssertionError(f"unsupported expression in ci-ok: {expression}")

    (step,) = aggregate["steps"]
    env = {"PATH": "/usr/bin:/bin"}
    for name, template in (step.get("env") or {}).items():
        env[name] = re.sub(r"\$\{\{(.*?)\}\}", lambda m: value(m.group(1)),
                           str(template))
    return subprocess.run(["bash", "-e", "-c", step["run"]], env=env,
                          capture_output=True, text=True).returncode


@pytest.mark.parametrize(("label", "results", "outputs", "passes"), [
    ("go untouched, rust ran", {"changes": "success", "go-contract": "skipped",
                                "rust-contract": "success"},
     {"go": "false", "rust": "true"}, True),
    ("selector failed, every lane ran", {"changes": "failure",
                                         "go-contract": "success",
                                         "rust-contract": "success"},
     {"go": "true", "rust": "true"}, True),
    ("run cancelled before the lanes started", {"changes": "success",
                                                "go-contract": "skipped",
                                                "rust-contract": "skipped"},
     {"go": "true", "rust": "true"}, False),
    ("selector cancelled", {"changes": "cancelled", "go-contract": "skipped",
                            "rust-contract": "skipped"}, {}, False),
    ("a lane failed", {"changes": "success", "go-contract": "failure",
                       "rust-contract": "success"},
     {"go": "true", "rust": "true"}, False),
])
def test_opt39_recipe_aggregate_never_passes_an_unproven_skip(
        label, results, outputs, passes):
    """The required `ci-ok` check accepts a skipped lane only when the selector
    succeeded and proved that lane untouched. A run cancelled before its lanes
    start skips them all, and must not report Success on the head commit."""
    assert (_opt39_run_recipe_aggregate(results, outputs) == 0) is passes, label


def test_opt39_per_language_job_with_change_gate_stays_quiet(tmp_path: Path):
    workflow = """
name: Go contract
on:
  pull_request:
jobs:
  changes:
    runs-on: ubuntu-latest
    outputs:
      go: ${{ steps.filter.outputs.go }}
    steps:
      - uses: dorny/paths-filter@v3
        id: filter
        with:
          filters: |
            go:
              - '**/*.go'
              - 'go.mod'
  go-contract:
    name: Go contracts
    needs: changes
    if: needs.changes.outputs.go == 'true'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-go@v6
      - run: go test ./contracts/...
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "contract.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is None


@pytest.mark.parametrize("selector_step", [
    """      - id: files
        uses: tj-actions/changed-files@v46
        with:
          files_yaml: |
            go:
              - '**/*.go'
              - go.mod
      - id: select
        run: echo "go=${{ steps.files.outputs.go_any_changed }}" >> "$GITHUB_OUTPUT"
""",
    """      - id: select
        run: |
          changed="$(git diff --name-only "$BASE_SHA...$HEAD_SHA")"
          if grep -qE '\\.go$|^go\\.mod$' <<<"$changed"; then
            echo "go=true" >> "$GITHUB_OUTPUT"
          else
            echo "go=false" >> "$GITHUB_OUTPUT"
          fi
""",
])
def test_opt39_common_changed_file_selectors_count_as_path_gates(
        tmp_path: Path, selector_step: str):
    workflow = """
name: CI
on:
  pull_request:
jobs:
  changes:
    runs-on: ubuntu-latest
    outputs:
      go: ${{ steps.select.outputs.go }}
    steps:
      - uses: actions/checkout@v4
""" + selector_step + """  go-test:
    needs: changes
    if: needs.changes.outputs.go != 'false'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-go@v5
      - run: go test ./...
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "ci.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is None


def test_opt39_unrelated_needs_condition_is_not_a_path_gate(tmp_path: Path):
    workflow = """
name: Go contract
on:
  pull_request:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: make generate
  go-contract:
    name: Go contracts
    needs: build
    if: needs.build.result == 'success'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-go@v6
      - run: go test ./contracts/...
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "contract.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is not None


def test_opt39_unrelated_needs_output_is_not_a_path_gate(tmp_path: Path):
    workflow = """
name: Go contract
on:
  pull_request:
jobs:
  meta:
    runs-on: ubuntu-latest
    outputs:
      version: ${{ steps.version.outputs.value }}
    steps:
      - id: version
        run: echo value=1 >> "$GITHUB_OUTPUT"
  proof:
    needs: meta
    if: needs.meta.outputs.version != ''
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-go@v6
      - run: go test ./contracts/...
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "contract.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is not None


@pytest.mark.parametrize("selector", [
    # A repository's own composite action decides the output: unreadable here.
    """      - id: detect
        uses: ./.github/actions/detect-changes
""",
    # A repository script writes the output: its keys are not in the workflow.
    """      - id: detect
        run: ./scripts/ci/changed-languages.sh >> "$GITHUB_OUTPUT"
""",
])
def test_opt39_unreadable_selector_withholds_the_finding(tmp_path: Path, selector: str):
    """A lane gated on an output the scanner cannot classify may well be gated
    by changed paths. Withhold the finding rather than call the lane ungated."""
    workflow = """
name: CI
on:
  pull_request:
jobs:
  changes:
    runs-on: ubuntu-latest
    outputs:
      go: ${{ steps.detect.outputs.go }}
    steps:
      - uses: actions/checkout@v4
""" + selector + """  go-test:
    needs: changes
    if: needs.changes.outputs.go == 'true'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-go@v5
      - run: go test ./...
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "ci.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is None


def test_opt39_reusable_workflow_selector_withholds_the_finding(tmp_path: Path):
    workflow = """
name: CI
on:
  pull_request:
jobs:
  changes:
    uses: ./.github/workflows/changes.yml
  go-test:
    needs: changes
    if: needs.changes.outputs.go == 'true'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-go@v5
      - run: go test ./...
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "ci.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is None


def test_opt39_step_level_changed_path_gate_stays_quiet(tmp_path: Path):
    """The toolchain is installed only when a same-job selector saw Go change."""
    workflow = """
name: CI
on:
  pull_request:
jobs:
  go-test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: dorny/paths-filter@v3
        id: filter
        with:
          filters: |
            go: ['**/*.go', 'go.mod']
      - if: steps.filter.outputs.go == 'true'
        uses: actions/setup-go@v5
      - if: steps.filter.outputs.go == 'true'
        run: go test ./...
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "ci.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is None

    # Control: a cache-hit condition on the same step is not a path gate.
    cache_gated = workflow.replace(
        "      - if: steps.filter.outputs.go == 'true'\n        uses: actions/setup-go@v5",
        "      - id: cache\n        uses: actions/cache@v4\n        with:\n"
        "          path: ~/go\n          key: go\n"
        "      - if: steps.cache.outputs.cache-hit != 'true'\n"
        "        uses: actions/setup-go@v5")
    assert cache_gated != workflow
    (path / "ci.yml").write_text(cache_gated + _OPT39_NODE_LANE, encoding="utf-8")
    assert _finding(_scan(tmp_path), "OPT39") is not None


def test_opt39_fail_open_github_script_path_gate_stays_quiet(tmp_path: Path):
    workflow = """
name: Rust proof
on:
  pull_request:
jobs:
  scope:
    runs-on: ubuntu-latest
    outputs:
      rust_changed: ${{ steps.select.outputs.rust_changed }}
    steps:
      - uses: actions/github-script@v9
        id: select
        with:
          script: |
            const { data } = await github.rest.repos.compareCommitsWithBasehead({
              ...context.repo, basehead: 'base...head'
            });
            const files = data.files;
            core.setOutput('rust_changed', files.some(file => file.filename.endsWith('.rs')));
  proof:
    needs: scope
    if: needs.scope.outputs.rust_changed != 'false'
    runs-on: ubuntu-latest
    steps:
      - uses: dtolnay/rust-toolchain@stable
      - run: cargo test --workspace
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "proof.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is None


def test_opt39_declared_language_inputs_are_stamped_for_exact_sizing(tmp_path: Path):
    workflow = """
name: Runtime conformance
on:
  pull_request:
    paths:
      - '.github/workflows/runtime.yml'
      - 'crates/**'
      - 'packages/**'
jobs:
  scope:
    runs-on: ubuntu-latest
    outputs:
      rust_changed: ${{ steps.rust.outputs.changed }}
    steps:
      - name: Detect scheduled Rust input changes
        id: rust
        uses: ./.github/actions/detect-scheduled-changes
        with:
          proof-jobs: Rust workspace
          paths: |
            .github/workflows/runtime.yml
            crates/**
  proof:
    needs: scope
    if: github.event_name != 'schedule' || needs.scope.outputs.rust_changed == 'true'
    runs-on: ubuntu-latest
    steps:
      - uses: dtolnay/rust-toolchain@stable
      - run: cargo test --workspace
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "runtime.yml").write_text(workflow, encoding="utf-8")

    finding = _finding(_scan(tmp_path), "OPT39")
    assert finding is not None
    assert finding["opt39_language_inputs"] == [
        ".github/workflows/runtime.yml", "crates/**"]
    assert finding["opt39_workflow_inputs"] == [
        ".github/workflows/runtime.yml", "crates/**", "packages/**"]


def test_opt39_push_only_job_in_mixed_workflow_stays_quiet(tmp_path: Path):
    workflow = """
name: Mixed CI
on:
  push:
  pull_request:
jobs:
  go-proof:
    if: github.event_name == 'push'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-go@v6
      - run: go test ./contracts/...
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "mixed.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is None


def test_opt39_language_scoped_pull_request_trigger_stays_quiet(tmp_path: Path):
    workflow = """
name: Rust proof
on:
  pull_request:
    paths:
      - '**/*.rs'
      - 'Cargo.toml'
      - 'Cargo.lock'
jobs:
  rust-proof:
    name: Rust proof
    runs-on: ubuntu-latest
    steps:
      - uses: dtolnay/rust-toolchain@stable
      - run: cargo test --workspace
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "proof.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is None


def test_opt39_rust_workspace_with_rustup_install_is_detected(tmp_path: Path):
    workflow = """
name: Runtime conformance
on:
  pull_request:
jobs:
  rust:
    name: Rust workspace
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: rustup toolchain install stable --profile minimal
      - run: cargo test --workspace
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "runtime.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    finding = _finding(_scan(tmp_path), "OPT39")
    assert finding is not None
    assert finding["opt39_languages"] == ["rust"]


def test_opt39_neutral_contract_job_still_detects_its_language_setup(tmp_path: Path):
    workflow = """
name: CI
on:
  pull_request:
jobs:
  contract-proof:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@v6
      - run: pytest
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "ci.yml").write_text(workflow + _OPT39_NODE_LANE, encoding="utf-8")

    finding = _finding(_scan(tmp_path), "OPT39")
    assert finding is not None
    assert finding["opt39_languages"] == ["python"]


def test_opt39_single_language_workflow_stays_quiet(tmp_path: Path):
    """A Go project's only test job is not a per-language lane.

    Every pull request there changes Go or non-code files; the latter is the
    missing trigger path filter (OPT32), not an unneeded language lane.
    """
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "ci.yml").write_text(_OPT39_SINGLE_LANGUAGE_GO, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is None


def test_opt39_language_lane_beside_another_language_lane_is_detected(tmp_path: Path):
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "ci.yml").write_text(
        _OPT39_SINGLE_LANGUAGE_GO + _OPT39_NODE_LANE, encoding="utf-8")

    finding = _finding(_scan(tmp_path), "OPT39")
    assert finding is not None
    assert finding["affected_jobs"] == ["go-test"]


def test_opt39_generic_primary_tooling_job_stays_quiet(tmp_path: Path):
    workflow = """
name: CI guard
on:
  pull_request:
jobs:
  scan:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@v6
      - run: python maintainers/scan.py
"""
    path = tmp_path / ".github" / "workflows"
    path.mkdir(parents=True)
    (path / "ci.yml").write_text(workflow, encoding="utf-8")

    assert _finding(_scan(tmp_path), "OPT39") is None


def test_opt62_clean_on_self_hosted(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  build:
    runs-on: [self-hosted, linux]
    steps:
      - run: rm -rf target
      - run: cargo build
"""
    assert "OPT62" in _scan_one(tmp_path, pos)


def test_opt62_negative_github_hosted(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: rm -rf target
      - run: cargo build
"""
    assert "OPT62" not in _scan_one(tmp_path, neg)


def test_opt63_no_cache_flag_self_hosted(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  build:
    runs-on: self-hosted
    steps:
      - run: pip install --no-cache-dir -r requirements.txt
"""
    assert "OPT63" in _scan_one(tmp_path, pos)


def test_opt63_negative_github_hosted(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: pip install --no-cache-dir -r requirements.txt
"""
    assert "OPT63" not in _scan_one(tmp_path, neg)


# =============================================================================
# Per-instance precondition guards (adversarial-audit regressions): a finding's
# remedy must be valid for THIS instance, not just structurally matched.
# =============================================================================

def test_opt28_suppressed_when_job_needs_git_history(tmp_path: Path):
    """`fetch-depth: 0` on a changeset/release job is load-bearing — shallowing
    it breaks changelogs/versioning, so it must NOT be flagged."""
    neg = """name: Release
on: push
jobs:
  release:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: pnpm changeset version
      - run: pnpm changeset publish
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="release.yml")


def test_opt28_suppressed_on_two_sha_diff(tmp_path: Path):
    """`git diff base.sha head.sha` (PR change detection) needs full history —
    a shallow checkout doesn't contain base.sha — so `fetch-depth: 0` is
    load-bearing and OPT28 must NOT flag it (mastra lint-docs/lint/prebuild)."""
    neg = """name: lint
on: pull_request
jobs:
  changes:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0
      - run: |
          ALL=$(git diff --name-only ${{ github.event.pull_request.base.sha }} ${{ github.event.pull_request.head.sha }})
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="lint.yml")


def test_opt28_suppressed_on_bot_commit_back_rebase(tmp_path: Path):
    """A bot commit-back job running `git pull --rebase` + `git push` needs base
    history — `fetch-depth: 0` is load-bearing (mastra regenerate-provider)."""
    neg = """name: regenerate
on: workflow_dispatch
jobs:
  regenerate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0
      - run: |
          git add -A
          git commit -m "chore: regenerate"
          git pull --rebase
          git push
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="regenerate.yml")


def test_opt28_suppressed_on_backslash_continued_history_command(tmp_path: Path):
    """A `run:` block that continues a git command onto the next line with a
    trailing backslash is ONE shell command. The merge-base diff below needs
    full history, so `fetch-depth: 0` is load-bearing — OPT28 must not
    recommend shallowing the job just because the operand sits on line two."""
    neg = """name: prebuild
on: pull_request
jobs:
  affected-tests:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: |
          git diff --name-only \\
            "${{ github.event.pull_request.base.sha }}...${{ github.event.pull_request.head.sha }}" \\
            > /tmp/changed-files.txt
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="prebuild.yml")


def test_opt28_suppressed_on_diff_against_a_variable_base_ref(tmp_path: Path):
    """A `git diff` whose base operand is a shell variable is still a diff
    against a base commit — a shallow clone does not contain it — so
    `fetch-depth: 0` is load-bearing and OPT28 must stay silent."""
    neg = """name: CI
on: pull_request
jobs:
  changed:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: |
          base=$(cat base.txt)
          git diff --no-renames --name-only "$base" HEAD
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="changed.yml")


def test_opt28_suppressed_on_cat_file_reachability_probe(tmp_path: Path):
    """`git cat-file -e <sha>^{commit}` probes whether an object is present in
    the clone — it only succeeds with the history fetched, so the job needs
    `fetch-depth: 0` and OPT28 must not flag it."""
    neg = """name: CI
on: pull_request
jobs:
  probe:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: |
          base="${{ github.event.pull_request.base.sha }}"
          git cat-file -e "${base}^{commit}"
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="probe.yml")


def test_opt28_suppressed_by_a_documented_history_justification_comment(tmp_path: Path):
    """A YAML comment above `fetch-depth: 0` naming a history command is the one
    artifact that settles whether the depth is load-bearing — and comments are
    dropped at parse time, so the detector never saw it. It must now stay
    silent rather than recommend a change that breaks the job."""
    neg = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      # full history is required: the version stamp comes from `git describe`
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: make build
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="build.yml")


def test_opt28_still_fires_when_a_comment_denies_the_depth_is_needed(tmp_path: Path):
    """The justification suppressor must read the comment, not merely notice one.
    A comment saying the depth is unnecessary is not a justification, and the
    word `depth` alone never suppresses."""
    pos = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      # fetch-depth: 0 is unnecessary here, left over from an old job
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: make build
"""
    assert "OPT28" in _scan_one(tmp_path, pos, name="build.yml")


def test_opt28_ignores_a_history_comment_too_far_above_the_step(tmp_path: Path):
    """The suppressor reads a NEARBY comment block. A history comment attached to
    an earlier step is not a justification for this one, and must not silence it."""
    pos = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      # this earlier step is the one that needs `git log`
      - run: echo one
      - run: echo two
      - run: echo three
      - run: echo four
      - run: echo five
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: make build
"""
    assert "OPT28" in _scan_one(tmp_path, pos, name="build.yml")


def test_opt28_suppressed_on_positional_parameter_base_ref(tmp_path: Path):
    """A `git diff` whose base operand is a positional parameter like `$1` is
    still a diff against a base commit that must be in the history — a shallow
    clone does not contain it — so `fetch-depth: 0` is load-bearing and OPT28
    must not recommend shallowing."""
    neg = """name: CI
on: pull_request
jobs:
  changed:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: |
          git diff --name-only "$1" HEAD
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="changed.yml")


def test_opt28_line_points_at_the_flagged_job_not_the_first_match(tmp_path: Path):
    """A per-job OPT28 hit must record ITS OWN `fetch-depth: 0` line, not the
    file-global first match. prebuild.yml has depth:0 in the `changes` job (two-SHA
    diff, load-bearing, correctly excluded) AND in a plain `build` job (flaggable).
    The file-global `_line_of` returned the `changes` line for every hit, so the
    generated diff edited the one job that must keep depth:0."""
    wf = """name: prebuild
on: pull_request
jobs:
  changes:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0
      - run: |
          CHANGED=$(git diff --name-only ${{ github.event.pull_request.base.sha }} ${{ github.event.pull_request.head.sha }})
  build:
    needs: changes
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0
      - run: pnpm install && pnpm build
"""
    _write_workflow(tmp_path, "prebuild.yml", wf)
    opt28 = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT28"]
    # Only the plain `build` job is flagged; the two-SHA `changes` job is excluded.
    assert [f["affected_jobs"] for f in opt28] == [["build"]]
    # The recorded line is the `build` job's own depth:0 (the SECOND occurrence
    # in the file), NOT the file-global first match in the `changes` job.
    raw = wf.splitlines()
    depth_lines = [i + 1 for i, ln in enumerate(raw)
                   if ln.strip() == "fetch-depth: 0"]
    assert opt28[0]["line"] == depth_lines[1]  # build's, not changes' (==[0])


def test_opt28_excludes_paths_filter_change_detection_job(tmp_path: Path):
    """A job that runs `dorny/paths-filter` with `base:` (or `tj-actions/changed-
    files`) diffs the head against the base branch — that needs base history, so
    `fetch-depth: 0` is LOAD-BEARING and OPT28 must NOT recommend shallowing it.
    Regression from the mastra adversarial review: prebuild `*-check-changes` jobs
    were wrongly flagged with 'no git-history operation found in the job'."""
    wf = """name: prebuild
on: pull_request
jobs:
  e2e-check-changes:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0
      - uses: dorny/paths-filter@v3
        id: changes
        with:
          base: ${{ github.event.pull_request.base.ref }}
          ref: ${{ github.event.pull_request.head.sha }}
          filters: |
            e2e:
              - 'packages/**'
"""
    _write_workflow(tmp_path, "prebuild.yml", wf)
    opt28 = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT28"]
    assert opt28 == []  # paths-filter needs base history — never an OPT28 finding


def test_opt33_suppressed_on_alls_green_aggregator(tmp_path: Path):
    # The `e2e` job is a status aggregator (alls-green) — gating it on draft is
    # wrong and it does no test work despite the test-y name.
    neg = """name: e2e
on: pull_request
jobs:
  integration:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        adapter: [prisma, drizzle]
    steps:
      - run: pnpm e2e:smoke
  e2e:
    needs: [integration]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - uses: re-actors/alls-green@release/v1
        with:
          jobs: ${{ toJSON(needs) }}
"""
    # OPT33 fires on the real `integration` matrix job, but NOT on the `e2e`
    # alls-green aggregator.
    _write_workflow(tmp_path, "e2e.yml", neg)
    data = _scan(tmp_path)
    opt33_jobs = [j for f in data["findings"] if f["pattern"] == "OPT33"
                  for j in f["affected_jobs"]]
    assert "e2e" not in opt33_jobs
    assert "integration" in opt33_jobs


def test_opt33_suppressed_on_change_detection_job(tmp_path: Path):
    # `e2e-check-changes` runs only dorny/paths-filter — a seconds-long gate, not
    # an expensive test job, even though its name contains `e2e`.
    neg = """name: prebuild
on: pull_request
jobs:
  e2e-check-changes:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: dorny/paths-filter@v3
        id: f
        with:
          filters: |
            e2e: ['packages/**']
"""
    _write_workflow(tmp_path, "prebuild.yml", neg)
    data = _scan(tmp_path)
    opt33_jobs = [j for f in data["findings"] if f["pattern"] == "OPT33"
                  for j in f["affected_jobs"]]
    assert "e2e-check-changes" not in opt33_jobs


def test_opt28_suppressed_when_local_action_needs_history(tmp_path: Path):
    """A job whose git op lives in an invoked local composite action
    (`uses: ./.github/actions/turbo-changed` running `git checkout origin/main`)
    still needs full history — OPT28 must resolve the action file and suppress
    (mastra memory-check-changes regression)."""
    action_dir = tmp_path / ".github" / "actions" / "turbo-changed"
    action_dir.mkdir(parents=True, exist_ok=True)
    (action_dir / "action.yml").write_text(
        "name: turbo-changed\nruns:\n  using: composite\n  steps:\n"
        "    - shell: bash\n      run: |\n        git rev-parse HEAD\n"
        "        git checkout origin/main\n", encoding="utf-8")
    neg = """name: prebuild
on: pull_request
jobs:
  memory-check-changes:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0
      - uses: ./.github/actions/turbo-changed
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="prebuild.yml")


def test_opt28_fails_closed_on_unreadable_local_action(tmp_path: Path):
    """If a job invokes a local composite action whose file is missing/unreadable,
    we can't prove it's history-free — fail CLOSED (suppress OPT28) rather than
    recommend a fix that might break the job."""
    # Note: no action file is created for `./.github/actions/mystery`.
    neg = """name: prebuild
on: pull_request
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0
      - uses: ./.github/actions/mystery
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="prebuild.yml")


def test_opt28_fires_when_no_history_needed(tmp_path: Path):
    pos = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: pnpm test
"""
    assert "OPT28" in _scan_one(tmp_path, pos)


def _opt28_workflow(job: str, run_body: str) -> str:
    indented = "\n".join("          " + ln for ln in run_body.strip("\n").split("\n"))
    return f"""name: CI
on: pull_request
jobs:
  {job}:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: |
{indented}
"""


def test_opt28_fires_when_diff_output_is_redirected_to_a_variable_path(tmp_path: Path):
    """`git diff --stat >> $GITHUB_STEP_SUMMARY` writes a diff of the working
    tree into a file whose path is a variable. A redirection target is never a
    ref, so nothing here reads history and OPT28 must still fire."""
    wf = _opt28_workflow("summary", 'git diff --stat >> $GITHUB_STEP_SUMMARY')
    assert "OPT28" in _scan_one(tmp_path, wf, name="summary.yml")


def test_opt28_fires_when_diff_output_is_redirected_with_single_arrow(tmp_path: Path):
    """Same shape with `>` instead of `>>`: the variable is the file being
    written, not a base ref, so the checkout is still unjustified."""
    wf = _opt28_workflow("out", 'git diff > $OUT')
    assert "OPT28" in _scan_one(tmp_path, wf, name="out.yml")


def test_opt28_fires_when_variable_after_dash_dash_is_a_pathspec(tmp_path: Path):
    """After a bare `--` separator every operand is a pathspec, never a ref.
    `git diff --exit-code -- "$FILE"` compares the working tree against the
    index for one path and needs no history, so OPT28 must fire."""
    wf = _opt28_workflow("dirty", 'git diff --exit-code -- "$FILE"')
    assert "OPT28" in _scan_one(tmp_path, wf, name="dirty.yml")


def test_opt28_fires_when_cat_file_reads_a_blob_at_head(tmp_path: Path):
    """`git cat-file -p HEAD:package.json` reads a blob at the checked-out
    commit. That object is present at any clone depth, so this is not a
    history read and OPT28 must fire."""
    wf = _opt28_workflow("read", 'git cat-file -p HEAD:package.json > pkg.json')
    assert "OPT28" in _scan_one(tmp_path, wf, name="read.yml")


def test_opt28_fires_on_working_tree_git_commands(tmp_path: Path):
    """`git diff --cached`, `git diff --quiet`, `git status` and `git add` all
    read the index or the working tree only — none of them reaches back into
    history, so a `fetch-depth: 0` alongside them stays unjustified."""
    for job, cmd in (
        ("cached", "git diff --cached --name-only"),
        ("quiet", "git diff --quiet"),
        ("status", "git status --porcelain"),
        ("add", "git add -A"),
    ):
        wf = _opt28_workflow(job, cmd)
        assert "OPT28" in _scan_one(tmp_path / job, wf, name=f"{job}.yml"), cmd


def test_opt35_suppressed_on_diagnostic_matrix(tmp_path: Path):
    """A node-version / named-adapter matrix with fail-fast:false is correct —
    you want each variant's result — so OPT35 must NOT fire."""
    neg = """name: CI
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        adapter: [prisma, drizzle, mongo, memory]
    steps:
      - run: pnpm test --filter ${{ matrix.adapter }}
"""
    assert "OPT35" not in _scan_one(tmp_path, neg)


def test_opt35_fires_on_shard_indexed_matrix(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        shard: [1, 2, 3, 4]
    steps:
      - run: pnpm test --shard ${{ matrix.shard }}/4
"""
    assert "OPT35" in _scan_one(tmp_path, pos)


def test_opt35_shard_axis_token_set(tmp_path: Path):
    """Pins _SHARD_AXIS_RE's exact token set (shard|chunk|split|partition).
    The score extraction inlined the winning of two module-level bindings
    (the deleted score block's later rebinding won at import time); these
    axes prove the runtime behavior carried over: split/chunk/partition
    fire, and group_index — a token only the shadowed dead first binding
    matched — never fired at runtime before and still doesn't."""
    def wf(axis: str) -> str:
        return (
            "name: CI\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
            "    strategy:\n      fail-fast: false\n      matrix:\n"
            f"        {axis}: [1, 2, 3, 4]\n"
            "    steps:\n"
            f"      - run: pnpm test --pick ${{{{ matrix.{axis} }}}}/4\n"
        )

    for axis in ("split", "chunk", "partition"):
        assert "OPT35" in _scan_one(tmp_path, wf(axis)), axis
    assert "OPT35" not in _scan_one(tmp_path, wf("group_index"))


def test_opt45_suppressed_on_release_workflow(tmp_path: Path):
    """cancel-in-progress on a publish workflow is unsafe (half-applied
    version bump) — OPT45 must not recommend it."""
    neg = """name: Release
on:
  push:
    branches: [main]
jobs:
  release:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pnpm changeset publish
"""
    assert "OPT45" not in _scan_one(tmp_path, neg, name="release.yml")


def test_opt45_suppressed_when_jobs_have_concurrency(tmp_path: Path):
    neg = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    concurrency:
      group: ${{ github.workflow }}-test-${{ github.ref }}
      cancel-in-progress: true
    steps:
      - run: pnpm test
"""
    assert "OPT45" not in _scan_one(tmp_path, neg)


def test_opt45_fires_when_truly_unprotected(tmp_path: Path):
    pos = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm test
"""
    assert "OPT45" in _scan_one(tmp_path, pos)


def test_opt91_xcode_ci_build_writes_index_and_builds_generic_simulator(
        tmp_path: Path):
    workflow = """name: iOS CI
on: pull_request
jobs:
  ios-tests:
    runs-on: macos-15
    steps:
      - uses: actions/checkout@v4
      - name: Build tests
        run: >-
          xcodebuild -project App.xcodeproj -scheme AppTests
          -destination 'generic/platform=iOS Simulator'
          build-for-testing
"""
    _write_workflow(tmp_path, "ios.yml", workflow)

    findings = [
        row for row in _scan(tmp_path)["findings"]
        if row["pattern"] == "OPT91" and row["affected_jobs"] == ["ios-tests"]
    ]
    assert len(findings) == 1
    assert "COMPILER_INDEX_STORE_ENABLE=NO" in findings[0]["evidence"]
    assert "host simulator architecture" in findings[0]["evidence"]
    assert "Runner-minute effect: saving" in findings[0]["evidence"]


def test_opt91_xcode_simulator_build_with_both_guards_stays_quiet(tmp_path: Path):
    workflow = """name: iOS CI
on: pull_request
jobs:
  ios-tests:
    runs-on: macos-15
    steps:
      - name: Build tests
        run: >-
          xcodebuild -project App.xcodeproj -scheme AppTests
          COMPILER_INDEX_STORE_ENABLE=NO ARCHS=arm64
          -destination 'platform=iOS Simulator,name=iPhone 16'
          build-for-testing
"""
    assert "OPT91" not in _scan_one(tmp_path, workflow, "ios.yml")


def test_opt91_multi_arch_setting_does_not_clear_generic_simulator_waste(
        tmp_path: Path):
    workflow = """name: iOS CI
on: pull_request
jobs:
  ios-tests:
    runs-on: macos-15
    steps:
      - run: >-
          xcodebuild -scheme AppTests COMPILER_INDEX_STORE_ENABLE=NO
          ARCHS="arm64 x86_64"
          -destination 'generic/platform=iOS Simulator'
          build-for-testing
"""
    _write_workflow(tmp_path, "ios.yml", workflow)
    findings = [
        row for row in _scan(tmp_path)["findings"] if row["pattern"] == "OPT91"
    ]
    assert len(findings) == 1
    assert "host simulator architecture" in findings[0]["evidence"]


def test_opt91_generic_archive_destination_is_not_a_simulator_test_waste(
        tmp_path: Path):
    workflow = """name: Release
on: workflow_dispatch
jobs:
  archive:
    runs-on: macos-15
    steps:
      - run: >-
          xcodebuild -project App.xcodeproj -scheme App
          COMPILER_INDEX_STORE_ENABLE=NO
          -destination 'generic/platform=iOS Simulator'
          archive
"""
    assert "OPT91" not in _scan_one(tmp_path, workflow, "release.yml")


def test_opt91_xcode_version_probe_is_not_a_build(tmp_path: Path):
    workflow = """name: Toolchain
on: pull_request
jobs:
  version:
    runs-on: macos-15
    steps:
      - run: xcodebuild -version
"""
    assert "OPT91" not in _scan_one(tmp_path, workflow, "toolchain.yml")


_OPT91_NEAR_MISS_RUNS = {
    # Archive and Release builds are optimized: Xcode's `Default` index-store
    # setting writes no index store there, so there is nothing to disable.
    "archive-default-config": (
        "xcodebuild -project App.xcodeproj -scheme App "
        "-destination 'generic/platform=iOS' archive"),
    "release-build": (
        "xcodebuild -scheme App -configuration Release "
        "-destination 'platform=iOS Simulator,name=iPhone 16' build"),
    # An option value that spells an action is not the action.
    "derived-data-named-build": (
        "xcodebuild test-without-building -derivedDataPath build "
        "-destination 'platform=iOS Simulator,name=iPhone 16'"),
    "show-build-settings": "xcodebuild -scheme App -showBuildSettings build",
    # One architecture selected by the -arch flag or by excluding the other.
    "arch-flag": (
        "xcodebuild -scheme AppTests COMPILER_INDEX_STORE_ENABLE=NO -arch arm64 "
        "-destination 'generic/platform=iOS Simulator' build-for-testing"),
    "excluded-archs": (
        "xcodebuild -scheme AppTests COMPILER_INDEX_STORE_ENABLE=NO "
        "EXCLUDED_ARCHS=x86_64 "
        "-destination 'generic/platform=iOS Simulator' build-for-testing"),
    "quoted-uname": (
        "xcodebuild -scheme AppTests COMPILER_INDEX_STORE_ENABLE=NO "
        "ARCHS=\"$(uname -m)\" "
        "-destination 'generic/platform=iOS Simulator' build-for-testing"),
    # Values the workflow text cannot classify withhold the finding.
    "archs-from-variable": (
        "xcodebuild -scheme AppTests COMPILER_INDEX_STORE_ENABLE=NO "
        "ARCHS=\"$HOST_ARCH\" "
        "-destination 'generic/platform=iOS Simulator' build-for-testing"),
    "index-from-variable": (
        "xcodebuild -scheme AppTests "
        "COMPILER_INDEX_STORE_ENABLE=\"$INDEX_STORE\" "
        "-destination 'platform=iOS Simulator,name=iPhone 16' build-for-testing"),
    "xcconfig-file": (
        "xcodebuild -scheme AppTests -xcconfig ci.xcconfig "
        "-destination 'generic/platform=iOS Simulator' build-for-testing"),
    "matrix-configuration": (
        "xcodebuild -scheme App -configuration ${{ matrix.configuration }} "
        "-destination 'platform=iOS Simulator,name=iPhone 16' build"),
}


@pytest.mark.parametrize("case", sorted(_OPT91_NEAR_MISS_RUNS))
def test_opt91_xcode_near_miss_shapes_stay_quiet(tmp_path: Path, case: str):
    run = _OPT91_NEAR_MISS_RUNS[case]
    workflow = f"""name: iOS CI
on: pull_request
jobs:
  ios:
    runs-on: macos-15
    steps:
      - name: Xcode
        run: {json.dumps(run)}
"""
    assert "OPT91" not in _scan_one(tmp_path, workflow, "ios.yml"), case


def test_opt91_index_store_read_by_a_later_step_is_not_waste(tmp_path: Path):
    """Periphery scans the index store the build wrote; disabling it would
    break that check, so the index flavor must stay quiet."""
    workflow = """name: iOS CI
on: pull_request
jobs:
  dead-code:
    runs-on: macos-15
    steps:
      - run: >-
          xcodebuild -scheme App -derivedDataPath DerivedData
          -destination 'platform=iOS Simulator,name=iPhone 16' build
      - run: periphery scan --skip-build --index-store-path DerivedData/Index.noindex/DataStore
"""
    assert "OPT91" not in _scan_one(tmp_path, workflow, "ios.yml")


def test_opt91_index_setting_on_one_step_is_not_an_index_consumer(
        tmp_path: Path):
    """The setting's own name must not read as a later step consuming the
    index store, or one guarded step would hide an unguarded sibling."""
    workflow = """name: iOS CI
on: pull_request
jobs:
  ios:
    runs-on: macos-15
    steps:
      - run: xcodebuild -scheme Lib COMPILER_INDEX_STORE_ENABLE=NO build
      - run: >-
          xcodebuild -scheme AppTests
          -destination 'platform=iOS Simulator,name=iPhone 16' build-for-testing
"""
    assert "OPT91" in _scan_one(tmp_path, workflow, "ios.yml")


def test_opt91_project_setting_disables_index_store(tmp_path: Path):
    (tmp_path / "Config").mkdir()
    (tmp_path / "Config" / "Base.xcconfig").write_text(
        "COMPILER_INDEX_STORE_ENABLE = NO\n", encoding="utf-8")
    workflow = """name: iOS CI
on: pull_request
jobs:
  ios:
    runs-on: macos-15
    steps:
      - run: >-
          xcodebuild -scheme App
          -destination 'platform=iOS Simulator,name=iPhone 16' build
"""
    assert "OPT91" not in _scan_one(tmp_path, workflow, "ios.yml")


def test_opt91_finding_states_an_unsized_saving_never_no_bill_saving(
        tmp_path: Path):
    import blocking_path as bp

    workflow = """name: iOS CI
on: pull_request
jobs:
  ios-tests:
    runs-on: macos-15
    steps:
      - run: >-
          xcodebuild -scheme AppTests
          -destination 'platform=iOS Simulator,name=iPhone 16' build-for-testing
"""
    _write_workflow(tmp_path, "ios.yml", workflow)
    finding = next(row for row in _scan(tmp_path)["findings"]
                   if row["pattern"] == "OPT91")
    assert finding["runner_min_unsized_reason"]
    assert "runner-minute saving: unsized (" in finding["evidence"]
    lines, n, _ = bp._also_noticed_block([finding], "https://example.invalid/c.md")
    heading = next(line for line in lines
                   if line.startswith("<summary><strong>OPT91 - "))
    assert "no bill saving" not in heading
    assert "runner-minute saving: unsized (" in heading


def test_opt32_deploy_positive_path_also_matches_test_directory(tmp_path: Path):
    workflow = """name: Deploy Coordinator
on:
  push:
    branches: [main]
    paths:
      - 'worker/**'
      - '.github/workflows/deploy.yml'
  workflow_dispatch:
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - run: npx wrangler deploy
"""
    _write_workflow(tmp_path, "deploy.yml", workflow)
    test_dir = tmp_path / "worker" / "test"
    test_dir.mkdir(parents=True)
    (test_dir / "coordinator.test.ts").write_text("test('coordinator', () => {})\n")

    findings = [
        row for row in _scan(tmp_path, default_branch="main")["findings"]
        if row["pattern"] == "OPT32" and row.get("opt32_deploy_test_paths")
    ]
    assert len(findings) == 1
    assert "'!worker/test/**'" in findings[0]["evidence"]
    assert "after" in findings[0]["evidence"]
    assert "Runner-minute effect: saving" in findings[0]["evidence"]


def test_opt32_deploy_test_exclusion_after_positive_stays_quiet(tmp_path: Path):
    workflow = """name: Deploy Coordinator
on:
  push:
    branches: [main]
    paths:
      - 'worker/**'
      - '!worker/test/**'
  workflow_dispatch:
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - run: npx wrangler deploy
"""
    _write_workflow(tmp_path, "deploy.yml", workflow)
    test_dir = tmp_path / "worker" / "test"
    test_dir.mkdir(parents=True)
    (test_dir / "coordinator.test.ts").write_text("test('coordinator', () => {})\n")
    assert "OPT32" not in {
        row["pattern"] for row in _scan(tmp_path, default_branch="main")["findings"]
    }


def test_opt32_deploy_test_exclusion_before_positive_is_reincluded(tmp_path: Path):
    workflow = """name: Deploy Coordinator
on:
  push:
    branches: [main]
    paths:
      - '!worker/test/**'
      - 'worker/**'
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - run: npx wrangler deploy
"""
    _write_workflow(tmp_path, "deploy.yml", workflow)
    test_dir = tmp_path / "worker" / "test"
    test_dir.mkdir(parents=True)
    (test_dir / "coordinator.test.ts").write_text("test('coordinator', () => {})\n")
    findings = _scan(tmp_path, default_branch="main")["findings"]
    assert any(row.get("opt32_deploy_test_paths") for row in findings)


def test_opt32_deploy_filter_on_non_default_branch_stays_quiet(tmp_path: Path):
    workflow = """name: Deploy Preview
on:
  push:
    branches: [staging]
    paths: ['worker/**']
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - run: npx wrangler deploy
"""
    _write_workflow(tmp_path, "deploy.yml", workflow)
    test_dir = tmp_path / "worker" / "test"
    test_dir.mkdir(parents=True)
    (test_dir / "coordinator.test.ts").write_text("test('coordinator', () => {})\n")
    assert "OPT32" not in {
        row["pattern"] for row in _scan(tmp_path, default_branch="main")["findings"]
    }


_OPT32_DEPLOY_WF = """name: Deploy
on:
  push:
    branches: [main]
    paths: [{paths}]
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - run: npx wrangler deploy
"""


def _opt32_deploy_hits(root: Path, paths: str, files: dict[str, str]) -> list[dict]:
    _write_workflow(root, "deploy.yml", _OPT32_DEPLOY_WF.format(paths=paths))
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if text is not None:
            target.write_text(text)
    return [row for row in _scan(root, default_branch="main")["findings"]
            if row.get("opt32_deploy_test_paths")]


@pytest.mark.parametrize("paths,files", [
    # GitHub `*` stays inside one segment: `worker/*` never selects worker/test/.
    ("'worker/*'", {"worker/test/a.test.ts": "test('a', () => {})\n"}),
    # An OpenAPI `spec/` the docs deploy ships holds no test-named file.
    ("'spec/**', 'docs/**'", {"spec/openapi.yaml": "openapi: 3.0.0\n"}),
    # A test-dir helper imported by production code is a deploy input.
    ("'worker/**'", {
        "worker/test/a.test.ts": "test('a', () => {})\n",
        "worker/test/fixtures.ts": "export const seed = 1\n",
        "worker/src/index.ts": "import { seed } from '../test/fixtures'\n",
    }),
    # A Python test package imported by the service.
    ("'svc/**'", {
        "svc/tests/test_api.py": "def test_api(): pass\n",
        "svc/tests/helpers.py": "SEED = 1\n",
        "svc/app.py": "from tests.helpers import SEED\n",
    }),
    # A test-named package with its own manifest can ship on its own.
    ("'packages/**'", {
        "packages/test/package.json": '{"name": "@x/test"}\n',
        "packages/test/src/index.test.ts": "test('a', () => {})\n",
        "packages/test/src/index.ts": "export const x = 1\n",
    }),
    # Unsupported glob syntax: what the filter selects is unknown.
    ("'worker/[a-z]*/**'", {"worker/test/a.test.ts": "test('a', () => {})\n"}),
], ids=["single-star", "openapi-spec", "helper-imported-js",
        "helper-imported-py", "test-named-package", "unsupported-glob"])
def test_opt32_deploy_test_path_near_misses_stay_quiet(tmp_path: Path, paths, files):
    assert _opt32_deploy_hits(tmp_path, paths, files) == []


def test_opt32_deploy_test_path_fires_beside_unrelated_production_source(tmp_path: Path):
    hits = _opt32_deploy_hits(tmp_path, "'worker/**'", {
        "worker/test/a.test.ts": "import { x } from '../src/index'\n",
        "worker/src/index.ts": "import { y } from './util'\nexport const x = y\n",
        "worker/src/util.ts": "export const y = 1\n",
    })
    assert len(hits) == 1
    assert "'!worker/test/**'" in hits[0]["evidence"]


def _opt46_candidate_jobs(tmp_path: Path, content: str) -> list[str]:
    """Jobs the OPT46 cancelled-run aggregate flavor records as candidates."""
    _write_workflow(tmp_path, "ci.yml", content)
    scanned = _scan(tmp_path)
    assert "OPT46" not in _patterns(scanned), "a static scan never reports it"
    return [job for c in scanned.get("opt46_aggregate_candidates", [])
            for job in c["affected_jobs"]]


def test_opt46_always_aggregate_starts_after_superseded_run_is_cancelled(
        tmp_path: Path):
    workflow = """name: CI
on: pull_request
concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  test:
    runs-on: ubuntu-latest
    steps:
      - run: npm test
  verdict:
    needs: [lint, test]
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - name: Require successful checks
        env:
          LINT_RESULT: ${{ needs['lint'].result }}
          TEST_RESULT: ${{ needs['test'].result }}
        run: |
          printf 'lint=%s test=%s\\n' \\
            "${LINT_RESULT:-missing}" "${TEST_RESULT:-missing}"
          [[ "$LINT_RESULT" == success && "$TEST_RESULT" == success ]]
"""
    _write_workflow(tmp_path, "ci.yml", workflow)

    scanned = _scan(tmp_path)
    # A static scan cannot know whether the aggregate is a required check, so
    # it records a candidate and reports nothing.
    assert "OPT46" not in _patterns(scanned)
    cands = [c for c in scanned["opt46_aggregate_candidates"]
             if c["affected_jobs"] == ["verdict"]]
    assert len(cands) == 1
    assert cands[0]["pattern"] == "OPT46"
    assert cands[0]["pattern_class"] == "static"
    assert cands[0]["opt46_check_context"] == "verdict"
    assert "!cancelled()" not in cands[0]["evidence"]


def test_opt46_cancel_aware_aggregate_stays_quiet(tmp_path: Path):
    workflow = """name: CI
on: pull_request
concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  test:
    runs-on: ubuntu-latest
    steps:
      - run: npm test
  verdict:
    needs: [lint, test]
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    steps:
      - name: Require successful checks
        env:
          LINT_RESULT: ${{ needs.lint.result }}
          TEST_RESULT: ${{ needs.test.result }}
        run: test "$LINT_RESULT" = success -a "$TEST_RESULT" = success
"""
    assert not _opt46_candidate_jobs(tmp_path, workflow)


def test_opt46_always_job_with_real_work_is_not_an_aggregate(tmp_path: Path):
    workflow = """name: CI
on: pull_request
concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  test:
    needs: lint
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - run: npm test
"""
    assert not _opt46_candidate_jobs(tmp_path, workflow)


def test_opt46_result_guard_cannot_hide_real_work_in_shell_control_flow(
        tmp_path: Path):
    workflow = """name: CI
on: pull_request
concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number }}
  cancel-in-progress: true
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  verdict-and-test:
    needs: lint
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - name: Inspect lint result, then test
        env:
          LINT_RESULT: ${{ needs.lint.result }}
        run: |
          if npm test; then
            test "$LINT_RESULT" = success
          fi
"""
    assert not _opt46_candidate_jobs(tmp_path, workflow)


def test_opt46_aggregate_without_cancellation_stays_with_measured_detector(
        tmp_path: Path):
    workflow = """name: CI
on: pull_request
concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number }}
  cancel-in-progress: false
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  test:
    runs-on: ubuntu-latest
    steps:
      - run: npm test
  verdict:
    needs: [lint, test]
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - name: Require successful checks
        env:
          RESULTS: ${{ toJSON(needs) }}
        run: test "$RESULTS" != '{}'
"""
    assert not _opt46_candidate_jobs(tmp_path, workflow)


def _opt46_aggregate_workflow(run_block: str) -> str:
    body = "\n".join(f"          {line}" for line in run_block.splitlines())
    return f"""name: CI
on: pull_request
concurrency:
  group: ${{{{ github.workflow }}}}-${{{{ github.event.pull_request.number }}}}
  cancel-in-progress: true
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
  verdict:
    needs: lint
    if: ${{{{ always() }}}}
    runs-on: ubuntu-latest
    steps:
      - name: Check results
        env:
          LINT_RESULT: ${{{{ needs.lint.result }}}}
          RESULTS: ${{{{ toJSON(needs) }}}}
        run: |
{body}
"""


@pytest.mark.parametrize("run_block", [
    'test "$LINT_RESULT" = success\nCI=true npm test',
    'if test "$LINT_RESULT" = success; then npm test; fi',
    'test "$LINT_RESULT" = success; rm -rf build',
    'test "$LINT_RESULT" = success || echo `./notify.sh`',
    'test "$LINT_RESULT" = success && ./scripts/deploy',
])
def test_opt46_real_work_after_a_result_check_is_not_an_aggregate(
        tmp_path: Path, run_block: str):
    """Every simple command on a line must be a result check, not just the
    line's first word: real work chained after one stays quiet."""
    assert not _opt46_candidate_jobs(tmp_path, _opt46_aggregate_workflow(run_block))


@pytest.mark.parametrize("run_block", [
    "echo \"$RESULTS\" | jq -e 'all(.[]; .result == \"success\")'",
    'if [[ "$LINT_RESULT" == success && -n "$RESULTS" ]]; then exit 0; fi\nexit 1',
    'echo "lint: $LINT_RESULT" >> "$GITHUB_STEP_SUMMARY"\n'
    'test "$LINT_RESULT" = success',
])
def test_opt46_result_only_verdict_shapes_still_fire(
        tmp_path: Path, run_block: str):
    assert _opt46_candidate_jobs(tmp_path, _opt46_aggregate_workflow(run_block))


def _opt46_scanned_aggregate(tmp_path: Path, *, job_name: str | None = None,
                             matrix: bool = False) -> dict:
    workflow = _opt46_aggregate_workflow('test "$LINT_RESULT" = success')
    if job_name is not None:
        workflow = workflow.replace(
            "  verdict:\n", f"  verdict:\n    name: {job_name}\n", 1)
    if matrix:
        workflow = workflow.replace(
            "  verdict:\n",
            "  verdict:\n    strategy:\n      matrix:\n        os: [linux]\n", 1)
    _write_workflow(tmp_path, "ci.yml", workflow)
    return _scan(tmp_path)


def _required(names: set[str], **kwargs) -> "object":
    import collect_runs as cr
    return cr.RequiredChecks(frozenset(names), **kwargs)


def test_opt46_non_required_aggregate_is_promoted_with_cancel_aware_advice(
        tmp_path: Path):
    import collect_runs as cr

    scanned = _opt46_scanned_aggregate(tmp_path)
    promoted = cr._promote_opt46_aggregates(
        scanned["opt46_aggregate_candidates"],
        _required({"lint"}, complete=True))
    assert [f["affected_jobs"] for f in promoted] == [["verdict"]]
    evidence = promoted[0]["evidence"]
    assert "check `verdict` is not required" in evidence
    assert "`if: ${{ !cancelled() }}` is safe here" in evidence
    assert "failure, cancelled or skipped" in evidence
    assert "Runner-minute effect: saving" in evidence
    assert promoted[0]["opt46_required_check_status"] == "not_required"


@pytest.mark.parametrize("required", [
    {"verdict"}, {"ci / verdict"}, {"verdict (linux)"}, {"lint", "verdict"},
])
def test_opt46_required_aggregate_keeps_always(tmp_path: Path, required: set):
    """A skipped required check reads as passing, so a required aggregate is
    never told to move to `!cancelled()`."""
    import collect_runs as cr

    scanned = _opt46_scanned_aggregate(tmp_path)
    assert cr._promote_opt46_aggregates(
        scanned["opt46_aggregate_candidates"],
        _required(required, complete=True)) == []


@pytest.mark.parametrize("read", [
    None,
    {"complete": False},
    {"complete": True, "classic_read": False},
    {"complete": True, "rulesets_read": False},
])
def test_opt46_unknown_required_status_never_recommends_cancelled(
        tmp_path: Path, read):
    import collect_runs as cr

    scanned = _opt46_scanned_aggregate(tmp_path)
    required = None if read is None else _required({"lint"}, **read)
    assert cr._promote_opt46_aggregates(
        scanned["opt46_aggregate_candidates"], required) == []


@pytest.mark.parametrize("shape", [
    {"job_name": "Verdict ${{ github.event_name }}"}, {"matrix": True}])
def test_opt46_unreadable_check_name_stays_quiet(tmp_path: Path, shape: dict):
    import collect_runs as cr

    scanned = _opt46_scanned_aggregate(tmp_path, **shape)
    assert scanned["opt46_aggregate_candidates"]
    assert cr._promote_opt46_aggregates(
        scanned["opt46_aggregate_candidates"],
        _required({"lint"}, complete=True)) == []


def test_opt46_named_aggregate_matches_its_display_name(tmp_path: Path):
    import collect_runs as cr

    scanned = _opt46_scanned_aggregate(tmp_path, job_name="All checks")
    cands = scanned["opt46_aggregate_candidates"]
    assert cands[0]["opt46_check_context"] == "All checks"
    assert cr._promote_opt46_aggregates(
        cands, _required({"All checks"}, complete=True)) == []
    assert cr._promote_opt46_aggregates(
        cands, _required({"verdict"}, complete=True))


def test_opt46_static_only_report_never_recommends_cancelled(tmp_path: Path):
    """Without a required-check read the report must not tell anyone to move
    an aggregate to `!cancelled()`."""
    import blocking_path as bp

    scanned = _opt46_scanned_aggregate(tmp_path)
    assert "OPT46" not in _patterns(scanned)
    assert "!cancelled()" not in bp.render(scanned)


def test_opt46_promoted_aggregate_heading_states_an_unsized_saving(
        tmp_path: Path):
    """The saving is real but unsized: the group heading must say so with its
    reason, never `no bill saving`."""
    import blocking_path as bp
    import collect_runs as cr

    scanned = _opt46_scanned_aggregate(tmp_path)
    scanned["findings"].extend(cr._promote_opt46_aggregates(
        scanned.pop("opt46_aggregate_candidates"),
        _required({"lint"}, complete=True)))
    finding = next(f for f in scanned["findings"] if f["pattern"] == "OPT46")
    assert finding["runner_min_unsized_reason"]
    heading = next(
        line for line in bp.render(scanned).splitlines()
        if line.startswith("<summary><strong>OPT46 - "))
    assert "no bill saving" not in heading
    assert "runner-minute saving: unsized (" in heading


def test_opt46_and_opt32_docs_keep_required_aggregates_on_always():
    refs = _SKILL_DIR / "references"
    opt46 = refs / "patterns" / ("opt46-superseded-runs-not-cancelled-"
                                 "missing-concurrency-or-cancel-.md")
    opt32 = refs / "patterns" / ("opt32-missing-paths-paths-ignore-on-"
                                 "expensive-workflows.md")
    index = " ".join((refs / "optimization-patterns.md").read_text(
        encoding="utf-8").split())
    for doc in (opt46, opt32):
        text = " ".join(doc.read_text(encoding="utf-8").split())
        assert "cancel one run" not in text, doc.name
        assert "a job skipped by its `if:` reports success" in text.lower(), doc.name
    assert "cancel one run" not in index
    # OPT32's verdict IS the required check, so it keeps `always()`; the index
    # carries the same paragraph as the pattern file.
    opt32_text = " ".join(opt32.read_text(encoding="utf-8").split())
    fail_closed = opt32_text.split("**Fail closed:**")[1].split("**Required")[0]
    assert "(`if: always()`)" in fail_closed
    assert "Keep `if: always()` rather than OPT46's `!cancelled()`" in fail_closed
    assert fail_closed in index
    opt46_text = " ".join(opt46.read_text(encoding="utf-8").split())
    assert "(non-required checks only)" in opt46_text
    assert "keeps `if: always()`" in opt46_text


def test_opt5_suppressed_when_pnpm_action_setup_caches(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: pnpm/action-setup@v4
        with:
          cache: true
      - run: pnpm install
"""
    assert "OPT5" not in _scan_one(tmp_path, neg)


def test_opt52_58_skip_uncacheable_and_explicit(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml",
                    "name: x\non: push\njobs:\n  run:\n    runs-on: ubuntu-latest\n"
                    "    steps:\n      - run: turbo run clean lint build\n")
    _write_turbo(tmp_path, """{
  "tasks": {
    "clean": { "cache": false },
    "lint": { "outputs": [] },
    "build": { "cache": true }
  }
}""")
    fired = _patterns(_scan(tmp_path))
    # clean (cache:false) and lint (explicit outputs:[]) are NOT flagged;
    # build (cacheable, no outputs/inputs key) IS.
    data = _scan(tmp_path)
    opt52 = _finding(data, "OPT52")
    assert opt52 and "build" in opt52["evidence"]
    assert "clean" not in opt52["evidence"] and "lint" not in opt52["evidence"]


def test_opt16_different_working_directory_not_dup(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  demo:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm install
      - run: pnpm install
        working-directory: demo/app
"""
    assert "OPT16" not in _scan_one(tmp_path, neg)


def test_opt16_reinstall_after_changeset_version_not_dup(tmp_path: Path):
    neg = """name: Release
on: push
jobs:
  stable:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm install
      - run: pnpm changeset version
      - run: pnpm install
"""
    assert "OPT16" not in _scan_one(tmp_path, neg, name="release.yml")


def test_opt16_reinstall_in_same_step_as_version_not_dup(tmp_path: Path):
    """The re-build often shares a multi-line step with the version bump
    (changeset version + build) — must still be recognized as a re-sync."""
    neg = """name: Release
on: push
jobs:
  stable:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm build
      - run: |
          pnpm changeset version
          pnpm install
          pnpm build
"""
    assert "OPT16" not in _scan_one(tmp_path, neg, name="release.yml")


def test_opt1_suppressed_when_job_runs_package_script(tmp_path: Path):
    neg = """name: e2e-docs
on: pull_request
jobs:
  docs:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm exec playwright install --with-deps chromium
      - run: pnpm test:smoke
"""
    assert "OPT1" not in _scan_one(tmp_path, neg, name="e2e-docs.yml")


# =============================================================================
# Phase 2c — cross-workflow / repo-context detectors
# =============================================================================

def _findings(data: dict) -> list[dict]:
    return data["findings"]


def test_opt7_pnpm_version_drift(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: pnpm/action-setup@v4
        with:
          version: 9.1.0
""")
    _write_workflow(tmp_path, "release.yml", """name: Release
on: push
jobs:
  release:
    runs-on: ubuntu-latest
    steps:
      - uses: pnpm/action-setup@v4
        with:
          version: 8.15.0
""")
    assert "OPT7" in _patterns(_scan(tmp_path))


def test_opt7_negative_consistent_versions(tmp_path: Path):
    for name in ("ci.yml", "release.yml"):
        _write_workflow(tmp_path, name, """name: X
on: push
jobs:
  j:
    runs-on: ubuntu-latest
    steps:
      - uses: pnpm/action-setup@v4
        with:
          version: 9.1.0
""")
    assert "OPT7" not in _patterns(_scan(tmp_path))


def test_opt12_duplicated_setup(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: pnpm/action-setup@v4
      - uses: actions/setup-node@v4
      - run: pnpm install
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: pnpm/action-setup@v4
      - uses: actions/setup-node@v4
      - run: pnpm install
"""
    assert "OPT12" in _scan_one(tmp_path, pos)


def test_opt12_negative_checkout_only_status_jobs(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  ok-a:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: echo a
  ok-b:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: echo b
"""
    assert "OPT12" not in _scan_one(tmp_path, neg)


def test_opt37_cache_race_candidate_is_low_severity(tmp_path: Path):
    _write_workflow(tmp_path, "prebuild.yml", """name: Prebuild
on: pull_request
env:
  TURBO_CACHE: remote:rw
jobs:
  prebuild:
    runs-on: ubuntu-latest
    steps:
      - run: turbo run build
""")
    _write_workflow(tmp_path, "lint.yml", """name: Lint
on: pull_request
env:
  TURBO_CACHE: remote:ro
jobs:
  validate:
    runs-on: ubuntu-latest
    steps:
      - run: turbo run build
""")
    data = _scan(tmp_path)
    opt37 = [f for f in _findings(data) if f["pattern"] == "OPT37"]
    assert opt37, "OPT37 candidate should fire"
    f = opt37[0]
    assert f["severity"] == "LOW", "structural candidate must be LOW, not HIGH"
    assert f.get("needs_log_confirmation") is True
    assert "STRUCTURAL CANDIDATE" in f["evidence"]


def test_opt37_negative_workflow_run_linked(tmp_path: Path):
    _write_workflow(tmp_path, "prebuild.yml", """name: Prebuild
on: pull_request
env:
  TURBO_CACHE: remote:rw
jobs:
  prebuild:
    runs-on: ubuntu-latest
    steps:
      - run: turbo run build
""")
    _write_workflow(tmp_path, "lint.yml", """name: Lint
on:
  workflow_run:
    workflows: [Prebuild]
    types: [completed]
env:
  TURBO_CACHE: remote:ro
jobs:
  validate:
    runs-on: ubuntu-latest
    steps:
      - run: turbo run build
""")
    assert "OPT37" not in _patterns(_scan(tmp_path))


def test_opt40_monorepo_single_app_no_filter(tmp_path: Path):
    (tmp_path / "apps").mkdir()
    (tmp_path / "turbo.json").write_text("{}", encoding="utf-8")
    pos = """name: CI
on: pull_request
jobs:
  web-quality:
    runs-on: ubuntu-latest
    steps:
      - run: cd apps/web && pnpm playwright test
"""
    assert "OPT40" in _scan_one(tmp_path, pos)


def test_opt40_negative_with_paths_filter(tmp_path: Path):
    (tmp_path / "apps").mkdir()
    (tmp_path / "turbo.json").write_text("{}", encoding="utf-8")
    pos = """name: CI
on:
  pull_request:
    paths: ['apps/web/**']
jobs:
  web-quality:
    runs-on: ubuntu-latest
    steps:
      - run: cd apps/web && pnpm playwright test
"""
    assert "OPT40" not in _scan_one(tmp_path, pos)


def test_opt40_negative_pr_filtered_push_unfiltered(tmp_path: Path):
    # OPT40 is PR-scoped: its evidence claims "every PR". When `pull_request`
    # carries a `paths:` filter, PRs are gated even if a sibling bare `push`
    # trigger is not — so OPT40 must NOT fire (the PR claim would be false).
    # The all-triggers `_on_has_paths_filter` would wrongly keep firing here.
    (tmp_path / "apps").mkdir()
    (tmp_path / "turbo.json").write_text("{}", encoding="utf-8")
    neg = """name: CI
on:
  pull_request:
    paths: ['apps/web/**']
  push:
jobs:
  web-quality:
    runs-on: ubuntu-latest
    steps:
      - run: cd apps/web && pnpm playwright test
"""
    assert "OPT40" not in _scan_one(tmp_path, neg)


def test_opt40_negative_shared_package_target(tmp_path: Path):
    # Per-instance precondition: a target under `packages/` is a SHARED library,
    # not an app — most PRs legitimately touch it, so OPT40 ("affected APP") must
    # NOT fire (mastra `--filter ./packages/server` peerdeps-check regression).
    (tmp_path / "packages").mkdir()
    (tmp_path / "turbo.json").write_text("{}", encoding="utf-8")
    neg = """name: CI
on: pull_request
jobs:
  peerdeps-check:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm --filter ./packages/server check
"""
    assert "OPT40" not in _scan_one(tmp_path, neg)


# =============================================================================
# Phase 2d — repo-file (turbo.json) detectors + OPT3
# =============================================================================

def test_opt3_flags_read_only_cache_not_read_write(tmp_path: Path):
    # `remote:rw` is the CORRECT config for ephemeral CI runners (local cache never
    # persists), so it is NOT flagged. Only `remote:ro` (reads but never writes the
    # cache) is — that's the genuinely-suspect case.
    rw = """name: CI
on: push
env:
  TURBO_CACHE: remote:rw
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: turbo run build
"""
    assert "OPT3" not in _scan_one(tmp_path, rw, name="ci.yml")
    ro = rw.replace("remote:rw", "remote:ro")
    assert "OPT3" in _scan_one(tmp_path, ro, name="ci.yml")


def test_opt3_excludes_release_workflow(tmp_path: Path):
    """In a release workflow remote:rw is OPT42's territory, not OPT3's."""
    pos = """name: Release
on: push
env:
  TURBO_CACHE: remote:rw
jobs:
  release:
    runs-on: ubuntu-latest
    steps:
      - run: turbo run build
"""
    fired = _scan_one(tmp_path, pos, name="release.yml")
    assert "OPT3" not in fired
    assert "OPT42" in fired


def _write_turbo(tmp_path: Path, obj: str) -> None:
    (tmp_path / "turbo.json").write_text(obj, encoding="utf-8")


def test_opt52_58_60_missing_outputs_inputs_ciconfig(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs:\n  run:\n    runs-on: ubuntu-latest\n    steps:\n      - run: turbo run build\n")
    _write_turbo(tmp_path, """{
  "tasks": {
    "build": { "cache": true }
  }
}""")
    fired = _patterns(_scan(tmp_path))
    assert "OPT52" in fired   # build has no outputs
    assert "OPT58" in fired   # build has no inputs
    assert "OPT60" in fired   # no ui / futureFlags / outputLogs


def test_opt53_unstable_env(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs:\n  run:\n    runs-on: ubuntu-latest\n    steps:\n      - run: turbo run build\n")
    _write_turbo(tmp_path, """{
  "globalEnv": ["GITHUB_RUN_ID"],
  "tasks": { "build": { "outputs": ["dist/**"], "inputs": ["src/**"] } }
}""")
    assert "OPT53" in _patterns(_scan(tmp_path))


def test_opt59_runtime_only_secret(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs:\n  run:\n    runs-on: ubuntu-latest\n    steps:\n      - run: turbo run build\n")
    _write_turbo(tmp_path, """{
  "globalEnv": ["ANTHROPIC_API_KEY", "NEXT_PUBLIC_URL"],
  "tasks": { "build": { "outputs": ["dist/**"], "inputs": ["src/**"] } }
}""")
    fired = _patterns(_scan(tmp_path))
    assert "OPT59" in fired


def test_turbo_negative_well_configured(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs:\n  run:\n    runs-on: ubuntu-latest\n    steps:\n      - run: turbo run build\n")
    _write_turbo(tmp_path, """{
  "ui": "stream",
  "futureFlags": { "affectedUsingTaskInputs": true },
  "tasks": {
    "build": {
      "outputs": ["dist/**"],
      "inputs": ["src/**"],
      "outputLogs": "new-only"
    }
  }
}""")
    fired = _patterns(_scan(tmp_path))
    for pat in ("OPT52", "OPT53", "OPT58", "OPT59", "OPT60"):
        assert pat not in fired, f"{pat} should not fire on a well-configured turbo.json"


def test_turbo_unparseable_is_a_coverage_gap_not_clean(tmp_path: Path):
    """A present-but-unparseable turbo.json must surface in scan_incomplete —
    never be silently treated as 'no turbo findings'."""
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    _write_turbo(tmp_path, "{ this is : not json , , }")
    data = _scan(tmp_path)
    reasons = " ".join(r.get("reason", "") for r in data["scan_incomplete"])
    assert "turbo.json" in reasons and "NOT evaluated" in reasons
    assert "OPT52" not in _patterns(data)  # and no fabricated findings


# =============================================================================
# Declarative engine + wf-name routing (regression coverage)
# =============================================================================

def test_opt6_declarative_match_positive_and_negative(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/cache@v4
        with:
          key: build-${{ github.sha }}
          path: dist
"""
    assert "OPT6" in _scan_one(tmp_path, pos)
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/cache@v4
        with:
          key: build-${{ hashFiles('pnpm-lock.yaml') }}
          path: dist
"""
    assert "OPT6" not in _scan_one(tmp_path, neg)


def test_opt6_suppressed_when_restore_keys_present(tmp_path: Path):
    """A per-run primary key WITH a restore-keys prefix still restores content
    via fallback — not a defeated cache (OPT8 guardrail)."""
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/cache@v4
        with:
          key: ${{ runner.os }}-turbo-${{ github.sha }}
          restore-keys: |
            ${{ runner.os }}-turbo-
          path: .turbo
"""
    assert "OPT6" not in _scan_one(tmp_path, neg)


def test_opt42_wf_name_filter_does_not_fire_outside_release(tmp_path: Path):
    """OPT42 (release-only) must NOT fire on ci.yml; OPT3 owns non-release (the
    read-only `remote:ro` case — `remote:rw` is correct and flagged by neither)."""
    content = """name: CI
on: push
env:
  TURBO_CACHE: remote:ro
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: turbo run build
"""
    fired = _scan_one(tmp_path, content, name="ci.yml")
    assert "OPT42" not in fired
    assert "OPT3" in fired


def test_opt9_tsc_without_then_with_build_flag(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  types:
    runs-on: ubuntu-latest
    steps:
      - run: npx tsc --noEmit
"""
    assert "OPT9" in _scan_one(tmp_path, pos)
    neg = """name: CI
on: push
jobs:
  types:
    runs-on: ubuntu-latest
    steps:
      - run: npx tsc --build
"""
    assert "OPT9" not in _scan_one(tmp_path, neg)


# =============================================================================
# Phase 2e — OPT19 source-file sleep grep
# =============================================================================

def test_opt19_source_sleep_dominance(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    e2e = tmp_path / "packages" / "app" / "e2e" / "tests"
    e2e.mkdir(parents=True)
    (e2e / "flow.spec.ts").write_text(
        "test('x', async ({ page }) => {\n"
        "  await page.waitForTimeout(3000);\n"
        "  await sleep(2000);\n"
        "  await new Promise(r => setTimeout(r, 5000));\n"
        "});\n", encoding="utf-8")
    data = _scan(tmp_path)
    opt19 = [f for f in data["findings"] if f["pattern"] == "OPT19"]
    assert opt19, "OPT19 should fire on test-source sleeps"
    f = opt19[0]
    # 3000 + 2000 + 5000 = 10000ms = 10s
    assert f["wall_clock_p50_s"] == 10.0, f["wall_clock_p50_s"]
    assert f.get("measured_signal")
    # OPT19's remedy edits TEST SOURCE (not CI config), so it's advisory — a
    # reliability/hygiene signal, never a ranked optimization (same as OPT48).
    assert f.get("advisory") is True


def test_opt19_negative_timeout_guard_not_counted(tmp_path: Path):
    """A `setTimeout(() => …, N)` timeout-guard never blocks and must not count."""
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    t = tmp_path / "tests"
    t.mkdir()
    (t / "guard.test.ts").write_text(
        "it('x', () => {\n"
        "  const h = setTimeout(() => reject(new Error('timeout')), 30000);\n"
        "});\n", encoding="utf-8")
    assert "OPT19" not in _patterns(_scan(tmp_path))


def test_opt19_python_time_sleep_seconds_to_ms(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    t = tmp_path / "tests"
    t.mkdir()
    (t / "test_slow.py").write_text(
        "def test_x():\n    import time\n    time.sleep(2.5)\n", encoding="utf-8")
    data = _scan(tmp_path)
    opt19 = [f for f in data["findings"] if f["pattern"] == "OPT19"]
    assert opt19, "OPT19 should fire on Python time.sleep"
    # 2.5s → 2.5 (seconds × 1000ms / 1000 = 2.5s wall-clock)
    assert opt19[0]["wall_clock_p50_s"] == 2.5


def test_opt19_ellipsis_stub_does_not_crash(tmp_path: Path):
    """`time.sleep(...)` is the common Ellipsis stub for an unimplemented body.

    Its non-numeric capture must not raise ValueError out of the scanner (a
    crash there is fatal — run.py aborts the whole audit) and must not count
    as an OPT19 occurrence, since there is no real numeric delay to sum."""
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    t = tmp_path / "tests"
    t.mkdir()
    (t / "test_stub.py").write_text(
        "def test_x():\n    import time\n    time.sleep(...)\n", encoding="utf-8")
    data = _scan(tmp_path)  # must not raise (subprocess check=True would surface a crash)
    assert "OPT19" not in _patterns(data)


def test_opt19_malformed_numeric_does_not_crash(tmp_path: Path):
    """`time.sleep(1.2.3)` is a malformed multi-dot literal (invalid Python).
    Scanning must not crash; the greedy float grammar captures the leading
    valid prefix (1.2) and OPT19 fires on it. Assert that DEFINED behavior so
    the malformed case isn't left silent (there is no producible real code with
    a multi-dot sleep arg, so best-effort prefix capture is acceptable)."""
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    t = tmp_path / "tests"
    t.mkdir()
    (t / "test_malformed.py").write_text(
        "def test_x():\n    import time\n    time.sleep(1.2.3)\n", encoding="utf-8")
    data = _scan(tmp_path)  # must not raise
    assert isinstance(data, dict)
    opt19 = [f for f in data["findings"] if f["pattern"] == "OPT19"]
    assert opt19, "the leading 1.2 prefix of 1.2.3 is captured (greedy), so OPT19 fires"
    assert opt19[0]["wall_clock_p50_s"] == 1.2


def test_opt19_python_time_sleep_still_counts_with_tightened_grammar(tmp_path: Path):
    """Tightening the numeric capture must not regress the real detector."""
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    t = tmp_path / "tests"
    t.mkdir()
    (t / "test_slow.py").write_text(
        "def test_x():\n    import time\n    time.sleep(1.5)\n", encoding="utf-8")
    data = _scan(tmp_path)
    opt19 = [f for f in data["findings"] if f["pattern"] == "OPT19"]
    assert opt19, "OPT19 should still fire on time.sleep(1.5)"
    assert opt19[0]["wall_clock_p50_s"] == 1.5


def test_opt19_python_time_sleep_leading_dot_float(tmp_path: Path):
    """`time.sleep(.5)` is a valid 0.5s sleep with no leading digit — the
    tightened grammar must still capture it (500ms → 0.5s wall-clock), not
    over-narrow to require a leading digit and miss it."""
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    t = tmp_path / "tests"
    t.mkdir()
    (t / "test_slow.py").write_text(
        "def test_x():\n    import time\n    time.sleep(.5)\n", encoding="utf-8")
    data = _scan(tmp_path)
    opt19 = [f for f in data["findings"] if f["pattern"] == "OPT19"]
    assert opt19, "OPT19 should fire on time.sleep(.5)"
    # .5s → 0.5 * 1000ms / 1000 = 0.5s wall-clock
    assert opt19[0]["wall_clock_p50_s"] == 0.5


# =============================================================================
# Phase 2e — OPT113 oversized test fixtures
# =============================================================================

def test_opt113_finds_test_executable_used_as_archive_fixture(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: go test -race ./...
""")
    source = tmp_path / "runtime" / "archive_test.go"
    source.parent.mkdir()
    source.write_text('''package runtime

import (
    "archive/zip"
    "io"
    "os"
    "testing"
)

func controllerFixture(t *testing.T) string {
    path, err := os.Executable()
    if err != nil { t.Fatal(err) }
    return path
}

func TestArchiveController(t *testing.T) {
    input, err := os.Open(controllerFixture(t))
    if err != nil { t.Fatal(err) }
    writer := zip.NewWriter(io.Discard)
    entry, _ := writer.Create("controller")
    _, _ = io.Copy(entry, input)
}
''', encoding="utf-8")

    findings = [row for row in _scan(tmp_path)["findings"]
                if row.get("pattern") == "OPT113"]
    assert findings, "expected oversized executable fixture guidance"
    assert "small shared byte fixture" in findings[0]["fix_strategy"].lower()
    assert "runner-minute saving: unsized" in findings[0]["evidence"].lower()


def test_opt113_keeps_small_archive_fixture_and_metadata_check_quiet(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: go test -race ./...
""")
    small = tmp_path / "small" / "archive_test.go"
    small.parent.mkdir()
    small.write_text('''package small
import ("archive/zip"; "io"; "os"; "path/filepath"; "testing")
func TestArchiveController(t *testing.T) {
    path := filepath.Join(t.TempDir(), "controller")
    _ = os.WriteFile(path, []byte("fixture"), 0755)
    writer := zip.NewWriter(io.Discard)
    entry, _ := writer.Create("controller")
    _, _ = entry.Write([]byte("fixture"))
}
''', encoding="utf-8")
    metadata = tmp_path / "metadata" / "executable_test.go"
    metadata.parent.mkdir()
    metadata.write_text('''package metadata
import ("archive/zip"; "io"; "os"; "testing")
func TestExecutableMode(t *testing.T) {
    path, _ := os.Executable()
    info, _ := os.Stat(path)
    if info.Mode()&0111 == 0 { t.Fatal("not executable") }
    writer := zip.NewWriter(io.Discard)
    entry, _ := writer.Create("small")
    _, _ = entry.Write([]byte("small fixture"))
}
''', encoding="utf-8")

    assert not [row for row in _scan(tmp_path)["findings"]
                if row.get("pattern") == "OPT113"]


def test_opt113_finds_explicitly_built_binary_used_as_compression_fixture(
        tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: pull_request\njobs: {}\n")
    source = tmp_path / "bundle" / "bundle_test.go"
    source.parent.mkdir()
    source.write_text('''package bundle
import ("compress/gzip"; "io"; "os"; "os/exec"; "testing")
func TestCompressedPayload(t *testing.T) {
    output := t.TempDir() + "/fixture-bin"
    if err := exec.Command("go", "build", "-o", output, "./cmd/fixture").Run(); err != nil {
        t.Fatal(err)
    }
    input, _ := os.Open(output)
    writer := gzip.NewWriter(io.Discard)
    _, _ = io.Copy(writer, input)
}
''', encoding="utf-8")

    findings = [row for row in _scan(tmp_path)["findings"]
                if row.get("pattern") == "OPT113"]
    assert findings, "expected explicit build-output fixture guidance"
    assert "binary built by the test" in findings[0]["evidence"]


# Near-miss shapes where the real binary IS the contract (signature, ELF /
# Mach-O header, execution), or where the executable read and the transform
# are unrelated. OPT113 must stay quiet: a byte fixture cannot replace these.
_OPT113_NEAR_MISSES = {
    "signature-of-real-binary": '''package u
import ("crypto/ed25519"; "crypto/sha256"; "os"; "testing")
func TestSelfSignature(t *testing.T) {
    exe, _ := os.Executable()
    data, _ := os.ReadFile(exe)
    sum := sha256.Sum256(data)
    if !ed25519.Verify(pub, sum[:], sig) { t.Fatal("bad sig") }
}
''',
    "elf-header-plus-unrelated-digest": '''package u
import ("bytes"; "crypto/sha256"; "debug/elf"; "os"; "testing")
func TestELF(t *testing.T) {
    exe, _ := os.Executable()
    data, _ := os.ReadFile(exe)
    if _, err := elf.NewFile(bytes.NewReader(data)); err != nil { t.Fatal(err) }
}
func TestDigest(t *testing.T) { _ = sha256.Sum256([]byte("x")) }
''',
    "macho-header-plus-unrelated-digest": '''package u
import ("crypto/sha256"; "debug/macho"; "os"; "testing")
func TestMachO(t *testing.T) {
    exe, _ := os.Executable()
    f, _ := os.Open(exe)
    _, _ = macho.NewFile(f)
}
func TestDigest(t *testing.T) { _ = sha256.Sum256([]byte("x")) }
''',
    "go-build-join-output-and-unrelated-read": '''package u
import ("crypto/sha256"; "os"; "os/exec"; "path/filepath"; "testing")
func TestBuildAndRun(t *testing.T) {
    dir := t.TempDir()
    _ = exec.Command("go", "build", "-o", filepath.Join(dir, "app"), ".").Run()
    cfg, _ := os.ReadFile(filepath.Join("testdata", "config.json"))
    _ = sha256.Sum256(cfg)
}
''',
    "magic-byte-check-plus-unrelated-zip": '''package u
import ("archive/zip"; "io"; "os"; "testing")
func TestMagic(t *testing.T) {
    exe, _ := os.Executable()
    data, _ := os.ReadFile(exe)
    if data[0] != 0x7f { t.Fatal("not elf") }
}
func TestZip(t *testing.T) {
    w := zip.NewWriter(io.Discard)
    e, _ := w.Create("small")
    _, _ = e.Write([]byte("small"))
}
''',
    "self-update-copies-and-executes-binary": '''package u
import ("crypto/sha256"; "io"; "os"; "os/exec"; "testing")
func TestSelfUpdate(t *testing.T) {
    exe, _ := os.Executable()
    src, _ := os.Open(exe)
    dst, _ := os.Create(t.TempDir() + "/copy")
    _, _ = io.Copy(dst, src)
    dst.Close()
    _ = exec.Command(dst.Name(), "-test.run=TestHelper").Run()
    _ = sha256.Sum256([]byte("update"))
}
''',
    "archived-binary-is-extracted-and-executed": '''package u
import ("archive/zip"; "io"; "os"; "os/exec"; "testing")
func TestArchiveRoundTripRuns(t *testing.T) {
    exe, _ := os.Executable()
    in, _ := os.Open(exe)
    w := zip.NewWriter(io.Discard)
    e, _ := w.Create("bin")
    _, _ = io.Copy(e, in)
    out := extract(t)
    if err := exec.Command(out, "-test.run=TestNone").Run(); err != nil { t.Fatal(err) }
}
''',
    "sidecar-next-to-binary-is-hashed": '''package u
import ("crypto/sha256"; "os"; "testing")
func TestSidecar(t *testing.T) {
    exe, _ := os.Executable()
    b, _ := os.ReadFile(exe + ".sha256")
    _ = sha256.Sum256(b)
}
''',
    "testdata-beside-binary-is-hashed": '''package u
import ("crypto/sha256"; "os"; "path/filepath"; "testing")
func TestData(t *testing.T) {
    exe, _ := os.Executable()
    b, _ := os.ReadFile(filepath.Join(filepath.Dir(exe), "testdata", "x"))
    _ = sha256.Sum256(b)
}
''',
    "archived-binary-mode-is-asserted": '''package u
import ("archive/zip"; "io"; "os"; "testing")
func TestArchivePreservesExecutableBit(t *testing.T) {
    exe, _ := os.Executable()
    info, _ := os.Stat(exe)
    in, _ := os.Open(exe)
    w := zip.NewWriter(io.Discard)
    e, _ := w.Create("bin")
    _, _ = io.Copy(e, in)
    if info.Mode().Perm()&0o111 == 0 { t.Fatal("not executable") }
}
''',
}


@pytest.mark.parametrize("name", sorted(_OPT113_NEAR_MISSES))
def test_opt113_near_miss_shapes_stay_quiet(tmp_path: Path, name: str):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: pull_request\njobs: {}\n")
    source = tmp_path / "pkg" / "near_miss_test.go"
    source.parent.mkdir()
    source.write_text(_OPT113_NEAR_MISSES[name], encoding="utf-8")
    assert not [row for row in _scan(tmp_path)["findings"]
                if row.get("pattern") == "OPT113"], name


def test_opt113_finds_executable_hashed_through_streaming_writer(tmp_path: Path):
    """The plain shape from the issue: the test binary streamed into a hash."""
    _write_workflow(tmp_path, "ci.yml", "name: x\non: pull_request\njobs: {}\n")
    source = tmp_path / "pkg" / "digest_test.go"
    source.parent.mkdir()
    source.write_text('''package pkg
import ("crypto/sha256"; "io"; "os"; "testing")
func TestBundleDigest(t *testing.T) {
    exe, err := os.Executable()
    if err != nil { t.Fatal(err) }
    f, err := os.Open(exe)
    if err != nil { t.Fatal(err) }
    h := sha256.New()
    if _, err := io.Copy(h, f); err != nil { t.Fatal(err) }
}
''', encoding="utf-8")
    findings = [row for row in _scan(tmp_path)["findings"]
                if row.get("pattern") == "OPT113"]
    assert findings, "expected the executable-to-hash flow to fire"
    assert findings[0]["evidence_snippet"].strip() == "f, err := os.Open(exe)"


# =============================================================================
# Evidence quality — findings must carry the VERBATIM matched code, not prose
# (regression for the "evidence doesn't let a human verify the claim" audit).
# =============================================================================

def _finding(data: dict, pattern: str) -> dict | None:
    return next((f for f in data["findings"] if f["pattern"] == pattern), None)


def test_static_finding_carries_verbatim_snippet(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: pnpm build
"""
    data = _scan_dir_with(tmp_path, pos)
    f = _finding(data, "OPT28")
    assert f and "fetch-depth: 0" in (f.get("evidence_snippet") or "")
    assert f["line"] > 1  # precise line, not the top of the file


def test_absence_finding_shows_on_block(tmp_path: Path):
    pos = """name: CI
on:
  pull_request:
    types: [opened, synchronize]
  push:
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        n: [1, 2]
    steps:
      - run: pnpm test
"""
    data = _scan_dir_with(tmp_path, pos)
    f = _finding(data, "OPT32")  # missing paths filter — an absence
    assert f, "OPT32 should fire"
    snip = f.get("evidence_snippet") or ""
    assert "on:" in snip and "pull_request" in snip  # the block proving the absence


def test_opt32_push_only_evidence_omits_pr_claim_and_note(tmp_path: Path):
    # A push-only workflow never runs on PRs, so its OPT32 evidence must not
    # claim it "triggers on pull_request/push", and must drop the REQUIRED
    # status-check NOTE (which only makes sense for PR-triggered workflows).
    pos = """name: release-plz
on:
  push:
    branches: [main]
jobs:
  release:
    runs-on: ubuntu-latest
    steps:
      - run: cargo build
"""
    data = _scan_dir_with(tmp_path, pos)
    f = _finding(data, "OPT32")
    assert f, "OPT32 should fire on a push-only workflow with no paths filter"
    ev = f.get("evidence") or ""
    assert "pull_request" not in ev, ev  # false for a push-only workflow
    assert "triggers on push" in ev, ev  # the true trigger list
    assert "REQUIRED status check" not in ev, ev  # NOTE is meaningless here


def test_opt32_pr_workflow_keeps_required_check_note(tmp_path: Path):
    # A PR-triggered workflow keeps the REQUIRED status-check caveat.
    pos = """name: CI
on:
  pull_request:
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm test
"""
    data = _scan_dir_with(tmp_path, pos)
    f = _finding(data, "OPT32")
    assert f, "OPT32 should fire"
    ev = f.get("evidence") or ""
    assert "triggers on pull_request" in ev, ev
    assert "REQUIRED status check" in ev, ev


def test_opt32_suppressed_on_types_labeled_only_trigger(tmp_path: Path):
    # CLASS-fix routing guard for OPT32 (missing paths filter): a `pull_request`
    # trigger gated to a NON-lifecycle activity (labeled / unlabeled / …) reacts
    # to PR metadata, not code pushes — those events carry no file diff, so a
    # `paths:` filter is irrelevant and OPT32 must NOT fire. Routed through the
    # shared `_pr_trigger_runs_every_pr` predicate (same drain as OPT39/40/33).
    label_only = """name: rerun-danger-on-label
# Re-run Danger whenever the label is (un)applied, regardless of files changed.
on:
  pull_request:
    types: [labeled, unlabeled]
jobs:
  danger:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        n: [1, 2]
    steps:
      - run: pnpm danger ci
"""
    assert "OPT32" not in _scan_one(tmp_path, label_only)


def test_opt32_fires_on_labeled_plus_lifecycle_trigger(tmp_path: Path):
    # Counterpart: a `pull_request` trigger whose `types:` INCLUDES a lifecycle
    # activity (synchronize) still runs on real code pushes, so the missing
    # `paths:` filter IS actionable and OPT32 must still fire.
    mixed = """name: ci
on:
  pull_request:
    types: [labeled, synchronize]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm test
"""
    assert "OPT32" in _scan_one(tmp_path, mixed)


def test_turbo_finding_cites_per_task_lines(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs:\n  run:\n    runs-on: ubuntu-latest\n    steps:\n      - run: turbo run build lint\n")
    _write_turbo(tmp_path, """{
  "tasks": {
    "build": { "cache": true },
    "lint": { "cache": true }
  }
}""")
    f = _finding(_scan(tmp_path), "OPT52")
    assert f and "(L" in f["evidence"]      # task names carry turbo.json line nums
    assert f["line"] > 1                     # anchored at the first offender


def test_opt19_table_has_sleep_line_numbers(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    t = tmp_path / "e2e"
    t.mkdir()
    (t / "a.spec.ts").write_text(
        "test('x', async ({page}) => {\n  await page.waitForTimeout(3000);\n});\n",
        encoding="utf-8")
    f = _finding(_scan(tmp_path), "OPT19")
    headers = f["measured_evidence"]["table"]["headers"]
    assert any("line" in h.lower() for h in headers)
    rows = f["measured_evidence"]["table"]["rows"]
    assert any("L2" in cell for row in rows for cell in row)  # waitForTimeout on line 2


def _scan_dir_with(tmp_path: Path, content: str, name: str = "ci.yml") -> dict:
    _write_workflow(tmp_path, name, content)
    return _scan(tmp_path)


# =============================================================================
# Coverage bookkeeping — the new detectors must register, dropping the
# without-detector count.
# =============================================================================

def test_phase2_patterns_have_detectors(tmp_path: Path):
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    data = _scan(tmp_path)
    without = set(data["catalog_patterns_without_detector"])
    # OPT18 is intentionally NOT auto-detected (manual-review only — service
    # mapping needs docker-compose.yml), so it is excluded here.
    for pat in ("OPT1", "OPT2", "OPT3", "OPT5", "OPT9", "OPT12", "OPT14",
                "OPT16", "OPT19", "OPT21", "OPT27", "OPT29", "OPT31",
                "OPT33", "OPT39", "OPT62", "OPT63", "OPT7", "OPT37", "OPT40", "OPT96",
                "OPT52", "OPT53", "OPT58", "OPT59", "OPT60"):
        assert pat not in without, f"{pat} should have a registered detector"


def test_structural_pattern_without_router_is_reported_not_hidden(tmp_path: Path):
    """A `structural` catalog entry with no critical-path router must be reported
    in catalog_structural_patterns_without_detector, never silently treated as
    covered. OPT74 (trust-boundary cache split) is catalogued for human
    application but has no auto-detector — so it must appear here, while the
    detected structural patterns (OPT70-73, 75) must NOT."""
    _write_workflow(tmp_path, "ci.yml", "name: x\non: push\njobs: {}\n")
    data = _scan(tmp_path)
    without = set(data["catalog_structural_patterns_without_detector"])
    assert "OPT74" in without, "OPT74 has no router and must be reported as uncovered"
    # OPT85 is routed by the drill-time startup leaf; OPT87 remains manual.
    assert "OPT85" not in without
    assert "OPT87" in without
    for pat in ("OPT70", "OPT71", "OPT72", "OPT73", "OPT75"):
        assert pat not in without, f"{pat} has a router and must not be listed"


def _catalog_section(pat: str) -> str:
    """The catalog body of one pattern: its own file under references/patterns/
    (frontmatter, `# <PAT> — ...` title, then the verbatim body)."""
    path = next((_SKILL_DIR / "references" / "patterns").glob(f"{pat.lower()}-*.md"))
    return path.read_text(encoding="utf-8")


def _yaml_blocks(body: str) -> list[str]:
    blocks, cur = [], None
    for line in body.splitlines():
        if line.startswith("```yaml"):
            cur = []
        elif line.startswith("```") and cur is not None:
            blocks.append("\n".join(cur))
            cur = None
        elif cur is not None:
            cur.append(line)
    return blocks


def test_opt45_opt46_fix_recipes_never_prescribe_bare_cancel_in_progress():
    """Catalog lint: OPT45/OPT46 fire on `push`-triggered workflows, so their fix
    recipes must NEVER contain a bare `cancel-in-progress: true` — on a push to
    `main` or a release tag that cancels the in-flight run (a deploy, publish, or
    migration killed halfway). The cancellation must be an expression."""
    for pat in ("OPT45", "OPT46"):
        body = _catalog_section(pat)
        for line in body.splitlines():
            stripped = line.strip()
            # The prose may *name* the unsafe form (that's the warning); only a
            # YAML key assignment is a prescription.
            if stripped.startswith("cancel-in-progress:"):
                value = stripped.split(":", 1)[1].strip()
                assert value != "true", (
                    f"{pat} prescribes a bare `cancel-in-progress: true` — unsafe on "
                    f"the push/main/tag runs this pattern fires on. Use an expression."
                )
                assert value.startswith("${{") or value.startswith(">-"), (
                    f"{pat}'s cancel-in-progress must be an expression, got {value!r}"
                )
        assert "github.event_name" in body, (
            f"{pat}'s fix recipe must scope cancellation by event"
        )


def test_opt45_opt46_recipe_yaml_parses_with_a_single_line_expression():
    """Every `concurrency:` snippet in OPT45/OPT46 must load under a plain YAML
    parser AND yield a one-line `${{ ... }}` expression. A folded (`>-`) scalar
    whose continuation lines are MORE-indented than the first keeps its newlines;
    an expression carrying literal newlines depends on undocumented GHA lexer
    behavior, and if it were ever read as a plain string, a non-empty string is
    truthy → cancels on every event (the deploy-killing shape this recipe exists
    to prevent)."""
    yaml = pytest.importorskip("yaml")
    seen = 0
    for pat in ("OPT45", "OPT46"):
        for block in _yaml_blocks(_catalog_section(pat)):
            doc = yaml.safe_load(block)
            conc = (doc or {}).get("concurrency")
            if not isinstance(conc, dict) or "cancel-in-progress" not in conc:
                continue
            seen += 1
            cip = conc["cancel-in-progress"]
            assert isinstance(cip, str), (
                f"{pat}: cancel-in-progress loaded as {cip!r} ({type(cip).__name__}), "
                f"not an expression string")
            assert "\n" not in cip, (
                f"{pat}: folded scalar kept literal newlines inside the expression: {cip!r}")
            assert cip.startswith("${{") and cip.endswith("}}"), cip
            group = conc.get("group", "")
            assert "\n" not in str(group)
            # F2: the group key must unify push + pull_request on the SAME branch.
            # `head_ref` is the bare branch name; on `push` only `ref_name` is the
            # bare name (`github.ref` is `refs/heads/...` → a different group).
            if "github.head_ref" in str(group):
                assert "github.ref_name" in str(group), (
                    f"{pat}: `github.head_ref || github.ref` does NOT group a branch's "
                    f"push and PR runs together — use `github.ref_name`. Got: {group!r}")
    assert seen >= 3, f"expected OPT45's + OPT46's concurrency recipes, found {seen}"


def test_opt45_recipe_routes_push_only_workflows_to_the_widened_form():
    """F3: `_detect_opt45` fires on `pull_request` OR `push`. On a push-only
    workflow `${{ github.event_name == 'pull_request' }}` is never true — the
    block cancels nothing and the runner-minute saving is zero. OPT45's fix must
    say so mechanically (keyed on the trigger set), not leave it to judgment."""
    body = _catalog_section("OPT45")
    assert "no `pull_request` trigger" in body, (
        "OPT45's fix recipe must route push-only workflows to OPT46's widened form")
    assert "widened" in body and "OPT46" in body


# --- The cancel predicate, evaluated the way GitHub evaluates it ---------------
#
# A tiny evaluator for the GHA-expression subset the OPT45/OPT46 recipes use
# (`==`, `!=`, `&&`, `!`, `startsWith()`, `format()`, single-quoted literals,
# dotted context lookups). It lets the catalog's recipe be executed against real
# event contexts instead of only string-matched — so a predicate that would
# cancel a default-branch run FAILS the suite rather than passing a grep.

def _gha_resolve(tok: str, ctx: dict):
    tok = tok.strip()
    if tok.startswith("'") and tok.endswith("'"):
        return tok[1:-1]
    m = re.fullmatch(r"format\(\s*'([^']*)'\s*,\s*(.+?)\s*\)", tok)
    if m:
        return m.group(1).replace("{0}", str(_gha_resolve(m.group(2), ctx)))
    cur: object = ctx
    for part in tok.split("."):
        cur = cur.get(part, "") if isinstance(cur, dict) else ""
    return cur


def _gha_term(term: str, ctx: dict) -> bool:
    term = term.strip()
    neg = term.startswith("!") and not term.startswith("!=")
    if neg:
        term = term[1:].strip()
    m = re.fullmatch(r"startsWith\(\s*(.+?)\s*,\s*(.+?)\s*\)", term)
    if m:
        val = str(_gha_resolve(m.group(1), ctx)).startswith(
            str(_gha_resolve(m.group(2), ctx)))
    elif "!=" in term:
        a, b = term.split("!=", 1)
        val = _gha_resolve(a, ctx) != _gha_resolve(b, ctx)
    elif "==" in term:
        a, b = term.split("==", 1)
        val = _gha_resolve(a, ctx) == _gha_resolve(b, ctx)
    else:
        raise AssertionError(f"unsupported term in catalog recipe: {term!r}")
    return (not val) if neg else val


def _gha_eval(expr: str, ctx: dict) -> bool:
    body = expr.strip()
    assert body.startswith("${{") and body.endswith("}}"), expr
    body = body[3:-2]
    return all(_gha_term(t, ctx) for t in body.split("&&"))


def _ctx(event_name, *, ref, head_ref="", ref_name="", default_branch="main"):
    return {"github": {
        "event_name": event_name, "ref": ref, "head_ref": head_ref,
        "ref_name": ref_name or ref.rsplit("/", 1)[-1],
        "run_id": "run-1", "workflow": "CI",
        "event": {"repository": {"default_branch": default_branch},
                  "pull_request": {"number": 7}},
    }}


def _gha_interpolate(template: str, ctx: dict) -> str:
    def replace(match):
        body = match.group(1).strip()
        if "||" in body:
            options = [part.strip() for part in body.split("||")]
            return str(next((_gha_resolve(part, ctx) for part in options
                             if _gha_resolve(part, ctx)), ""))
        return str(_gha_resolve(body, ctx))

    return re.sub(r"\$\{\{\s*(.*?)\s*}}", replace, template)


def test_opt46_per_run_non_pr_group_preserves_each_required_validation():
    yaml = pytest.importorskip("yaml")
    recipes = []
    for block in _yaml_blocks(_catalog_section("OPT46")):
        conc = (yaml.safe_load(block) or {}).get("concurrency")
        if isinstance(conc, dict) and "github.run_id" in str(conc.get("group", "")):
            recipes.append(conc)

    assert len(recipes) == 2, "both OPT46 blocks must use per-run groups"
    combined = (
        "${{ github.workflow }}-${{ (github.ref == "
        "format('refs/heads/{0}', github.event.repository.default_branch) || "
        "startsWith(github.ref, 'refs/tags/')) && github.run_id || "
        "format('{0}/{1}', github.event.pull_request.head.repo.full_name || "
        "github.repository, github.head_ref || github.ref_name) }}"
    )
    assert all(recipe["group"] == combined for recipe in recipes)
    assert all("github.event_name" not in recipe["group"] for recipe in recipes)
    assert any("refs/tags/" in recipe["cancel-in-progress"] for recipe in recipes)

    body = _catalog_section("OPT46")
    assert "mutually exclusive for the same event" not in body
    assert "OPT47" in body
    assert "adding `github.event_name`" in body

    # The literal contract above keeps an in-repo PR and feature push on the
    # same repo-qualified branch key (OPT47), while forks cannot collide and
    # default-branch and tag runs select run_id.
    assert "github.event.pull_request.head.repo.full_name" in combined
    assert "github.head_ref || github.ref_name" in combined


# --- A real GitHub-expression evaluator for the OPT46 combined group key ------
#
# The cancel-predicate evaluator above only handles flat `&&` conjunctions. The
# combined group key relies on what `&&` / `||` RETURN (an operand, not a
# boolean), on `&&` binding tighter than `||`, and on parentheses, so it gets a
# small recursive-descent evaluator with GitHub's semantics: `a || b` yields a
# if truthy else b; `a && b` yields a if falsy else b; falsy = false, 0, '',
# null; `==` / `!=` and startsWith() compare strings case-insensitively; a
# missing property is null and interpolates as ''.

_GHX_TOKEN = re.compile(
    r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<num>\d+)|(?P<op>\|\||&&|==|!=|!|\(|\)|,)"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))")


def _ghx_tokens(expr: str) -> list[tuple[str, str]]:
    out, pos, expr = [], 0, expr.strip()
    while pos < len(expr):
        m = _GHX_TOKEN.match(expr, pos)
        assert m and m.end() > pos, f"untokenizable at {expr[pos:]!r}"
        pos = m.end()
        kind = m.lastgroup
        out.append((kind, m.group(kind)))
    return out


def _ghx_truthy(v) -> bool:
    return v not in (None, False, 0, "")


def _ghx_eq(a, b) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()
    return a == b


def _ghx_eval(expr: str, ctx: dict):
    """Evaluate one GitHub expression body (no `${{ }}`) and return its VALUE."""
    toks, i = _ghx_tokens(expr), 0

    def peek():
        return toks[i] if i < len(toks) else (None, None)

    def take(val=None):
        nonlocal i
        tok = peek()
        assert tok[0] is not None and (val is None or tok[1] == val), (tok, val)
        i += 1
        return tok

    def or_():
        v = and_()
        while peek() == ("op", "||"):
            take()
            rhs = and_()
            v = v if _ghx_truthy(v) else rhs
        return v

    def and_():
        v = cmp_()
        while peek() == ("op", "&&"):
            take()
            rhs = cmp_()
            v = rhs if _ghx_truthy(v) else v
        return v

    def cmp_():
        v = unary()
        while peek() in (("op", "=="), ("op", "!=")):
            op = take()[1]
            rhs = unary()
            v = _ghx_eq(v, rhs) if op == "==" else not _ghx_eq(v, rhs)
        return v

    def unary():
        if peek() == ("op", "!"):
            take()
            return not _ghx_truthy(unary())
        return primary()

    def primary():
        kind, val = take()
        if kind == "str":
            return val[1:-1].replace("''", "'")
        if kind == "num":
            return int(val)
        if (kind, val) == ("op", "("):
            v = or_()
            take(")")
            return v
        assert kind == "name", (kind, val)
        if val in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[val]
        if peek() == ("op", "("):
            take("(")
            args = [or_()]
            while peek() == ("op", ","):
                take()
                args.append(or_())
            take(")")
            if val == "format":
                fmt = args[0]
                for n, arg in enumerate(args[1:]):
                    fmt = fmt.replace("{%d}" % n, "" if arg is None else str(arg))
                return fmt
            if val == "startsWith":
                return str(args[0] or "").lower().startswith(str(args[1] or "").lower())
            raise AssertionError(f"unsupported function {val}")
        cur = ctx
        for part in val.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        return cur

    v = or_()
    assert i == len(toks), f"trailing tokens in {expr!r}: {toks[i:]}"
    return v


def _ghx_render(template: str, ctx: dict) -> str:
    def one(m):
        v = _ghx_eval(m.group(1), ctx)
        if v is None:
            return ""
        if isinstance(v, bool):
            return "true" if v else "false"
        return str(v)

    return re.sub(r"\$\{\{(.*?)}}", one, template)


def _ghx_ctx(event_name, *, ref, head_ref="", run_id, default_branch="main",
             repository="upstream/project", head_repository=None):
    ref_name = (ref.split("/", 2)[2] if ref.startswith(("refs/heads/", "refs/tags/"))
                else ref.split("/", 2)[-1])
    return {"github": {
        "event_name": event_name, "ref": ref, "head_ref": head_ref,
        "ref_name": ref_name, "run_id": run_id, "workflow": "CI",
        "repository": repository,
        "event": {
            "repository": {"default_branch": default_branch},
            "pull_request": {
                "head": {"repo": {"full_name": head_repository}}
            } if head_repository is not None else None,
        },
    }}


def test_ghx_evaluator_follows_github_operand_semantics():
    """Fixture-test the evaluator itself, so the recipe test below cannot pass
    because the evaluator is wrong."""
    ctx = {"github": {"head_ref": "", "ref_name": "topic", "run_id": 42}}
    assert _ghx_eval("github.head_ref || github.ref_name", ctx) == "topic"
    assert _ghx_eval("true && github.run_id || 'x'", ctx) == 42
    assert _ghx_eval("false && github.run_id || 'x'", ctx) == "x"
    assert _ghx_eval("'' && 'a'", ctx) == ""
    # `&&` binds tighter than `||`: true || (false && 'b') is true.
    assert _ghx_eval("true || false && 'b'", ctx) is True
    assert _ghx_eval("(true || false) && 'b'", ctx) == "b"
    assert _ghx_eval("github.missing.deep", ctx) is None
    assert _ghx_eval("'Main' == 'main'", ctx) is True
    assert _ghx_eval("!startsWith('refs/tags/v1', 'refs/tags/')", ctx) is False
    assert _ghx_eval("format('refs/heads/{0}', 'dev')", ctx) == "refs/heads/dev"
    assert _ghx_render("${{ github.workflow }}-${{ github.run_id }}",
                       {"github": {"run_id": 7}}) == "-7"


def _opt46_combined_recipe() -> dict:
    yaml = pytest.importorskip("yaml")
    for block in _yaml_blocks(_catalog_section("OPT46")):
        conc = (yaml.safe_load(block) or {}).get("concurrency")
        if (isinstance(conc, dict) and "github.run_id" in str(conc.get("group", ""))
                and "refs/tags/" in conc.get("cancel-in-progress", "")):
            return conc
    raise AssertionError("OPT46 has no widened recipe with the combined group key")


def test_every_opt46_recipe_keeps_three_quick_default_branch_and_tag_runs():
    yaml = pytest.importorskip("yaml")
    recipes = [concurrency for block in _yaml_blocks(_catalog_section("OPT46"))
               if (concurrency := (yaml.safe_load(block) or {}).get("concurrency"))]
    assert len(recipes) >= 2
    for recipe in recipes:
        group = recipe["group"]
        cancel = recipe["cancel-in-progress"].strip()[3:-2]
        for default in ("main", "develop"):
            for ref in (f"refs/heads/{default}", "refs/tags/v1.2.3"):
                events = [_ghx_ctx("push", ref=ref, default_branch=default, run_id=n)
                          for n in (101, 102, 103)]
                groups = {_ghx_render(group, ctx) for ctx in events}
                assert len(groups) == 3, (ref, groups)
                assert not any(_ghx_eval(cancel, ctx) for ctx in events)


def test_opt46_release_branch_note_also_keeps_every_pending_release_run():
    """The widened block's release-branch note keeps release pushes from being
    CANCELLED. A cancel term alone still leaves them in one shared group, where
    a newer pending run replaces an older one, so the note must also route the
    branch to `github.run_id`, and the term it prints must do exactly that."""
    body = " ".join(_catalog_section("OPT46").split())
    term = "|| startsWith(github.ref, 'refs/heads/release/')"
    assert f"`{term}`" in body, "release-branch note must extend the run_id selector"
    group = _opt46_combined_recipe()["group"]
    anchor = "startsWith(github.ref, 'refs/tags/')"
    assert group.count(anchor) == 1
    extended = group.replace(anchor, f"{anchor} {term}")
    runs = {_ghx_render(extended, _ghx_ctx("push", ref="refs/heads/release/1.x",
                                           run_id=n)) for n in (1, 2, 3)}
    assert len(runs) == 3, runs
    feature = {_ghx_render(extended, _ghx_ctx("push", ref="refs/heads/feature/x",
                                              run_id=n)) for n in (1, 2)}
    assert len(feature) == 1, feature


def test_opt46_combined_group_validates_every_default_branch_and_tag_run():
    """#446: one key must give every default-branch push and every tag its own
    group (no pending-run replacement) while feature branches and PRs share a
    short-branch group, and the cancel predicate must still cancel only those."""
    recipe = _opt46_combined_recipe()
    group, cancel = recipe["group"], recipe["cancel-in-progress"]

    def g(*a, **k):
        return _ghx_render(group, _ghx_ctx(*a, **k))

    def c(*a, **k):
        return _ghx_eval(cancel.strip()[3:-2], _ghx_ctx(*a, **k))

    # Three quick merges to the default branch: three distinct groups, so the
    # third cannot replace the second's pending run. Same on a `master` repo.
    for default in ("main", "master"):
        merges = {g("push", ref=f"refs/heads/{default}", run_id=n,
                    default_branch=default) for n in (101, 102, 103)}
        assert len(merges) == 3, merges
        assert not c("push", ref=f"refs/heads/{default}", run_id=1,
                     default_branch=default)
    # Tags: per run, never cancelled.
    # (Same tag ref, three runs: a re-pushed tag or manual reruns still get
    # their own groups, not a shared `CI-v1.1`.)
    tags = {g("push", ref="refs/tags/v1.1", run_id=n) for n in (1, 2, 3)}
    assert len(tags) == 3
    assert not c("push", ref="refs/tags/v1.1", run_id=1)

    # Feature branch: successive pushes share one group and cancel.
    push_a = g("push", ref="refs/heads/feature/x", run_id=201)
    push_b = g("push", ref="refs/heads/feature/x", run_id=202)
    assert push_a == push_b == "CI-upstream/project/feature/x"
    assert c("push", ref="refs/heads/feature/x", run_id=202) is True
    # OPT47: the branch's pull_request run lands in the SAME group as its push.
    # (An in-repository PR's payload names the base repository as its head
    # repository, so the repo-qualified key still matches the push.)
    pr = g("pull_request", ref="refs/pull/7/merge", head_ref="feature/x", run_id=203,
           head_repository="upstream/project")
    assert pr == push_a
    assert c("pull_request", ref="refs/pull/7/merge", head_ref="feature/x",
             run_id=203) is True
    # A fork PR from its own `main` never shares the upstream default-branch
    # push group (that run is keyed by run_id) and never cancels.
    fork = g("pull_request", ref="refs/pull/9/merge", head_ref="main", run_id=301)
    assert fork not in merges
    assert c("pull_request", ref="refs/pull/9/merge", head_ref="main",
             run_id=301) is False
    # Merge queue entries are never cancelled.
    assert c("merge_group", ref="refs/heads/gh-readonly-queue/main/pr-9-abc",
             run_id=401) is False


def test_opt45_groups_give_every_default_branch_and_tag_run_its_own_group():
    """OPT45's detector fires on push-triggered workflows, so its recipe must not
    put every default-branch push in one group: GitHub keeps one pending run per
    group and a newer run replaces it even with cancel-in-progress false, so the
    middle of three quick merges would never run."""
    yaml = pytest.importorskip("yaml")
    groups = []
    for block in _yaml_blocks(_catalog_section("OPT45")):
        concurrency = (yaml.safe_load(block) or {}).get("concurrency")
        if isinstance(concurrency, dict) and concurrency.get("group"):
            groups.append(str(concurrency["group"]))

    assert groups
    for group in groups:
        for default in ("main", "master"):
            merges = {_ghx_render(group, _ghx_ctx(
                "push", ref=f"refs/heads/{default}", run_id=n,
                default_branch=default)) for n in (101, 102, 103)}
            assert len(merges) == 3, (group, merges)
        tags = {_ghx_render(group, _ghx_ctx("push", ref="refs/tags/v1.1", run_id=n))
                for n in (1, 2, 3)}
        assert len(tags) == 3, (group, tags)
    # The prose must state the one-pending-run rule the key exists for.
    assert "replaces the older pending run" in _catalog_section("OPT45")


def test_opt45_opt46_pending_run_rule_names_the_default_queue_setting():
    """#493: one pending run per group is GitHub's DEFAULT (`concurrency.queue:
    single`); `queue: max` lets up to 100 runs wait. An unqualified "GitHub keeps
    at most one pending run" is false on a workflow that sets `queue: max`."""
    rule = ("By default (`queue: single`), GitHub keeps at most one running and "
            "one pending run in a concurrency group.")
    for pat in ("OPT45", "OPT46"):
        assert rule in " ".join(_catalog_section(pat).split()), pat


def test_opt45_push_only_routing_lands_on_opt46_widened_block():
    """The quoted widened block must preserve OPT45's per-run protection."""
    yaml = pytest.importorskip("yaml")

    def recipes(pat):
        out = []
        for block in _yaml_blocks(_catalog_section(pat)):
            conc = (yaml.safe_load(block) or {}).get("concurrency")
            if isinstance(conc, dict) and conc.get("group"):
                out.append(conc)
        return out

    combined = _opt46_combined_recipe()
    assert {str(c["group"]) for c in recipes("OPT45")} == {combined["group"]}
    widened = [c for c in recipes("OPT46")
               if "refs/tags/" in str(c["cancel-in-progress"])]
    assert widened
    for conc in widened:
        assert conc == combined
    body = _catalog_section("OPT45")
    routing = body[body.index("**Routing"):].split("\n\n", 1)[0]
    assert "copy OPT46's **widened** block" in routing and "github.run_id" in routing, routing


def test_opt45_opt46_groups_separate_same_named_fork_pull_requests():
    """#458: a bare ``head_ref`` is not a fork-safe concurrency identity."""
    yaml = pytest.importorskip("yaml")
    groups = []
    for pattern in ("OPT45", "OPT46"):
        for block in _yaml_blocks(_catalog_section(pattern)):
            concurrency = (yaml.safe_load(block) or {}).get("concurrency")
            if isinstance(concurrency, dict) and concurrency.get("group"):
                groups.append((pattern, str(concurrency["group"])))

    assert groups
    for pattern, group in groups:
        fork_a = _ghx_ctx(
            "pull_request", ref="refs/pull/7/merge", head_ref="patch-1",
            run_id=101, head_repository="alice/project")
        fork_a_again = _ghx_ctx(
            "pull_request", ref="refs/pull/7/merge", head_ref="patch-1",
            run_id=102, head_repository="alice/project")
        fork_b = _ghx_ctx(
            "pull_request", ref="refs/pull/8/merge", head_ref="patch-1",
            run_id=103, head_repository="bob/project")
        assert _ghx_render(group, fork_a) == _ghx_render(group, fork_a_again), pattern
        assert _ghx_render(group, fork_a) != _ghx_render(group, fork_b), pattern

        # OPT47 dedup survives: an in-repository branch's push and its PR
        # (whose head repository is the base repository) share one group.
        push = _ghx_ctx("push", ref="refs/heads/patch-1", run_id=104)
        in_repo_pr = _ghx_ctx(
            "pull_request", ref="refs/pull/9/merge", head_ref="patch-1",
            run_id=105, head_repository="upstream/project")
        assert _ghx_render(group, push) == _ghx_render(group, in_repo_pr), pattern
        # ...while a fork PR whose branch shares that name stays out of the
        # upstream branch's group, so it cannot cancel the upstream push.
        assert _ghx_render(group, fork_a) != _ghx_render(group, push), pattern
        # Same for a fork PR opened from the fork's own default branch.
        fork_main = _ghx_ctx(
            "pull_request", ref="refs/pull/10/merge", head_ref="main",
            run_id=106, head_repository="alice/project")
        upstream_main = _ghx_ctx("push", ref="refs/heads/main", run_id=107)
        assert (_ghx_render(group, fork_main)
                != _ghx_render(group, upstream_main)), pattern


def test_opt46_event_name_in_the_group_splits_opt47_push_pr_dedup():
    """The warning the catalog gives is true: put `github.event_name` into the
    combined key and a branch's push and pull_request runs stop sharing a group."""
    group = _opt46_combined_recipe()["group"]
    with_event = group.replace("${{ github.workflow }}-",
                               "${{ github.workflow }}-${{ github.event_name }}-", 1)
    assert with_event != group
    push = _ghx_ctx("push", ref="refs/heads/feature/x", run_id=1)
    pr = _ghx_ctx("pull_request", ref="refs/pull/7/merge", head_ref="feature/x",
                  run_id=2)
    assert _ghx_render(group, push) == _ghx_render(group, pr)
    assert _ghx_render(with_event, push) != _ghx_render(with_event, pr)
    body = _catalog_section("OPT46")
    assert "adding `github.event_name` to a `push` + `pull_request` workflow" in body


def _cancel_predicates() -> dict[str, str]:
    """{label: expression} for every `concurrency:` recipe in OPT45/OPT46."""
    yaml = pytest.importorskip("yaml")
    out = {}
    for pat in ("OPT45", "OPT46"):
        for i, block in enumerate(_yaml_blocks(_catalog_section(pat))):
            conc = (yaml.safe_load(block) or {}).get("concurrency")
            if isinstance(conc, dict) and "cancel-in-progress" in conc:
                out[f"{pat}#{i}"] = str(conc["cancel-in-progress"])
    return out


def test_catalog_cancel_predicate_never_cancels_a_default_branch_run():
    """THE fork-PR hazard the unified group key opens up.

    The group key deliberately unifies a branch's `push` and `pull_request` runs
    (`head_ref || ref_name`, both BARE branch names) — that unification is what
    buys the OPT47 push+PR dedup. It also means a fork contributor who commits on
    **their fork's `main`** and opens a PR lands in group `<wf>-main`, the SAME
    group as the upstream repo's own `push: [main]` run. GitHub decides
    cancellation from the INCOMING run's `cancel-in-progress` and kills every
    in-progress run in the group regardless of THEIR settings — so an unguarded
    `github.event_name == 'pull_request'` predicate would cancel the in-flight
    push-to-`main` run. Same for a gitflow `main → develop` back-merge PR.

    Every catalog predicate is executed here against the hostile contexts. Drop
    the `github.head_ref != github.event.repository.default_branch` term from
    either recipe and this test fails."""
    preds = _cancel_predicates()
    assert len(preds) >= 3, preds
    must_not_cancel = {
        # The F1 hazard: a PR whose HEAD branch is the default branch.
        "fork PR opened from the fork's own `main`":
            _ctx("pull_request", ref="refs/pull/7/merge", head_ref="main"),
        "gitflow back-merge PR (`main` → `develop`)":
            _ctx("pull_request", ref="refs/pull/9/merge", head_ref="main"),
        "push to the default branch":
            _ctx("push", ref="refs/heads/main", ref_name="main"),
        # F2: same, on a repo whose default branch is NOT `main` — a hardcoded
        # 'refs/heads/main' term would let this through.
        "push to a `master` default branch":
            _ctx("push", ref="refs/heads/master", ref_name="master",
                 default_branch="master"),
        "push to a `develop` default branch":
            _ctx("push", ref="refs/heads/develop", ref_name="develop",
                 default_branch="develop"),
        "release tag build":
            _ctx("push", ref="refs/tags/v1.2.3", ref_name="v1.2.3"),
        "merge-queue run (cancelling it ejects the PR from the queue)":
            _ctx("merge_group", ref="refs/heads/gh-readonly-queue/main/pr-9-abc",
                 ref_name="gh-readonly-queue/main/pr-9-abc"),
    }
    for label, expr in preds.items():
        for what, ctx in must_not_cancel.items():
            assert _gha_eval(expr, ctx) is False, (
                f"{label} cancels an in-flight run for: {what}. Predicate: {expr}")


def test_catalog_cancel_predicate_still_cancels_what_it_is_supposed_to():
    """The other half of the guard: scoping the predicate must not zero out the
    saving. The DEFAULT (PR-scoped) form still cancels an ordinary superseded PR
    run; the WIDENED form still cancels superseded feature-branch pushes (the
    Flavor A case it exists for)."""
    preds = _cancel_predicates()
    pr_run = _ctx("pull_request", ref="refs/pull/3/merge", head_ref="feature/x")
    branch_push = _ctx("push", ref="refs/heads/feature/x", ref_name="feature/x")
    default_form = [e for e in preds.values() if "== 'pull_request'" in e]
    widened_form = [e for e in preds.values() if "refs/tags/" in e]
    assert default_form and widened_form, preds
    for expr in default_form:
        assert _gha_eval(expr, pr_run) is True, expr
    for expr in widened_form:
        assert _gha_eval(expr, branch_push) is True, expr
        assert _gha_eval(expr, pr_run) is True, expr


def test_opt46_widened_recipe_is_substitution_free():
    """F2: the widened predicate must not hardcode `refs/heads/main`. A repo whose
    default branch is `master`/`develop` copy-pastes the recipe verbatim (we hand
    it to an agent and tell it to 'apply the catalog's fix recipe'), and a
    hardcoded term would leave `cancel-in-progress: true` in all but name on that
    repo's OWN default branch — the original bug, restored. Derive the branch from
    `github.event.repository.default_branch` instead.

    Also: `github.ref_protected` must not be offered as a recipe. It is wrong in
    BOTH directions — an unprotected default branch reads `false` (→ cancelled),
    and repo rulesets targeting `~ALL` branches read `true` on feature branches
    (→ the predicate never fires and the saving is zero)."""
    for expr in _cancel_predicates().values():
        assert "'refs/heads/main'" not in expr, (
            f"hardcoded default branch in a catalog recipe: {expr}")
        assert "ref_protected" not in expr, (
            f"`github.ref_protected` is not a safe recipe (see docstring): {expr}")
    widened = [e for e in _cancel_predicates().values() if "refs/tags/" in e]
    assert widened, "OPT46's widened recipe disappeared"
    for expr in widened:
        assert "format('refs/heads/{0}', github.event.repository.default_branch)" in expr, expr
    body = _catalog_section("OPT46")
    assert "ruleset" in body.lower(), (
        "the catalog must flag the ref_protected inverse footgun (rulesets → "
        "ref_protected true on feature branches → zero saving)")


def test_opt43_queue_time_fix_cross_links_the_scoped_cancel_recipe():
    """F3: OPT43 (Excessive Queue Time) offers `cancel-in-progress` as one remedy for
    an over-restrictive concurrency group. It is `detector: manual`, so it rarely
    reaches a prompt — but it was the last place in the catalog from which an agent
    could infer the bare form. Its Fix must forbid the bare form and point at
    OPT45/OPT46's scoped recipes."""
    body = _catalog_section("OPT43")
    fix = body[body.index("**Fix**"):]
    assert "cancel-in-progress" in fix, "OPT43's fix no longer mentions cancellation"
    assert "OPT45" in fix and "OPT46" in fix, (
        "OPT43's fix must cross-link OPT45/OPT46's scoped recipes")
    assert "Never a bare `cancel-in-progress: true`" in fix, (
        "OPT43's fix must name the bare form as forbidden")


def test_opt45_opt46_name_the_group_key_vs_cancel_predicate_tension():
    """The two halves of the recipe pull against each other, and a future editor
    who only sees one half will break the other: unifying `push` + `pull_request`
    into ONE group is what buys the OPT47 dedup, and it is the SAME unification
    that lets a PR whose head branch is the default branch reach a default-branch
    run. Both sections must state the tension in prose — the executable guard
    above cannot tell an editor WHY the guard is there."""
    for pat in ("OPT45", "OPT46"):
        body = _catalog_section(pat)
        assert "OPT47" in body, (
            f"{pat} must say the unified group key is what buys the OPT47 dedup")
        assert "fork" in body.lower(), (
            f"{pat} must name the fork-PR-from-`main` hazard the unification opens")
        assert "github.head_ref != github.event.repository.default_branch" in body, (
            f"{pat} must name the term that closes it")




def test_coverage_honest_with_zero_parseable_workflows(tmp_path: Path):
    """No workflows at all must NOT report full coverage — the uncovered set
    (incl. the OPT13/OPT15 judgment pair) is a property of the catalog, not of
    what parsed. OPT13's narrow measured exception does not make its broad
    semantic scanner coverage complete."""
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    data = _scan(tmp_path)
    without = set(data["catalog_patterns_without_detector"])
    assert "OPT13" in without and "OPT15" in without
    assert without, "uncovered set must not be falsely empty on an empty repo"


def test_turbo_task_not_invoked_in_ci_is_not_flagged(tmp_path: Path):
    """A turbo task whose config nothing in CI runs through turbo (here `lint`,
    while CI only runs `turbo run build`) must NOT be flagged — its turbo.json
    config can't cost CI time (better-auth OPT58-on-lint false positive)."""
    _write_workflow(tmp_path, "ci.yml",
                    "name: x\non: push\njobs:\n  run:\n    runs-on: ubuntu-latest\n"
                    "    steps:\n      - run: turbo run build\n")
    _write_turbo(tmp_path, """{
  "tasks": {
    "build": { "cache": true, "outputs": ["dist/**"], "inputs": ["src/**"] },
    "lint": { "cache": true }
  }
}""")
    fired = _patterns(_scan(tmp_path))
    assert "OPT58" not in fired   # lint isn't run via turbo in CI → not flagged
    assert "OPT52" not in fired   # build is well-configured


# =============================================================================
# Declarative (regex `match:`) detectors — OPT20/26/41/55. These four are
# catalog-param-driven (no bespoke handler), so they exercise the shared
# _declarative_hits regex path. One positive + one negative each, so a broken
# catalog regex or a regression in the declarative dispatch is caught here.
# =============================================================================

def test_opt20_image_latest_tag(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    services:
      db:
        image: postgres:latest
    steps:
      - run: pytest
"""
    assert "OPT20" in _scan_one(tmp_path, pos)


def test_opt20_negative_pinned_image(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    services:
      db:
        image: postgres:16
    steps:
      - run: pytest
"""
    assert "OPT20" not in _scan_one(tmp_path, neg)


def test_opt26_outdated_action_major(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v3
      - run: pytest
"""
    assert "OPT26" in _scan_one(tmp_path, pos)


def test_opt26_negative_current_action_major(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pytest
"""
    assert "OPT26" not in _scan_one(tmp_path, neg)


def test_opt41_turbo_force_true(tmp_path: Path):
    pos = """name: CI
on: push
env:
  TURBO_FORCE: true
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: turbo run build
"""
    assert "OPT41" in _scan_one(tmp_path, pos)


def test_opt41_negative_no_turbo_force(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: turbo run build
"""
    assert "OPT41" not in _scan_one(tmp_path, neg)


def test_opt55_vitest_watch_in_ci(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: vitest --watch
"""
    assert "OPT55" in _scan_one(tmp_path, pos)


def test_opt55_negative_vitest_run(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: vitest run
"""
    assert "OPT55" not in _scan_one(tmp_path, neg)


def test_opt28_skips_dispatch_only_workflow(tmp_path: Path):
    """A workflow_dispatch-only helper (mastra vitest-all) isn't dev-facing CI —
    it runs ~0×/mo, so its fetch-depth:0 is not a ranked OPT28 finding (M8)."""
    wf = """name: vitest-all
on:
  workflow_dispatch:
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0
      - run: vitest run
"""
    assert "OPT28" not in _scan_one(tmp_path, wf, name="vitest-all.yml")


def test_opt28_still_fires_on_workflow_call_child(tmp_path: Path):
    """A workflow_call child runs on every PR via its caller — OPT28 still applies."""
    wf = """name: e2e
on:
  workflow_call:
jobs:
  e2e:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
        with:
          fetch-depth: 0
      - run: pnpm e2e
"""
    assert "OPT28" in _scan_one(tmp_path, wf, name="e2e-tests.yml")


def test_opt33_evidence_is_paths_aware(tmp_path: Path):
    """A `paths:`-filtered workflow does NOT run on every PR — OPT33's evidence
    must say so, not claim "every PR" (M7: e2e-docs is `paths: ['docs/**']`)."""
    wf = """name: e2e-docs
on:
  pull_request:
    paths: ['docs/**']
jobs:
  e2e-docs:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm test:docs
"""
    _write_workflow(tmp_path, "e2e-docs.yml", wf)
    f = [x for x in _scan(tmp_path)["findings"] if x["pattern"] == "OPT33"]
    assert f and "filtered `paths:`" in f[0]["evidence"]
    assert "runs on every PR including drafts" not in f[0]["evidence"]


def test_workflow_call_graph_maps_caller_to_reusable_children(tmp_path: Path):
    """The scan emits a workflow_call graph: a job-level
    `uses: ./.github/workflows/X.yml` records caller→child, so downstream sizing
    can attribute a reusable child's frequency to its caller (mastra: prebuild →
    e2e-tests/test-suite/…). A step-level `uses:` (a composite action) is NOT a
    reusable-workflow call and must not appear."""
    caller = """name: prebuild
on:
  pull_request:
jobs:
  changes:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/setup    # composite action — NOT a wf call
  e2e:
    needs: changes
    uses: ./.github/workflows/e2e-tests.yml
  unit:
    uses: ./.github/workflows/test-suite.yml@main
"""
    child = """name: e2e-tests
on:
  workflow_call:
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm e2e
"""
    _write_workflow(tmp_path, "prebuild.yml", caller)
    _write_workflow(tmp_path, "e2e-tests.yml", child)
    _write_workflow(tmp_path, "test-suite.yml", child)
    graph = _scan(tmp_path).get("workflow_call_graph", {})
    assert graph.get(".github/workflows/prebuild.yml") == [
        ".github/workflows/e2e-tests.yml",
        ".github/workflows/test-suite.yml",
    ]
    # A reusable child doesn't call anything → not a caller key.
    assert ".github/workflows/e2e-tests.yml" not in graph


def test_workflow_job_graph_normalizes_needs_name_and_reusable(tmp_path: Path):
    """`_build_workflow_job_graph` feeds collect_runs' required-reachability filter, so a
    wrong graph silently mis-scopes the critical-path pole. Pin every normalization branch
    end-to-end (through real scan + YAML parse): `needs:` as a bare string vs a list vs
    missing/null, a missing `name:` falling back to the job id, and `reusable` detection
    from a job-level `uses:`. An empty-jobs workflow contributes no graph entry."""
    wf = """name: CI
on:
  pull_request:
jobs:
  changes:
    runs-on: ubuntu-latest
    steps:
      - run: echo detect
  build:
    name: Build
    needs: changes                       # bare string -> ["changes"]
    timeout-minutes: 30
    runs-on: ubuntu-latest
    steps:
      - run: echo build
  test:
    name: UNIT Test (Shard ${{ matrix.shard }})
    needs: [changes, build]              # list -> kept as-is
    strategy:
      matrix:
        shard: [1, 2]                    # strategy.matrix -> matrix: True
    runs-on: ubuntu-latest
    steps:
      - run: echo test
  lint:                                  # no name: -> falls back to job id "lint"
    runs-on: ubuntu-latest
    steps:
      - run: echo lint
  suite:
    name: Suite
    needs: build
    uses: ./.github/workflows/suite.yml  # job-level uses -> reusable: True
"""
    child = """name: suite
on:
  workflow_call:
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - run: echo suite
"""
    empty = """name: empty
on:
  pull_request:
jobs: {}
"""
    _write_workflow(tmp_path, "ci.yml", wf)
    _write_workflow(tmp_path, "suite.yml", child)
    _write_workflow(tmp_path, "empty.yml", empty)
    graph = _scan(tmp_path).get("workflow_job_graph", {})
    ci = graph.get(".github/workflows/ci.yml")
    assert ci is not None
    assert ci["changes"] == {"name": "changes", "needs": [], "reusable": False, "matrix": False, "timeout_minutes": False, "continue_on_error": False}  # missing needs -> []; no name -> job id; no strategy.matrix
    assert ci["build"] == {"name": "Build", "needs": ["changes"], "reusable": False, "matrix": False, "timeout_minutes": True, "continue_on_error": False}  # bare string normalized
    assert ci["test"]["needs"] == ["changes", "build"]                                    # list preserved
    assert ci["test"]["name"] == "UNIT Test (Shard ${{ matrix.shard }})"                  # matrix placeholder kept intact
    assert ci["test"]["matrix"] is True                                                   # strategy.matrix -> matrix flag
    assert ci["test"]["timeout_minutes"] is False                                         # no timeout-minutes -> false
    assert ci["lint"]["name"] == "lint"                                                   # name falls back to job id
    assert ci["lint"]["matrix"] is False                                                  # no strategy block -> not matrix
    assert ci["lint"]["timeout_minutes"] is False                                         # no timeout-minutes -> false
    assert ci["suite"]["reusable"] is True and ci["suite"]["needs"] == ["build"]          # job-level uses -> reusable
    assert ci["suite"]["uses"] == "./.github/workflows/suite.yml"
    assert ".github/workflows/empty.yml" not in graph                                     # empty-jobs file omitted


# --- Activation-fidelity class (OPT33/39/40 "runs on every PR" claims) ------------------------------
def _import_scan_module():
    import importlib.util
    name = "ci_speedup_scan_activation"
    spec = importlib.util.spec_from_file_location(name, _SCAN_SCRIPT)
    scan = importlib.util.module_from_spec(spec)
    sys.modules[name] = scan  # register first: scan.py's @dataclass resolves __module__ here
    spec.loader.exec_module(scan)
    return scan


def test_opt33_not_fired_on_types_labeled_gated_job(tmp_path: Path):
    # CLASS bug (razorpay/blade `interaction-tests`): a matrix job that runs ONLY when a label is added
    # (trigger `pull_request: types: [labeled]`), NOT on a normal PR open/update. OPT33 claiming it
    # "runs on every PR including drafts" is a factual error — the activation-fidelity class.
    types_gated = """name: Interaction Tests
on:
  pull_request:
    types: [labeled]
jobs:
  interaction-tests:
    runs-on: ubuntu-latest
    if: github.event.label.name == 'Run Interaction Tests'
    strategy:
      matrix:
        shard: [1, 2, 3]
    steps:
      - run: pnpm test:interaction
"""
    assert "OPT33" not in _scan_one(tmp_path, types_gated)


def test_opt33_not_fired_on_if_label_gate_even_with_lifecycle_types(tmp_path: Path):
    # The job's own `if:` activity gate suppresses even when the trigger admits lifecycle types.
    if_gated = """name: CI
on:
  pull_request:
    types: [opened, synchronize, labeled]
jobs:
  test:
    runs-on: ubuntu-latest
    if: github.event.action == 'labeled'
    strategy:
      matrix:
        go: ['1.21', '1.22']
    steps:
      - run: go test ./...
"""
    assert "OPT33" not in _scan_one(tmp_path, if_gated)


def test_opt33_still_fires_on_normal_pr_matrix(tmp_path: Path):
    # Positive control: a normal PR matrix (default lifecycle types, no activity `if:`) STILL fires —
    # the class fix must not over-suppress.
    normal = """name: CI
on:
  pull_request:
    types: [opened, synchronize, reopened]
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        go: ['1.21', '1.22']
    steps:
      - run: go test ./...
"""
    assert "OPT33" in _scan_one(tmp_path, normal)


def test_pr_activation_fidelity_shared_predicate():
    # The shared predicate every "every PR" detector (OPT33/39/40) gates on — the CLASS guard. Pins the
    # workflow-level `types:` logic AND the per-job `if:` activity gate in one place.
    scan = _import_scan_module()
    every, job = scan._pr_trigger_runs_every_pr, scan._job_runs_on_every_pr
    # Workflow-level: absent/lifecycle types → every PR; an activity-only `types:` → NOT every PR.
    assert every("pull_request") is True
    assert every(["pull_request", "push"]) is True
    assert every({"pull_request": None}) is True                                  # bare `pull_request:`
    assert every({"pull_request": {"types": ["opened", "synchronize"]}}) is True
    assert every({"pull_request": {"types": ["labeled", "synchronize"]}}) is True  # has a lifecycle type
    assert every({"pull_request": {"types": ["labeled"]}}) is False
    assert every({"pull_request": {"types": "labeled"}}) is False                 # scalar form
    assert every({"push": {}}) is False                                          # no pull_request at all
    # GitHub's default lifecycle is EXACTLY {opened, synchronize, reopened} — `ready_for_review` / `edited`
    # do NOT fire on a normal commit-push, so a workflow gated to only those does NOT run on every PR.
    assert every({"pull_request": {"types": ["ready_for_review"]}}) is False
    assert every({"pull_request": {"types": ["edited"]}}) is False
    # Per-job: the job's own `if:` activity gate suppresses on top of the trigger; a DRAFT gate does not.
    on = {"pull_request": {"types": ["opened", "synchronize"]}}
    assert job(on, {}) is True
    assert job(on, {"if": "github.event.label.name == 'Run X'"}) is False
    assert job(on, {"if": "github.event.action == 'labeled'"}) is False
    assert job(on, {"if": "github.event.pull_request.draft == false"}) is True   # draft gate is NOT an activity gate
    assert job({"pull_request": {"types": ["labeled"]}}, {}) is False            # trigger gate alone suppresses
    # ANY non-lifecycle `github.event.action ==` gate suppresses (not just `labeled`): assigned,
    # review_requested, ready_for_review — while a LIFECYCLE action (synchronize) does NOT.
    assert job(on, {"if": "github.event.action == 'assigned'"}) is False
    assert job(on, {"if": "github.event.action == 'review_requested'"}) is False
    assert job(on, {"if": "github.event.action == 'ready_for_review'"}) is False
    assert job(on, {"if": "github.event.action == 'synchronize'"}) is True       # a lifecycle action ≠ activity gate
    # The common label opt-in idiom `contains(github.event.pull_request.labels.*.name, 'ci')` gates the
    # job to labeled PRs → not every PR.
    assert job(on, {"if": "contains(github.event.pull_request.labels.*.name, 'ci')"}) is False
    # Reversed operand order is also caught.
    assert job(on, {"if": "'labeled' == github.event.action"}) is False
    # `!=` is intentionally NOT an activity gate — `action != 'closed'` still runs on normal PRs.
    assert job(on, {"if": "github.event.action != 'closed'"}) is True


def test_opt39_suppressed_on_types_labeled_trigger(tmp_path: Path):
    # CLASS-fix routing guard: OPT39 (ungated `language` matrix) is routed through the shared
    # activation-fidelity predicate, so a `pull_request: types: [labeled]` workflow — whose legs do NOT
    # run on every PR — must NOT fire OPT39. (Without the routing, mutation testing showed the old gate
    # let it through; this pins the wire.)
    types_gated = """name: CodeQL
on:
  pull_request:
    types: [labeled]
jobs:
  scan:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        language: [python, javascript]
    steps:
      - uses: github/codeql-action/analyze@v3
"""
    assert "OPT39" not in _scan_one(tmp_path, types_gated)


def test_opt40_suppressed_on_types_labeled_trigger(tmp_path: Path):
    # CLASS-fix routing guard for OPT40 (monorepo single-app job): a `types: [labeled]` trigger does not
    # run on every PR, so the "targets every PR" claim is false and OPT40 must NOT fire.
    (tmp_path / "apps").mkdir()
    (tmp_path / "turbo.json").write_text("{}", encoding="utf-8")
    types_gated = """name: CI
on:
  pull_request:
    types: [labeled]
jobs:
  web-quality:
    runs-on: ubuntu-latest
    steps:
      - run: cd apps/web && pnpm playwright test
"""
    assert "OPT40" not in _scan_one(tmp_path, types_gated)


# =============================================================================
# Catalog removal discipline — a cut/removed pattern keeps a retired-id stub;
# the shipped "N-pattern" doc claims stay reconciled with the real count.
# =============================================================================

_CATALOG_PATH = _SKILL_DIR / "references" / "patterns"


def test_opt66_stays_retired_not_silently_deleted():
    """OPT66 (SKU-arbitrage ceiling) was a dollar-only pattern removed by the
    2026-07-20 pricing excision. The catalog's retired-id rule forbids silently
    dropping (or reusing) an id — a removed pattern must keep a stub, like the
    OPT49/50/51 CUTs — so historical reports/evals/fix-strategy strings never
    collide. This guards against OPT66 vanishing (which also silently staled
    every '76-pattern' doc claim, see the count test below)."""
    import sys as _sys
    _sys.path.insert(0, str(_SKILL_DIR / "scripts"))
    import scan  # noqa: E402

    files = list(_CATALOG_PATH.glob("opt66-*.md"))
    assert len(files) == 1, (
        "OPT66 must keep a retired-id stub file in the catalog, not be silently deleted")
    text = files[0].read_text(encoding="utf-8")
    front = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert front and re.search(r"^status: removed$", front.group(1), re.M), (
        "the OPT66 stub must carry `status: removed` in its frontmatter")
    assert "REMOVED" in text, (
        "the OPT66 stub body must carry a REMOVED marker naming the pricing excision")
    ents = {e.pattern: e for e in scan.load_catalog(_CATALOG_PATH)}
    assert "OPT66" in ents, "OPT66 must parse as a catalog entry (keeps the id in the count)"
    assert ents["OPT66"].detector == "manual", (
        "the removed OPT66 must not re-declare a live detector — its detector was "
        "deleted with billing.py")


def test_catalog_pattern_count_matches_doc_claims():
    """Every '<N>-pattern' / 'all <N> patterns' claim in the shipped docs must use
    the REAL current catalog count (76 with OPT77 and OPT78). OPT66's removal-as-a-retired-stub
    keeps OPT66 in that count; a silent delete drops it by one and staled five claims at once
    (SKILL.md, ARCHITECTURE.md, evals.json). This is the guard that was missing."""
    import sys as _sys
    _sys.path.insert(0, str(_SKILL_DIR / "scripts"))
    import scan  # noqa: E402

    count = len(scan.load_catalog(_CATALOG_PATH))
    for rel in ("SKILL.md", "ARCHITECTURE.md", "evals/evals.json"):
        text = (_SKILL_DIR / rel).read_text(encoding="utf-8")
        for claimed in re.findall(r"(\d+)[- ]pattern", text):
            assert int(claimed) == count, (
                f"{rel} claims a {claimed}-pattern catalog but the real count is "
                f"{count} — reconcile the doc with references/patterns/")


def test_skill_and_architecture_point_to_the_catalog_without_a_total():
    # The agent finds patterns through the index and never reads the compiled
    # public copy; the maintainer doc links the generated file.
    links = {"SKILL.md": "](references/patterns/INDEX.md)",
             "ARCHITECTURE.md": "[generated catalog](references/optimization-patterns.md)"}
    for rel, link in links.items():
        text = (_SKILL_DIR / rel).read_text(encoding="utf-8")
        assert link in text, rel
        assert not re.search(r"\b\d+[- ]pattern\s+catalog", text), rel
    skill = (_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert "Never open `references/optimization-patterns.md`" in skill


# =============================================================================
# OPT76 — Submodule / Git LFS Checkout Payload
# =============================================================================

_GITMODULES = """[submodule "vendor/protos"]
\tpath = vendor/protos
\turl = https://github.com/example/protos.git
"""

_GITATTRIBUTES = "*.psd filter=lfs diff=lfs merge=lfs -text\n"


def _write_repo_file(root: Path, name: str, content: str) -> None:
    (root / name).write_text(content, encoding="utf-8")


def test_opt76_fires_on_submodule_checkout_no_step_reads_it(tmp_path: Path):
    """A PR-gating job that clones every submodule but never references the
    submodule path pays the clone on every run."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    pos = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - run: pnpm install && pnpm test
"""
    assert "OPT76" in _scan_one(tmp_path, pos)


def test_opt76_reads_a_group_level_if_that_names_the_payload(tmp_path: Path):
    """S16: a group's `if:` gates its children (as the walker assumes), so a
    group gated on `hashFiles('vendor/protos/**')` references the submodule;
    OPT76's "no step references it" would be false."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    neg = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - if: hashFiles('vendor/protos/**') != ''
        parallel:
          - run: make proto
          - run: make lint
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_suppressed_when_a_step_builds_from_the_submodule(tmp_path: Path):
    """The submodule payload is LOAD-BEARING when a step reads it — dropping
    `submodules:` would break the job, so OPT76 must NOT fire."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    neg = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: true
      - run: make -C vendor/protos generate && pnpm build
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_suppressed_when_resolved_dockerfile_copies_the_submodule(
        tmp_path: Path):
    """A Docker build reads checkout paths through COPY/ADD even when the
    workflow YAML never names them directly."""
    _write_repo_file(
        tmp_path, ".gitmodules",
        '[submodule "library"]\n\tpath = vendor/lib\n'
        '\turl = https://example.invalid/library.git\n')
    docker = tmp_path / "docker"
    docker.mkdir()
    (docker / "Dockerfile").write_text(
        "FROM alpine:3.21\nCOPY vendor/lib/ /opt/library/\n",
        encoding="utf-8",
    )
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: docker/build-push-action@v6
        with:
          context: .
          file: docker/Dockerfile
"""

    assert "OPT76" not in _scan_one(tmp_path, workflow)


def test_opt76_ignores_build_push_default_git_context(tmp_path: Path):
    """build-push-action's omitted context uses the Git context, so it does
    not consume submodules added to the preceding checkout's working tree."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    (tmp_path / "Dockerfile").write_text(
        "FROM alpine:3.21\nCOPY vendor/protos/ /opt/protos/\n",
        encoding="utf-8",
    )
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: docker/build-push-action@v6
"""

    assert "OPT76" in _scan_one(tmp_path, workflow)


def test_opt76_fails_closed_on_docker_build_inside_local_action(tmp_path: Path):
    """The scanner does not structurally resolve Docker inputs nested inside
    a local action, so it must not claim the checkout payload is unread."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    action = tmp_path / ".github" / "actions" / "image"
    action.mkdir(parents=True)
    (action / "action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n"
        "    - uses: docker/build-push-action@v6\n"
        "      with:\n        context: .\n",
        encoding="utf-8",
    )
    (tmp_path / "Dockerfile").write_text(
        "FROM alpine:3.21\nCOPY vendor/protos/ /opt/protos/\n",
        encoding="utf-8",
    )
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: ./.github/actions/image
"""

    assert "OPT76" not in _scan_one(tmp_path, workflow)


def test_opt76_docker_copy_requires_a_path_component_match(tmp_path: Path):
    _write_repo_file(
        tmp_path, ".gitmodules",
        '[submodule "library"]\n\tpath = vendor/protos\n'
        '\turl = https://example.invalid/library.git\n')
    (tmp_path / "Dockerfile").write_text(
        "FROM alpine:3.21\nCOPY vendor/protos-generated/ /opt/generated/\n",
        encoding="utf-8",
    )
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: docker/build-push-action@v6
        with:
          context: .
"""

    assert "OPT76" in _scan_one(tmp_path, workflow)


def test_opt76_docker_copy_path_coverage_is_case_insensitive(tmp_path: Path):
    _write_repo_file(
        tmp_path, ".gitmodules",
        '[submodule "library"]\n\tpath = vendor/lib\n'
        '\turl = https://example.invalid/library.git\n')
    (tmp_path / "Dockerfile").write_text(
        "FROM alpine:3.21\nCOPY Vendor/ /opt/vendor/\n",
        encoding="utf-8",
    )
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: docker/build-push-action@v6
        with:
          context: .
"""

    assert "OPT76" not in _scan_one(tmp_path, workflow)


def test_opt76_docker_directory_copy_detects_lfs_extension(tmp_path: Path):
    _write_repo_file(tmp_path, ".gitattributes", _GITATTRIBUTES)
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "splash.psd").write_bytes(b"lfs fixture")
    (tmp_path / "Dockerfile").write_text(
        "FROM alpine:3.21\nCOPY assets/ /opt/assets/\n",
        encoding="utf-8",
    )
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          lfs: true
      - uses: docker/build-push-action@v6
        with:
          context: .
"""

    assert "OPT76" not in _scan_one(tmp_path, workflow)


def test_opt76_resolves_add_from_a_non_root_context(tmp_path: Path):
    _write_repo_file(
        tmp_path, ".gitmodules",
        '[submodule "library"]\n\tpath = docker/vendor/lib\n'
        '\turl = https://example.invalid/library.git\n')
    docker = tmp_path / "docker"
    docker.mkdir()
    (docker / "Dockerfile").write_text(
        "FROM alpine:3.21\nADD vendor/lib/ /opt/library/\n",
        encoding="utf-8",
    )
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: docker/build-push-action@v6
        with:
          context: docker
"""

    assert "OPT76" not in _scan_one(tmp_path, workflow)


def test_opt76_fails_closed_when_dockerfile_is_missing(tmp_path: Path):
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: docker/build-push-action@v6
        with:
          context: .
          file: missing/Dockerfile
"""

    assert "OPT76" not in _scan_one(tmp_path, workflow)


def test_opt76_fails_closed_when_a_run_step_has_multiple_builds(tmp_path: Path):
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    (tmp_path / "Dockerfile.base").write_text(
        "FROM alpine:3.21\nCOPY src/ /opt/src/\n", encoding="utf-8")
    (tmp_path / "Dockerfile.app").write_text(
        "FROM alpine:3.21\nCOPY vendor/protos/ /opt/protos/\n",
        encoding="utf-8")
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - run: docker build -f Dockerfile.base . && docker build -f Dockerfile.app .
"""

    assert "OPT76" not in _scan_one(tmp_path, workflow)


def test_opt76_honors_workflow_default_working_directory(tmp_path: Path):
    _write_repo_file(
        tmp_path, ".gitmodules",
        '[submodule "protos"]\n\tpath = app/vendor/protos\n'
        '\turl = https://example.invalid/protos.git\n')
    (tmp_path / "Dockerfile").write_text(
        "FROM alpine:3.21\nCOPY src/ /opt/src/\n", encoding="utf-8")
    app = tmp_path / "app"
    app.mkdir()
    (app / "Dockerfile").write_text(
        "FROM alpine:3.21\nCOPY vendor/protos/ /opt/protos/\n",
        encoding="utf-8")
    workflow = """name: CI
on: pull_request
defaults:
  run:
    working-directory: app
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - run: docker build .
"""

    assert "OPT76" not in _scan_one(tmp_path, workflow)


def test_opt76_fails_closed_on_named_local_build_context(tmp_path: Path):
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    (tmp_path / "Dockerfile").write_text(
        "FROM alpine:3.21\n"
        "COPY --from=deps protos/ /opt/protos/\n",
        encoding="utf-8",
    )
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: docker/build-push-action@v6
        with:
          context: .
          build-contexts: deps=./vendor
"""

    assert "OPT76" not in _scan_one(tmp_path, workflow)


@pytest.mark.parametrize(("copy_source", "fires"), (
    ("src/", True),
    (".", False),
))
def test_opt76_dockerfile_copy_scope_controls_payload_use(
        tmp_path: Path, copy_source: str, fires: bool):
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    (tmp_path / "src").mkdir()
    (tmp_path / "Dockerfile").write_text(
        f"FROM alpine:3.21\nCOPY {copy_source} /workspace/\n",
        encoding="utf-8",
    )
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: docker/build-push-action@v6
        with:
          context: .
"""

    assert ("OPT76" in _scan_one(tmp_path, workflow)) is fires


def test_opt76_fails_closed_when_dockerfile_input_is_unresolved(tmp_path: Path):
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: docker/build-push-action@v6
        with:
          context: .
          file: ${{ matrix.df }}
"""

    assert "OPT76" not in _scan_one(tmp_path, workflow)


def test_opt76_resolves_raw_docker_build_context_and_json_copy(tmp_path: Path):
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    docker = tmp_path / "docker"
    docker.mkdir()
    (docker / "Dockerfile").write_text(
        'FROM alpine:3.21\n'
        'COPY --chown=1000:1000 ["vendor/protos/", "/opt/protos/"]\n',
        encoding="utf-8",
    )
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: true
      - run: docker build -f docker/Dockerfile .
"""

    assert "OPT76" not in _scan_one(tmp_path, workflow)


def test_opt76_copy_from_an_image_stage_does_not_read_the_checkout_payload(
        tmp_path: Path):
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    (tmp_path / "Dockerfile").write_text(
        "FROM scratch AS artifacts\n"
        "FROM alpine:3.21\n"
        "COPY --from=artifacts vendor/protos/ /opt/protos/\n",
        encoding="utf-8",
    )
    workflow = """name: CI
on: pull_request
jobs:
  image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: true
      - uses: docker/build-push-action@v6
"""

    assert "OPT76" in _scan_one(tmp_path, workflow)


def test_opt76_suppressed_when_no_gitmodules_declares_a_path(tmp_path: Path):
    """With no `.gitmodules` in the checkout we can't name a submodule the job
    fails to read — fail CLOSED rather than assert unread payload we never saw."""
    neg = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - run: pnpm test
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_fails_closed_on_unreadable_local_action(tmp_path: Path):
    """A local composite action whose file can't be read may itself read the
    submodule — suppress rather than recommend a payload removal that breaks it."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    neg = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: ./.github/actions/mystery
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_sees_submodule_use_inside_a_local_composite_action(tmp_path: Path):
    """The step that reads the submodule can live in a local composite action —
    resolve it, and suppress the finding just as if it were in the workflow."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    act = tmp_path / ".github" / "actions" / "gen"
    act.mkdir(parents=True, exist_ok=True)
    (act / "action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n    - run: make -C vendor/protos generate\n"
        "      shell: bash\n", encoding="utf-8")
    neg = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - uses: ./.github/actions/gen
      - run: pnpm test
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_fires_on_lfs_checkout_no_step_reads_a_tracked_path(tmp_path: Path):
    _write_repo_file(tmp_path, ".gitattributes", _GITATTRIBUTES)
    pos = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          lfs: true
      - run: pnpm test
"""
    assert "OPT76" in _scan_one(tmp_path, pos)


def test_opt76_fires_on_git_lfs_pull_in_a_run_block(tmp_path: Path):
    _write_repo_file(tmp_path, ".gitattributes", _GITATTRIBUTES)
    pos = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: git lfs pull
      - run: pnpm test
"""
    assert "OPT76" in _scan_one(tmp_path, pos)


def test_opt76_suppressed_when_a_step_reads_an_lfs_tracked_path(tmp_path: Path):
    _write_repo_file(tmp_path, ".gitattributes", _GITATTRIBUTES)
    neg = """name: CI
on: pull_request
jobs:
  render:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          lfs: true
      - run: node scripts/render.js assets/logo.psd
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_ignores_dispatch_only_helper_workflows(tmp_path: Path):
    """A `workflow_dispatch`-only helper isn't dev-facing CI (runs ~0x/mo), so
    its checkout payload is noise, not a ranked optimization (OPT28's scope)."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    neg = """name: helper
on: workflow_dispatch
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - run: pnpm test
"""
    assert "OPT76" not in _scan_one(tmp_path, neg, name="helper.yml")


def test_opt76_evidence_names_the_declared_payload_and_anchors_its_job(tmp_path: Path):
    """The finding must cite the submodule path it read from `.gitmodules` and
    anchor on the flagged job's OWN `submodules:` line, not a file-global match."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    wf = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - run: make -C vendor/protos generate
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - run: pnpm test
"""
    _write_workflow(tmp_path, "ci.yml", wf)
    hits = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT76"]
    # Only `test` is flagged; `build` genuinely reads the submodule.
    assert [f["affected_jobs"] for f in hits] == [["test"]]
    assert "vendor/protos" in hits[0]["evidence"]
    sub_lines = [i + 1 for i, ln in enumerate(wf.splitlines())
                 if ln.strip() == "submodules: recursive"]
    assert hits[0]["line"] == sub_lines[1]  # test's line, not build's


# --- OPT76 regressions: the evidence must match what was actually checked ----


def test_opt76_does_not_call_git_lfs_checkout_a_download(tmp_path: Path):
    """`git lfs checkout` populates the working tree from objects ALREADY local
    — it downloads nothing. Flagging it would assert a network payload the
    detector never established, and the catalog's own recipe greps only for
    `git lfs pull` / `git lfs fetch`."""
    _write_repo_file(tmp_path, ".gitattributes", _GITATTRIBUTES)
    neg = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: git lfs checkout
      - run: pnpm test
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_resolves_a_local_action_nested_inside_a_local_action(tmp_path: Path):
    """A composite action may invoke ANOTHER local action, and that inner one
    may be the step that reads the payload. Following only one level makes the
    job look clean and recommends a removal that breaks the build."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    outer = tmp_path / ".github" / "actions" / "build"
    outer.mkdir(parents=True, exist_ok=True)
    (outer / "action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n    - uses: ./.github/actions/inner\n",
        encoding="utf-8")
    inner = tmp_path / ".github" / "actions" / "inner"
    inner.mkdir(parents=True, exist_ok=True)
    (inner / "action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n"
        "    - run: make -C vendor/protos generate\n      shell: bash\n",
        encoding="utf-8")
    neg = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: true
      - uses: ./.github/actions/build
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_fails_closed_when_a_nested_local_action_is_unreadable(tmp_path: Path):
    """The fail-closed stance has to survive one level down too: an inner action
    we cannot read may be the payload's reader."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    outer = tmp_path / ".github" / "actions" / "build"
    outer.mkdir(parents=True, exist_ok=True)
    (outer / "action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n    - uses: ./.github/actions/mystery\n",
        encoding="utf-8")
    neg = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: true
      - uses: ./.github/actions/build
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_ignores_a_checkout_of_a_different_repository(tmp_path: Path):
    """`repository:` clones SOMEONE ELSE's tree, whose submodules this repo's
    `.gitmodules` says nothing about. Naming our declared paths as the unread
    payload would be a claim about data the scanner never saw."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    neg = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          repository: other/other-repo
          submodules: recursive
          path: other
      - run: make -C other all
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_ignores_commented_and_negated_gitattributes_lines(tmp_path: Path):
    """A commented `.gitattributes` line must not become the hint `#`, which
    appears in almost every run block and would silently switch the whole LFS
    half of the pattern off. A `-filter=lfs` unset is not a declaration either."""
    _write_repo_file(
        tmp_path, ".gitattributes",
        "# *.bin filter=lfs diff=lfs -text\n"
        "*.log -filter=lfs\n"
        "*.psd filter=lfs diff=lfs merge=lfs -text\n")
    pos = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          lfs: true
      - run: |
          # build the thing
          pnpm test
"""
    assert "OPT76" in _scan_one(tmp_path, pos)


def test_opt76_reads_quoted_and_dot_prefixed_gitmodules_paths(tmp_path: Path):
    """A path with a space is quoted in `.gitmodules`, and `./`-prefixed paths
    are legal. Dropping them silently shrinks the declared payload, so the
    evidence enumerates an incomplete declaration and fires on a job that does
    read the submodule."""
    _write_repo_file(
        tmp_path, ".gitmodules",
        '[submodule "assets"]\n\tpath = "assets/big data"\n'
        '\turl = https://example.invalid/a.git\n'
        '[submodule "vendor"]\n\tpath = ./vendor/protos\n'
        '\turl = https://example.invalid/b.git\n')
    neg = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: true
      - run: make -C "assets/big data" all
      - run: make -C vendor/protos generate
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_anchors_on_the_checkout_that_actually_pulls_the_payload(tmp_path: Path):
    """Two checkouts in one job: the snippet the report renders as verbatim
    proof must be the `submodules: true` line, never the `submodules: false`
    line that happens to come first."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    wf = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: false
      - uses: actions/checkout@v4
        with:
          submodules: true
      - run: pnpm test
"""
    _write_workflow(tmp_path, "ci.yml", wf)
    hits = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT76"]
    assert len(hits) == 1
    assert "submodules: true" in hits[0]["evidence_snippet"]
    assert "false" not in hits[0]["evidence_snippet"]


def test_opt76_does_not_fire_on_yaml_truthy_submodules_yes(tmp_path: Path):
    """PyYAML resolves `yes` to True; the runner does not — actions/checkout
    enables submodules only for `TRUE`/`RECURSIVE`, so `submodules: yes` clones
    nothing. Firing would flag a payload that is never pulled, and quote a
    `submodules: true` that is not in the file."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    neg = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: yes
      - run: pnpm test
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_sees_paths_named_in_job_defaults_matrix_and_step_if(tmp_path: Path):
    """These references are in the job's own YAML — the very text the evidence
    claims to have searched. Missing them recommends dropping a payload the job
    demonstrably uses."""
    _write_repo_file(tmp_path, ".gitmodules", _GITMODULES)
    for wf in (
        """name: CI
on: pull_request
jobs:
  a:
    runs-on: ubuntu-latest
    defaults:
      run:
        working-directory: vendor/protos
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: true
      - run: make all
""",
        """name: CI
on: pull_request
jobs:
  b:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        pkg: [vendor/protos]
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: true
      - run: make -C ${{ matrix.pkg }} generate
""",
        """name: CI
on: pull_request
jobs:
  c:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: true
      - name: build vendor/protos
        if: hashFiles('vendor/protos/**') != ''
        run: make all
""",
    ):
        assert "OPT76" not in _scan_one(tmp_path, wf)


def test_opt76_reports_one_finding_per_job_for_one_lfs_payload(tmp_path: Path):
    """`lfs: true` and `git lfs pull` in the same job download the SAME objects
    once. Two findings would double-count one payload in the ranked list."""
    _write_repo_file(tmp_path, ".gitattributes", _GITATTRIBUTES)
    wf = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          lfs: true
      - run: git lfs pull
      - run: pnpm test
"""
    _write_workflow(tmp_path, "ci.yml", wf)
    hits = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT76"]
    assert len(hits) == 1


def test_opt76_matches_declared_paths_case_insensitively(tmp_path: Path):
    """Git path matching is effectively case-insensitive on the macOS/Windows
    checkouts these workflows run against, so a step naming `assets/LOGO.PSD`
    reads the `*.psd` payload."""
    _write_repo_file(tmp_path, ".gitattributes", _GITATTRIBUTES)
    neg = """name: CI
on: pull_request
jobs:
  render:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          lfs: true
      - run: node scripts/render.js assets/LOGO.PSD
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_suppressed_when_a_git_lfs_run_step_job_reads_a_tracked_path(tmp_path: Path):
    """The run-block branch needs its OWN suppression case: the `lfs: true`
    negatives all go through the `with:`-key path, so a mutant that drops the
    "no step reads a tracked path" condition from the `git lfs pull` branch
    alone leaves the suite green while the detector fires on a job whose whole
    purpose is reading the payload it just pulled."""
    _write_repo_file(tmp_path, ".gitattributes", _GITATTRIBUTES)
    neg = """name: CI
on: pull_request
jobs:
  render:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: git lfs pull
      - run: node scripts/render.js assets/logo.psd
"""
    assert "OPT76" not in _scan_one(tmp_path, neg)


def test_opt76_run_block_anchors_on_the_downloading_git_lfs_command(tmp_path: Path):
    """`git lfs install` (and `git lfs checkout`) download nothing — that is why
    the run-block branch only fires on `pull`/`fetch`. Anchoring the finding on
    the first `git lfs` line in the job pastes a non-downloading setup command as
    the verbatim proof of a network payload, so the snippet must be the
    `pull`/`fetch` line the detector actually matched."""
    _write_repo_file(tmp_path, ".gitattributes", _GITATTRIBUTES)
    wf = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: git lfs install
      - run: git lfs checkout
      - run: git lfs pull
      - run: pnpm test
"""
    _write_workflow(tmp_path, "ci.yml", wf)
    hits = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT76"]
    assert len(hits) == 1
    assert "git lfs pull" in hits[0]["evidence_snippet"]
    assert "install" not in hits[0]["evidence_snippet"]


def test_workflow_job_graph_records_literal_continue_on_error(tmp_path: Path):
    """A job declared `continue-on-error: true` cannot fail its workflow RUN, which is a
    material fact about a job the report may crown as the long pole. The graph carries it so
    the renderer never has to re-read YAML. Only a LITERAL true counts: an expression such as
    `${{ matrix.experimental }}` is true on some matrix legs and false on others, and the YAML
    cannot say which, so it is not judged. GitHub also accepts the quoted string form."""
    wf = """name: CI
on:
  pull_request:
jobs:
  advisory:
    runs-on: ubuntu-latest
    continue-on-error: true
    steps:
      - run: echo advisory
  quoted:
    runs-on: ubuntu-latest
    continue-on-error: "TRUE"
    steps:
      - run: echo quoted
  expression:
    runs-on: ubuntu-latest
    continue-on-error: ${{ matrix.experimental }}
    strategy:
      matrix:
        experimental: [true, false]
    steps:
      - run: echo maybe
  explicit_false:
    runs-on: ubuntu-latest
    continue-on-error: false
    steps:
      - run: echo blocking
  step_level_only:
    runs-on: ubuntu-latest
    steps:
      - run: echo upload
        continue-on-error: true
  plain:
    runs-on: ubuntu-latest
    steps:
      - run: echo plain
"""
    _write_workflow(tmp_path, "ci.yml", wf)
    jobs = _scan(tmp_path)["workflow_job_graph"][".github/workflows/ci.yml"]
    assert jobs["advisory"]["continue_on_error"] is True
    assert jobs["quoted"]["continue_on_error"] is True
    # An expression, an explicit false, a STEP-level declaration (which is job-scoped, not
    # run-scoped, and so proves nothing about the job) and a plain job all read as False.
    for jid in ("expression", "explicit_false", "step_level_only", "plain"):
        assert jobs[jid]["continue_on_error"] is False, jid


def test_workflow_job_graph_rejects_yaml_1_1_boolean_words(tmp_path: Path):
    """`continue-on-error: yes` is NOT an advisory job on GitHub, and the report must not
    say it is.

    GitHub Actions reads booleans the YAML 1.2 way: `true` / `false` (and their capitalised
    spellings) and nothing else. PyYAML reads YAML 1.1, where `yes`, `on`, `y`, `no`, `off`
    and `n` are ALSO booleans. So a workflow that says `continue-on-error: yes` arrives here
    as Python `True` while GitHub reads it as the plain string "yes" and the job keeps
    failing its run exactly as before. Trusting the parsed value would put a false
    "declared advisory" sentence on the slowest check in the report.

    The truthy words are the whole point of the test; `off`/`no` are here so the fix cannot
    pass by reading every word as advisory instead."""
    wf = """name: CI
on:
  pull_request:
jobs:
  word_yes:
    runs-on: ubuntu-latest
    continue-on-error: yes
    steps:
      - run: echo yes
  word_on:
    runs-on: ubuntu-latest
    continue-on-error: on
    steps:
      - run: echo on
  word_y:
    runs-on: ubuntu-latest
    continue-on-error: y
    steps:
      - run: echo y
  word_off:
    runs-on: ubuntu-latest
    continue-on-error: off
    steps:
      - run: echo off
  word_no:
    runs-on: ubuntu-latest
    continue-on-error: no
    steps:
      - run: echo no
  really_advisory:
    runs-on: ubuntu-latest
    continue-on-error: true
    steps:
      - run: echo advisory
"""
    _write_workflow(tmp_path, "ci.yml", wf)
    jobs = _scan(tmp_path)["workflow_job_graph"][".github/workflows/ci.yml"]
    for jid in ("word_yes", "word_on", "word_y", "word_off", "word_no"):
        assert jobs[jid]["continue_on_error"] is False, jid
    # The literal GitHub does accept still reads as advisory: the fix narrows the
    # detection, it does not switch it off.
    assert jobs["really_advisory"]["continue_on_error"] is True


def test_github_bool_reread_still_refuses_python_object_tags():
    """The narrowed boolean re-read must stay a SAFE load — nothing may be constructed.

    `_github_bool_jobs` re-reads a workflow through `_GitHubBoolLoader`, which exists only
    to drop PyYAML's YAML-1.1 boolean words (see the test above). That loader subclasses
    `SafeLoader` and replaces nothing but the implicit boolean resolvers, so PyYAML's
    SafeConstructor still refuses to instantiate objects from `!!python/...` tags.

    Because the call sits behind a permanent `# nosec B506` annotation, static analysis
    will NOT notice if that loader ever stops inheriting from `SafeLoader` or gains a
    permissive constructor. This test is what stands in the scanner's place: it fails if a
    hostile tag is ever constructed instead of rejected. The payload calls `os.getcwd`,
    which does nothing observable if it runs — the assertion is that the parse is refused,
    not that the damage was small.

    The benign leg is here so the test cannot pass by the re-read being broken outright."""
    if not _have_yaml():
        pytest.skip("PyYAML not installed in the test runner")
    import sys as _sys
    _sys.path.insert(0, str(_SKILL_DIR / "scripts"))
    import scan  # noqa: E402

    hostile = "jobs:\n  evil: !!python/object/apply:os.getcwd []\n"
    assert scan._github_bool_jobs(hostile) == {}, (
        "the boolean re-read constructed a Python object from a workflow tag: "
        "_GitHubBoolLoader is no longer a safe loader, and the B506 suppression on it "
        "is now hiding a real finding")

    benign = "jobs:\n  advisory:\n    continue-on-error: true\n"
    assert scan._github_bool_jobs(benign)["advisory"]["continue-on-error"] is True, (
        "the re-read must still parse an ordinary workflow; a loader that refuses "
        "everything would pass the hostile leg while reporting nothing")
def test_opt28_multiple_checkouts_each_reported_on_own_line(tmp_path: Path):
    """Regression: when a job has multiple checkouts with fetch-depth: 0,
    each must be reported on its OWN line. The first has a justifying comment
    (suppressed); the second has no justification (reported)."""
    yml = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      # checkout 1 needs history for git describe
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: echo one
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: make build
"""
    result = _scan_one(tmp_path, yml, name="multi.yml")
    assert "OPT28" in result, "Expected OPT28 finding for the unjustified checkout"


def test_opt28_preceding_step_comment_does_not_suppress(tmp_path: Path):
    """Regression: a history-naming comment INSIDE a preceding step's body
    should not suppress the following checkout's finding. The comment belongs
    to that earlier step, not to the checkout that follows it."""
    yml = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Prev
        # this step is the one that needs `git rev-list`
        run: echo hi
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: make build
"""
    result = _scan_one(tmp_path, yml, name="boundary.yml")
    assert "OPT28" in result, \
        "checkout must NOT be suppressed by history comment inside preceding step"


def test_opt28_blank_line_ends_the_justification_region(tmp_path: Path):
    """The justification region is bounded and a blank line closes it. A history
    comment separated from the step by a blank line is a note about something
    else, so the finding must still fire."""
    pos = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      # full history is required: the version stamp comes from `git describe`

      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: make build
"""
    assert "OPT28" in _scan_one(tmp_path, pos, name="blank.yml")


def test_opt28_justification_region_stops_six_lines_above_the_key(tmp_path: Path):
    """The region reaches six lines above the matched `fetch-depth: 0` — enough
    for a comment block written above the step. A history comment pushed beyond
    that by four unrelated comment lines is out of range and must not suppress."""
    pos = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      # full history is required: the version stamp comes from `git describe`
      # note four
      # note three
      # note two
      # note one
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: make build
"""
    assert "OPT28" in _scan_one(tmp_path, pos, name="far.yml")


def test_opt28_comment_ending_a_preceding_run_block_does_not_suppress(tmp_path: Path):
    """A comment written as the last line of the preceding step's `run: |` block
    sits directly above the checkout's step marker, but it is shell text
    belonging to that step — not a justification for this checkout."""
    pos = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Prev
        run: |
          echo one
          # this step walks the ancestors, so it needs the history
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: make build
"""
    assert "OPT28" in _scan_one(tmp_path, pos, name="scalar.yml")


def test_opt28_justification_comment_between_uses_and_with_suppresses(tmp_path: Path):
    """The region is the six lines above the key, so it covers the step's own
    body. A justification written between `- uses:` and `with:` is as much this
    step's justification as one written above the step."""
    neg = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        # full history is required: the version stamp comes from `git describe`
        with:
          fetch-depth: 0
      - run: make build
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="inuses.yml")


def test_opt28_justification_comment_above_the_key_suppresses(tmp_path: Path):
    """A justification written on the line immediately above `fetch-depth: 0`,
    inside `with:`, is the closest place a maintainer can put it and must
    suppress."""
    neg = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          # full history is required: the version stamp comes from `git describe`
          fetch-depth: 0
      - run: make build
"""
    assert "OPT28" not in _scan_one(tmp_path, neg, name="inwith.yml")


def test_opt28_comment_quoting_the_key_does_not_consume_a_checkout_slot(tmp_path: Path):
    """A comment that quotes `fetch-depth: 0` is not a checkout. Counting it as
    one shifts every checkout's reported line by one and drops the last
    checkout's finding entirely: here the second, unjustified checkout would
    never be reached."""
    yml = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      # keep fetch-depth: 0 here — the version stamp comes from `git describe`
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: echo one
      - uses: actions/checkout@v4
        with:
          path: vendor
          fetch-depth: 0
      - run: make build
"""
    _write_workflow(tmp_path, "quote.yml", yml)
    opt28 = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT28"]
    lines = yml.split("\n")
    depth_lines = [i + 1 for i, ln in enumerate(lines)
                   if ln.strip() == "fetch-depth: 0"]
    assert len(depth_lines) == 2
    assert len(opt28) == 1, opt28
    # The justified first checkout is suppressed; the finding belongs to the
    # second checkout's own line, not to the comment that quotes the key.
    assert opt28[0]["line"] == depth_lines[1]


def test_opt28_single_checkout_is_reported_on_the_key_not_a_comment(tmp_path: Path):
    """With one checkout and a comment quoting `fetch-depth: 0` above it, the
    finding must still point at the configuration line, not at the comment."""
    yml = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      # TODO: drop fetch-depth: 0 once the stamp moves into the build script
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: make build
"""
    _write_workflow(tmp_path, "single.yml", yml)
    opt28 = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT28"]
    lines = yml.split("\n")
    depth_line = next(i + 1 for i, ln in enumerate(lines)
                      if ln.strip() == "fetch-depth: 0")
    assert len(opt28) == 1, opt28
    assert opt28[0]["line"] == depth_line


# =============================================================================
# Parallel steps (GitHub Actions `parallel:` groups, `background:`, `wait:`)
#
# A `- parallel:` item holds a LIST of ordinary child steps. A reader that walks
# `job.steps` as a flat list sees that item as one step with no `run:`/`uses:`,
# so every child is invisible. Each test below takes an existing fixture, wraps
# the DECISIVE step in a `parallel:` group, and asserts the finding is unchanged.
# =============================================================================

def test_opt16_duplicate_command_inside_a_parallel_group_is_read(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm run build:packages
      - parallel:
          - run: pnpm run build:packages
          - run: pnpm run lint
"""
    assert "OPT16" in _scan_one(tmp_path, pos)


def test_opt2_uncached_install_inside_a_parallel_group_is_read(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  e2e:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - parallel:
          - run: npx playwright install
          - run: pnpm run build
      - run: npx playwright test
"""
    assert "OPT2" in _scan_one(tmp_path, pos)


def test_opt5_cache_inside_a_parallel_group_still_counts_as_configured(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: pnpm/action-setup@v4
      - parallel:
          - uses: actions/setup-node@v4
            with:
              node-version: 20
              cache: pnpm
          - run: echo warming
      - run: pnpm install
"""
    assert "OPT5" not in _scan_one(tmp_path, neg)


def test_opt28_full_history_checkout_inside_a_parallel_group_is_read(tmp_path: Path):
    pos = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - parallel:
          - uses: actions/checkout@v4
            with:
              fetch-depth: 0
          - run: echo prepare
      - run: pnpm test
"""
    _write_workflow(tmp_path, "ci.yml", pos)
    opt28 = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT28"]
    assert len(opt28) == 1, opt28
    depth_line = next(i + 1 for i, ln in enumerate(pos.split("\n"))
                      if ln.strip() == "fetch-depth: 0")
    assert opt28[0]["line"] == depth_line


def test_control_steps_never_crash_the_scan_and_are_counted(tmp_path: Path):
    """`wait:` / `wait-all:` / `cancel:` steps carry no `run:`/`uses:`. The
    scan must read straight past them, and say how many it skipped."""
    yml = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Start db
        id: db
        run: docker run -d postgres:15
        background: true
      - wait: db
      - wait-all:
      - cancel: db
      - run: pnpm run build:packages
      - run: pnpm run build:packages
"""
    _write_workflow(tmp_path, "ci.yml", yml)
    data = _scan(tmp_path)
    assert "OPT16" in _patterns(data)
    ps = data["parallel_steps"]
    assert ps["control_steps"] == 3 and ps["groups"] == 0, ps
    assert ps["steps_in_groups"] == 0 and ps["malformed_groups"] == 0, ps


def test_steps_read_inside_parallel_groups_are_disclosed(tmp_path: Path):
    yml = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - parallel:
          - run: pnpm run lint
          - run: pnpm run typecheck
      - run: pnpm test
"""
    _write_workflow(tmp_path, "ci.yml", yml)
    data = _scan(tmp_path)
    ps = data["parallel_steps"]
    assert ps["steps_in_groups"] == 2 and ps["groups"] == 1, ps
    assert ps["malformed_files"] == [], ps
    assert data["scan_incomplete"] == []


def test_no_parallel_stamp_when_the_repo_does_not_use_the_syntax(tmp_path: Path):
    """Recorded only when the syntax is used, so every other findings document
    is byte-identical to before."""
    _write_workflow(tmp_path, "ci.yml", """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm test
""")
    assert "parallel_steps" not in _scan(tmp_path)


def test_a_malformed_parallel_group_is_disclosed_not_read_as_clean(tmp_path: Path):
    """A `parallel:` that is not a list of steps cannot be read. Its children
    are unknown, so the file is a coverage gap — never a clean scan."""
    yml = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - parallel:
          run: pnpm run lint
      - run: pnpm test
"""
    _write_workflow(tmp_path, "ci.yml", yml)
    data = _scan(tmp_path)
    ps = data["parallel_steps"]
    assert ps["malformed_groups"] == 1, ps
    assert ps["malformed_files"] == [".github/workflows/ci.yml"], ps
    assert ps["malformed_jobs"][0]["job"] == "build", ps
    gaps = [g for g in data["scan_incomplete"] if g["path"] == ".github/workflows/ci.yml"]
    assert gaps and "parallel" in gaps[0]["reason"], data["scan_incomplete"]


def test_a_job_with_an_unreadable_group_gets_no_absence_finding(tmp_path: Path):
    """A malformed group's steps were never read, so "the job does X nowhere"
    cannot be known for that job. Here the unread group runs `git describe`,
    which needs full history: OPT28's "drop `fetch-depth: 0`" would break it.
    Every finding for the job is held back with a listed reason instead."""
    yml = """name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - parallel:
          run: git describe --tags
      - run: pnpm test
"""
    _write_workflow(tmp_path, "ci.yml", yml)
    data = _scan(tmp_path)
    assert "OPT28" not in _patterns(data), [f["pattern"] for f in data["findings"]]
    gaps = [g for g in data["scan_incomplete"] if g["path"] == ".github/workflows/ci.yml"]
    assert gaps and "job_has_an_unreadable_parallel_group" in gaps[0]["reason"], gaps


def test_opt28_reads_a_history_op_in_a_group_written_on_a_run_step(tmp_path: Path):
    """`parallel:` beside `run:` on one step is rejected by GitHub, but the walk
    reads its children anyway: the `git log` inside makes `fetch-depth: 0`
    load-bearing, so OPT28 must stay silent. Its steps WERE read, so it is not
    a coverage gap ("could not be scanned" would be false, S9): the invalid
    group is named in the stamp, which the Data sources row renders."""
    yml = """name: CI
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: pnpm test
        parallel:
          - run: git log --oneline -5
"""
    _write_workflow(tmp_path, "ci.yml", yml)
    data = _scan(tmp_path)
    assert "OPT28" not in _patterns(data)
    assert data["scan_incomplete"] == [], data["scan_incomplete"]
    ps = data["parallel_steps"]
    assert ps["invalid_files"] == [".github/workflows/ci.yml"], ps
    assert [(r["job"], r["count"]) for r in ps["invalid_jobs"]] == [("test", 1)], ps


def test_a_malformed_group_gap_names_its_kind(tmp_path: Path):
    """S14: the coverage-gap reason names WHY the group was not read."""
    yml = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps: &s
      - parallel: *s
      - run: pnpm test
"""
    _write_workflow(tmp_path, "ci.yml", yml)
    data = _scan(tmp_path)
    gaps = [g for g in data["scan_incomplete"] if g["path"] == ".github/workflows/ci.yml"]
    assert gaps and "the list contains itself" in gaps[0]["reason"], gaps
    assert "not a list of steps" not in gaps[0]["reason"], gaps


def test_a_parallel_group_that_contains_itself_never_stops_the_scan(tmp_path: Path):
    """A YAML alias can make a `parallel:` list contain itself. The scan must
    finish, and name the file as a coverage gap rather than crash."""
    yml = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps: &s
      - parallel: *s
      - run: pnpm test
"""
    _write_workflow(tmp_path, "ci.yml", yml)
    data = _scan(tmp_path)
    gaps = [g for g in data["scan_incomplete"] if g["path"] == ".github/workflows/ci.yml"]
    assert gaps and "`build`" in gaps[0]["reason"], data["scan_incomplete"]


def test_opt31_install_in_a_gated_group_is_not_unconditional(tmp_path: Path):
    """GitHub documents no group-level `if:`; the walk treats one as inherited
    by the group's children, so an install inside a gated group is not
    reported as running unconditionally."""
    neg = """name: CI
on: pull_request
jobs:
  web:
    runs-on: ubuntu-latest
    steps:
      - if: github.event_name == 'push'
        parallel:
          - run: npx playwright install --with-deps chromium
          - run: pnpm run build
      - if: env.CLERK_SECRET_KEY != ''
        run: npx playwright test smoke
"""
    assert "OPT31" not in _scan_one(tmp_path, neg)


def test_opt31_fires_when_the_consumer_sits_in_a_gated_group(tmp_path: Path):
    """T5: the consumer's gate is written on its GROUP; the walker hands it to
    the child, so an unconditional install whose only consumer runs in that
    gated group is an OPT31 finding."""
    pos = """name: CI
on: pull_request
jobs:
  web:
    runs-on: ubuntu-latest
    steps:
      - run: npx playwright install --with-deps chromium
      - if: env.CLERK_SECRET_KEY != ''
        parallel:
          - run: npx playwright test smoke
          - run: pnpm run lint
"""
    assert "OPT31" in _scan_one(tmp_path, pos)


def test_opt29_reads_a_merge_group_skip_written_on_a_group(tmp_path: Path):
    pos = """name: CI
on:
  pull_request:
  merge_group:
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - if: github.event_name != 'merge_group'
        parallel:
          - run: pnpm test
          - run: pnpm lint
"""
    assert "OPT29" in _scan_one(tmp_path, pos)


def test_opt2_cache_beside_the_install_in_one_group_does_not_precede_it(tmp_path: Path):
    """Siblings in a `parallel:` group run at the same time: the cache has not
    been restored when the install starts, so it is not a preceding cache."""
    pos = """name: CI
on: push
jobs:
  e2e:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - parallel:
          - uses: actions/cache@v4
            with:
              path: ~/.cache/ms-playwright
              key: pw-${{ hashFiles('pnpm-lock.yaml') }}
          - run: npx playwright install
      - run: npx playwright test
"""
    assert "OPT2" in _scan_one(tmp_path, pos)


@pytest.mark.parametrize("bg, wait", [
    ("true", "      - wait-all:\n"),
    ("true", "      - wait: pwcache\n"),
    ('"True"', ""),
    ("true", ""),
])
def test_opt2_a_background_cache_declared_before_the_install_counts_as_cached(
        tmp_path: Path, bg: str, wait: str):
    """OPT2 claims "no preceding `actions/cache`". A `background: true` cache
    declared before the install is usually awaited (`wait-all:` / `wait:`) before
    it, and whether the restore has finished cannot be shown from the YAML
    either way, so the claim fails CLOSED: any declared cache before the install
    counts. (Only a sibling in the install's own group is excluded.)"""
    neg = f"""name: CI
on: push
jobs:
  e2e:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/cache@v4
        id: pwcache
        background: {bg}
        with:
          path: ~/.cache/ms-playwright
          key: pw-${{{{ hashFiles('pnpm-lock.yaml') }}}}
{wait}      - run: npx playwright install
      - run: npx playwright test
"""
    assert "OPT2" not in _scan_one(tmp_path, neg)


def test_opt2_cache_in_one_group_and_install_in_the_next_counts_as_cached(tmp_path: Path):
    neg = """name: CI
on: push
jobs:
  e2e:
    runs-on: ubuntu-latest
    steps:
      - parallel:
          - uses: actions/cache@v4
            with:
              path: ~/.cache/ms-playwright
              key: pw-${{ hashFiles('pnpm-lock.yaml') }}
          - run: pnpm run build
      - parallel:
          - run: npx playwright install
          - run: pnpm run lint
      - run: npx playwright test
"""
    assert "OPT2" not in _scan_one(tmp_path, neg)


def test_opt2_cache_in_an_earlier_group_still_precedes_the_install(tmp_path: Path):
    """A group ends with an implicit wait, so a cache in an EARLIER group has
    finished before a later install starts."""
    neg = """name: CI
on: push
jobs:
  e2e:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - parallel:
          - uses: actions/cache@v4
            with:
              path: ~/.cache/ms-playwright
              key: pw-${{ hashFiles('pnpm-lock.yaml') }}
          - run: pnpm run build
      - run: npx playwright install
      - run: npx playwright test
"""
    assert "OPT2" not in _scan_one(tmp_path, neg)


def test_opt12_preamble_stops_at_the_first_parallel_group(tmp_path: Path):
    """A composite action cannot hold a `parallel:` group, so a "shared
    preamble" that reaches into one is not extractable as written: the
    preamble is the leading steps BEFORE the first group."""
    neg = """name: CI
on: push
jobs:
  a:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - parallel:
          - uses: actions/setup-node@v4
          - run: pnpm install
      - run: pnpm build
      - run: pnpm test
  b:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - parallel:
          - uses: actions/setup-node@v4
          - run: pnpm install
      - run: pnpm build
      - run: pnpm lint
"""
    assert "OPT12" not in _scan_one(tmp_path, neg)


def test_opt12_fires_on_a_preamble_that_ends_at_a_group(tmp_path: Path):
    """T7: two jobs share [checkout, setup-node] and THEN a group: the preamble
    before the group is extractable, so OPT12 still fires."""
    pos = """name: CI
on: push
jobs:
  a:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
      - parallel:
          - run: pnpm build
          - run: pnpm test
  b:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
      - parallel:
          - run: pnpm build
          - run: pnpm lint
"""
    assert "OPT12" in _scan_one(tmp_path, pos)


def test_opt12_a_background_step_does_not_end_the_preamble(tmp_path: Path):
    """T7: only a `parallel:` group ends the preamble; a top-level
    `background: true` step is an ordinary step of it (kills the
    `in_parallel_group` -> `background` mutant)."""
    pos = """name: CI
on: push
jobs:
  a:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: docker run -d postgres:15
        background: true
      - uses: actions/setup-node@v4
      - run: pnpm install
      - run: pnpm test
  b:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: docker run -d postgres:15
        background: true
      - uses: actions/setup-node@v4
      - run: pnpm install
      - run: pnpm lint
"""
    assert "OPT12" in _scan_one(tmp_path, pos)


def test_opt12_lists_a_job_whose_first_step_is_in_a_group(tmp_path: Path):
    """S13: a job whose very first step sits in a `parallel:` group has no
    extractable preamble; it is not silently dropped but listed under the
    stamp's `held_back` with its reason."""
    yml = """name: CI
on: push
jobs:
  a:
    runs-on: ubuntu-latest
    steps:
      - parallel:
          - uses: actions/checkout@v4
          - uses: actions/setup-node@v4
      - run: pnpm install
  b:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm lint
"""
    _write_workflow(tmp_path, "ci.yml", yml)
    data = _scan(tmp_path)
    held = data["parallel_steps"]["held_back"]
    assert held == [{"pattern": "OPT12", "path": ".github/workflows/ci.yml", "job": "a",
                     "reason": "first_step_inside_a_parallel_group"}], held


def test_opt5_two_setup_actions_in_one_group_run_side_by_side(tmp_path: Path):
    """Item 4: siblings in one group do not run one before the other."""
    yml = """name: CI
on: push
jobs:
  b:
    runs-on: ubuntu-latest
    steps:
      - parallel:
          - uses: actions/setup-node@v4
          - uses: pnpm/action-setup@v4
      - run: pnpm install
"""
    data = _scan_dir_with(tmp_path, yml)
    ev = [f["evidence"] for f in data["findings"] if f["pattern"] == "OPT5"]
    assert ev and "run side by side" in ev[0], ev
    assert "runs before" not in ev[0], ev


def test_opt12_flat_preamble_still_fires(tmp_path: Path):
    pos = """name: CI
on: push
jobs:
  a:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
      - run: pnpm install
      - run: pnpm build
      - run: pnpm test
  b:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
      - run: pnpm install
      - run: pnpm build
      - run: pnpm lint
"""
    assert "OPT12" in _scan_one(tmp_path, pos)


def test_workflow_status_publishers_records_in_repo_status_posters(tmp_path: Path):
    """Issue #119: scan records the workflows that post commit statuses themselves, so
    collect_runs can tell an in-repo aggregate status (`All CI`) from an outside gate.
    Covers a `gh api .../statuses/<sha>` call in the YAML, an `actions/github-script`
    step whose repo-local script calls `createCommitStatus`, and a workflow that only
    READS statuses (`commits/<sha>/statuses`) or posts nothing, which must not count."""
    _write_workflow(tmp_path, "aggregate.yml", """name: Aggregate
on: pull_request
jobs:
  publish:
    name: Publish aggregate
    runs-on: ubuntu-latest
    steps:
      - run: gh api repos/${{ github.repository }}/statuses/${{ github.sha }} -f context='All CI' -f state=pending
""")
    _write_workflow(tmp_path, "script.yml", """name: Script aggregate
on: pull_request
jobs:
  publish:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/github-script@v7
        with:
          script: |
            const run = require('./.github/scripts/aggregate.js')
            await run({ github, context })
""")
    scripts = tmp_path / ".github" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "aggregate.js").write_text(
        "module.exports = async ({ github, context }) => {\n"
        "  await github.rest.repos.createCommitStatus({ ...context.repo,\n"
        "    sha: context.sha, state: 'success', context: 'Script CI' })\n}\n",
        encoding="utf-8")
    _write_workflow(tmp_path, "reader.yml", """name: Reader
on: pull_request
jobs:
  read:
    runs-on: ubuntu-latest
    steps:
      - run: gh api repos/${{ github.repository }}/commits/${{ github.sha }}/statuses
      - run: echo 'All CI'
""")
    pubs = _scan(tmp_path).get("workflow_status_publishers")
    assert set(pubs) == {".github/workflows/aggregate.yml", ".github/workflows/script.yml"}
    assert pubs[".github/workflows/aggregate.yml"]["contexts"] == ["All CI"]
    script = pubs[".github/workflows/script.yml"]
    assert ".github/scripts/aggregate.js" in script["sources"]
    assert script["contexts"] == ["Script CI"] and "names" not in script


@pytest.mark.parametrize("action_yml,entry", [
    ("runs:\n  using: node20\n  main: dist/index.js\n", "dist/index.js"),
    ("runs:\n  using: node20\n  pre: dist/setup.js\n  main: dist/noop.js\n",
     "dist/setup.js"),
    ("runs:\n  using: node20\n  main: dist/noop.js\n  post: 'dist/post.js'\n",
     "dist/post.js"),
    ("runs:\n  using: composite\n  steps:\n"
     "    - run: node ${{ github.action_path }}/scripts/post.mjs\n      shell: bash\n",
     "scripts/post.mjs"),
    ("runs:\n  using: composite\n  steps:\n"
     "    - run: python \"$GITHUB_ACTION_PATH/scripts/post.py\"\n      shell: bash\n",
     "scripts/post.py"),
], ids=["node-main", "node-pre", "node-post", "composite-action_path",
        "composite-GITHUB_ACTION_PATH"])
def test_workflow_status_publishers_resolves_local_action_entrypoints_from_action_dir(
        tmp_path: Path, action_yml: str, entry: str):
    """A local action's `main:` / `pre:` / `post:` entrypoint, and a composite step
    that runs a script under `github.action_path`, live in the ACTION directory, not
    the repo root. When that file is what posts the required status, the workflow is
    still a publisher; resolving it from the root would miss it and keep the status
    framed as an outside gate."""
    _write_workflow(tmp_path, "aggregate.yml", """name: Aggregate
on: pull_request
jobs:
  publish:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/aggregate
""")
    action = tmp_path / ".github" / "actions" / "aggregate"
    (action / Path(entry).parent).mkdir(parents=True)
    (action / "action.yml").write_text("name: aggregate\n" + action_yml, encoding="utf-8")
    (action / entry).write_text(
        "await octokit.rest.repos.createCommitStatus({ context: 'All CI' })\n",
        encoding="utf-8")
    pubs = _scan(tmp_path).get("workflow_status_publishers")
    assert set(pubs) == {".github/workflows/aggregate.yml"}
    assert pubs[".github/workflows/aggregate.yml"]["contexts"] == ["All CI"]


def test_workflow_status_publishers_follows_script_imports(tmp_path: Path):
    """The script a workflow runs often imports a helper that posts the status
    (`require('./lib/post.js')`, relative to the SCRIPT's folder). Following only the
    first script would miss the publisher and keep the status an outside gate."""
    _write_workflow(tmp_path, "aggregate.yml", """name: Aggregate
on: pull_request
jobs:
  publish:
    runs-on: ubuntu-latest
    steps:
      - run: node .github/scripts/aggregate.js
""")
    lib = tmp_path / ".github" / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib.parent / "aggregate.js").write_text(
        "const post = require('./lib/post.js')\npost('All CI')\n", encoding="utf-8")
    (lib / "post.js").write_text(
        "module.exports = (ctx) => octokit.rest.repos.createCommitStatus({ context: ctx })\n",
        encoding="utf-8")
    pubs = _scan(tmp_path).get("workflow_status_publishers")
    assert set(pubs) == {".github/workflows/aggregate.yml"}
    assert ".github/scripts/lib/post.js" in pubs[".github/workflows/aggregate.yml"]["sources"]
    # The context is passed in at run time, so the literal fallback carries the name.
    import collect_runs as cr
    assert cr._repo_published_required({"All CI", "Lint"}, pubs) == {"All CI"}


def test_workflow_status_publishers_keeps_context_name_past_the_size_cap(tmp_path: Path):
    """A bundled entrypoint (`dist/index.js`) is often over the per-source cap. When the
    context literal sits past the cap, the stored text must still carry it; otherwise
    the workflow is recorded as a publisher but collect cannot match the name, and the
    status silently falls back to an outside gate."""
    import collect_runs as cr
    _write_workflow(tmp_path, "aggregate.yml", """name: Aggregate
on: pull_request
jobs:
  publish:
    runs-on: ubuntu-latest
    steps:
      - run: node dist/index.js
""")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "index.js").write_text(
        "octokit.rest.repos.createCommitStatus(x);\n" + ("var a=1;" * 40_000)
        + "\nconst CONTEXT = 'All CI';\n", encoding="utf-8")
    pubs = _scan(tmp_path).get("workflow_status_publishers")
    assert set(pubs) == {".github/workflows/aggregate.yml"}
    assert len(json.dumps(pubs)) < 400_000
    assert cr._repo_published_required({"All CI"}, pubs) == {"All CI"}


@pytest.mark.parametrize("text,want", [
    ("gh api repos/o/r/statuses/$SHA -f \"context=All CI\" -f state=success", ["All CI"]),
    ("gh api repos/o/r/statuses/$SHA -f context='All CI'", ["All CI"]),
    ("gh api repos/o/r/statuses/$SHA -f context=lint", ["lint"]),
    ("      context: All CI\n", ["All CI"]),
    ('Context: github.String("Go CI"),', ["Go CI"]),
    ("create_status(state='success', context=\"Py CI\")", ["Py CI"]),
])
def test_status_contexts_reads_each_literal_form_once(text: str, want: list):
    """Each way of writing a literal context yields exactly that name, with no
    fragment (`All` from `"context=All CI"`) or wrapper (`github.String(...)`) that a
    short required name could then falsely match."""
    sys.path.insert(0, str(_SKILL_DIR / "scripts"))
    import scan  # noqa: E402
    assert scan._status_contexts([text]) == (want, None)


def test_repo_published_required_matches_posted_context_not_any_mention(tmp_path: Path):
    """A required name that merely APPEARS in a status-posting workflow (its title, a
    comment, the list of checks an aggregator waits on) is not posted by it. Counting
    it would un-scope a correctly scoped gate (an external `Vercel` app check next to
    a real `Test` job) or relabel a CLA bot as repo-published. Only the context the
    workflow actually posts, a literal `context` value, counts."""
    import collect_runs as cr
    _write_workflow(tmp_path, "preview.yml", """name: Deploy preview to Vercel
on: pull_request
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - run: npm run build  # runs on ci
      - run: gh api repos/${{ github.repository }}/statuses/${{ github.sha }} -f context='Preview' -f state=success
""")
    _write_workflow(tmp_path, "aggregate.yml", """name: Aggregate
on: pull_request
jobs:
  publish:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/github-script@v7
        with:
          script: |
            const waitFor = ['Test', 'license/cla']
            await github.rest.repos.createCommitStatus({ ...context.repo,
              sha: context.sha, state: 'success', context: "All CI" })
""")
    pubs = _scan(tmp_path).get("workflow_status_publishers")
    assert set(pubs) == {".github/workflows/preview.yml", ".github/workflows/aggregate.yml"}
    req = {"Vercel", "Test", "license/cla", "ci", "build", "All CI", "Preview"}
    assert cr._repo_published_required(req, pubs) == {"All CI", "Preview"}


# =============================================================================
# Mutually exclusive jobs are not duplicated work (OPT14 / OPT12)
# =============================================================================
# A same-repo/fork split (`test-self` runs on push or a same-repo PR, `test-fork`
# only on a fork PR) runs EXACTLY ONE of the two jobs per run, so the pair never
# co-runs: there is no second copy of checkout + install to hand off or dedupe.

_EXCLUSIVE_SPLIT = """name: CI
on: [push, pull_request]
jobs:
  test-self:
    if: >-
      github.event_name == 'push' ||
      github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: pnpm/action-setup@v4
      - uses: actions/setup-node@v4
      - run: pnpm install
      - run: pnpm test
  test-fork:
    if: >-
      github.event_name == 'pull_request' &&
      github.event.pull_request.head.repo.full_name != github.repository
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: pnpm/action-setup@v4
      - uses: actions/setup-node@v4
      - run: pnpm install
      - run: pnpm test
"""


def test_exclusive_job_pair_is_not_duplicated_setup(tmp_path: Path):
    pats = _scan_one(tmp_path, _EXCLUSIVE_SPLIT)
    assert "OPT14" not in pats
    assert "OPT12" not in pats


def test_negated_exclusive_pair_is_not_duplicated_setup(tmp_path: Path):
    """The De Morgan form: `!= 'pull_request' || head == repo` vs
    `== 'pull_request' && head != repo` (a `scan` / `scan-fork` split)."""
    wf = _EXCLUSIVE_SPLIT.replace(
        "github.event_name == 'push' ||",
        "github.event_name != 'pull_request' ||")
    pats = _scan_one(tmp_path, wf)
    assert "OPT14" not in pats
    assert "OPT12" not in pats


def test_same_condition_pair_still_flagged(tmp_path: Path):
    """Positive control: two jobs under the SAME condition co-run every time."""
    cond = ("github.event_name == 'workflow_dispatch' || "
            "github.event.pull_request.head.repo.full_name == github.repository")
    wf = re.sub(r"if: >-\n(?:      .*\n){2}", f"if: {cond}\n", _EXCLUSIVE_SPLIT)
    assert wf.count(cond) == 2
    pats = _scan_one(tmp_path, wf)
    assert "OPT14" in pats
    assert "OPT12" in pats


def test_unconditioned_pair_still_flagged(tmp_path: Path):
    """Positive control: no `if:` at all — both jobs always run."""
    wf = re.sub(r"    if: >-\n(?:      .*\n){2}", "", _EXCLUSIVE_SPLIT)
    assert "if:" not in wf
    pats = _scan_one(tmp_path, wf)
    assert "OPT14" in pats
    assert "OPT12" in pats


def test_exclusive_pair_plus_a_co_running_job_still_fires(tmp_path: Path):
    """A third unconditioned setup job co-runs with whichever split job runs,
    so the finding still fires and names it."""
    wf = _EXCLUSIVE_SPLIT + """  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: pnpm/action-setup@v4
      - uses: actions/setup-node@v4
      - run: pnpm install
      - run: pnpm lint
"""
    _write_workflow(tmp_path, "ci.yml", wf)
    found = {f["pattern"]: f for f in _scan(tmp_path)["findings"]}
    assert "OPT14" in found
    assert "lint" in found["OPT14"]["affected_jobs"]
    assert "OPT12" in found


def test_job_exclusivity_is_conservative():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_scan_excl", _SCAN_SCRIPT)
    scan = importlib.util.module_from_spec(spec)
    sys.modules["_scan_excl"] = scan  # scan.py's @dataclass resolves __module__ here
    spec.loader.exec_module(scan)
    ex = scan._jobs_mutually_exclusive
    assert ex({"if": "github.event_name == 'push'"},
              {"if": "${{ github.event_name == 'pull_request' }}"})
    assert ex({"if": "github.ref == 'refs/heads/main'"},
              {"if": "github.ref != 'refs/heads/main'"})
    assert ex({"if": "(inputs.b == 'x' || inputs.b == 'y') && "
                     "github.head_ref == github.ref_name"},
              {"if": "github.head_ref != github.ref_name"})
    # Actions string comparison is case-insensitive: same literal, not exclusive.
    assert not ex({"if": "github.event_name == 'push'"},
                  {"if": "github.event_name == 'PUSH'"})
    # Unknown / unparseable shapes are NOT exclusive (real duplicates still fire).
    assert not ex({"if": "github.event_name == 'push'"}, {})
    assert not ex({"if": "contains(github.ref, 'main')"},
                  {"if": "!contains(github.ref, 'main')"})
    assert not ex({"if": "github.event_name == 'push' || inputs.x"},
                  {"if": "github.event_name == 'pull_request'"})
    assert not ex({"if": "github.event_name != 'push'"},
                  {"if": "github.event_name != 'pull_request'"})


def _load_scan_excl():
    import importlib.util
    if "_scan_excl" in sys.modules:
        return sys.modules["_scan_excl"]
    spec = importlib.util.spec_from_file_location("_scan_excl", _SCAN_SCRIPT)
    scan = importlib.util.module_from_spec(spec)
    sys.modules["_scan_excl"] = scan
    spec.loader.exec_module(scan)
    return scan


def test_numeric_looking_literals_are_not_proof_of_exclusivity():
    """Actions coerces mismatched types to numbers: with a numeric input
    `shards = 1`, both `== '1'` and `== '1.0'` are true, and a null value
    equals both `''` and `'0'` (each becomes 0). Different literals only
    prove disjointness when at least one cannot be read as a number."""
    ex = _load_scan_excl()._jobs_mutually_exclusive
    assert not ex({"if": "inputs.shards == '1'"}, {"if": "inputs.shards == '1.0'"})
    assert not ex({"if": "inputs.flag == ''"}, {"if": "inputs.flag == '0'"})
    assert not ex({"if": "inputs.n == '0x10'"}, {"if": "inputs.n == '16'"})
    # One non-numeric literal still proves it (a number never equals NaN).
    assert ex({"if": "inputs.mode == 'fast'"}, {"if": "inputs.mode == '1'"})


def test_job_specific_contexts_are_not_proof_of_exclusivity():
    """`needs.*` resolves per job (a job that does not directly need `build`
    sees null), and `github.job` differs per job, so the same path text in two
    jobs' conditions need not be the same value."""
    ex = _load_scan_excl()._jobs_mutually_exclusive
    assert not ex({"if": "needs.build.outputs.flag == 'yes'"},
                  {"if": "needs.build.outputs.flag != 'yes'"})
    assert not ex({"if": "github.job == 'a'"}, {"if": "github.job == 'b'"})
    assert not ex({"if": "matrix.os == 'linux'"}, {"if": "matrix.os == 'mac'"})
    # Run-wide contexts still prove it.
    assert ex({"if": "inputs.mode == 'fast'"}, {"if": "inputs.mode == 'slow'"})
    assert ex({"if": "vars.MODE == 'a'"}, {"if": "vars.MODE != 'a'"})


def test_deeply_nested_condition_does_not_crash_the_scan():
    """A pathological `if:` (hundreds of nested parentheses) is 'cannot
    prove', never an uncaught RecursionError that kills the whole audit."""
    ex = _load_scan_excl()._jobs_mutually_exclusive
    deep = "(" * 2000 + "github.event_name == 'push'" + ")" * 2000
    assert not ex({"if": deep}, {"if": "github.event_name == 'pull_request'"})


def test_unicode_conditions_are_not_proof_of_exclusivity():
    # Actions uses .NET OrdinalIgnoreCase: both Greek sigma forms compare equal,
    # whereas Python lower() leaves final sigma distinct. Do not infer disjoint
    # jobs from a Unicode folding model that differs from the expression engine.
    ex = _load_scan_excl()._jobs_mutually_exclusive
    assert not ex({"if": "inputs.mode == 'Σ'"}, {"if": "inputs.mode == 'ς'"})
    assert not ex({"if": "inputs.mode == 'K'"}, {"if": "inputs.mode != 'K'"})


@pytest.mark.parametrize("fetch", [
    "curl -fsSL https://example.test/main/test-timings.json -o test-timings.json",
    'gh run download "$(gh run list --branch main --limit 1 --json databaseId '
    '--jq ".[0].databaseId")" --name test-timings',
    {"uses": "dawidd6/action-download-artifact@v8",
     "with": {"name": "test-timings", "workflow": "timings.yml", "branch": "main"}},
])
def test_each_shard_fetching_mutable_timings_warns(tmp_path, fetch):
    findings = _opt25_shard_timing_findings(tmp_path, fetch)
    assert len(findings) == 1, findings
    assert "pin one timing record" in findings[0]["fix_strategy"]
    assert findings[0]["runner_min_saving"] is None


@pytest.mark.parametrize("fetch", [
    "curl -fsSL https://example.test/" + "a" * 40 + "/test-timings.json",
    "curl -fsSL https://example.test/${{ needs.plan.outputs.sha }}/test-timings.json",
    "# curl -fsSL https://example.test/main/test-timings.json",
    "curl -fsSL https://example.test/main/fixture.json",
    "echo https://example.test/main/test-timings.json",
    {"uses": "actions/download-artifact@v4", "with": {"name": "latest-test-timings"}},
    {"uses": "dawidd6/action-download-artifact@v8",
     "with": {"name": "test-timings", "run_id": "${{ needs.plan.outputs.run_id }}"}},
])
def test_pinned_or_unrelated_shard_inputs_stay_quiet(tmp_path, fetch):
    assert _opt25_shard_timing_findings(tmp_path, fetch) == []


def test_mutable_timings_in_a_planner_are_only_resolved_once(tmp_path):
    assert _opt25_shard_timing_findings(
        tmp_path, "curl -fsSL https://example.test/main/test-timings.json", planner=True
    ) == []


def test_bun_default_sharding_warns(tmp_path):
    found = _opt25_shard_timing_findings(tmp_path, None, bun=True)
    assert len(found) == 1, found
    assert "default file assignment" in found[0]["evidence"]


def _opt25_shard_timing_findings(root, fetch, *, planner=False, bun=False):
    import yaml

    test = ("bun test --shard=${{ matrix.shard }}/2" if bun else
            "pytest --splits 2 --group ${{ matrix.shard }} --durations-path test-timings.json")
    shard = {"runs-on": "ubuntu-latest", "strategy": {"matrix": {"shard": [1, 2]}},
             "steps": [{"run": test}]}
    jobs = {"test": shard}
    if fetch:
        step = {"run": fetch} if isinstance(fetch, str) else fetch
        if planner:
            jobs["plan"] = {"runs-on": "ubuntu-latest", "steps": [step]}
            shard["needs"] = "plan"
        else:
            shard["steps"].insert(0, step)
    _write_workflow(root, "ci.yml", yaml.safe_dump({"on": "pull_request", "jobs": jobs}))
    return [f for f in _scan(root)["findings"] if f["pattern"] == "OPT25"]


def _opt25_timing_workflow(root, steps, *, matrix=None):
    import yaml

    job = {"runs-on": "ubuntu-latest",
           "strategy": {"matrix": matrix or {"shard": [1, 2]}},
           "steps": steps + [{"run": "pytest --splits 2 --group ${{ matrix.shard }}"}]}
    text = yaml.safe_dump({"on": "pull_request", "jobs": {"test": job}}, sort_keys=False)
    _write_workflow(root, "ci.yml", text)
    return text, [f for f in _scan(root)["findings"] if f["pattern"] == "OPT25"
                  and f.get("mutable_shard_timings_static")]


@pytest.mark.parametrize("steps,matrix", [
    # An include-only matrix still runs one leg per row.
    ([{"run": "curl -fsSL https://example.test/main/test-timings.json -o t.json"}],
     {"include": [{"shard": 1}, {"shard": 2}]}),
    # The repository is an expression; the revision is still the moving `main`.
    ([{"run": "curl -fsSLO https://raw.githubusercontent.com/"
              "${{ github.repository }}/main/test-timings.json"}], None),
    # pytest-split's default record name.
    ([{"run": "curl -fsSL -o .test_durations "
              "https://raw.githubusercontent.com/o/r/main/.test_durations"}], None),
    # A cache restored by prefix takes whichever entry is newest when the leg starts.
    ([{"uses": "actions/cache/restore@v4",
       "with": {"path": ".test_durations", "key": "durations-${{ github.sha }}",
                "restore-keys": "durations-"}}], None),
])
def test_moving_timing_records_in_every_leg_warn(tmp_path, steps, matrix):
    _text, found = _opt25_timing_workflow(tmp_path, steps, matrix=matrix)
    assert len(found) == 1, found


@pytest.mark.parametrize("steps", [
    # Only one leg fetches, so legs cannot disagree about the record.
    [{"run": "curl -fsSL https://example.test/main/test-timings.json -o t.json",
      "if": "matrix.shard == 1"}],
    # The timing word is a flag of the installed tool, not the fetched file.
    [{"run": "curl -fsSL https://example.test/main/tool.tgz -o tool.tgz && ./tool --timings"}],
    # Model weights from a moving revision are not a test timing record.
    [{"run": "curl -fsSL https://huggingface.co/m/resolve/main/weights.bin -o weights.bin"}],
    # An exact cache key without a prefix fallback restores one fixed entry.
    [{"uses": "actions/cache/restore@v4",
      "with": {"path": ".test_durations", "key": "durations-${{ hashFiles('x') }}"}}],
])
def test_fixed_or_unrelated_leg_fetches_stay_quiet(tmp_path, steps):
    _text, found = _opt25_timing_workflow(tmp_path, steps)
    assert found == [], found


def test_timing_download_warning_points_at_the_download_step(tmp_path):
    text, found = _opt25_timing_workflow(tmp_path, [
        {"uses": "actions/checkout@v4"},
        {"uses": "dawidd6/action-download-artifact@v8",
         "with": {"name": "test-timings", "workflow": "timings.yml", "branch": "main"}},
    ])
    assert len(found) == 1, found
    line = text.splitlines()[found[0]["line"] - 1]
    assert "dawidd6/action-download-artifact" in line, (found[0]["line"], line)


def test_timing_pin_warning_survives_when_its_job_is_a_drilled_pole(tmp_path):
    import blocking_path as bp

    _text, found = _opt25_timing_workflow(tmp_path, [
        {"run": "curl -fsSL https://example.test/main/test-timings.json -o t.json"}])
    assert len(found) == 1, found
    lines, shown, _cut = bp._also_noticed_block(
        found, "u", pole_jobs={("ci.yml", "test")})
    text = "\n".join(lines)
    assert shown == 1 and "pin one timing record" in text, text


@pytest.mark.parametrize("mutate,ok", [
    (lambda f: None, True),
    (lambda f: f.__setitem__("runner_min_saving", 0.0), False),
    (lambda f: f.__setitem__("wall_clock_p50_s", 12.0), False),
    (lambda f: f.pop("runner_min_unsized_reason"), False),
])
def test_verifier_holds_the_timing_pin_unsized(tmp_path, mutate, ok):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "vr_timing_pin", Path(__file__).with_name("verify_report.py"))
    vr = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = vr
    spec.loader.exec_module(vr)
    _text, found = _opt25_timing_workflow(tmp_path, [
        {"run": "curl -fsSL https://example.test/main/test-timings.json -o t.json"}])
    finding = dict(found[0])
    mutate(finding)
    path = tmp_path / "findings.json"
    path.write_text(json.dumps({"findings": [finding]}), encoding="utf-8")
    check = vr.check_wall_clock_runner_minute_effects("", path)
    assert check.ok is ok, check.detail
    if not ok:
        assert "timing pin" in check.detail, check.detail


@pytest.mark.parametrize("command", [
    "bun test --shard=${{ matrix.shard }}/2 --timings=.bun-test-timings.json",
    "bun test --shard ${{ matrix.shard }}/2 --timings .bun-test-timings.json",
])
def test_bun_shards_cut_by_recorded_timings_stay_quiet(tmp_path, command):
    import yaml

    job = {"runs-on": "ubuntu-latest", "strategy": {"matrix": {"shard": [1, 2]}},
           "steps": [{"run": command}]}
    _write_workflow(tmp_path, "ci.yml",
                    yaml.safe_dump({"on": "pull_request", "jobs": {"test": job}}))
    found = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT25"]
    assert found == [], found


@pytest.mark.parametrize(("runner", "command", "script", "expected"), [
    ("ubuntu-latest-4-cores", "bun test", None, "files"),
    ("ubuntu-latest-4-cores", "bun test --max-concurrency 4", None, "files"),
    ("ubuntu-latest-4-cores", "bun run test", "bun test", "files"),
    ("ubuntu-latest-4-cores", "npm test", "bun test", "files"),
    ("ubuntu-latest-4-cores", "pnpm test", "bun test", "files"),
    ("ubuntu-latest-4-cores", "yarn test", "bun test", "files"),
    ("ubuntu-latest-4-cores", "bun run test --parallel=4", "bun test", None),
    ("ubuntu-latest-4-cores", "bun test --parallel", None, None),
    ("ubuntu-latest-4-cores", "bun test --parallel=4", None, None),
    ("ubuntu-latest-4-cores", "bun test --parallel=${{ inputs.workers }}", None, None),
    ("ubuntu-latest-4-cores", "bun test ./src/one.test.ts", None, None),
    ("ubuntu-latest-2-cores", "bun test", None, None),
    ("[self-hosted, ubuntu-latest-4-cores]", "bun test", None, None),
    ("ubuntu-latest-4-cores", "bun run --filter '*' test", None, "workspace"),
    ("ubuntu-latest-4-cores", "bun run --parallel --filter '*' test", None, None),
    ("ubuntu-latest-4-cores", "bun run --filter '*' build", None, None),
])
def test_opt88_bun_concurrency(tmp_path, runner, command, script, expected):
    _write_workflow(tmp_path, "ci.yml", f"""
on: pull_request
jobs:
  tests:
    runs-on: {runner}
    steps:
      - run: {command}
""")
    if script:
        (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": script}}))
    finding = _finding(_scan(tmp_path), "OPT88")
    if expected is None:
        assert finding is None
        return
    assert finding is not None, f"expected an uncredited Bun {expected} observation"
    assert finding["bun_concurrency"] == expected
    assert "share state, files, ports or external keys" in finding["evidence"]
    assert not re.search(r"#\d", finding["evidence"]), finding["evidence"]
    assert "not measured" in finding["runner_min_unsized_reason"]
    assert finding.get("runner_min_saving") is None
    assert not finding.get("wall_clock_p50_s")


@pytest.mark.parametrize("condition", ["false", "${{ false }}"])
def test_opt88_bun_skips_a_disabled_step(tmp_path, condition):
    _write_workflow(tmp_path, "ci.yml", f"""
on: pull_request
jobs:
  tests:
    runs-on: ubuntu-latest-4-cores
    steps:
      - if: {condition}
        run: bun test
""")
    assert _finding(_scan(tmp_path), "OPT88") is None


@pytest.mark.parametrize(("event", "interval", "disabled", "fires"), [
    ("pull_request", "10s", "", True),
    ("pull_request", "5000ms", "", True),
    ("pull_request", "4999ms", "", False),
    ("pull_request", "1s", "", False),
    ("pull_request", "${{ vars.HEALTH_INTERVAL }}", "", False),
    ("pull_request", "10s", " --no-healthcheck", False),
    ("push", "10s", "", False),
])
def test_opt17_detects_literal_service_poll_intervals(tmp_path, event, interval, disabled, fires):
    _write_workflow(tmp_path, "ci.yml", f"""
on: {event}
jobs:
  test:
    runs-on: ubuntu-latest
    services:
      db:
        image: postgres:16
        options: --health-cmd "pg_isready" --health-interval={interval}{disabled}
    steps:
      - run: make test
""")
    hits = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT17"]
    assert bool(hits) is fires, "expected OPT17 for the slow service health interval"
    if fires:
        assert hits[0]["opt17_health_interval"]["source"] == "actions"


@pytest.mark.parametrize(("interval", "flags", "disabled", "fires"), [
    ("10s", "--wait", "", True),
    ("1s", "--wait", "", False),
    ("1m30s", "--wait", "", True),
    ("10s", "-d", "", False),
    ("10s", "--wait", "      disable: true\n", False),
    ("10s", "--wait", "NONE", False),
])
def test_opt17_reads_the_healthcheck_used_by_compose_wait(
        tmp_path, interval, flags, disabled, fires):
    probe = "[NONE]" if disabled == "NONE" else '["CMD", "pg_isready"]'
    disabled = "" if disabled == "NONE" else disabled
    (tmp_path / "compose.yaml").write_text(f"""
services:
  db:
    image: postgres:16
    healthcheck:
      test: {probe}
      interval: {interval}
{disabled}
  unrelated:
    image: redis
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 20s
""")
    _write_workflow(tmp_path, "ci.yml", f"""
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: docker compose up {flags} db
""")
    hits = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT17"]
    assert bool(hits) is fires, "expected OPT17 for the selected Compose healthcheck"
    if fires:
        assert hits[0]["opt17_health_interval"]["source"] == "compose"


@pytest.mark.parametrize("prelude", [
    "cd integration",
    "pushd integration",
    "cd integration && make prepare",
])
def test_opt17_compose_wait_after_a_directory_change_stays_quiet(tmp_path, prelude):
    # The step leaves the working directory before `up --wait`, so the root
    # compose.yaml (10s) is not the file Compose reads; integration/compose.yaml
    # (1s) is. Reading the root file would flag an interval the job never uses.
    for where, interval in ((tmp_path, "10s"), (tmp_path / "integration", "1s")):
        where.mkdir(exist_ok=True)
        (where / "compose.yaml").write_text(f"""
services:
  db:
    image: postgres:16
    healthcheck:
      test: ["CMD", "pg_isready"]
      interval: {interval}
""")
    _write_workflow(tmp_path, "ci.yml", f"""
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: |
          {prelude}
          docker compose up --wait db
""")
    hits = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT17"]
    assert hits == [], "OPT17 read a Compose file the step had already left"


def test_opt17_interval_without_a_probe_command_stays_quiet(tmp_path):
    # postgres and redis ship no image HEALTHCHECK. An interval with no
    # probe command schedules nothing, so there is no slow probe to report.
    (tmp_path / "compose.yaml").write_text("""
services:
  db:
    image: postgres:16
    healthcheck:
      interval: 10s
""")
    _write_workflow(tmp_path, "ci.yml", """
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    services:
      cache:
        image: redis:7
        options: --health-interval 10s --health-retries 5
    steps:
      - run: docker compose up --wait db
""")
    hits = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT17"]
    assert hits == [], "OPT17 reported a health interval with no probe command"


@pytest.mark.parametrize("variant", [
    "control", "compose-file-env", "dotenv", "override-file", "profiled-service",
    "repeated-interval",
])
def test_opt17_withholds_compose_and_service_inputs_it_cannot_resolve(tmp_path, variant):
    # Each variant leaves Compose or Docker free to use a value the file does
    # not show, so only the control may fire.
    profiles = "    profiles: [db]\n" if variant == "profiled-service" else ""
    (tmp_path / "compose.yaml").write_text(f"""
services:
  db:
    image: postgres:16
{profiles}    healthcheck:
      test: ["CMD", "pg_isready"]
      interval: 10s
""")
    if variant == "dotenv":
        (tmp_path / ".env").write_text("COMPOSE_FILE=other.yaml\n")
    if variant == "override-file":
        (tmp_path / "compose.override.yaml").write_text(
            "services:\n  db:\n    healthcheck:\n      interval: 1s\n")
    env = ("    env:\n      COMPOSE_FILE: other.yaml\n"
           if variant == "compose-file-env" else "")
    second = " --health-interval 1s" if variant == "repeated-interval" else ""
    _write_workflow(tmp_path, "ci.yml", f"""
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
{env}    services:
      cache:
        image: redis:7
        options: --health-cmd "redis-cli ping" --health-interval 10s{second}
    steps:
      - run: docker compose up --wait
""")
    hits = [f for f in _scan(tmp_path)["findings"] if f["pattern"] == "OPT17"]
    sources = sorted(f["opt17_health_interval"]["source"] for f in hits)
    expected = {
        "control": ["actions", "compose"],
        "repeated-interval": ["compose"],
    }.get(variant, ["actions"])
    assert sources == expected, f"OPT17 used an input it cannot resolve: {variant}"
