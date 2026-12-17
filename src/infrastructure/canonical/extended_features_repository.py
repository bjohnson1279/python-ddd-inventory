"""Canonical PostgreSQL (inventory schema) repository for migration 0004: Extended Feature Stores.

Covers all 10 tables in 0004_extended_feature_stores.sql under forced tenant RLS:
- accounting_periods
- cost_layers (FIFO / LIFO transactional consumption)
- lots & serial_numbers
- kit_components
- suppliers, purchase_orders & purchase_order_lines
- transfers & transfer_lines
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_SCHEMAS = {"public", "pg_catalog", "information_schema"}


class InsufficientCostLayersError(ValueError):
    """Raised when open cost layers cannot satisfy requested consumption quantity."""


class ExtendedEntityNotFoundError(LookupError):
    """Raised when a referenced PO, transfer, or period does not exist in the active tenant."""


def _parse_date(val: date | str) -> date:
    return val if isinstance(val, date) and not isinstance(val, datetime) else date.fromisoformat(str(val))


def _parse_datetime(val: Optional[datetime | str]) -> Optional[datetime]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val
    return datetime.fromisoformat(str(val).replace("Z", "+00:00"))


@dataclass(frozen=True)
class CanonicalAccountingPeriod:
    tenant_id: str
    id: str
    name: str
    start_date: str
    end_date: str
    status: str
    closed_at: Optional[str] = None
    closed_by: Optional[str] = None


@dataclass(frozen=True)
class CanonicalCostLayer:
    tenant_id: str
    id: str
    variant_id: str
    location_id: str
    method: str
    initial_quantity: Decimal
    remaining_quantity: Decimal
    unit_cost_cents: int
    currency: str
    version: int


@dataclass(frozen=True)
class CanonicalCostAllocation:
    layer_id: str
    quantity: Decimal
    unit_cost_cents: int


@dataclass(frozen=True)
class CanonicalCostConsumptionResult:
    consumed_quantity: Decimal
    total_cost_cents: int
    allocations: tuple[CanonicalCostAllocation, ...]


@dataclass(frozen=True)
class CanonicalLot:
    tenant_id: str
    id: str
    variant_id: str
    location_id: str
    lot_number: str
    quantity: Decimal
    status: str


@dataclass(frozen=True)
class CanonicalSerial:
    tenant_id: str
    id: str
    variant_id: str
    location_id: Optional[str]
    lot_id: Optional[str]
    serial_number: str
    status: str
    unit_cost_cents: Optional[int]
    currency: Optional[str]


@dataclass(frozen=True)
class CanonicalKitComponent:
    tenant_id: str
    kit_variant_id: str
    component_variant_id: str
    quantity: Decimal


@dataclass(frozen=True)
class CanonicalSupplier:
    tenant_id: str
    id: str
    code: str
    name: str
    email: Optional[str]
    currency: str
    active: bool


@dataclass(frozen=True)
class CanonicalPurchaseOrderLine:
    id: str
    variant_id: str
    ordered_quantity: Decimal
    received_quantity: Decimal
    unit_cost_cents: int


@dataclass(frozen=True)
class CanonicalPurchaseOrder:
    tenant_id: str
    id: str
    supplier_id: str
    location_id: str
    po_number: str
    status: str
    currency: str
    lines: tuple[CanonicalPurchaseOrderLine, ...]


@dataclass(frozen=True)
class CanonicalTransferLine:
    id: str
    variant_id: str
    quantity: Decimal
    received_quantity: Decimal


@dataclass(frozen=True)
class CanonicalTransfer:
    tenant_id: str
    id: str
    from_location_id: str
    to_location_id: str
    status: str
    lines: tuple[CanonicalTransferLine, ...]


class CanonicalExtendedFeaturesRepository:
    """Explicit ``inventory.*`` repository for migration 0004 extended feature stores."""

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

    # ------------------------------------------------------------------
    # Accounting Periods
    # ------------------------------------------------------------------

    async def create_accounting_period(
        self,
        tenant_id: str,
        period_id: str,
        name: str,
        start_date: date | str,
        end_date: date | str,
    ) -> CanonicalAccountingPeriod:
        sd = _parse_date(start_date)
        ed = _parse_date(end_date)
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('accounting_periods')} "
                        "(tenant_id, id, name, start_date, end_date, status) "
                        "VALUES (:tenant_id, :id, :name, :start_date, :end_date, 'OPEN') "
                        "RETURNING tenant_id, id, name, start_date, end_date, status, closed_at, closed_by"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": period_id,
                        "name": name,
                        "start_date": sd,
                        "end_date": ed,
                    },
                )
                r = res.fetchone()
                return CanonicalAccountingPeriod(
                    tenant_id=str(r.tenant_id),
                    id=str(r.id),
                    name=str(r.name),
                    start_date=str(r.start_date),
                    end_date=str(r.end_date),
                    status=str(r.status),
                    closed_at=str(r.closed_at) if r.closed_at is not None else None,
                    closed_by=str(r.closed_by) if r.closed_by is not None else None,
                )

    async def close_accounting_period(
        self,
        tenant_id: str,
        period_id: str,
        closed_by: str,
    ) -> Optional[CanonicalAccountingPeriod]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"UPDATE {self._tbl('accounting_periods')} "
                        "SET status = 'CLOSED', closed_at = now(), closed_by = :closed_by "
                        "WHERE tenant_id = :tenant_id AND id = :id "
                        "RETURNING tenant_id, id, name, start_date, end_date, status, closed_at, closed_by"
                    ),
                    {"tenant_id": tenant_id, "id": period_id, "closed_by": closed_by},
                )
                r = res.fetchone()
                if r is None:
                    return None
                return CanonicalAccountingPeriod(
                    tenant_id=str(r.tenant_id),
                    id=str(r.id),
                    name=str(r.name),
                    start_date=str(r.start_date),
                    end_date=str(r.end_date),
                    status=str(r.status),
                    closed_at=str(r.closed_at) if r.closed_at is not None else None,
                    closed_by=str(r.closed_by) if r.closed_by is not None else None,
                )

    async def get_accounting_period(
        self,
        tenant_id: str,
        period_id: str,
    ) -> Optional[CanonicalAccountingPeriod]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT tenant_id, id, name, start_date, end_date, status, closed_at, closed_by "
                        f"FROM {self._tbl('accounting_periods')} "
                        "WHERE tenant_id = :tenant_id AND id = :id"
                    ),
                    {"tenant_id": tenant_id, "id": period_id},
                )
                r = res.fetchone()
                if r is None:
                    return None
                return CanonicalAccountingPeriod(
                    tenant_id=str(r.tenant_id),
                    id=str(r.id),
                    name=str(r.name),
                    start_date=str(r.start_date),
                    end_date=str(r.end_date),
                    status=str(r.status),
                    closed_at=str(r.closed_at) if r.closed_at is not None else None,
                    closed_by=str(r.closed_by) if r.closed_by is not None else None,
                )

    # ------------------------------------------------------------------
    # Cost Layers (FIFO / LIFO)
    # ------------------------------------------------------------------

    async def add_cost_layer(
        self,
        tenant_id: str,
        layer_id: str,
        variant_id: str,
        location_id: str,
        quantity: Decimal | int | str,
        unit_cost_cents: int,
        *,
        currency: str = "USD",
        method: str = "FIFO",
        source_movement_id: Optional[str] = None,
    ) -> CanonicalCostLayer:
        qty = Decimal(str(quantity))
        if qty <= 0:
            raise ValueError("cost layer quantity must be > 0")
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('cost_layers')} "
                        "(tenant_id, id, variant_id, location_id, method, initial_quantity, "
                        "remaining_quantity, unit_cost_cents, currency, source_movement_id) "
                        "VALUES (:tenant_id, :id, :variant_id, :location_id, :method, :qty, "
                        ":qty, :unit_cost_cents, :currency, :source_movement_id) "
                        "RETURNING tenant_id, id, variant_id, location_id, method, "
                        "initial_quantity, remaining_quantity, unit_cost_cents, currency, version"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": layer_id,
                        "variant_id": variant_id,
                        "location_id": location_id,
                        "method": method.upper(),
                        "qty": qty,
                        "unit_cost_cents": int(unit_cost_cents),
                        "currency": currency.upper(),
                        "source_movement_id": source_movement_id,
                    },
                )
                r = res.fetchone()
                return CanonicalCostLayer(
                    tenant_id=str(r.tenant_id),
                    id=str(r.id),
                    variant_id=str(r.variant_id),
                    location_id=str(r.location_id),
                    method=str(r.method),
                    initial_quantity=Decimal(str(r.initial_quantity)),
                    remaining_quantity=Decimal(str(r.remaining_quantity)),
                    unit_cost_cents=int(r.unit_cost_cents),
                    currency=str(r.currency),
                    version=int(r.version),
                )

    async def consume_cost_layers(
        self,
        tenant_id: str,
        variant_id: str,
        location_id: str,
        quantity: Decimal | int | str,
        *,
        method: str = "FIFO",
    ) -> CanonicalCostConsumptionResult:
        need = Decimal(str(quantity))
        if need <= 0:
            raise ValueError("consume quantity must be > 0")
        order_dir = "DESC" if method.upper() == "LIFO" else "ASC"
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT id, remaining_quantity, unit_cost_cents "
                        f"FROM {self._tbl('cost_layers')} "
                        "WHERE tenant_id = :tenant_id AND variant_id = :variant_id "
                        "  AND location_id = :location_id AND remaining_quantity > 0 "
                        f"ORDER BY received_at {order_dir}, id {order_dir} "
                        "FOR UPDATE"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "variant_id": variant_id,
                        "location_id": location_id,
                    },
                )
                rows = res.fetchall()
                remaining_to_consume = need
                allocations: list[CanonicalCostAllocation] = []
                total_cost_cents = 0

                for r in rows:
                    if remaining_to_consume <= 0:
                        break
                    avail = Decimal(str(r.remaining_quantity))
                    take = min(avail, remaining_to_consume)
                    new_rem = avail - take
                    await session.execute(
                        text(
                            f"UPDATE {self._tbl('cost_layers')} "
                            "SET remaining_quantity = :new_rem, version = version + 1 "
                            "WHERE tenant_id = :tenant_id AND id = :id"
                        ),
                        {"new_rem": new_rem, "tenant_id": tenant_id, "id": str(r.id)},
                    )
                    unit_cents = int(r.unit_cost_cents)
                    total_cost_cents += int((take * unit_cents).to_integral_value())
                    allocations.append(
                        CanonicalCostAllocation(
                            layer_id=str(r.id),
                            quantity=take,
                            unit_cost_cents=unit_cents,
                        )
                    )
                    remaining_to_consume -= take

                if remaining_to_consume > 0:
                    raise InsufficientCostLayersError(
                        f"Insufficient open cost layers for variant {variant_id} at {location_id}"
                    )

                return CanonicalCostConsumptionResult(
                    consumed_quantity=need,
                    total_cost_cents=total_cost_cents,
                    allocations=tuple(allocations),
                )

    # ------------------------------------------------------------------
    # Lots & Serial Numbers
    # ------------------------------------------------------------------

    async def upsert_lot(
        self,
        tenant_id: str,
        lot_id: str,
        variant_id: str,
        location_id: str,
        lot_number: str,
        quantity: Decimal | int | str,
        *,
        status: str = "ACTIVE",
        manufactured_at: Optional[datetime | str] = None,
        expires_at: Optional[datetime | str] = None,
    ) -> CanonicalLot:
        qty = Decimal(str(quantity))
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('lots')} "
                        "(tenant_id, id, variant_id, location_id, lot_number, quantity, status, manufactured_at, expires_at) "
                        "VALUES (:tenant_id, :id, :variant_id, :location_id, :lot_number, :quantity, :status, :mfg, :exp) "
                        "ON CONFLICT (tenant_id, id) DO UPDATE SET "
                        "quantity = EXCLUDED.quantity, status = EXCLUDED.status "
                        "RETURNING tenant_id, id, variant_id, location_id, lot_number, quantity, status"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": lot_id,
                        "variant_id": variant_id,
                        "location_id": location_id,
                        "lot_number": lot_number,
                        "quantity": qty,
                        "status": status.upper(),
                        "mfg": _parse_datetime(manufactured_at),
                        "exp": _parse_datetime(expires_at),
                    },
                )
                r = res.fetchone()
                return CanonicalLot(
                    tenant_id=str(r.tenant_id),
                    id=str(r.id),
                    variant_id=str(r.variant_id),
                    location_id=str(r.location_id),
                    lot_number=str(r.lot_number),
                    quantity=Decimal(str(r.quantity)),
                    status=str(r.status),
                )

    async def register_serial(
        self,
        tenant_id: str,
        serial_id: str,
        variant_id: str,
        serial_number: str,
        *,
        location_id: Optional[str] = None,
        lot_id: Optional[str] = None,
        status: str = "AVAILABLE",
        unit_cost_cents: Optional[int] = None,
        currency: Optional[str] = None,
    ) -> CanonicalSerial:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('serial_numbers')} "
                        "(tenant_id, id, variant_id, location_id, lot_id, serial_number, status, unit_cost_cents, currency) "
                        "VALUES (:tenant_id, :id, :variant_id, :location_id, :lot_id, :serial_number, :status, :unit_cost_cents, :currency) "
                        "RETURNING tenant_id, id, variant_id, location_id, lot_id, serial_number, status, unit_cost_cents, currency"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": serial_id,
                        "variant_id": variant_id,
                        "location_id": location_id,
                        "lot_id": lot_id,
                        "serial_number": serial_number,
                        "status": status.upper(),
                        "unit_cost_cents": int(unit_cost_cents) if unit_cost_cents is not None else None,
                        "currency": currency.upper() if currency else None,
                    },
                )
                r = res.fetchone()
                return CanonicalSerial(
                    tenant_id=str(r.tenant_id),
                    id=str(r.id),
                    variant_id=str(r.variant_id),
                    location_id=str(r.location_id) if r.location_id is not None else None,
                    lot_id=str(r.lot_id) if r.lot_id is not None else None,
                    serial_number=str(r.serial_number),
                    status=str(r.status),
                    unit_cost_cents=int(r.unit_cost_cents) if r.unit_cost_cents is not None else None,
                    currency=str(r.currency) if r.currency is not None else None,
                )

    async def get_serial_by_number(
        self,
        tenant_id: str,
        serial_number: str,
    ) -> Optional[CanonicalSerial]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT tenant_id, id, variant_id, location_id, lot_id, serial_number, status, unit_cost_cents, currency "
                        f"FROM {self._tbl('serial_numbers')} "
                        "WHERE tenant_id = :tenant_id AND serial_number = :serial_number"
                    ),
                    {"tenant_id": tenant_id, "serial_number": serial_number},
                )
                r = res.fetchone()
                if r is None:
                    return None
                return CanonicalSerial(
                    tenant_id=str(r.tenant_id),
                    id=str(r.id),
                    variant_id=str(r.variant_id),
                    location_id=str(r.location_id) if r.location_id is not None else None,
                    lot_id=str(r.lot_id) if r.lot_id is not None else None,
                    serial_number=str(r.serial_number),
                    status=str(r.status),
                    unit_cost_cents=int(r.unit_cost_cents) if r.unit_cost_cents is not None else None,
                    currency=str(r.currency) if r.currency is not None else None,
                )

    # ------------------------------------------------------------------
    # Kits / Bill of Materials
    # ------------------------------------------------------------------

    async def set_kit_component(
        self,
        tenant_id: str,
        kit_variant_id: str,
        component_variant_id: str,
        quantity: Decimal | int | str,
    ) -> CanonicalKitComponent:
        qty = Decimal(str(quantity))
        if qty <= 0:
            raise ValueError("kit component quantity must be > 0")
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('kit_components')} "
                        "(tenant_id, kit_variant_id, component_variant_id, quantity) "
                        "VALUES (:tenant_id, :kit_variant_id, :component_variant_id, :quantity) "
                        "ON CONFLICT (tenant_id, kit_variant_id, component_variant_id) DO UPDATE "
                        "SET quantity = EXCLUDED.quantity "
                        "RETURNING tenant_id, kit_variant_id, component_variant_id, quantity"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "kit_variant_id": kit_variant_id,
                        "component_variant_id": component_variant_id,
                        "quantity": qty,
                    },
                )
                r = res.fetchone()
                return CanonicalKitComponent(
                    tenant_id=str(r.tenant_id),
                    kit_variant_id=str(r.kit_variant_id),
                    component_variant_id=str(r.component_variant_id),
                    quantity=Decimal(str(r.quantity)),
                )

    async def list_kit_components(
        self,
        tenant_id: str,
        kit_variant_id: str,
    ) -> list[CanonicalKitComponent]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT tenant_id, kit_variant_id, component_variant_id, quantity "
                        f"FROM {self._tbl('kit_components')} "
                        "WHERE tenant_id = :tenant_id AND kit_variant_id = :kit_variant_id "
                        "ORDER BY component_variant_id ASC"
                    ),
                    {"tenant_id": tenant_id, "kit_variant_id": kit_variant_id},
                )
                return [
                    CanonicalKitComponent(
                        tenant_id=str(r.tenant_id),
                        kit_variant_id=str(r.kit_variant_id),
                        component_variant_id=str(r.component_variant_id),
                        quantity=Decimal(str(r.quantity)),
                    )
                    for r in res.fetchall()
                ]

    # ------------------------------------------------------------------
    # Procurement (Suppliers & Purchase Orders)
    # ------------------------------------------------------------------

    async def upsert_supplier(
        self,
        tenant_id: str,
        supplier_id: str,
        code: str,
        name: str,
        *,
        email: Optional[str] = None,
        currency: str = "USD",
        active: bool = True,
    ) -> CanonicalSupplier:
        norm_email = email.strip().lower() if email and email.strip() else None
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('suppliers')} "
                        "(tenant_id, id, code, name, email, currency, active) "
                        "VALUES (:tenant_id, :id, :code, :name, :email, :currency, :active) "
                        "ON CONFLICT (tenant_id, id) DO UPDATE SET "
                        "code = EXCLUDED.code, name = EXCLUDED.name, email = EXCLUDED.email, "
                        "currency = EXCLUDED.currency, active = EXCLUDED.active "
                        "RETURNING tenant_id, id, code, name, email, currency, active"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": supplier_id,
                        "code": code,
                        "name": name,
                        "email": norm_email,
                        "currency": currency.upper(),
                        "active": bool(active),
                    },
                )
                r = res.fetchone()
                return CanonicalSupplier(
                    tenant_id=str(r.tenant_id),
                    id=str(r.id),
                    code=str(r.code),
                    name=str(r.name),
                    email=str(r.email) if r.email is not None else None,
                    currency=str(r.currency),
                    active=bool(r.active),
                )

    async def create_purchase_order(
        self,
        tenant_id: str,
        po_id: str,
        supplier_id: str,
        location_id: str,
        po_number: str,
        currency: str,
        lines: list[dict[str, Any]],
        *,
        status: str = "SUBMITTED",
    ) -> CanonicalPurchaseOrder:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('purchase_orders')} "
                        "(tenant_id, id, supplier_id, location_id, po_number, status, currency) "
                        "VALUES (:tenant_id, :id, :supplier_id, :location_id, :po_number, :status, :currency)"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": po_id,
                        "supplier_id": supplier_id,
                        "location_id": location_id,
                        "po_number": po_number,
                        "status": status.upper(),
                        "currency": currency.upper(),
                    },
                )
                created_lines: list[CanonicalPurchaseOrderLine] = []
                for ln in lines:
                    lid = str(ln.get("id") or uuid.uuid4())
                    vid = str(ln.get("variant_id") or ln.get("variantId"))
                    oqty = Decimal(str(ln.get("ordered_quantity") or ln.get("orderedQuantity")))
                    ucents = int(ln.get("unit_cost_cents") if "unit_cost_cents" in ln else ln.get("unitCostCents", 0))
                    await session.execute(
                        text(
                            f"INSERT INTO {self._tbl('purchase_order_lines')} "
                            "(tenant_id, id, purchase_order_id, variant_id, ordered_quantity, received_quantity, unit_cost_cents) "
                            "VALUES (:tenant_id, :id, :po_id, :variant_id, :ordered_qty, 0, :unit_cost_cents)"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "id": lid,
                            "po_id": po_id,
                            "variant_id": vid,
                            "ordered_qty": oqty,
                            "unit_cost_cents": ucents,
                        },
                    )
                    created_lines.append(
                        CanonicalPurchaseOrderLine(
                            id=lid,
                            variant_id=vid,
                            ordered_quantity=oqty,
                            received_quantity=Decimal("0"),
                            unit_cost_cents=ucents,
                        )
                    )
                return CanonicalPurchaseOrder(
                    tenant_id=tenant_id,
                    id=po_id,
                    supplier_id=supplier_id,
                    location_id=location_id,
                    po_number=po_number,
                    status=status.upper(),
                    currency=currency.upper(),
                    lines=tuple(created_lines),
                )

    async def receive_purchase_order_line(
        self,
        tenant_id: str,
        po_id: str,
        variant_id: str,
        receive_quantity: Decimal | int | str,
    ) -> CanonicalPurchaseOrder:
        delta = Decimal(str(receive_quantity))
        if delta <= 0:
            raise ValueError("receive_quantity must be > 0")
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                upd = await session.execute(
                    text(
                        f"UPDATE {self._tbl('purchase_order_lines')} "
                        "SET received_quantity = received_quantity + :delta "
                        "WHERE tenant_id = :tenant_id AND purchase_order_id = :po_id AND variant_id = :variant_id"
                    ),
                    {"delta": delta, "tenant_id": tenant_id, "po_id": po_id, "variant_id": variant_id},
                )
                if (upd.rowcount or 0) == 0:
                    raise ExtendedEntityNotFoundError(f"PO line not found: {po_id}/{variant_id}")

                lines_res = await session.execute(
                    text(
                        f"SELECT id, variant_id, ordered_quantity, received_quantity, unit_cost_cents "
                        f"FROM {self._tbl('purchase_order_lines')} "
                        "WHERE tenant_id = :tenant_id AND purchase_order_id = :po_id "
                        "ORDER BY variant_id ASC"
                    ),
                    {"tenant_id": tenant_id, "po_id": po_id},
                )
                lrows = lines_res.fetchall()
                all_done = all(Decimal(str(r.received_quantity)) >= Decimal(str(r.ordered_quantity)) for r in lrows)
                new_status = "RECEIVED" if all_done else "PARTIALLY_RECEIVED"
                po_res = await session.execute(
                    text(
                        f"UPDATE {self._tbl('purchase_orders')} SET status = :status "
                        "WHERE tenant_id = :tenant_id AND id = :po_id "
                        "RETURNING tenant_id, id, supplier_id, location_id, po_number, status, currency"
                    ),
                    {"status": new_status, "tenant_id": tenant_id, "po_id": po_id},
                )
                p = po_res.fetchone()
                return CanonicalPurchaseOrder(
                    tenant_id=str(p.tenant_id),
                    id=str(p.id),
                    supplier_id=str(p.supplier_id),
                    location_id=str(p.location_id),
                    po_number=str(p.po_number),
                    status=str(p.status),
                    currency=str(p.currency),
                    lines=tuple(
                        CanonicalPurchaseOrderLine(
                            id=str(r.id),
                            variant_id=str(r.variant_id),
                            ordered_quantity=Decimal(str(r.ordered_quantity)),
                            received_quantity=Decimal(str(r.received_quantity)),
                            unit_cost_cents=int(r.unit_cost_cents),
                        )
                        for r in lrows
                    ),
                )

    async def get_purchase_order(
        self,
        tenant_id: str,
        po_id: str,
    ) -> Optional[CanonicalPurchaseOrder]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                po_res = await session.execute(
                    text(
                        f"SELECT tenant_id, id, supplier_id, location_id, po_number, status, currency "
                        f"FROM {self._tbl('purchase_orders')} "
                        "WHERE tenant_id = :tenant_id AND id = :po_id"
                    ),
                    {"tenant_id": tenant_id, "po_id": po_id},
                )
                p = po_res.fetchone()
                if p is None:
                    return None
                lines_res = await session.execute(
                    text(
                        f"SELECT id, variant_id, ordered_quantity, received_quantity, unit_cost_cents "
                        f"FROM {self._tbl('purchase_order_lines')} "
                        "WHERE tenant_id = :tenant_id AND purchase_order_id = :po_id "
                        "ORDER BY variant_id ASC"
                    ),
                    {"tenant_id": tenant_id, "po_id": po_id},
                )
                return CanonicalPurchaseOrder(
                    tenant_id=str(p.tenant_id),
                    id=str(p.id),
                    supplier_id=str(p.supplier_id),
                    location_id=str(p.location_id),
                    po_number=str(p.po_number),
                    status=str(p.status),
                    currency=str(p.currency),
                    lines=tuple(
                        CanonicalPurchaseOrderLine(
                            id=str(r.id),
                            variant_id=str(r.variant_id),
                            ordered_quantity=Decimal(str(r.ordered_quantity)),
                            received_quantity=Decimal(str(r.received_quantity)),
                            unit_cost_cents=int(r.unit_cost_cents),
                        )
                        for r in lines_res.fetchall()
                    ),
                )

    # ------------------------------------------------------------------
    # Stock Transfers
    # ------------------------------------------------------------------

    async def create_transfer(
        self,
        tenant_id: str,
        transfer_id: str,
        from_location_id: str,
        to_location_id: str,
        lines: list[dict[str, Any]],
        *,
        status: str = "IN_TRANSIT",
    ) -> CanonicalTransfer:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                st = status.upper()
                shipped_expr = "now()" if st == "IN_TRANSIT" else "NULL"
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('transfers')} "
                        "(tenant_id, id, from_location_id, to_location_id, status, shipped_at) "
                        f"VALUES (:tenant_id, :id, :from_loc, :to_loc, :status, {shipped_expr})"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": transfer_id,
                        "from_loc": from_location_id,
                        "to_loc": to_location_id,
                        "status": st,
                    },
                )
                created_lines: list[CanonicalTransferLine] = []
                for ln in lines:
                    lid = str(ln.get("id") or uuid.uuid4())
                    vid = str(ln.get("variant_id") or ln.get("variantId"))
                    qty = Decimal(str(ln.get("quantity")))
                    await session.execute(
                        text(
                            f"INSERT INTO {self._tbl('transfer_lines')} "
                            "(tenant_id, id, transfer_id, variant_id, quantity, received_quantity) "
                            "VALUES (:tenant_id, :id, :transfer_id, :variant_id, :quantity, 0)"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "id": lid,
                            "transfer_id": transfer_id,
                            "variant_id": vid,
                            "quantity": qty,
                        },
                    )
                    created_lines.append(
                        CanonicalTransferLine(
                            id=lid,
                            variant_id=vid,
                            quantity=qty,
                            received_quantity=Decimal("0"),
                        )
                    )
                return CanonicalTransfer(
                    tenant_id=tenant_id,
                    id=transfer_id,
                    from_location_id=from_location_id,
                    to_location_id=to_location_id,
                    status=st,
                    lines=tuple(created_lines),
                )

    async def receive_transfer_line(
        self,
        tenant_id: str,
        transfer_id: str,
        variant_id: str,
        receive_quantity: Decimal | int | str,
    ) -> CanonicalTransfer:
        delta = Decimal(str(receive_quantity))
        if delta <= 0:
            raise ValueError("receive_quantity must be > 0")
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                upd = await session.execute(
                    text(
                        f"UPDATE {self._tbl('transfer_lines')} "
                        "SET received_quantity = received_quantity + :delta "
                        "WHERE tenant_id = :tenant_id AND transfer_id = :transfer_id AND variant_id = :variant_id"
                    ),
                    {"delta": delta, "tenant_id": tenant_id, "transfer_id": transfer_id, "variant_id": variant_id},
                )
                if (upd.rowcount or 0) == 0:
                    raise ExtendedEntityNotFoundError(f"Transfer line not found: {transfer_id}/{variant_id}")

                lines_res = await session.execute(
                    text(
                        f"SELECT id, variant_id, quantity, received_quantity "
                        f"FROM {self._tbl('transfer_lines')} "
                        "WHERE tenant_id = :tenant_id AND transfer_id = :transfer_id "
                        "ORDER BY variant_id ASC"
                    ),
                    {"tenant_id": tenant_id, "transfer_id": transfer_id},
                )
                lrows = lines_res.fetchall()
                all_done = all(Decimal(str(r.received_quantity)) >= Decimal(str(r.quantity)) for r in lrows)
                if all_done:
                    t_res = await session.execute(
                        text(
                            f"UPDATE {self._tbl('transfers')} "
                            "SET status = 'RECEIVED', received_at = now() "
                            "WHERE tenant_id = :tenant_id AND id = :transfer_id "
                            "RETURNING tenant_id, id, from_location_id, to_location_id, status"
                        ),
                        {"tenant_id": tenant_id, "transfer_id": transfer_id},
                    )
                else:
                    t_res = await session.execute(
                        text(
                            f"SELECT tenant_id, id, from_location_id, to_location_id, status "
                            f"FROM {self._tbl('transfers')} "
                            "WHERE tenant_id = :tenant_id AND id = :transfer_id"
                        ),
                        {"tenant_id": tenant_id, "transfer_id": transfer_id},
                    )
                t = t_res.fetchone()
                return CanonicalTransfer(
                    tenant_id=str(t.tenant_id),
                    id=str(t.id),
                    from_location_id=str(t.from_location_id),
                    to_location_id=str(t.to_location_id),
                    status=str(t.status),
                    lines=tuple(
                        CanonicalTransferLine(
                            id=str(r.id),
                            variant_id=str(r.variant_id),
                            quantity=Decimal(str(r.quantity)),
                            received_quantity=Decimal(str(r.received_quantity)),
                        )
                        for r in lrows
                    ),
                )

    async def get_transfer(
        self,
        tenant_id: str,
        transfer_id: str,
    ) -> Optional[CanonicalTransfer]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                t_res = await session.execute(
                    text(
                        f"SELECT tenant_id, id, from_location_id, to_location_id, status "
                        f"FROM {self._tbl('transfers')} "
                        "WHERE tenant_id = :tenant_id AND id = :transfer_id"
                    ),
                    {"tenant_id": tenant_id, "transfer_id": transfer_id},
                )
                t = t_res.fetchone()
                if t is None:
                    return None
                lines_res = await session.execute(
                    text(
                        f"SELECT id, variant_id, quantity, received_quantity "
                        f"FROM {self._tbl('transfer_lines')} "
                        "WHERE tenant_id = :tenant_id AND transfer_id = :transfer_id "
                        "ORDER BY variant_id ASC"
                    ),
                    {"tenant_id": tenant_id, "transfer_id": transfer_id},
                )
                return CanonicalTransfer(
                    tenant_id=str(t.tenant_id),
                    id=str(t.id),
                    from_location_id=str(t.from_location_id),
                    to_location_id=str(t.to_location_id),
                    status=str(t.status),
                    lines=tuple(
                        CanonicalTransferLine(
                            id=str(r.id),
                            variant_id=str(r.variant_id),
                            quantity=Decimal(str(r.quantity)),
                            received_quantity=Decimal(str(r.received_quantity)),
                        )
                        for r in lines_res.fetchall()
                    ),
                )
