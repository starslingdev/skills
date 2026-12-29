- **2026-12-05** — When the `sling` CLI is installed, signed in, and can read the
  audited repository, the data pass records workflow and job hotspots, phase
  percentiles and the long-pole workflows' critical paths from `sling` in
  `findings.json` (`sling_timings`), with `sling top` rows filtered to that
  repository. Every number the report renders still comes from `gh`'s per-run
  job timelines, required checks and job logs, because sling's documented job
  rows carry no start or finish times. `findings.json` records the source per
  timing family in `timing_sources`, any per-family fallback to `gh` is recorded
  (a long-pole workflow whose sling read failed is named, a read never attempted
  because no long-pole workflow had a name is shown as not asked rather than as
  failed, and a malformed sling
  response falls back rather than stopping the audit), the report's Data sources
  table gains a Timing source row that says so and that `verify_report.py`
  re-derives, and post-push verification refuses to compare timings from two
  different sources (#567).
