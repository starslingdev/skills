---
pattern: OPT116
impact: HIGH
class: data-driven
detector: measured-test-schema-build
risk: MEDIUM
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml,**/migrations/**,**/*.sql'
fix_strategy: reuse-test-schema-with-migration-coverage
title_template: 'The Test Database Is Rebuilt From an Empty Schema on Every Run'
category: 12
detector_module: opt116_test_schema_build
---

# OPT116 — The Test Database Is Rebuilt From an Empty Schema on Every Run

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
