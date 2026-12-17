"""Autonomous Inventory Management Worker & Execution Log API (Roadmap 6.6)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, Integer, String, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.ai_models.autonomous_agent import AutonomousInventoryAgent
from src.infrastructure.auth.identity import current_tenant
from src.infrastructure.database import Base, get_db_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/autonomous", tags=["Autonomous Inventory"])

_VALID_MODES = {"HUMAN_IN_THE_LOOP", "FULLY_AUTONOMOUS"}
_VALID_STATUSES = {"PENDING_APPROVAL", "EXECUTED", "REJECTED"}


class AutonomousExecutionLogModel(Base):
    """Persisted audit & approval log for autonomous inventory actions."""

    __tablename__ = "autonomous_execution_logs"

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(128), nullable=False, index=True)
    sku = Column(String(128), nullable=False)
    action = Column(String(64), nullable=False)
    quantity = Column(Integer, nullable=False)
    mode = Column(String(32), nullable=False, default="HUMAN_IN_THE_LOOP")
    status = Column(String(32), nullable=False, default="PENDING_APPROVAL")
    trigger_source = Column(String(32), nullable=False, default="MANUAL")
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    decided_at = Column(DateTime(timezone=True), nullable=True)


class StockSnapshotItem(BaseModel):
    sku: str = Field(..., min_length=1)
    stock: int = Field(..., ge=0)
    minStock: int = Field(..., ge=1)


class AutonomousRunRequest(BaseModel):
    mode: str = "HUMAN_IN_THE_LOOP"
    items: List[StockSnapshotItem] = Field(default_factory=list)


def _to_dto(row: AutonomousExecutionLogModel) -> dict[str, Any]:
    return {
        "id": row.id,
        "tenantId": row.tenant_id,
        "sku": row.sku,
        "action": row.action,
        "quantity": row.quantity,
        "mode": row.mode,
        "status": row.status,
        "triggerSource": row.trigger_source,
        "createdAt": row.created_at.isoformat() if row.created_at else None,
        "decidedAt": row.decided_at.isoformat() if row.decided_at else None,
    }


class AutonomousSchedulerWorker:
    """Background worker that periodically evaluates stockout risk and persists actions."""

    def __init__(
        self,
        agent: Optional[AutonomousInventoryAgent] = None,
        interval_seconds: float = 60.0,
    ) -> None:
        self._agent = agent or AutonomousInventoryAgent()
        self._interval = interval_seconds
        self._running = False
        self._task: Optional[asyncio.Task] = None

    @property
    def running(self) -> bool:
        return self._running

    async def run_cycle(
        self,
        session: AsyncSession,
        tenant_id: str,
        items: list[dict[str, Any]],
        *,
        mode: str = "HUMAN_IN_THE_LOOP",
        trigger_source: str = "MANUAL",
    ) -> list[dict[str, Any]]:
        normalized_mode = mode.strip().upper()
        if normalized_mode not in _VALID_MODES:
            raise ValueError(f"Unsupported autonomous mode: {mode!r}")

        actions = self._agent.evaluate_stockout_risks(items, mode=normalized_mode)
        now = datetime.now(timezone.utc)
        created: list[AutonomousExecutionLogModel] = []
        for act in actions:
            row = AutonomousExecutionLogModel(
                id=f"auto-{uuid.uuid4().hex[:12]}",
                tenant_id=tenant_id,
                sku=act["sku"],
                action=act["action"],
                quantity=int(act["quantity"]),
                mode=normalized_mode,
                status=act["status"],
                trigger_source=trigger_source,
                created_at=now,
                decided_at=now if act["status"] == "EXECUTED" else None,
            )
            session.add(row)
            created.append(row)

        if created:
            await session.commit()
        return [_to_dto(r) for r in created]

    async def start(self, tick_fn: Callable[[], Awaitable[None]]) -> None:
        if self._running:
            return
        self._running = True

        async def _loop() -> None:
            while self._running:
                try:
                    await tick_fn()
                except Exception:
                    logger.exception("Autonomous worker tick failed")
                await asyncio.sleep(self._interval)

        self._task = asyncio.create_task(_loop())

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None


_DEFAULT_WORKER = AutonomousSchedulerWorker()


@router.post("/run")
async def run_autonomous_cycle(
    payload: AutonomousRunRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    tenant_id = current_tenant(request)
    try:
        logs = await _DEFAULT_WORKER.run_cycle(
            session,
            tenant_id,
            [item.model_dump() for item in payload.items],
            mode=payload.mode,
            trigger_source="MANUAL",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"runCount": len(logs), "logs": logs}


@router.get("/logs")
async def list_autonomous_logs(
    request: Request,
    status: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    tenant_id = current_tenant(request)
    stmt = (
        select(AutonomousExecutionLogModel)
        .where(AutonomousExecutionLogModel.tenant_id == tenant_id)
        .order_by(AutonomousExecutionLogModel.created_at.desc(), AutonomousExecutionLogModel.id.asc())
    )
    if status:
        normalized = status.strip().upper()
        if normalized not in _VALID_STATUSES:
            raise HTTPException(status_code=400, detail=f"Unsupported status: {status!r}")
        stmt = stmt.where(AutonomousExecutionLogModel.status == normalized)
    rows = (await session.scalars(stmt)).all()
    return {"logs": [_to_dto(r) for r in rows]}


@router.post("/logs/{log_id}/approve")
async def approve_autonomous_log(
    log_id: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    tenant_id = current_tenant(request)
    row = await session.scalar(
        select(AutonomousExecutionLogModel).where(
            AutonomousExecutionLogModel.id == log_id,
            AutonomousExecutionLogModel.tenant_id == tenant_id,
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Autonomous execution log not found")
    if row.status != "PENDING_APPROVAL":
        raise HTTPException(status_code=409, detail=f"Log is already {row.status}")
    row.status = "EXECUTED"
    row.decided_at = datetime.now(timezone.utc)
    await session.commit()
    return _to_dto(row)


@router.post("/logs/{log_id}/reject")
async def reject_autonomous_log(
    log_id: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    tenant_id = current_tenant(request)
    row = await session.scalar(
        select(AutonomousExecutionLogModel).where(
            AutonomousExecutionLogModel.id == log_id,
            AutonomousExecutionLogModel.tenant_id == tenant_id,
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Autonomous execution log not found")
    if row.status != "PENDING_APPROVAL":
        raise HTTPException(status_code=409, detail=f"Log is already {row.status}")
    row.status = "REJECTED"
    row.decided_at = datetime.now(timezone.utc)
    await session.commit()
    return _to_dto(row)
