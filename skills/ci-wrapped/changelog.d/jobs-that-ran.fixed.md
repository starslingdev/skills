- **2026-12-17** — CI jobs match CI minutes (#593). A cancelled run's jobs that never started
  (0 seconds) no longer count as CI jobs. A busy workflow whose first sampled runs were cancelled
  still gets its share of the runs read, instead of almost none. When sling's exact StarSling
  minutes raise the year's CI minutes, the jobs rise by the same factor.
