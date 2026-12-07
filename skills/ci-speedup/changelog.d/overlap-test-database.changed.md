- **2026-12-07** — OPT83 identifies when a test database can start during
  dependency installation and shows the overlap ceiling from measured step
  timings. Overlaps under 10s are not reported, and the Compose recipe asks
  for a database health check so `docker compose up --wait` gates on
  readiness (#576).
