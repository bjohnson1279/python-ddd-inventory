"""HTTP contract of the canonical report routes: roles, status codes and downloads.

The repository is an in-memory fake that raises the real validation error. Figures, exports and
isolation under forced RLS are proven against PostgreSQL 16 by the parent repository's
tests/harness/test_canonical_reports.py and test_canonical_report_backends.py.
"""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.infrastructure.auth.security import ROLE_PERMISSIONS
from src.infrastructure.canonical.report_repository import ReportValidationError
from src.presentation import canonical_router as cr


class FakeReports:
    def __init__(self):
        self.reports, self.executions, self.schedules = {}, {}, {}

    async def create(self, tenant_id, actor_id, name, description, kind, filters):
        if not name:
            raise ReportValidationError("A report needs a name of 1 to 200 characters")
        report = {"id": f"r{len(self.reports)}", "tenantId": tenant_id, "name": name, "type": kind, "filters": filters, "createdBy": actor_id}
        self.reports[report["id"]] = report
        return report

    async def list(self, tenant_id):
        return [r for r in self.reports.values() if r["tenantId"] == tenant_id]

    async def run(self, tenant_id, actor_id, report_id, fmt):
        if fmt not in ("csv", "json"):
            raise ReportValidationError("Report format must be csv or json")
        report = self.reports[report_id]
        failed = report["name"] == "too long"
        execution = {"id": f"e{len(self.executions)}", "tenantId": tenant_id, "type": report["type"], "format": fmt,
                     "requestedBy": actor_id, "error": "more than 10,000 rows" if failed else None}
        self.executions[execution["id"]] = execution
        return execution

    async def list_executions(self, tenant_id, limit=100):
        return [e for e in self.executions.values() if e["tenantId"] == tenant_id]

    async def get_execution(self, tenant_id, execution_id):
        return next((e for e in await self.list_executions(tenant_id) if e["id"] == execution_id), None)

    async def content(self, tenant_id, execution_id):
        return None if self.executions[execution_id]["error"] else "sku\r\n"

    async def schedule(self, tenant_id, actor_id, report_id, cron, fmt, delivery):
        if not cron:
            raise ReportValidationError("Schedules run daily or weekly in UTC")
        self.schedules["s0"] = {"id": "s0", "tenantId": tenant_id, "cronExpression": cron, "format": fmt, "deliveryMethod": delivery, "active": True}
        return self.schedules["s0"]

    async def list_schedules(self, tenant_id):
        return [s for s in self.schedules.values() if s["tenantId"] == tenant_id]

    async def set_schedule_active(self, tenant_id, schedule_id, active):
        found = next((s for s in await self.list_schedules(tenant_id) if s["id"] == schedule_id), None)
        return found and {**found, "active": active}

    async def run_due(self, tenant_id):
        return await self.list_executions(tenant_id)


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(cr, "get_canonical_runtime", lambda: SimpleNamespace(reports=api_repo))
    api_repo = FakeReports()
    app = FastAPI()

    @app.middleware("http")
    async def token(request: Request, call_next):
        tenant, user, role = request.headers["x-test-token"].split("/")
        request.state.claims = {"tenantId": tenant, "sub": user, "role": role}
        return await call_next(request)

    app.include_router(cr.router)
    client = TestClient(app)

    def call(method, path, body=None, who="t1/u1/manager"):
        return client.request(method, "/api/v1/canonical/reports" + path, json=body, headers={"x-test-token": who})

    call.repo = api_repo
    return call


def make(api, kind="STOCK", name="Stock"):
    created = api("POST", "", {"name": name, "type": kind})
    assert created.status_code == 201, created.text
    return created.json()["report"]["id"]


def test_report_roles_match_the_permission_table():
    for permission, roles in cr.REPORT_ROLES.items():
        assert roles == {role for role, held in ROLE_PERMISSIONS.items() if permission in held}, permission


def test_create_and_list_use_the_token_identity(api):
    created = api("POST", "", {"name": "Stock", "type": "STOCK", "filters": {"sku": "A"}}).json()["report"]
    assert (created["tenantId"], created["createdBy"], created["filters"]) == ("t1", "u1", {"sku": "A"})
    assert api("GET", "").json() == {"reports": [created]}
    assert api("GET", "", who="t2/u9/manager").json() == {"reports": []}
    refused = api("POST", "", {"type": "STOCK"})
    assert (refused.status_code, refused.json()["detail"]) == (400, "A report needs a name of 1 to 200 characters")


def test_a_body_tenant_that_is_not_the_tokens_is_refused(api):
    report = make(api)
    api("POST", f"/{report}/schedule", {"cronExpression": "0 9 * * *"})
    for path, body in (("", {"name": "x", "type": "STOCK"}), (f"/{report}/execute", {}), (f"/{report}/schedule", {}),
                       ("/schedules/s0/active", {"active": True})):
        assert api("POST", path, {**body, "tenantId": "t2"}).status_code == 403, path


def test_run_and_download(api):
    report = make(api)
    ran = api("POST", f"/{report}/execute", {})
    assert ran.status_code == 202
    execution = ran.json()["execution"]
    assert (execution["format"], execution["requestedBy"], ran.json()["executionId"]) == ("csv", "u1", execution["id"])
    assert api("GET", f"/executions/{execution['id']}").json() == {"execution": execution}
    assert api("GET", "/executions").json() == {"executions": [execution]}
    download = api("GET", f"/executions/{execution['id']}/content")
    assert download.text == "sku\r\n" and download.headers["content-type"] == "text/csv; charset=utf-8"
    assert download.headers["content-disposition"] == f'attachment; filename="report-{execution["id"]}.csv"'
    assert download.headers["cache-control"] == "private, no-store"
    as_json = api("POST", f"/{report}/execute", {"format": "json"}).json()["executionId"]
    assert api("GET", f"/executions/{as_json}/content").headers["content-type"] == "application/json"
    assert api("POST", f"/{report}/execute", {"format": "pdf"}).status_code == 400


def test_a_failed_export_says_why(api):
    execution = api("POST", f"/{make(api, name='too long')}/execute", {}).json()["executionId"]
    refused = api("GET", f"/executions/{execution}/content")
    assert (refused.status_code, refused.json()["detail"]) == (409, "more than 10,000 rows")


def test_schedules(api):
    report = make(api)
    scheduled = api("POST", f"/{report}/schedule", {"cronExpression": "0 9 * * *"})
    assert scheduled.status_code == 201
    assert (scheduled.json()["schedule"]["format"], scheduled.json()["schedule"]["deliveryMethod"]) == ("csv", "INTERNAL")
    assert api("POST", f"/{report}/schedule", {}).status_code == 400
    assert len(api("GET", "/schedules").json()["schedules"]) == 1
    assert api("POST", "/schedules/s0/active", {"active": False}).json()["schedule"]["active"] is False
    assert api("POST", "/schedules/s0/active", {"active": "no"}).status_code == 422
    api("POST", f"/{report}/execute", {})
    assert len(api("POST", "/scheduler/tick").json()["executions"]) == 1


def test_another_tenant_finds_nothing(api):
    report = make(api)
    execution = api("POST", f"/{report}/execute", {}).json()["executionId"]
    api("POST", f"/{report}/schedule", {"cronExpression": "0 9 * * *"})
    for method, path, body in (
        ("POST", f"/{report}/execute", {}), ("POST", f"/{report}/schedule", {"cronExpression": "0 9 * * *"}),
        ("GET", f"/executions/{execution}", None), ("GET", f"/executions/{execution}/content", None),
        ("POST", "/schedules/s0/active", {"active": False}),
    ):
        assert api(method, path, body, who="t2/u9/manager").status_code == 404, path


def test_roles(api):
    report, ledger = make(api), make(api, kind="TRIAL_BALANCE")
    execution = api("POST", f"/{ledger}/execute", {}).json()["executionId"]
    viewer, clerk = "t1/u2/viewer", "t1/u3/warehouse_operator"
    assert api("GET", "", who=clerk).status_code == 403
    assert api("POST", "", {"name": "x", "type": "STOCK"}, who=viewer).status_code == 403
    assert api("POST", "/scheduler/tick", who=viewer).status_code == 403
    # A viewer reads and runs stock reports, but ledger reports need finance:read.
    assert api("POST", f"/{report}/execute", {}, who=viewer).status_code == 202
    assert [r["id"] for r in api("GET", "", who=viewer).json()["reports"]] == [report]
    assert all(e["type"] == "STOCK" for e in api("GET", "/executions", who=viewer).json()["executions"])
    for method, path, body in (("POST", f"/{ledger}/execute", {}), ("GET", f"/executions/{execution}", None), ("GET", f"/executions/{execution}/content", None)):
        assert api(method, path, body, who=viewer).status_code == 403, path
    assert api("GET", f"/executions/{execution}", who="t1/u4/accountant").status_code == 200


def test_a_report_that_disappears_between_checks_is_a_404(api):
    report = make(api)

    async def gone(*args):
        return None

    api.repo.run = api.repo.schedule = gone
    assert api("POST", f"/{report}/execute", {}).status_code == 404
    assert api("POST", f"/{report}/schedule", {"cronExpression": "0 9 * * *"}).status_code == 404
