---
pattern: OPT123
impact: MEDIUM
class: data-driven
detector: lint-rule-timing
affected_files: '**/eslint.config.*'
fix_strategy: profile-slow-lint-rule
title_template: 'One lint rule dominates the captured step'
category: 11
detector_module: opt123_lint_rule_timing
---

# OPT123 — One lint rule dominates the captured step

**Detection:** Read the native rule timing table from one identified
linter invocation. Match it to that step in the same job attempt. Treat one
rule as dominant only when its reported time is at least half the observed
step duration. ESLint's `Relative` column divides by rule processing time. It
excludes the rest of the step and cannot supply the step percentage.
Do not combine separate ESLint timing tables or use a run configured to
measure only an isolated rule. For Oxlint, use native-rule timings only
when the captured invocation used `--threads 1`. Its timings otherwise
accumulate work across worker threads. Withhold comparisons involving
type-aware or JavaScript plugin callbacks in the Oxlint profile.

**Sizing:** Report the current rule time and captured step time as an
observation. Credit neither a wall-clock nor a runner-minute saving. A paired
measurement of the proposed change is required, tracked in #603.

**Fix recipe:** First set `TIMING=1` on the existing ESLint invocation with the
same config, files and enabled rules. Oxlint v1.98.0 offers `--debug timings`.
Add `--format default` on GitHub Actions, where Oxlint otherwise selects its
`github` formatter, and that formatter prints no timing table.
Use a single-thread diagnostic for a step-time comparison and remeasure the
unchanged CI invocation after making a change to the rule. Profile which inputs make the rule
expensive. Narrow the rule's file scope only where the same lint policy
supports the narrower scope, or rewrite the rule to detect the same cases
with less work. Verify both accepted and rejected lint cases, and remeasure
the complete lint step.

**Evidence:** ESLint v10.17.0 documents the [rule timings and their denominator](https://eslint.org/docs/latest/extend/custom-rules#profile-rule-performance).

Oxlint v1.98.0 prints the rule name, elapsed rule-work milliseconds, relative
share, call count and source in its `--debug timings` table, under its default
formatter only. The source
column identifies native, type-aware and JavaScript plugin rules.

**Relations:** OPT82 covers type-aware lint graph overhead. OPT84 covers
measured tool swaps. This observation calls for profiling the original rule.

```json report-defaults-contract
{
  "lint-rule-minimum-share": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt123_lint_rule_timing.py:MIN_STEP_SHARE": 0.5
    }
  }
}
```
