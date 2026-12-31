- **2026-12-01** — Also noticed lists top cost rows with no finding attached as
  large and unexplained spend, with their cost-table minutes and no saving
  estimate. A row counts as covered when any finding names its YAML job key,
  display name or matrix base, when a finding names a job the job graph cannot
  resolve, or when the row is drilled as a long pole. A PR-timed pole whose
  job is identical across events (literal runner and steps, no event, ref or
  `inputs` context, no computed matrix, no reusable workflow) shows a step
  breakdown from its sampled non-PR runs, labelled with those events (#520).
