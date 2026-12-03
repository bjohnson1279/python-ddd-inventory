from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.infrastructure.canonical import (
    CanonicalJournalsOutboxRepository,
    JournalBalanceError,
    JournalNotFoundError,
)


def _res(first_val=None, scalar_val=None, mappings_first=None, mappings_one=None, mappings_all=None):
    r = MagicMock()
    r.first.return_value = first_val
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


def test_schema_and_line_validation():
    engine = MagicMock()
    repo = CanonicalJournalsOutboxRepository(engine, schema="inventory")
    assert repo.schema == "inventory"

    with pytest.raises(ValueError):
        CanonicalJournalsOutboxRepository(engine, schema="public")

    with pytest.raises(JournalBalanceError):
        repo._validate_lines([{"side": "DEBIT", "amount_cents": 100}])

    with pytest.raises(JournalBalanceError):
        repo._validate_lines([
            {"side": "DEBIT", "amount_cents": 0},
            {"side": "CREDIT", "amount_cents": 0},
        ])

    with pytest.raises(JournalBalanceError):
        repo._validate_lines([
            {"side": "DEBIT", "amount_cents": 100},
            {"side": "INVALID", "amount_cents": 100},
        ])

    with pytest.raises(JournalBalanceError):
        repo._validate_lines([
            {"side": "DEBIT", "amount_cents": 100},
            {"side": "CREDIT", "amount_cents": 50},
        ])


@pytest.mark.asyncio
async def test_post_get_and_reverse_journal():
    engine = MagicMock()
    repo = CanonicalJournalsOutboxRepository(engine)

    hdr = {
        "tenant_id": "t1",
        "id": "j1",
        "number": 1,
        "entry_date": "2026-12-03",
        "description": "Sale",
        "accounting_method": "ACCRUAL",
        "currency": "USD",
        "status": "POSTED",
        "source_id": "src-1",
        "reversal_of": None,
        "reference_id": "ref-1",
        "actor_id": "actor-1",
        "kind": "MANUAL",
    }
    lines = [
        {"id": "l1", "account_code": "1000", "account_name": "Cash", "account_category": "ASSET", "side": "DEBIT", "amount_cents": 500, "memo": None},
        {"id": "l2", "account_code": "4000", "account_name": "Rev", "account_category": "REVENUE", "side": "CREDIT", "amount_cents": 500, "memo": None},
    ]

    # post_journal happy path
    _, cm_post = _cm([
        _res(),  # set_config
        _res(first_val=None),  # source_id check
        _res(),  # advisory lock
        _res(scalar_val=1),  # next number
        _res(),  # insert header
        _res(),  # insert line 1
        _res(),  # insert line 2
        _res(),  # update status=POSTED
        _res(mappings_one=hdr),  # load header
        _res(mappings_all=lines),  # load lines
    ])
    with patch("src.infrastructure.canonical.journals_outbox_repository.AsyncSession", return_value=cm_post):
        j = await repo.post_journal("t1", "j1", "2026-12-03", "Sale", "ACCRUAL", "USD", "actor-1", "MANUAL", lines, source_id="src-1")
    assert j.status == "POSTED" and j.number == 1 and len(j.lines) == 2

    # post_journal idempotent source_id
    _, cm_idem = _cm([_res(), _res(first_val=("j1",)), _res(mappings_one=hdr), _res(mappings_all=lines)])
    with patch("src.infrastructure.canonical.journals_outbox_repository.AsyncSession", return_value=cm_idem):
        j2 = await repo.post_journal("t1", "j1-dup", "2026-12-03", "Sale", "ACCRUAL", "USD", "actor-1", "MANUAL", lines, source_id="src-1")
    assert j2.id == "j1"

    # get_journal missing + reverse_journal missing
    _, cm_miss = _cm([_res(), _res(mappings_first=None)])
    with patch("src.infrastructure.canonical.journals_outbox_repository.AsyncSession", return_value=cm_miss):
        with pytest.raises(JournalNotFoundError):
            await repo.reverse_journal("t1", "missing", "rev-1", "2026-12-03", "actor-1")

    # reverse_journal happy path
    rev_hdr = {**hdr, "id": "rev-1", "number": 2, "kind": "REVERSAL", "reversal_of": "j1", "source_id": None}
    rev_lines = [
        {**lines[0], "id": "rl1", "side": "CREDIT"},
        {**lines[1], "id": "rl2", "side": "DEBIT"},
    ]
    _, cm_get = _cm([_res(), _res(mappings_first=hdr), _res(mappings_all=lines)])
    _, cm_rev = _cm([
        _res(), _res(), _res(scalar_val=2), _res(), _res(), _res(), _res(),
        _res(mappings_one=rev_hdr), _res(mappings_all=rev_lines),
    ])
    with patch("src.infrastructure.canonical.journals_outbox_repository.AsyncSession", side_effect=[cm_get, cm_rev]):
        rev = await repo.reverse_journal("t1", "j1", "rev-1", "2026-12-03", "actor-1")
    assert rev.reversal_of == "j1" and rev.kind == "REVERSAL"


@pytest.mark.asyncio
async def test_outbox_append_lease_and_publish():
    engine = MagicMock()
    repo = CanonicalJournalsOutboxRepository(engine)

    with pytest.raises(ValueError):
        await repo.append_outbox_event("t1", "s1", "Stock", "v1", "Received", "not-a-dict")  # type: ignore[arg-type]

    _, cm_app = _cm([_res(), _res(), _res(scalar_val=1), _res(), _res()])
    with patch("src.infrastructure.canonical.journals_outbox_repository.AsyncSession", return_value=cm_app):
        ev = await repo.append_outbox_event("t1", "stock-stream", "Stock", "v1", "StockReceived", {"qty": 10}, event_id="ev-1")
    assert ev.sequence == 1 and ev.status == "PENDING"

    # lease empty
    _, cm_empty = _cm([_res(), _res(mappings_first=None)])
    with patch("src.infrastructure.canonical.journals_outbox_repository.AsyncSession", return_value=cm_empty):
        assert await repo.lease_next_outbox_event("t1", "tok-1") is None

    # lease found
    leased_row = {
        "tenant_id": "t1",
        "id": "ev-1",
        "stream_id": "stock-stream",
        "sequence": 1,
        "aggregate_type": "Stock",
        "aggregate_id": "v1",
        "event_type": "StockReceived",
        "payload": '{"qty": 10}',
        "status": "INFLIGHT",
        "attempts": 1,
        "cycle_attempts": 1,
        "version": 1,
        "lease_token": "tok-1",
    }
    _, cm_lease = _cm([_res(), _res(mappings_first={"id": "ev-1", "version": 0}), _res(mappings_one=leased_row)])
    with patch("src.infrastructure.canonical.journals_outbox_repository.AsyncSession", return_value=cm_lease):
        leased = await repo.lease_next_outbox_event("t1", "tok-1")
    assert leased is not None and leased.status == "INFLIGHT" and leased.payload == {"qty": 10}

    # mark published fenced ok & stale
    _, cm_pub = _cm([_res(), _res(first_val=("ev-1",))])
    with patch("src.infrastructure.canonical.journals_outbox_repository.AsyncSession", return_value=cm_pub):
        assert await repo.mark_outbox_published("t1", "ev-1", "tok-1") is True

    _, cm_stale = _cm([_res(), _res(first_val=None)])
    with patch("src.infrastructure.canonical.journals_outbox_repository.AsyncSession", return_value=cm_stale):
        assert await repo.mark_outbox_published("t1", "ev-1", "wrong-tok") is False
