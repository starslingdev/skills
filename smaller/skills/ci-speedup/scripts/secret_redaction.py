"""Credential masking shared by rendered evidence and eval results."""

from __future__ import annotations

import re


_SECRET_PATTERNS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"
                                r"|\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("npm-token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}")),
    ("docker-token", re.compile(r"\bdckr_pat_[A-Za-z0-9_-]{20,}")),
    ("llm-api-key", re.compile(r"\bsk-(?:proj-|ant-[a-z0-9]+-|live-|test-)?[A-Za-z0-9]{20,}")),
)
_ASSIGN_SECRET_RE = re.compile(
    r"(?i)\b(?:[A-Za-z0-9]+[._-])*"
    r"(?:token|secret|password|passwd|api[_-]?key|authorization|bearer)\b\s*[=:]\s*"
    r"(?:(?:bearer|basic|token)\s+)?"
    r"(?!\[REDACTED:)(\S{8,})")
_ASSIGN_VAR_REF_RE = re.compile(r"^(?:\$\{\{?[^}]*\}?\}|\$[A-Za-z_][A-Za-z0-9_]*|%[^%]+%)")


def redact_secrets(s: str) -> str:
    """Mask credential-shaped substrings in one line of untrusted third-party text,
    replacing each with `[REDACTED:<kind>]` and KEEPING the surrounding words so the
    evidence stays interpretable. Idempotent, and a no-op on text with no credential
    shape in it (the overwhelmingly common case)."""
    for kind, pat in _SECRET_PATTERNS:
        s = pat.sub(f"[REDACTED:{kind}]", s)

    def _assign(m: "re.Match[str]") -> str:
        val = m.group(1)
        if not (len(val) >= 16 or any(c.isdigit() for c in val)):
            return m.group(0)          # `password: changeme` — prose, not a credential
        if _ASSIGN_VAR_REF_RE.match(val):
            return m.group(0)          # `TOKEN: ${{secrets.X}}` — a reference, not a value
        return m.group(0)[: m.start(1) - m.start(0)] + "[REDACTED:credential]"

    return _ASSIGN_SECRET_RE.sub(_assign, s)
