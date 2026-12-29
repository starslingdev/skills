"""Install-surface invariant: only what a user needs ships inside ``skills/github-actions-runners/``.

The ``skills`` CLI copies the folder as it is, so this lists every file that may ship. An allowlist
fails on anything new, which a list of forbidden names cannot do.
"""
from __future__ import annotations

from pathlib import Path

_SKILL = Path(__file__).resolve().parents[1] / "skills" / "github-actions-runners"
_ALLOWED = {
    "SKILL.md", "CHANGELOG.md", "LICENSE", "changelog.d/README.md", "scripts/runners.py",
    "references/providers.json", "references/fit.md", "evals/evals.json", "tests/test_github_actions_runners.py",
}


def _extra(root: Path):
    shipped = {p.relative_to(root).as_posix() for p in root.rglob("*")
               if p.is_file() and not {"__pycache__", ".pytest_cache"} & set(p.parts)}
    pending = {f for f in shipped if f.startswith("changelog.d/") and f.endswith(".md")}
    return sorted(shipped - _ALLOWED - pending)


def test_only_the_listed_files_ship():
    assert _extra(_SKILL) == []
    assert (_SKILL / "scripts" / "runners.py").is_file()


def test_a_maintainer_file_would_be_caught(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "refresh_prices.py").write_text("")
    assert _extra(tmp_path) == ["scripts/refresh_prices.py"]
