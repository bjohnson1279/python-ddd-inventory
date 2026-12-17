"""Canonical PostgreSQL (inventory schema) repository for migration 0005: cycle counts.

Covers ``cycle_counts`` and ``cycle_count_lines`` under forced tenant RLS. Every call runs in
one transaction with ``inventory.tenant_id`` set locally, so RLS scopes reads and rejects writes
for any other tenant. The tenant always comes from the caller's authenticated identity; nothing
here accepts a tenant from request input.

Submitting a count reconciles stock to the counted quantity: the count header, stock rows,
stock movements and count lines commit or roll back together.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_SCHEMAS = {"public", "pg_catalog", "information_schema"}
_ABC_CLASSES = {"A", "B", "C"}
_COLUMNS = (
    "tenant_id, id, name, status, abc_class, zone, location_id, is_blind, created_by, "
    "created_at, completed_at, version"
)


class CycleCountNotFoundError(LookupError):
    """The count, or a SKU it names, does not exist for the authenticated tenant (HTTP 404)."""


class CycleCountStateError(RuntimeError):
    """The count is not PENDING, or a counted quantity is below allocated stock (HTTP 409)."""


class CycleCountValidationError(ValueError):
    """Request input is invalid (HTTP 400)."""


@dataclass(frozen=True)
class CanonicalCycleCount:
    id: str
    tenant_id: str
    name: str
    status: str
    abc_class: str
    zone: Optional[str]
    location_id: Optional[str]
    is_blind_count: bool
    created_by: Optional[str]
    created_at: str
    completed_at: Optional[str]
    version: int


@dataclass(frozen=True)
class CanonicalCycleCountLine:
    sku: str
    variant_id: str
    location_id: str
    previous_quantity: Decimal
    counted_quantity: Decimal
    stock_movement_id: Optional[str]


@dataclass(frozen=True)
class _Line:
    sku: str
    counted: Decimal
    location_id: Optional[str]


def _iso(val: Any) -> Optional[str]:
    if val is None:
        return None
    return val.isoformat() if isinstance(val, datetime) else str(val)


def _to_decimal(val: Any) -> Optional[Decimal]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        dec = Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec < 0:
        return None
    return dec


def _normalize_lines(lines: Iterable[Any]) -> list[_Line]:
    out: list[_Line] = []
    for line in lines or []:
        sku = line.get("sku").strip() if isinstance(line, dict) and isinstance(line.get("sku"), str) else ""
        counted = _to_decimal(line.get("countedQuantity")) if isinstance(line, dict) else None
        if not sku or counted is None:
            raise CycleCountValidationError("each counted line needs a sku and a nonnegative countedQuantity")
        loc = line.get("locationId")
        out.append(_Line(sku=sku, counted=counted, location_id=loc if isinstance(loc, str) and loc else None))
    return out


class CanonicalCycleCountRepository:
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
    def _map(r: Any) -> CanonicalCycleCount:
        return CanonicalCycleCount(
            id=str(r["id"]),
            tenant_id=str(r["tenant_id"]),
            name=str(r["name"]),
            status=str(r["status"]),
            abc_class=str(r["abc_class"]),
            zone=None if r["zone"] is None else str(r["zone"]),
            location_id=None if r["location_id"] is None else str(r["location_id"]),
            is_blind_count=bool(r["is_blind"]),
            created_by=None if r["created_by"] is None else str(r["created_by"]),
            created_at=_iso(r["created_at"]) or "",
            completed_at=_iso(r["completed_at"]),
            version=int(r["version"]),
        )

    async def start(
        self,
        tenant_id: str,
        name: str,
        *,
        count_id: Optional[str] = None,
        abc_class: str = "A",
        zone: Optional[str] = None,
        is_blind: bool = False,
        location_id: Optional[str] = None,
        created_by: Optional[str] = None,
    ) -> CanonicalCycleCount:
        count_id = count_id or str(uuid.uuid4())
        name = (name or "").strip()
        if not name:
            raise CycleCountValidationError("cycle count id and name are required")
        abc_class = (abc_class or "A").upper()
        if abc_class not in _ABC_CLASSES:
            raise CycleCountValidationError("abcClass must be A, B or C")
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('cycle_counts')} "
                        "(tenant_id, id, name, status, abc_class, zone, location_id, is_blind, created_by) "
                        "VALUES (:tenant_id, :id, :name, 'PENDING', :abc_class, :zone, :location_id, :is_blind, :created_by) "
                        f"RETURNING {_COLUMNS}"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": count_id,
                        "name": name,
                        "abc_class": abc_class,
                        "zone": zone,
                        "location_id": location_id,
                        "is_blind": bool(is_blind),
                        "created_by": created_by,
                    },
                )
                return self._map(res.mappings().one())

    async def list(self, tenant_id: str) -> list[CanonicalCycleCount]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT {_COLUMNS} FROM {self._tbl('cycle_counts')} "
                        "WHERE tenant_id = :tenant_id ORDER BY created_at DESC, id ASC"
                    ),
                    {"tenant_id": tenant_id},
                )
                return [self._map(r) for r in res.mappings().all()]

    async def submit(
        self, tenant_id: str, count_id: str, lines: Iterable[Any]
    ) -> tuple[CanonicalCycleCount, list[CanonicalCycleCountLine]]:
        if not count_id:
            raise CycleCountValidationError("cycle count id is required")
        normalized = _normalize_lines(lines)

        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                head = await session.execute(
                    text(
                        f"SELECT {_COLUMNS} FROM {self._tbl('cycle_counts')} "
                        "WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE"
                    ),
                    {"tenant_id": tenant_id, "id": count_id},
                )
                count = head.mappings().first()
                if count is None:
                    raise CycleCountNotFoundError("Cycle count not found")
                if count["status"] != "PENDING":
                    raise CycleCountStateError(f"Cycle count is {count['status']}, not PENDING")

                seen: set[tuple[str, str]] = set()
                results: list[CanonicalCycleCountLine] = []
                for line in normalized:
                    location_id = line.location_id or count["location_id"] or "default"
                    variant_id = (
                        await session.execute(
                            text(f"SELECT id FROM {self._tbl('variants')} WHERE tenant_id = :tenant_id AND sku = :sku"),
                            {"tenant_id": tenant_id, "sku": line.sku},
                        )
                    ).scalar()
                    if variant_id is None:
                        raise CycleCountNotFoundError(f"Unknown SKU: {line.sku}")
                    variant_id = str(variant_id)
                    key = (variant_id, location_id)
                    if key in seen:
                        raise CycleCountValidationError(
                            f"Duplicate counted line for SKU {line.sku} at {location_id}"
                        )
                    seen.add(key)

                    stock = (
                        await session.execute(
                            text(
                                f"SELECT quantity, allocated, version FROM {self._tbl('stock')} "
                                "WHERE tenant_id = :tenant_id AND variant_id = :variant_id "
                                "AND location_id = :location_id FOR UPDATE"
                            ),
                            {"tenant_id": tenant_id, "variant_id": variant_id, "location_id": location_id},
                        )
                    ).mappings().first()
                    previous = Decimal(stock["quantity"]) if stock is not None else Decimal("0")
                    if stock is not None and line.counted < Decimal(stock["allocated"]):
                        raise CycleCountStateError(
                            f"Counted quantity for SKU {line.sku} is below its allocated quantity"
                        )

                    params = {
                        "tenant_id": tenant_id,
                        "variant_id": variant_id,
                        "location_id": location_id,
                        "counted": line.counted,
                    }
                    if stock is not None:
                        await session.execute(
                            text(
                                f"UPDATE {self._tbl('stock')} SET quantity = :counted, version = version + 1 "
                                "WHERE tenant_id = :tenant_id AND variant_id = :variant_id "
                                "AND location_id = :location_id AND version = :version"
                            ),
                            {**params, "version": int(stock["version"])},
                        )
                    else:
                        await session.execute(
                            text(
                                f"INSERT INTO {self._tbl('stock')} (tenant_id, variant_id, location_id, quantity, version) "
                                "VALUES (:tenant_id, :variant_id, :location_id, :counted, 1)"
                            ),
                            params,
                        )

                    movement_id: Optional[str] = None
                    if line.counted != previous:
                        movement_id = str(uuid.uuid4())
                        digest = hashlib.sha256(f"{count_id}\0{variant_id}\0{location_id}".encode()).hexdigest()
                        await session.execute(
                            text(
                                f"INSERT INTO {self._tbl('stock_movements')} "
                                "(tenant_id, id, mutation_id, variant_id, location_id, quantity_delta, reason) "
                                "VALUES (:tenant_id, :id, :mutation_id, :variant_id, :location_id, :delta, 'cycle_count')"
                            ),
                            {
                                **params,
                                "id": movement_id,
                                "mutation_id": f"cycle-count-{digest[:48]}",
                                "delta": line.counted - previous,
                            },
                        )

                    await session.execute(
                        text(
                            f"INSERT INTO {self._tbl('cycle_count_lines')} "
                            "(tenant_id, cycle_count_id, variant_id, location_id, previous_quantity, "
                            "counted_quantity, stock_movement_id) "
                            "VALUES (:tenant_id, :cycle_count_id, :variant_id, :location_id, :previous, "
                            ":counted, :movement_id)"
                        ),
                        {**params, "cycle_count_id": count_id, "previous": previous, "movement_id": movement_id},
                    )
                    results.append(
                        CanonicalCycleCountLine(
                            sku=line.sku,
                            variant_id=variant_id,
                            location_id=location_id,
                            previous_quantity=previous,
                            counted_quantity=line.counted,
                            stock_movement_id=movement_id,
                        )
                    )

                done = await session.execute(
                    text(
                        f"UPDATE {self._tbl('cycle_counts')} "
                        "SET status = 'COMPLETED', completed_at = now(), version = version + 1 "
                        f"WHERE tenant_id = :tenant_id AND id = :id RETURNING {_COLUMNS}"
                    ),
                    {"tenant_id": tenant_id, "id": count_id},
                )
                return self._map(done.mappings().one()), results
