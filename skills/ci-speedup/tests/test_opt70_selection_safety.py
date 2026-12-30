"""Contract for the test-selector qualification linked from OPT70."""
from pathlib import Path

import pytest

import blocking_path as bp

_REFERENCES = Path(__file__).resolve().parents[1] / "references"
_REFERENCE = "test-selection-safety.md"


@pytest.mark.parametrize("leaf", [None, {"fix_key": "playwright-parallel"}],
                         ids=["structural-only", "with-log-finding"])
def test_opt70_handoff_links_the_selection_safety_reference(leaf):
    pole = {"workflow_file": ".github/workflows/test.yml", "check": "test", "p50_s": 120.0}
    context = (leaf, pole, [], None, "fixture/repo", None, 12, 12)
    prompt = bp._build_agent_prompt(*context, structural=[{"pattern": "OPT70"}])

    assert _REFERENCE in prompt
    assert _REFERENCE not in bp._build_agent_prompt(*context, structural=[{"pattern": "OPT72"}])


def test_opt70_selection_safety_reference_pins_rollout_rules():
    reference = _REFERENCES / _REFERENCE
    assert reference.is_file(), "OPT70 needs a shipped selector qualification reference"
    recipe = next((_REFERENCES / "patterns").glob("opt70-*.md")).read_text(encoding="utf-8")
    catalog = (_REFERENCES / "optimization-patterns.md").read_text(encoding="utf-8")
    assert _REFERENCE in recipe and _REFERENCE in catalog

    text = " ".join(reference.read_text(encoding="utf-8").split())
    for rule in (
        "old path for a deletion",
        "both paths for a rename",
        "ownership on the base side",
        "An empty plan still publishes the required check result",
        "3 ÷ N",
        "full-run switch",
        "selection rules' version",
        "shadow mode",
    ):
        assert rule in text
