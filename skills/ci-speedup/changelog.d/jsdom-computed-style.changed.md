- **2026-12-07** — OPT118 also covers jsdom `getComputedStyle` selector matching in
  the tests phase. A jsdom `.cpuprofile` in the checkout whose samples put at least
  25% and 5 seconds under `getComputedStyle`, `matchesDontThrow` or `nwsapi` sizes an
  uncredited ceiling; without a profile, a tests-dominated jsdom Vitest step with
  heavy Testing Library `*ByRole` use and a global stylesheet imported by a setup
  file is an unsized lead that starts with profiling. The fix recipe adds
  `{ hidden: true }` role queries, dropping global stylesheets from tests, a
  measure-only shim, and a parity-tested jsdom patch or side-by-side environment
  run (#572).
