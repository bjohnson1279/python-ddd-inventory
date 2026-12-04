from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from fastapi.testclient import TestClient

from src.infrastructure.auth.identity import jwt_secret
from src.infrastructure.canonical.identity_repository import CanonicalTenant
from src.infrastructure.canonical.runtime import (
    CanonicalStorageConfig,
    set_canonical_runtime,
)
from src.presentation.main import app


def _make_token(tenant_id: str = "tenant-alpha") -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "sub": "u-admin",
            "tenantId": tenant_id,
            "roles": ["ADMIN"],
            "jti": "sess-1",
            "ver": 1,
            "iat": now,
            "exp": now + timedelta(hours=1),
            "iss": "python-ddd-inventory",
            "aud": "inventory-client",
        },
        jwt_secret(),
        algorithm="HS256",
    )


def test_storage_config_defaults_and_validation(monkeypatch):
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    monkeypatch.delenv("CANONICAL_SCHEMA", raising=False)
    monkeypatch.delenv("CANONICAL_DATABASE_URL", raising=False)
    cfg = CanonicalStorageConfig.from_env()
    assert cfg.storage_mode == "legacy"
    assert cfg.is_canonical is False
    assert cfg.schema == "inventory"

    monkeypatch.setenv("STORAGE_MODE", "invalid")
    with pytest.raises(ValueError, match="Unsupported STORAGE_MODE"):
        CanonicalStorageConfig.from_env()

    monkeypatch.setenv("STORAGE_MODE", "canonical")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="CANONICAL_DATABASE_URL"):
        CanonicalStorageConfig.from_env()

    monkeypatch.setenv("CANONICAL_DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    monkeypatch.setenv("CANONICAL_SCHEMA", "public")
    with pytest.raises(ValueError, match="Invalid CANONICAL_SCHEMA"):
        CanonicalStorageConfig.from_env()

    monkeypatch.setenv("CANONICAL_SCHEMA", "inventory")
    cfg2 = CanonicalStorageConfig.from_env()
    assert cfg2.is_canonical is True
    assert cfg2.schema == "inventory"


def test_health_reports_storage_mode(monkeypatch):
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    client = TestClient(app)
    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["storageMode"] == "legacy"
    assert body["canonicalSchema"] is None

    monkeypatch.setenv("STORAGE_MODE", "canonical")
    monkeypatch.setenv("CANONICAL_DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    monkeypatch.setenv("CANONICAL_SCHEMA", "inventory")
    res2 = client.get("/health")
    assert res2.status_code == 200
    body2 = res2.json()
    assert body2["storageMode"] == "canonical"
    assert body2["canonicalSchema"] == "inventory"


def test_canonical_routes_enforce_jwt_tenant_and_storage_mode(monkeypatch):
    client = TestClient(app)
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    set_canonical_runtime(None)

    # Missing token -> 401
    assert client.get("/api/v1/canonical/status").status_code == 401

    token = _make_token("tenant-alpha")
    headers = {"Authorization": f"Bearer {token}"}

    # Tenant header mismatch -> 403
    res_mismatch = client.get(
        "/api/v1/canonical/status",
        headers={**headers, "X-Tenant-Id": "tenant-beta"},
    )
    assert res_mismatch.status_code == 403

    # Legacy mode -> 503
    assert client.get("/api/v1/canonical/status", headers=headers).status_code == 503

    # Canonical mode with injected runtime -> 200
    monkeypatch.setenv("STORAGE_MODE", "canonical")
    monkeypatch.setenv("CANONICAL_DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    monkeypatch.setenv("CANONICAL_SCHEMA", "inventory")

    fake_runtime = SimpleNamespace(
        schema="inventory",
        identity=SimpleNamespace(
            upsert_tenant=AsyncMock(
                return_value=CanonicalTenant(id="tenant-alpha", name="Alpha Co", source_metadata={})
            ),
            has_permission=AsyncMock(return_value=True),
        ),
        catalog_stock=SimpleNamespace(
            ensure_tenant_and_location=AsyncMock(return_value=None),
            upsert_product_and_variant=AsyncMock(return_value=None),
            assign_barcode=AsyncMock(return_value=None),
            get_variant_by_sku=AsyncMock(return_value={"id": "v-1", "sku": "SKU-1"}),
        ),
        journals_outbox=SimpleNamespace(),
        extended_features=SimpleNamespace(
            create_accounting_period=AsyncMock(
                return_value=SimpleNamespace(
                    tenant_id="tenant-alpha",
                    id="per-1",
                    name="2026-Q4",
                    start_date="2026-10-01",
                    end_date="2026-12-31",
                    status="OPEN",
                    closed_at=None,
                    closed_by=None,
                )
            ),
            get_serial_by_number=AsyncMock(return_value=None),
        ),
    )
    set_canonical_runtime(fake_runtime)
    try:
        res_status = client.get("/api/v1/canonical/status", headers=headers)
        assert res_status.status_code == 200
        assert res_status.json() == {"storageMode": "canonical", "canonicalSchema": "inventory"}

        res_tenant = client.post(
            "/api/v1/canonical/tenants",
            headers=headers,
            json={"name": "Alpha Co", "locationId": "loc-1", "locationName": "Main"},
        )
        assert res_tenant.status_code == 200
        assert res_tenant.json()["id"] == "tenant-alpha"
        fake_runtime.catalog_stock.ensure_tenant_and_location.assert_awaited_once()

        res_var = client.post(
            "/api/v1/canonical/catalog/variants",
            headers=headers,
            json={
                "productId": "p-1",
                "productName": "Widget",
                "variantId": "v-1",
                "sku": "SKU-1",
                "priceCents": 1500,
                "primaryBarcode": "BC-1",
            },
        )
        assert res_var.status_code == 200
        assert res_var.json()["variantId"] == "v-1"
        fake_runtime.catalog_stock.assign_barcode.assert_awaited_once_with(
            tenant_id="tenant-alpha",
            value="BC-1",
            variant_id="v-1",
            is_primary=True,
        )

        res_perm = client.get(
            "/api/v1/canonical/identity/users/u-1/permissions/inventory:write",
            headers=headers,
        )
        assert res_perm.status_code == 200
        assert res_perm.json()["allowed"] is True

        res_sn_404 = client.get("/api/v1/canonical/serials/MISSING", headers=headers)
        assert res_sn_404.status_code == 404
    finally:
        set_canonical_runtime(None)
