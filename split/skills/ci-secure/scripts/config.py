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
    marks = OUTCOME_MARKS if marks is None else marks
    return set(blocking) <= set(known) <= set(marks)


def flatten_scanned(value: object) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split()).replace("`", "'").replace("|", "\\|")



VERSION: Final[str] = "0.2.0"
