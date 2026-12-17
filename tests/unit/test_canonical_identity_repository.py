from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.infrastructure.canonical.identity_repository import (
    CanonicalIdentityRepository,
    CanonicalUser,
    CanonicalUserAuthorization,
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


def test_schema_validation_rejects_reserved_or_invalid():
    engine = MagicMock()
    for bad in ("public", "pg_catalog", "information_schema", "1bad", "inv;DROP"):
        with pytest.raises(ValueError):
            CanonicalIdentityRepository(engine, schema=bad)
    repo = CanonicalIdentityRepository(engine, schema="inventory")
    assert repo.schema == "inventory"


@pytest.mark.asyncio
async def test_create_user_normalizes_email_and_sets_rls():
    user_row = SimpleNamespace(
        tenant_id="t-1",
        id="u-1",
        email="alice@example.com",
        password_hash="$2b$12$hash",
        role="NONE",
        active=True,
        display_name="Alice",
        source_metadata='{"legacy": true}',
        created_at="2026-12-03T00:00:00+00:00",
    )
    res_insert = MagicMock()
    res_insert.fetchone.return_value = user_row

    session, cm = _mock_session_context([MagicMock(), res_insert])
    repo = CanonicalIdentityRepository(MagicMock(), schema="inventory")

    with patch(
        "src.infrastructure.canonical.identity_repository.AsyncSession",
        return_value=cm,
    ):
        user = await repo.create_user(
            "t-1",
            "u-1",
            "  ALICE@Example.COM ",
            "$2b$12$hash",
            display_name="Alice",
            source_metadata={"legacy": True},
        )

    assert user.email == "alice@example.com"
    assert user.role == "NONE"
    assert user.source_metadata == {"legacy": True}
    rls_sql = str(session.execute.call_args_list[0].args[0])
    assert "set_config('inventory.tenant_id'" in rls_sql
    insert_params = session.execute.call_args_list[1].args[1]
    assert insert_params["email"] == "alice@example.com"


@pytest.mark.asyncio
async def test_assign_and_revoke_role_updates_compatibility_projection():
    # Assign second role -> MULTIPLE
    roles_res = MagicMock()
    roles_res.fetchall.return_value = [("admin",), ("auditor",)]
    session, cm = _mock_session_context([MagicMock(), MagicMock(), roles_res, MagicMock()])
    repo = CanonicalIdentityRepository(MagicMock(), schema="inventory")

    with patch(
        "src.infrastructure.canonical.identity_repository.AsyncSession",
        return_value=cm,
    ):
        projected = await repo.assign_role_to_user("t-1", "u-1", "auditor")

    assert projected == "MULTIPLE"
    update_params = session.execute.call_args_list[3].args[1]
    assert update_params["role"] == "MULTIPLE"

    # Revoke back to 0 roles -> NONE
    del_res = MagicMock()
    del_res.rowcount = 1
    empty_roles = MagicMock()
    empty_roles.fetchall.return_value = []
    session2, cm2 = _mock_session_context([MagicMock(), del_res, empty_roles, MagicMock()])
    with patch(
        "src.infrastructure.canonical.identity_repository.AsyncSession",
        return_value=cm2,
    ):
        removed, projected2 = await repo.revoke_role_from_user("t-1", "u-1", "auditor")

    assert removed is True
    assert projected2 == "NONE"


@pytest.mark.asyncio
async def test_has_permission_queries_memberships_and_active_flag():
    hit = MagicMock()
    hit.fetchone.return_value = (1,)
    session, cm = _mock_session_context([MagicMock(), hit])
    repo = CanonicalIdentityRepository(MagicMock(), schema="inventory")

    with patch(
        "src.infrastructure.canonical.identity_repository.AsyncSession",
        return_value=cm,
    ):
        allowed = await repo.has_permission("t-1", "u-1", "inventory:write")

    assert allowed is True
    sql_text = str(session.execute.call_args_list[1].args[0])
    assert '"inventory"."user_roles"' in sql_text
    assert '"inventory"."role_permissions"' in sql_text
    assert "u.active = true" in sql_text


def test_user_authorization_denies_inactive_user_even_with_memberships():
    user = CanonicalUser(
        tenant_id="t-1",
        id="u-1",
        email="alice@example.com",
        password_hash="h",
        role="admin",
        active=False,
        display_name="Alice",
        source_metadata={},
    )
    auth = CanonicalUserAuthorization(user=user, roles=(), permissions=("inventory:write",))
    assert auth.has_permission("inventory:write") is False
