- **2026-11-29** — Findings, coverage gaps, pins, workflow activity and
  config-fact evidence now carry repository-relative POSIX paths on Windows
  (`.github/workflows/x.yml`, not `.github\workflows\x.yml`), so they match
  GitHub API paths and dedupe keys, as #496 did for ci-speedup and ci-score
  (#506).
