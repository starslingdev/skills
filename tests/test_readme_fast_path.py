"""A pull request that changes only README.md runs the README's own tests, not the suite.

The decision is a step inside each suite job (`.github/scripts/readme_only_tests.sh`), not a
job in front of them: a separate job would delay every other pull request to speed up a rare
one. The required `test` verdict is therefore unchanged. It still needs a suite job that ran
and passed.

The narrowing must fail toward the full suite. These tests run the real script against real
git merges, and pin that the merge queue and pushes to main always get everything.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

_REPO = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO / ".github" / "scripts" / "readme_only_tests.sh"
_LIST = _REPO / "tests" / "readme_tests.txt"
_JOBS = ("test-self", "test-fork")

sys.path.insert(0, str(_REPO))


def _listed() -> list[str]:
    return _LIST.read_text(encoding="utf-8").split()


def _git(repo: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                   check=True, capture_output=True, env=env)


def _merge(tmp_path: Path, change) -> Path:
    """A PR test-merge commit whose first parent moved on after the PR branched."""
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "docs").mkdir()
    for rel in ("README.md", "docs/README.md", "SKILL.md", "engine.py"):
        (repo / rel).write_text("base\n", encoding="utf-8")
    (repo / "tests" / "readme_tests.txt").write_text(_LIST.read_text(encoding="utf-8"),
                                                     encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "README.md", "docs", "SKILL.md", "engine.py", "tests")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-qb", "pr")
    change(repo)
    _git(repo, "add", "--all")
    _git(repo, "commit", "-qm", "pr")
    _git(repo, "checkout", "-q", "main")
    (repo / "unrelated.py").write_text("main moved on\n", encoding="utf-8")
    _git(repo, "add", "unrelated.py")
    _git(repo, "commit", "-qm", "main moves")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "pr")
    return repo


def _scope(repo: Path, event: str = "pull_request") -> list[str]:
    out = repo.parent / "output"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(EVENT_NAME=event, GITHUB_OUTPUT=str(out))
    subprocess.run(["bash", str(_SCRIPT)], cwd=repo, env=env, check=True, capture_output=True)
    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and lines[0].startswith("tests="), lines
    return lines[0][len("tests="):].split()


def _write(*paths: str):
    def change(repo: Path) -> None:
        for rel in paths:
            (repo / rel).write_text("changed\n", encoding="utf-8")
    return change


def test_a_readme_only_pull_request_runs_the_readme_tests(tmp_path):
    assert _scope(_merge(tmp_path, _write("README.md"))) == _listed()


@pytest.mark.parametrize("change", [
    _write("README.md", "engine.py"),
    _write("engine.py"),
    _write("SKILL.md"),          # Markdown, but it is the product
    _write("docs/README.md"),    # a README, but not the front page
    lambda repo: (repo / "engine.py").rename(repo / "README.md"),  # deletes engine.py
], ids=["readme-and-code", "code", "skill-md", "nested-readme", "code-renamed-over-readme"])
def test_any_other_change_runs_the_full_suite(tmp_path, change):
    assert _scope(_merge(tmp_path, change)) == []


@pytest.mark.parametrize("event", ["merge_group", "push", ""])
def test_only_a_pull_request_is_ever_narrowed(tmp_path, event):
    """The merge queue is the backstop: the full suite runs there before main moves."""
    assert _scope(_merge(tmp_path, _write("README.md")), event) == []


@pytest.mark.parametrize("job_id", _JOBS)
def test_the_suite_jobs_use_the_decision(job_id):
    doc = yaml.safe_load((_REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    steps = doc["jobs"][job_id]["steps"]
    scope = [s for s in steps if s.get("id") == "scope"]
    assert scope == [{
        "name": "Pick the tests for a README-only pull request",
        "id": "scope",
        "env": {"EVENT_NAME": "${{ github.event_name }}"},
        "run": "bash .github/scripts/readme_only_tests.sh",
    }]
    # Only the browser toolchain may be skipped. Every gate still runs.
    narrowed = {s["name"] for s in steps if "steps.scope" in str(s.get("if", ""))}
    assert narrowed == {"Set up Node", "Install Playwright"}
    assert all(s["if"] == "steps.scope.outputs.tests == ''" for s in steps
               if s.get("name") in narrowed)


def test_every_listed_test_exists():
    assert len(_listed()) == len(set(_listed())) > 0
    for node in _listed():
        path, _, name = node.partition("::")
        source = (_REPO / path).read_text(encoding="utf-8")
        assert not name or f"def {name}(" in source, f"{node} does not exist"


def test_both_suite_parts_get_a_readme_test():
    """pytest exits 5 when a part selects nothing, which would fail every README PR."""
    import json
    from conftest import assign_shards
    weights = json.loads((_REPO / "tests" / "shard_weights.json").read_text(encoding="utf-8"))
    files = {node.split("::", 1)[0] for node in _listed()}
    assert set(assign_shards(files, weights, 2).values()) == {1, 2}


# Reads of the root README, or of every tracked file.
_READS_README = re.compile(
    r"""(?:\b_?REPO(?:_ROOT)?|\bROOT|parents\[\d\]\)?)\s*/\s*["']README\.md["']"""
    r"""|\bspc\.README\b"""
    r"""|["']ls-files["'](?:,\s*["']-z["'])?\]""")


def test_every_test_that_reads_the_readme_is_listed():
    """A new README test left off the list would first run in the merge queue."""
    listed = {node.split("::", 1)[0] for node in _listed()}
    readers = set()
    for top in ("tests", "maintainers", "skills"):
        for path in (_REPO / top).rglob("test_*.py"):
            if path != Path(__file__).resolve() and \
                    _READS_README.search(path.read_text(encoding="utf-8")):
                readers.add(path.relative_to(_REPO).as_posix())
    assert readers == listed
