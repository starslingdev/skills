# starslingdev/skills

Public Claude Code skills from StarSling. The repo ships six skills, each in
its own self-contained directory under `skills/`: `ci-speedup` (measured
speed / runner-minute waste), `ci-score` (configuration best practices),
`ci-secure` (the ten critical CI/CD attack vectors), `ci-wrapped` (a
shareable page of an org's CI year and its busiest repo, read from the GitHub API), `github-actions-runners`
(choosing a runner provider and drafting a one-job switch), and `sling`
(live single-run questions, routed between the `sling` and `gh` CLIs).

The first three audit a local checkout offline and ship deterministic Python
engines. `sling` is deliberately different: it is prose plus a routing
contract over a live CLI, with no engine of its own, so its tests pin the
contract (the commands it names exist; state changes never route to a
read-only CLI) rather than detector behavior.

## Repository layout

```
skills/
  ci-score/                         # skill: configuration best practices (the CI Score)
  ci-secure/                        # skill: the ten critical CI/CD attack vectors
  ci-speedup/                       # skill: measured speed waste (self-contained)
    SKILL.md                        # the skill's canonical contract — read it first
    CHANGELOG.md                    # dated, PR-referenced change history (assembled; never hand-edited)
    changelog.d/                    # pending changelog fragments, one file per change
    ARCHITECTURE.md                 # how the pipeline fits together
    scripts/                        # the deterministic engine (stdlib only)
    references/                     # the pattern catalog + methodology docs
    evals/                          # eval cases
    tests/                          # oracle tests + verify_report.py invariants
  ci-wrapped/                       # skill: an org's CI year and its busiest repo: card, story, report
                                    #   (stdlib engine in scripts/, tests/)
  github-actions-runners/           # skill: choose a runner provider, draft a one-job switch
                                    #   (stdlib tool in scripts/, dated prices in references/providers.json)
  sling/                            # skill: live run/job questions (prose only:
                                    #   SKILL.md, references/, evals/, tests/)
docs/methodology.md                 # public front-door methodology (links into the skill)
examples/                           # sanitized sample report(s)
maintainers/                        # maintainer-only loop infra, OUTSIDE the installable tree
  ci-score/                         #   (ci-score's maintainer-only material)
  skills-registry-security/         # skill: triage a registry audit verdict (see its README.md)
  ci-speedup/                       #   (the `skills` CLI copies skills/<name>/ recursively, so
    MAINTAINERS.md                  #    keeping this here is the only way to keep it out of installs)
    loops/                          # loop prompts + summary schema (gap→catalog, transcript)
    scripts/                        # draft_detector.py, aggregate_lessons.py, dogfood helpers
    workflows/                      # the automated dogfood loop (ci-speedup-dogfood.js)
    tests/                          # tests for the above
tests/                              # repo-level guard (install-surface invariant)
pyproject.toml                      # pytest config; testpaths span the skill + maintainers/
.github/workflows/ci.yml            # full suite in the merge queue; a PR runs the tests of what it changed
```

## Working in this repo

These rules apply to EVERY shipped skill — `ci-speedup`, `ci-score`,
`ci-secure`, `github-actions-runners`, `sling` — not just the one they were first written for.

- **`skills/<skill>/SKILL.md` is that skill's authoritative spec.** Read it
  before editing anything else under the skill.
- **Every installable skill ships zero maintainer-loop infra.** The `skills`
  CLI copies `skills/<name>/` recursively, excluding only `{.git, __pycache__,
  __pypackages__}` — there is no dotfile/ignore exclusion. So anything that must
  NOT ship to end users (loop prompts, drafting scripts, the dogfood workflow,
  runtime capture dirs) lives under `maintainers/<skill>/`, never under
  `skills/<skill>/`. One install-surface guard per skill under `tests/`
  (`test_skill_install_surface.py` for ci-speedup, `test_ci_score_…` and
  `test_ci_secure_install_surface.py` for the others) makes this a PASS/FAIL
  invariant — each fails if maintainer infra leaks back into its skill dir. — except `sling`, which ships no scripts and has no
  `maintainers/sling/` tree to leak from; the repo-wide internal-identifier
  guard covers it, and it gets a per-skill guard the day it grows either
- **Keep the changelog current.** Every change that alters a skill's behavior
  adds a fragment under `skills/<skill>/changelog.d/`, *in the same PR*: one
  new file `<slug>.<added|changed|fixed|removed>.md` holding the dated (UTC),
  PR-citing `(#N)` bullet that would have gone into `CHANGELOG.md` (format in
  that directory's `README.md`). Never edit `CHANGELOG.md` by hand: CI refuses
  it, and only `maintainers/scripts/assemble_changelog.py`, run by a maintainer
  at release, writes it. If you changed a skill and added no fragment, the PR
  is incomplete. Pure-docs / test-only refactors that don't change behavior can
  be noted briefly or skipped.
- **Tests.** From the repo root, `python3 -m pytest -v` runs every suite (the
  root `pyproject.toml` wires the paths). The suite needs pytest **and PyYAML** —
  `pip install -e ".[dev]"` installs both; without yaml, pytest aborts at
  collection with `INTERNALERROR` and no test runs. CI runs the same suite split into two
  parts on two runners, four workers each
  (`python3 -m pytest -v -n 4 --dist worksteal --shard K/2`), in full in the
  merge queue and only the tests of what changed on a PR (`CONTRIBUTING.md`); the
  `.githooks/pre-commit` hook runs it locally (`git config core.hooksPath
  .githooks`).

## Public-output privacy gate

This repo is public, so every public GitHub write must pass the privacy gate
(`.github/scripts/check_public_output.py`). The full rules live in AGENTS.md,
section "Public-output privacy gate".

## Opt-in DEBUG logging (off by default)

The skill's scripts call `logger.debug(...)` at every interesting boundary — gh
API calls, per-pattern detector dispatch, rate-governor decisions, etc. These
calls live in the shipped code; whether they surface depends on the runtime log
level, which defaults to quiet. `ci-speedup` follows the `STARSLING_LOG_LEVEL`
convention (referenced in `skills/ci-speedup/scripts/collect_runs.py`) for opting
into DEBUG output; raise the log level to DEBUG when you need a diagnostic trace
of a run. The debug lines record **endpoints, response sizes, and
pattern/workflow names — never gh response bodies**, so secrets returned by gh
API calls won't appear. Workflow file paths and pattern names DO appear; review a
captured log before sharing it externally if your workflow names are sensitive.

## Registry-scanner triggers

Before changing anything under `skills/`, check it against the six shapes the
registry security scan has flagged before; the table and the two hand-review
rules live in AGENTS.md, section "Registry-scanner triggers".

## Registry audit triage (maintainers-only)

When a published skill shows a failing security audit on skills.sh, do NOT
start reverse-engineering it by hand — that path has already been walked and it
costs hours. Run `maintainers/skills-registry-security/` instead; it answers
"is this finding real, or is the registry auditing stale content?" in seconds
and prints the evidence either way. Overview:
`maintainers/skills-registry-security/README.md`. The model behind it —
including why a fresh audit timestamp proves nothing, and the precondition to
check before concluding an install did nothing — is in that skill's
`references/audit-pipeline.md`.

## Maintainer self-improvement loops (local, maintainers-only)

`ci-speedup` has local, maintainer-only loops that run on a maintainer's machine
via Claude Code — **never as a GitHub Action** — so private run data can't leak
to CI or fork PRs. Full runbook: `maintainers/ci-speedup/MAINTAINERS.md`.

- **Gap → catalog loop.** When a drilled long pole's job log matches no catalog
  detector, the skill fills the gap with a log-grounded LLM analysis (SKILL.md
  phase 4a) and auto-captures it to the gitignored `.ci-speedup-gaps/` (phase
  4b). From a maintainer **source checkout** it then drafts a deterministic
  `_parse_log` detector + test + `_FIX_META` and asks once before opening a PR
  (phase 4c). Committed infra: `maintainers/ci-speedup/loops/gap-to-catalog-prompt.md`
  + `maintainers/ci-speedup/scripts/draft_detector.py`.
- **Transcript self-improvement loop.** Reads a whole session and turns operator
  steering into durable `SKILL.md` / reference-doc / `evals` edits. Committed
  infra: `maintainers/ci-speedup/loops/loop-analysis-prompt.md` +
  `loop-summary.schema.json`, aggregated by
  `maintainers/ci-speedup/scripts/aggregate_lessons.py`.

**Loop data is precious and never committed.** `.ci-speedup-gaps/`,
`.ci-speedup-loop/`, and `.ci-speedup-dogfood/` (the dogfood loop's third-party
repo clones + run captures) are gitignored. They hold third-party job logs /
transcripts / clones (possible repo internals or tokens), are **never committed**,
and git **cannot restore them if deleted** — keep bulk `git clean` and parallel
agents away from the tree while they are populated. Only the human-reviewed PR the loop proposes
(a detector + test, or a SKILL.md / references / evals edit) is ever committed.

## NEVER

- Never `git add -A` / `git add .`. Stage only the files you touched this
  session, by explicit path — a bulk add sweeps in unrelated or generated files.
- Never commit to `main` directly. `main` is protected; branch protection
  requires the `test` check to pass (the tests of what the PR changed, then the
  full `pytest -v` in the merge queue) — open a PR.
- Never commit `.ci-speedup-gaps/`, `.ci-speedup-loop/`, or `.ci-speedup-dogfood/`
  (gitignored, maintainer-local, may contain secrets; unrecoverable if deleted).
