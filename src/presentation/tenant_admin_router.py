"""Admin HTTP routes for Multi-DB Tenant Provisioning (Roadmap 6.1)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.database import get_db_session
from src.infrastructure.tenant.provisioning import (
    get_tenant_connection_pool,
    get_tenant_provisioner,
    get_tenant_registry,
)

router = APIRouter(prefix="/admin/tenants", tags=["Tenant Provisioning"])


class ProvisionTenantRequest(BaseModel):
    tenantId: str


@router.post("", status_code=201)
@router.post("/", status_code=201)
async def provision_tenant(
    payload: ProvisionTenantRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    tenant_id = payload.tenantId.strip()
    if not tenant_id:
        raise HTTPException(status_code=400, detail="tenantId is required")
    provisioner = get_tenant_provisioner()
    try:
        entry = await provisioner.provision_tenant(session, tenant_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "tenantId": entry.tenant_id,
        "dbName": entry.db_name,
        "schemaName": entry.db_name,
        "status": entry.status,
        "message": f'Tenant "{entry.tenant_id}" provisioned successfully.',
    }


@router.get("")
@router.get("/")
async def list_tenants(
    request: Request,
    status: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
):
    registry = get_tenant_registry()
    try:
        entries = await registry.list_tenants(session, status=status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"tenants": [e.to_dict() for e in entries]}


@router.get("/pool")
async def tenant_pool_stats(request: Request):
    return get_tenant_connection_pool().get_stats()


@router.get("/{tenant_id}")
async def get_tenant(
    tenant_id: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    entry = await get_tenant_registry().lookup_tenant(session, tenant_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f'Tenant "{tenant_id}" not found.')
    return entry.to_dict()


@router.delete("/{tenant_id}")
async def deprovision_tenant(
    tenant_id: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    try:
        await get_tenant_provisioner().deprovision_tenant(session, tenant_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"message": f'Tenant "{tenant_id}" deprovisioned.'}
