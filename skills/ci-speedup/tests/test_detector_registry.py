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
