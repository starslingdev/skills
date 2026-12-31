- **2026-12-31** — The runner-trial comparison reads both workflow versions
  through a directly constructed `BaseLoader`, the same pattern ci-score and
  ci-secure use, so static scanners no longer read it as an unsafe YAML load (#682).
