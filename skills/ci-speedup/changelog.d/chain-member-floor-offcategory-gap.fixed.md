- **2026-12-21** — A `needs:` chain member's "What a change here can buy" note no
  longer quotes the per-PR concurrent-sibling ceiling, which counted its serial
  chain partner as a concurrent check and could exceed the chain headroom that
  `verify_report.py` re-derives. The member gets the chain-stage note, or no note
  when a slower concurrent check already gates it (#635).
- **2026-12-21** — A long pole whose only log-detector match was demoted as a
  secondary off-category observation no longer reads as an unfilled coverage gap.
  The step breakdown points at the secondary observation, so `verify_report.py`
  no longer asks for a gap-fill analysis that the renderer declines for that
  pole (#635).
