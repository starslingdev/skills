- **2026-12-05** — A drilled vitest run that the tests phase dominates, and
  whose own log carries at least 100 jsdom `Could not parse CSS stylesheet`
  errors over a wall of at least 15 seconds, now gets a `vitest-jsdom-css-parse`
  finding. It names the stylesheets to trace and gives the run's wall as an
  upper bound (#563).
