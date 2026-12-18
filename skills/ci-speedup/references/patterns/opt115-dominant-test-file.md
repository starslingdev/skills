---
pattern: OPT115
impact: MEDIUM
class: data-driven
detector: parallel-test-file-dominance
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml,**/*.test.*,**/*.spec.*'
fix_strategy: split-dominant-test-file
title_template: "One Test File Sets a Parallel Test Step's Wall Time"
category: 4
detector_module: opt115_dominant_test_file
---

# OPT115 — One Test File Sets a Parallel Test Step's Wall Time

A worker takes one test file at a time. If one file finishes long after the
others, the step makes the other workers wait even though the runner is still
allocated.

**Detection**: Read Vitest or Jest file timings from the same captured step as
a literal multi-worker invocation, including one continued over several script
lines. The step's timing comes from the timeline entry named by the workflow
step's `name:`, or `Run <command>` when it has none. The longest file must
account for at least 70% of the measured step wall and take at least twice the
next timed file's time. Jest leaves files under its slow-test threshold
untimed; those count as shorter than every timed file. Withhold for unknown
worker counts, a file row that cannot be read, duplicate rows, and a step that
cannot be matched to one timeline entry.

**Bun 1.4.5.** The [Bun test docs](https://bun.com/docs/test/parallel)
describe whole-file wall durations in the JSON that
`--update-timings` writes to `--timings=<path>`. OPT115 can
read that JSON when the same parallel test step prints it after
updating it. It checks Bun's parallel banner and completed file list,
and ignores older rows for files absent from the current run. The
timing suffixes on individual test-result lines measure cases and are
insufficient to size whole files. Review the [parallel-test safety
checklist](https://github.com/starslingdev/skills/issues/602) before splitting a file or changing isolation.

**Modeled sizing**: Keep time outside the longest file's active window in the
estimate. Redistributed tests take at least the larger of total file time
divided by workers and the longest single case. File-only logs cannot size
the case floor, so the resulting per-run runner-second saving is a ceiling.
No extra workers or runners are added. Rebench before claiming a measured
saving or projecting it across the month.

**Review options**: Split the slow file and move common case bodies into a
helper, or distribute generated cases into more files than workers. Keep the
worker count unchanged. Verify each case owns its schema, key prefix, or
temporary directory. If moving cases out of one file changes module sharing,
enable per-file isolation and compare timing and results.

```json report-defaults-contract
{
  "parallel-file-dominance": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt115_dominant_test_file.py:MIN_STEP_SHARE": 0.7,
      "detectors/opt115_dominant_test_file.py:MIN_NEXT_FILE_RATIO": 2,
      "detectors/opt115_dominant_test_file.py:MIN_PARALLEL_WORKERS": 2,
      "detectors/opt115_dominant_test_file.py:MIN_TIMED_FILES": 2
    }
  }
}
```
