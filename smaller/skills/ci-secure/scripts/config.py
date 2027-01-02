"""Shared configuration for ci-secure.

Centralizes the constants used by gh_utils, scan, and report.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Final

__version__: Final[str] = "0.2.0"


def _resolve_default_level() -> int:
    raw = os.environ.get("STARSLING_LOG_LEVEL", "INFO").upper().strip()
    candidate = logging.getLevelName(raw)
    return candidate if isinstance(candidate, int) else logging.INFO


DEFAULT_LOG_LEVEL: Final[int] = _resolve_default_level()


SUBPROCESS_TIMEOUT: Final[int] = 30

SUBPROCESS_TIMEOUT_EXTENDED: Final[int] = 60


DORMANT_DAYS: Final[int] = 90

ACTIVITY_RUN_LIMIT: Final[int] = 50


PENDING_LOG_MARKERS: Final[tuple[str, ...]] = (
    "still in progress",
    "log will be available when it is complete",
)


REPO_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z0-9._-]+$")

RATE_LIMIT_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(pattern, re.IGNORECASE) for pattern in [
        r"rate limit exceeded",
        r"API rate limit",
        r"secondary rate limit",
        r"abuse detection",
        r"403.*rate",
    ]
)

RATE_LIMIT_RESET_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"reset (?:at |in )?(\d+|[\d:]+)", re.IGNORECASE
)

AUTH_ERROR_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(pattern, re.IGNORECASE) for pattern in [
        r"\bHTTP\s+401\b",
        r"\b401\s+Unauthorized\b",
        r"authentication\s+(failed|required|error)",
        r"\bunauthorized\b",
        r"bad credentials",
        r"token.*expired",
        r"not logged in",
    ]
)


LOG_FORMAT: Final[str] = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
LOG_DATE_FORMAT: Final[str] = "%Y-%m-%d %H:%M:%S"


def setup_logging(
    name: str,
    level: int = DEFAULT_LOG_LEVEL,
    stream_handler: bool = True,
) -> logging.Logger:
    """Set up and return a configured logger.

    The default ``level`` is resolved from the ``STARSLING_LOG_LEVEL``
    environment variable at module load time (e.g. ``STARSLING_LOG_LEVEL=DEBUG``).
    Falls back to ``INFO`` when unset or invalid.
    """
    logger = logging.getLogger(name)

    if logger.handlers:
        return logger

    if logger.parent and logger.parent.handlers:
        logger.setLevel(level)
        return logger

    root_logger = logging.getLogger()
    if root_logger.handlers:
        logger.setLevel(level)
        return logger

    logger.setLevel(level)

    if stream_handler:
        handler = logging.StreamHandler()
        handler.setLevel(level)
        formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
        handler.setFormatter(formatter)
        logger.addHandler(handler)

    return logger



BLOCKING_OUTCOMES: Final[frozenset[str]] = frozenset({"fail"})

KNOWN_OUTCOMES: Final[frozenset[str]] = frozenset(
    {"pass", "fail", "unmeasured", "not_applicable"})

OUTCOME_MARKS: Final[dict[str, str]] = {
    "pass": "PASS",
    "fail": "**FAIL**",
    "unmeasured": "UNMEASURED",
    "not_applicable": "N/A",
}


def coverage_is_complete(
    blocking: frozenset[str] | set[str] = BLOCKING_OUTCOMES,
    known: frozenset[str] | set[str] = KNOWN_OUTCOMES,
    marks: dict[str, str] | None = None,
) -> bool:
    """True when the three tables above are mutually coherent.

    Coherent means: everything that blocks is recognised, and everything
    recognised can be displayed. It is NOT a claim about `config_facts.py` —
    that the engine's actual vocabulary fits inside these tables is a census
    the test suite runs against the source, since this module cannot import
    the engine without dragging PyYAML into a stdlib-only gate.

    The parameters exist so the predicate can be exercised against tables
    other than the live ones; production callers pass nothing.
    """
    marks = OUTCOME_MARKS if marks is None else marks
    return set(blocking) <= set(known) <= set(marks)


def flatten_scanned(value: object) -> str:
    """Flatten and neutralize an ATTACKER-CONTROLLED scanned string.

    Everything ci-secure reports about is read out of the repository under
    audit — workflow file names, job names, fact evidence — and on a fork pull
    request an attacker writes all of it. Three characters carry structure in
    the Markdown these values land in:

      newline   starts a row the tool did not write, which can read as a pass
      backtick  closes an inline code span (or a fence) early, so whatever
                follows renders as live Markdown on the same line
      pipe      splits a table row into phantom columns

    Collapsing all whitespace kills the first, replacing the backtick kills the
    second, escaping the pipe kills the third. This is the single definition of
    that rule: the report renderer and the CI gate both use it, so a value that
    is safe in one surface cannot be unsafe in the other.
    """
    if value is None:
        return ""
    return " ".join(str(value).split()).replace("`", "'").replace("|", "\\|")



VERSION: Final[str] = "0.2.0"
