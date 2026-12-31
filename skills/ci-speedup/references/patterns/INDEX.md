# ci-speedup pattern index

One line per pattern: `OPT<n> — title (impact, class) — what it is about`. Find the
pattern here, then read `opt<n>-*.md` in this directory in full. Never open
`../optimization-patterns.md`: it is the generated public copy of these files.
This order is also the compiled file's order; contributors see `README.md`.

## Category 1 — Caching
- OPT1 — Unnecessary Tool Install (MEDIUM, static) — e.g. Playwright browsers where unused
- OPT2 — Uncached Large Downloads (MEDIUM, static) — browser or toolchain downloads uncached
- OPT3 — Read-Only Turbo Cache (never populated) (MEDIUM, static) — TURBO_CACHE remote:ro never written
- OPT4 — Docker Layer Cache Missing (MEDIUM, static) — docker build without cache-from
- OPT5 — pnpm Store Not Cached (or Wrong Setup Order) (MEDIUM, static) — pnpm store uncached or setup order
- OPT6 — Cache Key Entropy Too High or Unstable (MEDIUM, static) — run_id, sha or date in cache key
- OPT7 — pnpm Version Drift Across Workflows (LOW, static) — different pnpm versions per workflow
- OPT8 — Cache Key Granularity Mismatch (MEDIUM, static) — coarse hashFiles key over app caches
- OPT9 — Tool-Specific Cache Flag Not Enabled (HIGH, static) — ESLint, Jest, tsc cache flags off
- OPT79 — A Cache That Costs More Than It Saves (MEDIUM, data-driven) — cache restore slower than the install
- OPT93 — NuGet Restores to a Slower Disk on Windows Runners (MEDIUM, data-driven) — measured cache placement on Windows
- OPT96 — Cache Never Saved on the Default Branch (MEDIUM, static) — PR caches lack a reachable default-branch save
- OPT131 — Pull requests spend time saving a cache the default branch seeds (MEDIUM, data-driven) — time spent uploading a usable default-branch cache from PRs
- OPT133 — Test Code Requests a First-Use Download (MEDIUM, data-driven) — cache binaries and extensions fetched inside tests
- OPT101 — Cache and Build Use Different Directories (MEDIUM, data-driven) — missing cache path on every successful save attempt
- OPT112 — Restored Go Build Cache Trimmed Before Reuse (HIGH, data-driven) — the same exact Go cache archive makes the job measurably slower once it is past cmd/go's five-day trim limit
## Category 2 — Redundancy
- OPT120 — Tests reset the database with per-case truncation or flush (MEDIUM, data-driven) — test fixture cleanup and measured teardown
- OPT11 — Redundant Environment Variables (LOW, static) — same env var at two levels
- OPT12 — Duplicated Setup Across Jobs (MEDIUM, static) — copy-pasted setup steps
- OPT13 — Build Step in Jobs That Don't Need It (MEDIUM, static) — lint/typecheck job runs a build
- OPT14 — Repeated Checkout/Setup Without Artifact Handoff (MEDIUM, static) — every job rebuilds; no artifact handoff
- OPT15 — Cross-Workflow Build Redundancy (HIGH, static) — same build in several PR workflows
- OPT16 — Within-Job Duplicate Commands (LOW, static) — same command twice in one job
- OPT110 — Uploaded Artifact Has No Repository Consumer (MEDIUM, static) — upload name is never downloaded or consumed by release/deploy
- OPT77 — Repeated Fixed Setup Across Independent Small Jobs (MEDIUM, data-driven) — small checks each pay full setup
- OPT105 — Local Hook Work Is Repeated in Pull-Request CI (MEDIUM, data-driven) — measured PR steps repeat a resolved local-hook command
- OPT113 — A Test Fixture Is Much Larger Than Its Contract Needs (MEDIUM, static) — test archives or hashes a full executable when bytes suffice
- OPT128 — Disposable Postgres keeps full durability on a database test gate (MEDIUM, data-driven) — benchmark only disposable databases on measured test gates
## Category 3 — Docker
- OPT17 — Sleep-Based Container Readiness (MEDIUM, static) — fixed sleeps or slow service health probes
- OPT18 — All Containers Started for Single-Service Tests (MEDIUM, static) — compose up starts every service
- OPT19 — Test Source Sleep Dominance (includes Playwright `waitForTimeout`) (HIGH, static) — fixed sleeps / waitForTimeout in tests
- OPT20 — Unpinned Docker Image Tags (LOW, static) — docker images on :latest
- OPT102 — Foreign-Architecture Image Compilation Runs Under Emulation (HIGH, static) — multi-platform Dockerfile compiles without a native or cross target
- OPT114 — Docker Image Layers Repeat npm Advisory Lookups Already Run by CI (MEDIUM, static) — host audit retained; image-layer duplicates disabled
- OPT129 — Docker build context includes .git or node_modules (MEDIUM, static) — missing or incomplete .dockerignore under a broad COPY
## Category 4 — Parallelization
- OPT21 — Unnecessary `needs:` Dependencies (MEDIUM, static) — needs: on a job it does not use
- OPT22 — Sequential Workflows via `workflow_run` (MEDIUM, static) — workflow_run chains instead of jobs
- OPT23 — Single-Threaded Matrix (`max-parallel: 1`) (MEDIUM, static) — matrix max-parallel: 1
- OPT24 — Long Test Job Without Sharding (HIGH, static) — long test job, no shards
- OPT25 — Shard Imbalance (MEDIUM, data-driven) — one shard far slower than the rest
- OPT88 — Test Concurrency Is a Guess, Not a Measurement (MEDIUM, static) — unmeasured test worker count
- OPT115 — One Test File Sets a Parallel Test Step's Wall Time (MEDIUM, data-driven) — imbalanced files under a fixed worker count
- OPT89 — The Slowest Platform Compiles Its Own Tests (HIGH, static) — cross-compile once, test on each platform
- OPT132 — Workspace packages publish one at a time before CI tests (MEDIUM, data-driven) — sequential test-registry publishing on a required dependency path
## Category 5 — Actions and Checkout
- OPT26 — Outdated Action Major Versions (LOW, static) — old actions/* major versions
- OPT27 — Duplicate `setup-node` Calls in Same Job (LOW, static) — setup-node twice in a job
- OPT28 — Full Git History Checkout (MEDIUM, static) — fetch-depth: 0 where not needed
- OPT76 — Submodule / Git LFS Checkout Payload (MEDIUM, static) — unused submodules or LFS objects
- OPT80 — Checkout Stalls on the Tail (MEDIUM, data-driven) — git fetch stalls on slow runs
## Category 6 — Conditional Execution
- OPT29 — Merge Queue Skip at Step Level Only (MEDIUM, static) — merge_group skip at step level
- OPT30 — Matrix Jobs Without Job-Level Conditional (MEDIUM, static) — matrix runners provisioned for nothing
- OPT31 — Conditional Step With Unconditional Setup (MEDIUM, static) — setup runs when its consumer is skipped
- OPT109 — Failure Reporter Runs on Healthy Pull Requests (MEDIUM, static) — always-running report-only job allocates a runner on green runs
## Category 7 — Trigger and Scope
- OPT32 — Missing `paths`/`paths-ignore` on Expensive Workflows (HIGH, static) — no path filters on expensive workflows
- OPT33 — No Draft PR Gating on Expensive Jobs (MEDIUM, static) — expensive jobs run on draft PRs
- OPT34 — No Changed-Package Filtering (MEDIUM, static) — monorepo runs every package
- OPT35 — Missing `fail-fast` on Non-Diagnostic Matrix Dimensions (LOW, static) — fail-fast: false on shard matrices
- OPT36 — Cron Schedule Too Frequent (LOW, static) — cron runs too often
- OPT37 — Workflow Trigger Dependency Gap (Cache Race) (HIGH, static) — cache writer and reader race
- OPT38 — Non-Content Trigger Event Types (PR `edited`, etc.) (MEDIUM, static) — PR edited/labeled events re-run CI
- OPT39 — Multi-Language Matrix Without Path Filter (MEDIUM, static) — scanner matrix without path filters
- OPT40 — Monorepo Job Runs Regardless of Affected App (MEDIUM, static) — app job runs when another app changed
- OPT108 — Comment Filter Runs After the Runner Starts (HIGH, static) — comment body or author is filtered only after runner allocation
- OPT111 — Automated Code Review Runs on Every Pull Request Push (MEDIUM, static) — fix-up pushes repeat a full automated review
- OPT90 — Every Pull Request Pays for Coverage That Could Run After Merge (HIGH, data-driven) — full matrix on PRs, subset would do
- OPT107 — Default-Branch Full CI Runs Too Often to Stay Current (HIGH, data-driven) — dense post-merge validation can batch against the current tip
- OPT117 — Job holds a runner while polling another run (MEDIUM, data-driven) — measured Actions status waiting
- OPT125 — Default branch re-runs what the merge queue already passed (MEDIUM, data-driven) — post-merge run repeats a commit the queue passed
- OPT126 — Active Actions workflows on a personal fork can consume compute (MEDIUM, data-driven) — verify exposure before changing fork CI
## Category 8 — Release Workflow
- OPT41 — `TURBO_FORCE: true` Disabling All Caching (HIGH, static) — TURBO_FORCE in release
- OPT42 — `TURBO_CACHE: remote:rw` in Release (HIGH, static) — TURBO_CACHE remote:rw in release
- OPT124 — Adjacent build invocations differ only by target (MEDIUM, static) — batch compatible per-target release builds
## Category 9 — Queue Times and Concurrency
- OPT43 — Excessive Queue Time (MEDIUM, data-driven) — jobs wait long for a runner
- OPT97 — Queue Caused by a One-at-a-Time Resource (MEDIUM, data-driven) — queue grows with in-flight jobs while execution stays flat
- OPT44 — Concurrency Group Too Restrictive (MEDIUM, static) — concurrency group too narrow
- OPT45 — Missing Concurrency Groups (HIGH, static) — no concurrency group
- OPT46 — Superseded Runs Not Cancelled (Missing Concurrency or `cancel-in-progress: false`) (MEDIUM, data-driven) — superseded runs keep running
- OPT47 — Redundant push + pull_request Double-Trigger (MEDIUM, data-driven) — push and pull_request both fire
- OPT48 — High Job-Level Failure Rate (>15% over 30d) (MEDIUM, data-driven) — job fails over 15% of runs
- OPT98 — The Merge Queue Re-proves What Is Already Proven (MEDIUM, data-driven) — strict-rule churn and repeated full merge-queue validation

## Category 10 — Timing Anomalies
- OPT121 — Test process stays open after its final summary (MEDIUM, data-driven) — time between the test summary and the end of the drilled step
- OPT127 — Tests reach localhost over IPv6 before an IPv4-only service (MEDIUM, data-driven) — IPv6 loopback refusals before an IPv4 connection in a drilled test step
- OPT100 — Infrastructure Faults Fail the Whole Run (MEDIUM, data-driven) — classify first-step infrastructure failures before retrying
- OPT49 — Slow Setup Step (MEDIUM, data-driven) — cut; id retired
- OPT50 — Post Steps Taking Too Long (MEDIUM, data-driven) — cut; id retired
- OPT51 — Install-to-Test Ratio >50% (MEDIUM, data-driven) — cut; id retired
- OPT81 — The Same Job Is Measurably Faster on Another Runner (MEDIUM, data-driven) — job faster on another runner class
## Category 11 — Stack-Specific
- OPT52 — Turbo Tasks Missing `outputs` in turbo.json (MEDIUM, static) — turbo task without outputs
- OPT53 — Unstable Env Vars Invalidating Turbo Cache (MEDIUM, static) — changing env vars in turbo hash
- OPT54 — Full-Repo `pnpm -r` Where Package Filters Are Possible (MEDIUM, static) — pnpm -r where a filter would do
- OPT55 — vitest Running in Watch/Dev Mode in CI (MEDIUM, static) — vitest watch mode in CI
- OPT56 — Playwright Traces/Videos Uploaded Unconditionally (MEDIUM, static) — traces/videos on passing tests
- OPT57 — Missing `timeout-minutes` on Known-Flaky Integration Jobs (MEDIUM, data-driven) — no timeout on flaky integration jobs
- OPT58 — Turbo Tasks Missing `inputs` in turbo.json (MEDIUM, static) — turbo task without inputs
- OPT59 — Runtime-Only Env Vars in Turbo globalEnv (MEDIUM, static) — runtime-only vars in globalEnv
- OPT60 — Turbo CI Configuration Missing (LOW, static) — turbo CI settings missing
- OPT82 — Lint Builds the Whole Type Graph (MEDIUM, data-driven) — type-aware ESLint on a slow lint job
- OPT103 — Lighthouse CI Audits Every URL N Times Per Pass, One After Another (MEDIUM, data-driven) — passes x URLs x runs, audited one after another
- OPT106 — Runtime TypeScript Transpilation on the Long Pole (HIGH, data-driven) — a heavy long-pole step runs TypeScript through a runtime loader
- OPT123 — One lint rule dominates the captured step (MEDIUM, data-driven) — rule time measured against the same step
- OPT130 — Playwright logs in through the UI for each test (MEDIUM, data-driven) — repeated login on a merge-gating test step
## Category 12 — Build Caching (language-agnostic)
- OPT61 — Missing Dependency Caching (HIGH, static) — compiled-language deps uncached
- OPT62 — Build Artifacts Destroyed Before Every Run (HIGH, static) — rm -rf of build dirs every run
- OPT63 — Dependency Install with Cache Disabled (MEDIUM, static) — --no-cache installs on persistent runners
- OPT86 — CI Repeatedly Compiles Dependencies from Source (HIGH, data-driven) — measured vendored builds or confirmed prebuilt-package opportunities
- OPT91 — The Compile Is the Long Pole and Nobody Profiled It (HIGH, data-driven) — slow compile, profile it first; static Xcode flavor flags an unread index store or a generic simulator destination
- OPT94 — The .NET SDK Can Reconcile Unrelated Machine-Wide Workloads (MEDIUM, data-driven) — benchmark a pinned isolated SDK
- OPT104 — Rust Coverage Loads Unoptimized Debug Artifacts (MEDIUM, structural) — measured coverage pole uses Cargo's debug/unoptimized test profile
- OPT116 — The Test Database Is Rebuilt From an Empty Schema on Every Run (HIGH, data-driven) — measured schema setup or repeated worker database builds
- OPT118 — Test files repeatedly create a jsdom environment (MEDIUM, data-driven) — timed Vitest environment work, a static Jest observation, or profiled jsdom computed-style selector matching in the tests phase
- OPT119 — Test suite rebuilds the web app for every test (MEDIUM, data-driven) — a function-scoped pytest fixture builds the app; sized only from a --durations table
## Category 13 — Hidden Failures and Dead Config
- OPT64 — Repeated Workflow Attempts From Same Failing Job (LOW, data-driven) — re-runs of the same failing job
- OPT65 — Billing Rounding Waste from Tiny Matrix Legs (LOW, data-driven) — many sub-minute matrix legs
- OPT66 — SKU Arbitrage Ceiling from Expensive Hosted Runners (LOW, data-driven) — removed; id retired
- OPT68 — Broken Step Masked by `continue-on-error` (MEDIUM, static) — continue-on-error hides a broken step
- OPT69 — Dead Workflow Env Vars / Config (LOW, static) — env vars or config nothing reads
## Category 14 — Structural / Critical-Path Levers
- OPT70 — Scope the Build/Test to Only What Changed (HIGH, structural) — test only what changed
- OPT71 — Expensive Non-Required Check on the Critical Path (HIGH, structural) — non-required check on the critical path
- OPT72 — Redundant-Work Ratio (build/install ≫ payload) (MEDIUM, structural) — build/install dwarfs the tests
- OPT73 — Shared Sub-Step Across Critical-Path Jobs (cluster-floor lever) (HIGH, structural) — same step re-runs across parallel jobs
- OPT74 — Trust-Boundary-Forced Cold Work (producer/consumer split) (MEDIUM, structural) — fork PRs cannot warm the cache
- OPT75 — Long Pole: Optimize or Relocate the Dominant Step (HIGH, structural) — one step dominates the long pole
- OPT78 — Per-File Test Isolation Rebuilding Shared Module State (HIGH, structural) — per-file isolation re-imports the app
- OPT83 — Independent Steps on the Long Pole Run One After Another (MEDIUM, structural) — independent steps run serially
- OPT84 — A Slow Step on the Long Pole Runs a Tool That Has a Native Drop-in (MEDIUM, structural) — Prettier/ESLint/tsc with native drop-ins; npm/pnpm/Yarn install → bun install; oxlint → bun lint
- OPT85 — Repeated Work Runs in Many Processes Instead of Bounded Batches (HIGH, structural) — repeated process or worker-pool startup per item
- OPT87 — Tests Wait on a Slow Dependency They Do Not Verify (HIGH, structural) — tests call a slow real dependency
- OPT122 — Setup I/O runs before an independent install (MEDIUM, structural) — serial setup download and dependency-install step timings
