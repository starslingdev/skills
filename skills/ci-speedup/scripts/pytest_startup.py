"""Read pytest startup and collection evidence without executing repository code."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable
import configparser
from datetime import datetime
from pathlib import Path
import re
import shlex
from typing import Any

OPT78_STARTUP_FLOOR_S = 30.0

# A complete ANSI control sequence (`pytest --color=yes` wraps the banner, the
# collection line and the summary in them). The detector and `verify_report.py`
# both strip with this one function, so the quoted boundary and the re-derived
# one are the same text.
_ANSI_SEQUENCE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def strip_ansi(text: str) -> str:
    """Remove complete ANSI control sequences from one log line."""
    return _ANSI_SEQUENCE.sub("", text)


def _boundary(raw: str) -> str:
    """A boundary line as quoted evidence: its timestamp and the uncoloured text."""
    stamp, _, rest = raw.partition(" ")
    return f"{stamp} {strip_ansi(rest).strip()}"

_SESSION = re.compile(r"^=+\s*test session starts\s*=+$")
# pytest appends ` / N deselected`, ` / N errors`, ` / N skipped` and ` / N selected`
# to the collection line, and `(H:MM:SS)` to a session duration of 60s or more.
_COLLECTION = re.compile(
    r"^(?:collected [1-9]\d* items?(?: / \d+ (?:errors?|deselected|skipped|selected))*"
    r"|[1-9]\d* workers? \[[1-9]\d* items?\])$"
)
_END = re.compile(
    r"^=+\s*(?P<counts>[^=]*?)\s+in \d+(?:\.\d+)?s(?: \([^()=]*\))?\s*=+$"
)
_FINISH_COUNT = re.compile(r"\b[1-9]\d* (?:passed|failed|skipped|xfailed|xpassed|errors?)\b")
_COLLECT_ONLY = re.compile(r"(?:^|\s)(?:--collect-only|--co)(?:\s|$)")
_COMMAND = re.compile(r"^##\[group\]Run\s+(?![^\r\n]*\binstall\b)[^\r\n]*\bpytest(?:\s|$)")


def split(text: str, clean_lines: list[str],
          parse_stamp: Callable[[str], datetime | None]) -> tuple[dict[str, Any] | None, bool]:
    """Return the slowest fully measured pytest session and whether one was seen."""
    if "test session starts" not in text and "pytest" not in text:
        return None, False
    rows = [(raw, strip_ansi(clean).strip())
            for raw, clean in zip(text.splitlines(), clean_lines)]
    # Recognition is tracked per step (`##[group]Run`): a session that ends without
    # running tests clears only its own step, so it cannot silence a later step.
    recognized = False
    step_recognized = False
    start: tuple[str, datetime | None] | None = None
    collected: tuple[str, datetime | None] | None = None
    slowest: dict[str, Any] | None = None
    incomplete = False
    for raw, line in rows:
        if line.startswith("##[group]Run "):
            recognized |= step_recognized
            step_recognized = bool(_COMMAND.search(line)) and not _COLLECT_ONLY.search(line)
            if start is not None:
                incomplete = True
            start = collected = None
        elif _SESSION.fullmatch(line):
            step_recognized = True
            if start is not None:
                incomplete = True
            start = (raw, parse_stamp(raw.split(" ", 1)[0]))
            collected = None
        elif start is not None and _COLLECTION.fullmatch(line) and collected is None:
            collected = (raw, parse_stamp(raw.split(" ", 1)[0]))
        elif start is not None and (summary := _END.fullmatch(line)):
            if not _FINISH_COUNT.search(summary.group("counts")):
                # A session that ended without running tests (`--collect-only`,
                # everything deselected, `no tests ran`) has no test phase to compare.
                start = collected = None
                step_recognized = False
                continue
            finish = parse_stamp(raw.split(" ", 1)[0])
            if not (collected and start[1] and collected[1] and finish
                    and start[1] < collected[1] < finish):
                incomplete = True
            else:
                startup = (collected[1] - start[1]).total_seconds()
                tests = (finish - collected[1]).total_seconds()
                if slowest is None or startup + tests > slowest["wall"]:
                    slowest = {"startup": startup, "tests": tests, "wall": startup + tests,
                               "evidence": [_boundary(start[0]), _boundary(collected[0]),
                                            _boundary(raw)]}
            start = collected = None
    recognized |= step_recognized
    if incomplete or start is not None:
        return None, recognized
    return slowest, recognized


def _option_lines(root: Path) -> Iterable[tuple[str, str]]:
    for filename, section in (("pytest.ini", "pytest"), ("setup.cfg", "tool:pytest"),
                              ("tox.ini", "pytest"), ("pyproject.toml", "")):
        path = root / filename
        try:
            if not path.is_file() or path.is_symlink():
                continue
            text = path.read_text(encoding="utf-8")
            if filename == "pyproject.toml":
                import tomllib
                pytest = tomllib.loads(text).get("tool", {}).get("pytest", {})
                value = (pytest.get("ini_options") or pytest).get("addopts", "")
                if isinstance(value, list) and all(isinstance(v, str) for v in value):
                    value = shlex.join(value)
            else:
                config = configparser.ConfigParser(interpolation=None)
                config.read_string(text)
                value = config.get(section, "addopts", fallback="")
        except (OSError, ValueError, ImportError, configparser.Error, AttributeError):
            continue
        if isinstance(value, str) and value:
            yield filename, value


def read_config(root: Path) -> dict[str, Any]:
    """Return source-attributed config clues only. Log timing owns admission."""
    options: list[str] = []
    for filename, addopts in _option_lines(root):
        try:
            tokens = shlex.split(addopts)
        except ValueError:
            continue
        for index, token in enumerate(tokens):
            value = None
            if token in {"-n", "--numprocesses", "--dist", "-p"} and index + 1 < len(tokens):
                value = tokens[index + 1]
            elif token.startswith(("--numprocesses=", "--dist=", "-pno:", "-n")):
                value = token.split("=", 1)[-1] if token.startswith("--") else token[2:]
            if value is None:
                continue
            if token.startswith("-p"):
                if re.fullmatch(r"no:[A-Za-z0-9_.-]+", value):
                    options.append(f"{filename}: -p {value}")
            elif re.fullmatch(r"[A-Za-z0-9_-]+", value):
                flag = "--dist" if token.startswith("--dist") else "-n"
                options.append(f"{filename}: {flag} {value}")
    conftest = root / "conftest.py"
    try:
        parsed = (ast.parse(conftest.read_text(encoding="utf-8"))
                  if conftest.is_file() and not conftest.is_symlink() else None)
    except (OSError, SyntaxError, ValueError):
        parsed = None
    calls = {"create_app", "build_app", "make_app", "create_all"}
    for statement in parsed.body if parsed is not None else []:
        if not isinstance(statement, (ast.Assign, ast.AnnAssign, ast.Expr)):
            continue
        if isinstance(statement.value, ast.Call):
            call = statement.value.func
            name = getattr(call, "id", None) or getattr(call, "attr", None)
            if name in calls:
                # pytest imports the root conftest.py while configuring, before the
                # session banner, so this call is outside the measured startup segment.
                options.append(f"root conftest.py: module-level {name}() call "
                               "(runs before the session banner, outside the measured "
                               "startup)")
    return {"notes": list(dict.fromkeys(options))} if options else {}
