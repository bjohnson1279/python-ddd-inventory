"""Transport-neutral, idempotent stock mutations for STORAGE_MODE=canonical.

Every call needs an idempotency key: the ``Idempotency-Key`` header, or ``mutationId`` in the
body. When both are sent they must match. The first call with a key applies the change; a retry
with the same key and the same request answers 200 with the original outcome, ``replayed: true``
and an ``Idempotent-Replayed: true`` header, and changes nothing. A key reused for a different
request answers 422. The tenant comes from the verified token; a body tenantId naming another
tenant is refused with 403.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from src.infrastructure.canonical.catalog_stock_repository import (
    CanonicalCatalogStockRepository,
    CanonicalStockMutation,
    IdempotencyKeyReuseError,
    InsufficientStockError,
    InvalidIdempotencyKeyError,
    OptimisticConcurrencyError,
)

IDEMPOTENCY_KEY_HEADER = "idempotency-key"
IDEMPOTENT_REPLAYED_HEADER = "Idempotent-Replayed"

# Scan contexts that move stock, and the direction each one moves it.
SCAN_DIRECTIONS = {"receiving": "receive", "receive": "receive", "pos": "dispatch", "dispatch": "dispatch"}


def stock_mutations_use_canonical_storage(env: Optional[Mapping[str, str]] = None) -> bool:
    """Scans and direct stock mutations use the shared schema only with STORAGE_MODE=canonical."""
    env = os.environ if env is None else env
    return (env.get("STORAGE_MODE") or "").strip().lower() == "canonical"


@dataclass
class StockMutationResult:
    status: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)


def _error(status: int, message: str) -> StockMutationResult:
    return StockMutationResult(status, {"error": message})


def key_from(header_key: Any, body: Mapping[str, Any]) -> tuple[Optional[str], Optional[StockMutationResult]]:
    from_header = header_key.strip() if isinstance(header_key, str) and header_key.strip() else None
    raw_body = body.get("mutationId", body.get("idempotencyKey"))
    from_body = raw_body.strip() if isinstance(raw_body, str) and raw_body.strip() else None
    if from_header and from_body and from_header != from_body:
        return None, _error(400, "Idempotency-Key header and mutationId disagree")
    return from_header or from_body, None


def stock_json(stock: CanonicalStockMutation) -> dict[str, Any]:
    return {
        "tenantId": stock.tenant_id,
        "variantId": stock.variant_id,
        "sku": stock.sku,
        "locationId": stock.location_id,
        "quantity": str(stock.quantity),
        "allocated": str(stock.allocated),
        "inTransit": str(stock.in_transit),
        "version": int(stock.version),
        "mutationId": stock.mutation_id,
        "replayed": stock.replayed,
    }


class CanonicalStockMutationHandler:
    def __init__(self, repo: CanonicalCatalogStockRepository) -> None:
        self._repo = repo

    @staticmethod
    def _guard(auth_tenant_id: Optional[str], body: Mapping[str, Any]) -> Optional[StockMutationResult]:
        if not isinstance(auth_tenant_id, str) or not auth_tenant_id.strip():
            return _error(401, "Invalid or missing authenticated tenant context")
        claimed = body.get("tenantId", body.get("tenant_id"))
        if claimed not in (None, "") and claimed != auth_tenant_id:
            return _error(403, "Tenant ID mismatch")
        return None

    @staticmethod
    def _ok(stock: CanonicalStockMutation, **extra: Any) -> StockMutationResult:
        headers = {IDEMPOTENT_REPLAYED_HEADER: "true"} if stock.replayed else {}
        return StockMutationResult(200, {**stock_json(stock), **extra}, headers)

    @staticmethod
    def _from_error(exc: Exception) -> StockMutationResult:
        if isinstance(exc, InvalidIdempotencyKeyError):
            return _error(400, str(exc))
        if isinstance(exc, IdempotencyKeyReuseError):
            return _error(422, str(exc))
        if isinstance(exc, (OptimisticConcurrencyError, InsufficientStockError)):
            return _error(409, str(exc))
        if isinstance(exc, ValueError) and "quantity must be positive" in str(exc):
            return _error(400, str(exc))
        raise exc

    async def _move(self, direction: str, **params: Any) -> CanonicalStockMutation:
        if direction == "receive":
            return await self._repo.receive_stock(**params)
        return await self._repo.dispatch_stock(**params)

    async def mutate(self, direction: str, auth_tenant_id: Optional[str], header_key: Any,
                     body: Mapping[str, Any]) -> StockMutationResult:
        denied = self._guard(auth_tenant_id, body)
        if denied:
            return denied
        key, error = key_from(header_key, body)
        if error:
            return error
        if not isinstance(body.get("variantId"), str) or not isinstance(body.get("locationId"), str):
            return _error(400, "variantId and locationId are required")
        expected = body.get("expectedVersion")
        try:
            stock = await self._move(
                direction, tenant_id=auth_tenant_id, variant_id=body["variantId"], location_id=body["locationId"],
                quantity=body.get("quantity"), mutation_id=key, reason=body.get("reason") or direction,
                expected_version=int(expected) if expected is not None else None,
            )
        except Exception as exc:  # noqa: BLE001 - mapped or re-raised by _from_error
            return self._from_error(exc)
        return self._ok(stock)

    async def scan(self, auth_tenant_id: Optional[str], header_key: Any, body: Mapping[str, Any]) -> StockMutationResult:
        """Applies a barcode scan: ``receiving`` receives and ``pos`` dispatches ``scannedAmount``
        of the scanned variant at ``locationId``. Accepts the client's scan body."""
        denied = self._guard(auth_tenant_id, body)
        if denied:
            return denied
        key, error = key_from(header_key, body)
        if error:
            return error
        barcode = body.get("barcodeValue", body.get("rawScan"))
        context = str(body.get("context") or "").lower()
        direction = SCAN_DIRECTIONS.get(context)
        if not isinstance(barcode, str) or not barcode.strip():
            return _error(400, "barcodeValue is required")
        if direction is None:
            return _error(400, f"Scan context '{context}' does not move stock; use receiving or pos")
        amount = body.get("scannedAmount", body.get("quantity"))
        location = body.get("locationId")
        location = location if isinstance(location, str) and location.strip() else "default"
        try:
            variant = await self._repo.find_variant_by_barcode(auth_tenant_id, barcode.strip())
            if variant is None:
                return _error(404, "Barcode not registered")
            stock = await self._move(
                direction, tenant_id=auth_tenant_id, variant_id=variant[0], location_id=location,
                quantity=amount, mutation_id=key, reason=f"scan:{context}", expected_version=None,
            )
        except Exception as exc:  # noqa: BLE001 - mapped or re-raised by _from_error
            return self._from_error(exc)
        try:
            change = float(amount)
        except (TypeError, ValueError):
            change = 0.0
        return self._ok(
            stock,
            status="REPLAYED" if stock.replayed else "APPLIED",
            barcodeValue=barcode.strip(),
            context=context,
            matchedSku=variant[1],
            quantityChange=change if direction == "receive" else -change,
            referenceId=key,
        )
