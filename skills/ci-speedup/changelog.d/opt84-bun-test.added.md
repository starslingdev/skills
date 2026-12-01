- **2026-12-01** — OPT84 suggests benchmarking Vitest or Jest alongside
  Bun on long test steps, with coverage parity and runtime checks (#508).
- **2026-12-01** — OPT84's test-runner row skips commands that run no single
  pass of the suite (watch mode, `jest --clearCache` / `--init`, Vitest's `-w`),
  reads `--watch=false` / `--watchAll=false` as one run, and the report
  verifier fails a test-runner card on such a command (#523).
