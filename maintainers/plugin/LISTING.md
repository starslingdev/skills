# StarSling

Find out why your GitHub Actions CI is slow and what to fix first. Then grade
your workflow configuration, scan it for critical security holes, and see your
year in CI.

## Start here

Open a repository that uses GitHub Actions and ask:

- "Why is my CI slow?"
- "Grade my CI."
- "Is my CI secure?"

## What's inside

| Skill | What it does |
|---|---|
| `ci-speedup` | Reads your workflows and recent runs, finds the checks that hold up a merge, and ranks fixes by measured impact |
| `ci-score` | Grades your workflow configuration against CI best practices |
| `ci-secure` | Scans workflows for critical attack paths and explains each one in plain English |
| `ci-wrapped` | Builds a page of your year in CI from GitHub run and pull request history |
| `sling` | Answers questions about runs, failures, usage and billing in your StarSling account |

The three audit skills report first. They edit workflow files only for the
fixes you pick, and commit or push only when you ask.

## What you need

- A local checkout of the repository, and Python 3.9 or newer with PyYAML.
  `ci-wrapped` needs Python 3.10 or newer.
- The GitHub CLI (`gh`), signed in, for `ci-speedup` run history and for
  `ci-wrapped`. `ci-secure` uses it for extra checks when it is available.
- A StarSling account and the `sling` CLI, for the `sling` skill only.

## What it runs and where data goes

- **On your machine:** the skills run the Python scripts in this plugin. The
  scripts are readable source.
- **GitHub:** `ci-speedup`, `ci-secure` and `ci-wrapped` read runs, jobs, logs,
  pull requests and repository settings through your own `gh` sign-in.
- **StarSling:** the `sling` skill sends the organization, repository, run and
  job names you ask about. If the `sling` CLI is installed and signed in,
  `ci-speedup` also asks it for the repository's timings, and sends the
  repository and workflow names to do so. Set `CI_SPEEDUP_TIMING_SOURCE=gh` to
  turn that off. `ci-wrapped` asks StarSling only when you run it with `--sling`.
- **Reports** are saved on your machine. Your agent reads the results, and any
  job log excerpts it needs, under your agent's own data terms.

StarSling makes these skills and sells GitHub Actions runners.

[Privacy policy](https://starsling.dev/privacy) ·
[Security and data handling](https://github.com/starslingdev/skills/blob/main/SECURITY.md) ·
[Report a problem](https://github.com/starslingdev/skills/issues)
