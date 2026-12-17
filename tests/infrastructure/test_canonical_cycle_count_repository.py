"""SQL-shape checks only. Real isolation under forced RLS and a NOBYPASSRLS role is proven by the
parent repository's tests/harness/test_canonical_cycle_counts.py against PostgreSQL 16."""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.infrastructure.canonical import (
    CanonicalCycleCountRepository,
    CycleCountNotFoundError,
    CycleCountStateError,
    CycleCountValidationError,
)


def _res(mappings_first=None, mappings_one=None, mappings_all=None, scalar_val=None):
    r = MagicMock()
    r.scalar.return_value = scalar_val
    m = MagicMock()
    m.first.return_value = mappings_first
    m.one.return_value = mappings_one
    m.all.return_value = mappings_all if mappings_all is not None else []
    r.mappings.return_value = m
    return r


def _cm(effects):
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=effects)
    tx = AsyncMock()
    tx.__aenter__.return_value = None
    tx.__aexit__.return_value = None
    session.begin = MagicMock(return_value=tx)
    cm = AsyncMock()
    cm.__aenter__.return_value = session
    cm.__aexit__.return_value = None
    return session, cm


def _row(status="PENDING", location_id="loc-main"):
    return {
        "tenant_id": "t1", "id": "cc-1", "name": "Count", "status": status, "abc_class": "A",
        "zone": None, "location_id": location_id, "is_blind": False, "created_by": None,
        "created_at": "2026-12-09T00:00:00+00:00",
        "completed_at": "2026-12-09T01:00:00+00:00" if status == "COMPLETED" else None,
        "version": 1 if status == "COMPLETED" else 0,
    }


def _sql(session, i):
    return str(session.execute.await_args_list[i].args[0])


def test_rejects_reserved_schema_and_bad_input():
    with pytest.raises(ValueError):
        CanonicalCycleCountRepository(MagicMock(), schema="public")
    repo = CanonicalCycleCountRepository(MagicMock())
    with pytest.raises(CycleCountValidationError):
        import asyncio

        asyncio.run(repo.submit("t1", "cc-1", [{"sku": "S", "countedQuantity": -1}]))


@pytest.mark.asyncio
async def test_start_sets_tenant_context_and_inserts_pending():
    repo = CanonicalCycleCountRepository(MagicMock(), schema="inventory")
    session, cm = _cm([_res(), _res(mappings_one=_row())])
    with patch("src.infrastructure.canonical.cycle_count_repository.AsyncSession", return_value=cm):
        count = await repo.start("t1", " Count ", count_id="cc-1", location_id="loc-main")
    assert count.tenant_id == "t1" and count.status == "PENDING" and count.location_id == "loc-main"
    assert "set_config" in _sql(session, 0)
    assert session.execute.await_args_list[0].args[1] == {"tenant_id": "t1"}
    assert 'INSERT INTO "inventory"."cycle_counts"' in _sql(session, 1)
    assert session.execute.await_args_list[1].args[1]["name"] == "Count"

    with pytest.raises(CycleCountValidationError):
        await repo.start("t1", "x", abc_class="Z")


@pytest.mark.asyncio
async def test_submit_reconciles_stock_with_movement_and_line():
    repo = CanonicalCycleCountRepository(MagicMock(), schema="inventory")
    session, cm = _cm([
        _res(),  # set_config
        _res(mappings_first=_row()),
        _res(scalar_val="var-1"),
        _res(mappings_first={"quantity": Decimal("10.000000"), "allocated": Decimal("0"), "version": 1}),
        _res(),  # UPDATE stock
        _res(),  # INSERT movement
        _res(),  # INSERT line
        _res(mappings_one=_row("COMPLETED")),
    ])
    with patch("src.infrastructure.canonical.cycle_count_repository.AsyncSession", return_value=cm):
        count, lines = await repo.submit("t1", "cc-1", [{"sku": "SKU-1", "countedQuantity": 8}])
    assert count.status == "COMPLETED"
    assert lines[0].previous_quantity == Decimal("10") and lines[0].counted_quantity == Decimal("8")
    assert lines[0].location_id == "loc-main" and lines[0].stock_movement_id
    assert "FOR UPDATE" in _sql(session, 1)
    movement = session.execute.await_args_list[5]
    assert "stock_movements" in str(movement.args[0]) and movement.args[1]["delta"] == Decimal("-2")


@pytest.mark.asyncio
async def test_submit_skips_movement_when_count_matches():
    repo = CanonicalCycleCountRepository(MagicMock())
    session, cm = _cm([
        _res(),
        _res(mappings_first=_row()),
        _res(scalar_val="var-1"),
        _res(mappings_first={"quantity": Decimal("8.000000"), "allocated": Decimal("0"), "version": 1}),
        _res(),
        _res(),
        _res(mappings_one=_row("COMPLETED")),
    ])
    with patch("src.infrastructure.canonical.cycle_count_repository.AsyncSession", return_value=cm):
        _, lines = await repo.submit("t1", "cc-1", [{"sku": "SKU-1", "countedQuantity": "8"}])
    assert lines[0].stock_movement_id is None
    assert not any("stock_movements" in str(c.args[0]) for c in session.execute.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "effects, lines, error",
    [
        ([_res(), _res(mappings_first=None)], [], CycleCountNotFoundError),
        ([_res(), _res(mappings_first=_row("COMPLETED"))], [], CycleCountStateError),
        ([_res(), _res(mappings_first=_row()), _res(scalar_val=None)], [{"sku": "NOPE", "countedQuantity": 1}],
         CycleCountNotFoundError),
        ([_res(), _res(mappings_first=_row()), _res(scalar_val="var-1"),
          _res(mappings_first={"quantity": Decimal("10"), "allocated": Decimal("5"), "version": 1})],
         [{"sku": "SKU-1", "countedQuantity": 4}], CycleCountStateError),
    ],
)
async def test_submit_refusals(effects, lines, error):
    repo = CanonicalCycleCountRepository(MagicMock())
    _, cm = _cm(effects)
    with patch("src.infrastructure.canonical.cycle_count_repository.AsyncSession", return_value=cm):
        with pytest.raises(error):
            await repo.submit("t1", "cc-1", lines)
