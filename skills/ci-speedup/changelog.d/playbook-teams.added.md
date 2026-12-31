- **2026-12-11** — Each finding now names the engineering teams that made the
  same fix, from StarSling's CI Playbooks: a "Teams that made this fix" line
  under the finding's catalog link, with the lead team's measured result and
  source quoted word for word (#586). The data ships as
  `references/pattern-companies.json`; the README gains a "Built on what these
  teams shipped" section. The report verifier rebuilds each teams line from
  the shipped map and refuses any line that differs from it.
