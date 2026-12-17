from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.infrastructure.database import Base
from src.infrastructure.tenant.provisioning import (
    TenantConnectionPool,
    TenantEntry,
    TenantProvisioner,
    TenantRegistry,
    sanitize_tenant_db_name,
    validate_db_identifier,
)


def test_identifier_sanitization_and_validation():
    assert sanitize_tenant_db_name("Acme-Corp.01") == "tenant_acme_corp_01"
    assert validate_db_identifier("tenant_alpha_1") == "tenant_alpha_1"

    with pytest.raises(ValueError, match="Invalid tenantId"):
        sanitize_tenant_db_name("   ---   ")

    with pytest.raises(ValueError, match="Invalid database identifier"):
        validate_db_identifier("1bad; DROP TABLE users")


@pytest.mark.asyncio
async def test_tenant_connection_pool_lru_and_lifecycle():
    with pytest.raises(ValueError, match="max_engines must be positive"):
        TenantConnectionPool(max_engines=0)

    disposed: list[str] = []

    def fake_factory(entry: TenantEntry):
        eng = AsyncMock()
        eng.dispose = AsyncMock(side_effect=lambda name=entry.tenant_id: disposed.append(name))
        return eng

    pool = TenantConnectionPool(max_engines=2, engine_factory=fake_factory)
    e1 = TenantEntry("t1", "tenant_t1", "127.0.0.1", 5432, "postgres", "ACTIVE", "1")
    e2 = TenantEntry("t2", "tenant_t2", "127.0.0.1", 5432, "postgres", "ACTIVE", "1")
    e3 = TenantEntry("t3", "tenant_t3", "127.0.0.1", 5432, "postgres", "ACTIVE", "1")

    eng1 = await pool.get_engine(e1)
    assert await pool.get_engine(e1) is eng1  # cache hit
    await pool.get_engine(e2)
    await pool.get_engine(e1)  # touch t1 so t2 is LRU
    await pool.get_engine(e3)  # evicts t2

    assert disposed == ["t2"]
    assert pool.get_stats() == {"activeTenants": 2, "maxEngines": 2, "tenantIds": ["t1", "t3"]}

    assert await pool.evict("missing") is False
    assert await pool.evict("t1") is True
    assert disposed == ["t2", "t1"]

    await pool.dispose_all()
    assert disposed == ["t2", "t1", "t3"]
    assert pool.get_stats()["activeTenants"] == 0


@pytest.mark.asyncio
async def test_registry_and_provisioner_lifecycle_and_rollback():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    created_dbs: list[str] = []
    dropped_dbs: list[str] = []
    migrated_dbs: list[str] = []

    async def create_db(name: str) -> None:
        created_dbs.append(name)

    async def drop_db(name: str) -> None:
        dropped_dbs.append(name)

    async def migrate_db(entry: TenantEntry) -> None:
        migrated_dbs.append(entry.db_name)

    registry = TenantRegistry()
    pool = TenantConnectionPool(max_engines=5)
    provisioner = TenantProvisioner(
        registry,
        pool,
        create_db_fn=create_db,
        drop_db_fn=drop_db,
        migrate_db_fn=migrate_db,
    )

    try:
        async with session_factory() as session:
            # Provision happy path
            entry = await provisioner.provision_tenant(session, "acme-prod")
            assert entry.status == "ACTIVE"
            assert entry.db_name == "tenant_acme_prod"
            assert entry.migrated_version == "1"
            assert created_dbs == ["tenant_acme_prod"]
            assert migrated_dbs == ["tenant_acme_prod"]

            # Duplicate active registration fails
            with pytest.raises(ValueError, match="already registered"):
                await provisioner.provision_tenant(session, "acme-prod")

            # Lookup & list
            found = await registry.lookup_tenant(session, "acme-prod")
            assert found is not None and found.to_dict()["dbName"] == "tenant_acme_prod"
            assert len(await registry.list_tenants(session, status="ACTIVE")) == 1

            with pytest.raises(ValueError, match="Unsupported tenant status"):
                await registry.list_tenants(session, status="BOGUS")

            with pytest.raises(ValueError, match="Unsupported tenant status"):
                await registry.update_status(session, "acme-prod", "BOGUS")

            with pytest.raises(LookupError):
                await registry.update_status(session, "missing", "ACTIVE")

            with pytest.raises(LookupError):
                await registry.update_migrated_version(session, "missing", "2")

            # Deprovision happy path & missing
            deprov = await provisioner.deprovision_tenant(session, "acme-prod")
            assert deprov.status == "DEPROVISIONED"
            assert dropped_dbs == ["tenant_acme_prod"]

            with pytest.raises(LookupError):
                await provisioner.deprovision_tenant(session, "does-not-exist")

            # Re-registering a DEPROVISIONED tenant succeeds
            reprov = await provisioner.provision_tenant(session, "acme-prod")
            assert reprov.status == "ACTIVE"

            # Rollback on migration failure (including drop cleanup failure)
            failing_provisioner = TenantProvisioner(
                registry,
                pool,
                create_db_fn=create_db,
                drop_db_fn=AsyncMock(side_effect=RuntimeError("drop failed")),
                migrate_db_fn=AsyncMock(side_effect=RuntimeError("migration boom")),
            )
            with pytest.raises(RuntimeError, match="migration boom"):
                await failing_provisioner.provision_tenant(session, "broken-co")
            broken = await registry.lookup_tenant(session, "broken-co")
            assert broken is not None and broken.status == "DEPROVISIONED"
    finally:
        await engine.dispose()


def test_tenant_admin_http_routes(client, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

    # Blank tenantId -> 400
    assert client.post("/admin/tenants", json={"tenantId": "   "}).status_code == 400

    # Provision -> 201
    r_create = client.post("/admin/tenants", json={"tenantId": "tenant-http-1"})
    assert r_create.status_code == 201
    body = r_create.json()
    assert body["tenantId"] == "tenant-http-1"
    assert body["dbName"] == "tenant_tenant_http_1"
    assert body["status"] == "ACTIVE"

    # Duplicate -> 409
    assert client.post("/admin/tenants", json={"tenantId": "tenant-http-1"}).status_code == 409

    # List & filter & invalid filter -> 400
    r_list = client.get("/admin/tenants")
    assert r_list.status_code == 200
    assert any(t["tenantId"] == "tenant-http-1" for t in r_list.json()["tenants"])
    assert client.get("/admin/tenants?status=ACTIVE").status_code == 200
    assert client.get("/admin/tenants?status=NOPE").status_code == 400

    # Pool stats
    r_pool = client.get("/admin/tenants/pool")
    assert r_pool.status_code == 200
    assert "activeTenants" in r_pool.json()

    # Lookup hit & miss
    assert client.get("/admin/tenants/tenant-http-1").status_code == 200
    assert client.get("/admin/tenants/missing-tenant").status_code == 404

    # Deprovision hit & miss
    assert client.delete("/admin/tenants/tenant-http-1").status_code == 200
    assert client.delete("/admin/tenants/missing-tenant").status_code == 404


@pytest.mark.asyncio
async def test_default_postgres_helpers_and_engine_factory(monkeypatch):
    from unittest.mock import MagicMock, patch
    from src.infrastructure.tenant.provisioning import _default_pg_target

    monkeypatch.setenv("DATABASE_URL", "postgresql://pgadmin:secret@db.local:5433/control")
    assert _default_pg_target() == ("db.local", 5433, "pgadmin")

    mock_conn = AsyncMock()
    mock_conn.scalar = AsyncMock(return_value=None)
    mock_conn.execute = AsyncMock()
    mock_conn.run_sync = AsyncMock()

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=mock_conn)
    ctx.__aexit__ = AsyncMock(return_value=None)

    mock_engine = MagicMock()
    mock_engine.connect = MagicMock(return_value=ctx)
    mock_engine.begin = MagicMock(return_value=ctx)
    mock_engine.dispose = AsyncMock()

    entry = TenantEntry("t-pg", "tenant_t_pg", "db.local", 5433, "pgadmin", "PROVISIONING", "0")
    registry = TenantRegistry()
    pool = TenantConnectionPool(max_engines=2)
    provisioner = TenantProvisioner(registry, pool)

    with patch("src.infrastructure.tenant.provisioning.create_async_engine", return_value=mock_engine):
        eng = await pool.get_engine(entry)
        assert eng is mock_engine
        await provisioner._default_create_database("tenant_t_pg")
        await provisioner._default_run_migrations(entry)
        await provisioner._default_drop_database("tenant_t_pg")
        await pool.dispose_all()

    assert mock_conn.execute.await_count >= 3
    assert mock_conn.run_sync.await_count == 1
