from __future__ import annotations

import logging
import os
import sys

_ENV = "STARSLING_LOG_LEVEL"
_FORMAT = "%(levelname)s %(name)s: %(message)s"


def configure_logging() -> None:
    raw = os.environ.get(_ENV, "")
    name = raw.strip().upper()
    level = logging.getLevelName(name) if name else logging.WARNING
    valid = isinstance(level, int)
    logging.basicConfig(level=level if valid else logging.WARNING,
                        stream=sys.stderr, format=_FORMAT)
    if not valid:
        logging.getLogger(__name__).warning(
            "%s=%r is not a log level (DEBUG, INFO, WARNING or WARN, ERROR, "
            "CRITICAL or FATAL, NOTSET); using WARNING", _ENV, raw)
