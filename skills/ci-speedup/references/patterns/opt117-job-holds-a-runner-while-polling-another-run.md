---
pattern: OPT117
impact: MEDIUM
class: data-driven
detector: actions-run-polling-step
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: replace-run-polling-with-completion-handoff
title_template: 'Job holds a runner while polling another run'
category: 7
detector_module: opt117_run_polling_waiter
---

# OPT117 — Job holds a runner while polling another run

**Detection**: A readable step waits on an Actions run or check status. Look for
a shell loop with a status read, sleep and exit, a standalone `gh run watch`,
or a status loop with sleep in `actions/github-script`. A single status read
stays quiet. Where job and step timings match, the polling step must account
for over half the job duration in a majority of matching occurrences. Call out
sampled timeouts separately. The report defaults are `DOMINANT_WAIT_SHARE`
(50%) and `MIN_MEASURED_RUNS` (3 paired timings before sizing). Inspect at most
four uncached failed attempts per matching workflow for timeout evidence.

**Sizing**: With at least three matched runs and a 30-day workflow count, model
the change in rounded billed minutes when the wait is removed from successful
runs. Extrapolate over the sampled completed workflow runs. Jobs without cached
timings and unsuccessful jobs contribute no credited reduction. The model assumes the same follow-up work runs once after
an event, with no new runner job. The saving stays below measured completed-job
compute. Failed, cancelled and timed-out jobs contribute no modeled saving.
Only a polling step that does nothing but wait is sized. A step that also runs
other commands, before, after or inside the loop, keeps its finding with the
runner-minute saving unsized.

**Fix recipe (safest first)**:

1. Check the awaited run identity, required check name, and current failure and
   cancellation rules. Keep verifying the exact commit that will merge.
2. Start the same follow-up work from a trusted `workflow_run` or `check_run`
   completion. Pin it to the intended repository, workflow, event and head SHA.
   Keep the same verification, failure semantics, and trust boundary. Avoid
   adding a second runner job or changing which commit can merge. A run started
   by `workflow_run` or `check_run` reports its checks on the default branch, not
   on the pull request head. If the waiting job is a required check, have the
   handoff report a commit status for the same head SHA before removing it.
3. If an event handoff is impractical, skip launching the waiting job unless
   follow-up work is needed. Stop waiting at a failed or cancelled upstream run
   rather than riding the timeout. If a poll is unavoidable, use the smallest
   runner that still meets the requirements.

**Validation**: Compare representative successful, failed and cancelled runs
before and after the change. Confirm the required check appears and validates
the same SHA. Compare runner-minutes separately from merge wait.

```json report-defaults-contract
{
  "run-polling-waiter": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt117_run_polling_waiter.py:DOMINANT_WAIT_SHARE": 0.5,
      "detectors/opt117_run_polling_waiter.py:MIN_MEASURED_RUNS": 3,
      "detectors/opt117_run_polling_waiter.py:MAX_FAILURE_JOB_PROBES": 4
    }
  }
}
```
