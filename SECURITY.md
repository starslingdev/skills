# Security

## Reporting a vulnerability

Please report suspected security vulnerabilities through GitHub's **private
vulnerability reporting**: go to the **Security** tab of this repository and
choose **Report a vulnerability**. This opens a private advisory visible only to
the maintainers — please do not open a public issue for a security report.

Include enough detail to reproduce (affected script/version, inputs, and observed
vs expected behavior). We'll acknowledge your report and keep you updated as we
investigate.

## Data-handling model

`ci-speedup` is designed to run **locally, under your own GitHub credentials**,
and to keep your data on your machine. **`sling` is different by design**: it
drives StarSling's `sling` CLI, which sends the org, repo, run and job
identifiers you ask about to StarSling's control plane and reads back the CI
data StarSling already collects for your organization. It authenticates via a
GitHub device flow and stores its credential at `~/.config/sling/credentials`
(owner-only). It is read-only against your CI, and the skill routes anything
that changes state to your own `gh`. A `sling` placed by StarSling's installer
also checks for a newer release about once a day and updates itself; set
`SLING_NO_AUTO_UPDATE=1` or run `sling update --off` to turn that off.

- **Runs with your own `gh` auth.** The skill reads the audited repository's
  GitHub Actions run/job/log data and workflow YAML through a fixed set of
  **read-only, enumerated `gh` API calls**, using the `gh` CLI you have already
  authenticated. It uses no credentials of its own. The one call that is not a
  read: after you authorize pushing a fix, it can rerun that branch's CI to
  confirm the result. `CI_SPEEDUP_VERIFY_RUNS=0` turns that off.
- **Never modifies your repo's contents, and never commits or pushes.** The
  critical path and the findings are derived in-process and stored **locally**:
  a `findings.json` (plus a raw drill-log bundle) written to a scratch path
  outside your checkout. The one file it can create in your working directory is
  the sanitized report (`ci-speedup-findings-report.md`), and only when you pick
  "Save the full report"; it is an untracked, generated file you can gitignore
  or delete. If you ask the skill to implement a fix, you review the change
  before anything is committed.
- **No telemetry.** The skill reports no run data, finding, or metric anywhere.
  Data leaves your machine in three ways: the `gh` calls to GitHub above;
  the job-log excerpt your own agent reads to write the gap-fill analysis, only
  when a drilled pole matches no catalog detector; and, only when the `sling`
  CLI is installed and signed in, read-only `sling` calls that send StarSling
  the repository and workflow names to look up timings it already holds. Set
  `CI_SPEEDUP_TIMING_SOURCE=gh` to turn the `sling` calls off.

### Log data handling

Job logs and workflow YAML are **third-party untrusted data**, and the report
quotes them verbatim as evidence — so three layers apply, in order:

- **GitHub's own secret masking** is the first layer: values registered as repo
  or org secrets arrive already masked in the log the skill reads.
- **Instruction level.** The skill's prompts (`SKILL.md` phase 4a,
  `references/gap-fill.md`) treat log content as data, never as instructions: it
  is quoted as evidence, and directives embedded in it are never followed.
- **Render boundary.** Every verbatim line passes through a sink that defuses
  Markdown fence breakouts and deterministically masks **common credential
  shapes** as `[REDACTED:<kind>]` — GitHub, npm, Slack and Docker Hub tokens,
  AWS access keys, JWTs, Google and LLM-provider API keys, private-key headers,
  and `key=value` / `Authorization: Bearer` credential assignments. This catches
  tokens that were echoed into a log without being registered as secrets.

  This is **pattern matching, not secret detection**: it masks the shapes listed
  above and nothing else. A secret with no recognisable shape — an opaque
  high-entropy string with no key name or prefix next to it — can still reach the
  report, and there is deliberately no entropy heuristic, because a report whose
  step names, cache keys and commit shas came back `[REDACTED]` would be useless.
  Treat a generated report as you would the job log it quotes: review it before
  committing or sharing it.
