"""Guard: shipped Python never calls a weak hash (MD4/MD5/SHA-1) as if for security.

Bandit B324 flags `hashlib.sha1(...)`, `hashlib.md5(...)` and `hashlib.new("sha1"|"md5"|...)`
unless the call passes `usedforsecurity=False` (Python 3.9+, the repo floor). Some of our uses are
content identities, not security (the git blob id is SHA-1 by definition), so they must say so
explicitly; any other use is a real finding.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_WEAK = {"md4", "md5", "sha1", "sha"}
_SCANNED = ("skills", "maintainers", ".github")


def weak_hash_calls(source: str) -> list[int]:
    """Line numbers of weak-hash calls that do not pass `usedforsecurity=False`."""
    hits: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        weak = name in _WEAK
        if name == "new" and node.args and isinstance(node.args[0], ast.Constant):
            weak = str(node.args[0].value).lower().replace("-", "") in _WEAK
        if not weak:
            continue
        opted_out = any(
            kw.arg == "usedforsecurity"
            and isinstance(kw.value, ast.Constant) and kw.value.value is False
            for kw in node.keywords)
        if not opted_out:
            hits.append(node.lineno)
    return hits


@pytest.mark.parametrize("snippet, expected", [
    ("import hashlib\nhashlib.sha1(b'x').hexdigest()\n", [2]),
    ("import hashlib\nhashlib.md5(b'x')\n", [2]),
    ("import hashlib\nhashlib.new('sha1', b'x')\n", [2]),
    ("import hashlib\nhashlib.sha1(b'x', usedforsecurity=True)\n", [2]),
    ("import hashlib\nhashlib.sha1(b'x', usedforsecurity=False)\n", []),
    ("import hashlib\nhashlib.sha256(b'x')\n", []),
    ("import hashlib\nhashlib.new('sha256', b'x')\n", []),
])
def test_weak_hash_detector(snippet: str, expected: list[int]) -> None:
    assert weak_hash_calls(snippet) == expected


def test_repository_has_no_weak_security_hashes() -> None:
    offenders = []
    for top in _SCANNED:
        for path in sorted((ROOT / top).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            for line in weak_hash_calls(path.read_text(encoding="utf-8")):
                offenders.append(f"{path.relative_to(ROOT)}:{line}")
    assert offenders == [], (
        "weak hash used without usedforsecurity=False (Bandit B324): " + ", ".join(offenders))
