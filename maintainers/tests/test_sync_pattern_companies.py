"""The pattern → company mapping and everything generated from it stay in step.

`skills/ci-speedup/references/pattern-companies.json` is copied from the CI
Playbooks site, and `maintainers/scripts/sync_pattern_companies.py` derives the
README's playbook-teams section and its logos. A hand edit to either, or a JSON
update without re-running the sync, fails here.
"""
from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "maintainers" / "scripts"))
import sync_pattern_companies as spc  # noqa: E402


@pytest.fixture(scope="module")
def data() -> dict:
    return json.loads(spc.DATA.read_text(encoding="utf-8"))


def test_committed_mapping_is_valid(data):
    spc.validate(data)
    assert len(data["playbooks"]) >= 10 and len(data["patterns"]) >= 50


def test_every_generated_file_is_current():
    assert spc.check() == []


def test_check_notices_a_stale_readme(monkeypatch, tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text(spc.README.read_text(encoding="utf-8").replace("Built on what", "Built from what"),
                      encoding="utf-8")
    monkeypatch.setattr(spc, "README", readme)
    assert "README.md" in spc.check()


def _logos_copy(monkeypatch, tmp_path) -> Path:
    logos = tmp_path / "logos"
    logos.mkdir()
    for f in spc.LOGOS.iterdir():
        (logos / f.name).write_bytes(f.read_bytes())
    monkeypatch.setattr(spc, "LOGOS", logos)
    monkeypatch.setattr(spc, "LOGO_MANIFEST", logos / "manifest.json")
    return logos


def test_check_notices_a_swapped_logo(monkeypatch, tmp_path):
    # Same file name, another company's artwork: a filename check would pass.
    logos = _logos_copy(monkeypatch, tmp_path)
    (logos / "linear-light.svg").write_bytes((logos / "openai-light.svg").read_bytes())
    assert any(s.endswith("linear-light.svg") for s in spc.check())


def test_check_notices_a_logo_source_that_moved(monkeypatch, tmp_path, data):
    # The JSON points a playbook at another logo and nobody re-ran the sync.
    _logos_copy(monkeypatch, tmp_path)
    moved = copy.deepcopy(data)
    pb = next(p for p in moved["playbooks"] if p["slug"] == "linear")
    pb["logo"]["url"] = pb["logo"]["url"].rsplit("/", 1)[0] + "/linear-wordmark.svg"
    path = tmp_path / "pattern-companies.json"
    path.write_text(json.dumps(moved), encoding="utf-8")
    monkeypatch.setattr(spc, "DATA", path)
    stale = spc.check()
    assert any(s.endswith("linear-light.svg") for s in stale)
    assert any(s.endswith("linear-dark.svg") for s in stale)


def test_check_notices_an_extra_logo(monkeypatch, tmp_path):
    logos = _logos_copy(monkeypatch, tmp_path)
    (logos / "acme-light.svg").write_text("<svg/>", encoding="utf-8")
    assert any(s.endswith("acme-light.svg") for s in spc.check())


def test_readme_pairs_no_technique_with_a_headline(data):
    # A playbook's headline result need not come from its lead technique, so
    # the README row carries the headline alone.
    readme = spc.README.read_text(encoding="utf-8")
    for pb in data["playbooks"]:
        row = next(l for l in readme.splitlines() if f"]({pb['playbook']})" in l)
        assert pb["technique"] not in row, pb["slug"]


def test_readme_names_every_playbook_and_its_logo(data):
    readme = spc.README.read_text(encoding="utf-8")
    for pb in data["playbooks"]:
        assert f"]({pb['playbook']})" in readme, pb["slug"]
        if pb.get("logo"):
            for scheme in ("light", "dark"):
                assert f"docs/assets/playbook-logos/{pb['slug']}-{scheme}.svg" in readme


def test_logos_are_single_colour_svgs(data):
    for pb in data["playbooks"]:
        if not pb.get("logo"):
            continue
        for scheme, colour in (("light", spc.INK_LIGHT), ("dark", spc.INK_DARK)):
            svg = (spc.LOGOS / f"{pb['slug']}-{scheme}.svg").read_text(encoding="utf-8")
            outside_masks = re.sub(r"<mask\b.*?</mask>", "", svg, flags=re.S)
            colours = set(re.findall(r'(?:fill|stroke)="(#[0-9a-fA-F]{3,6})"', outside_masks))
            assert colours <= {colour}, (pb["slug"], scheme, colours)


def test_logo_heights_are_close_to_the_median():
    heights = spc.logo_heights(json.loads(spc.DATA.read_text(encoding="utf-8"))["playbooks"])
    assert heights and all(12 <= h <= 28 for h in heights.values()), heights


# --- the validator rejects what would mislead a reader ------------------------

def _first_row(d: dict) -> dict:
    return next(iter(d["patterns"].values()))[0]


def test_a_result_on_a_non_result_tier_is_refused(data):
    bad = copy.deepcopy(data)
    row = _first_row(bad)
    row["evidenceTier"], row["result"] = "Estimate", "About 40% faster."
    with pytest.raises(spc.SyncError, match="carries a result"):
        spc.validate(bad)


def test_an_unknown_pattern_is_refused(data):
    bad = copy.deepcopy(data)
    bad["patterns"]["OPT99999"] = bad["patterns"].pop(next(iter(bad["patterns"])))
    with pytest.raises(spc.SyncError):
        spc.validate(bad)


@pytest.mark.parametrize("field,value", [
    ("technique", "https://example.invalid/techniques/x"),
    ("source", "javascript:alert(1)"),
    ("source", "https://github.com/acme"),
    ("title", "Shard <script>"),
])
def test_untrusted_shapes_are_refused(data, field, value):
    bad = copy.deepcopy(data)
    _first_row(bad)[field] = value
    with pytest.raises(spc.SyncError):
        spc.validate(bad)
