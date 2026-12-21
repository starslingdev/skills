"""Install-surface invariant: nothing maintainer-only ships inside ``skills/ci-wrapped/``.

The ``skills`` CLI copies ``skills/<name>/`` recursively into an end-user install,
excluding only ``.git``, ``__pycache__`` and ``__pypackages__``. ci-wrapped's
evals drive real GitHub runs against named repositories with helper scripts that
patch the engine (reseeding, turning GraphQL off, raising the call cap) and keep
ground-truth counts beside them; none of that is of use to someone who installed
the skill, so none of it may be rooted under the skill.

Each check is its own test, so one broken assertion never hides another, and a
positive control proves the detectors match the shapes they are looking for
(every other check is a "nothing matched", which an empty or missing tree would
also pass).
"""
from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SKILL = _REPO / "skills" / "ci-wrapped"

# eval helpers and runners: shipped under these names they would patch the engine
_FORBIDDEN_FILE_NAMES = {
    "maintainers.md", "reseed.py", "restonly.py", "bigbudget.py", "exact.py",
    "run-internal.sh", "runner-workflow.yml",
}
# ground truth, run captures and the pre-publication history
_FORBIDDEN_DIR_NAMES = {"truth", "eval-output", "history", "maintainers", ".ci-wrapped-evals"}
_SKIPPED_DIRS = {"__pycache__", ".pytest_cache"}


def _files(root: Path):
    for p in sorted(root.rglob("*")):
        if p.is_file() and not _SKIPPED_DIRS.intersection(p.relative_to(root).parts):
            yield p


def _forbidden_files(root: Path):
    return [str(p.relative_to(root)) for p in _files(root) if p.name.lower() in _FORBIDDEN_FILE_NAMES]


def _forbidden_dirs(root: Path):
    return sorted({str(p.relative_to(root)) for p in root.rglob("*")
                   if p.is_dir() and p.name.lower() in _FORBIDDEN_DIR_NAMES})


def test_the_skill_tree_exists():
    assert (_SKILL / "SKILL.md").is_file() and any(_files(_SKILL / "scripts")), _SKILL


def test_no_eval_helper_or_runner_ships():
    assert _forbidden_files(_SKILL) == []


def test_no_truth_capture_or_history_directory_ships():
    assert _forbidden_dirs(_SKILL) == []


def test_the_detectors_catch_the_shapes_they_look_for(tmp_path):
    (tmp_path / "evals" / "helpers").mkdir(parents=True)
    (tmp_path / "evals" / "helpers" / "Reseed.py").write_text("")
    (tmp_path / "truth").mkdir()
    (tmp_path / "history").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "wrapped_cli.py").write_text("")
    assert _forbidden_files(tmp_path) == ["evals/helpers/Reseed.py"]
    assert _forbidden_dirs(tmp_path) == ["history", "truth"]
