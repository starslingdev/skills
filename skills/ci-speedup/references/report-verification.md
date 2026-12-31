# Report verification — what the phase-5 gate checks

Depth for phase 5 (SKILL.md "Phases"). Read it when the verify gate fails, when a
report has more than one gating pole, or when you need to confirm a coverage-gap
pole was filled.

## Contents

- [5. The invariant checks](#5-the-invariant-checks)
- [5a. Every gating pole, fully drilled, symmetric](#5a-every-gating-pole-fully-drilled-symmetric)

## 5. The invariant checks

`tests/verify_report.py --report <md> --findings
findings.json` runs invariant checks against the rendered report
(primary section present, headline names the mode's axis, anchors
resolve, RCA hands off and never prescribes, coverage disclosed, no
typographic dashes, rendered patterns exist in the JSON). This runs against
the internal/session copy from phase 4 and is **unconditional** — the honesty
gate fires on **every** run whether or not the user later opts into saving the
report; opting in only surfaces an already-verified artifact, it never gates
whether verification happened. **No coverage-gap
pole may dead-end** — fill it in phase 4a. The dead-end marker `verify_report.py`
fails on is **"no drill-down available"** (a pole that matched no detector AND got
no fill); do NOT substring-grep "no catalog pattern matched" to self-check — that
phrase also appears in the **filled** `🤖 LLM root-cause analysis` label (a false
positive). Trust the gate; confirm each gap pole shows that analysis.

The required-check ladder verifier recomputes median finish order, gaps and
last-finish counts from matched PR rows, and compares them with the printed
table, sample count and near-tie sentence. It checks the late optional
disclosure, names and figures included, against the same sample. Each printed
single-check saving must agree with its finding, fit within the raw estimate,
and stay within the median finish gap allowed by the independent required-check
sample. The same cap bounds the headline's biggest single win and each required
long pole's "What a change here can buy" ceiling.

Unexplained-duration rows report measured secondary-step timing, a hypothesis
and an experiment to test it. The gate accepts only the renderer's own
hypothesis and experiment wording, rejects causal language in those rows
until an experiment can support the claim, and re-derives each printed
seconds and share from a required pole's stamped step decomposition. A step label is untrusted
repository data and does not count as a causal statement.

## 5a. Every gating pole, fully drilled, symmetric

The
gate now FAILS a silently-regressed multi-pole report, not just a
missing one: `verify_report` re-derives, independently of the renderer,
how many distinct merge-gating checks the findings support and requires
**one fully-drilled long pole per gating check** (≥2 when ≥2 comparable
checks gate), each carrying the **same** sections as pole 1 (concurrent
checks → step timeline → dominant-step internals → named root cause →
agent prompt). A dropped second pole, or a bare/stunted pole (a timeline
with no drill or no prompt), fails the gate. **Re-running this gate
against the NEW artifacts is mandatory after any render/regen**, before
handing the report back — a regen that drops a pole must not slip through
a stale check.
