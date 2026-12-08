"""Multi-DB Tenant Provisioning (Roadmap 6.1): Registry, Connection Pool, and Provisioner."""

from __future__ import annotations

import logging
import os
import re
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

from sqlalchemy import Column, DateTime, Integer, String, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from src.infrastructure.database import Base

logger = logging.getLogger(__name__)

_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")
_VALID_STATUSES = {"PROVISIONING", "ACTIVE", "SUSPENDED", "DEPROVISIONED"}


def sanitize_tenant_db_name(tenant_id: str) -> str:
    """Derive a PostgreSQL-safe database name from a tenant identifier."""
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", tenant_id.strip().lower()).strip("_")
    if not cleaned:
        raise ValueError(f"Invalid tenantId: {tenant_id!r}")
    db_name = f"tenant_{cleaned}"[:63]
    if not _IDENT_RE.match(db_name):
        raise ValueError(f"Derived database name is invalid: {db_name!r}")
    return db_name


def validate_db_identifier(db_name: str) -> str:
    if not _IDENT_RE.match(db_name):
        raise ValueError(f"Invalid database identifier: {db_name!r}")
    return db_name


class TenantRegistryModel(Base):
    """Control-plane registry tracking per-tenant isolated databases."""

    __tablename__ = "tenant_registry"

    tenant_id = Column(String(128), primary_key=True)
    db_name = Column(String(64), nullable=False, unique=True)
    db_host = Column(String(255), nullable=False, default="127.0.0.1")
    db_port = Column(Integer, nullable=False, default=5432)
    db_user = Column(String(128), nullable=False, default="postgres")
    status = Column(String(32), nullable=False, default="PROVISIONING")
    migrated_version = Column(String(32), nullable=False, default="0")
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class TenantEntry:
    tenant_id: str
    db_name: str
    db_host: str
    db_port: int
    db_user: str
    status: str
    migrated_version: str
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenantId": self.tenant_id,
            "dbName": self.db_name,
            "dbHost": self.db_host,
            "dbPort": self.db_port,
            "dbUser": self.db_user,
            "status": self.status,
            "migratedVersion": self.migrated_version,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
        }


def _to_entry(row: TenantRegistryModel) -> TenantEntry:
    return TenantEntry(
        tenant_id=row.tenant_id,
        db_name=row.db_name,
        db_host=row.db_host,
        db_port=row.db_port,
        db_user=row.db_user,
        status=row.status,
        migrated_version=row.migrated_version,
        created_at=row.created_at.isoformat() if row.created_at else None,
        updated_at=row.updated_at.isoformat() if row.updated_at else None,
    )


def _default_pg_target() -> tuple[str, int, str]:
    raw_url = os.getenv("DATABASE_URL", "")
    if raw_url.startswith(("postgresql", "postgres")):
        parsed = urlparse(raw_url)
        return (
            parsed.hostname or "127.0.0.1",
            parsed.port or 5432,
            parsed.username or "postgres",
        )
    return (
        os.getenv("DB_HOST", "127.0.0.1"),
        int(os.getenv("DB_PORT", "5432")),
        os.getenv("DB_USER", "postgres"),
    )


class TenantRegistry:
    """Async control-plane registry for per-tenant database metadata."""

    async def register_tenant(
        self,
        session: AsyncSession,
        tenant_id: str,
        *,
        db_host: Optional[str] = None,
        db_port: Optional[int] = None,
        db_user: Optional[str] = None,
    ) -> TenantEntry:
        existing = await session.get(TenantRegistryModel, tenant_id)
        if existing is not None and existing.status != "DEPROVISIONED":
            raise ValueError(f'Tenant "{tenant_id}" is already registered (status={existing.status}).')

        db_name = sanitize_tenant_db_name(tenant_id)
        default_host, default_port, default_user = _default_pg_target()
        now = datetime.now(timezone.utc)

        if existing is not None:
            existing.db_name = db_name
            existing.db_host = db_host or default_host
            existing.db_port = db_port or default_port
            existing.db_user = db_user or default_user
            existing.status = "PROVISIONING"
            existing.migrated_version = "0"
            existing.updated_at = now
            row = existing
        else:
            row = TenantRegistryModel(
                tenant_id=tenant_id,
                db_name=db_name,
                db_host=db_host or default_host,
                db_port=db_port or default_port,
                db_user=db_user or default_user,
                status="PROVISIONING",
                migrated_version="0",
                created_at=now,
                updated_at=now,
            )
            session.add(row)

        await session.commit()
        return _to_entry(row)

    async def lookup_tenant(self, session: AsyncSession, tenant_id: str) -> Optional[TenantEntry]:
        row = await session.get(TenantRegistryModel, tenant_id)
        return _to_entry(row) if row is not None else None

    async def list_tenants(
        self,
        session: AsyncSession,
        status: Optional[str] = None,
    ) -> list[TenantEntry]:
        stmt = select(TenantRegistryModel).order_by(TenantRegistryModel.tenant_id.asc())
        if status:
            normalized = status.strip().upper()
            if normalized not in _VALID_STATUSES:
                raise ValueError(f"Unsupported tenant status: {status!r}")
            stmt = stmt.where(TenantRegistryModel.status == normalized)
        rows = (await session.scalars(stmt)).all()
        return [_to_entry(r) for r in rows]

    async def update_status(self, session: AsyncSession, tenant_id: str, status: str) -> TenantEntry:
        normalized = status.strip().upper()
        if normalized not in _VALID_STATUSES:
            raise ValueError(f"Unsupported tenant status: {status!r}")
        row = await session.get(TenantRegistryModel, tenant_id)
        if row is None:
            raise LookupError(f'Tenant "{tenant_id}" not found in registry.')
        row.status = normalized
        row.updated_at = datetime.now(timezone.utc)
        await session.commit()
        return _to_entry(row)

    async def update_migrated_version(
        self,
        session: AsyncSession,
        tenant_id: str,
        version: str,
    ) -> TenantEntry:
        row = await session.get(TenantRegistryModel, tenant_id)
        if row is None:
            raise LookupError(f'Tenant "{tenant_id}" not found in registry.')
        row.migrated_version = str(version)
        row.updated_at = datetime.now(timezone.utc)
        await session.commit()
        return _to_entry(row)

    async def deprovision_tenant(self, session: AsyncSession, tenant_id: str) -> TenantEntry:
        return await self.update_status(session, tenant_id, "DEPROVISIONED")


class TenantConnectionPool:
    """Bounded LRU pool of per-tenant SQLAlchemy AsyncEngine instances."""

    def __init__(
        self,
        max_engines: int = 50,
        engine_factory: Optional[Callable[[TenantEntry], AsyncEngine]] = None,
    ) -> None:
        if max_engines <= 0:
            raise ValueError("max_engines must be positive")
        self._max_engines = max_engines
        self._engine_factory = engine_factory or self._default_engine_factory
        self._engines: OrderedDict[str, AsyncEngine] = OrderedDict()

    @staticmethod
    def _default_engine_factory(entry: TenantEntry) -> AsyncEngine:
        password = os.getenv("DB_PASSWORD", "")
        auth = f"{entry.db_user}:{password}@" if password else f"{entry.db_user}@"
        url = f"postgresql+asyncpg://{auth}{entry.db_host}:{entry.db_port}/{entry.db_name}"
        return create_async_engine(url, pool_size=2, max_overflow=3)

    async def get_engine(self, entry: TenantEntry) -> AsyncEngine:
        if entry.tenant_id in self._engines:
            self._engines.move_to_end(entry.tenant_id)
            return self._engines[entry.tenant_id]

        while len(self._engines) >= self._max_engines:
            _, oldest = self._engines.popitem(last=False)
            await oldest.dispose()

        engine = self._engine_factory(entry)
        self._engines[entry.tenant_id] = engine
        return engine

    async def evict(self, tenant_id: str) -> bool:
        engine = self._engines.pop(tenant_id, None)
        if engine is None:
            return False
        await engine.dispose()
        return True

    async def dispose_all(self) -> None:
        while self._engines:
            _, engine = self._engines.popitem(last=False)
            await engine.dispose()

    def get_stats(self) -> dict[str, Any]:
        return {
            "activeTenants": len(self._engines),
            "maxEngines": self._max_engines,
            "tenantIds": list(self._engines.keys()),
        }


class TenantProvisioner:
    """Provisions and deprovisions isolated per-tenant PostgreSQL databases."""

    def __init__(
        self,
        registry: TenantRegistry,
        pool: TenantConnectionPool,
        *,
        create_db_fn: Optional[Callable[[str], Awaitable[None]]] = None,
        drop_db_fn: Optional[Callable[[str], Awaitable[None]]] = None,
        migrate_db_fn: Optional[Callable[[TenantEntry], Awaitable[None]]] = None,
    ) -> None:
        self._registry = registry
        self._pool = pool
        self._create_db_fn = create_db_fn or self._default_create_database
        self._drop_db_fn = drop_db_fn or self._default_drop_database
        self._migrate_db_fn = migrate_db_fn or self._default_run_migrations

    async def provision_tenant(self, session: AsyncSession, tenant_id: str) -> TenantEntry:
        entry = await self._registry.register_tenant(session, tenant_id)
        try:
            await self._create_db_fn(entry.db_name)
            await self._migrate_db_fn(entry)
            await self._registry.update_migrated_version(session, tenant_id, "1")
            return await self._registry.update_status(session, tenant_id, "ACTIVE")
        except Exception:
            logger.exception("Failed to provision tenant %s", tenant_id)
            try:
                await self._drop_db_fn(entry.db_name)
            except Exception:
                logger.warning("Cleanup drop_db failed for %s", entry.db_name)
            await self._registry.update_status(session, tenant_id, "DEPROVISIONED")
            raise

    async def deprovision_tenant(self, session: AsyncSession, tenant_id: str) -> TenantEntry:
        entry = await self._registry.lookup_tenant(session, tenant_id)
        if entry is None:
            raise LookupError(f'Tenant "{tenant_id}" not found in registry.')
        await self._pool.evict(tenant_id)
        await self._drop_db_fn(entry.db_name)
        return await self._registry.deprovision_tenant(session, tenant_id)

    async def _default_create_database(self, db_name: str) -> None:
        safe_name = validate_db_identifier(db_name)
        admin_url = os.getenv("DATABASE_URL", "")
        if not admin_url.startswith(("postgresql", "postgres")):
            return
        async_url = admin_url.replace("postgresql://", "postgresql+asyncpg://", 1).replace(
            "postgres://", "postgresql+asyncpg://", 1
        )
        engine = create_async_engine(async_url, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as conn:
                exists = await conn.scalar(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": safe_name},
                )
                if not exists:
                    await conn.execute(text(f'CREATE DATABASE "{safe_name}"'))
        finally:
            await engine.dispose()

    async def _default_drop_database(self, db_name: str) -> None:
        safe_name = validate_db_identifier(db_name)
        admin_url = os.getenv("DATABASE_URL", "")
        if not admin_url.startswith(("postgresql", "postgres")):
            return
        async_url = admin_url.replace("postgresql://", "postgresql+asyncpg://", 1).replace(
            "postgres://", "postgresql+asyncpg://", 1
        )
        engine = create_async_engine(async_url, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as conn:
                await conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :name AND pid <> pg_backend_pid()"
                    ),
                    {"name": safe_name},
                )
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{safe_name}"'))
        finally:
            await engine.dispose()

    async def _default_run_migrations(self, entry: TenantEntry) -> None:
        admin_url = os.getenv("DATABASE_URL", "")
        if not admin_url.startswith(("postgresql", "postgres")):
            return
        engine = await self._pool.get_engine(entry)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)


_DEFAULT_REGISTRY = TenantRegistry()
_DEFAULT_POOL = TenantConnectionPool()
_DEFAULT_PROVISIONER = TenantProvisioner(_DEFAULT_REGISTRY, _DEFAULT_POOL)


def get_tenant_registry() -> TenantRegistry:
    return _DEFAULT_REGISTRY


def get_tenant_connection_pool() -> TenantConnectionPool:
    return _DEFAULT_POOL


def get_tenant_provisioner() -> TenantProvisioner:
    return _DEFAULT_PROVISIONER
