"""Credential masking shared by rendered evidence and eval results."""

from __future__ import annotations

import re


# Credential masking (#12, skills.sh Snyk W007). The quoted evidence is verbatim
# third-party job-log / workflow-YAML text, and the report is the artifact users commit
# and share. GitHub masks the secrets it KNOWS about (registered ones) in its own log
# output — that stays the first layer — but an accidentally-echoed unregistered token
# reaches the captured log in the clear. So mask credential-SHAPED strings here too,
# deterministically, before evidence or evaluation results are persisted.
#
# SHAPED patterns only, deliberately: no entropy heuristic. A report whose step names,
# durations, run URLs or 40-hex provenance shas came back `[REDACTED:...]` would be
# useless, and a bare sha is not a credential. Each entry masks its WHOLE match.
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
    # OpenAI / Anthropic style. Anchored on the `sk-` prefix AND a >=20-char alphanumeric
    # tail, so a hyphenated step name can't reach it.
    ("llm-api-key", re.compile(r"\bsk-(?:proj-|ant-[a-z0-9]+-|live-|test-)?[A-Za-z0-9]{20,}")),
)
# The un-shaped catch-all: `<key> = <value>` / `<key>: <value>`. Only the VALUE is masked
# (the key name is half the diagnostic value of the line). The key may carry the usual
# env-var prefix (`NPM_TOKEN=`, `GH_API_KEY:`) — the plain `\btoken\b` form would miss
# every real-world log line, since `_` is a word char. An HTTP auth SCHEME word may sit
# between the separator and the value (`Authorization: Bearer <opaque>` is the single most
# common real form, and the value — not the scheme — is the credential). The value must be
# >=8 chars AND (a digit anywhere OR >=16 chars), so ordinary prose (`token: yes`,
# `authorization: required`) and timing lines are left alone. The lookahead makes the mask
# idempotent.
_ASSIGN_SECRET_RE = re.compile(
    r"(?i)\b(?:[A-Za-z0-9]+[._-])*"
    r"(?:token|secret|password|passwd|api[_-]?key|authorization|bearer)\b\s*[=:]\s*"
    r"(?:(?:bearer|basic|token)\s+)?"
    r"(?!\[REDACTED:)(\S{8,})")
# A value that is a variable REFERENCE, not a value: `${{ secrets.X }}` (the actions
# expression, with or without inner spaces), `${VAR}`, `$VAR`, `%VAR%`. These are exactly
# what a correctly-written workflow YAML line looks like, and they are the lines the
# catalog detectors quote as evidence — masking them would destroy the diagnostic and
# falsely suggest the repo hardcodes a token.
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
