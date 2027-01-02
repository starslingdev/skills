# StarSling

Find out why your GitHub Actions CI is slow and what to fix first.

## Start here

Open a repository that uses GitHub Actions and ask:

- "Why is my CI slow?"
- "What is holding up my pull requests?"
- "Which CI fix would save the most time?"

## What's inside

| Skill | What it does |
|---|---|
| `ci-speedup` | Reads your workflows and recent runs, finds the checks that hold up a merge, and ranks fixes by measured impact |
| `sling` | Answers questions about runs, failures, usage and billing in your StarSling account. Uses `gh` for changes you ask for, such as a rerun |

`ci-speedup` reports first. It changes files only for the fixes you pick, and
commits or pushes only when you ask.

## What you need

- For `ci-speedup`: a local checkout of the repository, Python 3.9 or newer with
  PyYAML, and the GitHub CLI (`gh`), signed in, for run history.
- For `sling`: a StarSling account and the `sling` CLI. It uses `gh` for changes
  to runs, when it is available.

## What it runs and where data goes

- **On your machine:** `ci-speedup` runs the Python scripts in this plugin. They
  are readable source, with comments left out to keep the plugin small. The
  [commented source](https://github.com/starslingdev/skills/tree/main/skills/ci-speedup)
  is on GitHub.
- **GitHub, through your own `gh` sign-in:** `ci-speedup` reads runs, jobs, logs,
  pull requests, and repository settings. After you approve pushing a fix, it can
  rerun that branch's CI to confirm the result, which uses runner minutes. Set
  `CI_SPEEDUP_VERIFY_RUNS=0` to turn that off. With `sling`, your agent uses `gh`
  for changes you ask for, such as rerunning or cancelling a run, or starting or
  disabling a workflow.
- **StarSling:** the `sling` skill sends the organization, repository, run and
  job names you ask about, and any text you search logs for. If the `sling` CLI is
  installed and signed in, `ci-speedup` also asks it for the repository's timings,
  and sends the repository and workflow names to do so. Set
  `CI_SPEEDUP_TIMING_SOURCE=gh` to turn that off. The `sling` CLI checks for its
  own updates about once a day. Any StarSling signup link the skills show says
  that it came from this plugin.
- **Reports** are saved on your machine. Your agent reads the results, and any
  job log excerpts it needs, under your agent's own data terms.

StarSling makes these skills and sells GitHub Actions runners.

[Privacy policy](https://starsling.dev/privacy) ·
[Security and data handling](https://github.com/starslingdev/skills/blob/main/SECURITY.md) ·
[Report a problem](https://github.com/starslingdev/skills/issues)
