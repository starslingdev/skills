"""What Claude's package changes in the shared skills, all of it to stay small.

The directory's Validate step gives up on a large plugin ("Checking the plugin took
too long"). On 2027-01-02 a 5.55 MB build passed it and a 6.39 MB build did not, with
the same result when every file was under 250 KB, so the total is what counts. The
directory documents no such limit: `MAX_TOTAL` is just above the size that passed.

So this package holds only the skills in `SKILLS`, drops change history and two long
maintainer documents, and leaves comments and docstrings out of the Python files. The
code that runs is the same: `slim` checks the syntax tree of every file it changes.
"""
from __future__ import annotations

import ast
import io
import re
import tokenize

from openai_version import release_names

SKILLS = ("ci-speedup", "sling")
MAX_TOTAL = 5_600_000

_SOURCE = "https://github.com/starslingdev/skills/blob/main/"
_SPEEDUP = "skills/ci-speedup/"
# Each is replaced by a page that says where to read it, so links to it still work.
_ELSEWHERE = {
    f"{_SPEEDUP}ARCHITECTURE.md":
        "# Architecture\n\nHow the pipeline fits together is described in the source repository:\n",
    f"{_SPEEDUP}references/optimization-patterns.md":
        "# Optimization patterns\n\nEach pattern has its own file in [patterns/](patterns/INDEX.md). "
        "The single-page copy is in the source repository:\n",
}
_ENCODING = re.compile(rb"^[ \t\f]*#.*?coding[:=][ \t]*(?!utf-?8\b)[-\w.]+", re.I)
_DOCUMENTED = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _docstring(node: ast.AST) -> ast.Expr | None:
    first = node.body[0] if isinstance(node, _DOCUMENTED) and node.body else None
    if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)):
        return first
    return None


def _without_docstrings(tree: ast.Module, keep_module: bool) -> str:
    for node in ast.walk(tree):
        if _docstring(node) and not (keep_module and isinstance(node, ast.Module)):
            node.body = node.body[1:] or [ast.Pass()]
    return ast.dump(tree)


def slim(data: bytes) -> bytes:
    """Python source without its full-line comments and docstrings."""
    if any(_ENCODING.match(line) for line in data.split(b"\n", 2)[:2]):
        raise ValueError("the file declares an encoding other than UTF-8")
    text = data.decode("utf-8")
    # Lines as the parser counts them: str.splitlines also breaks on form feeds.
    lines = io.StringIO(text, newline="").readlines()
    tree = ast.parse(text)
    # A script that prints its module docstring as help text keeps it.
    keep_module = "__doc__" in text
    gone: set[int] = set()
    instead: dict[int, str] = {}
    for node in ast.walk(tree):
        doc = _docstring(node)
        if doc is None or (keep_module and isinstance(node, ast.Module)):
            continue
        start, end = doc.lineno, doc.end_lineno
        assert end is not None
        indent = lines[start - 1].encode()[:doc.col_offset].decode()
        gone.update(range(start, end + 1))
        rest = lines[end - 1].encode()[doc.end_col_offset:].decode().strip()
        if indent.strip() or (rest and not rest.startswith("#")):
            raise ValueError(f"line {start}: a docstring shares its line with code")
        if len(node.body) == 1:
            instead[start] = f"{indent}pass\n"
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        row, column = token.start
        if (token.type == tokenize.COMMENT and not lines[row - 1][:column].strip()
                and not (row == 1 and token.string.startswith("#!"))):
            gone.add(row)
    kept = "".join(instead.get(number, "" if number in gone else line)
                   for number, line in enumerate(lines, 1))
    if _without_docstrings(ast.parse(kept), keep_module) != _without_docstrings(tree, keep_module):
        raise ValueError("removing comments changed the code")
    return type(data)(kept.encode())


def claude_tree(shared: dict[str, bytes]) -> dict[str, bytes]:
    """The shared plugin files as Claude's package ships them."""
    tree = {path: data for path, data in shared.items()
            if (not path.startswith("skills/") or path.split("/")[1] in SKILLS)
            and "/changelog.d/" not in path}
    for path in tree:
        if path.endswith("/CHANGELOG.md"):
            tree[path] = release_names(path, shared)
        elif path in _ELSEWHERE:
            tree[path] = f"{_ELSEWHERE[path]}{_SOURCE}{path}\n".encode()
        elif path.endswith(".py"):
            tree[path] = slim(tree[path])
    return tree
