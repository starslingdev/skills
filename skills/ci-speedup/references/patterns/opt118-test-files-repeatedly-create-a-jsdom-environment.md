---
pattern: OPT118
impact: MEDIUM
class: data-driven
detector: vitest-environment-phase
risk: MEDIUM
affected_files: 'vitest.config.*,vite.config.*,jest.config.*,package.json,**/*.test.*,**/*.spec.*,**/*.cpuprofile'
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

## Computed-style selector matching in the tests phase

jsdom has a second cost that lands in the `tests` phase, not `environment`:
`getComputedStyle`. Testing Library role queries (`getByRole` checks
accessibility and visibility), `toBeVisible` and component positioning code
call it constantly, and jsdom answers each call by matching stylesheet rules
it cannot index, mostly ancestor-scoped ones.

**Detection (data-driven only):** The drilled step must be a jsdom Vitest step
whose `tests` phase is the largest of every reported phase, including any
printed after `environment` such as `prepare` (an environment-dominated run is
the finding above, and a job with such a step keeps that finding), or a Jest
step with a literal jsdom configuration.

- **Profiled.** A Chrome DevTools `.cpuprofile` in the checkout (from
  `node --cpu-prof`, Vitest worker `execArgv: ['--cpu-prof']`, or an inspector
  session) that contains jsdom frames and ran one of the step's own reported
  test files (a frame URL ending in that file's repository path) is read.
  Samples under jsdom's `getComputedStyle` or `matchesDontThrow`, or inside
  `nwsapi`, are computed style. When that share across the matching profiles
  is at least 25% and at least 5 seconds, the finding names the profiles and
  the share, and says the profiles are files in the checkout, not captured by
  the analyzed runs, so their age is unknown. Convert a captured flamegraph to
  `.cpuprofile` to use it. A smaller measured share reports nothing, even when
  the lead conditions below hold. A profile with no jsdom frame, no readable
  samples, wrongly typed fields or a cyclic call tree is ignored.
- **Unsized lead.** With no usable profile, a Vitest step whose `tests` phase
  is at least 30 seconds and at least half the summed phases, in a package with
  a `@testing-library/*` dependency, whose test files call `*ByRole` queries at
  least 100 times, and whose literal `setupFiles` (a string or an array of
  strings) import a global stylesheet (`.css`, `.scss`, `.sass`, `.less`) is
  reported as an unsized lead. Calls and imports inside comments do not count.
  An explicit `--config` path is read where it points. A computed
  `setupFiles` value, no setup file, or a Jest step stays quiet.

**Sizing:** The profiled share is an uncredited ceiling on the profiled CPU
this work could touch. The lead is unsized on both axes. Neither credits a
wall-clock or runner-minute saving before a matched before/after run.

**Fix recipe, from lowest to higher risk:**

1. Profile first. Confirm computed style and selector matching are the cost
   on one test shard before changing anything.
2. Lowest risk: pass `{ hidden: true }` to `getByRole` where visibility is not
   under test, and stop importing full global stylesheets into the test
   environment when tests do not assert styles.
3. Measure only: a scoped `getComputedStyle` shim in test setup that computes
   only the requested property sizes the cost. Do not ship a shim that reaches
   into jsdom internals.
4. Higher risk: a patched jsdom (`patch-package` or `pnpm patch`) that skips
   rules which cannot match and indexes rules by target, with a parity test
   comparing patched and unpatched output for every selector shape the app
   uses. Or run a newer jsdom or happy-dom side by side and list every failing
   test; pointer and hover media queries are a known difference.
5. A faster environment can expose tests that passed only because the old run
   was slow, such as asserting state before a prior request lands. Fix or
   remove each one explicitly. Never add retries or widen timeouts.

**Evidence:** A public writeup, [How we made our CI 3x
faster](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster) (December
2026), measured computed styles at about half of frontend test time. A
property-only shim cut test time 22% in their measurement. A selector-skipping
jsdom patch took their ~4,600-test suite on one 17-core machine from 3:17 to
2:37. A newer jsdom was about 20% faster there but failed 68 tests by reporting
a pointer device. These are their numbers, not a forecast for another
repository, and no default saving is derived from them.

```json report-defaults-contract
{
  "jsdom-minimum-environment-time": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt118_dom_environment.py:MIN_ENVIRONMENT_S": 20.0
    }
  },
  "jsdom-computed-style-minimums": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt118_dom_environment.py:MIN_PROFILE_SHARE": 0.25,
      "detectors/opt118_dom_environment.py:MIN_PROFILE_STYLE_S": 5.0,
      "detectors/opt118_dom_environment.py:MIN_LEAD_TESTS_S": 30.0,
      "detectors/opt118_dom_environment.py:MIN_LEAD_ROLE_QUERIES": 100
    }
  }
}
```
