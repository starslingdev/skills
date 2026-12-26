- **2026-12-26** — `verify_report` no longer fails correct reports: a one-job
  push lane needs no next-longest job, a push p50 is matched as a whole clock
  value (`27s` is not in `6m 27s`), and the era chain-spine makespan floor
  allows for the p50 clamp on an even number of PRs (#641).
