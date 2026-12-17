"""HTTP contract of the canonical approval routes and the canonical branch of /api/workflows.

The repository is replaced by an in-memory fake that raises the real approval errors, so these
tests pin status codes, response shapes and who is recorded as requester and decider. Storage
behaviour under forced RLS and across restarts is covered by the parent repository's
tests/harness/test_canonical_approvals.py against PostgreSQL 16.
"""

import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.infrastructure.canonical.approval_repository import (
    ApprovalConflictError,
    ApprovalForbiddenError,
    ApprovalNotFoundError,
    CanonicalApprovalDecision,
    CanonicalApprovalRequest,
    CanonicalApprovalWorkflow,
    decider_holds_step_role,
    normalize_decision,
    normalize_workflow_config,
    thresholds_met,
)
from src.presentation import advanced_capabilities_router as acr
from src.presentation import canonical_router as cr

NOW = "2026-12-14T00:00:00+00:00"
STEPS = [{"approverRoles": ["MANAGER"], "requiredCount": 1, "timeoutHours": 0}]
# The test client's user is the tenant's ADMIN, so steps it should be able to decide name ADMIN.
ADMIN_STEPS = [{"approverRoles": ["admin"], "requiredCount": 1, "timeoutHours": 0}]


class FakeApprovals:
    def __init__(self):
        self.workflows: dict[str, CanonicalApprovalWorkflow] = {}
        self.requests: dict[str, CanonicalApprovalRequest] = {}

    def _wf(self, tenant_id, name, trigger, config, active, created_by):
        return CanonicalApprovalWorkflow(
            id=str(uuid.uuid4()), tenant_id=tenant_id, name=name, trigger_event=trigger,
            config=normalize_workflow_config(config), is_active=active, created_by=created_by,
            created_at=NOW, updated_at=NOW, version=0,
        )

    async def create_workflow(self, tenant_id, name, trigger_event, config, *, is_active=True, created_by=None):
        wf = self._wf(tenant_id, name, trigger_event, config, is_active, created_by)
        if is_active and any(
            w.tenant_id == tenant_id and w.trigger_event == trigger_event and w.is_active for w in self.workflows.values()
        ):
            raise ApprovalConflictError(f"An active approval workflow already exists for {trigger_event}")
        self.workflows[wf.id] = wf
        return wf

    async def replace_active_workflow(self, tenant_id, name, trigger_event, config, *, created_by=None):
        for wid, w in list(self.workflows.items()):
            if w.tenant_id == tenant_id and w.trigger_event == trigger_event:
                self.workflows[wid] = replace(w, is_active=False)
        wf = self._wf(tenant_id, name, trigger_event, config, True, created_by)
        self.workflows[wf.id] = wf
        return wf

    async def list_workflows(self, tenant_id):
        return [w for w in self.workflows.values() if w.tenant_id == tenant_id]

    async def open_request(self, tenant_id, requester_id, trigger_event, reference_type, reference_id, payload=None):
        wf = next(
            (w for w in self.workflows.values() if w.tenant_id == tenant_id and w.trigger_event == trigger_event and w.is_active),
            None,
        )
        if wf is None or not thresholds_met(wf.config, payload or {}):
            return None
        if any(
            r.tenant_id == tenant_id and r.reference_type == reference_type and r.reference_id == reference_id
            and r.status in ("PENDING", "ESCALATED")
            for r in self.requests.values()
        ):
            raise ApprovalConflictError(f"An approval request is already open for {reference_type} {reference_id}")
        req = CanonicalApprovalRequest(
            id=str(uuid.uuid4()), tenant_id=tenant_id, workflow_id=wf.id, trigger_event=trigger_event,
            reference_type=reference_type, reference_id=reference_id, requester_id=requester_id,
            payload=payload or {}, steps=wf.config["steps"], status="PENDING", current_step=0, expires_at=None,
            created_at=NOW, updated_at=NOW, decided_at=None, version=0, decisions=[],
        )
        self.requests[req.id] = req
        return req

    async def list_pending(self, tenant_id):
        return [r for r in self.requests.values() if r.tenant_id == tenant_id and r.status in ("PENDING", "ESCALATED")]

    async def get_request(self, tenant_id, request_id):
        req = self.requests.get(request_id)
        return req if req is not None and req.tenant_id == tenant_id else None

    async def decide(self, tenant_id, request_id, decider_id, decision, notes=None, *, decider_roles):
        verdict = normalize_decision(decision)
        self.last_decider_roles = list(decider_roles)
        req = await self.get_request(tenant_id, request_id)
        if req is None:
            raise ApprovalNotFoundError("Approval request not found")
        if req.status not in ("PENDING", "ESCALATED"):
            raise ApprovalConflictError("Approval request is already closed")
        if decider_id == req.requester_id:
            raise ApprovalForbiddenError("The requester cannot decide their own request")
        if any(d.decider_id == decider_id for d in req.decisions):
            raise ApprovalConflictError("This user has already decided")
        if not decider_holds_step_role(req.steps[req.current_step], decider_roles):
            raise ApprovalForbiddenError("The decider holds none of the step's approverRoles")
        decisions = [*req.decisions, CanonicalApprovalDecision(
            id=str(uuid.uuid4()), step_index=req.current_step, decider_id=decider_id,
            decision=verdict, notes=notes, decided_at=NOW,
        )]
        last = req.current_step + 1 >= len(req.steps)
        if verdict == "REJECTED" or last:
            status, step, decided_at = verdict, req.current_step, NOW
        else:
            status, step, decided_at = "PENDING", req.current_step + 1, None
        req = replace(req, decisions=decisions, status=status, current_step=step, decided_at=decided_at)
        self.requests[request_id] = req
        return req

    def seed_request(self, tenant_id, requester_id, steps=STEPS, trigger="po.place"):
        req = CanonicalApprovalRequest(
            id=str(uuid.uuid4()), tenant_id=tenant_id, workflow_id="wf-seed", trigger_event=trigger,
            reference_type="PurchaseOrder", reference_id=str(uuid.uuid4()), requester_id=requester_id,
            payload={"totalValueCents": 500}, steps=steps, status="PENDING", current_step=0, expires_at=None,
            created_at=NOW, updated_at=NOW, decided_at=None, version=0, decisions=[],
        )
        self.requests[req.id] = req
        return req


@pytest.fixture
def fake(monkeypatch):
    repo = FakeApprovals()
    runtime = SimpleNamespace(approvals=repo)
    monkeypatch.setattr(cr, "get_canonical_runtime", lambda: runtime)
    monkeypatch.setattr(acr, "get_canonical_runtime", lambda: runtime)
    monkeypatch.setenv("STORAGE_MODE", "canonical")
    return repo



BASE = "/api/v1/canonical/approvals"
CONFIG = {"thresholds": [{"field": "totalValueCents", "operator": ">=", "value": 1000}], "steps": STEPS}


def test_canonical_approval_routes_contract(client, fake):
    created = client.post(f"{BASE}/workflows", json={"name": "POs", "triggerEvent": "po.place", "config": CONFIG})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["tenantId"] == "tenant-1" and body["isActive"] is True and body["createdBy"]
    admin = body["createdBy"]

    assert client.post(f"{BASE}/workflows", json={"name": "POs", "triggerEvent": "po.place", "config": CONFIG}).status_code == 409
    assert client.post(f"{BASE}/workflows", json={"name": "Bad", "triggerEvent": "x", "config": {"steps": []}}).status_code == 400
    assert client.post(
        f"{BASE}/workflows", json={"tenantId": "tenant-2", "name": "POs", "triggerEvent": "y", "config": CONFIG}
    ).status_code == 403
    assert [w["name"] for w in client.get(f"{BASE}/workflows").json()] == ["POs"]

    below = client.post(f"{BASE}/requests", json={
        "triggerEvent": "po.place", "referenceType": "PurchaseOrder", "referenceId": "PO-0", "payload": {"totalValueCents": 5},
    })
    assert below.status_code == 200 and below.json() == {"intercepted": False}

    opened = client.post(f"{BASE}/requests", json={
        "triggerEvent": "po.place", "referenceType": "PurchaseOrder", "referenceId": "PO-1", "payload": {"totalValueCents": 5000},
    })
    assert opened.status_code == 201, opened.text
    own = opened.json()
    assert own["requesterId"] == admin and own["status"] == "PENDING" and own["totalSteps"] == 1 and own["decisions"] == []
    assert client.post(f"{BASE}/requests", json={
        "triggerEvent": "po.place", "referenceType": "PurchaseOrder", "referenceId": "PO-1", "payload": {"totalValueCents": 5000},
    }).status_code == 409

    # The requester cannot decide their own request.
    assert client.post(f"{BASE}/{own['id']}/decide", json={"decision": "APPROVED"}).status_code == 403

    # A decider without one of the current step's approverRoles is refused, whatever the body says.
    managers_only = fake.seed_request("tenant-1", "u-requester")
    refused = client.post(f"{BASE}/{managers_only.id}/decide", json={"decision": "APPROVED", "roles": ["MANAGER"]})
    assert refused.status_code == 403, refused.text
    assert fake.last_decider_roles == ["ADMIN"], "roles come from the authenticated user"
    assert client.post(f"{BASE}/{managers_only.id}/decide", json={"decision": "REJECTED"}).status_code == 403
    assert fake.requests[managers_only.id].status == "PENDING" and fake.requests[managers_only.id].decisions == []

    other = fake.seed_request("tenant-1", "u-requester", steps=ADMIN_STEPS)
    assert client.post(f"{BASE}/{other.id}/decide", json={"decision": "MAYBE"}).status_code == 400
    assert client.post(f"{BASE}/{other.id}/decide", json={"tenantId": "tenant-2", "decision": "APPROVED"}).status_code == 403
    approved = client.post(f"{BASE}/{other.id}/decide", json={"decision": "approve", "notes": "ok"})
    assert approved.status_code == 200, approved.text
    data = approved.json()
    assert data["status"] == "APPROVED" and data["decidedAt"]
    assert data["decisions"] == [{
        "id": data["decisions"][0]["id"], "stepIndex": 0, "deciderId": admin,
        "decision": "APPROVED", "notes": "ok", "decidedAt": NOW,
    }]
    assert client.post(f"{BASE}/{other.id}/decide", json={"decision": "REJECTED"}).status_code == 409

    pending = {r["id"] for r in client.get(f"{BASE}/pending").json()}
    assert pending == {own["id"], managers_only.id}
    assert client.get(f"{BASE}/{other.id}").json()["status"] == "APPROVED"

    foreign = fake.seed_request("tenant-2", "u-elsewhere")
    assert client.get(f"{BASE}/{foreign.id}").status_code == 404
    assert client.post(f"{BASE}/{foreign.id}/decide", json={"decision": "APPROVED"}).status_code == 404


def test_actor_roles_prefer_the_authenticated_user_then_token_claims():
    state = SimpleNamespace(roles=["MANAGER", 7], claims={"roles": ["ADMIN"], "role": "admin"})
    assert cr._actor_roles(SimpleNamespace(state=state)) == ["MANAGER"]
    claims_only = SimpleNamespace(state=SimpleNamespace(claims={"roles": ["FINANCE", None], "role": "manager"}))
    assert cr._actor_roles(claims_only) == ["FINANCE", "manager"]
    assert cr._actor_roles(SimpleNamespace(state=SimpleNamespace(claims={"roles": "ADMIN"}))) == []
    assert cr._actor_roles(SimpleNamespace(state=SimpleNamespace())) == []


def test_canonical_approval_routes_need_a_subject_and_runtime(client, fake, monkeypatch):
    assert cr._actor_id(SimpleNamespace(state=SimpleNamespace(claims={"actorId": "a-1"}))) == "a-1"
    with pytest.raises(cr.HTTPException) as exc:
        cr._actor_id(SimpleNamespace(state=SimpleNamespace(claims={"sub": " "})))
    assert exc.value.status_code == 401
    with pytest.raises(ValueError):
        cr.approval_http_error(ValueError("boom"))

    monkeypatch.setattr(cr, "get_canonical_runtime", lambda: None)
    assert client.get(f"{BASE}/pending").status_code == 503


def test_workflow_api_persists_through_canonical_repository(client, fake):
    tpl = client.post("/api/workflows/templates", json={"eventName": "HIGH_VALUE", "requiredRoles": ["MANAGER", "FINANCE"]})
    assert tpl.status_code == 201
    assert client.post("/api/workflows/templates", json={"eventName": "HIGH_VALUE", "requiredRoles": ["ADMIN"]}).status_code == 201
    active = [w for w in fake.workflows.values() if w.is_active]
    assert len(active) == 1 and [s["approverRoles"] for s in active[0].config["steps"]] == [["ADMIN"]]

    assert client.post("/api/workflows/start", json={"eventName": "UNKNOWN", "payload": {}}).status_code == 404
    started = client.post("/api/workflows/start", json={"eventName": "HIGH_VALUE", "payload": {"qty": 3}})
    assert started.status_code == 201, started.text
    execution = started.json()
    assert execution["status"] == "IN_PROGRESS" and execution["steps"][0]["status"] == "PENDING"
    req = fake.requests[execution["executionId"]]
    assert req.reference_type == "WorkflowExecution"

    # The requester may not approve their own execution.
    own = client.post(f"/api/workflows/{req.id}/approve", json={"role": "ADMIN", "userId": "spoof"})
    assert own.status_code == 403

    # The body names a role; it never grants one. The client's user is the tenant ADMIN.
    seeded = fake.seed_request("tenant-1", "u-requester", steps=[
        {"approverRoles": ["ADMIN"], "requiredCount": 1, "timeoutHours": 0},
        {"approverRoles": ["FINANCE"], "requiredCount": 1, "timeoutHours": 0},
    ], trigger="HIGH_VALUE")
    for verb in ("approve", "reject"):
        spoofed = client.post(f"/api/workflows/{seeded.id}/{verb}", json={"role": "FINANCE", "userId": "x"})
        assert spoofed.status_code == 403, spoofed.text
    assert fake.requests[seeded.id].decisions == []
    step1 = client.post(f"/api/workflows/{seeded.id}/approve", json={"role": "admin", "userId": "spoof", "comments": "fine"})
    assert step1.status_code == 200, step1.text
    first = step1.json()["steps"][0]
    assert first["status"] == "APPROVED" and first["approvedBy"] != "spoof" and first["comments"] == "fine"
    assert client.get(f"/api/workflows/{seeded.id}").json()["status"] == "IN_PROGRESS"

    # A role the user holds but that is not the pending step's is still a 409.
    later = fake.seed_request("tenant-1", "u-requester", steps=[
        {"approverRoles": ["FINANCE"], "requiredCount": 1, "timeoutHours": 0},
    ], trigger="HIGH_VALUE")
    assert client.post(f"/api/workflows/{later.id}/approve", json={"role": "ADMIN"}).status_code == 409

    rejected = fake.seed_request("tenant-1", "u-requester", steps=ADMIN_STEPS, trigger="HIGH_VALUE")
    rej = client.post(f"/api/workflows/{rejected.id}/reject", json={"role": "ADMIN", "comments": "no"})
    assert rej.status_code == 200 and rej.json()["status"] == "REJECTED"
    assert client.post(f"/api/workflows/{rejected.id}/reject", json={"role": "ADMIN"}).status_code == 409

    assert client.get("/api/workflows/missing").status_code == 404
    assert client.post("/api/workflows/missing/approve", json={"role": "MANAGER", "userId": "x"}).status_code == 404, (
        "an unknown execution is a 404 before any role check"
    )
    foreign = fake.seed_request("tenant-2", "u-elsewhere", trigger="HIGH_VALUE")
    assert client.get(f"/api/workflows/{foreign.id}").status_code == 404


def test_workflow_api_canonical_helpers():
    with pytest.raises(acr.HTTPException) as exc:
        acr._token_subject(SimpleNamespace(state=SimpleNamespace(claims={})))
    assert exc.value.status_code == 401
    assert acr._canonical_error(ApprovalNotFoundError("x")).status_code == 404
    assert acr._canonical_error(ApprovalConflictError("x")).status_code == 409
