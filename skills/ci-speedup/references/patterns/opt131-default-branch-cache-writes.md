---
pattern: OPT131
impact: MEDIUM
class: data-driven
detector: pr-cache-post-step-upload
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: default-branch-cache-writes
title_template: 'Pull requests spend time saving a cache the default branch seeds'
category: 1
detector_module: opt131_pr_cache_uploads
---

# OPT131 — Pull requests spend time saving a cache the default branch seeds

**TL;DR**: A pull request can spend time compressing and uploading an archive
that other pull requests cannot use. Keep a confirmed default-branch writer
and give the PR job a restore-only cache step.

**Detection heuristic**: Use the same default-branch writer check as
[OPT96](#opt96--cache-never-saved-on-the-default-branch). The PR job must also
declare a single save-capable cache step: `actions/cache`, or an enabled setup
action that saves in its post phase. An existing restore-only action, a post
step without a confirmed upload, and a workflow with no reachable writer do
not establish this finding.

Match each successful upload to its own post step's time window and cache
key in the job log. Match the PR archive to its ref and compare its version
with an exact or observed fallback key on the default branch. A shared key
with different paths or compression can have different versions and cannot
establish a seed. Keep a known no-upload occurrence in the sample at zero.
Withhold when the sampled workflow era, job identity, upload, or compatible
seed cannot be read. The audit uses read-only GitHub Jobs, Logs and Actions
cache inventory endpoints.

**Fix recipe (safest first)**:

1. Confirm the default-branch job still writes the cache the PR needs. Keep
   the paths, primary key, restore keys and platform rules when splitting
   restore and save. If there is no compatible writer, address OPT96 first.
2. On PRs use `actions/cache/restore` for an explicit cache, or disable the
   setup action's implicit caching and use an equivalent restore-only step.
   Keep the save step on the default branch. A lookup-only step does not
   restore files and only fits a job that needs to test for presence.
3. Before cutting over, confirm a PR still restores a useful archive and
   compare its post-step timing. Review PR cache permissions separately with
   `ci-secure`.

**Sizing**: The sampled upload post step is the ceiling, not a measured
before/after speedup. The wall-clock contribution is the median per PR run
(including zeros) only when the job is on the measured gating path, then
passes the normal critical-path bounds. Report runner time separately as the
mean per sampled PR run times this workflow's 30-day PR run count. Do not use
the all-events run count. An unavailable PR run count leaves runner-minute
savings unsized.

**Risk**: **LOW** after confirming restores; changing the key, paths or
runner can turn the new setup into a cold install.

```json report-defaults-contract
{
  "pr-cache-uploads": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt131_pr_cache_uploads.py:MIN_SAMPLED_PRS": 3,
      "detectors/opt131_pr_cache_uploads.py:MAX_SAMPLED_PRS": 8,
      "detectors/opt131_pr_cache_uploads.py:MAX_LOG_READS": 24
    }
  }
}
```
