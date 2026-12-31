---
pattern: OPT125
impact: MEDIUM
class: data-driven
detector: queue-tested-default-branch-runs
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: drop-queue-tested-main-rerun
title_template: 'Default branch re-runs what the merge queue already passed'
category: 7
detector_module: opt125_queue_tested_main_rerun
---

# OPT125 — Default branch re-runs what the merge queue already passed

**TL;DR**: A merge queue tests the exact commit that lands on the default
branch. When the same workflow also runs on `push` to that branch, it tests the
same commit a second time, after the merge, and pays for it twice.

**Detection heuristic**: The workflow runs on both `merge_group` and `push`.
Pair each finished default-branch run with a passing queue run of the same
workflow and the same commit. At least five runs must pair up
(`MIN_REPEATED_RUNS`), and every default-branch run in the window must have its
pair. One commit that landed without a passing queue run means the
default-branch run may be the only test of that commit, so nothing is reported.
Only pairs that ran the workflow file as it is now count: runs from before its
last change are left out, and nothing is reported when the audit cannot tell.
A queue with a readable, non-empty bypass list and release-like workflows are
also left alone.

Then compare the jobs of up to eight pairs (`MAX_COMPARED_RUNS`). A job counts
as repeated only when the queue run passed it and ran every step the
default-branch run executed. Deployment, release and publish jobs stay, and so
does every job they wait on.

**Reported without a saving**: The finding still appears, says what to confirm
and claims no runner minutes for:

- a queue whose bypass list could not be read (GitHub shows it only to people
  who can edit the ruleset);
- a job that may save a cache. A cache saved in the queue sits on a temporary
  branch that pull requests cannot restore, so the default-branch run may be what
  fills it ([OPT96](#opt96--cache-never-saved-on-the-default-branch));
- a job that uses an action or reusable workflow the audit did not read;
- a job whose steps read the event or branch name, in a command or in an `if`
  condition (two steps with one name can run different tests per event);
- a job that an unconfirmed job waits on, since it stays if that job stays;
- a workflow that another workflow waits for through `workflow_run`.

**Fix recipe (safest first)**:

1. Confirm the merge queue is required and nobody can bypass it.
2. Look for anything that reads the default-branch run: deployments, releases,
   status badges, commit status checks, coverage baselines and artifacts.
3. If the run fills a cache, keep a small job on `push` that only installs and
   saves that cache.
4. Remove the `push` trigger for the default branch, or skip only the repeated
   jobs on that event when other jobs in the workflow must stay.
5. Leave the queue run complete.

**Guardrail**: The queue run becomes the only full test of what lands. Never
narrow it to changed files while the default-branch run is gone. If the queue is
turned off or made optional, restore the default-branch run in the same change.
Suites that find flaky tests by running often lose one run per merge.

**Sizing**: The merge wait does not change, because these runs start after the
merge. The saving is the repeated jobs' own mean runner minutes per
default-branch run, multiplied by the workflow's default-branch push runs in the
last 30 days. An unreadable count leaves the saving unsized. When this pattern
credits a saving, [OPT107](#opt107--default-branch-full-ci-runs-too-often-to-stay-current)
(batching the same runs) is not reported for that workflow.

**Risk**: **LOW** when the queue is required and the queue run is complete.

```json report-defaults-contract
{
  "queue-tested-main-rerun": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt125_queue_tested_main_rerun.py:MIN_REPEATED_RUNS": 5,
      "detectors/opt125_queue_tested_main_rerun.py:MAX_COMPARED_RUNS": 8
    }
  }
}
```
