- **2026-12-05** — When the `sling` CLI is installed, signed in, and can read the
  audited repository, the data pass takes workflow and job hotspots, phase
  percentiles and the long-pole workflows' critical paths from `sling`, with
  `sling top` rows filtered to that repository; per-run job timelines, required
  checks and job logs stay on `gh`. `findings.json` records the source per timing
  family in `timing_sources`, any per-family fallback to `gh` is recorded, the
  report's Data sources table gains a Timing source row that `verify_report.py`
  re-derives, and post-push verification refuses to compare timings from two
  different sources (#567).
