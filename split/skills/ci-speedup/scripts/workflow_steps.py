
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

PARALLEL_KEY = "parallel"
CONTROL_KEYS: tuple[str, ...] = ("wait", "wait-all", "cancel")
WALK_MAX_DEPTH = 64
WALK_MAX_NODES = 10_000

MALFORMED_KINDS: dict[str, str] = {
    "not_a_list": "the value is not a list of steps",
    "contains_itself": "the list contains itself",
    "nested_too_deep": f"nested more than {WALK_MAX_DEPTH} groups deep",
    "too_many_steps": "more steps than the walk reads (a YAML alias fan-out)",
    "non_mapping_step": "an item in it is not a step",
}


@dataclass(frozen=True)
class LeafStep:
    step: dict[str, Any]
    index: int                  # position among the job's leaf steps, 0-based
    in_parallel_group: bool
    group: int | None           # running id shared under one top-level group
    background: bool            # `background: true`, or a child of a group
    inherited_if: str | None = None


@dataclass
class StepWalk:
    leaves: list[LeafStep] = field(default_factory=list)
    groups: int = 0             # `parallel:` groups, nested ones included
    steps_in_groups: int = 0    # leaf steps read from inside a group
    background: int = 0         # leaf steps that run in the background
    control_steps: int = 0      # `wait:` / `wait-all:` / `cancel:` skipped
    malformed_groups: int = 0   # not a list / contains itself / too deep: not read
    invalid_groups: int = 0     # beside `run:`/`uses:` on one step: read anyway
    malformed_reasons: list[str] = field(default_factory=list)
    control_names: list[str] = field(default_factory=list)

    def steps(self) -> list[dict[str, Any]]:
        return [leaf.step for leaf in self.leaves]


def is_group_step(step: Any) -> bool:
    return isinstance(step, dict) and PARALLEL_KEY in step


def _is_leaf(step: dict[str, Any]) -> bool:
    return "run" in step or "uses" in step


def is_control_step(step: Any) -> bool:
    return (isinstance(step, dict) and "run" not in step and "uses" not in step
            and any(k in step for k in CONTROL_KEYS))


def _truthy(v: Any) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() == "true")


def _and_if(outer: str | None, inner: Any) -> str | None:
    if inner is None or (isinstance(inner, str) and not inner.strip()):
        return outer
    if outer is None:  # a flat step's own `if:` comes back exactly as written
        return inner if isinstance(inner, str) else str(inner)
    return f"({outer}) && ({str(inner).strip()})"


def effective_if(leaf: LeafStep) -> str | None:
    return _and_if(leaf.inherited_if, leaf.step.get("if"))


def walk_steps(steps: Any) -> StepWalk:
    walk = StepWalk()
    stopped = False  # the walk budget was reached: read nothing more

    def _leaf(item: dict[str, Any], group: int | None, cond: str | None) -> None:
        bg = group is not None or _truthy(item.get("background"))
        walk.leaves.append(LeafStep(step=item, index=len(walk.leaves),
                                    in_parallel_group=group is not None,
                                    group=group, background=bg, inherited_if=cond))
        if group is not None:
            walk.steps_in_groups += 1
        if bg:
            walk.background += 1

    def _visit(items: Any, group: int | None, cond: str | None,
               path: frozenset[int], depth: int) -> None:
        nonlocal stopped
        if not isinstance(items, list):
            return
        path = path | {id(items)}  # the lists on THIS branch: a repeat is a cycle
        dropped_child = False
        for item in items:
            if stopped:
                return
            if not isinstance(item, dict):
                if depth > 0 and not dropped_child:
                    dropped_child = True
                    walk.malformed_groups += 1
                    walk.malformed_reasons.append("non_mapping_step")
                continue
            if is_group_step(item):
                if len(walk.leaves) + walk.groups >= WALK_MAX_NODES:
                    walk.groups += 1
                    walk.malformed_groups += 1
                    walk.malformed_reasons.append("too_many_steps")
                    stopped = True
                    return
                walk.groups += 1
                if _is_leaf(item):
                    _leaf(item, group, cond)
                children = item.get(PARALLEL_KEY)
                bad = ("not_a_list" if not isinstance(children, list)
                       else "contains_itself" if id(children) in path
                       else "nested_too_deep" if depth >= WALK_MAX_DEPTH else None)
                if bad:
                    walk.malformed_groups += 1
                    walk.malformed_reasons.append(bad)
                    continue
                if _is_leaf(item):
                    walk.invalid_groups += 1
                _visit(children, group if group is not None else walk.groups,
                       _and_if(cond, item.get("if")), path, depth + 1)
                continue
            if is_control_step(item):
                walk.control_steps += 1
                if isinstance(item.get("name"), str) and item["name"].strip():
                    walk.control_names.append(item["name"])
                continue
            _leaf(item, group, cond)

    _visit(steps, None, None, frozenset(), 0)
    return walk


def job_walk(job: Any) -> StepWalk:
    return walk_steps(job.get("steps") if isinstance(job, dict) else None)


def job_leaf_steps(job: Any) -> list[dict[str, Any]]:
    return job_walk(job).steps()


def parallel_steps_stats(docs: Iterable[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"groups": 0, "steps_in_groups": 0, "control_steps": 0,
                           "background_steps": 0,
                           "malformed_groups": 0, "malformed_files": [],
                           "malformed_jobs": [], "malformed_reasons": [],
                           "invalid_groups": 0,
                           "invalid_files": [], "invalid_jobs": [],
                           "jobs_with_groups": [], "jobs_with_background": [],
                           "sequential_jobs": []}
    for rel, doc in docs:
        jobs = doc.get("jobs") if isinstance(doc, dict) else None
        if not isinstance(jobs, dict):
            continue
        plain: list[dict[str, Any]] = []
        overlapping = False
        for key, job in jobs.items():
            w = job_walk(job)
            out["groups"] += w.groups
            out["steps_in_groups"] += w.steps_in_groups
            out["control_steps"] += w.control_steps
            row = {"path": rel, "job": str(key)}
            if isinstance(job, dict) and isinstance(job.get("name"), str) and job["name"]:
                row["name"] = job["name"]
            bg_only = sum(1 for lf in w.leaves if lf.background and not lf.in_parallel_group)
            out["background_steps"] += bg_only
            if w.groups:
                out["jobs_with_groups"].append(row)
            if bg_only:
                out["jobs_with_background"].append(dict(row))
            if w.groups or bg_only:
                overlapping = True
            else:
                plain.append(row)
            for kind, n in (("malformed", w.malformed_groups),
                            ("invalid", w.invalid_groups)):
                if not n:
                    continue
                out[f"{kind}_groups"] += n
                jrow: dict[str, Any] = {"path": rel, "job": str(key), "count": n}
                if kind == "malformed":
                    jrow["reasons"] = list(dict.fromkeys(w.malformed_reasons))
                    for r in jrow["reasons"]:
                        if r not in out["malformed_reasons"]:
                            out["malformed_reasons"].append(r)
                out[f"{kind}_jobs"].append(jrow)
                if rel not in out[f"{kind}_files"]:
                    out[f"{kind}_files"].append(rel)
        if overlapping:
            out["sequential_jobs"].extend(plain)
    return out


def parallel_steps_used(stats: dict[str, Any] | None) -> bool:
    return isinstance(stats, dict) and bool(stats.get("groups") or stats.get("control_steps")
                                            or stats.get("background_steps"))


def _files_cell(files: Any) -> str:
    files = [f for f in (files or []) if isinstance(f, str)]
    shown = ", ".join(f"`{f}`" for f in files[:3])
    if len(files) > 3:
        shown += f", and {len(files) - 3} more file(s)"
    return shown


_GROUPS_FEEDS = ("Static detectors read each step inside a `parallel:` group "
                 "as its own step")
_BACKGROUND_FEEDS = ("Static detectors read `background: true` steps, which run "
                     "beside the steps after them, as ordinary steps")
_BOTH_FEEDS = (_GROUPS_FEEDS + "; `background: true` steps, which run beside the "
               "steps after them, are read as ordinary steps")


def parallel_steps_used_for(stats: Any) -> str:
    stats = stats if isinstance(stats, dict) else {}
    groups = int(stats.get("groups") or 0)
    bg = int(stats.get("background_steps") or 0)
    if not bg:
        return _GROUPS_FEEDS
    return _BOTH_FEEDS if groups else _BACKGROUND_FEEDS


def parallel_steps_disclosure(stats: Any) -> str | None:
    if not parallel_steps_used(stats):
        return None
    n = int(stats.get("steps_in_groups") or 0)
    groups = int(stats.get("groups") or 0)
    parts = [f"{n} step(s) inside `parallel:` groups read ({groups} `parallel:` "
             "group(s) seen)"]
    bg = int(stats.get("background_steps") or 0)
    if bg:
        parts.append(f"{bg} `background: true` step(s) read (they run beside the "
                     "steps after them)")
    control = int(stats.get("control_steps") or 0)
    if control:
        parts.append(f"{control} `wait`/`wait-all`/`cancel` control step(s) skipped "
                     "(they run nothing)")
    bad = int(stats.get("malformed_groups") or 0)
    if bad:
        kinds = "; ".join(MALFORMED_KINDS.get(str(k), str(k))
                          for k in (stats.get("malformed_reasons") or [])) or \
            "the value is not a readable list of steps"
        files = _files_cell(stats.get("malformed_files"))
        parts.append(f"**{bad} malformed `parallel:` group(s) not read** ({kinds})"
                     f"{' in ' + files if files else ''}")
    inv = int(stats.get("invalid_groups") or 0)
    if inv:
        files = _files_cell(stats.get("invalid_files"))
        parts.append(f"**{inv} invalid `parallel:` group(s)** (on a step that also "
                     "has `run:` or `uses:`, which GitHub rejects; the steps inside "
                     f"were read as the group's children){' in ' + files if files else ''}")
    return " · ".join(parts)
