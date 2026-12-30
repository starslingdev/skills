- **2026-12-30** — Flag disposable Postgres on a measured database-test gate
  where the workflow leaves crash-safety settings at their defaults. The
  hand-off keeps production and durable migration checks protected and asks
  for a same-commit benchmark before claiming savings (#667).
