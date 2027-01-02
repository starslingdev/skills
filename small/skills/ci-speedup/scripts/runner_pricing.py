"""Price a completed job on a positively identified GitHub-hosted billing SKU."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from functools import lru_cache
import json
from pathlib import Path
from typing import Optional, Tuple


# A runtime alias, not an annotation: `X | None` would not evaluate on Python 3.9.
RunnerClassifier = Callable[[str], Optional[Tuple[str, str, str, str]]]


@dataclass(frozen=True)
class JobQuote:
    sku: str
    usd_per_minute: Decimal
    billed_minutes: int

    @property
    def usd(self) -> Decimal:
        return self.usd_per_minute * self.billed_minutes



def hosted_job(job: dict) -> bool:
    """Use the job API's platform runner group rather than guessing ownership."""
    return (job.get("runner_group_name") == "GitHub Actions"
            and "self-hosted" not in {str(label).lower() for label in job.get("labels") or ()})


@lru_cache(maxsize=1)
def rate_table() -> dict[str, Decimal]:
    path = Path(__file__).resolve().parents[1] / "references" / "runner-rates.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        return {sku: Decimal(amount)
                for sku, amount in document["usd_per_billed_minute"].items()}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, InvalidOperation):
        return {}


def runner_rate(
    label: str, visibility: str, *, github_hosted: bool,
    classify: RunnerClassifier | None = None,
) -> tuple[str, Decimal] | None:
    if github_hosted is not True or visibility not in ("public", "private", "internal"):
        return None
    if classify is None:
        from collect_runs import _opt81_runner_class

        classify = _opt81_runner_class
    classified = classify(label)
    if classified is None:
        return None
    kind, os_name, arch, size = classified
    arm_suffix = "_arm" if arch == "arm64" else ""
    if kind == "github-slim":
        sku = "actions_linux_slim"
    elif kind == "github-standard":
        sku = f"actions_{os_name}{arm_suffix if os_name != 'macos' else ''}"
    elif kind == "github-larger" and os_name == "macos":
        sku = {"large": "macos_l", "xlarge": "macos_xl"}.get(size, "")
    elif kind == "github-larger" and size.isdecimal():
        sku = f"{os_name}_{size}_core{arm_suffix}"
        if sku == "linux_2_core":
            sku = "linux_2_core_advanced"
    else:
        return None
    rate = rate_table().get(sku)
    if rate is None or not rate.is_finite() or rate <= 0:
        return None
    if visibility == "public" and kind in ("github-slim", "github-standard"):
        rate = Decimal(0)
    return sku, rate


def quote_job(
    label: str, visibility: str, seconds: float | Decimal, *, github_hosted: bool,
    classify: RunnerClassifier | None = None,
) -> JobQuote | None:
    """Round each job up as GitHub bills it, without inferring unknown prices."""
    rate = runner_rate(label, visibility, github_hosted=github_hosted, classify=classify)
    if rate is None:
        return None
    try:
        elapsed = Decimal(str(seconds))
    except InvalidOperation:
        return None
    if not elapsed.is_finite() or elapsed < 0:
        return None
    minutes = (elapsed / 60).to_integral_value(rounding=ROUND_CEILING)
    return JobQuote(*rate, int(minutes))


@dataclass(frozen=True)
class MoveQuote:
    before: JobQuote
    after: JobQuote
    estimated_runs_per_month: int
    comparison_samples: int

    @property
    def monthly_delta(self) -> Decimal:
        return (self.after.usd - self.before.usd) * self.estimated_runs_per_month


def measured_monthly_value(doc: dict, *, classify: RunnerClassifier | None = None) -> Decimal | None:
    """Value the known completed GitHub-hosted compute from the cost spine."""
    if doc.get("runner_pricing_version") != 1:
        return None
    basis = None
    visibility = doc.get("repo_visibility")
    for row in (doc.get("runner_minute_spine") or {}).get("rows", []):
        if not isinstance(row, dict):
            continue
        minutes = finite_decimal(row.get("completed_billable_equiv_min_per_month"))
        quote = runner_rate(row.get("runner_label", ""), visibility,
                            github_hosted=row.get("github_hosted"), classify=classify)
        if minutes is None or minutes < 0 or quote is None:
            continue
        basis = (basis or Decimal(0)) + quote[1] * minutes
    return basis


def finite_decimal(value: object) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def fork_compute_exposure_line(finding: dict, doc: dict, *,
                               classify: RunnerClassifier | None = None) -> str:
    """Value compute exposure. A priced usage observation never credits a saving."""
    from secret_redaction import redact_secrets
    from untrusted_wrap import neutralize_forged_markers

    workflow_file = str(finding.get("workflow_file") or "")
    safe_file = neutralize_forged_markers(redact_secrets(workflow_file))
    safe_file = " ".join(safe_file.replace("`", "'").split())
    prefix = f"**Fork compute exposure:** `{safe_file}` -"
    rows = [
        row for row in (doc.get("runner_minute_spine") or {}).get("rows", ())
        if row.get("workflow_file") == finding.get("workflow_file")
        and (finite_decimal(row.get("completed_billable_equiv_min_per_month")) or 0) > 0
    ]
    visibility = doc.get("repo_visibility")
    fact = finding["personal_fork_actions"]
    assumption = ""
    if rows:
        amounts = [(row["runner_label"], finite_decimal(row["completed_billable_equiv_min_per_month"]),
                    row.get("github_hosted") is True) for row in rows]
        lead = "Observed fork job timings scaled to 30 days"
    elif fact.get("no_runs") is True:
        daily = fact.get("daily_utc_schedules")
        legs = fact.get("modeled_legs")
        if not daily:
            return f"{prefix} unsized (the schedule could not be bounded)."
        if not legs:
            return f"{prefix} unsized (the job runners, matrix or timeouts could not be bounded)."
        amounts = [(leg["label"], Decimal(30 * daily * leg["timeout_minutes"]), True)
                   for leg in legs]
        lead = "Schedule-only modeled maximum over 30 days"
        assumption = (
            " Assumes every daily UTC trigger runs every declared GitHub-hosted leg "
            "to its timeout, with no reruns."
        )
    else:
        return f"{prefix} unsized (completed fork job timings were unavailable)."
    total = sum(minutes for _, minutes, _ in amounts)
    rates = [runner_rate(label, visibility, github_hosted=hosted, classify=classify)
             for label, _, hosted in amounts]
    if any(rate is None for rate in rates):
        cost = ". Price unavailable for at least one runner or the repository visibility"
    else:
        dollars = sum(rate[1] * spec[1] for rate, spec in zip(rates, amounts))
        cost = f" (${dollars:,.2f} at list rates, before included minutes or discounts)"
    minutes = f"{total:,.2f}".rstrip("0").rstrip(".")
    return f"{prefix} {lead}: {minutes} runner minutes{cost}.{assumption}"


def quote_runner_move(
    finding: dict, doc: dict, *, classify: RunnerClassifier | None = None,
) -> MoveQuote | None:
    """Use the same samples that established the measured OPT81 comparison."""
    move = finding.get("faster_runner") or {}
    if move.get("kind") != "opt81_measured" or move.get("runner_matrix"):
        return None
    before_label = (move.get("slow") or {}).get("label")
    after_label = (move.get("fast") or {}).get("label")
    if not before_label or not after_label or before_label == after_label:
        return None
    wf = finding.get("workflow_file")
    count = (doc.get("per_workflow_monthly_volume") or {}).get(wf)
    if type(count) is not int or count <= 0:
        return None
    visibility = doc.get("repo_visibility")
    prices: list[JobQuote] = []
    arm_counts = []
    for arm_index, label in enumerate((before_label, after_label)):
        rows = [row for row in move.get("rows", []) if isinstance(row, dict)
                and row.get("label") == label]
        if not rows:
            return None
        quotes = [quote_job(label, visibility, row.get("duration_s"),
                            github_hosted=row.get("github_hosted"), classify=classify) for row in rows]
        if any(quote is None for quote in quotes):
            return None
        # When two runs straddle the middle, round in the direction that
        # won't understate the increase in cost for this runner move.
        arm = sorted(quotes, key=lambda quote: quote.billed_minutes)
        index = (len(arm) - 1 + arm_index) // 2
        prices.append(arm[index])
        arm_counts.append(len(arm))
    return MoveQuote(*prices, count, min(arm_counts))


def quote_other_added_minutes(
    finding: dict, doc: dict, monthly_minutes: float, *, classify: RunnerClassifier | None = None,
) -> Decimal | None:
    """Price an existing same-runner estimate only when the label is proven."""
    jobs = {job for job in finding.get("affected_jobs") or () if isinstance(job, str)}
    if not jobs:
        return None
    effect = finding.get("runner_minute_effect")
    effect = effect if isinstance(effect, dict) else {}
    sizing = finding.get("opt21_edge_sizing")
    if (finding.get("pattern") == "OPT21" and isinstance(sizing, dict)
            and effect.get("runner_min_per_month") is None
            and effect.get("runner_min_per_run") is None):
        # The edge's extra minutes run on the dependent and every job after it.
        downstream = sizing.get("downstream_jobs")
        if not isinstance(downstream, list) or not downstream:
            return None
        jobs.update(job for job in downstream if isinstance(job, str))
    rows = [row for row in (doc.get("runner_minute_spine") or {}).get("rows", [])
            if isinstance(row, dict) and row.get("workflow_file") == finding.get("workflow_file")]
    candidates = set()
    for job in jobs:
        matching = [row for row in rows if str(row.get("job_name", "")) == job
                    or str(row.get("job_name", "")).startswith(job + " (")]
        if not matching:
            return None
        candidates.update((row.get("runner_label", ""), row.get("github_hosted") is True)
                          for row in matching)
    if len(candidates) != 1:
        return None
    label, known = next(iter(candidates))
    rate = runner_rate(label, doc.get("repo_visibility"), github_hosted=known, classify=classify)
    minutes = finite_decimal(monthly_minutes)
    if minutes is None or minutes < 0 or rate is None:
        return None
    return minutes * rate[1]


CAPACITY_PRICE_NOTE = "Included plan minutes and account discounts are not subtracted."


def runner_capacity_line(
    saved_minutes: object, label: str, rows: list[dict], visibility: str | None,
    *, classify: RunnerClassifier | None = None, rounded: bool = False,
) -> str:
    """Value measured savings only when every matched row has one common rate.

    Savings over a mix of rates do not identify how many minutes each SKU saves.
    A zero rate on every source row establishes free capacity, regardless of SKU.
    """
    rate = None
    if rows:
        quotes = [runner_rate(str(row.get("runner_label") or ""), visibility,
                              github_hosted=(row.get("github_hosted") is True
                                             and not row.get("excluded_unfinished_occurrence_count")),
                              classify=classify)
                  for row in rows]
        rates = {quote[1] if quote is not None else None for quote in quotes}
        if len(rates) == 1:
            rate = next(iter(rates))
    minutes = finite_decimal(saved_minutes)
    if rate is None or minutes is None or minutes <= 0:
        price = "price unknown"
    elif rate == 0:
        price = "free on this public repository"
    else:
        value = rate * minutes
        price = ("under $0.01/mo at list price" if value < Decimal("0.01")
                 else f"~${value:,.2f}/mo at list price")
    if rounded:
        return f"- **Rounded minutes:** {label} ({price}). Job runtime stays the same."
    return f"- **Runner capacity:** {label} ({price})."


def move_cost_lines(quote: MoveQuote) -> tuple[str, str]:
    before, after = quote.before, quote.after
    comparison = (
        f"Published GitHub rates: ${before.usd_per_minute:.3f}/billed min before "
        f"and ${after.usd_per_minute:.3f}/billed min after. "
        f"Estimated ${before.usd:.4f} before and ${after.usd:.4f} after per run."
    )
    if after.usd_per_minute > 0:
        limit = int(before.usd / after.usd_per_minute)
        break_even = f"To break even, the new runner must finish within {limit} billed minutes."
    else:
        break_even = "At the public standard-runner rate there is no billed cost for the new runner."
    return comparison, break_even
