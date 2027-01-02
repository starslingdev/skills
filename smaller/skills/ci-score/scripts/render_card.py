"""CI Score card renderer (extracted from ci-speedup's blocking_path.py,
2026-07-16).

`_render_score_card(doc)` renders the CI Score card from a findings.json's
`ci_score` stamp ONLY — the single-source rule: every number on the card IS the
stamp; nothing here recomputes. No stamp -> no card. A recorded scoring failure
(`data_sources.ci_score_error`) renders as one honest line.

`_flatten_cell` is copied verbatim from ci-speedup (cross-skill imports are
forbidden — a skill must install standalone).
"""
from __future__ import annotations

import re
from typing import Any

_GAUGE_BLOCKS = 25


def _gauge_line(value: int, passed: Any, applicable: Any, na: int) -> str:
    """The score gauge — the card's first line. `filled` blocks are
    round-half-up(value × 25 / 100); the `· N n/a` tail appears only when the
    not-applicable count is positive."""
    filled = (value * _GAUGE_BLOCKS + 50) // 100
    bar = "█" * filled + "░" * (_GAUGE_BLOCKS - filled)
    tail = f"{passed} of {applicable} checks pass"
    if na > 0:
        tail += f" · {na} n/a"
    return f"CI Score  {value}/100  ▏{bar}▕  {tail}"


def _anchor(label: str) -> str:
    """GitHub-style heading anchor for the report's "What each check means"
    subsections (the in-document link targets the card points at)."""
    return re.sub(r"[^a-z0-9 -]", "", label.lower()).replace(" ", "-")


def _flatten_cell(text: str) -> str:
    """A markdown table cell can't contain a raw newline or an unescaped pipe."""
    return re.sub(r"\s+", " ", str(text)).replace("|", "\\|").strip()


def _render_score_card(doc: dict[str, Any]) -> list[str]:
    """The CI Score card — rendered ONLY from the `ci_score` stamp (the
    single-source rule: every number on the card IS the stamp; nothing here
    recomputes). No stamp -> no card (pre-score documents render exactly as
    before). A recorded scoring failure renders as one honest line — an
    unstamped-with-error doc must not look like a pre-scorer doc."""
    stamp = doc.get("ci_score")
    if not isinstance(stamp, dict):
        err = (doc.get("data_sources") or {}).get("ci_score_error")
        msg = err.get("error") if isinstance(err, dict) else (
            err if isinstance(err, str) and err else None)
        if msg:
            return ["> **CI Score unavailable** — scoring failed on this run "
                    f"(`{msg}`). The audit below is unaffected.", ""]
        return []
    out: list[str] = []
    checks = stamp.get("checks")
    checks_list = [c for c in checks if isinstance(c, dict)] if isinstance(checks, list) else []
    refusal = stamp.get("refusal")
    if isinstance(refusal, dict):
        reason = str(refusal.get("human_reason", ""))
        low = reason.lower()
        for prefix in ("no score:", "not scored:"):
            if low.startswith(prefix):
                reason = reason[len(prefix):].strip()
                break
        out += [f"## CI Score — no score: {reason}", ""]
    else:
        value = stamp.get("value")
        if isinstance(value, int):
            na = sum(1 for c in checks_list if c.get("state") == "not_applicable")
            out += ["```", _gauge_line(value, stamp.get("checks_passed"),
                                       stamp.get("checks_applicable"), na), "```", ""]
        out += [f"## CI Score: **{stamp.get('value')}/100** — "
                f"{stamp.get('checks_passed')} of {stamp.get('checks_applicable')} "
                "applicable checks", ""]
    out += [f"> {stamp.get('scope_statement', '')}", ""]
    marks = {"pass": "✅", "fail": "❌", "not_applicable": "n/a"}
    out += ["| | Check | Evidence |", "|---|---|---|"]
    for chk in checks_list:  # already filtered to dicts — the card never dies
        mark = marks.get(str(chk.get("state")), "?")
        evidence = str(chk.get("evidence") or "")
        note = chk.get("measured_note")
        if note:
            evidence += f" — {note}"
        raw_label = str(chk.get("label") or chk.get("check_id"))
        label = _flatten_cell(raw_label)
        label = f"[{label}](#{_anchor(raw_label)})"
        out.append(f"| {mark} | {label} | {_flatten_cell(evidence)} |")
    out.append("")
    return out
