"""Which tests a pull request runs: `.github/scripts/select_tests.sh`.

A pull request runs tests/, the repo-wide maintainer tests, the tests and maintainer tests of
each skill it touched, and the few skill tests that read files outside their own skill. A change
to machinery every test shares runs the full suite. The merge queue always runs the full suite.

The decision is a step inside each suite job, not a job in front of them: a separate job would
delay every pull request. The required `test` verdict is unchanged. It still needs a suite job
that ran and passed.

The selection must fail toward the full suite. These tests run the real script against real git
merges.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

_REPO = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO / ".github" / "scripts" / "select_tests.sh"
_LIST = _REPO / "tests" / "cross_reading_skill_tests.txt"
_LISTED = _LIST.read_text(encoding="utf-8").splitlines()
_PYPROJECT = (_REPO / "pyproject.toml").read_text(encoding="utf-8")
_TESTPATHS = re.findall(r'"([^"]+)"', re.search(r"^testpaths = (.*)$", _PYPROJECT, re.M).group(1))
_ALWAYS = [p for p in _TESTPATHS if not p.startswith("skills/")]
_FULL = ([], "true")


def _git(repo: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                   check=True, capture_output=True, env=env)


def _put(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")


def _merge(tmp_path: Path, change) -> Path:
    """A PR test-merge commit whose first parent moved on after the PR branched."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for rel in ("README.md", "conftest.py", "skills/ci-secure/scripts/scan.py",
                *(f"{p}/test_x.py" for p in _TESTPATHS), *_LISTED):
        _put(repo, rel, "base of " + rel)
    _put(repo, "pyproject.toml", _PYPROJECT)
    _put(repo, "tests/cross_reading_skill_tests.txt", _LIST.read_text(encoding="utf-8"))
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "--all")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-qb", "pr")
    change(repo)
    _git(repo, "add", "--all")
    _git(repo, "commit", "-qm", "pr", "--allow-empty")
    _git(repo, "checkout", "-q", "main")
    _put(repo, "skills/ci-score/SKILL.md", "main moved on, which is not the PR's change")
    _git(repo, "add", "skills/ci-score/SKILL.md")
    _git(repo, "commit", "-qm", "main moves")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "pr")
    return repo


def _select(repo: Path, event: str = "pull_request") -> tuple[list[str], str]:
    out = repo.parent / "output"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(EVENT_NAME=event, GITHUB_OUTPUT=str(out))
    subprocess.run(["bash", str(_SCRIPT)], cwd=repo, env=env, check=True, capture_output=True)
    outputs = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())
    assert set(outputs) == {"tests", "playwright"}, outputs
    return outputs["tests"].split(), outputs["playwright"]


def _write(*paths: str):
    def change(repo: Path) -> None:
        for rel in paths:
            _put(repo, rel, "changed")
    return change


def _expected(*skills: str, maintainers: bool = False) -> list[str]:
    folders = [f"skills/{s}/tests" for s in skills]
    owned = [p for p in _ALWAYS if p.startswith("maintainers/")
             and f"skills/{p.split('/')[1]}/tests" in _TESTPATHS]
    kept = [p for p in _ALWAYS if p not in owned or maintainers or p.split("/")[1] in skills]
    return sorted([*kept, *folders, *(t for t in _LISTED if str(Path(t).parent) not in folders)])


@pytest.mark.parametrize("paths, skills", [
    (["README.md"], []),
    (["docs/methodology.md", "examples/x/findings.json"], []),
    ([".github/scripts/ci_secure_gate.py", ".github/workflows/python-floor.yml"], []),
    (["tests/test_readme_links.py"], []),
    (["odd \"name\"\nskills.md"], []),
    (["skills/ci-secure/SKILL.md"], ["ci-secure"]),
    (["skills/ci-secure/scripts/scan.py"], ["ci-secure"]),
    (["skills/ci-secure/references/tests/x.md"], ["ci-secure"]),
    (["skills/ci-secure/tests/verify_report.py"], ["ci-secure"]),
    (["skills/ci-secure/brand-new-file"], ["ci-secure"]),
    (["skills/ci-score/evals/evals.json"], ["ci-score"]),
    (["skills/ci-speedup/scripts/run.py"], ["ci-speedup"]),
    (["skills/ci-wrapped/scripts/x.py"], ["ci-wrapped"]),
    (["skills/github-actions-runners/scripts/x.py"], ["github-actions-runners"]),
    (["README.md", "skills/sling/SKILL.md", "skills/ci-wrapped/evals/evals.json"],
     ["sling", "ci-wrapped"]),
], ids=["readme", "docs-and-examples", "github-scripts", "root-tests", "odd-name", "skill-md",
        "script", "reference", "report-checker", "unrecognised-skill-file", "evals", "ci-speedup",
        "ci-wrapped", "github-actions-runners", "two-skills"])
def test_a_pull_request_runs_the_tests_of_what_it_changed(tmp_path, paths, skills):
    tests, playwright = _select(_merge(tmp_path, _write(*paths)))
    assert sorted(tests) == _expected(*skills)
    assert playwright == ("true" if "ci-wrapped" in skills else "false")


@pytest.mark.parametrize("path", ["maintainers/scripts/run_skill_evals.py",
                                  "maintainers/ci-speedup/golden/compare.py",
                                  ".ci-speedup-loop/decisions.jsonl"])
def test_a_maintainers_change_runs_every_maintainer_test(tmp_path, path):
    tests, playwright = _select(_merge(tmp_path, _write(path)))
    assert (sorted(tests), playwright) == (_expected(maintainers=True), "false")


def test_a_file_moved_between_skills_runs_both_skills_tests(tmp_path):
    def move(repo: Path) -> None:
        (repo / "skills/ci-secure/scripts/scan.py").rename(repo / "skills/sling/tests/scan.py")
    assert sorted(_select(_merge(tmp_path, move))[0]) == _expected("ci-secure", "sling")


@pytest.mark.parametrize("change", [
    _write("skills/brand-new-skill/tests/test_x.py"),
    _write("skills/loose-file"),
    _write("pyproject.toml"),
    _write("conftest.py"),
    _write("tests/shard_weights.json"),
    _write(".gitattributes"),
    _write(".gitignore"),
    _write("tests/cross_reading_skill_tests.txt"),
    _write(".github/workflows/ci.yml"),
    _write(".github/scripts/select_tests.sh"),
    _write("README.md", "skills/ci-secure/scripts/scan.py", "conftest.py"),
    lambda repo: [(repo / t).unlink() for t in
                  {"skills/ci-secure/tests/test_x.py", *(t for t in _LISTED if "ci-secure" in t)}],
    lambda repo: None,
], ids=["new-skill", "loose-file", "pyproject", "conftest", "shard-weights", "gitattributes",
        "gitignore", "list", "ci-yml", "selector", "mixed", "a-skill's-tests-deleted", "empty"])
def test_anything_shared_or_unexpected_runs_the_full_suite(tmp_path, change):
    assert _select(_merge(tmp_path, change)) == _FULL


@pytest.mark.parametrize("event", ["merge_group", "push", ""])
def test_only_a_pull_request_is_ever_narrowed(tmp_path, event):
    """The merge queue is the backstop: the full suite runs there before main moves."""
    assert _select(_merge(tmp_path, _write("README.md")), event) == _FULL


def test_a_head_that_is_not_a_merge_runs_the_full_suite(tmp_path):
    """HEAD^1 would be the PR's previous commit, hiding everything before it."""
    repo = _merge(tmp_path, _write("README.md"))
    _git(repo, "checkout", "-q", "pr")
    assert _select(repo) == _FULL


@pytest.mark.parametrize("job_id", ["test-self", "test-fork"])
def test_the_suite_jobs_use_the_selection(job_id):
    doc = yaml.safe_load((_REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    steps = doc["jobs"][job_id]["steps"]
    assert [s for s in steps if s.get("id") == "scope"] == [{
        "name": "Pick the tests for this change",
        "id": "scope",
        "env": {"EVENT_NAME": "${{ github.event_name }}"},
        "run": "bash .github/scripts/select_tests.sh",
    }]
    # Only the browser install may be skipped. Every gate still runs.
    assert {s["name"]: s["if"] for s in steps if "steps.scope" in str(s.get("if", ""))} == {
        "Install Playwright": "steps.scope.outputs.playwright != 'false'"}


# --- the list of skill tests that read outside their own skill --------------------------------

# Code in a skill's tests/ that climbs above the skill's own folder, names a root path, or
# imports a maintainers script.
_LEAVES_THE_SKILL = re.compile(
    r"""parents\[[2-9]\]"""
    r"""|\b_?SKILL\w*\.parent"""
    r"""|\b(?:HERE|_?TESTS\w*|_?SCRIPTS\w*)\.parent(?:\.parent|s\[[1-9])"""
    r"""|__file__\)(?:\.resolve\(\))?\.parent\.parent\.parent"""
    r"""|\bSKILL\w*,\s*["']\.\.["']|["']\.\.["'],\s*["']\.\.["']"""
    r"""|--show-toplevel"""
    r"""|(?:open|Path)\(\s*f?["'](?:README|docs|examples|maintainers|skills|tests|\.github)\b""")

# These climb but read nothing outside their own skill that a pull request can change.
_STAYS_INSIDE = {
    "skills/ci-score/tests/_baseline_engine.py": "git history at a pinned commit",
    "skills/ci-speedup/tests/test_committed_reports.py": "git metadata of its own reports/ folder",
    "skills/ci-speedup/tests/test_fix_text_contract.py": "its own scripts and references",
    "skills/ci-speedup/tests/test_structural_findings.py": "its own scripts and tests",
    "skills/ci-speedup/tests/test_verify_report_self.py": "the repository's commit ids",
}


def test_every_skill_test_that_reads_outside_its_skill_is_listed():
    """An unlisted one would first run in the merge queue. Add it to the list, or to
    `_STAYS_INSIDE` if nothing it reads can change in a narrowed pull request."""
    leavers = {
        path.relative_to(_REPO).as_posix()
        for path in (_REPO / "skills").glob("*/tests/**/*.py")
        if "fixtures" not in path.parts
        and _LEAVES_THE_SKILL.search(path.read_text(encoding="utf-8"))}
    assert leavers == set(_LISTED) | set(_STAYS_INSIDE)
    assert len(_LISTED) == len(set(_LISTED)) and not set(_LISTED) & set(_STAYS_INSIDE)
