- **2026-12-05** — The runner-minute cost rules now bind whatever supplied the
  timings: a `sling`-sourced run goes through the same admission, 5% budget and
  held-back logic as a `gh` run, SKILL.md tells the agent the rules still apply
  without `sling` or `gh` (net-neutral runner-minute changes only by default, the
  5% budget, runner-size changes held back unless priced, and the owner asked
  before anything that adds cost), and the static-only continuation names the
  guardrails it loses (#567).
