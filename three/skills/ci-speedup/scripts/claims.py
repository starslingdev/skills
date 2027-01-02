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
    kind: str
    subject: str
    fields: dict[str, Any]
    rendered: str


@dataclass
class ClaimSet:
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
