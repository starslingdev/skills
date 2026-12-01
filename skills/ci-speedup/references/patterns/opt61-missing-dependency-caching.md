---
pattern: OPT61
impact: HIGH
class: static
detector: yaml-path-absent
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: missing-dependency-caching
title_template: 'Missing Dependency Caching'
category: 12
---

# OPT61 — Missing Dependency Caching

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
