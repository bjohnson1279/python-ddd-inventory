"""FastAPI router exposing canonical PostgreSQL (inventory.*) operations when STORAGE_MODE=canonical."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from src.infrastructure.canonical.catalog_stock_repository import (
    InsufficientStockError,
    OptimisticConcurrencyError,
)
from src.infrastructure.canonical.journals_outbox_repository import JournalBalanceError
from src.infrastructure.canonical.runtime import (
    CanonicalStorageConfig,
    CanonicalStorageRuntime,
    get_canonical_runtime,
)

router = APIRouter(prefix="/api/v1/canonical", tags=["canonical"])


def _require_canonical_context(request: Request) -> tuple[str, CanonicalStorageRuntime]:
    claims = getattr(request.state, "claims", None)
    if not claims or not isinstance(claims.get("tenantId"), str) or not claims["tenantId"].strip():
        raise HTTPException(status_code=401, detail="Invalid or missing bearer token")
    tenant_id = claims["tenantId"]
    header_tenant = request.headers.get("x-tenant-id")
    if header_tenant is not None and header_tenant != tenant_id:
        raise HTTPException(status_code=403, detail="Tenant ID mismatch")

    runtime = get_canonical_runtime()
    if runtime is None:
        raise HTTPException(status_code=503, detail="Canonical storage mode is not enabled (STORAGE_MODE!=canonical)")
    return tenant_id, runtime


class TenantUpsertRequest(BaseModel):
    name: str
    locationId: Optional[str] = None
    locationName: Optional[str] = None
    sourceMetadata: Optional[dict[str, Any]] = None


class VariantUpsertRequest(BaseModel):
    productId: str
    productName: str
    variantId: str
    sku: str
    variantName: Optional[str] = None
    priceCents: int = 0
    currency: str = "USD"
    baseUnit: str = "each"
    primaryBarcode: Optional[str] = None


class StockMutationRequest(BaseModel):
    variantId: str
    locationId: str
    quantity: float | str
    mutationId: str
    reason: Optional[str] = None
    expectedVersion: Optional[int] = None


class JournalPostRequest(BaseModel):
    journalId: str
    entryDate: str
    description: str
    accountingMethod: str = "ACCRUAL"
    currency: str = "USD"
    actorId: str = "system"
    kind: str = "MANUAL"
    sourceId: Optional[str] = None
    referenceId: Optional[str] = None
    lines: list[dict[str, Any]]


class OutboxAppendRequest(BaseModel):
    streamId: str
    aggregateType: str
    aggregateId: str
    eventType: str
    payload: dict[str, Any]
    eventId: Optional[str] = None


class PermissionUpsertRequest(BaseModel):
    id: str
    sourceMetadata: Optional[dict[str, Any]] = None


class RoleUpsertRequest(BaseModel):
    id: str
    name: str
    permissions: list[str] = Field(default_factory=list)
    sourceMetadata: Optional[dict[str, Any]] = None


class UserCreateRequest(BaseModel):
    id: str
    email: str
    passwordHash: str
    active: bool = True
    displayName: Optional[str] = None
    roleIds: list[str] = Field(default_factory=list)
    sourceMetadata: Optional[dict[str, Any]] = None


@router.get("/status")
async def canonical_status(request: Request):
    _require_canonical_context(request)
    config = CanonicalStorageConfig.from_env()
    return {"storageMode": config.storage_mode, "canonicalSchema": config.schema}


@router.post("/tenants")
async def upsert_tenant(payload: TenantUpsertRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    tenant = await runtime.identity.upsert_tenant(tenant_id, payload.name, payload.sourceMetadata)
    if payload.locationId:
        await runtime.catalog_stock.ensure_tenant_and_location(
            tenant_id,
            payload.name,
            payload.locationId,
            payload.locationName or payload.locationId,
        )
    return asdict(tenant)


def _serialize_stock(stock: Any) -> dict[str, Any]:
    return {
        "tenantId": stock.tenant_id,
        "variantId": stock.variant_id,
        "locationId": stock.location_id,
        "quantity": str(stock.quantity),
        "allocated": str(stock.allocated),
        "inTransit": str(stock.in_transit),
        "version": int(stock.version),
    }


@router.post("/catalog/variants")
async def upsert_variant(payload: VariantUpsertRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    await runtime.catalog_stock.upsert_product_and_variant(
        tenant_id=tenant_id,
        product_id=payload.productId,
        product_name=payload.productName,
        variant_id=payload.variantId,
        sku=payload.sku,
        variant_name=payload.variantName or payload.productName,
        price_cents=payload.priceCents,
        currency=payload.currency,
        base_unit=payload.baseUnit,
    )
    if payload.primaryBarcode:
        await runtime.catalog_stock.assign_barcode(
            tenant_id=tenant_id,
            value=payload.primaryBarcode,
            variant_id=payload.variantId,
            is_primary=True,
        )
    return {
        "tenantId": tenant_id,
        "productId": payload.productId,
        "variantId": payload.variantId,
        "sku": payload.sku,
    }


@router.get("/stock/sku/{sku}/{location_id}")
async def get_stock_by_sku(sku: str, location_id: str, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    stock = await runtime.catalog_stock.get_stock_by_sku(tenant_id, sku, location_id)
    if stock is None:
        raise HTTPException(status_code=404, detail="Stock record not found")
    return _serialize_stock(stock)


@router.post("/stock/receive")
async def receive_stock(payload: StockMutationRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    try:
        stock = await runtime.catalog_stock.receive_stock(
            tenant_id=tenant_id,
            variant_id=payload.variantId,
            location_id=payload.locationId,
            quantity=payload.quantity,
            mutation_id=payload.mutationId,
            reason=payload.reason or "receive",
            expected_version=payload.expectedVersion,
        )
        return _serialize_stock(stock)
    except OptimisticConcurrencyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/stock/dispatch")
async def dispatch_stock(payload: StockMutationRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    try:
        stock = await runtime.catalog_stock.dispatch_stock(
            tenant_id=tenant_id,
            variant_id=payload.variantId,
            location_id=payload.locationId,
            quantity=payload.quantity,
            mutation_id=payload.mutationId,
            reason=payload.reason or "dispatch",
            expected_version=payload.expectedVersion,
        )
        return _serialize_stock(stock)
    except (OptimisticConcurrencyError, InsufficientStockError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/journals")
async def post_journal(payload: JournalPostRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    normalized_lines = [
        {
            "account_code": ln.get("account_code") or ln.get("accountCode"),
            "account_name": ln.get("account_name") or ln.get("accountName"),
            "account_category": ln.get("account_category") or ln.get("accountCategory"),
            "side": ln.get("side"),
            "amount_cents": ln.get("amount_cents") if "amount_cents" in ln else ln.get("amountCents"),
            "memo": ln.get("memo"),
        }
        for ln in payload.lines
    ]
    try:
        journal = await runtime.journals_outbox.post_journal(
            tenant_id=tenant_id,
            journal_id=payload.journalId,
            entry_date=payload.entryDate,
            description=payload.description,
            accounting_method=payload.accountingMethod,
            currency=payload.currency,
            actor_id=payload.actorId,
            kind=payload.kind,
            source_id=payload.sourceId,
            reference_id=payload.referenceId,
            lines=normalized_lines,
        )
    except JournalBalanceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return asdict(journal)


@router.get("/journals/{journal_id}")
async def get_journal(journal_id: str, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    journal = await runtime.journals_outbox.get_journal(tenant_id, journal_id)
    if journal is None:
        raise HTTPException(status_code=404, detail="Journal not found")
    return asdict(journal)


@router.post("/outbox")
async def append_outbox(payload: OutboxAppendRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    ev = await runtime.journals_outbox.append_outbox_event(
        tenant_id=tenant_id,
        stream_id=payload.streamId,
        aggregate_type=payload.aggregateType,
        aggregate_id=payload.aggregateId,
        event_type=payload.eventType,
        payload=payload.payload,
        event_id=payload.eventId,
    )
    return asdict(ev)


@router.post("/identity/permissions")
async def upsert_permission(payload: PermissionUpsertRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    perm = await runtime.identity.upsert_permission(tenant_id, payload.id, payload.sourceMetadata)
    return asdict(perm)


@router.post("/identity/roles")
async def upsert_role(payload: RoleUpsertRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    role = await runtime.identity.upsert_role(tenant_id, payload.id, payload.name, payload.sourceMetadata)
    for perm_id in payload.permissions:
        await runtime.identity.upsert_permission(tenant_id, perm_id)
        await runtime.identity.grant_permission_to_role(tenant_id, payload.id, perm_id)
    return asdict(role)


@router.post("/identity/users")
async def create_user(payload: UserCreateRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    user = await runtime.identity.create_user(
        tenant_id,
        payload.id,
        payload.email,
        payload.passwordHash,
        active=payload.active,
        display_name=payload.displayName,
        source_metadata=payload.sourceMetadata,
    )
    projected_role = user.role
    for role_id in payload.roleIds:
        projected_role = await runtime.identity.assign_role_to_user(tenant_id, payload.id, role_id)
    result = asdict(user)
    result["role"] = projected_role
    return result


@router.get("/identity/users/{user_id}/permissions/{permission_id}")
async def check_permission(user_id: str, permission_id: str, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    allowed = await runtime.identity.has_permission(tenant_id, user_id, permission_id)
    return {"tenantId": tenant_id, "userId": user_id, "permissionId": permission_id, "allowed": allowed}
