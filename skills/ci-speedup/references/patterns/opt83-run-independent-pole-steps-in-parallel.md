---
pattern: OPT83
impact: MEDIUM
class: structural
detector: critical-path
risk: MEDIUM
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: run-independent-pole-steps-in-parallel
title_template: 'Independent steps on the long pole run one after another'
category: 14
---

# OPT83 — Independent Steps on the Long Pole Run One After Another

For package suites inside one Bun workspace step, see [OPT88](#opt88--test-concurrency-is-a-guess-not-a-measurement). Check which packages wait on dependencies and the [parallel-test safety checklist](https://github.com/starslingdev/skills/issues/602) before changing the package schedule.

**TL;DR**: The slowest job gating the merge runs several independent compute steps (say lint, typecheck and unit tests) one after another on one runner. When they can safely share the runner, grouping them side by side has an uncredited upper bound. When two Go test steps each need the runner's cores, move one into a sibling job, preserve the required check through a strict aggregator, and report both the measured merge-wait saving and the added runner-minute cost.

**Anti-pattern**: A drilled long-pole job whose measured step decomposition shows two or more heavy compute steps, adjacent in the workflow file, none of which depends on another's output.

**Detection heuristic** (routed from the measured critical path, once per drilled pole; no gh call of its own). A step is a candidate when:

1. its category is compute (build, test, scan or package);
2. its name is not boilerplate and does not contain the word sleep, wait, wait-all or cancel;
3. it measures at least 20s and at least 15% of the pole's decomposed p50.

Two or more candidates that sit directly next to each other in the job's top-level `steps:` list form a run. Any other step between them breaks the run, including a setup step, a `parallel:` group and a `wait`, `wait-all` or `cancel` step: its effects, or the order it enforces, would change if the candidates moved together. A step already inside a `parallel:` group or marked `background: true` is not a candidate. When several runs qualify, the one with the largest upper bound is the only one checked: if it fails independence, the pole is held back (the held-back row names its steps), and no other run is tried.

**Independence (fails closed)**: independence is read from the workflow YAML, never from timings. If any fact below cannot be established, the pole is **held back** (counted, listed, and shown in the Data sources row "independent steps: held back"), never reported.

| Held back when | Why |
|---|---|
| step timings unreadable (a missing, non-numeric or non-finite p50 included); a step record unreadable (not an object, no name, no category, or one name twice); workflow file unreadable | nothing to derive the run from |
| the pole's check is produced by more than one workflow file | which file's steps ran is unknown |
| pole job not matched to one YAML job; a qualifying step not matched to exactly one YAML step | the timings cannot be tied to the YAML that would change |
| the pole's job holds a `parallel:` group that could not be read (malformed: not a list, contains itself, nested too deep, or holds a non-step item) | that group's steps were never read, so whether they write the build tree, start a server or set GITHUB_ENV is unknown |
| a candidate, or any step before the last one, sets `background:` with a `${{ }}` expression | whether it runs alongside them is only known when the workflow runs |
| two candidates use the same cache or artifact (`actions/cache`, `upload-artifact`, `download-artifact` with the same path, key or name) | they would race on it |
| a candidate is an action (`uses:`) | its effects are not read |
| a candidate publishes, deploys or uploads (measured category `package`, or `publish`, `deploy`, `upload`, `push`, `gh release`, `goreleaser`, an `s3`/`gsutil`/`azcopy` copy in its name or command; a bare `release` such as `cargo build --release` does not count) | it relies on the checks beside it having passed first; inside a group the default `if: success()` ordering between them is gone |
| a candidate reads another's `steps.<id>.outputs` | a real dependency |
| any candidate but the last writes `GITHUB_ENV`, `GITHUB_OUTPUT` or `GITHUB_PATH` | later steps would see different state |
| a `${{ }}` anywhere in a candidate other than its name (command, working directory, `env:`, `shell:`, ...), or in the job's or workflow's `defaults.run.working-directory` | it is only known when the step starts |
| a candidate changes directory (`cd`, `pushd`, `popd`) | the effective working directory is not statically known |
| a candidate that may write build output (build or package by name or by any command line; `tsc --noEmit` is not a build) shares its effective working directory with another candidate, or one directory sits inside the other (`./web`, `web/` and `web` are one directory), whichever step comes first. A working directory outside the checkout (`..`, `../x`, an absolute path) overlaps every tree. When a build is among the candidates, any candidate whose command reaches outside its own tree (`--prefix`, `--cwd`, `--dir`, `-C`, `--outDir` or `--out-dir`, a `../` or absolute path) counts as sharing every tree | run side by side, the build writes files the other step is reading |
| a candidate carries a step-level `if:` | the group's shape would change by condition |
| a candidate sets `continue-on-error` (anything but a literal `false`) | a step allowed to fail changes what a failing child does to the job once they run side by side |
| the job has `services:` containers; two candidates drive Docker; any candidate runs Lighthouse (`lhci` or `lighthouse`); or two candidates in one tree run the same Cargo, Maven, Gradle, .NET (`dotnet test`, `build`, `run`, `publish`), sbt, Swift (`swift test`, `swift build`), Mix (`mix test`, `mix compile`) or Xcode (`xcodebuild`) build, or both run a recognised coverage tool (`pytest --cov`, `coverage run`, `nyc`, `c8`, `--coverage`, `go test -coverprofile`) | they share state the workflow file does not show as a dependency (one `target/`, `bin/` and `obj/`, `.build`, `_build` or DerivedData folder and its lock, one coverage file, one daemon or database, or one runner's cores, which a Lighthouse audit shares with anything beside it and which skews its scores) |
| any line, or any `&&`, `\|\|`, `;` or `\|` part of a line, of a candidate's command is a dependency install (`npm ci`, `pip install`, `uv sync`, `bundle install`, ...) | it writes the dependency tree every other candidate reads |
| any step up to the last candidate (before them or one of them) runs Docker, Podman or Compose, or is a container action (`docker://`, a Docker or Compose action); or any step before the first candidate runs with `background: true` | the job starts a container or a server the candidates would all use at once (one database, one port) |

These verdicts are counted only, never listed as held back: the pole has no workflow file (a check no workflow produces; one that more than one workflow produces is held back instead), fewer than two qualifying steps, qualifying steps not adjacent (anything between them: a step, a group or a wait), steps already run in parallel.

**Fix recipe**: rewrite only the qualifying steps as one `parallel:` group, leaving everything else in place:

```yaml
steps:
  - uses: actions/checkout@v4
  - run: npm ci
  - parallel:
      - name: Lint
        run: npm run lint
      - name: Typecheck
        run: npm run typecheck
      - name: Unit tests
        run: npm test
```

**Separate-job extension for Go tests that cannot share one runner**: move one candidate unchanged into a sibling job that runs beside the remaining work. Duplicate the measured setup it needs. Add one final aggregator with `if: always()` and `needs:` on every sibling; it succeeds only when every upstream `result` is `success`, and it keeps the required check name branch protection already expects. A local container or background service is not this recipe because it is not reachable from the sibling runner; that shape remains held back. The split is also held back, with its reason, when a later step or a job output may read what the moved step writes (a coverage gate or report upload would lose its input), when a step before the candidates is not setup, checkout or install (the sibling's duplicated work is then unmeasured), and when the job is a matrix (setup repeats in every cell).

When the original job gates merges, have an admin add the new check names
to the required set in the branch's ruleset or branch protection. Update the
aggregator's `needs:` and retain its failure behavior. Measure the new job's
CPU and memory needs on its own workload and include its new setup floor in
the runner-minute cost. See "Checklist for a job split" in `references/structural-track.md`.

The extension sizes merge wait, re-derived from measured step p50s, as up to the serial candidate sum minus the slower of (a) the remaining candidates in the original job and (b) the moved candidate plus measured setup; the aggregator job's own pickup comes off it. Its runner-minute effect is an **added cost** stated as a floor, at least +(duplicated setup) runner-min per run, since the aggregator job and per-job minute rounding add more, and it states that the workflow uses one additional concurrent runner. Public evidence: openclaw/crabbox#2645 split a Windows gate; openclaw/crabbox#1722 moved an all-module pass beside the race job; openclaw/crabbox#1639 moved coverage out of the serial Go job.

**Database startup extension**: when a measured dependency install immediately
precedes a measured database startup on a drilled job, look for an independent
official database image in a literal Docker command or readable Compose file,
or a recognized database setup action. Withhold when Compose builds an image,
the database mounts files from the install, or the audited configuration
cannot establish independence. The overlap ceiling is the lesser of the install p50 and the startup p50, including a separate
measured Compose wait on the same service when present, and an overlap under
10s is not reported. It leaves runner-minute savings unsized until benchmarked.

For Compose, start the existing service before install with
`docker compose up -d <db>` and run `docker compose up --wait <db>` after
install, before tests. `--wait` waits for health only when the service defines
a `healthcheck`; without one it returns once the container runs, so add a
`healthcheck` that probes the database (for example `pg_isready`) or keep a
bounded readiness probe. For a detached container, retain a bounded health check
after install. Job-level `services:` with equivalent settings can also start
the database before the first step. Confirm install hooks do not use the
database and that startup does not read files created by install. Keep the
same tests and make the health check fail the job when the database is
unhealthy. Compare both the wait step and job duration on the same commits.

**Public evidence:** [How we made our CI 3x faster](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster)
describes starting the database while dependencies install.

Parallel steps (changelog 2026-06-25) run the group's children concurrently with an implicit wait at the group's end. Sources: [GitHub changelog](https://github.blog/changelog/2026-06-25-actions-steps-can-now-be-run-in-parallel/) and [workflow syntax: `jobs.<job_id>.steps.parallel`](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idstepsparallel). **Runner caveat**: GitHub-hosted runners support it; on self-hosted runners, run actions/runner 2.336.0 or newer: its release notes list background steps in 2.335.0 and, in 2.336.0, a fix that stops a cancelled background step from affecting the job result. GitHub publishes no minimum runner version for the feature itself. The feature is documented for github.com and GitHub Enterprise Cloud, not GitHub Enterprise Server. At most 10 background steps run at once (more queue for a free slot); a background step's outputs are visible only after a `wait` or `wait-all` that covers it (this audit assumes the same of its `GITHUB_ENV` and `GITHUB_PATH` writes); the syntax is not usable inside composite actions.

**Mandatory guardrail (this pattern is invalid without it)**: the independence checklist above, a CPU and memory headroom check on the runner, and each step keeping its own log so a failure still names its step.

**No-weakening rail**: use `parallel:` (a failing child fails the job at the group's end or the next wait) rather than bare `background:`, unless every background step is covered by a `wait` or `wait-all` and none sets `continue-on-error`. Never `cancel:` a step that does real verification. Never drop, narrow or skip a step.

**Conservative rollout (REQUIRED)**: one PR; compare the job's wall time over the next sampled runs; keep the serial form on the merge queue until the gain is measured.

**Sizing**: the same-runner recipe remains deliberately uncredited: no `_SIZING` model, no wall-clock or runner-minute saving. Its only number is the upper bound (sum of the candidates' p50s minus the largest), which assumes each step keeps its solo speed on one runner; CPU, memory and disk contention can erase it. The separate-job extension re-derives an up-to wall-clock saving from the pole's measured step decomposition and states the duplicated setup as a signed runner-minute added cost per run, as a floor; it never turns that added cost into a saving. **Benchmark first** on the same commits and keep either rewrite only if the measured gain holds.

**Risk**: **MEDIUM** — a missed dependency can turn a green job into an order-dependent one.
