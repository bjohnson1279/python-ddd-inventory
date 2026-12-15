"""Canonical PostgreSQL (inventory schema) repository for Slice 1: Identity/Catalog & Stock.

Explicitly qualifies all table references with the configured canonical schema
(default: ``inventory``) and sets ``inventory.tenant_id`` locally inside every
transaction so PostgreSQL forced Row-Level Security (RLS) is always honored.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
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


class IdempotencyKeyReuseError(CanonicalStorageError):
    """Raised when a key was already used for a different stock mutation (HTTP 422)."""


class InvalidIdempotencyKeyError(CanonicalStorageError):
    """Raised for a missing, blank or over-long idempotency key (HTTP 400)."""


IDEMPOTENCY_KEY_MAX_LENGTH = 100
_MICRO = Decimal("0.000001")


def normalize_idempotency_key(raw: Any) -> str:
    """Trims a caller's idempotency key and refuses one that is missing, blank or too long."""
    key = raw.strip() if isinstance(raw, str) else ""
    if not key:
        raise InvalidIdempotencyKeyError(
            "An Idempotency-Key header (or mutationId) is required for stock mutations"
        )
    if len(key) > IDEMPOTENCY_KEY_MAX_LENGTH:
        raise InvalidIdempotencyKeyError(
            f"Idempotency key must be at most {IDEMPOTENCY_KEY_MAX_LENGTH} characters"
        )
    return key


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


@dataclass(frozen=True)
class CanonicalStockMutation(CanonicalStockRecord):
    """The stock row a mutation produced. On a replay, quantity and version are those the
    original call returned; allocated and in_transit are current."""

    mutation_id: str
    replayed: bool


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
    ) -> CanonicalStockMutation:
        """Receives stock under an idempotency key (``mutation_id``).

        The first call applies the change and records the resulting quantity and version on its
        movement. A retry with the same key returns that recorded outcome with ``replayed=True``
        and changes nothing; a key already used for a different variant, location or quantity
        raises :class:`IdempotencyKeyReuseError`.
        """
        return await self._apply_movement("receive", tenant_id, variant_id, location_id, quantity,
                                          mutation_id, reason, expected_version)

    async def dispatch_stock(
        self,
        tenant_id: str,
        variant_id: str,
        location_id: str,
        quantity: Decimal | int | str,
        mutation_id: str,
        reason: str = "dispatch",
        expected_version: Optional[int] = None,
    ) -> CanonicalStockMutation:
        """Dispatches stock under an idempotency key; see :meth:`receive_stock`."""
        return await self._apply_movement("dispatch", tenant_id, variant_id, location_id, quantity,
                                          mutation_id, reason, expected_version)

    async def find_variant_by_barcode(self, tenant_id: str, value: str) -> Optional[tuple[str, str]]:
        """Returns ``(variant_id, sku)`` for a barcode registered in the tenant, else None."""
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT b.variant_id, v.sku FROM {self._tbl('barcodes')} b "
                        f"JOIN {self._tbl('variants')} v ON v.tenant_id = b.tenant_id AND v.id = b.variant_id "
                        "WHERE b.tenant_id = :tenant_id AND b.value = :value"
                    ),
                    {"tenant_id": tenant_id, "value": value},
                )
                row = res.mappings().first()
                return (row["variant_id"], row["sku"]) if row else None

    async def _apply_movement(
        self,
        direction: str,
        tenant_id: str,
        variant_id: str,
        location_id: str,
        quantity: Decimal | int | str,
        mutation_id: str,
        reason: str,
        expected_version: Optional[int],
    ) -> CanonicalStockMutation:
        key = normalize_idempotency_key(mutation_id)
        try:
            qty = Decimal(str(quantity))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"{direction} quantity must be positive") from exc
        if not qty.is_finite() or qty <= 0:
            raise ValueError(f"{direction} quantity must be positive")
        delta = qty if direction == "receive" else -qty

        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                # Serializes every request that carries this key, so a retry racing its original
                # waits for it and then replays instead of failing on the unique key.
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                    {"lock_key": f"stock-mutation:{tenant_id}:{key}"},
                )
                prior = (await session.execute(
                    text(
                        "SELECT variant_id, location_id, quantity_delta, quantity_after, version_after "
                        f"FROM {self._tbl('stock_movements')} "
                        "WHERE tenant_id = :tenant_id AND mutation_id = :mutation_id"
                    ),
                    {"tenant_id": tenant_id, "mutation_id": key},
                )).mappings().first()
                if prior is not None:
                    return await self._replay(session, tenant_id, variant_id, location_id, key, delta, prior)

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
                    if direction == "dispatch":
                        raise InsufficientStockError("No stock record found for variant/location")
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
                        {"tenant_id": tenant_id, "variant_id": variant_id, "location_id": location_id, "qty": qty},
                    )
                else:
                    if expected_version is not None and int(row["version"]) != expected_version:
                        raise OptimisticConcurrencyError(
                            f"Version mismatch: expected {expected_version}, actual {row['version']}"
                        )
                    if direction == "dispatch":
                        available = Decimal(str(row["quantity"])) - Decimal(str(row["allocated"]))
                        if available < qty:
                            raise InsufficientStockError(
                                f"Insufficient available stock: requested {qty}, available {available}"
                            )
                    await session.execute(
                        text(
                            f"UPDATE {self._tbl('stock')} "
                            "SET quantity = quantity + :delta, version = version + 1 "
                            "WHERE tenant_id = :tenant_id AND variant_id = :variant_id "
                            "AND location_id = :location_id AND version = :version"
                        ),
                        {
                            "delta": delta,
                            "tenant_id": tenant_id,
                            "variant_id": variant_id,
                            "location_id": location_id,
                            "version": int(row["version"]),
                        },
                    )

                after = await self._load_stock_in_tx(session, tenant_id, variant_id, location_id)
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('stock_movements')} "
                        "(tenant_id, id, mutation_id, variant_id, location_id, quantity_delta, reason, "
                        "quantity_after, version_after) "
                        "VALUES (:tenant_id, :id, :mutation_id, :variant_id, :location_id, :delta, :reason, "
                        ":quantity_after, :version_after)"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": str(uuid.uuid4()),
                        "mutation_id": key,
                        "variant_id": variant_id,
                        "location_id": location_id,
                        "delta": delta,
                        "reason": reason,
                        "quantity_after": after.quantity,
                        "version_after": after.version,
                    },
                )
                return CanonicalStockMutation(**asdict(after), mutation_id=key, replayed=False)

    async def _replay(self, session, tenant_id, variant_id, location_id, key, delta, prior) -> CanonicalStockMutation:
        same_request = (
            prior["variant_id"] == variant_id
            and prior["location_id"] == location_id
            and Decimal(str(prior["quantity_delta"])).quantize(_MICRO) == delta.quantize(_MICRO)
        )
        if not same_request:
            raise IdempotencyKeyReuseError(
                f"Idempotency key {key} was already used for a different stock mutation"
            )
        current = await self._load_stock_in_tx(session, tenant_id, variant_id, location_id)
        fields = asdict(current)
        if prior["quantity_after"] is not None:
            fields["quantity"] = Decimal(str(prior["quantity_after"]))
            fields["version"] = int(prior["version_after"])
        # A movement recorded before migration 0007 has no outcome: the current row is returned.
        return CanonicalStockMutation(**fields, mutation_id=key, replayed=True)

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
