"""Canonical PostgreSQL (inventory schema) repository for Slices 2 & 3: Journals & Outbox.

Honors migration 0002_journals_outbox.sql constraints and triggers:
- Forced tenant RLS via ``set_config('inventory.tenant_id', :tenant_id, true)``
- DRAFT -> POSTED atomic journal posting validated by deferred balance triggers
- Immutable posted journals corrected only via ``reverse_journal``
- Monotonic per-stream outbox sequence allocation, JSONB object payloads, and
  lease-fenced INFLIGHT -> PUBLISHED transitions.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_SCHEMAS = {"public", "pg_catalog", "information_schema"}


class JournalBalanceError(ValueError):
    """Raised when journal lines do not satisfy balanced double-entry rules."""


class JournalNotFoundError(LookupError):
    """Raised when a requested journal cannot be found in the active tenant."""


@dataclass(frozen=True)
class CanonicalJournalLine:
    id: str
    account_code: str
    account_name: str
    account_category: str
    side: str
    amount_cents: int
    memo: Optional[str] = None


@dataclass(frozen=True)
class CanonicalJournal:
    tenant_id: str
    id: str
    number: int
    entry_date: str
    description: str
    accounting_method: str
    currency: str
    status: str
    kind: str
    actor_id: str
    source_id: Optional[str]
    reversal_of: Optional[str]
    reference_id: Optional[str]
    lines: tuple[CanonicalJournalLine, ...]


@dataclass(frozen=True)
class CanonicalOutboxEvent:
    tenant_id: str
    id: str
    stream_id: str
    sequence: int
    aggregate_type: str
    aggregate_id: str
    event_type: str
    payload: dict[str, Any]
    status: str
    attempts: int
    cycle_attempts: int
    version: int
    lease_token: Optional[str] = None
    published_at: Optional[str] = None


class CanonicalJournalsOutboxRepository:
    """Explicit ``inventory.*`` repository for Journals & Outbox (migration 0002)."""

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
    def _validate_lines(lines: list[dict[str, Any]]) -> None:
        if len(lines) < 2 or len(lines) > 100:
            raise JournalBalanceError("Posted journal must have between 2 and 100 lines")
        debits = 0
        credits = 0
        for ln in lines:
            amt = int(ln["amount_cents"])
            if amt < 1:
                raise JournalBalanceError("Line amount_cents must be >= 1")
            side = str(ln["side"]).upper()
            if side == "DEBIT":
                debits += amt
            elif side == "CREDIT":
                credits += amt
            else:
                raise JournalBalanceError(f"Invalid journal line side: {side}")
        if debits == 0 or debits != credits:
            raise JournalBalanceError(f"Unbalanced journal: debits={debits}, credits={credits}")

    async def post_journal(
        self,
        tenant_id: str,
        journal_id: str,
        entry_date: str | date,
        description: str,
        accounting_method: str,
        currency: str,
        actor_id: str,
        kind: str,
        lines: list[dict[str, Any]],
        source_id: Optional[str] = None,
        reference_id: Optional[str] = None,
        reversal_of: Optional[str] = None,
    ) -> CanonicalJournal:
        self._validate_lines(lines)
        entry_date_val = date.fromisoformat(entry_date) if isinstance(entry_date, str) else entry_date

        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)

                if source_id is not None:
                    existing = await session.execute(
                        text(
                            f"SELECT id FROM {self._tbl('journals')} "
                            "WHERE tenant_id = :tenant_id AND source_id = :source_id"
                        ),
                        {"tenant_id": tenant_id, "source_id": source_id},
                    )
                    row = existing.first()
                    if row is not None:
                        return await self._load_journal_in_tx(session, tenant_id, row[0])

                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                    {"lock_key": f"{self._schema}:{tenant_id}:journals"},
                )
                num_res = await session.execute(
                    text(
                        f"SELECT COALESCE(MAX(number), 0) + 1 FROM {self._tbl('journals')} "
                        "WHERE tenant_id = :tenant_id"
                    ),
                    {"tenant_id": tenant_id},
                )
                next_number = int(num_res.scalar() or 1)

                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('journals')} "
                        "(tenant_id, id, number, entry_date, description, accounting_method, currency, "
                        "status, source_id, reversal_of, reference_id, actor_id, kind) "
                        "VALUES (:tenant_id, :id, :number, :entry_date, :description, "
                        ":accounting_method, :currency, 'DRAFT', :source_id, :reversal_of, :reference_id, "
                        ":actor_id, :kind)"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": journal_id,
                        "number": next_number,
                        "entry_date": entry_date_val,
                        "description": description,
                        "accounting_method": accounting_method.upper(),
                        "currency": currency.upper(),
                        "source_id": source_id,
                        "reversal_of": reversal_of,
                        "reference_id": reference_id,
                        "actor_id": actor_id,
                        "kind": kind.upper(),
                    },
                )

                for ln in lines:
                    await session.execute(
                        text(
                            f"INSERT INTO {self._tbl('journal_lines')} "
                            "(tenant_id, id, journal_id, account_code, account_name, account_category, side, amount_cents, memo) "
                            "VALUES (:tenant_id, :id, :journal_id, :account_code, :account_name, :account_category, :side, :amount_cents, :memo)"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "id": ln.get("id") or str(uuid.uuid4()),
                            "journal_id": journal_id,
                            "account_code": ln["account_code"],
                            "account_name": ln["account_name"],
                            "account_category": ln["account_category"],
                            "side": str(ln["side"]).upper(),
                            "amount_cents": int(ln["amount_cents"]),
                            "memo": ln.get("memo"),
                        },
                    )

                await session.execute(
                    text(
                        f"UPDATE {self._tbl('journals')} SET status = 'POSTED' "
                        "WHERE tenant_id = :tenant_id AND id = :id"
                    ),
                    {"tenant_id": tenant_id, "id": journal_id},
                )

                return await self._load_journal_in_tx(session, tenant_id, journal_id)

    async def reverse_journal(
        self,
        tenant_id: str,
        original_journal_id: str,
        reversal_id: str,
        entry_date: str,
        actor_id: str,
        description: Optional[str] = None,
    ) -> CanonicalJournal:
        original = await self.get_journal(tenant_id, original_journal_id)
        if original is None:
            raise JournalNotFoundError(f"Journal {original_journal_id} not found for tenant {tenant_id}")

        flipped_lines = [
            {
                "account_code": ln.account_code,
                "account_name": ln.account_name,
                "account_category": ln.account_category,
                "side": "CREDIT" if ln.side == "DEBIT" else "DEBIT",
                "amount_cents": ln.amount_cents,
                "memo": ln.memo,
            }
            for ln in original.lines
        ]

        return await self.post_journal(
            tenant_id=tenant_id,
            journal_id=reversal_id,
            entry_date=entry_date,
            description=description or f"Reversal of journal #{original.number}",
            accounting_method=original.accounting_method,
            currency=original.currency,
            actor_id=actor_id,
            kind="REVERSAL",
            lines=flipped_lines,
            reversal_of=original.id,
            reference_id=original.reference_id,
        )

    async def get_journal(self, tenant_id: str, journal_id: str) -> Optional[CanonicalJournal]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                hdr = await session.execute(
                    text(
                        f"SELECT tenant_id, id, number, entry_date, description, accounting_method, currency, "
                        "status, source_id, reversal_of, reference_id, actor_id, kind "
                        f"FROM {self._tbl('journals')} WHERE tenant_id = :tenant_id AND id = :id"
                    ),
                    {"tenant_id": tenant_id, "id": journal_id},
                )
                row = hdr.mappings().first()
                if row is None:
                    return None
                return await self._load_journal_in_tx(session, tenant_id, journal_id, header=row)

    async def _load_journal_in_tx(
        self,
        session: AsyncSession,
        tenant_id: str,
        journal_id: str,
        header: Any = None,
    ) -> CanonicalJournal:
        if header is None:
            hdr_res = await session.execute(
                text(
                    f"SELECT tenant_id, id, number, entry_date, description, accounting_method, currency, "
                    "status, source_id, reversal_of, reference_id, actor_id, kind "
                    f"FROM {self._tbl('journals')} WHERE tenant_id = :tenant_id AND id = :id"
                ),
                {"tenant_id": tenant_id, "id": journal_id},
            )
            header = hdr_res.mappings().one()

        lines_res = await session.execute(
            text(
                f"SELECT id, account_code, account_name, account_category, side, amount_cents, memo "
                f"FROM {self._tbl('journal_lines')} "
                "WHERE tenant_id = :tenant_id AND journal_id = :journal_id ORDER BY id ASC"
            ),
            {"tenant_id": tenant_id, "journal_id": journal_id},
        )
        lines = tuple(
            CanonicalJournalLine(
                id=r["id"],
                account_code=r["account_code"],
                account_name=r["account_name"],
                account_category=r["account_category"],
                side=r["side"],
                amount_cents=int(r["amount_cents"]),
                memo=r["memo"],
            )
            for r in lines_res.mappings().all()
        )
        return CanonicalJournal(
            tenant_id=header["tenant_id"],
            id=header["id"],
            number=int(header["number"]),
            entry_date=str(header["entry_date"]),
            description=header["description"],
            accounting_method=header["accounting_method"],
            currency=header["currency"],
            status=header["status"],
            kind=header["kind"],
            actor_id=header["actor_id"],
            source_id=header["source_id"],
            reversal_of=header["reversal_of"],
            reference_id=header["reference_id"],
            lines=lines,
        )

    async def append_outbox_event(
        self,
        tenant_id: str,
        stream_id: str,
        aggregate_type: str,
        aggregate_id: str,
        event_type: str,
        payload: dict[str, Any],
        event_id: Optional[str] = None,
    ) -> CanonicalOutboxEvent:
        if not isinstance(payload, dict):
            raise ValueError("Outbox event payload must be a JSON object")
        ev_id = event_id or str(uuid.uuid4())

        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('outbox_streams')} (tenant_id, id, next_sequence) "
                        "VALUES (:tenant_id, :stream_id, 1) ON CONFLICT (tenant_id, id) DO NOTHING"
                    ),
                    {"tenant_id": tenant_id, "stream_id": stream_id},
                )
                seq_res = await session.execute(
                    text(
                        f"SELECT next_sequence FROM {self._tbl('outbox_streams')} "
                        "WHERE tenant_id = :tenant_id AND id = :stream_id FOR UPDATE"
                    ),
                    {"tenant_id": tenant_id, "stream_id": stream_id},
                )
                sequence = int(seq_res.scalar())
                await session.execute(
                    text(
                        f"UPDATE {self._tbl('outbox_streams')} SET next_sequence = next_sequence + 1 "
                        "WHERE tenant_id = :tenant_id AND id = :stream_id"
                    ),
                    {"tenant_id": tenant_id, "stream_id": stream_id},
                )
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('outbox_events')} "
                        "(tenant_id, id, stream_id, sequence, aggregate_type, aggregate_id, event_type, payload, status) "
                        "VALUES (:tenant_id, :id, :stream_id, :sequence, :aggregate_type, :aggregate_id, :event_type, CAST(:payload AS jsonb), 'PENDING')"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": ev_id,
                        "stream_id": stream_id,
                        "sequence": sequence,
                        "aggregate_type": aggregate_type,
                        "aggregate_id": aggregate_id,
                        "event_type": event_type,
                        "payload": json.dumps(payload),
                    },
                )
                return CanonicalOutboxEvent(
                    tenant_id=tenant_id,
                    id=ev_id,
                    stream_id=stream_id,
                    sequence=sequence,
                    aggregate_type=aggregate_type,
                    aggregate_id=aggregate_id,
                    event_type=event_type,
                    payload=payload,
                    status="PENDING",
                    attempts=0,
                    cycle_attempts=0,
                    version=0,
                )

    async def lease_next_outbox_event(
        self,
        tenant_id: str,
        lease_token: str,
        lease_seconds: int = 30,
    ) -> Optional[CanonicalOutboxEvent]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT id, stream_id, sequence, aggregate_type, aggregate_id, event_type, payload, "
                        "attempts, cycle_attempts, version "
                        f"FROM {self._tbl('outbox_events')} "
                        "WHERE tenant_id = :tenant_id AND status IN ('PENDING', 'RETRY') "
                        "  AND (next_attempt_at IS NULL OR next_attempt_at <= now()) "
                        "ORDER BY occurred_at ASC, sequence ASC "
                        "FOR UPDATE SKIP LOCKED LIMIT 1"
                    ),
                    {"tenant_id": tenant_id},
                )
                row = res.mappings().first()
                if row is None:
                    return None

                upd = await session.execute(
                    text(
                        f"UPDATE {self._tbl('outbox_events')} "
                        "SET status = 'INFLIGHT', lease_token = :lease_token, "
                        "    lease_expires_at = now() + (:lease_seconds * interval '1 second'), "
                        "    last_attempt_at = now(), attempts = attempts + 1, "
                        "    cycle_attempts = cycle_attempts + 1, version = version + 1 "
                        "WHERE tenant_id = :tenant_id AND id = :id AND version = :version "
                        "RETURNING tenant_id, id, stream_id, sequence, aggregate_type, aggregate_id, "
                        "          event_type, payload, status, attempts, cycle_attempts, version, lease_token"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": row["id"],
                        "version": int(row["version"]),
                        "lease_token": lease_token,
                        "lease_seconds": int(lease_seconds),
                    },
                )
                leased = upd.mappings().one()
                payload_val = leased["payload"]
                if isinstance(payload_val, str):
                    payload_val = json.loads(payload_val)
                return CanonicalOutboxEvent(
                    tenant_id=leased["tenant_id"],
                    id=leased["id"],
                    stream_id=leased["stream_id"],
                    sequence=int(leased["sequence"]),
                    aggregate_type=leased["aggregate_type"],
                    aggregate_id=leased["aggregate_id"],
                    event_type=leased["event_type"],
                    payload=payload_val,
                    status=leased["status"],
                    attempts=int(leased["attempts"]),
                    cycle_attempts=int(leased["cycle_attempts"]),
                    version=int(leased["version"]),
                    lease_token=leased["lease_token"],
                )

    async def mark_outbox_published(
        self,
        tenant_id: str,
        event_id: str,
        lease_token: str,
    ) -> bool:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"UPDATE {self._tbl('outbox_events')} "
                        "SET status = 'PUBLISHED', lease_token = NULL, lease_expires_at = NULL, "
                        "    published_at = now(), version = version + 1 "
                        "WHERE tenant_id = :tenant_id AND id = :id "
                        "  AND status = 'INFLIGHT' AND lease_token = :lease_token "
                        "RETURNING id"
                    ),
                    {"tenant_id": tenant_id, "id": event_id, "lease_token": lease_token},
                )
                return res.first() is not None
