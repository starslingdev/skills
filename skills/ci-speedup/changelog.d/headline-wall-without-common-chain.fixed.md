- **2026-12-31** — The headline wait is the measured time until all checks finish when pull
  requests take different paths through CI (#687). It used to show the slowest single check's time,
  which left out every check that started later. This applies when the measured wait is clearly
  longer, by the same 25% threshold the report already uses for a common `needs:` chain. The
  report's own checks now fail a headline that gets this wrong.
