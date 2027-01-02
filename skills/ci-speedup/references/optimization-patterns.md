<!-- GENERATED FILE, do not edit: maintainers/ci-speedup/scripts/build_catalog.py builds it from
references/patterns/ (one file per pattern, ordered by patterns/INDEX.md). Agents: do not read this file;
find a pattern in references/patterns/INDEX.md and read references/patterns/opt<N>-*.md. -->
# ci-speedup Pattern Catalog

This catalog defines every CI optimization pattern the `ci-speedup` skill can
detect. Each entry has a single METADATA block followed by the pattern's
anti-pattern, detection heuristic, and fix recipe.

**Catalog scope.** Patterns are organized into 14 categories (Caching,
Redundancy, Docker, Parallelization, Actions and Checkout, Conditional
Execution, Trigger and Scope, Release Workflow, Queue Times and Concurrency,
Timing Anomalies, Stack-Specific, Build Caching, Hidden Failures and Dead
Config). Each pattern carries an `impact` tier (HIGH/MEDIUM/LOW) and a
`detector` field naming the scanning strategy used. The scanner consumes
the METADATA blocks directly — adding a new pattern is a matter of writing
its catalog entry and (for novel detector types) extending the scanner.

**OPT-id assignment rule.** Each `OPT<n>` id is permanent and **never reused**,
even after a pattern is cut — a cut pattern's id stays retired so historical
reports, evals, and fix-strategy strings never collide with a different pattern.
Assign a **new** id to every new pattern (the next unused number; there are gaps
from retired/never-assigned ids, e.g. 10, 67). Do not renumber existing
patterns. `fix_strategy` slugs and the `_SIZING` keys are keyed on these ids, so
reuse would silently mis-size or mis-link old data.

## Contents

Patterns are `### OPT<n> — Title` blocks grouped into categories. This file is
large; **navigate by grep** — `OPT33`, `## Category 7`, or a keyword like
`turbo` / `concurrency` jumps straight to the entry. The categories
(grep `## Category N`):

1. Caching · 2. Redundancy · 3. Docker · 4. Parallelization · 5. Actions and
Checkout · 6. Conditional Execution · 7. Trigger and Scope · 8. Release Workflow ·
9. Queue Times and Concurrency · 10. Timing Anomalies · 11. Stack-Specific ·
12. Build Caching (Language-Agnostic) · 13. Hidden Failures and Dead Config ·
14. Structural / Critical-Path Levers

- **Category 1 — Caching** (`OPT1`–): tool installs, build/test caches, dynamic cache keys, and the one pattern pointed the other way — a cache measured to cost more than it saves (`OPT79`), NuGet restores placed on a slower Windows disk (`OPT93`), caches never saved on the default branch (`OPT96`), cache paths that never exist at save time (`OPT101`), and PR uploads of caches seeded by the default branch (`OPT131`).
- **Category 2 — Redundancy**: duplicate env, repeated setup sequences, redundant build steps, repeated fixed setup across independent small jobs (`OPT77`).
- **Category 3 — Docker**: sleep-based readiness, over-broad `compose up`.
- **Category 4 — Parallelization**: needless `needs:` serialization, unsharded long jobs, a test worker count nobody measured (`OPT88`), the slowest platform compiling its own tests (`OPT89`).
- **Category 5 — Actions and Checkout**: stale action pins, repeated setup, full-history checkout, submodule / Git LFS checkout payload, checkout stalls on the tail (`OPT80`).
- **Category 6 — Conditional Execution**: merge_group step-vs-job conditions, draft-PR gating.
- **Category 7 — Trigger and Scope**: missing path filters, no `--filter` on PR turbo, cron frequency, every PR paying for coverage that could run after merge (`OPT90`), the default branch repeating what the merge queue passed (`OPT125`).
- **Category 8 — Release Workflow**: release-path caching + redundancy.
- **Category 9 — Queue Times and Concurrency**: missing/!coarse concurrency groups; measured one-at-a-time capacity waits (`OPT97`) and repeated merge validation (`OPT98`).
- **Category 10 — Timing Anomalies**: failure-rate / bimodal duration signals (advisory), and the same job measured faster on another runner class (`OPT81`), and infrastructure faults that fail whole runs (`OPT100`).
- **Category 11 — Stack-Specific**: turbo task outputs, unstable turbo env keys, type-aware ESLint on a slow lint job (`OPT82`), Lighthouse CI audits multiplied by runs, URLs and device passes (`OPT103`).
- **Category 12 — Build Caching (language-agnostic)**: uncached compiled-language builds, a dependency compiled from source when a prebuilt package exists (`OPT86`), a compile nobody profiled (`OPT91`), a machine-wide .NET SDK reconciling unrelated workloads (`OPT94`).
- **Category 13 — Hidden Failures and Dead Config**: dead env vars, misconfigured caches.
- **Category 14 — Structural / Critical-Path Levers** (`OPT70`–`OPT75`, `OPT78`, `OPT83`–`OPT85`, `OPT87`): routed from the measured long pole (see ARCHITECTURE §11), not a flat grep. `OPT87` and `OPT74` remain manual. `OPT78` and `OPT85` are routed by drill-time log leaves; `OPT83` and `OPT84` are routed by structural passes over the drilled poles' step decomposition plus the workflow YAML, not by the log leaves (`OPT84` also follows the step's `package.json` scripts).

(Catalog OPT-ids are the static scan; the `blocking_path.py` `_parse_log` **leaf
detectors** — prisma / vitest / turbo / playwright — are a separate set run over
the drilled long poles' captured logs, documented in ARCHITECTURE §12.3. `OPT78`
is the one catalog entry routed by that log-leaf set: it documents and reserves
the id for the `vitest-isolate-pool` leaf, and is not part of the static scan.)

---

### OPT1 — Unnecessary Tool Install

<!-- METADATA
pattern: OPT1
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: unnecessary-tool-install
title_template: "Unnecessary Tool Install"
-->

**Anti-pattern**: Installing tools (e.g., Playwright browsers) in jobs that don't use them.
A vitest unit-test job that runs `npx playwright install` wastes ~30-90s downloading browsers it never launches.

**Detection heuristic**:

- Search for `playwright install` in jobs whose steps never reference `playwright test` or `@playwright/test`
- Search for tool install steps where the tool binary is never invoked later

```bash
# Find playwright install in non-e2e jobs
gh api repos/{owner}/{repo}/contents/.github/workflows --jq '.[].name' | while read f; do
  content=$(gh api repos/{owner}/{repo}/contents/.github/workflows/$f --jq '.content' | base64 -d)
  if echo "$content" | grep -q 'playwright install' && ! echo "$content" | grep -q 'playwright test'; then
    echo "OPT1 hit: $f installs Playwright but never runs Playwright tests"
  fi
done
```

**Fix**: Remove the install step from jobs that don't need it. If a shared setup action includes it, make it conditional or split the action.

**Real-world example (better-auth)**: Adapter integration jobs installed Playwright browsers despite only running vitest. Removing the install saved ~45s per adapter job (6 matrix variants × 45s = ~270s total).

---

---

### OPT2 — Uncached Large Downloads

<!-- METADATA
pattern: OPT2
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: uncached-large-downloads
title_template: "Uncached Large Downloads"
-->

**TL;DR**: Big downloads (like Playwright browsers) are re-fetched over the network every run because nothing caches them — cache them once and reuse.

**Anti-pattern**: Downloading large binaries (browsers, SDKs, toolchains) on every run without caching them.

**Detection heuristic**:

- Look for `npx playwright install` without a preceding `actions/cache` step keyed on the Playwright version
- Recognize a literal `rustup target add` or `rustup toolchain install` without an earlier cache restore or presence guard.
- A literal `apt-get update && apt-get install` of `jq`, `unzip`, or `ca-certificates` is a lead when no check for the requested package is present. Multi-package and computed requests stay unclassified.

```bash
# Check if playwright install is preceded by a cache restore
# Parse workflow YAML and check step ordering within each job
```

**Fix**: Add `actions/cache` with a version-pinned key before the install step, or use the tool's built-in cache mechanism (e.g., Playwright's `PLAYWRIGHT_BROWSERS_PATH`).
Verify that a restored toolchain contains the requested target and fall back
to the download on a miss. Check whether the requested APT package is
already installed before updating the lists; retain version constraints
and security-update policy. Command forms checked against the Rustup
[1.28.2 user guide](https://rust-lang.github.io/rustup/cross-compilation.html)
and Debian [APT 3.0.3](https://manpages.debian.org/trixie/apt/apt-get.8.en.html).
See OPT133 for downloads triggered from inside tests.

A static match carries no timing estimate. OPT122 covers measured overlap
of independent steps.

---

---

### OPT3 — Read-Only Turbo Cache (never populated)

<!-- METADATA
pattern: OPT3
impact: MEDIUM
class: static
detector: regex
match: "TURBO_CACHE:\s*[\"']?remote:ro\b"
wf_name_exclude: "(release|publish|deploy)"
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: turbo-cache-misconfiguration
title_template: "Read-Only Turbo Cache"
-->

**TL;DR**: A job sets `TURBO_CACHE: remote:ro` — it READS the remote cache but never writes it. If nothing else writes the cache, it stays cold and every task re-executes.

**Anti-pattern**: `remote:ro` means "remote only, read-only" — local cache is skipped AND this job never populates the remote cache. That's correct ONLY when a separate writer (e.g. the main-branch build with `remote:rw`) keeps it warm; a read-only cache with no writer is always a miss.

> **NOTE — `remote:rw` is NOT flagged.** On ephemeral CI runners (GitHub-hosted and most self-hosted) the local file-system cache does not persist between runs, so `remote:rw` (remote-only, read-write — the cross-run cache that actually helps) is the *correct* config, not a misconfiguration. OPT3 only flags the read-only (`ro`) case. The cross-workflow read-only-reader / read-write-writer *race* is OPT37's territory, not this single-file check.

**Detection heuristic**:

```bash
grep -rn 'TURBO_CACHE' .github/workflows/   # flag only value 'remote:ro'
```

**Fix**: If this job should populate the cache, set `remote:rw`. If it intentionally reads a cache a sibling job/workflow writes, confirm that writer exists (see OPT37) — otherwise the cache is never warm.

---

---

### OPT4 — Docker Layer Cache Missing

<!-- METADATA
pattern: OPT4
impact: MEDIUM
class: static
detector: yaml-path-absent
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: docker-layer-cache-missing
title_template: "Docker Layer Cache Missing"
-->

**Anti-pattern**: Building Docker images in CI without layer caching, causing full rebuilds every run.

**Detection heuristic**:

```bash
# Search for docker build without --cache-from or buildx cache
grep -rn 'docker build\|docker compose build' .github/workflows/
# Check for docker/build-push-action without cache-from/cache-to
grep -rn 'docker/build-push-action' .github/workflows/
```

Also flag a GHA cache scoped to `github.sha`, `run_id`, or `run_number`; a local
cache exported over the directory it imports without a separate `mode=max`
destination; and hosted-runner Dockerfiles that use `RUN --mount=type=cache`
without persisting the BuildKit cache. A SHA scope cannot serve a later commit,
and a run-ID scope cannot serve a fresh workflow invocation (reruns keep their
original IDs). A remote persistent builder is not an ephemeral mount case.

**Fix**: Use `docker/build-push-action` with `cache-from: type=gha` and
`cache-to: type=gha,mode=min` by default, or use `docker compose build` with
BuildKit cache mounts. Use `mode=max` only when intermediate stages are reused
and a measured export fits the job's time and size budget. If `COPY . .` or
`ADD . .` comes before the slow compile, copy dependency manifests first, use
`RUN --mount=type=cache`, or build natively/cross-compile; exporting that
invalidated layer will not make it reusable. Measure the export step and confirm
the intended layers print `CACHED` on a later run.

**Scope**: In a tags-only workflow, a GitHub Actions cache export is scoped to
that tag ref; no later tag can restore this. Do not add the export there unless
the same ref will run again and consume it.

---

---

### OPT5 — pnpm Store Not Cached (or Wrong Setup Order)

<!-- METADATA
pattern: OPT5
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: pnpm-store-not-cached-or-wrong-setup-order
title_template: "pnpm Store Not Cached (or Wrong Setup Order)"
-->

**TL;DR**: The pnpm package store isn't cached between runs, so every run re-downloads all dependencies from scratch.

**Anti-pattern**: Running `pnpm install` without caching the pnpm store, or setting up Node before pnpm (so the store path isn't available for cache key computation).

**Detection heuristic**:

```bash
# Check setup order: pnpm/action-setup should come before actions/setup-node
# Check if setup-node has cache: 'pnpm' set
grep -rn 'actions/setup-node' .github/workflows/ | head -20
grep -rn 'pnpm/action-setup' .github/workflows/ | head -20
```

**Fix**: Ensure `pnpm/action-setup` runs before `actions/setup-node`, and `setup-node` has `cache: 'pnpm'`.

---

---

### OPT6 — Cache Key Entropy Too High or Unstable

<!-- METADATA
pattern: OPT6
impact: MEDIUM
class: static
detector: regex
match: "key:\s*.*\$\{\{\s*github\.(sha|run_id|run_number)"
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: cache-key-entropy-too-high-or-unstable
title_template: "Cache Key Entropy Too High or Unstable"
-->

**Anti-pattern**: Cache keys that include timestamps, random values, or non-deterministic content, causing cache misses on every run.

**Detection heuristic**:

```bash
# Search for cache keys with dynamic values
grep -rn 'actions/cache' .github/workflows/ -A 5 | grep 'key:'
# Flag ${{ github.run_id }} only without a compatible restore-keys prefix; always flag date, timestamp, random
```

**Fix**: Match the key shape to what is cached. Dependency download stores use a deterministic lockfile + tool-version + OS key. Tool-result and build-output caches change as the job runs, so use a rolling primary key such as `<tool>-<os>-<lockfile-hash>-${{ github.sha }}` with a stable `restore-keys` prefix such as `<tool>-<os>-<lockfile-hash>-`. An exact primary-key hit is not saved again; the rolling suffix lets the updated cache be saved while the stable prefix restores the newest compatible result. Each rolling entry consumes cache budget, so reserve the per-commit shape for small tool-result caches. Large dependency or build stores need a separately measured key and retention strategy; a stable exact key can also prevent updated mutable state from being saved.

---

---

### OPT7 — pnpm Version Drift Across Workflows

<!-- METADATA
pattern: OPT7
impact: LOW
class: static
detector: yaml-workflow-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: pnpm-version-drift-across-workflows
title_template: "pnpm Version Drift Across Workflows"
-->

**Anti-pattern**: Different workflows or jobs specifying different pnpm versions, reducing cache compatibility between them.

**Detection heuristic**:

```bash
# Extract all pnpm versions across workflows
grep -rn 'version:' .github/workflows/ | grep -i pnpm
grep -rn 'packageManager' package.json
```

**Fix**: Pin pnpm version in `package.json` `packageManager` field and reference it in all workflows, or use `pnpm/action-setup` without explicit version to auto-detect from `packageManager`.

---

---

### OPT8 — Cache Key Granularity Mismatch

<!-- METADATA
pattern: OPT8
impact: MEDIUM
class: static
detector: yaml-path
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: cache-key-granularity-mismatch
title_template: "Cache Key Granularity Mismatch"
-->

**Anti-pattern**: GitHub Actions cache uses a coarse `hashFiles()` key (covering all input files) while the cached directory contains application-level caching with fine-grained per-item keys. A single file change invalidates the entire Actions cache, forcing all items to rebuild even though the application cache would correctly skip unchanged items.

**Detection heuristic**:

- Find `actions/cache` with `hashFiles()` covering many input files
- Check if the cached directory contains per-item cache files (`.pkl`, `.json`, etc.) with content-addressed keys
- Flag if the Actions cache key is broader than the application cache's granularity

**Fix**: Change the Actions cache key to hash only infrastructure files (cache implementation, build tools), not input data. Let the application-level cache handle input staleness.

**GUARDRAIL — Cache key narrowing:**

A "broad" cache key (e.g. `hashFiles('**/*.ts', '**/*.tsx')`) does NOT automatically mean "the cache is defeated." Two confounders kill most "narrow the key" findings before they ever produce wall-time savings:

1. **`restore-keys` fallback.** If the `actions/cache` step has `restore-keys` entries (e.g. `${{ runner.os }}-nextjs-${{ hashFiles('yarn.lock') }}-` and `${{ runner.os }}-nextjs-`), a primary-key miss still restores cache _content_ via prefix match against an older entry. The "broad" key just means one cache entry is written per commit instead of one per lockfile change — content is still restored. A primary-key miss with restore-keys fallback is NOT the same thing as "no cache restored."
2. **Ephemeral-runner cache invalidation.** Tool-level caches (ESLint `--cache`, Prettier `--cache`, Babel cache, `tsc` `.tsbuildinfo`, Jest cache, etc.) frequently produce **zero step-level speedup** on ephemeral runners despite `actions/cache` reporting a hit. Cache files often embed absolute paths and stat metadata (mtime, ino, dev) that differ across runner instances, so the tool internally re-validates and re-processes nearly every file. `actions/cache` says "Cache restored successfully"; the tool says "scanning 2,540 files" anyway.

**Required handling for cache-key-narrowing findings:**

1. **Enumerate `restore-keys` before claiming the cache is defeated.** The finding MUST quote the existing `restore-keys` block and explicitly state whether prefix-fallback restoration is happening. Phrasing must distinguish "primary-key miss with restore-keys fallback hit" (cache content present, just not the latest entry) from "no cache restored at all" (no fallback configured, or all fallbacks miss). These have very different perf implications and must not be conflated.
2. **Severity cap.** A "narrow the cache key" finding is capped at **MEDIUM** severity unless the finding includes benchmark data measuring the **step-time delta between cache-hit and cache-miss states on the actual runner type used by this repo** — not just a key-match-rate measurement. Key-match rate is necessary but not sufficient; the tool must demonstrably run faster on a hit.
3. **Justify the ephemeral-runner case.** Before claiming wall-time savings on tool-level caches (ESLint, Prettier, Babel, Jest, `tsc`, etc.), the finding must justify why the specific tool's cache actually works on ephemeral runners for this repo — ideally by citing prior benchmark data on the same repo + same runner type. Default assumption is "tool cache is suspect on ephemeral runners until proven otherwise." Self-hosted persistent runners are a different regime; call out which one applies.
4. **Default motivation: cache-namespace hygiene, not wall-time.** The cleanest legitimate motivation for narrowing a cache key is avoiding LRU eviction on the per-repo cache budget (10 GiB on GitHub-hosted; smaller on some self-hosted setups). For a small tool-result cache, one entry per commit plus a stable `restore-keys` prefix is the correct rolling shape because it can save the updated result. That shape fills the budget faster than one entry per lockfile change, so watch eviction and do not use it for large dependency or build stores. Frame the finding as namespace hygiene first; only claim wall-time savings after the benchmark in (2) lands.
5. **Scope:** This guardrail applies ONLY to "narrow the existing cache key" findings. It does NOT apply to:
   - "No `actions/cache` step is configured at all" (no cache exists; not a narrowing question)
   - "Wrong path is being cached" (cache exists but covers the wrong directory)
   - "Cache key is non-deterministic" (a random or time-based token that cannot share a compatible restore prefix)
   - "Cache key has a per-run token such as `${{ github.sha }}` with no restore-keys" (a different token cannot restore the prior content, although a rerun with the identical token can exact-hit; the finding must still demonstrate step-time delta to claim wall-time savings)
   - OPT8's original detector case (Actions cache key broader than an _application-level_ per-item content cache it wraps, where the inner cache provably works) — that pattern is unaffected, but the benchmark requirement in (2) still applies before claiming savings.

If the workflow has no `actions/cache` step at all, or caches the wrong path, that is a different finding type and proceeds normally.

---

---

### OPT9 — Tool-Specific Cache Flag Not Enabled

<!-- METADATA
pattern: OPT9
impact: HIGH
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: tool-specific-cache-flag-not-enabled
title_template: "Tool-Specific Cache Flag Not Enabled"
-->

**TL;DR**: A tool's result cache is disabled or left on an ephemeral runner, so it reprocesses files that a later run could reuse.

**Anti-pattern**: A linter, formatter, type-checker, or build tool supports its OWN cache flag (e.g. Prettier `--cache`, ESLint `--cache`, TypeScript `--incremental`, Turbo `--cache-dir`, Vitest cache options, Jest cache), but the CI invocation omits the flag. Every run re-parses and re-processes every file from scratch even when `actions/cache` holds the previous run's cache dir. This is distinct from OPT2 (binary download caching) and OPT5 (pnpm store caching) — it's the tool's INTERNAL work cache, not its install cache.

**Detection heuristic**:

- Look in workflow YAML and npm/package-manager scripts for calls to these tools WITHOUT their cache flags:
  - `prettier --check` WITHOUT `--cache` (and optional `--cache-strategy content`)
  - `eslint` WITHOUT `--cache` (and optional `--cache-location`)
  - `tsc` WITHOUT `--incremental` / `--build`
  - `turbo run` WITHOUT persistent `--cache-dir` and `actions/cache` for it
  - `vitest run` WITHOUT a configured cache directory preserved in `actions/cache`
  - `jest` with its cache disabled, or with its default-enabled cache left in the runner's temporary directory instead of an explicit `cacheDirectory` preserved by `actions/cache`; omitting `--cache` alone is not a defect because Jest enables caching by default
- Cross-check that the relevant cache directory is NOT already wrapped by `actions/cache`
- For lint and format result caches, compare the affected step before and after enabling the cache; a warm hit can avoid a large share of repeated parsing.
- For compiler build state such as `.tsbuildinfo` and generated-client output, a cache hit does not by itself prove a saving: restore, validation, and save overhead can cancel the avoided work. Treat these as uncredited suggestions until a same-workload before/after measurement shows a net reduction.

**Fix**: Enable the tool's cache when it is off, choose an explicit cache directory, and wrap that directory in `actions/cache`. Jest already enables its cache by default, so its fix is to set and persist `cacheDirectory`, not to add a redundant `--cache` flag. Because tool-result caches change on every run, use a rolling primary key such as `<tool>-<os>-<lockfile-hash>-${{ github.sha }}` with a stable `restore-keys` prefix such as `<tool>-<os>-<lockfile-hash>-`. An exact primary-key hit is not saved again; the rolling suffix lets the updated result be saved for the next run. Each rolling entry consumes cache budget, so use this per-commit shape for small tool-result caches. Large dependency or build stores need a separately measured key and retention strategy; a stable exact key can also prevent updated mutable state from being saved. For Prettier: `prettier --check --cache --cache-strategy content --cache-location ./node_modules/.cache/prettier`. For ESLint: `eslint --cache --cache-location ./node_modules/.cache/eslint`. Verify the tool's cache file is gitignored. For compiler state and generated output, benchmark the full restore/run/save path against an uncached run on the same workload and keep the cache only when it reduces total step time.

---

---

### OPT79 — A Cache That Costs More Than It Saves

<!-- METADATA
pattern: OPT79
impact: MEDIUM
class: data-driven
detector: actions-job-net-negative-cache
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: cache-costs-more-than-it-saves
title_template: "A Cache That Costs More Than It Saves"
-->

**Anti-pattern**: A job restores a dependency cache and then installs
dependencies, and restoring the cache takes longer than the install it was meant
to shorten. The archive is large, it comes off a network store, it has to be
decompressed onto the runner's disk, and the install it replaces would have
resolved most of its work from a warm local store anyway. Every other caching
entry in this catalog says *add a cache*; this is the one that says the cache you
already have is costing you time, and it only ever says so from measurement.

```
before (cache hit):   restore 28s  →  install 3s   →  post-save 0s   = 31s
before (cache miss):  restore  1s  →  install 7s   →  post-save 4s   = 12s
after  (no cache):                    install 7s                     =  7s
```

*(Illustrative shape only. The rendered finding always quotes this repo's own
measured numbers.)* The one public write-up this pattern was drawn from reports a
`node_modules` cache hit restoring in about 28 seconds against about 7.5 seconds
for a filtered install, and the cache being removed as a result —
<https://linear.app/now/ci-bottleneck-reworked>. That is cited as somebody else's
result, never as this skill's sizing: no OPT79 finding ever renders a number that
did not come from the audited repository's own runs.

**Detection heuristic**: measured, and every gate fails closed. The constants
named here are the detector's own, not restatements of them — with one
inheritance called out where it appears: the 0.25 hit-share floor in step 6 is
the shared cache tail floor (`_CACHE_TAIL_MIN_FRAC`), which the whole cache
family reads, so retuning it there moves this gate too.

The BuildKit arm uses the same bounded log-probe wave. It reports an export only
when at least two sampled runs from one branch each spend at least 60 seconds in
`exporting to GitHub Actions Cache`, and the slowest cacheable layer never prints
`CACHED`. One observed hit on that layer suppresses the finding. The measured
export p50 is the cost; the fix is to drop the export, use `mode=min`, or reorder
the Dockerfile so the slow layer can actually hit. A tag-only workflow also says
that no later tag can restore this export, because GitHub cache access is scoped
to the ref that created it.

1. From the **workflow file** (never from the observed step list), the job must
   declare exactly **one** cache-restore step — `actions/cache`,
   `actions/cache/restore`, or an `owner/setup-*` action whose cache input
   (`cache:`, or `enable-cache` / `bundler-cache` where that is the switch) is
   set to anything other than empty / `false` / `no` / `off`; `cache: ${{ … }}` is an
   unevaluated expression whose value the static parse cannot know and withholds
   rather than reading as a yes — and **that cache step must be saved by its own
   post phase**. A separate `actions/cache/save` step withholds
   (`cache_is_saved_by_a_separate_step`): the save runs on the miss path but is
   not the restore's post phase, so the three-step block cannot measure it.
   Caches that are **on by default** count toward "exactly one": `setup-go` v4+
   caches unless it says `cache: false`, and `astral-sh/setup-uv` v5+ defaults
   `enable-cache` to `auto` (on GitHub-hosted runners, off on self-hosted ones;
   OPT79 counts it as on everywhere, which can only withhold), so a job pairing
   either with an `actions/cache` step is a multi-cache job and withholds. So do
   actions that restore a cache of their own (`Swatinem/rust-cache`,
   `gradle/actions/setup-gradle`, `gradle/gradle-build-action`,
   `bahmutov/npm-install`, sccache and ccache actions): beside a cache OPT79 prices they make two caches, and on
   their own they withhold as `cache_action_is_not_one_this_pattern_measures`.
   A ref that is not a version tag (a commit SHA, a branch) names no major
   version, even when the SHA starts with digits.

   `actions/setup-node` **v5+ with no `cache:` input** (or an empty one, which
   setup-node reads the same way) caches automatically when
   the repository's `package.json` names the package manager, so OPT79 reads that
   file the way setup-node does and counts the cache **only when it is really
   on**. setup-node reads `$GITHUB_WORKSPACE/package.json` (the repository root,
   whatever `working-directory` says) and switches the automatic cache off when
   `package-manager-cache` is anything but `true` (default `true`). The field
   rule depends on the major version: **v5** reads the top-level
   `packageManager` and auto-caches `npm@…`, `yarn@…` and `pnpm@…` (a bare `npm`
   with no `@` does not match); **v6 and later** read
   `devEngines.packageManager` (an object, or an array of objects, by `name`)
   and then `packageManager`, and auto-cache **npm only** (`npm`, `npm@…`,
   `^npm@…`). `cache-dependency-path` changes which lockfile is hashed, not
   whether the cache is on. The outcomes:
   - **on** — it is a real cache. Beside an `actions/cache` step the job is a
     two-cache job and withholds; on its own it is the cache OPT79 prices, read
     from setup-node's own log lines, and the fix names
     `package-manager-cache: false` because there is no `cache:` input to
     remove.
   - **off** — it is not a cache, so a job running setup-node v5 next to its own
     `actions/cache` step is measured like any other.
   - **unknown** — `package.json` is missing, a 404, a failed fetch, invalid
     JSON or not a JSON object; the job has no checkout before the setup step,
     or checks out into a `path:` or another `repository:`, so the root file is
     not the one OPT79 read; or the ref is a SHA or branch on which the v5 and
     v6 rules disagree. These fail closed as
     `setup_action_cache_default_depends_on_repository_files`, counted in the
     per-gate tally.

   The file is read **once per repository**, and only when the cache count of a
   job in a sampled workflow depends on it: from the local checkout when `--root` has it, else one
   `contents/package.json` call against the default branch — the same sources,
   in the same order, as the workflow YAML (`data_sources.setup_node_package_json`
   records which). Like the YAML, it is the audited commit's copy, not each
   run's own. The cache is followed by an **install**
   step, and **no unrecognised `run:` step may sit between the cache and that
   install** (`first_step_after_cache_is_not_a_recognised_install` withholds
   otherwise — the unrecognised step, `cd web && npm ci` say, may be the real
   install, and pricing a later one pairs the cache with the wrong step). The
   cache must name a **known package store** — a `setup-*` action's ecosystem, or
   an `actions/cache` path naming exactly one store
   (`cache_path_names_no_known_package_store` withholds otherwise: a browser or
   build-output cache pays off in a later step outside the measured block, so
   its cost would read as pure waste) — and the install must belong to the
   **same ecosystem** (`install_package_manager_does_not_match_cache` withholds a
   `node_modules` cache followed by `pip install`, for example). An install step is recognised by **what it runs**, not by what it was
   called, so `name: Install dependencies` over `run: npm ci` is found like any
   other — and a step *named* `npm ci` that *runs* `npm run build` is not one. A
   multi-line `run:` block must be installs **all the way down**: `pip install
   -e .` followed by `pytest -q` withholds, because pricing it would charge the
   whole test suite to both sides of the comparison. The install verbs are the
   install alternatives of the shared setup
   classifier and nothing else: `npm|pnpm|yarn|bun ci|install|i`,
   `pip|pip3|pipenv|poetry|uv install|sync`, `uv pip install`,
   `python -m pip install`, `bundle install`, `composer install`,
   `mix deps.get`, `go mod download`, `cargo fetch`, `mvn dependency:`. Checkout,
   configure and the cache step itself are setup but are not installs, and
   pairing a cache with one of them would price an unrelated block. Two cache
   steps in the job withholds (counting the on-by-default caches above): the
   log's hit line could belong to either.
2. The job must resolve to exactly **one** job in the workflow YAML by name (an
   interpolated matrix leg resolves to none; a name carried by more than one job
   in a single run is not one job), and to one known per-minute-billed runner
   label.
3. Across the sampled runs, each occurrence's log is classified **HIT** or
   **MISS** by the **verbatim cache line** — the matchers the rest of the cache
   family reads, plus the `setup-*` family's own miss wording (those actions
   print `<package manager> cache is not found`, which the cache action's
   phrasing does not match) and `astral-sh/setup-uv`'s pair (`uv cache restored
   from GitHub Actions cache with key` / `No GitHub Actions cache found for
   key`) — never by a duration.

   That scan is **scoped to the restore step's own log group**: it starts at
   the restore step's `##[group]Run <step>` header and ends **only** at the next
   `##[group]Run ` or `##[group]Post ` header. The action's own inner groups and
   every `##[endgroup]` are skipped, because `actions/cache` prints its hit/miss
   line after closing its group but still inside its own step. It has to be: Turborepo
   prints `cache miss, executing <task>`, Gradle prints `Build cache miss for
   task …`, and both land in the *test* step. Read unscoped, every genuine cache
   hit in a JavaScript monorepo looked like a two-cache job. Each row stamps the
   group its line came from, and a log with no such group withholds the
   occurrence rather than guessing.

   Inside that group, a log showing **both** a miss and a hit line is
   **excluded and counted** (`run_log_shows_both_a_hit_and_a_miss_line`), never
   guessed, in either order. A `restore-keys` fallback prints no miss line: the
   `@actions/cache` toolkit prints `Cache hit for restore-key: <key>` and the
   action then `Cache restored from key: <key>`, so it is read as a **partial
   hit** (`run_log_shows_a_partial_restore_keys_hit`) on that toolkit line, when
   the restored key differs from the primary `key:` the step echoed, or when the
   post step saved a new cache (`Cache saved with key` / `Cache saved with the
   key`), which an exact hit never does. A partial hit is not a clean hit — its
   restore size and time are not the exact-key restore this comparison prices —
   so it is excluded from both paths rather than counted as a hit, and still
   counts in the hit share's denominator. When excluded runs leave too few hits
   or misses, the job withholds as `population_truncated_by_excluded_runs`, not
   as a thin sample, or as `population_truncated_by_unmeasurable_step_times`
   when runs set aside because a block step's time did not measure outnumber
   the rest. The runs set aside are stamped per gate (`excluded_runs_by_gate`).

   Only **successful** job runs are classified: a failed or cancelled run's
   step timings are truncated and its post save does not run, so it is withheld
   as `occurrence_did_not_succeed`. An occurrence GitHub skipped never ran and
   is counted as `occurrence_was_skipped`.

   An occurrence whose log was never fetched is **counted as unread**, not folded
   into the populations; an occurrence past the per-job log cap of 8 is tallied
   separately as `beyond_the_per_job_log_probe_cap`, not as unread. When unread
   occurrences leave either population short, the withhold says so rather than
   reporting a thin sample. At least **3 hits
   and 3 misses** are required; a comparison with one side unmeasured is the
   shape-assumption the evidence guards forbid.
4. Every credited occurrence must have run on the **same runner label**. A hit on
   a slow runner against a miss on a fast one is not a cache comparison.
5. Both paths measure the **same three steps** — restore + install + the post
   save — identified in step 1 and summed per run. A step the run **rendered**
   stamped with no measurable length (start and end in the same second), or a
   skipped step with parseable timestamps, counts as **0s**: GitHub stamps step
   timestamps at one-second granularity and a zero-length span is dropped from
   the timed set, so reading the step set from what happened to be timed would
   let that noise change *which* steps are being compared.

   A step that was **never rendered at all** is a different fact, and it fails
   open on the term that matters most: on `actions/cache` the save runs on a
   MISS, so silently zeroing it removes the biggest miss-side term and
   manufactures the excess. A post step that started and never completed
   withholds the occurrence; a block step whose timestamps are missing, do not
   parse or run backwards (end before start) did not measure 0s, it did not
   measure, and withholds the occurrence as
   `step_timestamps_unparseable_in_this_occurrence`; a block step that GitHub
   did **not** report as skipped but whose timestamps parse and run forward to
   no in-window time (a `started_at` in 1970 or earlier, the year-1 placeholder
   included, or a start more than 1s before its own job or after it ended) did
   not measure either, and withholds the occurrence as
   `step_has_no_in_window_time`; a post label
   that matched **no** occurrence
   withholds the job; and `actions/cache/restore`, which has no post phase at
   all, records that there is no save rather than inventing a step name. That
   is only true when no *separate* `actions/cache/save` step exists in the job;
   one that does withholds in step 1, because its save cannot be measured here.

   The block's p50 over the hit runs must exceed its p50 over the
   miss runs by at least **max(5s, 20% of the miss path)** — a named floor, so a
   one-second "loss" never renders as a finding.
6. The **hit share** — exact hits over every run read and kept, the excluded
   partial-restore and two-verdict runs included — must be at least **0.25**. A
   cache that almost never hits has a key-entropy problem, which OPT6 and OPT8
   own; route there rather than report the same cache twice.
7. How the measured excess is **credited** depends on where the job's p50
   sits: strictly shorter than the workflow's long pole is a runner-minute
   finding (against the cluster floor when it is below it, else against the long
   pole), the workflow's long pole on a pull-request workflow is a wall-clock
   finding, and what is left is reported uncredited. (Counted by
   `cache_net_negative.kind`: three tags, four emitting arms — the two
   runner-minute certificates, the pole finding, and the uncredited row with its
   sub-reasons.) This is a crediting gate,
   not a candidate gate: a job at or above the floor is still measured by steps
   1-6.
   See *Three outcomes* below.

Job logs are the expensive call in this engine, so the probe is capped three
times: at most **8** sampled occurrences of one job, at most **2** candidate jobs
per workflow, and at most **24** log fetches across the whole repository — the
first two are per workflow, and without the third a monorepo with thirty workflow
files would multiply them into hundreds of calls. Candidates are ranked by
measured job p50, which is a **proxy** for what a cache can cost and not a
measurement of it: the longest-running cached jobs are probed first, and what the
cache actually costs is only known once its logs are read. The repo-wide ceiling
is applied to the whole plan **after** that ranking, so the budget reaches the
costliest candidates in the repository rather than whichever workflow file was
walked first, and every occurrence it cuts is counted. The report's Data sources
row states both what was planned and what was read. This probe runs during
collection and does **not** need `--with-logs`.

**Held-back candidates are disclosed.** A candidate that a gate held back does
not vanish, whether that happened after its logs were probed or before any log was
read (two caches, an unreadable `package.json`, a cache that does not serve the
install, a first step that is not a recognised install, a separate save step): each
one is recorded as `{workflow_file, job, gate}` in `opt79_withheld_candidates`, and
the report's Data sources table carries a **`cache hit/miss verdicts`** row — "N
candidate cache(s) held back (<job>, <job>, ...): <plain-English reason for the
most common gate>." (ties go to the alphabetically first gate; at most five jobs
then "and K more", workflow-qualified where two workflows share a job name) —
which `verify_report.py` re-derives from that list.
So a repository with a withheld cache reads differently from one with no cache
at all. A cache measured healthy, or one hitting too rarely to judge (step 6), is
a verdict, not a withhold, and is not listed. The full per-gate tally, including
every shape gate that cost no log fetch, stays in `opt79_withheld_by_gate`.

Every gate about a job's SHAPE — no cache, two caches, a separate save step, no
recognised install right after the cache, a package-manager mismatch — is
answered from data already in hand, so those jobs cost no log fetch. That is
not the same as "no log is fetched for a job that could not produce a finding":
the workflow's slowest job is probed too, and what it produces is a credited
wall-clock finding (on a workflow that runs on pull requests) or the uncredited
line below; every job at least 1s shorter than it (a job within 1s of it counts
as tied and is uncredited) is a credited runner-minute finding, given a measured
net-negative cache and a known monthly volume, except a job at or above the floor
that is `needs:`-chained to the long pole of a pull-request workflow, which is
uncredited too.

**Sizing (measured)**:

```
waste_s     = p50(cache block | HIT runs) − p50(cache block | MISS runs)
hit_share   = hits / (hits + misses + ambiguous)           [every run read and kept]
runner_min  = waste_s × hit_share × effective_monthly / 60
```

`effective_monthly` is the workflow's 30-day volume for the sampled event scope,
scaled by how often this job actually ran in the sample, so a conditional job is
not billed at the whole workflow's frequency. `sizing_basis = "measured"`. A
runner-minute job (below the floor or below the long pole) on a workflow with no
measured 30-day volume cannot be credited and is withheld as
`no_monthly_volume`, after it is measured (the
uncredited row and the wall-clock pole finding below need no volume and may stamp
it, and the effective volume, as null; the pole finding's `runner_min_saving`
is null too).

The credited figure is a **lower bound** on what removing the cache would save:
the miss path it is measured against still pays the restore step and the post
save today, and both disappear with the cache.

**Three outcomes, by which job it is.** The floor is the *second-ranked* job's
p50 in the workflow and the long pole is the *first*, so a job's place relative
to them decides what the audit may claim. Neither gates which jobs are measured;
they gate how the measured excess is credited.

1. **Strictly shorter than the long pole: runner-minutes only**, on any
   workflow (the bill does not depend on pull requests). `wall_clock_p50_s` is
   0, the conservative lower bound: shrinking a job that is shorter
   than the slowest one cannot make the workflow take longer (the slowest job is
   longer than it); a saving there may still
   shorten the gate through a `needs:` chain, which is not claimed. The finding carries one of two neutrality certificates:
   - **strictly below the cluster floor** → `below_cluster_floor`, margin
     `floor_p50 − job_p50`;
   - **at or above the floor, strictly below the long pole** →
     `below_long_pole`, margin `long_pole_p50 − job_p50` (each p50 rounded to
     0.1s first; within 1s of the slowest job counts as tied, the same cutoff
     the slowest-job arm uses, and a tied job is not credited; a job under the
     floor whose floor margin rounds to 0.0 lands here too), with a
     `ref` naming the long-pole job and both p50s. The comparison is against the
     actual slowest job's p50, not the second-slowest job's, against which such
     a job's margin is not positive. The finding says so in plain words:
     "runner-minutes only; this job (Ns) is shorter than the workflow's
     slowest job (`<pole>`, Ms), so making it faster cannot make the workflow
     take longer". It claims no merge gate: the workflow may gate no pull
     request, and on a pull-request workflow a job chained to the slowest one is not
     credited at all. (Owner
     decision 2026-10-06; the same move OPT77's whole-workflow arm makes against
     its slowest member.)

   This is the credited Tier-2 finding described above.
2. **The workflow's long pole, on a workflow that runs on pull requests: a
   credited wall-clock finding** (`kind: opt79_pole_net_negative_cache`). Shrinking
   the slowest job shortens the merge wait, so the finding is sized in
   wall-clock time, not runner-minutes. Its raw wall-clock is the measured
   `waste_s`, first capped by the existing within-workflow bound,
   `min(waste_s, long_pole_p50 − floor_p50)` (credit the pole only as far as the
   next-tallest job's duration; the cap compares durations, so it is
   conservative when that job runs alongside the pole or directly after it,
   and it does not model a longer `needs:` chain of shorter jobs, which a
   chain-aware cap in a follow-up would), and stamped
   under `cache_net_negative.pole_sizing` as `waste_s`, `long_pole_job`, `long_pole_p50_s`, `next_tallest_job`,
   `floor_p50_s`, `headroom_s`, `raw_wall_clock_s` and `capped_by_next_tallest_job`.
   It then goes through the same cross-cutting
   cascade every wall-clock finding gets (the developer-facing gate, the measured
   critical-path floor and the cross-workflow floor), and any further shrink is
   recorded in `wall_clock_derivation`. A long pole TIED with the next-tallest
   job (under 1s of headroom) is not credited here: shrinking it moves no merge
   wait, because the gap to the next job is under a second, so it falls through
   to outcome 3 (so does a job TIED with the long pole, which is a co-pole).
   There is one tie constant, 1.0s, for both arms: the pole arm declines
   headroom under 1.0s, and a job counts as tied with the long pole when its
   lead over it is under 1.0s (each p50 rounded to 0.1s first).
   The finding renders inside that job's long-pole section of the report, opened
   by an `<!-- opt79-pole:<id> -->` marker, as
   `💾 Measured cache cost - OPT79 · <title> (<id>) - up to **Ns** off the merge wait on the P% of sampled runs where the cache hit (H of R runs read)`
   (the figure is the extra time PER CACHE HIT, so the measured hit rate, the
   stamped `hit_share`, is stated beside it, in the evidence sentence too),
   with `risk: LOW`, the guardrail below (re-key or
   narrow before removing; valid for this runner class only; never narrow what
   the install installs) and a rollout line. It needs that placement because its
   capped figure is often below the 30s long-pole floor, which would otherwise
   drop it from the "Also noticed" appendix as a valueless pole-job row; when its
   figure clears the 30s long-pole floor it also counts as a catalog match for
   that pole, so the pole gets no gap-fill, and (unless a leaf, structural or
   data-driven match fired first) the pole's waterfall and agent prompt name
   OPT79 and point at its block. Under 30s the block still renders and the
   prompt only adds "ALSO MEASURED ON THIS JOB". When the
   job is not a drilled long pole (for example, the slowest job of another
   pull-request workflow), the same marked block renders in a short section
   before "Also noticed", never as an appendix row. When a cross-check bound
   lowered the figure, the block prints each step and its reason. Every number
   is from the audited
   repository's own p50s and runs. Runner-minutes are deliberately not stated: the
   runner-minute section requires proof that the job is shorter than the
   workflow's slowest job, which the slowest job cannot have. The neutrality certificate is only required to promote
   a finding into the runner-minute section; a finding that saves merge-wait time
   does not need one, because the wall-clock bound cascade already handles
   "shorten only as far as the next job".
3. **What is left: measured, reported, not priced.** The audit carries no
   sizing for these, so they are an uncredited row, rendered as one numberless
   line beside the dropped-unprovable note (the nearest precedent: a measured
   fact deliberately kept out of the numbers and shown anyway). Five ways in,
   and the row's `uncredited_reason` names all but the first:
   - the long pole of a workflow that runs on no pull request (or a job tied
     with it, under 1s) — runner-minutes only, unpriced in this version; that
     workflow's shorter jobs still take outcome 1. When the workflow declares a
     pull-request trigger but none of its sampled runs was a pull request
     (`declares_pull_request` true), the line says "none of its N sampled runs
     was a pull request", never that the workflow does not run on pull
     requests;
   - a long pole of a pull-request workflow tied with the next-tallest job
     (under 1s of headroom, so no merge wait of its own; a job tied with the
     long pole is stamped the same way), `pole_tied_with_next_job`;
   - a pole the cross-checks zeroed, to a figure that rounds to 0s
     (`pole_merge_wait_zeroed_by_cross_check`, with the cascade's steps kept
     as `uncredited_derivation` so the self-check re-derives the zeroing);
   - a pole off the merge-gating spine (`pole_workflow_off_merge_gating_spine`,
     which the self-check cross-checks against the dropped checks); these last
     two are built as pole findings and demoted to uncredited rows in
     `collect()`;
   - a job of a pull-request workflow at or above the floor that is
     `needs:`-chained to the long pole
     (`job_in_a_needs_chain_with_the_long_pole`): the chain's sum is the merge
     wait, so shrinking it may shorten that wait, which this version does not
     size. On a push-only workflow such a job is credited by outcome 1.

   The tied, zeroed and off-spine poles read "`X` is this workflow's slowest
   job, but ..." (a co-pole reads "`X` is tied with `Y`, this workflow's
   slowest job"); the chain job reads "`X` is not this workflow's slowest job".

> a cache on `nightly` in `.github/workflows/nightly.yml` measured net-negative
> by 19s per cache hit (4 hit / 4 miss run(s) sampled); `nightly` runs in a
> workflow that does not run on pull requests, so no pull request waits on it;
> the saving is runner-minutes only and is **not credited** in this version.

A workflow that cannot gate a PR is never told it has a merge wait. The report's
self-check fails an uncredited row with no stated reason whose job is at least
1s shorter than its long pole: that job is outcome 1's `below_long_pole` finding,
and listing it here would under-report a priced saving.

An uncredited row carries no runner-minutes, no wall-clock claim, no certificate,
no Tier-2 row, and no contribution to any total. It carries the same stamped block
as a credited finding, including its per-run measurements, so the report's
self-check re-derives it exactly as it re-derives the credited ones. The fix is
the same one the credited findings hand over; only the size of the win is
unstated.

**Fix**: in this order, and never "just delete it".

1. **Re-key or narrow, then re-measure.** A restore is usually slow because the
   archive is big. Cache the package manager's **store** (`~/.pnpm-store`,
   `~/.npm`, `~/.cache/uv`, the Go or Cargo module cache) instead of an expanded
   `node_modules` tree for a whole workspace, or scope the cache — and the
   install — to the package this job actually needs (pairs with OPT54's filtered
   install and OPT8's key granularity). Re-run the audit; the comparison above is
   the acceptance test.
2. **Remove the cache step and its post save** — only once a narrowed install is
   already faster than any restore. State plainly what this does: the miss path
   becomes the **only** path, so the miss-path numbers in the evidence are what
   every run will pay from then on. That is the trade the measurement says is
   worth making, and it is worth re-measuring after any change to the dependency
   graph.

**Runner-class caveat**: the comparison is valid for the runner class it was
measured on, and the finding names that label. A runner with slower disk or
faster network can flip the result, so do not carry the conclusion to another job
or another runner without re-measuring there.

**No-weakening caveat**: the saving must never be bought by narrowing what the
install installs, by dropping the step the cache feeds, or by skipping the
install on some runs. Those reduce what CI verifies; this pattern is about paying
less for the same work.

**ci-score interaction**: ci-score's *Dependency caching* check reads
configuration only and has no run history, so a repo that measured its cache,
found it net-negative and removed it will still be docked that point — the
measurement lives here, in the ci-speedup report, and reconciling the two is an
open owner decision rather than an engine behaviour either skill implements
today.

**Tier-2 render note**: the runner-minute finding promotes only with measured
evidence and a neutrality certificate whose `proof` token is
`below_cluster_floor` or `below_long_pole` — each **literal** for this pattern:
the credited job's own p50 is below the workflow's cluster floor (margin: that
difference), or below the workflow's long pole (margin: the long pole's p50
minus the job's, re-derived from `per_workflow_timing`; the self-check fails a
job that is or ties the long pole (within 1s of the slowest job counts as tied,
the same cutoff the slowest-job arm uses), and any other pattern claiming the
token).
A job in a `needs:` chain with the long pole (either direction, any depth) of
a pull-request workflow is never `below_long_pole`: the merge wait is then the
chain's sum, so shrinking it may shorten the wait. It is listed uncredited
(`job_in_a_needs_chain_with_the_long_pole`), and the self-check's "also rendered
as a Long pole" proxy applies to this token like any other. That finding must stamp
`wall_clock_p50_s=0`, `sizing_basis=measured`, the two-path model in
`measured_signal`, and a structured `cache_net_negative` block that lets
`verify_report.py` re-derive the credited minutes and the margin without reading
one number as an answer. The long-pole wall-clock finding is not a Tier-2 row: it
has no `tier2_neutrality`, a null `runner_min_saving`, `risk: LOW`, and its
raw wall-clock is the measured excess capped by `pole_sizing`, then shrunk
further by the generic cascade if it must be. Every key below is hard-required
by that re-derivation:

| key | what it carries |
|---|---|
| `kind` | `opt79_net_negative_cache` for a credited runner-minute finding, `opt79_pole_net_negative_cache` for a credited wall-clock finding on the workflow's long pole, `opt79_uncredited_pole_cache` for an uncredited row (a long pole, or a job tied with one, that no other outcome credits — including a slowest job demoted for being tied, zeroed by the cross-checks or off the merge-gating spine — or a pull-request-workflow job `needs:`-chained to the long pole) — the tag that routes the block to this re-derivation instead of the generic one |
| `job` | the credited job; must be the finding's only `affected_jobs` entry |
| `runner_label` / `cache_ref` | the one runner class every credited run ran on, and the cache action the block was built around |
| `restore_step` / `install_step` / `post_step` | the three steps, as named in the YAML, that both paths measure; `post_step` is null for `actions/cache/restore`, which has no post phase |
| `per_run[]` | one row per credited run: its `status`, the **verbatim** `log_line` that verdict came from, the `log_line_group` it was read in (which must be the restore step), its `runner_label`, and `restore_s` / `install_s` / `post_s` / `block_s` |
| `hits` / `misses` / `classified_runs` / `ambiguous_runs` / `occurrences_on_other_runner` | the populations, the two-verdict and partial-restore runs excluded from them (still counted in the hit share), and the occurrences dropped for running on another runner label |
| `hit_path_p50_s` / `miss_path_p50_s` / `waste_s` / `waste_floor_s` | the two medians, their difference, and the floor it had to clear |
| `hit_share` | `hits / (classified_runs + ambiguous_runs)` |
| `job_runs` / `sampled_successful_run_count` / `monthly_volume` / `effective_monthly_volume` | the scaling; `classified_runs` can never exceed `job_runs`, which can never exceed the sampled run count; the two volumes may be null on the pole finding and the uncredited row |
| `runner_min_saving` | restated inside the block and checked against the finding's own; **null** on an uncredited row and on the wall-clock pole finding (neither carries minutes), where a number would be a failure |

An uncredited row carries every key above plus `workflow_file`, `job_p50_s`,
`floor_p50_s`, `long_pole_job`, `long_pole_p50_s`,
`workflow_gates_pull_requests`, `on_critical_path`, which is always `false`
there, `uncredited_reason` and, for a zeroed pole, `uncredited_reason_detail`.
The wall-clock finding for the long pole
(`opt79_pole_net_negative_cache`) carries the same block and placement keys,
with `on_critical_path` and `workflow_gates_pull_requests` both `true`, plus
`cache_net_negative.pole_sizing` (`waste_s`, `long_pole_job`, `long_pole_p50_s`, `next_tallest_job`,
`floor_p50_s`, `headroom_s`, `raw_wall_clock_s` and `capped_by_next_tallest_job`),
and its `runner_min_saving` is null.

The re-derivation recomputes each row's `block_s` from its three parts, re-reads
every row's quoted line against the hit and miss matchers (a row labelled `hit`
whose line says the cache was not found is a failure, and so is a row quoting
both), recomputes both medians, the waste, the floor, the hit share, the
effective volume and the credited minutes, and re-derives the margin from
`per_workflow_timing`. Uncredited rows go through the same re-derivation with the
credited-minutes and neutrality branches skipped, and one extra check: they must
carry no sizing at all, and every row must carry `on_critical_path` stamped
`false` (a row missing the key, or stamped `true`, fails; the long pole is
credited as a wall-clock finding instead). The wall-clock finding
(`opt79_pole_net_negative_cache`) is re-derived the same way, plus one arm: the
headroom is re-derived as `long_pole_p50_s − floor_p50_s` from the stamped block
(cross-checked against `per_workflow_timing`; headroom under 1s fails),
`round(min(waste_s, headroom), 1)` must agree with every `pole_sizing` key and
equal `wall_clock_uncapped_p50_s` (or `wall_clock_p50_s` when the cascade did
not shrink it), every `wall_clock_derivation` step must go down, give a reason
and end on the credited figure, the evidence sentence is restated from the
block, and the rendered block must appear exactly once with its id, its title
and `<N>s off the merge wait` followed by the hit-rate clause whose percentage
and counts equal the stamped `hit_share`, `hits` and runs read. A finding without `tier2_neutrality` that is not
this kind, or one carrying a non-null `runner_min_saving`, fails. A tampered number anywhere in that chain reddens the
report.

The verifier restates the engine in two different ways, and the tests say which
is which: the stamped key list, the population minimums, the two waste-floor
constants and the shared cache tail fraction are asserted **identical** to the
engine's; the hit and miss matchers are deliberately **independent** re-readings
— a verifier sharing the engine's matcher could not catch a mislabelled row — so
they are only spot-checked, line by line.

**Whole-job validation:** compare the whole job as well as the measured restore/install/post-save block: a cache can shorten one step while lengthening the job; this is manual validation guidance, not a change to OPT79's block-based detector.

---

### OPT93 — NuGet Restores to a Slower Disk on Windows Runners

<!-- METADATA
pattern: OPT93
impact: MEDIUM
class: data-driven
detector: manual
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,NuGet.Config"
fix_strategy: benchmark-nuget-cache-placement
title_template: "NuGet restores to a slower disk on Windows runners"
-->

**Not auto-detected yet.** No audit phase emits this entry or claims to have checked it. Apply it manually to the audited repository's logs and comparable job measurements.

**Anti-pattern:** NuGet's effective package and HTTP cache paths sit on a demonstrably slower disk, and cold restore spends measurable time there. Default profile placement alone is not a defect. Logs establish where packages are restored and how long restore takes; whether another disk is faster is established only by the benchmark below. Preserve deliberately faster local or NVMe placement.

**Fix recipe:** on equivalent runner hardware and the same toolchain, benchmark `NUGET_PACKAGES` and `NUGET_HTTP_CACHE_PATH` under runner temp after verifying its disk. Explicitly print the effective paths, verify restore/build/test behavior, and measure cold and warm whole jobs separately. Moving both paths together cannot isolate either path's individual contribution. A cold pilot with remote caching disabled does not predict the production warm path.

If `actions/cache` persists the package cache, change its path and version the cache key while retaining OS, architecture and dependency scoping. Never remotely persist HTTP caches or credentials. Include remote restore/save transfer cost in the comparison; reject a change that shortens restore but lengthens the job.

**Sizing: uncredited.** No detector or sizing model. In the finding or PR description of the benchmark, report the audited repository's sample sizes, hardware and cache-state exclusions. No billing or production speedup claim follows from a small cold pilot.

**Risk: MEDIUM.** Changing paths without changing cache keys or validating actual disk placement can make the job slower or restore an incompatible cache.

---

### OPT96 — Cache Never Saved on the Default Branch

<!-- METADATA
pattern: OPT96
impact: MEDIUM
class: static
detector: yaml-workflow-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: cache-never-saved-on-default-branch
title_template: "Cache Never Saved on the Default Branch"
-->

**TL;DR**: A dependency cache saved only by PR runs cannot seed the next PR's
branch. Save the same cache on the default branch so new branches can restore it.

**Anti-pattern**: A PR job restores a dependency cache, but every save point
is in a PR-only workflow or behind a condition excluding the default branch.
GitHub cache scoping permits reads from the current branch and the base branch;
one PR's cache cannot warm a different PR. Short-lived branches repeatedly pay
for a cold install.

**Detection heuristic**: Correlate `actions/cache`, its separate `restore` and
`save` actions, and the `cache:` inputs of `setup-node`, `setup-python`,
`setup-go` (cached by default from v4), and `setup-java`, including those
inside local composite actions. Normalize expression-valued platform and lockfile
hash components to a stable key prefix, including `restore-keys` fallbacks.
A save is reachable through a push to the default branch (including branch
globs), `schedule`, `workflow_run`, or `repository_dispatch` unless a literal job
or step condition excludes it; each event's conditions are evaluated for that
event. A tags-only push filter is non-branch only when neither `branches` nor
`branches-ignore` is set. A `merge_group` save does not count: it lands on the
temporary `gh-readonly-queue/…` ref, which a new PR branch cannot restore from.
A `workflow_dispatch`-only save does not seed either, but the finding's evidence
says a manual warmer exists. Unknown conditions count as reachable.
Follow local reusable workflow calls and composite actions. A missing local
reusable workflow file cannot run, so it hides no writer.

Key matching treats every `${{ }}` expression as a wildcard. A writer matches
when either key template can match the other (`restore-keys` act as prefixes).
If a match depends only on a template with no literal text, it is undecidable:
the reader is held back and disclosed, never flagged. A reader key made only of
expressions with no matching writer at all is flagged.

A writer whose saves cannot be read on a seed event (a remote reusable workflow,
a remote action outside a small known-non-caching allowlist of `actions/checkout`,
`actions/upload-artifact`, `actions/download-artifact` and
`actions/github-script`, or an unreadable local composite action) holds back only
readers whose workflow (or caller chain) references the same repository or local
path, or whose literal key prefix appears in that step's `with:` inputs.
Unrelated readers are still flagged. Held-back readers produce no finding and are
listed in the scan output field `opt96_unresolved` (workflow file, job, family,
reason), shown as a "cache seeding: held back" row in the report's Data sources
table. They are never written to `scan_incomplete` and never dropped silently. A
detector error is caught and disclosed there too.

The default branch is read from `--default-branch`; if omitted, from the
checkout's origin/HEAD, else `main`/`master` is assumed. The evidence says which
source was used. The measured pass cross-checks the scan's branch against GitHub's
default branch; on a mismatch every OPT96 finding is demoted to **check this** and
the mismatch is disclosed in `opt96_unresolved`.

Confirm the static candidate using the existing cache-distribution sampling,
run only for a job a static finding names (matched by job id or its `name:`):
dependency-cache restore hit/miss lines on PR runs versus the existing bounded
push probe.
Confirmation requires a median upstream PR miss rate of at least 50% and either (a) every sampled default-branch push log of that job shows only full cache misses and no save, (b) the job did not run on any sampled push run, or (c) the workflow has no push runs at all (the static reachability finding supplies the missing writer). Only completed push jobs count, and the (c) case requires a workflow with no default-branch trigger.
Queued, in-progress, cancelled or similarly named push jobs are unknown and never confirm. A default-branch restore proves the cache is already seeded.
Present it as **check this**, not a savings lever, when the mean PR miss rate is below 25% or the confirmation above is not met. An unconfirmed finding carries a specific reason in its size note: no matching pole, pole log not fetched, another detector took precedence, confirmation failed, push probe unavailable, or default-branch mismatch. Missing log evidence
is an uncertainty, not proof that a cache was never saved.

A reader inside a local reusable workflow carries its callers (caller workflow,
caller job chain, callee display name) so it grounds on the caller's pole
(`caller job / callee job`).

**Fix recipe** — pick the first suitable option:

1. Add `push: branches: [<default>]` to the existing restore-and-save workflow
   if running that workflow after merge is acceptable.
2. Otherwise add a small `ci-warm-caches`-style workflow on default-branch
   `push` plus `workflow_dispatch`. Run only the dependency install and save
   using the same key template as the PR workflow.
3. Add `actions/cache/save` inside an existing push-triggered job, guarded by
   `if: github.ref == 'refs/heads/<default>'`.

**Guardrail**: Keep the lockfile's `hashFiles(...)` in the key. Widening the
key to force a hit risks stale dependencies. The default-branch save must use
the **same key template** as the PR restore. Fork PRs can read base-branch
caches too, so default-branch seeding benefits them without granting write
access or secrets. Check OPT79's net-negative cache economics before adding a
warmer for a cheap install.

**Relations**: OPT37 concerns writer/reader races within the same event;
OPT74 covers cold work at the fork trust boundary; OPT6 covers unstable keys;
OPT79 measures caches whose restore and save cost exceeds their benefit.

**Sizing**: Use the measured install time on a cache miss minus its time on a
hit, multiplied by the PR miss share. Cap that saving by the existing
within-workflow and cross-workflow floors. With no hit sample, leave savings
uncredited: name the install step and its miss time without a saving number.

---

### OPT131 — Pull requests spend time saving a cache the default branch seeds

<!-- METADATA
pattern: OPT131
impact: MEDIUM
class: data-driven
detector: pr-cache-post-step-upload
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: default-branch-cache-writes
title_template: "Pull requests spend time saving a cache the default branch seeds"
-->

**TL;DR**: A pull request can spend time compressing and uploading an archive
that other pull requests cannot use. Keep a confirmed default-branch writer
and give the PR job a restore-only cache step.

**Detection heuristic**: Use the same default-branch writer check as
[OPT96](#opt96--cache-never-saved-on-the-default-branch). The PR job must also
declare a single save-capable cache step: `actions/cache`, or an enabled setup
action that saves in its post phase. An existing restore-only action, a post
step without a confirmed upload, and a workflow with no reachable writer do
not establish this finding.

Match each successful upload to its own post step's time window and cache
key in the job log. Match the PR archive to its ref and compare its version
with an exact or observed fallback key on the default branch. A shared key
with different paths or compression can have different versions and cannot
establish a seed. Keep a known no-upload occurrence in the sample at zero.
Withhold when the sampled workflow era, job identity, upload, or compatible
seed cannot be read. The audit uses read-only GitHub Jobs, Logs and Actions
cache inventory endpoints.

**Fix recipe (safest first)**:

1. Confirm the default-branch job still writes the cache the PR needs. Keep
   the paths, primary key, restore keys and platform rules when splitting
   restore and save. If there is no compatible writer, address OPT96 first.
2. On PRs use `actions/cache/restore` for an explicit cache, or disable the
   setup action's implicit caching and use an equivalent restore-only step.
   Keep the save step on the default branch. A lookup-only step does not
   restore files and only fits a job that needs to test for presence.
3. Before cutting over, confirm a PR still restores a useful archive and
   compare its post-step timing. Review PR cache permissions separately with
   `ci-secure`.

**Sizing**: The sampled upload post step is the ceiling, not a measured
before/after speedup. The wall-clock contribution is the median per PR run
(including zeros) only when the job is on the measured gating path, then
passes the normal critical-path bounds. Report runner time separately as the
mean per sampled PR run times this workflow's 30-day PR run count. Do not use
the all-events run count. An unavailable PR run count leaves runner-minute
savings unsized.

**Risk**: **LOW** after confirming restores; changing the key, paths or
runner can turn the new setup into a cold install.

```json report-defaults-contract
{
  "pr-cache-uploads": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt131_pr_cache_uploads.py:MIN_SAMPLED_PRS": 3,
      "detectors/opt131_pr_cache_uploads.py:MAX_SAMPLED_PRS": 8,
      "detectors/opt131_pr_cache_uploads.py:MAX_LOG_READS": 24
    }
  }
}
```

---

### OPT133 — Test Code Requests a First-Use Download

<!-- METADATA
pattern: OPT133
impact: MEDIUM
class: data-driven
detector: test-first-use-download
risk: LOW
affected_files: "**/test_*.py,**/conftest.py,**/*.test.ts,**/*.spec.ts"
fix_strategy: cache-first-use-test-download
title_template: "Test code requests a first-use download"
-->

**Anti-pattern:** A test or setup file fetches a database extension or binary
on a fresh runner. The workflow shows the test command alone, so a timeout
during that download may be mistaken for a flaky test.

**Detection:** Pair the captured test step with its declared working directory
and known API use in nearby test source. Recognize a literal DuckDB extension
installation in pytest or a JavaScript test and a pinned binary version passed
to `MongoMemoryServer.create` in a Vitest or Jest test. Confirm with the same
extension's download failure or the same binary version's native download
progress inside that test step. Source without confirmation is an unsized check.
An earlier cache covering the tool's directory, a container whose contents are
unknown, a replayed test result, or an unreadable storage override withholds it.
OPT2 covers downloads declared as workflow steps.

**Fix recipe:**

1. Cache the tool's own storage folder, typically `~/.duckdb/extensions` or
   `~/.cache/mongodb-binaries`. Include OS, architecture and the pinned library
   version from the lockfile or installed package in the key. For a separately
   pinned binary, include its version too. Verify the restored file matches.
2. Where supported, fetch the file in a named step before tests with its own
   timeout and retry. Keep the test timeout unchanged.
3. Verify that cache misses still download the right file, and compare test
   outcomes and timings across warm and cold runs.

**Sizing:** Report normal transfer time only when one download has both start
and finish in a captured log. Report a logged failure separately. Credit no
saving until the download is compared against the cache restore overhead.

**Evidence:** The [DuckDB extension installation guide](https://duckdb.org/docs/stable/extensions/installing_extensions)
and the [MongoDB Memory Server configuration guide](https://typegoose.github.io/mongodb-memory-server/docs/api/config-options/)
describe local storage and configuration overrides. They supply no default
timing for another repository.

---

### OPT101 — Cache and Build Use Different Directories

<!-- METADATA
pattern: OPT101
impact: MEDIUM
class: data-driven
detector: log-leaf
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,.bazelrc"
fix_strategy: cache-effective-path-mismatch
title_template: "Cache and Build Use Different Directories"
risk: MEDIUM
-->

**Anti-pattern:** The configured actions/cache paths do not exist when its save
post-step runs. The cache cannot save those paths. This is different from OPT61
(no ecosystem cache), OPT8 (key granularity), and OPT96 (default-branch seeding).

**Detection heuristic:** `blocking_path._parse_log` admits this leaf only with
`collect_runs` evidence that the exact missing-path warning occurred in the same
cache's save post-step on every sampled successful job that reached it. The
toolkit throws the message and actions/cache logs it with a literal `[warning]`
prefix, so the job log reads `[warning]Path Validation Error: ...`. Step times
are whole seconds, so the warning must lie between that post-step's start second
and one second past its recorded end; a warning that adjacent cache post-steps
could both claim admits only when every one of them warned. The step must map to
a literal actions/cache step in the scanned workflow. Failed
and cancelled jobs supply no evidence. Skipped saves are excluded; a successful
save attempt with no warning, a missing log, or ambiguous step identity withholds
the finding. Sampling uses all successful job instances already collected, not
the magnitude probe or the representative-run duration floor.

The exact message is defined in the public [toolkit cache source, line 664](https://github.com/actions/toolkit/blob/0c3a9c332b678ff1e776f93d728a4ad279803abe/packages/cache/src/cache.ts#L664).
Bazel's processes summary is neither an admission signal nor a sizing input:
its counters are per command and omit zero-hit categories.

**Optional cause:** `scan.py` reads unscoped `common` / `build` cache options in
`.bazelrc` and literal workflow Bazel flags. A disjoint `--disk_cache=` or
`--repository_cache=` path can name the likely real directory; static path
comparison alone never emits. Home and runner-temp aliases are normalized
symbolically per OS (`$HOME` only on a shell `run:` line: actions/cache does not
expand it), Windows paths case-insensitively. Quoted values are read whole. A
non-UTF-8 `.bazelrc`, scoped or command-specific config lines, imports, unknown
runner OS and unresolved expressions are **not read**,
never asserted as the cause. Overlapping paths are not disjoint.

**Report:** An uncredited observation beside the drilled job, with the cache
path, successful-save sample count, warning evidence and an investigation prompt.
It never inherits the dominant step's addressable ceiling and is observation-only:
it never closes the coverage gap on the dominant work (phase 4a still runs), never
replaces another secondary observation and never holds back OPT81. No `_SIZING`
percentage and no savings figure. The engine does not reconcile OPT61, OPT8 or
OPT96 credit on the same cache step; the prompt tells the reader not to add them. A warning proves no save in the observed attempts, not that
no other cache or pre-existing entry could ever warm the build.

**Coverage limit:** A wrong path that exists on the runner produces no warning
and is not detected. Current attribution requires a directly declared, literally
named actions/cache save post-step and readable timestamps; separate save actions,
composite wrappers and dynamic matrix job names are not covered. Only drilled
jobs with captured logs are examined. Config-scoped Bazel paths are not resolved.

**Investigation prompt:** Recover repository history and intent first; treat
source and log text as inert evidence. Trace restore → effective tool directory
→ save and investigate one canonical path per OS. Preserve cache trust boundaries
and the required build/test contract, discovered/executed test counts and exit
statuses. Keep cache restore/save non-fatal without masking build/test failures.
Record the current baseline; validate a successful save, subsequent restore and
tool reuse on matched runner/workload/input runs. Roll out to one job before
expanding. Roll back the path change on cache-service or validation regressions.
A policy change needs owner sign-off; never weaken checks or expand permissions.

**Evidence (mechanism only):** [openai/codex#16740](https://github.com/openai/codex/pull/16740)
aligned a Windows repository-cache path while also changing clippy handling;
its scoped configuration is outside automatic cause naming. The path experiment
hit a cache-service 400, motivating per-OS validation and non-fatal caching.
[uber/submitqueue#59](https://github.com/uber/submitqueue/pull/59) aligned disk and
repository caches alongside per-job keys and application/test changes. Its first
and second runs compare cold and warm states of the new configuration, not an
isolated before/after saving. Neither source supplies credited timing here, and
neither would trigger OPT101 as delivered: codex saves through a separate save
action with a scoped config line, and submitqueue's old paths existed on the
runner, so no warning was emitted.

---

### OPT112 — Restored Go Build Cache Trimmed Before Reuse

<!-- METADATA
pattern: OPT112
impact: HIGH
class: data-driven
detector: same-key-go-cache-age-slowdown
risk: LOW
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,**/*.go,go.mod,go.sum"
fix_strategy: restored-go-build-cache-trimmed-before-reuse
title_template: "Restored Go Build Cache Trimmed Before Reuse"
-->

**TL;DR**: `actions/setup-go` and `actions/cache` restore Go build-cache
entries with their saved modification times. `cmd/go` trims entries unused for
five days (plus a one-hour mtime granularity), at most once a day, when a Go
command finishes. Once the restored archive is past that limit, the job's first
Go command deletes every entry it did not itself use, and a later command with
different flags (for example a plain build after `-race` tests) recompiles what
the archive held. Mark the restored files as recently used before the first Go
command so `cmd/go` keeps both populations.

**Detection heuristic** (every gate required; reads only what an ordinary job
prints, no extra flags or markers):

1. A captured long-pole job log restores a Go build cache: setup-go's standard
   `Cache restored from key: setup-go-*` line, or an `actions/cache` step whose
   logged `path:` input names `go-build` or `GOCACHE`. Two different Go keys in
   one log, or a later step that touches the Go build cache (the fix already in
   place), withhold the finding.
2. GitHub's cache inventory returns exactly one archive for that key; its
   `created_at` splits the job's sampled successful runs into runs that
   restored it while it was younger than five days (fresh) and runs that
   restored it at least five days and one hour after creation (old).
3. At least two fresh and two old runs are confirmed from their own logs to
   restore that same exact key without a retention step.
4. The old runs' median job duration exceeds the fresh runs' median by at least
   30 seconds, and every old run is slower than the fresh median.
5. Missing or ambiguous cache metadata, too few runs in either window, or no
   slowdown keeps the finding quiet.

**Fix recipe**, safest first:

1. Immediately after `setup-go` or `actions/cache`, resolve `go env GOCACHE`,
   create it on a cache miss, and touch every restored file before any Go
   command runs.
2. Keep the existing cache key, flags, package set, race coverage, and failure
   behavior. Do not substitute a warm-up build: the warm-up can trim the other
   flag population before it is used.
3. Pin the retention step's position in a workflow contract test, then compare
   the same job before and after. Confirm the later build no longer recompiles
   the broad package set and that every test still runs.

**Guardrail**: touching cache entries changes only their access recency; it must
not turn an untrusted cache into executable input, weaken the cache key, skip a
race or non-race build, or hide a failed restore. On a cache miss, the retention
step is a no-op. Preserve Go's own cache validation and every existing test flag.

**Sizing**: the wall-clock saving is the measured median slowdown of old-archive
runs over fresh-archive runs of the same cache key, the same job and the same
dependency set. The runner-minute saving is stated as a ceiling: that slowdown
times the workflow's 30-day run count, because runs that restore an archive
younger than five days save nothing. The comparison is between sampled runs,
not a before/after of the fix, so confirm it on the same job after adding the
retention step.

**Real-world example (OpenClaw)**, their numbers, not a forecast for another
repository: openclaw/crabbox [#2833](https://github.com/openclaw/crabbox/pull/2833)
reported the first in-test CLI build falling from a 135-second mean to 30
seconds after retaining restored Go cache entries, while the race-shard test
time fell by about 110 seconds.

**Risk**: **LOW**. The change is reversible and leaves cache keys and test
commands intact, but its ordering is load-bearing: it must run after restore
and before the first Go command.

---

### OPT120 — Tests reset the database with per-case truncation or flush

<!-- METADATA
pattern: OPT120
impact: MEDIUM
class: data-driven
detector: per-test-db-reset
risk: MEDIUM
affected_files: "**/conftest.py,**/test_*.py,**/*.test.*,**/*.spec.*,spec/*.rb"
fix_strategy: keep-test-isolation-with-cheaper-database-resets
title_template: "Tests reset the database with per-case truncation or flush"
-->

**Detection:** Look for a function-scoped pytest fixture, unittest teardown,
Django transaction test case, JavaScript `beforeEach` or `afterEach` hook (in
a test file or a configured setup file), or Rails per-case cleanup that
truncates tables or flushes the database. Count only hooks that the drilled
job's test command loads: its working directory, selected paths and ignored
paths decide which suites run. A suite-scoped cleanup or fixture that rolls
back a transaction stays quiet.

**Sizing:** Source alone gives an unsized lead. Use a profile that isolates
reset time or a complete per-test teardown table. Multiply the measured
per-test average by this run's test count. Treat combined teardown time as
a ceiling when it includes other cleanup. Leave savings uncredited until a
paired CI run compares the two reset strategies.

**Options, from lowest to higher risk:**

1. Use a transaction or savepoint and roll it back where tests do not need
   committed data across connections.
2. For tests that need committed data, delete from the affected tables in
   dependency order in one database round trip, or truncate only the tables
   written by the case. Check foreign keys, triggers and isolation.
3. Keep identity resets for assertions that need them or remove the
   assertions' dependence on generated IDs. Run the same cases in random
   order before and after and check that cleanup leaves no rows.

**Evidence:** [How we made our CI 3x faster](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster)
reports about 45 ms per test using per-table truncation on Postgres and
about 2 ms for a statement that deletes from every table.

**Related:** OPT116 covers database setup done once per run. OPT78 covers
test startup and collection.

---

### OPT11 — Redundant Environment Variables

<!-- METADATA
pattern: OPT11
impact: LOW
class: static
detector: yaml-path
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: redundant-environment-variables
title_template: "Redundant Environment Variables"
-->

**Anti-pattern**: Setting the same env var at both the workflow/job level AND the step level, creating noise and maintenance burden.

**Detection heuristic**:

```bash
# Parse workflow YAML for env blocks at workflow, job, and step levels
# Compare for duplicates within the same scope chain
```

**Fix**: Set env vars at the highest applicable scope only. Remove step-level overrides that match job/workflow-level values.

**Real-world example (better-auth)**: `TURBO_TOKEN` and `TURBO_TEAM` set globally in ci.yml AND repeated in individual steps.

---

---

### OPT12 — Duplicated Setup Across Jobs

<!-- METADATA
pattern: OPT12
impact: MEDIUM
class: static
detector: yaml-workflow-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: duplicated-setup-across-jobs
title_template: "Duplicated Setup Across Jobs"
-->

**TL;DR**: Several jobs copy-paste the same setup steps, or repeat the same test suite before later work can run. A shared action only reduces maintenance; handing duplicate test work to the existing gate removes one suite run while preserving every check.

**Anti-pattern**: Multiple jobs with identical preamble steps (checkout, setup-node, pnpm install, build) that could be extracted to a composite action or use artifact handoff.

**Detection heuristic**:

```bash
# Hash the first N steps of each job and compare
# Look for identical sequences of: checkout → setup-pnpm → setup-node → install → build
```

**Fix**: Extract shared setup into a composite action, or build once and pass artifacts to downstream jobs.

#### Duplicate test work on one lane

When two jobs on the same trigger and concrete runner platform execute the same
test command, and one copy sits on a later job's `needs:` chain, keep every gate
and execute the suite once. Within one workflow, make the later job depend on
the existing test job. Across workflows, trigger the consumer with
`workflow_run` and check the producer workflow's conclusion before continuing.
If the second run exists only to collect coverage, move that coverage floor onto
the existing test run.

Expand local composite actions before comparing commands. Matrix legs on
different operating systems or architectures are platform coverage and are not
duplicates. Removing a test job or weakening a required status is never the
fix.

Runner minutes fall by one measured suite run per execution. The cross-workflow
handoff waits for the producer workflow to complete, so its wall-clock credit is
`max(0, duplicate job duration - producer workflow completion after push)`.
A same-workflow `needs:` handoff receives zero wall-clock credit. Measure both
axes from sampled runs.

**GUARDRAIL — "downstream ignores producer's artifact" claims (REQUIRED before any cross-workflow handoff finding):**

If your finding crosses workflow boundaries and frames the fix as
"consumer ignores producer's artifact", "wire up the [producer]
artifact", or "downstream throws away the [producer] output", you
MUST `grep -nE 'actions/upload-artifact'` the producer workflow file
BEFORE accepting the framing. Two valid outcomes:

1. **Producer DOES upload an artifact** → finding is valid as written.
   Cite the upload step's file:line in `evidence`. Fix is "add
   `actions/download-artifact` in the consumer".
2. **Producer does NOT upload an artifact** → reframe the finding.
   The producer's "output" is whatever it actually publishes — most
   commonly a warm Turbo / build-tool remote cache (check for
   `TURBO_CACHE: remote:rw`, `sccache`, `ccache`, `nx affected`,
   etc.) or a PR status update. The fix is then "ADD
   `actions/upload-artifact` to the producer AND add
   `actions/download-artifact` to the consumer" — that is a NEW
   pipeline design, not a re-wiring. Re-size the savings: the
   redundancy is `pnpm install` / `cargo fetch` / equivalent
   install-step cost only, NOT "downstream rebuilds the full
   monorepo from scratch". Use measured P50/P95 of the build step
   to size the cold-tail recovery component; never assume 100% cold.

**Severity cap.** A finding that survives outcome (2) — i.e. the
producer doesn't upload — is capped at HIGH severity, never CRITICAL,
because the saving is bounded by install dedup + measured cold-tail,
not by full rebuild elimination.

**Required `evidence` text:** include one of these two literal lines:
- `Verified <producer-workflow> uploads <artifact-name> at L<N>; consumer <consumer-workflow> does NOT call actions/download-artifact. Wiring fix applies.`
- `Verified <producer-workflow> does NOT upload any artifact (no actions/upload-artifact step). Producer's output is <warm-cache | PR-status | other>. Fix is a NEW pipeline; saving re-sized to <X> min/mo from measured install + cold-tail, NOT 'downstream rebuilds from scratch'.`

A prebuild-dedupe audit that assumed "downstream rebuilds from scratch"
when the producer never actually uploaded an artifact is the empirical
motivation for this guardrail — verify the upload before sizing.

---

---

### OPT13 — Build Step in Jobs That Don't Need It

<!-- METADATA
pattern: OPT13
impact: MEDIUM
class: static
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: build-step-in-jobs-that-dont-need-it
title_template: "Build Step in Jobs That Don't Need It"
-->

**TL;DR**: A job runs a full build even though it only lints or type-checks and doesn't need the built output.

**Anti-pattern**: Running a full build in jobs that only need type-checking, linting, or running tests against source (not built output).

**Detection heuristic**:

```bash
# Check turbo.json for task dependencies
# If 'test' depends on 'build' in turbo.json, the build is required
# If not, check if the job explicitly runs build before test
```

With `--with-logs`, ci-speedup also recognizes the narrow measured case where a
step whose own `run:` starts with a lint, test, check, or type-check package
script echoes a declaration emit, bundle, or full build before its quality
command, inside that same step. It measures only the build interval printed by
the tool. A separate build step, a build written into the step's `run:` line, a
script named for a build (`test-build`), `tsc --noEmit` or `--declaration
false`, a plain build job, an untimed build, JavaScript/TypeScript
source that may load Node compiled output, or a quality job without a separate
non-optional full-build validation job for the same package does not qualify.
Static, dynamic, and multiline imports of `dist/`, `build/`, or `lib/` count as
compiled-output consumers, and so does any other string or template literal
naming one of those paths (a computed `path.resolve('dist/x.js')`, a template
`import()`, a helper call) unless it is a plain build-config value such as
`outDir: 'dist'`. A package directory resolves step, then job, then workflow
`defaults.run.working-directory`. This is evidence of work placement, not proof that a
production build may be deleted.

The catalog metadata stays static because the broad "does this job need its
build?" judgment remains manual and is still disclosed as an uncovered scanner
pattern. Collection also recognizes two measured forms:

- **Repeated build behind a dependency.** A completed job and an upstream
  `needs:` job ran the same literal build in the same directory and workflow
  run. Filter order does not change the target set. When the repeated build's
  log reports all tasks cached, report it as cache-restore only. If the two
  builds declare different environment variables (cache access mode and
  credentials aside), the outputs may differ, so only executions whose own
  log reports every task cached are counted, and the finding is withheld when
  none do. At most eight executions are checked; later ones are not counted
  and the evidence says how many were left out. A different runner, container, checkout or setup step (such as a
  Node version), or a matrix expression in one of them, withholds it too.
- **Cold build with a read-only remote cache.** A job began the same build
  before a writable-cache producer finished on the same PR or branch commit.
  The workflows have the same, readable trigger declaration, the builds
  share their runner, setup steps, cache location and environment apart from
  cache access mode and credentials, and the reader's own
  build log must report cache misses. A CLI flag such as Turbo's
  `--remote-only` alone does not distinguish read-only from read-write.

A separate build-placement observation applies when the required test job
or one of its prerequisites has a measured workspace build. The sampled
runner must show actual test files importing a workspace package through
a compiled entry with matching source. The measured build runs without a
package filter from the workspace root, and each mapped package declares a
build task. An upstream build also requires evidence that the sampled run
used the current dependency graph. The check withholds for a test job that
can tolerate failure, an explicit external package binding, a resolver with
unreadable shared config, and any built-output dependency encountered while
following the tests and their mapped source imports. The step time is an
observed ceiling before adding source transformation and keeping a built-output
validation job. No wall-clock or runner-minute saving is credited until this
replacement is benchmarked.

For this case, resolve only the listed exports to source in the test
runner, or use an explicit export condition. Give child processes and worker
threads the same resolution or leave their suites on the build. Keep bundle,
CLI, declaration and CommonJS tests on a job that builds once and still
gates merging. Compare the collected test list to prove that every test
runs in at least one of the two places. [Vite 7's resolve options](https://v7.vite.dev/config/shared-options.html)
document aliases and export conditions for the Vitest resolver.

Both forms read the build inputs from the current workflow file, so they
count only runs that executed that file: the run's head commit carries the
current workflow content, or the run started after the file's last change.
When no sampled build qualifies, or the last change cannot be read, the check
is withheld and disclosed.

For both forms, the observed step median is a ceiling. The runner-minute
ceiling sums every repeating leg in a run, so a four-shard matrix counts four
builds. A repeated build bounds the wall-clock saving only when its job
finished last in every sampled run. A cold reader claims no wall-clock
saving, because ordering it after the writer can lengthen its workflow.
Check whether the jobs can share an artifact before removing repeated work. Always keep tests
that exercise bundles, CJS imports, generated declarations, or built CLIs on
the built path. For a cold reader, measure a warm run before deciding whether
ordering it after the writer helps. Any additional serialization can consume
the saving.

An OPT13 row without measured axes takes the shared direct sizing model with
a 90-second per-run placeholder, and the cache-proof check reads at most eight
job logs:

```json report-defaults-contract
{
  "opt13-cache-proof-log-cap": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt13_repeated_builds.py:_OPT13_CACHE_PROOF_LOG_CAP": 8
    }
  },
  "opt13-static-fallback": {
    "decision": "ten-percent-sizing-rules",
    "sources": {
      "detectors/opt13_repeated_builds.py:_OPT13_STATIC_FALLBACK_S": 90.0
    }
  }
}
```

**Fix**: Safest first, add a runtime-only build target for the lint/test job and
keep one full build for the same package in the artifact or validation job.
Compare the same workload before and after. Remove a build only after the
guardrails below prove that no runtime consumer or validation surface depends on it. If using Turbo, ensure
`turbo.json` task graph is accurate so Turbo skips unneeded builds.

**Sizing**: The log-backed finding reports the measured build interval as a
ceiling, not a credited saving. The corresponding runner-minute ceiling is
measured seconds × the workflow's 30-day run count ÷ 60. The saving itself is
not sized until a before/after benchmark measures the runtime-only replacement;
if run volume is unavailable, the report also withholds the ceiling instead of
printing a bare zero.

**GUARDRAIL — Framework build steps (`next build`, `nuxt build`, `vite build`, `remix build`, `astro build`, `gatsby build`, `ng build`, `nest build`, `expo export`, `react-scripts build`, `webpack`/`rollup`/`turbopack`/`rspack` production builds, `tsc -b`/project-references full builds, `mvn package`, `gradle assemble`, etc.):**

A framework build is NOT just a typecheck. Before recommending deletion, you MUST enumerate what the build does that the proposed replacement does not. For example, `next build` performs:

- Route validation (catch broken `app/`/`pages/` exports, invalid route configs, conflicting routes)
- Page-data collection / static analysis for `getStaticProps`/`generateStaticParams`
- React Server Component bundling and "use client"/"use server" boundary checks
- Code splitting, dead-code elimination, tree-shaking — surfaces unresolved imports a typecheck misses
- Codegen (e.g. `.next/types`, route types, manifests)
- Env-var validation for `NEXT_PUBLIC_*` (compile-time inlining)
- Image / font / asset processing
- Production-only minification and bundler errors
- Runtime config validation (middleware, edge functions, ISR config)

`tsc --noEmit`, `eslint`, `vitest`, `jest`, etc. cover only a strict subset. Treat them as **partial substitutes** — never claim they preserve the same gating signal as the build.

**Required handling for framework-build deletion findings:**

1. **Default to "shrink the build", not "delete the build".** Recommend cheaper variants first:
   - `next build` → `--no-lint` (lint runs separately), disable telemetry (`NEXT_TELEMETRY_DISABLED=1`), strip dev-only env stripping, trim `output: 'standalone'` if unneeded, prune unused locales, cache `.next/cache` across runs.
   - Other frameworks: equivalent flags (e.g. `vite build --minify=false` for non-prod gating, `gradle assemble -x test`, etc.).
2. **Severity cap.** A "delete the framework build" finding is capped at **MEDIUM** severity, regardless of measured wall-time savings, unless the finding includes an explicit "the build does the following N things and the replacement covers all N" justification table. Without that table, the finding stays MEDIUM and is presented as an _option_, not a recommendation.
3. **Never frame `tsc --noEmit` (or any single tool) as equivalent gating.** It is a typecheck. If you suggest it, label it as "type-only gate; will not catch route, bundler, codegen, or env-var regressions that the deploy build catches later."
4. **Cite the deploy path.** If production deploys (Vercel, Netlify, Cloud Run, etc.) re-run the same build, note that pre-merge deletion shifts failure detection from PR time to deploy time and call out the worse signal / slower feedback explicitly as a tradeoff.
5. **Scope:** This guardrail applies ONLY to "remove a framework's production build/compile step" findings. It does NOT apply to:
   - Removing a redundant lint step that another job already runs
   - Removing sleep-based polling
   - Sharing a single build across jobs via artifacts or cache
   - Deleting a build that produces nothing the test/lint job consumes AND has no validation surface beyond what other steps already enforce (e.g., a stray `tsc -b` duplicating a typecheck job that already runs).

If the finding is "share/cache the build" or "build once, fan out artifacts", that is OPT14 / OPT15 territory and the guardrail above does not apply — those are still legitimate.

**GUARDRAIL — Runtime dependency on compiled output (D11 backstop):**

Before recommending removal of any pre-test build step (including the "stray `tsc -b`" carve-out above), the audit MUST grep the affected package's source for these four runtime-load patterns:

1. **Worker-thread spawn sites**: `grep -RnE 'new Worker\(|worker_threads' <pkg>/src` — Node's `worker_threads.Worker` resolves its target file at runtime, typically via `path.join(__dirname, "worker-thread.js")`. If `__dirname` resolves under the compiled `dist/`, the build is load-bearing.
2. **child_process exec/spawn/fork sites**: `grep -RnE 'child_process|\.fork\(|\.spawn\(|\.exec\(|\.execFile\(|\.execSync\('` — same hazard. `fork()` and `spawn()` of a node script under `dist/` need the dist to exist.
3. **Dynamic / relative-path require of `dist/` from non-test source**: `grep -RnE "require\([\"\']\.\.+/+dist|from [\"\']\.\.+/+dist|import\([\"\']\.\.+/+dist" <pkg>/src | grep -v '\.test\.\|\.spec\.'` — direct runtime imports of compiled output.
4. **`__dirname`-relative paths resolving under `dist/` at runtime**: `grep -RnE 'path\.join\(__dirname,.*\.js[\"\']' <pkg>/src` — common when a TS source file constructs a path that points into its compiled-output sibling.

If ANY non-test source contains the above, the build is load-bearing at runtime even if no test imports `dist/` directly. The finding must be **INVALIDATED**, not downgraded to "probe" — a probe that ships and then silently regresses in production (because the test that would exercise the worker path didn't run, or the Worker pool init silently caught the failure) is worse than no finding at all.

**Coverage table addition** (extends the existing framework-build coverage table requirement): for any build-removal finding, the coverage table MUST enumerate Worker-thread spawn sites, `child_process` exec sites, and `require()`/`import()` of `../dist/...` from non-test source. Cite each as either "0 hits" or "N hits at file:line — see Finding N evidence". A missing or empty coverage table is a Phase 6 fail.

**Worked counter-example.** The 2026-05-19 langfuse audit's Finding 15 shipped a "drop `pnpm --filter=worker... run build`" recommendation as a MEDIUM-severity probe, citing ~150 min/mo. The D7 source-code safety check (DB-retry, HTTP-client, service-discovery patterns) returned zero hits, so the probe looked safe. Phase 6 round 2 ran the four-grep set above and found `worker/src/features/tokenisation/worker-thread.ts:4` requires `dist/features/tokenisation/usage.js` via a spawned Node Worker thread (`new Worker(path.join(__dirname, "worker-thread.js"))` inside `async-usage.ts` → `TokenCountWorkerManager`). The finding was INVALIDATED — a build that is load-bearing at runtime (a spawned Worker resolving its target under `dist/`) must never be proposed for removal, even as a probe.

**Public evidence for the broader optimization shape** (the automatic detector
remains narrower than either change):

- [OpenClaw #121805](https://github.com/openclaw/openclaw/pull/121805)
- [OpenClaw #134294](https://github.com/openclaw/openclaw/pull/134294)

---

---

<!-- Alias anchors: this heading lost "(and Slow Tool Replacement)" when that half moved to OPT84; committed findings files, the example reports and the website still link both old slugs, so they stay. -->
<a id="opt14--repeated-checkout-setup-without-artifact-handoff-and-slow-tool-replacement"></a>
<a id="opt14--repeated-checkoutsetup-without-artifact-handoff-and-slow-tool-replacement"></a>

### OPT14 — Repeated Checkout/Setup Without Artifact Handoff

<!-- METADATA
pattern: OPT14
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: repeated-checkout-setup-without-artifact-handoff-and-slow-to
title_template: "Repeated Checkout/Setup Without Artifact Handoff"
-->

**TL;DR**: Multiple jobs each re-install and re-build from scratch instead of building once and passing the result to the others.

**Anti-pattern**: Every job checks out code and installs dependencies independently, even when a prior job already did the same work. No artifacts are passed between jobs.

**Detection heuristic**:

- Count checkout + install sequences across jobs in same workflow
- Check for `actions/upload-artifact` / `actions/download-artifact` usage

**Fix**: Use artifact handoff for built outputs, or extract the shared setup into a reusable composite action to at least reduce duplication.

**GUARDRAIL — same as OPT12 above.** When the proposed fix is "share artifacts from a prior workflow / job", the artifact-existence check is mandatory. See [OPT12 GUARDRAIL](#opt12--duplicated-setup-across-jobs) for the full procedure and required `evidence` text. Findings whose producer doesn't upload an artifact are capped at HIGH severity, and the saving must be sized from measured install dedup + cold-tail recovery, not from "downstream rebuilds from scratch" assumptions.

A slow lint, format or type-check tool on the long pole is [OPT84](#opt84--a-slow-step-on-the-long-pole-runs-a-tool-that-has-a-native-drop-in).

---

---

### OPT15 — Cross-Workflow Build Redundancy

<!-- METADATA
pattern: OPT15
impact: HIGH
class: static
detector: yaml-workflow-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: cross-workflow-build-redundancy
title_template: "Cross-Workflow Build Redundancy"
-->

**TL;DR**: The same build runs in several separate workflows that all fire on one PR, doing identical work several times over.

**Anti-pattern**: The same build command (producing identical artifacts) appears in multiple independently-triggered workflows that all fire on the same PR push event. Each workflow rebuilds from scratch, multiplying build time by the number of workflows.

**Detection heuristic**:

1. List all workflows triggered by `pull_request` on the same branch.
2. For each, extract build step commands (normalized — strip env vars, paths).
3. Hash the commands. Count how many times the same build runs per PR push across all workflows.
4. Flag if >3 identical builds exist across workflows.

```bash
# Example: count cmake/build.sh invocations across all PR workflows
grep -rn 'build\.sh\|cmake\|cargo build\|cargo test\|maturin\|pip install' /tmp/workflows/*.yml | \
  grep -v '#' | sort
```

**Fix**: Extract the shared build into a dedicated workflow or composite action. Use `actions/cache` or `actions/upload-artifact` to share build outputs across workflows.

**Wall-clock warning (serial-gate check)**: The "build once, share artifact" fix (a dedicated prebuild job + downstream consumers that `needs:` it) removes parallel-overlapped compute — a real **runner-minute** win — but it inserts a **SERIAL stage** ahead of the fan-out that every consumer must wait on, so it **ADDS wall-clock**. In the baseline the N copies of the build run in parallel, so wall-clock pays for ONE; the patch collapses them behind one gated build plus an artifact download. Before recommending this pattern, run the critical-path check:

```
Δ wall-clock = + (new serial prebuild stage) + (artifact upload/download/extract on the critical consumer) − (build work removed from the long pole)
```

If `Δ wall-clock > 0` the finding is **wall-clock-NEGATIVE** → demote it to the runner-minute appendix and flag "do NOT ship for wall-clock"; never place it in Tier 1. **Worked proof**: the dedupe-pnpm-build parity benchmark measured **−1,950 runner-min/mo** but **+70–90s wall-clock/run** (build-job ~95s − ~40s removed from the critical consumer + ~29s download/extract ≈ +84s; net-negative on ~20% of runs from 190 MB concurrent download contention).

**ALWAYS pair this with the wall-clock-correct alternative**: warm the build cache (fix the Turbo/Next.js cache key) so each parallel build becomes a ~8s cache restore — the **same** redundancy removed (−33s/job), but with **NO serial gate**. This removes the *cost* of the redundancy instead of the redundancy itself, so the parallel copies stay cheap and wall-clock improves. See `wall-clock-methodology.md` §4 (serial-gate findings can be wall-clock-NEGATIVE) for the critical-path math.

---

---

### OPT16 — Within-Job Duplicate Commands

<!-- METADATA
pattern: OPT16
impact: LOW
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: within-job-duplicate-commands
title_template: "Within-Job Duplicate Commands"
-->

**Anti-pattern**: The same script or command is invoked twice within a single job's steps — once in a dedicated "build" step, then again inside a "run tests" step (often with a comment like "rebuild in case of stale artifacts").

**Detection heuristic**:

The static scanner also recognizes one form of repeated analysis in which
the runs differ only in report or issue-selection flags. It covers Knip only:
Knip's `--include`, `--reporter` and issue-type flags (`--files`, `--exports`,
`--dependencies` and the like) select or render issues from one project
analysis, so the scanner can tell them apart from scope-defining arguments.
Other analysis tools run several times over one scope are not flagged by this
static form. Each step's command is read through the shared run-leaf resolver,
so package scripts (`pnpm knip:json`, `npm run knip`) and `\`-continued lines
are followed. Runs in one job match, in one step or in several, when the
working directory, the step `if:` condition and every other argument
(`--config`, `--production`, `--workspace` and so on) are identical; a `>`
redirect of the report counts as output. A different config, production mode,
workspace, working directory or step condition stays quiet, and so do a run
with `--fix`, a step that changes directory, and runs in one step that a
conditional chain (`||`, `if`, `case`) chooses between. Evidence: the public
[OpenClaw #185851](https://github.com/openclaw/openclaw/pull/185851) change
took 91.3 s to 65.9 s.

For this form, run Knip once with the combined issue selection, then split or
filter its output, keeping each selection's pass/fail policy. The
runner-minute effect is a saving (25.4 s, about 0.42 runner-minutes per run,
in the cited change), but the finding reports `runner-minute saving: unsized`
because the combined run still performs the analysis once and its cost is
specific to each repository. Time the separate runs and the combined run on
the same commit before crediting minutes.

Job logs can prove the Cargo variant even when the workflow commands differ:
if two distinct step groups print the same in-repository
`Compiling <crate> v<version> (<path>)` line, every local crate in the later
step already appeared in the earlier step, and both commands share the same
observable profile, target, feature, toolchain, compiler and target-directory
settings, the second step repeats compilation. Different crates or artifact
settings stay quiet. The later step's full `Finished` wall is an upper bound,
because it can include linking or other work beside the repeated compilation.

The measured critical-path drill also recognizes wrappers outside Cargo. It
reports OPT16 when two invocations (in separate step groups or inside one wrapper
step) print the same completed test signature (matching test-file and test totals,
including TAP totals) or the same package-build signature (package plus output
directory). It requires a readable active runtime version, carries that version
forward from setup steps, and compares package scope, so different runtime
versions and different packages stay quiet. A matching signature is evidence to
investigate the wrapper; it is not permission to remove distinct platform,
feature, coverage, or failure-path coverage.

For these wrapper-hidden repeats, the later completion duration is a measured
upper bound. It can include nearby work in that step, so the report never credits
more than that duration and requires re-measurement after the duplicate leaf
command is removed.

Test source can hide the same duplication from both workflow and job-log command
matching. In one Go package, inspect distinct `Test*` functions for the same
`exec.Command` build (`go build`, `cargo build`, or a bundler build) whose output
is routed through that test's own `t.TempDir`. Two or more tests with the same
build inputs are one OPT16 finding. Same inputs means the same literal tool,
verb, flags (`-tags`, `-ldflags`), target, command `Env` and `Dir`, in files
with the same build constraint. A shared helper containing the one build,
different build targets, and builds without per-test temporary output stay quiet.
A test that sets process environment (`t.Setenv("GOOS", ...)`), changes
directory, or passes a test-local variable as a build input is withheld: source
alone cannot show that its build matches the others.

```bash
# For each job in each workflow, check if any command appears in multiple steps
for f in /tmp/workflows/*.yml; do
  # Extract run: commands per job and check for duplicates
  grep -oP '(?<=run: ).*' "$f" | sort | uniq -d
done
```

**Fix**: Trace both wrappers to the commands they ultimately run, then remove the
duplicate invocation only when their runtime, platform, settings and coverage are
equivalent. If an aggregate build repeats one package, exclude only that
already-built package. For Cargo, preserve every intended
package, feature, platform and test target. Combine package selections in one
invocation when they are meant to share artifacts, or align the feature, target
directory, toolchain and compiler settings that should produce the same artifact;
then confirm every original test target still builds and runs. If distinct feature
or platform coverage is intentional, keep both builds. If the rebuild is a
workaround for stale artifacts, fix the root cause (e.g., cache key, build system
incremental support) instead.

For repeated builds inside test source, create one once-per-process build helper
shared by those tests and clean its artifact at process exit. Build into a
directory the process owns (for Go, `os.MkdirTemp` in `TestMain`, removed after
`m.Run()`), not into the first caller's `t.TempDir`, which is deleted when that
test ends. Keep the build error and fail every caller with it. Preserve each test's
arguments, environment, failure assertions, and isolation around the built binary;
only construction is shared. Add a helper failure test and run the original tests
against the shared artifact before deleting their local build paths. Static source
does not reveal the build duration or monthly execution count, so the runner-minute
saving remains unsized until before/after timing is collected. A public example
shares one CLI build across five contract tests in
[openclaw/crabbox#1674](https://github.com/openclaw/crabbox/pull/1674).

---

### OPT110 — Uploaded Artifact Has No Repository Consumer

<!-- METADATA
pattern: OPT110
impact: MEDIUM
class: static
detector: yaml-cross-workflow
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: remove-or-reuse-unused-artifact
title_template: "Uploaded artifact has no repository consumer (unverified externally)"
-->

**Anti-pattern**: A job packs and uploads a build output or compiled worker that
no job downloads and no release or deploy step consumes. The upload time,
retention storage and repeated packaging are pure cost when no human or
external system uses the artifact either.

**Detection heuristic**: Index each literal `actions/upload-artifact` name
across the repository. Match it against literal `actions/download-artifact`
names and patterns, `gh run download` selectors, `actions/deploy-pages`, other
artifact actions that name the artifact, and uploaded paths referenced by
release or deploy steps. A download without a selector consumes all names.
Withhold every finding when a download selector is dynamic or unreadable, or
when the repository calls the artifacts API, an external reusable workflow, a
third-party artifact action without a literal name, or a local action that may
download. Withhold an upload whose likely reader is a person or a delivery:
uploads gated on `failure()`, `always()` or `cancelled()`, diagnostic names or
paths (logs, reports, traces, coverage, screenshots), release- or deploy-named
artifacts, `github-pages`, uploads whose URL or id output is read, and every
upload in a reusable (`workflow_call`), tag- or release-triggered or
release-like workflow or in a release or deploy job. The scan cannot see a
human download or an external API consumer, so a remaining finding is
explicitly unverified outside the repository.

**Fix recipe (safest first)**:

1. Search workflow history, release automation and owner documentation for the
   artifact name and path. Confirm whether a person or external system still
   depends on it and whether its retention is required for diagnostics.
2. If there is no consumer, remove the upload and any packaging done only for
   it. Preserve every test, build, diagnostic and release step.
3. If another job rebuilds the same output, keep one producer and reuse its
   artifact there instead (OPT14). Prove the consumer validates the same source,
   dependency and toolchain inputs before deleting its local build.

**Sizing**: Runner-minute effect is a **saving**: the upload step's measured
billed compute, plus packaging time performed only for that upload. Do not
state a number until those steps are timed. Storage reduction is real but is a
separate retention quantity, not runner-minute saving. Removing an off-path
upload normally does not shorten pull-request merge wait.

**Public evidence**: [OpenClaw pull request #154095](https://github.com/openclaw/openclaw/pull/154095)
is the public example of this shape.

**Risk**: MEDIUM. A repository-local search cannot disprove human downloads or
external API use. Removing a diagnostic or release artifact can break incident
response or delivery without making CI red, so confirm those consumers first.


#### One artifact contains an archive and its source

An artifact can cost extra transfer time even when it has an active consumer.
Look for a literal `tar` creation step immediately followed in the same job by
`actions/upload-artifact` with paths that include both the archive and the
directory or file it reads. This is independent of slow download tails (OPT80)
or whether the artifact has a repository consumer. The scanner withholds
conditional, release and deploy uploads and paths it cannot resolve.

Confirm which form jobs, people and external tools read before removing either.
Keep the consumed form and compare files or checksums with what consumers read
before the change. Measure upload and download time on matching runs before
claiming a runner-minute saving.

---

### OPT77 — Repeated Fixed Setup Across Independent Small Jobs

<!-- METADATA
pattern: OPT77
impact: MEDIUM
class: data-driven
detector: actions-job-setup-consolidation
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: repeated-fixed-setup-across-independent-small-jobs
title_template: "Repeated Fixed Setup Across Independent Small Jobs"
-->

**Anti-pattern**: A workflow declares several small, independent checks — lint,
typecheck, a licence audit, a formatting check, a spellcheck — and every one of
them starts a runner, checks out the repository and installs dependencies before
doing work that takes no longer than the setup did. The same fixed setup prefix is
paid N times for one commit. The jobs are not tiny in billed terms (each is
comfortably over a minute once checkout and install are paid), so nothing about
per-job billing round-up describes this; what is wasted is repeated setup
*runtime*. (The gate is "setup is at least as large as the useful work", not
"the work takes seconds" — the finding's evidence quotes the measured maximum.)

Consolidating N such jobs into one, and running their tasks concurrently inside
it, pays the setup once instead of N times.

```
before:  N jobs  →  N x (start runner + checkout + install)  +  N x seconds of work
after:   1 job   →  1 x (start runner + checkout + install)  +  the same work, concurrent
saved:   (N - 1) x setup, every run
```

**Detection heuristic**:

1. For every sampled job, split its measured step timeline (jobs API `steps[]`
   timestamps) into the **leading run of setup steps** — the implicit `Set up
   job`, `actions/checkout`, `setup-*` actions, dependency installs — and the
   remaining **useful work**. Take the p50 of each across the sampled runs, and
   record the prefix's **signature**: the ordered identities of those setup
   steps. An identity is the step's name, whitespace-collapsed and casefolded,
   with the `Run ` prefix GitHub renders in front of an unnamed step dropped
   (that last one is load-bearing: it is what makes `Run npm ci` and a step
   *named* `npm ci` the same identity), and two kinds of churn removed — an
   **action's** version ref (`actions/setup-node@v4` and `@v3` are one identity)
   and **bare boolean** flag tokens (`npm ci` and `npm ci --prefer-offline` are
   one identity).

   Everything else is kept, so a different toolchain (`pip install` vs `npm ci`),
   a different thing installed (`npm ci frontend/package.json`) and an extra step
   all remain different setup. In particular an install *target* is not churn:
   `--filter=api` / `--filter api`, `-w frontend` and `--target build` all name
   what is being installed and keep their groups apart, and an `@` that is not an
   `owner/repo` action reference (a pinned image digest) is left intact.
   Comparing the names exactly would be correct but unusable: one pinned-version
   bump anywhere in the group would silence the finding, and a lever that never
   fires on a real repo cannot be told apart from a broken one.

   The signature's **shape** comes from every step the job declares; only its
   duration comes from the steps that measured above zero. GitHub stamps step
   timestamps at one-second granularity, so a sub-second step is 0s in one run and
   1s in the next on identical YAML; reading the shape from the timed steps alone
   made that noise change the signature's length and silently drop the job.
2. Keep a job as a candidate only if it resolves to exactly **one** job in the
   workflow YAML by name (an interpolated matrix leg resolves to none and is
   excluded; a name carried by more than one job in a single run is not one job
   and is excluded too, which covers a matrix declaring a static `name:`), runs
   on a single known
   per-minute-billed runner label, shows the **same setup signature in every
   sampled occurrence**, and its setup p50 is **at least as large as its
   useful-work p50**.
3. Group the candidates by resolved runner label **and by setup signature** —
   never by runner label alone. The saving model removes `(N-1)` payments of
   *one* prefix and projects the consolidated job at `max(setup_p50)` rather than
   the sum of the setups, and both steps are only valid for jobs re-paying the
   **same setup work**. Three checks that each spend 80s installing *different*
   toolchains (a Node one, a Python one, a Go one) share a runner and a duration
   but not a prefix: consolidating them removes only the one shared checkout,
   while every distinct install still has to run. Grouping on the signature keeps
   them in separate groups, each sized on its own. Emit only when:

   * the group has at least **three** jobs;
   * **no `needs:` edge**, direct or transitive, links any two of them — a chain
     is not a consolidatable set;
   * **no job outside the group** waits on a member, directly or transitively.
     The projected consolidated job is always at least as tall as the tallest
     member, so anything downstream of a member starts later and the change is
     wall-clock *negative* — which a bill-only finding must never be. (A `needs:`
     parent the group *shares*, such as `lint`/`typecheck`/`audit` all waiting on
     one `build`, is fine and is the commonest real layout for this shape.) A
     dangling `needs:` naming a job the workflow does not declare withholds too:
     dropping an unresolvable parent would strengthen the independence claim
     rather than question it;
   * the shared prefix contains at least one **recognizable** piece of shared
     work — a real `owner/repo` action or a dependency install. A prefix of
     purely human-authored names is a naming coincidence, and `Set up job` alone
     is only the runner booting;
   * the credited setup prefix clears an absolute floor (10s), below which the
     removed payments are noise against the cost of coupling the checks;
   * the **workflow file** agrees, for the members it can be read for. Two jobs
     can render the same step name while doing different work: a different
     `working-directory`, a different `run:` body, or the same unnamed action
     with different `with:` inputs (`python-version: 3.9` vs `3.12`).
     Consolidating those removes neither install, so any such disagreement splits
     the group.
4. Project the consolidated job at `max(setup_p50) + max(useful_work_p50)` (the
   collapsed tasks run concurrently inside it) and compare it against **the
   tallest job that REMAINS after the consolidation** — the tallest job in the
   workflow that is not a member of the credited group. If the projection reaches
   that job, **withhold the finding**; if nothing outside the group is taller,
   withhold it too. Consolidation must never lengthen the merge gate.

   **When the group is every job the workflow DECLARES** there is no remaining
   job to compare against — but the group still sets a gate today, because its
   members run in parallel: `max_i(job_p50_i)`, **the slowest member's measured
   duration**. That is literally what the workflow makes a pull request wait
   for today. Fire when `max(setup) + max(useful)` is at or below it (the merge
   wait does not lengthen, so the runner-minute saving is free); hold the group
   back when the projection is above it, and say so
   (`collapsing_the_whole_workflow_would_lengthen_the_merge_gate`), with the
   two durations recorded on the held-back entry.

   **When this fires in practice — rarely, and that is honest.** A member's
   useful work is its measured duration minus its setup, read off one span, so
   `setup_i + useful_i` is exactly `job_p50_i` and the collapsed job's
   `max(setup) + max(useful)` is never *below* the slowest member's measured
   duration. Collapsing a whole workflow can therefore never shorten the merge
   wait. The saving is credited only when the two are **equal** — one member
   holding both the longest setup and the longest task, so the wait is
   unchanged — and otherwise the group is held back with what the collapse
   would cost. On real repositories the hold-back is the common outcome and the
   credit is the exception; disclosing the hold-back is the point of this
   branch, not the credit. The equality is only as stable as a one-second
   median, and a member's p50 moving by a second flips a credit into a
   hold-back — the safe direction, since the flip can never invent a credit.
   The gate itself was previously re-assembled from each member's step
   components, capped by the measurement, which described three members each
   measuring 400s as taking 90s today.

   "Whole workflow" is read off the workflow's **declared** jobs, never off the
   sampled runs: a declared job that simply never ran in the sampled window — a
   main-gated `release`, a job behind an `if:` — is still a job outside the
   group, and reading the sample instead classified such workflows as having
   nothing outside the group and dropped them silently. It also requires one
   declared job key per member, so several observed jobs resolving to the same
   declared job cannot satisfy it.

   That job has to be a job that actually runs. Only jobs present in a **majority
   of the sampled runs in which the whole group ran** are eligible to carry the
   proof — a conditional job seen once in ten samples cannot show the gate is
   unchanged, because on the other nine the group's own members are the tallest
   thing left. The eligible set, and every job left out of it with its reason, are
   stamped so the check can re-derive the same maximum.

   The comparison is deliberately *not* against the workflow's cluster floor. The
   question the gate answers is "does the merge gate get longer if these jobs are
   collapsed?", and the gate afterwards is set by the jobs that were not touched.
   A floor the group's own members help define measures the fix against something
   the fix removes — which is a modelling error, not conservatism, and it silenced
   the pattern on its own motivating shape (one long test job beside a flat row of
   equally-sized small checks, where the second-tallest job is itself a member).
5. Credit `occurrences x (N - 1) x setup_p50` runner-seconds across the sample,
   where `setup_p50` is the **smallest** measured setup p50 in the group and
   `occurrences` is the number of sampled runs in which **every** credited job
   produced a clean measurement (it ran, its duration and its setup prefix both
   measured) — a run where one of them was skipped paid no duplicate setup for
   it and so has none to remove. Scale that to a month by the monthly volume for
   the sampled event scope divided by sampled successful runs. This credits
   removed setup runtime only — no wall-clock speedup is ever claimed.

**Groups it could not decide are named in the report.** Once a candidate group
has formed (at least three jobs on one runner sharing one setup prefix), every
exit is either a *verdict* — the members depend on each other, the prefix is not
shared work, the YAML steps differ, the setup is too small, consolidating
would reach the tallest remaining job, or the credited saving rounds to zero —
or a *could not tell*: the workflow file could not be read (`no_yaml_jobs`), the
`needs:` graph
is undecidable, the group never ran complete in one sampled run, jobs outside
it exist but none runs often enough to measure against, every job the workflow
file declares is in the group but the sampled runs also carried one it does not
declare, or the group is every job the workflow declares and collapsing it
would lengthen the merge gate.
Each could-not-tell group
is listed on the findings document (`opt77_withheld_candidates`), and the
report's Data sources table carries a `repeated-setup: held back` row — "N
candidate job group(s) held back (lint + test + typecheck in ci.yml): the
sampled runs never had every job in the group run together, so the saving could
not be measured." The groups are named (workflow-qualified, at most five, then
"and K more"), the reason is a plain-English phrase for the commonest gate, and
`verify_report.py` re-derives the whole line, so an undecided group never reads
as "measured, nothing found". Verdicts are not counted there.

**What counts as the setup prefix.** Only the *leading* run of setup-classified
steps, and only steps the classifier recognises. In full, a step name opening
with (optionally after the `Run ` prefix GitHub renders for an unnamed step):

* `set up` / `setup`, `checkout`, `install`, `cache`, `restore`, `fetch`,
  `configure`, `init `, `bootstrap`;
* `docker login`, `docker pull`, `docker compose up`;
* `actions/checkout`, `actions/setup-*`, `actions/cache`, `pnpm/action-setup`,
  and the bare `setup-node` / `setup-python` / `setup-go` / `setup-pnpm` forms;
* the unnamed install commands themselves — `npm|pnpm|yarn|bun ci|install|i`,
  `pip|pip3|pipenv|poetry|uv install|sync`, `uv pip install`,
  `python -m pip install`, `bundle install`, `composer install`, `mix deps.get`,
  `go mod download`, `cargo fetch`, `mvn dependency:`.

Each install alternative pins the verb as the tool's *own subcommand*, so
`mvn install` (which compiles and tests) and `bundle exec rspec spec/get_spec.rb`
are builds and tests, not setup. A setup step the classifier does not recognise
ends the prefix, so its time lands in "useful work" and the group is sized
conservatively or withheld — never inflated.

**Relationship to OPT65 (supersede, not disjoint).** These two were described as
disjoint because a matrix leg never resolves to a single YAML job by name. That
reasoning does not hold: OPT65 never required a *declared* matrix — it groups on a
trailing parenthetical in the **observed** job name, so three ordinary jobs named
`lint (eslint)`, `lint (biome)`, `lint (stylelint)` resolve to one YAML job each
*and* form an OPT65 base. Both then describe the same consolidation. **OPT77
supersedes OPT65 on any job set both claim**: one edit renders as one lever.

The accepted cost: OPT65's billing round-up minutes are genuine, and they go
unreported whenever it is superseded, so the report slightly **understates** that
group's total. They are deliberately not folded into OPT77's credited number —
OPT77 credits raw removed compute, and mixing a billable-round-up quantity into it
would break its measured basis. Under-reporting a real saving is the safe
direction; inventing a basis is not. Because that cost is real, every superseded
finding is disclosed in the results (`superseded_findings`) with what displaced
it and which of its jobs the surviving finding does *not* cover.

**Fix**: Merge the group into one job that checks out and installs once, then
runs the collapsed tasks **concurrently** inside that job (background processes
joined at the end, or a task runner's own parallel mode). The concurrency is not
a nicety: run sequentially, the consolidated job costs `setup + the SUM of the
tasks` instead of `setup + the slowest task`, which can push it past the merge
gate and make the change wall-clock-negative. Do not consolidate any job that can
sit on the merge gate, and do not drop or narrow any check in the process — the
consolidated job must still run everything the separate jobs ran, and still fail
the build when any of them fails. When the jobs must stay separate (independent
re-runs, distinct required checks), the alternative is to make each copy of the
setup cheap instead of merging: bake the recurring `apt` / toolchain installs into
a base image, as [OPT73](#opt73--shared-sub-step-across-critical-path-jobs-cluster-floor-lever)
describes.

**Prefer GitHub's native `parallel:` steps over shell `&`.** Since 2026-06-25 a
step may be a `- parallel:` group: a list of ordinary `run:`/`uses:` steps that
run at the same time, with an implicit wait at the end of the group
([workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idstepsparallel),
[changelog](https://github.blog/changelog/2026-06-25-actions-steps-can-now-be-run-in-parallel/)).
For the collapsed tasks this beats shell backgrounding:

```yaml
steps:
  - uses: actions/checkout@v4
  - run: npm ci
  - parallel:
      - name: Lint
        run: npm run lint
      - name: Typecheck
        run: npm run typecheck
      - name: Licence audit
        run: npm run audit:licences
```

- **Separate logs.** Each task keeps its own step and log, where shell `&`
  interleaves them — which also recovers part of the failure-isolation cost below.
- **A failing task fails the job automatically.** A failed background step fails
  the job at the next `wait` / `wait-all` that includes it (the end of a
  `parallel:` group is one), unless it sets `continue-on-error`. That keeps the
  no-weakening rule for free; with shell `&` the job must collect and check every
  task's exit code itself, or a red task silently reads as green.
- **Runner requirement.** GitHub-hosted runners update themselves. Self-hosted
  runners: the runner release notes list the background-step engine in
  `actions/runner` **2.335.0** and a fix that stops a cancelled background step
  from affecting the job result in **2.336.0**, so run **2.336.0** or later.
  GitHub publishes no minimum runner version for the feature itself. The syntax is documented for
  github.com and GitHub Enterprise Cloud; GitHub Enterprise Server's docs do not
  carry it, so do not use it there.
- **Limits.** At most 10 background steps run at once in a job, and
  `parallel:` / `background:` cannot be used inside a composite action.
- **Keep a verifying check waited on.** Run a check that must gate the job in a
  `parallel:` group (or cover it with `wait-all:`); never as a bare
  `background:` step that later steps do not wait on: the job still fails at
  the implicit wait before cleanup, but a deploy or publish after it can run
  before the check finishes. And never with `continue-on-error`.

**What the audit does and does not see in a group (known limits).** The static
detectors read a group's children in declaration order; the order-aware ones
(OPT2, OPT5, OPT12, OPT79) use the group and background tags. OPT77's setup
fingerprint adds up setup seconds that may overlap inside a group, so it can
overstate. Run timing (the step-sum p50 and the step timeline) is unchanged and
still lays steps end to end; fixing that needs a live probe of how GitHub
records overlapping steps. Until that probe, OPT79 holds back a cache whose
restore or install runs in a group or in the background, OPT24 and the
long-pole lever hold back a saving priced from a step that runs side by side
(`dominant_step_runs_inside_a_parallel_group`), and the pole drill says when a
pole job's step times overlap.

**Failure-isolation cost (a real cost, not a footnote)**: N separate checks give
N independently-red checks and N independently re-runnable units. One
consolidated job gives one red check and re-runs everything, and a reviewer
reading the checks list loses the at-a-glance "which one broke". Surface each
task's own result inside the job (per-task step, or an explicit summary) so the
diagnosis is not lost, and weigh the lost re-run granularity against the saved
minutes before consolidating.

**Required-checks caveat**: consolidating jobs renames the checks (the old job
names disappear). If any of the consolidated jobs was a required status check,
add the new consolidated job's check name to branch protection as a required
check (or the ruleset equivalent), or the consolidated work silently stops gating
merges until that admin-only step is done. If the consolidation routes the old
checks' work behind a `needs:` edge and an aggregator, see OPT75's
[dependency-failure skip caveat](#opt75--long-pole-optimize-or-relocate-the-dominant-step)
— a dependent skipped by a failed dependency reports skipped, not failed, so the
aggregator must run with `always()` (not `!cancelled()`, which a cancelled run skips) and propagate every
`needs.<job>.result`, and keeping the required check name on that aggregator
re-gates the merge without an admin.

**Tier-2 render note**: OPT77 can promote only with measured setup evidence and a
neutrality certificate whose `proof` token is `below_cluster_floor`. **That token
is historical** for this pattern: the comparison is against the tallest job that
*remains* after the consolidation, not against the workflow's cluster floor. The
token is shared with OPT65 (whose cluster-floor comparison *is* genuine) and kept
as the dispatch key; the meaning is restated wherever it is read — the detector,
`verify_report.py`'s neutrality arm, `blocking_path.py`'s certificate summary and
this note.

The held-back row names every candidate but gives only the **commonest**
gate's reason, so it is hedged: "most commonly," whenever a second gate
contributed, and "equally often," when the top two gates held back the same
number (on an exact split there is no commonest reason, and "most commonly"
would be a false claim about the tie itself). Printed flat, the sentence
asserts one reason of every candidate it names. A hedged row reads:

> 3 candidate job group(s) held back (lint + test + typecheck in ci.yml, build
> + docs + e2e in ci.yml, x + y + z in release.yml): most commonly, the
> sampled runs never had every job in the group run together, so the saving
> could not be measured.

Only a list where one gate accounts for every candidate is unhedged. The count
is the number of distinct candidates named, the same number the "and K more"
overflow is taken from.

The finding must stamp `wall_clock_p50_s=0`, `sizing_basis=measured`, the
`(N-1) x setup_p50` model in `measured_signal`, and a structured
`setup_consolidation` block that lets `verify_report.py` re-derive both the
credited minutes and the margin. Every one of these keys is hard-required by that
re-derivation:

| key | what it carries |
|---|---|
| `credited_jobs` | the jobs the saving is claimed for; must equal `affected_jobs` |
| `removed_setup_payments` | `N - 1` |
| `setup_p50_s` | the smallest per-job setup p50 in the group |
| `shared_setup_steps` | the prefix identities the group was formed on |
| `per_job[job].setup_p50_s` / `.useful_work_p50_s` / `.setup_steps` | each job's own measured split and its own prefix, which is what proves the grouping |
| `projected_consolidated_p50_s` | `max(setup) + max(useful)` |
| `remaining_tallest_job` / `remaining_tallest_p50_s` | the job the projection is measured against; both `null` when the group is every declared job, because there is none |
| `group_is_the_whole_workflow` | true when the group is every job the workflow declares, which is what selects the gate below |
| `workflow_declared_job_keys` | the workflow's declared job keys, checked against the per-workflow record the YAML reader stamps. Every one must be a credited member **when `group_is_the_whole_workflow` is true** — that is the claim the whole-workflow gate rests on; on the ordinary path the key is informational, because a sampled job the file never declares can legitimately be the tallest remaining job |
| `gate_today_p50_s` | the gate the group sets today, `max_i(job_p50_i)` — the slowest member's measured duration; `null` unless the group is the whole workflow, and refused if stamped otherwise |
| `credited_job_keys` | the credited members' YAML job keys, which is what `workflow_declared_job_keys` is compared against |
| `remaining_eligible_jobs` / `remaining_excluded_jobs` | the set that job was chosen from, and every job left out with its reason |
| `occurrences`, `sampled_successful_run_count`, `monthly_volume`, `scale` | the scaling; `occurrences` can never exceed the sampled run count |

It never claims a speedup; it credits only removed setup runtime.

**Worked shape**: seven independent checks each start a runner, check out the
repository and install dependencies before doing only seconds of useful work.
Collapsing them into a single job, with the seven tasks running concurrently
inside it, drops the number of times that setup prefix is paid from seven to one
— `(7 - 1) x setup_p50` of removed setup runtime on every run of the workflow.
Split across two consolidated jobs instead (say, because two of the checks need a
different toolchain), the same arithmetic applies per group: each group of `n`
pays its prefix once instead of `n` times.

---

### OPT105 — Local Hook Work Is Repeated in Pull-Request CI

<!-- METADATA
pattern: OPT105
impact: MEDIUM
class: data-driven
detector: collect_runs
affected_files: ".husky/*,.githooks/*,lefthook.yml,lefthook.yaml,.pre-commit-config.yaml,.pre-commit-config.yml,package.json,.github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: reuse-local-hook-work-by-input
title_template: "Local Hook Work Is Repeated in Pull-Request CI"
-->

**TL;DR**: A local Git hook runs the same resolved type-check, lint, test, or
build command that pull-request CI runs again from scratch. The repeated CI
steps are a measured share of the job. Keep CI authoritative, but make its
second proof cheap by reusing work keyed to the inputs.

**Detection heuristic**: read static hook configuration from `.husky/`,
`.githooks/`, `lefthook.yml`, `.pre-commit-config.yaml`, or `simple-git-hooks`
in `package.json`. Resolve package scripts on both the hook and workflow sides,
then match literal leaf commands. Admit a finding only when the matched CI steps
have jobs-API timestamps, total at least 20 seconds at p50, and account for at
least 15% of the pull-request job. A missing, unreadable, dynamic, or different
hook stays quiet.

**Fix recipe — input-keyed reuse is the default**: make the CI rerun cheap
without trusting a claim from a developer machine. Depending on the matched
work, use `tsc --incremental` with a cached `.tsbuildinfo`, `eslint --cache`
with its cache file persisted, changed-file test selection such as
`--changedSince`, or a remote task cache such as Turborepo or Nx. Key reuse on
the source tree, lockfile, configuration, and tool versions. A cache miss or
changed input still performs the full check in CI. When `actions/cache` stores
local tool-result state, use a rolling primary key such as
`<tool>-<os>-<lockfile-hash>-${{ github.sha }}` and a matching `restore-keys`
prefix such as `<tool>-<os>-<lockfile-hash>-`; set a cache budget and retention
policy so superseded results do not grow without bound.

**Optional, owner-approved alternative — trailer skip**: a hook may record a
commit trailer naming the checks it ran, but this is opt-in because it changes
the trust model. Bind the claim to the commit's tree hash, lockfile, and tool
versions so an amend, rebase, dependency change, or tool change invalidates it.
Honor it only for branches in the same repository, never pull requests from a
fork. Keep the full suite on the merge queue or, when there is no merge queue,
the default branch, so the merge gate still proves the work. State plainly that
a trailer can be written by hand and a hook can be bypassed with `--no-verify`:
accepting it is a trust decision for the repository owner, not a cache hit.

**Sizing**: wall-clock is the matched steps' measured p50, bounded by the
affected job's critical-path headroom. Runner-minutes are the same measured
step compute scaled by observed pull-request run volume and capped at the
affected job's measured completed-run compute. Both are ceilings until the
chosen input-keyed reuse is measured after adoption; the trailer alternative
gets no credit on the merge-gate run where the full suite remains mandatory.

---

### OPT113 — A Test Fixture Is Much Larger Than Its Contract Needs

<!-- METADATA
pattern: OPT113
impact: MEDIUM
class: static
detector: go-test-source-correlated
affected_files: "**/*_test.go"
fix_strategy: small-contract-fixture
title_template: "A Test Fixture Is Much Larger Than Its Contract Needs"
-->

**Anti-pattern**: A test archives, compresses or hashes the linked Go test
executable, or a binary it just built, when the contract under test only needs
ordinary file bytes. The linked test binary can be many megabytes and grows
further under instrumentation such as the race detector, so every repeated
archive pays to move bytes the assertion does not distinguish.

**Detection heuristic**: In a Go `_test.go` file, find one function that opens
or reads the linked test executable (`os.Executable()`, directly or through a
helper that returns it) or the output of an explicit `go build -o` in that
function, and passes those same bytes into a writer made by an archive,
compression or hash constructor (or a direct digest call). A file that inspects
format headers (`debug/elf`, `debug/macho`, `debug/pe`), verifies a signature,
executes a binary, or asserts a file mode stays quiet: there the real binary is
the contract. Reads of a different file beside the executable, and a small byte
fixture going through the same archive path, also stay quiet. If the source
cannot tie the executable bytes to the archive or hash, withhold the finding
rather than guessing.

**Fix recipe (safest first)**:

1. State the contract the test exercises: ordinary bytes and their digest,
   archive layout, executable mode, platform metadata, or the built program's
   actual behavior.
2. For byte, digest and layout checks, create one small shared fixture with
   deterministic bytes and pass it through every existing archive/compression
   assertion. Keep the modes, inventory entries, stale-hash rejection and
   extraction checks intact.
3. Keep a real executable for cases that inspect executable metadata, execute
   the program, or validate a property that a byte fixture cannot represent.
4. Compare the affected test lane before and after on the same commit, runner
   class and instrumentation mode; confirm the test and coverage inventory is
   unchanged.

**Sizing**: The static finding credits neither wall-clock nor runner-minutes.
Runner-minute saving is **unsized** until run timings identify the affected
test and its monthly execution count. As a public single-run observation, not a
general estimate, [openclaw/crabbox#2876](https://github.com/openclaw/crabbox/pull/2876)
reported its package's race lane falling from 256.401 seconds to 61.720 seconds
and the enclosing race job from 16m45s to 11m04s — a runner-time saving of
5m41s for that one observed run. The detector does not claim a merge-wait
saving from source.

**Risk**: MEDIUM. Replacing a real artifact can weaken a test that checks
permissions, architecture, signing, executable metadata or actual execution.
Keep those cases on real artifacts and shrink only the fixtures whose contract
is byte content, hashing or archive shape.

---

### OPT128 — Disposable Postgres keeps full durability on a database test gate

<!-- METADATA
pattern: OPT128
impact: MEDIUM
class: data-driven
detector: disposable-postgres-durability
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: benchmark-disposable-postgres-durability
title_template: "Disposable Postgres keeps full durability on a database test gate"
-->

#### Detection

A measured required check spends its dominant step testing against a disposable
official Postgres service or an earlier job-local `docker run --rm` launch on
a positively identified GitHub-hosted runner. The
workflow declares no custom durability options, conflicting database endpoint,
external database storage, custom startup configuration or tmpfs. Require a
Postgres database test step or a local database scope in the measured step. A
captured test log with a local database endpoint may instead establish
database setup as at least half the captured test step. Generic integration-test labels and non-gating jobs are
insufficient.

#### Fix recipe

Confirm the server contains only test data and is recreated on every job. For
that disposable database only, benchmark `fsync=off`,
`synchronous_commit=off` and `full_page_writes=off`, or a Linux Docker tmpfs at
the image's actual `PGDATA` path. Postgres 18 changed the official image's data
directory layout. Size tmpfs for the database and the runner's available memory.
Use default durability on any separate migration job that needs to model real
durability. Never change a database that outlives the job or contains real data.

#### Sizing

Compare on the same commit with the same test selection, fixtures and runner.
The observed test or database setup duration establishes where to experiment.
It does not measure either a wall-clock or runner-minute saving from changing
durability.

See [PostgreSQL 17 WAL settings](https://www.postgresql.org/docs/17/runtime-config-wal.html),
[Docker Engine tmpfs mounts](https://docs.docker.com/engine/storage/tmpfs/), and
the [official Postgres image's PGDATA and server arguments](https://hub.docker.com/_/postgres).
The Docker launch options were checked against CLI v29.10.2.

```json report-defaults-contract
{
  "disposable-postgres-durability": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt128_disposable_postgres_durability.py:MIN_CAPTURED_DB_SHARE": 0.5
    }
  }
}
```

---

## Category 3: Docker

---

### OPT17 — Sleep-Based Container Readiness

<!-- METADATA
pattern: OPT17
impact: MEDIUM
class: static
detector: bespoke
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: sleep-based-container-readiness
title_template: "Sleep-Based Container Readiness"
-->

**Anti-pattern**: Waiting with `sleep N`, or checking service readiness much less often than the service needs to start.

**Detection heuristic**:

```bash
# Search for sleep in workflow files and docker compose files
grep -rn 'sleep [0-9]' .github/workflows/
grep -rn 'sleep [0-9]' docker-compose*.yml
```

For PR-facing jobs, the static scan also flags an explicit service
`--health-interval` of at least 5 seconds and the same interval in a local
Compose file used by `docker compose up --wait`. It reads the selected
services and withholds for a disabled probe or an unresolved Compose input.
The interval must sit beside a probe command the file declares
(`--health-cmd`, or a Compose `healthcheck.test`), since an image's own
HEALTHCHECK is not visible in the repository. A step that changes directory
before the startup is also withheld. A detached startup without a readiness
wait is outside this check.

For an Actions job with one service, compare the Jobs API's
`Initialize containers` step with its own timestamped service-wait lines.
The pending-to-healthy time must be within one second of a positive multiple
of the configured interval. The wait may end up to one second after the step's
`completed_at`, which the Jobs API reports in whole seconds. Image pulls and network creation fall outside
that wait. The Actions runner also polls Docker's health status with its
own backoff, so the observation cannot establish when an earlier probe
would have passed.

**Sizing**: Leave both savings axes uncredited until a paired benchmark
times the original and changed interval on equivalent jobs (#603). On a
required check with matching logs, show a conditional ceiling for one polling
window. The example subtracts a 1s interval from the current interval,
capped by the observed wait. Savings totals exclude that example.

**Fix**: Add healthchecks to `docker-compose.yml` services and use `--wait` flag with `docker compose up`. Starting the service as a `background: true` step and stopping it with a `cancel:` step is a native pattern for a service the job runs itself (the `cancel:` is needed because the job waits for every background step before cleanup, so a service that never exits would hold the job open) (self-hosted runners: 2.336.0 or later; OPT77's fix covers the runner requirement), but it does not make the service ready: the steps that use it still need a readiness probe, not a fixed `sleep`.

**Real-world example (better-auth)**: PR #8010 replaced `sleep 10` with Docker healthchecks across all adapter integration jobs.

**Review the poll interval.** Docker CLI 29.10.2 documents
[`--health-interval`, `--health-start-interval`, `--health-start-period` and
`--health-retries`](https://docs.docker.com/reference/cli/docker/container/run/).
Compose 5.8.1 documents the [service healthcheck settings](https://docs.docker.com/reference/compose-file/services/#healthcheck)
and [the `up --wait` readiness boundary](https://docs.docker.com/reference/cli/docker/compose/up/).
Keep the same health probe. Check how start-period failures are ignored,
which interval applies during the start period, and how many failed checks
are allowed afterward. If shortening the interval also shortens the time
until an unhealthy verdict, adjust the startup grace period or retries to
preserve that budget and test a slow start and a genuinely unhealthy service.
Benchmark the whole job on the same runner class because the runner's polling
schedule and other required checks can limit the improvement.

```json report-defaults-contract
{
  "health-poll-interval": {
    "decision": "per-pattern-minimums",
    "sources": {
      "scan.py:_OPT17_MIN_HEALTH_INTERVAL_S": 5,
      "collect_runs.py:_OPT17_HEALTH_INTERVAL_TOLERANCE_S": 1,
      "collect_runs.py:_OPT17_EXAMPLE_HEALTH_INTERVAL_S": 1,
      "collect_runs.py:_OPT17_STEP_TIMESTAMP_PRECISION_S": 1
    }
  }
}
```

---

---

### OPT18 — All Containers Started for Single-Service Tests

<!-- METADATA
pattern: OPT18
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: all-containers-started-for-single-service-tests
title_template: "All Containers Started for Single-Service Tests"
-->

**TL;DR**: A test job starts every Docker service (Postgres, MySQL, Mongo…) when it only needs one or two of them.

**Anti-pattern**: Starting all Docker services (Postgres, MySQL, MongoDB, etc.) for a test job that only needs one of them.

**Detection heuristic**:

```bash
# Check if docker compose up runs without specifying services
grep -rn 'docker compose up' .github/workflows/
# Compare against which services each test job actually connects to
```

**Fix**: Use `docker compose up <service-name>` or Docker Compose profiles to start only needed services.

**Real-world example (better-auth)**: Each adapter job starts all database containers but only tests against one.

---

---

### OPT19 — Test Source Sleep Dominance (includes Playwright `waitForTimeout`)

<!-- METADATA
pattern: OPT19
impact: HIGH
class: static
detector: repo-file-check
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: test-source-sleep-dominance-includes-playwright-waitfortimeo
title_template: "Test Source Sleep Dominance (includes Playwright `waitForTimeout`)"
-->

**TL;DR**: Tests waste time on fixed sleeps baked into the test code — waiting a flat number of seconds instead of waiting for the thing to actually be ready.

**Anti-pattern**: Test steps spend significant time sleeping inside the test source (fixed-ms `setTimeout`, `page.waitForTimeout`, `cy.wait`, raw `sleep()`, polling loops) — not in workflow YAML. OPT17 only detects sleep in workflow files; this pattern catches the much larger category of sleep embedded in test source.

**Subtypes** (all count; use the BROADEST scope — do not pick just one):

- **Playwright hardcoded waits** — `page.waitForTimeout(N)` or bare `waitForTimeout(N)`. These are the most common offender in e2e test suites.
- **Cypress** — `cy.wait(N)` (note: `cy.wait('@alias')` waiting on a network intercept is OK; numeric ms is the anti-pattern).
- **Node/Jest/Vitest** — `await new Promise(r => setTimeout(r, N))`, `await sleep(N)`, `await delay(N)` in `*.test.ts` / `*.spec.ts`.
- **Integration-test fixtures** — `sleep N` in shell wrappers, `time.sleep(N)` in Python tests, fixed waits before assertion retries.
- **Go tests** — on a drilled long pole whose log runs `go test` (plain, `-v` or `-json`): constant `time.Sleep` / `<-time.After` waits in a `_test.go` body that dominate the measured test or package time; repeated, equally spaced wait/poll/retry output inside one test; or a `-race` job whose test files synchronously re-execute the race-built test binary, so each child pays the race runtime's exit sleep.

**Detection heuristic (run ALL greps; aggregate matches; sum `sleep_ms` across every file)**:

```bash
# Playwright (the dominant case in monorepos with an e2e package)
grep -rn 'page\.waitForTimeout(\|waitForTimeout([0-9]' \
  packages/ e2e/ playwright/ tests/ integration-tests/ \
  --include='*.ts' --include='*.spec.ts' --include='*.test.ts' 2>/dev/null

# Cypress
grep -rn 'cy\.wait([0-9]' cypress/ e2e/ --include='*.ts' --include='*.js' 2>/dev/null

# Raw setTimeout / sleep / delay inside test files (large N only — 1000ms+)
grep -rn 'setTimeout(.*,\s*[1-9][0-9]\{3,\}\|await sleep(\|await delay(' \
  packages/ e2e/ tests/ --include='*.test.ts' --include='*.spec.ts' 2>/dev/null

# Python test sleeps (when repo has Python tests)
grep -rn 'time\.sleep([0-9]' tests/ --include='*.py' 2>/dev/null
```

**Canonical search paths for monorepos**: `packages/*/e2e/tests/**`, `packages/*/tests/**`, `packages/*/src/**/*.test.ts`, `packages/playground/**`, `packages/memory/integration-tests/**`, top-level `e2e/**`, `playwright/**`, `cypress/**`, `integration-tests/**`. Do NOT stop after the first directory — iterate through each of these before finalizing the finding.

**Aggregation**: Sum `sleep_ms` across EVERY matched file. Compute total sleep per full test run (if test is a single script, sum is the per-run cost; if test is sharded, divide by shard count only if each shard runs a non-overlapping subset). Report the per-run total and the source-of-truth file list in `evidence`.

**Fix**: Replace with event-driven waits. For Playwright: `page.waitForSelector`, `page.waitForLoadState`, `expect(locator).toBeVisible({ timeout })`. For Cypress: `cy.wait('@alias')` on route aliases. For DB/service readiness: ping the service in a bounded retry loop (e.g. `@testcontainers` readiness probes).

For a Go test that reaches production poll intervals or grace periods, run the waiting test on `testing/synctest`'s virtual clock. If that dependency cannot use the virtual clock, expose only the interval as a package variable that the test shortens and restores with `t.Cleanup`; keep the production default and timeout assertions unchanged. For synchronous race-built helper children, preserve every inherited `GORACE` option and append `atexit_sleep_ms=0` only to the child environment. Do not apply that override to the parent race job or asynchronous children.

The Go routes fail closed. A test-body sleep counts only when its duration is a literal or a package `const` (a `var` interval may already be shortened by the tests), it runs unconditionally (not in a loop, branch, `select`, goroutine or closure other than an inline `t.Run` body), and the test does not call `t.Parallel`, skip, return early or use `testing/synctest`; the constant total must be at most, and at least half of, the measured test time (or, without `-v`, the package time from a `go test` line with no `-run`/`-skip` filter; a `(cached)` package ran nothing), and at least one fifth of the job. The poll route needs at least two consistent intervals inside one test, timed by `go test -json` or the runner's own line timestamps, with the same shares. The race route needs a `-race` `go test` (or `GOFLAGS`) line, a package the job ran, at least three synchronous call sites that re-execute `os.Args[0]` (directly or through a helper returning `*exec.Cmd`), no asynchronous `Start`, and no `atexit_sleep_ms` anywhere in the package or the log. Sleep and poll findings state the runner-minute saving as a ceiling from one representative run and the workflow's 30-day run count; the race finding is unsized, because the log does not count helper re-execs.

Public examples cut a detached-seed matrix under `-race` from 558.58 s to 297.99 s (one local run each side) in [openclaw/crabbox#2969](https://github.com/openclaw/crabbox/pull/2969), move fixture waits to virtual time in [openclaw/crabbox#2455](https://github.com/openclaw/crabbox/pull/2455), and remove the race exit sleep only for synchronous helper children in [openclaw/crabbox#1761](https://github.com/openclaw/crabbox/pull/1761).

**Real-world example (mastra golden 2026-04-09)**: 37 `page.waitForTimeout()` calls across `packages/playground/e2e/tests/` totaling 65,500ms per full run. On E2E kitchen-sink (2,368 runs/mo × 65.5s/run) this is 2,585 min/mo. Initial detection required grepping `page.waitForTimeout` in the `packages/playground/e2e/` scope — looking only at `stores/*.test.ts` misses it entirely.

#### Measured test timer cadence

A test can wait on production heartbeats, leases or polling intervals
without a sleep call in its own source. The drilled test step can expose
this shape in a completed pytest duration table, Bun's native per-test
output, or a Jest/Vitest JSON result printed in the log. Each comparison
uses one invocation and one resolvable test file. At least three distinct
test calls must align within 50 ms of integer multiples of the same
cadence of at least one second, including fractional intervals, with one full interval
and a longer multiple. Setup and teardown rows, replayed results,
unreadable paths and steps that change directory do not supply that
evidence.

Use pytest 9.2.0 `--durations=0`, Bun 1.5.0's standard test reporter,
Jest 30.5.2 `--json`, or Vitest 5.1.2 `--reporter=json` to capture the
timings. Bun's ordinary reporter already prints per-test elapsed time.
Those results measure elapsed time. They do not identify CPU time or
prove which code waited. Jest prints its `--json` result to standard
output unless `--outputFile` is set. Vitest 5.1.2's JSON reporter writes
`.vitest/json/output.json` unless `outputFile` is set, and the log shows
only that path. When the result is in a file, print it in the same test
step, for example with `cat .vitest/json/output.json`, so the audit can
read it. See the [pytest duration report](https://docs.pytest.org/en/stable/how-to/usage.html#profiling-test-execution-duration),
[Bun reporters](https://bun.com/docs/test/reporters), [Jest CLI](https://jestjs.io/docs/cli#--json),
and [Vitest JSON reporter](https://vitest.dev/guide/reporters#json-reporter).

Inspect the named test file and its direct imports for interval, lease,
timeout and poll constants of the observed size, including the equivalent
in milliseconds. Treat matching source as a lead. Confirm the wait with
a profile or a controlled timing comparison. Inject the clock or cadence
for the affected tests, retaining the production default and deadline
assertions. Reset test clock state after each test. No saving is credited
before the proposed change is measured (#603).

```json report-defaults-contract
{
  "opt19-timer-cadence-minimums": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt19_test_timer_cadence.py:MIN_MATCHED_TESTS": 3,
      "detectors/opt19_test_timer_cadence.py:MIN_CADENCE_S": 1,
      "detectors/opt19_test_timer_cadence.py:CADENCE_TOLERANCE_S": 0.05
    }
  },
  "opt19-timer-cadence-display-cap": {
    "decision": "rendered-row-caps",
    "sources": {
      "detectors/opt19_test_timer_cadence.py:_MAX_TESTS_SHOWN": 8
    }
  }
}
```

---

---

### OPT20 — Unpinned Docker Image Tags

<!-- METADATA
pattern: OPT20
impact: LOW
class: static
detector: regex
match: "image:\s*[\"']?[\w./-]+:latest\b"
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: unpinned-docker-image-tags
title_template: "Unpinned Docker Image Tags"
-->

**Anti-pattern**: Docker services in docker-compose or workflow files using `:latest` or no tag. Causes non-deterministic pulls and prevents layer caching.

**Detection heuristic**:

- grep for image names without version pins in `docker-compose*.yml` and workflow files
- Flag any image reference that doesn't include a specific version tag

**Fix**: Pin all Docker images to specific version tags (e.g., `postgres:16.2` not `postgres:latest`).

---

### OPT102 — Foreign-Architecture Image Compilation Runs Under Emulation

<!-- METADATA
pattern: OPT102
impact: HIGH
class: static
detector: bespoke
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,Dockerfile*"
fix_strategy: emulated-multi-platform-image-compilation
title_template: "Foreign-Architecture Image Compilation Runs Under Emulation"
-->

**Anti-pattern**: A Docker Buildx or `docker build` step on one inspected builder
node builds a Linux architecture foreign to that node's native platform from a
repository-local Dockerfile whose compile
or source-install stage does not run on the build platform
(`FROM --platform=$BUILDPLATFORM`). Buildx then runs that work through emulation,
which is often far slower than native compilation. Target flags such as `GOARCH`,
`GOOS` or `--target` inside a target-platform stage do not avoid this: the compiler
itself still runs emulated.

**Detection heuristic**:

- require a foreign Linux platform on a job whose `runs-on` resolves to a
  different native platform; resolve literal environment,
  matrix, reusable-workflow input, and earlier-step output values, while leaving
  unknown values silent
- read only a repository-local build context and Dockerfile
- require a compile command in a Dockerfile stage the built target reaches; recognize
  common Go, Rust, CMake, Ninja, Meson, Node native-addon, Python wheel, Maven, and
  related build commands, including shell heredocs
- count `npm ci` or `npm install` only when the stage explicitly requests source
  builds with a skip-prebuilt or `npm_config_build_from_source` flag
- stay quiet when that stage's `FROM` uses `--platform=$BUILDPLATFORM`, directly or
  through the stage it is based on
- confirm the log diagnosis only when `docker buildx inspect --bootstrap` shows
  exactly one builder node; skip user-configured platforms marked with `*` and use
  the first detected platform as that node's native platform, failing closed when
  the inspect block is missing, lists multiple nodes, or contains no detected platform
- confirm the opportunity from buildx per-platform `RUN` and `DONE` lines; report
  source installs separately and size the opportunity only when foreign-architecture
  compile and source-install time is at least half of all measured cold image-build
  layer time and, when native compilation was measured, each measured foreign
  architecture takes at least twice that native compile time; include shared-stage
  layers without a platform prefix in the cold-layer total, and let a foreign-only
  build qualify against the cold-layer share alone

**Fix**: Build platform-independent output once in a stage based on
`FROM --platform=$BUILDPLATFORM`, passing the target architecture to a supported
cross-compiler, then copy the artifact into each target image. Native
cross-compilation still costs about one native compile per extra architecture, so
size the saving as the emulated seconds minus the native seconds for each foreign
architecture, and retain cache import/export, image export, and push time. cgo with
`CGO_ENABLED=1`, Rust `-sys` crates, and native Node add-ons can require
`tonistiigi/xx` or `gcc-<arch>-linux-gnu`. If the toolchain cannot cross-compile
safely, build on native runners per architecture and merge the manifests; check
each runner's cores and memory against link-time optimisation and parallel links,
and build only the binaries the image ships. Preserve every platform, verify the
produced binary architecture, test each image natively, and compare total runner
minutes as well as wall time.

---

### OPT114 — Docker Image Layers Repeat npm Advisory Lookups Already Run by CI

<!-- METADATA
pattern: OPT114
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,Dockerfile,**/Dockerfile*"
fix_strategy: avoid-duplicate-docker-npm-audits
title_template: "Docker image layers repeat npm advisory lookups already run by CI"
-->

**Anti-pattern**: A CI job runs `npm ci` on the host with npm's default audit
reporting, then builds a local Dockerfile whose `RUN npm ci`, `npm install` or
`npm prune` commands make the same advisory lookup again. Several image layers
can repeat the request, and a slow advisory service can hold up the image build.

**Detection heuristic**: Require both halves in one readable job. The host
half is a direct `npm ci` that keeps audit on: its flags, step/job/workflow
environment and every repository `.npmrc` from its effective working directory
(`defaults.run.working-directory` included) up to the checkout root leave audit
enabled, and it runs whenever the image build runs (no `if:`, or the build's
own `if:`). The image half is a local Docker build whose selected stage, or a
stage it builds from, runs `npm ci`, `npm install` or `npm prune` with audit
still on after copying in that same host lockfile. Image audit settings are read
as Docker applies them: `ENV`/`ARG NPM_CONFIG_AUDIT`, `npm config set audit`
and an `.npmrc` copied into the image, in instruction order; a build-context
`.npmrc` the Dockerfile never copies does not count. Heredoc bodies and quoted
text are data, not commands. Expressions, `cd`/`--prefix` directory changes,
remote contexts, unreadable files, unknown audit values, an unselected stage, a
separate lockfile, and Docker commands that already disable audit stay quiet.

**Fix recipe (safest first)**:

1. Keep the host `npm ci` audit reporting unchanged so the job still reports
   advisories once.
2. Add `--no-audit` only to each image-layer `npm ci`, `npm install` and
   `npm prune` that the finding names. Preserve lockfile resolution, lifecycle
   scripts, production pruning and every image input.
3. Build the old and new image from the same lockfile, compare the application
   artifacts and installed production package versions/integrities, then run the
   image's existing smoke or syntax check.

**Sizing**: Runner-minute effect is a **saving** because the same image-build
runner waits on fewer advisory requests. The static finding is **unsized**: it
has neither measured Docker-layer duration nor the job's 30-day run count. Use
matched before/after layer timings to size it; do not import another project's
numbers as a forecast. Wall-clock also goes down only when these layers are on
the job's gating path.

**Public evidence**:

- [OpenClaw Crabbox pull request #1804](https://github.com/openclaw/crabbox/pull/1804)
  is the merged change for this shape.
- [OpenClaw Crabbox pull request #1807](https://github.com/openclaw/crabbox/pull/1807)
  measured the original Dockerfile reproducing the stall with install at 242.8
  seconds and build/prune at 423.4 seconds; the Docker build then completed in
  24 seconds. Those are that pull request's samples, not a forecast.

**Risk**: LOW when the host audit remains mandatory. The change must not disable
the last advisory report, alter dependency resolution or pruning, or skip the
image's parity checks.

---

### OPT129 — Docker build context includes .git or node_modules

<!-- METADATA
pattern: OPT129
impact: MEDIUM
class: static
detector: docker-build-context
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,Dockerfile,**/Dockerfile*,.dockerignore,**/.dockerignore"
fix_strategy: trim-docker-build-context
title_template: "Docker build context includes .git or node_modules"
-->

**Anti-pattern**: A job runs `docker build`, `docker buildx build` or
`docker/build-push-action` on a local context directory. The Dockerfile copies
the whole context with `COPY .` or `ADD .`, and the `.dockerignore` the build
reads is missing or does not exclude `.git` and `node_modules`. The builder
receives those files before its first step runs, and the broad copy puts them
in the image, so any change to them invalidates the copied layer and every
layer after it.

**Detection heuristic**: Read the build's literal context and Dockerfile
(`context`, `file`, the step's effective working directory). The action must
name `context`: without it the action builds from the Git context, not the
checkout. Read `<Dockerfile>.dockerignore` beside the Dockerfile when it
exists, else `<context>/.dockerignore`. A directory counts only when an
earlier step in the job leaves it in the context: `.git` when the context is
the repository root of an `actions/checkout` without `path:`, and
`node_modules` when the context holds a `package.json` and an earlier npm,
pnpm, Yarn or Bun install ran in that directory. `.git`, `/.git/`, `**/.git`,
`.git/**` and an allowlist `*` all exclude it; a negation that could
re-include part of it leaves the build unclassified. Expressions, remote
contexts, `cd`/`pushd` before the build, `--target`, a `COPY --from` and copies
of named paths stay quiet.

The static match is an unsized observation. The finding is admitted with
measured evidence only from a captured log of a required check: BuildKit's
`#<n> transferring context: <size> <time>` line inside the matched build step,
at least three seconds and at least a tenth of that step's duration.

**Sizing**: Credit neither a wall-clock nor a runner-minute saving. The
measured transfer is the ceiling: the trimmed context still transfers the
files it keeps, so a paired build with the exclusions in place is needed to
size the change. The paired experiment harness is tracked in #603.

**Hand-off**: ci-speedup does not prescribe the change. The finding's prompt
hands the coding agent the build, the `.dockerignore` it reads, the broad copy
and any measured transfer. The agent checks which files the image and its
build steps really read (generated files, `.git` metadata used for version
stamps, vendored modules) before excluding anything, and compares the image's
contents and its existing tests before and after the change.

**References:** [Docker build context and `.dockerignore` files](https://docs.docker.com/build/concepts/context/)
(Docker Engine 28), including the `<Dockerfile>.dockerignore` lookup.

**Relations:** OPT4 covers a missing layer cache and OPT114 repeated npm
advisory lookups inside image layers. This pattern covers what the build sends
to the builder and copies into the image.

```json report-defaults-contract
{
  "docker-context-transfer-floor": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt129_docker_build_context.py:MIN_TRANSFER_S": 3,
      "detectors/opt129_docker_build_context.py:MIN_STEP_SHARE": 0.1
    }
  }
}
```

---

## Category 4: Parallelization

---

### OPT21 — Unnecessary `needs:` Dependencies

<!-- METADATA
pattern: OPT21
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: unnecessary-needs-dependencies
title_template: "Unnecessary `needs:` Dependencies"
-->

**TL;DR**: A job waits on another job it doesn't actually depend on, delaying it for no reason.

**Anti-pattern**: Jobs declaring `needs:` on another job when they don't actually consume its outputs, artificially serializing the workflow.

**Detection heuristic**:

```bash
# Parse workflow YAML for needs: declarations
# Check if the dependent job uses any outputs/artifacts from the dependency
```

**Fix**: Remove `needs:` unless the job genuinely requires outputs from the dependency, or the dependency is a gate (e.g., lint must pass before deploy).

**When a `needs:` edge is the right call**: a cheap check job in front of expensive jobs (lint, pre-commit, a format or type check, a lockfile check) trades the check's own duration in wall clock for the runner minutes saved whenever it fails, because the expensive jobs never start. OPT21 does not flag a wait on such a check-only gate:

- **What counts as a check-only gate.** Every step is setup (checkout, `setup-*`, cache or a dependency install) or a recognised check command, and at least one check runs unconditionally. A step named as a check (Check…, Verify…, Lint…) also counts when its body is a short inline check script; the name never makes anything that builds, tests, deploys or publishes a check.
- **What disqualifies a gate.** A check that can pass on failure (`|| true`, `--exit-zero`) or is piped into other work; a job with outputs, artifacts, services, a container, an environment, `defaults`, a custom `shell`, a reusable-workflow `uses:` or `continue-on-error`; a gate that itself waits on another job; any step the detector cannot read. A check that only runs under an `if:` does not count as the gate's check.
- **When the wait is still flagged.** Any job the waiting job needs is not a check-only gate, or the waiting job runs whatever the gate's result (`always()`, `failure()`, `cancelled()` in its `if:`). Anything the detector cannot classify is still flagged.
- **"Cheap" is judged by what the gate runs, not by how long it takes**, so a slow gate is not an OPT21 finding. To make a gate cheaper, keep it short: it adds its full duration to every PR's wait.

---

---

### OPT22 — Sequential Workflows via `workflow_run`

<!-- METADATA
pattern: OPT22
impact: MEDIUM
class: static
detector: yaml-on-trigger
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: sequential-workflows-via-workflow-run
title_template: "Sequential Workflows via `workflow_run`"
-->

**Anti-pattern**: Chaining workflows with `workflow_run` when they could run in parallel as jobs within a single workflow.

**Detection heuristic**:

```bash
grep -rn 'workflow_run' .github/workflows/
```

**Fix**: Consolidate into a single workflow with parallel jobs, or use `workflow_call` for reusable workflows that can run concurrently.

**Required-checks caveat**: consolidating workflows renames the checks (the old `workflow_run` check name disappears). If the old check was a required status check, add the new job's check name to branch protection as a required check (or the ruleset equivalent), or the consolidated work silently stops gating merges until that admin-only step is done. If the consolidation routes the old check's work behind a `needs:` edge and an aggregator, see OPT75's [dependency-failure skip caveat](#opt75--long-pole-optimize-or-relocate-the-dominant-step) — a dependent skipped by a failed dependency reports skipped, not failed, so the aggregator must run with `always()` (not `!cancelled()`, which a cancelled run skips) and propagate every `needs.<job>.result`, and keeping the required check name on that aggregator re-gates the merge without an admin.

---

---

### OPT23 — Single-Threaded Matrix (`max-parallel: 1`)

<!-- METADATA
pattern: OPT23
impact: MEDIUM
class: static
detector: yaml-path
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: single-threaded-matrix-max-parallel-1
title_template: "Single-Threaded Matrix (`max-parallel: 1`)"
-->

**Anti-pattern**: Setting `max-parallel: 1` on a matrix strategy, running all variants sequentially.

**Detection heuristic**:

```bash
grep -rn 'max-parallel' .github/workflows/
```

**Fix**: Remove `max-parallel` or increase it. If sequential execution is needed for resource constraints, document why.

---

---

### OPT24 — Long Test Job Without Sharding

<!-- METADATA
pattern: OPT24
impact: HIGH
class: static
detector: yaml-path-absent
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: long-test-job-without-sharding
title_template: "Long Test Job Without Sharding"
-->

**TL;DR**: A test job runs for many minutes as one big job; splitting it into parallel shards would finish it far sooner.

**Anti-pattern**: A single test job running all tests sequentially when the test framework supports sharding.

**Detection heuristic**:

- Identify test jobs with wall-clock time >5 minutes
- Check if the test framework supports sharding (Playwright `--shard`, vitest `--shard`)
- Check if sharding is configured
- For `go test` / `go test -coverprofile`, require sampled package summaries to show that one package owns at least 60% of the package time and of the job's P50. Missing summaries and balanced packages are not classified. A matrix value reaching `go test -run` / `-skip` counts as an existing shard only when the split is a verified partition: the filter values are distinct and, for the one literal package (resolved against the step's working directory), every `Test`/`Fuzz` function in its `*_test.go` files runs in exactly one leg. A provable non-partition (a repeated value, a single leg, or a test that runs in no leg or in several) is classified normally and the finding names the test or value. A split that cannot be checked (generated or file-fed values, a wildcard or unreadable package, subtest filters, build-constrained tests) produces no finding and is listed as held back because the partition could not be verified; it is never reported as verified.

**Fix**: First measure the worker count inside the existing job with OPT88 and use its idle cores safely. Only then add matrix-based sharding. E.g., Playwright: `--shard=${{ matrix.shard }}/${{ strategy.job-total }}`. When the split pieces are few and each leg would repeat a large setup, running the shards as a `parallel:` step group inside the one job is the alternative: setup is paid once and no new check names appear. But in-job shards share one runner's cores, and most test runners already use every core, so the saving is often near zero; separate jobs or a matrix are what add machines (OPT77's fix covers the syntax and runner requirement; OPT75's covers the independence checklist and why the saving is an upper bound until benchmarked).

Go has no native suite-shard flag. For one dominant package, first list its test names with `go test -list`, using the same build tags and flags (`-race`, `-tags`) as the run, then partition that exact list exhaustively and disjointly and give each matrix leg an anchored `-run` expression applied to that package only. Every other package the step tests runs unfiltered in exactly one leg, so every test still runs exactly once. Keep the old required check name on an `always()` aggregate job that fails unless every leg succeeded. A coverage gate additionally needs one atomic profile per shard, artifact upload from every leg, profile merging only after all legs succeed, and the unchanged threshold applied to the merged profile. Public examples split a race suite into four legs in [openclaw/crabbox#2455](https://github.com/openclaw/crabbox/pull/2455), split a normal CLI test run into four partitions in [openclaw/crabbox#2875](https://github.com/openclaw/crabbox/pull/2875), and cut a coverage gate from 20m06s to 10m13s while increasing summed coverage runner time about 46.5% in [openclaw/crabbox#2810](https://github.com/openclaw/crabbox/pull/2810).

**Required-checks caveat**: if the job you're sharding is a **required status check** (a merge gate — which the long pole usually is), the new shard jobs must be added to branch protection as required checks (or the ruleset equivalent), or the sharded-out test work silently stops gating merges — everything stays green while the gate no longer actually runs it. The split isn't complete until the new jobs gate the merge, and re-establishing that gating is usually an admin-only step. If the split routes the old check's work behind a `needs:` edge and an aggregator, see OPT75's [dependency-failure skip caveat](#opt75--long-pole-optimize-or-relocate-the-dominant-step) — a dependent skipped by a failed dependency reports skipped, not failed, so the aggregator must run with `always()` (not `!cancelled()`, which a cancelled run skips) and propagate every `needs.<job>.result`, and keep the aggregator's required check name and update its `needs:` for every new shard. Have an admin update the required set in the ruleset or branch protection. Size each new job for its own workload and measure the added setup floor. See "Checklist for a job split" in `references/structural-track.md`.

**Wall-clock vs runner-minutes**: Sharding splits only the measured test execution across **PARALLEL** jobs. First subtract compilation and other pre-test work that every shard repeats. A compiled-language step with no measurable compile/test split is a measure-first opportunity with no credited saving. For `N` shards, repeated pre-test work adds roughly **(N−1) × the pre-test floor** in runner-minutes. Sharding can still lower **wall-clock** when enough test payload remains, but the bill axis must include that repeated floor. Note diminishing returns: sharding floors at the per-job fixed overhead, so it must be **stacked** with cache fixes that attack that overhead (warm build cache, dependency cache, browser-binary cache) — past a certain shard count the setup tax dominates and adding shards stops moving wall-clock. See `wall-clock-methodology.md` §7.

When the existing runner is already saturated, extra shard jobs buy wall clock only by spending runner-minutes: every job repeats checkout, setup, and any in-step compile before its tests. Safe in-job workers come first because they can lower both wall clock and runner-minutes without adding that per-job tax.

**Already sharded, but the selected file count changes:** A literal shard axis
or a two-size matrix picked from literal lists can waste setup on light pull
requests and under-shard heavy ones. This variant requires a changed-path
selector feeding the test command, usable file counts from the selector's log,
complete shard timings from the same workflow version and runner class, and
at least four pull requests at one shard count. Read at most twelve distinct
pull requests per candidate, spread across the retained runs, and at most
24 new selector logs per audit. Reuse selector logs common to several jobs.
The larger selection cohort
must take at least twice as long on both the slowest shard and the sum of
test-step durations. A selector that already produces the shard list stays
quiet.

Treat the measured setup time as an initial per-shard test payload target and
divide it by the sampled test seconds per selected file. Replay
`ceil(selected files / files per shard)` on the same pull requests with a cap of
twice the largest observed shard count, subject to the platform's matrix limit.
Subtract repeated setup on small runs and charge it on large runs. Withhold
the recommendation if this replay saves no runner minutes. Report the estimate
for that observed sample, leaving monthly runner-minute and merge-wait savings
uncredited until the new plan runs on the same selections.

Calibrate selected and full-suite runs separately, and pass
`strategy.job-total` to the runner. Keep required check names stable through an
`always()` summary before changing the matrix. That check must distinguish a
successful selection of zero tests from a failed selector or absent shard, and
reject failed or cancelled shards. Compare the exact selected files and
full-suite fallback coverage, queue time, and total runner minutes before and
after; keep the change only if it preserves coverage and does not increase
total runner use.

```json report-defaults-contract
{
  "selection-sized-shard-matrix": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt24_selection_sized_shards.py:_MIN_RUNS": 4,
      "detectors/opt24_selection_sized_shards.py:_MAX_LOGS": 12,
      "detectors/opt24_selection_sized_shards.py:MAX_SELECTOR_LOG_READS": 24,
      "detectors/opt24_selection_sized_shards.py:_DURATION_RATIO": 2.0,
      "detectors/opt24_selection_sized_shards.py:_MAX_GROWTH": 2
    }
  }
}
```

**Partition-correctness caveat**: a sharded split is only as safe as its guards, and the failure mode is silent — everything stays green while coverage quietly drops. Whichever shape the fix takes (matrix job, in-job `parallel:` step group, or a hand-rolled background-process split), the agent's own tests must prove, not assume: (1) **the shards partition the input set exactly** — every item (page, test file, spec) is covered by exactly one shard across every valid shard count, not left out or doubled up by an off-by-one in the index math; (2) **the shard count is validated where it is read**, in every step that reads it — an empty, zero, or non-numeric count must fail the job loudly rather than silently running zero shards or one shard that claims the whole sweep; (3) **a documented rollback to a lower shard count (often 1) does not itself defeat the guard tests** — if the tests hardcode or derive their expectations from the *current* shard count instead of exercising the real script/workflow logic at an independent count, dialing the count down for an incident silently turns the new guard tests into no-ops at exactly the moment they're needed; and (4) **a result-collection step that merges per-shard verdicts keeps every failure**, not just the first or last one it sees. A split that passes functionally but fails any of these checks is a finding that found a problem, not a safe win — report it as unverified.

---

---

### OPT25 — Shard Imbalance

<!-- METADATA
pattern: OPT25
impact: MEDIUM
class: data-driven
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: shard-imbalance
title_template: "Shard Imbalance"
-->

**TL;DR**: One slice of a parallel test matrix takes far longer than the others, so the whole job waits on that single slow slice.

**Anti-pattern**: A matrix job where the slowest leg takes >3x longer than the fastest. The workflow's wall clock is bounded by the slowest leg, so the imbalance negates the parallelism benefit.

**Classify within the slowest leg's family before choosing a remedy:**

Strip trailing digits and separators from named variants (`slow-0` → `large`), preserving other matrix axes. Families exist only on an explicit `shard` / `partition` axis (`Shard slow-0`); unmarked numbered variants such as `postgres-14` or `Node.js 20` are distinct configurations. Rank and average only that family; a slower leg of another family in the same matrix still floors the saving. Without a named family structure, preserve the existing classification below. Recognizable platform/runtime version labels remain heterogeneous. Named shard families need no particular starting index: one-based and partially sampled families are supported. A singleton named family has no peer evidence and is not pooled with other families.

**Atomic-unit case:** when the family's slowest median is at least **1.6×** its second-slowest, use the oversized-test/file hypothesis even with an explicit shard marker. Inspect test timings to confirm an indivisible unit, then split the slow test itself (subtests, a table-driven partition, or a smaller file). Adding shards or timing data cannot spread that unit. Model `slow − max(slow/2, second)` and apply the existing workflow and cross-workflow bounds. Evidence names the family and the rule. Otherwise retain the plain-imbalance remedy, using the family mean.

**Other cases:**

1. **Homogeneous sharded suite** — the matrix axis is an explicit `shard` / `partition` index (`test (shard 1/4)`, `(partition 2)`). The legs run *interchangeable slices of one test suite*, so a slow shard is a **distribution** problem. Fix = rebalance.
2. **Heterogeneous matrix of distinct legs** — the matrix axis is a set of *different packages / configs / backends* (`@org/prisma-adapter …` vs `@org/memory-adapter …`; `(postgres)` vs `(mysql)`). The legs do **genuinely different work** and are **NOT interchangeable** — you cannot move tests between them. A slow leg here is the **long pole**, not a distribution skew. Fix = split the slow leg itself, NOT rebalance.

**Fix recipe**: First apply the family-scoped atomic-unit rule above: split the oversized test or file and inspect the planner knobs below for the next step. For findings outside that case, the remedy depends on which case the detector classified (the finding's evidence says which). For a **homogeneous sharded suite**, rebalance the distribution — enable timing-based splitting (pytest-split, nextest timing data) or raise the shard count so the hot shard drops toward the mean leg. For a **heterogeneous matrix of distinct legs**, you cannot rebalance non-interchangeable legs — split the slowest leg itself (sub-shard that package's suite, or split its backends into parallel jobs); the saving floors at the next-slowest leg.

**Next step / planner knobs:** when the atomic split floors at the second leg and at least two remaining legs lie within ±15% of their median, first use OPT88 to measure and fill idle cores inside each existing job, then raise this family's shard count. The plateau is the planner target; keep the combined ceiling separate from the first fix and cap it through `wall_clock.py`'s existing cross-workflow bounds. Without a measured cross-workflow floor, offer only qualitative guidance. For a `fromJSON(needs.<job>.outputs.<x>)` matrix, follow that output to its producing step and surface numeric `--shards`, `--split-shards`, `--*-target-seconds`, or `--shard-count` flags from its command. Otherwise name "the repo's matrix planner". Inspect which knob controls the named family before changing it.

**Runner-minute effect:** rebalancing the same existing jobs is roughly neutral. Raising the shard count adds jobs that each repeat checkout and setup and are billed separately, so it usually raises runner-minutes; on a runner that already uses all of its cores, the extra shards buy wall clock by spending those minutes.

**Detection heuristic**:

- Collect per-leg median duration of a matrix base across sampled runs; flag an atomic-unit ratio of at least 1.6×, or a plain imbalance if `max_leg_median / min_leg_median > 3` (**lower to 2x** when the slow leg is the workflow's long pole).
- **Classify the case**: without a named family, the matrix is *sharded* (case 1) only when the varying axis token is an explicit `shard`/`partition` marker. A prefix-varying / named-package / named-config axis is *heterogeneous* (case 2). Bare-number axes (node versions, etc.) are treated as heterogeneous (they are not interchangeable shards).
- **Static early warning**: inspect repository sharding scripts for a sorted test list assigned by position (`names[index::count]`, or a sorted JavaScript list filtered by `index % count`). Inserting one test reshuffles most existing assignments even before sampled legs cross the imbalance threshold. A stable name hash, or a list whose sort key/comparator demonstrably reads measured timings or weights, stays quiet: dealing a timing-sorted list is already timing-based. A custom key or comparator alone is not proof: name-derived ordering such as `key=str.lower`, `key=len`, or `a.length - b.length` still warns. The key reads timings when it names a timings, durations, or weights map or field, including as part of a compound name (`weights_map[name]`, `test_durations.get(name, 0)`, `testTimings[a]`, `b.durationMs`), or calls a helper defined in the same script that does. A key or comparator imported from another module, or a module attribute, cannot be read, so the scan cannot classify it and withholds the warning.
- A matrix using Vitest, Jest or `bun test --shard=i/n` also gets an early warning when
  it uses the default file assignment or a readable custom shard sorter without
  a measured sort key. The scanner reads Vitest
  `test.sequence.sequencer` or Jest `testSequencer`. The same measured-key rule
  applies. A computed config, an unfollowable sequencer, a Jest preset other
  than ts-jest, or a shard packer that reads recorded times elsewhere stays
  unclassified.
- Warn when each leg of a shard matrix independently fetches a timing record
  from a mutable branch, the latest workflow run, or a cache restored by key
  prefix. A pinned reference from one planner, a same-run artifact, and a
  fetch that only one leg runs (`if: matrix.shard == 1`) are outside this
  warning. The static
  finding carries no savings because it has no measured difference in shard work.

**Fix — case 1 (sharded suite), achievable by redistribution**:

- Hash-based partitioning (nextest): increase shard count to dilute hot shards.
- Explicit test lists: rebalance based on measured per-test runtimes.
- Timing-based sharding (pytest-split, nextest timing data): enable it.
- For [Vitest](https://vitest.dev/config/sequence),
  [Jest](https://jestjs.io/docs/configuration#testsequencer-string), and Bun
  (`bun test --shard=i/n`), upload per-file durations from every CI shard.
  Use Vitest's JSON reporter, Jest's `--json`, or Bun's `--update-timings`.
  Add a Vitest or Jest `shard()` sequencer that sorts longest first, breaks
  ties by path and assigns each file to the currently lightest shard. Estimate
  new files by size until CI measures them. Bun cuts shards by recorded time
  when given [`--timings`](https://bun.com/docs/test/parallel), so a Bun
  matrix that passes it is not flagged.
- Update the stored weights after every complete default-branch run. Move
  each known weight halfway toward the latest measurement, `w = (w + new) / 2`.
  Use the first valid measurement as the initial weight. PRs only read the
  record. Resolve one record at run start, for example in a planner job that
  publishes the timing commit or immutable artifact ID to every shard.
  When a record refreshes while a run is in flight, the next run can use it.
  For each shard count check that the union is the full test list and each
  test appears once. The prior [timing-sharder example](https://github.com/starslingdev/skills/issues/509)
  uses longest-first packing and refreshes its record hourly. Its author
  reported ten shards at about 150 s each on a lockfile bump.
- Set a per-file budget from the observed suite timings and target shard time.
  Flag a file above budget in the timing update, and split it before adding
  machines. For pytest, a small collection plugin can deal out the oversized
  module by test node ID with a deterministic assignment from the same pinned
  record. Keep fixtures and collect-only parity, and check that every collected
  node ID runs once. For Playwright, `fullyParallel: true` can shard individual tests.
- When two sharded suites gate the same check and use one fixed pool, transfer
  a machine from the suite whose slowest shard finishes earlier to the other
  suite. Repack each suite using measured file weights and include its measured
  setup in the projection. Compare each candidate allocation with today's
  slower finish: `Δwc ≈ max(slowest_A, slowest_B) − balanced`. Keep the total
  shard count fixed, keep a shard for each suite, and check the required gate's
  result and runtime. Fewer idle slots can lower merge wait without adding
  machines. Check actual runner-minutes before claiming a saving, since setup,
  packing inefficiency and job billing can change. Leave the projection unsized
  when these suites lack comparable timings or different runner classes make
  the fixed-pool comparison invalid.
- [How we made our CI 3x faster](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster)
  reports a roughly 35-second per-file budget, with 20 seconds in its agent
  prompt, a 44-second backend test job median and a 42-second frontend median
  on four machines, down from about 1:50 on nine. These are the source's
  measurements and do not set a budget or forecast for another suite.
- Sizing: the slow shard can drop toward the mean leg duration → `Δwc ≈ slow − mean(legs)`.
- For a hand-written positional splitter, place every unlisted test by a stable hash of its test name. Keep a checked-in list of measured slow tests and pack those heaviest first onto the currently lightest shard. Take weights from the per-test timings printed by CI shards, not local runs, and exclude per-shard constants such as a one-time build paid by the first caller. Every test must land on exactly one shard: listed tests only through the packing, unlisted tests only through the hash, and a listed name that no longer exists is dropped; add a check that the union of all shards equals the full test listing with no duplicates. The same existing jobs still execute the same tests, so the runner-minute effect is roughly neutral for passing runs; any saving from fewer shard timeouts and reruns is unsized, and the wall-clock saving remains unsized until CI timings measure the imbalance. Public examples show that a net +2 tests moved 1,949 existing assignments under the stride rule and zero under the hash rule in [openclaw/crabbox#2826](https://github.com/openclaw/crabbox/pull/2826), with weights then taken from CI timings in [openclaw/crabbox#2832](https://github.com/openclaw/crabbox/pull/2832).

**Fix — case 2 (heterogeneous legs), NOT rebalanceable**:

- **Split the slowest leg itself** — sub-shard that package's own test suite (add a `shard` axis *within* the slow package), or split its work into parallel jobs (e.g. run a multi-backend leg's Postgres and MySQL as separate matrix entries).
- Do **NOT** describe this as "rebalance shard distribution" — the legs are not fungible; that advice is inapplicable and misleading.
- Sizing is bounded by the **next-slowest leg**, which becomes the new long pole: splitting the slow leg in two gives `Δwc ≈ slow − max(slow/2, second_slowest)`, not `slow − mean`. To go lower, split the next leg too (stack across the cluster).
- **Required-checks caveat**: splitting a required leg into new matrix entries / parallel jobs adds new check names. If the original leg was a required status check, add the new jobs to branch protection as required checks (or the ruleset equivalent) — otherwise the split-out work silently stops gating merges (everything stays green) until that admin-only gating step is done. If the split routes the old check's work behind a `needs:` edge and an aggregator, see OPT75's [dependency-failure skip caveat](#opt75--long-pole-optimize-or-relocate-the-dominant-step) — a dependent skipped by a failed dependency reports skipped, not failed, so the aggregator must run with `always()` (not `!cancelled()`, which a cancelled run skips) and propagate every `needs.<job>.result`, and keeping the required check name on that aggregator re-gates the merge without an admin.

This applies to any framework with sharding (pytest `--shard`, cargo-nextest `--partition`, Jest/Playwright/Bun `--shard`) for case 1, and to any package/backend matrix for case 2.

---

### OPT88 — Test Concurrency Is a Guess, Not a Measurement

<!-- METADATA
pattern: OPT88
impact: MEDIUM
class: static
detector: bespoke
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,**/*_test.go,pyproject.toml,pytest.ini,setup.cfg,.bazelrc,.config/nextest.toml,jest.config.*,vitest.config.*,package.json"
fix_strategy: measure-test-concurrency
title_template: "Test concurrency is set by guess, not measurement"
-->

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

---

### OPT115 — One Test File Sets a Parallel Test Step's Wall Time

<!-- METADATA
pattern: OPT115
impact: MEDIUM
class: data-driven
detector: parallel-test-file-dominance
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,**/*.test.*,**/*.spec.*"
fix_strategy: split-dominant-test-file
title_template: "One Test File Sets a Parallel Test Step's Wall Time"
-->

A worker takes one test file at a time. If one file finishes long after the
others, the step makes the other workers wait even though the runner is still
allocated.

**Detection**: Read Vitest or Jest file timings from the same captured step as
a literal multi-worker invocation, including one continued over several script
lines. The step's timing comes from the timeline entry named by the workflow
step's `name:`, or `Run <command>` when it has none. The longest file must
account for at least 70% of the measured step wall and take at least twice the
next timed file's time. Jest leaves files under its slow-test threshold
untimed; those count as shorter than every timed file. Withhold for unknown
worker counts, a file row that cannot be read, duplicate rows, and a step that
cannot be matched to one timeline entry.

**Bun 1.4.5.** The [Bun test docs](https://bun.com/docs/test/parallel)
describe whole-file wall durations in the JSON that
`--update-timings` writes to `--timings=<path>`. OPT115 can
read that JSON when the same parallel test step prints it after
updating it. It checks Bun's parallel banner and completed file list,
and ignores older rows for files absent from the current run. The
timing suffixes on individual test-result lines measure cases and are
insufficient to size whole files. Review the [parallel-test safety
checklist](https://github.com/starslingdev/skills/issues/602) before splitting a file or changing isolation.

**Modeled sizing**: Keep time outside the longest file's active window in the
estimate. Redistributed tests take at least the larger of total file time
divided by workers and the longest single case. File-only logs cannot size
the case floor, so the resulting per-run runner-second saving is a ceiling.
No extra workers or runners are added. Rebench before claiming a measured
saving or projecting it across the month.

**Review options**: Split the slow file and move common case bodies into a
helper, or distribute generated cases into more files than workers. Keep the
worker count unchanged. Verify each case owns its schema, key prefix, or
temporary directory. If moving cases out of one file changes module sharing,
enable per-file isolation and compare timing and results.

```json report-defaults-contract
{
  "parallel-file-dominance": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt115_dominant_test_file.py:MIN_STEP_SHARE": 0.7,
      "detectors/opt115_dominant_test_file.py:MIN_NEXT_FILE_RATIO": 2,
      "detectors/opt115_dominant_test_file.py:MIN_PARALLEL_WORKERS": 2,
      "detectors/opt115_dominant_test_file.py:MIN_TIMED_FILES": 2
    }
  }
}
```

---

### OPT89 — The Slowest Platform Compiles Its Own Tests

<!-- METADATA
pattern: OPT89
impact: HIGH
class: static
detector: bespoke
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,.bazelrc,Cargo.toml,.cargo/config.toml,.config/nextest.toml"
fix_strategy: build-once-test-natively
title_template: "The slowest platform compiles its own tests"
-->

**Auto-detected for emulated container compilation.** The static pass reports compile commands inside `uraimo/run-on-arch-action`, a foreign-platform `docker run` after QEMU setup, or a foreign-architecture job container on a hosted x64 runner. Native ARM runners and emulated test-only steps stay quiet. Other slow-platform build shapes still require the measured review below.

**TL;DR**: A multi-platform test matrix makes every platform build its own test binaries, so the slowest or scarcest runner (Windows, an ARM machine, an emulated architecture) spends most of its time compiling instead of testing. Build the test binaries once on a fast runner (cross-compiling for the target), hand them over as an artifact, and run them natively on each platform.

**Anti-pattern**: The platform legs of a matrix each run the full build-and-test, and one leg is the long pole because its runner is slow at compiling, or because the architecture is emulated (for example an ARM build under QEMU on an x86 runner). The compile is the same work on every leg; only running the tests needs the target platform.

**Relation to other patterns**: [OPT81](#opt81--the-same-job-is-measurably-faster-on-another-runner) moves a whole job to a faster runner class. OPT89 moves only the build, and keeps the tests on the platform they must run on. [OPT14](#opt14--repeated-checkoutsetup-without-artifact-handoff) is the same artifact-handoff idea for setup work inside one platform.

**Detection heuristic**:

1. The static detector requires a compile command in a known emulated-container surface on a hosted x64 runner. A job already running natively on ARM is excluded.
2. Size the opportunity from that compile step's own measured time. If the step also runs tests, or a later emulated test suite remains, that test time is the floor and is never credited to this finding.
3. For other platform legs, confirm that one leg is the slow outlier and split compile from test time using step timings, a build profile, or a test-only comparison.
4. Confirm the toolchain can build for the target elsewhere: use a target toolchain or a test archive that can be replayed on the native platform.

**Fix recipe**:

1. Build the test binaries for the slow target on a fast runner, cross-compiling, and upload them as an artifact (a test archive where the runner supports one).
2. Download and run them on one native runner of the target platform. A `--bmf` report may offer sharding the remaining test phase across native runners when it is still the measured bottleneck; that optional route repeats checkout and setup on every shard, so treat it as added runner-minute cost, never as a bill saving.
3. Where a native runner exists, prefer it to emulation: an emulated architecture is slower at both building and testing.
4. Keep a fully native build-and-test of that platform somewhere, after merge or on a schedule, for anything the cross-built binary cannot cover.

**Guardrail**: a cross-compiled binary is not always the binary a native build produces (different linker, toolchain or bundled native libraries). List what the cross-built tests do not exercise, keep a native run that covers it, and do not drop a test from the native platform because it does not build cross.

**Sizing: measure the compile step.** The ceiling is the compile step's own measured time. An emulated test suite is the unchanged floor, and the saving is what the next sampled runs show after moving only the build.

**Real-world example (OpenAI)**, their numbers, not a forecast for your repo:

- openai/codex [#20585](https://github.com/openai/codex/pull/20585) (2026-05-01): Windows test builds moved to remote Linux build execution, and the change "keeps `TestRunner` actions local on the Windows runner". The PR reports a "Baseline native Windows Bazel test on `main`: success in about 28m12s" (the linked job is named "Local Bazel build on windows-latest for x86_64-pc-windows-gnullvm", so build and test ran in it together) against a cross-compiled run's "Windows test 9m16s", both linked CI runs. The two are not like for like: the baseline was a push to `main`, and the cross-compiled PR leg leaves out the V8 and code-mode unit tests, so part of the gap is fewer tests. The fully native Windows job stayed, on pushes to `main`, to keep the coverage the cross build lacked.
- openai/codex [#23358](https://github.com/openai/codex/pull/23358) (2026-05-20): the Windows ARM64 test archive is "cross-compiled on Windows x64 and replayed on native Windows ARM64 shards so the slow ARM64 machine is used for execution rather than compilation". Completed runs took "`34m30s`" and "`30m36s`" end to end, where "comparable pre-cross-compile sharded Windows ARM64 runs were `55m01s`, `50m21s`, and `46m42s`".
- openai/tiktoken builds its ARM64 wheels on native `ubuntu-24.04-arm` runners instead of under QEMU emulation (commit 853da97, "Improve aarch64 and mac builds (#380)"; no timing published).

**Risk**: **MEDIUM**. Reversible, but a cross-built binary can hide a platform-specific build or link problem; the native run in step 4 is what catches it.

---

### OPT132 — Workspace packages publish one at a time before CI tests

<!-- METADATA
pattern: OPT132
impact: MEDIUM
class: data-driven
detector: sequential-workspace-publishes
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,**/package.json,pnpm-workspace.yaml"
fix_strategy: batch-temporary-workspace-publishes
title_template: "Workspace packages publish one at a time before CI tests"
-->

**Anti-pattern:** A PR test job waits while its prerequisite publishes each
workspace package to the test registry in turn. Short individual publishes
can add up when every test job waits for the same batch.

**Detection:** Follow the required job's dependency chain to an explicit test
command, and inspect the jobs those tests wait for. A prerequisite must use
a recursive pnpm publish or a simple foreground loop around npm publish with
an explicit registry. Match against the workflow version used by the observed
successful run and confirm the required job started after the publisher
finished. Require at least two distinct publications in ordered,
non-overlapping npm CLI timestamp pairs. The same registry must be scoped to
the job, such as loopback on a positively identified GitHub-hosted runner or
an explicitly declared Verdaccio service in the job container. Withhold for
public registries, release jobs, dry runs, configured batch publishing,
overlapping output and missing or unpaired timestamps. Read at most four new
predecessor logs in one audit; reuse logs already captured for the report.

```json report-defaults-contract
{
  "opt132-predecessor-logs": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt132_workspace_publish.py:MAX_LOG_READS": 4
    }
  }
}
```

**Sizing:** Report the published package count and the observed publish-step
duration in that run. The duration includes packing and lifecycle scripts.
Batching remains uncredited until measured: concurrent work can contend for
CPU, registry writes, or shared files, and a different dependency can set
the merge wait.

**Fix recipe (safest first):**

1. Keep release workflows out of the change. Check whether package dependency
   order matters for the temporary registry and keep that ordering where needed.
2. Publish independent packages with bounded concurrency on the same runner.
   Prefer the pinned tool's supported batch option if it has one. Measure CPU
   saturation and registry limits before changing concurrency.
3. Collect every package failure and fail the job if any publish failed. Check
   whether prepack or other lifecycle scripts rebuild shared files and, if safe,
   move that work to one build before publishing.
4. Compare the published names and versions before and after. Run the same tests
   against the resulting registry contents before crediting any improvement.

**Evidence:** [pnpm 10's publish reference](https://pnpm.io/10.x/cli/publish)
documents recursive workspace publishing, and [npm 11's publish reference](https://docs.npmjs.com/cli/v11/commands/npm-publish)
documents the registry option and publish lifecycle. The detector uses npm CLI's
timestamped publish notices and successful package confirmations from the observed
run. This also covers pnpm versions such as pnpm 10 that delegate publishing to
npm. A native pnpm 11 completion log alone does not prove the registry or the
absence of concurrent publishes, so it stays unclassified. The detector takes
neither a concurrency limit nor an expected saving from these docs.

**Risk:** MEDIUM. Concurrent publishes can change package visibility or interfere
with lifecycle scripts, and a background command's failure is easy to miss.

---

## Category 5: Actions and Checkout

---

### OPT26 — Outdated Action Major Versions

<!-- METADATA
pattern: OPT26
impact: LOW
class: static
detector: regex
match: "uses:\s*actions/(checkout|setup-node|setup-python|cache|upload-artifact|download-artifact)@v[123]\b"
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: outdated-action-major-versions
title_template: "Outdated Action Major Versions"
-->

**Anti-pattern**: Using old major versions of actions (e.g., `actions/checkout@v3` when `v4` is available).

**Detection heuristic**:

```bash
# Extract all action references and compare to latest versions
grep -rn 'uses:' .github/workflows/ | grep -oP 'uses: \K[^@]+@[^ ]+'
```

**Fix**: Update to the latest major version. Check changelogs for breaking changes — the `upload-artifact`/`download-artifact` v3→v4 bump in particular is NOT drop-in: v4 artifacts are immutable and name-unique (a matrix where every leg uploads to the same artifact name fails on v4 — give each leg a unique name and merge on download), and `download-artifact@v3` cannot read v4 uploads, so bump both sides together.

---

---

### OPT27 — Duplicate `setup-node` Calls in Same Job

<!-- METADATA
pattern: OPT27
impact: LOW
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: duplicate-setup-node-calls-in-same-job
title_template: "Duplicate `setup-node` Calls in Same Job"
-->

**Anti-pattern**: Calling `actions/setup-node` more than once in the same job.

**Detection heuristic**:

```bash
# Count setup-node occurrences per job
# Parse YAML and count within each job's steps
```

**Fix**: Remove duplicate calls. If different Node versions are needed, use a matrix instead.

**Real-world example (better-auth)**: release.yml calls `setup-node` twice in the same job.

---

---

### OPT28 — Full Git History Checkout

<!-- METADATA
pattern: OPT28
impact: MEDIUM
class: static
detector: yaml-path
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: full-git-history-checkout
title_template: "Full Git History Checkout"
-->

**TL;DR**: The checkout downloads the project's entire git history when the job only needs the current code — wasted download time on every run.

**Anti-pattern**: Using `fetch-depth: 0` (full history) when only the latest commit is needed. Wastes time downloading the full git history.

**Detection heuristic**:

```bash
# Check for fetch-depth: 0 or missing fetch-depth (default is 1, which is fine)
grep -rn 'fetch-depth' .github/workflows/
```

**Fix**:

- **Delete the checkout step outright** if no step in the job reads a file from the checkout (a job that only calls an API, downloads an artifact, or runs a container image). The cheapest checkout is none. Check first that nothing needs the repo indirectly: a local action (`uses: ./...`) or reusable-workflow path (a self-repository `uses: $/...` action's definition loads without the checkout, but its steps may still read repo files, so open it before deleting), `hashFiles()` in a cache key, a `run:` that calls `git` or a repo script, or a `gh` command relying on the current repo (it then needs `--repo` or `GH_REPO`). A missing file fails the job, so delete only when every step is accounted for.
- Use `fetch-depth: 1` (default) for jobs that only need the current code.
- **First option when only listing changed files: two commits.** Use `fetch-depth: 2` and `git diff --no-renames --name-only HEAD^1 HEAD` only on a `pull_request` event that tests the default merge commit (no explicit `head.sha` checkout). Verify `git rev-list --parents -n 1 HEAD` lists exactly two parents. Keep both paths of a rename by treating it as a deletion and an addition. The selector must accept an explicit pair of commits, and the PR must target the branch the selector is meant to compare against. A stacked PR that needs comparison against the default branch still needs the merge base. Check that no later step reads older history, such as blame, tags, or a changelog. Before switching, compare the changed-file lists from both methods on several recent PRs, including a rename, a lockfile change, and a PR whose base branch has moved. If a condition fails or the lists disagree, use the merge-base path.
- **Merge base: blobless history.** Keep the existing checkout for tests. Never switch the tested ref to find comparison history. Fetch the PR head and target branch into comparison refs with `git fetch --filter=blob:none`, then run `git merge-base`. Unshallow both comparison refs with the same filter or use staged `git fetch --deepen=<n>` on both. Use unfiltered `fetch-depth: 0` only as the full-history fallback. If that fails, fail the job or run the full suite. Treating a failed comparison as an empty change set can drop tests, so never select nothing on error. See OPT70 for the selector and rollout guardrails.
- **Sparse / blobless checkout** is the option between a full clone and depth 1 for diff-based gates that need history but not every file: `filter: blob:none` (file contents fetched on demand) or `sparse-checkout:` (newline-separated patterns; only those paths materialized) on `actions/checkout`. Both are real inputs; the action's own docs say `filter` "overrides sparse-checkout if set", so verify a combination on the job rather than assume it. Confirm the job's steps only touch the sparse paths, or a missing file fails the job.

---

---

### OPT76 — Submodule / Git LFS Checkout Payload

<!-- METADATA
pattern: OPT76
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: submodule-lfs-checkout-payload
title_template: "Submodule / Git LFS Checkout Payload"
-->

**TL;DR**: The checkout clones every submodule, or downloads every Git LFS
object, for a job whose steps never read them — a fixed download paid on every
single run.

**Anti-pattern**: `actions/checkout` with `submodules: true` / `submodules:
recursive`, or `lfs: true` (equivalently a `git lfs pull` / `git lfs fetch` step
in a run block), in a job that never touches the submodule paths declared in
`.gitmodules` or the paths `.gitattributes` marks `filter=lfs`. The payload is
usually copied wholesale from one job that genuinely needs it (a release build,
a docs render) into every job in the workflow, so the lint job clones the vendor
tree and the unit-test job downloads the design assets. This is the sibling of
OPT28 (`fetch-depth: 0`): the same checkout step, a different payload — and it
is ranked and fixed separately because removing `fetch-depth: 0` does
nothing about a submodule or LFS clone, and vice versa.

**Detection heuristic**:

```bash
# 1. What payload does the repo actually declare?
cat .gitmodules                       # submodule paths
grep -n 'filter=lfs' .gitattributes   # LFS-tracked path patterns

# 2. Which jobs pull it?
grep -rn -e 'submodules:' -e 'lfs:' -e 'git lfs \(pull\|fetch\)' .github/workflows/

# 3. Which of those jobs never reference a declared path (the finding)?
```

A finding requires all three: a declared payload (step 1), a job that pulls it
(step 2), and **no** reference to any declared path anywhere in that job — its
`run` blocks, step and job-level `working-directory`, `strategy.matrix` values,
step `if:` and `name:`, job- and step-level `env:`, `with:` values, `uses:` refs,
and the body of every local composite action the job invokes, followed
transitively into the local actions those invoke (step 3). With no `.gitmodules` (or no
`filter=lfs` line), there is no declared path to prove unread, so nothing is
flagged. When a local composite action the job invokes cannot be read — at any depth in
that chain — the pattern fails **closed** and stays silent, the same conservative
stance OPT28 takes: the cost of a miss is a lost finding, never a fix that breaks
a job. A checkout that names a `repository:` other than this one is skipped
outright: it pulls that repo's submodules and LFS objects, about which this
repo's `.gitmodules` and `.gitattributes` say nothing.

Scoped, like OPT28, to workflows that run on `pull_request` / `push` /
`workflow_call`. A `workflow_dispatch`- or `schedule`-only helper runs ~0×/mo,
so its checkout payload is noise rather than a ranked optimization.

**Fix**: Pull the payload only in the jobs that read it. Drop `submodules:` /
`lfs:` from the other jobs' checkout, or scope the payload down where part of it
is genuinely needed — `submodules: false` plus a targeted `git submodule update
--init --depth 1 <path>` for the one submodule that is read, or `lfs: false`
plus `git lfs pull --include='<path>'` for the assets that are read. Where every
job in a cluster needs the same payload, the lever is OPT73 (a shared sub-step
across the critical-path cluster), not this pattern.

**Core evidence, and its honest limit**: the recipe rests on "this job does not
reference anything under the submodule / does not read the LFS-tracked paths."
The workflow YAML **cannot settle that on its own.** The detector proves only
that no path declared in `.gitmodules` / `.gitattributes` appears in the job's
own YAML or in the local composite actions it invokes. A build script, a
Makefile target, a test fixture, or a config file the job invokes can read the
payload without ever naming the path in CI config — and a `git submodule` /
`git lfs` consumer inside a container image is invisible here too. So the
finding is a **candidate, not a verdict**: before removing the payload, grep the
scripts the job actually runs for the declared paths, and confirm on one run
(the fix is trivially revertible — restore the `with:` key). If the submodule
carries build inputs resolved by path at build time, treat the payload as
load-bearing and skip the finding.

**Sizing**: no static default seconds. The cost is the repo's own payload — the
submodule tree's size and the LFS objects' bytes — which the workflow YAML never
reveals, so the catalog gives this pattern no `_SIZING` model and no modeled
saving; it renders **qualitatively** rather than carrying an invented number
(the same honest path any un-modeled pattern takes — the `_SIZING`
preamble in `collect_runs.py` states the rule: a pattern that isn't in the table
is sized as `None`/`None` and rendered qualitatively, because the scanner never
invents a number). Both axes therefore render empty. Where a reader wants the
number, the measurement is the job's own checkout step duration before and after
the change, per the rollout below — this pattern does not estimate it for them.

**Risk**: **MEDIUM**. For a submodule, removing a payload the job depends on
fails it loudly — a missing path, a missing file — which is why the rollout below
is cheap. LFS is the dangerous variant, and it fails **quietly**: with `lfs:`
dropped, a tracked file is still present as its ~130-byte pointer text, so a tool
reads the pointer and produces a wrong output instead of an error. Only drop
`lfs:` for jobs that read no tracked path at all, and check the job's output, not
just its exit code.

**Guardrail**: Never recommend dropping the payload for a job whose steps, or
whose invoked local actions, reference a declared path. Never recommend it at all
when the declared payload can't be read (no `.gitmodules` / `.gitattributes`) —
absence of a declaration is not evidence of unread payload.

**Rollout**: Change one job, re-run the workflow once, and compare that job's
checkout step duration before and after. Revert by restoring the single `with:`
key.

---

### OPT80 — Checkout Stalls on the Tail

<!-- METADATA
pattern: OPT80
impact: MEDIUM
class: data-driven
detector: actions-checkout-tail-stall
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: checkout-stalls-on-the-tail
title_template: "Checkout Stalls on the Tail"
-->

**TL;DR**: The checkout step is a few seconds on a typical run and minutes on a
handful, and the slow runs' own logs show the git fetch standing still. That is
a stalled transfer, not a large one — and a low-speed abort plus a retry caps it.

**Anti-pattern**: A job's `actions/checkout` has a heavy right tail. Most runs
fetch in seconds; every so often one sits at the same `Receiving objects: N%`
for a minute or more and then completes. Nothing in the repository changed
between those runs — the transfer stalled, and `git` has no timeout configured,
so it waits. The cost is paid by whoever happens to catch it, and it is
invisible in a p50: the median run looks fine, and only the average moves.

```
before:  git fetch  ->  [stall, no timeout]  ->  ...  ->  done   (120s)
after:   git fetch  ->  [stall]  -> abort at 30s -> retry -> done ( ~40s)
```

**Why this is not OPT49 revived**: [OPT49](#opt49--slow-setup-step) was cut for
reading a cause out of a duration — "checkout took 61s, therefore the
dependencies are uncached". OPT80 never infers. It proves the stall from the
tail runs' own logs, and the proof is narrow: the percentage transferred must be
the SAME on both sides of the pause. A heavy tail whose logs show a smooth fetch
is **withheld** — and so is one whose fetch was merely slow, or that paused
before any byte moved — because a long fetch with no stop in it is a large
repository (that is [OPT28](#opt28--full-git-history-checkout)'s lever and
[OPT76](#opt76--submodule--git-lfs-checkout-payload)'s), not a stalled one.

**Detection heuristic** (every gate required; all fail closed):

1. The step is `uses: actions/checkout@*`, or a **local composite action** whose
   body checks out (this mirrors OPT76's transitive local-action indexing — it is
   re-implemented against the workflow-YAML vintage the tail was measured on, not
   imported. A local action that is unreadable, or that transitively invokes
   itself, fails closed and the job is skipped). A hand-rolled
   `git clone` in a `run:` block is **not** matched — its fix is flags on the
   user's own command. A job declaring more than one checkout step is skipped:
   which one the timing belongs to is ambiguous.
   The step is located in the **YAML**, never by its timing. GitHub stamps step
   timestamps at one-second granularity, so a warm checkout measures 0s; a
   timing-based search would drop that run from the sample and inflate the p50.
   A step `name:` carrying a `${{ }}` expression is rendered before the jobs API
   reports it, so for those the step is matched on its `uses:` identity instead —
   otherwise a repo that templates its step names is silently unreachable. When
   the identity still matches no observed step, that is counted as
   `checkout_step_identity_never_matched_in_steps` /
   `checkout_step_measured_on_no_sampled_run`, never as "the job ran too rarely".
   A checkout that was skipped, or whose start is a placeholder (1970 or
   earlier) or falls outside its job, did not run in that occurrence and is
   counted as `checkout_step_skipped_or_out_of_window`; one whose timestamps do
   not parse or run backwards (end before start) is counted as
   `checkout_step_duration_unparseable`.
2. At least **6** sampled occurrences of the job, all on **one** known
   per-minute-billed runner label. A "tail" that is really some runs on a
   different runner class is a runner comparison, not a stall.
3. The checkout step's duration has a real tail:
   `p95 ≥ max(3 × p50, p50 + 30s)`, with at least **2** runs at or above that
   threshold. Both parts of the bound are named constants: the multiple keeps a
   uniformly slow checkout out, the absolute floor keeps sub-minute jitter out.
4. No retry or abort is configured already. Four doors, read with two different
   scopes:

   - **anywhere in the job** (the checkout inherits these wherever they are set):
     `GIT_HTTP_LOW_SPEED_LIMIT` / `GIT_HTTP_LOW_SPEED_TIME` in the workflow-,
     job- or step-level `env:` or in a local composite's body; and
     **`git config http.lowSpeedLimit` / `http.lowSpeedTime`** — git's own
     documented equivalent — in a `run:` step or a composite's body. Step order
     is deliberately not checked: the setting is usually made in a setup step.
   - **on the checkout step only**: a retry-wrapper action used *as* the checkout
     step, or the body of the local composite that *is* the checkout step. A
     retry wrapping `npm test` three steps below a bare `actions/checkout@v4`
     retries the tests, not the fetch, and must not read as the fix.

   A `git config` that `--unset`s, `--get`s or `--list`s the setting, and a
   mention inside an `echo`, a `grep` or a `#` comment, never read as applied —
   a repo that just removed the abort is the repo this pattern exists for. If a
   door is open the fix is already applied and the finding is **withheld**. A
   retry configuration that cannot be read is withheld too.
5. For at least **2** of the tail runs, the captured checkout log shows the
   transfer **standing still**: a gap of **≥ 20s** between two consecutive
   `Receiving objects: N%` lines reporting the **same N**. A stall is progress
   that STOPPED, not progress that had not started, so none of these qualifies:

   - the quiet between `Fetching the repository` and the first `remote:` line
     (DNS, auth, negotiation);
   - the quiet across `remote: Enumerating / Counting / Compressing objects`
     (the server building the pack, during which the client legitimately
     receives nothing);
   - two `Receiving objects` lines whose percentage **advanced** (a transfer
     that is slow, not one that stopped);
   - a pair at **100%** (`tail_pause_was_after_the_transfer_completed`) — the
     transfer is already over, and the gap is the runner writing the pack to
     disk. A low-speed network timeout cannot act on it, and the evidence would
     have said the fetch was "stuck at 100%".

   The first three are a large repository — OPT28's lever, not this one — and each
   would be aborted by the low-speed timeout this pattern recommends, so
   reporting them would hand the reader a fix that reds their CI. They are
   withheld under `tail_pause_was_advancing_or_pre_transfer`, so a big-repo tail
   is visible as that rather than as "the logs showed a smooth fetch". The
   non-transfer lines stay in the vocabulary only as window anchors; they never
   bracket a proven pause.

   The two lines bracketing the longest qualifying gap are quoted **verbatim**,
   and only lines inside the checkout step's own time window are read, so a
   later `git submodule` or `git lfs` step cannot supply the proof. Logs are
   fetched for **tail runs only**, newest-first, bounded by a named probe cap
   (4) — never for the whole sample, and never at all for a job with no tail. A
   tail run whose job has no log to serve (in flight, skipped) or whose step
   window is unreadable is dropped **before** the fetch, so the bounded budget is
   never spent on a run the result would be refused for.

   The log is split on newlines only; within one record git's progress animation
   is separated by **carriage returns**, and every fragment is read with the
   record's timestamp. Reading only the first fragment threw the intermediate
   percentages away, which is how a transfer that kept moving could look as
   though it stood still. A log where more than a small named share of records
   carry no parseable timestamp is refused (`log_lines_without_timestamps`)
   rather than proved from what survived.

   Every way a probe can fail to prove a stall is counted **separately**, and
   every distinct reason across the probed runs is counted — not just the most
   common one — because only some of them are evidence about the repository:

   | gate | what it means |
   |---|---|
   | `tail_without_log_gap` | we looked, and the fetch was smooth. The only one that is evidence about the repo |
   | `tail_pause_was_advancing_or_pre_transfer` | a big-repo pause: advancing, or before any byte moved |
   | `tail_pause_was_after_the_transfer_completed` | a pause at 100% — local pack writing, not the network |
   | `log_carries_no_progress_vocabulary` | `show-progress: false`; the checkout printed nothing |
   | `progress_lines_all_outside_step_window` | the log has progress, none of it inside the step's own window (a clock/attempt mismatch) |
   | `log_carries_no_parseable_timestamps` / `log_lines_without_timestamps` | the capture's gaps are not derivable |
   | `tail_run_log_unavailable` | the log was fetched and was not there |
   | `tail_run_has_no_log_to_fetch` | the run is in flight or skipped; no fetch was attempted |
   | `tail_run_step_window_unreadable` | the step timestamps do not parse, so no log could be clamped |
   | `quoted_progress_line_is_credential_shaped` | a stall was found and its proof dropped unquoted |
   | `no_tail_run_log_was_probed` | the fallback when no run was reached at all |

   A count in `opt80_withheld_by_gate` means one thing only: **a finding was
   suppressed**. A poisoned line dropped from a finding that still fired is
   recorded in a separate `opt80_notes` tally instead.

Every one of those exits increments a stamped per-gate counter
(`opt80_withheld_by_gate` on the findings document) and logs at DEBUG, so a
detector that has quietly stopped firing is distinguishable from a repository
with nothing to report.

**Checkouts it could not decide are named in the report.** A job whose checkout
measured a tail is a candidate. Its exit is a *verdict* when the tail runs' logs
were read and show a smooth fetch, a pause that was advancing or came before the
transfer, or one after the transfer completed; when the retry or abort is
already configured; or when the measured excess or credited minutes are nothing.
It is a *could not tell* when there were too few tail runs, the retry
configuration could not be read, or the tail runs whose logs were unavailable,
silent, undecidable or never fetched (only the newest four are) could still have
supplied the missing proof. Each could-not-tell
checkout is listed on the findings document (`opt80_withheld_candidates`, named
by its commonest such reason), and the report's Data sources table carries a
`checkout stall: held back` row — "N candidate checkout(s) held back (build):
too few slow checkouts in the sampled runs to tell a stall from a one-off." The
jobs are named (workflow-qualified when two workflows share a name, at most five,
then "and K more"), the reason is a plain-English phrase for the commonest gate,
and `verify_report.py` re-derives the whole line, so an undecided tail never
reads as "measured, nothing found".

**Log text is untrusted third-party data.** Only lines from the closed progress
vocabulary above are ever read, the two quoted lines are quoted and never acted
on, and a quoted line carrying a credential shape drops that run's proof rather
than being masked — a masked git progress line is no longer evidence of
anything. If that leaves fewer than two clean proofs the finding is withheld
outright. Either way the poisoned line is never quoted.

**Sizing (measured — the tail-excess model)**:

```
tail_excess_s = mean(checkout_s) - p50(checkout_s)        over the sample
runner_min    = tail_excess_s x effective_monthly_volume / 60
wall_clock_p50_s = 0
```

Never the full p95, never the whole step. `effective_monthly_volume` is the
workflow's monthly volume scaled by how often *this job* actually ran in the
sample, so a job behind an `if:` gate is not credited at the workflow's
frequency. The evidence renders p50 / p95 / max so the reader sees the spread.

`wall_clock_p50_s` is **0 by construction**, and this is deliberate: the median
run has no stall, so capping the tail cannot move the p50 merge gate. What does
improve is the tail runs' own wall-clock, bounded above by the longest observed
pause — stamped as `tail_run_longest_pause_s` and named in the rendered evidence,
along with whether the job sits on the critical path — but **not credited**,
because a mean-minus-median quantity is not a p50 saving and must not be rendered
as one. It is an upper bound, not a forecast: the recommended abort fires at 30
seconds and the retry re-fetches, so the realised gain on a stalled run is
smaller than the pause it replaces.

**The tail line (slowest job of a pull-request workflow only).** When the
stalling job is its workflow's slowest job and the workflow runs on pull
requests (and was timed on sampled pull-request runs, not on push runs standing
in for them), and the job is one the merge actually waits on (a required check,
or a job a required job `needs:`; with no readable required-check set the
merge wait is not claimed), a stalled run's checkout sits on that run's merge wait. The report
then states the tail on its own line, next to that job's merge-wait figure in
its long-pole section (or in a short block of its own when the job is not one
of the drilled poles):

```
one run in N spends about X s longer on checkout, and that run's log shows the fetch stalling
N = round(sampled runs / counted slow runs)
counted slow runs = slow runs - logs read and shown clean
X = median checkout of the log-proven tail runs - p50 checkout of the sample
```

A slow run is one at or above the tail threshold. Logs are read for at most
four of them (a cost bound). A slow run whose log was read and shows a clean
fetch is left out of N; a slow run whose log was never read, or could not be
read (gone, unparseable, or its stall dropped as credential-shaped), is not
evidence of a smooth fetch and stays in. The report says how many runs were
slow, how many of their logs were read, and how many of those prove the stall,
were unreadable and were clean.
X uses only the proven runs. X is the median proven run's loss, not an upper
bound (a proven run can lose more), so it reads "about" and applies to roughly
one run in N: it is
not a typical-run number, so it is never added to the headline, a pole's
wall-clock figure, any total or the runner-minute section, and
`wall_clock_p50_s` stays 0. A slowest job with no tail line says why, and
claims no merge wait: the workflow is not shown to run on pull requests
(push-only or unknown trigger), it was timed on all events with no pull-request
sample, branch protection could not be read, or the merge does not wait on that
job. A job that is not the slowest carries no merge-wait sentence at all. The report's self-check
re-derives N and X from the stamped per-run checkout durations and the quoted
progress lines, and no longer wrongly fails a slowest job whose check is named
`<workflow> / <job>`.

**Fix recipe**, in this order, with the caveat that **retry and abort cap the
damage; they do not fix the network**:

1. Set `GIT_HTTP_LOW_SPEED_LIMIT: 1000` and `GIT_HTTP_LOW_SPEED_TIME: 30` in the
   checkout step's `env:` **and** wrap the checkout in a retry (step 2) in the
   same change. Git then aborts a transfer that stays under 1 KB/s for 30
   seconds instead of waiting indefinitely. The abort on its own is not a
   half-measure but a regression: the runs this pattern measured stalled and
   then *succeeded*, and aborting without a retry turns them into failures.
2. Wrap the checkout in a retry with backoff (a retry action, or a local
   composite). The abort from (1) is what makes the retry fast — **never add a
   retry without it**, or the retry inherits the same hang and doubles the worst
   case.
3. Where the job allows it, a shallow / blobless / sparse checkout shrinks what
   can stall at all. This pairs with [OPT28](#opt28--full-git-history-checkout),
   which already knows which jobs read history — check it before narrowing the
   checkout, because a job that needs history fails only later, inside the step
   that reads it.
4. A persistent git mirror on the runner removes the fetch entirely. That is a
   **runner-side capability your runner provider may or may not offer** — it is
   not something this change installs, and this skill does not recommend a
   vendor for it.

Expect the tail to shorten, not to disappear, and re-measure the same step after
the change.

**Risk**: **MEDIUM**. No check is renamed, so branch protection is untouched.
But the abort in step 1 does change how a *succeeding* transfer is handled: the
runs this pattern measures stalled and then completed, so an abort shipped
without the retry converts them into red runs. Shipped together, steps 1 and 2
turn a long stall into a short retry; shipped apart, step 1 alone is a
regression. Step 3 is the one that can break a job outright (a narrowed checkout
the job silently depended on), which is why it is third and gated on OPT28.

**Guardrail**: never present this as a fix for a checkout that is merely large;
never add a retry without the abort, and never add the abort without the retry;
never narrow the checkout without
confirming the job reads no history and no excluded path; never describe the
runner-side mirror as part of the change.

**Published example**: Linear's CI writeup
(<https://linear.app/now/ci-bottleneck-reworked>) replaced `actions/checkout`
with a composite that retries with backoff and sets the same two low-speed
variables so a stalled fetch aborts after about 30 seconds. That is cited as a
real-world instance of the shape; it is **not** this skill's sizing, and no
number from it is ever credited to a user's repository.

**Tier-2 render note**: OPT80 can promote only with measured tail evidence and a
neutrality certificate whose `proof` token is `checkout_tail_excess` — its own
token, because the credited quantity is one step's tail excess rather than a job
duration, so neither the cluster-floor comparison nor the post-completion
argument describes it. The meaning is restated wherever it is read: the
detector, `verify_report.py`'s neutrality arm, `blocking_path.py`'s certificate
summary and this note.

The finding must stamp `wall_clock_p50_s=0`, `sizing_basis=measured`, the
tail-excess model in `measured_signal`, and a structured `checkout_stall` block
that lets `verify_report.py` re-derive the whole claim. The block must carry all
of these keys. The ones marked **re-derived** are recomputed by the neutrality
arm and fail the report when they disagree; the rest are stamped so the claim can
be audited by hand, and the arm reads its own copies of the constants rather than
the stamped ones, so a drifted constant fails the engine/verifier coupling test
instead of being silently trusted:

| key | what it carries |
|---|---|
| `kind` | **re-derived** — `opt80_checkout_tail_stall`; a block without it is not this claim |
| `job` | **re-derived** — the credited job; must equal `affected_jobs` |
| `checkout_step` / `checkout_step_identity` / `checkout_step_source` | which step was measured, and whether it is `actions/checkout` directly or a local composite that wraps one |
| `runner_label` | the one billed label every credited occurrence ran on |
| `per_run_checkout_s` | each sampled occurrence's job id, run URL and checkout seconds — the inputs p50 / p95 / mean / max are recomputed from |
| `p50_s` / `p95_s` / `mean_s` / `max_s` | **re-derived** — the distribution, recomputed from `per_run_checkout_s` |
| `tail_threshold_s` | **re-derived** — the threshold the tail test produced |
| `tail_p95_multiple` / `tail_p95_abs_s` / `min_tail_runs` / `min_gap_s` / `min_proven_tail_runs` / `min_sampled_occurrences` / `log_probe_max` | **re-derived** — the bounds the detector used. The arm re-derives on its OWN `_VR_OPT80_*` copies (a bound read out of the artifact under audit proves nothing) and then compares each stamped value to its copy, failing the claim on any disagreement; an engine/verifier coupling test pins the copies to the engine's constants |
| `tail_run_job_ids` | **re-derived** — which runs were tail runs, against the threshold, bounded by the sampled occurrences |
| `proven_tail_runs` | **re-derived** — per proven run the two quoted lines, their log timestamps and the derived gap. The gap is recomputed from the timestamps, and so is the PREDICATE: the arm re-runs its own copy of the `Receiving objects: N%` regex over both quoted lines and fails the claim unless both match, report the same N, and that N is below 100 — otherwise a stamped `5% → 60%` pair would render as proof of a stall. Both lines are re-scanned for credential shapes here too |
| `logs_fetched` | **re-derived** — against the verifier's PINNED probe cap (never the stamped `log_probe_max`, which is only compared to it), and against the number of tail runs |
| `log_probed_job_ids` | **re-derived** (tail axis) — must be distinct slow runs, as many as `logs_fetched`; every proven run must be one of them, and the slow runs outside it are the unread ones the tail axis keeps in N |
| `tail_excess_s` / `runner_min_saving` | **re-derived** — the credited quantity and the minutes it becomes |
| `tail_run_longest_pause_s` | **re-derived** — must equal the largest gap across the proven runs, because the evidence renders it as the upper bound on what capping the stall recovers |
| `on_critical_path` | **checked one way, against the report's own rendered Long-pole sections** — since this is the exact fact the pole-rule exemption below turns the blanket check off for. A `True` with no rendered pole for the job fails; a `False` on a rendered pole is accepted (the flag marks the workflow's slowest job, and a drilled pole is often another job, such as a chain pole). Three exemptions from the `True` rule: the slowest job's tail line renders in the dedicated Checkout stall tails section and `per_workflow_timing[wf].long_pole_job` names that job; the workflow records no pull-request event; or the workflow has no rendered pole header at all |
| `monthly_volume` / `sampled_successful_run_count` | bounds-checked, not re-derivable — they come from the collection, not from anything in the block. `monthly_volume` must be positive and the sampled count must be at least the occurrences |
| `effective_monthly_volume` / `occurrences` | **re-derived** — the scaling; `occurrences` can never exceed the sampled run count, and the effective volume must be the monthly volume scaled by `occurrences / sampled` |

**The slowest job is not excluded.** Every other Tier-2 proof argues its credited
work is off the merge gate by showing the job is not the long pole; the report
verifier enforces that as a blanket rule. `checkout_tail_excess` is exempt from
it, because it carries the thing that rule stands in for: the credited quantity
is `mean - p50` of one step, and a quantity defined as the distance of the mean
above the median cannot by construction move the median — which the verifier
re-derives from the stamped per-run inputs rather than infers. So a stalling
checkout on the workflow's slowest job **is** reported, and the finding says in
plain words that the effect on the merge wait is measured and not credited in
this version. The `wall_clock_p50_s == 0` check still applies to it unchanged.

It never claims a speedup on the typical run. It credits the tail excess in full,
which assumes the stall is fully capped — the residual the abort and re-fetch
leave behind is not netted out, so treat the credited minutes as the optimistic
end of the range.

**Worked shape**: a `smoke` job checks out in eight seconds on ten of twelve
sampled runs and in two minutes on the other two. Both slow runs' logs sit at
`Receiving objects: 17%` for eighty-five seconds before finishing. The credited
saving is the average's inflation — mean minus p50 — times how often the job
runs, and nothing at all is credited to the ten runs that were already fine.


#### Artifact downloads with a slow tail

A step that runs `actions/download-artifact` may also have a healthy median
and a long right tail. Use a single identifiable action step on one runner
class. Compare the median of successful transfers with the p95 of observed
attempts, including the time spent before cancellation or timeout. Require at
least six complete transfers, at least two slow attempts, and a p95 at least
three times the successful median and at least 30 seconds above it. A steadily
large upload can cost time without creating this pattern. Jobs with multiple
download steps are withheld because the durations may already include a retry.

A slow tail by itself is a timing observation. Call out a stall only when the
toolkit records a storage chunk timeout inside the download step's own log
window. Across the repository, probe at most four artifact tail logs and
fetch at most four uncached job lists for interrupted or failed runs inside the
successful sample's time window. The request estimate reserves both allowances,
using the sampled job-list page count for each additional run. Timing-only
findings can still be reported when the log allowance is exhausted. Count a
cancellation during a slow download as time observed, without claiming that
the download caused the cancellation.
The findings JSON records each timed attempt's job link when available,
elapsed seconds, conclusion, and log-check result. The report verifier
re-derives the distribution and tail totals from those attempts.

Give each attempt its own `timeout-minutes`, informed by the slowest healthy
transfer. Continue after a first failure and use that step's outcome to gate
one retry of the same transfer. If both attempts fail, the job must fail.
Allow enough job time for both attempts and the downstream tests. Keep this as
a separate tail result: sum only the observed time above the completed median
on slow attempts, including elapsed time for interrupted attempts. That is
measured time spent above baseline in this sample, not a median gain or a
credited saving. Benchmark the retry overhead and the failure rate first.


```json report-defaults-contract
{
  "artifact-download-probe-budget": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt80_artifact_download_tail.py:ARTIFACT_JOB_LIST_READ_CAP": 4,
      "detectors/opt80_artifact_download_tail.py:ARTIFACT_LOG_READ_CAP": 4,
      "verify_report.py:_VR_OPT80_ARTIFACT_LOG_READ_CAP": 4
    }
  }
}
```

---

### OPT29 — Merge Queue Skip at Step Level Only

<!-- METADATA
pattern: OPT29
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: merge-queue-skip-at-step-level-only
title_template: "Merge Queue Skip at Step Level Only"
-->

**Anti-pattern**: Using `if:` conditions on steps to skip work in merge queue runs, but the job still provisions a runner. The runner startup time (~15-30s) is wasted.

**Detection heuristic**:

```bash
# Find jobs triggered by merge_group that have step-level conditions but no job-level if:
# Parse workflow YAML for on: merge_group triggers
# Check each job for job-level if: conditions
```

**Fix**: Add a job-level `if:` condition to skip the entire job for merge_group events when appropriate.

**Sizing (runner-minutes only, physically bounded)**: The waste is confined to the ONE flagged job — never the whole workflow. The saving is `hit_rate (the merge_group-run share) × that job's MEASURED monthly billable compute` from the cost spine (`cost_basis: affected_jobs`, re-grounded by the same machinery OPT45 uses), so it can never exceed what the job burns. The credited figure is a **ceiling**: today only the runner's provisioning is wasted (the steps already skip on merge_group), so the true reclaim is smaller — disclosed as a ceiling in the size note. Pricing this off the workflow long pole × full volume (the pre-#113 model) credited the whole run's compute to a step-skip on a tiny gate job — a physically-impossible saving `check_saving_within_measured_compute` rejects.

**Real-world example (better-auth)**: The `test` job in ci.yml has no job-level `if:` for merge_group — provisions a runner that skips all steps.

**Real-world example (biomejs/biome, #113)**: the `changes` gate in benchmark.yml skips steps on merge_group but still provisions a runner. Its saving is `0.1 × 823 min/mo (the gate's measured billable) = 82.3 min/mo` — NOT `0.1 × the 941s workflow long pole × 823 runs = 1290.7 min/mo`, which exceeded the gate's entire measured compute. (The two `823`s are different units that happen to coincide: the gate is so light it bills the 1-minute minimum on each of its 823 monthly runs, so its measured billable is also ≈823 min/mo.)

---

---

### OPT30 — Matrix Jobs Without Job-Level Conditional

<!-- METADATA
pattern: OPT30
impact: MEDIUM
class: static
detector: yaml-path-absent
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: matrix-jobs-without-job-level-conditional
title_template: "Matrix Jobs Without Job-Level Conditional"
-->

**Anti-pattern**: Same as OPT29 but for matrix jobs — N runners are provisioned for nothing.

**Detection heuristic**:

- Identify matrix jobs triggered by merge_group
- Check for job-level `if:` conditions

**Fix**: Add job-level `if:` to skip the entire matrix for irrelevant triggers.

**Real-world example (better-auth)**: `adapter-integration` (6 matrix variants) provisions 6 runners in merge queue that all skip.

---

---

### OPT31 — Conditional Step With Unconditional Setup

<!-- METADATA
pattern: OPT31
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: conditional-step-with-unconditional-setup
title_template: "Conditional Step With Unconditional Setup"
-->

**Anti-pattern**: A step (typically a tool install, browser install, or large download) exists ONLY to support a downstream step that has an `if:` condition gating it. The downstream step is conditionally skipped (e.g., when a secret is missing, when a feature is disabled, on certain branches), but the upstream setup step runs unconditionally — paying the full setup cost for runs where the consumer never executes.

A second form occurs in an aggregate job: a shell-only step reads
`needs.<job>.result` values and fails when a producer was unsuccessful, but it
runs after checkout or a `setup-*` action. A failed dependency therefore pays
for setup before the result gate ends the job.

**Why this is missed by OPT1 (Unnecessary Tool Install)**: OPT1 catches the case where the tool is NEVER invoked in the job. OPT31 catches the case where the tool IS invoked, but only conditionally — and the install step is missing the same condition.

**Detection heuristic**:

1. For each job, walk steps in order. For every step that has an `if:` condition (especially conditions referencing `env.*`, `secrets.*`, branch names, or labels):
2. Look at the immediately preceding setup steps (within the same job, no `needs:` boundary). Identify the setup steps whose only consumer is this conditional step.
3. Examples of "setup-and-consumer" pairings:
   - `bunx playwright install` (setup) → `playwright test` or `e2e` (consumer)
   - `apt-get install <pkg>` → `<pkg> --version` or invocation
   - `pip install <test-only-package>` → only used in test invocation
   - `gh auth setup-git` → only used in conditional `gh` calls
4. Flag if the setup is unconditional but the consumer's `if:` would skip in some fraction of runs.
5. The savings = `setup_step_p50_seconds × P(consumer skips)`.

For the aggregate-job form, require a result step that reads only literal
`needs.*.result` values, can exit non-zero, and has no `continue-on-error`.
Every simple command in it (split on `;`, `&&`, `||` and `|`) must be a shell
control, output or test builtin, and it must use bash or sh with no
`working-directory` at step, job or workflow level. Flag only checkout or
`setup-*` actions before the first such result gate. Withhold the finding when
the gate runs a repository script or tool, uses command substitution or an
input redirect, tests a file, reads a variable that is not in step, job or
workflow `env` (an earlier step may export it), reads another GitHub context or
an unreadable expression, or when setup already has a needs-result condition.

**Fix**: Copy the `if:` condition from the consumer step onto the setup step (or wrap both in a guard step that exits early). Example:

```yaml
# Before
- name: Install Playwright Chromium
  run: cd apps/web && bunx playwright install --with-deps chromium # always runs (~16s)

- name: Web smoke e2e
  if: env.CLERK_SECRET_KEY != ''
  run: cd apps/web && bunx playwright test smoke

# After
- name: Install Playwright Chromium
  if: env.CLERK_SECRET_KEY != '' # add same condition
  run: cd apps/web && bunx playwright install --with-deps chromium

- name: Web smoke e2e
  if: env.CLERK_SECRET_KEY != ''
  run: cd apps/web && bunx playwright test smoke
```

For a needs-result gate, move that unchanged gate to the first step, before
checkout and toolchain setup. Preserve its complete success predicate and test
successful, failed, cancelled, skipped and missing dependency results.

**Sizing**: Runner-minute effect is a **saving**: the affected setup steps'
measured billed compute on runs where the conditional consumer is skipped or a
dependency result is unsuccessful. Do not state a number until both the setup
time and that run share are measured. A result gate that ends a failed run
earlier normally does not reduce successful pull-request merge wait.

**Real-world example (blen-starter-kit)**: `ci.yml` `web-quality` job has `Install Playwright Chromium` (line 92, ~16s) followed by `Web smoke e2e` (line 95) gated on `if: env.CLERK_SECRET_KEY != '' && env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY != ''`. PRs from forks (no Clerk secrets) pay 16s for setup that's never consumed.

**Public evidence**: [openclaw/crabbox pull request #2868](https://github.com/openclaw/crabbox/pull/2868):
the coverage gate fails at its first step and skips checkout and Go setup when
a producer fails.

**Risk**: LOW. The conditional-consumer fix is defensive when both steps keep
the same condition. Moving a needs-result gate is safe only under the narrower
shell-only detection above; changing its predicate can instead hide a producer
failure, so preserve it byte-for-byte.

---

### OPT109 — Failure Reporter Runs on Healthy Pull Requests

<!-- METADATA
pattern: OPT109
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: failure-reporter-on-failure
title_template: "Failure reporter runs on healthy pull requests"
-->

**Anti-pattern**: A job depends on every independent check, does nothing except
post a failure comment, summary or notification, and uses `if: always()`. GitHub
therefore allocates its runner on healthy pull requests where there is no
failure to report.

**Detection heuristic**: Find a job with at least two `needs` whose condition is
`always()`, alone or with `!cancelled()`; any other term (a result comparison,
an event guard) may already skip healthy runs and stays quiet. Every
independent job must be upstream of it, directly or through another need such
as a shared `setup` job; a later aggregate gate may depend on the reporter.
Beyond checkout, setup and dependency installs, every step must only report:
each shell command is a summary, log, `gh pr|issue comment`, webhook or
report-named script call, or a recognized comment, notification or report
action. The report must be failure-only: the job's id or name says so, or every
reporting step is gated on a failed or cancelled need. Fail closed on any other
command, a non-zero `exit` (that job is a gate), and a step that edits, hides
or clears an earlier report.

**Fix recipe (safest first)**:

1. Confirm the reporter does nothing on a healthy run that you still need, such
   as clearing or updating an earlier failure comment after a green rerun. Keep
   that path before gating the job.
2. Change the reporter condition to `if: failure() || cancelled()` (or
   `if: failure()` when it used `always() && !cancelled()`, to keep excluding
   cancelled runs) so the job is skipped when all of its dependencies succeed.
3. In every final required aggregate gate that `needs` the reporter: keep (or
   add) `if: always()`, because without a status-check function a skipped need
   skips the gate and a skipped job reports success to a required check. Accept
   `needs.<reporter>.result` of `success` or `skipped`, and require every
   workload check to be `success`, for example by failing when
   `contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')`,
   which a skipped reporter passes. Change any comparison that demands
   `success` from the reporter, or rejects `skipped` for every need.
4. Test the truth table: all checks pass (reporter skipped, gate passes); one
   check fails (reporter runs, gate fails); one check is cancelled (gate
   fails); and the reporter itself fails (gate fails).

**Sizing**: Runner-minute effect is a **saving**: the failure reporter's billed
compute on healthy runs. It stays unsized until the reporter job's measured
compute and the healthy-run share are available. When a final gate needs the
reporter, the skip also removes the reporter's queue and run time from the
healthy path to that gate; otherwise there is no merge-wait effect.

**Public evidence**: [OpenClaw pull request #191007](https://github.com/openclaw/openclaw/pull/191007)
is the public example of this shape and of the fix: a failure-or-cancellation
condition on the reporter, with the final required gate treating its skip as
success.

**Risk**: MEDIUM. A blanket change can make the final required gate fail on the
reporter's expected skip, let a skipped gate pass a required check, or conceal a
cancelled workload job. Exercise the full result truth table before rollout.

---

## Category 7: Trigger and Scope

---

<!-- Alias anchor: findings files stamped before the GFM anchor fix link this older slug; keep it so those deep links still land. -->
<a id="opt32--missing-paths-paths-ignore-on-expensive-workflows"></a>

### OPT32 — Missing `paths`/`paths-ignore` on Expensive Workflows

<!-- METADATA
pattern: OPT32
impact: HIGH
class: static
detector: yaml-on-trigger
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: missing-paths-paths-ignore-on-expensive-workflows
title_template: "Missing `paths`/`paths-ignore` on Expensive Workflows"
-->

**TL;DR**: Expensive workflows run on every PR even when the change can't affect them — e.g. a docs-only edit triggers the full test suite.

**Anti-pattern**: Expensive CI workflows (E2E tests, full integration suites) run on every push/PR regardless of what changed. A docs-only or README change triggers the full CI suite.

**Detection heuristic**:

```bash
# Check on: block for paths/paths-ignore filters
# Flag workflows with >3 jobs and no path filtering
```

**Deploy/release overlap extension**: a workflow can already have `paths:` and
still be too broad. When the default branch is known, inspect a `push` deploy or
release workflow's ordered positive and negative patterns against test files in
the repository. Report it when the final matching pattern still includes a file
under `test`, `tests`, `__tests__`, `spec` or `specs` whose own name marks it
as a test (`*.test.*`, `*.spec.*`, `*_test.*`, `test_*.py`, `*_spec.rb`,
`conftest.py`, `*Test.java`). Patterns are matched with GitHub semantics (`*`
stays inside one path segment). Withhold this extension when the default
branch, path list, a glob construct or the repository test shape cannot be
read; when the test-named directory holds a package manifest; or when any
non-test file the filter selects imports from it, because then the deploy
builds from that directory. A deploy on another branch is not this finding.

**Fix**: Add `paths-ignore` for documentation, markdown files, and other non-code changes. Or use `paths` to restrict to relevant source directories.

For the deploy/release overlap extension, keep the existing positive list and
add a narrow negated test-directory pattern **after** the broader positive glob,
for example:

```yaml
paths:
  - 'worker/**'
  - '!worker/test/**'
```

GitHub evaluates path patterns in order, so placing the negative first lets the
later positive re-include the test path. One event cannot use both `paths` and
`paths-ignore`. Preserve every runtime, configuration, workflow and deployment-
helper path, then test test-only, runtime-only and mixed changes.

**Fail closed:** when a scoped workflow or job is a required check, a job-level `if:` alone is not safe: a failed detector skips the suite, and a skipped required check reads green. Add an always-running verdict job (`if: always()`) that `needs:` the detector, every intermediate job whose failure can suppress a suite, and the suites, and make that verdict the required check. Listing jobs in `needs:` is not an assertion: the verdict's step must inspect every dependency result and fail unless the detector succeeded AND each suite either succeeded or was skipped because the detector validly reported unchanged (its output exactly `'false'`). Reject `failure` and `cancelled` dependency results, and a `skipped` suite unless the detector validly reported unchanged, including an unchanged output written before failure. Keep `if: always()` rather than OPT46's `!cancelled()` here, because the verdict is the required check: a job skipped by its `if:` reports success, and a skipped required check does not block merging, so a head run cancelled without a replacement would pass with nothing validated. A strict "every suite succeeded" assertion is right only when a suite is never skipped on purpose; with intentional skips it turns every unchanged PR red. ci-secure's required-checks-skippable fact lists the assertion forms it can verify.

**Required-status-check caveat (the "Pending" landmine)**: if any check this workflow produces is a required status check, do NOT skip it with `paths`/`paths-ignore` (or `branches:` filters / `[skip ci]`) — a workflow skipped by filtering leaves its required check "Pending" and the PR can never merge; official guidance says not to use path or branch filtering on required workflows. GitHub documents a job-level `if:` restating the filter (a skipped job reports Success and satisfies the gate), but on its own it shares the skipped-reads-green hole above; the safe shape is that `if:` plus the fail-closed verdict job as the required check. The no-op twin-workflow (same workflow AND job name, inverse filter) is a community-known workaround, NOT in any current GitHub docs edition. Treat required-status UNKNOWN as required: when branch protection/rulesets are unreadable (the common case on repos you don't admin), assume every check this workflow produces may be required.

**Real-world example (better-auth)**: e2e.yml runs all 8 jobs on docs-only PRs.

**Deploy-path sizing**: runner-minute effect is a **saving**: the deploy jobs'
billed compute on test-only default-branch merges. Keep it unsized until those
merges' frequency and the affected jobs' measured compute are available; PR
changed-file sampling is not evidence for default-branch push frequency.

**Public deploy-path evidence**: [OpenClaw Crabbox pull request #2839](https://github.com/openclaw/crabbox/pull/2839)
uses the negated `'!worker/test/**'` pattern after the positive glob in the
same `paths:` list of a default-branch deploy workflow.

---

---

### OPT33 — No Draft PR Gating on Expensive Jobs

<!-- METADATA
pattern: OPT33
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: no-draft-pr-gating-on-expensive-jobs
title_template: "No Draft PR Gating on Expensive Jobs"
-->

**TL;DR**: Expensive jobs run on draft PRs that are still works-in-progress, burning CI on code that isn't ready for review yet.

**Anti-pattern**: Expensive jobs run on draft PRs where the code is still being worked on.

**Detection heuristic**:

```bash
# Check for draft PR condition in job-level if:
grep -rn 'pull_request' .github/workflows/ -A 10
# Flag expensive jobs missing: if: github.event.pull_request.draft == false
```

**Fix**: Add `if: github.event.pull_request.draft == false` to expensive jobs. Job-level gating is the documented-safe shape — a skipped job reports Success and satisfies a required status check, where narrowing the `pull_request` trigger cannot express draft-ness at all (the default `types:` — opened/synchronize/reopened — fires on drafts too) and a mis-narrowed `types:` list leaves required checks "Pending" and blocks merges. When you add the draft `if:`, also ADD `ready_for_review` to `types:` (it is NOT in the default set): without it, no event fires when the draft flips to ready, and the head commit's required check keeps its draft-time "Success (skipped)" — the PR can merge with the expensive job never having run.

**Required-status-check caveat**: treat required-status UNKNOWN as required — when branch protection/rulesets are unreadable, assume every check this workflow produces may be required, and keep the gating at job level (the "Pending" landmine; see OPT32's caveat for the full mechanism and the community-workaround labeling rule).

**Activation-fidelity gate (only flag jobs that actually run on every PR)**: the detector must confirm the job runs on a normal PR open/update before claiming it "runs on every PR including drafts". A job is NOT every-PR — and must NOT be flagged — when the `pull_request:` trigger is gated by `types:` to a non-lifecycle activity (e.g. `types: [labeled]`, which only fires when a label is added), or the job's own `if:` gates on the activity (`github.event.label` / `contains(github.event.pull_request.labels.*.name, …)` / `github.event.action == '<non-lifecycle>'`). GitHub's default `types:` is exactly `{opened, synchronize, reopened}`; a draft `if:` is a separate concern, not an activity gate. (Shared `_pr_trigger_runs_every_pr` / `_job_runs_on_every_pr` in `scan.py`, also used by OPT39/OPT40.)

---

---

### OPT34 — No Changed-Package Filtering

<!-- METADATA
pattern: OPT34
impact: MEDIUM
class: static
detector: yaml-on-trigger
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: no-changed-package-filtering
title_template: "No Changed-Package Filtering"
-->

**Anti-pattern**: In monorepos, running all tests/builds regardless of which packages changed.

**Detection heuristic**:

```bash
# Check if turbo is used with --filter for PR workflows
grep -rn 'turbo' .github/workflows/ | grep -v 'TURBO_'
# Flag turbo run commands without --filter=...[base]
```

**Fix**: Use `turbo --filter=...[origin/main]` to only run tasks for changed packages and their dependents (`main` is illustrative — substitute the repo's actual base branch; on PR-triggered runs `origin/${{ github.base_ref }}` resolves it dynamically, so this doesn't break on repos whose default branch isn't `main`). The base ref must exist in the clone: the default `actions/checkout` is a shallow, single-branch clone where that base ref does NOT resolve — add `fetch-depth: 0` (or a targeted `git fetch origin <base-branch>` step) to that job's checkout, and treat this as an explicit exception to OPT28's shallow-checkout guidance.

**Required-status-check caveat**: if the per-package jobs are required status checks, gate them with a job-level `if:` (or an in-job filter like turbo's) so skipped packages still report Success — never by narrowing the workflow's `paths:`/triggers, which leaves required checks "Pending" and blocks the merge (see OPT32's caveat for the full mechanism). Treat required-status UNKNOWN as required when branch protection/rulesets are unreadable.

---

---

### OPT35 — Missing `fail-fast` on Non-Diagnostic Matrix Dimensions

<!-- METADATA
pattern: OPT35
impact: LOW
class: static
detector: yaml-path
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: missing-fail-fast-on-non-diagnostic-matrix-dimensions
title_template: "Missing `fail-fast` on Non-Diagnostic Matrix Dimensions"
-->

**TL;DR**: A sharded test matrix sets `fail-fast: false`, so when one shard fails the rest keep running and burning minutes on an already-failing run.

**Anti-pattern**: An explicit `fail-fast: false` on a shard-indexed (non-diagnostic) matrix. An ABSENT `fail-fast` is NOT a finding — GitHub Actions defaults to `fail-fast: true`, so only the explicit opt-out wastes compute.

**Detection heuristic**:

```bash
grep -rn 'fail-fast: false' .github/workflows/
# Flag only explicit fail-fast: false on shard-indexed (non-diagnostic) matrices;
# an absent fail-fast already fail-fasts (GHA default: true)
```

**Fix**: Remove the `fail-fast: false` (or set `fail-fast: true`) unless you need all matrix variants to complete for diagnostic purposes (e.g., cross-platform compatibility testing — per-OS/per-version matrices, where `fail-fast: false` is correct).

**Tier-2 render note**: When run history shows an explicit `strategy.fail-fast:
false` shard/partition/chunk matrix where a failed or timed-out shard completed
before sibling shards, OPT35 can promote as measured post-completion waste. The
finding must credit only sibling runtime after the first failed shard, carry
`sizing_basis=measured`, and stamp a `post_completion_waste` certificate whose
evidence names the first failed shard, post-failure minutes, and the diagnostic
matrix carve-out. Static OPT35 hits without failed-run post-failure evidence
remain modeled residual findings in "Also noticed"; a matching static row on a
measured workflow/job is superseded by the measured finding.

---

---

### OPT36 — Cron Schedule Too Frequent

<!-- METADATA
pattern: OPT36
impact: LOW
class: static
detector: yaml-on-trigger
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: cron-schedule-too-frequent
title_template: "Cron Schedule Too Frequent"
-->

**TL;DR**: A scheduled (cron) workflow runs more often than it needs to, or reruns scanner categories whose explicitly defined inputs have not changed.

**Anti-pattern**: Cron-triggered workflows running more frequently than necessary for their purpose. Common examples: cleanup/triage jobs running every 5 minutes when every 15-60 minutes would suffice, or scheduled builds running hourly when daily is adequate.

**Detection heuristic**:

```bash
# Find cron schedules and classify frequency
grep -rn 'cron:' .github/workflows/ | while read line; do
  file=$(echo "$line" | cut -d: -f1)
  cron=$(echo "$line" | grep -oP "'[^']+'" | tr -d "'")
  min_field=$(echo "$cron" | awk '{print $1}')
  # Flag schedules running more than 4x/hour
  if echo "$min_field" | grep -qP '^\*/[1-9]$|^\*/1[0-4]$'; then
    echo "OPT36 hit: $file runs every $(echo $min_field | tr -d '*/')min — verify frequency is justified"
  fi
done
```

**Fix**: Increase the cron interval to match the actual operational need. For issue cleanup/triage bots: `*/15` or `*/30` is typically sufficient. For scheduled builds: daily or every 6 hours. Document the rationale for the chosen frequency.

For a multi-category scanner, keep a separate last-successful commit for each category. Before the next scheduled scan, compare that category's current input paths with its own baseline and skip it only when the complete comparison contains no relevant change. If the baseline, compare result, exclusion syntax, or changed-file list is unavailable or incomplete, run the scan. Keep pull-request and manual scans unchanged. This fail-open recipe preserves coverage while avoiding work whose inputs are proven unchanged.

**Real-world example (mastra)**: PR #14432 changed spam issue cleanup from every 5 minutes (`*/5 * * * *`) to every 15 minutes — the job rarely finds new spam within a 5-minute window.

**Public evidence**: openclaw/openclaw#191805 (API requests per tick went from 21 to 3).

**Tier-2 render note**: When run history shows consecutive `event=schedule`
runs on the same `head_sha`, or a complete compare between consecutive scheduled
runs touches only the scanner's explicit inline `paths-ignore` (every job a CodeQL
category with resolvable interpreted `languages` and the same inline exclusions, a
forward `ahead`/`identical` compare, a successful previous scan, renames counted at
both paths, and workflow/CodeQL-config/local-action paths always relevant), OPT36 can promote
as measured schedule burn. The
finding must size only the schedule-event subset, carry `sizing_basis=measured`,
price from successful schedule-event job timings only, stamp
`tier2_run_subset_events: ["schedule"]`, and carry a `non_pr_event`
certificate. The measured finding states a signed runner-minute saving and scales
one sampled schedule-run population to the schedule's 30-day volume. A changed
relevant path, an unreadable/truncated compare, or exclusions the audit cannot
classify retains the scan. Static cron-frequency hits without measured redundant
run evidence remain modeled residual findings in "Also noticed"; a matching
static row on a measured workflow is superseded by the measured finding.

---

---

### OPT37 — Workflow Trigger Dependency Gap (Cache Race)

<!-- METADATA
pattern: OPT37
impact: HIGH
class: static
detector: yaml-workflow-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: workflow-trigger-dependency-gap-cache-race
title_template: "Workflow Trigger Dependency Gap (Cache Race)"
-->

**TL;DR**: The workflow that writes a cache and the one that reads it can race, so the reader sometimes misses a cache that should have been there.

**Anti-pattern**: A read-only downstream workflow/job depends on a cache that a sibling writer workflow produces, but BOTH workflows trigger on the same event (e.g. `pull_request`). The reader races the writer and usually loses — a job that should hit a warm cache (~6s) instead runs the full build (~300-500s) because the writer hasn't finished yet. Distinct from OPT22 (sequential `workflow_run` adding round-trip latency) — here the problem is the OPPOSITE: the reader is missing the `workflow_run` (or `needs`) dependency it should have.

**Detection heuristic**:

- Find workflows/jobs with `TURBO_CACHE: remote:r`, `TURBO_CACHE: remote:ro`, `pnpm install --prefer-offline`, `actions/cache` with `restore-keys:` but no `key:` write, or similar read-only cache modes
- For each, check whether the writer (e.g., a sibling workflow with `TURBO_CACHE: remote:rw`, or a job that populates the cache key) uses the same `on:` trigger
- Flag when reader and writer share the same webhook event (both on `pull_request`, both on `push`, etc.) and there is no `workflow_run` / `needs` linking them
- Cross-check step-duration distribution from sampled successful runs (per-job `steps[]` timing): reader's cache-dependent step shows bimodal timing (fast when warm, slow when cold) with the slow mode dominating — signal of repeated race loss

**Fix**: Option A — move the reader to `on: workflow_run: {workflows: [<writer>], types: [completed]}` so it runs AFTER the writer populates the cache. Option B — if reader and writer are jobs within the same workflow, add a `needs: <writer-job>` dependency. Option C — if the architectural separation is load-bearing, make the reader seed its own cache instead of reading the sibling's.

**Real-world example (mastra golden 2026-04-09)**: `Validate build outputs` job in `lint.yml` (line 73-102) runs on `pull_request` with `TURBO_CACHE: remote:r` while `Prebuild` runs on the SAME `pull_request` event with `TURBO_CACHE: remote:rw`. The validate-build-outputs Build step measures P50=389s (cold) and ~6s (warm) — cold dominates because Prebuild writes after Validate reads. Fix: move Validate to `workflow_run: [Prebuild]`. Saving: 383s/run × 2,555 runs/mo ≈ 16,301 min/mo.

**GUARDRAIL — log-anchored cache-miss evidence is MANDATORY. YAML inspection alone is INSUFFICIENT to emit a OPT37 finding.**

A OPT37 finding may NOT be emitted (at any severity above "review") from
YAML inspection or step-timing bimodality alone. The detector MUST cite at
least one `actions/runs/<id>` log entry showing the reader job's build
step produced a `Tasks: N cached, M total` (or equivalent build-tool
summary) line below some plausible-race threshold (rule of thumb:
**< 70% task hit rate**, or 0% full-run hit rate, on the reader job's
specific build step). Acceptable forms of the cited line:

- Turbo: `Tasks: N successful, M total` + `Cached: K cached, M total`
  (compute hit rate = K/M).
- sccache: `Compile requests executed` / `Cache hits` block.
- Gradle: count of `FROM-CACHE` vs `EXECUTED` task markers.
- pnpm/npm: lockfile-cache restored vs not-restored block.

If the parsed cache_hit / cache_miss line counts from `gh api repos/{owner}/{repo}/actions/jobs/{job_id}/logs` (downloaded per-job by `collect_runs.py --with-logs`
Step 2b from actual build logs) shows the writer AND reader BOTH
routinely hit cache at ≥ 70% task hit rate, **the race is not actually
happening — downgrade the finding to "review" or invalidate it**. The
genuine cost is then elsewhere (cold-tail outliers, retry storms,
codegen-not-committed, failure-tail in job duration) and the finding
must be reframed against that real cost, not the race framing.

**Authoritative re-derivation lesson — mastra 2026-05-06 → 2026-05-11
(re-derived bug).** The 2026-05-06 audit (Finding 2) initially fired
OPT37 against the `check-bundle` job in `Quality assurance`, claiming
a Turbo cache race. Log inspection of actual runs proved cache hit was
**128/130 tasks (98.5%)** and the 13s build step was followed by a
failure tail driven by `check-clean-worktree.bash` failing on
uncommitted regenerated files (Finding 31, codegen-not-committed) — a
**reliability** finding, not a race. The 2026-05-06 report logged
this as a detector bug ("Detector bugs to file"). Five days later, the
2026-05-11 audit re-derived the same OPT37 finding because the detector
guardrail did not require log-anchored evidence. The fix landed in
a prior worked-example report's Phase 6, but only as
a downgrade — the detector still emitted it. **This guardrail closes
that loop: no log line cited → no OPT37 finding.**

Also acceptable as a STRONGER signal when log-anchored evidence is
sparse: a corroborating step-timing bimodality at the reader's
cache-dependent step (P50 < 50% of P95). This is corroboration, NOT a
substitute for the log evidence. A finding that lacks the log line
must be tagged `severity: review` and routed to Phase 4.5 for log
inspection before it can be promoted.

**Cancel-claim countercheck.** Before shipping, also verify the
**failure mode being attributed to the race is actually the
race**. The mastra-2026-05-06 audit's finding #2 originally claimed
the QA job's 64% failure rate was caused by check-bundle losing the
race; log inspection of two failed runs showed cache hit was 128/130
(98.5%) and the failure was at a different step (`check-clean-worktree.bash`
on uncommitted regenerated files — finding #31). A OPT37 finding that
lacks log-anchored cache-miss evidence AND attributes specific
failures to the race must be downgraded to a draft until the race is
independently confirmed.

**Failure of this guardrail** re-derives a cache-race finding that
log inspection later disproves (cache hit was actually ≥98%, and the
real cost was a reliability/codegen tail). Cite the log line; don't
re-derive it.

---

---

### OPT38 — Non-Content Trigger Event Types (PR `edited`, etc.)

<!-- METADATA
pattern: OPT38
impact: MEDIUM
class: static
detector: yaml-on-trigger
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: non-content-trigger-event-types-pr-edited-etc
title_template: "Non-Content Trigger Event Types (PR `edited`, etc.)"
-->

**Anti-pattern**: A workflow's `on.pull_request.types` includes events that don't change the code under test, causing the full workflow to re-run on metadata-only changes. The most common offenders:

- `edited` — fires when the PR title, description, or base branch is edited. Title typo fix → full CI re-run.
- `labeled` / `unlabeled` — fires when any label is added/removed. Most workflows don't gate on labels and re-run for nothing.
- `assigned` / `unassigned`, `review_requested`, `review_request_removed` — same story.
- `ready_for_review` — legitimate (draft → ready transition); KEEP this one if you want CI to start when a draft becomes ready.

The default `pull_request` types are `[opened, synchronize, reopened]` — these are the content-change events. Anything beyond that needs justification.

**Detection heuristic**:

```bash
# Find workflows that override pull_request.types
grep -rA3 'pull_request:' .github/workflows/ | grep -E 'types:.*edited|types:.*labeled'
```

For each hit:

1. Confirm the `types:` array includes one of the non-content events.
2. Cross-reference the workflow body for any `if: github.event.action == 'labeled'` (or similar) — if present, the trigger is intentional.
3. Inspect what the workflow reads before calling a re-run a no-op. List every `uses:` target and every script the jobs run, and look for a dependency on the PR title, description, labels, base branch, or other PR metadata, with or without an `if:` guard. A PR-title validator such as `amannn/action-semantic-pull-request`, a label-driven check, or a description linter reads that metadata internally, so its job needs the matching event type to run again. Keep every event type needed to rerun those checks.
4. Only when that inspection finds no metadata dependency, the metadata events trigger a full no-op re-run.
5. Cost = full workflow P50 × estimated frequency of metadata edits (typically 5-20% of PR activity).

**Fix**: Restrict `types:` to content-change events:

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
```

Or simply omit `types:` to use the default (which already excludes `edited`).

**Real-world example (blen-starter-kit deep-scan)**: `ci.yml` and several other workflows would re-run on PR title/body edits because of an inherited `types:` array including `edited`. Fix is a one-line YAML change.

**Risk**: LOW once step 3 finds no metadata dependency; not LOW before it. An `if:` guard is not the only sign a workflow needs the event. Two cases need it with no guard at all:

- An action or script that reads PR metadata internally (a PR-title validator, a label-driven check, a description linter). Dropping `edited` or `labeled` leaves a corrected title failing, or an invalid one passing, on a stale result.
- `edited` also fires when the pull request's base branch changes. Dropping it means CI does not run again after a retarget, so a PR can show green against its old base.

---

---

### OPT39 — Multi-Language Matrix Without Path Filter

<!-- METADATA
pattern: OPT39
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: multi-language-matrix-without-path-filter
title_template: "Multi-Language Matrix Without Path Filter"
-->

**Anti-pattern**: A pull-request workflow runs language-specific work when the change touches none of that language's inputs. This includes a security scanner's language matrix and separate Go, Rust, or Python contract/proof jobs. The unused lane still installs its toolchain and runs its checks, consuming runner time for no signal.

**Detection heuristic**:

- Workflow declares a matrix with `language: [javascript, python, ...]` (or similar)
- Uses `github/codeql-action/init` (or `snyk/actions`, `returntocorp/semgrep-action`, etc.) with `languages: ${{ matrix.language }}`
- Or an explicit Go, Rust, or Python lane, or a language-neutral contract/proof/conformance lane, installs that toolchain with `setup-go`, `setup-python`, a Rust toolchain action, or `rustup toolchain install`; a generic primary job using Python only to run repository tooling is not enough. The workflow must also run another language's lane (another job installs a different toolchain, such as `setup-node` or `setup-java`) or declare a complete input map; a single-language project's test job runs for every code change, and its non-code pull requests belong to OPT32
- The workflow has NO preceding `dorny/paths-filter` job or per-leg `if:` checking changed file extensions. For a per-language lane, a gate is an `if:` reading an upstream job output that comes from `dorny/paths-filter`, `tj-actions/changed-files`, a shell step listing changed files (`git diff --name-only`, `gh pr diff --name-only`) into that output, or a `github-script` comparison; an unrelated upstream output is not a gate, nor is an output that gates only another event (`github.event_name != 'schedule' || needs.scope.outputs.rust == 'true'`). An output the scanner cannot read (from a reusable workflow, a local or unrecognized action, or a script whose output keys are not in the workflow) withholds the finding, and a toolchain step that runs only behind a same-job selector's output (`if: steps.filter.outputs.go == 'true'`) is not counted as an install
- **Activation fidelity**: only flag when the workflow actually runs on every PR — suppress when the `pull_request:` trigger is `types:`-gated to a non-lifecycle activity (e.g. `types: [labeled]`), since the legs then don't run on a normal PR. (Shared `_pr_trigger_runs_every_pr` in `scan.py`; see OPT33.)
- **Measured admission**: for a per-language job, require an explicit complete input map (for example, a reused scheduled-change action's `paths:` contract), then compare the exact base and head revisions recorded on each sampled run. Credit only the affected job's measured billed-equivalent minutes when every changed path is inside the workflow's declared input universe and outside that language's inputs. A missing map, stale run identity, unknown input, incomplete comparison, failed lookup, or unreadable job time receives no saving credit.

**Fix**: Derive each lane's complete input set from the repository, then select jobs from the exact pull-request comparison. Run every language job when the lookup is missing, incomplete, capped, malformed, or contains an input whose owner is unknown. A lane may be skipped only when the selector finished and proved that lane untouched. Example (fail-open selector, gated lanes, one aggregate required check):

```yaml
jobs:
  changes:
    runs-on: ubuntu-latest
    outputs:
      # An empty output (selector failed or never set it) means "run".
      go: ${{ steps.select.outputs.go || 'true' }}
      rust: ${{ steps.select.outputs.rust || 'true' }}
    steps:
      - id: select
        continue-on-error: true
        uses: actions/github-script@<sha>
        with:
          script: |
            const owners = {
              go: [/\.go$/, /^go\.(mod|sum|work)$/],
              rust: [/\.rs$/, /^Cargo\.(toml|lock)$/, /^rust-toolchain/],
            };
            const shared = [/^testdata\//, /^\.github\/workflows\/ci\.yml$/];
            const inert = [/^docs\//, /\.md$/];  // proven to feed no lane
            const hit = (patterns, path) => patterns.some((re) => re.test(path));
            const run = { go: true, rust: true };   // default: run everything
            const files = await github.paginate(github.rest.pulls.listFiles, {
              ...context.repo, pull_number: context.payload.pull_request.number,
              per_page: 100,
            });
            const paths = files.flatMap((f) => [f.filename, f.previous_filename])
              .filter(Boolean);
            const known = paths.every((p) => hit(shared, p) || hit(inert, p)
              || Object.values(owners).some((patterns) => hit(patterns, p)));
            // listFiles stops at 3000 files: treat a capped or empty list as unknown.
            if (files.length > 0 && files.length < 3000 && known
                && !paths.some((p) => hit(shared, p))) {
              run.go = paths.some((p) => hit(owners.go, p));
              run.rust = paths.some((p) => hit(owners.rust, p));
            }
            core.setOutput('go', String(run.go));
            core.setOutput('rust', String(run.rust));

  go-contract:
    needs: changes
    # Skip only when the selector succeeded AND proved Go untouched.
    if: ${{ !cancelled() && (needs.changes.result != 'success' || needs.changes.outputs.go != 'false') }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@<sha>
      - uses: actions/setup-go@<sha>
      - run: go test ./...

  rust-contract:
    needs: changes
    if: ${{ !cancelled() && (needs.changes.result != 'success' || needs.changes.outputs.rust != 'false') }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@<sha>
      - uses: dtolnay/rust-toolchain@<sha>
      - run: cargo test --locked

  ci-ok:  # the required status check
    needs: [changes, go-contract, rust-contract]
    if: ${{ always() }}
    runs-on: ubuntu-latest
    steps:
      - env:
          SELECTOR: ${{ needs.changes.result }}
          GO: ${{ needs.go-contract.result }}/${{ needs.changes.outputs.go }}
          RUST: ${{ needs.rust-contract.result }}/${{ needs.changes.outputs.rust }}
        run: |
          # A lane passes when it ran and succeeded, or when it was skipped
          # because the selector succeeded and proved it untouched. Any other
          # skip (a cancelled run, a cancelled selector) fails this check.
          for lane in "$GO" "$RUST"; do
            case "$lane" in
              success/*) ;;
              skipped/false) [ "$SELECTOR" = success ] || { echo "unproven skip"; exit 1; } ;;
              *) echo "lane: $lane"; exit 1 ;;
            esac
          done
```

`dorny/paths-filter` can replace the script when its filters list every input of each lane; give its step `continue-on-error: true` and its job outputs the same `|| 'true'` default. For a scanner matrix, a job-level `if:` cannot read `matrix`: emit the language list from the selector (the full list on any failure) and use `matrix: { language: ${{ fromJSON(needs.changes.outputs.languages) }} }`.

Required checks: a job skipped by its own `if:` reports **Success** to branch protection under its own name, so a gated lane that stays a required check still lets an unrelated pull request merge. That is also why a plain `if: needs.changes.outputs.go == 'true'` is unsafe: when the selector fails, the lane is skipped and its required check reports Success with nothing validated, so the lane condition above runs on any selector result other than a proven `false`. A matrix leg left out of the matrix reports no check at all, so a required `codeql (python)` would stay expected forever; require the `ci-ok` aggregate instead of the per-leg names. `ci-ok` runs under `always()` and accepts a skipped lane only when the selector succeeded and set that lane's output to `false`, so a failed or cancelled lane, a cancelled selector, or a run cancelled before its lanes start fails the required check instead of reporting Success with nothing validated. Do not move this gating into a workflow-level `paths:` filter: a workflow that never starts leaves its required checks pending.

**Public evidence**: [OpenClaw PR #193865](https://github.com/openclaw/openclaw/pull/193865) decides which per-language pull-request jobs to run from the changed paths, and runs every job when the changed-path lookup is unknown or fails.

**Risk**: MEDIUM. If a polyglot file (a Python/JS bridge, or a config that affects both) changes, both legs should still run. The `paths-filter` rules need to be inclusive enough to catch shared config files.

---

---

### OPT40 — Monorepo Job Runs Regardless of Affected App

<!-- METADATA
pattern: OPT40
impact: MEDIUM
class: static
detector: yaml-workflow-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: monorepo-job-runs-regardless-of-affected-app
title_template: "Monorepo Job Runs Regardless of Affected App"
-->

**TL;DR**: In a monorepo, a job for one app runs on every PR even when only a different app changed.

**Anti-pattern**: Repo is a monorepo (top-level `apps/*`, `packages/*`, or `services/*` directories). Workflow has jobs whose work targets one app (e.g., `web-quality` runs `playwright test` in `apps/web/`), but the workflow's `on.pull_request` doesn't have `paths` filters AND no per-job `dorny/paths-filter` gate exists. Result: every PR runs full Playwright + tests + builds for every app, even when only `apps/api/**` changed.

**Why distinct from OPT32**: OPT32 catches workflows missing `paths`/`paths-ignore` at the WORKFLOW level. That works for single-purpose workflows. OPT40 covers the monorepo case where the workflow is correctly scoped (it should run on every PR — there's at least ONE thing that needs to run) but per-job gating is missing for the apps that weren't touched.

**Detection heuristic**:

1. Detect monorepo layout: presence of `apps/`, `packages/`, `services/`, or `pnpm-workspace.yaml` / `turbo.json` / `nx.json`.
2. For each job in each workflow, identify which app it targets:
   - Steps that `cd apps/<name>`, `pnpm --filter <pkg>`, `turbo run --filter=<pkg>`, `nx run <project>:<target>`, etc.
3. For jobs with a clear single-app target, check whether the workflow `paths` includes ONLY that app's path AND whether a `dorny/paths-filter` precedes the job.
4. Flag if neither gate exists.
5. **Activation fidelity**: only flag when the workflow actually runs on every PR — suppress when the `pull_request:` trigger is `types:`-gated to a non-lifecycle activity (e.g. `types: [labeled]`), since the "targets every PR" claim is then false. (Shared `_pr_trigger_runs_every_pr` in `scan.py`; see OPT33.)

**Fix**: Same shape as OPT39 — add a `changes:` job with `dorny/paths-filter@v3` mapping each app/package to its paths, then gate per-job:

```yaml
jobs:
  changes:
    runs-on: ubuntu-latest
    outputs:
      web: ${{ steps.f.outputs.web }}
      api: ${{ steps.f.outputs.api }}
      mobile: ${{ steps.f.outputs.mobile }}
    steps:
      - uses: actions/checkout@<sha>
      - uses: dorny/paths-filter@v3
        id: f
        with:
          filters: |
            web: ['apps/web/**', 'packages/ui/**', 'package.json', 'bun.lock']
            api: ['apps/api/**', 'packages/db/**', 'pyproject.toml']
            mobile: ['apps/mobile/**']

  web-quality:
    needs: changes
    if: needs.changes.outputs.web == 'true'
    # ...
```

Required-status-check caveat from OPT39 applies here too.

**Real-world example (blen-starter-kit deep-scan)**: `ci.yml` `web-quality` runs `bunx playwright install --with-deps chromium` + smoke e2e on every PR, even API-only or mobile-only PRs. Adding the `changes:` job + `if: needs.changes.outputs.web == 'true'` skips the entire job for ~50-70% of PRs.

**Risk**: MEDIUM. Cross-app changes (e.g., a shared `packages/ui` change that affects both `apps/web` and `apps/mobile`) need to be in the `paths-filter` rules for BOTH apps. List shared packages explicitly in each app's filter to avoid false-skip.

---

### OPT108 — Comment Filter Runs After the Runner Starts

<!-- METADATA
pattern: OPT108
impact: HIGH
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: comment-filter-before-runner-start
title_template: "Comment filter runs after the runner starts"
-->

**Anti-pattern**: A workflow triggered by `issue_comment` or
`pull_request_review_comment` provisions a runner for every comment, then a
step-level condition or early return rejects comments whose body or author does
not match. Rejected comments still pay runner startup and job setup.

**Detection heuristic**: Find a comment-triggered job whose steps filter on the
comment body or author but whose job-level `if:` does not carry that admission
condition. Require the step-level filter or explicit early return; a workflow
that intentionally processes every comment is not a finding. Confirm the cost
with the share and compute of short successful runs before sizing it.

**Fix recipe (safest first)**:

1. Copy the handler's existing rejection condition to the job-level `if:` so
   GitHub skips the job before allocating a runner.
2. Preserve every accepted command, custom command override, author class and
   event type. Keep the in-handler check as a defence-in-depth guard until the
   workflow fixture proves the two conditions agree.
3. Exercise accepted and rejected comments against the real job condition,
   including multiline input and automation-authored comments where relevant.

**Sizing**: Runner-minute effect is a **saving**: the affected jobs' measured
billed compute on rejected comments. From the sampled run list, a successful
`issue_comment` or `pull_request_review_comment` run that finished in under 30
seconds counts as a rejected comment. The saving is that share of the sampled
runs, times the workflow's 30-day run volume, times those runs' mean billed
minutes for the affected jobs (each job rounded up to the minute), capped at
those jobs' measured billed compute over the same volume. A job's minutes are
credited only once across findings. YAML job ids resolve through the workflow
job graph to API display names; a known skip contributes zero to the mean, while
an unreadable affected-job timing is excluded. If no affected job identity can
be resolved in the sampled job lists, the finding stays unsized rather than
treating the unresolved job as a known skip. At least 3 short runs must be priced.
When runs were not collected, the run list could not be read, or no successful
comment run finished under 30 seconds, the finding stays unsized and says why.
There is no wall-clock effect on the pull-request path: comment runs do not
gate a merge.

**Public evidence**: [OpenClaw pull request #149664](https://github.com/openclaw/openclaw/pull/149664)
moved existing comment admission rules to job-level conditions so ignored
comments no longer acquired hosted runners, while preserving accepted commands
and meaningful automation events.

**Risk**: MEDIUM. Moving a condition earlier can suppress a command or actor
that the handler previously accepted. Preserve the handler's exact semantics
and prove both accepted and rejected cases before removing its inner guard.

---

### OPT111 — Automated Code Review Runs on Every Pull Request Push

<!-- METADATA
pattern: OPT111
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: review-once-after-quiet-window
title_template: "Automated code review runs on every pull request push"
-->

**Anti-pattern**: An automated code-review action runs for every pull-request
`synchronize` event. Several fix-up pushes close together can therefore repeat
the entire review before the author has finished changing the pull request.

**Detection heuristic**: Find a recognizable review action or review-posting
command in a job whose `pull_request` trigger includes `synchronize`. Require
the job to run on that activity and require no preceding quiet-window or
debounce step. Fail closed on an unreadable activity guard or step group.
Ordinary test, lint and security jobs on `synchronize` are not findings.

**Fix recipe (safest first)**:

1. Review once when the pull request opens or becomes ready for review, and
   provide an authorized explicit re-review command for later changes.
2. If automatic re-review is required, debounce head changes outside the
   hosted runner and review only the latest settled head. Do not spend runner
   time sleeping merely to create the quiet window.
3. Preserve the current review policy, authorization and required status.
   Exercise open, draft-to-ready, synchronize and explicit re-review paths,
   including a head change while a review is pending.

**Sizing**: Runner-minute effect is a **saving**: the automated review job's
measured billed compute on automatic re-reviews superseded by a nearby push.
This is a static finding, so it reports `runner-minute saving: unsized` with
the reason: the scan reads workflow files only and samples none of the review
job's runs, so neither the count of superseded automatic reviews nor their
billed minutes is measured. Review admission can also reduce external model
usage, but that cost is outside runner-minute sizing and is not estimated here.

**Public evidence**: OpenClaw moved its automated reviewer to review-once with
an explicit re-review trigger.

**Risk**: MEDIUM. Reducing automatic review frequency can leave a changed head
unreviewed if ready-state and explicit re-review admission are incomplete.
Preserve exact-head checks and test every supported review trigger before
rollout.

---

### OPT90 — Every Pull Request Pays for Coverage That Could Run After Merge

<!-- METADATA
pattern: OPT90
impact: HIGH
class: data-driven
detector: manual
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: fast-subset-on-prs-full-after-merge
title_template: "Every pull request pays for coverage that could run after merge"
-->

**Not auto-detected yet.** Like OPT86, no pass emits OPT90, so the audit never reports it on its own and never claims to have checked it. No audit phase applies it; a reader applies it by hand, reading the pull-request workflows and their run history against the heuristic below.

**TL;DR**: Every pull request waits for the full matrix (every OS, every runtime version, every heavyweight configuration) even though a small subset catches almost every failure. Run the subset that catches what matters before merge, and move the rest to a run after merge or on a schedule, where it still gates releases and pages someone when it fails.

**Anti-pattern**: A `pull_request` workflow on the long pole runs a wide matrix or a heavyweight suite on every push to every PR. Most legs only fail when another, cheaper leg fails too, so they add wait and runner minutes to every PR without changing the merge decision.

**Relation to other patterns**: [OPT32](#opt32--missing-pathspaths-ignore-on-expensive-workflows), [OPT39](#opt39--multi-language-matrix-without-path-filter) and [OPT70](#opt70--scope-the-buildtest-to-only-what-changed) skip work a PR's changes cannot affect. OPT90 keeps all the work and changes *when* part of it runs. [OPT35](#opt35--missing-fail-fast-on-non-diagnostic-matrix-dimensions) stops a failing matrix early; OPT90 shrinks the matrix a PR waits on.

**Detection heuristic** (manual; read, never inferred):

1. A `pull_request`-triggered workflow on the merge path runs a matrix of several OS, runtime or configuration legs, or a heavyweight suite, and it is on the long pole or a large share of the PR's runner minutes. A PR path that already runs a small subset while the wide matrix runs after merge or on a schedule is the recommended shape, not an instance.
2. In run history, count each leg's leg-unique failures: runs where that leg failed and every other leg passed, ignoring skipped legs and the aggregator job that only reports the others' results. Use a window long enough to cover normal PR traffic, not the last few hours. A leg with no leg-unique failures is a candidate to move. A leg that does fail alone is catching something no other leg catches (a subset on one OS cannot stand in for another OS); moving it means finding those failures after merge instead, which is the team's call to make with the count in hand.
3. The repo can host the rest after merge: a `push` trigger on the default branch, a merge queue, or a `schedule`.

**Fix recipe**:

1. Choose the PR subset from the data in step 2: typically the oldest and newest supported runtime on the main OS, plus any leg the team keeps because it fails alone. The subset can be empty for a class of check another required workflow already covers on PRs.
2. Move the remaining legs to a workflow that runs on `push` to the default branch (and `workflow_dispatch`), on a merge queue, or on a `schedule`, so they run against the merged tree.
3. Keep one required status check on the PR path so branch protection stays simple, and do not leave a moved job listed as required, or PRs will wait on a check that never runs.
4. Make a red post-merge run impossible to miss: it notifies an owner, and it blocks a release.

**Guardrail**: moving coverage after merge means a regression can land on the default branch before it is caught. Keep that window short and owned: every merged commit must be covered (a post-merge or merge-queue run starts on every merge; a scheduled run tests the latest merged tree, so it must run often enough to keep the window short), its failures must reach someone, and a release must not ship a commit the full matrix has not passed. A full merge-queue run that every change must pass counts as this safety net and catches the regression before it lands; otherwise keep the post-merge or scheduled run. Never move a leg whose failures are often unique to it.

**Measurable safety bar (REQUIRED)**: Evaluate at least the last N merged PRs and report the selectable share: how often the proposed PR subset would have preserved the full matrix's decision. Deliberately plant a defect aimed at a proposed post-merge-only leg and replay known red commits; the retained PR checks must catch every failure the team says must block a merge. Include changed tests, data-file edges and test neighbours when choosing the subset. If the evidence does not justify removing a leg from the merge gate, it is not a speedup.

**Sizing: uncredited**. No `_SIZING` model. The ceiling is the measured share of the PR's wait spent on the legs that move; what remains is the subset's time.

**Real-world example (OpenAI)**, their numbers, not a forecast for your repo:

- openai/codex [#16072](https://github.com/openai/codex/pull/16072) (2026-03-28) split the Rust checks into a PR-time workflow and "a full post-merge Cargo workflow", because the old one "made every PR pay for the full Cargo matrix even though most of that coverage is better treated as post-merge verification". The PR-time workflow kept no build or test legs for the main crates (only formatting, `cargo shear`, a custom lint, and that lint's own package tests when it changes), because a separate workflow already ran build and test on every PR. No timing was published.
- openai/openai-python [#3537](https://github.com/openai/openai-python/pull/3537) (2026-07-24) adopted this shape when it added version coverage: "test the minimum/current runtimes on normal CI and the full supported matrix on a schedule". The full matrix was new, so this is the recommended shape rather than a measured saving; no timing was published.
- openai/codex [#20585](https://github.com/openai/codex/pull/20585) (2026-05-01): "pull requests get the fast Windows cross-compiled Bazel test leg, while post-merge pushes to `main` run both that fast cross leg and a fully native Windows Bazel test leg". The PR reports a native Windows test "in about 28m12s" against the cross-compiled PR leg's "Windows test 9m16s". That gain comes from two changes the PR does not separate (cross-compiling, [OPT89](#opt89--the-slowest-platform-compiles-its-own-tests), and keeping the V8 and code-mode unit tests out of the PR leg), so none of it is a number for this pattern alone.

**Risk**: **MEDIUM**. A regression can reach the default branch before the post-merge run catches it; the guardrail keeps that visible and short.

---

### OPT107 — Default-Branch Full CI Runs Too Often to Stay Current

<!-- METADATA
pattern: OPT107
impact: HIGH
class: data-driven
detector: collect-runs
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: batch-default-branch-full-ci
title_template: "Default-branch full CI runs too often to stay current"
-->

**TL;DR**: A busy default branch starts the full post-merge suite for every
merge even when another merge replaces that commit before, or shortly after,
the run finishes. Keep the pull-request gate unchanged and validate the current
default-branch tip on an hourly schedule instead, with a repository variable
that can restore per-push validation immediately.

**Detection heuristic**: inspect measured `push` runs on the repository's
default branch. A run is batchable when a later default-branch push starts
before it finishes or within one hour afterward. Report only when at least two
runs and at least 25% of the readable sample are batchable, and when at least
three completed push runs provide job timing. Within each dense cluster, reserve
the most conservative number of hourly replacement validations, then credit
only removable runs whose own completed-job compute is readable. A truncated
run page is a lower bound, never extrapolated into unreadable or unseen runs.
Sparse pushes and release-, deploy-, publish-, or migration-like workflows stay
quiet.

**Fix recipe (safest first)**:

1. Keep every pull-request check and required gate unchanged.
2. Add an hourly `schedule` (and retain `workflow_dispatch`) that checks out and
   validates the current default-branch tip.
3. Put the per-push versus scheduled mode behind a repository variable so an
   owner can switch back without reverting workflow code.
4. Keep deploys, releases, migrations, cache publication, and other
   commit-specific side effects on their existing event. Only batch repeatable
   validation whose result is meaningful for the current tip.

**Sizing**: runner-minute effect is a saving (negative usage): the sum of each
credited removable run's own completed-job compute, after reserving conservative
hourly replacement slots. Jobs with commit-specific side effects (a deployment
`environment`, a deploy/release/publish name, or a publish, push, deploy or
migration step) stay on their push event and are left out of that compute.
Developer merge wait is unchanged because the pull-request gate stays unchanged.
The report states the signed runner-minute effect for the fetched sample
window, and a monthly estimate when the workflow's 30-day default-branch push-run count is readable: the sample saving
times that count over the sampled push runs, capped at the workflow's measured
30-day validation compute, labelled as an estimate from the sampled runs. When
the 30-day count is unreadable the monthly saving is reported as unsized, with
the reason.

**Public example**: [OpenClaw pull request
156783](https://github.com/openclaw/openclaw/pull/156783) batches full
default-branch validation while preserving pull-request coverage.


---

### OPT117 — Job holds a runner while polling another run

<!-- METADATA
pattern: OPT117
impact: MEDIUM
class: data-driven
detector: actions-run-polling-step
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: replace-run-polling-with-completion-handoff
title_template: "Job holds a runner while polling another run"
-->

**Detection**: A readable step waits on an Actions run or check status. Look for
a shell loop with a status read, sleep and exit, a standalone `gh run watch`,
or a status loop with sleep in `actions/github-script`. A single status read
stays quiet. Where job and step timings match, the polling step must account
for over half the job duration in a majority of matching occurrences. Call out
sampled timeouts separately. The report defaults are `DOMINANT_WAIT_SHARE`
(50%) and `MIN_MEASURED_RUNS` (3 paired timings before sizing). Inspect at most
four uncached failed attempts per matching workflow for timeout evidence.

**Sizing**: With at least three matched runs and a 30-day workflow count, model
the change in rounded billed minutes when the wait is removed from successful
runs. Extrapolate over the sampled completed workflow runs. Jobs without cached
timings and unsuccessful jobs contribute no credited reduction. The model assumes the same follow-up work runs once after
an event, with no new runner job. The saving stays below measured completed-job
compute. Failed, cancelled and timed-out jobs contribute no modeled saving.
Only a polling step that does nothing but wait is sized. A step that also runs
other commands, before, after or inside the loop, keeps its finding with the
runner-minute saving unsized.

**Fix recipe (safest first)**:

1. Check the awaited run identity, required check name, and current failure and
   cancellation rules. Keep verifying the exact commit that will merge.
2. Start the same follow-up work from a trusted `workflow_run` or `check_run`
   completion. Pin it to the intended repository, workflow, event and head SHA.
   Keep the same verification, failure semantics, and trust boundary. Avoid
   adding a second runner job or changing which commit can merge. A run started
   by `workflow_run` or `check_run` reports its checks on the default branch, not
   on the pull request head. If the waiting job is a required check, have the
   handoff report a commit status for the same head SHA before removing it.
3. If an event handoff is impractical, skip launching the waiting job unless
   follow-up work is needed. Stop waiting at a failed or cancelled upstream run
   rather than riding the timeout. If a poll is unavoidable, use the smallest
   runner that still meets the requirements.

**Validation**: Compare representative successful, failed and cancelled runs
before and after the change. Confirm the required check appears and validates
the same SHA. Compare runner-minutes separately from merge wait.

```json report-defaults-contract
{
  "run-polling-waiter": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt117_run_polling_waiter.py:DOMINANT_WAIT_SHARE": 0.5,
      "detectors/opt117_run_polling_waiter.py:MIN_MEASURED_RUNS": 3,
      "detectors/opt117_run_polling_waiter.py:MAX_FAILURE_JOB_PROBES": 4
    }
  }
}
```

---

### OPT125 — Default branch re-runs what the merge queue already passed

<!-- METADATA
pattern: OPT125
impact: MEDIUM
class: data-driven
detector: queue-tested-default-branch-runs
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: drop-queue-tested-main-rerun
title_template: "Default branch re-runs what the merge queue already passed"
-->

**TL;DR**: A merge queue tests the exact commit that lands on the default
branch. When the same workflow also runs on `push` to that branch, it tests the
same commit a second time, after the merge, and pays for it twice.

**Detection heuristic**: The workflow runs on both `merge_group` and `push`.
Pair each finished default-branch run with a passing queue run of the same
workflow and the same commit. At least five runs must pair up
(`MIN_REPEATED_RUNS`), and every default-branch run in the window must have its
pair. One commit that landed without a passing queue run means the
default-branch run may be the only test of that commit, so nothing is reported.
Only pairs that ran the workflow file as it is now count: runs from before its
last change are left out, and nothing is reported when the audit cannot tell.
A queue with a readable, non-empty bypass list and release-like workflows are
also left alone.

Then compare the jobs of up to eight pairs (`MAX_COMPARED_RUNS`). A job counts
as repeated only when the queue run passed it and ran every step the
default-branch run executed. Deployment, release and publish jobs stay, and so
does every job they wait on.

**Reported without a saving**: The finding still appears, says what to confirm
and claims no runner minutes for:

- a queue whose bypass list could not be read (GitHub shows it only to people
  who can edit the ruleset);
- a job that may save a cache. A cache saved in the queue sits on a temporary
  branch that pull requests cannot restore, so the default-branch run may be what
  fills it ([OPT96](#opt96--cache-never-saved-on-the-default-branch));
- a job that uses an action or reusable workflow the audit did not read;
- a job whose steps read the event or branch name, in a command or in an `if`
  condition (two steps with one name can run different tests per event);
- a job that an unconfirmed job waits on, since it stays if that job stays;
- a workflow that another workflow waits for through `workflow_run`.

**Fix recipe (safest first)**:

1. Confirm the merge queue is required and nobody can bypass it.
2. Look for anything that reads the default-branch run: deployments, releases,
   status badges, commit status checks, coverage baselines and artifacts.
3. If the run fills a cache, keep a small job on `push` that only installs and
   saves that cache.
4. Remove the `push` trigger for the default branch, or skip only the repeated
   jobs on that event when other jobs in the workflow must stay.
5. Leave the queue run complete.

**Guardrail**: The queue run becomes the only full test of what lands. Never
narrow it to changed files while the default-branch run is gone. If the queue is
turned off or made optional, restore the default-branch run in the same change.
Suites that find flaky tests by running often lose one run per merge.

**Sizing**: The merge wait does not change, because these runs start after the
merge. The saving is the repeated jobs' own mean runner minutes per
default-branch run, multiplied by the workflow's default-branch push runs in the
last 30 days. An unreadable count leaves the saving unsized. When this pattern
credits a saving, [OPT107](#opt107--default-branch-full-ci-runs-too-often-to-stay-current)
(batching the same runs) is not reported for that workflow.

**Risk**: **LOW** when the queue is required and the queue run is complete.

```json report-defaults-contract
{
  "queue-tested-main-rerun": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt125_queue_tested_main_rerun.py:MIN_REPEATED_RUNS": 5,
      "detectors/opt125_queue_tested_main_rerun.py:MAX_COMPARED_RUNS": 8
    }
  }
}
```

---

### OPT126 — Active Actions workflows on a personal fork can consume compute

<!-- METADATA
pattern: OPT126
impact: MEDIUM
class: data-driven
detector: personal-fork-actions
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: scope-actions-on-a-personal-fork
title_template: "Active Actions workflows on a personal fork can consume compute"
-->

#### Detection

The repository is a personally owned fork, the repository Actions
permissions read confirms Actions are enabled, and the workflow is active.
Inspect its YAML for a schedule, a literal push branch absent from the fork's
readable branch list, a macOS, Windows or larger-runner job, or a deploy, release
or publish job with an environment or secret reference. A workflow with any of
these signals gets an uncredited configuration finding. Disabled or unreadable
Actions settings do not produce a finding.

#### Fix recipe

Confirm what the fork owner uses. Consider disabling Actions on
the fork until CI is needed, disabling specific unwanted workflows, or
narrowing their triggers. Before turning CI on, review inherited triggers (and
Dependabot schedules), runner matrices, secrets and environments. Keep needed
checks and ask the owner before changing settings. Never copy secrets from the
parent to make an inherited deployment run.

#### Sizing

When available, use this fork's own completed job timings and
30-day workflow volume from the runner-minute cost spine. Value known hosted
SKUs at GitHub list rates for the repository visibility, before plan minutes
and discounts. Unknown runners or visibility stay minutes-only.

When the workflow has no run history, a daily UTC schedule and a fully
resolved standard GitHub-hosted job set can bound scheduled usage. The model
assumes every scheduled run in 30 days starts all configured legs and each
takes its entire configured timeout (or GitHub's default). It excludes
reruns, pushes, and other triggers. Unknown schedules, runner or matrix
expressions, and reusable jobs without readable bounds stay unsized. Both
observed and modeled exposure stay outside savings totals until the fork owner
confirms which workflows or jobs are unnecessary.

---

## Category 8: Release Workflow

---

### OPT41 — `TURBO_FORCE: true` Disabling All Caching

<!-- METADATA
pattern: OPT41
impact: HIGH
class: static
detector: regex
match: "TURBO_FORCE:\s*[\"']?true"
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: turbo-force-true-disabling-all-caching
title_template: "`TURBO_FORCE: true` Disabling All Caching"
-->

**Anti-pattern**: Setting `TURBO_FORCE: true` in release workflows, which forces all tasks to re-execute and ignores both local and remote cache.

**Detection heuristic**:

```bash
grep -rn 'TURBO_FORCE' .github/workflows/
```

**Fix**: Remove `TURBO_FORCE: true` unless there's a documented reason for it. If freshness is needed, invalidate specific caches instead.

---

---

### OPT42 — `TURBO_CACHE: remote:rw` in Release

<!-- METADATA
pattern: OPT42
impact: HIGH
class: static
detector: regex
match: "TURBO_CACHE:\s*[\"']?remote:rw"
wf_name_filter: "(release|publish|deploy)"
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: turbo-cache-remote-rw-in-release
title_template: "`TURBO_CACHE: remote:rw` in Release"
-->

**Anti-pattern**: Same as OPT3 but specifically in release workflows.

**Detection heuristic**:

```bash
grep -rn 'TURBO_CACHE' .github/workflows/release*
```

**Fix**: Remove `TURBO_CACHE` or set to `local:rw,remote:rw`.

**Real-world example (better-auth)**: release.yml still has `TURBO_CACHE: remote:rw` (PR #7950 only fixed ci.yml).

---

---

### OPT124 — Adjacent build invocations differ only by target

<!-- METADATA
pattern: OPT124
impact: MEDIUM
class: static
detector: adjacent-release-build-targets
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: batch-matching-release-build-targets
title_template: "Adjacent build invocations differ only by target"
-->

**Detection:** Two or more adjacent literal build steps in the same job, or a
single `&&` chain, select distinct targets using the same tool, options, shell
and effective working directory (a step's own value, else the job's or the
workflow's `defaults.run`). Look for Cargo binary or package selectors, Go
package arguments with a matching output directory and unique default binary
names on a runner and `GOOS` known not to be Windows, and literal .NET project
paths. Leave the candidate unclassified when the commands
use shell substitutions, different environments or conditions, custom
output names, or flags whose effects are unknown.

**Fix recipe:** Preserve the original targets, build options, output layout
and failure behavior. Batch repeated `cargo build --release --bin <name>`
calls by repeating `--bin` on one invocation. Do the same for repeated
`-p`. When the selected binaries or packages belong to different workspace
members, check Cargo feature unification first: one invocation resolves the
features of every selected package together. For Go mains with unique default names, pass the same package list
to `go build -o dist/` so the tool still writes executables to a directory.
For .NET, use a solution containing exactly the intended projects and build
configuration. `dotnet build` takes one project or solution path.

**Sizing:** Keep both savings uncredited until a paired run builds and
verifies the same artifacts with the same toolchain and cache condition. The
paired experiment harness is tracked in #603.

**References:** [Cargo build options: repeatable `--bin` and `-p`](https://doc.rust-lang.org/cargo/commands/cargo-build.html),
[Go 1.27 build output rules](https://pkg.go.dev/cmd/go#hdr-Compile_packages_and_dependencies),
[.NET 6 SDK and later build command](https://learn.microsoft.com/en-us/dotnet/core/tools/dotnet-build).

**Relations:** OPT85 covers repeated startup inside a step and can use runtime
evidence to size a ceiling. Here the workflow shows adjacent build invocations
with compatible arguments, but timing is unavailable from the static scan.

---

### OPT43 — Excessive Queue Time

<!-- METADATA
pattern: OPT43
impact: MEDIUM
class: data-driven
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: excessive-queue-time
title_template: "Excessive Queue Time"
-->

**Anti-pattern**: Jobs spending significant time in queue before a runner picks them up, indicating runner pool saturation or overly restrictive concurrency groups.

**Detection heuristic**:

- Compute the queue per job across recent runs as **runnable time → job `started_at`**. An entry (un-gated) job is runnable at the **run `created_at`** (the trigger). A `needs:`-gated job is runnable when its **last needed upstream job completes** (the latest `completed_at` among its `needs:` jobs in the same run) — measuring it from the trigger would count the upstream jobs' run time as queue and double-count the upstream job's own long-pole fix. A gated sample whose upstream completion is not in the sampled run is excluded, never credited; skipped jobs are not measured.
- Use **percentile-based baselines by trigger type** (PR runs typically queue differently than release/schedule runs)
- Flag P90 queue time >60s for PR jobs, >120s for release jobs
- Group queue and work by the jobs API's runner labels. Each workflow run contributes
  at most one observation per label, using that run's maximum when several jobs use
  the same label; report queue p50/p95 and work p50 for each label. A job cancelled
  before runner pickup contributes runnable-to-cancelled time as a censored lower
  bound, reported separately from exact queue percentiles.

**Fix**: Depends on root cause — if runner pool saturation: increase runner pool or use larger runners. If concurrency group: relax the group, or cancel superseded runs — but take the **scoped** predicate from [OPT45](#opt45--missing-concurrency-groups) / [OPT46](#opt46--superseded-runs-not-cancelled-missing-concurrency-or-cancel-in-progress-false). **Never a bare `cancel-in-progress: true`**: it kills in-flight runs on the default branch and on release tags (a half-finished deploy/publish/migration), and it must never be reachable from a PR whose head branch is itself the default branch.

When the affected label's queue p50 is materially above another label already in
the repository, name both measured labels and investigate their capacity difference.
With only one useful label, say the comparison is unavailable. The table is
descriptive: OPT81 owns same-job runner-speed comparisons, and queue wait alone is
not evidence that reducing jobs or shards would help.

---

**Mostly idle but still waiting?** See OPT97, Queue Caused by a One-at-a-Time Resource: a shared lock, emulator or single slot can keep jobs waiting while the runner is mostly idle. Identify that resource before adding machines.

---

### OPT97 — Queue Caused by a One-at-a-Time Resource

<!-- METADATA
pattern: OPT97
impact: MEDIUM
class: data-driven
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: single-slot-queue
title_template: "Queue Caused by a One-at-a-Time Resource"
-->

**TL;DR**: When queue time grows with competing jobs but execution time stays
flat, investigate a shared slot before adding faster machines.

**Anti-pattern**: A global concurrency group, unique runner label, emulator,
device or shared database admits one job at a time while other work waits.
This is a capacity finding. The sampled intervals do not measure utilization
or prove which hinted resource causes the wait.

**Detection heuristic**: Per job and exact runner-label set, require at least
15 samples, median runnable-to-start queue of at least 60 seconds and P90 of
at least 300 seconds. An entry job under a workflow-level global group is timed
from the run's creation (first attempt only): GitHub creates that run's jobs only
when the group frees. Evaluate only a self-hosted label set or a population
with a resource hint below. An unlabeled custom runner group counts only when
one runner name serves two or more sampled jobs (every GitHub-hosted job, larger
sizes included, gets a fresh machine) and that name is not a job label or the
group's name; GitHub's hosted name or image labels, or missing, unique or mixed
runner metadata, withhold the finding. On
hosted runners an account's concurrent-job limit raises queue and in-flight
work together, so that queue stays with OPT43.
In-flight counts come from one bounded read of every run, any status, created
in the population's window (three hours before its first sample to its last):
at most 3 run-list pages, then job lists only for runs whose workflow could use
the same runners or group, at most 60. A newest-success sample sees a small
fraction of competing jobs, so it is never used for the count. A failed or
capped read gives "check this: competition not measured", never a finding. At
each job's runnable time, count jobs already in flight with the same label set
or the same global group. Require Spearman rank correlation of queue versus
in-flight count at least 0.6 and absolute run-time correlation below 0.3.
Constant execution times have zero correlation. Exclude skipped jobs,
incomplete intervals and upstream `needs:` execution. Fewer than 15 samples is
disclosed as "too few samples" only when the queue already meets the
thresholds on a pool OPT97 evaluates. Sampled jobs matching no single YAML job (reusable-workflow
children, ambiguous names) are counted per workflow in Data sources.

**Resource hints**: A global concurrency group: the string form or a `group`
with `cancel-in-progress` false or omitted (GitHub's default), whose key does
not reference the ref, head ref, PR number, commit SHA or run id. A job-level
group replaces the workflow-level one; `${{ github.workflow }}` alone is global
within its workflow. A label on exactly one repo-level runner when the
repository's complete runner list is readable (organization runners are not
visible, else unknown). A consistent custom runner group with a persistent
runner reused across sampled jobs, as above. Android-emulator runner actions, `xcrun simctl` or
`adb`. Matching ports or database names in job-local service containers do not
establish a shared resource. Correlation is evidence to investigate, not proof
of causation.

**Fix**, in order:

1. Move the one-at-a-time step into its own job so unrelated work can run.
2. Add slots: per-job database names, per-run emulators, or a group keyed per PR.
3. Only then consider adding machines.

**Guardrail**: Keep a real one-at-a-time limit where correctness needs one,
such as deployment to one environment. Narrow its scope instead of removing it.
Inspect the workflow's history and intent before changing policy.

**Sizing**: Median queue above a baseline: the P10 runnable queue of the
repository's other sampled jobs, never the population being evaluated. With no
other jobs, no wall-clock credit. Only an established merge-gating job is
credited. Cap each sampled reduction against all same-run job completion times,
including queue; an independent later-finishing job removes the credit.
Incomplete completion data receives no credit. The existing workflow and
cross-workflow floors then apply. Waiting itself is not execution, so narrowing
the group or adding capacity claims no runner-minute saving. Moving the step to
its own job is different: it repeats job checkout and setup, so under `--bmf`
that option carries a signed added runner-minute cost, or a true unsized reason
when the added setup was not measured.

**Relations**: Replaces the same workflow's same-job OPT43 finding; a finding
naming other jobs, or another workflow's, is kept. The merge also accepts
OPT44, but no OPT44 detector exists, so only OPT43 merges today. A rise in
execution time with contention, a hosted pool without a hint, or an unmeasured
competition does not fire OPT97; OPT43 remains.

---

### OPT44 — Concurrency Group Too Restrictive

<!-- METADATA
pattern: OPT44
impact: MEDIUM
class: static
detector: yaml-path
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: concurrency-group-too-restrictive
title_template: "Concurrency Group Too Restrictive"
-->

**Anti-pattern**: Concurrency groups that are too narrow, causing jobs to queue or get cancelled unnecessarily.

**Detection heuristic**:

```bash
grep -rn 'concurrency:' .github/workflows/ -A 3
# Check group key granularity
```

**Fix**: Use broader groups (e.g., per-workflow per-branch instead of per-job per-branch).

---

---

### OPT45 — Missing Concurrency Groups

<!-- METADATA
pattern: OPT45
impact: HIGH
class: static
detector: yaml-path-absent
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: missing-concurrency-groups
title_template: "Missing Concurrency Groups"
-->

**TL;DR**: Nothing cancels superseded runs, so a branch can have several runs of the same workflow going at once after each push — whether the runs come from `pull_request` or from `push`.

**Anti-pattern**: No concurrency group on a `pull_request`- **or** `push`-triggered workflow, allowing multiple runs for the same branch to pile up.

**Detection heuristic**:

```bash
# Flag workflows triggered by pull_request OR push that declare no
# `concurrency:` block (top-level or per-job).
```

**Fix**: Add a concurrency group and scope the *cancellation* with an expression — a bare `cancel-in-progress: true` also cancels in-flight runs on `main` and on release tags, killing a half-finished deploy, publish, or migration. The detector fires on `push`-triggered workflows too, so the recipe must be safe on them:

```yaml
concurrency:
  group: ${{ github.workflow }}-${{ (github.ref == format('refs/heads/{0}', github.event.repository.default_branch) || startsWith(github.ref, 'refs/tags/')) && github.run_id || format('{0}/{1}', github.event.pull_request.head.repo.full_name || github.repository, github.head_ref || github.ref_name) }}
  cancel-in-progress: >-
    ${{ github.event_name == 'pull_request'
    && github.head_ref != github.event.repository.default_branch }}
```

`cancel-in-progress` accepts an expression, so the predicate is re-evaluated per event: `push`, `merge_group`, `schedule`, and tag builds all evaluate to `false`, so none of them is cancelled; only superseded PR runs are cancelled.

**Why default-branch and tag runs are keyed on `github.run_id`.** By default (`queue: single`), GitHub keeps at most one running and one pending run in a concurrency group. If a third run joins while one is running and another is pending, the new run replaces the older pending run even when `cancel-in-progress` is false. A group shared by every push to the default branch would therefore drop the middle of three quick merges, and a scheduled run on the default branch could replace a waiting push run. Giving each default-branch and tag run its own `run_id` group means every one of them runs; this is the same combined key as OPT46.

**The group key and the cancel predicate pull against each other — this is the whole design tension, state it before you touch either.** On every other branch the key pairs the repository identity (`pull_request.head.repo.full_name` on a PR, `github.repository` on a push) with the short branch name (`head_ref` on a PR, `ref_name` on a push). For an in-repository branch those values match across the `push` and `pull_request` events, which preserves the push+PR double-trigger dedup (OPT47). For a fork, the head repository differs: two contributors can both use GitHub's common `patch-1` branch name without sharing a concurrency group and cancelling one another. `github.head_ref` alone is therefore unsafe on repositories that accept fork contributions. Writing `github.head_ref || github.ref` would instead produce different branch strings for the same in-repository branch, so those runs would never share a group and that saving would be zero.

GitHub decides cancellation from the **incoming** run's `cancel-in-progress`, and it cancels every in-progress run in the group *regardless of their settings*. The repository-qualified key prevents a fork PR from colliding with an upstream push merely because their branches share a name. The `&& github.head_ref != github.event.repository.default_branch` term still protects in-repository back-merge PRs whose head is the default branch. `github.event.repository.default_branch` is present on **both** the `push` and the `pull_request` payloads, so it needs no per-repo substitution. If pushes to another long-lived branch (`release/1.x`, `develop`) must never be cancelled, add an explicit `&& github.head_ref != '<branch>'` term per branch (a general protected-branch set-membership test is not expressible in a substitution-free one-liner).

**Routing (mechanical — check the trigger set the finding's evidence line reports)**: if the workflow has **no `pull_request` trigger** (the detector also fires on `push` alone), `${{ github.event_name == 'pull_request' }}` is never true, the block cancels nothing, and the runner-minute saving is **zero**. In that case copy OPT46's **widened** block: it combines the same group key, including `github.run_id` for default-branch and tag runs, with a predicate that cancels superseded feature-branch pushes.

**Folded-scalar discipline**: keep the `>-` continuation line at the **same indent** as `${{` (as above) so YAML folds it into one space-joined line; a more-indented line keeps its newline, and an expression carrying a literal newline is not a documented expression — see OPT46's note below for why a mis-folded predicate degrades to a truthy *string* and cancels on **every** event. Equivalently, write the predicate on one line.

---

---

### OPT46 — Superseded Runs Not Cancelled (Missing Concurrency or `cancel-in-progress: false`)

<!-- METADATA
pattern: OPT46
impact: MEDIUM
class: data-driven
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: superseded-runs-not-cancelled-missing-concurrency-or-cancel-
title_template: "Superseded Runs Not Cancelled (Missing Concurrency or `cancel-in-progress: false`)"
-->

**Anti-pattern**: A workflow that triggers on `push` (or `pull_request`) for branches where developers commonly push multiple times in quick succession, but the workflow either (a) has **no top-level `concurrency:` block at all**, or (b) has a concurrency group with `cancel-in-progress: false`. In either case, every superseded push run continues to occupy a runner — wasting the entire wall-clock duration of the run for the obsolete commit.

This pattern has three flavors around the same supersession mechanism:

- **Flavor A — no concurrency block**: workflow triggers on `push` (often with `branches-ignore: [main]` or similar) but has no `concurrency:` block. Common because authors use `concurrency:` for `pull_request` workflows but forget that `push` workflows on branches need it just as much.
- **Flavor B — `cancel-in-progress: false`**: concurrency group is set but explicitly does not cancel. Stale runs aren't cancelled when a new push arrives.
- **Flavor C — aggregate runs after cancellation**: cancellation is already on,
  but an aggregate job uses `if: always()` only to evaluate dependency results.
  The superseded run still allocates a runner for that aggregate after its useful
  jobs have been cancelled.

**Detection heuristic**:

1. **Structural scan** — for every workflow file in `.github/workflows/`:

   ```bash
   # Workflows that trigger on push without a top-level concurrency block
   for f in .github/workflows/*.yml; do
     if yq '.on' "$f" | grep -q 'push' && ! yq '.concurrency' "$f" | grep -q 'group'; then
       echo "$f: push trigger without concurrency"
     fi
   done

   # Workflows with concurrency but cancel-in-progress: false
   grep -rn 'cancel-in-progress: *false' .github/workflows/
   ```

   When cancellation is enabled, also find `if: always()` jobs that `needs:`
   other checks and whose executable steps do nothing except inspect
   `needs.<job>.result`, `needs.*.result` or `toJSON(needs)`. Fail closed on an
   opaque helper, ordinary action, or any build, test, cleanup or deployment
   command: it is not proven to be an aggregate. Report it only when a complete
   required-check read shows the aggregate is not a required status check; stay
   quiet when it is required, when its check name is templated or carries a
   matrix suffix, or when the read is partial or unreadable.

2. **Quantify wasted compute** — a structural match alone is not enough, and neither is "a branch had ≥2 runs" (sequential commits on a long-lived / default branch each test a distinct commit and were never superseded — cancelling them saves nothing). Measure the runs that ACTUALLY RACED:
   - List runs (all statuses) via `gh api repos/{owner}/{repo}/actions/workflows/{wf}/runs?created=<30d-window>`; group by `head_branch`; within each branch, count a run as **superseded** iff a later-created run **started before it finished** (timestamp overlap of `run_started_at`…`updated_at`). Sequential, non-overlapping runs count 0.

3. **Bounded savings estimate** — size the **cancellable remainder**, not the whole run, and report a range:
   - **Lower (credited)**: `cancel-in-progress` cancels a superseded run the moment its successor **starts**, so only the compute it would have burned AFTER that moment is reclaimable — the *remainder*. For each superseded run *i*, `remainder_i = end_i − (earliest later start < end_i)`; credit `mean-per-run compute × Σ(remainder_i / duration_i)` over the superseded runs. Compute spent *before* supersession is spent either way, so charging a run superseded 30s before its natural finish its whole cost over-states the reclaimable amount (the gap grows the later runs get superseded). Per-second compute is unknowable (a run's jobs run in parallel), so this pro-rates the **mean** per-run compute by each run's wall-clock remainder fraction — say so in the basis note.
   - **Upper**: the naive `Σ(runs - 1)` over multi-run branches priced at the **whole** run (the loose bound if every non-final run were wasted end-to-end). The old "overlap-confirmed × whole-run" figure is now **neither** bound — the whole-run price only survives as this upper bound.
   Per-run compute is the **mean** job-minutes of the sampled successful runs (needs ≥3 timed runs to be stable). Extrapolate the sampled count to the 30-day volume by `monthly_volume / sampled_n` in **both** directions (a low-frequency workflow's recent slice spans >30 days and must scale down); compute the remainder ratio on the sampled window and apply it before scaling. Skip dormant workflows (`monthly_volume` 0); a run missing either timestamp contributes nothing and is disclosed as a skip. Report as a range; the superseded attribution is **inference** (the API marks no run "cancelled-by-concurrency").

**Fix**: Add a top-level concurrency block, and make the *cancellation* conditional — **never** a bare `cancel-in-progress: true`. This pattern fires on workflows that trigger on `push`, and a bare `true` cancels the in-flight run on `main` or on a release tag the moment the next commit lands — a deploy, a publish, or a migration killed halfway. `cancel-in-progress` accepts an expression ([workflow syntax: `concurrency`](https://docs.github.com/en/actions/reference/workflow-syntax-for-github-actions#concurrency)), so scope it to the events where a superseded run is genuinely worthless.

**Flavor C fix — cancellation-aware aggregate (non-required checks only)**:
when the aggregate is not a required status check, use
`if: ${{ !cancelled() }}` on it and leave its step-level result check
unchanged: the job still runs when a dependency ends `failure`, `cancelled` or
`skipped`, so the check still rejects every result it rejects today. Test both
halves independently: an
ordinary failed dependency still makes the aggregate fail, while cancellation
of the whole superseded run leaves the aggregate without a runner. A required
aggregate, or one whose required status cannot be read, keeps `if: always()`.
A job skipped by its `if:` reports success, and a skipped required check does
not block merging, so on a required aggregate `!cancelled()` would let a head
run cancelled without a replacement (a manual cancel, or a concurrency group
shared with another event) pass with nothing validated. The runner time of a
seconds-long aggregate on cancelled runs is the price of a cancelled head run
never passing. Runner-minute effect is a **saving**: that aggregate job's
compute on cancelled runs. Leave it unsized until matched cancelled runs show
that the runner was allocated and measure its compute; do not infer a number
from the YAML.

**Default (PR-scoped)** — correct whenever the racing runs are PR runs.
The PR-scoped predicate enables cancellation only on incoming pull requests.

```yaml
concurrency:
  group: ${{ github.workflow }}-${{ (github.ref == format('refs/heads/{0}', github.event.repository.default_branch) || startsWith(github.ref, 'refs/tags/')) && github.run_id || format('{0}/{1}', github.event.pull_request.head.repo.full_name || github.repository, github.head_ref || github.ref_name) }}
  cancel-in-progress: >-
    ${{ github.event_name == 'pull_request'
    && github.head_ref != github.event.repository.default_branch }}
```

`push`, `merge_group`, `schedule`, and tag builds set `cancel-in-progress` to `false`. `merge_group` needs no separate carve-out here — cancelling a queued merge-group run can eject the PR from the merge queue, and this predicate already excludes it.

**A non-cancelled group does not preserve every pending run.** By default
(`queue: single`), GitHub keeps at most one running and one pending run in a
concurrency group. If a third run
joins while one is running and another is pending, the new run replaces the
older pending run even when `cancel-in-progress` is false. Both blocks use the
same combined group: default-branch and tag runs select their unique `github.run_id`
so they cannot replace one another; feature-branch push and PR runs share a
repository-qualified branch key for cancellation and OPT47 dedup.

If a dedicated default-branch workflow needs serial validation, use a shared
group with `queue: max` and `cancel-in-progress: false`. GitHub allows up to
100 pending runs and processes them in the order they start waiting. Keep this
queue separate from feature-branch cancellation: `queue: max` cannot be
combined with a `cancel-in-progress` value of `true`.

Do not add `github.event_name` to this group when the same workflow handles
both events: adding `github.event_name` to a `push` + `pull_request` workflow
splits one branch into separate event groups,
so the OPT47 push+PR duplicate runs can no longer supersede or cancel one
another. Both blocks deliberately omit it. If every event truly must be
independent, adding the event name is an explicit trade: it preserves those
event-specific runs but gives up OPT47 dedup.

**The tension you must not "simplify" away.** The branch key pairs the repository identity (`pull_request.head.repo.full_name` on a PR, `github.repository` on a push) with the short branch name (`head_ref` on a PR, `ref_name` on a push). An in-repository branch still lands its `push` and `pull_request` runs in the same group, preserving OPT47 dedup. Forks stay separate, so two contributors' same-named `patch-1` branches cannot cancel each other. `github.head_ref` alone is unsafe on a repository that accepts fork contributions. Writing `github.head_ref || github.ref` instead yields two different branch strings for one in-repository branch, so those runs never share a group and that saving is zero.

Cancellation is decided by the **incoming** run's `cancel-in-progress`, and it kills every in-progress run in the group *regardless of their settings*. Repository qualification removes the fork-name collision. The `&& github.head_ref != github.event.repository.default_branch` term still protects an in-repository back-merge PR whose head branch is the default branch. `github.event.repository.default_branch` is present on **both** the `push` and the `pull_request` payloads (and on `pull_request` it is the base/upstream repo's default branch), so it needs no per-repo substitution. If pushes to another long-lived branch (`release/1.x`, `develop`, `production`) must never be cancelled, add an explicit `&& github.head_ref != '<branch>'` term per branch, exactly as the widened form's release-branch note below prescribes for `github.ref`.

**Widened (Flavor A — waste is on feature-branch pushes)** — a `push`-triggered workflow (e.g. `branches-ignore: [main]`) gets *zero* benefit from the PR-scoped predicate, because it never sees a `pull_request` event. The widened predicate also enables cancellation on feature-branch pushes.

```yaml
concurrency:
  group: ${{ github.workflow }}-${{ (github.ref == format('refs/heads/{0}', github.event.repository.default_branch) || startsWith(github.ref, 'refs/tags/')) && github.run_id || format('{0}/{1}', github.event.pull_request.head.repo.full_name || github.repository, github.head_ref || github.ref_name) }}
  cancel-in-progress: >-
    ${{ github.event_name != 'merge_group'
    && github.ref != format('refs/heads/{0}', github.event.repository.default_branch)
    && github.head_ref != github.event.repository.default_branch
    && !startsWith(github.ref, 'refs/tags/') }}
```

Substitution-free by construction — `format()` is available anywhere expressions are, and `github.event.repository.default_branch` is on every one of these payloads, so a repo whose default branch is `master` or `develop` copy-pastes this **unchanged**. (Do **not** hardcode `'refs/heads/main'`: on such a repo the term never matches, and the block degenerates to `cancel-in-progress: true` on its own default branch — the original bug, restored.)

Two terms that look redundant and are not:
- `github.event_name != 'merge_group'` — a merge-group run's `github.ref` is a `gh-readonly-queue/...` ref, so the branch and tag terms alone would **not** exclude it, and cancelling it can eject the PR from the queue.
- `github.head_ref != github.event.repository.default_branch` — if this workflow ever also sees `pull_request` events, a PR's `github.ref` is `refs/pull/N/merge`, which passes the branch test and the tag test. That is the same fork-PR-from-`main` hole described above; this term is its guard here.

If the repo also protects long-lived **release** branches that must never be cancelled, add an explicit term (e.g. `&& !startsWith(github.ref, 'refs/heads/release/')`). That term stops cancellation only: those pushes still share one group, where a newer pending run replaces an older one, so also add the branch to the group's `github.run_id` selector by appending `|| startsWith(github.ref, 'refs/heads/release/')` right after its `startsWith(github.ref, 'refs/tags/')` test. `github.ref_protected` looks like a shortcut for that, but it is unreliable in **both** directions and this catalog does not recommend it: an *unprotected* default branch reads `false` (→ it gets cancelled — the bug), and repo **rulesets** increasingly target `~ALL` branches, which makes `ref_protected` `true` on ordinary feature branches (→ the predicate never fires and the saving is **zero**).

Keep the continuation lines at the **same indent** as `${{` (as above). YAML folds a `>-` block into one space-joined line only for lines at the base indent; a *more-indented* line keeps its newline, and an expression carrying literal newlines relies on undocumented lexer behavior — if it were ever read as a plain string, a non-empty string is truthy and the workflow would cancel on **every** event, which is exactly the failure this recipe exists to prevent. (`>-` also chomps the trailing newline; `|` / `>` would leave one, and `"false\n"` is truthy.) Equivalently, write the whole predicate on one line.

**When NOT to cancel at all**: release/deploy/publish workflows where partial completion is unsafe (artifacts uploaded, tags pushed, deployments in flight). Keep `cancel-in-progress: false` (or no concurrency) for those — the wasted-compute cost is justified. The scanner already suppresses OPT45/OPT46 on release-like workflows, but confirm it against the workflow's actual jobs before shipping.

**Real-world example (2026-05)**: a `Pre-merge` workflow triggered on `push` with `branches-ignore: [main]` and had no top-level concurrency block. 62% of branches had ≥2 runs in a 30-day window. Adding the **widened** block above (this is a Flavor A / push-triggered case) saved an estimated 70-125 min/mo of runner compute.

**Public evidence**: [OpenClaw Crabbox pull request #2286](https://github.com/openclaw/crabbox/pull/2286)
cancelled pull-request runs on a newer push while keeping main runs per commit.
[OpenClaw Crabbox pull request #2868](https://github.com/openclaw/crabbox/pull/2868)
replaced `if: always()` on result-aggregating jobs with `if: !cancelled()`; on a
superseded run, all old work was cancelled and the aggregate jobs acquired no
runner.

**Tier-2 render note**: When the detector can prove overlap from real run timestamps, OPT46 is eligible for the first-class runner-minute section only if the finding is stamped `sizing_basis=measured` and carries a `tier2_neutrality` certificate. Modeled or uncertified instances, including the static Flavor C candidate before matched cancelled-run measurement, stay in the residual "Also noticed" appendix.

---

---

<!-- Alias anchor: findings files stamped before the GFM anchor fix link this older slug; keep it so those deep links still land. -->
<a id="opt47--redundant-push-pull_request-double-trigger"></a>

### OPT47 — Redundant push + pull_request Double-Trigger

<!-- METADATA
pattern: OPT47
impact: MEDIUM
class: data-driven
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: redundant-push-pull_request-double-trigger
title_template: "Redundant push + pull_request Double-Trigger"
-->

**Anti-pattern**: A workflow triggers on **both** `push` and `pull_request`, and the `push` trigger is **not restricted to the default branch**. Every commit on a PR branch then runs the workflow **twice** — once for the `push` event and once for the `pull_request` event — building the same `head_sha` on two runners. The `pull_request` run is the one that gates the merge; the `push` run is redundant compute.

Not a finding on structure alone — a repo may legitimately want push builds. It requires **measured** duplication.

**Detection heuristic**:

1. **Structural scan** — the workflow's `on:` includes both `pull_request` and a `push` whose `branches:` filter is absent (or lists branches beyond the default). A `push` scoped to `branches: [main]` does **not** double-fire on PR branches and is excluded.
2. **Positive instance evidence** — in the run history (all statuses, last 30 days), find commits where the **same `head_sha`** produced both a `pull_request`-family run and a `push` run **on a non-default branch**. Only non-default-branch pushes count: a push on the default branch sharing a PR sha is a post-merge (rebase/FF) validation run, which the fix keeps — counting it would be a false saving.
3. **Bounded savings** — size the redundant (`push`-event) runs' compute: `count(duplicated commits) × mean-per-run job-minutes`, extrapolated to the 30-day volume. Report the sample size (`n` runs) and the duplicated fraction.

**Fix**: Add a `branches:` filter to the `push:` trigger so push builds only run where you actually want them (typically the default branch); PRs continue to run via `pull_request`:

```yaml
on:
  push:
    branches: [main]
  pull_request:
```

**GUARDRAILS before removing push:**
1. **Confirm which check the merge requires.** If branch protection requires the **push**-triggered check (not the `pull_request` one), filtering push out leaves the required check unsatisfied and blocks merges. Verify the required status check is the `pull_request` run first. (This is why ci-speedup emits OPT47 as a measured bill finding but does **not** yet certify it wall-clock-neutral.)
2. **Confirm the push run has no SIDE EFFECT the PR run lacks.** A per-commit preview deploy, a sha-tagged image/artifact, or a cache warm makes the push run **not redundant** — filtering it would break that. The run list can't see side effects, so ci-speedup carves out release/deploy/publish-named workflows and warns; you must verify the rest.

**Tier-2 render note**: OPT47 remains a measured residual bill finding until its required-check and side-effect neutrality can be certified. Do not promote it to the neutral runner-minute section by pattern alone.

**When NOT to apply**: workflows that intentionally build both a branch's push and its PRs for different purposes (e.g. push publishes a preview, PR runs tests) — the two runs aren't redundant.

---

---

<!-- Alias anchor: findings files stamped before the GFM anchor fix link this older slug; keep it so those deep links still land. -->
<a id="opt48--high-job-level-failure-rate--15--over-30d-"></a>

### OPT48 — High Job-Level Failure Rate (>15% over 30d)

<!-- METADATA
pattern: OPT48
impact: MEDIUM
class: data-driven
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: high-job-level-failure-rate-15-over-30d
title_template: "High Job-Level Failure Rate (>15% over 30d)"
-->

**TL;DR**: This workflow fails a large share of the time. If those are real bugs/flakes they waste CI; if it's a deliberate policy gate, the failures are it working as intended.

**Anti-pattern**: A job's `failures / (failures + successes)` rate stays above 15% over a 30-day window. Each failed run wastes the full job duration (the runner still paid for its wall clock) AND usually blocks the PR until retried — doubling or tripling the effective time cost. Distinct from OPT46 (superseded-run cancellations): a _failure_ is a hard error, a _cancel_ is a deliberate stop.

Root causes typically fall in a few buckets:

- **Live external dependency variance** — tests hit real LLM/cloud APIs whose latency/output drifts; no recorder/replay harness.
- **Timing-sensitive tests** — `page.waitForTimeout` or fixed `setTimeout` values picked for median machines; tail runs exceed them.
- **Resource contention** — multiple heavy jobs share a runner pool; one OOMs or times out.
- **Flaky third-party services** — rate-limits, intermittent 5xx, eventual consistency.

**Detection heuristic**:

- For each workflow/job in the workflow's `runs?status=...` totals from `gh api repos/{owner}/{repo}/actions/workflows/{wf}/runs?per_page=1&status=...`, compute `failure / (failure + success)`
- Flag when rate > 15% AND `(failure + success) > 100` (ignore low-volume jobs)
- Cross-reference job duration: high-failure-rate × long-P50 = highest cost; investigate those first
- For each flagged job, investigate root cause: read the job's primary test invocation + its config (vitest.config.ts, jest.config.js, playwright.config.ts) and look for sleeps, tight timeouts, or missing retry/replay wiring

**Fix**: Depends on root cause. For live-LLM variance: install a recorder/replay plugin (Mastra's llmRecorderPlugin, similar in other stacks). For timing-sensitive tests: replace waitForTimeout with event-driven waits, raise timeouts, add targeted retries via vitest's `retry`/playwright's `expect.poll`. For resource contention: increase runner concurrency caps or shard the job. For flaky services: add exponential-backoff retries for specific API calls with a sensible ceiling.

**Quarantine flaky tests**: Move a test that fails then passes on the same commit into a quarantined set that still runs but does not gate the merge. Every quarantine entry has an owner and an expiry date. An expired entry fails CI, so quarantine cannot become a graveyard. Count quarantined tests in that job's report.

**Quarantine guardrail**: Never quarantine a test whose failures also appear on the default branch with a product-class cause. Investigate the cause first; quarantine is for confirmed flakes, not product failures.

**Real-world example (mastra golden 2026-04-09)**: E2E Tests `E2E kitchen-sink` at 22.5% failure rate (644 failures / 2,864 triggered over 30d), P50=457s. Every failure wastes ~457s × 644 ≈ 4,904 min/mo. Memory Tests `test` at 23.8% failure rate (634/2,660), P50=212s → 2,240 min/mo. Fix: wire in Mastra's `llmRecorderPlugin` for replay mode in CI, bump vitest `testTimeout` / `hookTimeout`, and gate live-API runs to nightly instead of PR.

---

### OPT98 — The Merge Queue Re-proves What Is Already Proven

<!-- METADATA
pattern: OPT98
impact: MEDIUM
class: data-driven
detector: actions-merge-queue-reproving
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: merge-queue-reproving
title_template: "The Merge Queue Re-proves What Is Already Proven"
-->

**TL;DR**: High PR volume makes repeated full validation expensive: a strict
up-to-date rule repeatedly invalidates PR checks, or the merge queue runs the
same full suite already run on the PR.

**Anti-pattern**: Independent agent-authored PRs invalidate each other's base,
or repeat identical work when assembled into the merged result.

**Detection heuristic**:

- **Strict rule at high volume:** reuse the classic required-status-check and
  active, default-branch ruleset responses. The rule is on when any source says
  so; it is off only when classic protection was read (a non-admin cannot read
  it, so a ruleset saying off is not enough). Require no merge queue: no
  merge-queue ruleset, no `merge_group` trigger and no cached `merge_group` run.
  Require at least 30 merged PRs/day: one REST search counts merges on the
  rule's branch in the 30 complete UTC days before the pin. Measure the
  rebase-churn share from at most 30 of the newest merged PRs' timelines: a
  two-parent commit (the base merged in) or a head force-push (a rebase, or an
  amend). Run pages cannot answer this; GitHub empties a run's PR list once the
  PR merges. An unread share says "not measured", never 0%. Unreadable rules,
  incomplete searches and an unparseable date pin withhold this case and say why
  in data sources.
- **Full suite in the queue:** a workflow triggered by both `pull_request` and
  `merge_group` runs the same jobs on both, with no affected-only scoping (the
  OPT70 signals: `nx affected`, `turbo --filter=...[`, `--affected`, `--changed`,
  `--onlyChanged`, a changed-files action) and no build or remote cache
  (`actions/cache` beyond dependency directories, Turbo/Nx Cloud tokens,
  `--remote_cache`, `--build-cache`, sccache). Expressions that don't select
  work (names, concurrency, runner labels, secrets, matrix values) don't count.
  Event-dependent conditions, commands, inputs or matrices, reusable workflows
  and unread local actions make the scope unknown; each such workflow is named
  in data sources. Package scripts and third-party actions are not read, so the
  measured ratio is the second proof: at least 15 successful first-attempt runs
  of each event, and a merge-group median from 0.8 to 1.5 times the PR median
  (run start to completion update in the cached run pages). Above 1.5 the queue
  is doing different work and is reported as such, not as re-proving. The
  finding names the workflow and its jobs.

**Fix recipe**:

1. Replace the high-volume up-to-date rule with a merge queue.
2. In the queue, scope work to what the queued change affects relative to the
   queue's base, following [OPT70](#opt70--scope-the-buildtest-to-only-what-changed).
3. Reuse build and test caches main writes; PRs and queue entries read only.
   Follow [OPT74](#opt74--trust-boundary-forced-cold-work-producerconsumer-split).
4. Use content-addressed remote caches to avoid re-proving an identical tree
   that main already proved green.

**Guardrail**: Keep every required check on the merged result. Scoping work
is allowed; dropping required checks is not. A changed-set resolution error
must run the full suite. Shared inputs must bypass scoping. Compare scoped and
full results in parallel before rollout and preserve one full run as the safety
net. A full merge-queue run that every change must pass counts as this safety net.
Otherwise, and always when the queue run itself is scoped, keep a full run on the
default branch. Never scope both: [OPT125](#opt125--default-branch-re-runs-what-the-merge-queue-already-passed)
covers dropping the default-branch run when the queue run stays full.

**Sizing**: Neither case receives wall-clock or runner-minute credit. Rebase
churn is observed, and the queue and PR medians are measured; the affected-only
counterfactual is not modeled.

---

## Category 10: Timing Anomalies

---

### OPT121 — Test process stays open after its final summary

<!-- METADATA
pattern: OPT121
impact: MEDIUM
class: data-driven
detector: test-exit-tail
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,**/conftest.py,**/*.test.*"
fix_strategy: confirm-and-remove-unused-test-exporter
title_template: "Test process stays open after its final summary"
-->

**Detection:** Compare the final native pytest, Vitest or Jest summary
timestamp with the Jobs API completion timestamp for the same drilled test
step. Report the gap when it is at least five seconds and ten percent of the
step. Hold back when the summary or any log line's timestamp is unreadable,
the output was replayed from cache, or the step shows unrelated work after the
summary. Runner and package-manager footers such as Jest's `Ran all test
suites.` are not work. An exporter connection failure, retry or timeout in the
tail points to a possible cause. Without that warning a single summary leaves
the cause unclassified, and several separate summaries in one step withhold the
finding. Static exporter configuration supports a cause and never sizes the
gap. A tail without a warning is withheld when the workflow or job already sets
a test-time disable: `OTEL_SDK_DISABLED=true`, `OTEL_TRACES_EXPORTER=none`,
`DD_TRACE_ENABLED=false` or an empty `SENTRY_DSN`.

**Sizing:** Quote both timestamps and the measured gap in this capture.
Leave merge-wait and runner-minute savings uncredited until a benchmark
isolates the cost. The gap is per captured step. It does not measure the sum
of wait across its processes, workers or shards.

**Options, from lowest to higher risk:**

1. Check the test setup for OpenTelemetry, Datadog or Sentry and read the
   exporter warnings. Check whether the collector is available in CI.
2. If tests do not use the exporter, disable it in the test environment or
   configure a no-op exporter. Check the SDK's own settings, such as
   `OTEL_SDK_DISABLED=true` or `OTEL_TRACES_EXPORTER=none`.
3. Keep an in-memory exporter for tests that check tracing behavior.
   Compare the same revision and runner before and after, with identical
   collected and passed test counts and assertions. Verify that the measured
   post-summary gap shrinks.

**Evidence:** [How we made our CI 3x faster](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster)
reports that a tracing library held each test process open about ten seconds
at exit while looking for a collector. The fix disabled its telemetry writer
in tests.

```json report-defaults-contract
{
  "test-exit-tail-minimum": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt121_test_exit_tail.py:MIN_TAIL_S": 5.0,
      "detectors/opt121_test_exit_tail.py:MIN_TAIL_SHARE": 0.10
    }
  }
}
```

---

### OPT127 — Tests reach localhost over IPv6 before an IPv4-only service

<!-- METADATA
pattern: OPT127
impact: MEDIUM
class: data-driven
detector: localhost-ipv6-fallback
risk: LOW
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,**/*.env*,**/*.config.*"
fix_strategy: align-loopback-address
title_template: "Tests reach localhost over IPv6 before an IPv4-only service"
-->

**TL;DR:** On Node 17 and later, and on some other runtimes, `localhost` can
resolve to the IPv6 address `::1` first. A service listening only on
`127.0.0.1` then refuses or times out that first attempt before the client
falls back to IPv4. Repeated across many connections, or waiting out a
timeout each time, this adds time to the test step and can look like flaky
connection errors.

**Detection:** Read the captured log of a drilled test step that passed.
Report it when the step logs a refused or timed-out connection to `::1` on a
port, in the shapes Node (`connect ECONNREFUSED ::1:<port>`,
`connect ETIMEDOUT ::1:<port>`), Go (`dial tcp [::1]:<port>: connect:
connection refused`) and libpq (`(::1), port <port> failed: Connection
refused`) print, and a later line in the same step reaches `127.0.0.1` on the
same port without an error. Each shape needs an error code and a port next to
the address, so test output that only names `::1`, such as an IPv6 parsing
assertion, never matches. Hold back when the step failed, when the IPv4
attempt on that port also failed, when the only IPv4 line comes before the
refusal or is a server announcing the address it listens on, when a line has
no readable timestamp to place it in the step, or when any test task's output
in the log was replayed from cache. A workflow, job or step environment
value that names `localhost` is quoted beside the log evidence. It never
produces the finding on its own.

**Sizing:** Quote the number of IPv6 failures, the ports, and the timestamps
of the first failure and the first IPv4 connection. Credit no merge-wait or
runner-minute saving: the log shows the fallback, not how long each attempt
cost against an IPv4-only run.

**Options, from lowest to higher risk:**

1. Confirm the stall first. On the same commit and runner, time the affected
   tests with the client pointed at `localhost` and again at `127.0.0.1`,
   with identical collected and passed test counts. If the timing does not
   differ, stop.
2. Make the client and the server agree on the loopback address. The service
   can listen on both `127.0.0.1` and `::1`, or the client can use an
   explicit address in its test configuration. Pick the one that fits how the
   service is started in CI and on developer machines.
3. Keep the tests' connection retries and timeouts as they are. Shortening
   them hides the mismatch rather than removing it.

---

### OPT100 — Infrastructure Faults Fail the Whole Run

<!-- METADATA
pattern: OPT100
impact: MEDIUM
class: data-driven
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: infra-fault-retries
title_template: "Infrastructure Faults Fail the Whole Run"
-->

**TL;DR**: Infrastructure failures can make an otherwise valid change pay for another complete CI attempt. Classify the first failing step before considering a bounded retry.

**Anti-pattern**: A lost runner, exhausted memory, crashed browser, or install/fetch network fault fails a merge-gating job and causes the whole workflow to run again.

**Detection heuristic**:

- Inspect only the first failed step of each sampled failed job: its timestamped lines up to one second past the step's whole-second end, stopping at that step's own runner exit line. A failed job with no failed step (a lost runner) is read from its check-run failure annotations instead of a log. Descriptive signatures live in `blocking_path.py`: lost runner or reclaimed spot machine, out of memory (the runner's own exit code 137 line, never a 137 or `Killed` printed by a test), browser crash (crash wording only; an ordinary test timeout that closes the page does not count), and network (connection errors, or a 502/503 beside HTTP wording, only in install, fetch or "Set up job" steps that do not also name test work). Assertion diagnostics never count. Missing logs or step timing do not imply a class.
- Emit when at least five failures match and they represent at least 20% of the job's sampled failures. The denominator includes failures with unreadable logs, and the evidence states how many were unreadable. When no finding fires and the unread logs could have changed that, OPT100 is reported as not evaluated. A readable required-check set must establish that the job gates merge.
- Show counts by class. A runner receiving at least five and 80% of the matched failures is named for investigation when its labels explicitly identify it as self-hosted.
- Retry compute comes only from the next sampled attempt of the same run, with exactly one failed job in the preceding attempt, and counts only jobs that ran in that attempt and ran again; a job skipped behind the failure would have run anyway. Ambiguous multi-failure retries receive no credit. Each attempt counts once; OPT64 does not claim runs already claimed here.
- A same-run, same-commit fail-then-pass without an infrastructure signature adds a pointer to OPT48's quarantine recipe, not another finding.

**Fix recipe**:

1. Investigate the first failing step with `sling`. For confirmed infrastructure classes only, evaluate a maximum of two attempts and short backoff at the step boundary. A retry wrapper or the tool's own bounded retry may help; never retry test assertions indiscriminately.
2. When failures cluster on one unhealthy self-hosted machine, stop routing work to that machine while degraded.
3. Quarantine confirmed flakes using OPT48's owner, expiry and default-branch guardrails.

**Guardrail**: A retry must not hide a product failure. Retry only classified infrastructure faults, preserve required checks, and count every retry so a rising failure rate remains visible.

**Sizing**: Runner-minutes retain the observed subsequent-attempt compute and separately scale the monthly credit by all-status monthly volume divided by sampled run count, matching the report's existing monthly contract. Wall-clock is median observed retry delay multiplied by the job's infrastructure failure rate, subject to the existing workflow and cross-workflow floors. Missing retries imply zero measured savings, not estimated retries. OPT48 retains the general reliability signal without savings; OPT100 isolates the infrastructure share. OPT64 covers repeated attempts outside the claimed infrastructure runs.

---

### OPT49 — Slow Setup Step

<!-- METADATA
pattern: OPT49
impact: MEDIUM
class: data-driven
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: step-duration-outlier
title_template: "Slow or High-Variance Step"
-->

> **⚠️ CUT — NOT auto-emitted.** This pattern's detector is retained for
> reference but is **not dispatched** by `collect_runs.py`. "A setup step takes
> >60s" inferred the root cause (*uncached*) from the duration alone, never
> proving a cold/missing cache the way the cache family (OPT3/5/8/9, `--with-logs`)
> does — so it was the "a step is slow" observation the admission gate forbids,
> with a one-size "add a cache" fix mis-applied across heterogeneous steps (a 61s
> `Checkout` is a git fetch, not uncached deps). The **verified** slow-setup
> signal is now carried by the cache family (which proves the cache is cold from
> the log) and by **OPT73** (a shared setup step across the cluster, sized
> honestly). The body below is historical reference only.

**TL;DR**: A setup step (checkout/install) consistently takes over a minute — usually an uncached dependency fetch that caching would shrink.

**Anti-pattern**: This is NOT "a step takes a while" — a long step is an observation, not a defect. It fires on one of two *specific, root-causable* conditions, measured across sampled runs of the **same** step:

1. **Slow setup step** — a *setup* step (checkout / install / cache-restore / toolchain) whose **median** duration stays above 60s. Setup is pure overhead before any test/build work; a consistently slow setup is an uncached / unpinned / un-mirrored dependency fetch. The remedy is a caching/pinning change, and the saving is the setup time above a warm-cache floor.
2. **High run-to-run variance** — a step whose duration swings widely *across runs of the same job* (stddev/mean > 0.5). This is a **reliability** signal, not a fixed cost: the step is fast on most runs and slow on a tail (flaky external API, cold/missing cache on some runners, resource contention, a retry). The evidence shows the run-to-run distribution (P50 vs P95 vs max) so you can see how far the tail is from the typical run — that spread IS the finding. The realizable saving is the *tail excess* (how much the slow runs inflate the average), realized only on the tail, never the full stddev and never more than the job's own slice of the critical path.

**Detection heuristic**:

- For each step, compute median / mean / stddev / P95 across sampled runs.
- Flag a *setup* step with median > 60s (case 1), or any step with stddev/mean > 0.5 and mean > 10s (case 2).
- Size against the critical path: credit wall-clock only when the step's job is on the long pole, and cap at the long-pole headroom (a step in a sub-floor job is runner-minute only).

**Fix recipe**: For a slow **setup** step, cache and pin it — `actions/cache` keyed on the lockfile (or `setup-node`/`setup-python` `cache:`), pin action and toolchain versions, and use a mirror/CDN for large downloads; the warm-cache run is the floor. For a **high-variance** step, this is an *investigation*, not a one-line edit — open the linked slowest runs (the P95/max samples), compare a slow run against a fast one step-by-step, and fix the specific cause: record/replay or retry a flaky external call, warm the cache that missed on the slow runs, raise runner size if it's contention, or split a step that intermittently does extra work. The honest saving is the tail you remove, not the whole step.

**Wall-clock vs runner-minutes**: A variance finding is a reliability lever first. Its wall-clock saving is the tail-inflation (mean − median), capped at the critical-path headroom — it must never be sized as if the full stddev is reclaimed on every run, and never exceed the run's critical path.

---

---

### OPT50 — Post Steps Taking Too Long

<!-- METADATA
pattern: OPT50
impact: MEDIUM
class: data-driven
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: post-steps-taking-too-long
title_template: "Post Steps Taking Too Long"
-->

**Anti-pattern**: GitHub Actions "Post" steps (cache save, cleanup) taking excessive time, often due to large cache uploads.

**Detection heuristic**:

- Look for "Post" steps in timing data with duration >30s
- Check cache sizes being uploaded

**Fix**: Reduce cache scope, exclude unnecessary files, or use more granular cache keys.

---

---

### OPT51 — Install-to-Test Ratio >50%

<!-- METADATA
pattern: OPT51
impact: MEDIUM
class: data-driven
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: install-to-test-ratio-50
title_template: "Install-to-Test Ratio >50%"
-->

> **⚠️ CUT — NOT auto-emitted.** This pattern's detector is retained for
> reference but is **not dispatched** by `collect_runs.py` — same flaw as OPT49.
> A high setup/total *ratio* is an OBSERVATION, not a verified lever: the
> detector credited `med_total * (med_ratio - 0.3)` as savings (assuming setup
> is reducible to 30% of the job) without ever proving the setup *is* reducible.
> A high ratio is just as often STRUCTURAL — a peer-dependency validator, a
> docs-lint, or a Docker/Playwright job is mostly install by nature and can't be
> cached away — so it sized large runner-min figures onto unrealizable savings,
> exactly the "a job is slow" observation the admission gate forbids. The
> **verified** setup signal is now carried by the cache family (proves a cold
> cache from the log), by **OPT73** (a shared setup step across the cluster,
> sized honestly), and by the artifact-handoff patterns (a concrete, realizable
> lever). The body below is historical reference only.

**TL;DR**: A job spends more time setting up (checkout + install) than actually running tests or building.

**Anti-pattern**: More than half of a job's runtime is spent on setup/install steps rather than actual test/lint/build work. Indicates caching problems or excessive setup.

**Detection heuristic**:

- Classify each step as "setup" (checkout, install, cache restore, Docker startup) or "work" (test, lint, build, type-check)
- Compute ratio: setup_time / total_time
- Flag if >50%

**Fix**: Improve caching, use artifact handoff from a setup job, or consolidate setup into a composite action.

---

### OPT81 — The Same Job Is Measurably Faster on Another Runner

<!-- METADATA
pattern: OPT81
impact: MEDIUM
class: data-driven
detector: actions-job-runner-class-comparison
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: same-job-faster-on-another-runner
title_template: "The Same Job Is Measurably Faster on Another Runner"
-->

> **Disclosure on comparisons without a verified price.** The publisher of this skill sells CI runners. This finding compares your own runs on runner classes you already use (A1), or names a class of lever and asks you to benchmark before believing any number (A2); it never prices a runner.

**TL;DR**: Your own run history already shows one job running on two kinds of runner, and it is clearly faster on one of them (A1), or shows two explicit sizes of one class completing the same work within 5% so an ordinary route can be downsized. Or, when nothing cheaper is left for a slow compute job on a standard runner, the report names a different or larger runner class as the last lever it can name and asks you to benchmark it (A2).

**Anti-pattern**: A job that sets the merge wait runs on a runner class slower than one the repository already uses for the same job, or a compute-bound long pole has no cheaper lever left and nobody has measured it on a different or larger runner class.

**Two halves, kept apart.**

**A1 — measured, from runs the repository already made.** The same job (same display name, same workflow) ran on two runner **classes** inside the sample window. Detection heuristic, every clause read from the jobs API, nothing inferred:

1. Runner labels are classified by two small named tables in `collect_runs.py`. `_OPT81_RUNNER_CLASSES` gives the class, operating system and size tier: **standard GitHub-hosted** (`ubuntu-latest`, `ubuntu-24.04`, `windows-2022`, `macos-14`, …), **GitHub-hosted slim** (`ubuntu-slim`), **larger GitHub-hosted size** (Linux and Windows larger-runner names are chosen by the organisation that creates the runner; the table recognises the naming GitHub's docs use, such as `ubuntu-24.04-16core` and `windows-2022-16core`; macOS larger sizes are GitHub-defined labels such as `macos-14-xlarge`; the tier is the core count, `large` or `xlarge`), and **StarSling** (`starsling-ubuntu-24.04`, `starsling-ubuntu-24.04-8`, …; the tier is a trailing size after the image). `_OPT81_RUNNER_ARCH` gives the processor architecture: an `-arm` label is ARM; on macOS, plain `macos-14` and later (and `macos-latest`) and the `-xlarge` sizes are Apple silicon (ARM), while `macos-13` and earlier, `-intel` images and the `-large` sizes are Intel; everything else is x86. The macOS rules are derived from GitHub's image names and apply only to labels that start with `macos-`: a StarSling macOS label is treated as x86 until the product documents otherwise. A label the tables cannot classify (a self-hosted or custom label) is excluded from the comparison and counted, never guessed.
2. At least **8 successful samples on each** of the two labels (`_OPT81_MIN_SAMPLES_PER_LABEL`). Exactly two labels qualify; three or more is held back.
3. The two labels are **different classes or size tiers on the same operating system and the same processor architecture**. Two sizes of one vendor (`ubuntu-latest-4-cores` vs `ubuntu-latest-16-cores`, `ubuntu-slim` vs `ubuntu-latest`, `starsling-ubuntu-24.04` vs `starsling-ubuntu-24.04-8`) are compared. Two classes on different image versions (`ubuntu-22.04` vs `ubuntu-24.04-16core`) are compared too, and part of such a gap can be the image rather than the runner. Two operating systems, two architectures (`ubuntu-24.04-arm` vs `ubuntu-latest-8-cores`, or `macos-14` vs `macos-14-large`: the gap would measure ARM against x86), or two image versions of one class (`ubuntu-22.04` vs `ubuntu-24.04`) are not this lever: counted as a verdict, not listed.
4. The two populations ran **at the same time**: either both labels run in the same runs (a runner matrix: at least half of the smaller population's runs also ran the other label), or the two labels' run-time ranges overlap (each label's first run is no later than the other's last). Two separate periods are a `runs-on` switch, where code changed in between could explain the gap, and are held back.
5. Both populations **executed the same step list** (step names in order, skipped steps excluded). A job that skips steps on one label is not the same job, and is held back.
6. `p50(slow) − p50(fast) ≥ max(30s, 25% of p50(slow))` (`_OPT81_MIN_GAP_S`, `_OPT81_MIN_GAP_FRAC`).

Credit: the measured gap counts as wall-clock **only** when the job is its workflow's long pole, the two labels are not a runner matrix (a matrix runs both legs in every run; the slower leg sets the wait, and the finding states the gap without crediting it), and the job ran on the slower label **strictly more often** than on the faster one, counted on the same successful runs compared (an exact tie is not dominant), and the slower label is the one the long pole's median is measured on (the label the job runs on most across every run and outcome, unclassifiable labels included). When another label sets that median (a self-hosted label, or failed runs on the faster label), moving the slower label's runs does not move the wait: the gap is stated and the credit is held, counted as `slow_label_is_not_the_poles_population`. It is pre-capped at the workflow's critical-path headroom and then passes through the same cross-workflow cascade as every other credited saving. **Runner-minutes are never credited**: the finding says "unknown: a different runner class bills differently and this audit carries no rate table". The evidence shows both distributions and their sample counts, and `tests/verify_report.py` re-derives every number from the stamped per-run rows (label, duration, step-list hash): both medians, both counts, the class decision, the step-list equality, the gap and the floor.

**A1 downsize extension — measured, same class, image and platform.** When two labels name two explicit core counts of one runner class and one image, on the same operating system and architecture, five successful interleaved samples per size execute the identical step list, and their medians are within 5% in either direction, OPT81 reports that the smaller runner is about as fast. The finding reads "same speed on a smaller runner size: about the same runner-minutes, billed at the smaller size's lower rate". It credits no merge-wait reduction and no wall-clock or runner-minute saving. Its runner-minute and cost effect reads "runner-cost saving: unsized (ci-speedup does not price runners; the smaller size bills at a lower per-minute rate)", and the report's group heading carries the same unsized reason. The evidence names both sample counts and both medians. A route whose job or workflow name says it is pinned, frozen, a compatibility leg, legacy, or a release, publish or deploy path is not a downsize candidate (`downsize_pinned_or_compatibility_route`). A size matrix, where both sizes run in every run, is not one either (`downsize_runner_matrix`): dropping a leg removes a configured run. The safest recipe changes only ordinary routes and retains those routes; the rollout verifies identical work, memory headroom, reliability and latency. Evidence: openclaw/openclaw#195768, paired samples of one job on two runner sizes, the smaller within a few percent of wall-clock.

**A2 — advisory, the lever of last resort.** No number anywhere: no wall-clock, no runner-minutes, no estimate. It fires only when all of the following hold:

1. The job is the long pole of a pull-request workflow and a pole of the measured merge-gating critical path.
2. Its dominant step is compute (`build` or `test` by the shared step classifier), and the step's name does not say it waits, sleeps, polls or moves bytes.
3. It runs on a **standard** GitHub-hosted label (checked after 1 and 2). Any other label (a larger or slim size, StarSling, a custom or self-hosted label) is left alone: a verdict, counted and not listed.
4. **No cheaper lever already addresses it**: no scope, de-trigger, cache-warm, shared-step, trust-boundary cold-work or per-file test-isolation finding (OPT70, OPT71, OPT72, OPT73, OPT74, OPT78) is on the job; no finding credits wall-clock on it at half its median or more (A2's own rule; pre-start and advisory findings aside); no sharding finding (OPT24); no net-negative cache of 30s or more (OPT79); and, at render time, no log-level leaf matched the drilled pole. A matched leaf turns the advisory into a one-line "held back" note. So does a pole whose log was not read, and an advisory whose pole is not one of the long poles the report renders: the log-level check cannot run, so the advisory fails closed. A full A2 card states that no log-level lever matched the pole's log, and `tests/verify_report.py` requires that line. Two uncredited levers do not suppress it by being present, and both render first: the generic decompose lever (OPT75), and running the pole's independent steps side by side (OPT83), which needs a benchmark before any saving is known, so the reader sees both. An OPT75 credit of half the median or more does suppress it, like any credited finding.
5. The job did not run on two or more runner labels in the sample (A1 reports on those).
6. The report does not already suggest a StarSling trial for the job. That suggestion has its own rule and card, and no last-resort condition: a slow build or test job on a standard x64 Ubuntu label gets it beside its other fixes (`references/starsling-trial.md`). A2 then stays quiet, counted as `a2_starsling_trial_is_suggested`.

The finding stamps `cheaper_levers_checked` — what was examined and why none applied — and the card shows it, rendered literally (each lever, the patterns it examined, and its outcome), so the reader sees what was checked and what was not. It renders inside the pole's section, after the pole's own prompt and any OPT75 decomposition, never in the headline or any total.

**Fix recipe (A1)**: Find out why some runs of the job use the slower label — a fork pull request, an event or a matrix condition can select it on purpose (runner labels other than the standard ones are often unavailable to fork pull requests). If nothing requires it, move the job to the faster label it already uses, keeping every step it runs today. Check the cost with whoever pays for CI. Use the published rates only for verified GitHub-hosted SKUs.

**Fix recipe (A2)** — at most two options, and nothing else (the second only where StarSling has a runner for the job: x64 Ubuntu, in an organization's repository):

1. **A larger GitHub-hosted runner (same vendor).** An organisation admin creates the larger runner first (this needs a paid GitHub plan, and larger runners are billed per minute even where standard runners are free; on macOS the larger sizes are GitHub-defined labels such as `macos-14-xlarge`). Then change only the job's `runs-on` to that runner's name on a branch and benchmark there. A runner name the organisation chooses cannot be classified by size by this audit unless it follows GitHub's `<image>-<N>core(s)` naming.
2. **StarSling runners.** The benchmark can only be run after installing the StarSling GitHub app on the repository; the audit has no StarSling measurement for this job.

Benchmark required either way: run the job on the candidate runner beside its current label for several runs on a branch, compare the medians, and switch only if the measured result says so.

**Capacity before you move**: Runners in your own cloud account have account-level limits: instance quotas, IP limits and available capacity. Check those limits before peak traffic, and keep the hosted fallback explicit. When a limit is hit, jobs can spill back to the hosted fallback at peak demand, when that fallback can be most expensive. Confirm the fallback policy and capacity with the account owner before switching.

**Guardrail**: keep every step the job runs today; the comparison is meaningless if the work changes. Never buy the speed-up by verifying less. A different runner class bills differently: confirm the cost before switching.

**Withheld, not silent**: every gate is tallied per audit, on the findings document (`opt81_withheld_by_gate`). A candidate the audit measured and could not decide — an unclassifiable label, too few samples on two labels, three or more qualifying labels, two labels that ran in different periods, differing step lists, or a pole whose step timings could not be read — is listed under `opt81_withheld_candidates` and stated in plain English on the report's `runner class: held back` row.

**Pricing:** A measured A1 move between known GitHub billing SKUs can carry
a separate cost estimate from its completed sampled jobs. Price each job
after rounding its billed minutes. Compare both posted rates and state the
maximum billed minutes on the new runner that would break even. Price is
unavailable when the labels cannot be tied to those SKUs or visibility
cannot be established. A2 and unpriced downsize advice stay uncredited.
Do not switch where the measured move would exceed the report budget
without asking the repository owner. OPT66 refers to the retired
published-rate ceiling.

---

## Category 11: Stack-Specific

> The patterns below apply only when the repo uses the listed tools.
> Skip the entire category if the repo's stack doesn't match.

---

<!-- Alias anchor: findings files stamped before the GFM anchor fix link this older slug; keep it so those deep links still land. -->
<a id="opt52--turbo-tasks-missing-outputs-in-turbo-json"></a>

### OPT52 — Turbo Tasks Missing `outputs` in turbo.json

<!-- METADATA
pattern: OPT52
impact: MEDIUM
class: static
detector: repo-file-check
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: turbo-tasks-missing-outputs-in-turbo-json
title_template: "Turbo Tasks Missing `outputs` in turbo.json"
-->

**TL;DR**: A Turbo task declares no outputs, so Turbo can never cache its result — it re-runs in full every time.

**Anti-pattern**: Turbo tasks without `outputs` configured in `turbo.json`, meaning Turbo can't effectively cache the task results.

**Detection heuristic**:

```bash
# Parse turbo.json and check each task for outputs
cat turbo.json | jq '.tasks // .pipeline | to_entries[] | select(.value.outputs == null or (.value.outputs | length == 0)) | .key'
```

**Fix**: Add appropriate `outputs` globs to each task in `turbo.json`.

---

---

### OPT53 — Unstable Env Vars Invalidating Turbo Cache

<!-- METADATA
pattern: OPT53
impact: MEDIUM
class: static
detector: repo-file-check
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: unstable-env-vars-invalidating-turbo-cache
title_template: "Unstable Env Vars Invalidating Turbo Cache"
-->

**Anti-pattern**: Environment variables that change between runs (timestamps, build numbers) included in Turbo's env hash, causing cache misses.

**Detection heuristic**:

```bash
# Check turbo.json for globalEnv and task-level env
cat turbo.json | jq '.globalEnv, (.tasks // .pipeline | .[].env)'
# Flag known-unstable vars: GITHUB_RUN_ID, GITHUB_RUN_NUMBER, BUILD_NUMBER
```

**Fix**: Remove unstable env vars from Turbo's env configuration, or use `globalPassThroughEnv` for vars that should be available but not affect caching.

---

---

### OPT54 — Full-Repo `pnpm -r` Where Package Filters Are Possible

<!-- METADATA
pattern: OPT54
impact: MEDIUM
class: static
detector: yaml-path
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: full-repo-pnpm-r-where-package-filters-are-possible
title_template: "Full-Repo `pnpm -r` Where Package Filters Are Possible"
-->

**Anti-pattern**: Running `pnpm -r <command>` across all packages when only a subset needs the command.

**Detection heuristic**:

```bash
grep -rn 'pnpm -r\|pnpm --recursive\|pnpm run -r' .github/workflows/
```

**Fix**: Use `pnpm --filter <package>` or Turbo's `--filter` to scope commands to relevant packages.

---

---

### OPT55 — vitest Running in Watch/Dev Mode in CI

<!-- METADATA
pattern: OPT55
impact: MEDIUM
class: static
detector: regex
match: "vitest\s+(watch\b|.*--watch)"
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: vitest-running-in-watch-dev-mode-in-ci
title_template: "vitest Running in Watch/Dev Mode in CI"
-->

**Anti-pattern**: vitest running in watch mode in CI, which never terminates naturally.

**Detection heuristic**:

```bash
# Check for vitest without --run flag or with --watch
grep -rn 'vitest' .github/workflows/ | grep -v '\-\-run'
```

**Fix**: Always use `vitest --run` in CI, or set `CI=true` (vitest auto-detects CI and disables watch mode).

---

---

### OPT56 — Playwright Traces/Videos Uploaded Unconditionally

<!-- METADATA
pattern: OPT56
impact: MEDIUM
class: static
detector: yaml-path
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: playwright-traces-videos-uploaded-unconditionally
title_template: "Playwright Traces/Videos Uploaded Unconditionally"
-->

**Anti-pattern**: Playwright configured to always capture traces and videos, even for passing tests. This adds storage and upload time.

**Detection heuristic**:

```bash
# Check playwright config for trace/video settings
grep -rn 'trace:\|video:' playwright.config.*
# Flag if set to 'on' instead of 'on-first-retry' or 'retain-on-failure'
```

**Fix**: Set `trace: 'on-first-retry'` and `video: 'retain-on-failure'` in Playwright config.

---

---

### OPT57 — Missing `timeout-minutes` on Known-Flaky Integration Jobs

<!-- METADATA
pattern: OPT57
impact: MEDIUM
class: data-driven
detector: actions-timeout-default-burn
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: missing-timeout-minutes-on-known-flaky-integration-jobs
title_template: "Missing `timeout-minutes` on Known-Flaky Integration Jobs"
-->

**Anti-pattern**: Integration test jobs without `timeout-minutes`, which default to 360 minutes (6 hours). A hung test can block a runner for hours.

**Detection heuristic**:

1. Parse workflow jobs and use missing `timeout-minutes` only as a structural
   precondition. Candidate workflows come from the scanned workflow graph, not
   from existing findings only.
2. From all-status failed/timed-out workflow runs, find matching jobs whose
   sampled duration reached at least 95% of GitHub's 360 minute default timeout
   and ended no more than 15 minutes after it. A longer failed span was not a
   default-timeout kill (the job was waiting, e.g. on a deployment approval that
   expires after 30 days), so an explicit timeout could not cut it. Only the 360
   minute default is GitHub's, and it applies on GitHub-hosted and self-hosted
   runners alike (the 5-day self-hosted limit caps an explicit timeout, not the
   default); the 95% floor and the 15-minute grace are this detector's own
   tolerances.
3. Require at least three successful timed samples for the same workflow job,
   compute p99, and recommend `timeout-minutes` above
   `max(p99 + 10m, p99 * 1.5, 15m)`, rounded up to minutes. Matrix jobs are
   withheld until the detector can prove the timeout is safe across variants.
4. Emit only if the recommendation remains materially below the 360 minute
   default. Credit only failed-run seconds above that p99-backed timeout,
   scaled by the matching event-scoped all-status workflow volume.

**Fix**: Add `timeout-minutes` to the measured flaky/hung job using the detector's
p99-backed recommendation, then re-run the workflow. Do not apply a blanket
15-30 minute timeout to jobs whose legitimate successful p99 is higher.

**Tier-2 render note**: OPT57 promotes only with measured timeout-default burn
evidence. It stamps `wall_clock_p50_s=0`, `sizing_basis=measured`, structured
`timeout_default_burn` samples, and a detector-specific `post_completion_waste`
certificate that `verify_report.py` re-derives from the p99/default-timeout
evidence, scale, and runner-minute math. Generic missing-timeout YAML remains
reliability guidance, not a credited saving. The successful p99 basis admits
only explicitly successful jobs (`conclusion == "success"`), runtime job
matching is exact for non-matrix candidates, and job-scoped OPT57 samples
participate in Tier-2 de-overlap against whole-run eliminators.

---

---

<!-- Alias anchor: findings files stamped before the GFM anchor fix link this older slug; keep it so those deep links still land. -->
<a id="opt58--turbo-tasks-missing-inputs-in-turbo-json"></a>

### OPT58 — Turbo Tasks Missing `inputs` in turbo.json

<!-- METADATA
pattern: OPT58
impact: MEDIUM
class: static
detector: repo-file-check
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: turbo-tasks-missing-inputs-in-turbo-json
title_template: "Turbo Tasks Missing `inputs` in turbo.json"
-->

**TL;DR**: A Turbo task declares no inputs, so unrelated edits (even a README) needlessly bust its cache.

**Anti-pattern**: Turbo tasks without explicit `inputs` configured in root or package-level `turbo.json`. Without `inputs`, Turbo hashes ALL git-tracked files in the package directory, so changes to test files, READMEs, `CHANGELOG.md`, `.eslintrc`, etc. invalidate the build cache unnecessarily. This is the counterpart to OPT52 (missing `outputs`): `outputs` controls what Turbo stores, `inputs` controls what Turbo hashes to compute cache keys.

**Detection heuristic**:

```bash
# Check root turbo.json for tasks without inputs
cat /tmp/turbo.json | jq '
  .tasks // .pipeline | to_entries[] |
  select(.value.inputs == null) |
  .key
'

# Find packages without turbo.json (inheriting root defaults, no inputs override)
# Use gh API tree endpoint to list all turbo.json locations
gh api "repos/{owner}/{repo}/git/trees/HEAD?recursive=1" \
  --jq '.tree[] | select(.path | test("turbo\\.json$")) | .path'

# Count packages that LACK a turbo.json (and therefore have no inputs override)
# Compare total package count vs packages with turbo.json
```

**Fix**: Two approaches (can be combined):

1. **Exclusion-based** (simpler) — Use `$TURBO_DEFAULT$` to keep default `.gitignore`-aware behavior while excluding non-build files:

```json
{
  "extends": ["//"],
  "tasks": {
    "build": {
      "inputs": [
        "$TURBO_DEFAULT$",
        "!**/*.test.*",
        "!**/*.spec.*",
        "!**/__tests__/**",
        "!**/*.md",
        "!vitest.config.*"
      ]
    }
  }
}
```

2. **Inclusion-based** (more precise) — List only files that affect build output:

```json
{
  "extends": ["//"],
  "tasks": {
    "build": {
      "inputs": ["src/**", "tsup.config.ts", "tsconfig.json", "package.json"]
    }
  }
}
```

Note: When `inputs` is set, Turbo opts out of `.gitignore` default behavior unless `$TURBO_DEFAULT$` is included. `package.json`, `turbo.json`, and lockfiles are always considered inputs regardless of the `inputs` setting.

**Real-world example (mastra)**: PR #14432 added explicit `inputs` to 35 packages that were missing them. Without `inputs`, every README or test file change invalidated build cache across the entire monorepo.

---

---

### OPT59 — Runtime-Only Env Vars in Turbo globalEnv

<!-- METADATA
pattern: OPT59
impact: MEDIUM
class: static
detector: repo-file-check
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: runtime-only-env-vars-in-turbo-globalenv
title_template: "Runtime-Only Env Vars in Turbo globalEnv"
-->

**Anti-pattern**: Environment variables listed in Turbo's `globalEnv` or task-level `env` that are only used at runtime (read from `process.env` at execution time), not at compile time (inlined by a bundler like webpack DefinePlugin, Vite's `import.meta.env`, or Next.js automatic `NEXT_PUBLIC_*` inlining). When these vars are in `globalEnv`, changing them (e.g., rotating an API key) invalidates the cache for every task in the repo.

**Distinct from OPT53**: OPT53 covers **unstable** env vars whose values change between runs (e.g., `GITHUB_RUN_ID`, `BUILD_NUMBER`). OPT59 covers **stable but build-irrelevant** env vars — API keys and secrets that are constant across runs but don't affect compiled output. The detection heuristic is different: OPT53 matches known-unstable variable names; OPT59 requires checking whether the variable is consumed at compile time.

**Detection heuristic**:

```bash
# Extract all env vars from globalEnv AND task-level env arrays
cat /tmp/turbo.json | jq -r '
  (.globalEnv // [])[] ,
  ((.tasks // .pipeline // {}) | to_entries[] | (.value.env // [])[] )
' 2>/dev/null | sort -u | while read var; do
  # Skip known compile-time vars
  echo "$var" | grep -qE '^(NEXT_PUBLIC_|VITE_|REACT_APP_)' && continue
  # Flag API keys and secrets as likely runtime-only
  echo "$var" | grep -qiE '(API_KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|AUTH)' && \
    echo "OPT59 candidate: $var — likely runtime-only (API key pattern)"
done
```

To confirm: search the source code for compile-time usage of the variable (webpack `DefinePlugin`, Vite `define`, Next.js automatic inlining via `NEXT_PUBLIC_*` prefix). If the variable is NOT used at compile time, it belongs in `globalPassThroughEnv` (turbo v1.10+), not `globalEnv`.

**Fix**: Remove runtime-only env vars from `globalEnv`/`env`. If the var must be available to tasks at runtime but should not affect caching, use `globalPassThroughEnv` instead. Verify the var is not inlined by a bundler before removing.

**Real-world example (mastra)**: PR #14432 removed `RAPID_API_KEY` and `ANTHROPIC_API_KEY` from turbo's `globalEnv`. Both were runtime string literals — not compile-time dependencies. Secret rotation was busting the cache for 60+ packages.

---

---

### OPT60 — Turbo CI Configuration Missing

<!-- METADATA
pattern: OPT60
impact: LOW
class: static
detector: repo-file-check
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: turbo-ci-configuration-missing
title_template: "Turbo CI Configuration Missing"
-->

**TL;DR**: Turbo is missing a couple of CI-tuning settings that cut log noise and rendering overhead. Minor.

**Anti-pattern**: Turbo used in CI without CI-specific configuration flags, causing unnecessary overhead or noisy logs.

Missing settings include:

- `"ui": "stream"` (root-level) — Avoids interactive TUI rendering overhead in non-interactive CI environments. Note: `"stream"` is the default in recent Turbo versions — check via Context7 whether the project's Turbo version already defaults to stream before flagging.
- `"outputLogs": "new-only"` (**task-level**, not root-level) — Suppresses replayed cache-hit logs, reducing log noise and storage. Valid values: `full` (default), `hash-only`, `new-only`, `errors-only`, `none`. Applied per-task in the `tasks` block.
- `"futureFlags": { "affectedUsingTaskInputs": true }` (root-level) — Enables more precise `--affected` filtering using task-level `inputs` rather than package-level change detection.

**Detection heuristic**:

```bash
# Check root turbo.json for CI-relevant settings
if [ -f /tmp/turbo.json ]; then
  ui=$(cat /tmp/turbo.json | jq -r '.ui // "not set"')
  futureFlags=$(cat /tmp/turbo.json | jq -r '.futureFlags // "not set"')
  [ "$ui" = "not set" ] && echo "OPT60: turbo.json missing ui (check if Turbo version defaults to stream)"
  [ "$futureFlags" = "not set" ] && echo "OPT60: turbo.json missing futureFlags (affectedUsingTaskInputs)"

  # Check tasks for outputLogs (task-level setting, not root-level)
  cat /tmp/turbo.json | jq -r '
    .tasks // .pipeline | to_entries[] |
    select(.value.cache != false) |
    select(.value.outputLogs == null) |
    .key
  ' | while read task; do
    echo "OPT60: task '$task' missing outputLogs (defaults to full — consider new-only for CI)"
  done
fi
```

**Fix**: Add root-level settings and per-task `outputLogs`:

```json
{
  "ui": "stream",
  "futureFlags": { "affectedUsingTaskInputs": true },
  "tasks": {
    "build": {
      "outputLogs": "new-only"
    }
  }
}
```

Note: `ui` can also be set via `TURBO_UI=stream` env var in CI workflows. `outputLogs` can be overridden per-run with `--output-logs` CLI flag. Verify `futureFlags` compatibility with the project's turbo version via Context7.

**Real-world example (mastra)**: PR #14432 added `ui: "stream"` and `futureFlags` at root level, and `outputLogs: "new-only"` on the `build` task.


---

### OPT82 — Lint Builds the Whole Type Graph

<!-- METADATA
pattern: OPT82
impact: MEDIUM
class: data-driven
detector: eslint-type-aware-lint
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,eslint.config.*,.eslintrc*,package.json"
fix_strategy: lint-builds-the-whole-type-graph
title_template: "Lint Builds the Whole Type Graph"
-->

**TL;DR**: A slow lint job runs ESLint with type-aware rules switched on. Those
rules make ESLint build a TypeScript program for the files it lints, the whole
type graph, so lint can cost close to a type-check. The report names the
rules that force that cost and asks for a benchmark before any change. It
carries no saving number, and it never recommends turning rules off.

**Anti-pattern**: ESLint is normally a syntax-only tool: it parses one file and
walks its tree. A type-aware rule (`no-floating-promises`, `no-unsafe-*`,
`no-misused-promises` and the rest of the list in
`references/type-aware-lint-rules.tsv`) needs types, so the parser is configured
with `parserOptions.project` or `projectService` and builds a TypeScript program
that resolves every import of every linted file. One such rule is enough: the
program is built once for the run, for all rules, including the ones that never
look at a type.

```
before:  eslint  ->  build TS program (whole type graph)  ->  every rule, every file   (lint ~ a type-check)
after:   fast pass:  eslint, syntax-only rules, no program        (cheap, every change)
         type pass:  eslint, ONLY the type-aware rules            (whole tree, a required PR check;
                                                                   changed files only WITH a merge queue)
         merge queue (if any) / default branch: the full type-aware pass, unchanged
```

**Detection heuristic** (every gate required; on a slow lint job, every input
the read could not see is a held-back "could not tell", never a verdict):

1. A YAML job runs ESLint: `eslint` directly (including the `npx`, `pnpm exec`,
   `yarn` and `bunx` forms, and a version-pinned `eslint@8`), or
   `npm|pnpm|yarn|bun run <script>` where the script, resolved through
   `package.json` `scripts` in the step's working directory, runs ESLint. A
   LINT-NAMED step the read cannot follow is held back, never guessed, under
   its own gate: a lint-named script that is not defined there, is scoped to
   another package (`--filter`, `yarn workspace <pkg> lint`) or nests past the
   depth cap (`lint_script_unresolvable`); a `package.json` that could not be
   read (`package_json_unreadable`); a `${{ }}` expression in the command or the
   working directory (`lint_step_uses_runtime_expression`); and lint handed to
   another tool or action (`turbo`, `nx`, `lerna`, `make`, `next lint`,
   `run-p` / `npm-run-all`, a `node` script, an action step whose name or
   reference says ESLint, or a local `./` or `$/` action named lint:
   `lint_delegated_to_unread_tool`). A step that runs a linter that is not
   ESLint (golangci-lint, stylelint, biome, actionlint) is not a lint step here.
2. The job is expensive: its measured p50 is at least 60s
   (`_OPT82_MIN_LINT_P50_S`), or it is its workflow's measured long pole in a
   workflow with more than one job (a one-job workflow's only job is trivially
   its own pole and does not waive the bar).
3. Type-aware parsing is ON in the ESLint config that applies to the lint job's
   directory: the file passed with `-c` / `--config`; otherwise ESLint's mode
   first: a flat `eslint.config.*` at or above the directory means flat mode,
   where every `.eslintrc*` is ignored (unless `ESLINT_USE_FLAT_CONFIG=false`
   inline or in the step, job or workflow env) and the nearest flat config
   applies; with no flat config there, the legacy mode uses the nearest
   config at or above that directory, plus nested legacy `.eslintrc*` configs
   below it, and, when the nearest is a legacy `.eslintrc*`, its ancestors up to
   the first with `root: true` (a nearer config that sets `project: false` /
   `null` shadows the farther ones). A nested FLAT config below the directory
   applies under ESLint 10, which looks the config up from each linted file,
   and not under ESLint 9, which looks it up from the working directory. The
   `eslint` version the nearest `package.json` declares decides: below 10 the
   nested config is not counted; 10 or above, or no version readable, and the
   candidate is held back (`eslint_config_lookup_ambiguous`). ON means a literal
   `parserOptions.project` (`true`, a string or an array of strings), a
   `projectService` (`true`, an object or a string value), or a type-checked preset referenced
   as a config (`tseslint.configs.recommendedTypeChecked`,
   `plugin:@typescript-eslint/strict-type-checked`,
   `recommended-requiring-type-checking`, typescript-eslint's `configs.all`;
   the bare name in an unrelated string does not count). Each preset also
   counts in its `-type-checked-only` / `TypeCheckedOnly` form. A preset only
   turns rules on, so reading it as "the type graph is built" is an INFERENCE,
   not a read fact: a typed rule with no `parserOptions.project` /
   `projectService` makes ESLint throw, so a lint run that passes with one of
   these presets must set type-aware parsing somewhere, possibly in a file this
   read cannot see. The
   `disable-type-checked` config never counts, and `project: false` / `null` is
   OFF. Comments are stripped before reading. A local base the config pulls in
   (`import base from './base.mjs'` spread into a flat config, or a relative
   `extends: ['./eslint/base.js']`) is followed and read as part of the config.
   Any other value (an identifier, an environment variable, a ternary, a
   `parserOptions` taken from a variable) is unresolvable: the candidate is held
   back, not read as on or off. "Off" is a verdict only when the read saw
   everything that could turn it on: a config that extends a shareable config
   package (`@acme/eslint-config`, `extends: ['airbnb']`; `prettier` and the
   `next` configs are known not to and stay a verdict) is held back
   (`shared_config_unfollowable`), as is one with a local import the read could
   not follow (`config_import_unfollowed`) and one that turns a type-aware rule
   on with no parser setting in view (`type_aware_rule_without_parser_setting`:
   the rule cannot run without one, so it is set somewhere unread).
   The config walk is bounded; when it stopped before it could show the lint
   directory was visited (no config recorded at or below it), the candidate is
   held back (`eslint_config_walk_incomplete`), and the verifier fails an OPT82
   finding stamped from such a walk or from a failed read.
4. At least one type-aware rule can be NAMED from the config. Type-aware parsing
   being on somewhere, with no rule named, is a claim about shape and the
   candidate is held back.

How the rules are enumerated: every rule in `references/type-aware-lint-rules.tsv`
that the config turns on, either explicitly (an entry not set to `off` / `0`) or
through a type-checked preset and not explicitly off, PLUS custom rules. A custom
rule counts when its key `<namespace>/<name>` is turned on in the config and its
source file, reached by following the config's RELATIVE imports (bounded), calls
`getParserServices` or `getTypeChecker`, AND the match is proven: the plugin
module that imports the source maps `<name>` to it, and the config binds that
module under `<namespace>` (`plugins: { local }`). A file-name match alone is
unproven and the rule is unresolved, never named. Settings are read without
their order, so a rule that is on and also turned off for every file, or a
type-checked preset with an unscoped `disableTypeChecked`, is unresolved; an
`off` or `disableTypeChecked` scoped by `files:` leaves the rest on. A rule
whose severity is only known at run time (a computed value) is never named;
when that leaves no rule to name,
the candidate is held back (`rule_setting_unresolvable`) rather than read as
having none. The prompt's `eslint --print-config` ledger covers any rule the
static read could not name.

The data file lists 63 rules, every typescript-eslint rule documented as
requiring type information, with the core ESLint rule each one extends (where
typescript-eslint documents one) and the type-checked presets that enable it.
Source: typescript-eslint `main` at commit 706298716de5, fetched 2026-10-07 (UTC);
the header of the file carries the full provenance. The file is sorted and
deduplicated and a test pins both.

**What is NOT detected** (silent today, by design, not by oversight):

- Lint run through a marketplace action whose name and reference do not say
  ESLint (a generic "super-linter" step), where no ESLint command is in the
  workflow YAML.
- A slow job that is not lint-named and runs ESLint only through a script or
  tool this read does not follow.
- On a config that IS read as on with a named rule, a shared config package it
  also extends may add more type-aware rules than the static read names. The
  prompt handles this at fix time: it tells the agent to compute the REAL
  enabled rule set with `eslint --print-config <file>` instead of trusting the
  static read.

**Withhold gates.** Every exit is counted in `findings_doc["opt82_withheld_by_gate"]`.
A verdict is a measured "no"; a held-back exit is a "could not tell", listed in
`findings_doc["opt82_withheld_candidates"]` and rendered in the Data sources
table as the `type-aware lint: held back` row (noun "candidate lint job(s)"),
which feeds "Why a slow lint job with type-aware ESLint produced no finding".

| gate | kind | what it means |
|---|---|---|
| `lint_job_never_ran_in_sample` | verdict | the lint job did not run in any sampled run |
| `lint_job_below_cost_threshold` | verdict | the job is under 60s and not a long pole |
| `type_aware_parsing_off` | verdict | the config applying to the job does not build the type graph |
| `workflow_yaml_unparsed` | workflow count | the workflow YAML did not parse; there is no job to name, so it is counted only, and disclosed through `detectors_skipped` |
| `lint_script_unresolvable` | held back | the lint step runs a package script this audit could not trace to the command it runs |
| `lint_step_uses_runtime_expression` | held back | the lint step's command or working directory is only known when the workflow runs |
| `lint_step_cd_untraceable` | held back | the lint step changes directory (`cd`) to a place the read cannot follow (absolute, `-`, home, outside the repository) |
| `lint_delegated_to_unread_tool` | held back | the lint step hands lint to another tool or action whose own configuration this audit did not read |
| `package_json_unreadable` | held back | the package.json that defines the lint step's script could not be read |
| `type_aware_lint_scan_missing` | held back | the repository scan behind this report carries no ESLint config read (an older scan) |
| `type_aware_config_reader_failed` | held back | the ESLint config reader failed, so whether lint builds the type graph is unknown |
| `eslint_config_walk_incomplete` | held back | the bounded config walk stopped before the lint job's directory, so a nearer config may have been missed |
| `no_eslint_config_found` | held back | no ESLint config was found for the lint job's directory |
| `eslint_config_unreadable` | held back | an ESLint config the lint job uses could not be read |
| `eslint_config_lookup_ambiguous` | held back | a nested flat config below the lint directory applies under ESLint 10 and not 9, and the version is 10+ or unknown |
| `type_aware_setting_unresolvable` | held back | the config sets type-aware parsing from a value only known when it runs |
| `shared_config_unfollowable` | held back | the lint config extends a package this audit did not read |
| `config_import_unfollowed` | held back | the ESLint config imports a local file this audit could not read |
| `type_aware_rule_without_parser_setting` | held back | a type-aware rule is on but type-aware parsing is set somewhere this audit did not read |
| `rule_setting_unresolvable` | held back | the config sets a type-aware rule from a value only known when it runs |
| `no_enumerable_type_aware_rule` | held back | type-aware parsing is on, but no type-aware rule could be named from the config |

**Sizing — uncredited, benchmark required**: There is no `_SIZING` model. The
finding carries `wall_clock_p50_s = 0`, no runner-minute saving and sizing basis
`uncredited`, because nothing in the sampled data says how much of the lint step
is the type graph: that depends on the repository's import graph and on how many
rules need types. What the report can state is a ceiling: the lint step's
measured p50 (or the lint job's, when the step is not separately measured) is an
upper bound on what any change to lint can save. It is not a forecast. The
prompt asks the agent to run a two-command benchmark first, on the same runner,
before touching any config: the lint exactly as CI runs it, then the same lint
with `--parser-options project:false --parser-options projectService:false` plus
`--rule '<rule>: off'` for each enumerated rule. That second run is for TIMING
ONLY and is never committed; both runs are cold (no `--cache`). The difference
is the real size of the prize, measured, and a small difference ends the work.

For scale, Linear rewrote their custom type-aware rules to work on the syntax
tree alone (fix (a) below), which let their ESLint run without TypeScript, and
reported API lint time falling 68% and full-repository lint time falling 55%
(https://linear.app/now/ci-bottleneck-reworked). That is their result from
taking type information out of lint, not from a split, and not a forecast for
any other repository.

**Fix recipe**, in this order. Dropping the type-aware rules is NOT a fix this
pattern recommends: every rule the repository enforces today must still run
somewhere.

- (a) **REWRITE.** For each enumerated rule, ask whether a syntax-only form of the
  same check exists (the `syntax_only_equivalent` column is a pointer, not an
  answer: the core rule checks less because it cannot see types). A rule that is
  satisfied by a syntax-only rule in this repository moves to the fast pass; the
  question for each rule is whether the replacement catches the same defects.
- (b) **SPLIT.** Run two ESLint passes. The fast pass runs every syntax-only rule
  with type-aware parsing off, on every change (it may use `--cache`, see OPT9).
  The type-aware pass runs exactly the enumerated rules. Where it runs depends on
  whether a full pass still gates the merge; the finding records which sampled
  workflows declare `merge_group` (`merge_group_workflows`):
  - **With a merge queue** (or another required full pass before merge), the
    pull-request type-aware pass may lint only the changed files, as an explicit
    list (`git diff --name-only --diff-filter=ACMR <base>...HEAD` filtered to
    TypeScript sources and passed to `eslint <files>`), or only the touched
    packages (OPT70). The full type-aware pass over the whole tree runs as a
    required check on the merge queue and on the default branch.
  - **Without one**, the type-aware pass stays a REQUIRED pull-request check over
    the whole tree. It may move into its own parallel job for wall clock, but it
    is never scoped to changed files: the full pass would then run only after
    merge, and a type error a change causes in an unchanged file would stop
    blocking the pull request, which is the move to a non-blocking job the
    guardrail forbids. If the split cannot help without that, go to (c) or keep
    the single full pass.
  - **Never ESLint's `--cache` on the type-aware pass.** typescript-eslint's FAQ
    says not to use it with typed linting: the cache does not track cross-file
    type dependencies, so a cached file can pass after a change elsewhere breaks
    its types.
- (c) **NATIVE.** Move the type-aware rules to a native type-aware linter
  (`tsgolint` through oxlint's type-aware mode) only when the remaining rule set
  is one that tool supports, under OPT84's tool-swap table and its
  no-weakening rail.

**Guardrail**: The prompt requires a rule-by-rule ledger, one row per rule the
current config enables (from `eslint --print-config`): the fast pass, the
type-aware pass, or REPLACED BY `<rule>` with one line on what the replacement no
longer checks and why that is acceptable. A REPLACED row is a deliberate,
reviewed reduction in what lint checks (fix (a) can swap, for example,
`@typescript-eslint/require-await` for the base `require-await`, which cannot see
types) and is listed for a human to approve before merging. The ledger test
asserts that every original rule is enabled in one of the two configs or has a
REPLACED row; a rule with no row blocks the change. The shared no-weakening rail applies: the change may not delete a rule,
lower a severity, widen an ignore list or move a check to a non-blocking job.

**Risk**: MEDIUM. The split changes what runs on every change, and a rule left out
of both configs would pass silently. The ledger and its test make that failure
loud. A file touched in one package can break a type-aware rule in another that
a scoped pass does not lint, which is why a scoped pull-request pass is offered
only where the full type-aware pass still gates the merge on a merge queue.

**Why not just oxlint**: oxlint covers most syntax-only rules at a fraction of the
cost and is the right fast pass. It does not remove the type-aware rules; those
still need a type-aware tool. See the ESLint → oxlint row in OPT84's tool-swap
table: OPT82's ledger is the prerequisite that row assumes.

---

### OPT103 — Lighthouse CI Audits Every URL N Times Per Pass, One After Another

<!-- METADATA
pattern: OPT103
impact: MEDIUM
class: data-driven
detector: log-leaf
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,lighthouserc*,.lighthouserc*"
fix_strategy: lighthouse-audit-count
title_template: "Lighthouse CI audits every URL N times per pass, one after another"
-->

**TL;DR**: A merge-gating job spends most of its wall time inside Lighthouse CI's
collect phase. Every configured URL is audited `numberOfRuns` times, and each
run is a complete page load plus the full audit. The runs go one after another,
and a job with one pass per device preset pays all of it again per pass. The
audit count is the product passes x URLs x runs. The report states that
product, measured from the log, and hands the owner three dials: runs per URL,
the URL list, and where the passes run. It credits no saving.

**Scope: Lighthouse CI only** (`@lhci/cli` through `lhci autorun` or
`lhci collect`, and the actions that drive the same collector). Other audit
tools print other shapes and stay out of scope.

**Anti-pattern**: A `lighthouserc` config lists every page of the site and keeps
or raises the default of 3 runs per URL. The workflow then runs the collector
once per device preset, as consecutive steps. The budget check that was meant
to take a minute now takes ten. With 4 URLs, 5 runs and 2 passes the job runs
40 audits, and 36 of them audit a page it has already audited.

```
before:  job: [ mobile pass: 4 URLs x 5 runs ] -> [ desktop pass: 4 URLs x 5 runs ]   (40 audits in a row)
after:   leg mobile:  4 URLs x N runs   |  separate runners, the same assertions,
         leg desktop: 4 URLs x N runs   |  N kept at what the assertions need
```

**Detection heuristic** (the `lighthouse-serial-audits` leaf in
`blocking_path.py`, run over the drilled job's captured log, see ARCHITECTURE
§12.3). Everything is read from the log:

1. The log holds at least one completed collect pass. A pass is a block of
   `Running Lighthouse N time(s) on <url>` lines, one per configured URL,
   closed by `Done running Lighthouse!`. A block with no closing line (a
   cancelled or crashed collect) is not counted.
2. Summing N over every URL of every completed pass gives at least 20 audits.
   lhci's default of 3 runs over a couple of URLs is a smoke audit and stays
   silent.
3. The sum is at least two audits per distinct URL, so the count is a
   multiplier from repeat runs or repeat passes. One run over many URLs is a
   different lever (the URL list) and stays silent.
4. The job's measured dominant step is the Lighthouse step: its name carries
   `lighthouse` or `lhci`. Otherwise the leaf is shown as a labelled secondary
   observation and never as the job's cause. The step classifier bins those
   names as `scan`, so Lighthouse time counts as the job's payload.

The magnitude is the share of audits beyond the first per distinct URL: the
repeat runs and repeat passes. It follows from the config, so it is stable from
run to run. The evidence is verbatim lhci output: each pass's first
`Running Lighthouse` line and its
`Checking assertions against U URL(s), M total run(s)` line, which states the
pass's audit count in the tool's own words. A pass is
named after the `--config` or preset flag of its command when the log pairs
one command with one pass.

**Fix recipe** (the report hands off, it does not prescribe):

1. Read the config history first (`git log -p` on `lighthouserc*` and the
   workflow): why these runs, URLs and presets. A deliberate choice is a policy
   change for the owner.
2. Runs per URL. lhci's assertions aggregate across the runs of a URL
   (`aggregationMethod`, set per assertion: `median`, `optimistic`,
   `pessimistic` or `median-run`). Keep N at what those assertions need for a
   stable verdict, and compare old and new medians side by side before
   lowering it. Dropping to 1 trades speed for a flakier or falsely green
   budget.
3. The URL list. Audit one representative page per template, and keep every
   URL that carries a budget.
4. Where the passes run. The device presets and URL shards are independent, so
   run them on separate runners (a matrix leg per preset). Never run two
   Lighthouse passes at the same time on one runner. Concurrent audits
   compete for the same cores, which skews the scores the budget gates on, and
   each collect clears the shared `.lighthouseci/` report folder when it
   starts. OPT83 never suggests running a Lighthouse step side by side with
   any other step, for that reason.

**Required-checks caveat**: a split into matrix legs creates new check names.
If the Lighthouse job is a required status check, add the new jobs to branch
protection as required checks (or the ruleset equivalent). Otherwise the
split-out audits silently stop gating merges while everything stays green.

**Sizing: uncredited.** The skill measures the audit count and the repeat
share, not a saving. How far N can drop is the owner's measurement decision, a
shorter URL list is a coverage decision, and a runner split moves wall time off
the job without removing it. Each added leg also repeats checkout, install and
build, so runner minutes go up while the wait goes down.

**Risk: MEDIUM.** Fewer runs or fewer URLs weaken a performance budget's
signal: a flakier gate, or a regression that slips through. Keep every
assertion gating, and check that a deliberately regressed page still fails
after the change.

**References**: [Lighthouse CI configuration](https://googlechrome.github.io/lighthouse-ci/docs/configuration.html)
(`collect.numberOfRuns`, `collect.url`, `settings.preset`, `aggregationMethod`).
[Lighthouse performance scoring](https://developer.chrome.com/docs/lighthouse/performance/performance-scoring)
(why scores fluctuate between runs).

---

### OPT106 — Runtime TypeScript Transpilation on the Long Pole

<!-- METADATA
pattern: OPT106
impact: HIGH
class: data-driven
detector: runtime-ts-loader-profile
risk: MEDIUM
affected_files: "scripts/**/*.ts, test/**/*.ts, tests/**/*.ts, .github/workflows/*.yml, .github/workflows/*.yaml, package.json"
fix_strategy: runtime-typescript-transpilation-on-the-long-pole
title_template: "Runtime TypeScript Transpilation on the Long Pole"
-->

**TL;DR**: A long-pole tool or test step starts through `tsx`, `ts-node`, or a
`node --loader` / `--import` / `--require` TypeScript hook, transpiling the same
files on every process start. Measure the loader's share of the step, then
precompile the exact tool surface once, or preload a cached transform, and make
any fallback to runtime transpilation fail loudly.

**Detection heuristic** (default path, every gate required):

1. The step is on a measured long pole: its measured p50 is at least 20 seconds
   and at least 15% of the pole job's p50 (the OPT83 step floors).
2. The step's workflow `run:` command, resolved through `package.json` scripts
   the same way OPT84 reads them (`pnpm test` -> `tsx --test src/*.test.ts`),
   starts a runtime TypeScript loader: the `tsx`, `ts-node` or `ts-node-esm`
   binary (directly or through `npx`, `pnpm exec`, `yarn`, `bunx`); `node` with
   `--loader`, `--experimental-loader`, `--import`, `-r` or `--require` naming
   `tsx` or `ts-node` (`tsx/esm`, `ts-node/register`, `ts-node/esm` ...); or a
   `NODE_OPTIONS` carrying such a flag, inline (`cross-env` and `env` read
   through) or in the step, job or workflow `env`. A package script whose name
   only starts with a loader name (`yarn tsx-lint`), an `echo`, a comment, and
   a precompiled `node dist/...` do not count. A command the read cannot follow
   (an expression, a directory change, an unreadable script) stays quiet.

Without a profile the loader's share of the step is unknown, so the finding is
unsized on both axes and its fix starts with measuring it.

**Upgrade path** (profiled): when the same step also emits
`CI_SPEEDUP_RUNTIME_TS_PROFILE_V1` with the loader, self-time in milliseconds,
retained `.cpuprofile` filename and SHA-256 (produced by the workflow's own
CPU-profile parser; Node's `--cpu-prof` flag does not emit such a summary by
itself), and that self-time is at least 30 seconds and at least 20% of the job's
measured wall without exceeding it, the finding is sized from the profile.
A free-form `jiti self time` line or a summary in another step is not evidence.

**Fix recipe**, safest first:

1. Measure first: profile one run of the step (`node --cpu-prof`, or one
   instrumented run) to learn the loader's self time. Skip the rest if it is
   small.
2. Identify the exact TypeScript entry surfaces the measured command loads.
   Precompile those surfaces once, or preload their cached transform through the
   existing module graph. Keep the same module format, inputs, and outputs.
3. Add a guard around the exercised path that records every runtime-loader
   fallback and fails if the count is non-zero. The guard is part of the fix:
   without it, a new entry surface can silently restore the long pole.
4. Compare generated bytes where applicable, run the same tests, and profile the
   same command again on the same runner class and cache state.

**Guardrail**: do not skip an entry surface, commit stale generated output, or
change test/tool semantics to remove the loader. Preserve generated bytes,
module resolution, source-map behavior, test coverage, failures, and exit
status. A warm transform cache is acceptable only when its key includes every
source and toolchain input that changes the emitted code.

**Sizing**: on the default path both axes read
"unsized (loader share not measured; the step's measured p50 of N s is an upper
bound)"; the step's duration is never credited as a saving. On the profiled
path the loader self-time is a ceiling on both per-run wall clock and
runner-minute saving: "runner-minute saving: at most N/month (profiled loader
ceiling from 1 representative run x R workflow runs in 30 days)", clamped to the
affected job's measured completed-run compute. The realized saving is the
matched before/after difference after the guarded replacement.

**Real-world example (OpenClaw)**, their numbers, not a forecast for another
repository: openclaw/openclaw [#109757](https://github.com/openclaw/openclaw/pull/109757)
reported 354 seconds falling to 54 seconds for the runtime-transpilation fix in
that pull request.

**Risk**: **MEDIUM**. The mechanical change is reversible, but a missing entry
surface can leave CI green while testing a different path. The fallback guard
and output comparison are mandatory.

---

### OPT123 — One lint rule dominates the captured step

<!-- METADATA
pattern: OPT123
impact: MEDIUM
class: data-driven
detector: lint-rule-timing
affected_files: "**/eslint.config.*"
fix_strategy: profile-slow-lint-rule
title_template: "One lint rule dominates the captured step"
-->

**Detection:** Read the native rule timing table from one identified
linter invocation. Match it to that step in the same job attempt. Treat one
rule as dominant only when its reported time is at least half the observed
step duration. ESLint's `Relative` column divides by rule processing time. It
excludes the rest of the step and cannot supply the step percentage.
Do not combine separate ESLint timing tables or use a run configured to
measure only an isolated rule. For Oxlint, use native-rule timings only
when the captured invocation used `--threads 1`. Its timings otherwise
accumulate work across worker threads. Withhold comparisons involving
type-aware or JavaScript plugin callbacks in the Oxlint profile.

**Sizing:** Report the current rule time and captured step time as an
observation. Credit neither a wall-clock nor a runner-minute saving. A paired
measurement of the proposed change is required, tracked in #603.

**Fix recipe:** First set `TIMING=1` on the existing ESLint invocation with the
same config, files and enabled rules. Oxlint v1.98.0 offers `--debug timings`.
Add `--format default` on GitHub Actions, where Oxlint otherwise selects its
`github` formatter, and that formatter prints no timing table.
Use a single-thread diagnostic for a step-time comparison and remeasure the
unchanged CI invocation after making a change to the rule. Profile which inputs make the rule
expensive. Narrow the rule's file scope only where the same lint policy
supports the narrower scope, or rewrite the rule to detect the same cases
with less work. Verify both accepted and rejected lint cases, and remeasure
the complete lint step.

**Evidence:** ESLint v10.17.0 documents the [rule timings and their denominator](https://eslint.org/docs/latest/extend/custom-rules#profile-rule-performance).

Oxlint v1.98.0 prints the rule name, elapsed rule-work milliseconds, relative
share, call count and source in its `--debug timings` table, under its default
formatter only. The source
column identifies native, type-aware and JavaScript plugin rules.

**Relations:** OPT82 covers type-aware lint graph overhead. OPT84 covers
measured tool swaps. This observation calls for profiling the original rule.

```json report-defaults-contract
{
  "lint-rule-minimum-share": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt123_lint_rule_timing.py:MIN_STEP_SHARE": 0.5
    }
  }
}
```

---

### OPT130 — Playwright logs in through the UI for each test

<!-- METADATA
pattern: OPT130
impact: MEDIUM
class: data-driven
detector: playwright-per-test-ui-login
risk: MEDIUM
affected_files: "playwright.config.*,**/*.spec.ts,**/*.test.ts,**/*.spec.js,**/*.test.js"
fix_strategy: reuse-playwright-authenticated-state
title_template: "Playwright logs in through the UI for each test"
-->

**Anti-pattern:** Tests that need a signed-in browser start every test from a
signed-out context and repeat the same UI login. Login tests themselves still
need the real sign-in flow.

**Detection:** A captured direct Playwright test step must belong to a job
confirmed to gate PR merges. Look within its resolved test directory for
literal login navigation followed by direct username and password fills in a
`test.beforeEach` hook that reaches at least two tests or at the start of
most literal tests in one file. Only tests in the hook's own group or its
subgroups count. Playwright's test run banner or native JSON report confirms the
step ran tests. The check does not run test code. A configured `storageState`,
unresolved working directory or title/project/file filter, nonliteral project
entries, other unsupported computed config, or a replayed result holds the
observation back. A one-time authentication setup
belongs outside the per-test hook and stays quiet.

**Sizing:** If the captured step prints native Playwright JSON with named login
`test.step` timings that match the test source, display the median of matching
successful, non-retried login steps. This is observed login time per test.
It is uncredited because a worker still needs authentication, and test
concurrency affects the wall clock. If no repeated login timings were captured,
show the source-backed observation without a number. Measure the same suite
before and after before crediting wall-clock or runner-minute savings.

**Fix recipe (safest first):**

1. Keep a test that exercises the real login from a signed-out context.
2. For read-only tests on the same role, authenticate once in a setup project
   and load its `storageState` into each test's fresh context. Make the testing
   project depend on setup.
3. Use a separate account and state per worker when tests mutate server-side
   user data. Isolate state by role as well. Reuse the session's authentication
   while preserving each test's browser context and server-side reset policy.
4. Keep saved authentication out of the repository and all uploaded artifacts.
   Use a gitignored session directory, exclude it from artifact globs, and
   refresh state when it expires.
5. Run the same tests and worker count before and after. Verify signed-out
   login coverage, per-role checks, and unexpected failures before sizing a win.

**Evidence:** Playwright 1.66.1's [authentication guide](https://playwright.dev/docs/auth)
documents project dependencies and `storageState`, per-worker accounts for
tests that modify server-side state, and separate saved states for multiple
roles. These mechanisms supply no default time saving for another test suite.

**Risk:** MEDIUM. State can carry a live session, and shared mutable accounts
can make suites order-dependent. Keep the real login test and isolate accounts
and contexts as required by the workload.

---

## Category 12: Build Caching (Language-Agnostic)

---

### OPT61 — Missing Dependency Caching

<!-- METADATA
pattern: OPT61
impact: HIGH
class: static
detector: yaml-path-absent
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: missing-dependency-caching
title_template: "Missing Dependency Caching"
-->

**Anti-pattern**: Build jobs compile or install dependencies from scratch on every run without any caching action. This wastes minutes per job and multiplies across matrix shards.

**Savings estimation**: Build cache savings depend on cache hit rate — the fraction of runs where the cached task's inputs haven't changed. Do NOT assume 100% hit rate. Measure the actual hit rate from sampled job-duration bimodality (runs < 50% of baseline P50 = cache hits) or by parsing cache-restore / cache-miss lines from sampled job logs (`collect_runs.py --with-logs`). Cache typically only helps runs that don't change the ecosystem's source files: frontend-only PRs, dependabot PRs, re-runs, and CI config changes.

**Detection heuristic**:

1. Identify the ecosystem from workflow steps:
   - Rust: `cargo build`, `cargo test`, `cargo clippy` → check for `Swatinem/rust-cache`, `sccache`, or `actions/cache` targeting `target/` or `~/.cargo`
   - Python: `pip install`, `uv sync`, `poetry install` → check for `actions/cache` targeting pip/uv cache or venv
   - Go: `go build`, `go test` → check for `actions/setup-go` with `cache: true` or `actions/cache` targeting `GOMODCACHE`
   - Java: `mvn`, `gradle` → check for `actions/cache` targeting `~/.m2` or `~/.gradle`
   - JS: `npm ci`, `pnpm install`, `yarn install` → check for `actions/setup-node` with `cache:` or `actions/cache`
   - Bun: `bun install`, `bun i`, `bun ci` → check whether a cache action covers
     Bun's install cache: the literal directory set by `BUN_INSTALL_CACHE_DIR` or
     `[install.cache] dir` in `bunfig.toml`, else `$BUN_INSTALL/install/cache`,
     else `$XDG_CACHE_HOME/.bun/install/cache`, else `~/.bun/install/cache`.
     A cached `node_modules` for the install directory also counts as persisted.
     Hold the finding when the directory cannot be resolved or a local action
     may persist it. `actions/setup-node` caching does not cover this directory,
     and `oven-sh/setup-bun` caches only the Bun executable.
   - C++: `cmake`, `make`, `ninja` → check for `actions/cache` targeting build dir, or `ccache`/`sccache`
2. Flag if the ecosystem's build/install commands are present but no corresponding cache action exists.
3. Count total jobs affected — in sharded/matrix workflows, the waste multiplies.
4. Also flag cache declarations whose workflow shape needs validation: a rolling
   saved-key family whose restore prefix cannot serve a later edit; ccache capped
   at 64 MiB or less, which may churn before reuse;
   ccache, sccache, staticcheck, or golangci-lint caches placed in temporary
   storage without a persistence step; or a cache directory deleted later.

```bash
# Check for any caching across all workflows
grep -rn 'actions/cache\|rust-cache\|sccache\|setup-node.*cache\|setup-go.*cache\|setup-python.*cache' /tmp/workflows/
# If empty, check what build tools are used
grep -rn 'cargo \|pip install\|uv sync\|go build\|mvn \|gradle\|cmake\|make ' /tmp/workflows/
```

**Fix**: Add the ecosystem-appropriate caching action. For compiler and mutable
build-output caches such as ccache, sccache, Go's `GOCACHE`, `target/`,
`.next/cache`, `.turbo`, `.nx/cache`, Gradle's build cache, and Bazel's disk
cache, use a rolling primary key such as
`<tool>-<os>-<mode>-<lockfile-hash>-${{ github.sha }}` and the stable
`restore-keys: <tool>-<os>-<mode>-<lockfile-hash>-` prefix. A new primary entry
is saved after each run, so budget the accumulated entries and their eviction
pressure; do not use this shape when the cache is too large for the repository's
cache budget. In multi-job workflows, use one key family per compilation mode so
incompatible artifacts cannot overwrite or restore each other. Give only one job
permission to save each mode's cache, such as with a `save-if` condition; the
other jobs restore it without racing to publish separate entries.

For Bun, persist the install cache with `actions/cache`, key it by OS and
`hashFiles('bun.lock')`, and use a stable Bun/OS restore prefix. Restore from
pull requests and save from the default branch so later PRs can find the entry
(see OPT96). Compare cold and warm installs on the same runner class and
measure actual hit rate from sampled runs before crediting runner-minute
savings. A sample without a warm install is unsized.

If the repository already uses `[install] linker = "isolated"`, benchmark
`globalStore = true` as a follow-up only. It puts shared package installations
under the same cache directory. With that directory persisted, time installs
after deleting `node_modules`, with and without the setting, on the same
commit and runner class. The single comparison linked in #512 does not identify
the repo, machine, or cache state.
[Bun global cache](https://bun.com/docs/pm/global-cache) ·
[bunfig.toml](https://bun.com/docs/runtime/bunfig) ·
[Isolated installs](https://bun.com/docs/pm/isolated-installs) ·
[Bun in CI](https://bun.com/docs/guides/runtime/cicd)

---

---

### OPT62 — Build Artifacts Destroyed Before Every Run

<!-- METADATA
pattern: OPT62
impact: HIGH
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: build-artifacts-destroyed-before-every-run
title_template: "Build Artifacts Destroyed Before Every Run"
-->

**Anti-pattern**: Explicit `rm -rf` of build directories in workflow steps or build scripts, preventing incremental builds on self-hosted runners where the workspace persists.

**Detection heuristic**:

1. Search workflow steps for clean commands:

```bash
grep -rn 'rm -rf build\|rm -rf target\|rm -rf dist\|rm -rf node_modules\|cargo clean\|make clean\|gradle clean\|go clean .*\(-cache\|-modcache\)' /tmp/workflows/
```

2. **CRITICAL**: Also read the build scripts invoked by workflow steps. A workflow step may call `./scripts/build.sh` which internally does `rm -rf build`. The detection heuristic must trace through to the actual script, not stop at the workflow YAML.
3. Flag when the job runs on `self-hosted` runners (where workspace persists between runs). On GitHub-hosted runners, the workspace is always fresh, so `rm -rf` has no effect.
4. Flag `go clean -cache`, `go clean -i -cache`, and `go clean -modcache`
   on any runner because they erase reusable Go build/module state. Keep
   `go clean -testcache` quiet: it clears test-result reuse rather than compiled
   build artifacts.

**Fix**: Make the clean step conditional on cache miss, or add an `--incremental` flag to the build script. For cmake: check for `CMakeCache.txt` existence before cleaning. For cargo: incremental compilation is the default — don't `cargo clean`.

---

---

### OPT63 — Dependency Install with Cache Disabled

<!-- METADATA
pattern: OPT63
impact: MEDIUM
class: static
detector: yaml-job-correlated
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: dependency-install-with-cache-disabled
title_template: "Dependency Install with Cache Disabled"
-->

**Anti-pattern**: Package manager invoked with explicit no-cache flags on persistent runners, defeating the benefit of workspace persistence.

**Detection heuristic**:

```bash
grep -rn '\-\-no-cache\|--no-cache-dir\|--force-reinstall\|--cache /dev/null' /tmp/workflows/
```

Flag only when the job runs on `self-hosted` runners. On GitHub-hosted runners, there's no persistent cache to defeat.

**Fix**: Remove the no-cache flag. Package managers (uv, pip, npm) handle cache invalidation correctly — the flag is unnecessarily conservative on persistent runners.

---

<!-- Alias anchor: reports generated before the broader vendored-build detector used this prebuilt-only title. -->
<a id="opt86--ci-compiles-a-dependency-that-ships-prebuilt"></a>

### OPT86 — CI Repeatedly Compiles Dependencies from Source

<!-- METADATA
pattern: OPT86
impact: HIGH
class: data-driven
detector: log-leaf
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,Makefile,**/Makefile,pyproject.toml,requirements*.txt,uv.lock,poetry.lock,requirements*.lock,package.json,Cargo.toml"
fix_strategy: cache-vendored-builds-or-use-prebuilt-packages
title_template: "CI repeatedly compiles dependencies from source"
-->

**Narrow automatic coverage.** A measured log leaf emits OPT86 when timestamped markers show sequential builds under `contrib/`, `third_party/`, `vendor/`, or `external/` consuming at least half of a step. It requires an `Entering directory` marker and that library's matching `.stamp.*.build` completion; restored libraries without build stamps stay quiet. The other package-manager shapes below remain manual checks.

**TL;DR**: CI repeatedly compiles dependency source. For measured vendored-library builds, cache each completed library with all compatibility inputs in its key. For a package-manager source build, first establish that a compatible prebuilt package exists; only then pin it and make an unexpected source fallback fail loudly.

**Anti-pattern**: The usual causes:

- a vendored dependency under `contrib/`, `third_party/`, `vendor/`, or `external/` is rebuilt from source on every cold job even when its source, recipe, patches, toolchain and target have not changed;
- the locked version has no prebuilt package (wheel) for one interpreter in the matrix, typically the newest Python before the library publishes for it, so the installer falls back to the source archive and compiles it on every cold run;
- the install pulls a far larger build than the job uses, such as a GPU build of a machine-learning framework on a runner with no GPU, when the project publishes a CPU-only package index;
- a dependency that publishes a prebuilt binary is built by the job's own toolchain because a feature flag, an environment variable or a missing platform match asks for source.

**Detection heuristic** (the vendored shape is automatic; package-manager shapes remain manual):

1. The slow step is an install or build step, and its log shows a dependency being compiled: pip or uv `Building wheel for <pkg>` / `Building <pkg>==<version>`, `Running setup.py install`, `node-gyp rebuild` or `gyp info` during a JavaScript install, or a cargo build script compiling a bundled C or C++ library. The compile ends at the matching `Built <pkg>==<version>` line, so the span between the two is the compile time. A `Building <project> @ file://...` line is the project building itself, not a dependency compile. For the oversized-build cause there is no compile: the log instead shows the large build being downloaded and installed on a runner that cannot use it (for example the `nvidia-*` CUDA packages a default PyTorch install pulls on Linux, on a runner with no GPU).
2. A prebuilt package exists for the job's interpreter, OS and architecture at a version the project accepts (check the package index), or the project publishes a prebuilt binary or a smaller build.
3. Where a matrix exists, the leg that compiles (or downloads the oversized build) is the slow outlier.
4. For a vendored source tree, group the timestamped `Entering directory` to `.stamp.*.build` intervals by library. The automatic finding requires completed, non-overlapping intervals to account for at least half of the timestamped step wall; it does not infer a build from directory names alone.

[OPT61](#opt61--missing-dependency-caching) and [OPT63](#opt63--dependency-install-with-cache-disabled) are the cache side of the same step (no cache, or one switched off). OPT86 identifies dependency source work: either a measured vendored build or, after manual confirmation, a package that could use a compatible prebuilt artifact. A warm cache can hide either source build until its key changes.

**Vendored-library fix recipe**:

1. Cache each library separately so one recipe or patch change does not invalidate every other build. Key each entry on that library's source revision, recipe, patches, pinned toolchain, runner OS and architecture, target ABI, build mode, and output-affecting flags.
2. Give the key a stable matching `restore-keys` prefix that cannot cross incompatible platform, ABI, toolchain, or build-mode legs, and save new entries only from the default branch. Before rollout, sum the expected entry sizes and check them against the repository's cache budget with ci-speedup's cache guard helpers.
3. Treat restored files as build inputs, not proof of completeness. Make every produced artifact an explicit prerequisite, then run several warm builds after changing recipes and patches and confirm every artifact exists. Missing prerequisites can otherwise make a partial cache restore look green.

**Prebuilt-package fix recipe**:

1. Constrain the dependency to a version that ships prebuilt packages for every interpreter and platform in the matrix, with per-interpreter markers when one version cannot cover them all.
2. Make a source build an error, so a future bump fails loudly instead of slowing down: `pip install --only-binary=<pkg>` for the package that compiled, or uv's `--no-build-package <pkg>`. Widen it to every dependency (`--only-binary=:all:`, or uv's `UV_NO_BUILD=1` / `--no-build`) only once every dependency, pure-Python ones included, ships a prebuilt package, since the wide form also refuses a pure-Python dependency published only as a source archive. Exempt only the project itself if it must be built.
3. Install the smallest build the job needs: for example PyTorch from its CPU-only index on runners without a GPU, in its own install command (`pip install torch --index-url https://download.pytorch.org/whl/cpu`), because `--index-url` replaces PyPI for everything in the same command and any other dependency would then fail to resolve.
4. Cache the result as well ([OPT61](#opt61--missing-dependency-caching)); prebuilt and cached are complementary.

**Guardrail**: a restored vendored artifact must match the runner, target ABI, toolchain, build mode and flags, and every expected output must exist. A prebuilt package must match what the project ships or tests against. A pinned version must satisfy the project's declared range; a CPU-only build is for jobs that do not test GPU code. A job that exists to test building from source (a packaging job, a source-build smoke test) keeps compiling.

**Sizing: uncredited**. No `_SIZING` model. For the automatic vendored shape, the report measures completed build intervals inside one timestamped workflow-step section. For a manually confirmed package-manager shape, the ceiling is the matching compile span (or the measured oversized download/install span). When the step is slow for another reason, only the measured source-work span counts; the saving is what the next sampled runs show.

**Real-world example (OpenAI)**, their numbers, not a forecast for your repo:

- openai/openai-python [#3573](https://github.com/openai/openai-python/pull/3573) (2026-08-03): "the lockfiles pinned a NumPy version without Python 3.14 wheels, forcing slow source builds", and environment caching was disabled. The PR selected "prebuilt NumPy wheels for each supported interpreter", restored the cache, and stopped the HTTPX 2 job rerunning a suite the main matrix already covered. Together those took "HTTPX 2: **10m42s → 2m12s**" and "Python 3.14: **8m37s → 1m53s**". The PR does not split the saving between its changes, so none of it is a number for prebuilt wheels alone.
- openai/whisper's test workflow installs `torch==<version>+cpu --index-url https://download.pytorch.org/whl/cpu` (no timing published).
- openai/openai-python's CI sets `UV_NO_BUILD: '1'` at workflow level (added in [#3641](https://github.com/openai/openai-python/pull/3641) for supply-chain safety; no timing published), so a dependency without a prebuilt package fails the install instead of compiling.

**Risk**: **MEDIUM**. A package version constraint and install flag are reversible, but a native-artifact cache can serve an incompatible or incomplete build if its key omits a target input or its build graph omits an output. Scope restore prefixes to compatible legs and exercise changed recipes, patches, toolchains and targets before relying on warm builds.

---

### OPT91 — The Compile Is the Long Pole and Nobody Profiled It

<!-- METADATA
pattern: OPT91
impact: HIGH
class: data-driven
detector: manual
risk: MEDIUM
affected_files: "Cargo.toml,.cargo/config.toml,tsconfig*.json,CMakeLists.txt,.github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: profile-the-compile
title_template: "The compile is the long pole and nobody profiled it"
-->

The compiler-profile flavor remains manual: no pass infers a compiler hotspot
without timing evidence. A narrow Xcode CI flavor is auto-detected from workflow
YAML when a compiling `xcodebuild` invocation leaves its index store on, or a
simulator build/test uses a generic destination without one host architecture.

**TL;DR**: The slowest job's time goes to compiling, the cache is already doing its job, and nobody has asked the compiler where the time goes. Profile the compile with the compiler's own timing reports, then fix the hotspot it names: a build-profile setting that costs far more build time than it returns at runtime, or one piece of code that is expensive to compile.

**Anti-pattern**: A compile-heavy job (a release build, a crate or package rebuilt on every run) is the long pole, and the response so far has been a bigger runner or more cache. Neither touches the cause when one setting or one hotspot dominates: a link-time optimization mode that serializes the final link, or macro- or generic-heavy code that multiplies the compiler's work.

**Relation to other patterns**: rule out the cache first. [OPT61](#opt61--missing-dependency-caching) and [OPT62](#opt62--build-artifacts-destroyed-before-every-run) cover work that should not be repeated at all; OPT91 is the compile that genuinely has to run, made cheaper. [OPT81](#opt81--the-same-job-is-measurably-faster-on-another-runner) is the bigger-runner option, which this pattern tries first not to need.

**Detection heuristic** (manual; read, never inferred):

1. The long pole's dominant step is a compile or build step.
2. The cache is not the explanation: dependencies are restored, or the job builds clean by design (a release build), and the slow part is compiling the project's own code or the final optimized link.
3. Nobody has read the compiler's timing report for this job (a report CI already produces but nobody examines counts as unread; check the workflow for it and whether its artifact survives), or the report names one dominant item: for Rust, `cargo build --timings` (per crate) and `-Z time-passes` (per compiler pass, nightly); for TypeScript, `tsc --extendedDiagnostics` or `--generateTrace`; for C and C++, Clang's `-ftime-trace`.

**Static Xcode CI check**:

1. Inspect workflow `run:` steps that invoke `xcodebuild` for `build`, `test`,
   `build-for-testing`, `archive` or `analyze`. A version probe, a listing or
   `-showBuildSettings` call, `test-without-building`, and an option value that
   spells an action (`-derivedDataPath build`) do not compile and stay quiet.
2. Flag the index store when the build uses an unoptimized configuration (no
   `-configuration` on a non-archive action, or a Debug one), which is where
   Xcode's `Default` setting writes it, unless the command, the effective
   workflow/job/step environment, or a repository `.xcconfig` or
   `project.pbxproj` sets `COMPILER_INDEX_STORE_ENABLE=NO`. An archive, a
   Release build and a templated configuration stay quiet. A job whose steps
   read the index store (Periphery, an IndexStoreDB tool, a copied
   `Index.noindex` DataStore) stays quiet.
3. On simulator build/test work, also flag a `generic/platform=… Simulator`
   destination unless one architecture is selected: `ARCHS` set to `arm64`,
   `x86_64`, the host's `uname -m` or a runner-architecture expression,
   `-arch`, `EXCLUDED_ARCHS`, or a repository setting. A multiple-architecture
   `ARCHS` value does not clear the finding. Keep a generic device destination
   for an archive/release build; it is not this simulator-test waste.
4. Withhold the finding when the workflow text cannot classify an input: a
   setting taken from a shell variable, a `-xcconfig` file or
   `XCODE_XCCONFIG_FILE`, an unreadable repository settings file, or an
   unreadable parallel step group. An invocation hidden in a helper or source
   program is not classified from workflow YAML.

**Fix recipe**:

1. Profile the slow target on the same runner class with the same cache state as the slow job (dependencies restored, or a clean build when the job builds clean by design), and keep the report. A clean build profiled separately is a comparison, not the measurement.
2. If a build-profile setting dominates (for example fat link-time optimization in a release profile), measure the alternatives (ThinLTO, more codegen units) on build time AND on what the setting is for: runtime of the real workloads, binary size.
3. If one crate, module or construct dominates, change that code (for example a macro that generates heavy wrappers for every implementation, or deeply nested generics), keeping its public shape where possible.
4. Re-profile, and record the before and after with the commands used, so a later regression can be measured the same way.

For the static Xcode flavor, start with the two independent settings: add
`COMPILER_INDEX_STORE_ENABLE=NO` to CI build/test invocations whose index is not
consumed, then restrict `ARCHS` to the runner host for generic simulator builds.
Preserve the project, scheme, configuration, signing flags, test selection and
outputs. Do not replace a generic archive/release destination. Measure each
setting against the same runner class and cache state so either can be rolled
back independently if output parity changes.

**Guardrail**: a release-profile setting changes the product, not just the build. Measure the runtime and size of what ships before changing it, and keep the shipped artifact on the settings that were measured. A profile setting used only to speed up CI must not silently become the release setting.

**Sizing: uncredited**. No `_SIZING` model. The ceiling is the measured compile share of the step; the saving is what the next profile and the next sampled runs show. For the static Xcode flavor, the runner-minute effect is a **saving** of part of the build's compile time, never the whole step; the finding reads `runner-minute saving: unsized (no matched before/after builds isolate these settings, and this static check does not read the workflow's run volume)`. The public result below is evidence that the lever can matter, not a forecast for another repository.

**Public Xcode evidence**: [OpenClaw pull request #187136](https://github.com/openclaw/openclaw/pull/187136)
made this change to its Xcode CI build and reports the median build time down
45.8%. That is their result, not a forecast for your repository.

**Real-world example (OpenAI)**, their numbers, not a forecast for your repo:

- openai/codex [#23710](https://github.com/openai/codex/pull/23710) (2026-06-04): "switching from fat LTO to ThinLTO (`3/thin/1`) reduced a clean `codex-cli` release build from 2073.893 seconds to 1243.172 seconds, a 40.06% improvement". In codex's release CI, only the stable Windows builds still used fat LTO at the time; the rest already used ThinLTO. The trade was measured too: "The resulting binary increased from 196.7 MiB to 211.8 MiB (+7.63%)", and "the worst image workload median was +0.86%". The PR does not say where the build was timed.
- openai/codex [#16630](https://github.com/openai/codex/pull/16630) (2026-04-02): the hotspot was "a large compile-time tax from `#[async_trait]` on every concrete handler impl". Replacing it with native `impl Future + Send` futures took "a clean `codex-core` package rebuild" from "**187.15s to 68.98s**" in rustc's `total`, profiled with `cargo +nightly build -p codex-core --lib -Z unstable-options --timings=json` and `-Z time-passes`; the PR links no CI run for these numbers.

**Risk**: **MEDIUM**. A profile setting trades build time against runtime and size; the guardrail requires measuring both.

---

### OPT94 — The .NET SDK Can Reconcile Unrelated Machine-Wide Workloads

<!-- METADATA
pattern: OPT94
impact: MEDIUM
class: data-driven
detector: manual
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,global.json"
fix_strategy: benchmark-isolated-dotnet-sdk
title_template: "The .NET SDK can reconcile unrelated machine-wide workloads"
-->

**Not auto-detected yet.** No audit phase emits this entry or claims to have checked it. Apply it manually using the audited repository's workload-installation logs and whole-job timings.

**Anti-pattern:** installing the required .NET workloads can reconcile unrelated machine-wide workloads. Logs must identify that work and its measured cost; a slow setup step or a machine-wide SDK path alone is insufficient.

**Fix recipe:** benchmark a pinned SDK installed with `actions/setup-dotnet` and `DOTNET_INSTALL_DIR` under runner temp. Explicitly install and verify the pinned required workloads, selected `dotnet` executable path, SDK version and installation mode. Directory existence does not establish a usable installation. Preserve the build, tests and packaging checks, and state which release paths the comparison actually exercised.

Compare whole jobs on equivalent runner hardware and separate cold/warm states. A before/after observation across revisions does not attribute every second to SDK isolation; name simultaneous changes and the sample size.

**Windows Installer caution:** restoring MSI-managed workload directories does not recreate installer state. Do not suggest that shortcut without a verified installation/restoration contract. This is not a prohibition on relocatable SDK or Xcode caches. Installed-folder caching has no standalone entry here.

**Sizing: uncredited.** No detector or sizing model; only the audited repository's comparable measurements can establish a saving.

**Risk: MEDIUM.** SDK resolution and installer state affect correctness as well as startup time; keep required platform and release validation.

---

### OPT104 — Rust Coverage Loads Unoptimized Debug Artifacts

<!-- METADATA
pattern: OPT104
impact: MEDIUM
class: structural
detector: critical-path
risk: LOW
affected_files: "Cargo.toml,.github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: rust-coverage-profile-override
title_template: "Rust coverage loads unoptimized debug artifacts"
-->

**TL;DR**: A measured long-pole step runs Rust coverage while Cargo's effective
test profile keeps the default full debug information and no optimization.
Coverage tests can repeatedly load a larger, slower library or plugin artifact.
Build only that loaded artifact without debug information and with optimization,
then keep the change only when test time improves and covered-line count stays
unchanged.

**Detection heuristic**: route from a measured critical-path job, never a flat
repository grep. The job's dominant measured step must be the workflow step that
directly runs `cargo llvm-cov` or `cargo tarpaulin` (including a pinned Cargo
toolchain such as `cargo +nightly llvm-cov`). The repository-root `Cargo.toml`
must leave the effective test profile at its debug/unoptimized defaults. Stay
quiet when `[profile.test]` (including values inherited from `[profile.dev]`)
disables debug information or enables optimization. V1 fails closed when the
manifest cannot be read, the step selects another working directory or manifest,
the command selects `--release` / `--profile`, a `CARGO_PROFILE_*` environment
override applies, or package-specific profile overrides make the loaded
artifact's effective settings ambiguous.

**Fix recipe**: identify the library or plugin artifact loaded by the coverage
tests and use a package-scoped Cargo profile override (or equivalent harness
flags) to set `debug = 0` / `debuginfo = 0` and an appropriate `opt-level` for
that artifact. Do not blindly switch the whole command to `--release`:
`cargo llvm-cov` normally reads its coverage-instrumented target directory.
Make the cache key include the profile settings.

**Mandatory guardrail**: on the same commit and runner class, record both the
coverage test's wall time and its covered-line count before and after. Keep the
change only when the covered-line count is unchanged. A broad profile change can
affect unrelated artifacts, so prefer a package-scoped override.

**Sizing: deliberately uncredited**. The dominant step's measured p50 is a
ceiling, not a forecast. No wall-clock or runner-minute saving is credited until
the before/after benchmark exists.

**Conservative rollout**: land one profile override at a time, confirm the cache
key changes, and sample subsequent coverage runs for time and coverage drift.


---

### OPT116 — The Test Database Is Rebuilt From an Empty Schema on Every Run

<!-- METADATA
pattern: OPT116
impact: HIGH
class: data-driven
detector: measured-test-schema-build
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,**/migrations/**,**/*.sql"
fix_strategy: reuse-test-schema-with-migration-coverage
title_template: "The Test Database Is Rebuilt From an Empty Schema on Every Run"
-->

**Detection:** A measured test-database build accounts for at least 20 seconds
and at least 15% of the drilled job. A dedicated schema step is matched to its
workflow command, including resolvable package scripts, and counts only when
the job builds its own database (a database service container, or a command
that creates or resets it) and runs a test suite afterwards. A step with a
`name:` is joined to its timed step through the workflow. A package script
whose owning package.json defines `pre` or `post` hooks for it, or whose owner
cannot be resolved, withholds the step time. Inside a Django or
pytest-django test step, the interval starts with the first creation line and
ends with the last completed migration; a suite's end or a second creation of
the same database starts a separate build, and only build intervals are
summed. Count application lines and distinct
worker databases. Report elapsed wall time for the interval so concurrent
worker activity is counted once. Missing timestamps or an unreadable
schema-build wrapper withhold the recommendation.

**Options, from lowest to highest risk:**

1. Load a framework schema or squash long-settled migrations. Rails can use
   `db:schema:load` and Django can use `squashmigrations`. Alembic can stamp
   the matching revision after loading its complete generated schema.
2. Reuse the database on persistent runners with a key covering all inputs.
   pytest-django supports `--reuse-db` and Django supports `--keepdb`.
3. Build once and clone per worker. PostgreSQL can clone from a template
   database without replaying its migrations for each worker.
4. When every schema and fixture input can be enumerated, restore a saved
   database dump or service image keyed on those inputs. Rebuild on a miss.
   Withhold this option for runtime-generated schema or migrations that invoke
   unenumerated data scripts.

**Keep migrations covered.** Apply changed migrations against the saved state
or rebuild from empty when a PR changes migrations or schema. Keep one full
from-empty run on the default branch. Preserve per-test transaction rollback,
truncation, or flush.

**Sizing:** The measured segment is a ceiling. Benchmark restore or template
cloning on the same runner class before counting time or compute saved.

**Sources:** [PostgreSQL template databases](https://www.postgresql.org/docs/current/manage-ag-templatedbs.html),
[pytest-django database reuse](https://pytest-django.readthedocs.io/en/latest/database.html#reuse-db-don-t-remove-the-test-database-between-test-runs),
[Django keepdb](https://docs.djangoproject.com/en/stable/ref/django-admin/#cmdoption-test-keepdb),
[Django migration squashing](https://docs.djangoproject.com/en/stable/topics/migrations/#migration-squashing),
and the [Rails schema-dumping guide](https://guides.rubyonrails.org/active_record_migrations.html#schema-dumping-and-you).

---

### OPT118 — Test files repeatedly create a jsdom environment

<!-- METADATA
pattern: OPT118
impact: MEDIUM
class: data-driven
detector: vitest-environment-phase
risk: MEDIUM
affected_files: "vitest.config.*,vite.config.*,jest.config.*,package.json,**/*.test.*,**/*.spec.*,**/*.cpuprofile"
fix_strategy: compare-alternate-dom-test-environments
title_template: "Test files repeatedly create a jsdom environment"
-->

**Detection:** In a drilled Vitest step, the native `Duration` line must time
`environment` at 20 seconds or more and above the `tests` phase. The resolved
config or the reported files' environment comments must confirm jsdom. Keep
computed and unreadable configurations and unrecognized summaries withheld.
Jest prints no equivalent phase time, so a drilled Jest step with a literal
jsdom configuration is an unsized observation.

**Sizing:** The reported environment phase is an uncredited ceiling on the
measured work. It may sum overlapping workers and some setup remains under
either environment. Benchmark the same files on the same commit and runner
class before attributing merge-wait or runner-minute savings.

**Options, from lowest to higher risk:**

1. Keep jsdom as the default. Put a reviewed batch of files in a second
   Vitest project using `happy-dom`. For Jest, use a second Jest config with
   an appropriate happy-dom environment adapter.
2. Run the same files and assertions in both environments over real PR
   traffic. Keep files on jsdom if an API or result differs. Check layout and
   measurement, form validation, navigation, MutationObserver timing and
   canvas where used.
3. Put files that use no DOM in the `node` environment. Preserve file and test
   counts and every assertion. Leave any file that needs weaker assertions
   on jsdom.

**Evidence:** Vitest and Bun document happy-dom as a supported environment.
This recommendation relies on the audited step's own measurements.

#### Computed-style selector matching in the tests phase

jsdom has a second cost that lands in the `tests` phase, not `environment`:
`getComputedStyle`. Testing Library role queries (`getByRole` checks
accessibility and visibility), `toBeVisible` and component positioning code
call it constantly, and jsdom answers each call by matching stylesheet rules
it cannot index, mostly ancestor-scoped ones.

**Detection (data-driven only):** The drilled step must be a jsdom Vitest step
whose `tests` phase is the largest of every reported phase, including any
printed after `environment` such as `prepare` (an environment-dominated run is
the finding above, and a job with such a step keeps that finding), or a Jest
step with a literal jsdom configuration.

- **Profiled.** A Chrome DevTools `.cpuprofile` in the checkout (from
  `node --cpu-prof`, Vitest worker `execArgv: ['--cpu-prof']`, or an inspector
  session) that contains jsdom frames and ran one of the step's own reported
  test files (a frame URL ending in that file's repository path) is read.
  Samples under jsdom's `getComputedStyle` or `matchesDontThrow`, or inside
  `nwsapi`, are computed style. When that share across the matching profiles
  is at least 25% and at least 5 seconds, the finding names the profiles and
  the share, and says the profiles are files in the checkout, not captured by
  the analyzed runs, so their age is unknown. Convert a captured flamegraph to
  `.cpuprofile` to use it. A smaller measured share reports nothing, even when
  the lead conditions below hold. A profile with no jsdom frame, no readable
  samples, wrongly typed fields or a cyclic call tree is ignored.
- **Unsized lead.** With no usable profile, a Vitest step whose `tests` phase
  is at least 30 seconds and at least half the summed phases, in a package with
  a `@testing-library/*` dependency, whose test files call `*ByRole` queries at
  least 100 times, and whose literal `setupFiles` (a string or an array of
  strings) import a global stylesheet (`.css`, `.scss`, `.sass`, `.less`) is
  reported as an unsized lead. Calls and imports inside comments do not count.
  An explicit `--config` path is read where it points. A computed
  `setupFiles` value, no setup file, or a Jest step stays quiet.

**Sizing:** The profiled share is an uncredited ceiling on the profiled CPU
this work could touch. The lead is unsized on both axes. Neither credits a
wall-clock or runner-minute saving before a matched before/after run.

**Fix recipe, from lowest to higher risk:**

1. Profile first. Confirm computed style and selector matching are the cost
   on one test shard before changing anything.
2. Lowest risk: pass `{ hidden: true }` to `getByRole` where visibility is not
   under test, and stop importing full global stylesheets into the test
   environment when tests do not assert styles.
3. Measure only: a scoped `getComputedStyle` shim in test setup that computes
   only the requested property sizes the cost. Do not ship a shim that reaches
   into jsdom internals.
4. Higher risk: a patched jsdom (`patch-package` or `pnpm patch`) that skips
   rules which cannot match and indexes rules by target, with a parity test
   comparing patched and unpatched output for every selector shape the app
   uses. Or run a newer jsdom or happy-dom side by side and list every failing
   test; pointer and hover media queries are a known difference.
5. A faster environment can expose tests that passed only because the old run
   was slow, such as asserting state before a prior request lands. Fix or
   remove each one explicitly. Never add retries or widen timeouts.

**Evidence:** A public writeup, [How we made our CI 3x
faster](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster) (December
2026), measured computed styles at about half of frontend test time. A
property-only shim cut test time 22% in their measurement. A selector-skipping
jsdom patch took their ~4,600-test suite on one 17-core machine from 3:17 to
2:37. A newer jsdom was about 20% faster there but failed 68 tests by reporting
a pointer device. These are their numbers, not a forecast for another
repository, and no default saving is derived from them.

```json report-defaults-contract
{
  "jsdom-minimum-environment-time": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt118_dom_environment.py:MIN_ENVIRONMENT_S": 20.0
    }
  },
  "jsdom-computed-style-minimums": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt118_dom_environment.py:MIN_PROFILE_SHARE": 0.25,
      "detectors/opt118_dom_environment.py:MIN_PROFILE_STYLE_S": 5.0,
      "detectors/opt118_dom_environment.py:MIN_LEAD_TESTS_S": 30.0,
      "detectors/opt118_dom_environment.py:MIN_LEAD_ROLE_QUERIES": 100
    }
  }
}
```

---

### OPT119 — Test suite rebuilds the web app for every test

<!-- METADATA
pattern: OPT119
impact: MEDIUM
class: data-driven
detector: pytest-fixture-app-build
risk: MEDIUM
affected_files: "**/conftest.py,**/test_*.py,**/*_test.py"
fix_strategy: build-stateless-app-parts-once-per-worker
title_template: "Test suite rebuilds the web app for every test"
-->

**Anti-pattern:** A function-scoped pytest fixture (the default scope) builds
a fresh web app for each test: it calls an app factory (`create_app()`,
`build_app()`, `make_app()`, `create_application()`, `app_factory()`),
constructs `FastAPI(`, `Flask(` or `Starlette(`, or calls `include_router` /
`register_blueprint` in a loop. The framework then rebuilds every route, its
request and response models and any registered schemas once per test. The
work is CPU-bound and runs inside the test phase, after collection, so the
pytest startup split (OPT78) does not see it.

**Detection:** Static lead, reported on a drilled pytest step. The repository's
`conftest.py` and `test_*.py` / `*_test.py` files are parsed (never imported or
run). A fixture fires only when its scope is the literal `function` default
and the call runs in the fixture body itself; an autouse fixture is named as
applying to every test. Only fixtures the pytest step can load count: files
inside the step's resolved working directory, or a `conftest.py` in one of its
ancestors. A step whose working directory cannot be resolved is withheld. A
pytest step is recognized by its command or its session banner, so a quiet
(`-q`) run counts. A default argument or decorator call (run once, when the
module loads) and a nested function (deferred) are not per-test work. A `session`, `package`,
`module` or `class` scope, a computed scope, a function that is not a fixture,
a per-test fixture that reuses an app built elsewhere, and a single
`include_router` call outside a loop stay quiet. A factory cached inside the
application (for example with `functools.lru_cache`) cannot be seen from the
fixture, so the finding is a lead to confirm, not a measurement.

**Sizing:** Withheld unless the drilled step's own output supports it. A
pytest `--durations` table sizes the lead only when setup is longer than the
call for more than half of the tests the session ran, for at least five tests,
the dominated setup rows sum to at least 20 seconds, and a reported fixture
reaches one of those tests (it is in the test module or an ancestor
`conftest.py`). The summed setup is shown as an **uncredited ceiling**: setup
times every fixture, not only the app build, and sums across parallel workers.
Each pytest run in a step is read against its own summary, never pooled.
When a step's complete table (`--durations=0`) shows call time at or above
setup time, the run's own data contradicts the lead and that step reports
nothing; later steps are still read. A top-N table (`--durations=10`) lists only
the slowest rows, so a call-heavy one leaves the lead unsized. With no table, the lead is
reported with its saving unsized.

**Fix recipe (safest first):**

1. Profile one shard (`py-spy record -- pytest ...` or
   `python -m cProfile -m pytest ...`) and confirm app construction is a large
   share of CPU.
2. Build the expensive, stateless parts (the route table, OpenAPI / Pydantic
   models, tool or plugin registries) once per worker process: a
   session-scoped fixture or a module-level memoized builder. Pass them into
   each per-test app so per-test state (database session, dependency
   overrides, settings) stays fresh.
3. Keep test isolation. Per-test dependency overrides and mutable app state
   must still be reset. Run the suite in random order (`pytest-randomly`)
   before and after the change and compare collected and passed counts.
4. Report the measured CPU share and the before/after job time. Leave the
   saving uncredited until it is measured on CI.

**Evidence:** A public writeup,
[How we made our CI 3x faster](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster)
(December 2026), measured one CPU-bound pytest job: rebuilding 266 routes and
their models per app instance cost about a third of a second and 18% of the
suite's CPU, and registering about 100 tool schemas per app cost another 10%.
Building both once per process, together with clearing the test database in
one statement (OPT120) and switching off the telemetry writer in tests
(OPT121), took a backend test job from 150 seconds to about 100. The writeup
gives no separate saving for this change. Those numbers describe that suite
only; they are never used as a default saving here.

**Risk:** MEDIUM. Sharing app parts between tests can leak state from one test
into the next (a dependency override, a mutated registry, cached settings).
Share only parts that are immutable after construction, and keep the
random-order comparison as the guardrail.

```json report-defaults-contract
{
  "app-rebuild-minimum-setup-time": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt119_app_rebuild_per_test.py:MIN_SETUP_S": 20.0,
      "detectors/opt119_app_rebuild_per_test.py:MIN_DOMINATED_TESTS": 5
    }
  }
}
```

---

### OPT64 — Repeated Workflow Attempts From Same Failing Job

<!-- METADATA
pattern: OPT64
impact: LOW
class: data-driven
detector: actions-run-attempts
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: repeated-workflow-attempts-from-same-failing-job
title_template: "Repeated Workflow Attempts From Same Failing Job"
-->

**Anti-pattern**: A workflow is repeatedly re-run (`run_attempt > 1`) because
the same job keeps failing or timing out. The earlier attempts are superseded by
the latest attempt, so their job minutes are bill waste once the retry exists.

**Detection heuristic**:

1. Sample all-status workflow runs and keep only runs whose `run_attempt > 1`.
2. Fetch each candidate run's jobs twice:
   - `GET /actions/runs/{run_id}/jobs?filter=all` to expose jobs from all attempts.
   - `GET /actions/runs/{run_id}/jobs?filter=latest` to identify the current attempt.
3. Compute the prior-attempt job delta as `filter=all - filter=latest`, preferring
   the job payload's `run_attempt` field and falling back to job-id set
   difference only when neither page is at the 100-job cap.
4. Emit a finding only when each credited prior attempt has the same unique
   dominant failed/timed-out job and that exact job name appears in the latest
   attempt. Equal top failures, mixed-cause attempts, missing latest-attempt
   matches, and generic retry volume are withheld.
5. Size runner minutes from the prior-attempt job durations only, scaled by the
   workflow's 30-day all-status run volume divided by the sampled all-status
   denominator. Wall-clock is zero because the credited attempts are superseded.
6. Rank (credit) a saving only when at least 3 sampled retried runs share the
   dominant failing job and that job failed again on every retry. A retry
   re-runs the same run, so the same commit: a job that failed and then passed
   is a flaky-test signal whose remedy is de-flaking, not a CI-config change
   (SKILL.md admission rule 3); a retry still running, cancelled or skipped may
   yet pass. Fewer runs, or any retry that did not fail again, emits the
   finding **advisory** as OPT48 is: no saving, not ranked, kept in
   the findings JSON with a `rerun_sample` stamp and wording that names how many
   retried runs it rests on. The renderer and `verify_report.py` hold findings
   written by older engines to the same minimum; missing or malformed retry
   outcomes remain advisory until a fresh collection establishes them. A
   carried-forward job from an older attempt never proves that the retry failed
   and its unchanged compute is not counted as retry savings.

**Fix**: Stabilize or de-flake the dominant failing job, or narrow the job so it
runs only when its signal is needed. Do not hide the failure or make the workflow
green by weakening required checks; the point is to remove repeated failed
attempts, not suppress the signal.

**Tier-2 render note**: This detector can promote only with measured
`post_completion_waste` evidence: the finding must name `run_attempt > 1`,
`filter=all`, `filter=latest`, the prior-attempt delta, the latest-attempt
match, and the exact dominant failing job name that reappears in every credited
prior attempt.

---

### OPT65 — Billing Rounding Waste from Tiny Matrix Legs

<!-- METADATA
pattern: OPT65
impact: LOW
class: data-driven
detector: actions-job-rounding
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: billing-rounding-waste-from-tiny-matrix-legs
title_template: "Billing Rounding Waste from Tiny Matrix Legs"
-->

**Anti-pattern**: A matrix fans out into many sub-minute legs. GitHub bills each
job with per-job minute round-up, so three 20-second legs bill as 3 minutes even
though their combined work is only 1 billable minute if handled inside one
off-spine runner allocation.

**Detection heuristic**:

1. Group sampled jobs by an exact trailing-parenthetical matrix base, e.g.
   `lint (a)`, `lint (b)`, `lint (c)` -> `lint`.
2. For each sampled run, compute the exact billing-rounding delta:
   `sum(ceil(job_seconds / 60)) - ceil(sum(job_seconds) / 60)`.
3. Emit only when the matrix base has at least three observed tiny legs, every
   credited occurrence is sub-minute, all credited occurrences are on the same
   known runner, and the combined credited leg p50 for each credited run is
   strictly below the workflow cluster floor. If the combined legs can reach the
   floor, withhold the finding because consolidation can serialize the merge gate
   and become wall-clock negative.
4. Scale the sampled billing-minute delta by the monthly volume for the sampled
   event scope divided by sampled successful runs. This credits only billable
   rounding waste, not runtime.

**Fix**: Do not blindly "merge matrix jobs." Only consolidate off-spine tiny
legs, or restructure shared setup / runner allocation so the merge-gating
matrix stays parallel. Avoid lowering `max-parallel` or adding an upstream
`needs:` stage for any matrix leg that can sit on the gate.

**Tier-2 render note**: OPT65 can promote only with measured rounding evidence
and a `below_cluster_floor` certificate. The finding must stamp
`wall_clock_p50_s=0`, `sizing_basis=measured`, the exact rounding formula in
`measured_signal`, structured `rounding_waste` samples that let
`verify_report.py` rederive the billable-minute amount, and affected jobs that
are the credited matrix legs rather than an ambiguous matrix base. It never
claims speedup; it credits only billing-minute round-up waste.

---

### OPT66 — SKU Arbitrage Ceiling from Expensive Hosted Runners

<!-- METADATA
pattern: OPT66
impact: LOW
class: data-driven
detector: manual
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
title_template: "SKU Arbitrage Ceiling from Expensive Hosted Runners"
-->

> **⚠️ REMOVED — pricing excision (2026-07-20).** OPT66 was a **dollar-only**
> pattern: it derived a published-rate *ceiling* (the $/mo you could avoid by
> moving a job to a cheaper same-core SKU) — never a credited saving. The
> 2026-07-20 pricing punt stripped every rate-derived surface from the skill, so
> the `actions-sku-arbitrage-ceiling` detector was deleted along with
> `scripts/billing.py` and `references/runner-rates.json`. Unlike the OPT49 /
> OPT51 CUTs, **no detector is retained** — the pattern has no meaning in
> a runner-minutes-only world and cannot be emitted. Per the retired-id rule (top
> of this file) the **id stays retired and is never reused**, so historical
> reports, evals, and fix-strategy strings never collide; the maintainers'
> pre-public development archive (#98 / #100) preserves the original detector
> and fix recipe for any future re-introduction.
> See CHANGELOG `[Unreleased] › Removed`.

---

### OPT68 — Broken Step Masked by `continue-on-error`

<!-- METADATA
pattern: OPT68
impact: MEDIUM
class: static
detector: yaml-path
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: broken-step-masked-by-continue-on-error
title_template: "Broken Step Masked by `continue-on-error`"
-->

**Anti-pattern**: A step has `continue-on-error: true` (or uses an action with built-in retry/upload semantics that silently fails) AND has been failing on every run for an extended period. The job stays green, the failure never surfaces in the dashboard, and the step continues consuming runner time for zero value. Three flavors are common:

1. **`continue-on-error` covering a real bug**: the step's command exits non-zero on every run (wrong arg, missing tool, deprecated API), but `continue-on-error: true` masks it.
2. **`codecov/codecov-action@v4` without a token**: emits `Token required - not valid tokenless upload` and fails, but `fail_ci_if_error` defaults to false. Coverage uploads simply don't happen.
3. **`github/codeql-action/upload-sarif` (or `dependency-review-action`) without GHAS enabled**: API returns `Code Security must be enabled for this repository`. The action exits 1, but workflow doesn't fail (continue-on-error or upload built into analyze step).

**Detection heuristic**:

1. Read per-job logs from `gh api repos/{owner}/{repo}/actions/jobs/{job_id}/logs` (downloaded by `collect_runs.py --with-logs`) for recent successful job runs.
2. For each step in each job, scan the log section for that step looking for error tokens: `Error:`, `error:`, `FAILED`, `failed`, `Token required`, `Code Security must be enabled`, `not valid`, `Permission denied`, `404`, `Unauthorized`, `command not found`.
3. Cross-reference the step's `continue-on-error` setting in the workflow YAML. If the step both has `continue-on-error: true` AND the log shows an error token, flag it.
4. ALSO flag actions with built-in silent-failure modes when the prerequisite is missing:
   - `codecov/codecov-action@v4` step + no `secrets.CODECOV_TOKEN` reference in the workflow → likely silent failure
   - `github/codeql-action/upload-sarif` (or any action that uploads to GHAS) + repo doesn't have `security_and_analysis.advanced_security` enabled
   - `actions/dependency-review-action` on a non-GHAS repo

**Recommendation pattern**: "Step `<name>` has been silently failing in the last N runs (cite log lines). Either fix the underlying issue or remove the step. Currently consuming `<seconds>`s/run for zero value."

**Fix strategies**:

- If the step is genuinely useful: fix the root cause (add the missing token, enable GHAS, fix the broken command).
- If the step is dead weight (token won't be added, GHAS not on the roadmap): delete the step.
- Never recommend "just turn off `continue-on-error`" without addressing the failure — that just turns silent failure into loud failure on every run.

**Real-world example (blen-starter-kit deep-scan)**: `ci.yml` has 3 separate `codecov/codecov-action@v4` steps. None have `secrets.CODECOV_TOKEN` referenced anywhere. Logs show `Token required - not valid tokenless upload` on every run. Each step costs ~3-5s × 3 jobs = ~12s/run × workflow run frequency. Easy delete.

**Risk**: LOW (deletion) or MEDIUM (rewrite). Always check whether the failing step is the only thing producing a downstream artifact (e.g., a coverage badge that the README uses). Most of the time, "silently failing for months" means nobody downstream noticed — safe to remove.

---

---

### OPT69 — Dead Workflow Env Vars / Config

<!-- METADATA
pattern: OPT69
impact: LOW
class: static
detector: yaml-path
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: dead-workflow-env-vars-config
title_template: "Dead Workflow Env Vars / Config"
-->

**Anti-pattern**: A workflow declares an environment variable, secret, or config option that is not consumed by any code in the repo. Common causes: a feature was removed but the env var wasn't cleaned up, a test was rewritten and the skip-flag was forgotten, a stale env var was inherited from a template repo.

**Detection heuristic**:

1. Enumerate every `env:` block in workflow YAML — both workflow-level and step-level.
2. For each env var name (e.g., `SKIP_DB_TESTS`, `MOCK_PAYMENTS`, `DISABLE_TELEMETRY`, `LEGACY_AUTH`), grep the repo for case-sensitive use:
   - Code: `os.environ.get('SKIP_DB_TESTS')`, `process.env.SKIP_DB_TESTS`, `std::env::var("SKIP_DB_TESTS")`
   - Config: `${SKIP_DB_TESTS}` in `.env*`, `docker-compose*.yml`, `Makefile`, shell scripts
   - Tests: `pytest.mark.skipif(os.getenv('SKIP_DB_TESTS'))`
3. If grep returns zero hits AND the var is set to a non-secret literal (so it's not a deploy-time config), flag as dead.
4. Skip secrets passed via `${{ secrets.X }}` — those may be consumed by external services and aren't grep-able locally.

**Fix**: Delete the env var. Add a follow-up audit suggestion if the deletion uncovers further dead config (e.g., the workflow step that sets the var is now itself dead).

**Saving math**: Per-deletion saving is small (~0ms), but the cumulative readability benefit + reduced confusion for future contributors makes it worth flagging at LOW severity. Aggregate across all dead vars in the report (e.g., "5 dead env vars across 3 workflows — delete in one PR").

**Real-world example (blen-starter-kit deep-scan)**: An env var like `SKIP_DB_TESTS: "true"` was found in `ci.yml` but no Python or shell code in `apps/api/` reads it — the test runner uses a different mechanism. Safe to delete.

**Risk**: LOW. The grep should be case-sensitive and include both `${VAR}` and `$VAR` syntax variants. Verify the var isn't used as a deploy-time secret being passed to a downstream system (Vercel env, CloudWatch dashboard variable, etc.) — those uses won't grep locally.

---

---

## Category 14: Structural / Critical-Path Levers

These patterns are a **different class** from everything above. The catalog
patterns OPT1–OPT69, OPT76, OPT77, OPT79, OPT80, OPT81, OPT82, OPT86, OPT88–OPT91, OPT93, OPT94, OPT96, OPT97, OPT98, OPT100, OPT101 and OPT103 are *hygiene*: each is a named,
locally-checkable defect with
a mechanical, low-risk fix, detected by matching workflow YAML against the
catalog. OPT81, like OPT79 and OPT80, is derived from run history rather than matched against YAML, and its A2 advisory is risk MEDIUM. On real repos almost every hygiene hit moves **~0 developer
wall-clock** — the true bottleneck is usually a check that is *working as
intended* but is simply the slowest thing on the critical path, with no catalog
match.

Structural patterns attack exactly that gap. They are **not** detected by
declarative YAML matching; they are **routed** from the measured critical path
(`collect_runs.py` decomposes the long-pole job, cross-references required
checks, and finds shared/redundant work), and the final lever framing is written
by a per-candidate reasoning step. They carry an OPT-id so the report and tests
stay catalog-keyed, but the catalog is no longer the only thing that can produce
a finding.

Most of them (OPT70–OPT75) are routed by the deterministic structural router in
`collect_runs.py`. **OPT83** and **OPT84** are each routed by a structural pass over each drilled pole's
per-step decomposition and its workflow YAML (not by the log leaves) and emit a
finding with its own card; OPT84 also reads the repo's `package.json` scripts and tool versions. **OPT87** and OPT74 remain listed as structural patterns without a detector. **OPT78** and **OPT85** are routed instead by drill-time leaf detectors over
the long pole's captured log (ARCHITECTURE §12.3), corroborated against the repo's
test-runner config. It emits no finding record, so the render boundary's `Risk`
row and banner never see it: its HIGH risk is stamped on the pole's drill-down
and its intent check, guardrail and rollout ride in its agent prompt. `scan.py`
reports it as having no critical-path router so its coverage is never overstated.

**The cost of the higher leverage is higher risk.** A hygiene fix at worst does
nothing. A structural change can **degrade correctness** — drop coverage, turn a
real failure into a false green, diverge from the shipped artifact. So every
structural pattern declares a **risk** rating, a **mandatory guardrail**, and a
**conservative rollout** in its METADATA, and the report ranks on savings AND
risk as **separate axes**: a high-savings/high-risk candidate can sit *below* a
boring safe one. A structural finding is NEVER presented as a safe quick win.

`risk` values: `LOW` (mechanical, reversible, no correctness exposure) <
`MEDIUM` (changes a signal/trigger; reversible but can drop a check developers
rely on) < `HIGH` (can silently change what is built/tested/shipped —
correctness exposure). The report's ranking demotes by risk so the rule is
visible and a future edit can't quietly re-promote a HIGH-risk lever into the
quick-wins list.

<!-- Alias anchor: findings files stamped before the GFM anchor fix link this older slug; keep it so those deep links still land. -->
<a id="opt70--scope-the-build-test-to-only-what-changed"></a>

### OPT70 — Scope the Build/Test to Only What Changed

<!-- METADATA
pattern: OPT70
impact: HIGH
class: structural
detector: critical-path
risk: HIGH
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: scope-build-test-to-changed
title_template: "Scope the long-pole build/test to changed targets"
-->

**TL;DR**: Your slowest job rebuilds and re-tests the whole project on every PR, even when the change touched only a small part — it could run just the parts that changed instead.

**Anti-pattern**: A build or test job that always processes every package / module / test file regardless of the PR diff, in a repo whose tooling supports change-scoped execution (a Turborepo/Nx/Bazel/Gradle workspace, or a test runner with a `--changed`/`--onlyChanged`/affected mode). The redundant-work ratio (build+install time ÷ the work actually exercised by the diff) is high — see OPT72.

**Detection heuristic** (routed, not YAML-matched):

1. The job is on the measured critical path (top of the PR check-runs list).
2. Its dominant step is a `build` or `test` category step (from the step-duration decomposition), and the redundant-work ratio is not high enough to route to OPT72.

The deterministic router stops there — it routes on **dominant category alone**, it does **not** inspect the repo's build config. Confirming a scoping mechanism exists is a per-candidate **reasoning step**, not part of detection:

3. *(reasoning step, not auto-detected)* Before recommending the scope, verify the repo's tooling supports change-scoped execution (`turbo.json` / `nx.json` / `WORKSPACE` / `settings.gradle` present, or a `--changed`/`--onlyChanged`-capable test runner). If no such mechanism exists, this candidate is not actionable as written.
4. *(reasoning step for import-graph selectors)* Measure the selection over recent merged PRs in the local checkout. For each merged PR in the sample, run the repo's own selector against that PR's merge base and record the test files it picks. State the denominator, the number of PRs where it picked fewer test files than the full suite, and the most-often-selected test files with their selection counts. That count is an upper bound on the selectable share in the safety bar below, which also requires the smaller run to keep the full-run result. If few PRs got a smaller selection, check whether the most-often-selected tests import a broad entry point such as the root router or app bootstrap. When the selector cannot be run on the checkout (dependencies not installed, a merge base missing from the clone's history, no merged PRs in the sample), write `selectable share: unmeasured (<reason>)`, do not estimate it from file counts, import structure or the cited public posts, and name no wide importers.

**Why this is the most dangerous lever in the catalog.** Scoping trades correctness headroom for speed. Concretely it can:

- **Miss an undeclared / transitive dependency.** If the dependency graph the scoper reads (`turbo` task graph, `nx` project graph, `package.json` deps) is incomplete — a runtime `import`, a generated file, a path alias the graph doesn't know about — a change can affect a target the scoper marks "unaffected", and the gate passes without testing it.
- **Silently drop coverage.** A "speedup" that runs fewer tests is indistinguishable, in green-CI terms, from a real speedup — until a bug ships. The coverage regression is invisible in the metric you're optimizing.
- **Turn a build/import error into a false pass.** In any exit-code-driven gate, if the scoper resolves "nothing affected" it exits 0 — so a broken import or a build error in an "unaffected" area reads as a green check.
- **Diverge from the shipped artifact.** Testing unbuilt source while production ships `dist/` (subpath exports, build-time defines, custom transforms, `tsconfig` path remapping) means the gate validates something the user never runs.

**Fix recipe**: Adopt change-scoped execution for the dominant step, with the mandatory guardrail below. Keep the existing checkout for tests, including GitHub's synthetic merge commit if that is what the job already checks out. Never switch the tested ref to get comparison history.

1. **First option when only listing changed files: two commits.** Use `fetch-depth: 2` and `git diff --no-renames --name-only HEAD^1 HEAD` only on a `pull_request` event that tests the default merge commit (no explicit `head.sha` checkout). Verify `git rev-list --parents -n 1 HEAD` lists exactly two parents. Keep both paths of a rename by treating it as a deletion and an addition. The selector must accept an explicit pair of commits, and the PR must target the branch the selector is meant to compare against. A stacked PR that needs comparison against the default branch still needs the merge base. Check that no later step reads older history, such as blame, tags, or a changelog. Before switching, compare the changed-file lists from both methods on several recent PRs, including a rename, a lockfile change, and a PR whose base branch has moved. If a condition fails or the lists disagree, use the merge-base path.
2. **Merge base: blobless history.** Use `git fetch --filter=blob:none` to fetch the PR head and its target branch into comparison refs without changing `HEAD`. The blob filter defers file contents until Git needs them and does not deepen a shallow checkout. With a shallow checkout, use a targeted `git fetch --unshallow --filter=blob:none` of both refs to get their commit history without fetching every historical blob.
3. **Alternative: deepen a shallow fetch.** If blobless history is unavailable or insufficient, fetch both refs shallowly, then deepen both with `git fetch --deepen=<n>` in steps until `git merge-base` returns a commit. A plain `fetch-depth: 1` checkout alone cannot resolve an ordinary diverged PR's merge base and can break changed-only selectors.
4. **Fallback: full history.** Use `fetch-depth: 0` without the filter only if the targeted routes cannot establish a merge base. If the fetch or merge-base resolution ultimately fails, fail the job or run the full suite; never select nothing.

For the merge-base options, run `git merge-base <fetched-pr-head> <fetched-target-ref>`. Use the resulting commit as `base`, rather than the target branch tip. Use that same base for `turbo run build test --filter="...[$base]"`, `nx affected -t build test --base="$base"`, `vitest --changed "$base"`, or `bun test --changed="$base"`. Check that the merge-base command succeeds and returns a commit before launching any selector. If fetch or resolution fails, fail the job or run the full suite; never select nothing because the base could not be resolved.

**Fail closed:** when scoping is done by a detector job whose output gates other jobs via `needs:`, an always-running verdict job must check the detector and every intermediate job whose failure can suppress a required suite. Listing them in `needs:` is not an assertion. Accept a skipped suite only after successful detection with a valid explicit unchanged output; reject failures and cancellations, including an unchanged output written before failure. A strict suite-success assertion is right only when a suite is never skipped on purpose; with intentional skips it turns every unchanged PR red. In-job affected-only runners (`turbo --filter`, `nx affected`, `vitest --changed`, `bun test --changed`) need no verdict job, but a failed changed-set computation must fail the job or run everything, never count as "nothing changed".

**Run everything when the ground shifts:** bypass scoping and run the full set on changes to any of these inputs:

- Dependency lockfiles, including package-level lockfiles.
- Scoping tool configuration such as `nx.json`, `turbo.json`, `pnpm-workspace.yaml`, or the root `package.json`.
- Test-runner config and setup files, including indirect config files the runner loads.
- TypeScript project files (`tsconfig*.json`).
- Workflow files under `.github/workflows/**`.
- Generated code or the inputs that regenerate it, such as an API schema.
- Runtime-read inputs no test imports, such as environment files, filesystem fixtures, or data loaded from disk.

For Vitest, include these repository-specific paths and globs in [`forceRerunTriggers`](https://vitest.dev/config/forcereruntriggers). Setting the option replaces Vitest's defaults (the `package.json` and Vitest/Vite config triggers), so keep them by spreading `configDefaults.forceRerunTriggers` from `vitest/config`, along with any triggers already configured. For other runners, use a path check before the selected run to decide whether to run everything. Treat an unreadable diff or an unclassifiable shared input as requiring the full run.

**A full run after merge:** A full merge-queue run that every change must pass counts as this safety net, because it tests the exact commit that lands. Otherwise (no queue, a queue some people can bypass, or a queue run that is itself scoped), run the unscoped full suite on every push to the default branch, or at least on a schedule. Follow [OPT90's post-merge guardrail](#opt90--every-pull-request-pays-for-coverage-that-could-run-after-merge): every merged commit must be covered, failures must reach an owner, and a release must not ship a commit the full suite has not passed.

**Test the skip logic once:**

1. Make a throwaway branch with a change the scoper should catch, such as a change in a shared package.
2. Confirm that the affected jobs run.
3. Then make a change that is deliberately hidden from the scoper's dependency graph, and confirm the run fails or runs everything rather than going green with nothing tested.

**Runtime map for wide importers:** Consider a second selector only if reasoning step 4 measured
a handful of tests selected on most PRs because they import a wide entry point. For those tests only,
use a map of the source files each actually executed, recorded with coverage on a
full run. Every other test keeps the import-graph selector. Refresh the map on
every full run on the default branch and record the code revision it describes.
Run the mapped tests whenever the map is missing, older than the code it describes,
or cannot account for a changed file or a newly added test.

Apply the full-run bypasses and parallel rollout below. Run the full suite in the
merge queue or on every default-branch push. Deliberately hide a real change from
the scoped selector and confirm the scoped gate goes red before relying on it.
Compare pass/fail and coverage with the full run. Keep the existing selector or
full suite if the coverage map cannot preserve that result.

The [public sources in issue #510](https://github.com/starslingdev/skills/issues/510)
describe a wide-importer case and a runtime map, without stating how the map was
built or giving it a separate saving. The reported aggregate CI result covers
five changes. Measure any saving for this recipe on the audited repository.

**Mandatory guardrail (this pattern is invalid without it)**:

1. **Full fallback on resolution error.** If the scoper errors, can't resolve the graph, or returns an empty set on a non-trivial diff, run the **full** build/suite. Never let "couldn't figure out what changed" become "ran nothing → green".
2. **Distinguish a build error from a test failure.** A non-zero exit from graph resolution / compilation must fail the gate, separately from "the scoped tests ran and failed". Don't collapse both into one exit code the scoper can zero out.
3. **Output-diff before adoption.** Before cutting over, run scoped and full in parallel and diff the artifact/coverage set; adopt only when they match on the dimensions that matter (built outputs, covered files).
4. **Bypass scoping for shared inputs.** Every trigger in "Run everything when the ground shifts" must run the full set, even when the scoper reports no affected targets.
5. **Keep an unscoped safety net.** The full suite must run in a merge queue every change must pass, or otherwise on every push to the default branch or at least on a schedule, with OPT90's post-merge guardrail enforced. Test the skip logic above before relying on it.

**Qualify the selector before relying on it.** Follow the [test selection safety checklist](https://github.com/starslingdev/skills/blob/main/skills/ci-speedup/references/test-selection-safety.md) for renames, deletions, empty plans and shadow-run evidence. Keep a full-run switch after cutover. Apply its reuse and shadow-mode rules before extending the selector.

**Conservative rollout (REQUIRED)**: Run the scoped job **in parallel with** the existing full job for **N runs** (≥1–2 weeks of PR traffic), comparing pass/fail and coverage on every PR. Cut over only after the scoped job has matched the full job across the diff distribution — including at least one PR that touches a shared/base package. Even after cutover, keep the unscoped full job in a merge queue every change must pass, or otherwise on every push to the default branch or at least on a schedule, under the guardrail above.

**Measurable safety bar (REQUIRED)**: Evaluate at least the last N merged PRs and report the selectable share: how often the scoped set was smaller while still matching the full run. Deliberately plant a defect in a supposedly unaffected dependency and replay known red commits; the scoped gate must still turn red. Audit changed tests, data-file edges and test neighbours that may sit outside the declared dependency graph. If the scoped run cannot preserve these failures and the full result set, it is not a speedup.

**Sizing**: population-weighted Δ wall-clock = (dominant-step p50 − the scoped-run floor) × the share of PRs whose diff is narrow enough to scope, capped at the cross-workflow critical-path floor (the next-slowest check still gates the PR). Never size this off the single best-case PR.

**Evidence**: Two public posts linked in [issue #510's evidence](https://github.com/starslingdev/skills/issues/510) describe these selectors. The Vitest post describes using the merge base with full runs for non-imported inputs, in the merge queue, and on the default branch. The Bun post reports passing the PR's Git merge base to `bun test --changed=<base>`. Neither post measures a separate saving from that selector.

**Risk**: **HIGH** — correctness exposure. NEVER list as a quick win.

---

---

### OPT71 — Expensive Non-Required Check on the Critical Path

<!-- METADATA
pattern: OPT71
impact: HIGH
class: structural
detector: critical-path
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: expensive-non-required-check
title_template: "Expensive non-required critical-path check (de-scope, gate, or speed up)"
-->

**TL;DR**: One of the slowest checks holding up your PRs isn't even required to merge. If it's just advisory (a comment or preview), stop running it on every PR; if it's a real test, speed it up instead — don't turn it off.

**Anti-pattern (the de-scope case)**: A workflow that runs on every `pull_request` activity type (including `synchronize` — every push) and sits at/near the top of the measured critical path, is absent from the required-status-check list, AND whose output is genuinely advisory (a size-diff comment, a preview deploy, a non-blocking lint annotation) - so the developer's wait on it is pure friction. **This case alone is safe to de-scope.** A non-required check that actually runs tests or validates a build is NOT this anti-pattern: it is load-bearing developer signal even when branch protection doesn't list it, and the lever is to make it faster, not to stop running it.

**Detection heuristic** (routed):

1. The check is on the measured critical path (high p50 in the PR check-runs).
2. Cross-reference the repo's required checks: `gh api repos/{owner}/{repo}/rulesets` and `gh api repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks`. The check name is **not** in that set. (When the required-status data is missing OR only partially readable — common when auditing a repo you don't own, branch protection returns 404 — required-status is **unknown**; the router does NOT assert "non-required" and does NOT emit OPT71. It surfaces "required status unknown" rather than recommend de-scoping a check that might gate the merge.)

The router stops at (1)-(2). Consumer enumeration is a mandatory **reasoning-step precondition**, not part of detection:

3. *(reasoning step, not auto-detected)* **Enumerate the result's consumers** before recommending anything: does anything `needs:` this job, does a later step read its output, is there a downstream comment/label/deploy? A check that *looks* advisory but feeds a required aggregator is required-in-effect.

**Fix recipe**: Once consumers are enumerated and the check is genuinely advisory, the options in increasing aggressiveness are: (a) **narrow the trigger** — drop `synchronize` so it runs once per PR open/ready, not on every push; (b) **gate it** behind a `paths:` filter or a label so it only runs when relevant; (c) **make it advisory-async** — move it to run post-merge / on a schedule and post its result without blocking the PR. Pick the least aggressive option that removes the wait.

When the workflow literally declares job-level `continue-on-error: true` and a complete required-check read excludes that job's check, the hand-off routes directly to (c). Decide first whether the job is meant to gate; if it is, make its failures fail the job instead of moving it. Otherwise, moving a job that cannot block the merge off the PR trigger changes what the developer waits on, not what verifies the merge. Keep the job and its output, and keep `continue-on-error` during the move. A partial or unavailable required-check read only asks the maintainer to confirm the check is not required; it never unlocks this route.

**Risk**: **MEDIUM** — reversible, but narrowing a trigger can drop a signal developers actually use (a preview URL they click, a size comment they read). Confirm with the consumers enumeration; if anyone relies on it per-push, prefer making it async over removing it.

**Guardrail**: Never de-scope a check whose required-status is **unknown** (branch-protection 404). Keep the advisory output reachable (async comment) rather than deleting it outright. The declared-advisory route never deletes the job or removes its `continue-on-error`; if the job was intended to gate, correct that declaration and keep it on the PR path.

**Rollout**: Change the trigger on a branch, watch one week of PRs, confirm no one re-requests the dropped signal, then keep.

**Reporting contract — the Δ wall-clock is a DE-SCOPE CEILING.** The sized
`wall_clock_p50_s` is the wait removed *only if the check is dropped from the PR
path* — the maximum, realized only in the (safe) advisory case. Because the
detector can't classify advisory-vs-real, the report treats this saving as a
**ceiling by default**: the finding still RANKS by it (it IS the bottleneck, so
it leads the report), but the Δ wall-clock renders as a ceiling and is **NOT
counted in the saving total**. The fix step sets **`descope_recommended: true`**
on the finding ONLY when it confirms the check is genuinely advisory and
recommends de-scoping — that promotes the ceiling to a credited win. For a real
gate ("speed it up instead"), leave it unset: the realized saving is the
speed-up amount, which OPT72 / the cache family size separately, not this
de-scope ceiling.

---

---

### OPT72 — Redundant-Work Ratio (build/install ≫ payload)

<!-- METADATA
pattern: OPT72
impact: MEDIUM
class: structural
detector: critical-path
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: redundant-work-ratio
title_template: "Long pole spends most of its time on setup, not the actual work"
-->

**TL;DR**: Your slowest job spends most of its time building and installing, and only a little on the tests it actually exists to run.

**Anti-pattern**: A critical-path job whose `dominant_setup_or_build_step_time ÷ payload_step_time` ratio is high — the install/build steps dwarf the test/lint/scan step that is the job's actual purpose. Common shape: a monorepo job that `pnpm install && turbo run build` the whole tree, then runs one package's tests.

**Detection heuristic** (routed): from the step-duration decomposition of a critical-path job, compute `(sum of checkout+install+build+setup step p50) ÷ (sum of test+scan+package step p50)`. The router flags when this ratio exceeds 2× and the dominant step is itself a build or test step. The redundant build/install is the candidate to scope (OPT70) or warm-cache.

**Fix recipe**: Two paths, different risk. (a) **Scope the setup** to what the payload needs — only build the packages the tested package depends on (`turbo run build --filter=<pkg>...`). This inherits OPT70's HIGH-risk correctness guardrails (a missed transitive dep means testing against a stale build). (b) **Warm-cache the setup** — make the redundant build a cache restore (dependency cache, build cache keyed on inputs) so each run pays seconds, not minutes. Path (b) is the **safe default**: it removes the *cost* of the redundancy without removing the redundancy itself, so correctness is unchanged.

**Risk**: **MEDIUM** as written (warm-cache path is LOW; scope-the-setup path escalates to OPT70's HIGH). The report should prefer the cache path unless the user explicitly accepts OPT70's correctness rollout.

**Guardrail**: If recommending the scope path, carry OPT70's full guardrail (full-build fallback, output diff). If recommending the cache path, verify on ephemeral runners that the cache actually restores warm (an `actions/cache` hit that the tool re-validates from scratch is not a saving — see OPT8).

**Rollout**: Cache path — ship and measure warm-vs-cold step time over 5 PRs. Scope path — OPT70's parallel-run rollout.

---

---

### OPT73 — Shared Sub-Step Across Critical-Path Jobs (cluster-floor lever)

<!-- METADATA
pattern: OPT73
impact: HIGH
class: structural
detector: critical-path
risk: LOW
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: shared-substep-floor
title_template: "A shared step recurs across the whole cluster — fix it once, lower the floor"
-->

**TL;DR**: The same named step re-runs in several jobs that execute at the same time (the evidence names the step and its cost in each job) — speeding up that one step lowers all of those jobs at once.

**Anti-pattern**: A normalized step (same name/category — e.g. `pnpm install`, `setup toolchain`, `build base image`, `restore deps`) that appears in ≥2 of the jobs in the critical-path cluster, each paying its full cost independently. Cutting one job's copy leaves the others gating the run.

**Detection heuristic** (routed): across the cluster jobs (the long pole plus every job within striking distance of it — the floor band), normalize step names (strip matrix args, lowercase, category-classify) and find a step category that recurs in ≥2 cluster jobs with material p50 in each. That step is a floor-lowering candidate.

**Fix recipe**: Make the shared step cheap **in every job that runs it** — a warm dependency/build cache keyed so all cluster jobs hit it, a prebuilt base image they all pull, or a `setup-*` `cache:` shared across jobs. The saving is credited across **every** cluster job containing the step (the floor drops by the per-job saving), not just the long pole — that's what makes it beat the floor. (Avoid the serial-gate trap: do NOT consolidate the shared step into one upstream job the others `needs:` — that adds wall-clock behind a serial gate, see OPT14/§4. Lower the floor by making each parallel copy cheap, not by serializing.) When the jobs repeating the step are few and the shared setup is large, the opposite move can win: merge them into one job and run their payloads as a `parallel:` step group inside it, so the setup is paid once (OPT77's fix covers the syntax, the runner requirement and the limits).

**Risk**: **LOW** — caching a shared setup step is mechanical and reversible, and changes no test/build semantics. (Escalates only if the "shared step" is itself a build whose caching could serve stale outputs — then carry a cache-key-correctness check.)

**Guardrail**: Verify the cache key captures the step's real inputs (lockfile, toolchain version, source the build reads) so a warm hit never serves stale artifacts. On ephemeral runners, confirm the cache restores warm (OPT8).

**Rollout**: Ship the shared cache, measure the floor (second-tallest job p50) before/after across 5 PRs — the wall-clock win shows only when the whole cluster comes down.

---

---

### OPT74 — Trust-Boundary-Forced Cold Work (producer/consumer split)

<!-- METADATA
pattern: OPT74
impact: MEDIUM
class: structural
detector: critical-path
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: trust-boundary-cache-split
title_template: "Untrusted fork-PR job redoes cold work it can't cache securely"
-->

**TL;DR**: A fork PR can only *restore* what the base branch already published — anything it saves is scoped to its own pull request — so where the warm asset is behind repo secrets, or nothing on the base branch publishes it under a key the fork can compute, every fork PR redoes the full install/build from scratch.

**Anti-pattern**: A fork-PR-triggered job on the critical path whose setup can't be warm because the trust boundary denies it. Two constraints, routinely confused — keep them apart. **Save side**: a `pull_request` run saves into the merge ref's scope (`refs/pull/.../merge`), and per GitHub's dependency-caching reference such a cache "can only be restored by re-runs of the pull request" — so a fork PR warms nothing but itself. (This binds same-repo PRs identically; it is not what makes a fork colder.) **Restore side**: a fork PR **can** read the base branch — "If a workflow run is triggered for a pull request, it can also restore caches created in the base branch, including base branches of forked repositories" (same reference) — so a base-branch entry keyed on something the fork can compute, such as a lockfile hash, **does** hit, and a job like that is not this anti-pattern. What is fork-specific is what the fork cannot reach at all: it runs with a read-only `GITHUB_TOKEN` and **no repo secrets**, so a secrets-gated remote build cache (Turborepo/Nx Cloud, a registry-backed BuildKit cache, a private base image) is unavailable to it, and it cannot restore an upstream *feature* branch's own scope. Where the warm asset sits behind one of those, trust-boundary-forced cold work is structural, not a missing-cache hygiene bug.

**Detection heuristic** (routed): the job runs on `pull_request` (fork-reachable, not `pull_request_target`), has a high setup/build floor, and its warm asset is one a fork cannot reach — a secrets-gated remote cache, or a scope no fork run can restore. **Gate on this first, or the pattern fires on repos that are already warm:** check whether a trusted trigger (`push` to the base branch, or `schedule`) already publishes a GitHub Actions cache entry under a key the fork can compute — `actions/setup-*` with `cache:` enabled, or `actions/cache` on a `push` job, keyed on a lockfile hash, is the common case, and it restores fine on a fork PR. If such an entry exists, OPT74 does not apply. Where it doesn't, the cold setup is the addressable cost — but the naive fix (let the fork write the shared cache) is a **cache-poisoning** vector.

**Fix recipe**: **Trusted-producer + read-only-consumer split.** **First confirm one isn't already there** — if the base branch already publishes a restorable entry under a consumer-computable key, the split is in place and a second producer changes nothing. Otherwise: a trusted workflow (`push` to the base branch, or `schedule`) builds the shared dependencies/base image and publishes them **keyed by a ref the consumer can compute** (base-branch SHA, lockfile hash). The untrusted fork job **restores read-only** with a **local fallback**: on a cache miss it does the cold work rather than failing, so a fork PR is never blocked on the producer. The producer's output must be **content-addressed and validated** (the consumer recomputes/verifies the key from its own inputs) so a poisoned cache entry can't be served to the trusted side.

**Encode the cache-poisoning guardrails generally**: never let an untrusted job **write** a cache/artifact the trusted side reads; key shared artifacts by an input the consumer independently derives (not an attacker-controlled branch name); validate restored content before use; and keep the fallback path (cold build) always available so availability doesn't depend on the producer.

**Risk**: **MEDIUM** — security-sensitive. A careless split (untrusted job writing the shared cache, or trusted job consuming fork-produced artifacts) introduces a supply-chain hole worse than the slow CI it fixes.

**Guardrail**: The poisoning guardrails above are mandatory, not optional. If the split can't be made read-only-for-untrusted, do NOT recommend it — keep the cold work.

**Rollout**: Stand up the trusted producer first, confirm the consumer restores warm on same-base PRs and falls back cold on a forced miss, then measure.

---

---

### OPT75 — Long Pole: Optimize or Relocate the Dominant Step

<!-- METADATA
pattern: OPT75
impact: HIGH
class: structural
detector: critical-path
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: decompose-inherent-cost-pole
title_template: "The long pole's time is one addressable step — speed it up or move it off the PR path"
-->

**TL;DR**: The slowest check holding up your PRs has no off-the-shelf hygiene fix, but almost all its time goes to a single step you can target directly — shard/parallelize a test, cache an install, scope a scan, or (for a fileless check you can't edit) move it off the PR trigger. The fix is whatever the measured dominant step calls for; this lever just refuses to dead-end.

**Anti-pattern**: The report's old dead-end — "the gating check has no matching optimization pattern, so cutting wall-clock here is outside this catalog." That stops exactly where the leverage is. A long-pole job is almost never uniformly slow; it's checkout + install + build + the actual test/scan, and usually **one** of those is the bulk.

**Detection heuristic** (routed): decompose the long-pole job into steps (`_step_durations`), classify each by category (checkout / install / build / test / scan / package / setup), and find the **dominant** step and its share of the job. OPT75 is the NEUTRAL catch-all — it carries no presupposed remedy (never "decompose/split" or "scope/drop your tests"), so the fix step is free to land on the right lever (parallelize, cache, scope, relocate) from the measured behaviour. A **build**-dominant pole routes to OPT72 (cache) or OPT70 (scope) instead; everything else — **test** (shard/parallelize, NOT the HIGH-risk "drop tests"), install, setup, scan, format, package, and fileless checks — routes here.

**Fix recipe** (reasoning step — picks the concrete remedy for *this* repo's tooling; these are NOT emitted as distinct findings by the detector): route the dominant category to a concrete lever —

- dominant = **install / checkout / setup** → a caching / shallow-fetch / pin lever (often LOW risk; see OPT73 if shared across the cluster).
- dominant = **build** → warm the build cache, or scope the build (OPT70/OPT72).
- dominant = **test** → shard it (OPT24), or scope it to changed targets (OPT70).
- dominant = **scan / package** → cache the scan DB / incremental scan, or move it advisory-async if non-required (OPT71).
- dominant cost is **several independent steps** run one after another (say a
  build, a docs build and a scan, none of which reads another's output) → run
  them as a `parallel:` group **inside the same job** (syntax, runner
  requirement and limits: OPT77's fix). No extra checkout or setup is paid and no
  new check name appears, so no required-check edit is needed. Treat steps as
  independent only when all four hold:
  1. no sibling reads any file or output another sibling produces (not only
     what it writes to `GITHUB_ENV`, `GITHUB_OUTPUT` or `GITHUB_PATH`); a
     background step's outputs reach later steps only after a wait that
     covers it;
  2. no two siblings write the same cache, lockfile or build-output directory;
  3. the runner has the memory and CPU for them all at once;
  4. no sibling relies on another having succeeded first. Siblings start
     together, so none waits for another's result: the default `if: success()`
     ordering disappears inside a group, so never put a deploy,
     upload, publish or any other step with side effects in a group with the
     check that should gate it.

  **Honesty note**: the saving is "sum of the steps minus the slowest one" only
  if each sibling keeps its solo speed. Siblings share one runner's CPU, memory
  and disk, so that figure is an **upper bound** until a benchmark run measures
  the job with the group in place.

  When the steps qualify and the workflow file proves them independent, the audit
  reports this as [OPT83](#opt83--independent-steps-on-the-long-pole-run-one-after-another)
  with its own card, upper bound and benchmark.

Report the dominant step, its category, and its share so the reader sees *why* the inherent-cost pole is actually addressable.

**Risk**: **MEDIUM** by default — the dominant-step remedy ranges from LOW (cache an install) to HIGH (scope a test/build, inheriting OPT70). The emitted candidate carries the risk of whichever specific lever its dominant category routes to.

**Required-coverage caveat (the relocate branch)**: moving the dominant step out of the gating job moves the *work*, not the *gate*. If the pole is a required status check, the relocated work only keeps gating merges when the coverage is re-established **in the same change**. A `needs:` edge alone is not enough — `needs:` orders jobs, it does not gate merges, so the required check can go green while the moved work failed. Two routes, and they are not equally available:

- **Keep the required check name (no admin needed — prefer this).** Give the *work-carrying* jobs the new names and leave the **required check name** on a verdict/aggregator job that `needs:` them and rejects them when they failed or did not execute (next caveat for how). Branch protection is not edited at all, because the name it requires never moved.
- **Add the new job's check name to branch protection** (or the ruleset equivalent) as a required check. This one is **admin-only**: it belongs in the fix handoff as an explicit step for the operator, and the audit never changes protection rules itself. Do not ship the relocation ungated while waiting on it.

The **advisory-async** branch above — moving a non-required scan off the PR path (OPT71) — stays restricted to genuinely advisory work: a non-required job feeding a required aggregator is required *in effect*, full stop, whatever the aggregator's own verdict logic turns out to do. **The rule chains at every hop**: a job feeding an aggregator that is itself only required *in effect* is required *in effect* too, so tracing one edge and finding a non-required job there settles nothing — follow the chain until it reaches a required check name or runs out. An aggregator whose logic propagates only *some* upstream outcomes (this section's `contains(needs.*.result, 'failure')` trap, below) still counts as propagating here: a leaky verdict is a reason to FIX the verdict, never a licence to de-scope the job feeding it. The nuance can only make MORE things required, never fewer. And an **unknown** required status is treated as required, never as permission to de-scope. OPT71's consumer enumeration still applies in full — and note `needs:` takes **job ids, not check names**, so enumerate every job that `needs:` this one, every later step reading its outputs, every downstream comment/label/deploy, and every aggregator reading its result.

**Dependency-failure skip caveat**: a job skipped because a job in its `needs:` list FAILED does not report failure — it reports as skipped, exactly like an `if:`-skipped job, and a required check satisfied by that job can therefore be satisfied while its work never ran ([GitHub: troubleshooting required status checks](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks)). The verdict/aggregator job that stands in for the relocated work must therefore do BOTH things: run with `if: always()` (not `!cancelled()`, which a cancelled run skips) so a failed dependency cannot skip it away, AND explicitly propagate the upstream outcomes — read each `needs.<job>.result` and exit non-zero unless every required upstream result is `success`, treating `failure`, `cancelled` and `skipped` alike as a fail. Adding `always()` without propagating the results is the trap: the verdict then runs, reports success, and green-lights a merge whose required work failed or never executed.

The whole verdict job, with the required check name kept on it:

```yaml
  test:                       # KEEPS the name branch protection requires
    needs: [lint, integration]
    if: always()              # not `!cancelled()`: a cancelled run would skip
    runs-on: ubuntu-latest    #   the verdict, and a skipped check reads green
    steps:
      - name: Verdict
        run: |
          echo "lint=${{ needs.lint.result }} integration=${{ needs.integration.result }}"
          [ "${{ needs.lint.result }}" = success ] \
            && [ "${{ needs.integration.result }}" = success ] || exit 1
```

Three ways to get this wrong: putting the `needs.*.result` test in the job-level `if:` (that *skips* the verdict instead of failing it, and a skipped check reports success); using `contains(needs.*.result, 'failure')`, which misses `skipped` and `cancelled`; and renaming the required job so the required check never reports at all — which does not silently pass, it blocks the pull request forever. `always()` runs on cancellation too, so a cancelled run turns the required check red; `!cancelled()` avoids that but leaves the verdict skipped-and-therefore-green on cancel. Pick deliberately.

**Guardrail**: Carry the guardrail of the routed lever (e.g. OPT70's full-suite fallback if the dominant step is a test being scoped). Never present the decomposition as free.

**Rollout**: The routed lever's rollout. Re-measure the pole's p50 after the dominant step is attacked; the next-largest step (or the cluster floor) becomes the new target.

---

---

### OPT78 — Per-File Test Isolation Rebuilding Shared Module State

<!-- METADATA
pattern: OPT78
impact: HIGH
class: structural
detector: critical-path-log-leaf
risk: HIGH
affected_files: "vitest*.config.*,vitest.*.ts,vite.*config*.*,vitest.workspace.*,package.json"
fix_strategy: test-isolation-shared-module-registry
title_template: "Per-file test isolation rebuilds the shared module graph for every test file"
-->

**TL;DR**: Your slowest test job spends more time re-importing the app for each test file than running the tests — because the runner isolates every file and each one rebuilds the same expensive module graph from scratch.

**Scope: Vitest and pytest.** Vitest's default per-file isolation gives each file
a fresh module registry. Pytest startup and collection use different semantics and
are described separately below. Jest runs each file in its own module registry
regardless of worker count. Per-case or per-binary process startup is [OPT85](#opt85--tests-run-in-many-processes-instead-of-one). Vitest VM pools
cannot turn isolation off and never receive that lever.

**Anti-pattern**: A vitest suite on the measured critical path whose `import` phase exceeds its `tests` phase. Every test file re-resolves, re-transforms and re-executes the same shared graph — an ORM entity registry, a GraphQL schema build, decorator registration, a DI container — and with hundreds of files in a shard that setup is paid hundreds of times. The tests themselves are not the cost; re-reaching the starting line is.

**Detection heuristic** (routed from the measured long pole, not a flat grep — ARCHITECTURE §12.3): this pattern is emitted by the `vitest-isolate-pool` leaf detector in `blocking_path.py`, which runs over the drilled long pole's captured log — not by the static scan and not by the structural router in `collect_runs.py`. It fires only when all of the following are read, never inferred:

1. The drilled long-pole job's captured log shows a vitest run whose `Duration … (transform …, setup …, import …, tests …)` line has `import + transform` above `tests`, with `import` above 30s. The detector reads the summary *shape*, not a version: the `import` label is what vitest 4.0.14 and later print (4.0.0–4.0.13 and 3.x print `collect` there), and vitest 5 prints the breakdown as percentages. Runs in those other shapes do not match, so on them the pattern stays silent rather than guessing. Those version boundaries are a dated observation (checked against vitest 4.1.x in 2026-09), not something the code checks: the contract is the summary-line regex, so a future vitest that keeps the same line keeps matching and one that changes it stops — no version gate is read anywhere. vitest may already count part of the transform wait inside `import`, so the gate is looser than it reads; it only decides whether to name the split, never a credited saving.
2. `scan.py`'s `test_runner_isolation` block — read from the repo's own vitest config files (every `vitest*` config-extension file, setup and `.d.ts` files excepted, plus any `vite.*config*` file; the local modules those configs import; and the `package.json` scripts beside them) — reports a verdict of `isolation_on` — every config file read completely, none opting out — and the log carries neither documented spelling of the CLI opt-out (`--no-isolate`, `--isolate=false`). That verdict is computed once by the scan, so a second reader of the fact cannot reassemble it wrongly from the individual fields.
3. The pole's measured dominant step category is `test`. If it is not, the leaf is not dropped: the off-category demotion (ARCHITECTURE §12.4b) keeps it as a labelled secondary observation that still names it as a HIGH-risk change, never crowned as the pole's cause and never framed as a quick cleanup.

**Withheld, not silent**: if gate 2 cannot be established — no vitest config was found, a config could not be read (including one whose bytes are not UTF-8 text, such as a UTF-16 file), a config takes its settings from a package the read cannot follow, a config sets `isolate` to a value the read cannot resolve, the config walk could not cover the repo, the config reader itself failed, the suite runs on a vm pool, or the repo already opts out — the lever is **withheld** and the pole gets the guarded `vitest-import-bound` leaf instead. That leaf still names the measured import-bound split, states that OPT78 was withheld and why, and tells the agent not to turn isolation off from this finding; it points at cutting the import cost itself. The pole therefore stays a catalog match: it never dead-ends, and it is never sent to the log-grounded gap-fill or to the maintainer loop as a pattern the catalog lacks.

The finding's evidence carries both halves of its claim, and labels each for what it is. The measured half is a verbatim line from the captured log — the `Duration` line of the slowest run, the one the finding sizes, and that run's own `Test Files` line. The config half is **not** a quoted line and says so inline — it is a statement about the *absence* of an opt-out (or, when withheld, the reason), which by construction has no line to quote — and it names the config file(s) it was read from.

Three deliberate limits follow from reading a config as text rather than executing it:

- **Any mention of `isolate` that is not the literal `true` withholds the lever — but only a literal `false` is reported as an opt-out.** A vitest config is executable TS/JS, so the value can be computed, shorthand (`{ isolate }`), spread across lines, or behind a flag. A literal `isolate: true` reads as isolation on; a literal `isolate: false` (or vitest 3.x's `singleThread` / `singleFork: true`, which vitest 4 maps to `isolate: false`) is a **resolved opt-out** the report can quote; anything else — a computed value, a shorthand, the word in a comment — is reported as **unresolved**, which withholds the lever just the same but is never stated as the fact that the repo already opts out. The distinction matters because the withheld message names a file and a line: calling an unresolvable line an opt-out told the reader their repo opts out at a line that says no such thing.
- **A package the config takes its settings FROM withholds the lever; a package it merely uses does not.** Settings pulled in through `mergeConfig` / `extends` are followed into the local module they come from. A base that is a bare package specifier cannot be followed, so if the config uses that binding as a config base — merged, spread, read as `.test`, named by `extends`, or re-exported whole — the lever is withheld, whatever the package is called (`@acme/tooling` is as likely as `@acme/vitest-config`). A bare specifier used as anything else — a plugin, a test environment, a mock helper, a side-effect import such as `dotenv/config` — cannot carry the opt-out and is ignored. Deciding by package NAME instead was wrong in both directions at once: it missed bases with neutral names, and it permanently withheld the lever from every repo importing an ordinary plugin whose name happens to contain "vitest" or "test" (`@cloudflare/vitest-pool-workers`, `vitest-environment-nuxt`, `@storybook/test-runner`).
- **Config discovery is a bounded walk, and an incomplete walk withholds the lever.** Root configs plus a capped walk beneath them (build output, `node_modules`, a known-inert set of dot-directories such as `.git`, `.github` and local worktree copies under `.claude`, and Bazel's `bazel-*` links are skipped — any other dot-directory IS walked, because `.config/vitest.config.ts` is a real place to keep one), so a monorepo's `packages/*/vitest.config.ts` is seen. If the walk leaves ground unvisited that could hold a config — it hit its file cap, or it pruned a directory that is a package root or holds one a single grouping level down, for depth, for being a symlink, for carrying a build-output name (`build`, `out`, `vendor`, `target`), or for being unreadable — it reports itself **truncated** and the lever is withheld: "no opt-out was found" is not "no opt-out exists", and a repo that has already adopted this lever must never be told to adopt it. The package-root test is what keeps that guard from swallowing the pattern whole: a vitest config sits at a package root beside its `package.json`, while ordinary source trees nest well past the depth bound and hold no config at all, so counting every deep directory would mark nearly every repo truncated and retire the pattern in silence.
- **One opt-out anywhere withholds the lever for the repo.** A repo that has already stood up a shared-registry project is mid-rollout by this entry's own recipe, and telling it to adopt the lever again would be noise. The consequence is accepted: once the first file opts in, ci-speedup stops raising this lever (the withheld leaf still names the import-bound split), and extending the rollout to more files is the maintainer's call, informed by their own benchmark rather than by a repeat finding.

**Fix recipe**: Let a reviewed subset of test files share one module registry per worker, as an **opt-in project** — never a global flip.

1. Read the vitest config's history first: if isolation is set the way it is on purpose, a change that contradicts that is a policy change for the owner, not a quick win.
2. Add a SECOND vitest project (in `projects`) with `isolate: false`, and keep the existing isolated project as the default. vitest selects a project's files by `include` globs, so files join the shared project only through an explicit per-file list or a dedicated filename suffix — joining is a reviewed act.
3. Write explicit **teardown** for every piece of shared state the joining files touch — module-level caches, registries, singletons, DB/HTTP clients, global config. A shared registry means one file's leftovers are the next file's starting state.
4. Files that use fake timers, or that hold shared state you cannot untangle safely, **stay in the isolated project**. Leaving files behind is the expected outcome, not a failure.
5. Attack the underlying setup cost too where you can (lazier imports, a cheaper schema build) — that fix carries none of this risk.

**Mandatory guardrail (this pattern is invalid without it)**:

1. **Opt-in per file, never a global `isolate: false`.** A repo-wide flip silently changes the execution model of every test that already passes.
2. **Teardown before a file joins.** No file joins the shared project until the state it mutates is explicitly reset between files.
3. **Randomize file order in the shared project** (`sequence.shuffle`). Order dependence that a fixed order hides is exactly what this change can introduce.
4. **No-weakening rail**: speed is never bought by verifying less. Sharing a module registry must not skip setup a test depends on, and a file that only passes because an earlier file did its setup is not a passing test.

**Failure mode, plainly**: a test that passes only because a previous file left state behind — or fails only because of it. That is an **order-dependent green**, which is worse than a red: CI stays green while the suite has quietly stopped checking what it claims to check.

**Conservative rollout (REQUIRED)**: Start in **shadow mode** — the candidate files run in BOTH projects, with the shared project non-required — and compare results over real PR traffic. Only once they agree does a file leave the isolated project (exclude it from that project's `include`, or it runs twice). Move files in small batches, each with its teardown, and revert a file to the isolated project at the first unexplained failure. Keep the full isolated run on the merge queue / default branch until the shared project has been stable across a representative stretch of PR traffic.

**Sizing — deliberately uncredited**: the realizable saving **cannot** be derived from config, and this skill does not credit one. The only number it reports is the measured `import` share of the drilled run, which is an upper bound on what removing repeated imports could touch — not a saving, because part of that import cost is paid once per worker whatever you do. Turning the lever into a number requires a **benchmark**: run the candidate files in a shared-registry project and compare the suite's wall time against the isolated project. OPT78 therefore carries no `_SIZING` model and never contributes a credited wall-clock or runner-minute saving. A structural lever the router places on the same pole (typically OPT75 on a test-dominant pole) keeps its own sizing, which is that lever's estimate, not OPT78's.

**Real-world example (Linear, 2026)** — someone else's published result, not a projection for your repo. Source: ["AI coding has made CI a bottleneck, so we reworked ours to keep up"](https://linear.app/now/ci-bottleneck-reworked). Linear called this their largest single performance improvement, worth roughly 17% in monthly savings at their volume. They introduced an opt-in vitest project with `isolate: false` so reviewed files could share a module registry within each worker, rather than rebuilding their entity, GraphQL and decorator graph in each test shard. Their slowest shard fell from roughly 300–379s to about 195s and total API-shard runner time dropped from about 32.8 to 22 minutes per run. They also called it the optimization with the highest correctness risk: eligibility was explicit per file, teardown was added for the shared state, and files using fake timers or otherwise-untangleable state were left in the isolated project.

**Risk**: **HIGH** — correctness exposure. NEVER list as a quick win.

---

#### Pytest startup and collection

Read the per-line timestamps from the slowest session in the captured log.
Startup runs from the session banner to `collected N items` or xdist's
`N workers [M items]`. Tests run from there to the session summary. Startup
must exceed 30 seconds and exceed the test segment. The observed startup
time is a saving ceiling until a benchmark validates the actual change.
Missing boundaries, quiet output or a truncated session withhold sizing.
When the dominant measured step is outside test work, the result is a
secondary observation with no pole credit.

Read source-attributed xdist and plugin options from `pyproject.toml`,
`pytest.ini`, `setup.cfg` and `tox.ini`. Report module-level app-factory or
`create_all` calls in root `conftest.py` as leads to inspect. pytest imports
the root `conftest.py` and installed plugins while configuring, before the
session banner, so that work is outside the measured startup segment. These
facts do not control the log timing gate.

1. Profile imports first with [`python -X importtime`](https://docs.python.org/3/using/cmdline.html#cmdoption-X).
2. Defer expensive initialization until a test actually uses it.
3. Disable unneeded plugins with [`-p no:<name>`](https://docs.pytest.org/en/stable/how-to/plugins.html#deactivating-unregistering-a-plugin-by-name)
   and turn off unused telemetry or tracing exporters.
4. Consider a warm parent and [`gc.freeze()`](https://docs.python.org/3/library/gc.html#gc.freeze)
   only after measuring. Forking after threads start can deadlock. Re-create
   DB and HTTP clients and verify thread, handle and random-state isolation.
   Run tests in random order over representative PR traffic before rollout.
5. Narrow discovery through `testpaths` and `norecursedirs`, or use
   `--import-mode=importlib` when the package layout supports it.

[xdist workers collect independently](https://pytest-xdist.readthedocs.io/en/latest/how-it-works.html).
Keep setup that tests depend on and compare the collected and executed test
counts before and after every change.

```json report-defaults-contract
{
  "test-startup-floor": {
    "decision": "per-pattern-minimums",
    "sources": {
      "pytest_startup.py:OPT78_STARTUP_FLOOR_S": 30.0
    }
  }
}
```

---

### OPT83 — Independent Steps on the Long Pole Run One After Another

<!-- METADATA
pattern: OPT83
impact: MEDIUM
class: structural
detector: critical-path
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: run-independent-pole-steps-in-parallel
title_template: "Independent steps on the long pole run one after another"
-->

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

---

### OPT84 — A Slow Step on the Long Pole Runs a Tool That Has a Native Drop-in

<!-- METADATA
pattern: OPT84
impact: MEDIUM
class: structural
detector: critical-path
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml,package.json,pyproject.toml,setup.cfg,.flake8,tox.ini,mypy.ini,requirements*.txt,requirements/*.in"
fix_strategy: slow-tool-on-pole-has-native-drop-in
title_template: "A slow step on the long pole runs a tool that has a native drop-in"
-->

**TL;DR**: OPT84 identifies long-pole steps where a native tool is worth
benchmarking. The JavaScript and Python rows cover lint, formatting, type checks, dependency
installation, and Vitest or Jest steps that could be compared with `bun test`.
The card names the existing tool, the candidate, and the compatibility checks.
The step's measured time is a ceiling. Credit requires a benchmark.

**Anti-pattern**: A drilled long-pole job spends at least 20 seconds in a lint,
format or type-check step eligible for the swap table, or at least 20 seconds
and 15% of the pole in a dependency install or test runner in the table.

**Detection heuristic** (routed from the measured critical path, once per drilled pole; no gh call of its own). A step is a candidate when:

1. it measures at least 20s (OPT83's absolute floor);
2. its measured category is `scan` or `build`, or it is an `install` or
   `test` step that is also at least 15% of the pole's measured time. Read an
   install or test step for its own row only;
3. it is a `run:` step.

An install inside a `scan` or `build` step (`pnpm install && pnpm build`) reports the row only when that step clears the same 15%, and when the step runs anything besides the install the card says that the ceiling and the floor are the whole step's time. On an `install` step, an exit the read cannot follow (a setup script, `make`, an action) is the `tool_not_in_table` verdict, not a held-back listing, unless the step's own `run:` names an npm, pnpm or Yarn install. A package-manager read that cannot be used drops only the install row: a lint row on the same step still reports.

Its command is split on `&&`, `||`, `;`, `|` and newlines. A package-manager script call (`pnpm lint`, `npm run format:check`, `yarn typecheck`, `bun run ...`) is followed through the `package.json` scripts of the step's working directory, up to five levels deep, and runner calls (`npx`, `pnpm exec`, `bunx`, `yarn dlx`) are unwrapped. A `pnpm <name>`, `yarn <name>` or `bun <name>` that no script defines in the nearest `package.json` at or above the step's directory runs the binary of that name, as those package managers do, and is read as that command: `pnpm eslint .` is ESLint, and `pnpm vite build` is a CLI the table has no row for. A path or script file in that place (`bun build.ts`, `pnpm ./x.js`), a colon name (`yarn lint:ci`, which Yarn Berry runs from whichever workspace defines it) and pnpm's workspace-wide `recursive` are held back. The resulting commands are matched against the v1 rows of the swap table:

| Command | Row | Fit |
|---|---|---|
| `prettier --check`, `-c`, `--list-different` or `-l`; `pretty-quick --check` | Prettier → oxfmt | drop-in, or run both when a `package.json` from the step's directory up to the root declares a Prettier plugin (`prettier-plugin-*`) or a Prettier config this audit reads lists `plugins` (oxfmt may not carry them), or when a Prettier config file this audit does not open (`.prettierrc.js`, `prettier.config.*`) applies, since its plugins and options are unknown. A `package.json` or Prettier config on that walk that cannot be read holds the step back (see below) |
| `eslint` | ESLint → oxlint | run both (the dual-run recipe) when any applicable config has: custom local rules; the `tailwindcss` plugin; a framework plugin; any other plugin oxlint does not carry natively (`convex`, for example); a `react-hooks/exhaustive-deps` rule; type-aware parsing that is on or cannot be resolved; plugins and local rules the read could not see; or a shareable config or config import the read did not follow. Command-line flags that bring in rules or parsers the config does not show (`--rulesdir`, `--plugin`, `--rule`, `--parser`, `--ext`) also mean run both. Drop-in only when the config was read in full and none of these is present. Either way the risk is HIGH whenever the card reports this row. Deferred to OPT82 when OPT82 already reports that step: the ESLint row's fit reads "see OPT82 first" and it adds no high risk; a step whose only table tool is that ESLint run gets no card (a verdict, below) |
| `tsc` with `--noEmit`, bare `tsc` / `tsc -p ...` with `compilerOptions.noEmit: true`, or `tsc -b` / `tsc --build` with all resolved projects set to `noEmit` | type-check-only `tsc` → TypeScript 7 | drop-in for a type-check-only step. The config read follows `extends`: relative files, and packages installed under `node_modules` in the checkout. Build mode must resolve every requested and referenced project; emitting or unreadable builds stay outside the recommendation |
| `vue-tsc --noEmit` | TypeScript 7 benchmark with Vue-compatible tooling | run both. The native compiler alone does not check `.vue` files. Retain `vue-tsc` until the candidate toolchain can run the same Vue check with equivalent diagnostics |
| `npm ci`, `npm install` / `npm i`, `pnpm install` / `pnpm i`, `yarn`, `yarn install`, with flags only (a bare `yarn` is read only when the step's own `run:` writes it; one a script runs is not seen) | npm / pnpm / Yarn install → `bun install` | always run both (the side-by-side recipe below), with the caveats the repo root shows as the reasons: its lockfile's migration, dependency install scripts, the runtime staying Node, a `pnpm-workspace.yaml`'s packages and catalogs, a Windows runner. A global install (`-g`) or one naming packages (`npm install foo`) is not the repo's dependency install |
| `vitest run` / `vitest --run`, or `jest`, on a `test` step: not watch mode (`--watch`, `--watchAll`, Vitest's `-w`, unless set `=false`), not `vitest bench` / `dev` / `list` / `related` / `watch`, and not a print, cache or setup command (`--listTests`, `--showConfig`, `--clearCache`, `--init`, `--version`, `--help`). A bare `vitest` is not read | Vitest / Jest → `bun test` | always run both: Bun changes the runtime under test, and the file and test counts must match before the old runner goes |
| `oxlint`, on a `scan` or `build` step. A `bun lint` on the same step is the target already in use, and so is one inside the package's own `lint` script or run with `--no-script` (Bun's docs: both are Bun's linter); any other `bun lint` runs the `lint` script and is read through to it | oxlint → `bun lint` | always run both: strip the inline suppressions, run both linters on the same commit and diff the two problem sets (file, line, rule), not only their counts, with `--deny-warnings` / `--max-warnings` kept the same on both sides |

The install row reads the package-manager files of the install's own directory and of every directory above it up to the repo root (the scan's `package_manager` read of the root and `package_manager_dirs` for each other directory with a `package.json`: lockfiles, `packageManager` field, `pnpm-workspace.yaml`, `.npmrc`, pnpm hook files and Yarn's `.yarnrc.yml` / Plug'n'Play loader). The nearest directory with a lockfile names the lockfile, and the nearest `.yarnrc.yml` that sets `nodeLinker` decides it, as Yarn's own nearer-wins config does. It is already done (`target_already_in_use`) when a `bun.lock` or `bun.lockb` is the nearest lockfile, the nearest `packageManager` names `bun@`, or the step itself runs `bun install`. It is blocked (`install_swap_blocked`, a verdict) when Yarn Plug'n'Play is on (a committed `.pnp.cjs`; or `nodeLinker` set to `pnp`, or unset, Yarn's `pnp` default, where Yarn 2+ is in use: a `.yarnrc.yml` or a `packageManager` of `yarn@2` or later): bun's documented linkers are hoisted and isolated, both into `node_modules`, and its Yarn migration does not carry `nodeLinker`. It is also blocked by a pnpm install hook (`.pnpmfile.cjs` / `.pnpmfile.mjs`, or a `pnpmfile` setting in `.npmrc` or `pnpm-workspace.yaml`), which rewrites packages at install time and is not among the settings bun's pnpm migration carries.

The test-runner row reads `vitest run`, `vitest --run` and Jest invocations
that execute tests. The same step already running `bun test` is
`target_already_in_use`. The fit is always to run both.

The oxlint row reads `oxlint` leaves. An oxlint run beside ESLint on the same step still makes the ESLint
row's target already in use, so that step reports the oxlint row alone, and
its fit reasons name the step's other commands: ESLint, which keeps such a
step on the pole, still runs after the swap, so the ceiling is the whole
step's time and oxlint's share of it is unknown until measured. The
benchmark pair times the step's oxlint command against `bun lint --no-script`
with the same flags and arguments, which Bun's oxlint guide keeps unchanged.

The Babel, Webpack, `bun check` and `bun fmt` rows are recipe only in v1: listed in the swap table, never detected. Several leaves of the same tool in one step (the same `eslint` run reached in several workspace packages, for example) are one tool row on the card, not one row per leaf.

The Data sources row **tool swap: held back** names up to five dropped candidate steps with their reasons, then "and K more". The findings JSON retains every verdict. Verdicts include: none of the step's tools is in the table; the target is already in use (the same step already runs `oxfmt` or `oxlint`, or `bun lint` for the oxlint row, `eslint-plugin-oxlint` or a declared `oxlint` / `oxfmt` sits on the step's manifest walk, or `typescript` 7 or later is declared; for the install row, bun is already the repo's package manager, above); the install swap is blocked by Yarn Plug'n'Play or a pnpm install hook; a `tsc` that emits or uses an unsupported command; a step whose only table tool is an ESLint run OPT82 already reports (other tools on that step still qualify, and the card shows the ESLint row as "see OPT82 first"). A verdict reached before a step is selected, such as a pole not tied to a workflow file or a pole with no candidate step, is counted without a named step.

Type-check scripts reached through a readable Turbo or Nx task resolve projects from
the script's own package directory. A literal `nx run project:target` can resolve
through a unique project configuration with an explicit `nx:run-script` target.
Under `nx run-many`, a package's script counts only when Nx would run that script:
no `nx.json` plugins, no `targetDefaults` command or options for the task, and no
`project.json` or package.json `nx` target of that name other than a plain
`nx:run-script` for it.
Opaque tasks and unreadable project configs stay held back.

What "not in the table" covers depends on the repo. In a repo with no JavaScript manifest at all, a generic runner (`make`, `just`, `pre-commit`, `concurrently`, `ng`, `gulp`, `docker` and the like) and any `uses:` action are this verdict, while a direct leaf such as `npx prettier --check .` still fires. In a repo with a JavaScript manifest, a generic runner may run any of the table's tools behind its own configuration, so it is held back (below), and so is an action this audit does not know; only an action on the known allow-list (checkout, `setup-*`, cache, CodeQL, Docker and similar, none of which lints, formats or type-checks) is the verdict. A manifest that exists but cannot be read is held back, never this verdict. A nameless step GitHub names `Run <command>` whose command runs only non-JavaScript tools (`cargo clippy`, `go test`, `uv sync`; a wrapper such as `sudo`, `uv run` or `bundle exec` is read through to what it runs) is this verdict in any repo, even when the step itself cannot be matched in its job (an expression in the command, or two steps sharing that name), but never when the workflow file or the job cannot be matched; when the step is not matched only the first line of its `run:` is visible, so a later line that runs a table tool goes unseen.

**Held back (fails closed)**: counted, and listed in the Data sources row "tool swap: held back" with a plain-English reason; never reported.

| Held back when | Why |
|---|---|
| step timings or step records unreadable; workflow file unreadable, or the check produced by more than one workflow when the pole has a candidate step (or steps that cannot be read); pole job (a job produced through a reusable workflow call, or a matrix job whose name is an expression, for example) or candidate step not matched to exactly one YAML step | the timings cannot be tied to the YAML (as in OPT83) |
| a `${{ }}` in the candidate's command, `working-directory`, `env:` or `shell:`, or in a `defaults.run.working-directory`; or the command changes directory | the command is only known when the step runs |
| a script the resolver cannot follow (a missing or unfollowable `npm run` target, a script defined in an ancestor's `package.json` when the step's own directory has none, or no `package.json` read at or above the directory, or a nearer one the scan's manifest walk did not reach); more than five levels deep; `package.json` unreadable, or a delegator (`turbo run`, `nx`, `lerna run`, `node ./script/x.js`) whose targets are not resolved (a task-runner expansion is only trusted when the manifest walk was complete); in a repo with a JavaScript manifest, a generic runner (`make`, `just`, `pre-commit`, `concurrently`, `ng`, `gulp`, `docker`, …) whose own configuration this audit does not read; a shell script or interpreter (`bash`, `sh`, `./x`, `*.sh`), `xargs`, or `npm test` / `npm start` whose script is missing (wrappers such as `time`, `env`, `timeout`, `nice` are stripped and what they run is read) | what runs is unknown |
| a subshell (`(cd dir && ...)`) inside a script, or a package manager pointed at another directory (`-C`, `--dir`, `--prefix`) | which project's tools run is unknown |
| the candidate is a `uses:` step whose `uses:` or `name:` says it may lint, format or type-check (it contains `eslint`, `prettier`, `oxlint`, `oxfmt`, `lint`, `format`, `tsc`, `typecheck` or `type-check`, or it is a local action whose label says `check`); in a repo with a JavaScript manifest, any action not on the known allow-list (checkout, `setup-*`, cache, CodeQL, Docker and similar, which are the tool-not-in-table verdict) | what it runs is inside the action |
| ESLint found, but the applicable config is unreadable, truncated, missing, or ambiguous between nested flat configs (read the way OPT82 reads it, including `ESLINT_USE_FLAT_CONFIG=false`) | the fit (plain, dual-run or deferred) cannot be decided |
| ESLint found, but the repository scan behind the report carries no ESLint config read (`type_aware_lint_scan_missing`), or the scan's ESLint config reader failed (`type_aware_config_reader_failed`) | whether type-aware rules are on, and so the fit, is unknown |
| Prettier found, but a `package.json` or a Prettier config on the step's walk cannot be read | whether a plugin makes the fit "run both" is unknown |
| bare `tsc` or `tsc -p ...` whose project or inherited config cannot be resolved from the local checkout | whether the step only checks types is unknown |
| type-check-only `tsc` found, but no `package.json` declares `typescript`, the declared version is unreadable, a `>=` range (which TypeScript 7 already satisfies), or not a plain semver range, or the manifest walk was truncated, never reached the step's directory, or hit an unreadable manifest | whether the repo is already on 7 is unknown |
| the step's working directory is outside the checkout | the manifest to read is unknown |
| an install row found, but the scan carries no package-manager read of the install's directory or one above it (one whose `package.json` the walk found, or ground it never looked at), or a `package.json`, `.yarnrc.yml`, `.npmrc` or `pnpm-workspace.yaml` there could not be read (or `nodeLinker` is set through `${...}` interpolation) | whether bun is already in use, or a caveat blocks the swap, is unknown |

**Ordering**: OPT82 runs first, and on a step it reports OPT84's ESLint row defers to it ("see OPT82 first"). OPT83 and OPT84 can both fire on one pole (one runs steps side by side, the other makes a step faster); each renders its own card, OPT83 first.

**Swap table** (published ranges from real benchmarks, not this repo's numbers):

| Source | Target | Realistic speedup | Drop-in? | Docs | Notes |
| --- | --- | --- | --- | --- | --- |
| **Prettier** | **oxfmt** | **~4–30×** (depends on tree size + tailwind sort) | Mostly | [Migrate from Prettier](https://oxc.rs/docs/guide/usage/formatter/migrate-from-prettier.html); [oxfmt overview](https://oxc.rs/docs/guide/usage/formatter.html) | Drop-in for JS/TS/CSS/MD. Respects `.prettierignore` globally: a file listed there is not formatted even when passed explicitly (oxfmt's ignore-files docs). `npx oxfmt --migrate prettier` produces a config from `.prettierrc`. Tailwind class sort uses oxfmt's own algorithm — order differs from `prettier-plugin-tailwindcss`. Embedded formatting (CSS-in-JS and GraphQL in template literals) is on by default (`embeddedLanguageFormatting: "auto"`), so expect diffs there too. |
| **ESLint** | **oxlint** | **~8–20×** realistic (NOT the 50–100× advertised when type-aware rules and custom plugins exist) | Partial fit only | [Migrate from ESLint](https://oxc.rs/docs/guide/usage/linter/migrate-from-eslint.html); [oxlint overview](https://oxc.rs/docs/guide/usage/linter.html) | Recommend a **dual-run scoped ESLint pattern** when ANY of the following are present: custom local rules, `tailwindcss` plugin, type-aware rules requiring `tsgolint`, framework plugins or any other plugin oxlint does not carry natively (`convex/*`, `next/*`), `@typescript-eslint/*` type-aware rules, or a `react-hooks/exhaustive-deps` configuration the team relies on. In dual-run, oxlint runs first across the tree; ESLint runs second with a config restricted to the rules oxlint can't replicate. Do NOT recommend a wholesale oxlint-only swap when these gates are present. When type-aware rules are on (or cannot be resolved), the card says run both; when OPT82 already reports that step, OPT82's ledger is the prerequisite this row assumes: run it first ([OPT82](#opt82--lint-builds-the-whole-type-graph)). |
| **Babel** (recipe only, not detected in v1) | **SWC** | **~10×** compile | Yes for most | [Migrating from Babel](https://swc.rs/docs/migrating-from-babel) | Drop-in via `next/babel`, framework integration, or `@swc/jest`. Verify any custom Babel plugins have SWC equivalents before recommending. |
| **Webpack** (recipe only, not detected in v1) | **Turbopack** | **~2–5×** build | Yes (Next.js 16+) | [Turbopack](https://nextjs.org/docs/app/api-reference/turbopack) | Default in Next.js 16+. Check for `webpack:` overrides in `next.config.js` that force fallback to webpack — those often need to be ported or removed before Turbopack is actually active. |
| **`tsc --noEmit`** (TypeScript 5.x/6.x) | **TypeScript 7** (`typescript@^7`, the native port; the command is still `tsc`) | Vendor-stated "typically 8x to 12x on full builds" (TypeScript 7.0 announcement); measure per repo | Yes for type-check-only steps | [Announcing TypeScript 7.0](https://devblogs.microsoft.com/typescript/announcing-typescript-7-0/) | Same checker, native and multithreaded: an upgrade of the real type-check, not a swap to a tool that skips it, and NOT the esbuild/swc anti-row below, which strips types. TypeScript 7.0 is stable (7.0.2 is `latest` on npm); the older `tsgo` / `@typescript/native-preview` preview is superseded, so do not recommend it. Caveats: 7.0 ships without a programmatic compiler API (expected in 7.1), so tools that call it (typescript-eslint type-aware rules, webpack/ts-loader style loaders) need the side-by-side `@typescript/typescript6` alias (`tsc6`); 7.0 changes defaults (`strict: true`, `types: []`, no `baseUrl`), so expect new errors on upgrade. On small CI runners, `--checkers` / `--singleThreaded` bound memory. Keep the old compiler for anything needing the API. |
| **npm / pnpm / Yarn install** | **`bun install`** | Vendor-stated **5–19×** in CI without a cache and **8–21×** with a warm one, on one Next.js app with about 220 packages ([bun install benchmarks](https://bun.com/package-manager)); measure per repo | Installer swap, run side by side | [bun install](https://bun.com/docs/pm/cli/install); [Lockfile](https://bun.com/docs/pm/lockfile) (migration) | Works in an existing Node.js project; the runtime stays Node. The first `bun install` migrates one lockfile (the first it can of `npm-shrinkwrap.json`, `package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`; never an npm 6 `lockfileVersion` 1 one) to the text `bun.lock` and keeps the original. Dependency lifecycle scripts run only for packages on bun's default trusted list or in `trustedDependencies` (setting the field replaces the default list), so a native addon built in `postinstall` (node-gyp) can be skipped; `bun pm untrusted` lists the blocked ones. Workspaces (`workspaces` globs, `workspace:`) and catalogs (`catalog:`) are supported; a `pnpm-workspace.yaml`'s packages and catalogs move to the root `package.json`. Windows 10 version 1809 or later. bun's documented linkers (hoisted, isolated) both install into `node_modules`, and its Yarn migration does not carry `nodeLinker`. Set up with `oven-sh/setup-bun` and pin its `bun-version` (1.2 or later writes the text `bun.lock`). |
| **Vitest / Jest** | **`bun test`** | No suite-wide range established | Always run both (HIGH risk) | [Bun test runner](https://bun.com/docs/test); [Jest migration](https://bun.com/docs/guides/test/migrate-from-jest) | Bun changes the runtime under test. Compare both runners on the same commits and match file counts, test counts, skips and failures before removing the old runner. Keep incompatible files on the old runner in their own step until they match. |
| **oxlint** | **`bun lint`** | No published range established | Run both (problem-set diff) | [Bun linter](https://bun.com/docs/lint); [Migrate from oxlint](https://bun.com/guides/lint/migrate-from-oxlint) | Reads `.oxlintrc.json`, its `jsPlugins` and `oxlint-disable` / `eslint-disable` comments; flags and arguments stay the same. Bun's guide lists its intentional differences: the rules are those of one oxlint release whatever version was installed, there are no `jsdoc/*` or `vue/*` rules (naming one exits 2), an unknown rule no longer stops the run, output is sorted, and control-flow rules follow ESLint. `bun lint` runs a `lint` script when `package.json` has one; `bun lint --no-script` is always the linter. `bun lint --no-script --doctor` lists the configured rules Bun does not run. Keep oxlint where an editor's oxc language server uses it. |
| **oxfmt** (recipe only, not detected) | **`bun fmt`** | No published range established | Recipe only | [Bun formatter](https://bun.com/docs/format); [Migrate from oxfmt](https://bun.com/guides/format/migrate-from-oxfmt) | Reads `.oxfmtrc.json` and prints what one oxfmt release prints, so a repo on an older oxfmt sees a few files change once. `bun fmt` runs a `fmt` script when `package.json` has one. Without an `.oxfmtrc.json`, add `{}` before uninstalling oxfmt, or Bun formats like Prettier. Ship the bulk reformat as its own commit. |
| **`tsc --noEmit`** | **`bun check`** (recipe only, not detected in v1) | Vendor-stated 1.4–7.8× faster than v1.4.3, and up to 15× for `bun check -b` versus the previous Bun; both compare against older Bun, not `tsc`; measure per repo | Alternative, not a drop-in | [Bun v1.4.4 release notes](https://bun.com/blog/bun-v1.4.4#new-in-bun-check) | alternative, not a drop-in: requires Bun in the job; type-check behavior must be verified against `tsc` on the repo before switching. |
| **`tsc --noEmit`** | esbuild/swc typecheck | **DO NOT recommend** | **Anti-pattern** | none (never a target) | esbuild and swc do not typecheck. They strip types. A real type-check needs the TypeScript compiler itself (`tsc`, or its TypeScript 7 native port above). Recommending this swap is a coverage regression masquerading as a speedup — the "speed without coverage is a regression" principle explicitly forbids it. Skip it. |

**TypeScript 7 stays the default recommendation** for `tsc --noEmit`, because it is the true drop-in. `bun check` is an alternative to evaluate with the same output comparison and benchmark guardrail.

**Fix recipe**: read the target's docs (linked in the table; the TypeScript 7 row links the release announcement, as there is no separate migration guide) and migrate the config. The card's tool row reads "<target> is the native replacement" and states the fit in its own words: "drop-in", "run both: …" with the reasons, or "see OPT82 first". Its benchmark line pairs the step's own command with the target's; the target run uses the tool's defaults until the repo's config is migrated to it, so migrate the config first and only then time both. Every rule, plugin, file set and check stays; when the target lacks one the repo relies on, run both tools (the target across the tree, the old tool scoped to what the target cannot do) rather than dropping it. Benchmark both tools on the same commit and the same runner class before claiming a number, and if the swap reformats files, ship the recipe and the bulk reformat as separate commits.

**Install row recipe (side by side)**: the card adds one line for it. On the same commit and runner class, install once with the current package manager and once with `bun install` (set up with `oven-sh/setup-bun` at a pinned `bun-version`, 1.2 or later), each into a fresh `node_modules` (every workspace package's too), and run the test suite against each install, in whichever job runs it. The benchmark pair carries the install's dependency-set flags to bun (`--omit=dev` / `--production`, omitted optional dependencies, `--ignore-scripts`). Keep the old lockfile until both pass. Before the old installer goes, list what else still uses it (`actions/setup-node` `cache:` fails when its lockfile is gone, `pnpm/action-setup`, other workflows, the `packageManager` field Corepack enforces, Dockerfiles and deploy settings, the dependency-update bot) and move each one. Then commit `bun.lock` together with the `package.json` changes the migration made (a pnpm workspace's packages and catalogs), switch CI to `bun ci` (bun's `--frozen-lockfile` install, which fails when `package.json` and the lockfile disagree), and delete the old lockfile in its own commit. Check, from bun's docs:

- **Lockfile**: the first `bun install` writes the text `bun.lock` (the binary `bun.lockb` is pre-1.2) and keeps the old lockfile; bun does not enable `--frozen-lockfile` in CI on its own.
- **Lifecycle scripts**: bun runs a dependency's `preinstall` / `postinstall` only for packages on its default trusted list or in `trustedDependencies`; listing any package there replaces the default list, and `file:` / `git:` / `github:` sources must be listed by name. A skipped native build (node-gyp) may fail only at runtime, not in the tests, so compare the scripts `bun pm untrusted` lists as blocked with those the current installer runs: npm and Yarn run every dependency's scripts, while pnpm 10 runs none by default, so against pnpm 10 bun's default trusted list can run more install-time code, not less.
- **Workspaces and catalogs**: `workspaces` globs, `workspace:` ranges and `catalog:` / `catalog:<name>` are supported; a `pnpm-workspace.yaml`'s package list and catalogs move into the root `package.json` `workspaces` field, and `pnpm.overrides` / `pnpm.patchedDependencies` are copied to the root-level fields.
- **Runtime**: this row swaps the installer only. Scripts and tests keep running on Node; moving the runtime to bun is a separate decision this pattern does not make.
- **Windows**: bun needs Windows 10 version 1809 or later; confirm the install and the tests on the Windows leg.
- **Blocked (never reported)**: Yarn Plug'n'Play, and a pnpm install hook, above.

**Test-runner recipe (side by side)**: Keep Vitest or Jest imports where Bun
supports them. Check module mocks and hoisting, fake timers, snapshots,
environment and DOM setup, `setupFiles`, workspace projects, and coverage
output. Keep unsupported files on the existing runner. If files share module
state, reset it after every file and randomize file order (OPT78). Report the
step's measured p50 as a ceiling and keep the saving uncredited. The examples
below give one combined result for eight changes and a one-file example;
neither is a suite-wide speedup for swapping runners.

**oxlint → `bun lint` recipe (side by side)**: the card adds one line for it.
Validate on a scratch copy of the tree: strip every inline suppression
(`oxlint-disable`, `eslint-disable`), run oxlint and `bun lint --no-script`
with the same flags, and diff the two problem sets by file, line and rule.
Matching counts are not enough, because a lost problem and a new one cancel
out. Settle every problem only one linter reports before oxlint goes: a rule
`bun lint` does not run stays on oxlint in its own step, and a problem only
`bun lint` finds is fixed or turned off by name, in review. Keep the warning
gate the same on both sides (`--deny-warnings`, or `--max-warnings N`), so a
warning fails both runs alike. `bun lint --no-script --doctor` lists which configured
rules run natively, which run in JavaScript and which do not run. Risk is
MEDIUM: the problem-set diff shows any lost rule before oxlint is removed.

**`bun fmt` (recipe only)**: `bun fmt` reads an existing `.prettierrc` or
`.oxfmtrc.json`. Expect a small bulk reformat on the switch, a handful of
files in a large tree, and ship it as its own commit, separate from the
command change, as the fix recipe above asks of every formatter swap. Check it
with `bun fmt --no-script --check` on a clean tree before and after.

**Pre-release Bun pin rail**: the oxlint and test rows' cards carry it. If the
Bun feature a swap needs exists only in a pre-release build:

- pin that exact pre-release version (in `oven-sh/setup-bun`'s `bun-version`
  or the lockfile), never a moving canary tag;
- use it only for the steps that need it (tests, lint); installs and builds
  stay on the stable release;
- record, in the same pull request, the files to delete or revert when a
  stable release carries the feature (the pin and the setup it added), so
  removing the pin is a known, small change.

**Side-by-side failure classes (test-runner swaps)**: the test row's card
carries them. A faster runner, or a random file order, can fail tests that
passed only because the old runner was slow: a test that asserted a state
before an earlier test's request had arrived, or that relied on module state
another file left behind. Classify each failure that differs between the two
runners:

- **(a) runner incompatibility**: an API, mock, environment or setup the new
  runner handles differently. Keep that file on the old runner, in its own
  step, until it matches.
- **(b) a real leak or order dependency** that speed or random order exposes.
  Fix it in the test: await the request, reset the state after every file,
  remove the shared state. Never fix it with retries, longer timeouts or
  skips, and never move a (b) failure back to the old runner to hide it.

**Real-world example** (its numbers, not a forecast for any other repo):

- Three posts by @pontusab on X, linked from [starslingdev/skills#508](https://github.com/starslingdev/skills/issues/508): "Our full CI pipeline is now sub 1 min." lists "Vitest -> bun test" as the first of eight changes, with one combined result for all eight and no per-change number. The author's published prompt for the change keeps the `vitest` imports, resets state after every file, runs in random order, and runs old and new side by side first. A follow-up post shows "12× faster test runs with Bun canary" for `vitest run → bun test` on a single one-file example test, not a real suite.

- Glass, ["How we made our CI 3x faster"](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster) (2026-12-07), linked from [starslingdev/skills#574](https://github.com/starslingdev/skills/issues/574): one repository moved its format, lint, type-check and test jobs onto Bun (oxfmt → `bun fmt`, oxlint → `bun lint`, `tsc` → `bun check`, Vitest → `bun test`). Its reported times are evidence only, never a default saving: format 1.75 s → 0.17 s, lint 1.25 s → 0.45 s and type check 4.8 s → 1.1 s on the whole repository on one machine, and one CI test job 1:50 → 0:42. The lint swap was validated by stripping the suppressions and running both linters (the same 83 problems, and 4 more from Bun); the format swap changed 13 of 1,716 files; tests and lint ran on an exact pre-release Bun with installs and builds on stable; and the few tests that passed only on the slower runner were fixed where they tested something and deleted otherwise.
- Linear, ["AI coding has made CI a bottleneck, so we reworked ours to keep up"](https://linear.app/now/ci-bottleneck-reworked) (2026-09-21): tsgo cut the weekly median type-check 73%; AST-only lint rules cut API lint 68% and full-repo lint 55%, and Oxlint came after.

**Mandatory guardrail (this pattern is invalid without it)**: a benchmark of both tools on the same commit and runner class, and a diff of their output, before the old tool is removed; the dual-run shape whenever an ESLint gate in the detection table fires.

**No-weakening rail**: never drop, narrow or disable a rule, a plugin, a file set or a check to make the swap fit; the esbuild/swc "type-check" is never a target (it strips types, it does not check them); when a target lacks a rule the repo relies on, the recipe is dual-run, not removal.

**Conservative rollout (REQUIRED)**: one tool per PR; keep the old tool beside the new one until a sampled run shows matching results; compare the step's time over the next sampled runs.

The install row's range is bun's own published benchmark of one app, rendered as vendor-stated, never this repo's number.

**Sizing: deliberately uncredited**. The candidate step's measured p50 is a ceiling on time removed. With measured 30-day workflow volume, the card also gives the monthly runner-minute saving ceiling: that step median times the workflow run count, assuming the step runs once on every run. No benchmarked saving is claimed. With unavailable or zero monthly volume, the card gives the reason the saving is unsized. The table's ranges are the catalog's published numbers, never this repo's. Nothing is summed into any total, the headline, Tier 2 or Also noticed. When several table tools share one step, there is one card and one ceiling, and how the time splits between them is unknown until measured. **Benchmark first.**

**Risk**: **MEDIUM** for the Prettier and TypeScript 7 rows (a formatter diff or a stricter type-check default is visible and reversible) and for the install row (the side-by-side test run and the blocked-scripts list show a skipped install script or a resolution change before the old lockfile goes); **HIGH** whenever the card reports an ESLint row outright, drop-in or run-both alike, because a rule the target silently lacks is a coverage loss nobody sees. An ESLint run deferred to OPT82 does not raise it.

#### Python tool recipes

Read the measured YAML command through literal `python -m` or
`python3 -m`, or through `uv run`, `poetry run`, `pipx run`,
`pdm run` and `hatch run`. A step already using uv's installer, Ruff or
ty has no swap for that target. The Python recipes do not follow tox,
nox, pre-commit, Invoke, make or shell-script configuration. An unreadable
config or requirements file withholds the affected row.

| Current check | Candidate | Fit to validate |
| --- | --- | --- |
| `pip install`, including requirements files | `uv pip install` | Drop-in only for exact pins or hash-locked requirements. With open ranges run both and compare the frozen environments with `pip freeze`. |
| Poetry, Pipenv or PDM install | `uv sync` | Lockfile migration recipe only. Compare the locked environments and treat the migration as its own project change. |
| Flake8, pycodestyle, Pyflakes, check-only isort, pyupgrade or check-only autoflake | `ruff check` | Verify checked files and rule coverage. Run both when Flake8 plugins have gaps or their inventory is unknown. |
| `black --check` | `ruff format --check` | Compare output and file selection. Review [Black compatibility deviations](https://docs.astral.sh/ruff/formatter/black/), including comment layout, and run both when Black options lack a confirmed mapping. |
| pylint | `ruff check` alongside pylint | Always run both. Keep configured pylint rules absent from Ruff and compare diagnostics. |
| mypy, pyright or basedpyright | `ty check` alongside the current checker | Always run both. ty is in preview and its diagnostics differ. |

Read the relevant Python config and requirements from the step's checkout.
The existing 20-second and install-share thresholds still apply. The observed
step p50 remains an uncredited ceiling.

The Flake8 plugin inventory comes from requirements files, `pyproject.toml`
(project, Poetry, PDM, uv and Hatch dependencies), `Pipfile`, `setup.cfg`,
`tox.ini`, the Flake8 pre-commit hook's `additional_dependencies`, and literal
`pip install` or `uv pip install` commands in the same job, read past
environment assignments and `sudo`, `env` or runner prefixes. Any other
install in the job leaves the inventory unknown, so the row runs both. Black
options, short or long, that lack a confirmed mapping run both. Each card
times the measured command against its candidate: `uvx ruff`, `uv sync`, or
`uv pip install` and `uvx ty` pointed at the interpreter the measured command
used.

See [uv pip compatibility](https://docs.astral.sh/uv/pip/compatibility/),
[Ruff's Flake8 plugin coverage](https://docs.astral.sh/ruff/faq/#how-does-ruffs-linter-compare-to-flake8),
[Ruff's comparison with pylint](https://docs.astral.sh/ruff/faq/#how-does-ruff-compare-to-pylint),
and [ty](https://docs.astral.sh/ty/).

---

### OPT85 — Repeated Work Runs in Many Processes Instead of Bounded Batches

<!-- METADATA
pattern: OPT85
impact: HIGH
class: structural
detector: critical-path
risk: MEDIUM
affected_files: "package.json,pyproject.toml,pytest.ini,setup.cfg,tox.ini,conftest.py,Cargo.toml,.github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: run-tests-in-fewer-processes
title_template: "Repeated work starts a new process or worker pool for every item"
-->

**Auto-detected from a drilled log.** The OPT85 startup leaves require at least ten timestamped, strictly serial iterations. Test subprocesses use the runner's ordinary start/work/completion output. Tool loops use repeated shell-trace commands (`+ ...` or `> ...`) with one argv prefix and a distinct final argument; startup is measured from each trace line to that process's first output line, and an invocation that prints nothing withholds the finding. Their category comes from the measured dominant step. Worker-pool loops use the runner's own start/ready/close lifecycle lines. Explicit crash isolation, fork-per-test, per-case process isolation, `isolate: true`, `--isolate` or `--forked` withholds the finding. Unparseable timestamps, mixed commands, overlapping iterations, retries, periodic progress lines and per-image scanner loops fail closed.

**TL;DR**: A slow job spends most of each serial iteration starting the same tool process or worker pool. Keep a bounded pool alive across cases, or process a memory-capped batch of items per tool start. Tests still keep every case, while packaging and analysis loops still keep every input.

**Anti-pattern**: Four shapes of the same cost.

1. **A process per test case.** A parametrized suite whose every case shells out (`subprocess.run([sys.executable, "checker.py", ...])`, a CLI entry point, a helper script or a stub binary), so each case pays interpreter start, imports and compilation before any logic runs. With hundreds or thousands of cases, the startup is the suite.
2. **A binary per test file (Rust).** Every file directly under a crate's `tests/` directory is its own integration-test target. Each one is linked against the crate and its dependencies, and `cargo test` runs the binaries one after another, so tests only run in parallel inside a binary.
3. **A tool process per item.** A packaging, build or analysis loop launches the same interpreter or compiler for every input, even though a bounded child can safely handle several inputs before exiting.
4. **A worker pool per case.** Each case starts and tears down the same worker pool instead of resetting case-scoped state and retaining the bounded workers until the suite's final teardown.

**Relation to OPT78**: same family (setup paid per unit instead of once), different mechanism. [OPT78](#opt78--per-file-test-isolation-rebuilding-shared-module-state) is vitest's per-file module registry, a setting inside one test process, emitted by its own log leaf; its scope note keeps it vitest-only, and this entry does not widen it. OPT85 is the operating-system process or the linked binary, whatever the runner.

**Detection heuristic**:

1. The drilled long pole's dominant step category is `build`, `scan` or `test`. This is a gate only: it holds before and after a regression alike, so it cannot identify one by itself.
2. Process per case: a declared pytest invocation, Cargo test-binary banner, or structured verification-script boundary starts each iteration; its first-work and completion lines are timestamped.
3. Tool/pool loop: timestamped shell traces repeat the same argv prefix with a unique last argument, or ordinary pool lifecycle lines bind one pool to a unique case. The pole's measured dominant step supplies the tool-loop category. Mixed tools and explicitly isolated cases are withheld rather than treated as reusable startup.
4. For either measured shape, at least ten unique iterations must be strictly serial. Median startup must be at least half the median iteration, and count × median startup must reach 20 seconds.
5. Binary per file: the crate has several `tests/*.rs` files, and the captured log shows one `Running tests/<name>.rs` line per file. Corroborate with timing: the link time per binary (`cargo test --no-run` timed, or `cargo build --timings`) and the gaps between binaries in the log.

The shape alone is not a finding. The measured share of the step it accounts for is the claim.

**Fix recipe**:

- **Process per case**: load or compile the code under test once per worker (a session- or module-scoped fixture), and run each case in-process with fresh state: new globals or a fresh module namespace, the case's existing fixtures, and every piece of process state the case can touch (environment variables, working directory, `sys.argv`, patched modules, signal handlers) saved before and restored after it. Keep a small set of real subprocess cases for whatever depends on the process boundary: argument parsing, exit codes, stdout and stderr wiring, signal handling, and isolation itself.
- **Binary per file**: move the integration tests into one test target, for example `tests/all/main.rs` declaring each former file as a module (`mod foo;`). Every test keeps its body and gains a module path. The crate is linked once, and the harness runs all tests in parallel.
- **Tool process per item**: safest first, put a measured memory ceiling on each batch, keep the existing per-item output and failures, and send several items to one tool process. Compare produced bytes or reports before increasing the cap.
- **Worker pool per case**: reset case-scoped state after every case, retain a fixed-size pool across cases, and close it in the suite's final teardown. Keep a canary that detects state leaking from one case into the next.
- **Isolation exception**: when crash isolation, fork-per-test or another per-case process boundary is part of the suite's correctness contract, keep it. Do not trade that contract for worker reuse; optimize work inside each isolated case instead.
- Either way, turn on slow-test reporting (`pytest --durations=N` in the configuration, or the runner's timing report) so the next regression of this shape is visible in the log.

**Mandatory guardrail (this pattern is invalid without it)**: the collected test list before and after must match (diff the collect-only listing; a Rust conversion adds a module path to every test name, so map each old name to its new one and check that none is lost or duplicated); each case must still execute the same code path; state a case can leak must be reset explicitly. Put a deliberately broken iteration at several positions and require every position to fail, then add a state-leak canary. The converted suite must also pass in random order where the runner can shuffle (for example with pytest-randomly). Stable Rust's test harness cannot shuffle, so run the converted binary both with `--test-threads=1` and with the default parallelism and require both green.

**No-weakening rail**: never drop, merge or skip cases, and never skip setup a case needs, to make the suite fit in one process. Cases that test process behaviour stay real subprocesses.

**Failure mode, plainly**: one process lets a case pass only because an earlier case left a global, an environment variable or a patched module behind. Separate processes made that impossible; the conversion makes it possible, so the reset and the order checks are what keep a green meaning something.

**Conservative rollout (REQUIRED)**: convert one suite at a time; run the old and new paths side by side over real PR traffic and compare case lists and results; keep the subprocess path for the boundary cases permanently.

**Sizing**: the modeled saving is a ceiling, never a promise. Without a known batch cap it is at most `(N − 1) × median startup`; the first process remains. With cap `C`, it is `(N − ceil(N/C)) × median startup`, so every batch's startup remains. Multiply that measured ceiling by the workflow's 30-day run count when it is available; otherwise state that the monthly saving is unsized because the count is unavailable. Running independent iterations concurrently is an alternative on those same measured seconds, never an added saving. **Benchmark first.**

**Runner-minute effect**: **saving** — batching or retaining the bounded pool removes measured startup work from the same runner. Report it as **at most** the measured monthly ceiling and never credit the process starts that remain.

**Public evidence**, exactly as reported by the source issues, not a forecast for your repo:

- openclaw/openclaw [#200290](https://github.com/openclaw/openclaw/pull/200290): median elapsed time changed from 64.5 seconds to 40.6 seconds.
- openclaw/openclaw [#196117](https://github.com/openclaw/openclaw/pull/196117).

**Risk**: **MEDIUM**. Reversible, but in-process execution can let one case's leftovers decide another's result. Never list as a quick win.

---

### OPT87 — Tests Wait on a Slow Dependency They Do Not Verify

<!-- METADATA
pattern: OPT87
impact: HIGH
class: structural
detector: critical-path
risk: HIGH
affected_files: "conftest.py,pyproject.toml,pytest.ini,.github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: stub-slow-external-dependency-in-tests
title_template: "Tests wait on a slow external dependency they do not verify"
-->

**Not auto-detected yet.** No router emits OPT87 today, so `scan.py` lists it in `catalog_structural_patterns_without_detector` and the audit never claims to have checked it. No audit phase applies it; a reader applies it by hand, reading the drilled long pole's log and the test code against the heuristic below.

**TL;DR**: Tests on the slowest job call a real, slow dependency (a network API, a model endpoint, a package registry, a remote service) for behaviour the tests are not about, so they spend their time waiting on calls, timeouts and retries. Stub that dependency at its boundary in the pull-request suite, and keep a run against the real dependency elsewhere so the integration is still checked.

**Anti-pattern**: A unit or component suite reaches the network because a mock is missing, a fixture does not cover a new code path, or the suite was written against the live service from the start. Each test then waits for a response, a connection timeout or a retry budget, and the suite's runtime tracks the dependency's latency instead of the code under test. An evaluation or smoke workflow that calls a paid model for every case is the same cost, paid in both time and money.

**Relation to OPT19**: [OPT19](#opt19--test-source-sleep-dominance-includes-playwright-waitfortimeout) is a literal sleep in test source. OPT87 is waiting on an external call; the two often appear together (a retry loop with a sleep between attempts).

**Detection heuristic** (manual; read, never inferred):

1. The drilled long pole's dominant step category is `test`.
2. Per-test durations (`pytest --durations=N`, or the runner's equivalent) show many tests clustered near one value that matches a timeout or retry budget, or a few tests far slower than the rest.
3. The log or test code shows the external call: connection errors, DNS failures, retries or rate-limit responses that the test swallows; a real client constructed without a fixture override; or an API credential passed to the test step's environment.

**Fix recipe**:

1. Stub at the boundary the code already has (the client interface or adapter), with a fake that returns recorded or minimal realistic responses. Prefer one shared fixture over per-test patches, so a new test inherits the stub.
2. Make an un-stubbed call fail fast in the pull-request lane (block outbound sockets in the test session, with an allow-list for local services), so the next missing mock is a red test instead of a slow green one.
3. For model or evaluation calls, run pull-request CI against a dummy model that returns a fixed response, and spend the real model on a scheduled or post-merge run.
4. Keep the real-dependency run: the same tests, or a contract test of the boundary, against the real dependency on a schedule, after merge or in the merge queue, with someone alerted when it fails.

**Mandatory guardrail (this pattern is invalid without it)**: never mock away the thing the test exists to verify. A test whose subject is the integration itself (the client against the real API, the resolver against the real registry) moves to the real-dependency run; it is not stubbed. The real-dependency run must exist before the stub lands.

**No-weakening rail**: the same tests and the same assertions run after the change. A stub returns data recorded from the real dependency, with credentials, tokens and auth headers scrubbed before the recording is committed, refreshed when the dependency changes, never whatever makes the assertion pass.

**Failure mode, plainly**: the stub drifts from the real dependency, and the suite stays green while production breaks. The real-dependency run is what catches that drift; without it this pattern trades a slow suite for a blind one.

**Conservative rollout (REQUIRED)**: introduce the stub behind a fixture; run both the stubbed and the real-dependency paths over a stretch of PR traffic and compare results; only then drop the real calls from the pull-request lane.

**Sizing: deliberately uncredited**. No `_SIZING` model. The ceiling is the measured time of the affected tests, never a forecast. **Benchmark first.**

**Real-world example (OpenAI)**, their numbers, not a forecast for your repo:

- OpenAI's Core Experimentation team, ["Maintaining software with the GPT-6 family"](https://developers.openai.com/blog/maintaining-software-with-the-gpt-6-family): "adding a missing mock cut a 63-test resolver suite’s runtime from 592.6 seconds to 29.8 seconds—a 95% reduction, with all 63 tests retained." The post publishes the figure but does not name the repository or link CI runs.
- openai/evals commit [feed6c75](https://github.com/openai/evals/commit/feed6c75d47bdfb9ec0c8eea3ce9932934d47324) (2023-03-18), "Change CI to use a dummy model call": the workflow that smoke-tests each new eval stopped passing an API key and ran every new eval against `dummy-chat` and `dummy-completion` models with `--max_samples 10`, instead of a live model. No timing was published, and the 2023 run history is no longer retrievable.

**Risk**: **HIGH**. A stub can hide a real integration failure. Never list as a quick win.

---

### OPT122 — Setup I/O runs before an independent install

<!-- METADATA
pattern: OPT122
impact: MEDIUM
class: structural
detector: setup-io-overlap
risk: MEDIUM
affected_files: ".github/workflows/*.yml,.github/workflows/*.yaml"
fix_strategy: overlap-setup-io
title_template: "Setup I/O runs before an independent install"
-->

**Detection:** Look at the drilled job's actual completed step spans for a
contiguous sequence of unconditional setup steps followed by dependency
installation. Each takes at least five seconds and runs in order. The workflow and captured runner command groups
must agree on a literal Docker image pull, Rustup target or toolchain
download, or a supported APT refresh and small-package install, followed by
a separate `npm ci --ignore-scripts`. Lifecycle scripts can read or change
other setup state, so a general dependency install is insufficient. Withhold
when the steps, commands or spans cannot be matched uniquely, when the
workflow has environment or shell overrides, when steps already overlap,
when changing certificate trust could affect registry access, or when a
container startup is combined with the pull. OPT83 separately
handles moving a recognized database startup alongside an install.

**Sizing:** The shorter of the total measured setup time and the measured
install time is an upper bound on potential overlap in this capture, not a credited saving. Parallel I/O can compete
for bandwidth or CPU. Runner-minute and merge-wait effects stay unsized
until a same-runner comparison isolates them (#603).

**Fix recipe:**

1. Keep every prerequisite before the background operation. Measure
   whether the download can overlap with the independent install on the
   same runner. Keep database startup and readiness checks in the foreground.
2. Capture each background process's PID and wait for its exit status
   before use. A background failure must fail the job. Preserve failures
   from the other steps and clean up background work if a prerequisite fails.
3. Before reusing a Rust toolchain, check that the exact requested toolchain
   and target are available. Download on a cache miss or invalid restore.
   For APT, check the requested package is installed before refreshing
   package lists. Leave any security updates or version requirements intact.
4. Compare step intervals and total job time for the same workload and runner.
   Keep the required checks and tests unchanged.

**Command references:** [Docker image pull](https://docs.docker.com/reference/cli/docker/image/pull/)
(CLI 28.5.2), [Rustup cross-compilation](https://rust-lang.github.io/rustup/cross-compilation.html)
and [toolchains](https://rust-lang.github.io/rustup/concepts/toolchains.html)
(1.28.2), [apt-get](https://manpages.debian.org/trixie/apt/apt-get.8.en.html)
(3.0.3), and [npm ci](https://docs.npmjs.com/cli/v11/commands/npm-ci/)
(11.6.2). These sources document the command behavior, without quantifying
the saving on a given repository.

```json report-defaults-contract
{
  "setup-io-overlap-step-floor": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt122_overlap_setup_io.py:MIN_IO_STEP_S": 5
    }
  }
}
```

---
