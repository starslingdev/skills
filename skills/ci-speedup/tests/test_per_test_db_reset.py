"""OPT120 connects a per-test reset lead to the drilled suite's measurements."""

import json
import shutil

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture


_FIXTURE = """import pytest

@pytest.fixture(autouse=True)
def database_reset(db):
    yield
    db.execute("TRUNCATE TABLE test_rows RESTART IDENTITY CASCADE")
"""


@pytest.mark.parametrize("source,path,command", [
    (_FIXTURE, "tests/conftest.py", "pytest --durations=0"),
    ("from django.test import TransactionTestCase\n\nclass DbTests(TransactionTestCase):\n"
     "    def test_write(self): pass\n", "tests/test_models.py", "pytest"),
    ("class DbTests(unittest.TestCase):\n    def tearDown(self):\n"
     "        self.conn.execute('TRUNCATE TABLE items')\n",
     "tests/test_models.py", "python -m unittest"),
    ("afterEach(async () => { await db.query('TRUNCATE TABLE items'); });",
     "tests/db.test.ts", "pnpm vitest run"),
    ("DatabaseCleaner.strategy = :truncation\n"
     "RSpec.configure do |config|\n  config.after(:each) { DatabaseCleaner.clean }\nend\n",
     "spec/spec_helper.rb", "bundle exec rspec"),
])
def test_per_test_reset_emits_an_unsized_lead(tmp_path, monkeypatch, source, path, command):
    hits, report = _replay(tmp_path, monkeypatch, source, path, command)
    assert len(hits) == 1, "expected an OPT120 lead for repeated database reset"
    assert not hits[0]["db_reset"].get("measured_teardown_s")
    assert hits[0]["runner_min_saving"] is None
    assert "unsized" in report


@pytest.mark.parametrize("source,path,command", [
    (_FIXTURE.replace("autouse=True", "scope='session', autouse=True"),
     "tests/conftest.py", "pytest"),
    (_FIXTURE.replace("TRUNCATE TABLE test_rows RESTART IDENTITY CASCADE", "ROLLBACK"),
     "tests/conftest.py", "pytest"),
    ("afterAll(async () => { await db.query('TRUNCATE TABLE items'); });",
     "tests/db.test.ts", "pnpm vitest run"),
    ("// afterEach(() => db.query('TRUNCATE TABLE items'));",
     "tests/db.test.ts", "pnpm vitest run"),
    ("DatabaseCleaner.strategy = :truncation\nconfig.after(:suite) { DatabaseCleaner.clean }\n",
     "spec/spec_helper.rb", "bundle exec rspec"),
])
def test_database_reset_requires_per_test_cleanup(tmp_path, monkeypatch, source, path, command):
    hits, _ = _replay(tmp_path, monkeypatch, source, path, command)
    assert hits == []


@pytest.mark.parametrize("count,expected", [(2, 0.14), (5, None)])
def test_measured_teardown_requires_complete_test_counts(tmp_path, monkeypatch, count, expected):
    log = [
        "============================= slowest durations =============================",
        "0.08s teardown tests/test_db.py::test_a",
        "0.06s teardown tests/test_db.py::test_b",
        f"============================== {count} passed in 2.00s ==============================",
    ]
    hits, report = _replay(tmp_path, monkeypatch, _FIXTURE, "tests/conftest.py",
                           "pytest --durations=0", log)
    assert hits[0]["db_reset"].get("measured_teardown_s") == expected
    assert hits[0]["runner_min_saving"] is None
    if expected:
        assert "0.14s" in report


@pytest.mark.parametrize("profile_path,expected", [
    ("tests/conftest.py", 0.14), ("other/conftest.py", None),
])
def test_cprofile_row_must_match_the_reset_hook(tmp_path, monkeypatch, profile_path, expected):
    log = [
        "   ncalls  tottime  percall  cumtime  percall filename:lineno(function)",
        f"        4    0.002    0.001    0.140    0.035 {profile_path}:4(database_reset)",
    ]
    hits, _ = _replay(tmp_path, monkeypatch, _FIXTURE, "tests/conftest.py",
                      "python -m cProfile -m pytest", log)
    assert hits[0]["db_reset"].get("profiled_reset_hook_s") == expected
    assert hits[0]["runner_min_saving"] is None


_SQLALCHEMY_LOOP = """import pytest
from sqlalchemy import text

@pytest.fixture(autouse=True)
def clean_tables(session):
    yield
    for table in reversed(Base.metadata.sorted_tables):
        session.execute(text(f"TRUNCATE TABLE {table.name} RESTART IDENTITY CASCADE"))
"""

_JS_RESET = "afterEach(async () => { await db.query('TRUNCATE TABLE items'); });\n"


@pytest.mark.parametrize("source,path,command,extra", [
    # A SQLAlchemy metadata loop builds each TRUNCATE with an f-string.
    (_SQLALCHEMY_LOOP, "tests/conftest.py", "pytest", None),
    # Python test modules outside a tests/ directory, and Django's own runner.
    ("from django.test import TransactionTestCase\n\nclass DbTests(TransactionTestCase):\n"
     "    def test_write(self): pass\n", "test_models.py", "pytest", None),
    ("from django.test import TransactionTestCase\n\nclass DbTests(TransactionTestCase):\n"
     "    def test_write(self): pass\n", "shop/tests.py", "python manage.py test", None),
    ("from django.test import TransactionTestCase\n\nclass DbTests(TransactionTestCase):\n"
     "    def test_write(self): pass\n", "shop/tests.py", "django-admin test", None),
    # Shared per-test cleanup registered by the runner's setup file.
    (_JS_RESET, "tests/db-setup.ts", "pnpm vitest run",
     {"vitest.config.ts": "export default defineConfig({ test: { setupFiles: ['./tests/db-setup.ts'] } })\n"}),
    (_JS_RESET, "jest.setup.js", "npx jest",
     {"jest.config.js": "module.exports = { setupFilesAfterEnv: ['<rootDir>/jest.setup.js'] };\n"}),
    # Expression-bodied hooks, beforeEach, and Prisma raw SQL.
    ("afterEach(() => db.query('TRUNCATE TABLE items'));\n", "tests/db.test.ts", "pnpm vitest run", None),
    ("beforeEach(async () => { await db.query('TRUNCATE TABLE items'); });\n",
     "tests/db.test.ts", "pnpm vitest run", None),
    ("afterEach(async () => { await prisma.$executeRawUnsafe('TRUNCATE TABLE items CASCADE'); });\n",
     "tests/db.test.ts", "pnpm vitest run", None),
    ("test.afterEach(async () => { await db.execute(sql`TRUNCATE TABLE items`); });\n",
     "tests/db.spec.ts", "pnpm vitest run", None),
    # DatabaseCleaner's documented around hook, and a per-ORM strategy.
    ("DatabaseCleaner.strategy = :truncation\nRSpec.configure do |config|\n"
     "  config.around(:each) do |example|\n    DatabaseCleaner.cleaning { example.run }\n  end\nend\n",
     "spec/support/database_cleaner.rb", "bundle exec rspec", None),
    ("DatabaseCleaner[:active_record].strategy = :truncation\nRSpec.configure do |config|\n"
     "  config.after(:each) { DatabaseCleaner.clean }\nend\n",
     "spec/support/database_cleaner.rb", "bundle exec rspec", None),
    # The selected suite holds the resetting conftest.
    (_FIXTURE, "tests/integration/conftest.py", "pytest tests/integration",
     {"tests/integration/test_db.py": "def test_db(): pass\n"}),
    (_FIXTURE, "tests/integration/conftest.py", "pip install pytest && pytest tests/integration/test_db.py::test_db",
     {"tests/integration/test_db.py": "def test_db(): pass\n"}),
])
def test_common_reset_shapes_emit_a_lead(tmp_path, monkeypatch, source, path, command, extra):
    hits, _ = _replay(tmp_path, monkeypatch, source, path, command, extra=extra)
    assert len(hits) == 1, "expected an OPT120 lead for repeated database reset"
    assert hits[0]["runner_min_saving"] is None


@pytest.mark.parametrize("source,path,command,extra", [
    # A job that selects a different suite does not load the resetting conftest.
    (_FIXTURE, "tests/integration/conftest.py", "pytest tests/unit",
     {"tests/unit/test_math.py": "def test_add(): pass\n"}),
    (_FIXTURE, "tests/integration/conftest.py", "pip install pytest && pytest tests/unit",
     {"tests/unit/test_math.py": "def test_add(): pass\n"}),
    (_FIXTURE, "tests/integration/conftest.py", "pytest --ignore tests/integration",
     {"tests/unit/test_math.py": "def test_add(): pass\n"}),
    (_FIXTURE, "tests/integration/conftest.py", "pytest --ignore=tests/integration tests",
     {"tests/unit/test_math.py": "def test_add(): pass\n"}),
    # Module scope and one-time class setup reset once, not per test.
    (_FIXTURE.replace("autouse=True", "scope='module', autouse=True"), "tests/conftest.py", "pytest", None),
    ("import unittest\n\nclass DbTests(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls):\n"
     "        cls.conn.execute('TRUNCATE TABLE items')\n", "tests/test_models.py", "pytest", None),
    # TRUNCATE in application code, not in a test hook.
    ("class Maintenance:\n    def tearDown(self):\n        self.conn.execute('TRUNCATE TABLE items')\n",
     "app/maintenance.py", "pytest", None),
    # A hook quoted inside a string registers nothing.
    ('const snippet = "afterEach(() => { db.query(\'TRUNCATE TABLE items\'); });";\n',
     "tests/docs.test.ts", "pnpm vitest run", None),
    ("const snippet = `afterEach(() => { db.query('TRUNCATE TABLE items'); })`;\n",
     "tests/docs.test.ts", "pnpm vitest run", None),
    # `truncate` as an ordinary function, not SQL.
    ("afterEach(() => { truncate(log, 10); text.truncate(); });\n",
     "tests/log.test.ts", "pnpm vitest run", None),
    # An unreferenced setup-like file is not loaded by the runner.
    (_JS_RESET, "tests/db-setup.ts", "pnpm vitest run", None),
    # Suite-scoped DatabaseCleaner work.
    ("DatabaseCleaner.strategy = :truncation\nRSpec.configure do |config|\n"
     "  config.after(:suite) do\n    DatabaseCleaner.clean\n  end\nend\n",
     "spec/support/database_cleaner.rb", "bundle exec rspec", None),
])
def test_one_time_or_unrelated_reset_stays_quiet(tmp_path, monkeypatch, source, path, command, extra):
    hits, _ = _replay(tmp_path, monkeypatch, source, path, command, extra=extra)
    assert hits == []


def _replay(tmp_path, monkeypatch, source, source_path, command, report_lines=(), extra=None):
    fixture = tmp_path / "per-test-db-reset"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    workflow = fixture / "workflows" / "ci.yml"
    workflow.write_text(workflow.read_text().replace("make test-32", command))
    path = fixture / source_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    for relative, text in (extra or {}).items():
        target = fixture / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    responses = fixture / "responses.json"
    data = json.loads(responses.read_text())
    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            job["steps"][0]["name"] = f"Run {command}"
            data["logs"][str(job["id"])] = "\n".join([
                f"{job['started_at']} ##[group]Run {command}",
                f"{job['started_at']} {command}",
                f"{job['started_at']} ##[endgroup]",
                *(f"{job['completed_at']} {line}" for line in report_lines),
            ])
    responses.write_text(json.dumps(data))
    scratch = tmp_path / "replay"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    return [f for f in doc["findings"] if f.get("pattern") == "OPT120"], report
