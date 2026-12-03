"""Canonical PostgreSQL (inventory schema) repository for Slice 1: Identity/Catalog & Stock.

Explicitly qualifies all table references with the configured canonical schema
(default: ``inventory``) and sets ``inventory.tenant_id`` locally inside every
transaction so PostgreSQL forced Row-Level Security (RLS) is always honored.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class CanonicalStorageError(Exception):
    """Base error for canonical PostgreSQL repository operations."""


class OptimisticConcurrencyError(CanonicalStorageError):
    """Raised when compare-and-swap on ``stock.version`` fails."""


class InsufficientStockError(CanonicalStorageError):
    """Raised when dispatch would drop available stock below zero."""


@dataclass(frozen=True)
class CanonicalStockRecord:
    tenant_id: str
    variant_id: str
    sku: str
    location_id: str
    quantity: Decimal
    allocated: Decimal
    in_transit: Decimal
    version: int


class CanonicalCatalogStockRepository:
    """Explicit ``inventory.*`` repository for Catalog & Stock (migrations 0001–0003)."""

    def __init__(self, engine: AsyncEngine, schema: str = "inventory") -> None:
        if not _SCHEMA_RE.match(schema) or schema in ("public", "pg_catalog", "information_schema"):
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

    async def ensure_tenant_and_location(
        self,
        tenant_id: str,
        tenant_name: str,
        location_id: str,
        location_name: str,
    ) -> None:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('tenants')} (id, name) "
                        "VALUES (:id, :name) ON CONFLICT (id) DO NOTHING"
                    ),
                    {"id": tenant_id, "name": tenant_name},
                )
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('locations')} (tenant_id, id, name) "
                        "VALUES (:tenant_id, :id, :name) ON CONFLICT (tenant_id, id) DO NOTHING"
                    ),
                    {"tenant_id": tenant_id, "id": location_id, "name": location_name},
                )

    async def upsert_product_and_variant(
        self,
        tenant_id: str,
        product_id: str,
        product_name: str,
        variant_id: str,
        sku: str,
        variant_name: str,
        price_cents: int,
        currency: str = "USD",
        base_unit: str = "each",
        description: Optional[str] = None,
    ) -> None:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('products')} (tenant_id, id, name, description) "
                        "VALUES (:tenant_id, :id, :name, :description) "
                        "ON CONFLICT (tenant_id, id) DO UPDATE SET "
                        "name = EXCLUDED.name, description = EXCLUDED.description"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": product_id,
                        "name": product_name,
                        "description": description,
                    },
                )
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('variants')} "
                        "(tenant_id, id, product_id, sku, name, base_unit, price_cents, currency) "
                        "VALUES (:tenant_id, :id, :product_id, :sku, :name, :base_unit, :price_cents, :currency) "
                        "ON CONFLICT (tenant_id, id) DO UPDATE SET "
                        "sku = EXCLUDED.sku, name = EXCLUDED.name, base_unit = EXCLUDED.base_unit, "
                        "price_cents = EXCLUDED.price_cents, currency = EXCLUDED.currency"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": variant_id,
                        "product_id": product_id,
                        "sku": sku,
                        "name": variant_name,
                        "base_unit": base_unit,
                        "price_cents": int(price_cents),
                        "currency": currency.upper(),
                    },
                )

    async def assign_barcode(
        self,
        tenant_id: str,
        value: str,
        variant_id: str,
        is_primary: bool = False,
    ) -> None:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                if is_primary:
                    await session.execute(
                        text(
                            f"UPDATE {self._tbl('barcodes')} SET is_primary = false "
                            "WHERE tenant_id = :tenant_id AND variant_id = :variant_id AND is_primary = true"
                        ),
                        {"tenant_id": tenant_id, "variant_id": variant_id},
                    )
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('barcodes')} (tenant_id, value, variant_id, is_primary) "
                        "VALUES (:tenant_id, :value, :variant_id, :is_primary) "
                        "ON CONFLICT (tenant_id, value) DO UPDATE SET "
                        "variant_id = EXCLUDED.variant_id, is_primary = EXCLUDED.is_primary"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "value": value,
                        "variant_id": variant_id,
                        "is_primary": bool(is_primary),
                    },
                )

    async def get_stock_by_sku(
        self, tenant_id: str, sku: str, location_id: str
    ) -> Optional[CanonicalStockRecord]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT s.tenant_id, s.variant_id, v.sku, s.location_id, "
                        "s.quantity, s.allocated, s.in_transit, s.version "
                        f"FROM {self._tbl('stock')} s "
                        f"JOIN {self._tbl('variants')} v "
                        "  ON s.tenant_id = v.tenant_id AND s.variant_id = v.id "
                        "WHERE s.tenant_id = :tenant_id AND v.sku = :sku AND s.location_id = :location_id"
                    ),
                    {"tenant_id": tenant_id, "sku": sku, "location_id": location_id},
                )
                row = res.mappings().first()
                if not row:
                    return None
                return CanonicalStockRecord(
                    tenant_id=row["tenant_id"],
                    variant_id=row["variant_id"],
                    sku=row["sku"],
                    location_id=row["location_id"],
                    quantity=Decimal(str(row["quantity"])),
                    allocated=Decimal(str(row["allocated"])),
                    in_transit=Decimal(str(row["in_transit"])),
                    version=int(row["version"]),
                )

    async def receive_stock(
        self,
        tenant_id: str,
        variant_id: str,
        location_id: str,
        quantity: Decimal | int | str,
        mutation_id: str,
        reason: str = "receive",
        expected_version: Optional[int] = None,
    ) -> CanonicalStockRecord:
        qty = Decimal(str(quantity))
        if qty <= 0:
            raise ValueError("receive quantity must be positive")

        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)

                existing_mv = await session.execute(
                    text(
                        f"SELECT id FROM {self._tbl('stock_movements')} "
                        "WHERE tenant_id = :tenant_id AND mutation_id = :mutation_id"
                    ),
                    {"tenant_id": tenant_id, "mutation_id": mutation_id},
                )
                if existing_mv.first() is not None:
                    return await self._load_stock_in_tx(session, tenant_id, variant_id, location_id)

                cur = await session.execute(
                    text(
                        f"SELECT quantity, allocated, in_transit, version FROM {self._tbl('stock')} "
                        "WHERE tenant_id = :tenant_id AND variant_id = :variant_id AND location_id = :location_id "
                        "FOR UPDATE"
                    ),
                    {"tenant_id": tenant_id, "variant_id": variant_id, "location_id": location_id},
                )
                row = cur.mappings().first()

                if row is None:
                    if expected_version is not None and expected_version != 0:
                        raise OptimisticConcurrencyError(
                            f"Expected version {expected_version}, but stock row does not exist"
                        )
                    await session.execute(
                        text(
                            f"INSERT INTO {self._tbl('stock')} "
                            "(tenant_id, variant_id, location_id, quantity, allocated, in_transit, version) "
                            "VALUES (:tenant_id, :variant_id, :location_id, :qty, 0, 0, 1)"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "variant_id": variant_id,
                            "location_id": location_id,
                            "qty": qty,
                        },
                    )
                else:
                    if expected_version is not None and int(row["version"]) != expected_version:
                        raise OptimisticConcurrencyError(
                            f"Version mismatch: expected {expected_version}, actual {row['version']}"
                        )
                    await session.execute(
                        text(
                            f"UPDATE {self._tbl('stock')} "
                            "SET quantity = quantity + :qty, version = version + 1 "
                            "WHERE tenant_id = :tenant_id AND variant_id = :variant_id "
                            "AND location_id = :location_id AND version = :version"
                        ),
                        {
                            "qty": qty,
                            "tenant_id": tenant_id,
                            "variant_id": variant_id,
                            "location_id": location_id,
                            "version": int(row["version"]),
                        },
                    )

                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('stock_movements')} "
                        "(tenant_id, id, mutation_id, variant_id, location_id, quantity_delta, reason) "
                        "VALUES (:tenant_id, :id, :mutation_id, :variant_id, :location_id, :delta, :reason)"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": str(uuid.uuid4()),
                        "mutation_id": mutation_id,
                        "variant_id": variant_id,
                        "location_id": location_id,
                        "delta": qty,
                        "reason": reason,
                    },
                )
                return await self._load_stock_in_tx(session, tenant_id, variant_id, location_id)

    async def dispatch_stock(
        self,
        tenant_id: str,
        variant_id: str,
        location_id: str,
        quantity: Decimal | int | str,
        mutation_id: str,
        reason: str = "dispatch",
        expected_version: Optional[int] = None,
    ) -> CanonicalStockRecord:
        qty = Decimal(str(quantity))
        if qty <= 0:
            raise ValueError("dispatch quantity must be positive")

        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)

                existing_mv = await session.execute(
                    text(
                        f"SELECT id FROM {self._tbl('stock_movements')} "
                        "WHERE tenant_id = :tenant_id AND mutation_id = :mutation_id"
                    ),
                    {"tenant_id": tenant_id, "mutation_id": mutation_id},
                )
                if existing_mv.first() is not None:
                    return await self._load_stock_in_tx(session, tenant_id, variant_id, location_id)

                cur = await session.execute(
                    text(
                        f"SELECT quantity, allocated, in_transit, version FROM {self._tbl('stock')} "
                        "WHERE tenant_id = :tenant_id AND variant_id = :variant_id AND location_id = :location_id "
                        "FOR UPDATE"
                    ),
                    {"tenant_id": tenant_id, "variant_id": variant_id, "location_id": location_id},
                )
                row = cur.mappings().first()
                if row is None:
                    raise InsufficientStockError("No stock record found for variant/location")

                if expected_version is not None and int(row["version"]) != expected_version:
                    raise OptimisticConcurrencyError(
                        f"Version mismatch: expected {expected_version}, actual {row['version']}"
                    )

                available = Decimal(str(row["quantity"])) - Decimal(str(row["allocated"]))
                if available < qty:
                    raise InsufficientStockError(
                        f"Insufficient available stock: requested {qty}, available {available}"
                    )

                await session.execute(
                    text(
                        f"UPDATE {self._tbl('stock')} "
                        "SET quantity = quantity - :qty, version = version + 1 "
                        "WHERE tenant_id = :tenant_id AND variant_id = :variant_id "
                        "AND location_id = :location_id AND version = :version"
                    ),
                    {
                        "qty": qty,
                        "tenant_id": tenant_id,
                        "variant_id": variant_id,
                        "location_id": location_id,
                        "version": int(row["version"]),
                    },
                )

                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('stock_movements')} "
                        "(tenant_id, id, mutation_id, variant_id, location_id, quantity_delta, reason) "
                        "VALUES (:tenant_id, :id, :mutation_id, :variant_id, :location_id, :delta, :reason)"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": str(uuid.uuid4()),
                        "mutation_id": mutation_id,
                        "variant_id": variant_id,
                        "location_id": location_id,
                        "delta": -qty,
                        "reason": reason,
                    },
                )
                return await self._load_stock_in_tx(session, tenant_id, variant_id, location_id)

    async def list_movements(
        self,
        tenant_id: str,
        variant_id: str,
        location_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                sql = (
                    f"SELECT id, mutation_id, variant_id, location_id, quantity_delta, reason, occurred_at "
                    f"FROM {self._tbl('stock_movements')} "
                    "WHERE tenant_id = :tenant_id AND variant_id = :variant_id"
                )
                params: dict[str, Any] = {"tenant_id": tenant_id, "variant_id": variant_id}
                if location_id is not None:
                    sql += " AND location_id = :location_id"
                    params["location_id"] = location_id
                sql += " ORDER BY occurred_at ASC, id ASC"
                res = await session.execute(text(sql), params)
                return [
                    {
                        "id": r["id"],
                        "mutation_id": r["mutation_id"],
                        "variant_id": r["variant_id"],
                        "location_id": r["location_id"],
                        "quantity_delta": Decimal(str(r["quantity_delta"])),
                        "reason": r["reason"],
                        "occurred_at": r["occurred_at"],
                    }
                    for r in res.mappings().all()
                ]

    async def _load_stock_in_tx(
        self,
        session: AsyncSession,
        tenant_id: str,
        variant_id: str,
        location_id: str,
    ) -> CanonicalStockRecord:
        res = await session.execute(
            text(
                f"SELECT s.tenant_id, s.variant_id, v.sku, s.location_id, "
                "s.quantity, s.allocated, s.in_transit, s.version "
                f"FROM {self._tbl('stock')} s "
                f"JOIN {self._tbl('variants')} v "
                "  ON s.tenant_id = v.tenant_id AND s.variant_id = v.id "
                "WHERE s.tenant_id = :tenant_id AND s.variant_id = :variant_id AND s.location_id = :location_id"
            ),
            {"tenant_id": tenant_id, "variant_id": variant_id, "location_id": location_id},
        )
        row = res.mappings().one()
        return CanonicalStockRecord(
            tenant_id=row["tenant_id"],
            variant_id=row["variant_id"],
            sku=row["sku"],
            location_id=row["location_id"],
            quantity=Decimal(str(row["quantity"])),
            allocated=Decimal(str(row["allocated"])),
            in_transit=Decimal(str(row["in_transit"])),
            version=int(row["version"]),
        )
