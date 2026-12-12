- **2026-12-07** — OPT84 adds an oxlint → `bun lint` row: a heavy oxlint step on a
  drilled long pole gets a card whose fit is always a side-by-side run that strips
  the inline suppressions and diffs the two problem sets (not their counts), with
  `--deny-warnings` / `--max-warnings` kept the same on both sides, and a step
  that also runs ESLint or other commands names them, since its whole time is only
  the ceiling. A step that ran oxlint beside ESLint, formerly
  `target_already_in_use`, now reports this row; a step already on `bun lint`
  (including inside its own `lint` script or with `--no-script`) is
  `target_already_in_use`. Cards with a Bun row now carry a pre-release pin rail
  (exact version, tests and lint only, installs and builds on stable, files to
  delete recorded), and test-runner cards classify each side-by-side failure as a
  runner incompatibility or a real leak or order dependency to fix in the test,
  never by retries, longer timeouts or skips. The catalog adds a recipe-only oxfmt
  → `bun fmt` row (ship the bulk reformat as its own commit) and one public
  writeup's timings as evidence only (#581).
