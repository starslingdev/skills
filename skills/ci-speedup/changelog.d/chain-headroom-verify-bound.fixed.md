- **2026-12-05** — `verify_report.py` bounds a `needs:` chain Bottom line by the
  chain's own headroom over the next competing path, re-derived from the chain
  facts, instead of one check's per-PR sibling floor. It reads the chain's own
  figure, not the commit-work figure a queue/work split appends to the same
  line. When the stamped critical-path check is a chain member whose pole shows
  the chain-stage note rather than a per-PR split, the chain headroom is the
  bound; a split that is rendered must still match. It also stops case-folding
  a matrix family label such as `Integration Test` onto a different check named
  `Integration test`. A correct chain report no longer fails its own check, so
  the close keeps offering to save it (#568).
