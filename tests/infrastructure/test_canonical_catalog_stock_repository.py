from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.infrastructure.canonical import (
    CanonicalCatalogStockRepository,
    InsufficientStockError,
    OptimisticConcurrencyError,
)


def _make_result(first_val=None, mappings_first=None, mappings_one=None, mappings_all=None):
    res = MagicMock()
    res.first.return_value = first_val
    mappings = MagicMock()
    mappings.first.return_value = mappings_first
    mappings.one.return_value = mappings_one
    mappings.all.return_value = mappings_all if mappings_all is not None else []
    res.mappings.return_value = mappings
    return res


def _mock_session_cm(execute_side_effects):
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=execute_side_effects)
    tx_cm = AsyncMock()
    tx_cm.__aenter__.return_value = None
    tx_cm.__aexit__.return_value = None
    session.begin = MagicMock(return_value=tx_cm)

    session_cm = AsyncMock()
    session_cm.__aenter__.return_value = session
    session_cm.__aexit__.return_value = None
    return session, session_cm


def test_schema_validation():
    engine = MagicMock()
    repo = CanonicalCatalogStockRepository(engine, schema="inventory")
    assert repo.schema == "inventory"

    for bad in ("public", "pg_catalog", "information_schema", "bad-schema", "123"):
        with pytest.raises(ValueError):
            CanonicalCatalogStockRepository(engine, schema=bad)


@pytest.mark.asyncio
async def test_ensure_tenant_location_catalog_and_barcode():
    engine = MagicMock()
    repo = CanonicalCatalogStockRepository(engine, schema="inventory")

    session, cm = _mock_session_cm([_make_result(), _make_result(), _make_result()])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm):
        await repo.ensure_tenant_and_location("t1", "Tenant 1", "loc-1", "Main WH")
    assert session.execute.call_count == 3
    assert "set_config('inventory.tenant_id'" in str(session.execute.call_args_list[0].args[0])

    session2, cm2 = _mock_session_cm([_make_result(), _make_result(), _make_result()])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm2):
        await repo.upsert_product_and_variant("t1", "p1", "Prod", "v1", "SKU-1", "Var", 1250)
    assert session2.execute.call_count == 3

    session3, cm3 = _mock_session_cm([_make_result(), _make_result(), _make_result()])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm3):
        await repo.assign_barcode("t1", "BC-1", "v1", is_primary=True)
    assert session3.execute.call_count == 3

    with pytest.raises(ValueError):
        session4, cm4 = _mock_session_cm([])
        with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm4):
            await repo.ensure_tenant_and_location(" ", "Bad", "l1", "WH")


@pytest.mark.asyncio
async def test_get_stock_receive_dispatch_idempotency_and_errors():
    engine = MagicMock()
    repo = CanonicalCatalogStockRepository(engine, schema="inventory")
    stock_row = {
        "tenant_id": "t1",
        "variant_id": "v1",
        "sku": "SKU-1",
        "location_id": "loc-1",
        "quantity": Decimal("10.000000"),
        "allocated": Decimal("2.000000"),
        "in_transit": Decimal("0.000000"),
        "version": 1,
    }

    # get_stock_by_sku found & missing
    _, cm_get = _mock_session_cm([_make_result(), _make_result(mappings_first=stock_row)])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_get):
        got = await repo.get_stock_by_sku("t1", "SKU-1", "loc-1")
    assert got is not None and got.quantity == Decimal("10.000000")

    _, cm_none = _mock_session_cm([_make_result(), _make_result(mappings_first=None)])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_none):
        assert await repo.get_stock_by_sku("t1", "MISSING", "loc-1") is None

    # receive_stock validation
    with pytest.raises(ValueError):
        await repo.receive_stock("t1", "v1", "loc-1", 0, "m0")

    # receive_stock insert path (new stock row)
    _, cm_ins = _mock_session_cm([
        _make_result(),  # set_config
        _make_result(first_val=None),  # movement check
        _make_result(mappings_first=None),  # stock select FOR UPDATE
        _make_result(),  # insert stock
        _make_result(),  # insert movement
        _make_result(mappings_one=stock_row),  # load
    ])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_ins):
        rec = await repo.receive_stock("t1", "v1", "loc-1", 10, "m1")
    assert rec.version == 1

    # receive_stock idempotent replay
    _, cm_idem = _mock_session_cm([
        _make_result(),
        _make_result(first_val=("mv-1",)),
        _make_result(mappings_one=stock_row),
    ])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_idem):
        rec2 = await repo.receive_stock("t1", "v1", "loc-1", 10, "m1")
    assert rec2.quantity == Decimal("10.000000")

    # receive_stock version conflict on missing row and existing row
    _, cm_ver1 = _mock_session_cm([_make_result(), _make_result(first_val=None), _make_result(mappings_first=None)])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_ver1):
        with pytest.raises(OptimisticConcurrencyError):
            await repo.receive_stock("t1", "v1", "loc-1", 5, "m2", expected_version=2)

    _, cm_ver2 = _mock_session_cm([_make_result(), _make_result(first_val=None), _make_result(mappings_first=stock_row)])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_ver2):
        with pytest.raises(OptimisticConcurrencyError):
            await repo.receive_stock("t1", "v1", "loc-1", 5, "m3", expected_version=99)

    # receive_stock update existing row
    updated_row = {**stock_row, "quantity": Decimal("15.000000"), "version": 2}
    _, cm_upd = _mock_session_cm([
        _make_result(),
        _make_result(first_val=None),
        _make_result(mappings_first=stock_row),
        _make_result(),
        _make_result(),
        _make_result(mappings_one=updated_row),
    ])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_upd):
        rec3 = await repo.receive_stock("t1", "v1", "loc-1", 5, "m4", expected_version=1)
    assert rec3.version == 2

    # dispatch_stock validation, missing row, version mismatch, insufficient stock, happy path, idempotency
    with pytest.raises(ValueError):
        await repo.dispatch_stock("t1", "v1", "loc-1", -1, "d0")

    _, cm_dmiss = _mock_session_cm([_make_result(), _make_result(first_val=None), _make_result(mappings_first=None)])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_dmiss):
        with pytest.raises(InsufficientStockError):
            await repo.dispatch_stock("t1", "v1", "loc-1", 1, "d1")

    _, cm_dver = _mock_session_cm([_make_result(), _make_result(first_val=None), _make_result(mappings_first=stock_row)])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_dver):
        with pytest.raises(OptimisticConcurrencyError):
            await repo.dispatch_stock("t1", "v1", "loc-1", 1, "d2", expected_version=9)

    _, cm_dins = _mock_session_cm([_make_result(), _make_result(first_val=None), _make_result(mappings_first=stock_row)])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_dins):
        with pytest.raises(InsufficientStockError):
            await repo.dispatch_stock("t1", "v1", "loc-1", 9, "d3")  # available is 10-2=8

    dispatched_row = {**stock_row, "quantity": Decimal("7.000000"), "version": 2}
    _, cm_dok = _mock_session_cm([
        _make_result(),
        _make_result(first_val=None),
        _make_result(mappings_first=stock_row),
        _make_result(),
        _make_result(),
        _make_result(mappings_one=dispatched_row),
    ])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_dok):
        disp = await repo.dispatch_stock("t1", "v1", "loc-1", 3, "d4", expected_version=1)
    assert disp.quantity == Decimal("7.000000")

    _, cm_didem = _mock_session_cm([
        _make_result(),
        _make_result(first_val=("mv-d4",)),
        _make_result(mappings_one=dispatched_row),
    ])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_didem):
        disp2 = await repo.dispatch_stock("t1", "v1", "loc-1", 3, "d4")
    assert disp2.version == 2

    # list_movements
    mv_row = {
        "id": "mv-1",
        "mutation_id": "m1",
        "variant_id": "v1",
        "location_id": "loc-1",
        "quantity_delta": Decimal("10.000000"),
        "reason": "receive",
        "occurred_at": "2026-12-03T00:00:00Z",
    }
    _, cm_mv = _mock_session_cm([_make_result(), _make_result(mappings_all=[mv_row])])
    with patch("src.infrastructure.canonical.catalog_stock_repository.AsyncSession", return_value=cm_mv):
        mvs = await repo.list_movements("t1", "v1", "loc-1")
    assert len(mvs) == 1 and mvs[0]["quantity_delta"] == Decimal("10.000000")
