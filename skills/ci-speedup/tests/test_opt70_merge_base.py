"""OPT70's checkout guidance keeps cheap history and fail-closed selection together."""
import os
from pathlib import Path
import subprocess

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
        "git diff --no-renames --name-only HEAD^1 HEAD",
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



def test_two_commit_diff_includes_both_rename_paths(tmp_path, monkeypatch):
    global_config = tmp_path / "global.gitconfig"
    global_config.write_text("[commit]\n    gpgsign = true\n[gpg]\n    program = false\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, env=env, check=True,
                              text=True, capture_output=True).stdout

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "diff.renames", "true")
    (tmp_path / "old.py").write_text("def related():\n    pass\n")
    git("add", "old.py")
    git("commit", "-qm", "base")
    git("switch", "-qc", "feature")
    git("mv", "old.py", "new.py")
    git("commit", "-qm", "rename")
    git("switch", "-q", "main")
    git("merge", "--no-ff", "-qm", "synthetic PR merge", "feature")

    recipe = _PATTERN.read_text(encoding="utf-8").split("**Fix recipe**:", 1)[1]
    command = next(part for part in recipe.split("`") if part.startswith("git diff --"))
    assert git(*command.split()[1:]).splitlines() == ["new.py", "old.py"]
