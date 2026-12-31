- **2026-12-01** — OPT25 flags Vitest and Jest shard matrices that use the
  runner's default file assignment, including `npm test -- --shard=…`, and
  describes how to rebalance with recorded CI timings. A Jest preset other
  than ts-jest, or a shard packer that reads recorded times, withholds the
  warning (#522).
