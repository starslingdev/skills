_LEGACY_FIX_META: dict[str, dict[str, Any]] = {
    "xcode-ci-build-shape": {
        "cause": "The CI Xcode build writes an index store no later step reads, or a generic simulator destination leaves more than one architecture in the build.",
        "look": "Inspect the exact xcodebuild action, destination, runner architecture and whether any later step consumes the index store. Separate simulator test builds from archive/release builds.",
        "constraints": "Keep the same project, scheme, configuration, test selection, signing behavior and archive output. Generic destinations remain appropriate for archive/release builds. An architecture setting must match the runner host; do not hardcode one architecture across mixed Intel and Apple Silicon runners.",
        "docs": ["https://developer.apple.com/documentation/xcode/build-settings-reference"],
        "deliver": "For CI build/test work, set COMPILER_INDEX_STORE_ENABLE=NO and restrict ARCHS to the runner host when using a generic simulator destination. Keep generic archive destinations. Compare matched builds on the same runner and cache state, preserve the test/archive outputs, and roll back either setting if output parity changes.",
    },
    "remove-or-reuse-unused-artifact": {
        "cause": "A job uploads an Actions artifact that no repository workflow downloads and no release or deploy step consumes.",
        "look": "Search every workflow and release/deploy path for the exact artifact name and uploaded path, then check documented human or external API consumers before treating the repository-local absence as proof.",
        "constraints": "The repository scan cannot prove that a person or external system never downloads the artifact. Preserve diagnostics, release assets, retention policy and failure evidence; do not remove an upload until those consumers are checked.",
        "docs": ["https://docs.github.com/en/actions/using-workflows/storing-workflow-data-as-artifacts"],
        "deliver": "After confirming there is no external consumer, remove the unused upload; otherwise reuse it in jobs that rebuild the same output. Preserve every retained consumer and measure the upload step before claiming a numeric runner-minute saving.",
    },
    "review-once-after-quiet-window": {
        "cause": "An automated reviewer runs on every pull-request head update, so nearby fix-up pushes repeat the whole review.",
        "look": "Inspect the workflow's pull-request activity types, the review job, and any explicit re-review command or external quiet-window admission before changing when reviews run.",
        "constraints": "Preserve the repository's review policy and required status. Do not hold a hosted runner merely to debounce. A manual re-review route must retain its current authorization and exact-head checks.",
        "docs": ["https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request"],
        "deliver": "Review once when a pull request opens or becomes ready, debounce later head updates before runner allocation, or require an authorized explicit re-review command. Exercise open, ready, synchronize and explicit re-review paths, then measure the avoided review-job compute before claiming a numeric saving.",
    },
    "deploy-path-test-exclusion": {
        "cause": "A default-branch deploy or release workflow's positive path glob also selects files under a test directory, so a test-only merge can trigger production work.",
        "look": "Inspect the push trigger's ordered paths list, the matched test directory, and every runtime, configuration, workflow and deployment-helper path the deploy must retain.",
        "constraints": "Keep the deploy/release trigger on the default branch and retain every production input. GitHub evaluates paths patterns in order; the test exclusion must follow the broader positive glob. Do not add paths-ignore beside paths because one event cannot use both.",
        "docs": ["https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#example-including-and-excluding-paths"],
        "deliver": "Add the narrow negated test-directory pattern immediately after the broader positive glob, preserve the other deploy inputs, and test test-only, runtime-only and mixed changes. Measure skipped deploy frequency and compute before stating a numeric saving.",
    },
    "conditional-step-with-unconditional-setup": {
        "cause": "Setup runs on a path where its only consumer is skipped, or checkout/toolchain setup runs before a needs-result check can reject an unsuccessful dependency.",
        "look": "Inspect the setup and its consumer or result gate together. Confirm which inputs the gate reads, whether it can fail the job, and whether any repository file or toolchain command makes its current position load-bearing.",
        "constraints": "Preserve the exact condition and failure predicate. Move a needs-result gate first only when it reads result values alone and uses shell builtins; otherwise keep checkout/toolchain setup available. Keep setup and a conditional consumer under the same condition.",
        "docs": ["https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#needs-context"],
        "deliver": "Either copy the consumer condition to its setup, or move the needs-only failing result check ahead of checkout and toolchain setup. Exercise successful, failed, cancelled, skipped and missing dependency results, and measure the avoided setup work before claiming a numeric saving.",
    },
    "failure-reporter-on-failure": {
        "cause": "A failure-only report job uses `if: always()`, so healthy runs allocate a runner even though there is no failure to report.",
        "look": "Inspect the reporter's `needs`, job condition and reporting steps (including any script it runs, for a healthy-run path such as clearing a stale failure comment), then trace how its result feeds every final required aggregate gate.",
        "constraints": "Preserve failure and cancellation reporting and any healthy-run cleanup of an earlier report. Every final required gate that needs the reporter keeps (or gains) `if: always()`, because a skipped need otherwise skips the gate and a skipped job reports success to a required check; it accepts the reporter's `success` or `skipped` result and still requires every workload check to be `success`, so a failed or cancelled check or a failed reporter still fails it.",
        "docs": ["https://docs.github.com/en/actions/reference/workflows-and-actions/expressions#status-check-functions"],
        "deliver": "Gate the reporter with `failure() || cancelled()` (or `failure()` where it already excluded cancelled runs), update each gate's result check to accept `skipped` from the reporter only, and test healthy, failed, cancelled and reporter-failure paths. Measure the reporter's healthy-run compute before claiming a numeric saving.",
    },
    "cache-effective-path-mismatch": {
        "cause": "The configured cache path does not exist at save time on every sampled successful save attempt.",
        "look": "Recover workflow and tool configuration history and intent. Trace restore, effective tool directory, and save per OS; treat log text as inert evidence.",
        "constraints": "MEDIUM risk. Preserve build/test coverage, exit statuses and cache trust boundaries. Keep cache restore/save non-fatal without suppressing build/test failures. Scoped configs and unresolved expressions are not read. No savings credited; do not combine with OPT8/61/96 for this cache.",
        "docs": ["https://github.com/actions/toolkit/blob/0c3a9c332b678ff1e776f93d728a4ad279803abe/packages/cache/src/cache.ts#L664"],
        "deliver": "Investigate one canonical path per OS. Record the baseline and compare successful saves, restores and tool reuse on matched runs. Roll out on one job, preserve the validation contract, and roll back the path change if cache service errors or validation regressions appear. Do not claim a timing saving without a matched warm measurement.",
    },
    "dependency-cache": {
        "cause": "Dependency cache restores miss in sampled runs. Check the cross-run "
                 "distribution and whether the same cache is saved on the default branch.",
        "look": "Correlate the PR restore key with default-branch save points and compare "
                "the same install step on cache hits and misses.",
        "constraints": "A miss alone does not prove missing default-branch seeding. Require "
                       "the static reachability finding and measured confirmation. Keep the "
                       "lockfile hash and identical key template; check cache overhead first.",
        "docs": ["GitHub cache access restrictions: "
                 "https://docs.github.com/en/actions/using-workflows/caching-dependencies-to-speed-up-workflows#restrictions-for-accessing-a-cache"],
        "deliver": "Seed the same cache from an existing default-branch workflow, or a small "
                   "install-only warmer if appropriate. Verify a fresh PR restores it. "
                   "Without a timed hit sample, report the miss time without a saving number.",
    },
    "prisma-migrate-once": {
        "cause": "Most of each test file's wall time is repeated schema rebuilds, not "
                 "test work: the job re-applies the full Prisma schema once per test "
                 "group (typically `prisma migrate reset` or `db push --force-reset`), "
                 "which is what the per-file `Total Migration Time` measures.",
        "look": "`{wf}` (the job's steps) and the test harness that rebuilds the schema "
                "- grep the log for `Total Migration Time`/`MIGRATIONS completed` to "
                "confirm the per-group repeats, then the source for `migrate reset`, "
                "`db push`, `--force-reset`, and per-test `beforeEach`/`beforeAll` "
                "DB-reset hooks. Recover the intent from git history before changing it.",
        "constraints": "Per-test isolation must hold: tests must not see each other's "
                       "DB state. If you migrate once and reset *data* between tests "
                       "instead of rebuilding the schema, prove no cross-test leakage "
                       "(transaction rollback / truncate per test).",
        "docs": ["Prisma CLI reference (db push --force-reset): "
                 "https://www.prisma.io/docs/orm/reference/prisma-cli-reference",
                 "Prisma integration testing (resetting state between tests): "
                 "https://www.prisma.io/docs/orm/prisma-client/testing/integration-testing"],
        "deliver": "Remove the redundant per-group schema rebuilds while keeping "
                   "per-test isolation. Confirm migrations run once (or once per "
                   "suite), tests still pass in isolation, and re-measure the dominant "
                   "step to confirm the drop.",
    },
    "vitest-v8-coverage": {
        "cause": "The gating `test` job ran vitest with istanbul coverage across "
                 "every package. In the measured run, compile+instrument/load took "
                 "the dominant share of the summed worker time; the assertions did not.",
        "look": "the vitest config / coverage setup and the package test scripts - "
                "grep for `coverage`, `provider: 'istanbul'`, `--coverage`. Check what "
                "actually consumes the coverage output (a PR gate? a report upload?).",
        "constraints": "If coverage must gate PRs, switching provider or scoping it "
                       "has to keep whatever consumes the output working. Time both "
                       "providers on the same commit before choosing one. Coverage "
                       "figures change between providers, so re-baseline thresholds "
                       "and verify the consumer. No provider-switch saving is credited "
                       "without matched measurements.",
        "docs": ["Vitest coverage docs (v8 vs istanbul providers): "
                 "https://vitest.dev/guide/coverage"],
        "deliver": "Decide whether coverage needs to gate PRs at all. If comparing "
                   "providers, time both on the same commit, account for changed coverage "
                   "figures and re-baseline thresholds, verify the coverage consumer still "
                   "works, and re-measure the step.",
    },
    "vitest-isolate-pool": {
        "cause": "The gating vitest run spends more time in `import` (rebuilding the "
                 "module graph for every test file, which per-file isolation - "
                 "vitest's default - makes it re-pay) than in the tests themselves. "
                 "The repo's vitest config does not opt out of that isolation. The "
                 "evidence below carries both halves: the measured split, verbatim "
                 "from the log, and - labelled as such, because an absence has no "
                 "line to quote - the config file that second fact was read from.",
        "look": "the vitest config the evidence names - the top-level `isolate` and "
                "`pool` options and its `projects` list (a 3.x config may still spell "
                "these `poolOptions` / `vitest.workspace.*`, which vitest 4 removed) - "
                "and what the expensive imports actually are (an ORM entity graph, a "
                "GraphQL schema, decorator registration). Then find which test files "
                "touch module-level mutable state, fake timers, or a shared client.",
        "constraints": "RISK: HIGH - correctness exposure, not a cache tweak. Sharing "
                       "a module registry between test files can make a test pass "
                       "only because an earlier file left state behind (or fail only "
                       "because of it): an order-dependent green, which is worse than "
                       "a red because CI stays green while the suite stops meaning "
                       "anything.\n"
                       "- INTENT: before changing the config, read its history "
                       "(`git log -p` on the vitest config) for why isolation is set "
                       "the way it is; if that history contradicts this change, stop "
                       "and ask the owner.\n"
                       "- GUARDRAIL (MANDATORY): opt IN per file, never a global flip. "
                       "Add a SEPARATE vitest project (in `projects`) with "
                       "`isolate: false` that only named, reviewed files join (vitest "
                       "selects a project's files by `include` globs, so use an "
                       "explicit per-file list or a dedicated filename suffix), keep "
                       "the existing isolated project as the default, and write "
                       "explicit teardown for every piece of shared state those files "
                       "touch. Files using fake timers, or shared state you cannot "
                       "untangle safely, STAY in the isolated project. Sharing a "
                       "registry must not silently skip setup a test depends on.\n"
                       "- ROLLOUT: start in SHADOW mode - the candidate files run in "
                       "BOTH projects, the shared one non-required - and compare "
                       "results over real PR traffic; only then exclude a file from "
                       "the isolated project's `include` (or it runs twice). Move "
                       "files in small batches; run the shared project in a randomized "
                       "file order (`sequence.shuffle`) to smoke out order "
                       "dependence; revert a file to the isolated project at the "
                       "first unexplained failure.\n"
                       "- SIZING: any addressable ceiling this report gives for "
                       "the pole is that POLE's measured wall, not this lever's "
                       "saving, and the import "
                       "share is an upper bound on what repeated imports could "
                       "touch - part of that import cost is paid once per worker "
                       "whatever you do. ci-speedup credits NO saving for this "
                       "lever; the only honest number comes from the benchmark "
                       "below.",
        "docs": ["Vitest performance guide (isolation and pools): "
                 "https://vitest.dev/guide/improving-performance",
                 "Vitest config reference (`isolate`, `pool`, `projects`): "
                 "https://vitest.dev/config/"],
        "deliver": "A benchmark first: the skill measured the import share, NOT the "
                   "saving. Then ship the opt-in project in SHADOW mode (candidate "
                   "files still also run in the isolated project; the shared project "
                   "is non-required) with its teardown, the benchmark of the shared "
                   "run's wall time and results against the isolated one, and the "
                   "list of which files are candidates and which deliberately are "
                   "not. Moving files out of the isolated project is a follow-up "
                   "once the shadow comparison has held over real PR traffic.",
    },
    "pytest-startup-collection": {
        "cause": "OPT78: the timestamped pytest session spends more time reaching "
                 "the end of collection than running its tests. The measured startup "
                 "segment is an uncredited ceiling on any saving.",
        "look": "Profile cumulative import time first, then defer initialization to actual "
                "use and disable unneeded plugins and exporters. Consider a warm parent "
                "and gc.freeze() only with the fork safety checks below. Narrow collection "
                "through testpaths, norecursedirs or importlib mode without reducing "
                "exercised coverage.",
        "constraints": "Keep the same collected and executed test counts and preserve "
                       "setup each test needs. xdist workers collect independently. "
                       "Fork-after-init is high risk: open connections, threads, handles "
                       "and random state may be unsafe. Recreate DB and HTTP clients "
                       "in each worker, avoid forking after threads start, and compare "
                       "random-order runs over representative PR traffic.",
        "docs": ["pytest-xdist collection: https://pytest-xdist.readthedocs.io/en/latest/how-it-works.html",
                 "Import profiling: https://docs.python.org/3/using/cmdline.html#cmdoption-X",
                 "Plugin opt-outs: https://docs.pytest.org/en/stable/how-to/plugins.html#deactivating-unregistering-a-plugin-by-name"],
        "deliver": "Record the profile, compare startup on the same runner before and after, "
                   "and confirm the collected and executed test counts are unchanged.",
    },
    "pytest-startup-bound": {
        "cause": "OPT78 withheld: the measured pytest step lacks a readable session "
                 "start, collection boundary or timestamped finish.",
        "look": "Run the same tests with pytest's ordinary session, collection and end "
                "summaries visible before deciding where startup spends time.",
        "constraints": "Keep all setup and tests. The captured step alone does not establish "
                       "the startup and test split.",
        "docs": ["pytest-xdist collection: https://pytest-xdist.readthedocs.io/en/latest/how-it-works.html"],
        "deliver": "Record the three boundaries and the elapsed phases using the same test selection.",
    },
    "vitest-import-bound": {
        "cause": "The gating vitest run spends more time in `import` (loading the "
                 "module graph) than in the tests themselves. The per-file-isolation "
                 "lever (OPT78) was NOT raised for this pole, and the config fact "
                 "below says why (the repo already opts out, its config could not be "
                 "fully read, or the read itself failed). The measured split is "
                 "verbatim from the log; the withheld reason is read from the repo's "
                 "config, and is shown separately from the log for that reason.",
        "look": "what the expensive imports actually are - run the suite with "
                "vitest's import-duration reporting where available, and read the "
                "setup files and the heaviest shared modules (an ORM entity graph, a "
                "GraphQL schema build, decorator registration, barrel files that pull "
                "in the whole app).",
        "constraints": "Do NOT turn per-file isolation off (`isolate: false`, "
                       "`--no-isolate`) as the fix from this finding: the isolation "
                       "lever was withheld for the reason in the evidence, and it "
                       "carries HIGH correctness risk (an order-dependent green). If "
                       "the repo already runs an opt-in shared-registry project, "
                       "moving more files into it follows that project's own "
                       "guardrail (per-file opt-in, teardown, fake-timer files stay "
                       "isolated, shadow comparison first). Prefer cutting the "
                       "import cost itself - lazier imports, a cheaper schema or "
                       "entity build, narrower imports instead of barrels - which "
                       "carries no correctness risk. The import share is an upper "
                       "bound on what import work could touch, not a saving.",
        "docs": ["Vitest performance guide: "
                 "https://vitest.dev/guide/improving-performance"],
        "deliver": "Name the heaviest imports with their measured cost, cut them, and "
                   "re-measure the suite's import and total wall time against the "
                   "drilled run.",
    },
    "vitest-jsdom-css-parse": {
        "cause": "The gating vitest run is dominated by `tests`, and its own log "
                 "block carries 100 or more jsdom `Could not parse CSS stylesheet` "
                 "errors: the DOM environment is parsing stylesheets its CSSOM "
                 "cannot read, in the documents the tests build. jsdom does not time "
                 "CSS parsing apart from the tests, so the run's wall is an upper "
                 "bound on what this work could touch, not a saving.",
        "look": "which test files print the errors and which stylesheets they load "
                "- the HTML fixtures, rendered components or injected `<style>` "
                "blocks behind them, and the vitest `environment` / "
                "`environmentOptions` config that decides what jsdom loads.",
        "constraints": "Silencing the errors (a `virtualConsole` that drops them, "
                       "filtered stderr) only hides the log noise: jsdom still "
                       "parses every stylesheet. Tests that assert on computed "
                       "styles or the CSSOM must keep real CSS parsing. Measure "
                       "the tests phase before and after; the wall is an upper "
                       "bound, not a predicted saving.",
        "docs": ["Vitest test environment: https://vitest.dev/guide/environment",
                 "jsdom: https://www.npmjs.com/package/jsdom"],
        "deliver": "Name the stylesheets behind the errors and the test files that "
                   "load them, cut the CSS parsing those tests do not need, and "
                   "re-measure the run's tests phase and wall against the drilled "
                   "run.",
    },
    "turbo-remote-cache": {
        "cause": "`turbo build` rebuilds every package from scratch each run - the "
                 "summary shows remote caching disabled / 0 cached, so unchanged "
                 "packages are not restored.",
        "look": "the turbo config (`turbo.json`) and the CI workflow - how `turbo` is "
                "invoked and whether CI has credentials for a shared cache (managed "
                "Remote Cache or self-hosted).",
        "constraints": "Confirm cache hits on a follow-up run and check no credentials "
                       "leak into logs. A misconfigured cache key can serve stale "
                       "artifacts - verify task outputs are correct.",
        "docs": ["Turborepo Remote Caching: "
                 "https://turborepo.dev/docs/core-concepts/remote-caching"],
        "deliver": "Give CI access to a shared remote cache so unchanged packages "
                   "restore instead of rebuilding; confirm cache hits on a second run "
                   "and re-measure.",
    },
    "turbo-partial-cache": {
        "cause": "`turbo build` caching is ON and some packages restore from cache, but "
                 "the build still rebuilds most of them every run. A high miss rate on "
                 "a CI build usually means the cache KEY is unstable - a lockfile hash, "
                 "a timestamp, or a per-run env var in the key (or in a task's "
                 "`inputs`) - invalidating packages whose source did not change, rather "
                 "than the code genuinely changing.",
        "look": "`turbo.json` - each task's `inputs`, `outputs`, and "
                "`globalDependencies` - and the CI cache step that feeds turbo's key. "
                "Grep the log for `cache miss, executing` and compare the missing "
                "packages + their hashes across two runs of the SAME PR: packages that "
                "miss every run despite unchanged source are the churn.",
        "constraints": "Some misses are legitimate - the packages a PR actually "
                       "changed MUST rebuild. Before treating misses as waste, confirm "
                       "the missing packages are unchanged across the sampled runs "
                       "(the cross-run check shows whether the miss rate is stably "
                       "high). Do not suppress rebuilds of genuinely-changed code.",
        "docs": ["Turborepo caching (what goes into the hash): "
                 "https://turborepo.dev/docs/core-concepts/caching",
                 "Turborepo Remote Caching: "
                 "https://turborepo.dev/docs/core-concepts/remote-caching"],
        "deliver": "Stabilize the cache key (pin/normalize what feeds it; scope task "
                   "`inputs` to real sources) so unchanged packages hit the cache; "
                   "confirm the miss rate drops on a second run of the same PR and "
                   "re-measure the step.",
    },
    "buildx-no-cache": {
        "cause": "The `docker buildx build` step recompiles the image from scratch every "
                 "run because nothing is RESTORED: the command imports no cache - no "
                 "`--cache-from` and no `cache-from:` action input - so even if it EXPORTS "
                 "one (`--cache-to`, written but never read back), the BuildKit layer "
                 "cache and any in-Dockerfile `RUN --mount=type=cache` mount (e.g. a "
                 "ccache/apt/pip cache) start cold each run. The log shows every cacheable "
                 "layer (RUN/FROM/COPY/ADD) running cold (no `CACHED` lines), and the "
                 "slowest layer dominates that wall.",
        "look": "`{wf}` - the `docker/build-push-action` (or raw `docker buildx build`) "
                "step and whether it sets a `cache-from` IMPORT (an export-only "
                "`cache-to` config still rebuilds cold). Grep the build log for "
                "`#`-prefixed `DONE`/`CACHED` lines to see which layers are cold, and "
                "read the Dockerfile's layer ordering + any `--mount=type=cache` mounts. "
                "Note `cache-binary: true` is the `docker/setup-buildx-action` default - "
                "it caches the buildx BINARY, NOT the build layers, so it is not a cache "
                "import.",
        "constraints": "Some cold work is legitimate - a layer whose inputs genuinely "
                       "changed MUST rebuild, and an update/bump workflow may rebuild "
                       "from scratch ON PURPOSE (to validate a clean build with no cache "
                       "contamination). Confirm that intent from git history before "
                       "adding a cache; if it's deliberate, flag it rather than silently "
                       "caching. A stale layer can also mask a real build break - key "
                       "the cache on the Dockerfile + the pinned tool/base versions and "
                       "verify outputs are correct.",
        "docs": ["Docker build cache backends (gha / registry / local): "
                 "https://docs.docker.com/build/cache/backends/",
                 "docker/build-push-action cache inputs: "
                 "https://github.com/docker/build-push-action#cache"],
        "deliver": "Persist the BuildKit layer cache (and the `--mount=type=cache` "
                   "mounts) across runs by wiring BOTH a `--cache-from type=gha` import "
                   "and a `--cache-to type=gha,mode=min` export by default, so unchanged "
                   "final-stage layers restore instead of rebuilding cold. Use `mode=max` "
                   "only when intermediate stages are reused and the measured export time "
                   "and size fit the job's budget; measure the export step on repeated "
                   "runs. If an export is already present, add only the missing import. "
                   "Confirm the target layers log as `CACHED` (or the mount warm-starts) "
                   "on a second run. Don't serve stale artifacts: scope inputs to the "
                   "Dockerfile + pinned versions.",
    },
    "install-lifecycle-build": {
        "cause": "The dependency-install step runs a BUILD, because the root "
                 "`package.json` declares a `prepare` (or `postinstall`) lifecycle "
                 "script that invokes a build tool (e.g. `\"prepare\": \"turbo build\"`). "
                 "`pnpm install --frozen-lockfile` executes that script as part of "
                 "installing dependencies, so a full build runs during install, BEFORE "
                 "the explicit package checks. The install step is slow even when the "
                 "build cache mostly HITS - this is \"work runs during install\", not a "
                 "cache-key problem, so stabilizing a cache key would not fix it.",
        "look": "the root `package.json` `scripts.prepare` / `scripts.postinstall`, the "
                "install step in `{wf}`, and the turbo (or other build) summary that "
                "appears INSIDE the install step's log section. Check whether any "
                "DEPENDENCY's own `postinstall` (not the root's) is load-bearing - "
                "esbuild/sharp/puppeteer and similar rely on it to fetch/compile a "
                "native binary.",
        "constraints": "`--ignore-scripts` disables EVERY package's lifecycle scripts, "
                       "not just the root's - so packages that rely on `postinstall` to "
                       "function will break. If you use it, the root build must become an "
                       "explicit, cached CI step, and each dependency's postinstall must "
                       "be verified unnecessary or re-run selectively. NEVER benchmark "
                       "this change from a fork or a cold-cache clone - a fork PR gets no "
                       "repo secrets, so the production remote cache (e.g. `TURBO_TOKEN`) "
                       "is unreachable and it shows a worst-case cold build, "
                       "not the warm-cache reality; measure on an upstream PR with the "
                       "cache warm.",
        "docs": ["pnpm `--ignore-scripts` / lifecycle scripts: "
                 "https://pnpm.io/cli/install#--ignore-scripts",
                 "npm scripts (prepare / postinstall): "
                 "https://docs.npmjs.com/cli/using-npm/scripts",
                 "Turborepo caching: "
                 "https://turborepo.dev/docs/core-concepts/caching"],
        "deliver": "Move the build out of dependency install (install with "
                   "`--ignore-scripts`, then run the build as an explicit, cached step) "
                   "once you've confirmed no dependency's postinstall is load-bearing; "
                   "re-measure the install step's median AND P90 across upstream PRs "
                   "(not a fork) to confirm the build cost left install.",
    },
    "playwright-parallel": {
        "cause": "The job's log runs two or more SEPARATE `playwright test` invocation "
                 "lines, each naming a `.spec` file, instead of a single "
                 "`playwright test` run that could parallelize across every spec. Whether "
                 "those invocations overlap (e.g. separate `nx e2e` targets a task runner "
                 "may execute concurrently) or run one after another - and whether they "
                 "share a worker pool - isn't determinable from the invocation lines "
                 "alone; confirm how they're scheduled before assuming they run serially.",
        "look": "the workflow steps that invoke `playwright test` and the Playwright "
                "config (`playwright.config.*`) - projects, `workers`, "
                "`fullyParallel`, and how specs are split across steps.",
        "constraints": "If the invocations do run serially, restructure so specs run "
                       "concurrently without dropping any project coverage or overrunning "
                       "the runner. Note CI's default worker count (often = CPU cores). If "
                       "you shard across separate CI jobs (rather than one parallel "
                       "invocation) and this step is a required status check, add the new "
                       "shard jobs to branch protection as required checks (or the ruleset "
                       "equivalent), or the split-out specs silently stop gating merges "
                       "(everything stays green) until that admin-only re-gating step is done.",
        "docs": ["Playwright parallelism: https://playwright.dev/docs/test-parallel"],
        "deliver": "Once you've confirmed the invocations run serially, run the specs in "
                   "one parallel invocation (or shard across jobs) without losing project "
                   "coverage; re-measure the e2e step.",
    },
    "pytest-no-xdist": {
        "cause": "The step runs the whole pytest suite in ONE process — the plugin "
                 "banner shows `pytest-xdist` is installed, but the invocation passes no "
                 "`-n`/`--numprocesses`, so every collected test runs one-by-one on a "
                 "single worker. The dependency for parallelism is already present and "
                 "simply isn't switched on (no `[gw0]` worker tags in the log).",
        "look": "`{wf}` — the step's `pytest` command (does it pass `-n logical`/`-n <N>`?), "
                "the plugin banner line (`xdist-<ver>` confirms the dep is installed), and "
                "`pytest.ini`/`pyproject.toml`/`setup.cfg` `addopts` (a project-wide `-n` "
                "may be set but overridden here). Check whether the tests are STATEFUL "
                "(bind fixed ports, share one DB / server / temp dir, depend on ordering) "
                "— the usual reason xdist is installed but left off.",
        "constraints": "These may be integration tests kept serial ON PURPOSE: parallel "
                       "workers can collide on fixed ports or a shared sqlite/Postgres DB, "
                       "or interleave stdout under `-s`. Recover the intent from git "
                       "history before flipping it on. Before adding `-n logical`, prove "
                       "per-worker isolation (a unique port/DB/tmp per `gw` worker); if "
                       "coverage is collected (`--cov`), merge it across workers "
                       "(`coverage combine`) or the report goes partial. If in-process "
                       "isolation isn't feasible, shard by directory across matrix jobs "
                       "instead — but if you take that split-across-jobs path and this step "
                       "is a required status check, the new matrix jobs must be added to "
                       "branch protection as required checks (or the ruleset equivalent), or "
                       "the split-out tests silently stop gating merges (everything stays "
                       "green) until that admin-only re-gating step is done. Keep "
                       "deadline-bound or process-global tests in a serial pre-step, and "
                       "record the worker count that actually started rather than only "
                       "the requested setting.",
        "docs": ["pytest-xdist — distributing tests: "
                 "https://pytest-xdist.readthedocs.io/en/stable/distribution.html",
                 "pytest-xdist — known limitations (shared state): "
                 "https://pytest-xdist.readthedocs.io/en/stable/known-limitations.html"],
        "deliver": "Run the suite across workers — add `-n logical` (xdist is already a dep) "
                   "once per-worker isolation is proven, or shard the suite across matrix "
                   "jobs by directory. Keep the full test count and (if present) a "
                   "complete merged coverage report; re-measure the step.",
    },
    "per-invocation-startup": {
        "cause": "At least ten timestamped iterations each launch a fresh process. "
                 "A declared tool boundary, first-work line and completion line show "
                 "strictly serial execution, and measured startup is at least half of "
                 "the median iteration.",
        "look": "`{wf}` and the command that emits the named process boundaries — "
                "identify which setup is repeated in every process or worker pool and "
                "whether bounded batches or retained workers can perform the same "
                "complete set of work.",
        "constraints": "Preserve every case and failure. Prove isolation adversarially: "
                       "put a deliberately broken iteration at several positions and "
                       "confirm each position still fails the job, then add a state-leak "
                       "canary that fails if one iteration contaminates the next. The "
                       "modeled saving removes only repeated startup after the first. "
                       "Running iterations concurrently is an alternative use of those "
                       "same seconds, so never add both savings. Convert one suite at a "
                       "time, compare the old and new paths over real pull-request "
                       "traffic, and permanently retain real subprocess coverage for "
                       "argument parsing, exit codes, stream wiring, signals and "
                       "process-boundary isolation. Put a measured memory ceiling on "
                       "each batch or retained pool. Do not retain a pool when the suite "
                       "declares crash isolation, fork-per-test, or another per-case "
                       "process-isolation contract. Runner-minute effect: saving — the "
                       "same runner does less repeated startup work; the measured "
                       "ceiling below never credits process starts that remain.",
        "docs": ["OPT85 in the ci-speedup catalog — reuse a process or measure safe "
                 "iteration concurrency"],
        "deliver": "Safest first, keep a bounded worker pool alive across cases or batch "
                   "several items per tool process with a measured memory cap; otherwise "
                   "run proven-independent iterations concurrently with a measured worker "
                   "cap. Keep the full case count, the broken-position checks and "
                   "the state-leak canary. Roll out one suite at a time, compare old and "
                   "new paths on real pull requests, keep boundary-dependent subprocess "
                   "tests permanently, then re-measure startup and total iteration wall.",
    },
    "runtime-ts-transpilation": {
        "cause": "The long-pole job runs TypeScript through a runtime loader, and an "
                 "explicit profiler summary attributes a material share of the job to "
                 "that loader's self time.",
        "look": "`{wf}` and the profiled loader command — identify the exact TypeScript "
                "entry surfaces it transforms and every fallback path that can invoke "
                "the loader again.",
        "constraints": "Preserve the generated bytes, test/tool behavior, module format, "
                       "source-map behavior and failure propagation. Do not replace the "
                       "loader with stale output or skip entry surfaces. The profiled "
                       "self time is a ceiling until the precompiled or preloaded path is "
                       "benchmarked on the same runner.",
        "docs": ["Runtime TypeScript loader example and measured fix: "
                 "https://github.com/openclaw/openclaw/pull/109757"],
        "deliver": "Precompile the exact tool/test surfaces once, or preload a cached "
                   "transform through the existing module graph. Add a guard that fails "
                   "if any exercised path falls back to the runtime loader, compare "
                   "outputs byte-for-byte where applicable, and re-profile the same step.",
    },
    "test-isolated-serial": {
        "cause": "Four or more tests in the same file run strictly one after another "
                 "for near-identical durations, and the log or scanned test source shows "
                 "that each owns a unique schema, database or prefix. That positive "
                 "isolation evidence makes "
                 "the repeated fixed wait a candidate for safe in-job concurrency.",
        "look": "`{wf}` and the named test file — confirm every test owns the named "
                "log or source isolation evidence, then look for any remaining shared state: fixed ports, "
                "process globals, filesystem paths, queues, clocks or ordering assumptions.",
        "constraints": "The positive marker proves only the named schema/database/prefix "
                       "is unique. Adversarially test the other shared state, preserve the "
                       "same test count and failure propagation, and keep any genuinely "
                       "exclusive tests in a serial lane.",
        "docs": ["OPT88 in the ci-speedup catalog — measure in-job test concurrency "
                 "before choosing a worker count"],
        "deliver": "Run the isolated tests concurrently inside this one job (for Vitest, "
                   "prefer a reviewed `describe.concurrent` group and start from its default "
                   "`maxConcurrency` of 5) with a measured worker cap, check that shared state "
                   "is not reused, preserve the "
                   "full test set and failures, and re-measure wall clock and runner minutes.",
    },
    "bun-workspace-queue": {
        "cause": "The captured Bun workspace test banners arrive one after another "
                 "as the preceding package test script exits.",
        "look": "Check the workspace dependency graph, the Bun version in CI, and "
                "which package scripts must wait for generated inputs.",
        "constraints": "Before keeping a parallel flag, confirm that the package "
                       "tests do not share state, files, ports or external keys. Keep "
                       "real dependencies, test selection, failure propagation "
                       "and shared-service isolation. Measure the same suite on "
                       "the same runner before crediting a saving.",
        "docs": ["Bun 1.4.5 workspace filtering and dependency order"],
        "deliver": "Identify which packages could safely overlap and compare the "
                   "existing run with explicit workspace parallel mode.",
    },
    "test-loop-serial": {
        "cause": "The step invokes the same shell test runner for at least ten distinct "
                 "test files one after another. Timestamped completions show that each "
                 "invocation ends before the next begins, and their measured intervals "
                 "account for nearly all of the step's elapsed span.",
        "look": "`{wf}` — find the loop that passes one test file at a time to the "
                "runner, then inspect the runner and tests for shared databases, ports, "
                "temporary paths, ordering assumptions, and other reasons they may have "
                "been kept serial.",
        "constraints": "Preserve the full test set and its failure propagation. Isolate "
                       "per-worker resources before adding concurrency, keep tests that "
                       "truly require exclusivity in an explicit serial lane, and cap "
                       "parallelism to the runner's measured CPU and memory limits.",
        "docs": ["OPT88 in the ci-speedup catalog — measure test concurrency before "
                 "choosing a worker count"],
        "deliver": "Run independent files concurrently with a measured worker cap, keep "
                   "any exclusive files in a serial lane, verify the same test count and "
                   "results, and re-measure the step.",
    },
    "vendored-lib-build": {
        "cause": "Timestamped build markers show vendored libraries under `contrib/`, "
                 "`third_party/`, `vendor/`, or `external/` compiling sequentially for "
                 "at least half of the measured step wall.",
        "look": "`{wf}` and the vendored build recipes — identify the source, patches, "
                "toolchain inputs, stamp files, and every artifact each library produces. "
                "Check whether the build system declares those artifacts as prerequisites.",
        "constraints": "Use one cache entry per library, keyed by its recipe, source, "
                       "patches, pinned toolchain, runner OS and architecture, target ABI, "
                       "build mode, and output-affecting flags. Restore with a matching "
                       "stable prefix that cannot cross incompatible legs, and save new "
                       "entries only from the default branch. Check the summed "
                       "entry size against the repository's cache budget with the shipped "
                       "cache guard helpers. A warm build must still confirm every expected "
                       "artifact exists; incomplete make prerequisites can otherwise turn a "
                       "cache hit into a silently partial build.",
        "docs": ["GitHub Actions dependency caching reference: "
                 "https://docs.github.com/en/actions/using-workflows/caching-dependencies-to-speed-up-workflows"],
        "deliver": "Cache each completed vendored library separately with stable-prefix "
                   "restore and default-branch-only save. Exercise several warm builds, "
                   "including changed recipes and patches, and confirm every expected "
                   "artifact exists before comparing the measured step wall.",
    },
    "emulated-image-compile": {
        "cause": "Buildx spends at least half of the measured compile time building a "
                 "foreign architecture under emulation instead of compiling it natively "
                 "or cross-compiling from the build platform.",
        "look": "`{wf}` and its repository-local Dockerfile — trace the compile stage, "
                "the target architecture arguments, and the artifact copied into each "
                "final image. Confirm the timed buildx operations belong to that stage.",
        "constraints": "Preserve every published platform, artifact contents, release "
                       "flags, tests, provenance, and manifest assembly. A BUILDPLATFORM "
                       "change must pass the target architecture explicitly and confirm "
                       "the produced binary format. Size the opportunity only from the "
                       "measured foreign-architecture compile seconds.",
        "docs": ["Docker multi-platform build strategies: "
                 "https://docs.docker.com/build/building/multi-platform/"],
        "deliver": "Build platform-independent output once on `FROM "
                   "--platform=$BUILDPLATFORM` and copy it into each target image, or "
                   "cross-compile with explicit target arguments. Native cross-compilation "
                   "still costs about one native compile per extra architecture; size the "
                   "saving as emulated seconds minus native seconds times the foreign "
                   "architectures, and name what stays (cache import/export, image export, "
                   "and push). For cgo with `CGO_ENABLED=1`, Rust `-sys` crates, and native "
                   "Node add-ons, use `tonistiigi/xx` or `gcc-<arch>-linux-gnu` where the "
                   "target toolchain is required. If cross-compilation is unsafe, use a "
                   "native runner per architecture and merge manifests; check its cores "
                   "and memory against link-time optimisation and parallel links, and "
                   "build only the binaries the image ships. Run each image on its native "
                   "architecture and re-measure wall time and total runner minutes.",
    },
    "eslint-no-cache": {
        "cause": "The lint step runs `eslint` over the whole file tree with NO `--cache` "
                 "flag on the invocation, so eslint re-analyses every file every run and "
                 "persists nothing between runs — the full lint cost is paid cold each "
                 "time. `--cache` is an ESLint CLI-only flag (there is no config-file "
                 "equivalent), so its absence on the command line is the whole signal.",
        "look": "`{wf}` — the lint step's `eslint` command and the `lint` script in "
                "`package.json` (the `$ eslint` echo shows the flags actually passed). "
                "Confirm `--cache` is genuinely absent, then check git history for whether "
                "it was dropped ON PURPOSE — some teams omit it to avoid a stale cache "
                "masking a newly-introduced rule violation. Note any other whole-graph "
                "pass in the same job (e.g. `knip`, `madge`) is inherently global and "
                "less reducible than the per-file lint.",
        "constraints": "A persisted `.eslintcache` can mask a real lint failure if it "
                       "isn't invalidated when the rules change: a warm entry is reused "
                       "for an unchanged file even after an eslint/plugin/config bump that "
                       "would now flag it. Use a rolling primary cache key ending in "
                       "`${{ github.sha }}`, for example "
                       "`<tool>-<os>-<lockfile-hash>-${{ github.sha }}`, and use the matching "
                       "stable `restore-keys` prefix `<tool>-<os>-<lockfile-hash>-`. Include "
                       "the eslint config and plugin versions in that dependency hash. An exact key hit is "
                       "not saved again, while the rolling key saves the updated results. "
                       "When the cache persists between CI runs, require `--cache-strategy content` "
                       "so restored mtimes cannot make stale entries look current. "
                       "Don't weaken coverage: every file eslint lints today must still be "
                       "linted.",
        "docs": ["ESLint CLI — caching (`--cache`, `--cache-location`, "
                 "`--cache-strategy`): https://eslint.org/docs/latest/use/command-line-interface#caching",
                 "actions/cache — persisting a directory across runs: "
                 "https://github.com/actions/cache"],
        "deliver": "Enable `--cache` with a stable `--cache-location` and persist the "
                   "`.eslintcache` across CI runs with a per-run primary key such as "
                   "`<tool>-<os>-<lockfile-hash>-${{ github.sha }}` plus the matching "
                   "`<tool>-<os>-<lockfile-hash>-` `restore-keys` prefix, so warm runs only "
                   "re-lint changed files and the updated cache "
                   "is saved. Verify a deliberately-introduced lint error still fails CI "
                   "(the cache must not hide it) and re-measure the lint step.",
    },
    "within-job-duplicate-work": {
        "cause": "Two separate steps in this job print the same completed test-suite or "
                 "package-build signature under the same observable runtime. One call may "
                 "be hidden inside a wrapper script, so workflow YAML alone does not show "
                 "the repeat. The later summary duration is an upper bound, not a claim "
                 "that every second in that step is removable.",
        "look": "`{wf}` and the package scripts reached by both named steps — expand each "
                "wrapper and identify the common test or build leaf. Compare runtime, "
                "platform, feature flags, environment, output directory and coverage mode.",
        "constraints": "Preserve every distinct runtime, platform, feature set, package, "
                       "coverage mode and failure path. Matching totals are evidence of a "
                       "repeat only when the observable execution settings also match. Do "
                       "not remove a run that provides intentionally different coverage.",
        "docs": ["GitHub Actions workflow syntax for jobs and steps: "
                 "https://docs.github.com/actions/writing-workflows/workflow-syntax-for-github-actions"],
        "deliver": "Trace both wrappers to their leaf commands, then keep one invocation "
                   "only if their runtime, platform, settings and coverage are equivalent. "
                   "If a later aggregate build repeats one package, exclude only that "
                   "already-built package. Keep the same test count, artifacts and failure "
                   "propagation, and re-measure both steps.",
    },
    "cargo-double-compile": {
        "cause": "Two separate Cargo steps compile the same checked-out crate with the "
                 "same profile and observable artifact context. The second step's "
                 "measured `Finished` wall is an upper bound on the repeated compilation, "
                 "not a claim that every operation in that step is removable.",
        "look": "`{wf}` and every Cargo command in this job — compare each command's "
                "`-p`/`--package`, `--features`, target and profile selection, then trace "
                "why the second command does not reuse the first command's artifacts.",
        "constraints": "Keep the exact test and build targets, feature combinations and "
                       "failure propagation. Do not merge commands whose profiles or target "
                       "triples differ, and do not remove a compile until the later test "
                       "target demonstrably reuses the intended artifact.",
        "docs": ["Cargo build cache — shared target directory and configuration: "
                 "https://doc.rust-lang.org/cargo/reference/build-cache.html",
                 "Cargo package selection: "
                 "https://doc.rust-lang.org/cargo/reference/pkgid-spec.html"],
        "deliver": "Preserve every intended package, feature and test target. Where the "
                   "commands are meant to share artifacts, combine their `-p`/`--package` "
                   "selections in one Cargo invocation or make their `--features`, target "
                   "directory, toolchain and compiler flags consistent. If distinct feature "
                   "or platform coverage is intentional, keep both builds. Confirm every "
                   "original test target still builds and runs, keep the full test count and "
                   "failures, and re-measure both steps.",
    },
    "cargo-test-shard": {
        "cause": "The job runs the whole test suite through the standard `cargo test` "
                 "(libtest) harness in ONE job, and the harness runs each test BINARY one "
                 "after another - `--jobs`/`-j` only parallelises the build and "
                 "`--test-threads` only raises in-binary thread count, so across binaries "
                 "the run is serial. The step's wall is the SUM of the per-binary "
                 "`finished in` times and a few heavy binaries dominate it.",
        "look": "`{wf}` - the test step's `cargo test` command (is it already split by "
                "`--package`/`--test`, and could it move to `cargo nextest` "
                "partitioning?) and the project's test layout. Grep the log for "
                "`test result: ok. … finished in <secs>s` to see which binaries are heavy, "
                "and check whether the tests share one external resource (a single DB / "
                "server / fixed port) - the usual reason the suite is kept serial.",
        "constraints": "Subtract compilation and other pre-test work from the shardable "
                       "payload: every shard repeats that floor, adding roughly (N−1) × "
                       "the floor in runner minutes. Tests sharded across runners must "
                       "stay ISOLATED: if the heavy "
                       "binaries share one stateful backend (a single Postgres/DB, a "
                       "fixed port, a temp dir), each shard needs its OWN fresh instance "
                       "or they'll bleed state and flake (or false-pass). Recover why the "
                       "suite is serial from git history before changing it, keep the full "
                       "test count, and roll the sharded layout out alongside the existing "
                       "job until pass/fail parity is confirmed across several runs. "
                       "Re-establish gating: if this job is a required status check, the "
                       "new shard jobs must be added to branch protection as required "
                       "checks (or the ruleset equivalent), or the split-out tests silently "
                       "stop gating merges — everything stays green while the gate no longer "
                       "runs them. The fix isn't complete until the new jobs gate the merge, "
                       "usually an admin-only step.",
        "docs": ["cargo-nextest - partitioning tests across CI machines: "
                 "https://nexte.st/docs/ci-features/partitioning/",
                 "cargo test (libtest harness options): "
                 "https://doc.rust-lang.org/cargo/commands/cargo-test.html"],
        "deliver": "Shard the suite across parallel jobs (cargo-nextest `--partition`, or "
                   "split by `--package`/`--test` so the heavy binaries land on different "
                   "runners), giving each shard an isolated backend; keep a full-suite "
                   "fallback, confirm pass/fail parity with the single-job run, and "
                   "re-measure the step.",
    },
    "benchmark-serial-reruns": {
        "cause": "The benchmark step reruns its ENTIRE operation suite N times in "
                 "sequence (a `--runs N`-style flag) to get a stable median per op. The "
                 "suite already runs once; the extra N-1 warm passes are repetition, and "
                 "with a large suite and a high N they dominate the step's wall.",
        "look": "`{wf}` and the benchmark harness - the `--runs`/`--iterations` value and, "
                "CRITICALLY, what consumes the results: how many samples the regression "
                "gate's statistics actually need, and whether this job even gates merge (a "
                "label-gated / opt-in benchmark is a throughput/cost lever, not developer "
                "merge-wait). Recover the chosen N from git history before changing it.",
        "constraints": "The reruns exist to produce stable medians - dropping N or "
                       "skipping warm passes REDUCES measurement coverage and can let a "
                       "real perf regression slip through. This is a measurement-policy "
                       "change needing the owner's sign-off, not a free win: keep a "
                       "full-sample fallback and, before lowering N, confirm the gate's "
                       "medians still match (run old and new side by side). If you take the "
                       "parallelise-across-runners path (new jobs, not one serial pass) and "
                       "this benchmark step is a required status check, add the new jobs to "
                       "branch protection as required checks (or the ruleset equivalent), or "
                       "the split-out benchmark work silently stops gating merges (everything "
                       "stays green) until that admin-only re-gating step is done.",
        "docs": ["github-action-benchmark - tracking benchmark results / catching "
                 "regressions: https://github.com/benchmark-action/github-action-benchmark"],
        "deliver": "Cut the warm-rerun cost without weakening the regression signal: lower "
                   "N only to what the gate's statistics need, and/or parallelise the suite "
                   "(independent ops / dataset tiers across runners) instead of one serial "
                   "pass. Verify the medians match the old layout and re-measure the step.",
    },
    "android-emulator-shard": {
        "cause": "The merge-gating step runs the WHOLE multi-module Android instrumentation "
                 "suite (`./gradlew connectedCheck` / `connectedAndroidTest`) on a SINGLE "
                 "emulator: Gradle prints one `> Task :<module>:connectedAndroidTest` per "
                 "module and assembles, installs, and runs each module's androidTest variant "
                 "one after another on that one device. With no device-level parallelism the "
                 "per-module work all fans in to one emulator and gates the merge; the "
                 "on-device run per module is usually small, so the cost is the SERIALIZATION "
                 "across modules plus a one-time AVD boot, not test volume.",
        "look": "`{wf}` - the emulator step's gradle command and the android-emulator-runner "
                "config (is there a job matrix / Gradle Managed Devices, or just one AVD?). "
                "Grep the log for `> Task :<module>:connectedAndroidTest` to see the module "
                "fan-in width and `BUILD SUCCESSFUL in <wall>` for the suite wall, and check "
                "whether the modules' tests share device state (one app/account, fixed "
                "on-device paths). Recover from git history why it's one emulator before "
                "changing it.",
        "constraints": "Instrumentation tests sharded across emulators must stay ISOLATED: "
                       "tests that assume one device's state (shared app data, a fixed "
                       "account, on-device files) bleed across shards and flake or "
                       "false-pass. Each shard needs its OWN fresh AVD/snapshot, the "
                       "per-shard AVD-boot overhead must be paid back by the parallelism, and "
                       "the full module/test count must be preserved. Roll the sharded matrix "
                       "out alongside the existing single-emulator job until pass/fail parity "
                       "holds across several runs. Re-establish gating: if this job is a "
                       "required status check, the new emulator-shard jobs must be added to "
                       "branch protection as required checks (or the ruleset equivalent), or "
                       "the split-out tests silently stop gating merges — everything stays "
                       "green while the gate no longer runs them; that admin-only step is part "
                       "of the fix.",
        "docs": ["reactivecircus/android-emulator-runner - matrix runs + AVD snapshot "
                 "caching: https://github.com/ReactiveCircus/android-emulator-runner",
                 "Gradle-managed devices for instrumented tests: "
                 "https://developer.android.com/studio/test/gradle-managed-devices"],
        "deliver": "Spread the per-module instrumentation suites across parallel emulators "
                   "(an android-emulator-runner job matrix or Gradle Managed Devices), giving "
                   "each shard a fresh device; keep a full single-emulator fallback, confirm "
                   "pass/fail parity with the single-device run, and re-measure the step.",
    },
    "gradle-test-parallelism": {
        "cause": "The merge-gating step runs a module's whole JVM test suite as ONE serial "
                 "Gradle `:test` task (`> Task :<module>:test`, or `:test<Variant>UnitTest` "
                 "for Android unit tests). With no in-task fork parallelism "
                 "(`maxParallelForks`/`forkEvery`) and no split across CI jobs, a heavy suite "
                 "- e.g. TestKit-style plugin integration tests that each spin up a real "
                 "Gradle build - runs start to finish in that one task; the task's wall is "
                 "essentially the whole suite run serially, and it gates the merge.",
        "look": "`{wf}` and the module's `build.gradle(.kts)` test config - is "
                "`maxParallelForks`/`forkEvery` set, and could the suite split across CI jobs "
                "by tag/filter? Grep the log for `> Task :<module>:test` and "
                "`BUILD SUCCESSFUL in <wall>` for the task/build wall, and check whether the "
                "tests share one external resource (a single TestKit working dir, a DB, a "
                "fixed port) - the usual reason the suite is kept serial. Recover from git "
                "history why it's one task before changing it.",
        "constraints": "Tests run in parallel forks or sharded across jobs must stay "
                       "ISOLATED: if they share one mutable working dir (a single TestKit "
                       "project dir), DB, or fixed port, forks/shards collide and flake or "
                       "false-pass. Each fork/shard needs its OWN fresh fixture, the full "
                       "test count must be preserved, and this is a test-infra change needing "
                       "the owner's sign-off - roll it out alongside the existing serial task "
                       "until pass/fail parity holds across several runs. If you take the "
                       "split-across-jobs path (not in-task `maxParallelForks`) and this task "
                       "is a required status check, add the new jobs to branch protection as "
                       "required checks (or the ruleset equivalent), or the split-out tests "
                       "silently stop gating merges — everything stays green while the gate no "
                       "longer runs them; that admin-only re-gating is part of the fix.",
        "docs": ["Gradle - parallel test execution (`maxParallelForks`/`forkEvery`): "
                 "https://docs.gradle.org/current/userguide/performance.html#execute_tests_in_parallel",
                 "Gradle Test task reference: "
                 "https://docs.gradle.org/current/dsl/org.gradle.api.tasks.testing.Test.html"],
        "deliver": "Parallelise the suite - set `maxParallelForks` for in-task fork "
                   "parallelism and/or split the suite across CI jobs by test filter/tag so "
                   "independent tests land on different runners, each with an isolated "
                   "fixture; keep a full-suite fallback, confirm pass/fail parity, and "
                   "re-measure the step.",
    },
    "lighthouse-serial-audits": {
        "cause": "The step runs Lighthouse CI's collect phase as full page audits, one "
                 "after another. For every configured URL it runs Lighthouse `numberOfRuns` "
                 "times, each run a complete page load plus the audit, and lhci waits for "
                 "one run before it starts the next (its `Run #k...done.` lines appear in "
                 "order). A job with several collect passes, one per device preset or "
                 "config file, repeats that for each pass, so the audit count is passes x "
                 "URLs x runs. The log shows the audits themselves, with no retry, stall or "
                 "download, and most of them audit a page the job has already audited.",
        "look": "`{wf}` - every `lhci autorun` / `lhci collect` step (or Lighthouse CI "
                "action) and the `lighthouserc*` config it loads: `ci.collect.numberOfRuns` "
                "(lhci's default is 3), `ci.collect.url` (the page list), `settings.preset` "
                "(why there are several passes), and each `ci.assert` assertion's "
                "`aggregationMethod` (`median`, `optimistic`, `pessimistic` or "
                "`median-run`), which decides how many runs the check needs. Divide the "
                "step's wall by the audit count for the per-audit cost. Check what consumes "
                "the reports (an upload, a budget gate on PRs, a dashboard), and recover "
                "from git history why these runs, URLs and presets were chosen before "
                "changing any of them.",
        "constraints": "Lighthouse scores are noisy. `numberOfRuns` exists so the "
                       "assertions gate on a median, not on one jittery run, so cutting it "
                       "toward 1 trades speed for a flakier or falsely green budget. Lower "
                       "it only to what the assertion aggregation needs, and compare old "
                       "and new medians side by side first. The device passes may be "
                       "deliberate (mobile and desktop budgets differ), and every URL that "
                       "carries a budget must keep one. Do NOT run two Lighthouse passes at "
                       "the same time on one runner: concurrent audits compete for the same "
                       "cores, which skews the scores the budget gates on, and each "
                       "`lhci collect` clears the shared `.lighthouseci/` report folder "
                       "when it starts. Parallelise across runners (a "
                       "matrix leg per preset or URL shard), never within one. Each added "
                       "leg repeats checkout, install and build, so runner minutes go up "
                       "while the wait goes down. If you take that split-across-jobs path "
                       "and this step is a required status check, add the new jobs to "
                       "branch protection as required checks (or the ruleset equivalent), "
                       "or the split-out audits silently stop gating merges (everything "
                       "stays green) until that admin-only re-gating step is done.",
        "docs": ["Lighthouse CI configuration (`collect.numberOfRuns`, `collect.url`, "
                 "`settings.preset`, assertion `aggregationMethod`): "
                 "https://googlechrome.github.io/lighthouse-ci/docs/configuration.html",
                 "Lighthouse performance scoring (why scores fluctuate between runs): "
                 "https://developer.chrome.com/docs/lighthouse/performance/performance-scoring"],
        "deliver": "Cut the audit count to what the budget check needs: fewer runs per URL "
                   "only where the assertion aggregation still holds (medians compared old "
                   "against new), and a representative URL set per preset. Move the "
                   "independent passes (device presets, URL shards) onto separate runners "
                   "so they stop running one after another. Keep every budget and "
                   "assertion gating, confirm a deliberately regressed page still fails "
                   "the check, and re-measure the step.",
    },
}

_LEGACY_FIX_META["within-job-duplicate-test"] = _LEGACY_FIX_META["within-job-duplicate-work"]
_LEGACY_FIX_META["within-job-duplicate-build"] = _LEGACY_FIX_META["within-job-duplicate-work"]
_LEGACY_FIX_META["per-item-build-startup"] = _LEGACY_FIX_META["per-invocation-startup"]
_LEGACY_FIX_META["per-item-scan-startup"] = _LEGACY_FIX_META["per-invocation-startup"]
_LEGACY_FIX_META["per-case-worker-pool-startup"] = _LEGACY_FIX_META["per-invocation-startup"]


def _with_registered_fixes(legacy: dict[str, dict[str, Any]],
                           registered: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return registered_mapping((*legacy.items(), *registered.items()))


_FIX_META = _with_registered_fixes(_LEGACY_FIX_META, registered_mapping(
    item for pattern in _REGISTERED_PATTERNS.values() for item in pattern.fix_meta.items()
))


def _fix_meta_for_leaf(leaf: dict[str, Any] | None) -> dict[str, Any] | None:
    meta = _FIX_META.get(str((leaf or {}).get("fix_key", "")))
    if not meta:
        return None
    resolved = dict(meta)
    if not _BMF_ENABLED:
        resolved.update(_BMF_LEAF_DEFAULTS.get(str((leaf or {}).get("fix_key", "")), {}))
    if (str((leaf or {}).get("fix_key") or "") == "emulated-image-compile"
            and (leaf or {}).get("builder_topology_unconfirmed") is True):
        resolved.update({
            "cause": (
                "Foreign-platform compilation dominates the measured cold build, "
                "but the topology did not establish a native platform for every builder "
                "node. The evidence does not establish whether that work ran under "
                "emulation or on a native node."
            ),
            "look": (
                "Run or rerun `docker buildx inspect --bootstrap`, start or repair any "
                "inactive node, and record a usable native platform for every node. Then "
                "trace the foreign-platform compile stage in `{wf}` and its "
                "repository-local Dockerfile."
            ),
            "constraints": (
                "Preserve every published platform, artifact, release flag, test, "
                "provenance record, and manifest. Do not size or claim a saving until "
                "every builder node has a usable native platform and the foreign work's "
                "execution topology is confirmed."
            ),
            "deliver": (
                "Run or rerun `docker buildx inspect --bootstrap` until every node reports "
                "a usable native platform. If the builder has no native node for the "
                "foreign platform, compare a build-platform stage or explicit "
                "cross-compilation against the same workload. If a native node exists, "
                "investigate that node and the cold layer instead. Do not claim emulation "
                "or a saving until the topology is confirmed."
            ),
        })
    return resolved


def _addressable_plain(pole: dict[str, Any], candidates: list[dict[str, Any]]) -> str:
    fn = _floor_note(pole, candidates)
    if not fn:
        return ""
    return (fn[0].replace("> **What a change here can buy (wall-clock):** ", "")
            .replace("**", ""))


_NON_WORK_STEP_RE = re.compile(
    r"^(set up job|complete job|post\b|checkout\b|set up |setup [a-z]*node"
    r"|(?:wait|wait-all|cancel)\s*$|wait for all background steps)",
    re.IGNORECASE)
_CONTROL_STEP_NAME_RE = re.compile(
    r"^(?:(?:wait|wait-all|cancel)\s*$|wait for all background steps)",
    re.IGNORECASE)


def _dominant_step_from_timeline(timeline: dict[str, Any] | None,
                                 cat_by_name: dict[str, str] | None = None,
                                 ) -> tuple[str, float, float] | None:
    if not isinstance(timeline, dict):
        return None
    job_dur = _num(timeline.get("job_dur_s")) or 0.0
    cand = [s for s in timeline.get("steps", [])
            if _num(s.get("dur_s")) and not _NON_WORK_STEP_RE.match(str(s.get("name", "")))]
    if not cand or job_dur <= 0:
        return None
    if cat_by_name:
        def _cat(s: dict[str, Any]) -> str:
            return cat_by_name.get(str(s.get("name", "")), "other")
        agg: dict[str, float] = {}
        for s in cand:
            agg[_cat(s)] = agg.get(_cat(s), 0.0) + (_num(s.get("dur_s")) or 0.0)
        dom_cat = _cat(max(cand, key=lambda s: (agg[_cat(s)], _num(s.get("dur_s")) or 0.0)))
        dom = max((s for s in cand if _cat(s) == dom_cat),
                  key=lambda s: _num(s.get("dur_s")) or 0.0)
    else:
        dom = max(cand, key=lambda s: _num(s.get("dur_s")) or 0.0)
    d = _num(dom.get("dur_s")) or 0.0
    return str(dom.get("name", "")), d, d / job_dur


def _pole_gate_prompt_claim(check: str, wf: str, dur: str, gate_count: int, npop: int,
                            pole: dict[str, Any],
                            cs: "claims.ClaimSet | None") -> str:
    demoted = bool(pole.get("_demoted_gate_framing", False))
    wf = _fence_safe(wf)
    _pn = _num(pole.get("_pole_n"))
    _pres = _num(pole.get("_present"))
    _freq = f", on only {int(_pn)}/{npop} sampled PRs" if (_pn is not None and npop) else ""
    _prestxt = f" (present on {int(_pres)}/{npop})" if (_pres is not None and npop) else ""
    _confidence_fields = ({
        "gate_interval_lo": pole["_gate_interval_lo"],
        "gate_interval_hi": pole["_gate_interval_hi"],
        "sample_span_first": pole["_gate_span_first"],
        "sample_span_last": pole["_gate_span_last"],
        "gate_order_supported": pole.get("_gate_order_supported"),
    } if "_gate_interval_lo" in pole else {})
    _gate_claim = claims.Claim(
        kind="pole_gate_prompt", subject=check,
        fields={"dur": dur, "gate_count": gate_count, "npop": npop, "demoted": False,
                **_confidence_fields},
        rendered=_strip_emdashes(
            f"Slowest check a typical PR waits on: P50 {dur}"
            + (f"; its workflow `{wf}` gates {gate_count}/{npop} sampled PRs"
               f"{pole.get('_gate_frequency_suffix') or ''}."
               if gate_count and npop else ".")))
    _demoted_claim = claims.Claim(
        kind="pole_gate_prompt", subject=check,
        fields={"dur": dur, "gate_count": gate_count, "npop": npop, "demoted": True},
        rendered=_strip_emdashes(
            f"Rarely the merge pole - the actual slowest check a PR waits on{_freq}{_prestxt}: "
            f"P50 {dur}. A slower concurrent check usually gates ahead, so speeding it helps only "
            "the PRs where it IS the pole, not typical merge-wait."))
    _unconfirmed_claim = claims.Claim(
        kind="pole_gate_prompt", subject=check,
        fields={"dur": dur, "required_reachable": False},
        rendered=_strip_emdashes(
            f"Could not confirm this check blocks merging: P50 {dur}. Treat it as "
            "uncredited until repository policy confirms that it gates the merge."))
    _chain = pole.get("_chain_member") if isinstance(pole.get("_chain_member"), dict) else None
    _chain_claim = None
    if _chain and _chain.get("merge_dur"):
        _chain_claim = claims.Claim(
            kind="pole_gate_prompt", subject=check,
            fields={"dur": dur, "stage": int(_chain.get("stage") or 0),
                    "chain_len": int(_chain.get("len") or 0),
                    "merge_dur": str(_chain.get("merge_dur")), "npop": npop},
            rendered=_strip_emdashes(
                f"Stage {int(_chain.get('stage') or 0)}/{int(_chain.get('len') or 0)} of the "
                f"`needs:` gate chain (chain P50 {_chain.get('merge_dur')}); this stage: P50 {dur}. "
                "Its time ADDS on the gate path - the chain, not this single stage, is what a "
                "typical PR waits on."))
    _claim = (_unconfirmed_claim if pole.get("required_reachable") is False else
              _chain_claim or (_demoted_claim if demoted else _gate_claim))
    return cs.add(_claim) if cs is not None else _claim.rendered


_TIMING_SPREAD_VERSION = 1


def _timing_spread_sentence(pole: dict[str, Any]) -> str:
    ts = pole.get("timing_spread")
    if not isinstance(ts, dict) or ts.get("version") != _TIMING_SPREAD_VERSION:
        return ""
    cov = str(ts.get("coverage") or "")
    sel = ts.get("selection") or {}
    n = int(ts.get("n") or 0)
    if cov == "unavailable":
        why = str(ts.get("unavailable_reason") or "no comparable observations were retained")
        return f"Observed duration spread unavailable for this check: {why}."
    lo, med, hi = (_num(ts.get("min_s")), _num(ts.get("median_s")), _num(ts.get("max_s")))
    if lo is None or med is None or hi is None:
        return ""
    if cov == "single_observation":
        head = (f"One observed run at {_clock(med)} - a single observation, "
                "not a spread.")
    elif cov == "constant_in_sample":
        head = (f"Across {n} comparable sampled runs this check took {_clock(med)} every "
                "time - constant in this sample. That describes these runs only; it is "
                "not proof that future runs do not vary.")
    else:
        head = (f"Across {n} comparable sampled runs this check took {_clock(lo)} to "
                f"{_clock(hi)} (median {_clock(med)}). That describes the observed "
                "sample, not uncertainty in a future speedup.")
    parts = [head]
    scope = str(sel.get("runner_scope") or "")
    others = [str(x) for x in (ts.get("other_runner_labels") or [])]
    if scope and scope != "all-runners" and others:
        _where = ("runs whose payload named no runner" if scope == "?"
                  else f"{_safe_span(scope)} runs")
        parts.append(f"Measured on {_where} only; runs on "
                     f"{', '.join(_safe_span(o) for o in others)} are a "
                     "separate population and are not folded into this range.")
    era = str(sel.get("config_era") or "")
    if era and era != "all_sampled":
        parts.append(f"Scoped to the `{era}`-change configuration era, the era this "
                     "workflow's sample was narrowed to.")
    modes = ts.get("modes")
    if isinstance(modes, list) and len(modes) == 2:
        f_m, s_m = modes[0], modes[1]
        parts.append(
            f"Two modes in this sample, kept separate: {f_m.get('n')} run(s) from "
            f"{_clock(_num(f_m.get('min_s')))} to {_clock(_num(f_m.get('max_s')))} and "
            f"{s_m.get('n')} run(s) from {_clock(_num(s_m.get('min_s')))} to "
            f"{_clock(_num(s_m.get('max_s')))}.")
    return " ".join(parts)


def _timing_spread_report_lines(pole: dict[str, Any]) -> list[str]:
    s = _timing_spread_sentence(pole)
    return [f"_{s}_", ""] if s else []


def _timing_spread_prompt_lines(pole: dict[str, Any]) -> list[str]:
    s = _timing_spread_sentence(pole)
    return [f"- {s}"] if s else []


_SHARD_FLOOR_VERSION = 1


def _shard_floor_sentence(pole: dict[str, Any]) -> str:
    stamp = pole.get("shard_floor")
    if not isinstance(stamp, dict) or stamp.get("version") != _SHARD_FLOOR_VERSION:
        return ""
    floor = _num(stamp.get("floor_s"))
    divided = _num(stamp.get("divided_work_s"))
    shards = stamp.get("n_shards")
    parts = [str(item) for item in stamp.get("fixed_parts") or []
             if str(item) in {"checkout", "setup", "install", "browser", "build"}]
    if floor is None or divided is None or not isinstance(shards, int) or shards < 2:
        return ""
    fixed = f" ({', '.join(parts)})" if parts else ""
    sentence = (
        f"Each of the {shards} shards pays ~{_clock(floor)}{fixed} before its "
        f"first unit of divided work; the remaining ~{_clock(divided)} is the "
        "work that splits.")
    in_step = _num(stamp.get("in_step_floor_s"))
    if in_step is not None and in_step > 0:
        sentence += (
            f" The divided-work step also spends ~{_clock(in_step)} compiling or "
            "collecting before its first result.")
    return sentence + " Observed on the sampled runs, not a shard-count recommendation."


def _shard_floor_report_lines(pole: dict[str, Any]) -> list[str]:
    sentence = _shard_floor_sentence(pole)
    return [f"_{sentence}_", ""] if sentence else []


def _shard_floor_prompt_lines(pole: dict[str, Any]) -> list[str]:
    sentence = _shard_floor_sentence(pole)
    return [f"- {sentence}"] if sentence else []


def _advisory_prompt_lines(pole: dict[str, Any]) -> list[str]:
    if not pole.get("_advisory_declared"):
        return []
    status = str(pole.get("_advisory_required_status") or "unknown")
    disclosure = ("- Declared advisory: this job sets `continue-on-error: true`, so its "
                  "failure does not fail the workflow run. The job still reports its own "
                  "check-run conclusion. The timings are measured the same either way.")
    if status == "required":
        return [disclosure,
                "- The readable required-check set includes this check, so keep it on the "
                "PR path; the advisory declaration is context, not permission to verify less."]
    if status != "not-required":
        return [disclosure,
                "- Required-check status is unavailable or partial: confirm it is not a "
                "required check before changing its trigger. Do not route or de-scope it "
                "from this evidence."]
    return [
        "- decide first whether this job is meant to gate; if it is, make its failures fail "
        "the job instead of moving it.",
        disclosure,
        "- Route this declared advisory, non-required check to OPT71 recipe (c): make it "
        "advisory-async by running it after merge or on a schedule and still publishing its "
        "result.",
        "- Before moving it, enumerate every consumer of the job and its outputs. If it "
        "feeds a required aggregator, treat it as a gate and follow the decide-first rule.",
        "- Why this is safe: moving a job that cannot block the merge off the PR trigger "
        "changes what the developer waits on, not what verifies the merge.",
        "- Scoped advisory exception: this check may be moved off the PR trigger.",
        "- Never delete the job. Never remove its `continue-on-error` while moving it.",
    ]


def _build_agent_prompt(leaf: dict[str, Any] | None, pole: dict[str, Any],
                        candidates: list[dict[str, Any]], run_url: str | None,
                        repo: str, sha: str | None, gate_count: int,
                        npop: int, timeline: dict[str, Any] | None = None,
                        structural: list[dict[str, Any]] | None = None,
                        data_driven: list[dict[str, Any]] | None = None,
                        *, cs: "claims.ClaimSet | None" = None,
                        cross_run_rendered: bool = False,
                        opt79: list[dict[str, Any]] | None = None,
                        opt82: list[dict[str, Any]] | None = None,
                        opt123: bool = False) -> str:
    meta = _fix_meta_for_leaf(leaf)
    if not meta:
        return _build_generic_agent_prompt(
            pole, candidates, run_url, repo, sha, gate_count, npop, timeline,
            structural, data_driven, cs=cs, cross_run_rendered=cross_run_rendered,
            opt79=opt79, opt82=opt82, opt123=opt123)
    if (str((leaf or {}).get("fix_key") or "") == "buildx-no-cache"
            and (leaf or {}).get("whole_context_before_slowest") is True):
        meta.update({
            "cause": (
                "The whole build context is copied before the slowest cold compile "
                "layer. Any source change invalidates that layer, so a layer export "
                "cannot make the measured compile reusable."
            ),
            "look": (
                "`{wf}` and its Dockerfile — inspect the whole-context `COPY . .` or "
                "`ADD . .` before the measured compile, then identify the dependency "
                "manifests and compiler caches that can be isolated from source churn."
            ),
            "deliver": (
                "Copy dependency manifests first and install dependencies before copying "
                "the changing source tree; use `RUN --mount=type=cache` for compiler and "
                "package-manager state. If the compile still dominates, build natively "
                "or cross-compile outside emulation. Rebuild after a source-only change "
                "and re-measure the compile layer."
            ),
        })
    wf = _wf_base(pole.get("workflow_file", ""))
    check = _clean_label(str(pole.get("check", "")))
    dur = _clock(_num(pole.get("p50_s")))
    sha7 = (sha or "")[:7]
    rid = run_url.rstrip("/").rsplit("/", 1)[-1] if run_url else ""
    gate = _pole_gate_prompt_claim(check, wf, dur, gate_count, npop, pole, cs)

    out = [f"starslingdev/ci-speedup measured where the time goes below but does NOT "
           "prescribe the fix - investigate it in the repo and apply a safe change.",
           "",
           f"REPO: {repo}" + (f" (audited at commit {sha7})" if sha7 else ""),
           "",
           "THE GATE",
           f"- Workflow `{wf}`, job `{check}`.",
           f"- {gate}",
           *_advisory_prompt_lines(pole),
           *_timing_spread_prompt_lines(pole),
           *_shard_floor_prompt_lines(pole),
           ""]

    if leaf.get("runner_minute_effect_line"):
        out += [str(leaf["runner_minute_effect_line"]), ""]

    fix_key = str((leaf or {}).get("fix_key", ""))
    if fix_key in _JOB_EXPANDING_LEAVES:
        out += [*_bmf_concurrency_lines(), ""]
        if _BMF_ENABLED:
            out += [*_SPLIT_JOB_CHECKLIST, ""]
    elif structural and not leaf.get("runner_minute_effect_line"):
        out += ["Structural cost context: This pole also matched a structural catalog "
                "pattern; account for its job or machine movement separately.",
                _RELOCATION_RUNNER_MINUTE_LINE, ""]
    if any(f.get("pattern") == "OPT70" for f in structural or []):
        out += [_OPT70_HISTORY_GUIDANCE, ""]

    _bi = pole.get("bimodal")
    _slow_drill = isinstance(_bi, dict) and _num(_bi.get("high_p50_s"))
    _rep = ("representative of the slow mode" if _slow_drill else "closest to the P50")
    wtg = ["WHERE THE TIME GOES"
           + (f" (representative run {rid}, {_rep})" if rid else "")]
    if leaf.get("unit_label"):
        wtg.append(f"- {leaf['unit_label']}.")
    mg = leaf.get("magnitude")
    if isinstance(mg, dict) and mg.get("value") is not None:
        unit = str(mg.get("unit", ""))
        v = mg["value"]
        vs = f"{v:.0f}%" if unit == "%" else f"{v}{unit}"
        _val = ("(validated across runs in the cross-run check above)"
                if cross_run_rendered else "(measured in the drilled run)")
        wtg.append(f"- Load-bearing magnitude - {mg.get('label', '')}: ~{vs} {_val}.")
    out += wtg + [""]

    out += ["THE MEASURED CAUSE", f"- {meta['cause']}"]
    ev = (leaf.get("evidence") or [])[:2]
    if ev:
        safe = [_fence_safe(e) for e in ev]
        out += ["  Verbatim from the run:"] + [f"    {line}"
                                                for line in uw.wrap_untrusted_block(safe)]
    cf = str(leaf.get("config_fact") or "").strip()
    if cf:
        out += ["  One fact read from the repo's config (not from the log):",
                f"    {_fence_safe(cf)}"]
    out += [""]

    addr = _addressable_plain(pole, candidates)
    if addr:
        out += ["WHAT'S ADDRESSABLE (wall-clock ceiling - don't over-promise)",
                f"- {addr}", ""]

    constraints = [f"- {meta['constraints']}"]
    if any(f.get("pattern") == "OPT70" for f in structural or []):
        constraints.append(f"- {_TEST_SELECTION_SAFETY}")
    if fix_key in {
        "per-invocation-startup", "per-item-build-startup",
        "per-item-scan-startup", "per-case-worker-pool-startup",
    }:
        modeled = _num(leaf.get("modeled_saving_s"))
        runs = pole.get("workflow_runs_30d")
        if modeled is not None and isinstance(runs, int) and not isinstance(runs, bool):
            monthly = modeled * runs / 60.0
            leaf.pop("runner_min_unsized_reason", None)
            constraints.append(
                f"- runner-minute saving: at most {monthly:.1f}/month "
                f"({modeled:g}s measured ceiling x {runs} workflow runs in 30 days).")
        else:
            reason = ("the repeated-startup interval is not separately measurable"
                      if modeled is None else
                      "the workflow's 30-day run count is unavailable")
            leaf["runner_min_unsized_reason"] = reason
            constraints.append(f"- runner-minute saving: unsized ({reason}).")
    if fix_key == "cargo-test-shard" and _num(leaf.get("pre_test_floor_s")) is not None:
        _floor = float(leaf["pre_test_floor_s"])
        constraints.append(
            f"- Measured pre-test compile floor: {_clock(_floor)}. Every added shard "
            + ("repeats that floor; partition only the test work after it and include "
               "the repeated compile in the runner-minute comparison." if _BMF_ENABLED
               else "repeats that floor."))
    _cd = _as_dict(pole.get("cache_dist"))
    if _cd.get("verdict") in ("miss-tail", "mostly-warm"):
        _med = _num(_as_dict(_cd.get("pr")).get("upstream_median"))
        _mtxt = f" (upstream median miss ~{_pct_disp(_med)})" if _med is not None else ""
        constraints.append(
            f"- Cache context: across sampled PRs the cache mostly HITS{_mtxt}; the drilled "
            "run is a cache-miss-heavy minority. Size the win on the miss-heavy tail, not the "
            "whole job, and benchmark on an upstream PR with the cache warm — NEVER a fork or "
            "cold clone (a fork PR gets no repo secrets, so a secrets-gated remote cache is "
            "unreachable to it, and it cannot restore an upstream branch's own cache scope — "
            "its miss is a worst case, not the warm steady state you are sizing against).")
    out += ["WHERE TO LOOK", f"- {meta['look'].format(wf=wf)}", "",
            "CONSTRAINTS / FAILURE MODE TO GUARD"] + constraints + [
            "", "READ FIRST"] + [f"- {d}" for d in meta["docs"]] + [
            "", *_NO_WEAKENING_LINES,
            "", *_VERIFICATION_BAR_LINES,
            "", "DELIVER & VERIFY", f"- {meta['deliver']}"]
    return ("#### 🤖 Prompt for your coding agent\n\n```text\n"
            + _fence_body(out) + "\n```\n")


def _dd_where(patterns: "tuple[str, ...] | list[str]", entry: bool = False) -> str:
    pats = set(patterns or ())
    appendix = ("its entry in the **Also noticed** section below" if entry
                else "the **Also noticed** section below")
    if "OPT81" not in pats:
        return appendix
    card = "its **OPT81** runner-class card below this pole's prompt"
    if pats == {"OPT81"}:
        return card
    return f"{appendix} (and {card})"


def _build_generic_agent_prompt(pole: dict[str, Any],
                                candidates: list[dict[str, Any]], run_url: str | None,
                                repo: str, sha: str | None, gate_count: int,
                                npop: int, timeline: dict[str, Any] | None,
                                structural: list[dict[str, Any]] | None = None,
                                data_driven: list[dict[str, Any]] | None = None,
                                *, cs: "claims.ClaimSet | None" = None,
                                cross_run_rendered: bool = False,
                                opt79: list[dict[str, Any]] | None = None,
                                opt82: list[dict[str, Any]] | None = None,
                                opt123: bool = False) -> str:
    struct_pats = sorted({str(f.get("pattern", "")) for f in (structural or [])
                          if f.get("pattern")})
    dd_pats = sorted({str(f.get("pattern", "")) for f in (data_driven or [])
                      if f.get("pattern")})
    dd_saves_wall_clock = any(_saves_wall_clock(f) for f in (data_driven or []))
    opt79_minor = bool(opt79) and not _opt79_pole_covers(opt79)
    opt79 = _opt79_pole_covers(opt79)
    wf = _wf_base(pole.get("workflow_file", ""))
    check = _clean_label(str(pole.get("check", "")))
    dur = _clock(_num(pole.get("p50_s")))
    sha7 = (sha or "")[:7]
    rid = run_url.rstrip("/").rsplit("/", 1)[-1] if run_url else ""
    _cat_by_name = {str(s.get("step", "")): str(s.get("category", ""))
                    for s in (pole.get("steps") or []) if s.get("step")}
    dom = _dominant_step_from_timeline(timeline, _cat_by_name or None)
    gate = _pole_gate_prompt_claim(check, wf, dur, gate_count, npop, pole, cs)
    non_pr = _as_dict(pole.get("non_pr_step_drill"))
    if non_pr:
        events = ", ".join(_fence_safe(event) for event in non_pr["events"])
        out = [
            "ci-speedup measured this gate from sampled PR check-runs "
            "and does NOT prescribe the fix.",
            "",
            "THE GATE",
            f"- Workflow `{wf}`, check `{check}`.",
            f"- {gate}",
            "",
            "STEP TIMING SOURCE",
            f"- The step breakdown comes from non-PR runs ({events}).",
            "- Treat it as context. Collect PR-event job timing before attributing "
            "the same step duration or a saving to the PR gate.",
            "",
            *_NO_WEAKENING_LINES,
            "",
            *_VERIFICATION_BAR_LINES,
        ]
        return ("#### 🤖 Prompt for your coding agent\n\n```text\n"
                + _fence_body(out) + "\n```\n")
    if pole.get("job_timing_unavailable"):
        reason = str(pole.get("job_timing_unavailable") or "").strip()
        out = [
            "starslingdev/ci-speedup measured this gate from sampled PR check-runs but "
            "does NOT prescribe the fix - no developer-facing workflow job timing was "
            "available, so step timing is intentionally withheld.",
            "",
            f"REPO: {repo}" + (f" (audited at commit {sha7})" if sha7 else ""),
            "",
            "THE GATE",
            f"- Workflow `{wf}`, check `{check}`.",
            f"- {gate}",
            *_advisory_prompt_lines(pole),
            *_timing_spread_prompt_lines(pole),
            *_shard_floor_prompt_lines(pole),
            "",
            "WHAT IS MISSING",
            f"- {reason}" if reason else (
                "- No sampled workflow job for this check ran on a developer-facing "
                "event, so the report did not borrow push/schedule step timings."),
            "",
            "NEXT STEP",
            "- Capture this workflow on a pull_request, pull_request_target, or "
            "merge_group run and rerun ci-speedup before changing workflow steps. "
            "Once developer-event job timing exists, optimize the measured dominant "
            "step from the refreshed report.",
            "",
            *_NO_WEAKENING_LINES,
            "",
            *_VERIFICATION_BAR_LINES,
        ]
        return ("#### 🤖 Prompt for your coding agent\n\n```text\n"
                + _fence_body(out) + "\n```\n")
    if struct_pats:
        lead = (f"starslingdev/ci-speedup measured where the time goes below but does NOT "
                f"prescribe the fix - a structural catalog pattern "
                f"({', '.join(struct_pats)}) matched this pole (see the **structural "
                f"root-cause** section above for the measured lever + its risk axis); the "
                f"dominant step below is where that lever's time is spent.")
    elif dd_pats == ["OPT81"]:
        lead = ("starslingdev/ci-speedup measured where the time goes below but does NOT "
                "prescribe the fix - a measured runner-class comparison (OPT81) matched "
                "this pole: the same job ran faster on another runner class this "
                "repository already uses (see its **OPT81** card below this prompt).")
    elif dd_pats:
        lead = (f"starslingdev/ci-speedup measured where the time goes below but does NOT "
                f"prescribe the fix - a data-driven catalog pattern "
                f"({', '.join(dd_pats)}) matched this pole (see "
                f"{_dd_where(dd_pats)} for the measured lever + its fix recipe); the dominant "
                f"step below is where that lever's time is spent.")
    elif opt79:
        lead = ("starslingdev/ci-speedup measured where the time goes below but does NOT "
                "prescribe the fix - a measured catalog pattern (OPT79, a cache that "
                "costs more than it saves) matched this pole (see its **Measured cache "
                "cost** block above for the measured comparison + its fix recipe).")
    elif opt82:
        lead = ("starslingdev/ci-speedup measured where the time goes below but does NOT "
                "prescribe the fix - a catalog pattern (OPT82, lint builds the "
                "whole type graph; uncredited) matched this pole's lint step (see its card in the **Also "
                "noticed** section below for the rules, the benchmark and the ledger).")
    elif opt123:
        lead = ("ci-speedup measured where the time goes below but does NOT "
                "prescribe the fix - a catalog observation (OPT123, one lint rule "
                "dominates the captured step; uncredited) matched this pole's lint step "
                "(see its **Catalog observation - OPT123** block above).")
    else:
        lead = ("starslingdev/ci-speedup measured where the time goes below but does NOT "
                "prescribe the fix - and for this job its detectors found no known "
                "root-cause pattern, so investigate the dominant step in the repo.")
    out = [lead,
           "",
           f"REPO: {repo}" + (f" (audited at commit {sha7})" if sha7 else ""),
           "",
           "THE GATE",
           f"- Workflow `{wf}`, job `{check}`.",
           f"- {gate}",
           *_advisory_prompt_lines(pole),
           *_timing_spread_prompt_lines(pole),
           *_shard_floor_prompt_lines(pole),
           ""]
    if "OPT24" in dd_pats or "OPT25" in dd_pats:
        out += [_bmf_concurrency_lines()[0],
                _group_runner_minute_effect_line(list(data_driven or [])), ""]
        if _BMF_ENABLED:
            out += [*_SPLIT_JOB_CHECKLIST, ""]
    elif struct_pats:
        out += [_RELOCATION_RUNNER_MINUTE_LINE, ""]
    if "OPT70" in struct_pats:
        out += [_OPT70_HISTORY_GUIDANCE, ""]
    wtg = ["WHERE THE TIME GOES" + (f" (representative run {rid})" if rid else "")]
    pole_dom = str(pole.get("dominant_step") or "")
    pole_dom_d = _num(pole.get("dominant_p50_s"))
    pole_dom_share = _num(pole.get("dominant_share"))
    if dom:
        name, d, share = dom
        _val = (", validated across runs in the cross-run check above"
                if cross_run_rendered else ", measured in the drilled run")
        wtg.append(f"- The job's time is dominated by the `{name}` step: "
                   f"~{_clock(d)} ({round(share * 100)}% of the job wall{_val}).")
    elif pole_dom and pole_dom_d:
        share_txt = (f" ({round(pole_dom_share * 100)}% of the job wall)"
                     if pole_dom_share else "")
        wtg.append(f"- The job's time is dominated by the `{pole_dom}` step: "
                   f"~{_clock(pole_dom_d)}{share_txt}, from the sampled per-step "
                   "decomposition (no single-run timeline was captured for this job).")
    else:
        wtg.append("- No per-step breakdown was captured for this job; profile its "
                   "slowest step in the repo.")
    out += wtg + [""]
    log_ref = ("open its log (the Audit link)" if _audit_links(timeline, pole, None, run_url)
               else "open its log in a recent pull-request run of this job "
                    "(no direct log link is shown here)")
    if struct_pats:
        out += ["STRUCTURAL CATALOG PATTERN MATCHED",
                f"- A structural catalog pattern ({', '.join(struct_pats)}) matched this "
                "pole - see the **structural root-cause** section above for the measured "
                "lever, its risk / guardrail / rollout, and the catalog fix recipe. The "
                f"step above is the load-bearing one that lever targets; {log_ref} to see "
                "exactly what inside it the lever reshapes.", ""]
    elif dd_pats == ["OPT81"]:
        out += ["RUNNER-CLASS COMPARISON MATCHED",
                "- A measured runner-class comparison (OPT81) matched this pole - see its "
                "**OPT81** card below this prompt for both measured medians and why some "
                "runs use the slower runner class. It is about where the job runs, not "
                "about the step above.", ""]
    elif dd_pats:
        effect = (
            "it sits ON the critical path, so it shrinks this pole's wall time"
            if dd_saves_wall_clock else
            "its repeated runner cost is measured, but no wall-clock saving is credited"
        )
        out += ["DATA-DRIVEN CATALOG PATTERN MATCHED",
                f"- A data-driven catalog pattern ({', '.join(dd_pats)}) matched this "
                f"pole - see {_dd_where(dd_pats)} for the measured lever and "
                f"its catalog fix recipe ({effect}). The step above is the load-bearing "
                "one that lever "
                f"targets; {log_ref} to see what inside it the lever reshapes.", ""]
    if "OPT70" in struct_pats:
        out += [f"- {_TEST_SELECTION_SAFETY}", ""]
    if opt79:
        out += ["MEASURED CACHE PATTERN MATCHED",
                "- OPT79 (a cache that costs more than it saves) matched this pole - "
                "see its **Measured cache cost** block above: the cache on this job "
                "measured slower on the runs where it hit than on the runs where it "
                "missed. Re-key or narrow it first and re-measure; never narrow what "
                "the install installs.", ""]
    if opt82:
        out += ["CATALOG PATTERN MATCHED (UNCREDITED)",
                "- OPT82 (lint builds the whole type graph) matched this pole's lint "
                "step, its slowest step - see its "
                "card in the **Also noticed** section below: it names the type-aware "
                "rules, the benchmark to run first and the rule ledger to keep. It is "
                "uncredited, so no saving is stated for it; benchmark before changing "
                "anything.", ""]
    if opt123:
        out += ["CATALOG OBSERVATION MATCHED (UNCREDITED)",
                "- OPT123 (one lint rule dominates the captured step) matched this "
                "pole's lint step - see its **Catalog observation - OPT123** block above "
                "for the rule and its measured share of the step. It is uncredited, so no "
                "saving is stated for it; profile the rule and remeasure the step before "
                "changing anything.", ""]
    if not struct_pats and not dd_pats and not opt79 and not opt82 and not opt123:
        out += ["NO CATALOG PATTERN MATCHED",
                "- ci-speedup's detector set didn't recognize this job's stack, so there "
                f"is no named sub-cause. The step above is the load-bearing one; {log_ref} "
                "and determine what inside it is slow (e.g. an uncached build, a serial "
                "test phase, a large install).", ""]
    if opt79_minor:
        out += ["ALSO MEASURED ON THIS JOB",
                "- A small measured cache cost (OPT79) is also shown in its **Measured "
                "cache cost** block above. It is too small to explain this job's time, "
                "so treat it as a side fix, not the cause.", ""]
    addr = _addressable_plain(pole, candidates)
    if addr:
        out += ["WHAT'S ADDRESSABLE (wall-clock ceiling - don't over-promise)",
                f"- {addr}", ""]
    look_step = f"the `{dom[0]}` step" if dom else "the dominant step"
    out += ["WHERE TO LOOK",
            f"- The `{wf}` workflow definition for {look_step}, and the tool/config it "
            "invokes (build tool, test runner, or install) - that's where its time is "
            "spent.", "",
            *_NO_WEAKENING_LINES, "", *_VERIFICATION_BAR_LINES, "",
            "DELIVER & VERIFY",
            f"- A change that cuts {look_step}'s wall time without dropping coverage; "
            "re-measure the step on a PR run to confirm the reduction."]
    return ("#### 🤖 Prompt for your coding agent\n\n```text\n"
            + _fence_body(out) + "\n```\n")


def _llm_analysis_block(a: dict[str, Any], cross_run_rendered: bool = False,
                        generic_patterns: "tuple[str, ...]" = ()) -> list[str]:
    if not isinstance(a, dict):
        return []
    cause = _redact_secrets(str(a.get("cause", "")).strip())
    breakdown = a.get("breakdown") or []
    evidence = a.get("evidence") or []
    if not (cause or breakdown or evidence):
        return []
    _measured = ("the timeline + cross-run check above are measured"
                 if cross_run_rendered else "the timeline above is measured")
    _matched = (f"only the generic structural pattern {', '.join(generic_patterns)} "
                "matched this job and it names no cause inside it"
                if generic_patterns else "no catalog pattern matched this job")
    out = [f"**🤖 LLM root-cause analysis** — {_matched}, so "
           "the analysis below is the skill's LLM reading the captured job log, "
           "**grounded in the lines quoted below**. It is a strong lead to verify, "
           f"**not** a measured catalog detector - {_measured}; this cause is inferred.",
           ""]
    if cause:
        out += [cause, ""]
    if breakdown:
        out += ["**Where the time likely goes (LLM reading of the log):**", ""]
        for row in breakdown:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                out.append(_redact_secrets(f"- {row[0]} - {row[1]}"))
            else:
                out.append(_redact_secrets(f"- {row}"))
        out.append("")
    if evidence:
        out += ["**Evidence — verbatim from the captured job log:**", "",
                *_evidence_fence(evidence), ""]
    return out


def _strip_rail_echo(body: str) -> str:
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    rail_body = {line.strip() for line in _NO_WEAKENING_LINES[1:]}
    kept: list[str] = []
    i = 0
    while i < len(lines):
        if _NO_WEAKENING_LINES[0] in lines[i]:
            i += 1
            while i < len(lines) and (not lines[i].strip()
                                      or lines[i].strip() in rail_body):
                i += 1
            continue
        kept.append(lines[i])
        i += 1
    return "\n".join(kept).rstrip("\n")


def _strip_verification_bar_echo(body: str) -> str:
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept = [line for line in lines if "verif" not in line.lower()]
    return "\n".join(kept).rstrip("\n")


def _llm_agent_prompt(body: str, pole: dict[str, Any] | None = None) -> str:
    body = str(body).strip()
    if "does NOT prescribe the fix" not in body:
        body = ("ci-speedup read the captured job log but does NOT prescribe the "
                "fix - investigate it in the repo and apply a safe change.\n\n" + body)
    _adv = _advisory_prompt_lines(_as_dict(pole))
    if _adv:
        _adv_missing = [line for line in _adv
                        if not ("continue-on-error: true" in body
                                and line.startswith("- Declared advisory:"))]
        if _adv_missing:
            body = "\n".join(line.lstrip("- ") for line in _adv_missing) + "\n\n" + body
    _ts = _timing_spread_sentence(_as_dict(pole))
    if _ts and _ts not in body:
        body = _ts + "\n\n" + body
    _sf = _shard_floor_sentence(_as_dict(pole))
    if _sf and _sf not in body:
        body = _sf + "\n\n" + body
    body = _strip_verification_bar_echo(_strip_rail_echo(body))
    body = (body.rstrip("\n") + "\n\n" + "\n".join(_NO_WEAKENING_LINES)
            + "\n\n" + "\n".join(_VERIFICATION_BAR_LINES))
    return ("#### 🤖 Prompt for your coding agent\n\n```text\n"
            + _fence_body(body.split("\n")) + "\n```\n")



def _wf_base(wf: str) -> str:
    return str(wf).rsplit("/", 1)[-1]


def _job_base(name: str) -> str:
    return re.sub(r"\s*\([^()]*\)\s*$", "", _clean_label(str(name or ""))).strip().lower()


def _dom_index(steps: list[dict[str, Any]], dom_name: str) -> int:
    clean = _clean_label(dom_name).lower()
    for i, s in enumerate(steps):
        if _clean_label(str(s.get("name", ""))).lower() == clean:
            return i
    for i, s in enumerate(steps):
        if clean and clean in _clean_label(str(s.get("name", ""))).lower():
            return i
    if not steps:
        return -1
    work = [i for i, s in enumerate(steps)
            if not _NON_WORK_STEP_RE.match(_clean_label(str(s.get("name", ""))))]
    pool = work or [i for i, s in enumerate(steps) if not _CONTROL_STEP_NAME_RE.match(
        _clean_label(str(s.get("name", ""))))]
    if not pool:
        return -1
    return max(pool, key=lambda i: _num(steps[i].get("dur_s")) or 0.0)


def _dom_lead_idx(steps: list[dict[str, Any]], dom_cat: str) -> int:
    def _label(s: dict[str, Any]) -> str:
        return _clean_label(str(s.get("step") or s.get("name") or ""))

    if dom_cat:
        for i, s in enumerate(steps):
            if (str(s.get("category", "")) == dom_cat
                    and not _NON_WORK_STEP_RE.match(_label(s))):
                return i
    return next((i for i, s in enumerate(steps)
                 if not _CONTROL_STEP_NAME_RE.match(_label(s))), 0)


def _collapse_timeline(steps: list[dict[str, Any]], dom_idx: int,
                       job_dur: float) -> tuple[list[dict[str, Any]], int, int]:
    thresh = max(2.0, 0.015 * job_dur)
    kept: list[dict[str, Any]] = []
    kept_dom = -1
    collapsed = 0
    for i, s in enumerate(steps):
        if i == dom_idx or (_num(s.get("dur_s")) or 0.0) >= thresh:
            if i == dom_idx:
                kept_dom = len(kept)
            kept.append(s)
        else:
            collapsed += 1
    return kept, kept_dom, collapsed


def _gantt_bar(start: float, dur: float, total: float) -> str:
    if total <= 0:
        return " " * _BARW
    lead = int(round(start / total * _BARW))
    lead = max(0, min(lead, _BARW - 1))
    blen = max(1, int(round(dur / total * _BARW)))
    blen = min(blen, _BARW - lead)
    return "░" * lead + "█" * blen + " " * (_BARW - lead - blen)


def _emit_gantt(out: list[str], steps: list[dict[str, Any]], total: float,
                dom_idx: int, has_next: bool = False) -> None:
    for i, s in enumerate(steps):
        start = _num(s.get("start_s")) or 0.0
        dur = _num(s.get("dur_s")) or 0.0
        bar = _gantt_bar(start, dur, total)
        pct = f"{round(100 * dur / total)}%" if total else ""
        core = (f"   {_lbl(str(s.get('name', ''))):<{_LBLW}}  {bar}  "
                f"{_clock(dur):>{_DURW}}  {pct:>{_PCTW}}")
        if has_next and i == dom_idx:
            out.append(core + " ◀┐")
        elif has_next and i > dom_idx:
            out.append(f"{core}  │")
        elif i == dom_idx:
            out.append((core + "  ◀ the slow step (drilled into below)").rstrip())
        else:
            out.append(core.rstrip())


_OPT82_POLE_POINTER = ("(no log-level detector fired, but a **catalog pattern** (OPT82, "
                       "lint builds the whole type graph; uncredited) matched this pole's "
                       "lint step - see its card in the **Also noticed** section below.)")
_OPT123_POLE_POINTER = ("(no log-level detector fired, but a **catalog observation** (OPT123, "
                        "one lint rule dominates the captured step; uncredited) matched this "
                        "pole's lint step - see its **Catalog observation - OPT123** block "
                        "above.)")
_OFFCATEGORY_POLE_POINTER = ("(a log detector matched this job's log, but not its dominant "
                             "step - see the **Secondary observation** below; the dominant "
                             "step is the one to investigate.)")


def _stamp_job_matches(row: dict[str, Any], targets: list[str]) -> bool:
    expanded: list[str] = []
    for t in targets:
        expanded.append(t)
        if " / " in t:
            expanded.append(t.rsplit(" / ", 1)[-1])
    for j in (str(row.get("job") or ""), str(row.get("name") or "")):
        if not j:
            continue
        if "${{" in j:
            parts = re.split(r"\$\{\{.*?\}\}", j)
            pat = re.compile(".+?".join(re.escape(_clean_label(x)) for x in parts),
                             re.IGNORECASE)
            if any(pat.fullmatch(_clean_label(t)) for t in expanded):
                return True
            continue
        if any(j == t or _matrix_base(t) == j.lower()
               or _clean_label(j).lower() == _clean_label(t).lower()
               for t in expanded):
            return True
    return False


_STEPS_OVERLAP_CLAUSE: dict[str, str] = {
    "group": ("This job runs some steps side by side in a `parallel:` group, so step "
              "times overlap and do not add up to the job time, and time cut from a "
              "step comes off the job only if it is on the slowest branch"),
    "background": ("This job runs some steps in the background (`background: true`), "
                   "so step times overlap and do not add up to the job time, and time "
                   "cut from a step comes off the job only if it is on the slowest branch"),
    "maybe": ("This job's workflow runs some steps side by side (a `parallel:` group or "
              "`background: true`) and this job could not be matched to its YAML, so "
              "its step times may overlap and need not add up to the job time, and time "
              "cut from a step may come off the job only if it is on the slowest branch"),
}


def _pole_steps_overlap(pole: dict[str, Any] | None,
                        doc: dict[str, Any] | None) -> str | None:
    if not isinstance(pole, dict) or not isinstance(doc, dict):
        return None
    stats = doc.get("parallel_steps")
    if not isinstance(stats, dict):
        return None
    targets = [t for t in (str(pole.get("check") or ""), str(pole.get("job") or "")) if t]

    def _rows(key: str) -> list[dict[str, Any]]:
        v = stats.get(key)
        return [r for r in v if isinstance(r, dict)] if isinstance(v, list) else []

    over = [("group", r) for r in _rows("jobs_with_groups")] + [
        ("background", r) for r in _rows("jobs_with_background")]
    if not over or not targets:
        return None
    pole_wf = str(pole.get("workflow_file") or "")
    if not pole_wf:
        return ("maybe" if any(_stamp_job_matches(r, targets) for _k, r in over)
                else None)
    here = [(k, r) for k, r in over if not _wf_conflict(pole_wf, str(r.get("path") or ""))]
    for kind, r in here:
        if _stamp_job_matches(r, targets):
            return kind
    if any(not _wf_conflict(pole_wf, str(r.get("path") or ""))
           and _stamp_job_matches(r, targets) for r in _rows("sequential_jobs")):
        return None
    return "maybe" if here else None


_NO_STEP_MEASURED_REASON = "no_step_measured_in_sample"


def _omitted_steps_note(pole: dict[str, Any]) -> str | None:
    def _n(key: str) -> int:
        v = pole.get(key)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) \
            and v > 0 else 0
    sk, un, tr = _n("skipped_steps"), _n("unmeasured_steps"), _n("trimmed_steps")
    pm = _n("partially_measured_steps")
    if pole.get("step_decomposition_reason") == _NO_STEP_MEASURED_REASON:
        return f"No step could be measured: {sk} skipped, {un} with no usable time."
    parts: list[str] = []
    if sk:
        parts.append(f"{sk} declared step(s) skipped on every sampled run")
    if un:
        parts.append(f"{un} with no usable time" if parts
                     else f"{un} declared step(s) with no usable time")
    out: list[str] = []
    if parts:
        out.append(" and ".join(parts) + " are not timed here")
    if pm:
        out.append(f"{pm} step(s) were timed in some sampled runs and skipped "
                   "or untimeable in others")
    if tr:
        out.append(f"{tr} step(s) ran past the job's end in some run and are timed only "
                   "up to it")
    return "(" + "; ".join(out) + ")" if out else None


def _pole_waterfall(pole: dict[str, Any], leaf: dict[str, Any] | None,
                    timeline: dict[str, Any] | None = None,
                    *args: Any, **kwargs: Any) -> list[str]:
    non_pr = _as_dict(pole.get("non_pr_step_drill"))
    if non_pr:
        events = ", ".join(_fence_safe(event) for event in non_pr["events"])
        lines = [f"Level 2 - Step breakdown from non-PR runs ({events}).",
                 "The gate's headline still uses sampled PR check-runs.", ""]
        lines += [
            f"- {_fence_safe(step['step'])}: {_clock(_num(step['p50_s']))} median"
            for step in non_pr["steps"]
        ]
        note = _omitted_steps_note(non_pr)
        return lines + (["", note] if note else [])
    note = _omitted_steps_note(pole)
    if (pole.get("step_decomposition_reason") == _NO_STEP_MEASURED_REASON
            and not pole.get("steps") and not pole.get("job_timing_unavailable")
            and not ((timeline or {}).get("steps"))):
        return ([note] if note else []) + _pole_waterfall_body(
            pole, leaf, timeline, *args, steps_dropped=True, **kwargs)
    lines = _pole_waterfall_body(pole, leaf, timeline, *args, **kwargs)
    if note and not pole.get("job_timing_unavailable"):
        lines += ["", note]
    return lines


def _pole_waterfall_body(pole: dict[str, Any], leaf: dict[str, Any] | None,
                         timeline: dict[str, Any] | None = None,
                    log_present: bool = False,
                    analysis_present: bool = False,
                    structural_present: bool = False,
                    data_driven_present: bool = False,
                    data_driven_on_path: bool = True,
                     data_driven_patterns: "tuple[str, ...] | list[str]" = (),
                     opt79_present: bool = False,
                     opt82_present: bool = False,
                     opt123_present: bool = False,
                     offcategory_present: bool = False,
                     steps_overlap: "str | None" = None,
                     steps_dropped: bool = False,
                     generic_structural: "tuple[str, ...]" = ()) -> list[str]:
    _gen = ", ".join(generic_structural)
    _gap_filled_note = (
        f"(only the generic structural pattern {_gen} matched this pole, and it names no "
        "cause inside the job - see the **LLM root-cause analysis** below, which reads the "
        "captured log directly.)" if _gen else
        "(no catalog pattern matched this job's log - see the **LLM root-cause analysis** "
        "below, which reads the captured log directly.)")
    _gap_open_note = (
        "(captured this job's log but matched no known root-cause pattern"
        + (f" (only the generic structural pattern {_gen} below matched, and it names no "
           "cause inside the job)" if _gen else "")
        + " — no drill-down available; this is a coverage gap, not a clean job. The "
        "detector set may need extending for this stack.)")
    if _cache_path_leaf(pole.get("cache_path_sample")) is not None:
        _gap_open_note = _gap_open_note[:-1] + (" The cache save-path observation (OPT101) "
                                                "below is uncredited and does not explain it.)")
    _dd_where_wf = _dd_where(data_driven_patterns, entry=True)
    _dd_tail = ("flagged as sitting ON the critical path.)" if data_driven_on_path
                else "flagged as opt-in / rare — its fix helps the minority of PRs that run "
                     "it, not the typical merge path.)")
    wf_base = _wf_base(pole.get("workflow_file", ""))
    steps = sorted((pole.get("steps") or []),
                   key=lambda s: -(_num(s.get("p50_s")) or 0.0))
    step_total = sum(_num(s.get("p50_s")) or 0.0 for s in steps)
    job_total = _num(pole.get("p50_s")) or step_total
    if pole.get("job_timing_unavailable"):
        reason = str(pole.get("job_timing_unavailable") or "").strip()
        return [
            "Level 2 - workflow-job drill withheld for this PR check-run gate.",
            "",
            f"- The check-run P50 is {_clock(job_total)} across sampled PRs.",
            "- Developer-facing workflow job timing was unavailable, so ci-speedup did "
            "not borrow push/schedule step timings for this pole.",
            *( [f"- {reason}"] if reason else [] ),
            "- Re-run after a pull_request, pull_request_target, or merge_group job "
            "sample exists to capture the dominant step before optimizing."
        ]
    dom_p50 = _num(pole.get("dominant_p50_s")) or (
        _num(steps[0].get("p50_s")) if steps else 0.0) or 0.0
    dom = _fence_safe(str(pole.get("dominant_step")
                          or (steps[0].get("step", "step") if steps else "step")))
    dom_dur = _clock(dom_p50)
    dom_pct = round(100 * dom_p50 / step_total) if step_total else 0
    deeper = leaf["deeper"] if leaf else None

    tl_steps = (timeline or {}).get("steps") or []
    if tl_steps:
        tl_dur = _num(timeline.get("job_dur_s")) or sum(
            (_num(s.get("start_s")) or 0.0) + (_num(s.get("dur_s")) or 0.0)
            for s in tl_steps[-1:]) or 1.0
        has_drill = bool(deeper)
        dom_idx = _dom_index(tl_steps, dom) if has_drill else -1
        kept, kept_dom, collapsed = _collapse_timeline(tl_steps, dom_idx, tl_dur)
        _bi = pole.get("bimodal")
        _rep2 = ("a representative of its slow mode" if (isinstance(_bi, dict)
                 and _num(_bi.get("high_p50_s"))) else "the run closest to the typical "
                 "(P50) time")
        _steps_phrase = ("its **steps** (not checks) run one after another"
                         if _check_step_collision(pole, timeline)[0]
                         else "its steps run **one after another**")
        if steps_overlap:
            _steps_noun = ("its **steps** (not checks)"
                           if _check_step_collision(pole, timeline)[0] else "its steps")
            lines = [
                f"Level 2 — inside that one job, {_steps_noun} on this run - {_rep2} "
                f"(← {_mmss(0)} job start … {_mmss(tl_dur)} → ; `░` = time already "
                f"elapsed, `█` = the step running; job wall **{_clock(tl_dur)}**). "
                f"{_STEPS_OVERLAP_CLAUSE.get(steps_overlap, _STEPS_OVERLAP_CLAUSE['maybe'])}:",
                ""]
        else:
            lines = [
                f"Level 2 — inside that one job, {_steps_phrase} "
                f"(← {_mmss(0)} job start … {_mmss(tl_dur)} → ; `░` = time already elapsed, "
                f"`█` = the step running) and sum to the job's **{_clock(tl_dur)}** wall "
                f"time on this run - {_rep2}. Because "
                "they're sequential, time cut from any step comes straight off the job's "
                "wall-clock (and off the merge wait, down to the next concurrent check):", ""]
        check_p50 = _num(pole.get("p50_s")) or 0.0
        if check_p50 and tl_dur - check_p50 > max(20.0, 0.08 * check_p50):
            lines += [f"({_clock(check_p50)} is this check's **P50 across "
                      f"PRs** (the check-gate clock); this is **one representative run** whose job wall is "
                      f"{_clock(tl_dur)} — they differ from run-to-run variance and "
                      "because the job clock includes setup/teardown the check-gate "
                      "excludes.)", ""]
        _emit_gantt(lines, kept, tl_dur, kept_dom, has_next=has_drill)
        if collapsed:
            thr = max(2.0, 0.015 * (_num(tl_dur) or 0.0))
            note = (f"   (+{collapsed} setup/cleanup steps of {_clock(thr)} or less "
                    "not shown)")
            lines.append(f"{note:<{_CORELEN}}  │" if has_drill else note)
        if has_drill and 0 <= dom_idx < len(tl_steps):
            lines.append("   ┌" + "─" * (_MARKCOL - 4) + "┘")
            dom_real = _num(tl_steps[dom_idx].get("dur_s")) or 0.0
            lines += ["", f"   ▼ Level 3 — inside `{_lbl(dom)}`: {leaf['unit_label']}",
                      ""]
            for i, lvl in enumerate(deeper):
                last = i == len(deeper) - 1
                scale = lvl.get("scale_to_secs")
                if scale is None and lvl.get("scale_to_step"):
                    scale = dom_real
                _emit_level(lines, lvl["rows"],
                            header_below=None if last else deeper[i + 1]["header"],
                            blocker_note=lvl["blocker_note"] if last else "",
                            pct_of=lvl.get("pct_of", ""), scale_to=scale)
        elif log_present and leaf is None and structural_present:
            lines += ["", "   (no log-level detector fired, but a **structural catalog "
                      "pattern** matched this pole - see the **structural root-cause** "
                      "below; the dominant step is the addressable lever.)"]
        elif log_present and leaf is None and data_driven_present:
            lines += ["", "   (no log-level detector fired, but a measured **catalog "
                      "pattern** matched this pole - see " + _dd_where_wf + ", " + _dd_tail]
        elif log_present and leaf is None and opt79_present:
            lines += ["", "   (no log-level detector fired, but a measured **catalog "
                      "pattern** (OPT79, a cache that costs more than it saves) matched this "
                      "pole - see its **Measured cache cost** block below.)"]
        elif log_present and leaf is None and opt82_present:
            lines += ["", "   " + _OPT82_POLE_POINTER]
        elif log_present and leaf is None and opt123_present:
            lines += ["", "   " + _OPT123_POLE_POINTER]
        elif log_present and leaf is None and offcategory_present:
            lines += ["", "   " + _OFFCATEGORY_POLE_POINTER]
        elif log_present and leaf is None:
            lines += ["", "   " + (_gap_filled_note if analysis_present
                                   else _gap_open_note)]
        return lines

    TOP = 6
    rows2: list[tuple[str, float | None, str | None]] = [
        (str(s.get("step", "")), _num(s.get("p50_s")), None) for s in steps[:TOP]]
    tail = steps[TOP:]
    if tail:
        tail_sum = sum(_num(s.get("p50_s")) or 0.0 for s in tail)
        rows2.append((f"…{len(tail)} smaller steps (setup, cache, post, …)", tail_sum,
                      f"~{_clock(tail_sum)}"))
    gap = step_total and abs(step_total - job_total) > max(3.0, 0.04 * job_total)
    if steps_overlap:
        _clause = _STEPS_OVERLAP_CLAUSE.get(steps_overlap, _STEPS_OVERLAP_CLAUSE["maybe"])
        recon = "; " + _clause[0].lower() + _clause[1:]
    else:
        recon = (f" — each step's P50 is measured on its own, so they sum to "
                 f"~{_clock(step_total)} vs the job's own {_clock(job_total)} P50; "
                 "read the bars as proportions, not an exact sum" if gap else
                 "; they run in sequence and roughly add up to the job")
    lines = ([] if steps_dropped else
             [f"Where the job's ~{_clock(job_total)} goes - every step, slowest "
              f"first{recon}:", ""])
    if not deeper:
        if not steps_dropped:
            _emit_level(lines, rows2, header_below=None,
                        mark_idx=_dom_lead_idx(steps[:TOP],
                                               str(pole.get("dominant_category", ""))))
        if structural_present and leaf is None:
            lines += ["", "(no log-level detector fired, but a **structural catalog "
                      "pattern** matched this pole - see the **structural root-cause** "
                      "below; the dominant step is the addressable lever.)"]
        elif data_driven_present and leaf is None:
            lines += ["", "(no log-level detector fired, but a measured **catalog "
                      "pattern** matched this pole - see " + _dd_where_wf + ", " + _dd_tail]
        elif opt79_present and leaf is None:
            lines += ["", "(no log-level detector fired, but a measured **catalog "
                      "pattern** (OPT79, a cache that costs more than it saves) matched this "
                      "pole - see its **Measured cache cost** block below.)"]
        elif opt82_present and leaf is None:
            lines += ["", _OPT82_POLE_POINTER]
        elif opt123_present and leaf is None:
            lines += ["", _OPT123_POLE_POINTER]
        elif offcategory_present and leaf is None and log_present:
            lines += ["", _OFFCATEGORY_POLE_POINTER]
        elif not log_present:
            _target = "this job" if steps_dropped else f"`{dom}`"
            lines += ["", f"(no captured log for this job — run with `--log "
                      f"{wf_base.split('.')[0]}=<job log>` to drill into {_target}.)"]
        elif leaf is None and analysis_present:
            lines += ["", _gap_filled_note]
        elif leaf is None:
            lines += ["", _gap_open_note]
        return lines
    if steps_dropped:
        deeper = [dict(lvl) for lvl in deeper]
        for lvl in deeper:
            if lvl.get("scale_to_secs") is None and lvl.get("scale_to_step"):
                _lvl_no = str(lvl.get("header", "")).split(" — ", 1)[0] or "Level 4"
                lvl["header"] = (f"{_lvl_no} — each phase's share of the summed worker "
                                 "time; the step's own time is unknown (no step was "
                                 "measured), so the shares are shown without seconds")
                lvl["rows"] = [(lb, s, "") for lb, s, _d in lvl["rows"]]
        deeper[0]["header"] = f"Level 3 — inside this job's log: {leaf['unit_label']}"
        lines += ["", f"   ▼ {deeper[0]['header']}", ""]
    else:
        deeper[0]["header"] = f"Level 3 — inside `{_lbl(dom)}`: {leaf['unit_label']}"
        _emit_level(lines, rows2, header_below=deeper[0]["header"])
    for i, lvl in enumerate(deeper):
        last = i == len(deeper) - 1
        scale = lvl.get("scale_to_secs")
        if scale is None and lvl.get("scale_to_step"):
            scale = None if steps_dropped else dom_p50
        _emit_level(lines, lvl["rows"],
                    header_below=None if last else deeper[i + 1]["header"],
                    blocker_note=lvl["blocker_note"] if last else "",
                    pct_of=lvl.get("pct_of", ""), scale_to=scale)
    return lines


def _audit_links(timeline: dict[str, Any] | None, pole: dict[str, Any],
                 leaf: dict[str, Any] | None, run_url: str | None,
                 log_present: bool = True, analysis_present: bool = False,
                 catalog_covered: bool = False) -> list[str]:
    if not isinstance(timeline, dict):
        return []
    job_url = str(timeline.get("job_url") or "")
    run = str(run_url or timeline.get("run_url") or "")
    if not job_url and not run:
        return []
    rid = run.rstrip("/").rsplit("/", 1)[-1] if run else ""
    check = _clean_label(str(pole.get("check", "")))
    dom = str(pole.get("dominant_step") or "")
    cl = _clean_label(dom).lower()
    num = None
    for s in timeline.get("steps") or []:
        nm = _clean_label(str(s.get("name", ""))).lower()
        if cl and (nm == cl or cl in nm) and s.get("number") is not None:
            num = s.get("number")
            break
    parts: list[str] = []
    if rid and run:
        parts.append(f"run [{rid}]({run})")
    if job_url:
        parts.append(f"[the `{_lbl(check)}` job]({job_url})")
    if job_url and num is not None:
        parts.append(f"[the `{_lbl(dom)}` step]({job_url}#step:{num}:1)")
    if not parts:
        return []
    terms = [f"`{t}`" for t in ((leaf or {}).get("search") or []) if t]
    if terms:
        how = (" — GitHub anchors to the step, not a log line, so **expand the step** "
               "and search (Ctrl-F) for " + " and ".join(terms)
               + " (the bars above are plain-English labels for these log lines).")
    elif leaf is not None:
        how = " — open the step and search for the **🔬 Evidence** lines below."
    elif analysis_present:
        how = (" — open the step and search for the verbatim lines the **LLM root-cause "
               "analysis** below quotes.")
    elif catalog_covered:
        how = (" — open the step to inspect its log directly (the catalog pattern that "
               "matched this pole is not read from this log, so there is no specific log "
               "line to search for).")
    elif not log_present:
        how = (" — open the step to inspect its log directly (no job log was captured for "
               "this run, so there is no specific callout to search for).")
    else:
        how = (" — open the step to inspect its log directly (no known root-cause "
               "pattern matched, so there is no specific callout to search for).")
    return ["**🔗 Audit:** " + " → ".join(parts) + how, ""]


_RUN_LIST_SKIP_DETECTORS = frozenset(
    {"OPT35", "OPT36", "OPT46", "OPT47", "OPT57", "OPT64"})


def _detectors_skipped_lines(doc: dict[str, Any]) -> list[str]:
    ds = doc.get("data_sources") or {}
    skipped = ds.get("detectors_skipped")
    if not isinstance(skipped, list) or not skipped:
        return []
    out: list[str] = []
    for entry in skipped:
        if not isinstance(entry, dict):
            continue
        wf = str(entry.get("workflow") or "")
        dets = [str(d) for d in (entry.get("detectors") or [])]
        if not wf or not dets:
            continue
        reason = str(entry.get("reason") or "its run list could not be fetched")
        if _RUN_LIST_SKIP_DETECTORS.intersection(dets):
            unmeasured = ("re-run waste, superseded runs, double-triggers and "
                          "schedule burn on this workflow are unmeasured here")
        else:
            unmeasured = ("whatever these detectors would have found on this "
                          "workflow is unmeasured here")
        out.append(
            f"> - ⚠️ **`{_wf_base(wf)}`: {'/'.join(dets)} did not run.** These detectors "
            f"were NOT evaluated for this workflow — {reason}. Their absence from this "
            f"report is **UNKNOWN, not clean**: {unmeasured}, not measured-at-zero.")
    return out


def _yaml_skew_lines(doc: dict[str, Any]) -> list[str]:
    ds = doc.get("data_sources") or {}
    skew = ds.get("workflow_yaml_skew")
    if not isinstance(skew, dict) or not skew.get("reason"):
        return []
    return [f"> - ⚠️ **Workflow YAML / run-sample branch skew:** {skew['reason']}. The "
            "detectors parsed the checkout's YAML, while every timing comes from runs "
            "of the default branch — so a trigger, matrix or timeout changed since this "
            "checkout is measured but not parsed (or parsed but not measured). Re-run "
            "from a current default-branch checkout if that matters here."]


def _parse_capture_time(value: str) -> tuple[datetime, bool] | None:
    text = str(value or "").strip()
    if not text:
        return None
    date_only = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed, date_only


def _capture_relation(captured_at: str, scanned_at: str) -> str:
    cap, scan = _parse_capture_time(captured_at), _parse_capture_time(scanned_at)
    if cap is None or scan is None:
        return ""
    (c, c_date), (s, s_date) = cap, scan
    if c_date or s_date:
        cd, sd = c.astimezone(timezone.utc).date(), s.astimezone(timezone.utc).date()
        if cd == sd:
            return "the same day as"
        return "newer than" if cd > sd else "older than"
    if c == s:
        return "the same capture as"
    return "newer than" if c > s else "older than"


def _pr_sample_job_list_budget_line(doc: dict[str, Any]) -> str:
    cp = doc.get("pr_critical_path") or {}
    reads = cp.get("sample_job_list_reads")
    cap = cp.get("sample_job_list_read_cap")
    if not isinstance(reads, int) or not isinstance(cap, int):
        return ""
    cap_note = "; cap reached" if cp.get("sample_job_list_cap_hit") else ""
    return f"> - **PR-sample job-list reads:** {reads} of at most {cap}{cap_note}."


def _configured_empty_protection_line(doc: dict[str, Any]) -> str:
    if not (doc.get("required_checks_complete") is True
            and doc.get("required_checks_rulesets_read") is True
            and doc.get("required_checks_classic_read") is True
            and doc.get("required_checks") == []):
        return ""
    return (
        "> - **No required checks are configured** — the repository's readable "
        "ruleset and classic branch-protection configuration contains no required "
        "status checks, so 'gate' here means the **slowest check on a typical PR** "
        "(observed), not a merge requirement.")


def _gate_window_span(elapsed_s: float) -> str:
    days = elapsed_s / (24 * 60 * 60)
    return (f"{days * 24:.1f} hours" if days < 1
            else f"{math.floor(days * 10) / 10:.1f} days")


def _gate_sample_window_note(cp: dict[str, Any]) -> str:
    coverage = _as_dict(cp.get("gate_sample_coverage"))
    elapsed = _num(coverage.get("elapsed_s"))
    short_days = _num(coverage.get("short_window_days"))
    if elapsed is None or elapsed < 0 or not short_days:
        return ""
    if elapsed / (24 * 60 * 60) >= short_days:
        return ""
    return (" — ⚠️ **Short sample window:** the newest PR runs on the sampled commits "
            f"were triggered within {_gate_window_span(elapsed)} of one another, under "
            f"{_count_noun(int(short_days), 'day')}. The gate frequencies describe "
            "that window only.")


def _gate_check_sample_table(cp: dict[str, Any]) -> list[str]:
    if not cp.get("gate_sample_coverage"):
        return []
    total = cp.get("check_present_n_pr")
    minimum = cp.get("gate_min_count_for_ranking")
    if type(total) is not int or total <= 0 or type(minimum) is not int or minimum <= 0:
        return []
    eligible = []
    for check in cp.get("checks") or []:
        if check.get("required_reachable") is False:
            continue
        present = check.get("present_on")
        last = check.get("pole_n")
        if (type(present) is not int or type(last) is not int
                or not 0 <= last <= present <= total):
            continue
        eligible.append((check, present, last))
    if not eligible:
        return []
    eligible.sort(key=lambda row: -row[2])
    rows = []
    for check, present, last in eligible[:_GATE_COVERAGE_ROWS_CAP]:
        label = _flatten_cell(_clean_label(str(check.get("name") or "")))
        confidence = (f"low confidence: ran on fewer than {minimum} commits"
                      if present < minimum else "")
        rows.append(f"> | `{label}` | {last / total:.0%} ({last}/{total}) "
                    f"| {present}/{total} | {confidence} |")
    hidden = len(eligible) - len(rows)
    tail = ([f"> _+{_count_noun(hidden, 'more check')} not shown; "
             "each finished last no more often than the rows above._"]
            if hidden else [])
    return [">", "> | Check | Finishes last | Sampled PR commits that ran it | Coverage |",
            "> | --- | ---: | ---: | --- |", *rows, *([">"] + tail if tail else []), ">"]


def _provenance_block(doc: dict[str, Any], repo: str, captured_at: str) -> list[str]:
    ds = doc.get("data_sources") or {}
    cp = doc.get("pr_critical_path") or {}
    _pv_chs = cp.get("chain_summary") or {}
    _pv_modal = [str(m) for m in (_pv_chs.get("modal_chain") or [])]
    scanned = str(doc.get("scanned_at") or "")[:10]
    runs, jobs, wfs = ds.get("runs_sampled"), ds.get("jobs_sampled"), ds.get("workflows_analyzed")
    cutoff = ds.get("sampled_runs_created_before")
    spr, tgt = cp.get("sampled_pr_count"), cp.get("sample_target")
    complete = cp.get("sample_complete", True)
    fetched = cp.get("sample_fetched")
    fetch_failures = cp.get("sample_fetch_failures") or 0
    evaluated = fetched - fetch_failures if fetched else fetched
    out = ["> **Where this data comes from**", ">"]
    win = f", created ≤ {str(cutoff)[:10]}" if cutoff else " (latest runs at scan time)"
    out.append(f"> - **Critical path + step P50:** the committed ci-speedup "
               f"audit of `{repo}`, scanned **{scanned}** — P50 over "
               f"**{_count_noun(runs, 'run')} / {_count_noun(jobs, 'job')}** across "
               f"{_count_noun(wfs, 'workflow')}{win}.")

    def _ds_count(count_key: str, list_key: str) -> int:
        value = ds.get(count_key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        items = ds.get(list_key)
        return len(items) if isinstance(items, list) else 0

    calls = ds.get("gh_query_count")
    cost_s = (doc.get("timings") or {}).get("scripted_total_s")
    if calls:
        cost = f"**{calls} gh API call(s)**"
        if cost_s:
            cost += f" in ~{_clock(cost_s)}"
        errs = ds.get("gh_error_count") or 0
        if errs:
            cost += f" ({errs} failed — see the coverage note)"
        shallow = ds.get("shallow_runs")
        deep = _ds_count("deepened_workflows", "full_depth_workflows")
        cost_deep = _ds_count("cost_deepened_workflow_count", "cost_deepened_workflows")
        mx, capped = ds.get("max_runs"), ds.get("shallow_capped")
        cand = ds.get("pole_candidates") or 0
        converged = ds.get("deepen_converged") is not False
        if capped and (deep or cost_deep):
            how = f"adaptive sampling — a {shallow}-run shallow pass over every workflow"
            if deep:
                how += (f", then {deep} of {cand} PR-gating pole candidate(s) deepened "
                        f"to {mx} runs")
            elif cand:
                how += (f"; the rendered PR-gating poles fit within {shallow} runs "
                        "(full-depth, nothing to deepen)")
            else:
                how += "; no PR-gating pole workflow was deepened"
            if cost_deep:
                how += (f", plus {cost_deep} bill-pole workflow candidate(s) deepened "
                        f"to {mx} runs for the runner-minute source block")
            if deep and converged:
                how += (" (the gate, drill-set, and floor are full-depth; other "
                        "finding-level values may still rest on the shallow sample)")
            elif deep:
                how += (" (some PR-gating workflows were deepened, but convergence did "
                        "not prove the gate/floor full-depth)")
            else:
                how += " (wall-clock finding values still follow the shallow/deepened split)"
            if not converged:
                how += " — ⚠️ deepen did not fully converge; treat the ranking as a floor"
        elif capped and cand:
            how = (f"adaptive sampling — a {shallow}-run shallow pass; the rendered PR-gating "
                   f"poles fit within {shallow} runs (full-depth, nothing to deepen), while "
                   "other workflows stayed at the shallow sample")
        elif capped:
            how = (f"⚠️ a {shallow}-run shallow pass over every workflow; **none** ranked as "
                   f"a PR-gating pole, so nothing was deepened to {mx} — every P50 rests on "
                   "the shallow sample")
        else:
            how = "one jobs fetch per sampled run (fetched concurrently)"
        out.append(f"> - **Data-collection cost:** {cost} — {how}.")
    _unconsumed = ds.get("prefetch_unconsumed") or 0
    if _unconsumed:
        out.append(f"> - **⚠️ Prefetch drift:** {_unconsumed} gh response(s) were fetched "
                   "but never consumed — a fetch plan disagreed with its call site. The "
                   "measured data below is unaffected (the same calls were still made and "
                   "read), but the run paid for extra API calls; please report this.")
    _triaged = ds.get("triaged_fast_workflows") or []
    if _triaged:
        _shown = ", ".join(f"`{_wf_base(w)}`" for w in _triaged[:4])
        _more = f" +{len(_triaged) - 4} more" if len(_triaged) > 4 else ""
        out.append(f"> - **Fast workflows triaged (no job fetch):** {len(_triaged)} "
                   f"workflow(s) whose slowest sampled run finished under the long-pole "
                   f"floor — {_shown}{_more}. They can't hold the merge pole, so their "
                   "jobs weren't fetched (saving calls); their off-path hygiene/queue "
                   "figures are run-list-only, not job-level.")
    stop_reason_code = str(cp.get("sample_stop_reason") or (
        "target_met" if complete else "candidates_exhausted"))
    stop_reason = pr_sample_stop_reason_label(stop_reason_code)
    partial_commits = cp.get("sample_partial_count")
    distinct_days = cp.get("sample_distinct_days")
    min_distinct_days = cp.get("sample_min_distinct_days")
    unreliable = (
        (isinstance(partial_commits, int) and isinstance(spr, int)
         and pr_sample_is_mostly_partial(partial_commits, spr))
        or (isinstance(distinct_days, int)
            and isinstance(min_distinct_days, int)
            and distinct_days < min_distinct_days))
    heading = ("PR gate sample (ordering withheld)" if unreliable
               else "Which checks gate (the critical-path ordering)")
    overshoot = isinstance(spr, int) and isinstance(tgt, int) and spr > tgt
    sample_population = (f"{spr} PRs sampled (minimum target {tgt})" if overshoot
                         else f"{spr}/{tgt} sampled PRs")
    sample_status = (f"{spr} PRs sampled (minimum target {tgt})" if overshoot
                     else f"{spr} of {tgt} PRs sampled")
    gate = (f"> - **{heading}:** measured from **{sample_population}** — "
            f"**{sample_status}: {stop_reason}**")
    if unreliable:
        reasons = []
        if (isinstance(partial_commits, int) and isinstance(spr, int)
                and pr_sample_is_mostly_partial(partial_commits, spr)):
            reasons.append(f"{partial_commits}/{spr} sampled commits are partial")
        if (isinstance(distinct_days, int)
                and isinstance(min_distinct_days, int)
                and distinct_days < min_distinct_days):
            reasons.append(f"the sample spans only {distinct_days} distinct day(s)")
        gate += (" — ⚠️ **gate frequency and pole order are unreliable** because "
                 + " and ".join(reasons))
    if not complete:
        short_reasons = {
            "fetch_failures": "some candidate or check-run history was unreadable",
            "page_cap": "the bounded candidate-page walk stopped before reaching the target",
            "job_list_cap": "the bounded job-list read budget stopped before reaching the target",
            "era_door": "older PRs from a different workflow configuration were excluded",
            "candidates_exhausted": "the visible candidate history contained too few qualifying PRs",
            "required_suite_empty": "no commit ran every observable required check",
            "required_checks_unobservable": "the required checks were not present in Actions job lists",
        }
        gate += (f" — ⚠️ **short sample** ({short_reasons.get(stop_reason_code, 'the sample target was not reached')}), "
                 "so the gate ordering here is a floor, not the full picture")
    elif (evaluated and spr and evaluated >= spr * 3
          and not cp.get("required_suite_unsatisfiable")):
        gate += (f" — scanned **{evaluated} recent PRs** to find {spr} that ran the "
                 "full required suite, so it spans more PRs than the kept count alone "
                 "suggests")
    out.append(gate + ".")
    out.extend(_gate_check_sample_table(cp))
    if len(_pv_modal) >= 2:
        _pv_label = " → ".join(f"`{m}`" for m in _pv_modal)
        out.append(f"> - **Gate chain:** the headline gate is the {_pv_label} "
                   "chain (`needs:`-serialized — members' times ADD); the "
                   "report's per-check orderings rank individual checks by their "
                   "own time.")
    if fetch_failures:
        out.append(f"> - ⚠️ **{fetch_failures} PR check-run fetch(es) failed** "
                   "(coverage gap — a gh error/timeout or rate-limiting, more likely "
                   "on the deeper walk); those PRs are excluded from the gate sample, "
                   "not laundered into 'ran nothing / clean'.")
    jobs_ff = ds.get("jobs_fetch_failures") or 0
    if jobs_ff:
        out.append(f"> - ⚠️ **{jobs_ff} run job-timing fetch(es) failed** "
                   "(coverage gap — a gh error/timeout, more likely under the "
                   "concurrent per-run jobs sampling); those runs are excluded from "
                   "the level-1–2 P50 sample, not laundered into 'ran no jobs / clean'.")
    budget = _as_dict(ds.get("request_budget"))
    if budget.get("reduced"):
        out.append(f"> - **REST quota reduced the sample:** at most "
                   f"{budget.get('max_runs')} runs per workflow and "
                   f"{budget.get('pr_job_list_read_cap')} PR job-list reads "
                   f"within {budget.get('rest_request_budget')} reserved core requests.")
    out += _detectors_skipped_lines(doc)
    out += _yaml_skew_lines(doc)
    if cp.get("sample_stop_reason") == "required_suite_empty":
        out.append("> - ⚠️ **No complete observable required suite** — completed PR "
                   "commits were present, but no commit ran every observable required "
                   "check. The sample stays empty rather than falling back to unrelated "
                   "jobs while claiming required-suite scope.")
    elif cp.get("required_suite_unsatisfiable"):
        out.append("> - ⚠️ **No file-backed required gate** — the required checks were "
                   "read, but they were not observable in the sampled Actions job lists "
                   "(a CLA bot, enterprise CI, label-gated e2e, or mergeability gate), "
                   "so their per-commit presence and timing could not be established. The spine "
                   "is the measured **PR-floor** — the file-backed work a normal PR "
                   "runs — not the branch-protection gate.")
    elif _configured_empty_protection_line(doc):
        out.append(_configured_empty_protection_line(doc))
    elif cp.get("sample_job_list_scoped"):
        if cp.get("sample_partial_count"):
            out.append("> - ⚠️ **Required-suite coverage comes from run/job lists** — this "
                       "population excludes commits known to have skipped an observable "
                       "required check. Commits with failed job-list reads remain partial "
                       "and unverified rather than being called clean; the reliability "
                       "label above reflects their share. Required checks absent from all "
                       "job lists are named separately.")
        else:
            out.append("> - ⚠️ **Required-suite coverage comes from run/job lists** — this "
                       "representative population avoids one check-run request per commit, "
                       "and includes only completed PR commits where every observable "
                       "required check ran. Required checks absent from the job lists are "
                       "named separately and excluded from that suite test; gate frequency "
                       "is observed from the resulting scoped population.")
    elif cp.get("required_suite_scoped") is False:
        out.append("> - ⚠️ **Required checks were unreadable** (no admin / branch "
                   "protection 404), so 'gate' here means the **slowest check on a "
                   "typical PR** (observed), not a *confirmed required* check. Slow "
                   "checks that run on only a minority of PRs are shown as a footnote, "
                   "not the headline.")
    job_list_budget = _pr_sample_job_list_budget_line(doc)
    if job_list_budget:
        out.append(job_list_budget)
    dropped = cp.get("dropped_non_pr_checks") or []
    if dropped:
        shown = ", ".join(f"`{_clean_label(n)}`" for n in dropped[:4])
        more = f" +{len(dropped) - 4} more" if len(dropped) > 4 else ""
        out.append(f"> - **Excluded from the gate:** {len(dropped)} check(s) that run "
                   f"only on push/schedule (not PRs) - {shown}{more}. Their check-runs "
                   "ride along on sampled commits but the developer never waits on them "
                   "to merge.")
    dropped_nr = cp.get("dropped_non_required_checks") or []
    if ladder := cp.get("required_check_ladder"):
        named_late = {row["check"] for row in ladder.get("late_optional") or []}
        dropped_nr = [name for name in dropped_nr if name not in named_late]
    if dropped_nr:
        shown = ", ".join(f"`{_clean_label(n)}`" for n in dropped_nr[:4])
        more = f" +{len(dropped_nr) - 4} more" if len(dropped_nr) > 4 else ""
        out.append(f"> - **Narrowed to merge-blocking checks:** {len(dropped_nr)} "
                   f"non-required check(s) excluded from the critical path - {shown}"
                   f"{more}. They run on PRs but aren't required and nothing required "
                   "`needs:` them, so speeding them moves no time-to-merge (they remain "
                   "in the findings JSON + any off-path hygiene).")
    timed = _as_dict(_as_dict(doc.get("pr_lifecycle")).get("outside_actions")).get("names") or []
    unobs = [n for n in cp.get("required_checks_unobservable") or [] if n not in timed]
    if unobs:
        shown = ", ".join(f"`{_clean_label(n)}`" for n in unobs[:4])
        more = f" +{len(unobs) - 4} more" if len(unobs) > 4 else ""
        out.append(f"> - ⚠️ **Status-only required check(s) excluded from the suite test:** "
                   f"{shown}{more} — absent from the sampled Actions job lists (for example "
                   "a GitHub-App commit status or external gate), so this bounded job-list "
                   "sample cannot establish their per-commit presence or timing. The "
                   "gate was measured on the **observable** required subset; these aren't on "
                   "the critical path and aren't confirmed satisfied here, just unmeasurable.")
    repo_pub = cp.get("required_checks_repo_published") or []
    if repo_pub:
        shown = ", ".join(f"`{_clean_label(n)}`" for n in repo_pub[:4])
        more = f" +{len(repo_pub) - 4} more" if len(repo_pub) > 4 else ""
        out.append(f"> - ⚠️ **Required status posted by this repo's own workflow:** "
                   f"{shown}{more} — a workflow here publishes it as a commit status, so it "
                   "is not an outside gate, but which checks it waits on isn't traced. The "
                   "gate shown in this report is the slowest check on a typical PR (a best "
                   "guess), and no "
                   "check is labelled non-required on its account.")
    if captured_at:
        relation = _capture_relation(captured_at, str(doc.get("scanned_at") or ""))
        relation = f" ({relation} the critical-path audit above)" if relation else ""
        out.append(f"> - **Step internals + cross-run checks (the per-pole drill-downs):** the "
                   f"pole jobs' raw logs, fetched **{captured_at}**{relation}. Each "
                   "drill-down is **one representative "
                   "run** of that job - the one closest to its typical time (for a "
                   "bimodal job, a representative of the slow mode the drill explains), "
                   "linked + labelled per pole - and the **Cross-run check** validates "
                   "the load-bearing magnitude (median + range) across several runs.")
    out.append("")
    return out


def _median(xs: list[float]) -> float:
    s = sorted(xs)
    n = len(s)
    if not n:
        return 0.0
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _iqr(xs: list[float]) -> float:
    s = sorted(xs)
    n = len(s)
    if n < 4:
        return max(s) - min(s) if s else 0.0
    return _median(s[(n + 1) // 2:]) - _median(s[: n // 2])


def _bimodal_note(checks: list[dict[str, Any]], gate_p50: float | None = None,
                  slow_ranked_names: set[str] | None = None) -> list[str]:
    material = 0.5 * gate_p50 if gate_p50 else 0.0
    rows: list[tuple[str, float, float, float, float]] = []
    for c in checks:
        bi = c.get("bimodal")
        if not isinstance(bi, dict):
            continue
        lo, hi, frac = _num(bi.get("low_p50_s")), _num(bi.get("high_p50_s")), _num(bi.get("slow_frac"))
        p50 = _num(c.get("p50_s"))
        if not lo or not hi or not frac or p50 is None:
            continue
        if p50 > (lo + hi) / 2:
            continue
        if hi < material:
            continue
        rows.append((_clean_label(str(c.get("name", ""))), p50, lo, hi, frac))
    if not rows:
        return []
    out = ["> **⚠️ Bimodal gates (P50 hides a frequent slow mode).** Contents rows "
           "display the slow mode when one of these checks is ranked there; checks outside "
           "Contents can otherwise be easy to miss:"]
    for name, p50, _lo, hi, frac in rows:
        if name in (slow_ranked_names or set()):
            out.append(
                f"> - `{name}` — Contents displays slow mode **~{_clock(hi)}**; P50 is "
                f"**{_clock(p50)}**. The slow mode occurs on ~{round(frac * 100)}% of PRs.")
        else:
            out.append(f"> - `{name}` — P50 only **{_clock(p50)}**, but **~{_clock(hi)}** on "
                       f"~{round(frac * 100)}% of PRs; on those it is among the slowest gates "
                       "(median-ranked low, so easy to miss).")
    out.append("")
    return out


def _match_key(d: dict[str, Any], wf_base: str, check: str = "") -> Any:
    wf_stem = wf_base.split(".")[0]
    exact = [v for k, v in d.items() if k == wf_stem]
    if exact:
        return exact[0]
    hay = (check + " " + wf_base).lower()
    cands = [(len(k), v) for k, v in d.items() if k and k.lower() in hay]
    return max(cands, key=lambda kv: kv[0])[1] if cands else None


_BIGGEST_LEVER = " - BIGGEST LEVER"
_CHURN_HINT = " (cache-key churn?)"
_CACHE_CONTEXT_MARKER = "<!-- ci-speedup:cache-context -->"

_CACHE_VERDICT_SENTENCE = {
    "cold": "The cache is cold across sampled runs — every run rebuilds, so this is a "
            "broad wall-clock lever.",
    "churn": "The miss rate is high across sampled runs, not just the drilled one — the "
             "cache key looks unstable (churn).",
    "miss-tail": "Most sampled PRs hit the cache; the miss cost falls on a cache-miss-heavy "
                 "minority — this helps those runs, not the typical warm run.",
    "mostly-warm": "The cache mostly HITS across sampled PRs — the drilled run is a "
                   "minority slow mode, so the cache is not the dominant lever here.",
    "insufficient": "Too few sampled runs exposed a cache summary to judge the hit rate "
                    "across runs.",
}
_CACHE_CAVEAT = (
    "⚠ **Cache-context caveat:** this saving applies to cache-miss-heavy runs, not the "
    "typical warm-cache run — size and benchmark any fix on an upstream PR with the "
    "production cache warm, never from a fork or a cold clone.")


def _apply_cache_dist(leaf: dict[str, Any] | None,
                      cache_dist: dict[str, Any] | None) -> dict[str, Any] | None:
    if not leaf or not isinstance(cache_dist, dict):
        return leaf
    if leaf.get("fix_key") not in _CACHE_LEAF_KEYS:
        return leaf
    if leaf.get("fix_key") == "dependency-cache":
        recommendation = (cache_dist.get("recommendation", "check this")
                          if cache_dist.get("static_confirmed") else "check this")
        leaf["unit_label"] = "dependency cache: " + recommendation
        return leaf
    verdict = cache_dist.get("verdict")
    deeper = leaf.get("deeper") or []
    if verdict in ("cold", "churn"):
        if leaf.get("fix_key") == "install-lifecycle-build":
            for d in deeper:
                note = d.get("blocker_note")
                if note and _BIGGEST_LEVER.strip() not in note:
                    d["blocker_note"] = note + _BIGGEST_LEVER
        return leaf
    if verdict == "insufficient":
        for d in deeper:
            note = d.get("blocker_note")
            if not note:
                continue
            note = note.replace(_BIGGEST_LEVER, "").replace(_CHURN_HINT, "")
            note += (" - basis: a single sampled run's log; too few runs exposed a cache summary "
                     "to establish the cross-run hit rate, so this may not be the typical run")
            d["blocker_note"] = note
        return leaf
    if verdict in ("miss-tail", "mostly-warm"):
        med = _num(_as_dict(cache_dist.get("pr")).get("upstream_median"))
        for d in deeper:
            note = d.get("blocker_note")
            if not note:
                continue
            note = note.replace(_BIGGEST_LEVER, "").replace(_CHURN_HINT, "")
            if verdict == "mostly-warm":
                note += " - but the cache mostly HITS across sampled PRs"
                if med is not None:
                    note += f" (median miss {_pct_disp(med)})"
            else:
                note += " - drilled run is from the miss-heavy minority (see cache health below)"
            d["blocker_note"] = note
    return leaf


def _cache_health_block(cache_dist: dict[str, Any] | None) -> list[str]:
    if not isinstance(cache_dist, dict):
        return []
    verdict = cache_dist.get("verdict")
    if verdict in (None, "insufficient"):
        return []   # nothing measured to disclose; leaf framing was left unchanged
    pr = _as_dict(cache_dist.get("pr"))
    out = ["**🗃️ Cache health across runs/events**", ""]
    med = _num(pr.get("upstream_median"))
    rng = pr.get("upstream_range")
    up_n = pr.get("upstream_n")
    up_n = up_n if isinstance(up_n, int) else pr.get("n")
    no_summary_n = pr.get("no_summary_n") or 0
    fork_n = pr.get("fork_n") or 0
    pr_line = "- Pull requests: "
    if med is not None:
        pr_line += f"median miss **{_pct_disp(med)}**"
        if isinstance(rng, list) and len(rng) == 2:
            pr_line += f" (range {_pct_disp(_num(rng[0]) or 0.0)}–{_pct_disp(_num(rng[1]) or 0.0)})"
        pr_line += f" across {up_n} sampled run(s)"
    else:
        pr_line += "no upstream run exposed a cache summary"
    if fork_n:
        pr_line += (f"; {fork_n} fork-PR run(s) excluded from the median "
                    "(a fork PR gets no repo secrets and cannot restore an upstream branch's "
                    "own cache scope, so it can run colder than upstream)")
    if no_summary_n:
        pr_line += f"; {no_summary_n} run(s) exposed no cache summary"
    out.append(pr_line)
    push = cache_dist.get("push")
    if isinstance(push, dict):
        pmed = _num(push.get("median"))
        p_err = push.get("errors") or 0
        if pmed is not None:
            out.append(f"- Default branch (push): median miss **{_pct_disp(pmed)}** across "
                       f"{push.get('n')} probed run(s)")
        elif p_err:
            out.append(f"- Default branch (push): unknown — {p_err} log fetch(es) failed "
                       "(cache-on-main not measured)")
        else:
            out.append("- Default branch (push): probed runs exposed no cache summary")
    else:
        out.append(f"- Default branch (push): "
                   f"{cache_dist.get('push_reason') or 'no push runs sampled'}")
    tail = _as_dict(cache_dist.get("tail"))
    prev = _num(tail.get("prevalence_max"))
    if prev:
        out.append(f"- Miss-heavy runs are at most ~{prev * 100:.0f}% of qualifying PR "
                   "runs (duration-bound estimate)")
    out += ["", _CACHE_VERDICT_SENTENCE.get(verdict, "")]
    if verdict in ("miss-tail", "mostly-warm"):
        out += ["", _CACHE_CAVEAT, "", _CACHE_CONTEXT_MARKER]
    out.append("")
    return out



_LEAF_STEP_CATEGORY: dict[str, str | frozenset[str]] = {
    "dependency-cache": "install",
    "cache-effective-path-mismatch": "install",
    "prisma-migrate-once": "test",
    "vitest-v8-coverage": "test",
    "vitest-isolate-pool": "test",
    "vitest-import-bound": "test",
    "vitest-jsdom-css-parse": "test",
    "pytest-startup-collection": "test",
    "pytest-startup-bound": "test",
    "playwright-parallel": "test",
    "pytest-no-xdist": "test",
    "per-invocation-startup": "test",
    "per-item-build-startup": "build",
    "per-item-scan-startup": "scan",
    "per-case-worker-pool-startup": "test",
    "test-isolated-serial": "test",
    "test-loop-serial": "test",
    "bun-workspace-queue": "test",
    "vendored-lib-build": "build",
    "emulated-image-compile": "build",
    "within-job-duplicate-test": "test",
    "within-job-duplicate-build": "build",
    "cargo-double-compile": frozenset({"build", "scan", "test"}),
    "cargo-test-shard": "test",
    "benchmark-serial-reruns": "test",
    "android-emulator-shard": "test",
    "gradle-test-parallelism": "test",
    "lighthouse-serial-audits": frozenset({"scan", "test"}),
    "runtime-ts-transpilation": frozenset({"scan", "test"}),
    "eslint-no-cache": "scan",
    "turbo-remote-cache": "build",
    "turbo-partial-cache": "build",
    "buildx-no-cache": "build",
    "install-lifecycle-build": "install",
}
_HIGH_RISK_LEAVES: dict[str, str] = {
    "vitest-isolate-pool": "a HIGH-risk change (OPT78, per-file test isolation)",
    "pytest-startup-collection": "an uncredited OPT78 startup observation",
}
_LEAF_DOMINANT_STEP_TOKEN: dict[str, "re.Pattern[str]"] = {
    "eslint-no-cache": re.compile(r"lint", re.IGNORECASE),
    "lighthouse-serial-audits": re.compile(r"lighthouse|lhci", re.IGNORECASE),
}
_LEAF_CROWN_MARKER = "<!-- ci-speedup:leaf-crown fix_key={fk} -->"
_OFFCATEGORY_MARKER = "<!-- ci-speedup:offcategory-leaf -->"


def _offcategory_leaf(leaf: dict[str, Any] | None, pole: dict[str, Any]) -> bool:
    if not leaf:
        return False
    fk = str(leaf.get("fix_key", ""))
    category = _LEAF_STEP_CATEGORY.get(fk)
    if category is None:
        return False
    categories = {category} if isinstance(category, str) else category
    dom_cat = pole.get("dominant_category")
    if not isinstance(dom_cat, str) or not dom_cat:
        return False
    if dom_cat not in categories:
        return True
    tok = _LEAF_DOMINANT_STEP_TOKEN.get(fk)
    if tok is not None:
        dom_step = str(pole.get("dominant_step") or "")
        if dom_step and not tok.search(dom_step):
            return True
    return False


def _demote_offcategory_leaf(
    leaf: dict[str, Any] | None, pole: dict[str, Any],
) -> "tuple[dict[str, Any] | None, dict[str, Any] | None]":
    if leaf is not None and leaf.get("fix_key") in {"dependency-cache", "cache-effective-path-mismatch"}:
        return None, leaf
    if leaf is not None and _offcategory_leaf(leaf, pole):
        return None, leaf
    return leaf, None


def _derive_pole_leaf(
    pole: dict[str, Any], owner_key: str | None, logs: dict[str, str],
    iso: dict[str, Any] | None = None,
    job_duration_s: float | None = None,
) -> "tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]":
    if pole.get("non_pr_step_drill"):
        return None, None, None
    log_text = logs.get(owner_key) if owner_key is not None else None
    leaf = (_parse_log(log_text, iso, job_duration_s=job_duration_s,
                       dominant_category=str(pole.get("dominant_category") or ""))
            if log_text else None)
    if (leaf is not None and leaf.get("fix_key") == "dependency-cache"
            and (pole.get("cache_dist") or {}).get("fix_key") != "dependency-cache"):
        leaf = None
    leaf = _apply_cache_dist(leaf, pole.get("cache_dist"))
    leaf, offcat_leaf = _demote_offcategory_leaf(leaf, pole)
    return log_text, leaf, offcat_leaf


def _offcategory_note_block(leaf: dict[str, Any], pole: dict[str, Any]) -> list[str]:
    dom_step = _fence_safe(str(pole.get("dominant_step") or "the dominant step"))
    dom_cat = str(pole.get("dominant_category") or "")
    fk = str(leaf.get("fix_key", ""))
    category = _LEAF_STEP_CATEGORY.get(fk, "")
    cat = category if isinstance(category, str) else "/".join(sorted(category))
    out = [_OFFCATEGORY_MARKER, "",
           "**🔎 Secondary observation — not the measured cause.** A log detector matched "
           f"`{fk}` (a `{cat}` fix) in this job's log, but the pole's measured dominant work "
           f"is the `{dom_step}` step (`{dom_cat}`), which this fix does not address — so it "
           "is not crowned as the cause and is not credited the pole's wall-clock ceiling. "
           "Address the dominant step above first, then treat this as a smaller, separate "
           "cleanup."]
    if fk == "cache-effective-path-mismatch":
        out[-1] = ("**OPT101: Cache and build use different directories - check this.** "
                   "The configured paths were absent at every sampled successful save attempt; "
                   "no savings credited. A wrong path that exists on the runner is not detected.")
    if fk == "dependency-cache":
        out[-1] = ("**🔎 Dependency cache — check this.** Restore outcomes alone do not "
                   "prove missing default-branch seeding. Only a matching OPT96 finding "
                   "with timed hit and miss samples can claim a saving; this observation "
                   "does not inherit the install step's wall-clock ceiling.")
    if fk in _HIGH_RISK_LEAVES:
        out[-1] = out[-1].replace(
            "then treat this as a smaller, separate cleanup.",
            f"and do not treat this as a quick cleanup: it is {_HIGH_RISK_LEAVES[fk]}, "
            "and applying it needs that pattern's guardrail and rollout (see the catalog).")
    if fk in {"pytest-startup-collection", "pytest-startup-bound"}:
        out += ["", _fence_safe(leaf["unit_label"]) + "."]
    ev = leaf.get("evidence") or []
    if ev:
        out += ["", *_evidence_fence(ev)]
    cf = str(leaf.get("config_fact") or "").strip()
    if cf:
        label = ("Cache configuration and sampled save evidence" if fk == "cache-effective-path-mismatch"
                 else "One fact read from the repo's config (not from the log)")
        out += ["", f"{label}: {cf}"]
    if fk == "cache-effective-path-mismatch":
        meta = _FIX_META[fk]
        out += ["", "#### 🤖 Prompt for your coding agent", "", "```text",
                "ci-speedup does NOT prescribe the fix.",
                "Pattern: OPT101 - Cache and build use different directories (uncredited).",
                _fence_safe(f"Where: {_wf_base(str(pole.get('workflow_file') or ''))} "
                            f"(job `{pole.get('job') or pole.get('check') or ''}`)."),
                meta["cause"], _fence_safe(str(leaf.get("config_fact", ""))), meta["look"],
                meta["constraints"], *meta["docs"], meta["deliver"],
                *_NO_WEAKENING_LINES, "", *_VERIFICATION_BAR_LINES, "```"]
    out.append("")
    return out


def _mag_line(mag: dict[str, Any] | None, leaf: dict[str, Any] | None) -> list[str]:
    if not mag or not isinstance(mag, dict):
        return []
    excluded = mag.get("replayed_result_logs_excluded")
    excluded_n = excluded if isinstance(excluded, int) and excluded > 0 else 0
    exclusion = (
        f"**Replayed-result exclusion:** {excluded_n} fetched sibling "
        f"log{'s were' if excluded_n != 1 else ' was'} left out of this cross-run "
        "magnitude baseline because most recognized test results were replayed from cache."
    ) if excluded_n else ""
    entries = [x for x in (mag.get("values") or []) if _num(x.get("value")) is not None]
    vals = [_num(x.get("value")) for x in entries]
    if len(vals) < 2:
        return [exclusion, ""] if exclusion else []
    unit = str(mag.get("unit", ""))
    fmt = (lambda x: f"{x:.0f}%") if unit == "%" else (lambda x: _clock(x))
    fmtm = ((lambda x: f"{x:.0f}%" if abs(x - round(x)) < 0.05 else f"{x:.1f}%")
            if unit == "%" else (lambda x: _clock(x)))
    n = len(vals)
    med, lo, hi = _median(vals), min(vals), max(vals)
    this = _num(mag.get("this_run"))
    label = str(mag.get("label", "the key magnitude"))
    centre = (f"median **{fmtm(med)}**" if n >= 5
              else f"**{fmt(this if this is not None else med)}** in the drilled run")
    outliers = sum(1 for v in vals if med and abs(v - med) > _MAG_WIDE_REL * med)
    if this is not None and this > 0 and med <= this * 0.01:
        verdict = ("the per-run samples did not line up with the drilled value, so this "
                   "magnitude is NOT cross-run validated")
        tail = ("⚠ Per-run samples below disagree with the drilled value — treat the "
                "magnitude as single-run until this resolves:")
        out = [f"**🔬 Cross-run check** — {label}: {centre}, {n} runs sampled, range "
               f"{fmt(lo)}–{fmt(hi)} ({verdict}). {tail}", ""]
        for x in entries:
            url = str(x.get("run_url", ""))
            rid = url.rstrip("/").rsplit("/", 1)[-1]
            tag = " — drilled above" if x.get("drilled") else ""
            if x.get("fork"):
                tag += " — fork PR (no repo secrets; can't reach upstream branch caches)"
            out.append(f"- [run {rid}]({url}) — {fmt(_num(x.get('value')))}{tag}")
        if exclusion:
            out += ["", exclusion]
        out.append("")
        return out
    if n >= 5:
        wide = (_iqr(vals) / med > _MAG_WIDE_REL) if med else False
        if wide:
            verdict = "a genuinely wide spread — the payoff varies run to run"
        elif outliers:
            plural = "s" if outliers != 1 else ""
            verdict = (f"{n - outliers} of {n} runs cluster near {fmtm(med)}; the "
                       f"{fmt(lo)}–{fmt(hi)} range comes from {outliers} outlier "
                       f"run{plural}, so the number is effectively stable")
        else:
            verdict = "a tight spread, so the number is stable across runs"
    else:
        wide = ((hi - lo) / med > _MAG_WIDE_REL) if med else False
        verdict = ("a tight spread, so the number is stable across runs" if not wide
                   else "a wide spread, so the payoff varies run to run")
    if mag.get("kind") == "step-wall":
        verdict = verdict.replace("the payoff varies run to run",
                                  "the step's wall time varies run to run (often "
                                  "cache- or retry-sensitive)")
        tail = "This is the dominant step's own wall time, measured per run:"
    else:
        tail = "The categorical cause is the same in every run:"
    out = [f"**🔬 Cross-run check** — {label}: {centre}, {n} runs sampled, range "
           f"{fmt(lo)}–{fmt(hi)} ({verdict}). {tail}", ""]
    for x in entries:
        url = str(x.get("run_url", ""))
        rid = url.rstrip("/").rsplit("/", 1)[-1]
        tag = " — drilled above" if x.get("drilled") else ""
        if x.get("fork"):
            tag += " — fork PR (no repo secrets; can't reach upstream branch caches)"
        out.append(f"- [run {rid}]({url}) — {fmt(_num(x.get('value')))}{tag}")
    if exclusion:
        out += ["", exclusion]
    out.append("")
    return out


def _select_render_poles(doc: dict[str, Any], poles: list[dict[str, Any]]) -> tuple[
        list[dict[str, Any]], list[dict[str, Any]]]:
    cp = doc.get("pr_critical_path") or {}
    checks = cp.get("checks") or []
    counts, present, n = _gate_counts(cp)
    if not n and checks and all(c.get("present_on") is not None for c in checks):
        denominator = int(cp.get("check_present_n_pr") or 0)
        if denominator:
            present = {str(c.get("name", "")): int(c.get("present_on") or 0)
                       for c in checks}
            n = denominator
    required = {str(c) for c in (doc.get("required_checks") or [])}
    reachability = {str(c.get("name", "")): c.get("required_reachable") for c in checks}
    frequencies = {str(c.get("name", "")): c.get("pole_n") for c in checks}
    have_frequencies = bool(frequencies) and all(v is not None for v in frequencies.values())

    def typical_name(name: str) -> bool:
        if reachability.get(name) is False:
            return False
        if name in required:
            return True
        if have_frequencies:
            return (int(cp.get("check_present_n_pr") or 0) < _RARE_PRESENCE_MIN_PR
                    or int(frequencies.get(name) or 0) >= _POLE_RECUR_FLOOR)
        return n < _RARE_PRESENCE_MIN_PR or present.get(name, 0) > n * _RARE_PRESENCE_FRAC

    def key(p):
        return str(p.get("check", "")), str(p.get("workflow_file") or "")

    def own_rank(p):
        name = key(p)[0]
        return n + 1 if name in required else counts.get(name, 0)

    file_poles = [p for p in poles if str(p.get("workflow_file") or "").endswith(
        (".yml", ".yaml")) and p.get("job")]
    upstream_rank: dict[tuple[str, str], int] = {}
    upstream_frequency: dict[tuple[str, str], int] = {}
    upstream_typical: set[tuple[str, str]] = set()
    for p in file_poles:
        shape = _agg_gate_shape(p, doc.get("workflow_job_graph"), list(checks))
        if shape:
            upstream = (_check_name(shape["slowest"]), str(
                shape["slowest"].get("workflow_file") or p.get("workflow_file") or ""))
            upstream_rank[upstream] = max(upstream_rank.get(upstream, 0), own_rank(p))
            if have_frequencies:
                upstream_frequency[upstream] = max(
                    upstream_frequency.get(upstream, 0),
                    int(frequencies.get(key(p)[0]) or 0))
            if typical_name(key(p)[0]):
                upstream_typical.add(upstream)

    def typical(p):
        return typical_name(key(p)[0]) or key(p) in upstream_typical

    def impact(p):
        return max(_num(p.get("p50_s")) or 0.0,
                   _num((p.get("bimodal") or {}).get("high_p50_s")) or 0.0)

    file_poles = sorted((p for p in file_poles if typical(p)), key=lambda p: (
        -max(own_rank(p), upstream_rank.get(key(p), 0)), -(_num(p.get("p50_s")) or 0.0))) + sorted(
            (p for p in file_poles if not typical(p)), key=lambda p: -(_num(p.get("p50_s")) or 0.0))
    matrices: list[dict[str, Any]] = []
    for p in file_poles:
        if not any(_same_matrix(key(p)[0], key(q)[0], key(p)[1], key(q)[1]) for q in matrices):
            matrices.append(p)
    if not matrices:
        return [], file_poles
    if have_frequencies:
        for p in matrices:
            inherited_counts = [
                count for upstream, count in upstream_frequency.items()
                if _same_matrix(key(p)[0], upstream[0], key(p)[1], upstream[1])
            ]
            inherited_count = max(inherited_counts, default=0)
            count = max(int(frequencies.get(key(p)[0]) or 0),
                        inherited_count)
            p["_display_gate_count"] = count
            p["_upstream_gate_member"] = bool(inherited_counts)
            if reachability.get(key(p)[0]) is False:
                p["_pole_group"] = "unconfirmed"
            else:
                p["_pole_group"] = (
                    "holds-up" if (count >= _POLE_HOLDS_UP_MIN_COUNT
                                   or (n > 0 and count == n)) else "rare-last")
        holds_up = sorted((p for p in matrices if p["_pole_group"] == "holds-up"),
                          key=lambda p: -_pole_headline(p)[0])
        rare_last = sorted((p for p in matrices if p["_pole_group"] == "rare-last"),
                           key=lambda p: -_pole_headline(p)[0])
        unconfirmed = sorted((p for p in matrices if p["_pole_group"] == "unconfirmed"),
                             key=lambda p: -_pole_headline(p)[0])
        selected = [*holds_up, *rare_last, *unconfirmed]
        return selected[:_TOP_WORKFLOWS], file_poles
    typical_rest = sorted((p for p in matrices[1:] if typical(p)), key=lambda p: -impact(p))
    rare_rest = sorted((p for p in matrices[1:] if not typical(p)), key=lambda p: -impact(p))
    selected = [matrices[0], *typical_rest, *rare_rest]
    if any(p.get("required_reachable") is False for p in selected):
        selected = ([p for p in selected if p.get("required_reachable") is not False]
                    + [p for p in selected if p.get("required_reachable") is False])
    return selected[:_TOP_WORKFLOWS], file_poles


_POLE_BASIS_RULE = "finish_last_measured_p95_v1"


def _pole_percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    k = (len(v) - 1) * pct / 100.0
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def _finish_times(spans: dict[str, float],
                  offsets: "dict[str, float] | None") -> dict[str, float]:
    offs = offsets or {}
    timed = [offs[c] for c, v in spans.items() if c in offs and v > 0]
    base = min(timed, default=0.0)
    return {c: round(v + (offs[c] - base if c in offs and v > 0 else 0.0), 1)
            for c, v in spans.items()}


def _late_reruns(row: dict[str, Any]) -> set[str]:
    spans = row.get("spans_s") or {}
    offs = row.get("offsets_s") or {}
    retried = set(row.get("retried") or {})
    first_ends = [offs[c] + v for c, v in spans.items() if c not in retried and c in offs]
    if not retried or not first_ends:
        return set()
    last_end = max(first_ends)
    return {c for c in retried if c in spans and c in offs and offs[c] >= last_end}


def _pole_basis_winners(rows: list[dict[str, Any]]) -> list[list[str]]:
    late = [_late_reruns(row) for row in rows]
    by_check: dict[str, list[float]] = {}
    for row, drop in zip(rows, late):
        for c, v in (row.get("spans_s") or {}).items():
            if c not in drop:
                by_check.setdefault(c, []).append(float(v))
    p95 = {c: _pole_percentile(vals, 95) for c, vals in by_check.items()}
    out: list[list[str]] = []
    for row, drop in zip(rows, late):
        kept = {c: round(min(float(v), p95[c]), 1)
                for c, v in (row.get("spans_s") or {}).items() if c not in drop}
        if not kept:
            out.append([])
            continue
        fin = _finish_times(kept, row.get("offsets_s"))
        mx = max(fin.values())
        out.append([c for c in kept if fin[c] == mx])
    return out


def _pole_basis_of(cp: dict[str, Any]) -> "list[dict[str, Any]] | None":
    raw = cp.get("pole_basis")
    if not isinstance(raw, dict) or raw.get("rule") != _POLE_BASIS_RULE:
        return None
    rows = raw.get("per_pr")
    if not isinstance(rows, list):
        return None

    def _num(v: Any) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        spans = {str(k): float(v) for k, v in (row.get("spans_s") or {}).items()
                 if _num(v) and v > 0}
        if not spans:
            continue
        out.append({
            "spans_s": spans,
            "offsets_s": {str(k): float(v) for k, v in (row.get("offsets_s") or {}).items()
                          if _num(v) and v >= 0},
            "retried": {str(k): v for k, v in (row.get("retried") or {}).items()
                        if isinstance(v, int) and not isinstance(v, bool) and v > 1},
        })
    return out


def _gate_counts(cp: dict[str, Any]) -> tuple[dict[str, int], dict[str, int], int]:
    pole_count: dict[str, int] = {}
    present: dict[str, int] = {}
    basis = _pole_basis_of(cp)
    if basis is not None:
        for row, winners in zip(basis, _pole_basis_winners(basis)):
            for nm in row["spans_s"]:
                present[nm] = present.get(nm, 0) + 1
            if winners:
                pole_count[winners[0]] = pole_count.get(winners[0], 0) + 1
        return pole_count, present, len(basis)
    unconfirmed = {
        str(c.get("name", "")) for c in (cp.get("checks") or [])
        if isinstance(c, dict) and c.get("required_reachable") is False
    }
    n = 0
    for entry in cp.get("populations") or []:
        try:
            _share, cks = entry
            pos = [(str(nm), float(p)) for nm, p in cks
                   if float(p) > 0 and str(nm) not in unconfirmed]
        except (TypeError, ValueError):
            continue
        if not pos:
            continue
        n += 1
        for nm, _p in pos:
            present[nm] = present.get(nm, 0) + 1
        winner = max(pos, key=lambda kv: kv[1])[0]
        pole_count[winner] = pole_count.get(winner, 0) + 1
    if n == 0:
        checks = [row for row in (cp.get("checks") or []) if isinstance(row, dict)]
        denom = int(cp.get("check_present_n_pr") or 0)
        if denom and checks and all(row.get("pole_n") is not None for row in checks):
            pole_count = {
                str(row.get("name") or ""): int(row.get("pole_n") or 0)
                for row in checks
                if str(row.get("name") or "") not in unconfirmed
            }
            present = {
                str(row.get("name") or ""): int(row.get("present_on") or 0)
                for row in checks
                if str(row.get("name") or "") not in unconfirmed
            }
            n = denom
    return pole_count, present, n


def _population_typical_floor(cp: dict[str, Any]) -> float | None:
    maxima: list[float] = []
    for entry in cp.get("populations") or []:
        try:
            _share, cks = entry
            vals = [float(p) for _nm, p in cks if float(p) > 0]
        except (TypeError, ValueError):
            continue
        if vals:
            maxima.append(max(vals))
    if len(maxima) < _RARE_PRESENCE_MIN_PR:
        return None
    return _median(maxima)


def _toc_block(pole_wfs: list[dict[str, Any]], wf_gate: dict[str, int],
               npop: int, also_count: int | None = None,
               pr_floor: bool = False, queue_count: int = 0,
               queue_aggregate: bool = False,
               also_on_path: bool = False,
               runner_spine_count: int = 0,
               tier2_toc: "dict[str, Any] | None" = None,
               top_is_gate: bool = False) -> list[str]:
    if not pole_wfs:
        return []
    grouped = all(p.get("_pole_group") in {"holds-up", "rare-last", "unconfirmed"}
                  for p in pole_wfs)
    has_unconfirmed = any(p.get("required_reachable") is False for p in pole_wfs)
    all_confirmed_are_rare = (grouped and not any(
        p.get("_pole_group") == "holds-up" for p in pole_wfs))
    intro = ("the file-backed workflows that set your PR-floor (no file-backed required "
             "gate exists)" if pr_floor else
             "the measured PR checks, with unconfirmed merge blockers labelled explicitly"
             if has_unconfirmed else "the checks that gate your merge")
    if all_confirmed_are_rare and not pr_floor and not has_unconfirmed:
        intro = "measured conditional last-finishers, without calling a rare row a merge gate"
    heading = "Measured checks" if has_unconfirmed else "Critical path"
    lines = ["## 📋 Contents", "",
             f"**🐌 {heading}** — {intro}, each linking to its long-pole drill-down "
             "(waterfall → biggest lever → agent prompt):", ""]
    last_group = ""
    for i, p in enumerate(pole_wfs, 1):
        group = str(p.get("_pole_group") or "")
        if grouped and group != last_group:
            if last_group:
                lines.append("")
            if group == "holds-up":
                lines += [
                    "**Checks that hold up most PRs** - finished last on at least "
                    f"{_POLE_HOLDS_UP_MIN_COUNT} sampled PRs; longest first:", ""]
            elif group == "rare-last":
                lines += [
                    "**Long but rarely the last to finish** - finished last on fewer than "
                    f"{_POLE_HOLDS_UP_MIN_COUNT} sampled PRs; longest first, with why:", ""]
            else:
                lines += [
                    "**Could not confirm these checks block merging** - longest first; "
                    "kept visible without crowning one as the gate:", ""]
            last_group = group
        check = _lbl(_clean_label(str(p.get("check", ""))))
        head_s, _ = _pole_headline(p)
        dur = _clock(head_s)
        p50_dur = _clock(_num(p.get("p50_s")) or 0.0)
        gc = wf_gate.get(str(p.get("workflow_file", "")), 0)
        wf_base = _wf_base(p.get("workflow_file", ""))
        if p.get("required_reachable") is False:
            gates = " · could not confirm it blocks merging"
        elif p.get("_demoted_gate_framing"):
            gates = " · rarely the merge pole"
        elif gc and npop:
            gates = (f" · `{wf_base}` gates {gc}/{npop} PRs"
                     + str(p.get("_gate_frequency_suffix") or ""))
        else:
            gates = ""
        _gate_tag = " (the gate)" if (top_is_gate and i == 1) else ""
        if grouped and npop:
            own_count = int(p.get("_display_gate_count") or 0)
            frequency = f" · finishes last on {own_count}/{npop} PRs"
            if group == "rare-last":
                present = int(p.get("_present") or 0)
                reason = (
                    "feeds the terminal `needs:` gate"
                    if p.get("_upstream_gate_member") else
                    "runs in the measured `needs:` chain"
                    if p.get("_chain_member") else
                    "ran on few PRs" if present <= npop * _RARE_PRESENCE_FRAC else
                    "a slower check usually ran alongside")
                frequency += f" · {reason}"
            lead = (f"Slow mode {dur} (P50 {p50_dur})"
                    if abs(head_s - (_num(p.get("p50_s")) or 0.0)) > 0.5
                    else f"P50 {p50_dur}")
        else:
            frequency = ""
            lead = dur
        lines.append(f"{i}. {_severity_dot(head_s)} [{check}]"
                     f"(#pole-{i}) - {lead}{_gate_tag}{frequency}{gates}")
    lines.append("")
    if queue_count:
        qp = "s" if queue_count != 1 else ""
        lines += [f"**⏳ Pre-start wait** — {queue_count} job{qp} wait{'' if qp else 's'} "
                  "in queue before starting (developer wall-clock the spine above doesn't "
                  "capture): [see below](#pre-start-wait).", ""]
    elif queue_aggregate:
        lines += ["**⏳ Pre-start wait** — runner queue measured across sampled commits "
                  "(developer wall-clock before or between jobs): "
                  "[see below](#pre-start-wait).", ""]
    if tier2_toc and tier2_toc.get("rows"):
        spine_part = (f", backed by a {_spine_count_phrase(runner_spine_count, '-row cost spine')}"
                      if runner_spine_count else "")
        lines += [f"**💸 Runner-minute reductions** — ~{tier2_toc['total_min']} of "
                  f"measured, merge-safe runner-minute savings{spine_part}: "
                  "[section](#runner-minute-reductions).", ""]
        for idx, title, min_str in tier2_toc["rows"]:
            lines.append(f"{idx}. 🟢 [{title}](#r-{idx}) — {min_str}")
        if tier2_toc.get("overflow"):
            lines += ["", f"*… +{tier2_toc['overflow']} more (not shown; "
                          "kept in the findings JSON)*"]
        lines.append("")
    elif runner_spine_count:
        row_plural = "s" if min(runner_spine_count, _RUNNER_MINUTE_SPINE_CAP) != 1 else ""
        rows_phrase = _spine_count_phrase(runner_spine_count, f" workflow/job row{row_plural}")
        lines += [f"**Runner-minute cost spine** — {rows_phrase} showing where sampled "
                  "runner minutes go: "
                  "[see below](#runner-minute-reductions).", ""]
    if also_count:
        plural = "s" if also_count != 1 else ""
        if also_on_path:
            lines += [f"**🧹 Also noticed** — {also_count} finding{plural} (mostly off-path "
                      "runner-minute savings; **one or more flagged DO sit on the critical path** "
                      "and cut wall-clock): [see below](#also-noticed).", ""]
        else:
            lines += [f"**🧹 Also noticed** — {also_count} additional hygiene finding{plural} "
                      "kept outside the neutral runner-minute section (modeled/uncertified, "
                      "mostly ~0 wall-clock), below the critical path: "
                      "[see below](#also-noticed).", ""]
    return lines


_PARTIAL_MINOR_KINDS = frozenset({"sample_thinned"})
_PARTIAL_SEVERE_KINDS = frozenset({"workflow_missing", "collection_failed"})
_PARTIAL_NOT_MEASURED_KINDS = frozenset({"static_only", "gh_unavailable"})
_SAMPLE_GAP_KEYS = ("run_list_fetch_failures", "job_fetch_failures")


def _sample_gap_workflows(ds: dict[str, Any]) -> list[str]:
    out: set[str] = set()
    for k in _SAMPLE_GAP_KEYS:
        gaps = ds.get(k)
        if not isinstance(gaps, list):
            continue
        for g in gaps:
            if isinstance(g, dict) and g.get("workflow_file"):
                out.add(str(g["workflow_file"]))
    return sorted(out)


def _derived_partial_kind(ds: dict[str, Any]) -> str:
    if ds.get("auth_interrupted") is True:
        return "collection_failed"
    kind = ds.get("partial_kind")
    if kind:
        return str(kind)
    if _sample_gap_workflows(ds):
        return "workflow_missing"
    errs = ds.get("gh_error_count")
    if isinstance(errs, int) and not isinstance(errs, bool) and errs:
        return "sample_thinned"
    return ""


def _measurement_is_broken(ds: dict[str, Any]) -> bool:
    kind = _derived_partial_kind(ds)
    return bool(kind) and kind not in _PARTIAL_NOT_MEASURED_KINDS


def _coverage_note(ds: dict[str, Any]) -> str:
    reason = str(ds.get("partial_reason") or "").strip()
    errs = ds.get("gh_error_count")
    errs = errs if isinstance(errs, int) and not isinstance(errs, bool) else 0
    missing = _sample_gap_workflows(ds)
    if not reason and errs:
        reason = f"{errs} gh API call(s) failed during collection"
    if not reason:
        return ""
    kind = _derived_partial_kind(ds)
    unnamed = [w for w in missing if w not in reason]
    named_part = ""
    if unnamed:
        named_part = (" Workflows MISSING from the sample (their run-list fetch failed, "
                      "so they are absent, not empty): "
                      + ", ".join(f"`{w}`" for w in unnamed) + ".")
    if kind in _PARTIAL_MINOR_KINDS:
        return (f" **Note:** {reason}, so a few runs/jobs are absent from the sample - "
                "the P50s are over marginally fewer runs than the totals above."
                + named_part)
    if kind in _PARTIAL_SEVERE_KINDS:
        return (f" **⚠️ Partial coverage - this audit is INCOMPLETE.** {reason}."
                f"{named_part} Anything the sections above do not mention was not "
                "necessarily absent - it may simply never have been measured.")
    return f" **Note:** {str(reason).rstrip('.')}.{named_part}"


_OPT77_WITHHELD_DOC_KEY = "opt77_withheld_candidates"
_OPT79_WITHHELD_DOC_KEY = "opt79_withheld_candidates"
_OPT80_WITHHELD_DOC_KEY = "opt80_withheld_candidates"
_OPT81_WITHHELD_DOC_KEY = "opt81_withheld_candidates"
_OPT82_WITHHELD_DOC_KEY = "opt82_withheld_candidates"
_OPT83_WITHHELD_DOC_KEY = "opt83_withheld_candidates"
_OPT84_WITHHELD_DOC_KEY = "opt84_withheld_candidates"
_OPT84_STEP_VERDICTS_DOC_KEY = "opt84_step_verdicts"
_PARALLEL_STEPS_WITHHELD_DOC_KEY = "parallel_steps_withheld_candidates"
_OPT24_WITHHELD_DOC_KEY = "opt24_withheld_candidates"
class WithheldRow(NamedTuple):

    doc_key: str
    label: str      # the Data sources row's first cell
    noun: str       # what the count counts
    feeds: str      # the "Used for" cell
    entry_shape: Literal["job", "group", "step"]


_WITHHELD_ROWS: tuple[WithheldRow, ...] = (
    WithheldRow(_OPT79_WITHHELD_DOC_KEY, "cache hit/miss verdicts",
                "candidate cache(s)",
                "Why a candidate cache produced no finding and no uncredited line",
                "job"),
    WithheldRow(_OPT77_WITHHELD_DOC_KEY, "repeated-setup: held back",
                "candidate job group(s)",
                "Why a group of small jobs sharing one setup produced no finding",
                "group"),
    WithheldRow(_OPT80_WITHHELD_DOC_KEY, "checkout stall: held back",
                "candidate checkout(s)",
                "Why a checkout with a slow tail produced no finding",
                "job"),
    WithheldRow(_OPT81_WITHHELD_DOC_KEY, "runner class: held back",
                "candidate job(s)",
                "Why a job that ran on more than one runner label, or a long pole "
                "whose step timings could not be read, produced no runner-class "
                "finding",
                "job"),
    WithheldRow(_OPT82_WITHHELD_DOC_KEY, "type-aware lint: held back",
                "candidate lint job(s)",
                "Why a slow lint job with type-aware ESLint produced no finding",
                "job"),
    WithheldRow(_OPT83_WITHHELD_DOC_KEY, "independent steps: held back",
                "candidate long pole(s)",
                "Why a long pole whose compute steps run one after another produced "
                "no parallel-steps finding",
                "job"),
    WithheldRow(_OPT84_WITHHELD_DOC_KEY, "tool swap: held back",
                "candidate long pole step(s)",
                "Why a slow step on a long pole that may run a tool with a native "
                "drop-in produced no tool-swap finding",
                "step"),
    WithheldRow(_OPT24_WITHHELD_DOC_KEY, "test sharding: held back",
                "candidate test job(s)",
                "Why a long Go test job already split by matrix -run/-skip filters "
                "produced no sharding finding",
                "job"),
    WithheldRow(_PARALLEL_STEPS_WITHHELD_DOC_KEY, "parallel steps: held back",
                "candidate lever(s)",
                "Why a lever priced from step times on a job that runs steps side by "
                "side claims no saving",
                "job"),
)

_OPT77_WITHHOLD_PHRASES: dict[str, str] = {
    "no_yaml_jobs":
        "the workflow file could not be read, so which jobs depend on which was unknown",
    "needs_graph_undecidable":
        "which jobs wait on which could not be fully traced, so merging them "
        "could not be shown safe",
    "group_never_ran_complete_in_one_sampled_run":
        "the sampled runs never had every job in the group run together, so the "
        "saving could not be measured",
    "collapsing_the_whole_workflow_would_lengthen_the_merge_gate":
        "every job the workflow declares is in the group, so the group sets "
        "the pull-request wait itself, and collapsing it into one job would "
        "make that wait longer",
    "no_job_outside_the_group_runs_often_enough_to_measure_against":
        "other jobs exist, but none ran often enough in the sampled runs to show "
        "that merging these would not make the pipeline slower",
    "a_job_the_workflow_file_does_not_declare_ran_with_the_group":
        "every job the workflow file declares is in the group, but the sampled "
        "runs also carried a job it does not declare, so what would be left "
        "after merging could not be established",
}
_OPT80_WITHHOLD_PHRASES: dict[str, str] = {
    "fewer_than_the_minimum_tail_runs":
        "too few slow checkouts in the sampled runs to tell a stall from a one-off",
    "retry_configuration_could_not_be_read":
        "the checkout's retry and timeout settings could not be read from the workflow",
    "tail_run_has_no_log_to_fetch":
        "the slow runs had no log to read (still running or skipped)",
    "tail_run_step_window_unreadable":
        "the slow runs' checkout step times could not be read, so their logs "
        "could not be checked",
    "tail_run_log_unavailable":
        "the slow runs' logs could not be retrieved (most likely expired)",
    "log_carries_no_parseable_timestamps":
        "the slow runs' logs carry no timestamps, so a pause could not be measured",
    "log_lines_without_timestamps":
        "too much of the slow runs' logs lacks timestamps to trust a pause measurement",
    "progress_lines_all_outside_step_window":
        "the slow runs' logs show fetch progress only outside the checkout "
        "step's own time window",
    "log_carries_no_progress_vocabulary":
        "the slow runs' logs show no fetch progress lines (most likely because "
        "progress output is switched off)",
    "quoted_progress_line_is_credential_shaped":
        "the only log evidence looked like a credential and was discarded",
    "no_tail_run_log_was_probed":
        "no slow run's log was read",
    "tail_run_past_the_log_probe_budget":
        "there were more slow runs than the audit reads logs for, and the rest "
        "were never read",
}
_OPT81_WITHHOLD_PHRASES: dict[str, str] = {
    "runner_label_not_classifiable_by_size":
        "a runner label could not be classified by size (a self-hosted or custom "
        "label), so no runner-class comparison could be made",
    "fewer_than_min_samples_on_two_labels":
        "the job ran on more than one runner label, but not often enough on two "
        "of them to compare their medians",
    "more_than_two_qualifying_runner_labels":
        "the job ran often enough on three or more runner labels, so there is no "
        "single pair to compare",
    "step_lists_differ":
        "the job did not run the same steps on both runner labels, so it is not "
        "the same job on both",
    "not_interleaved":
        "the two labels ran in different periods (a runner switch), so the gap "
        "could come from code changes made in between, not the runner",
    "a2_dominant_step_unresolved":
        "the long pole's step timings could not be read, so whether its time is "
        "compute could not be established",
}
_OPT82_WITHHOLD_PHRASES: dict[str, str] = {
    "lint_step_uses_runtime_expression":
        "the lint step's command or working directory is only known when the "
        "workflow runs",
    "lint_delegated_to_unread_tool":
        "the lint step hands lint to another tool or action (such as turbo, nx, "
        "lerna, make, Next.js or a node script) whose own configuration this "
        "audit did not read",
    "package_json_unreadable":
        "the package.json that defines the lint step's script could not be read",
    "type_aware_lint_scan_missing":
        "the repository scan behind this report carries no ESLint config read, "
        "so whether lint builds the type graph is unknown",
    "eslint_config_walk_incomplete":
        "the audit stopped reading the repository's folders before the lint "
        "job's directory, so a nearer ESLint config may have been missed",
    "eslint_config_lookup_ambiguous":
        "a nested ESLint config below the lint job's directory may apply, "
        "depending on the ESLint version",
    "shared_config_unfollowable":
        "the lint config extends a package this audit did not read",
    "config_import_unfollowed":
        "the ESLint config imports a local file this audit could not read",
    "type_aware_rule_without_parser_setting":
        "the ESLint config turns on a type-aware rule but sets type-aware "
        "parsing somewhere this audit did not read",
    "lint_script_unresolvable":
        "the lint step runs a package script this audit could not trace to the "
        "command it runs",
    "lint_step_cd_untraceable":
        "the lint step changes directory (`cd`) to a place this audit could not "
        "follow, so which ESLint config applies is unknown",
    "type_aware_config_reader_failed":
        "the ESLint config reader failed, so whether lint builds the type graph "
        "is unknown",
    "no_eslint_config_found":
        "no ESLint config was found for the lint job's directory, so whether it "
        "builds the type graph is unknown",
    "eslint_config_unreadable":
        "an ESLint config the lint job uses could not be read",
    "type_aware_setting_unresolvable":
        "the ESLint config sets type-aware parsing from a value only known when "
        "it runs",
    "rule_setting_unresolvable":
        "the ESLint config sets a type-aware rule from a value only known when "
        "it runs",
    "no_enumerable_type_aware_rule":
        "type-aware parsing is on, but no type-aware rule could be named from "
        "the config",
}
_OPT83_WITHHOLD_PHRASES: dict[str, str] = {
    "pole_step_timings_unavailable":
        "the long pole's per-step timings could not be read, so which steps "
        "run one after another is unknown",
    "workflow_yaml_unavailable":
        "the long pole's workflow file could not be read, so whether its steps "
        "depend on each other is unknown",
    "pole_job_not_matched_in_yaml":
        "the long pole could not be matched to one job in its workflow file",
    "job_has_an_unreadable_parallel_group":
        "some of the job's steps sit in a parallel step group that could not be "
        "read, so whether the steps depend on each other could not be told",
    "pole_step_entries_unreadable":
        "the long pole's per-step records could not be read (a step with no "
        "name or category, or one name twice), so which steps qualify is unknown",
    "pole_workflow_ambiguous":
        "the long pole's check is produced by more than one workflow file, so "
        "which file's steps ran is unknown",
    "measured_step_not_matched_in_yaml":
        "a qualifying step could not be matched to exactly one step in the "
        "workflow file, so the steps' order is unknown",
    "background_is_an_expression":
        "a step up to the last of them sets `background:` with an expression, so "
        "whether it runs alongside them is only known when the workflow runs",
    "step_uses_runtime_expression":
        "a step's command, settings or working directory is only known when "
        "the workflow runs",
    "siblings_share_a_cache_or_artifact":
        "two of the steps use the same cache or artifact",
    "sibling_is_an_action":
        "one of the steps is an action whose effects (files, environment, "
        "outputs) this audit did not read",
    "candidate_publishes_deploys_or_uploads":
        "a step publishes, deploys or uploads, which relies on the steps beside "
        "it having passed first",
    "sibling_reads_another_siblings_output":
        "one step reads another step's outputs, so they must run in order",
    "sibling_writes_env_output_or_path":
        "a step writes GITHUB_ENV, GITHUB_OUTPUT or GITHUB_PATH that a later step "
        "could read",
    "step_changes_directory":
        "a step changes directory, so which files it touches could not be told",
    "siblings_share_a_build_tree":
        "a step builds into the same directory another step works in, so one "
        "may read what the other writes",
    "step_condition_depends_on_order":
        "a step carries an `if:` condition, whose outcome can depend on the "
        "steps before it",
    "candidate_has_continue_on_error":
        "a step is allowed to fail (`continue-on-error`), which changes what a "
        "failing step does to the job once the steps run side by side",
    "siblings_share_tool_state":
        "the steps share a service container, the Docker daemon, or one tool's "
        "output folder or coverage file, so they could collide",
    "candidate_runs_an_install":
        "a step installs dependencies, which the other steps read while it "
        "writes them",
    "job_starts_a_container_or_background_server":
        "the job starts a container or a background server that the steps "
        "would all use at once",
    "separate_job_matrix_job":
        "the steps cannot share one runner, and the job is a matrix, so a sibling "
        "job would repeat its setup in every cell and its added cost per run could "
        "not be stated",
    "separate_job_later_step_may_read_moved_output":
        "the steps cannot share one runner, and a later step or a job output may "
        "read what a moved step writes, so moving it to its own job could drop "
        "that check",
    "separate_job_prerequisite_unclassified":
        "the steps cannot share one runner, and a step before them is not setup, "
        "checkout or install, so what a sibling job would have to repeat is "
        "unmeasured",
}
_OPT84_WITHHOLD_PHRASES: dict[str, str] = {
    "python_config_unreadable": "a Python config or requirements input could not be fully read",
    "pole_workflow_ambiguous":
        "the long pole's check is produced by more than one workflow file, so "
        "which file's step ran is unknown",
    "pole_step_entries_unreadable":
        "the long pole's per-step records could not be read (a step with no "
        "name or category, or one name twice), so which step is slow is unknown",
    "pole_step_timings_unavailable":
        "the long pole's per-step timings could not be read, so which step is "
        "slow is unknown",
    "workflow_yaml_unavailable":
        "the long pole's workflow file could not be read, so what the slow step "
        "runs is unknown",
    "pole_job_not_matched_in_yaml":
        "the pole's job could not be tied to one job in its workflow file (a job "
        "produced through a reusable workflow call, or a matrix job whose name is "
        "an expression, for example), so the step's command could not be read",
    "measured_step_not_matched_in_yaml":
        "the slow step could not be matched to exactly one step in the workflow "
        "file, so what it runs is unknown",
    "command_has_expression":
        "the slow step's command, settings or working directory is only known "
        "when the workflow runs",
    "command_changes_directory":
        "the slow step changes directory, so which project's tools it runs is "
        "unknown",
    "script_unresolvable":
        "the slow step runs a script this audit could not follow to the tool it "
        "calls",
    "delegated_script_unresolved":
        "the slow step hands off to a task runner whose target scripts this "
        "audit could not resolve",
    "package_json_unreadable":
        "the package.json the slow step's scripts come from could not be read",
    "candidate_is_an_action":
        "the slow step is an action, and what it runs is inside the action",
    "eslint_config_unreadable":
        "the ESLint config the slow step uses could not be fully read, so "
        "whether the faster linter covers its rules is unknown",
    "typescript_version_unreadable":
        "the TypeScript version could not be read, so whether the repo is "
        "already on the native compiler is unknown",
    "typescript_project_unreadable":
        "the TypeScript project configuration or one of its bases could not "
        "be resolved, so whether tsc only checks types is unknown",
    "working_directory_unknown":
        "the slow step's working directory could not be placed inside the "
        "checkout, so which package.json applies is unknown",
    "install_layout_unreadable":
        "the package-manager files (package.json, .yarnrc.yml, .npmrc or "
        "pnpm-workspace.yaml) of the install's directory or one above it were not "
        "read, so whether bun is already in use or can replace the installer is "
        "unknown",
    "type_aware_lint_scan_missing":
        "the scan that wrote this findings file recorded no lint-tooling read, so "
        "the step's tools could not be checked",
    "type_aware_config_reader_failed":
        "the scan's lint-tooling reader failed, so the step's tools could not be "
        "checked",
}
_OPT84_STEP_VERDICT_PHRASES: dict[str, str] = {
    "tool_not_in_table": "the step does not match a tool swap in the table",
    "target_already_in_use": "the replacement tool is already in use",
    "tsc_emits_not_in_v1": "tsc emits files or uses an unsupported type-check command",
    "eslint_reported_by_opt82": "the type-aware lint finding already covers this ESLint step",
    "install_swap_blocked":
        "the install uses Yarn Plug'n'Play or a pnpm install hook the replacement does not carry",
}
_PARALLEL_STEPS_WITHHOLD_PHRASES: dict[str, str] = {
    "dominant_step_runs_inside_a_parallel_group":
        "the job's slowest steps run side by side with other steps (in a "
        "parallel step group or in the background), so their times overlap and "
        "cutting one does not come straight off the job; no saving is claimed",
}
_OPT24_WITHHOLD_PHRASES: dict[str, str] = {
    "go_matrix_partition_unverified":
        "the job already splits go test across matrix legs with -run or -skip "
        "filters, but whether every test runs in exactly one leg could not be "
        "verified from the workflow and the checkout, so no sharding advice is given",
}
_WITHHELD_PHRASES_BY_KEY: dict[str, dict[str, str]] = {
    _OPT24_WITHHELD_DOC_KEY: _OPT24_WITHHOLD_PHRASES,
    _OPT77_WITHHELD_DOC_KEY: _OPT77_WITHHOLD_PHRASES,
    _PARALLEL_STEPS_WITHHELD_DOC_KEY: _PARALLEL_STEPS_WITHHOLD_PHRASES,
    _OPT80_WITHHELD_DOC_KEY: _OPT80_WITHHOLD_PHRASES,
    _OPT81_WITHHELD_DOC_KEY: _OPT81_WITHHOLD_PHRASES,
    _OPT82_WITHHELD_DOC_KEY: _OPT82_WITHHOLD_PHRASES,
    _OPT83_WITHHELD_DOC_KEY: _OPT83_WITHHOLD_PHRASES,
    _OPT84_WITHHELD_DOC_KEY: _OPT84_WITHHOLD_PHRASES,
}
_WITHHELD_UNMAPPED_PHRASE = "a reason this report has no plain-English wording for"
_WITHHELD_JOBS_SHOWN = 5
_WITHHELD_SHAPE_BY_KEY: dict[str, str] = {r.doc_key: r.entry_shape
                                          for r in _WITHHELD_ROWS}
_WITHHELD_MODAL_LEAD = "most commonly, "
_WITHHELD_TIED_LEAD = "equally often, "


_WITHHELD_CELL_ESCAPES = ("\\", "|", "[", "]", "(", ")", "_", "<", ">", "`",
                          "*", "&", "~")


def _withheld_cell_text(text: object) -> str:
    out = re.sub(r"\s+", " ", str(text)).strip()
    for _ch in _WITHHELD_CELL_ESCAPES:
        out = out.replace(_ch, "\\" + _ch)
    return out


def _withheld_entries(rows: list[dict[str, Any]], key: str) -> list[str]:
    def _wf(r: dict[str, Any]) -> str:
        return str(r.get("workflow_file") or "").replace("\\", "/").rsplit("/", 1)[-1]

    out: set[str] = set()
    if _WITHHELD_SHAPE_BY_KEY.get(key) == "group":
        for r in rows:
            jobs = r.get("jobs")
            names = sorted(
                _withheld_cell_text(str(j).strip() or "(unnamed job)")
                for j in jobs) if isinstance(jobs, list) and jobs else [
                    _withheld_cell_text(r.get("group") or "a group")]
            wf = _wf(r)
            out.add(" + ".join(names) + (f" in {_withheld_cell_text(wf)}" if wf else ""))
        return sorted(out)
    wfs_of: dict[str, set[str]] = {}
    for r in rows:
        wfs_of.setdefault(str(r.get("job") or "").strip(), set()).add(_wf(r))
    for r in rows:
        raw = str(r.get("job") or "").strip()
        wf = _wf(r)
        shown = _withheld_cell_text(raw or "(unnamed job)")
        shown = (f"{_withheld_cell_text(wf)} / {shown}"
                 if len(wfs_of[raw]) > 1 and wf else shown)
        steps = r.get("steps")
        if (_WITHHELD_SHAPE_BY_KEY.get(key) == "step" and isinstance(r.get("step"), str)
                and r["step"].strip()):
            steps = [r["step"]]
        if isinstance(steps, list) and steps:
            shown += " (" + " + ".join(_withheld_cell_text(x) for x in steps) + ")"
        out.add(shown)
    return sorted(out)


def _withheld_candidates_line(doc: dict[str, Any] | None, key: str,
                              noun: str) -> str | None:
    rows = [r for r in ((doc or {}).get(key) or []) if isinstance(r, dict)]
    if key == _OPT84_WITHHELD_DOC_KEY and doc is not None and _OPT84_STEP_VERDICTS_DOC_KEY in doc:
        rows += [r for r in (doc.get(_OPT84_STEP_VERDICTS_DOC_KEY) or [])
                 if isinstance(r, dict)]
        if not rows:
            return None
        reasons = _OPT84_WITHHOLD_PHRASES | _OPT84_STEP_VERDICT_PHRASES
        entries = set()
        for r in rows:
            wf, job, step = (_withheld_cell_text(_fence_safe(r.get(field) or ""))
                             for field in ("workflow_file", "job", "step"))
            where = f"{wf} / {job}" if wf else job
            if step:
                where += f" ({step})"
            reason = reasons.get(str(r.get("gate")), _WITHHELD_UNMAPPED_PHRASE)
            entries.add(f"{where}: {reason}")
        ordered = sorted(entries)
        shown = "; ".join(ordered[:_WITHHELD_JOBS_SHOWN])
        if len(ordered) > _WITHHELD_JOBS_SHOWN:
            shown += f", and {len(ordered) - _WITHHELD_JOBS_SHOWN} more"
        return f"{len(ordered)} {noun} held back: {shown}."
    if not rows:
        return None
    counts: dict[str, int] = {}
    for r in rows:
        g = str(r.get("gate") or "unknown")
        counts[g] = counts.get(g, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    top = ranked[0][0]
    entries = _withheld_entries(rows, key)
    jobs = ", ".join(entries[:_WITHHELD_JOBS_SHOWN])
    if len(entries) > _WITHHELD_JOBS_SHOWN:
        jobs += f", and {len(entries) - _WITHHELD_JOBS_SHOWN} more"
    phrase = _WITHHELD_PHRASES_BY_KEY.get(key, {}).get(
        top, _WITHHELD_UNMAPPED_PHRASE)
    lead = ""
    if len(ranked) > 1:
        lead = (_WITHHELD_TIED_LEAD if ranked[1][1] == ranked[0][1]
                else _WITHHELD_MODAL_LEAD)
    return f"{len(entries)} {noun} held back ({jobs}): {lead}{phrase}."


def _opt96_unresolved_line(doc: dict[str, Any]) -> str:
    entries = [e for e in (doc.get("opt96_unresolved") or []) if isinstance(e, dict)]
    if not entries:
        return ""
    names = []
    for e in entries:
        if e.get("job"):
            wf = str(e.get("workflow_file") or "").rsplit("/", 1)[-1]
            names.append(_flatten_cell(f"`{e['job']}` in `{wf}`"))
    names = list(dict.fromkeys(names))
    shown = ", ".join(names[:5]) + (f", and {len(names) - 5} more" if len(names) > 5 else "")
    reasons = "; ".join(dict.fromkeys(_flatten_cell(str(e.get("reason") or "")) for e in entries))
    lead = f"{len(names)} cache reader(s) held back ({shown})" if names else "held back"
    return f"{lead}: {reasons}."


def _opt98_report_block(doc: dict[str, Any]) -> list[str]:
    findings = [f for f in doc.get("findings", []) if f.get("pattern") == "OPT98"]
    if not findings:
        return []
    out = ["## Repeated merge validation", ""]
    catalog = _build_catalog_url(doc.get("skill_commit_sha"))
    for finding in findings:
        wf = finding.get("workflow_file")
        out += [f"### OPT98: {finding.get('title', 'Repeated validation')}" + (f" — `{wf}`" if wf else ""), "",
                str(finding.get("evidence", "")), "",
                "No wall-clock or runner-minute saving is credited.", "",
                *_hygiene_prompt("OPT98", str(finding.get("title", "")), [finding],
                                 _catalog_anchor(catalog, [finding]))]
    return out


_OPT97_ROW_ENTRIES = 5


def _opt97_capacity_cells(doc: dict[str, Any]) -> tuple[str, str, str]:
    notes = [n for n in (doc.get("opt97_notes") or []) if isinstance(n, dict)]

    def where(n: dict[str, Any]) -> str:
        return (f"{_withheld_cell_text(n.get('workflow_file', ''))} / "
                f"{_withheld_cell_text(n.get('job', ''))}")

    def capped(parts: list[str]) -> str:
        extra = len(parts) - _OPT97_ROW_ENTRIES
        return "; ".join(parts[:_OPT97_ROW_ENTRIES]) + (
            f"; +{extra} more in findings JSON" if extra > 0 else "")
    check = [f"{where(n)}: competition not measured "
             f"({_withheld_cell_text(n.get('detail') or 'not read')})"
             for n in notes if n.get("reason") == "competition not measured"]
    held = [f"{where(n)}: too few samples "
            f"({_withheld_cell_text(n.get('samples', 0))}; minimum 15)"
            for n in notes if n.get("reason") == "too few samples"]
    held += [f"{_withheld_cell_text(n.get('workflow_file', ''))}: "
             f"{_withheld_cell_text(n.get('unresolved', 0))} of "
             f"{_withheld_cell_text(n.get('jobs', 0))} sampled jobs not matched to one YAML job"
             for n in notes if n.get("reason") == "unresolved jobs"]
    calls = doc.get("opt97_competition_calls")
    fetch = ""
    if isinstance(calls, dict) and calls.get("populations"):
        fetch = (f"{calls.get('run_pages', 0)} run-list pages and {calls.get('job_lists', 0)} "
                 f"job lists read for {calls.get('populations')} candidate population(s); "
                 "at most 3 pages and 60 job lists each")
    return (capped(check) if check else "", capped(held) if held else "", fetch)


def _timing_source_row(doc: dict[str, Any]) -> "tuple[str, str, str] | None":
    sources = doc.get("timing_sources")
    if not isinstance(sources, dict):
        return None
    return ("Timing source", _timing_source_cell(sources),
            "Where each run-timing family came from")


def _data_sources_footer(doc: dict[str, Any], repo: str,
                         lead: "list[str] | None" = None) -> list[str]:
    ds = doc.get("data_sources") or {}
    sha = doc.get("commit_sha")
    skill_sha = doc.get("skill_commit_sha")
    scanned_at = str(doc.get("scanned_at") or "")
    dirty = "-dirty" if doc.get("skill_tree_dirty") else ""
    if isinstance(skill_sha, str) and skill_sha.startswith("installed:"):
        skill_part = f" (skill build `{skill_sha}`)" + release_suffix(doc.get("skill_release"))
    else:
        _tree = _skill_scripts_tree_sha()
        _prov = f"skill commit `{skill_sha[:7]}{dirty}`" if skill_sha else ""
        if skill_sha and _tree:
            _prov += f", scripts tree `{_tree}`"
        skill_part = f" ({_prov})" if _prov else ""
    short_sha = sha[:7] if sha else "no-sha"
    tiers = ds.get("tiers_run") or []
    rows: list[tuple[str, str, str]] = [
        (f"ci-speedup static scan{skill_part}",
         f"All `.github/workflows/*.yml` under the analyzed tree ({short_sha})",
         "Static pattern detection (full OPT catalog)")]
    if "gh-timing" in tiers:
        runs, jobs = ds.get("runs_sampled"), ds.get("jobs_sampled")
        cov = (f"{_count_noun(runs, 'run') if isinstance(runs, int) else '? runs'} / "
               f"{_count_noun(jobs, 'job') if isinstance(jobs, int) else '? jobs'} sampled")
        rows.append(("gh runs/jobs API (timestamps)", cov,
                     "Critical-path + per-step P50"))
    else:
        rows.append(("gh runs/jobs API (timestamps)", "not run",
                     "gh could not start (the reason is in the Note)"
                     if ds.get("partial_kind") == "gh_unavailable" else
                     "Pass `--repo owner/repo` (with `gh`) to sample run/job timing"))
    if "job-logs" in tiers or "logs" in tiers:
        logs_n = ds.get("logs_fetched")
        if not isinstance(logs_n, int):
            logs_n = len((doc.get("data_bundle") or {}).get("logs") or [])
        rows.append(("job logs",
                     f"{logs_n} job log(s) sampled" if logs_n else "none",
                     "Step internals + cross-run magnitude (deeper levels)"))
    else:
        rows.append(("job logs", "not run",
                     "Sampled only for a slow pole worth log-level inspection"))
    _timing_row = _timing_source_row(doc)
    if _timing_row is not None:
        rows.append(_timing_row)
    _probe = ds.get("cache_probe_logs")
    if isinstance(_probe, dict) and isinstance(_probe.get("probed"), int) \
            and _probe["probed"] > 0:
        _pn = _probe["probed"]
        _rn = _probe.get("returned")
        _rn = _rn if isinstance(_rn, int) else 0
        cov = (f"{_pn} job log(s) read" if _rn == _pn
               else f"{_rn} of {_pn} job log(s) returned content")
        _pl = _probe.get("planned")
        if isinstance(_pl, int) and _pl > _pn:
            cov += f" ({_pn} of {_pl} planned)"
        _bud = _probe.get("budget")
        if isinstance(_bud, int) and _bud > 0:
            cov += f" (capped at {_bud} for the repository)"
        rows.append(("cache hit/miss log probe", cov,
                     "Splitting a cached job's runs into cache hits and misses"))
    _compile_probe = ds.get("shard_compile_probe_logs")
    if isinstance(_compile_probe, dict) \
            and isinstance(_compile_probe.get("planned"), int) \
            and _compile_probe["planned"] > 0:
        _planned = _compile_probe["planned"]
        _returned = _compile_probe.get("returned")
        _returned = _returned if isinstance(_returned, int) else 0
        cov = (f"{_planned} job log(s) read" if _returned == _planned
               else f"{_returned} of {_planned} job log(s) returned content")
        rows.append(("test compile log probe", cov,
                     "Separating repeated pre-test compilation from shardable test work"))
    _yaml_src = ds.get("workflow_yaml_source")
    if isinstance(_yaml_src, dict) and (_yaml_src.get("checkout") or _yaml_src.get("api")):
        _co = int(_yaml_src.get("checkout") or 0)
        _api = int(_yaml_src.get("api") or 0)
        _parts = []
        if _co:
            _parts.append(f"{_co} from the analyzed checkout")
        if _api:
            _parts.append(f"{_api} from the gh contents API (default branch HEAD)")
        rows.append(("workflow YAML", " / ".join(_parts),
                     "`on:` triggers, matrix/shard axes, job timeouts (detector inputs)"))
    _par = parallel_steps_disclosure(doc.get("parallel_steps"))
    if _par:
        rows.append(("Parallel steps", _par,
                     parallel_steps_used_for(doc.get("parallel_steps"))))
    _jest_coverage = doc.get("jest_coverage_notes")
    if isinstance(_jest_coverage, list):
        _notes = sorted({str(row.get("note")) for row in _jest_coverage
                         if isinstance(row, dict) and row.get("note")})
        if _notes:
            rows.append(("Jest coverage configuration", _flatten_cell("; ".join(_notes)),
                         "Provider comparison guidance; no saving credited without "
                         "matched measurements"))
    for _row in _WITHHELD_ROWS:
        _wline = _withheld_candidates_line(doc, _row.doc_key, _row.noun)
        if _wline:
            rows.append((_row.label, _wline, _row.feeds))
    _queue = ds.get("merge_queue") or {}
    _queue_limits = [_queue[k] for k in ("branch_rule", "merged_prs") if _queue.get(k)]
    if _queue.get("unmeasured_workflows"):
        _queue_limits.append("queue/PR timing not measured for " + ", ".join(_queue["unmeasured_workflows"]))
    if _queue.get("unreadable_workflows"):
        _queue_limits.append("workflow configuration not readable for " + ", ".join(_queue["unreadable_workflows"]))
    if _queue.get("static_unknown"):
        _queue_limits.append("queue scope not settled for " + ", ".join(_queue["static_unknown"]))
    if _queue.get("thin_samples"):
        _queue_limits.append("too few queue/PR runs for " + ", ".join(_queue["thin_samples"]))
    if _queue.get("pr_runs_differ"):
        _queue_limits.append("PR runs differ from queue runs for " + ", ".join(_queue["pr_runs_differ"]))
    if _queue_limits:
        rows.append(("Merge queue", _flatten_cell("; ".join(_queue_limits)), "Repeated validation; unavailable evidence is not an all-clear"))
    _opt96_line = _opt96_unresolved_line(doc)
    if _opt96_line:
        rows.append(("cache seeding: held back", _opt96_line,
                     "Why a PR cache restore with no visible default-branch save "
                     "produced no OPT96 finding"))
    _check, _held, _calls = _opt97_capacity_cells(doc)
    if _check:
        rows.append(("single-slot capacity: check this", _check,
                     "OPT97 populations whose queue met the thresholds but whose competing "
                     "jobs could not be counted; no finding was made"))
    if _held:
        rows.append(("single-slot capacity: held back", _held,
                     "OPT97 queue versus in-flight correlation; runner-label populations "
                     "need 15 samples and one YAML job per sampled job"))
    if _calls:
        rows.append(("single-slot capacity: competition fetch", _calls,
                     "Counting every competing job in flight (all runs, any status) for OPT97"))
    out = [*_opt98_report_block(doc), "## 🗄️ Data sources", ""]
    if lead:
        out += lead
    out += ["| Source | Coverage | Used for |", "| --- | --- | --- |"]
    for src, cov, used in rows:
        out.append(f"| {src} | {cov} | {used} |")
    out.append("")
    queries = ds.get("gh_query_count")
    qpart = (f" {queries} gh API queries were made."
             if isinstance(queries, int) and queries else "")
    epart = _coverage_note(ds)
    cutoff = ds.get("sampled_runs_created_before")
    freshness = (f", created ≤ {str(cutoff)[:10]}" if cutoff
                 else " over a rolling 30-day window at scan time")
    out.append(f"**Data freshness.** Analyzer ran at `{scanned_at}`; workflow YAML is "
               f"read from the analyzed tree at commit `{short_sha}`. Timing and "
               f"activity counts reflect the sampled runs{freshness}.{qpart}{epart}")
    out.append("")
    out += _bill_scope_era_note(doc)
    return out


def _strip_emdashes(report: str) -> str:
    for glyph in _DASH_GLYPHS:
        report = report.replace(glyph, "-")
    return report


def _build_catalog_url(skill_sha: str | None) -> str:
    if not skill_sha or skill_sha.startswith("installed:"):
        ref = _DEFAULT_CATALOG_BRANCH
    else:
        ref = skill_sha
    return f"https://github.com/{_CATALOG_REPO}/blob/{ref}/{_CATALOG_PATH}"


def _starsling_footer() -> list[str]:
    return ["", "---", "", "Generated by [StarSling](https://starsling.dev) 💫"]


def _run_window(end_iso: str) -> str:
    end = (end_iso or "")[:10]
    try:
        start = date.fromisoformat(end) - timedelta(days=30)
        return f"{start.isoformat()} → {end} (30-day window)"
    except ValueError:
        return "rolling 30-day window at scan time"


def _checkout_freshness_cell(doc: dict[str, Any]) -> str:
    fresh = doc.get("checkout_freshness")
    if not isinstance(fresh, dict):
        return ""
    branch = str(fresh.get("default_branch") or "")
    remote_name = str(fresh.get("remote") or "origin")
    remote = f"`{remote_name}/{branch}`" if branch else "the remote default branch"
    if fresh.get("status") == "tip":
        parts = []
        if isinstance(fresh.get("behind"), int) and fresh["behind"]:
            parts.append(f"{fresh['behind']} commit(s) behind")
        if isinstance(fresh.get("ahead"), int) and fresh["ahead"]:
            parts.append(f"{fresh['ahead']} local commit(s) ahead")
        dirty = fresh.get("dirty_count")
        if isinstance(dirty, int) and dirty:
            parts.append(f"{dirty} uncommitted change(s)")
        why = (", ".join(parts)) if parts else "on a different commit"
        return (f"the fetched tip of {remote}, which is what CI runs; the local checkout "
                f"({why}) was not modified")
    if fresh.get("status") == "unverified":
        return (f"⚠️ {remote} could not be fetched or compared, so the local checkout "
                "was audited as it stands and may be behind what CI runs")
    return ""


