"""STORAGE_MODE=canonical runtime configuration and repository container."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from src.infrastructure.canonical.approval_repository import CanonicalApprovalRepository
from src.infrastructure.canonical.catalog_stock_repository import CanonicalCatalogStockRepository
from src.infrastructure.canonical.cycle_count_repository import CanonicalCycleCountRepository
from src.infrastructure.canonical.extended_features_repository import CanonicalExtendedFeaturesRepository
from src.infrastructure.canonical.identity_repository import CanonicalIdentityRepository
from src.infrastructure.canonical.journals_outbox_repository import CanonicalJournalsOutboxRepository
from src.infrastructure.canonical.report_repository import CanonicalReportRepository

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_SCHEMAS = {"public", "pg_catalog", "information_schema"}
_VALID_MODES = {"legacy", "canonical"}


def to_asyncpg_dsn(dsn: str) -> str:
    if dsn.startswith("postgresql+asyncpg://"):
        return dsn
    if dsn.startswith("postgresql+psycopg://"):
        return "postgresql+asyncpg://" + dsn[len("postgresql+psycopg://"):]
    if dsn.startswith("postgresql://"):
        return "postgresql+asyncpg://" + dsn[len("postgresql://"):]
    if dsn.startswith("postgres://"):
        return "postgresql+asyncpg://" + dsn[len("postgres://"):]
    return dsn


_POSTGRES_PREFIXES = ("postgresql://", "postgres://", "postgresql+asyncpg://", "postgresql+psycopg://")


def _is_postgres_dsn(dsn: Optional[str]) -> bool:
    return bool(dsn and dsn.lower().startswith(_POSTGRES_PREFIXES))


@dataclass(frozen=True)
class CanonicalStorageConfig:
    storage_mode: str = "canonical"
    schema: str = "inventory"
    database_url: Optional[str] = None

    @property
    def is_canonical(self) -> bool:
        return self.storage_mode == "canonical"

    @classmethod
    def from_env(cls) -> "CanonicalStorageConfig":
        db_url = (os.getenv("CANONICAL_DATABASE_URL") or os.getenv("DATABASE_URL") or "").strip() or None
        explicit_mode = (os.getenv("STORAGE_MODE") or "").strip().lower()
        if explicit_mode:
            raw_mode = explicit_mode
        else:
            raw_mode = "canonical" if _is_postgres_dsn(db_url) else "legacy"
        if raw_mode not in _VALID_MODES:
            raise ValueError(f"Unsupported STORAGE_MODE: {raw_mode!r} (expected 'legacy' or 'canonical')")
        schema = (os.getenv("CANONICAL_SCHEMA") or "inventory").strip()
        if not _SCHEMA_RE.match(schema) or schema in _RESERVED_SCHEMAS:
            raise ValueError(f"Invalid CANONICAL_SCHEMA: {schema!r}")
        if raw_mode == "canonical" and not db_url:
            raise ValueError("CANONICAL_DATABASE_URL (or DATABASE_URL) is required when STORAGE_MODE=canonical")
        return cls(storage_mode=raw_mode, schema=schema, database_url=db_url)


class CanonicalStorageRuntime:
    """Owns the canonical AsyncEngine and every canonical repository."""

    def __init__(self, engine: AsyncEngine, schema: str = "inventory") -> None:
        self._engine = engine
        self.schema = schema
        self.catalog_stock = CanonicalCatalogStockRepository(engine, schema=schema)
        self.journals_outbox = CanonicalJournalsOutboxRepository(engine, schema=schema)
        self.identity = CanonicalIdentityRepository(engine, schema=schema)
        self.extended_features = CanonicalExtendedFeaturesRepository(engine, schema=schema)
        self.cycle_counts = CanonicalCycleCountRepository(engine, schema=schema)
        self.approvals = CanonicalApprovalRepository(engine, schema=schema)
        self.reports = CanonicalReportRepository(engine, schema=schema)

    @classmethod
    def from_config(cls, config: CanonicalStorageConfig) -> "CanonicalStorageRuntime":
        if not config.is_canonical or not config.database_url:
            raise RuntimeError("CanonicalStorageRuntime requires STORAGE_MODE=canonical and a database URL")
        dsn = to_asyncpg_dsn(config.database_url)
        engine_kwargs: dict = {}
        if os.getenv("AWS_LAMBDA_FUNCTION_NAME") or os.getenv("SERVERLESS", "").lower() == "true":
            engine_kwargs["poolclass"] = NullPool
            if dsn.startswith("postgresql+asyncpg://"):
                engine_kwargs["connect_args"] = {"statement_cache_size": 0}
        engine = create_async_engine(dsn, **engine_kwargs)
        return cls(engine=engine, schema=config.schema)

    async def dispose(self) -> None:
        await self._engine.dispose()


_RUNTIME: Optional[CanonicalStorageRuntime] = None


def get_canonical_runtime() -> Optional[CanonicalStorageRuntime]:
    global _RUNTIME
    config = CanonicalStorageConfig.from_env()
    if not config.is_canonical:
        return None
    if _RUNTIME is None or _RUNTIME.schema != config.schema:
        _RUNTIME = CanonicalStorageRuntime.from_config(config)
    return _RUNTIME


async def dispose_canonical_runtime() -> None:
    global _RUNTIME
    if _RUNTIME is not None:
        await _RUNTIME.dispose()
        _RUNTIME = None


def set_canonical_runtime(runtime: Optional[CanonicalStorageRuntime]) -> None:
    """Test hook to inject or clear a CanonicalStorageRuntime."""
    global _RUNTIME
    _RUNTIME = runtime
