---
pattern: OPT132
impact: MEDIUM
class: data-driven
detector: sequential-workspace-publishes
risk: MEDIUM
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml,**/package.json,pnpm-workspace.yaml'
fix_strategy: batch-temporary-workspace-publishes
title_template: 'Workspace packages publish one at a time before CI tests'
category: 4
detector_module: opt132_workspace_publish
---

# OPT132 — Workspace packages publish one at a time before CI tests

**Anti-pattern:** A PR test job waits while its prerequisite publishes each
workspace package to the test registry in turn. Short individual publishes
can add up when every test job waits for the same batch.

**Detection:** Follow the required job's dependency chain to an explicit test
command, and inspect the jobs those tests wait for. A prerequisite must use
a recursive pnpm publish or a simple foreground loop around npm publish with
an explicit registry. Match against the workflow version used by the observed
successful run and confirm the required job started after the publisher
finished. Require at least two distinct publications in ordered,
non-overlapping npm CLI timestamp pairs. The same registry must be scoped to
the job, such as loopback on a positively identified GitHub-hosted runner or
an explicitly declared Verdaccio service in the job container. Withhold for
public registries, release jobs, dry runs, configured batch publishing,
overlapping output and missing or unpaired timestamps. Read at most four new
predecessor logs in one audit; reuse logs already captured for the report.

```json report-defaults-contract
{
  "opt132-predecessor-logs": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt132_workspace_publish.py:MAX_LOG_READS": 4
    }
  }
}
```

**Sizing:** Report the published package count and the observed publish-step
duration in that run. The duration includes packing and lifecycle scripts.
Batching remains uncredited until measured: concurrent work can contend for
CPU, registry writes, or shared files, and a different dependency can set
the merge wait.

**Fix recipe (safest first):**

1. Keep release workflows out of the change. Check whether package dependency
   order matters for the temporary registry and keep that ordering where needed.
2. Publish independent packages with bounded concurrency on the same runner.
   Prefer the pinned tool's supported batch option if it has one. Measure CPU
   saturation and registry limits before changing concurrency.
3. Collect every package failure and fail the job if any publish failed. Check
   whether prepack or other lifecycle scripts rebuild shared files and, if safe,
   move that work to one build before publishing.
4. Compare the published names and versions before and after. Run the same tests
   against the resulting registry contents before crediting any improvement.

**Evidence:** [pnpm 10's publish reference](https://pnpm.io/10.x/cli/publish)
documents recursive workspace publishing, and [npm 11's publish reference](https://docs.npmjs.com/cli/v11/commands/npm-publish)
documents the registry option and publish lifecycle. The detector uses npm CLI's
timestamped publish notices and successful package confirmations from the observed
run. This also covers pnpm versions such as pnpm 10 that delegate publishing to
npm. A native pnpm 11 completion log alone does not prove the registry or the
absence of concurrent publishes, so it stays unclassified. The detector takes
neither a concurrency limit nor an expected saving from these docs.

**Risk:** MEDIUM. Concurrent publishes can change package visibility or interfere
with lifecycle scripts, and a background command's failure is easy to miss.
