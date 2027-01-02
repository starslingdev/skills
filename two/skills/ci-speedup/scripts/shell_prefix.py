from __future__ import annotations

SHELL_PREFIX_SRC = (
    r"(?:(?:[A-Za-z_][A-Za-z0-9_]*=(?=[^\s;&|])[^\s;&|'\"]*"
    r"(?:(?:'[^']*'|\"[^\"]*\")[^\s;&|'\"]*){0,16}"
    r"|env|sudo|time)\s+){0,64}"
)
