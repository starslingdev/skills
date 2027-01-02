# Generated from a pinned sibling source (see VENDORED.json); do not edit.

from __future__ import annotations

import json

import math

import os

import re

from datetime import datetime

from functools import lru_cache

from typing import Any

_STD_LINUX = re.compile(r"^ubuntu-(?:latest|\d{2}\.\d{2})(-arm(?:64)?)?$")

_STD_WINDOWS = re.compile(r"^windows-(?:latest|\d+(?:-vs\d+)?)(-arm(?:64)?)?$")

_STD_MACOS = re.compile(r"^macos-(?:latest|\d{1,2})(?:-intel)?$")

_RATES_PATH = os.path.join(
    os.path.dirname(__file__), "..", "references", "runner-rates.json")

@lru_cache(maxsize=1)
def _rates() -> dict[str, Any]:
    """Load and cache the rates file. Raises loudly if it's missing or malformed
    — we must NEVER fall back to a guessed rate table (the whole point of the
    file is that the numbers are pinned + dated)."""
    with open(_RATES_PATH, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data.get("skus"), dict) or not data.get("baseline_sku"):
        raise ValueError(f"runner-rates.json malformed: {_RATES_PATH}")
    if data["baseline_sku"] not in data["skus"]:
        raise ValueError(
            f"runner-rates.json baseline_sku not in skus: {_RATES_PATH}")
    # The baseline rate is the denominator of every SKU weight — a bad value
    # here would silently None-out ALL weights, so fail loudly at load.
    base_rate = data["skus"][data["baseline_sku"]].get("usd_per_min")
    if isinstance(base_rate, bool) or not isinstance(base_rate, (int, float)) or base_rate <= 0:
        raise ValueError(
            f"runner-rates.json baseline usd_per_min not a positive number: {_RATES_PATH}")
    return data

def rates_verified_date() -> str:
    """The `verified_date` stamp, for the report's 'at published rates as of
    <date>' labeling and the maintainer freshness check."""
    return str(_rates().get("verified_date", ""))

def _duration_s(started_at: Any, completed_at: Any) -> float | None:
    """Seconds between two ISO-8601 timestamps, or None when the timestamps are
    missing or unparseable. Mirrors collect_runs._duration_s (which is also
    `float | None`) — an ABSENT duration must read as unknown (None), never as a
    real 0.0, so an unparseable job isn't silently billed as free. A genuinely
    negative span (skipped jobs report completed_at < started_at, live-probe
    verified) is a KNOWN zero, clamped to 0.0."""
    if not started_at or not completed_at:
        return None
    try:
        s = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        c = datetime.fromisoformat(str(completed_at).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return max((c - s).total_seconds(), 0.0)

def billable_equiv_min(job: dict[str, Any]) -> int | None:
    """Derived billed-equivalent minutes for ONE job: ceil(seconds / 60), per
    GitHub's documented per-job round-up. Returns:
      - 0    for a `conclusion == "skipped"` job (a KNOWN zero — bills nothing),
             or a clamped-negative / zero span.
      - None when the duration is UNKNOWN (missing/unparseable timestamps) — an
             unpriceable coverage gap, never silently counted as 0 billed
             minutes (the 'no silent drops' rule: unknown ≠ free).
      - ceil(secs/60) otherwise.
    A DERIVED equivalent from jobs-API timestamps, not billed usage."""
    if (job.get("conclusion") or "").lower() == "skipped":
        return 0
    secs = _duration_s(job.get("started_at"), job.get("completed_at"))
    if secs is None:
        return None
    if secs <= 0:
        return 0
    return int(math.ceil(secs / 60.0))

def _norm_labels(labels: Any) -> list[str]:
    if isinstance(labels, str):
        labels = [labels]
    return [str(x).strip().lower() for x in (labels or []) if str(x).strip()]

def sku_id_for_labels(labels: Any) -> str | None:
    """Map a job's runner `labels` to a canonical SKU id in the rates file, or
    None if the runner can't be priced from standard labels.

    Recognized:
      - EXACTLY the documented standard GitHub-hosted labels — `ubuntu-latest`,
        `ubuntu-<ver>`, `windows-latest`, `windows-<ver>`, `macos-latest`,
        `macos-<ver>` (with an optional `-arm`/`-arm64` suffix, or a separate
        `arm64` label, selecting the arm variant). Matched by anchored regex, so
        a larger-runner label that only LOOKS standard (`ubuntu-24.04-16core`,
        `macos-14-xlarge`) does NOT match and is left unpriced — never
        mispriced at the 2-core rate.
      - `ubuntu-slim` as the documented single-CPU standard Linux SKU.
      - A larger-/gpu-runner label that EXACTLY matches a documented default
        runner name (e.g. `linux_4_core`).

    Unrecognized (returns None): `self-hosted`, custom runner-group labels,
    `ubuntu-/windows-/macos-*` with a trailing size token, anything else.
    Callers treat None as the UNPRICED tier — we never guess a rate.

    Order-independent: labels are sorted before matching, so a caller passing an
    unsorted mixed set can't get an order-dependent SKU (a real job runs on ONE
    runner, so a single-OS label set is expected; sorting just removes the
    footgun)."""
    labs = sorted(_norm_labels(labels))
    if not labs:
        return None
    skus = _rates()["skus"]

    # Self-hosted is never priced from labels.
    if any(l == "self-hosted" for l in labs):
        return None

    if "ubuntu-slim" in labs:
        return "linux_1_core"

    # Exact larger-/gpu-runner label match (documented default names).
    for l in labs:
        if l in skus and skus[l].get("class") in ("larger", "gpu"):
            return l

    sep_arm = any(l in ("arm", "arm64") for l in labs)
    for l in labs:
        m = _STD_LINUX.match(l)
        if m:
            return "linux_2_core_arm" if (m.group(1) or sep_arm) else "linux_2_core"
        m = _STD_WINDOWS.match(l)
        if m:
            return "windows_2_core_arm" if (m.group(1) or sep_arm) else "windows_2_core"
        if _STD_MACOS.match(l):
            return "macos_standard"
    return None

def sku_class(labels: Any) -> str:
    """Coarse class of a job's runner, for rendering and billing_class:
    `linux-standard` / `windows-standard` / `macos-standard` /
    `larger-runner` / `self-hosted` / `unpriced`."""
    labs = _norm_labels(labels)
    if any(l == "self-hosted" for l in labs):
        return "self-hosted"
    sku = sku_id_for_labels(labs)
    if sku is None:
        return "unpriced"
    cls = _rates()["skus"][sku].get("class")
    if cls in ("larger", "gpu"):
        return "larger-runner"
    os_name = _rates()["skus"][sku].get("os")
    return {"linux": "linux-standard", "windows": "windows-standard",
            "macos": "macos-standard"}.get(os_name, "unpriced")

def usd_per_min(sku_id: str | None) -> float | None:
    """Published per-minute USD for a SKU id, or None if unknown/unpriced."""
    if not sku_id:
        return None
    entry = _rates()["skus"].get(sku_id)
    if not entry:
        return None
    val = entry.get("usd_per_min")
    # bool is an int subclass — a JSON `true` must not read as 1.0.
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)

def billing_class(repo_visibility: str | None, labels: Any) -> str:
    """How a repo+runner combination bills, per GitHub's free-minute rules:

      - `dollar`   — real money changes hands: a private repo on standard
                     hosted runners, OR a (recognized) larger runner ANYWHERE
                     (larger runners are always charged, even on public repos).
      - `capacity` — $0 on this repo but a real concurrency/queue cost: a
                     public repo on standard hosted runners.
      - `unpriced` — the runner or repo context can't be priced safely from
                     published GitHub-hosted rates (self-hosted, custom
                     larger-runner group labels, unknown labels, or unknown
                     visibility on standard hosted runners).

    A `capacity` row renders NO dollar figure anywhere (OD13: it bills $0 on
    this repo, and the callers say so, framing the value as runner-pool
    capacity / queue relief) — that labeling is the caller's job; this
    function only returns the class. The usd stamps remain as ranking data."""
    cls = sku_class(labels)
    if cls == "unpriced":
        return "unpriced"
    if cls == "larger-runner":
        return "dollar"          # always charged, even on public repos
    if cls == "self-hosted":
        return "unpriced"        # own infra cost; no published GitHub rate
    # standard hosted:
    vis = (repo_visibility or "").strip().lower()
    if vis == "public":
        return "capacity"        # free on this repo; concurrency relief only
    if vis == "private":
        return "dollar"
    # visibility unknown -> don't assert either a real bill OR "$0 on this repo".
    return "unpriced"
