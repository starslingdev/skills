---
pattern: OPT128
impact: MEDIUM
class: data-driven
detector: disposable-postgres-durability
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: benchmark-disposable-postgres-durability
title_template: 'Disposable Postgres keeps full durability on a database test gate'
category: 2
detector_module: opt128_disposable_postgres_durability
---

# OPT128 — Disposable Postgres keeps full durability on a database test gate

## Detection

A measured required check spends its dominant step testing against a disposable
official Postgres service or an earlier job-local `docker run --rm` launch on
a positively identified GitHub-hosted runner. The
workflow declares no custom durability options, conflicting database endpoint,
external database storage, custom startup configuration or tmpfs. Require a
Postgres database test step or a local database scope in the measured step. A
captured test log with a local database endpoint may instead establish
database setup as at least half the captured test step. Generic integration-test labels and non-gating jobs are
insufficient.

## Fix recipe

Confirm the server contains only test data and is recreated on every job. For
that disposable database only, benchmark `fsync=off`,
`synchronous_commit=off` and `full_page_writes=off`, or a Linux Docker tmpfs at
the image's actual `PGDATA` path. Postgres 18 changed the official image's data
directory layout. Size tmpfs for the database and the runner's available memory.
Use default durability on any separate migration job that needs to model real
durability. Never change a database that outlives the job or contains real data.

## Sizing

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
