"""HTTP contract of idempotent canonical stock mutations and the canonical /barcodes/scan route.

The repository is replaced by an in-memory fake that keeps one outcome per idempotency key and
raises the real errors, so these tests pin status codes, headers and response shapes. Storage
behaviour under forced RLS, across restarts and under racing retries is covered by the parent
repository's tests/harness/test_canonical_stock_idempotency.py against PostgreSQL 16.
"""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.infrastructure.canonical.catalog_stock_repository import (
    CanonicalStockMutation,
    IdempotencyKeyReuseError,
    InsufficientStockError,
    OptimisticConcurrencyError,
    normalize_idempotency_key,
)
from src.infrastructure.canonical.stock_mutation_handler import (
    CanonicalStockMutationHandler,
    key_from,
    stock_mutations_use_canonical_storage,
)
from src.presentation import canonical_router as cr


class FakeStock:
    def __init__(self):
        self.quantity = Decimal("0")
        self.version = 0
        self.outcomes: dict[str, tuple[tuple, CanonicalStockMutation]] = {}
        self.fail_with: Exception | None = None

    async def _move(self, sign, tenant_id, variant_id, location_id, quantity, mutation_id, reason, expected_version):
        if self.fail_with:
            raise self.fail_with
        key = normalize_idempotency_key(mutation_id)
        try:
            qty = Decimal(str(quantity))
        except ArithmeticError:
            raise ValueError("receive quantity must be positive")
        if qty <= 0:
            raise ValueError("receive quantity must be positive")
        request = (variant_id, location_id, sign * qty)
        if key in self.outcomes:
            prior, outcome = self.outcomes[key]
            if prior != request:
                raise IdempotencyKeyReuseError(f"Idempotency key {key} was already used for a different stock mutation")
            return replace(outcome, replayed=True)
        if self.quantity + sign * qty < 0:
            raise InsufficientStockError("Insufficient available stock")
        self.quantity += sign * qty
        self.version += 1
        outcome = CanonicalStockMutation(tenant_id, variant_id, "SKU-1", location_id, self.quantity, Decimal("0"),
                                         Decimal("0"), self.version, key, False)
        self.outcomes[key] = (request, outcome)
        return outcome

    async def receive_stock(self, **kw):
        return await self._move(1, **kw)

    async def dispatch_stock(self, **kw):
        return await self._move(-1, **kw)

    async def find_variant_by_barcode(self, tenant_id, value):
        return ("v-1", "SKU-1") if value == "BC-1" else None


@pytest.fixture
def fake(monkeypatch):
    repo = FakeStock()
    monkeypatch.setattr(cr, "get_canonical_runtime", lambda: SimpleNamespace(catalog_stock=repo))
    monkeypatch.setenv("STORAGE_MODE", "canonical")
    return repo


BASE = "/api/v1/canonical/stock"
MOVE = {"variantId": "v-1", "locationId": "loc-1", "quantity": 10}


def test_receive_and_dispatch_replay_by_key(client, fake):
    first = client.post(f"{BASE}/receive", json=MOVE, headers={"Idempotency-Key": "r-1"})
    assert first.status_code == 200, first.text
    assert first.json()["replayed"] is False and first.json()["quantity"] == "10" and first.json()["version"] == 1
    assert "idempotent-replayed" not in first.headers

    retry = client.post(f"{BASE}/receive", json=MOVE, headers={"Idempotency-Key": "r-1"})
    assert retry.status_code == 200 and retry.json()["replayed"] is True and retry.json()["version"] == 1
    assert retry.headers["idempotent-replayed"] == "true"
    assert fake.quantity == 10, "a retry changes nothing"

    assert client.post(f"{BASE}/receive", json={**MOVE, "quantity": 11}, headers={"Idempotency-Key": "r-1"}).status_code == 422
    assert client.post(f"{BASE}/dispatch", json=MOVE, headers={"Idempotency-Key": "r-1"}).status_code == 422
    assert client.post(f"{BASE}/receive", json=MOVE).status_code == 400
    assert client.post(f"{BASE}/receive", json={**MOVE, "mutationId": "a"}, headers={"Idempotency-Key": "b"}).status_code == 400
    assert client.post(f"{BASE}/receive", json={**MOVE, "mutationId": "body-key"}).status_code == 200
    assert client.post(f"{BASE}/receive", json={**MOVE, "quantity": 0}, headers={"Idempotency-Key": "z"}).status_code == 400
    assert client.post(f"{BASE}/receive", json={"quantity": 1}, headers={"Idempotency-Key": "z"}).status_code == 400
    assert client.post(f"{BASE}/receive", json={**MOVE, "tenantId": "tenant-2"}, headers={"Idempotency-Key": "z"}).status_code == 403
    assert client.post(f"{BASE}/dispatch", json={**MOVE, "quantity": 500}, headers={"Idempotency-Key": "d-1"}).status_code == 409
    ok = client.post(f"{BASE}/dispatch", json={**MOVE, "quantity": 1}, headers={"Idempotency-Key": "d-1"})
    assert ok.status_code == 200 and ok.json()["quantity"] == "19", "a failed attempt leaves its key unused"


def test_unexpected_errors_propagate(fake):
    fake.fail_with = OptimisticConcurrencyError("stale")
    handler = CanonicalStockMutationHandler(fake)

    async def run():
        assert (await handler.mutate("receive", "t", "k", MOVE)).status == 409
        fake.fail_with = RuntimeError("db down")
        with pytest.raises(RuntimeError):
            await handler.mutate("receive", "t", "k", MOVE)
        assert (await handler.mutate("receive", "", "k", MOVE)).status == 401

    import asyncio
    asyncio.run(run())


def test_key_and_mode_helpers():
    assert key_from(" h ", {}) == ("h", None)
    assert key_from(None, {"idempotencyKey": " b "}) == ("b", None)
    assert key_from("a", {"mutationId": "b"})[1].status == 400
    assert key_from(None, {})[0] is None
    assert stock_mutations_use_canonical_storage({"STORAGE_MODE": " Canonical "})
    assert not stock_mutations_use_canonical_storage({"DATABASE_URL": "postgresql://x"})


def _scan_app(roles):
    app = FastAPI()

    @app.middleware("http")
    async def auth(request: Request, call_next):
        request.state.claims = {"tenantId": "tenant-1", "sub": "u-1"}
        request.state.roles = roles
        return await call_next(request)

    app.include_router(cr.scan_router, prefix="/api")
    return TestClient(app)


def test_canonical_scan_route(fake):
    scan = _scan_app(["WAREHOUSE_OPERATOR"])
    body = {"barcodeValue": "BC-1", "context": "receiving", "scannedAmount": 5, "locationId": "loc-1",
            "actualQuantity": 5, "actorId": "ignored"}
    first = scan.post("/api/barcodes/scan", json=body, headers={"Idempotency-Key": "s-1"})
    assert first.status_code == 200, first.text
    assert first.json() | {} == {**first.json(), "status": "APPLIED", "matchedSku": "SKU-1", "quantityChange": 5.0,
                                 "referenceId": "s-1", "quantity": "5"}
    again = scan.post("/api/barcodes/scan", json={**body, "mutationId": "s-1"})
    assert again.json()["status"] == "REPLAYED" and again.headers["idempotent-replayed"] == "true"
    pos = scan.post("/api/barcodes/scan", json={**body, "context": "pos", "scannedAmount": 2, "locationId": ""},
                    headers={"Idempotency-Key": "s-2"})
    assert pos.status_code == 200 and pos.json()["quantityChange"] == -2.0 and pos.json()["locationId"] == "default"

    assert scan.post("/api/barcodes/scan", json={**body, "barcodeValue": "BC-404"}, headers={"Idempotency-Key": "x"}).status_code == 404
    assert scan.post("/api/barcodes/scan", json={**body, "barcodeValue": ""}, headers={"Idempotency-Key": "x"}).status_code == 400
    assert scan.post("/api/barcodes/scan", json={**body, "context": "cycle_count"}, headers={"Idempotency-Key": "x"}).status_code == 400
    assert scan.post("/api/barcodes/scan", json=body).status_code == 400
    assert scan.post("/api/barcodes/scan", json={**body, "scannedAmount": "lots"}, headers={"Idempotency-Key": "x"}).status_code == 400
    assert scan.post("/api/barcodes/scan", json={**body, "tenantId": "tenant-2"}, headers={"Idempotency-Key": "x"}).status_code == 403
    assert scan.post("/api/barcodes/scan", content=b"not json", headers={"Idempotency-Key": "x"}).status_code == 400

    viewer = _scan_app(["VIEWER"])
    assert viewer.post("/api/barcodes/scan", json=body, headers={"Idempotency-Key": "s-3"}).status_code == 403
