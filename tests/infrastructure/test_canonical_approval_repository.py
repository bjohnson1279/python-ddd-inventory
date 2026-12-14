"""SQL-shape and state-machine checks only. Real isolation under forced RLS, a NOBYPASSRLS role and
a process restart is proven by the parent repository's tests/harness/test_canonical_approvals.py
against PostgreSQL 16."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.infrastructure.canonical import (
    ApprovalConflictError,
    ApprovalForbiddenError,
    ApprovalNotFoundError,
    ApprovalValidationError,
    CanonicalApprovalRepository,
)
from src.infrastructure.canonical.approval_repository import (
    normalize_decision,
    normalize_workflow_config,
    thresholds_met,
)

STEPS = [
    {"approverRoles": ["MANAGER"], "requiredCount": 1, "timeoutHours": 24},
    {"approverRoles": ["FINANCE"], "requiredCount": 1, "timeoutHours": 0},
]
CONFIG = {"thresholds": [{"field": "totalValueCents", "operator": ">=", "value": 100000}], "steps": STEPS}


def _res(first=None, one=None, all_rows=None):
    r = MagicMock()
    m = MagicMock()
    m.first.return_value = first
    m.one.return_value = one
    m.all.return_value = all_rows if all_rows is not None else []
    r.mappings.return_value = m
    return r


def _cm(effects):
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=effects)
    tx = AsyncMock()
    tx.__aenter__.return_value = None
    tx.__aexit__.return_value = None
    session.begin = MagicMock(return_value=tx)
    cm = AsyncMock()
    cm.__aenter__.return_value = session
    cm.__aexit__.return_value = None
    return session, cm


def _workflow_row():
    return {
        "tenant_id": "t1", "id": "wf-1", "name": "POs", "trigger_event": "po.place",
        "config": json.dumps(CONFIG), "is_active": True, "created_by": "u1",
        "created_at": "2026-12-14T00:00:00+00:00", "updated_at": "2026-12-14T00:00:00+00:00", "version": 0,
    }


def _request_row(status="PENDING", step=0, decided_at=None):
    return {
        "tenant_id": "t1", "id": "ar-1", "workflow_id": "wf-1", "trigger_event": "po.place",
        "reference_type": "PurchaseOrder", "reference_id": "PO-1", "requester_id": "u-req",
        "payload": json.dumps({"totalValueCents": 250000}), "steps": json.dumps(STEPS),
        "status": status, "current_step": step, "expires_at": None,
        "created_at": "2026-12-14T00:00:00+00:00", "updated_at": "2026-12-14T00:00:00+00:00",
        "decided_at": decided_at, "version": 0,
    }


def _decision_row(decider="u-mgr", step=0, decision="APPROVED"):
    return {
        "id": f"ad-{decider}", "request_id": "ar-1", "step_index": step, "decider_id": decider,
        "decision": decision, "notes": None, "decided_at": "2026-12-14T01:00:00+00:00",
    }


def _sql(session, i):
    return str(session.execute.await_args_list[i].args[0])


def _patch(cm):
    return patch("src.infrastructure.canonical.approval_repository.AsyncSession", return_value=cm)


def test_config_thresholds_and_decision_validation():
    assert normalize_workflow_config(json.dumps({"steps": [{"approverRoles": ["M"]}]})) == {
        "thresholds": [], "steps": [{"approverRoles": ["M"], "requiredCount": 1, "timeoutHours": 0}]
    }
    for bad in ({}, {"steps": []}, {"steps": [{"approverRoles": []}]}, {"steps": [{"approverRoles": ["M"], "requiredCount": 0}]},
                {"steps": STEPS, "thresholds": [{"field": "x", "operator": "~", "value": 1}]}):
        with pytest.raises(ApprovalValidationError):
            normalize_workflow_config(bad)
    assert thresholds_met(CONFIG, {"totalValueCents": 100000})
    assert not thresholds_met(CONFIG, {"totalValueCents": 99999})
    assert not thresholds_met(CONFIG, {})
    assert not thresholds_met(CONFIG, {"totalValueCents": True}), "booleans are not amounts"
    assert normalize_decision("approve") == "APPROVED" and normalize_decision("REJECTED") == "REJECTED"
    with pytest.raises(ApprovalValidationError):
        normalize_decision("MAYBE")
    with pytest.raises(ValueError):
        CanonicalApprovalRepository(MagicMock(), schema="public")


@pytest.mark.asyncio
async def test_open_request_snapshots_steps_or_skips_below_threshold():
    repo = CanonicalApprovalRepository(MagicMock())
    session, cm = _cm([_res(), _res(first=_workflow_row()), _res(one=_request_row())])
    with _patch(cm):
        req = await repo.open_request("t1", "u-req", "po.place", "PurchaseOrder", "PO-1", {"totalValueCents": 250000})
    assert req.status == "PENDING" and req.total_steps == 2 and req.requester_id == "u-req"
    assert session.execute.await_args_list[0].args[1] == {"tenant_id": "t1"}
    assert 'INSERT INTO "inventory"."approval_requests"' in _sql(session, 2)
    params = session.execute.await_args_list[2].args[1]
    assert json.loads(params["steps"]) == STEPS and params["timeout"] == 24.0

    session, cm = _cm([_res(), _res(first=_workflow_row())])
    with _patch(cm):
        assert await repo.open_request("t1", "u-req", "po.place", "PurchaseOrder", "PO-2", {"totalValueCents": 5}) is None
    assert session.execute.await_count == 2, "no request is written below the threshold"


@pytest.mark.asyncio
async def test_decide_advances_step_then_refuses_requester_and_repeat_decider():
    repo = CanonicalApprovalRepository(MagicMock())
    session, cm = _cm([
        _res(),  # set_config
        _res(first=_request_row()), _res(all_rows=[]),  # locked load + decisions
        _res(),  # insert decision
        _res(),  # update request
        _res(first=_request_row(step=1)), _res(all_rows=[_decision_row()]),  # reload
    ])
    with _patch(cm):
        req = await repo.decide("t1", "ar-1", "u-mgr", "APPROVE", "ok")
    assert (req.status, req.current_step, len(req.decisions)) == ("PENDING", 1, 1)
    assert "FOR UPDATE" in _sql(session, 1)
    update = session.execute.await_args_list[4].args[1]
    assert (update["status"], update["step"], update["closed"], update["advanced"]) == ("PENDING", 1, False, True)

    _, cm = _cm([_res(), _res(first=_request_row()), _res(all_rows=[])])
    with _patch(cm), pytest.raises(ApprovalForbiddenError):
        await repo.decide("t1", "ar-1", "u-req", "APPROVED")

    _, cm = _cm([_res(), _res(first=_request_row(step=1)), _res(all_rows=[_decision_row()])])
    with _patch(cm), pytest.raises(ApprovalConflictError):
        await repo.decide("t1", "ar-1", "u-mgr", "APPROVED")

    _, cm = _cm([_res(), _res(first=None)])
    with _patch(cm), pytest.raises(ApprovalNotFoundError):
        await repo.decide("t1", "ar-1", "u-mgr", "APPROVED")

    _, cm = _cm([_res(), _res(first=_request_row("APPROVED", 1, "2026-12-14T02:00:00+00:00")), _res(all_rows=[])])
    with _patch(cm), pytest.raises(ApprovalConflictError):
        await repo.decide("t1", "ar-1", "u-fin", "APPROVED")


@pytest.mark.asyncio
async def test_last_approval_or_any_rejection_closes_the_request():
    repo = CanonicalApprovalRepository(MagicMock())
    final = _request_row("APPROVED", 1, "2026-12-14T02:00:00+00:00")
    session, cm = _cm([
        _res(), _res(first=_request_row(step=1)), _res(all_rows=[_decision_row()]), _res(), _res(),
        _res(first=final), _res(all_rows=[_decision_row(), _decision_row("u-fin", 1)]),
    ])
    with _patch(cm):
        req = await repo.decide("t1", "ar-1", "u-fin", "APPROVED")
    assert req.status == "APPROVED" and req.decided_at
    update = session.execute.await_args_list[4].args[1]
    assert (update["status"], update["closed"]) == ("APPROVED", True)

    session, cm = _cm([
        _res(), _res(first=_request_row()), _res(all_rows=[]), _res(), _res(),
        _res(first=_request_row("REJECTED", 0, "2026-12-14T02:00:00+00:00")), _res(all_rows=[_decision_row(decision="REJECTED")]),
    ])
    with _patch(cm):
        req = await repo.decide("t1", "ar-1", "u-mgr", "reject", "no")
    update = session.execute.await_args_list[4].args[1]
    assert (update["status"], update["step"], update["closed"]) == ("REJECTED", 0, True)
