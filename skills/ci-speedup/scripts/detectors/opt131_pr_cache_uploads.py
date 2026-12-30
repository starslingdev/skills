"""Cache uploads measured on PRs that can read a compatible default-branch seed."""
from __future__ import annotations

from statistics import median
import re

from . import CollectedRuns, Pattern


MIN_SAMPLED_PRS = 3
MAX_SAMPLED_PRS = 8
MAX_LOG_READS = 24

_TITLE = "Pull requests spend time saving a cache the default branch seeds"  # report-defaults: internal
_RECIPE = "default-branch-cache-writes"  # report-defaults: internal
_ANCHOR = "opt131--pull-requests-spend-time-saving-a-cache-the-default-branch-seeds"  # report-defaults: internal
_CACHE_SAVED = re.compile(
    r"Cache saved with (?:the )?key:\s*([^\s]+)", re.I)  # report-defaults: internal
_CACHE_RESTORED = re.compile(
    r"Cache restored from key:\s*([^\s]+)", re.I)  # report-defaults: internal
_EXACT_HIT = re.compile(
    r"Cache hit occurred on (?:the )?primary key .+, not saving cache\.?$", re.I
)  # report-defaults: internal


def _cache_step(spec, readers, branch):
    """One unambiguous save-capable action on the PR, with OPT96's seed proof."""
    from collect_runs import _opt79_setup_cache_state
    from scan import (_OPT96_SETUP_ACTIONS, _opt96_condition_allows, _opt96_key_pattern,
                      _steps_with_if)

    names, uses_refs, eligible = [], [], []
    for step, condition in _steps_with_if(spec):
        uses = str(step.get("uses") or "").strip()
        if not uses or not _opt96_condition_allows(condition, "pull_request", branch):
            continue
        action = uses.partition("@")[0].lower()
        inputs = step.get("with") or {}
        if not isinstance(inputs, dict):
            continue
        name = " ".join(str(step.get("name") or f"Run {uses}").split())
        names.append(name)
        uses_refs.append(uses)
        if action == "actions/cache":
            if str(inputs.get("lookup-only", False)).lower() not in ("false", "off", "no", ""):
                continue
            key = _opt96_key_pattern(inputs.get("key"))
            if ("key", key) in readers and key:
                eligible.append((name, uses, key))
        elif (action in _OPT96_SETUP_ACTIONS
              and _opt79_setup_cache_state(uses, inputs) == "on"
              and str(inputs.get("cache-read-only", False)).lower() in ("false", "off", "no", "")):
            cache = str(inputs.get("cache", True)).lower()
            if ("setup", f"{action}:{cache}") in readers:
                eligible.append((name, uses, None))
    if (len(eligible) == 1 and names.count(eligible[0][0]) == 1
            and uses_refs.count(eligible[0][1]) == 1):
        return eligible[0]
    return None


def _timed_post(job, name):
    from collect_runs import _step_span

    matches = [step for step in job.get("steps") or []
               if isinstance(step, dict)
               and " ".join(str(step.get("name") or "").split()) == f"Post {name}"]
    if len(matches) != 1:
        return None
    step = matches[0]
    if step.get("conclusion") == "skipped":
        return 0.0, None, None
    span = _step_span(step, job)
    if step.get("conclusion") != "success" or not span:
        return None
    return (span[1] - span[0]).total_seconds(), *span


def _post_cache_outcome(log, names, started, ended):
    from collect_runs import _opt79_restore_step_group, _parse_dt

    grouped = []
    named = False
    for name in dict.fromkeys(names):
        lines, header = _opt79_restore_step_group(log, {"restore": name})
        named |= bool(header)
        grouped.extend(lines)

    # The runner's Node action post path normally prints a generic cleanup
    # marker rather than an action group. Use the matched job step's time window
    # and withhold if another cleanup starts inside it.
    cleanup = False
    saves = set()
    no_save = False
    for line in grouped if named else log.splitlines():
        stamp, _, text = line.partition(" ")
        text = text.strip()
        marker = not named and text == "Post job cleanup."
        save = _CACHE_SAVED.fullmatch(text)
        skip = _EXACT_HIT.fullmatch(text)
        if not (marker or ((named or cleanup) and (save or skip))):
            continue
        when = _parse_dt(stamp)
        if not when or not when.tzinfo or not started <= when <= ended:
            continue
        if marker:
            if cleanup:
                return None
            cleanup = True
        if save:
            saves.add(save.group(1))
        no_save |= bool(skip)
    return saves, no_save


def _saved_archive(job, run, cache, context, log_budget):
    """Seconds spent saving, or None when any link in the proof is missing."""
    from collect_runs import _opt79_restore_step_group, _parse_dt, _TS_PREFIX_RE
    from scan import _opt96_rx

    name, uses, key_pattern = cache
    timed = _timed_post(job, name)
    if timed is None:
        return None
    seconds, started, ended = timed
    if seconds == 0:
        return 0.0
    if log_budget[0] >= MAX_LOG_READS:
        return None
    log_budget[0] += 1
    log = context.job_log(job)
    if not log:
        return None
    outcome = _post_cache_outcome(log, (f"Post {name}", f"Post Run {uses}"), started, ended)
    if outcome is None:
        return None
    saves, no_save = outcome
    if no_save and not saves:
        return 0.0
    if no_save or len(saves) != 1:
        return None
    key = saves.pop()
    if key_pattern and not _opt96_rx(key_pattern, False).fullmatch(key):
        return None
    numbers = {pr.get("number") for pr in run.get("pull_requests") or []
               if isinstance(pr, dict) and type(pr.get("number")) is int}
    if len(numbers) != 1:
        return None
    ref = f"refs/pull/{numbers.pop()}/merge"
    archives = context.cache_entries(key)
    versions = set()
    for row in archives:
        created = _parse_dt(str(row.get("created_at") or "")) if row.get("ref") == ref else None
        if created and created.tzinfo and started <= created <= ended and row.get("version"):
            versions.add(row["version"])
    if len(versions) != 1:
        return None
    # An observed fallback can be older than the PR's primary key. A different
    # version would still miss even when that key is readable across ref scopes.
    restore, _ = _opt79_restore_step_group(log, {"restore": name, "cache_ref": uses})
    restored_keys = {match.group(1) for line in restore
                     if (match := _CACHE_RESTORED.fullmatch(_TS_PREFIX_RE.sub("", line).strip()))}
    if len(restored_keys) > 1:
        return None
    default_keys = sorted(restored_keys | {key})
    if any(row.get("ref") == f"refs/heads/{context.default_branch}"
           and row.get("version") in versions
           for candidate in default_keys for row in context.cache_entries(candidate)):
        return seconds
    return None


def _pr_samples(context, path):
    from collect_runs import _run_config_era

    boundary, eras = context.config_eras.get(path) or (None, None)
    if not boundary:
        return []
    return [run for run in context.runs.get(path) or []
            if run.get("event") == "pull_request" and run.get("conclusion") == "success"
            and _run_config_era(run, boundary, dict(eras or {})) == "post"][:MAX_SAMPLED_PRS]


def detect(context: CollectedRuns):
    from collect_runs import _new_finding, _opt83_match_yaml_job

    branch = context.default_branch
    if (context.tree_dirty or not branch or context.cached_jobs is None
            or context.job_log is None or context.cache_entries is None):
        return
    seeded = {}
    for row in context.seeded_cache_readers:
        if row["default_branch"] == branch:
            key = (row["workflow_file"], row["job"])
            seeded.setdefault(key, set()).add((row["kind"], row["pattern"]))
    log_budget = [0]
    for (path, key), readers in sorted(seeded.items()):
        jobs = (context.workflows.get(path) or {}).get("jobs") or {}
        spec = jobs.get(key)
        if not isinstance(spec, dict) or not (cache := _cache_step(spec, readers, branch)):
            continue
        samples = _pr_samples(context, path)
        if len(samples) < MIN_SAMPLED_PRS:
            continue
        times = []
        job_name = None
        for run in samples:
            rows = context.cached_jobs(run["id"])
            if rows is None:
                break
            observed = []
            for job in rows:
                match = _opt83_match_yaml_job(jobs, str(job.get("name") or ""))
                if match and match[0] == key:
                    observed.append(job)
            if not observed:
                times.append(0.0)
                continue
            if len(observed) != 1:
                break
            job = observed[0]
            if job_name is not None and job_name != job.get("name"):
                break
            if job.get("conclusion") == "skipped":
                times.append(0.0)
                continue
            if job.get("conclusion") != "success":
                break
            job_name = job["name"]
            elapsed = _saved_archive(job, run, cache, context, log_budget)
            if elapsed is None:
                break
            times.append(elapsed)
        if len(times) != len(samples) or not any(times) or not job_name:
            continue
        gate = any(p.get("workflow_file") == path and p.get("job") == job_name
                   and p.get("required_reachable") is not False for p in context.poles)
        post_p50 = round(median(times), 1)
        volume = context.pr_volume(path) if context.pr_volume else None
        saving = round(sum(times) / len(times) * volume / 60, 1) if type(volume) is int and volume > 0 else None
        measured = sum(t > 0 for t in times)
        evidence = (f"The cache post step uploaded a saved archive in {measured} of {len(times)} "
                    f"sampled successful PR runs, with a {post_p50:g}s median including runs "
                    "with no upload. The default branch has a compatible cache archive.")
        reason = "the 30-day PR workflow run count was unavailable"
        note = ("Ceiling from sampled post-step time; keep cache restores and the default-branch "
                "writer. Measure the new workflow before claiming the realized saving.")
        finding = _new_finding(
            "OPT131", "MEDIUM", _TITLE, path, job_name, evidence, _RECIPE, _ANCHOR, 0,
            wc_p50=post_p50 if gate else 0.0, rm=saving, size_note=note,
            realization="tail" if gate and post_p50 else "none")
        finding["post_cache_upload"] = {
            "seconds": times, "sampled_prs": len(times), "p50_seconds": post_p50,
            "pr_runs_30d": volume, "gates": gate,
        }
        if saving is None:
            finding["runner_min_unsized_reason"] = reason
        yield finding


PATTERN = Pattern(id="OPT131", kind="measured", detect=detect, sizing={"model": "measured"})
