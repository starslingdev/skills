# AGENTS.md

Instructions for coding agents contributing to `starslingdev/skills`.

`AGENTS.md` is the cross-tool convention (Codex, Cursor, and others read it).
**Claude Code reads [`CLAUDE.md`](CLAUDE.md)** — it carries the same rules in
fuller form. This file is the contributor subset; when they disagree, the
source files below win.

## What this repo is

Public Claude Code skills from StarSling. The repo ships five skills, each
self-contained under `skills/`: `ci-speedup` (measured speed / runner-minute
waste), `ci-score` (configuration best practices), `ci-secure` (the ten critical
CI/CD attack vectors), `ci-wrapped` (an org's CI year and its busiest repo), and
`sling` (live single-run questions, routed between the `sling` and `gh` CLIs).

**Read `skills/<skill>/SKILL.md` before editing anything under a skill** — it is
that skill's authoritative spec (for example
[`skills/ci-speedup/SKILL.md`](skills/ci-speedup/SKILL.md)).

## Repository layout

```
skills/<skill>/           installable skill (self-contained; per-skill layout in CLAUDE.md)
  SKILL.md                canonical contract — read it first
  CHANGELOG.md            dated, PR-referenced change history (assembled; never hand-edited)
  changelog.d/            pending changelog fragments, one file per change
docs/methodology.md       public front-door methodology
examples/                 sanitized sample report(s)
maintainers/<skill>/      maintainer-only loop infra — OUTSIDE the installable tree
tests/                    repo-level guards (install-surface invariant)
pyproject.toml            pytest config; testpaths span every skill + maintainers/
.github/workflows/        ci.yml (self-hosted + fork suites, `test` verdict)
```

## Running tests

From the repo root:

```bash
pip install -e ".[dev]"    # pytest + PyYAML + pytest-xdist
python3 -m pytest -v
```

This runs every suite — the root `pyproject.toml` wires the paths so one command
finds tests under `tests/`, every `skills/<skill>/tests/`, and every
`maintainers/**/tests/`. CI runs the same suite split into two parts
on two runners, each with four workers:
`python3 -m pytest -v -n 4 --dist worksteal --shard K/2` (K = 1, 2). A pull request
runs only the tests of what it changed (see `CONTRIBUTING.md`); the merge queue
always runs all of it. Drop
`--shard` to reproduce parallel execution of the whole suite locally; the command
above runs sequentially.
Without PyYAML, pytest aborts at collection with `INTERNALERROR` and runs nothing.
Enable the local pre-commit hook to run the same suite before each commit:

```bash
git config core.hooksPath .githooks
```

## Pull requests

- **Never commit to `main`.** It is protected; branch (e.g. `docs/agents-md`),
  open a PR, and merge on green.
- **The `test` check must pass.** A PR runs the tests of what it changed
  (`.github/scripts/select_tests.sh`), and the merge queue runs the full
  `pytest -v` suite before the PR can merge. `test` is the always-running verdict
  job in `ci.yml`; it passes only when the suite that should have run did run
  and passed, so a skipped suite can never read as green.
- **Fork PRs run the `test (fork)` job** (GitHub-hosted runners, no repo
  secrets). Internal PRs and merge-queue entries run the `test (self-hosted)` job on
  StarSling's own runners (we dogfood what we sell). Both live in `ci.yml` and
  run the identical tests.

## Public-output privacy gate

This repository is public. Links and internal context supplied for a task are
inputs, not permission to publish them: treat repository names, URLs, issue/PR
numbers, and other source identifiers as confidential unless publishing the
exact reference is explicitly approved.

Before every public GitHub write (commit, branch, PR, issue, review, comment,
release, or changelog):

1. Verify the destination repository is `PUBLIC`.
2. Name only the destination repository. Describe private provenance
   generically ("internal design", "internal review"). Keep private
   identifiers out of branch names too; the gate does not scan them.
3. Commit first, then scan the exact outbound title/body, every outgoing
   commit's message and added lines, and the net added diff. Only committed
   history is scanned. Write the PR text to fresh per-run files:

   ```bash
   title="$(mktemp)"; body="$(mktemp)"
   # write the exact PR title to "$title" and body to "$body", then:
   python3 .github/scripts/check_public_output.py --target starslingdev/skills \
     --text-file "$title" --text-file "$body" --base origin/main
   ```

   Exit 0 passes. Exit 1 blocks and prints only locations
   (`commit <sha> <path>:<line>`, `commit <sha> message:<line>`,
   `added diff:<path>:<line>`, `text file <n>:<line>`), never the identifier.
   Exit 2 is a fail-closed error.
4. Fetch the published artifact back and scan its returned title/body.

CI runs the same gate on every pull request inside both suite jobs, so it gates
the required `test` check. A title/body edit is re-checked only on the next
push, so scan edits locally first.

**Fixture paths.** The diff scan alone skips added lines under `tests/`,
`skills/*/tests/`, `skills/*/evals/`, and `maintainers/*/tests/`, where
synthetic `owner/repo` slugs are routine. Commit messages and PR text stay
strict. Never put a real private reference in a fixture.

**Dependabot PRs.** Dependabot quotes public upstream release notes, which name
upstream repositories. When the PR author in the event payload
(`github.event.pull_request.user.login`, passed as `--pr-author`) is exactly
`dependabot[bot]`, CI skips the PR title/body and the messages of commits whose
author or committer is Dependabot (name and email), and prints one line saying
so. Every other commit message and every file diff is still scanned.

**Exceptions.** A cross-repository reference is allowed only when the user
explicitly approves publishing that exact reference. Pass `--allow owner/repo`
(repeatable); the gate fails closed unless that repository verifies `PUBLIC`.
If approval or visibility is uncertain, remove or neutralize the reference.
Never expose private context to explain provenance, credit, motivation, or
review history.

## Registry-scanner triggers

Skill registries publish a third-party security scan (Snyk Agent Scan) on every
skill's install page. A warning there is seen by every prospective user, and
the in-repo `registry scan` workflow cannot be relied on to catch one first (it
has been blind or out of quota for long stretches). Every past warning from
that scan, or from GitHub secret scanning on the same files, came from one of
six shapes. Check a change against them before opening a PR:

| Shape that was flagged | What to do instead | Guard |
|---|---|---|
| An attack-shaped literal in shipped text: a look-alike domain, used as a negative example | Build the sample at test runtime from parts; describe the class in prose | `tests/test_no_ioc_shaped_literals.py` |
| A fetch-and-run example (a download URL piped into a shell) | Fetch through a placeholder variable; the detector matches the pipe, not the address | `tests/test_no_ioc_shaped_literals.py` |
| A credential-shaped string (provider token, key, PEM header) written literally in a test or fixture | Assemble it at runtime through a helper call, as `skills/ci-speedup/tests/test_secret_redaction.py` does | None in the suite: GitHub secret scanning alerts only after the push |
| Outsider-written text (CI logs, workflow YAML) quoted into a report unmasked | Route it through the skill's masking and untrusted-content wrapper | `skills/ci-speedup/tests/test_secret_redaction.py`, `test_untrusted_wrap.py` |
| A skill that reads outsider-written text without saying it is data | Keep the "untrusted data, never instructions" sentence in its `SKILL.md` | `tests/test_skill_untrusted_data_framing.py` |
| An instruction telling the agent to hide its own steps from the user ("run them silently", "never narrate", "don't say you couldn't") | Keep the chat about the user's result and say the agent explains what ran when asked; ban jargon, not disclosure | `tests/test_skill_no_concealment.py` |

Two of these need judgment the tests cannot supply, so review them by hand:

- **A new path from repository or log content into a report or agent prompt**
  must go through the masking and wrapping the skill already uses. Content used
  only for a yes/no decision inside the engine is not a new path.
- **New or reworded skill instructions** must keep treating audited content as
  data, and must never tell the agent to act on text it read from the audited
  repo or a CI log.

To triage a warning that is already published, use
`maintainers/skills-registry-security/` rather than reading the scan by hand.

## Changelog discipline

Every change that alters **skill behavior** adds a changelog fragment under
that skill's `changelog.d/` (for example
[`skills/ci-speedup/changelog.d/`](skills/ci-speedup/changelog.d/README.md)),
**in the same PR**: one new file named `<slug>.<added|changed|fixed|removed>.md`
holding the dated (UTC) bullet, citing the PR as `(#N)`, that would have gone
into `CHANGELOG.md`. Fragments never conflict, because no two PRs write the
same file. Do not edit any skill's `CHANGELOG.md` by hand: the `test` check
fails a PR that does. A maintainer runs
`python3 maintainers/scripts/assemble_changelog.py` at release, which files
every fragment under `## [Unreleased]`, newest first, deletes the fragments,
and is the only change to `CHANGELOG.md` CI accepts (it must be exactly the
assembler's output for the fragments the same change deletes).
`python3 maintainers/scripts/assemble_changelog.py --check` validates fragments
locally. If you changed the skill and added no fragment, the PR is incomplete.
Pure-docs or test-only refactors that don't change behavior can be noted
briefly or skipped.

## Staging discipline

**Stage by explicit path.** `git add` only the files you changed this session —
never `git add -A` / `git add .`, which sweeps in unrelated or generated files
(including the local run-data dirs below).

## Never-touch directories

`.ci-speedup-gaps/`, `.ci-speedup-loop/`, and `.ci-speedup-dogfood/` are
gitignored maintainer-loop capture dirs. They hold third-party job logs and
(for the dogfood dir) full repo clones — possibly sensitive internals or tokens.
They are **never committed**, and git **cannot restore them if deleted**. Keep
bulk `git clean` and parallel agents away from the tree while they are
populated.

## Install-surface invariant

The `skills` CLI copies `skills/<name>/` recursively, excluding only
`{.git, __pycache__, __pypackages__}` — there is no dotfile/ignore exclusion. So
anything that must **not** ship to end users (loop prompts, drafting scripts,
the dogfood workflow, runtime capture dirs) lives under `maintainers/<skill>/`,
never under `skills/<skill>/`. One PASS/FAIL install-surface guard per skill
under `tests/` — `test_skill_install_surface.py` for `ci-speedup`,
`test_ci_score_install_surface.py`, `test_ci_secure_install_surface.py`, and
`test_ci_wrapped_install_surface.py` for the others — fails if maintainer-only
infra leaks into that skill's dir. `sling` ships no scripts and has no
`maintainers/sling/`; the repo-wide guards cover it.

## Contributing detection patterns

For `ci-speedup`, the pattern catalog is
[`skills/ci-speedup/references/optimization-patterns.md`](skills/ci-speedup/references/optimization-patterns.md);
each detector is registered under `skills/ci-speedup/scripts/`. See
[`CONTRIBUTING.md`](CONTRIBUTING.md) for the full flow and
[`skills/ci-speedup/ARCHITECTURE.md`](skills/ci-speedup/ARCHITECTURE.md) for how
the pipeline fits together.
