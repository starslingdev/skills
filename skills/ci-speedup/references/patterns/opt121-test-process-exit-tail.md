---
pattern: OPT121
impact: MEDIUM
class: data-driven
detector: test-exit-tail
risk: MEDIUM
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml,**/conftest.py,**/*.test.*'
fix_strategy: confirm-and-remove-unused-test-exporter
title_template: 'Test process stays open after its final summary'
category: 10
detector_module: opt121_test_exit_tail
---

# OPT121 — Test process stays open after its final summary

**Detection:** Compare the final native pytest, Vitest or Jest summary
timestamp with the Jobs API completion timestamp for the same drilled test
step. Report the gap when it is at least five seconds and ten percent of the
step. Hold back when the summary or timestamps are unreadable, the output was
replayed from cache, or the step shows unrelated work after the summary.
An exporter connection failure, retry or timeout in the tail points to a
possible cause. Without that warning a single summary leaves the cause
unclassified, and several separate summaries in one step withhold the finding.

**Sizing:** Quote both timestamps and the measured gap in this capture.
Leave merge-wait and runner-minute savings uncredited until a benchmark
isolates the cost. The gap is per captured step. It does not measure the sum
of wait across its processes, workers or shards.

**Options, from lowest to higher risk:**

1. Check the test setup for OpenTelemetry, Datadog or Sentry and read the
   exporter warnings. Check whether the collector is available in CI.
2. If tests do not use the exporter, disable it in the test environment or
   configure a no-op exporter. Check the SDK's own settings, such as
   `OTEL_SDK_DISABLED=true` or `OTEL_TRACES_EXPORTER=none`.
3. Keep an in-memory exporter for tests that check tracing behavior.
   Compare the same revision and runner before and after, with identical
   collected and passed test counts and assertions. Verify that the measured
   post-summary gap shrinks.

**Evidence:** [How we made our CI 3x faster](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster)
reports that a tracing library held each test process open about ten seconds
at exit while looking for a collector. The fix disabled its telemetry writer
in tests.

```json report-defaults-contract
{
  "test-exit-tail-minimum": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt121_test_exit_tail.py:MIN_TAIL_S": 5.0,
      "detectors/opt121_test_exit_tail.py:MIN_TAIL_SHARE": 0.10
    }
  }
}
```
