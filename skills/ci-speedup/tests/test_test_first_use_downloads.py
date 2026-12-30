"""OPT133 uses test source and the matching test step's captured output."""
import pytest

from test_app_rebuild_per_test import _replay
from test_e2e_fixture_set import FIXTURE_ROOT

_SOURCE = """import duckdb

def test_parquet():
    duckdb.sql("INSTALL httpfs")
    duckdb.sql("LOAD httpfs")
"""
_TIMEOUT = 'IOException: Failed to download extension "httpfs" (ERROR Failed to read connection)'
_WORKFLOW = (FIXTURE_ROOT / "serial-chain/workflows/ci.yml").read_text()


def _run(tmp_path, monkeypatch, *output, source=_SOURCE, prefix="", container="",
         command="pytest -q", file="tests/test_remote.py", extra=None):
    workflow = _WORKFLOW.replace("      - run: make test-32", prefix + f"      - run: {command}")
    if container:
        workflow = workflow.replace("  t32:\n", f"  t32:\n    container: {container}\n")
    _, report, doc = _replay(
        tmp_path, monkeypatch, steps=[(command, list(output))],
        layout={file: source, "workflows/ci.yml": workflow, **(extra or {})},
    )
    return [f for f in doc["findings"] if f["fix_strategy"] == "cache-first-use-test-download"], report


def test_download_failure_names_the_matching_extension_and_cache_folder(tmp_path, monkeypatch):
    findings, report = _run(tmp_path, monkeypatch, _TIMEOUT)
    assert len(findings) == 1, "OPT133 should confirm the test's own extension download from its log"
    assert "httpfs" in report and "~/.duckdb/extensions" in report
    assert findings[0]["runner_min_saving"] is None
    assert "download failure" in report


def test_source_alone_is_only_an_unsized_lead(tmp_path, monkeypatch):
    findings, report = _run(tmp_path, monkeypatch, "1 passed in 0.2s")
    assert len(findings) == 1, "OPT133 should surface the static first-use download as an unsized check"
    assert findings[0]["runner_min_saving"] is None
    assert findings[0]["wall_clock_p50_s"] is None
    assert "no captured download or download failure for it" in report


@pytest.mark.parametrize("source,prefix,container", [
    (_SOURCE.replace('    duckdb.sql("INSTALL httpfs")\n', ""), "", ""),
    (_SOURCE, "      - uses: actions/cache@v4\n        with: {path: ~/.duckdb/extensions, key: extension}\n", ""),
    (_SOURCE, "", "workspace-ci:preloaded"),
])
def test_no_install_or_existing_cache_stays_quiet(tmp_path, monkeypatch, source, prefix, container):
    findings, _ = _run(tmp_path, monkeypatch, "1 passed in 0.2s", source=source, prefix=prefix, container=container)
    assert findings == []



_JS_DUCKDB = """import duckdb from 'duckdb';
const db = new duckdb.Database(':memory:');
beforeAll(async () => {
  await db.run('INSTALL httpfs');
  await db.run('LOAD httpfs');
});
"""

_JS_MONGO = """import { MongoMemoryServer } from 'mongodb-memory-server';
beforeAll(async () => {
  await MongoMemoryServer.create({ binary: { version: '7.0.14' } });
});
"""


@pytest.mark.parametrize("source,line,asset,folder", [
    (_JS_DUCKDB, _TIMEOUT, "httpfs", "~/.duckdb/extensions"),
    (_JS_MONGO, 'Downloading MongoDB "7.0.14": 100% (84mb / 84mb)',
     "7.0.14", "~/.cache/mongodb-binaries"),
])
def test_native_js_downloads_show_the_observed_asset(tmp_path, monkeypatch, source, line, asset, folder):
    findings, report = _run(tmp_path, monkeypatch, line, source=source,
                            command="pnpm test", file="tests/remote.test.ts",
                            extra={"package.json": '{"scripts":{"test":"vitest run"}}'})
    assert len(findings) == 1, "a matching native test download should produce OPT133"
    assert asset in report and folder in report and "test step logged" in report
    assert findings[0]["runner_min_saving"] is None


def test_unrelated_mongo_version_does_not_confirm_a_download(tmp_path, monkeypatch):
    findings, report = _run(
        tmp_path, monkeypatch, 'Downloading MongoDB "8.0.1": 100% (84mb / 84mb)',
        source=_JS_MONGO, command="pnpm vitest run", file="tests/remote.test.ts")
    assert len(findings) == 1
    assert "no captured download or download failure for it" in report


def test_duration_needs_one_complete_native_download():
    from detectors.opt133_test_downloads import _transfer

    progress = ['Downloading MongoDB "7.0.14": 0% (0mb / 84mb)',
                'Downloading MongoDB "7.0.14": 100% (84mb / 84mb)']
    captured = [f"2026-12-30T21:00:{seconds:02d}Z {line}"
                for seconds, line in zip((0, 17), progress)]
    folder = "~/.cache/mongodb-binaries"
    assert _transfer(progress, captured, folder, "7.0.14") == ("download", 17)
    assert _transfer(progress[1:], captured[1:], folder, "7.0.14") == ("download", None)
    assert _transfer(progress * 2, captured * 2, folder, "7.0.14") == ("download", None)
