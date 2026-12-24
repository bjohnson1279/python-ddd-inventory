"""FastAPI router exposing canonical PostgreSQL (inventory.*) operations when STORAGE_MODE=canonical."""

from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from src.infrastructure.canonical.approval_repository import (
    ApprovalConflictError,
    ApprovalForbiddenError,
    ApprovalNotFoundError,
    ApprovalValidationError,
    CanonicalApprovalRequest,
    CanonicalApprovalWorkflow,
)
from src.infrastructure.canonical.stock_mutation_handler import (
    IDEMPOTENCY_KEY_HEADER,
    CanonicalStockMutationHandler,
    StockMutationResult,
)
from src.infrastructure.canonical.cycle_count_repository import (
    CanonicalCycleCount,
    CycleCountNotFoundError,
    CycleCountStateError,
    CycleCountValidationError,
)
from src.infrastructure.canonical.extended_features_repository import (
    ExtendedEntityNotFoundError,
    InsufficientCostLayersError,
)
from src.infrastructure.canonical.journals_outbox_repository import JournalBalanceError
from src.infrastructure.canonical.report_repository import ReportValidationError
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


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _respond(result: StockMutationResult) -> JSONResponse:
    return JSONResponse(result.body, status_code=result.status, headers=result.headers or None)


# Idempotent: needs an Idempotency-Key header (or mutationId); see stock_mutation_handler.
@router.post("/stock/receive")
async def receive_stock(request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    handler = CanonicalStockMutationHandler(runtime.catalog_stock)
    return _respond(await handler.mutate("receive", tenant_id, request.headers.get(IDEMPOTENCY_KEY_HEADER),
                                         await _json_body(request)))


@router.post("/stock/dispatch")
async def dispatch_stock(request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    handler = CanonicalStockMutationHandler(runtime.catalog_stock)
    return _respond(await handler.mutate("dispatch", tenant_id, request.headers.get(IDEMPOTENCY_KEY_HEADER),
                                         await _json_body(request)))


# Mounted ahead of the legacy catalog router only with STORAGE_MODE=canonical (see main.py), so the
# client's /barcodes/scan moves canonical stock once per idempotency key.
scan_router = APIRouter(tags=["canonical"])

SCAN_ROLES = {"ADMIN", "MANAGER", "WAREHOUSE_OPERATOR"}


@scan_router.post("/barcodes/scan")
async def canonical_scan(request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    if not SCAN_ROLES & {role.upper() for role in _actor_roles(request)}:
        raise HTTPException(status_code=403, detail="Insufficient role to scan stock")
    handler = CanonicalStockMutationHandler(runtime.catalog_stock)
    return _respond(await handler.scan(tenant_id, request.headers.get(IDEMPOTENCY_KEY_HEADER),
                                       await _json_body(request)))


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


def _json_safe(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


class PeriodCreateRequest(BaseModel):
    id: str
    name: str
    startDate: str
    endDate: str


class PeriodCloseRequest(BaseModel):
    closedBy: str


class CostLayerCreateRequest(BaseModel):
    id: str
    variantId: str
    locationId: str
    quantity: float | str
    unitCostCents: int
    currency: str = "USD"
    method: str = "FIFO"
    sourceMovementId: Optional[str] = None


class CostLayerConsumeRequest(BaseModel):
    variantId: str
    locationId: str
    quantity: float | str
    method: str = "FIFO"


class LotUpsertRequest(BaseModel):
    id: str
    variantId: str
    locationId: str
    lotNumber: str
    quantity: float | str
    status: str = "ACTIVE"
    manufacturedAt: Optional[str] = None
    expiresAt: Optional[str] = None


class SerialRegisterRequest(BaseModel):
    id: str
    variantId: str
    serialNumber: str
    locationId: Optional[str] = None
    lotId: Optional[str] = None
    status: str = "AVAILABLE"
    unitCostCents: Optional[int] = None
    currency: Optional[str] = None


class KitComponentRequest(BaseModel):
    kitVariantId: str
    componentVariantId: str
    quantity: float | str


class SupplierUpsertRequest(BaseModel):
    id: str
    code: str
    name: str
    email: Optional[str] = None
    currency: str = "USD"
    active: bool = True


class PurchaseOrderCreateRequest(BaseModel):
    id: str
    supplierId: str
    locationId: str
    poNumber: str
    currency: str = "USD"
    status: str = "SUBMITTED"
    lines: list[dict[str, Any]]


class LineReceiveRequest(BaseModel):
    variantId: str
    quantity: float | str


class TransferCreateRequest(BaseModel):
    id: str
    fromLocationId: str
    toLocationId: str
    status: str = "IN_TRANSIT"
    lines: list[dict[str, Any]]


@router.post("/periods")
async def create_period(payload: PeriodCreateRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    p = await runtime.extended_features.create_accounting_period(
        tenant_id, payload.id, payload.name, payload.startDate, payload.endDate
    )
    return _json_safe(asdict(p))


@router.post("/periods/{period_id}/close")
async def close_period(period_id: str, payload: PeriodCloseRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    p = await runtime.extended_features.close_accounting_period(tenant_id, period_id, payload.closedBy)
    if p is None:
        raise HTTPException(status_code=404, detail="Accounting period not found")
    return _json_safe(asdict(p))


@router.get("/periods/{period_id}")
async def get_period(period_id: str, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    p = await runtime.extended_features.get_accounting_period(tenant_id, period_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Accounting period not found")
    return _json_safe(asdict(p))


@router.post("/cost-layers")
async def add_cost_layer(payload: CostLayerCreateRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    layer = await runtime.extended_features.add_cost_layer(
        tenant_id,
        payload.id,
        payload.variantId,
        payload.locationId,
        payload.quantity,
        payload.unitCostCents,
        currency=payload.currency,
        method=payload.method,
        source_movement_id=payload.sourceMovementId,
    )
    return _json_safe(asdict(layer))


@router.post("/cost-layers/consume")
async def consume_cost_layers(payload: CostLayerConsumeRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    try:
        res = await runtime.extended_features.consume_cost_layers(
            tenant_id, payload.variantId, payload.locationId, payload.quantity, method=payload.method
        )
        return _json_safe(asdict(res))
    except InsufficientCostLayersError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/lots")
async def upsert_lot(payload: LotUpsertRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    lot = await runtime.extended_features.upsert_lot(
        tenant_id,
        payload.id,
        payload.variantId,
        payload.locationId,
        payload.lotNumber,
        payload.quantity,
        status=payload.status,
        manufactured_at=payload.manufacturedAt,
        expires_at=payload.expiresAt,
    )
    return _json_safe(asdict(lot))


@router.post("/serials")
async def register_serial(payload: SerialRegisterRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    sn = await runtime.extended_features.register_serial(
        tenant_id,
        payload.id,
        payload.variantId,
        payload.serialNumber,
        location_id=payload.locationId,
        lot_id=payload.lotId,
        status=payload.status,
        unit_cost_cents=payload.unitCostCents,
        currency=payload.currency,
    )
    return _json_safe(asdict(sn))


@router.get("/serials/{serial_number}")
async def get_serial(serial_number: str, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    sn = await runtime.extended_features.get_serial_by_number(tenant_id, serial_number)
    if sn is None:
        raise HTTPException(status_code=404, detail="Serial number not found")
    return _json_safe(asdict(sn))


@router.post("/kits/components")
async def set_kit_component(payload: KitComponentRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    comp = await runtime.extended_features.set_kit_component(
        tenant_id, payload.kitVariantId, payload.componentVariantId, payload.quantity
    )
    return _json_safe(asdict(comp))


@router.get("/kits/{kit_variant_id}/components")
async def list_kit_components(kit_variant_id: str, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    comps = await runtime.extended_features.list_kit_components(tenant_id, kit_variant_id)
    return [_json_safe(asdict(c)) for c in comps]


@router.post("/suppliers")
async def upsert_supplier(payload: SupplierUpsertRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    sup = await runtime.extended_features.upsert_supplier(
        tenant_id,
        payload.id,
        payload.code,
        payload.name,
        email=payload.email,
        currency=payload.currency,
        active=payload.active,
    )
    return _json_safe(asdict(sup))


@router.post("/purchase-orders")
async def create_purchase_order(payload: PurchaseOrderCreateRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    po = await runtime.extended_features.create_purchase_order(
        tenant_id,
        payload.id,
        payload.supplierId,
        payload.locationId,
        payload.poNumber,
        payload.currency,
        payload.lines,
        status=payload.status,
    )
    return _json_safe(asdict(po))


@router.post("/purchase-orders/{po_id}/receive")
async def receive_purchase_order(po_id: str, payload: LineReceiveRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    try:
        po = await runtime.extended_features.receive_purchase_order_line(
            tenant_id, po_id, payload.variantId, payload.quantity
        )
        return _json_safe(asdict(po))
    except ExtendedEntityNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/purchase-orders/{po_id}")
async def get_purchase_order(po_id: str, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    po = await runtime.extended_features.get_purchase_order(tenant_id, po_id)
    if po is None:
        raise HTTPException(status_code=404, detail="Purchase order not found")
    return _json_safe(asdict(po))


@router.post("/transfers")
async def create_transfer(payload: TransferCreateRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    tr = await runtime.extended_features.create_transfer(
        tenant_id,
        payload.id,
        payload.fromLocationId,
        payload.toLocationId,
        payload.lines,
        status=payload.status,
    )
    return _json_safe(asdict(tr))


@router.post("/transfers/{transfer_id}/receive")
async def receive_transfer(transfer_id: str, payload: LineReceiveRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    try:
        tr = await runtime.extended_features.receive_transfer_line(
            tenant_id, transfer_id, payload.variantId, payload.quantity
        )
        return _json_safe(asdict(tr))
    except ExtendedEntityNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/transfers/{transfer_id}")
async def get_transfer(transfer_id: str, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    tr = await runtime.extended_features.get_transfer(tenant_id, transfer_id)
    if tr is None:
        raise HTTPException(status_code=404, detail="Transfer not found")
    return _json_safe(asdict(tr))


# ---------------------------------------------------------------------------
# Cycle counts (migration 0005). The tenant comes from the verified token; a body tenantId that
# names another tenant is refused with 403. Only a PENDING count owned by the tenant may be
# submitted (404 / 409 otherwise), and submit reconciles stock in the same transaction.
# ---------------------------------------------------------------------------


class CycleCountStartRequest(BaseModel):
    tenantId: Optional[str] = None
    name: str = "Cycle Count"
    abcClass: str = "A"
    zone: Optional[str] = None
    isBlindCount: bool = False
    locationId: Optional[str] = None


class CycleCountSubmitRequest(BaseModel):
    tenantId: Optional[str] = None
    id: str = Field(min_length=1)
    countedLines: list[dict[str, Any]] = Field(default_factory=list)


def _refuse_body_tenant(tenant_id: str, claimed: Optional[str]) -> None:
    if claimed and claimed != tenant_id:
        raise HTTPException(status_code=403, detail="Tenant ID mismatch")


def _cycle_count_json(count: CanonicalCycleCount) -> dict[str, Any]:
    return {
        "id": count.id,
        "tenantId": count.tenant_id,
        "name": count.name,
        "status": count.status,
        "abcClass": count.abc_class,
        "zone": count.zone,
        "locationId": count.location_id,
        "isBlindCount": count.is_blind_count,
        "createdBy": count.created_by,
        "createdAt": count.created_at,
        "completedAt": count.completed_at,
        "version": count.version,
    }


@router.get("/cycle-counts")
async def list_cycle_counts(request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    return [_cycle_count_json(c) for c in await runtime.cycle_counts.list(tenant_id)]


@router.post("/cycle-counts/start", status_code=201)
async def start_cycle_count(payload: CycleCountStartRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    _refuse_body_tenant(tenant_id, payload.tenantId)
    claims = getattr(request.state, "claims", None) or {}
    try:
        count = await runtime.cycle_counts.start(
            tenant_id,
            payload.name,
            abc_class=payload.abcClass,
            zone=payload.zone,
            is_blind=payload.isBlindCount,
            location_id=payload.locationId or None,
            created_by=claims.get("sub") if isinstance(claims.get("sub"), str) else None,
        )
    except CycleCountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _cycle_count_json(count)


@router.post("/cycle-counts/submit")
async def submit_cycle_count(payload: CycleCountSubmitRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    _refuse_body_tenant(tenant_id, payload.tenantId)
    try:
        count, lines = await runtime.cycle_counts.submit(tenant_id, payload.id, payload.countedLines)
    except CycleCountNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CycleCountStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CycleCountValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "id": count.id,
        "status": count.status,
        "updatedSkus": len(lines),
        "lines": [
            {
                "sku": ln.sku,
                "variantId": ln.variant_id,
                "locationId": ln.location_id,
                "previousQuantity": str(ln.previous_quantity),
                "countedQuantity": str(ln.counted_quantity),
                "stockMovementId": ln.stock_movement_id,
            }
            for ln in lines
        ],
    }


# ---------------------------------------------------------------------------
# Approvals (migration 0006). Tenant, requester and decider come from the verified token; a body
# tenantId that names another tenant is refused with 403. Requests and decisions are stored only
# in inventory.approval_*, so a pending approval survives a restart of any backend.
# ---------------------------------------------------------------------------


class ApprovalWorkflowCreateRequest(BaseModel):
    tenantId: Optional[str] = None
    name: str = ""
    triggerEvent: str = ""
    config: Any = None
    isActive: bool = True


class ApprovalOpenRequest(BaseModel):
    tenantId: Optional[str] = None
    triggerEvent: str = ""
    referenceType: str = ""
    referenceId: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)


class ApprovalDecisionRequest(BaseModel):
    tenantId: Optional[str] = None
    decision: Any = None
    notes: Optional[str] = None


def _actor_id(request: Request) -> str:
    claims = getattr(request.state, "claims", None) or {}
    for key in ("sub", "actorId", "userId"):
        val = claims.get(key)
        if isinstance(val, str) and val.strip():
            return val
    raise HTTPException(status_code=401, detail="Token has no subject")


def _actor_roles(request: Request) -> list[str]:
    """Roles of the authenticated user, never a body field.

    The app's authorize_request dependency sets ``request.state.roles`` from the user's stored role;
    without it (a bare router), the verified token's ``roles`` and ``role`` claims are used.
    """
    state_roles = getattr(request.state, "roles", None)
    if isinstance(state_roles, (list, tuple)):
        return [r for r in state_roles if isinstance(r, str)]
    claims = getattr(request.state, "claims", None) or {}
    roles = [r for r in claims.get("roles") or [] if isinstance(r, str)] if isinstance(claims.get("roles"), list) else []
    if isinstance(claims.get("role"), str):
        roles.append(claims["role"])
    return roles


def approval_workflow_json(wf: CanonicalApprovalWorkflow) -> dict[str, Any]:
    return {
        "id": wf.id,
        "tenantId": wf.tenant_id,
        "name": wf.name,
        "triggerEvent": wf.trigger_event,
        "config": wf.config,
        "isActive": wf.is_active,
        "createdBy": wf.created_by,
        "createdAt": wf.created_at,
        "updatedAt": wf.updated_at,
        "version": wf.version,
    }


def approval_request_json(req: CanonicalApprovalRequest) -> dict[str, Any]:
    return {
        "id": req.id,
        "tenantId": req.tenant_id,
        "workflowId": req.workflow_id,
        "triggerEvent": req.trigger_event,
        "referenceType": req.reference_type,
        "referenceId": req.reference_id,
        "requesterId": req.requester_id,
        "payload": req.payload,
        "steps": req.steps,
        "status": req.status,
        "currentStep": req.current_step,
        "totalSteps": req.total_steps,
        "expiresAt": req.expires_at,
        "createdAt": req.created_at,
        "updatedAt": req.updated_at,
        "decidedAt": req.decided_at,
        "version": req.version,
        "decisions": [
            {
                "id": d.id,
                "stepIndex": d.step_index,
                "deciderId": d.decider_id,
                "decision": d.decision,
                "notes": d.notes,
                "decidedAt": d.decided_at,
            }
            for d in req.decisions
        ],
    }


def approval_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ApprovalNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ApprovalConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, ApprovalForbiddenError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, ApprovalValidationError):
        return HTTPException(status_code=400, detail=str(exc))
    raise exc


_APPROVAL_ERRORS = (ApprovalNotFoundError, ApprovalConflictError, ApprovalForbiddenError, ApprovalValidationError)


@router.get("/approvals/workflows")
async def list_approval_workflows(request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    return [approval_workflow_json(w) for w in await runtime.approvals.list_workflows(tenant_id)]


@router.post("/approvals/workflows", status_code=201)
async def create_approval_workflow(payload: ApprovalWorkflowCreateRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    _refuse_body_tenant(tenant_id, payload.tenantId)
    try:
        wf = await runtime.approvals.create_workflow(
            tenant_id,
            payload.name,
            payload.triggerEvent,
            payload.config,
            is_active=payload.isActive,
            created_by=_actor_id(request),
        )
    except _APPROVAL_ERRORS as exc:
        raise approval_http_error(exc) from exc
    return approval_workflow_json(wf)


@router.post("/approvals/requests", status_code=201)
async def open_approval_request(payload: ApprovalOpenRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    _refuse_body_tenant(tenant_id, payload.tenantId)
    try:
        req = await runtime.approvals.open_request(
            tenant_id,
            _actor_id(request),
            payload.triggerEvent,
            payload.referenceType,
            payload.referenceId,
            payload.payload,
        )
    except _APPROVAL_ERRORS as exc:
        raise approval_http_error(exc) from exc
    if req is None:
        return JSONResponse({"intercepted": False}, status_code=200)
    return approval_request_json(req)


@router.get("/approvals/pending")
async def list_pending_approvals(request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    return [approval_request_json(r) for r in await runtime.approvals.list_pending(tenant_id)]


@router.get("/approvals/{request_id}")
async def get_approval_request(request_id: str, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    req = await runtime.approvals.get_request(tenant_id, request_id)
    if req is None:
        raise HTTPException(status_code=404, detail="Approval request not found")
    return approval_request_json(req)


@router.post("/approvals/{request_id}/decide")
async def decide_approval_request(request_id: str, payload: ApprovalDecisionRequest, request: Request):
    tenant_id, runtime = _require_canonical_context(request)
    _refuse_body_tenant(tenant_id, payload.tenantId)
    try:
        req = await runtime.approvals.decide(
            tenant_id, request_id, _actor_id(request), payload.decision, payload.notes,
            decider_roles=_actor_roles(request),
        )
    except _APPROVAL_ERRORS as exc:
        raise approval_http_error(exc) from exc
    return approval_request_json(req)


# ---------------------------------------------------------------------------
# Reports (migration 0008). Figures, JSON shapes and CSV bytes come from the schema's functions,
# so they match every other backend. The roles are those whose ROLE_PERMISSIONS include
# reports:read, reports:write and finance:read (for ledger reports); a test keeps them in step.
# They are repeated here because importing auth.security needs the legacy database.
# ---------------------------------------------------------------------------

LEDGER_REPORTS = {"TRIAL_BALANCE", "INCOME_STATEMENT", "BALANCE_SHEET"}
REPORT_ROLES = {
    "reports:read": {"ADMIN", "MANAGER", "ACCOUNTANT", "USER", "VIEWER"},
    "reports:write": {"ADMIN", "MANAGER", "ACCOUNTANT"},
    "finance:read": {"ADMIN", "MANAGER", "ACCOUNTANT"},
}


class ReportCreateRequest(BaseModel):
    tenantId: Optional[str] = None
    name: str = ""
    description: Optional[str] = None
    type: str = ""
    filters: Any = Field(default_factory=dict)


class ReportExecuteRequest(BaseModel):
    tenantId: Optional[str] = None
    format: str = "csv"


class ReportScheduleRequest(ReportExecuteRequest):
    cronExpression: str = ""
    deliveryMethod: str = "INTERNAL"


class ReportScheduleActiveRequest(BaseModel):
    tenantId: Optional[str] = None
    active: bool = Field(strict=True)


def _has_report_permission(request: Request, permission: str) -> bool:
    return not REPORT_ROLES[permission].isdisjoint(role.upper() for role in _actor_roles(request))


def _report_context(request: Request, permission: str) -> tuple[str, CanonicalStorageRuntime]:
    tenant_id, runtime = _require_canonical_context(request)
    if not _has_report_permission(request, permission):
        raise HTTPException(status_code=403, detail=f"Missing required permission: {permission}")
    return tenant_id, runtime


def _may_read(request: Request, kind: str) -> bool:
    return kind not in LEDGER_REPORTS or _has_report_permission(request, "finance:read")


def _refuse_ledger(request: Request, kind: str) -> None:
    if not _may_read(request, kind):
        raise HTTPException(status_code=403, detail="Missing required permission: finance:read")


async def _report_definition(request: Request, tenant_id: str, runtime: CanonicalStorageRuntime, report_id: str) -> None:
    kind = next((r["type"] for r in await runtime.reports.list(tenant_id) if r["id"] == report_id), None)
    if kind is None:
        raise HTTPException(status_code=404, detail="Report not found")
    _refuse_ledger(request, kind)


async def _report_execution(request: Request, tenant_id: str, runtime: CanonicalStorageRuntime, execution_id: str) -> dict[str, Any]:
    execution = await runtime.reports.get_execution(tenant_id, execution_id)
    if execution is None:
        raise HTTPException(status_code=404, detail="Report not found")
    _refuse_ledger(request, execution["type"])
    return execution


@router.post("/reports", status_code=201)
async def create_canonical_report(payload: ReportCreateRequest, request: Request):
    tenant_id, runtime = _report_context(request, "reports:write")
    _refuse_body_tenant(tenant_id, payload.tenantId)
    _refuse_ledger(request, payload.type)
    try:
        report = await runtime.reports.create(
            tenant_id, _actor_id(request), payload.name, payload.description, payload.type, payload.filters)
    except ReportValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "report": report}


@router.get("/reports")
async def list_canonical_reports(request: Request):
    tenant_id, runtime = _report_context(request, "reports:read")
    return {"reports": [r for r in await runtime.reports.list(tenant_id) if _may_read(request, r["type"])]}


@router.get("/reports/executions")
async def list_canonical_report_executions(request: Request):
    tenant_id, runtime = _report_context(request, "reports:read")
    return {"executions": [e for e in await runtime.reports.list_executions(tenant_id) if _may_read(request, e["type"])]}


@router.get("/reports/executions/{execution_id}")
async def get_canonical_report_execution(execution_id: str, request: Request):
    tenant_id, runtime = _report_context(request, "reports:read")
    return {"execution": await _report_execution(request, tenant_id, runtime, execution_id)}


@router.get("/reports/executions/{execution_id}/content")
async def download_canonical_report(execution_id: str, request: Request):
    tenant_id, runtime = _report_context(request, "reports:read")
    execution = await _report_execution(request, tenant_id, runtime, execution_id)
    content = await runtime.reports.content(tenant_id, execution_id)
    if content is None:
        raise HTTPException(status_code=409, detail=execution["error"] or "Report export is not completed")
    return Response(
        content,
        media_type="text/csv; charset=utf-8" if execution["format"] == "csv" else "application/json",
        headers={
            "Content-Disposition": f'attachment; filename="report-{execution["id"]}.{execution["format"]}"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/reports/schedules")
async def list_canonical_report_schedules(request: Request):
    tenant_id, runtime = _report_context(request, "reports:read")
    return {"schedules": await runtime.reports.list_schedules(tenant_id)}


@router.post("/reports/schedules/{schedule_id}/active")
async def set_canonical_report_schedule_active(schedule_id: str, payload: ReportScheduleActiveRequest, request: Request):
    tenant_id, runtime = _report_context(request, "reports:write")
    _refuse_body_tenant(tenant_id, payload.tenantId)
    schedule = await runtime.reports.set_schedule_active(tenant_id, schedule_id, payload.active)
    if schedule is None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    return {"schedule": schedule}


@router.post("/reports/scheduler/tick")
async def run_due_canonical_reports(request: Request):
    tenant_id, runtime = _report_context(request, "reports:write")
    executions = await runtime.reports.run_due(tenant_id)
    return {"executions": [e for e in executions if _may_read(request, e["type"])]}


@router.post("/reports/{report_id}/execute", status_code=202)
async def execute_canonical_report(report_id: str, payload: ReportExecuteRequest, request: Request):
    """Runs the report now. The execution comes back finished: COMPLETED, or FAILED with its reason."""
    tenant_id, runtime = _report_context(request, "reports:read")
    _refuse_body_tenant(tenant_id, payload.tenantId)
    await _report_definition(request, tenant_id, runtime, report_id)
    try:
        execution = await runtime.reports.run(tenant_id, _actor_id(request), report_id, payload.format)
    except ReportValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if execution is None:
        raise HTTPException(status_code=404, detail="Report not found")
    return {"success": True, "executionId": execution["id"], "execution": execution}


@router.post("/reports/{report_id}/schedule", status_code=201)
async def schedule_canonical_report(report_id: str, payload: ReportScheduleRequest, request: Request):
    tenant_id, runtime = _report_context(request, "reports:write")
    _refuse_body_tenant(tenant_id, payload.tenantId)
    await _report_definition(request, tenant_id, runtime, report_id)
    try:
        schedule = await runtime.reports.schedule(
            tenant_id, _actor_id(request), report_id, payload.cronExpression, payload.format, payload.deliveryMethod)
    except ReportValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if schedule is None:
        raise HTTPException(status_code=404, detail="Report not found")
    return {"success": True, "schedule": schedule}
