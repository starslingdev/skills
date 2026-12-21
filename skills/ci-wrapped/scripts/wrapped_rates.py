"""Which provider ran a job, what it cost there, and what the same job costs on StarSling.

Providers:
  - `github`      GitHub-hosted runners, priced from references/runner-rates.json
                  (`wrapped_vendor_billing`), each job rounded up to the whole minute
  - `blacksmith`  labels starting `blacksmith`, priced from references/vendor-rates.json
  - `starsling`   labels starting `starsling-`: already on StarSling, counted and
                  kept out of the comparison
  - `self-hosted` counted, not priced
  - `other`       any other runner (another vendor, a custom larger-runner group):
                  counted and listed, not priced

StarSling's column prices the same job per second at the same OS, arch and vCPU.
A job whose shape StarSling does not list keeps its current cost in both totals.
Public repos on standard GitHub-hosted runners bill $0 and are left out of the
comparison.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Optional

import wrapped_vendor_billing as gh_billing

_REF = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "references")

GITHUB, BLACKSMITH, STARSLING, SELF_HOSTED, OTHER = "github", "blacksmith", "starsling", "self-hosted", "other"
PROVIDER_NAMES = {GITHUB: "GitHub-hosted", BLACKSMITH: "Blacksmith", STARSLING: "Already on StarSling",
                  SELF_HOSTED: "Self-hosted", OTHER: "Other runners"}

# Blacksmith labels: blacksmith-<n>vcpu-<os>-<version>[-arm]; a bare "blacksmith"
# is the documented 2 vCPU Ubuntu default.
_BLACKSMITH = re.compile(r"^blacksmith(?:-(\d+)vcpu-(ubuntu|windows|macos)-[0-9a-z.]+?(-arm(?:64)?)?)?$")


@lru_cache(maxsize=None)
def _json(name: str) -> dict:
    with open(os.path.join(_REF, name), encoding="utf-8") as fh:
        return json.load(fh)


def vendor_rates() -> dict:
    return _json("vendor-rates.json")


def starsling_rates() -> dict:
    return _json("starsling-rates.json")


github_rates = gh_billing._rates  # runner-rates.json, read and checked once


def _blacksmith_entry() -> dict:
    for v in vendor_rates()["vendors"]:
        if v["labelPrefix"] == "blacksmith":
            return v
    raise ValueError("vendor-rates.json has no Blacksmith entry")


@dataclass(frozen=True)
class Shape:
    provider: str
    os: Optional[str] = None
    arch: Optional[str] = None
    vcpu: Optional[int] = None
    sku: Optional[str] = None  # GitHub SKU id, or "blacksmith-<os>-<arch>-<n>"
    label: str = ""            # the label that decided it, for the report

    @property
    def runner_type(self) -> str:
        if self.provider == GITHUB and self.sku:
            return self.sku
        if self.provider == BLACKSMITH and self.vcpu:
            return f"{self.vcpu} vCPU {self.os} {self.arch}"
        return self.label or "unknown"


def classify(labels: Any) -> Shape:
    return _classify(tuple(gh_billing._norm_labels(labels)))


@lru_cache(maxsize=4096)  # a year's jobs use a handful of label sets
def _classify(labs: tuple) -> Shape:
    if "self-hosted" in labs:
        return Shape(SELF_HOSTED, label="self-hosted")
    for lab in labs:
        if lab.startswith("starsling-"):
            return Shape(STARSLING, label=lab)
        if lab.startswith("blacksmith"):
            m = _BLACKSMITH.match(lab)
            if not m:
                return Shape(BLACKSMITH, label=lab)
            vcpu, os_name, arm = m.group(1), m.group(2), m.group(3)
            os_name = {"ubuntu": "linux"}.get(os_name or "ubuntu", os_name or "linux")
            arch = "arm64" if (arm or os_name == "macos") else "x64"
            n = int(vcpu) if vcpu else 2
            return Shape(BLACKSMITH, os_name, arch, n, f"blacksmith-{os_name}-{arch}-{n}", lab)
    sku = gh_billing.sku_id_for_labels(list(labs))
    if sku:
        e = github_rates()["skus"][sku]
        return Shape(GITHUB, e["os"], e["arch"], e["cores"], sku, ",".join(labs))
    return Shape(OTHER, label=",".join(labs) or "unknown")


def _in_period(size: dict, day: str) -> bool:
    lo, hi = size.get("effectiveFrom"), size.get("effectiveTo")
    return (lo is None or day >= lo) and (hi is None or day <= hi)


def blacksmith_rate(shape: Shape, day: str) -> Optional[float]:
    for s in _blacksmith_entry()["sizes"]:
        if (s["os"], s["arch"], s["vcpu"]) == (shape.os, shape.arch, shape.vcpu) and _in_period(s, day):
            return float(s["usdPerMin"])
    return None


def starsling_rate(shape: Shape) -> Optional[float]:
    if shape.provider not in (GITHUB, BLACKSMITH) or shape.vcpu is None:
        return None
    for s in starsling_rates()["sizes"]:
        if (s["os"], s["arch"], s["vcpu"]) == (shape.os, shape.arch, shape.vcpu):
            return float(s["usdPerMin"])
    return None


def billed_minutes(seconds: float) -> int:
    """Whole-minute providers: each job rounded up to the minute, 0 s bills 0."""
    if seconds <= 0:
        return 0
    return int(math.ceil(seconds / 60.0))


@dataclass
class JobPrice:
    shape: Shape
    seconds: float
    billed_minutes: int
    current_usd: Optional[float]     # None = not priced (self-hosted, other, unknown size)
    starsling_usd: Optional[float]   # None = StarSling lists no such shape
    free_public: bool                # standard GitHub runner in a public repo: $0, out of comparison


def price_job(labels: Any, seconds: float, day: str, repo_private: Optional[bool]) -> JobPrice:
    shape = classify(labels)
    seconds = max(0.0, float(seconds or 0.0))
    mins = billed_minutes(seconds)
    current: Optional[float] = None
    free_public = False
    if shape.provider == GITHUB:
        standard = github_rates()["skus"][shape.sku].get("class") == "standard"
        if standard and repo_private is False:
            free_public = True
            current = 0.0
        else:
            rate = gh_billing.usd_per_min(shape.sku)
            current = None if rate is None else mins * rate
    elif shape.provider == BLACKSMITH:
        rate = blacksmith_rate(shape, day)
        current = None if rate is None else mins * rate
    ss_rate = starsling_rate(shape)
    starsling = None if (ss_rate is None or free_public) else (seconds / 60.0) * ss_rate
    return JobPrice(shape, seconds, mins, current, starsling, free_public)


def github_included_usd_per_month() -> float:
    """The smallest plan's included compute (GitHub Free), a dollar credit each
    month against standard-runner cost in private repos."""
    return float((github_rates().get("included_compute") or {}).get("usd_per_month") or 0)


def github_standard(sku: Optional[str]) -> bool:
    """A standard GitHub-hosted runner: the only kind the Free plan's included
    compute covers."""
    return bool(sku) and github_rates()["skus"].get(sku, {}).get("class") == "standard"


def blacksmith_free_minutes_per_month() -> int:
    return int(_blacksmith_entry().get("freeMinutesPerMonth") or 0)
