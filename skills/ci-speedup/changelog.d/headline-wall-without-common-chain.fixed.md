- **2026-12-31** — The headline wait counts every check when pull requests take different paths
  through CI (#687). It used to show the slowest single check's time, which left out the checks
  that ran before or after it. It now shows how long checks were running on a typical pull request,
  with idle gaps left out, when that is over 25% longer. The report's own checks now fail a
  headline that gets this wrong.
