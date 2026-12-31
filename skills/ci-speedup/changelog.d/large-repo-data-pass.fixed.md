- **2026-12-31** — On a very large repo, the data pass stops starting GitHub
  requests 12.5 minutes in and reports what it measured, marked as partial data,
  instead of being killed at 15 minutes with nothing saved. A run stopped before any
  job was read still gives the static findings only, and the run summary no longer
  advises a plain re-run (#683).
- **2026-12-31** — A run that uses up its request budget after reading some jobs also
  keeps them, marked as partial data, instead of dropping every measurement (#683).
- **2026-12-31** — A run whose 100-job page GitHub answers with a 502 is read in
  30-job pages at once, not after two more slow attempts at the same page (#683).
- **2026-12-31** — The request budget comes from the balance on real GitHub
  responses when that is lower than the `/rate_limit` summary (#683).
- **2026-12-31** — The report's own check accepts two checkout-stall findings that
  share one card, instead of failing a correct report (#683).
