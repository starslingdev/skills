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


def test_an_absolute_hosted_home_cache_covers_the_duckdb_extensions(tmp_path, monkeypatch):
    home = "/".join(("", "home", "runner"))
    prefix = (
        "      - uses: actions/cache/restore@v4\n"
        f"        with: {{path: {home}/.duckdb/extensions, key: extension}}\n")
    findings, _ = _run(tmp_path, monkeypatch, _TIMEOUT, prefix=prefix)
    assert findings == [], "the Ubuntu runner's absolute cache path covers the home directory"


def test_cache_save_is_not_a_restore(tmp_path, monkeypatch):
    prefix = (
        "      - uses: actions/cache/save@v4\n"
        "        with: {path: ~/.duckdb/extensions, key: extension}\n")
    findings, _ = _run(tmp_path, monkeypatch, _TIMEOUT, prefix=prefix)
    assert len(findings) == 1, "saving a path does not restore the downloaded files"


def test_a_duckdb_extension_directory_override_withholds_default_cache_advice(tmp_path, monkeypatch):
    source = _SOURCE.replace('    duckdb.sql("INSTALL httpfs")',
                             '    duckdb.sql("SET extension_directory = \'/tmp/extensions\'")\n'
                             '    duckdb.sql("INSTALL httpfs")')
    findings, _ = _run(tmp_path, monkeypatch, _TIMEOUT, source=source)
    assert findings == [], "a source-level storage override makes the default folder unproven"


def test_github_transfer_timestamps_are_normalized_for_python_floor(monkeypatch):
    from datetime import datetime

    import blocking_path
    from detectors import opt133_test_downloads as detector

    class FloorDatetime(datetime):
        @classmethod
        def fromisoformat(cls, value):
            if value.endswith("Z") or ".0000000" in value:
                raise ValueError("Python 3.9 datetime requires an offset and at most six fractional digits")
            return super().fromisoformat(value)

    # Exercise the detector's direct datetime lookup as if Python 3.9 were in use.
    monkeypatch.setattr(detector, "datetime", FloorDatetime, raising=False)
    monkeypatch.setattr(blocking_path, "datetime", FloorDatetime)
    progress = ['Downloading MongoDB "7.0.14": 0% (0mb / 84mb)',
                'Downloading MongoDB "7.0.14": 100% (84mb / 84mb)']
    captured = [f"2026-12-30T21:00:{seconds:02d}.0000000Z {line}"
                for seconds, line in zip((0, 17), progress)]
    assert detector._transfer(progress, captured, "~/.cache/mongodb-binaries", "7.0.14") == (
        "download", 17)


def test_duckdb_source_lead_names_the_test_file_and_line(tmp_path, monkeypatch):
    _, report = _run(tmp_path, monkeypatch, "1 passed in 0.2s")
    assert "tests/test_remote.py:4" in report, "show where the test requests the file"
    assert "BEGIN UNTRUSTED LOG CONTENT" in report


def test_duckdb_download_preserves_the_app_fixture_observation(tmp_path, monkeypatch):
    from test_app_rebuild_per_test import _LEAD

    _, report, _ = _replay(
        tmp_path, monkeypatch, steps=[("pytest -q", [
            _TIMEOUT, "============================== 6 passed in 30.00s ==============================",
        ])],
        layout={"conftest.py": _LEAD, "tests/test_remote.py": _SOURCE},
    )
    assert "Catalog observation - OPT133" in report
    assert "Catalog observation - OPT119" in report, "the download observation must not hide the app fixture"


def test_later_js_step_still_gets_a_download_observation(tmp_path, monkeypatch):
    _, report, doc = _replay(
        tmp_path, monkeypatch,
        steps=[("pytest -q", ["1 passed in 0.2s"]),
               ("pnpm vitest run", ['Downloading MongoDB "7.0.14": 100% (84mb / 84mb)'])],
        layout={"tests/test_remote.py": _SOURCE, "tests/remote.test.ts": _JS_MONGO},
    )
    matching = [finding for finding in doc["findings"] if finding["pattern"] == "OPT133"]
    assert len(matching) == 2, "discover downloads in both declared test steps"
    assert "7.0.14" in report and "httpfs" in report


def test_confirmed_later_download_replaces_the_source_only_lead(tmp_path, monkeypatch):
    _, report, doc = _replay(
        tmp_path, monkeypatch,
        steps=[("pytest -q", ["1 passed in 0.2s"]),
               ("python -m pytest -q", [_TIMEOUT])],
        layout={"tests/test_remote.py": _SOURCE},
    )
    matching = [finding for finding in doc["findings"] if finding["pattern"] == "OPT133"]
    assert len(matching) == 1
    assert "test step logged a download failure" in matching[0]["evidence"], "choose the later runtime proof"
    assert "no captured download or download failure for it" not in report


@pytest.mark.parametrize("source,command,file", [
    ("# SET extension_directory changes where extensions are stored.\n" + _SOURCE,
     "pytest -q", "tests/test_remote.py"),
    ("// SET extension_directory changes where extensions are stored.\n" + _JS_DUCKDB,
     "pnpm vitest run", "tests/remote.test.ts"),
])
def test_comments_do_not_hide_a_real_download(tmp_path, monkeypatch, source, command, file):
    findings, report = _run(tmp_path, monkeypatch, _TIMEOUT, source=source,
                            command=command, file=file)
    assert len(findings) == 1, "a comment about storage must not hide an observed download"
    assert "download failure" in report
