"""Canonical PostgreSQL (inventory schema) repository for migration 0006: approvals.

Covers ``approval_workflows``, ``approval_requests`` and ``approval_decisions`` under forced
tenant RLS. Every call runs in one transaction with ``inventory.tenant_id`` set locally, so RLS
scopes reads and rejects writes for any other tenant. The tenant, requester and decider always
come from the caller's authenticated identity; nothing here accepts them from request input.

Approval state lives only in these tables, so a pending request survives a process restart and
is visible to every backend sharing the schema. A request snapshots its workflow's steps when it
opens; later workflow edits never change what an in-flight request still needs.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_SCHEMAS = {"public", "pg_catalog", "information_schema"}
_OPERATORS = {">=", ">", "<=", "<", "==", "!="}
_OPEN_STATUSES = ("PENDING", "ESCALATED")
_DECISIONS = {"APPROVE": "APPROVED", "APPROVED": "APPROVED", "REJECT": "REJECTED", "REJECTED": "REJECTED"}

_WORKFLOW_COLUMNS = (
    "tenant_id, id, name, trigger_event, config, is_active, created_by, created_at, updated_at, version"
)
_REQUEST_COLUMNS = (
    "tenant_id, id, workflow_id, trigger_event, reference_type, reference_id, requester_id, payload, "
    "steps, status, current_step, expires_at, created_at, updated_at, decided_at, version"
)


class ApprovalNotFoundError(LookupError):
    """The request or workflow does not exist for the authenticated tenant (HTTP 404)."""


class ApprovalConflictError(RuntimeError):
    """The request is no longer open, the person already decided it, or a unique rule failed (HTTP 409)."""


class ApprovalForbiddenError(PermissionError):
    """The requester tried to decide their own request, or the decider lacks the step's role (HTTP 403)."""


class ApprovalValidationError(ValueError):
    """Request input is invalid (HTTP 400)."""


@dataclass(frozen=True)
class CanonicalApprovalWorkflow:
    id: str
    tenant_id: str
    name: str
    trigger_event: str
    config: dict[str, Any]
    is_active: bool
    created_by: Optional[str]
    created_at: str
    updated_at: str
    version: int


@dataclass(frozen=True)
class CanonicalApprovalDecision:
    id: str
    step_index: int
    decider_id: str
    decision: str
    notes: Optional[str]
    decided_at: str


@dataclass(frozen=True)
class CanonicalApprovalRequest:
    id: str
    tenant_id: str
    workflow_id: str
    trigger_event: str
    reference_type: str
    reference_id: str
    requester_id: str
    payload: dict[str, Any]
    steps: list[dict[str, Any]]
    status: str
    current_step: int
    expires_at: Optional[str]
    created_at: str
    updated_at: str
    decided_at: Optional[str]
    version: int
    decisions: list[CanonicalApprovalDecision] = field(default_factory=list)

    @property
    def total_steps(self) -> int:
        return len(self.steps)


def _iso(val: Any) -> Optional[str]:
    if val is None:
        return None
    return val.isoformat() if isinstance(val, datetime) else str(val)


def _json(val: Any) -> Any:
    return json.loads(val) if isinstance(val, (str, bytes)) else val


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _is_unique_violation(exc: IntegrityError) -> bool:
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        code = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if code == "23505":
            return True
    return "unique" in str(exc).lower()


def normalize_workflow_config(config: Any) -> dict[str, Any]:
    """Validates and normalizes a workflow config to {thresholds, steps}."""
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except ValueError as exc:
            raise ApprovalValidationError("config must be a JSON object") from exc
    if not isinstance(config, dict):
        raise ApprovalValidationError("config must be an object with steps")
    steps_in = config.get("steps")
    if not isinstance(steps_in, list) or not steps_in:
        raise ApprovalValidationError("Approval workflow must define at least one approval step.")
    steps: list[dict[str, Any]] = []
    for step in steps_in:
        roles = step.get("approverRoles") if isinstance(step, dict) else None
        if not isinstance(roles, list) or not roles or not all(isinstance(r, str) and r.strip() for r in roles):
            raise ApprovalValidationError("each step needs a nonempty approverRoles list")
        required = step.get("requiredCount", 1)
        timeout = step.get("timeoutHours", 0)
        if not isinstance(required, int) or isinstance(required, bool) or required < 1:
            raise ApprovalValidationError("requiredCount must be a positive integer")
        if not _is_number(timeout) or timeout < 0:
            raise ApprovalValidationError("timeoutHours must be a nonnegative number")
        steps.append({"approverRoles": [r.strip() for r in roles], "requiredCount": required, "timeoutHours": timeout})
    thresholds_in = config.get("thresholds", [])
    if not isinstance(thresholds_in, list):
        raise ApprovalValidationError("thresholds must be a list")
    thresholds: list[dict[str, Any]] = []
    for cond in thresholds_in:
        if (
            not isinstance(cond, dict)
            or not isinstance(cond.get("field"), str)
            or not cond["field"].strip()
            or cond.get("operator") not in _OPERATORS
            or not _is_number(cond.get("value"))
        ):
            raise ApprovalValidationError("each threshold needs a field, an operator (>=, >, <=, <, ==, !=) and a numeric value")
        thresholds.append({"field": cond["field"], "operator": cond["operator"], "value": cond["value"]})
    return {"thresholds": thresholds, "steps": steps}


def thresholds_met(config: dict[str, Any], payload: dict[str, Any]) -> bool:
    """All thresholds must hold (AND); no thresholds means every action needs approval."""
    for cond in config.get("thresholds", []):
        value = payload.get(cond["field"])
        if not _is_number(value):
            return False
        target, op = cond["value"], cond["operator"]
        ok = {
            ">=": value >= target,
            ">": value > target,
            "<=": value <= target,
            "<": value < target,
            "==": value == target,
            "!=": value != target,
        }[op]
        if not ok:
            return False
    return True


def _normalize_role(role: Any) -> str:
    return role.strip().upper() if isinstance(role, str) else ""


def decider_holds_step_role(step: Optional[dict[str, Any]], decider_roles: Iterable[Any]) -> bool:
    """True when any of the decider's roles is one of the step's approverRoles.

    Roles compare trimmed and case-insensitively, so a token role ``warehouse_manager`` matches a
    step role ``WAREHOUSE_MANAGER``. No role is implicitly an approver, admin included: a step names
    every role that may decide it.
    """
    allowed = {_normalize_role(r) for r in ((step or {}).get("approverRoles") or [])} - {""}
    return any(_normalize_role(r) in allowed for r in decider_roles if _normalize_role(r))


def normalize_decision(decision: Any) -> str:
    key = decision.strip().upper() if isinstance(decision, str) else ""
    if key not in _DECISIONS:
        raise ApprovalValidationError("decision must be APPROVED or REJECTED")
    return _DECISIONS[key]


class CanonicalApprovalRepository:
    def __init__(self, engine: AsyncEngine, schema: str = "inventory") -> None:
        if not _SCHEMA_RE.match(schema) or schema in _RESERVED_SCHEMAS:
            raise ValueError(f"Invalid canonical schema name: {schema!r}")
        self._engine = engine
        self._schema = schema

    @property
    def schema(self) -> str:
        return self._schema

    def _tbl(self, name: str) -> str:
        return f'"{self._schema}"."{name}"'

    async def _set_tenant_context(self, session: AsyncSession, tenant_id: str) -> None:
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id is required for canonical RLS context")
        await session.execute(
            text("SELECT set_config('inventory.tenant_id', :tenant_id, true)"),
            {"tenant_id": tenant_id},
        )

    @staticmethod
    def _map_workflow(r: Any) -> CanonicalApprovalWorkflow:
        return CanonicalApprovalWorkflow(
            id=str(r["id"]),
            tenant_id=str(r["tenant_id"]),
            name=str(r["name"]),
            trigger_event=str(r["trigger_event"]),
            config=_json(r["config"]),
            is_active=bool(r["is_active"]),
            created_by=None if r["created_by"] is None else str(r["created_by"]),
            created_at=_iso(r["created_at"]) or "",
            updated_at=_iso(r["updated_at"]) or "",
            version=int(r["version"]),
        )

    @staticmethod
    def _map_request(r: Any, decisions: list[CanonicalApprovalDecision]) -> CanonicalApprovalRequest:
        return CanonicalApprovalRequest(
            id=str(r["id"]),
            tenant_id=str(r["tenant_id"]),
            workflow_id=str(r["workflow_id"]),
            trigger_event=str(r["trigger_event"]),
            reference_type=str(r["reference_type"]),
            reference_id=str(r["reference_id"]),
            requester_id=str(r["requester_id"]),
            payload=_json(r["payload"]),
            steps=_json(r["steps"]),
            status=str(r["status"]),
            current_step=int(r["current_step"]),
            expires_at=_iso(r["expires_at"]),
            created_at=_iso(r["created_at"]) or "",
            updated_at=_iso(r["updated_at"]) or "",
            decided_at=_iso(r["decided_at"]),
            version=int(r["version"]),
            decisions=decisions,
        )

    async def _decisions(self, session: AsyncSession, tenant_id: str, request_ids: list[str]) -> dict[str, list[CanonicalApprovalDecision]]:
        out: dict[str, list[CanonicalApprovalDecision]] = {rid: [] for rid in request_ids}
        if not request_ids:
            return out
        res = await session.execute(
            text(
                f"SELECT id, request_id, step_index, decider_id, decision, notes, decided_at "
                f"FROM {self._tbl('approval_decisions')} "
                "WHERE tenant_id = :tenant_id AND request_id = ANY(CAST(:ids AS varchar[])) ORDER BY decided_at, step_index, id"
            ),
            {"tenant_id": tenant_id, "ids": request_ids},
        )
        for r in res.mappings().all():
            out[str(r["request_id"])].append(
                CanonicalApprovalDecision(
                    id=str(r["id"]),
                    step_index=int(r["step_index"]),
                    decider_id=str(r["decider_id"]),
                    decision=str(r["decision"]),
                    notes=None if r["notes"] is None else str(r["notes"]),
                    decided_at=_iso(r["decided_at"]) or "",
                )
            )
        return out

    async def _load_request(self, session: AsyncSession, tenant_id: str, request_id: str, *, lock: bool = False) -> Optional[CanonicalApprovalRequest]:
        res = await session.execute(
            text(
                f"SELECT {_REQUEST_COLUMNS} FROM {self._tbl('approval_requests')} "
                "WHERE tenant_id = :tenant_id AND id = :id" + (" FOR UPDATE" if lock else "")
            ),
            {"tenant_id": tenant_id, "id": request_id},
        )
        row = res.mappings().first()
        if row is None:
            return None
        decisions = await self._decisions(session, tenant_id, [request_id])
        return self._map_request(row, decisions[request_id])

    # ---- workflows --------------------------------------------------------------------------

    async def create_workflow(
        self,
        tenant_id: str,
        name: str,
        trigger_event: str,
        config: Any,
        *,
        is_active: bool = True,
        created_by: Optional[str] = None,
        workflow_id: Optional[str] = None,
    ) -> CanonicalApprovalWorkflow:
        name = (name or "").strip()
        trigger_event = (trigger_event or "").strip()
        if not name or not trigger_event:
            raise ApprovalValidationError("name and triggerEvent are required")
        normalized = normalize_workflow_config(config)
        try:
            async with AsyncSession(self._engine) as session:
                async with session.begin():
                    await self._set_tenant_context(session, tenant_id)
                    res = await session.execute(
                        text(
                            f"INSERT INTO {self._tbl('approval_workflows')} "
                            "(tenant_id, id, name, trigger_event, config, is_active, created_by) "
                            "VALUES (:tenant_id, :id, :name, :trigger_event, CAST(:config AS jsonb), :is_active, :created_by) "
                            f"RETURNING {_WORKFLOW_COLUMNS}"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "id": workflow_id or str(uuid.uuid4()),
                            "name": name,
                            "trigger_event": trigger_event,
                            "config": json.dumps(normalized),
                            "is_active": bool(is_active),
                            "created_by": created_by,
                        },
                    )
                    return self._map_workflow(res.mappings().one())
        except IntegrityError as exc:
            if _is_unique_violation(exc):
                raise ApprovalConflictError(f"An active approval workflow already exists for {trigger_event}") from exc
            raise

    async def replace_active_workflow(
        self, tenant_id: str, name: str, trigger_event: str, config: Any, *, created_by: Optional[str] = None
    ) -> CanonicalApprovalWorkflow:
        """Deactivates the trigger's active workflow, if any, and activates a new one atomically.

        Requests already open keep the steps they snapshotted.
        """
        name = (name or "").strip()
        trigger_event = (trigger_event or "").strip()
        if not name or not trigger_event:
            raise ApprovalValidationError("name and triggerEvent are required")
        normalized = normalize_workflow_config(config)
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                await session.execute(
                    text(
                        f"UPDATE {self._tbl('approval_workflows')} "
                        "SET is_active = false, updated_at = now(), version = version + 1 "
                        "WHERE tenant_id = :tenant_id AND trigger_event = :trigger_event AND is_active"
                    ),
                    {"tenant_id": tenant_id, "trigger_event": trigger_event},
                )
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('approval_workflows')} "
                        "(tenant_id, id, name, trigger_event, config, is_active, created_by) "
                        "VALUES (:tenant_id, :id, :name, :trigger_event, CAST(:config AS jsonb), true, :created_by) "
                        f"RETURNING {_WORKFLOW_COLUMNS}"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": str(uuid.uuid4()),
                        "name": name,
                        "trigger_event": trigger_event,
                        "config": json.dumps(normalized),
                        "created_by": created_by,
                    },
                )
                return self._map_workflow(res.mappings().one())

    async def list_workflows(self, tenant_id: str) -> list[CanonicalApprovalWorkflow]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT {_WORKFLOW_COLUMNS} FROM {self._tbl('approval_workflows')} "
                        "WHERE tenant_id = :tenant_id ORDER BY created_at DESC, id ASC"
                    ),
                    {"tenant_id": tenant_id},
                )
                return [self._map_workflow(r) for r in res.mappings().all()]

    # ---- requests ---------------------------------------------------------------------------

    async def open_request(
        self,
        tenant_id: str,
        requester_id: str,
        trigger_event: str,
        reference_type: str,
        reference_id: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> Optional[CanonicalApprovalRequest]:
        """Opens a request when the trigger's active workflow applies; returns None when it does not."""
        if not requester_id or not requester_id.strip():
            raise ApprovalValidationError("an authenticated requester is required")
        trigger_event = (trigger_event or "").strip()
        reference_type = (reference_type or "").strip()
        reference_id = (reference_id or "").strip() if isinstance(reference_id, str) else ""
        if not trigger_event or not reference_type or not reference_id:
            raise ApprovalValidationError("triggerEvent, referenceType and referenceId are required")
        payload = payload if payload is not None else {}
        if not isinstance(payload, dict):
            raise ApprovalValidationError("payload must be an object")
        try:
            async with AsyncSession(self._engine) as session:
                async with session.begin():
                    await self._set_tenant_context(session, tenant_id)
                    wf = (
                        await session.execute(
                            text(
                                f"SELECT {_WORKFLOW_COLUMNS} FROM {self._tbl('approval_workflows')} "
                                "WHERE tenant_id = :tenant_id AND trigger_event = :trigger_event AND is_active"
                            ),
                            {"tenant_id": tenant_id, "trigger_event": trigger_event},
                        )
                    ).mappings().first()
                    if wf is None:
                        return None
                    workflow = self._map_workflow(wf)
                    if not thresholds_met(workflow.config, payload):
                        return None
                    steps = workflow.config["steps"]
                    res = await session.execute(
                        text(
                            f"INSERT INTO {self._tbl('approval_requests')} "
                            "(tenant_id, id, workflow_id, trigger_event, reference_type, reference_id, requester_id, "
                            "payload, steps, status, current_step, expires_at) "
                            "VALUES (:tenant_id, :id, :workflow_id, :trigger_event, :reference_type, :reference_id, "
                            ":requester_id, CAST(:payload AS jsonb), CAST(:steps AS jsonb), 'PENDING', 0, "
                            "CASE WHEN CAST(:timeout AS double precision) > 0 THEN now() + make_interval(secs => CAST(:timeout AS double precision) * 3600) END) "
                            f"RETURNING {_REQUEST_COLUMNS}"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "id": str(uuid.uuid4()),
                            "workflow_id": workflow.id,
                            "trigger_event": trigger_event,
                            "reference_type": reference_type,
                            "reference_id": reference_id,
                            "requester_id": requester_id,
                            "payload": json.dumps(payload),
                            "steps": json.dumps(steps),
                            "timeout": float(steps[0].get("timeoutHours") or 0),
                        },
                    )
                    return self._map_request(res.mappings().one(), [])
        except IntegrityError as exc:
            if _is_unique_violation(exc):
                raise ApprovalConflictError(
                    f"An approval request is already open for {reference_type} {reference_id}"
                ) from exc
            raise

    async def list_pending(self, tenant_id: str) -> list[CanonicalApprovalRequest]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT {_REQUEST_COLUMNS} FROM {self._tbl('approval_requests')} "
                        "WHERE tenant_id = :tenant_id AND status IN ('PENDING', 'ESCALATED') "
                        "ORDER BY created_at DESC, id ASC"
                    ),
                    {"tenant_id": tenant_id},
                )
                rows = res.mappings().all()
                decisions = await self._decisions(session, tenant_id, [str(r["id"]) for r in rows])
                return [self._map_request(r, decisions[str(r["id"])]) for r in rows]

    async def get_request(self, tenant_id: str, request_id: str) -> Optional[CanonicalApprovalRequest]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                return await self._load_request(session, tenant_id, request_id)

    async def decide(
        self,
        tenant_id: str,
        request_id: str,
        decider_id: str,
        decision: Any,
        notes: Optional[str] = None,
        *,
        decider_roles: Iterable[str],
    ) -> CanonicalApprovalRequest:
        """Records one person's decision on the current step and advances the request.

        A rejection closes the request. An approval closes the step once it has requiredCount
        approvals, and the request once its last step closes.

        ``decider_roles`` are the roles of the verified token's user. The decider must hold one of
        the current step's approverRoles (403 otherwise). The check runs on the row locked FOR
        UPDATE, so it is made against the step the decision is recorded on.
        """
        decider_roles = list(decider_roles)
        verdict = normalize_decision(decision)
        if not decider_id or not decider_id.strip():
            raise ApprovalValidationError("an authenticated decider is required")
        try:
            async with AsyncSession(self._engine) as session:
                async with session.begin():
                    await self._set_tenant_context(session, tenant_id)
                    req = await self._load_request(session, tenant_id, request_id, lock=True)
                    if req is None:
                        raise ApprovalNotFoundError("Approval request not found")
                    if req.status not in _OPEN_STATUSES:
                        raise ApprovalConflictError(f"Approval request is {req.status}, not open")
                    if req.requester_id == decider_id:
                        raise ApprovalForbiddenError("The requester cannot decide their own approval request")
                    if any(d.decider_id == decider_id for d in req.decisions):
                        raise ApprovalConflictError("You have already decided this approval request")

                    step_index = req.current_step
                    step = req.steps[step_index] if step_index < len(req.steps) else None
                    if not decider_holds_step_role(step, decider_roles):
                        needed = ", ".join((step or {}).get("approverRoles") or [])
                        raise ApprovalForbiddenError(
                            f"Step {step_index + 1} of this approval request can only be decided by: {needed}"
                        )
                    await session.execute(
                        text(
                            f"INSERT INTO {self._tbl('approval_decisions')} "
                            "(tenant_id, id, request_id, step_index, decider_id, decision, notes) "
                            "VALUES (:tenant_id, :id, :request_id, :step_index, :decider_id, :decision, :notes)"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "id": str(uuid.uuid4()),
                            "request_id": request_id,
                            "step_index": step_index,
                            "decider_id": decider_id,
                            "decision": verdict,
                            "notes": notes,
                        },
                    )

                    status, next_step, timeout = req.status, step_index, None
                    if verdict == "REJECTED":
                        status = "REJECTED"
                    else:
                        approvals = 1 + sum(
                            1 for d in req.decisions if d.step_index == step_index and d.decision == "APPROVED"
                        )
                        if approvals >= int(req.steps[step_index].get("requiredCount") or 1):
                            if step_index + 1 >= req.total_steps:
                                status = "APPROVED"
                            else:
                                status, next_step = "PENDING", step_index + 1
                                timeout = float(req.steps[next_step].get("timeoutHours") or 0)
                    closed = status in ("APPROVED", "REJECTED")
                    await session.execute(
                        text(
                            f"UPDATE {self._tbl('approval_requests')} SET status = :status, current_step = :step, "
                            "decided_at = CASE WHEN CAST(:closed AS boolean) THEN now() ELSE decided_at END, "
                            "expires_at = CASE WHEN CAST(:closed AS boolean) THEN NULL "
                            "WHEN CAST(:advanced AS boolean) THEN (CASE WHEN CAST(:timeout AS double precision) > 0 "
                            "THEN now() + make_interval(secs => CAST(:timeout AS double precision) * 3600) END) "
                            "ELSE expires_at END, "
                            "updated_at = now(), version = version + 1 "
                            "WHERE tenant_id = :tenant_id AND id = :id"
                        ),
                        {
                            "status": status,
                            "step": next_step,
                            "closed": closed,
                            "advanced": next_step != step_index,
                            "timeout": timeout or 0.0,
                            "tenant_id": tenant_id,
                            "id": request_id,
                        },
                    )
                    updated = await self._load_request(session, tenant_id, request_id)
                    assert updated is not None
                    return updated
        except IntegrityError as exc:
            if _is_unique_violation(exc):
                raise ApprovalConflictError("You have already decided this approval request") from exc
            raise
