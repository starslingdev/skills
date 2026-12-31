- **2026-12-07** — OPT25 warns when every shard leg fetches a moving timing
  record on its own (a branch URL, the latest run's artifact, or a cache
  restored by key prefix), flags `bun test --shard` without `--timings`, and
  explains how to pin one record, smooth weights after every default-branch
  run, cap per-file time, and rebalance two suites on a fixed pool (#577).
