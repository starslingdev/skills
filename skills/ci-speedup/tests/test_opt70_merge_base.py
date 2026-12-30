"""OPT70's checkout guidance keeps cheap history and fail-closed selection together."""
from pathlib import Path

import pytest

import blocking_path as bp

_PATTERN = (Path(__file__).resolve().parents[1] / "references/patterns"
            / "opt70-scope-build-test-to-changed.md")


def _assert_history_guidance(text):
    text = " ".join(text.split())
    blobless = text.find("blob:none")
    deepen = text.find("--deepen")
    full = text.find("fetch-depth: 0")
    assert 0 <= blobless < deepen < full, "lead with blobless history, then deepen, then fall back"
    assert "PR head" in text and "target branch" in text
    assert "git merge-base" in text
    assert "Keep the existing checkout" in text
    assert "Never switch the tested ref" in text
    assert "fetch-depth: 1" in text
    assert "fail the job or run the full suite" in text
    assert "never select nothing" in text


def test_opt70_recipe_prefers_blobless_then_deepens_before_full_history():
    recipe = _PATTERN.read_text(encoding="utf-8").split("**Fix recipe**:", 1)[1]
    _assert_history_guidance(recipe)


@pytest.mark.parametrize("leaf", [None, {"fix_key": "playwright-parallel"}],
                         ids=["structural-only", "with-log-finding"])
def test_opt70_handoff_prefers_blobless_then_deepens_before_full_history(leaf):
    pole = {"workflow_file": ".github/workflows/test.yml", "check": "test", "p50_s": 120.0}
    context = (leaf, pole, [], None, "fixture/repo", None, 12, 12)
    prompt = bp._build_agent_prompt(*context, structural=[{"pattern": "OPT70"}])
    _assert_history_guidance(prompt)

    other = bp._build_agent_prompt(*context, structural=[{"pattern": "OPT72"}])
    assert "blob:none" not in other
