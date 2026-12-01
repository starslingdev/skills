"""Ownership and dispatch for individually registered ci-speedup detectors."""

from pathlib import Path

import pytest

import blocking_path
import collect_runs
import scan
from detectors import CollectedRuns, Pattern, append_collected_findings


def test_opt23_has_one_owner_and_drives_scan_and_sizing():
    assert "OPT23" in scan._REGISTERED_PATTERNS
    record = scan._REGISTERED_PATTERNS["OPT23"]
    assert "OPT23" not in scan._LEGACY_DETECTORS
    assert "OPT23" not in collect_runs._LEGACY_SIZING
    assert scan._DETECTORS["OPT23"] is record.detect
    assert collect_runs._SIZING["OPT23"] == record.sizing
    assert "OPT23" not in scan._ABSENCE_STEP_PATTERNS


def test_catalog_registers_every_pattern_exactly_once():
    catalog = Path(scan.__file__).parents[1] / "references" / "patterns"
    ids = {pattern.pattern for pattern in scan.load_catalog(catalog)}
    scan.validate_pattern_ownership(ids)
    with pytest.raises(ValueError, match="OPT23.*both"):
        scan.validate_pattern_ownership(ids, legacy=scan._LEGACY_PATTERN_IDS | {"OPT23"})
    with pytest.raises(ValueError, match="OPT900.*neither"):
        scan.validate_pattern_ownership(ids | {"OPT900"})


def test_registry_rejects_duplicate_fix_key():
    with pytest.raises(ValueError, match="same-key"):
        blocking_path._with_registered_fixes(
            {"same-key": {}}, {"same-key": {"cause": "duplicated"}})


def test_collected_patterns_get_ids_from_the_current_findings():
    def results(context):
        assert context.volumes == {"ci.yml": 30}
        return [{"workflow_file": "ci.yml", "evidence": "observed"}]

    records = {
        "OPT900": Pattern("OPT900", "measured", results),
        "OPT901": Pattern("OPT901", "log", results),
    }
    args = (None, {}, {}, {}, {"ci.yml": 30}, ())
    rows = [{"id": "f9"}, {"id": "unrelated"}, {"id": "f2"}]
    append_collected_findings(rows, CollectedRuns(*args, ()), records=records)
    assert [(finding["pattern"], finding["id"]) for finding in rows[3:]] == [("OPT900", "f10")]
    append_collected_findings(rows, CollectedRuns(*args, ({"path": "log"},)), records=records)
    assert [(finding["pattern"], finding["id"]) for finding in rows[4:]] == [
        ("OPT900", "f11"), ("OPT901", "f12")]


def test_scan_cli_shares_one_module_with_its_detector_modules(tmp_path):
    """`python3 scan.py` must not load a second copy of the scanner.

    Detector modules import scanner primitives with `from scan import ...`.
    When scan.py runs as a script it is `__main__`, so without an alias
    that import executes scan.py again and the detector reads a copy whose
    run-time globals the CLI never set.
    """
    import subprocess
    import sys

    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        "on: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
        "    strategy:\n      max-parallel: 1\n      matrix:\n        n: [1, 2]\n"
        "    steps:\n      - run: echo ok\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-X", "importtime", str(Path(scan.__file__)), "--root", str(tmp_path)],
        capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert '"OPT23"' in proc.stdout
    reimports = [line for line in proc.stderr.splitlines()
                 if line.startswith("import time:") and line.rsplit("|", 1)[-1].strip() == "scan"]
    assert not reimports, reimports


def test_every_scanner_record_is_reachable_from_the_static_pass():
    """The per-file pass dispatches only catalog entries of class `static`.

    A `static` or `per-file` record whose catalog entry has another class
    would never run, and every other test would stay green.
    """
    catalog = scan.load_catalog(Path(scan.__file__).parents[1] / "references" / "patterns")
    scan.validate_registered_dispatch(catalog)
    from dataclasses import replace

    structural = [replace(entry, finding_class="structural") if entry.pattern == "OPT23"
                  else entry for entry in catalog]
    with pytest.raises(ValueError, match="OPT23.*static"):
        scan.validate_registered_dispatch(structural)
