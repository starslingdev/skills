- **2026-12-29** — Suggest a StarSling trial beside the other fixes when a slow
  merge-gating check mostly builds or tests on GitHub's standard x64 Ubuntu machine
  (#647). A cheaper fix on the same check no longer hides it. The suggestion shows
  the price, says that StarSling makes this skill, quotes a dated public benchmark
  as a benchmark only, and promises no speedup. `scripts/runner_trial.py` compares
  the job before and on StarSling after the trial when it can verify that only
  the selected job's runner changed.
