
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable


def observed_commit_wall_s(
    jobs: list[dict[str, Any]],
    *,
    cohort_created_at: list[str] | None = None,
) -> float | None:
    created: list[float] = []
    completed: list[float] = []
    for job in jobs:
        if not job.get("created_at") or not job.get("completed_at"):
            return None
        try:
            created.append(datetime.fromisoformat(
                str(job["created_at"]).replace("Z", "+00:00")).timestamp())
            completed.append(datetime.fromisoformat(
                str(job["completed_at"]).replace("Z", "+00:00")).timestamp())
        except (TypeError, ValueError):
            return None
    if cohort_created_at is not None:
        try:
            created = [datetime.fromisoformat(
                str(value).replace("Z", "+00:00")).timestamp()
                for value in cohort_created_at]
        except (TypeError, ValueError):
            return None
    if not created or not completed or max(completed) < min(created):
        return None
    return round(max(completed) - min(created), 3)


def _resolve_job_p50(job_key: str, job_p50: dict[str, float]) -> float:
    if job_key in job_p50:
        return job_p50[job_key]
    prefix = job_key + " ("
    cands = [v for name, v in job_p50.items() if name.startswith(prefix)]
    if cands:
        return max(cands)
    norm = job_key.replace("-", " ").lower().strip()
    if norm:
        word = [v for name, v in job_p50.items()
                if " / " not in name
                and ((dn := name.replace("-", " ").lower()) == norm
                     or dn.startswith(norm + " ") or dn.startswith(norm + "("))]
        if word:
            return max(word)
    return 0.0


def _wf_basename(wf_path: str) -> str:
    return wf_path.rsplit("/", 1)[-1] if wf_path else wf_path



def _cap_wall_clock(wc: float, job_name: str, crit: dict[str, Any] | None) -> tuple[float, str]:
    if not crit:
        return round(wc, 1), ""
    long_pole = crit.get("long_pole_p50", 0.0) or 0.0
    floor = crit.get("floor_p50", 0.0) or 0.0
    if not long_pole:
        return round(wc, 1), ""
    own = _resolve_job_p50(job_name, crit.get("job_p50") or {})
    if own > 0 and own <= floor:
        return 0.0, ("affected job finishes below the cluster floor — "
                     "runner-minute (bill) only, no wall-clock")
    headroom = max(long_pole - floor, 0.0)
    if wc > headroom:
        return round(headroom, 1), ("wall-clock capped at the critical-path "
                                    "headroom (the next job gates the run)")
    return round(wc, 1), ""



def _concurrent_workflows(
    wf_path: str,
    events_by_wf: dict[str, set[str]],
    crit_by_wf: dict[str, dict[str, Any]],
) -> list[tuple[str, float]]:
    my_events = events_by_wf.get(wf_path) or set()
    if not my_events:
        return []
    primary = next(
        (e for e in ("pull_request", "merge_group", "push") if e in my_events),
        next(iter(sorted(my_events))),
    )
    out: list[tuple[str, float]] = []
    for other, ev in events_by_wf.items():
        if other == wf_path or primary not in ev:
            continue
        oc = crit_by_wf.get(other) or {}
        lp = (oc.get("long_pole_p50", 0.0) or 0.0) or (oc.get("concurrent_wall_p50", 0.0) or 0.0)
        if lp > 0:
            out.append((other, lp))
    out.sort(key=lambda kv: -kv[1])
    return out


def _cap_wall_clock_cross_workflow(
    wc: float, wf_path: str, crit: dict[str, Any] | None,
    concurrent: list[tuple[str, float]],
) -> tuple[float, str]:
    if not concurrent or not crit:
        return round(wc, 1), ""
    long_pole = crit.get("long_pole_p50", 0.0) or 0.0
    if not long_pole:
        return round(wc, 1), ""
    slowest_sibling = concurrent[0][1]
    headroom = max(long_pole - slowest_sibling, 0.0)
    if wc <= headroom:
        return round(wc, 1), ""
    sib_path, sib_lp = concurrent[0]
    base = _wf_basename(sib_path)
    if headroom <= 0:
        return 0.0, (f"no wall-clock saving — `{base}` ({sib_lp:.0f}s) runs "
                     f"concurrently on the same trigger and gates the PR, so "
                     f"shortening this workflow doesn't reduce the developer's wait")
    return round(headroom, 1), (
        f"wall-clock capped at the cross-workflow floor — `{base}` "
        f"({sib_lp:.0f}s) runs concurrently on the same trigger, so the saving "
        f"floors there (not the full per-workflow figure)")



PrPopulation = tuple[float, tuple[tuple[str, float], ...]]


@dataclass(frozen=True)
class WallClockContext:
    workflow: str = ""
    crit: dict[str, Any] | None = None
    concurrent: tuple[tuple[str, float], ...] = ()
    affected_jobs: tuple[str, ...] = ()
    events: tuple[str, ...] = ()
    pr_checks: tuple[tuple[str, float], ...] = ()
    own_check_names: frozenset[str] = frozenset()
    pr_check_populations: tuple[PrPopulation, ...] = ()
    pr_check_populations_complete: tuple[bool, ...] = ()
    chain_members: frozenset[str] = frozenset()
    chain_p50_s: float = 0.0
    chain_win_s: float = 0.0
    commit_wall_facts: tuple[tuple[Any, ...], ...] = ()
    cluster_floor_lever: bool = False


@dataclass(frozen=True)
class BoundResult:
    value: float
    reason: str | None = None


@dataclass(frozen=True)
class WallClockResult:
    raw_s: float
    effective_s: float
    derivation: list[tuple[str, float, float, str]] = field(default_factory=list)


@dataclass(frozen=True)
class CommitProjection:
    projected_s: float
    multiple: float | None


def project_commit_wall(
    wall_s: float,
    slowest_job_s: float,
    next_longest_s: float,
    job_speedup: float,
    *,
    chain_s: float | None = None,
    pole_s: float | None = None,
    runner_up_s: float | None = None,
    round_result: bool = True,
) -> CommitProjection:
    wall = max(float(wall_s), 0.0)
    slowest = max(float(slowest_job_s), 0.0)
    next_longest = max(float(next_longest_s), 0.0)
    speedup = float(job_speedup)
    if speedup <= 0:
        raise ValueError("job_speedup must be greater than zero")

    chain_values = (chain_s, pole_s, runner_up_s)
    if all(value is None for value in chain_values):
        projected = wall - slowest + max(slowest / speedup, next_longest)
    elif any(value is None for value in chain_values):
        raise ValueError(
            "chain_s, pole_s and runner_up_s must be supplied together"
        )
    else:
        chain = max(float(chain_s), 0.0)
        pole = max(float(pole_s), 0.0)
        runner_up = max(float(runner_up_s), 0.0)
        if pole > chain:
            raise ValueError("pole_s cannot exceed chain_s")
        unchanged = max(wall - max(chain, runner_up), 0.0)
        projected_path = max(chain - pole + pole / speedup, runner_up)
        projected = unchanged + projected_path

    projected = max(projected, 0.0)
    if round_result:
        projected = round(projected, 1)
    multiple = round(wall / projected, 2) if projected > 0 else None
    return CommitProjection(projected, multiple)


def _affected_floor_p50(ctx: WallClockContext) -> float:
    jp = (ctx.crit or {}).get("job_p50") or {}
    vals = [v for v in (_resolve_job_p50(j, jp) for j in ctx.affected_jobs) if v > 0]
    return max(vals) if vals else 0.0


def bound_within_workflow(value: float, ctx: WallClockContext) -> BoundResult:
    crit = ctx.crit
    if not crit:
        return BoundResult(round(value, 1))
    long_pole = crit.get("long_pole_p50", 0.0) or 0.0
    floor = crit.get("floor_p50", 0.0) or 0.0
    if not long_pole:
        return BoundResult(round(value, 1))
    own = _affected_floor_p50(ctx)
    if own > 0 and own <= floor:
        return BoundResult(0.0, "affected job finishes below the cluster floor — "
                                "runner-minute (bill) only, no wall-clock")
    headroom = max(long_pole - floor, 0.0)
    if value > headroom:
        return BoundResult(round(headroom, 1),
                           "wall-clock capped at the critical-path headroom "
                           "(the next job gates the run)")
    return BoundResult(round(value, 1))


_DEVELOPER_FACING_EVENTS = ("pull_request", "merge_group")


def bound_developer_facing(value: float, ctx: WallClockContext) -> BoundResult:
    if value <= 0 or not ctx.events:
        return BoundResult(round(value, 1))
    if any(e in _DEVELOPER_FACING_EVENTS for e in ctx.events):
        return BoundResult(round(value, 1))
    return BoundResult(0.0,
                       "workflow runs only on non-developer-facing triggers "
                       f"({', '.join(sorted(ctx.events))}) — its wall-clock is "
                       "post-merge/scheduled time, not developer PR wait; "
                       "runner-minute (bill) saving only")


def bound_measured_critical_path(value: float, ctx: WallClockContext) -> BoundResult:
    if value <= 0 or not ctx.pr_checks:
        return BoundResult(round(value, 1))
    if not ctx.own_check_names:
        return BoundResult(0.0, (
            "not on the developer's critical path — this finding's workflow has "
            "no sampled run on a representative PR (modeled estimate only), so a "
            "saving here removes no measured PR wait; runner-minute / hygiene "
            "value only"))
    pops = ctx.pr_check_populations or ((1.0, ctx.pr_checks),)
    _chain_on = bool(ctx.chain_members) and ctx.chain_p50_s > 0
    _cluster = ctx.cluster_floor_lever
    _own_in_chain = _chain_on and not _cluster and bool(ctx.own_check_names & ctx.chain_members)
    if _own_in_chain:
        _member_span = max((d for _share, checks in pops for n, d in checks
                            if n in (ctx.own_check_names & ctx.chain_members)),
                           default=0.0)
        _chain_for_projection = max(ctx.chain_p50_s, _member_span)
        _runner_up = max(_chain_for_projection - ctx.chain_win_s, 0.0)
        _remaining = max(_member_span - value, 0.0)
        _speedup = (_member_span / _remaining
                    if _remaining > 0 else float("inf"))
        _projection = project_commit_wall(
            _chain_for_projection,
            _member_span,
            _runner_up,
            _speedup,
            chain_s=_chain_for_projection,
            pole_s=_member_span,
            runner_up_s=_runner_up,
            round_result=False,
        )
        cap = max(0.0, min(
            value,
            _chain_for_projection - _projection.projected_s,
            _member_span,
        ))
        if round(cap, 1) >= round(value, 1):
            return BoundResult(round(value, 1))
        _bound_via = ("chain's headroom" if ctx.chain_win_s <= _member_span
                      else "member's own span")
        return BoundResult(round(cap, 1), (
            f"chain member — `needs:` serializes it, so time cut here comes 1:1 "
            f"off the chain wait, capped at the {_bound_via} "
            f"(~{min(ctx.chain_win_s, _member_span):.0f}s)"))
    weighted = 0.0
    completion_aligned = len(ctx.pr_check_populations_complete) == len(pops)
    per_pop: list[tuple[float, float, str | None, float, float, bool, bool, bool]] = []
    for pop_idx, (share, checks) in enumerate(pops):
        own = [d for n, d in checks if n in ctx.own_check_names]
        others = [(n, d) for n, d in checks if n not in ctx.own_check_names]
        if _chain_on and not _cluster:
            others = [(n, d) for n, d in others if n not in ctx.chain_members]
            others.append(("the gate chain", ctx.chain_p50_s))
        own_max = max(own) if own else 0.0
        if own_max <= 0:
            cap, floor_name, floor = 0.0, None, 0.0
            unknown = incomplete = single_check = False
        elif not others:
            complete = (completion_aligned
                        and ctx.pr_check_populations_complete[pop_idx])
            cap, floor_name, floor = (
                (min(value, own_max), None, 0.0)
                if len(pops) == 1 or complete else (0.0, None, 0.0))
            unknown = len(pops) > 1 and not complete
            incomplete = unknown and completion_aligned
            single_check = len(pops) > 1 and complete
        else:
            floor_name, floor = max(others, key=lambda kv: kv[1])
            cap = max(0.0, min(value, own_max - floor))
            unknown = incomplete = single_check = False
        weighted += share * cap
        per_pop.append((share, cap, floor_name, floor, own_max, unknown,
                        incomplete, single_check))
    weighted = round(weighted, 1)
    if weighted >= round(value, 1):
        return BoundResult(round(value, 1))  # nothing gated it in any population
    if len(pops) == 1:
        _, cap, floor_name, floor, own_max, _unknown, _incomplete, _single = per_pop[0]
        if cap <= 0:
            _kind = ("gates the merge as a serialized whole"
                     if floor_name == "the gate chain"
                     else "is a slower concurrent check on a representative PR and "
                          "gates the merge")
            return BoundResult(0.0, (
                f"no wall-clock saving — `{floor_name}` ({floor:.0f}s) {_kind}; this "
                f"workflow's slowest check is only {own_max:.0f}s, so shortening it "
                f"doesn't move the developer's wait"))
        if floor_name is None:
            return BoundResult(weighted, (
                "wall-clock capped at this check's observed span "
                f"({own_max:.0f}s) — it was the only check in the sampled "
                "population, so there is no concurrent floor"))
        return BoundResult(weighted, (
            f"wall-clock capped at the measured critical-path floor — `{floor_name}` "
            f"({floor:.0f}s) sets the concurrent merge-gate floor on a representative PR"))
    total = len(per_pop)
    unknown_n = sum(1 for row in per_pop if row[5])
    incomplete_n = sum(1 for row in per_pop if row[6])
    known = [row for row in per_pop if not row[5]]
    zero = [row for row in known if row[1] <= 0]
    single = [row for row in known if row[1] > 0 and row[7]]
    positive = [row for row in known if row[1] > 0 and not row[7]]

    def _duration(seconds: float) -> str:
        whole = max(0, round(seconds))
        hours, rem = divmod(whole, 3600)
        minutes, secs = divmod(rem, 60)
        if hours:
            return f"{hours}h {minutes:02d}m {secs:02d}s"
        if minutes:
            return f"{minutes}m {secs:02d}s"
        return f"{secs}s"

    clauses: list[str] = []
    if zero:
        names = {str(row[2]) for row in zero if row[2]}
        all_zero_rows_name_a_floor = all(row[2] for row in zero)
        suffix = (f" where `{next(iter(names))}` runs"
                  if len(names) == 1 and all_zero_rows_name_a_floor
                  else " where another check runs longer")
        clauses.append(f"0 on {len(zero)} of {total} PRs{suffix}")
    if positive:
        caps = {round(row[1], 1) for row in positive}
        if len(caps) == 1:
            cap = next(iter(caps))
            other = "the other " if zero and len(zero) + len(positive) == total else ""
            clauses.append(f"up to {_duration(cap)} on {other}{len(positive)} of {total} PRs")
        else:
            for cap in sorted(caps):
                count = sum(1 for row in positive if round(row[1], 1) == cap)
                clauses.append(f"up to {_duration(cap)} on {count} of {total} PRs")
    if single:
        by_cap: dict[float, int] = {}
        for row in single:
            cap = round(row[1], 1)
            by_cap[cap] = by_cap.get(cap, 0) + 1
        for cap, count in sorted(by_cap.items()):
            other = "the other " if zero and len(zero) + count == total else ""
            clauses.append(
                f"up to {_duration(cap)} on {other}{count} of {total} PRs "
                "where it was the only check")
    if incomplete_n:
        clauses.append(
            f"unknown on {incomplete_n} of {total} PRs with an incomplete check-runs read")
    legacy_unknown_n = unknown_n - incomplete_n
    if legacy_unknown_n:
        clauses.append(
            f"unknown on {legacy_unknown_n} of {total} PRs with a missing sibling observation")
    maximum = max((row[1] for row in known), default=0.0)
    split = "; ".join(clauses)
    return BoundResult(weighted, (
        f"per-PR measured floor — {split}; the maximum per-PR saving is {maximum:.0f}s; "
        f"the population-weighted expected Δ is {_duration(weighted)} of the "
        f"{_duration(value)} raw saving"))


def bound_cross_workflow(value: float, ctx: WallClockContext) -> BoundResult:
    if ctx.pr_checks:
        return BoundResult(round(value, 1))  # measured bound handled it
    v, note = _cap_wall_clock_cross_workflow(
        value, ctx.workflow, ctx.crit, list(ctx.concurrent))
    return BoundResult(v, note or None)


def bound_commit_projection(value: float, ctx: WallClockContext) -> BoundResult:
    if value <= 0 or not ctx.commit_wall_facts:
        return BoundResult(round(value, 1))
    caps: list[float] = []
    for fact in ctx.commit_wall_facts:
        wall, slowest, next_longest = fact[:3]
        chain = fact[3] if len(fact) > 3 else slowest
        if wall <= 0:
            continue
        paths = fact[4] if len(fact) > 4 else ()
        if paths:
            original_path = max(float(path[0]) for path in paths)
            projected_path = max(
                float(path[0]) - min(value, float(path[1]))
                if bool(path[2]) else float(path[0])
                for path in paths
            )
            caps.append(max(0.0, original_path - projected_path))
            continue
        if slowest <= 0:
            caps.append(0.0)
            continue
        remaining = max(slowest - value, 0.0)
        speedup = slowest / remaining if remaining > 0 else float("inf")
        projected = project_commit_wall(
            wall, slowest, next_longest, speedup,
            **({"chain_s": chain, "pole_s": slowest, "runner_up_s": next_longest}
               if chain > slowest else {}))
        caps.append(max(0.0, wall - projected.projected_s))
    if not caps:
        return BoundResult(round(value, 1))
    cap = round(float(statistics.mean(caps)), 1)
    if cap >= round(value, 1):
        return BoundResult(round(value, 1))
    return BoundResult(cap, (
        "whole-commit projection floor — after this job is shortened, the "
        "next-longest job outside its `needs:` chain still gates the sampled commit"))



def credit_detrigger(own_check_s: float, other_check_s: list[float]) -> float:
    if own_check_s <= 0:
        return 0.0
    floor = max(other_check_s) if other_check_s else 0.0
    return round(max(own_check_s - floor, 0.0), 1)


@dataclass(frozen=True)
class SharedSubstepCredit:
    wall_clock_s: float
    runner_min_s: float
    job_count: int

    def __post_init__(self) -> None:
        if self.wall_clock_s < 0 or self.runner_min_s < 0 or self.job_count < 1:
            raise ValueError(
                f"invalid SharedSubstepCredit: wall_clock_s={self.wall_clock_s}, "
                f"runner_min_s={self.runner_min_s}, job_count={self.job_count}")


def credit_shared_substep(step_p50_s: float, warm_floor_s: float,
                          cluster_job_count: int) -> SharedSubstepCredit:
    per_job = max(step_p50_s - max(warm_floor_s, 0.0), 0.0)
    n = max(int(cluster_job_count), 1)
    return SharedSubstepCredit(
        wall_clock_s=round(per_job, 1),
        runner_min_s=round(per_job * n, 1),
        job_count=n,
    )


Bound = Callable[[float, WallClockContext], BoundResult]

CASCADE: list[tuple[str, Bound]] = [
    ("developer-facing", bound_developer_facing),
    ("commit-projection", bound_commit_projection),
    ("measured-critical-path", bound_measured_critical_path),
    ("cross-workflow", bound_cross_workflow),
]


def size_wall_clock(raw_s: float, ctx: WallClockContext,
                    cascade: list[tuple[str, Bound]] | None = None) -> WallClockResult:
    steps = CASCADE if cascade is None else cascade
    quantized_raw_s = round(float(raw_s), 1)
    v = quantized_raw_s
    population_basis: float | None = None
    derivation: list[tuple[str, float, float, str]] = []
    for name, fn in steps:
        if name == "commit-projection":
            population_basis = v
        bound_input = (population_basis
                       if name == "measured-critical-path"
                       and population_basis is not None else v)
        r = fn(bound_input, ctx)
        if r.value > bound_input + 1e-9:
            raise AssertionError(
                f"wall-clock bound {name!r} RAISED the saving "
                f"({bound_input} -> {r.value}); bounds must be monotonic-down")
        bounded = min(v, r.value)
        if abs(bounded - v) > 1e-9:
            if not r.reason:
                raise AssertionError(
                    f"wall-clock bound {name!r} shrank the saving "
                    f"({v} -> {bounded}) without a reason")
            derivation.append((name, round(v, 1), round(bounded, 1), r.reason))
            v = bounded
    return WallClockResult(quantized_raw_s, round(v, 1), derivation)
