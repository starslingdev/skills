"""Compare fixed PR shard counts with a selection-sized plan on the same runs."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
import json
import math
import re
import shlex
from statistics import median
from typing import Any

from . import CollectedRuns, Pattern

_TITLE = "Shard count is fixed across different test selections"  # report-defaults: internal
_FIX = "size-shards-from-selected-files"  # report-defaults: internal
_ANCHOR = "opt24--long-test-job-without-sharding"  # report-defaults: internal
_MIN_RUNS = 4  # report-defaults: tracked
_DURATION_RATIO = 2.0  # report-defaults: tracked
_MAX_LOGS = 12  # report-defaults: tracked
MAX_SELECTOR_LOG_READS = 24  # report-defaults: tracked
_SELECTOR_LOG_LIMIT = 2 * 1024 * 1024  # report-defaults: internal
_MAX_GROWTH = 2  # report-defaults: tracked
_MATRIX_LIMIT = 256  # report-defaults: internal
_OUTPUT = re.compile(r"\$\{\{\s*needs\.([\w-]+)\.outputs\.([\w-]+)\s*\}\}")  # report-defaults: internal
_STEP_OUTPUT = re.compile(r"\$\{\{\s*steps\.([\w-]+)\.outputs\.([\w-]+)\s*\}\}")  # report-defaults: internal
_TWO_COUNTS = re.compile(
    r"\$\{\{\s*fromJSON\(\s*needs\.([\w-]+)\.outputs\.([\w-]+)\s*(<=|<|>=|>)"
    r"\s*(\d{1,8})\s*&&\s*'(\[[0-9, ]+\])'\s*\|\|\s*'(\[[0-9, ]+\])'\s*\)\s*\}\}"
)  # report-defaults: internal
_TEST_COMMAND = re.compile(
    r"^(?:(?:(?:pnpm|npx|yarn|bunx)\s+(?:exec\s+)?)?(?:vitest\s+run|playwright\s+test)"
    r"|bun\s+test)\s+(?P<arguments>[^\n]+)$"
)  # report-defaults: internal
_SELECTION_KEY = re.compile(
    r'(?:^|\s)(?P<quote>")?\$(?:\{(?P<braced>[A-Za-z_]\w*)\}|(?P<bare>[A-Za-z_]\w*))'
    r'(?(quote)")(?=\s|$)'
)  # report-defaults: internal
_SPLIT = re.compile(
    r"(?:^|\s)--shard(?:=|\s+)\$\{\{\s*matrix\.(?P<axis>[\w-]+)\s*\}\}"
    r"/(?P<total>\d{1,3}|\$\{\{\s*strategy\.job-total\s*\}\})(?:$|\s)"
)  # report-defaults: internal
_OPTIONAL_FLAGS = re.compile(r"(?:\s+--(?:passWithNoTests|reporter=[\w-]+))*\s*")  # report-defaults: internal
_SOURCE_FILE = re.compile(r"(?!-)[\w./@, +():-]+\.(?:[cm]?[jt]sx?)", re.I)  # report-defaults: internal
_COUNT = re.compile(r"Selected\s+([0-9]{1,8})\s+test files?\.?$", re.IGNORECASE)  # report-defaults: internal

HANDOFF = (
    "Investigate sizing the shard matrix from the selected test files. Use measured "
    "seconds per selected file and a target duration, with a fixed cap and separate "
    "calibration for full-suite fallback runs. Pass strategy.job-total to the runner.",
    "Handle zero selected tests explicitly. Keep the required check names stable through "
    "an always() summary that rejects a selector failure or missing/cancelled shard. "
    "A successful, explicit empty selection is distinct from a missing shard.",
    "Compare selected files, full-suite fallback coverage, queue times and total "
    "runner minutes on the same PRs. Ensure every file runs exactly once and keep "
    "the change only if the total runner-minute cost does not increase.",
)  # report-defaults: internal


@dataclass(frozen=True)
class Plan:
    test_job: str
    test_step: str | None
    test_command: str
    selector_job: str
    selector_command: str
    first_size: int
    second_size: int | None = None
    cutoff: int | None = None
    operator: str | None = None

    def current_shards(self, files: int) -> int:
        if self.second_size is None or self.cutoff is None:
            return self.first_size
        first = ((self.operator == ">" and files > self.cutoff)
                 or (self.operator == ">=" and files >= self.cutoff)
                 or (self.operator == "<" and files < self.cutoff)
                 or (self.operator == "<=" and files <= self.cutoff))
        return self.first_size if first else self.second_size


@dataclass(frozen=True)
class ShardTiming:
    duration: float
    setup: float
    named_files: int | None


@dataclass(frozen=True)
class Sample:
    files: int
    durations: tuple[float, ...]
    setup: tuple[float, ...]


def _consecutive(values: Any) -> bool:
    return (isinstance(values, list) and 1 <= len(values) <= _MATRIX_LIMIT
            and all(type(value) is int and value == i for i, value in enumerate(values, 1)))


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _source_step(job: dict[str, Any], key: str) -> tuple[dict[str, Any], str] | None:
    from scan import _opt39_step_selects_changed_files, _steps

    output = _mapping(job.get("outputs")).get(key)
    output_ref = _STEP_OUTPUT.fullmatch(output) if isinstance(output, str) else None
    if not output_ref:
        return None
    step_id, step_output = output_ref.groups()
    for step in _steps(job):
        if (isinstance(step, dict) and step.get("id") == step_id
                and isinstance(step.get("run"), str) and not step.get("if")
                and _opt39_step_selects_changed_files(step, step_output)):
            return step, step["run"].strip().splitlines()[0].strip()
    return None


def _plan(workflow: dict[str, Any], job_id: str, job: dict[str, Any]) -> Plan | None:
    from scan import _steps

    jobs = _mapping(workflow.get("jobs"))
    if not isinstance(job, dict) or job.get("if") or job.get("uses"):
        return None
    strategy = job.get("strategy")
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    if not isinstance(matrix, dict) or len(matrix) != 1:
        return None
    groups = [step for step in _steps(job) if isinstance(step, dict)
              and isinstance(step.get("run"), str) and _TEST_COMMAND.fullmatch(step["run"].strip())]
    if len(groups) != 1 or groups[0].get("if") or groups[0].get("continue-on-error"):
        return None
    test = groups[0]
    command = test["run"].strip()
    args = _TEST_COMMAND.fullmatch(command)["arguments"]
    if re.search(r"[;|&<>\x60]|\$\(", args):
        return None
    split = _SPLIT.search(args)
    if not split:
        return None
    axis, total = split.group("axis", "total")
    choices = matrix.get(axis)
    if not isinstance(job.get("runs-on"), str) or "${{" in job["runs-on"]:
        return None
    env = {**_mapping(workflow.get("env")), **_mapping(job.get("env")), **_mapping(test.get("env"))}
    # Leave only the positional file list and known flags after removing sharding.
    # An input to a value-taking option (e.g. --project $FILES) is not the test list.
    positional = _SPLIT.sub(" ", " " + args, count=1)
    refs = [(variable, _OUTPUT.fullmatch(value)) for variable in _SELECTION_KEY.finditer(positional)
            if isinstance(value := env.get(variable["braced"] or variable["bare"]), str)]
    refs += [(match, match) for match in _OUTPUT.finditer(positional)]
    resolved = [(span, ref) for span, ref in refs if ref is not None]
    if len(resolved) != 1:
        return None
    [(span, reference)] = resolved
    if not _OPTIONAL_FLAGS.fullmatch(positional[:span.start()] + " " + positional[span.end():]):
        return None
    selector_id, files_key = reference.groups()
    needs = job.get("needs")
    if selector_id not in (needs if isinstance(needs, list) else [needs]):
        return None
    selector = jobs.get(selector_id)
    if not isinstance(selector, dict) or selector.get("strategy") or selector.get("if"):
        return None
    source = _source_step(selector, files_key)
    if source is None:
        return None
    source_step, source_command = source
    selector_name = selector.get("name", selector_id)
    test_name = job.get("name", job_id)
    if not isinstance(test_name, str) or not test_name or "${{" in test_name:
        return None
    if not isinstance(selector_name, str) or not selector_name or "${{" in selector_name:
        return None
    step_name = test.get("name")
    if step_name is not None and (not isinstance(step_name, str) or "${{" in step_name):
        return None
    if _consecutive(choices) and len(choices) > 1:
        if total.isdigit() and int(total) != len(choices):
            return None
        return Plan(test_name, step_name, command, selector_name, source_command, len(choices))
    condition = _TWO_COUNTS.fullmatch(choices) if isinstance(choices, str) else None
    if condition is None or condition[1] != selector_id or total.isdigit():
        return None
    count_source = _source_step(selector, condition[2])
    if count_source is None or count_source[0] is not source_step:
        return None
    try:
        first, second = json.loads(condition[5]), json.loads(condition[6])
    except ValueError:
        return None
    if not all(_consecutive(values) for values in (first, second)) or len(first) == len(second):
        return None
    return Plan(test_name, step_name, command, selector_name, source_command,
                len(first), len(second), int(condition[4]), condition[3])


def _expanded_file_count(name: str, prefix: str, suffix: str) -> int | None:
    """A direct Actions expression must expand to positional test files."""
    if not name.startswith(prefix) or not name.endswith(suffix):
        return None
    value = name[len(prefix):len(name) - len(suffix)]
    if re.search(r"[;|&<>\x60$\r\n]", value):
        return None
    try:
        files = shlex.split(value)
    except ValueError:
        return None
    if (not files or len(files) != len(set(files))
            or any(not _SOURCE_FILE.fullmatch(path) for path in files)):
        return None
    return len(files)


def _test_timing(shard: dict[str, Any], plan: Plan, index: int, total: int) -> ShardTiming | None:
    from collect_runs import _duration_s

    step_name = plan.test_step
    expansion = None
    if step_name is None:
        command = re.sub(r"\$\{\{\s*matrix\.[\w-]+\s*\}\}", str(index), plan.test_command)
        command = re.sub(r"\$\{\{\s*strategy\.job-total\s*\}\}", str(total), command)
        step_name = "Run " + command
        expansion = _OUTPUT.search(step_name)
    steps = []
    for step in shard.get("steps") or []:
        if step.get("conclusion") != "success":
            continue
        name = str(step.get("name") or "")
        if expansion:
            count = _expanded_file_count(name, step_name[:expansion.start()],
                                         step_name[expansion.end():])
            if count is not None:
                steps.append((step, count))
        elif name == step_name:
            steps.append((step, None))
    if len(steps) != 1:
        return None
    [(step, named_files)] = steps
    duration = _duration_s(step.get("started_at"), step.get("completed_at"))
    setup = _duration_s(shard.get("started_at"), step.get("started_at"))
    cleanup = _duration_s(step.get("completed_at"), shard.get("completed_at"))
    if (duration is None or duration <= 0 or setup is None or setup <= 0
            or cleanup is None or cleanup < 0):
        return None
    return ShardTiming(duration, setup, named_files)

def _selected_files(log: str, command: str) -> int | None:
    from blocking_path import _clean_log, _log_step_sections

    lines = _clean_log(log)
    sections = [(first, last) for logged, first, last in _log_step_sections(lines)
                if logged == command]
    if len(sections) != 1:
        return None
    first, last = sections[0]
    end_header = next((i for i in range(first + 1, last) if lines[i] == "##[endgroup]"), last)
    counts = [int(match[1]) for line in lines[end_header + 1:last]
              if (match := _COUNT.fullmatch(line.strip()))]
    return counts[0] if len(counts) == 1 and counts[0] > 0 else None


def _pr_sample(context: CollectedRuns, path: str, plan: Plan,
               logs: dict[Any, str | None]) -> list[Sample]:
    from collect_runs import _job_runner_label, _run_config_era

    boundary, eras = context.config_eras.get(path) or (None, None)
    if not boundary or not context.job_log:
        return []
    run_ids = {str(run.get("id")) for run in context.runs.get(path, [])
               if run.get("event") == "pull_request" and run.get("conclusion") == "success"
               and _run_config_era(run, boundary, eras) == "post"}
    # Keep one run per PR and spread log reads across the retained jobs sample.
    # A missing selector log or incomplete matrix invalidates the replay rather
    # than changing the sampled mix of small and large PRs.
    rows = []
    seen_prs = set()
    labels = set()
    suffix = re.compile(re.escape(plan.test_job) + r" \(([1-9]\d{0,2})\)")
    runs = sorted((run for run in context.jobs.get(path, [])
                   if run and str(run[0].get("_run_id")) in run_ids),
                  key=lambda run: str(run[0].get("_run_created_at") or ""), reverse=True)
    for run in runs:
        number = run[0].get("_run_pr_number")
        if not number or number in seen_prs:
            continue
        seen_prs.add(number)
        selectors = [j for j in run if j.get("name") == plan.selector_job
                     and j.get("conclusion") == "success"]
        shards = [(int(match[1]), job) for job in run
                  if (match := suffix.fullmatch(str(job.get("name") or "")))]
        if len(selectors) != 1 or not shards or any(
                j.get("conclusion") != "success" for _, j in shards):
            return []
        labels.update(_job_runner_label(j) for _, j in shards)
        if len(labels) != 1 or "" in labels:
            return []
        numbers = sorted(number for number, _ in shards)
        if not _consecutive(numbers):
            return []
        timings = [_test_timing(job, plan, index, len(shards)) for index, job in shards]
        if any(timing is None for timing in timings):
            return []
        rows.append((selectors[0], timings))
    if len(rows) < _MIN_RUNS:
        return []
    if len(rows) > _MAX_LOGS:
        # Evenly spaced run indices preserve the mix by run count while
        # including both ends of the retained history.
        rows = [rows[i * (len(rows) - 1) // (_MAX_LOGS - 1)] for i in range(_MAX_LOGS)]
    job_ids = {job.get("id") for job, _ in rows}
    if None in job_ids:
        return []
    if len(logs) + len(job_ids.difference(logs)) > MAX_SELECTOR_LOG_READS:
        if context.withhold:
            context.withhold(path, ["OPT24"],
                             "the selector log limit could not cover a complete shard replay")
        return []
    samples = []
    for selector, timings in rows:
        job_id = selector["id"]
        if job_id not in logs:
            log = context.job_log(selector)
            logs[job_id] = log if log and len(log) <= _SELECTOR_LOG_LIMIT else None
        log = logs[job_id]
        count = _selected_files(log, plan.selector_command) if log else None
        if count is None or plan.current_shards(count) != len(timings):
            return []
        if any(timing.named_files not in (None, count) for timing in timings):
            return []
        samples.append(Sample(count, tuple(timing.duration for timing in timings),
                              tuple(timing.setup for timing in timings)))
    return samples


def _follows_selection(sample: list[Sample]) -> bool:
    by_shard_count: dict[int, list[Sample]] = defaultdict(list)
    for run in sample:
        by_shard_count[len(run.durations)].append(run)
    # Within one observed shard count, work must rise with the selected files
    # and the longest leg must also grow materially. Compare cohorts, not extrema.
    for comparable in by_shard_count.values():
        if len(comparable) < _MIN_RUNS:
            continue
        ordered = sorted(comparable, key=lambda run: run.files)
        half = len(ordered) // 2
        smaller, larger = ordered[:half], ordered[-half:]
        if (smaller[-1].files < larger[0].files
                and median(max(run.durations) for run in larger)
                >= _DURATION_RATIO * median(max(run.durations) for run in smaller)
                and median(sum(run.durations) for run in larger)
                >= _DURATION_RATIO * median(sum(run.durations) for run in smaller)):
            return True
    return False


def _estimate(sample: list[Sample]) -> tuple[int, int, list[dict[str, Any]]]:
    # Use measured setup as the initial target payload per shard. Cap trial
    # growth against the original plan's largest observed shard count.
    setup = median(seconds for run in sample for seconds in run.setup)
    per_file = median(sum(run.durations) / run.files for run in sample)
    files_per_shard = max(1, math.ceil(setup / per_file))
    cap = min(_MATRIX_LIMIT, _MAX_GROWTH * max(len(run.durations) for run in sample))
    replay = []
    for run in sample:
        target = min(cap, math.ceil(run.files / files_per_shard))
        old = len(run.durations)
        # On smaller runs, use only the low end of observed setup savings;
        # on larger ones, charge the highest observed setup in that run.
        rate = min(run.setup) if target < old else max(run.setup)
        replay.append({"selected_files": run.files, "current_shards": old,
                       "proposed_shards": target, "setup_s_per_shard": rate})
    return files_per_shard, cap, replay


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from collect_runs import _new_finding

    if context.tree_dirty or context.job_log is None:
        return
    selector_logs: dict[Any, str | None] = {}
    for path, workflow in context.workflows.items():
        if not isinstance(workflow, dict):
            continue
        for job_id, job in _mapping(workflow.get("jobs")).items():
            plan = _plan(workflow, job_id, job)
            if plan is None:
                continue
            sample = _pr_sample(context, path, plan, selector_logs)
            if not sample or not _follows_selection(sample):
                continue
            if plan.second_size is not None and len({len(run.durations) for run in sample}) != 2:
                continue
            files_per_shard, cap, replay = _estimate(sample)
            saving = round(sum((run["current_shards"] - run["proposed_shards"])
                               * run["setup_s_per_shard"] for run in replay) / 60, 1)
            if saving <= 0:
                continue
            counts = [run.files for run in sample]
            longest = [max(run.durations) for run in sample]
            evidence = (f"{len(sample)} successful runs from distinct pull requests on one runner "
                        f"class selected {min(counts)}–{max(counts)} test files. The longest test step on a shard "
                        f"took {min(longest):g}–{max(longest):g}s across those runs.")
            note = (f"estimated net runner-minute saving: {saving:.1f} over those "
                    f"{len(sample)} pull requests, using {files_per_shard} files per shard "
                    f"and a cap of {cap} shards. This nets the measured setup removed "
                    "on smaller selections against setup added on larger ones, and assumes "
                    "unchanged total test work and other overhead. Benchmark before crediting savings.")
            finding = _new_finding("OPT24", "MEDIUM", _TITLE, path, plan.test_job,
                                   evidence, _FIX, _ANCHOR, 0, size_note=note, realization="none")
            reason = "the proposed shard counts have not been benchmarked on the same selections"
            finding.update(sizing_basis="modeled", runner_min_unsized_reason=reason,
                           wall_clock_unsized_reason=reason,
                           runner_minute_effect={"direction": "unsized", "reason": reason},
                           selection_sized_shards={
                               "sample_runner_min_saved": saving, "files_per_shard": files_per_shard,
                               "cap": cap, "runs": replay,
                           })
            yield finding


PATTERN = Pattern(id="OPT24", kind="measured", detect=detect, sizing={"model": "measured"})
