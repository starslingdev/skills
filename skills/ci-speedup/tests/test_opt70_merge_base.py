"""OPT70's checkout guidance keeps cheap history and fail-closed selection together."""
from pathlib import Path

import pytest

import blocking_path as bp

_PATTERN = (Path(__file__).resolve().parents[1] / "references/patterns"
            / "opt70-scope-build-test-to-changed.md")


_CHECKOUT_RECIPE = _PATTERN.with_name("opt28-full-git-history-checkout.md")


def _assert_history_guidance(text):
    text = " ".join(text.split())
    shallow = text.find("fetch-depth: 2")
    blobless = text.find("blob:none")
    deepen = text.find("--deepen")
    full = text.find("fetch-depth: 0")
    assert 0 <= shallow < blobless < deepen < full, "lead with the safe two-commit checkout"
    for required in (
        "git diff --name-only HEAD^1 HEAD",
        "pull_request",
        "default merge commit",
        "head.sha",
        "exactly two parents",
        "explicit pair of commits",
        "stacked PR",
        "older history",
        "rename",
        "lockfile change",
        "base branch has moved",
    ):
        assert required in text
    assert "PR head" in text and "target branch" in text
    assert "git merge-base" in text
    assert "Keep the existing checkout" in text
    assert "Never switch the tested ref" in text
    assert "fetch-depth: 1" in text
    assert "fail the job or run the full suite" in text
    assert "never select nothing" in text


@pytest.mark.parametrize("pattern,heading", [(_PATTERN, "**Fix recipe**:"),
                                             (_CHECKOUT_RECIPE, "**Fix**:")])
def test_checkout_recipes_prefer_two_commits_when_eligible(pattern, heading):
    recipe = pattern.read_text(encoding="utf-8").split(heading, 1)[1]
    _assert_history_guidance(recipe)


@pytest.mark.parametrize("leaf", [None, {"fix_key": "playwright-parallel"}],
                         ids=["structural-only", "with-log-finding"])
def test_opt70_handoff_prefers_two_commits_when_eligible(leaf):
    pole = {"workflow_file": ".github/workflows/test.yml", "check": "test", "p50_s": 120.0}
    context = (leaf, pole, [], None, "fixture/repo", None, 12, 12)
    prompt = bp._build_agent_prompt(*context, structural=[{"pattern": "OPT70"}])
    _assert_history_guidance(prompt)

    other = bp._build_agent_prompt(*context, structural=[{"pattern": "OPT72"}])
    assert "blob:none" not in other
