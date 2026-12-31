---
pattern: OPT2
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: uncached-large-downloads
title_template: 'Uncached Large Downloads'
category: 1
---

# OPT2 — Uncached Large Downloads

**TL;DR**: Big downloads (like Playwright browsers) are re-fetched over the network every run because nothing caches them — cache them once and reuse.

**Anti-pattern**: Downloading large binaries (browsers, SDKs, toolchains) on every run without caching them.

**Detection heuristic**:

- Look for `npx playwright install` without a preceding `actions/cache` step keyed on the Playwright version
- Recognize a literal `rustup target add` or `rustup toolchain install` without an earlier cache restore or presence guard.
- A literal `apt-get update && apt-get install` of `jq`, `unzip`, or `ca-certificates` is a lead when no check for the requested package is present. Multi-package and computed requests stay unclassified.

```bash
# Check if playwright install is preceded by a cache restore
# Parse workflow YAML and check step ordering within each job
```

**Fix**: Add `actions/cache` with a version-pinned key before the install step, or use the tool's built-in cache mechanism (e.g., Playwright's `PLAYWRIGHT_BROWSERS_PATH`).
Verify that a restored toolchain contains the requested target and fall back
to the download on a miss. Check whether the requested APT package is
already installed before updating the lists; retain version constraints
and security-update policy. Command forms checked against the Rustup
[1.28.2 user guide](https://rust-lang.github.io/rustup/cross-compilation.html)
and Debian [APT 3.0.3](https://manpages.debian.org/trixie/apt/apt-get.8.en.html).
See OPT133 for downloads triggered from inside tests.

A static match carries no timing estimate. OPT122 covers measured overlap
of independent steps.

---
