---
pattern: OPT133
impact: MEDIUM
class: data-driven
detector: test-first-use-download
risk: LOW
affected_files: '**/test_*.py,**/conftest.py,**/*.test.ts,**/*.spec.ts'
fix_strategy: cache-first-use-test-download
title_template: 'Test code requests a first-use download'
category: 1
detector_module: opt133_test_downloads
---

# OPT133 — Test Code Requests a First-Use Download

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
