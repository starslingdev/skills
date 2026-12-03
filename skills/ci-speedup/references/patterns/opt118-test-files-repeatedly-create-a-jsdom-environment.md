---
pattern: OPT118
impact: MEDIUM
class: data-driven
detector: vitest-environment-phase
risk: MEDIUM
affected_files: 'vitest.config.*,vite.config.*,jest.config.*,package.json,**/*.test.*,**/*.spec.*'
fix_strategy: compare-alternate-dom-test-environments
title_template: 'Test files repeatedly create a jsdom environment'
category: 12
detector_module: opt118_dom_environment
---

# OPT118 — Test files repeatedly create a jsdom environment

**Detection:** In a drilled Vitest step, the native `Duration` line must time
`environment` at 20 seconds or more and above the `tests` phase. The resolved
config or the reported files' environment comments must confirm jsdom. Keep
computed and unreadable configurations and unrecognized summaries withheld.
Jest prints no equivalent phase time, so a drilled Jest step with a literal
jsdom configuration is an unsized observation.

**Sizing:** The reported environment phase is an uncredited ceiling on the
measured work. It may sum overlapping workers and some setup remains under
either environment. Benchmark the same files on the same commit and runner
class before attributing merge-wait or runner-minute savings.

**Options, from lowest to higher risk:**

1. Keep jsdom as the default. Put a reviewed batch of files in a second
   Vitest project using `happy-dom`. For Jest, use a second Jest config with
   an appropriate happy-dom environment adapter.
2. Run the same files and assertions in both environments over real PR
   traffic. Keep files on jsdom if an API or result differs. Check layout and
   measurement, form validation, navigation, MutationObserver timing and
   canvas where used.
3. Put files that use no DOM in the `node` environment. Preserve file and test
   counts and every assertion. Leave any file that needs weaker assertions
   on jsdom.

**Evidence:** Vitest and Bun document happy-dom as a supported environment.
This recommendation relies on the audited step's own measurements.

```json report-defaults-contract
{
  "jsdom-minimum-environment-time": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt118_dom_environment.py:MIN_ENVIRONMENT_S": 20.0
    }
  }
}
```
