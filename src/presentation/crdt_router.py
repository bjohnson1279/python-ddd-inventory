"""Live Multi-Region CRDT Replication & Sync API (Roadmap 6.5)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, Integer, JSON, String, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.crdt import PNCounter
from src.infrastructure.auth.identity import current_tenant
from src.infrastructure.database import Base, get_db_session

router = APIRouter(prefix="/crdt", tags=["CRDT Multi-Region Sync"])


class CrdtReplicaStateModel(Base):
    """Persisted per-tenant, per-SKU, per-location PN-Counter CRDT state."""

    __tablename__ = "crdt_replica_states"

    tenant_id = Column(String(128), primary_key=True)
    sku = Column(String(128), primary_key=True)
    location_id = Column(String(128), primary_key=True)
    increments = Column(JSON, nullable=False, default=dict)
    decrements = Column(JSON, nullable=False, default=dict)
    version = Column(Integer, nullable=False, default=1)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class CrdtDeltaRequest(BaseModel):
    sku: str = Field(..., min_length=1)
    locationId: str = Field(..., min_length=1)
    regionId: str = Field(..., min_length=1)
    amount: int = Field(..., gt=0)


class CrdtMergeRequest(BaseModel):
    sku: str = Field(..., min_length=1)
    locationId: str = Field(..., min_length=1)
    increments: Dict[str, int] = Field(default_factory=dict)
    decrements: Dict[str, int] = Field(default_factory=dict)


def _hydrate_counter(row: CrdtReplicaStateModel, node_id: str) -> PNCounter:
    counter = PNCounter(node_id=node_id)
    counter.p = {str(k): int(v) for k, v in (row.increments or {}).items()}
    counter.n = {str(k): int(v) for k, v in (row.decrements or {}).items()}
    counter._cached_value = sum(counter.p.values()) - sum(counter.n.values())
    return counter


def _to_dto(row: CrdtReplicaStateModel) -> dict:
    inc = {str(k): int(v) for k, v in (row.increments or {}).items()}
    dec = {str(k): int(v) for k, v in (row.decrements or {}).items()}
    return {
        "tenantId": row.tenant_id,
        "sku": row.sku,
        "locationId": row.location_id,
        "increments": inc,
        "decrements": dec,
        "value": max(0, sum(inc.values()) - sum(dec.values())),
        "version": row.version,
        "updatedAt": row.updated_at.isoformat() if row.updated_at else None,
    }


async def _get_or_create_row(
    session: AsyncSession,
    tenant_id: str,
    sku: str,
    location_id: str,
) -> tuple[CrdtReplicaStateModel, bool]:
    row = await session.get(CrdtReplicaStateModel, (tenant_id, sku, location_id))
    if row is not None:
        return row, False
    row = CrdtReplicaStateModel(
        tenant_id=tenant_id,
        sku=sku,
        location_id=location_id,
        increments={},
        decrements={},
        version=0,
        updated_at=datetime.now(timezone.utc),
    )
    session.add(row)
    return row, True


@router.post("/increment")
async def crdt_increment(
    payload: CrdtDeltaRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    tenant_id = current_tenant(request)
    row, _ = await _get_or_create_row(session, tenant_id, payload.sku, payload.locationId)
    counter = _hydrate_counter(row, payload.regionId)
    counter.increment(payload.amount)
    row.increments = dict(counter.p)
    row.decrements = dict(counter.n)
    row.version = (row.version or 0) + 1
    row.updated_at = datetime.now(timezone.utc)
    await session.commit()
    return _to_dto(row)


@router.post("/decrement")
async def crdt_decrement(
    payload: CrdtDeltaRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    tenant_id = current_tenant(request)
    row, _ = await _get_or_create_row(session, tenant_id, payload.sku, payload.locationId)
    counter = _hydrate_counter(row, payload.regionId)
    counter.decrement(payload.amount)
    row.increments = dict(counter.p)
    row.decrements = dict(counter.n)
    row.version = (row.version or 0) + 1
    row.updated_at = datetime.now(timezone.utc)
    await session.commit()
    return _to_dto(row)


@router.post("/merge")
async def crdt_merge(
    payload: CrdtMergeRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    for mapping in (payload.increments, payload.decrements):
        for region, count in mapping.items():
            if count < 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Negative CRDT counter value for region {region!r} is not allowed",
                )

    tenant_id = current_tenant(request)
    row, _ = await _get_or_create_row(session, tenant_id, payload.sku, payload.locationId)
    local_counter = _hydrate_counter(row, "local")
    remote_counter = PNCounter(node_id="remote")
    remote_counter.p = {str(k): int(v) for k, v in payload.increments.items()}
    remote_counter.n = {str(k): int(v) for k, v in payload.decrements.items()}
    local_counter.merge(remote_counter)

    row.increments = dict(local_counter.p)
    row.decrements = dict(local_counter.n)
    row.version = (row.version or 0) + 1
    row.updated_at = datetime.now(timezone.utc)
    await session.commit()
    return _to_dto(row)


@router.get("/states")
async def crdt_list_states(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    tenant_id = current_tenant(request)
    rows = (
        await session.scalars(
            select(CrdtReplicaStateModel)
            .where(CrdtReplicaStateModel.tenant_id == tenant_id)
            .order_by(CrdtReplicaStateModel.sku.asc(), CrdtReplicaStateModel.location_id.asc())
        )
    ).all()
    return {"states": [_to_dto(r) for r in rows]}


@router.get("/state/{sku}/{location_id}")
async def crdt_get_state(
    sku: str,
    location_id: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    tenant_id = current_tenant(request)
    row = await session.get(CrdtReplicaStateModel, (tenant_id, sku, location_id))
    if row is None:
        raise HTTPException(status_code=404, detail="CRDT replica state not found")
    return _to_dto(row)
