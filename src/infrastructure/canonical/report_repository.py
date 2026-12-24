"""Canonical PostgreSQL (inventory schema) repository for migration 0008: reports.

What a report contains, the JSON shapes and the CSV bytes are all defined by functions in the
schema, so every backend returns the same thing. This class only opens the tenant's transaction
and calls them; nothing here should compute a figure. A ``None`` result means the id does not
exist for this tenant.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_SCHEMAS = {"public", "pg_catalog", "information_schema"}
_INVALID_PARAMETER = "22023"


class ReportValidationError(ValueError):
    """Input the schema's report functions refused; the message is safe to show (HTTP 400)."""


def _refusal(exc: DBAPIError) -> Optional[str]:
    """The message of an invalid_parameter_value error, without the driver's class prefix."""
    if getattr(exc.orig, "sqlstate", None) != _INVALID_PARAMETER:
        return None
    return getattr(exc.orig.__cause__, "message", None) or str(exc.orig)


class CanonicalReportRepository:
    def __init__(self, engine: AsyncEngine, schema: str = "inventory") -> None:
        if not _SCHEMA_RE.match(schema) or schema in _RESERVED_SCHEMAS:
            raise ValueError(f"Invalid canonical schema name: {schema!r}")
        self._engine = engine
        self.schema = schema

    async def _call(self, tenant_id: str, call: str, **params: Any) -> list[Any]:
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id is required for canonical RLS context")
        try:
            async with self._engine.begin() as conn:
                await conn.execute(text("SELECT set_config('inventory.tenant_id', :tenant_id, true)"), {"tenant_id": tenant_id})
                result = await conn.execute(text(f'SELECT CAST(r AS text) FROM "{self.schema}".{call} AS r'), params)
                return list(result.scalars())
        except DBAPIError as exc:
            message = _refusal(exc)
            if message is None:
                raise
            raise ReportValidationError(message) from exc

    async def _json(self, tenant_id: str, call: str, **params: Any) -> list[dict[str, Any]]:
        return [json.loads(row) for row in await self._call(tenant_id, call, **params) if row is not None]

    async def _one(self, tenant_id: str, call: str, **params: Any) -> Optional[dict[str, Any]]:
        return next(iter(await self._json(tenant_id, call, **params)), None)

    async def create(self, tenant_id: str, actor_id: str, name: str, description: Optional[str], kind: str, filters: Any) -> dict[str, Any]:
        report = await self._one(
            tenant_id, "create_report(:id, :name, :description, :kind, CAST(:filters AS jsonb), :actor)",
            id=str(uuid.uuid4()), name=name, description=description, kind=kind, filters=json.dumps(filters), actor=actor_id)
        assert report is not None
        return report

    async def list(self, tenant_id: str) -> list[dict[str, Any]]:
        return await self._json(tenant_id, "list_reports()")

    async def run(self, tenant_id: str, actor_id: str, report_id: str, fmt: str) -> Optional[dict[str, Any]]:
        return await self._one(tenant_id, "run_report(:report, :id, :format, :actor)",
                               report=report_id, id=str(uuid.uuid4()), format=fmt, actor=actor_id)

    async def list_executions(self, tenant_id: str, limit: int = 100) -> list[dict[str, Any]]:
        return await self._json(tenant_id, "list_report_executions(CAST(:limit AS integer))", limit=limit)

    async def get_execution(self, tenant_id: str, execution_id: str) -> Optional[dict[str, Any]]:
        return await self._one(tenant_id, "get_report_execution(:id)", id=execution_id)

    async def content(self, tenant_id: str, execution_id: str) -> Optional[str]:
        """The finished file, or None when the execution failed or does not exist."""
        return next(iter(await self._call(tenant_id, "report_content(:id)", id=execution_id)), None)

    async def schedule(self, tenant_id: str, actor_id: str, report_id: str, cron: str, fmt: str, delivery: str) -> Optional[dict[str, Any]]:
        return await self._one(tenant_id, "schedule_report(:report, :id, :cron, :format, :delivery, :actor)",
                               report=report_id, id=str(uuid.uuid4()), cron=cron, format=fmt, delivery=delivery, actor=actor_id)

    async def list_schedules(self, tenant_id: str) -> list[dict[str, Any]]:
        return await self._json(tenant_id, "list_report_schedules()")

    async def set_schedule_active(self, tenant_id: str, schedule_id: str, active: bool) -> Optional[dict[str, Any]]:
        return await self._one(tenant_id, "set_report_schedule_active(:id, :active)", id=schedule_id, active=active)

    async def run_due(self, tenant_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """Runs this tenant's due schedules, each at most once, and returns the executions."""
        return await self._json(tenant_id, "run_due_reports(CAST(:limit AS integer))", limit=limit)
