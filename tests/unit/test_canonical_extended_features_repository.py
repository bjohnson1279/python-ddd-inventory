from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.infrastructure.canonical.extended_features_repository import (
    CanonicalExtendedFeaturesRepository,
    InsufficientCostLayersError,
)


def _mock_session_context(execute_side_effect):
    session = MagicMock()
    session.execute = AsyncMock(side_effect=execute_side_effect)
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = tx

    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    return session, cm


def test_schema_validation_rejects_reserved():
    for bad in ("public", "pg_catalog", "1bad"):
        with pytest.raises(ValueError):
            CanonicalExtendedFeaturesRepository(MagicMock(), schema=bad)
    assert CanonicalExtendedFeaturesRepository(MagicMock(), schema="inventory").schema == "inventory"


@pytest.mark.asyncio
async def test_create_accounting_period_passes_true_date_objects():
    row = SimpleNamespace(
        tenant_id="t-1",
        id="p-q4",
        name="2026 Q4",
        start_date=date(2026, 10, 1),
        end_date=date(2026, 12, 31),
        status="OPEN",
        closed_at=None,
        closed_by=None,
    )
    res = MagicMock()
    res.fetchone.return_value = row
    session, cm = _mock_session_context([MagicMock(), res])
    repo = CanonicalExtendedFeaturesRepository(MagicMock(), schema="inventory")

    with patch("src.infrastructure.canonical.extended_features_repository.AsyncSession", return_value=cm):
        period = await repo.create_accounting_period("t-1", "p-q4", "2026 Q4", "2026-10-01", "2026-12-31")

    assert period.status == "OPEN"
    params = session.execute.call_args_list[1].args[1]
    assert isinstance(params["start_date"], date)
    assert isinstance(params["end_date"], date)


@pytest.mark.asyncio
async def test_consume_cost_layers_fifo_and_insufficient_error():
    layers_res = MagicMock()
    layers_res.fetchall.return_value = [
        SimpleNamespace(id="l-1", remaining_quantity=Decimal("4"), unit_cost_cents=100),
        SimpleNamespace(id="l-2", remaining_quantity=Decimal("5"), unit_cost_cents=200),
    ]
    session, cm = _mock_session_context([MagicMock(), layers_res, MagicMock(), MagicMock()])
    repo = CanonicalExtendedFeaturesRepository(MagicMock(), schema="inventory")

    with patch("src.infrastructure.canonical.extended_features_repository.AsyncSession", return_value=cm):
        result = await repo.consume_cost_layers("t-1", "v-1", "loc-1", 6, method="FIFO")

    assert result.consumed_quantity == Decimal("6")
    assert result.total_cost_cents == 4 * 100 + 2 * 200
    assert [(a.layer_id, a.quantity) for a in result.allocations] == [
        ("l-1", Decimal("4")),
        ("l-2", Decimal("2")),
    ]

    empty_res = MagicMock()
    empty_res.fetchall.return_value = []
    _, cm2 = _mock_session_context([MagicMock(), empty_res])
    with patch("src.infrastructure.canonical.extended_features_repository.AsyncSession", return_value=cm2):
        with pytest.raises(InsufficientCostLayersError):
            await repo.consume_cost_layers("t-1", "v-1", "loc-1", 3)


@pytest.mark.asyncio
async def test_receive_purchase_order_line_transitions_status_to_received():
    upd_res = MagicMock()
    upd_res.rowcount = 1
    lines_res = MagicMock()
    lines_res.fetchall.return_value = [
        SimpleNamespace(id="pol-1", variant_id="v-1", ordered_quantity=Decimal("10"), received_quantity=Decimal("10"), unit_cost_cents=500),
    ]
    po_res = MagicMock()
    po_res.fetchone.return_value = SimpleNamespace(
        tenant_id="t-1",
        id="po-1",
        supplier_id="sup-1",
        location_id="loc-1",
        po_number="PO-1",
        status="RECEIVED",
        currency="USD",
    )
    session, cm = _mock_session_context([MagicMock(), upd_res, lines_res, po_res])
    repo = CanonicalExtendedFeaturesRepository(MagicMock(), schema="inventory")

    with patch("src.infrastructure.canonical.extended_features_repository.AsyncSession", return_value=cm):
        po = await repo.receive_purchase_order_line("t-1", "po-1", "v-1", 10)

    assert po.status == "RECEIVED"
    assert session.execute.call_args_list[3].args[1]["status"] == "RECEIVED"
