"""Default-branch runs that repeat what the merge queue already passed."""

from __future__ import annotations

from collections.abc import Iterable
import json
import logging
import re
from typing import Any

from . import CollectedRuns, Pattern

logger = logging.getLogger("ci-speedup.detectors.opt125")

MIN_REPEATED_RUNS = 5
MAX_COMPARED_RUNS = 8

_TITLE = "Default branch re-runs what the merge queue already passed"  # report-defaults: internal
_FIX_STRATEGY = "drop-queue-tested-main-rerun"  # report-defaults: internal
_ANCHOR = "opt125--default-branch-re-runs-what-the-merge-queue-already-passed"  # report-defaults: internal
_EXPRESSION = re.compile(r"\$\{\{.*?\}\}", re.S)  # report-defaults: internal
# A pull-request comparison reads the same on a push and in the queue.
_PR_COMPARISON = re.compile(
    r"github\.event_name\s*[!=]=\s*(['\"])pull_request\1")  # report-defaults: internal
_EVENT_VALUE = re.compile(
    r"github\.(?:event_name|ref|ref_name|base_ref|head_ref|event\.(?!pull_request\b)\w+)\b"
    r"|\bGITHUB_(?:EVENT_NAME|EVENT_PATH|REF|REF_NAME|BASE_REF|HEAD_REF)\b"
)  # report-defaults: internal
_CACHE_ACTIONS = ("actions/cache", "actions/cache/save")  # report-defaults: internal


def _completed(run: dict[str, Any], event: str) -> bool:
    return run.get("event") == event and run.get("status") == "completed"


def repeated_runs(runs: Iterable[dict[str, Any]], branch: str
                  ) -> list[tuple[dict[str, Any], dict[str, Any]]] | None:
    """(default-branch run, passing queue run of the same commit), newest first.

    None when any default-branch run in the window lacks a passing queue run: that
    run may be the only proof of its commit. Runs older than the first finished
    queue run are ignored, since their queue run can sit beyond the cached page."""
    rows = list(runs)
    queue = [run for run in rows if _completed(run, "merge_group")]
    if not queue:
        return None
    passed = {str(run.get("head_sha")): run for run in queue
              if run.get("conclusion") == "success" and run.get("head_sha")}
    window_start = min(str(run.get("updated_at") or "") for run in queue)
    pairs = []
    for run in rows:
        if (not _completed(run, "push") or run.get("head_branch") != branch
                or run.get("conclusion") == "skipped"):
            continue
        proof = passed.get(str(run.get("head_sha")))
        if proof is not None:
            pairs.append((run, proof))
        elif str(run.get("created_at") or "") >= window_start:
            return None
    return sorted(pairs, key=lambda pair: str(pair[0].get("created_at") or ""), reverse=True)


def _matching_jobs(name: str, jobs: dict[str, Any]) -> set[str]:
    """The YAML jobs a runtime job name can belong to; exact names win."""
    exact, templated = set(), set()
    for key, job in jobs.items():
        label = job.get("name") if isinstance(job, dict) else None
        label = label if isinstance(label, str) and label.strip() else str(key)
        body = ".*".join(re.escape(part) for part in _EXPRESSION.split(label))
        if re.fullmatch(body + r"(?: \(.*\)| / .*)?", name, re.S):
            (templated if "${{" in label else exact).add(str(key))
    return exact or templated


def _executed_steps(job: dict[str, Any]) -> set[str]:
    return {str(step.get("name")) for step in job.get("steps") or []
            if step.get("conclusion") not in (None, "skipped", "cancelled")}


def _main_only(push: list[dict[str, Any]], queue: list[dict[str, Any]]) -> set[str]:
    """Runtime names of default-branch jobs that did work the queue run did not pass."""
    proven: dict[str, set[str]] = {}
    for job in queue:
        if job.get("conclusion") == "success":
            proven.setdefault(str(job.get("name")), set()).update(_executed_steps(job))
    return {str(job.get("name")) for job in push
            if job.get("conclusion") not in ("skipped", "cancelled")
            and not (str(job.get("name")) in proven
                     and _executed_steps(job) <= proven[str(job.get("name"))])
            } | {str(job.get("name")) for job in push
                 if job.get("conclusion") == "cancelled"
                 and str(job.get("name")) not in proven}


def _unsettled(job: dict[str, Any], workflow: dict[str, Any], branch: str,
               package_json: Any) -> str | None:
    """Why a repeated job may still be needed on the default branch, or None."""
    from collect_runs import _opt79_setup_cache_state
    from scan import _OPT96_NON_CACHING_ACTIONS, _OPT96_SETUP_ACTIONS, _opt96_condition_allows

    if job.get("uses"):
        return "calls a reusable workflow this audit did not read"
    # Conditions count too: two steps with one name can split by event.
    texts: list[Any] = [job.get("env"), workflow.get("env"), job.get("if")]
    cache = None
    for step in job.get("steps") or []:
        if not isinstance(step, dict) or not _opt96_condition_allows(step.get("if"), "push", branch):
            continue
        texts += [step.get("if"), step.get("run"), step.get("with"), step.get("env")]
        uses = str(step.get("uses") or "")
        action = uses.split("@", 1)[0].strip().lower()
        if not action:
            continue
        if action in _CACHE_ACTIONS:
            cache = "may save a cache that pull requests restore"
        elif action in _OPT96_SETUP_ACTIONS:
            inputs = step.get("with") if isinstance(step.get("with"), dict) else {}
            if _opt79_setup_cache_state(uses, inputs, package_json) != "off":
                cache = "may save a cache that pull requests restore"
        elif action not in _OPT96_NON_CACHING_ACTIONS and action != "actions/cache/restore":
            cache = cache or f"uses `{action}`, which may save a cache or publish a result"
    text = _PR_COMPARISON.sub("", json.dumps(texts, default=str))
    if _EVENT_VALUE.search(text):
        return "reads the event or branch name, so its default-branch run may differ"
    return cache


def _needed_by(keys: set[str], jobs: dict[str, Any]) -> set[str]:
    """`keys` plus every job they wait on, directly or not."""
    seen: set[str] = set()
    pending = list(keys)
    while pending:
        key = pending.pop()
        if key in seen or not isinstance(jobs.get(key), dict):
            continue
        seen.add(key)
        needs = jobs[key].get("needs") or []
        pending += [str(need) for need in ([needs] if isinstance(needs, str) else needs)]
    return seen


def _followers(path: str, workflow: dict[str, Any], workflows: Any) -> list[str]:
    """Workflows started by this one's completion."""
    from collect_runs import _wf_on
    from scan import _opt96_list

    names = {str(workflow.get("name") or path), path}
    found = []
    for other, doc in workflows.items():
        on = _wf_on(doc) if isinstance(doc, dict) else None
        trigger = on.get("workflow_run") if isinstance(on, dict) else None
        if isinstance(trigger, dict) and names & set(_opt96_list(trigger.get("workflows"))):
            found.append(other.rsplit("/", 1)[-1])
    return sorted(found)


def _package_json(context: CollectedRuns) -> Any:
    if context.root is None:
        return None
    try:
        return json.loads((context.root / "package.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def _minutes(value: float) -> str:
    return f"{value:.1f}" if value >= 1 else f"{value:.2f}"


def _names(values: Iterable[str]) -> str:
    return ", ".join(f"`{value}`" for value in sorted(values))


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from collect_runs import (
        _duration_s, _measured_evidence, _new_finding, _on_has_event,
        _opt107_job_is_side_effect, _opt107_side_effect_job_names, _run_config_era,
        _wf_is_release_like, _wf_on)

    branch = context.default_branch
    if (not branch or context.tree_dirty or context.cached_jobs is None
            or context.sample_jobs is None):
        return
    checked_bypass: list[bool | None] = []
    for path, workflow in context.workflows.items():
        jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
        on = _wf_on(workflow) if isinstance(workflow, dict) else None
        if (not isinstance(jobs, dict) or not _on_has_event(on, "push")
                or not _on_has_event(on, "merge_group") or _wf_is_release_like(path, workflow)):
            continue
        pairs = repeated_runs(context.all_status_runs.get(path) or (), branch)
        # The job lists are read against today's file, so only runs of it count.
        boundary, content_era = context.config_eras.get(path) or (None, None)
        pairs = [pair for pair in pairs or () if boundary and _run_config_era(
            pair[0], boundary, dict(content_era or {})) == "post"] if pairs is not None else None
        if pairs is None or len(pairs) < MIN_REPEATED_RUNS:
            logger.debug("OPT125 %s: not every default-branch run repeats a passed queue run, "
                         "or too few runs of the current workflow do", path)
            continue
        # One answer for the whole repository: read the queue rules once.
        if not checked_bypass:
            checked_bypass.append(context.queue_bypass() if context.queue_bypass else None)
        bypass = checked_bypass[0]
        if bypass:
            logger.debug("OPT125 %s: the merge queue has a bypass list", path)
            continue

        compared = pairs[:MAX_COMPARED_RUNS]
        missing = [run for pair in compared for run in pair
                   if context.cached_jobs(run["id"]) is None]
        if missing:
            context.sample_jobs(missing)
        read = [(push, queue) for push, queue in
                ((context.cached_jobs(run["id"]), context.cached_jobs(proof["id"]))
                 for run, proof in compared) if push and queue]
        if len(read) < MIN_REPEATED_RUNS:
            if context.withhold:
                context.withhold(path, ["OPT125"],
                                 "the job lists of its merge-queue and default-branch runs "
                                 "could not be read")
            continue

        # Work only the default branch does stays, with every job it waits on.
        side_effects = _opt107_side_effect_job_names(workflow)
        kept: set[str] = set()
        names: dict[str, set[str]] = {}
        for push, queue in read:
            different = _main_only(push, queue)
            for job in push:
                name = str(job.get("name"))
                keys = names.setdefault(name, _matching_jobs(name, jobs))
                if name in different or _opt107_job_is_side_effect(name, side_effects):
                    kept |= keys or {name}
        kept |= _needed_by(kept, jobs)
        package_json = _package_json(context)
        unsettled = {key: reason for key, job in jobs.items() if isinstance(job, dict)
                     and (reason := _unsettled(job, workflow, branch, package_json))}
        # A summary job goes or stays with the jobs it waits on, and anything an
        # unconfirmed job waits on has to stay if that job does.
        unsettled = {**{key: "waits on a job that still needs confirming" for key in jobs
                        if (_needed_by({key}, jobs) - {key}) & unsettled.keys()}, **unsettled}
        unsettled = {**{key: "a job that still needs confirming waits on it"
                        for key in _needed_by(set(unsettled), jobs)}, **unsettled}

        priced: dict[str, float] = {}
        waiting: dict[str, str] = {}
        staying: set[str] = set()
        for push, _ in read:
            for job in push:
                name = str(job.get("name"))
                seconds = _duration_s(job.get("started_at"), job.get("completed_at"))
                if job.get("conclusion") == "skipped" or not seconds or seconds <= 0:
                    continue
                keys = names[name]
                if not keys or keys & kept or name in kept:
                    staying.add(name)
                elif reason := next((unsettled[key] for key in sorted(keys) if key in unsettled), None):
                    waiting[name] = reason
                else:
                    priced[name] = priced.get(name, 0.0) + seconds / 60
        if not priced and not waiting:
            continue

        followers = _followers(path, workflow, context.workflows)
        per_run = sum(priced.values()) / len(read)
        saving, volume = None, None
        if bypass is None:
            reason = ("whether anyone can bypass the merge queue could not be read; confirm "
                      "nobody can before removing these runs")
        elif followers:
            reason = f"{_names(followers)} starts when this workflow finishes and may need the run"
        elif not priced:
            reason = "every repeated job may still fill a cache or do default-branch work"
        else:
            volume = context.push_volume(path) if context.push_volume else None
            saving = round(per_run * volume, 1) if volume else None
            reason = "the 30-day default-branch push count was unavailable"
        evidence = (
            f"{len(pairs)} of {len(pairs)} sampled `{branch}` runs repeated a commit that the "
            f"merge queue had already passed in this workflow. {len(read)} of those pairs were "
            f"compared job by job.")
        if priced:
            evidence += (f" {_names(priced)} ran the same steps both times and cost "
                         f"{_minutes(per_run)} runner-min per `{branch}` run.")
        for name, why in sorted(waiting.items()):
            evidence += f" `{name}` also repeats but {why}; confirm that before removing it."
        if staying:
            evidence += f" Keep {_names(staying)}: work the queue did not do, or work that depends on it."
        note = ("The merge wait does not change: these runs start after the merge. " + (
            f"Estimate: {_minutes(per_run)} runner-min per run x {volume} `{branch}` pushes in 30 days."
            if saving is not None else f"Runner-minute saving: unsized ({reason})."))
        finding = _new_finding(
            "OPT125", "MEDIUM", _TITLE, path, "", evidence, _FIX_STRATEGY, _ANCHOR, 0,
            wc_p50=0.0, rm=saving, size_note=note, realization="none",
            measured_evidence=_measured_evidence(
                ["Workflow", "Runs already passed by the queue", "Repeated compute per run"],
                [[f"`{path}`", f"{len(pairs)} of {len(pairs)}", f"{_minutes(per_run)} runner-min"]],
                summary=evidence, note=note))
        finding["affected_jobs"] = sorted(priced or waiting)
        finding["queue_repeat"] = {
            "pairs": len(pairs), "compared": len(read), "bypass_read": bypass is not None,
            "unconfirmed_jobs": dict(sorted(waiting.items())), "kept_jobs": sorted(staying),
        }
        if saving is None:
            finding["runner_min_unsized_reason"] = reason
        else:
            finding["monthly_estimate_basis"] = {
                "runs_30d": volume, "sampled_runs": len(read),
                "sample_saving_min": round(sum(priced.values()), 1), "cap_min": saving}
        yield finding


PATTERN = Pattern(id="OPT125", kind="measured", detect=detect, sizing={"model": "measured"})
