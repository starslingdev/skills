# Detection engine — how the static and data-driven detectors work

Depth for "How the audit runs" (SKILL.md). Read it when you need to explain how a
pattern is detected, or why a catalog entry produced no finding. A normal run needs
none of this: `run.py` drives both passes.

`scripts/scan.py` parses `references/patterns/*.md` and runs its
registered detectors against the repo — five deterministic flavors (per-file
bespoke, declarative `match:`/`yaml_path:`, cross-workflow, repo-file,
source-grep; `ARCHITECTURE.md`). `scripts/collect_runs.py` then adds the
**data-driven** detectors — sharding, imbalance, queue time, failure rate, step
outliers — measured from sampled `gh` run history, with two-axis sizing.

Each detector operationalizes its catalog body's *Anti-pattern* + *Detection
heuristic* into a concrete deterministic check (conservative thresholds in the
docstring); it never invents a *new* pattern or OPT-id. A catalog entry with no
registered detector is reported honestly in `catalog_patterns_without_detector` —
the scanner never fabricates a finding to fill the gap.

## Secondary steps on a required check

Consider the three longest measured steps on each drilled required check. A
secondary step whose p50 is at least 5% of the job p50 can appear as an
unexplained-duration observation. Steps in the dominant category are the
drilled lever itself, so none of them is shown. Its timing comes from the existing job
decomposition. The row is neither a catalog finding nor a credited saving.
It offers a hypothesis and a controlled measurement that could distinguish
it, such as comparing the same install on a verified cache hit and miss.
The paired experiment harness is tracked in #603.

## Patterns the admission gate cut

Criterion 1 of the admission gate (SKILL.md "What counts as a finding"): a named
catalog pattern, not "a step is slow" or "a step's duration varies". Hence
OPT50/post-step and the high-variance case are not emitted, and
**OPT49/slow-setup and OPT51/install-ratio were CUT** — a duration/ratio never
proves a cold cache (criterion 2); the verified slow-setup signal lives with
OPT3/5/8/9 and OPT73. Rationale: the ⚠️ CUT notes in
[references/patterns/](patterns/INDEX.md).
