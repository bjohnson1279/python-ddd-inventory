from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from fastapi.testclient import TestClient

from src.infrastructure.auth.identity import jwt_secret
from src.infrastructure.canonical.extended_features_repository import (
    CanonicalAccountingPeriod,
    CanonicalCostAllocation,
    CanonicalCostConsumptionResult,
    CanonicalCostLayer,
    CanonicalKitComponent,
    CanonicalLot,
    CanonicalPurchaseOrder,
    CanonicalPurchaseOrderLine,
    CanonicalSerial,
    CanonicalSupplier,
    CanonicalTransfer,
    CanonicalTransferLine,
    ExtendedEntityNotFoundError,
    InsufficientCostLayersError,
)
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
    monkeypatch.delenv("DATABASE_URL", raising=False)
    # Without a PostgreSQL URL, gracefully falls back to legacy
    cfg = CanonicalStorageConfig.from_env()
    assert cfg.storage_mode == "legacy"
    assert cfg.is_canonical is False
    assert cfg.schema == "inventory"

    # With a PostgreSQL URL and STORAGE_MODE unset, defaults to canonical
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    cfg_default = CanonicalStorageConfig.from_env()
    assert cfg_default.storage_mode == "canonical"
    assert cfg_default.is_canonical is True

    # Explicit STORAGE_MODE=legacy overrides default
    monkeypatch.setenv("STORAGE_MODE", "legacy")
    cfg_legacy = CanonicalStorageConfig.from_env()
    assert cfg_legacy.storage_mode == "legacy"
    assert cfg_legacy.is_canonical is False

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
    monkeypatch.setenv("STORAGE_MODE", "legacy")
    monkeypatch.delenv("CANONICAL_DATABASE_URL", raising=False)
    client = TestClient(app)
    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["storageMode"] == "legacy"
    assert body["canonicalSchema"] is None

    monkeypatch.delenv("STORAGE_MODE", raising=False)
    monkeypatch.setenv("CANONICAL_DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    monkeypatch.setenv("CANONICAL_SCHEMA", "inventory")
    res2 = client.get("/health")
    assert res2.status_code == 200
    body2 = res2.json()
    assert body2["storageMode"] == "canonical"
    assert body2["canonicalSchema"] == "inventory"


def test_canonical_routes_enforce_jwt_tenant_and_storage_mode(monkeypatch):
    client = TestClient(app)
    monkeypatch.setenv("STORAGE_MODE", "legacy")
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


def test_canonical_extended_feature_routes_full_coverage(monkeypatch):
    client = TestClient(app)
    monkeypatch.setenv("STORAGE_MODE", "canonical")
    monkeypatch.setenv("CANONICAL_DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    monkeypatch.setenv("CANONICAL_SCHEMA", "inventory")

    token = _make_token("tenant-alpha")
    headers = {"Authorization": f"Bearer {token}"}

    period_open = CanonicalAccountingPeriod(
        tenant_id="tenant-alpha",
        id="per-1",
        name="2026-Q4",
        start_date="2026-10-01",
        end_date="2026-12-31",
        status="OPEN",
    )
    period_closed = CanonicalAccountingPeriod(
        tenant_id="tenant-alpha",
        id="per-1",
        name="2026-Q4",
        start_date="2026-10-01",
        end_date="2026-12-31",
        status="CLOSED",
        closed_at="2026-12-31T23:59:59Z",
        closed_by="u-admin",
    )
    layer = CanonicalCostLayer(
        tenant_id="tenant-alpha",
        id="cl-1",
        variant_id="v-1",
        location_id="loc-1",
        method="FIFO",
        initial_quantity=Decimal("10.0000"),
        remaining_quantity=Decimal("10.0000"),
        unit_cost_cents=500,
        currency="USD",
        version=1,
    )
    consumption = CanonicalCostConsumptionResult(
        consumed_quantity=Decimal("4.0000"),
        total_cost_cents=2000,
        allocations=(
            CanonicalCostAllocation(
                layer_id="cl-1",
                quantity=Decimal("4.0000"),
                unit_cost_cents=500,
            ),
        ),
    )
    lot = CanonicalLot(
        tenant_id="tenant-alpha",
        id="lot-1",
        variant_id="v-1",
        location_id="loc-1",
        lot_number="LOT-001",
        quantity=Decimal("25.0000"),
        status="ACTIVE",
    )
    serial = CanonicalSerial(
        tenant_id="tenant-alpha",
        id="sn-1",
        variant_id="v-1",
        location_id="loc-1",
        lot_id="lot-1",
        serial_number="SN-001",
        status="AVAILABLE",
        unit_cost_cents=500,
        currency="USD",
    )
    kit_comp = CanonicalKitComponent(
        tenant_id="tenant-alpha",
        kit_variant_id="v-kit",
        component_variant_id="v-1",
        quantity=Decimal("2.0000"),
    )
    supplier = CanonicalSupplier(
        tenant_id="tenant-alpha",
        id="sup-1",
        code="ACME",
        name="Acme Corp",
        email="ops@acme.test",
        currency="USD",
        active=True,
    )
    po = CanonicalPurchaseOrder(
        tenant_id="tenant-alpha",
        id="po-1",
        supplier_id="sup-1",
        location_id="loc-1",
        po_number="PO-001",
        status="SUBMITTED",
        currency="USD",
        lines=(
            CanonicalPurchaseOrderLine(
                id="pol-1",
                variant_id="v-1",
                ordered_quantity=Decimal("10.0000"),
                received_quantity=Decimal("0.0000"),
                unit_cost_cents=500,
            ),
        ),
    )
    po_received = CanonicalPurchaseOrder(
        tenant_id="tenant-alpha",
        id="po-1",
        supplier_id="sup-1",
        location_id="loc-1",
        po_number="PO-001",
        status="RECEIVED",
        currency="USD",
        lines=(
            CanonicalPurchaseOrderLine(
                id="pol-1",
                variant_id="v-1",
                ordered_quantity=Decimal("10.0000"),
                received_quantity=Decimal("10.0000"),
                unit_cost_cents=500,
            ),
        ),
    )
    transfer = CanonicalTransfer(
        tenant_id="tenant-alpha",
        id="tr-1",
        from_location_id="loc-1",
        to_location_id="loc-2",
        status="IN_TRANSIT",
        lines=(
            CanonicalTransferLine(
                id="trl-1",
                variant_id="v-1",
                quantity=Decimal("5.0000"),
                received_quantity=Decimal("0.0000"),
            ),
        ),
    )
    transfer_received = CanonicalTransfer(
        tenant_id="tenant-alpha",
        id="tr-1",
        from_location_id="loc-1",
        to_location_id="loc-2",
        status="RECEIVED",
        lines=(
            CanonicalTransferLine(
                id="trl-1",
                variant_id="v-1",
                quantity=Decimal("5.0000"),
                received_quantity=Decimal("5.0000"),
            ),
        ),
    )

    ext = SimpleNamespace(
        create_accounting_period=AsyncMock(return_value=period_open),
        close_accounting_period=AsyncMock(side_effect=[period_closed, None]),
        get_accounting_period=AsyncMock(side_effect=[period_closed, None]),
        add_cost_layer=AsyncMock(return_value=layer),
        consume_cost_layers=AsyncMock(
            side_effect=[consumption, InsufficientCostLayersError("insufficient layers")]
        ),
        upsert_lot=AsyncMock(return_value=lot),
        register_serial=AsyncMock(return_value=serial),
        get_serial_by_number=AsyncMock(side_effect=[serial, None]),
        set_kit_component=AsyncMock(return_value=kit_comp),
        list_kit_components=AsyncMock(return_value=[kit_comp]),
        upsert_supplier=AsyncMock(return_value=supplier),
        create_purchase_order=AsyncMock(return_value=po),
        receive_purchase_order_line=AsyncMock(
            side_effect=[po_received, ExtendedEntityNotFoundError("PO not found")]
        ),
        get_purchase_order=AsyncMock(side_effect=[po_received, None]),
        create_transfer=AsyncMock(return_value=transfer),
        receive_transfer_line=AsyncMock(
            side_effect=[transfer_received, ExtendedEntityNotFoundError("Transfer not found")]
        ),
        get_transfer=AsyncMock(side_effect=[transfer_received, None]),
    )
    fake_runtime = SimpleNamespace(
        schema="inventory",
        identity=SimpleNamespace(),
        catalog_stock=SimpleNamespace(),
        journals_outbox=SimpleNamespace(),
        extended_features=ext,
    )
    set_canonical_runtime(fake_runtime)
    try:
        # Periods
        assert client.post(
            "/api/v1/canonical/periods",
            headers=headers,
            json={"id": "per-1", "name": "2026-Q4", "startDate": "2026-10-01", "endDate": "2026-12-31"},
        ).status_code == 200
        assert client.post(
            "/api/v1/canonical/periods/per-1/close",
            headers=headers,
            json={"closedBy": "u-admin"},
        ).status_code == 200
        assert client.post(
            "/api/v1/canonical/periods/missing/close",
            headers=headers,
            json={"closedBy": "u-admin"},
        ).status_code == 404
        assert client.get("/api/v1/canonical/periods/per-1", headers=headers).status_code == 200
        assert client.get("/api/v1/canonical/periods/missing", headers=headers).status_code == 404

        # Cost layers
        assert client.post(
            "/api/v1/canonical/cost-layers",
            headers=headers,
            json={
                "id": "cl-1",
                "variantId": "v-1",
                "locationId": "loc-1",
                "quantity": 10,
                "unitCostCents": 500,
            },
        ).status_code == 200
        r_consume = client.post(
            "/api/v1/canonical/cost-layers/consume",
            headers=headers,
            json={"variantId": "v-1", "locationId": "loc-1", "quantity": 4, "method": "FIFO"},
        )
        assert r_consume.status_code == 200
        assert r_consume.json()["total_cost_cents"] == 2000
        assert client.post(
            "/api/v1/canonical/cost-layers/consume",
            headers=headers,
            json={"variantId": "v-1", "locationId": "loc-1", "quantity": 999},
        ).status_code == 409

        # Lots & Serials
        assert client.post(
            "/api/v1/canonical/lots",
            headers=headers,
            json={
                "id": "lot-1",
                "variantId": "v-1",
                "locationId": "loc-1",
                "lotNumber": "LOT-001",
                "quantity": 25,
            },
        ).status_code == 200
        assert client.post(
            "/api/v1/canonical/serials",
            headers=headers,
            json={
                "id": "sn-1",
                "variantId": "v-1",
                "serialNumber": "SN-001",
                "locationId": "loc-1",
                "lotId": "lot-1",
            },
        ).status_code == 200
        assert client.get("/api/v1/canonical/serials/SN-001", headers=headers).status_code == 200
        assert client.get("/api/v1/canonical/serials/MISSING", headers=headers).status_code == 404

        # Kits
        assert client.post(
            "/api/v1/canonical/kits/components",
            headers=headers,
            json={"kitVariantId": "v-kit", "componentVariantId": "v-1", "quantity": 2},
        ).status_code == 200
        r_kit = client.get("/api/v1/canonical/kits/v-kit/components", headers=headers)
        assert r_kit.status_code == 200
        assert len(r_kit.json()) == 1

        # Suppliers & Purchase Orders
        assert client.post(
            "/api/v1/canonical/suppliers",
            headers=headers,
            json={"id": "sup-1", "code": "ACME", "name": "Acme Corp", "email": "ops@acme.test"},
        ).status_code == 200
        assert client.post(
            "/api/v1/canonical/purchase-orders",
            headers=headers,
            json={
                "id": "po-1",
                "supplierId": "sup-1",
                "locationId": "loc-1",
                "poNumber": "PO-001",
                "lines": [{"variantId": "v-1", "orderedQuantity": 10, "unitCostCents": 500}],
            },
        ).status_code == 200
        assert client.post(
            "/api/v1/canonical/purchase-orders/po-1/receive",
            headers=headers,
            json={"variantId": "v-1", "quantity": 10},
        ).status_code == 200
        assert client.post(
            "/api/v1/canonical/purchase-orders/missing/receive",
            headers=headers,
            json={"variantId": "v-1", "quantity": 10},
        ).status_code == 404
        assert client.get("/api/v1/canonical/purchase-orders/po-1", headers=headers).status_code == 200
        assert client.get("/api/v1/canonical/purchase-orders/missing", headers=headers).status_code == 404

        # Transfers
        assert client.post(
            "/api/v1/canonical/transfers",
            headers=headers,
            json={
                "id": "tr-1",
                "fromLocationId": "loc-1",
                "toLocationId": "loc-2",
                "lines": [{"variantId": "v-1", "quantity": 5}],
            },
        ).status_code == 200
        assert client.post(
            "/api/v1/canonical/transfers/tr-1/receive",
            headers=headers,
            json={"variantId": "v-1", "quantity": 5},
        ).status_code == 200
        assert client.post(
            "/api/v1/canonical/transfers/missing/receive",
            headers=headers,
            json={"variantId": "v-1", "quantity": 5},
        ).status_code == 404
        assert client.get("/api/v1/canonical/transfers/tr-1", headers=headers).status_code == 200
        assert client.get("/api/v1/canonical/transfers/missing", headers=headers).status_code == 404
    finally:
        set_canonical_runtime(None)
