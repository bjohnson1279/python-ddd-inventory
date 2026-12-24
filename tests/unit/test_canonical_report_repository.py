"""How the repository calls the schema's report functions. The functions themselves, forced RLS and
real asyncpg errors are covered by the parent repository's tests/harness/test_canonical_report_backends.py."""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy.exc import DBAPIError

from scripts import run_reporting
from src.infrastructure.canonical.report_repository import CanonicalReportRepository, ReportValidationError


class FakeEngine:
    def __init__(self, rows=(), error=None):
        self.rows, self.error, self.calls = list(rows), error, []

    @asynccontextmanager
    async def begin(self):
        yield self

    async def execute(self, statement, params):
        self.calls.append((str(statement), params))
        if self.error and "set_config" not in str(statement):
            raise self.error
        return self

    def scalars(self):
        return iter(self.rows)


def database_error(sqlstate, message):
    orig = Exception(f"<class 'asyncpg.Error'>: {message}")
    orig.sqlstate = sqlstate
    orig.__cause__ = type("Cause", (Exception,), {"message": message})()
    return DBAPIError("SELECT", {}, orig)


async def test_every_call_sets_the_tenant_first():
    engine = FakeEngine(['{"id": "x"}'])
    repo = CanonicalReportRepository(engine)
    assert await repo.create("t1", "u1", "n", None, "STOCK", {"sku": "A"}) == {"id": "x"}
    assert await repo.run("t1", "u1", "r1", "csv") == {"id": "x"}
    assert await repo.schedule("t1", "u1", "r1", "0 9 * * *", "csv", "INTERNAL") == {"id": "x"}
    assert await repo.get_execution("t1", "x") == {"id": "x"}
    assert await repo.set_schedule_active("t1", "x", True) == {"id": "x"}
    for listing in (repo.list, repo.list_executions, repo.list_schedules, repo.run_due):
        assert await listing("t1") == [{"id": "x"}]
    assert [params for _, params in engine.calls[::2]] == [{"tenant_id": "t1"}] * 9
    assert engine.calls[1][1]["filters"] == '{"sku": "A"}' and engine.calls[1][1]["actor"] == "u1"
    assert '"inventory".create_report(' in engine.calls[1][0]


async def test_content_is_returned_as_is_and_null_means_missing():
    assert await CanonicalReportRepository(FakeEngine(["a,b\r\n"])).content("t1", "e") == "a,b\r\n"
    missing = CanonicalReportRepository(FakeEngine([None]))
    assert await missing.content("t1", "e") is None and await missing.run("t1", "u", "r", "csv") is None


async def test_only_an_invalid_parameter_becomes_a_message_for_the_caller():
    refused = CanonicalReportRepository(FakeEngine(error=database_error("22023", "Report format must be csv or json")))
    with pytest.raises(ReportValidationError, match="^Report format must be csv or json$"):
        await refused.run("t1", "u1", "r1", "pdf")
    with pytest.raises(DBAPIError):
        await CanonicalReportRepository(FakeEngine(error=database_error("42501", "secret"))).list("t1")


async def test_a_tenant_and_a_dedicated_schema_are_required():
    with pytest.raises(ValueError, match="tenant_id"):
        await CanonicalReportRepository(FakeEngine()).list(" ")
    for schema in ("public", "bad-name"):
        with pytest.raises(ValueError, match="schema"):
            CanonicalReportRepository(FakeEngine(), schema)


async def test_the_worker_runs_due_reports_on_canonical_storage(monkeypatch):
    engine = FakeEngine(['{"id": "e1", "status": "COMPLETED"}'])
    disposed = []

    async def dispose():
        disposed.append(True)

    monkeypatch.setenv("REPORTING_WORKER_TENANT", "t1")
    monkeypatch.setenv("STORAGE_MODE", "canonical")
    monkeypatch.setattr(run_reporting, "get_canonical_runtime", lambda: type("R", (), {"reports": CanonicalReportRepository(engine)}))
    monkeypatch.setattr(run_reporting, "dispose_canonical_runtime", dispose)
    await run_reporting.main()
    assert engine.calls[0][1] == {"tenant_id": "t1"} and "run_due_reports" in engine.calls[1][0]
    assert disposed == [True]
