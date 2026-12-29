---
pattern: OPT120
impact: MEDIUM
class: data-driven
detector: per-test-db-reset
risk: MEDIUM
affected_files: '**/conftest.py,**/test_*.py,**/*.test.*,**/*.spec.*,spec/*.rb'
fix_strategy: keep-test-isolation-with-cheaper-database-resets
title_template: 'Tests reset the database with per-case truncation or flush'
category: 2
detector_module: opt120_per_test_db_reset
---

# OPT120 — Tests reset the database with per-case truncation or flush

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
