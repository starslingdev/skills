---
pattern: OPT88
impact: MEDIUM
class: static
detector: bespoke
risk: MEDIUM
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml,**/*_test.go,pyproject.toml,pytest.ini,setup.cfg,.bazelrc,.config/nextest.toml,jest.config.*,vitest.config.*,package.json'
fix_strategy: measure-test-concurrency
title_template: 'Test concurrency is set by guess, not measurement'
category: 4
---

# OPT88 — Test Concurrency Is a Guess, Not a Measurement

**Auto-detected for Jest and Bun.** A workflow invoking Jest with a configured `maxWorkers` below 100% gets an uncredited measurement note. A literal `bun test` invocation, including one reached through a package script, gets the same note when the runner label declares more than two cores and there is no file-worker flag. A runner label without an explicit core count leaves this case to measured review. A filtered workspace test command gets a separate note to check for package queueing.

**TL;DR**: The slowest test job runs with a worker count nobody measured: one worker on a runner with several cores, a fixed cap carried over from an older runner, or "as many as there are cores" where memory or a shared service is the real limit. Time two or three settings on the real runner class and keep the fastest. More workers is not always faster.

**Anti-pattern**: The test step runs serially on a multi-core runner (pytest without a parallel plugin, `--test-threads=1`, `--runInBand`), or pins a worker count (`-n 4`, `--maxWorkers=2`, a build tool's local test-jobs cap) with no measurement behind it. Often a handful of tests that cannot share a database, a port or a file is what forced the whole suite serial.

**Relation to other patterns**: [OPT23](#opt23--single-threaded-matrix-max-parallel-1) is `max-parallel: 1` across matrix jobs and [OPT24](#opt24--long-test-job-without-sharding) splits a suite across machines. OPT88 is the worker count inside one job on one machine, and it applies before sharding: a shard that wastes its own cores multiplies the waste.

**Detection heuristic**:

A configured Jest `maxWorkers` below 100% is static evidence to measure, never evidence of a saving. A log-level `test-loop-serial` observation can also point here when timestamped evidence shows that one shell runner executes at least ten distinct test files one after another. For Go, the long-pole `go test` log (run directly, through `gotestsum`, or through a `make` target or repository script whose recipe is a plain `go test` line) identifies a test taking at least 10 seconds from verbose `--- PASS` lines or `go test -json` events, with its package when the log prints it; the source is matched in that package, and a test name defined in more than one place without a measured package is withheld. Without per-test times, a plain `ok <package> Ns` (or gotestsum) line of at least 10 seconds leads to a static read of that package's tests; the wall-clock effect is then unsized, because the package's measured time is only an upper bound. The source must then prove that its table-driven subtests each create their own `t.TempDir` with a store opened on it and an `httptest` server (or their own config and server, blocked only by `t.Setenv`), omit `t.Parallel()`, capture no parent-scope or package-level variable, and read rows from a literal table that names no variable and opens nothing. A parent `defer`, `t.Setenv` or `t.Chdir`, any `t.Chdir`, `os.Setenv`/`os.Chdir`, global `http` mux or default registration, or other process-global mutation withholds it. Unreadable source or an unclassified resource withholds the Go finding. In every case the safe worker count still has to be measured.

1. The slow step runs tests, and concurrency is set explicitly (serial, or a fixed number), or not at all on a runner whose test tool defaults to serial. Look everywhere it can be set: the test command, the workflow, and the test tool's own config files (for example `local_test_jobs` and a `test_env` thread count such as `RUST_TEST_THREADS` in `.bazelrc`, or pytest, jest and nextest config files).
2. The setting does not match the runner: compare it with the core count of the job's runner label. If the label is custom and its core count is not documented, measure it first with a one-line probe step (`nproc`, or `[Environment]::ProcessorCount` on Windows).
3. Look for what forced it: tests marked serial or skipped under parallel runs, shared fixed resources (one database name, a fixed port, a temp path), real-time waits (`sleep`, fixed-interval polling, see [OPT19](#opt19--test-source-sleep-dominance-includes-playwright-waitfortimeout)). If nothing forced it, say so: the tests did not force the setting, and only the measurement in fix step 3 justifies changing it.

Common settings can leave cores idle, but each is evidence to measure rather than a saving to credit:

| Configuration signal | Default or behavior to verify | Measurement question |
|---|---|---|
| `workers: 1` under CI | A project override serializes the suite even on a multi-core runner | Does a higher isolated worker count improve the median without raising flakes or memory failures? |
| Playwright | CI defaults to 50% of logical cores | Does the repository override it, and is the default best for this runner and browser mix? |
| `pytest -n auto` | xdist resolves `auto` from physical cores | Is that physical-core count the best point for this suite's CPU, memory and shared services? |
| Maven without `-T` | Reactor modules are built without Maven's parallel reactor | Are modules independent enough for a measured `-T` setting? |
| CTest without `-j` | Tests run without CTest's explicit parallel level | Which measured parallel level preserves fixtures, resource locks and failures? |
| `go test -p` / `go test -parallel` | `-p` caps test binaries built and run concurrently; `-parallel` caps only tests in a binary that call `t.Parallel()` and does not parallelize ordinary tests | Which combination uses the runner without exhausting memory or sharing process-global state? |
| Rust doctest | Doctest binaries have concurrency and compilation costs distinct from the main test harness | Does measuring doctest separately expose a different safe cap? |
| gtest | A gtest binary may still be serial even when several binaries run concurrently | Should the harness parallelize binaries, cases, or both? |
| Static analysis tool | An analysis tool may have its own worker flag and memory ceiling | Does its configured worker count match the runner rather than the build tool's setting? |
| pytest `--dist load` / `--dist worksteal` | Distribution policy can dominate balance when test durations vary | Which policy and worker count minimize the measured tail? |
| Jest `maxWorkers` | Jest chooses its own process count unless `maxWorkers` pins it | Does the actual CI worker count fit available memory? |
| Bun `test` without `--parallel` | Files run serially in one process by default | Can more file workers improve wall time while preserving every case and its isolation? |
| Bun `run --filter '*' test` | Workspace dependencies impose order. Independent packages may already overlap | Do the package logs show a cascade, and does explicit workspace parallel mode improve it while preserving dependencies and failures? |
| CPython `regrtest -j` | The regrtest harness has a separate multiprocess setting | Which measured `-j` value preserves isolation and failure reporting? |
| `meson test --num-processes` | Meson controls concurrent test processes independently of compilation | Which value respects suites marked serial and resource limits? |

The table carries no seconds and no modeled saving. Time the settings on the repository's real runner class and workload.

**Bun 1.4.5.** The [parallel test docs](https://bun.com/docs/test/parallel)
describe `--parallel[=N]` for file workers. It implies `--isolate` (a
fresh global per file), and `--no-isolate` opts out, which requires a
state-sharing check. The [test runner docs](https://bun.com/docs/test)
describe `--max-concurrency`, which limits cases running concurrently
inside a file. `--shard=i/n` splits files across machines, while
`--timings=<path>` supplies recorded file durations for scheduling.
Use the version pinned by CI and review the [parallel-test safety checklist](https://github.com/starslingdev/skills/issues/602) before changing worker counts. The matched-run
[measurement work](https://github.com/starslingdev/skills/issues/603) can supply the comparison needed to credit a saving.

The [workspace filter docs](https://bun.com/docs/pm/filter) describe
`bun run --parallel --filter '*' test` separately from test-file workers.
Treat a package's test banner after the previous package exits as an
observation worth investigating. Check dependency and resource independence
before proposing a different schedule. See [OPT83](#opt83--independent-steps-on-the-long-pole-run-one-after-another)
for the same independence question across workflow steps and
[OPT115](#opt115--one-test-file-sets-a-parallel-test-steps-wall-time)
for a dominant file after parallel execution is measured.

**Fix recipe**:

1. Separate what cannot share: give each worker its own resource (a per-worker database name, an ephemeral port, a per-worker temp directory), and move tests that truly cannot run concurrently onto a serial lane that still runs in the same command (run the parallel set, then the serial set).
2. In Go table tests whose cases already own those resources, pass configuration explicitly instead of calling `t.Setenv` only where the code under test takes that value from the config; a case whose code still reads the environment keeps `t.Setenv` and stays serial. On a module whose `go` directive is below 1.22, copy the loop variable before `t.Run`. Then call `t.Parallel()` at the start of each independent subtest. Keep cases that share process-global state serial.
3. Replace real-time waits with deterministic synchronization, so workers are not idle.
4. Measure: on the same runner class and commit, with test-result caching off so the tests really run, time the current setting and two or three others (for example the core count and twice it), several runs each. For Go, include a focused `go test -race` run and confirm the same cases and failures. Keep the fastest; stop at the first setting that regresses.
5. Pin the measured value in configuration, per runner class, with a comment naming the measurement; re-measure when the runner changes.

**Guardrail**: the same tests pass at every setting compared, and the flake rate does not rise. Watch memory: a setting that runs out of memory on some runs is not faster.

**Sizing: uncredited**. No `_SIZING` model. The number comes only from the measurement in step 3.

**Real-world example (OpenAI)**, their numbers, not a forecast for your repo:

- openai/codex [#31352](https://github.com/openai/codex/pull/31352) (2026-07-07): "Controlled forced-test-execution measurements in #31339 found that 8 local jobs reduced Bazel elapsed time on every shard by 19–29%, including the slow shard from 835.5s to 609.3s, while 12 jobs regressed." The PR raised the Windows test shards' local test-jobs cap from 4 to 8, the measured best, not the highest value tried.
- openai/openai-agents-python [#2563](https://github.com/openai/openai-agents-python/pull/2563) (2026-03-01): replaced "real-time waits in several slow tests with deterministic synchronization", moved shard-safe tests onto `pytest-xdist`, and isolated Redis/Dapr-sensitive files onto "a serial lane that still runs automatically". `make tests` "averaged 53.59 seconds before these changes and 14.34 seconds after them", measured "on the same machine" across three warm-cache runs: a local measurement, not a CI run.

**Real-world examples (OpenClaw)**, their numbers and changes, not a forecast for another repository:

- openclaw/crabbox [#1761](https://github.com/openclaw/crabbox/pull/1761) reported two HTTP test groups falling from 88.498 seconds to 42.304 seconds in a focused local race run after independent cases became parallel.
- openclaw/crabbox [#2455](https://github.com/openclaw/crabbox/pull/2455) opted independent subtests into parallel execution in its slow checkpoint and installer tests.

**Risk**: **MEDIUM**. More workers can expose tests that share state, which shows up as new flakes; the serial lane and the guardrail contain that.
