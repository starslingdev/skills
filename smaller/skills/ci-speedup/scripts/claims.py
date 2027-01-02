"""Typed claims layer — increment 1 (headline family).

`verify_report.py` (the gate) has historically verified the rendered report by
PARSING the markdown prose back into facts and comparing them to `findings.json`.
That couples every guard to renderer WORDING: a wording change can blind or break
a guard with no test failure until a dogfood run catches it. This module gives the
renderer (`blocking_path.py`) a typed, self-declared alternative for its
judgment-bearing sentences: build a `Claim` object (kind + subject + load-bearing
fields + the exact rendered sentence) instead of an f-string alone, collect them in
a `ClaimSet`, and serialize that set to a `claims.json` manifest next to the
report. The gate can then compare MANIFEST FIELDS to `findings.json` directly —
no prose parsing.

Increment 1 (plan 002a) migrated the headline family and shipped the
manifest-first headline<->stamp comparator in `verify_report.py`. Plan 007 then
migrated the rest of the "slowest check ... waits on" framing family (the
agent-prompt gate line, the pole role labels, the minority-slow notes) and turned
on the two guards that make an unregistered framing sentence unshippable: a
report-level coverage check (every family phrase in the report must be backed by a
registered `Claim`, `verify_report.check_claims_cover_framing_vocabulary`) and a
source-level lint (a `FRAMING_VOCABULARY` phrase in `blocking_path.py` outside a
`Claim(...)` construction fails CI, in `test_verify_report_self.py`). See
`FRAMING_VOCABULARY` below.

This module relocates NO fact computation — `blocking_path.py` still computes
every value; a `Claim` just captures the sentence built from those values, and
`ClaimSet.add()` returns exactly the `rendered` string so a call site can inline
it (`lines.append(claims.add(Claim(...)))`) without changing what gets printed.

Stdlib only (repo convention for `skills/ci-speedup/scripts/`).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

KNOWN_KINDS: tuple[str, ...] = (
    "headline_slowest", "pole_role_line", "pole_gate_prompt", "minority_slow_note",
    "tier2_headline", "tier2_section_lead", "tier2_neutrality_line",
    "headline_chain")

FRAMING_VOCABULARY: tuple[str, ...] = (
    "slowest check a typical PR waits on",
    "slowest check a PR waits on",
    "slowest a PR waits on",
    "wall-clock-neutral runner spend",
    "wall-clock-neutral runner capacity",
    "machine-derived proof",
    "modeled bill opportunities remain",
    "modeled runner-minute opportunities remain",
)


@dataclass(frozen=True)
class Claim:
    """One judgment-bearing sentence the renderer asserts about the report.

    `kind` is the closed-vocabulary claim family (`KNOWN_KINDS`). `subject` is
    the check/job name the claim is ABOUT (what the gate compares against a
    stamped field in findings.json — e.g. `critical_path_check`). `fields` holds
    any other load-bearing values the claim carries (durations, counts, ...) for
    future gate comparisons; increment 1's gate doesn't read every field yet.
    `rendered` is the EXACT sentence as it appears in the report — the gate
    asserts this string appears verbatim (once) in the report text, binding the
    manifest to the prose it was minted from."""
    kind: str
    subject: str
    fields: dict[str, Any]
    rendered: str


@dataclass
class ClaimSet:
    """Collects `Claim`s during one `render()` call. `add()` returns
    `claim.rendered` so a call site can do `lines.append(claims.add(Claim(...)))`
    — the manifest and the prose are built from the SAME object, so they agree by
    construction; there is no separate "describe what I just rendered" step that
    could drift from the actual sentence."""
    claims: list[Claim] = field(default_factory=list)
    families_migrated: list[str] = field(
        default_factory=lambda: ["headline", "slowest_gate_framing", "runner_minutes"])

    def add(self, claim: Claim) -> str:
        if claim.kind not in KNOWN_KINDS:
            raise ValueError(
                f"unknown claim kind {claim.kind!r}; add it to KNOWN_KINDS "
                "(and to families_migrated if the family is gated)")
        self.claims.append(claim)
        return claim.rendered

    def to_json(self) -> dict[str, Any]:
        """Shape written to `<report>.claims.json`. `families_migrated` is the
        forward-compat key: the gate uses it to know which claim KINDS must
        appear, so a manifest from a partially-migrated renderer never causes a
        false failure on a family that hasn't been ported yet."""
        return {
            "claims": [
                {
                    "kind": c.kind,
                    "subject": c.subject,
                    "fields": c.fields,
                    "rendered": c.rendered,
                }
                for c in self.claims
            ],
            "families_migrated": list(self.families_migrated),
        }
