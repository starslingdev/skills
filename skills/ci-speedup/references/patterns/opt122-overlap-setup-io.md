---
pattern: OPT122
impact: MEDIUM
class: structural
detector: setup-io-overlap
risk: MEDIUM
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: overlap-setup-io
title_template: 'Setup I/O runs before an independent install'
category: 14
detector_module: opt122_overlap_setup_io
---

# OPT122 — Setup I/O runs before an independent install

**Detection:** Look at the drilled job's actual completed step spans for a
contiguous sequence of unconditional setup steps followed by dependency
installation. Each takes at least five seconds and runs in order. The workflow and captured runner command groups
must agree on a literal Docker image pull, Rustup target or toolchain
download, or a supported APT refresh and small-package install, followed by
a separate `npm ci --ignore-scripts`. Lifecycle scripts can read or change
other setup state, so a general dependency install is insufficient. Withhold
when the steps, commands or spans cannot be matched uniquely, when the
workflow has environment or shell overrides, when steps already overlap,
when changing certificate trust could affect registry access, or when a
container startup is combined with the pull. OPT83 separately
handles moving a recognized database startup alongside an install.

**Sizing:** The shorter of the total measured setup time and the measured
install time is an upper bound on potential overlap in this capture, not a credited saving. Parallel I/O can compete
for bandwidth or CPU. Runner-minute and merge-wait effects stay unsized
until a same-runner comparison isolates them (#603).

**Fix recipe:**

1. Keep every prerequisite before the background operation. Measure
   whether the download can overlap with the independent install on the
   same runner. Keep database startup and readiness checks in the foreground.
2. Capture each background process's PID and wait for its exit status
   before use. A background failure must fail the job. Preserve failures
   from the other steps and clean up background work if a prerequisite fails.
3. Before reusing a Rust toolchain, check that the exact requested toolchain
   and target are available. Download on a cache miss or invalid restore.
   For APT, check the requested package is installed before refreshing
   package lists. Leave any security updates or version requirements intact.
4. Compare step intervals and total job time for the same workload and runner.
   Keep the required checks and tests unchanged.

**Command references:** [Docker image pull](https://docs.docker.com/reference/cli/docker/image/pull/)
(CLI 28.5.2), [Rustup cross-compilation](https://rust-lang.github.io/rustup/cross-compilation.html)
and [toolchains](https://rust-lang.github.io/rustup/concepts/toolchains.html)
(1.28.2), [apt-get](https://manpages.debian.org/trixie/apt/apt-get.8.en.html)
(3.0.3), and [npm ci](https://docs.npmjs.com/cli/v11/commands/npm-ci/)
(11.6.2). These sources document the command behavior, without quantifying
the saving on a given repository.

```json report-defaults-contract
{
  "setup-io-overlap-step-floor": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt122_overlap_setup_io.py:MIN_IO_STEP_S": 5
    }
  }
}
```
