"""Canonical PostgreSQL (inventory schema) repository for Identity & RBAC.

Honors migrations 0001_identity_catalog_stock.sql and 0003_legacy_import_identity.sql:
- Forced tenant RLS via ``set_config('inventory.tenant_id', :tenant_id, true)``
- Normalized lowercase trimmed emails unique per tenant
- Full tenant-owned RBAC (``roles``, ``permissions``, ``role_permissions``, ``user_roles``)
- ``users.role`` maintained strictly as a compatibility projection (``NONE``,
  single ``role_id``, or ``MULTIPLE``) and NEVER trusted for authorization checks.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_SCHEMAS = {"public", "pg_catalog", "information_schema"}


def _normalize_email(email: str) -> str:
    normalized = (email or "").strip().lower()
    if not normalized:
        raise ValueError("email must be a non-empty string")
    return normalized


def _encode_metadata(metadata: Optional[dict[str, Any]]) -> str:
    if metadata is None:
        return "{}"
    if not isinstance(metadata, dict):
        raise ValueError("source_metadata must be a JSON object (dict)")
    return json.dumps(metadata)


def _decode_metadata(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        parsed = json.loads(raw)
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


@dataclass(frozen=True)
class CanonicalTenant:
    id: str
    name: str
    source_metadata: dict[str, Any]
    created_at: Optional[str] = None


@dataclass(frozen=True)
class CanonicalPermission:
    tenant_id: str
    id: str
    source_metadata: dict[str, Any]


@dataclass(frozen=True)
class CanonicalRole:
    tenant_id: str
    id: str
    name: str
    source_metadata: dict[str, Any]


@dataclass(frozen=True)
class CanonicalUser:
    tenant_id: str
    id: str
    email: str
    password_hash: str
    role: str
    active: bool
    display_name: Optional[str]
    source_metadata: dict[str, Any]
    created_at: Optional[str] = None


@dataclass(frozen=True)
class CanonicalUserAuthorization:
    user: CanonicalUser
    roles: tuple[CanonicalRole, ...]
    permissions: tuple[str, ...]

    def has_permission(self, permission_id: str) -> bool:
        return self.user.active and permission_id in self.permissions


class CanonicalIdentityRepository:
    """Explicit ``inventory.*`` repository for Identity & RBAC (migrations 0001 + 0003)."""

    def __init__(self, engine: AsyncEngine, schema: str = "inventory") -> None:
        if not _SCHEMA_RE.match(schema) or schema in _RESERVED_SCHEMAS:
            raise ValueError(f"Invalid canonical schema name: {schema!r}")
        self._engine = engine
        self._schema = schema

    @property
    def schema(self) -> str:
        return self._schema

    def _tbl(self, name: str) -> str:
        return f'"{self._schema}"."{name}"'

    async def _set_tenant_context(self, session: AsyncSession, tenant_id: str) -> None:
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id is required for canonical RLS context")
        await session.execute(
            text("SELECT set_config('inventory.tenant_id', :tenant_id, true)"),
            {"tenant_id": tenant_id},
        )

    @staticmethod
    def _row_to_tenant(row: Any) -> CanonicalTenant:
        return CanonicalTenant(
            id=str(row.id),
            name=str(row.name),
            source_metadata=_decode_metadata(row.source_metadata),
            created_at=str(row.created_at) if row.created_at is not None else None,
        )

    @staticmethod
    def _row_to_user(row: Any) -> CanonicalUser:
        return CanonicalUser(
            tenant_id=str(row.tenant_id),
            id=str(row.id),
            email=str(row.email),
            password_hash=str(row.password_hash),
            role=str(row.role),
            active=bool(row.active),
            display_name=str(row.display_name) if row.display_name is not None else None,
            source_metadata=_decode_metadata(row.source_metadata),
            created_at=str(row.created_at) if row.created_at is not None else None,
        )

    async def _sync_user_role_projection(
        self,
        session: AsyncSession,
        tenant_id: str,
        user_id: str,
    ) -> str:
        res = await session.execute(
            text(
                f"SELECT role_id FROM {self._tbl('user_roles')} "
                "WHERE tenant_id = :tenant_id AND user_id = :user_id "
                "ORDER BY role_id ASC"
            ),
            {"tenant_id": tenant_id, "user_id": user_id},
        )
        role_ids = [str(r[0]) for r in res.fetchall()]
        projected = (
            role_ids[0]
            if len(role_ids) == 1
            else ("MULTIPLE" if role_ids else "NONE")
        )
        await session.execute(
            text(
                f"UPDATE {self._tbl('users')} SET role = :role "
                "WHERE tenant_id = :tenant_id AND id = :user_id"
            ),
            {"role": projected, "tenant_id": tenant_id, "user_id": user_id},
        )
        return projected

    # ------------------------------------------------------------------
    # Tenants
    # ------------------------------------------------------------------

    async def upsert_tenant(
        self,
        tenant_id: str,
        name: str,
        source_metadata: Optional[dict[str, Any]] = None,
    ) -> CanonicalTenant:
        if not name or not name.strip():
            raise ValueError("tenant name must be non-empty")
        meta_json = _encode_metadata(source_metadata)
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('tenants')} (id, name, source_metadata) "
                        "VALUES (:id, :name, CAST(:source_metadata AS jsonb)) "
                        "ON CONFLICT (id) DO UPDATE "
                        "SET name = EXCLUDED.name, source_metadata = EXCLUDED.source_metadata "
                        "RETURNING id, name, source_metadata, created_at"
                    ),
                    {"id": tenant_id, "name": name, "source_metadata": meta_json},
                )
                return self._row_to_tenant(res.fetchone())

    async def get_tenant(self, tenant_id: str) -> Optional[CanonicalTenant]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT id, name, source_metadata, created_at "
                        f"FROM {self._tbl('tenants')} WHERE id = :id"
                    ),
                    {"id": tenant_id},
                )
                row = res.fetchone()
                return self._row_to_tenant(row) if row is not None else None

    # ------------------------------------------------------------------
    # Permissions & Roles
    # ------------------------------------------------------------------

    async def upsert_permission(
        self,
        tenant_id: str,
        permission_id: str,
        source_metadata: Optional[dict[str, Any]] = None,
    ) -> CanonicalPermission:
        if not permission_id or not permission_id.strip():
            raise ValueError("permission_id must be non-empty")
        meta_json = _encode_metadata(source_metadata)
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('permissions')} (tenant_id, id, source_metadata) "
                        "VALUES (:tenant_id, :id, CAST(:source_metadata AS jsonb)) "
                        "ON CONFLICT (tenant_id, id) DO UPDATE "
                        "SET source_metadata = EXCLUDED.source_metadata "
                        "RETURNING tenant_id, id, source_metadata"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": permission_id,
                        "source_metadata": meta_json,
                    },
                )
                row = res.fetchone()
                return CanonicalPermission(
                    tenant_id=str(row.tenant_id),
                    id=str(row.id),
                    source_metadata=_decode_metadata(row.source_metadata),
                )

    async def upsert_role(
        self,
        tenant_id: str,
        role_id: str,
        name: str,
        source_metadata: Optional[dict[str, Any]] = None,
    ) -> CanonicalRole:
        if not role_id or not role_id.strip():
            raise ValueError("role_id must be non-empty")
        if not name or not name.strip():
            raise ValueError("role name must be non-empty")
        meta_json = _encode_metadata(source_metadata)
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('roles')} (tenant_id, id, name, source_metadata) "
                        "VALUES (:tenant_id, :id, :name, CAST(:source_metadata AS jsonb)) "
                        "ON CONFLICT (tenant_id, id) DO UPDATE "
                        "SET name = EXCLUDED.name, source_metadata = EXCLUDED.source_metadata "
                        "RETURNING tenant_id, id, name, source_metadata"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": role_id,
                        "name": name,
                        "source_metadata": meta_json,
                    },
                )
                row = res.fetchone()
                return CanonicalRole(
                    tenant_id=str(row.tenant_id),
                    id=str(row.id),
                    name=str(row.name),
                    source_metadata=_decode_metadata(row.source_metadata),
                )

    async def grant_permission_to_role(
        self,
        tenant_id: str,
        role_id: str,
        permission_id: str,
        source_metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        meta_json = _encode_metadata(source_metadata)
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('role_permissions')} "
                        "(tenant_id, role_id, permission_id, source_metadata) "
                        "VALUES (:tenant_id, :role_id, :permission_id, CAST(:source_metadata AS jsonb)) "
                        "ON CONFLICT (tenant_id, role_id, permission_id) DO NOTHING"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "role_id": role_id,
                        "permission_id": permission_id,
                        "source_metadata": meta_json,
                    },
                )

    async def revoke_permission_from_role(
        self,
        tenant_id: str,
        role_id: str,
        permission_id: str,
    ) -> bool:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"DELETE FROM {self._tbl('role_permissions')} "
                        "WHERE tenant_id = :tenant_id AND role_id = :role_id "
                        "AND permission_id = :permission_id"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "role_id": role_id,
                        "permission_id": permission_id,
                    },
                )
                return (res.rowcount or 0) > 0

    async def list_role_permissions(
        self,
        tenant_id: str,
        role_id: str,
    ) -> list[str]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT permission_id FROM {self._tbl('role_permissions')} "
                        "WHERE tenant_id = :tenant_id AND role_id = :role_id "
                        "ORDER BY permission_id ASC"
                    ),
                    {"tenant_id": tenant_id, "role_id": role_id},
                )
                return [str(r[0]) for r in res.fetchall()]

    # ------------------------------------------------------------------
    # Users & Role Memberships
    # ------------------------------------------------------------------

    async def create_user(
        self,
        tenant_id: str,
        user_id: str,
        email: str,
        password_hash: str,
        *,
        role: str = "NONE",
        active: bool = True,
        display_name: Optional[str] = None,
        source_metadata: Optional[dict[str, Any]] = None,
    ) -> CanonicalUser:
        norm_email = _normalize_email(email)
        meta_json = _encode_metadata(source_metadata)
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('users')} "
                        "(tenant_id, id, email, password_hash, role, active, display_name, source_metadata) "
                        "VALUES (:tenant_id, :id, :email, :password_hash, :role, :active, :display_name, "
                        "CAST(:source_metadata AS jsonb)) "
                        "RETURNING tenant_id, id, email, password_hash, role, active, "
                        "display_name, source_metadata, created_at"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "id": user_id,
                        "email": norm_email,
                        "password_hash": password_hash,
                        "role": role,
                        "active": active,
                        "display_name": display_name,
                        "source_metadata": meta_json,
                    },
                )
                return self._row_to_user(res.fetchone())

    async def get_user_by_id(
        self,
        tenant_id: str,
        user_id: str,
    ) -> Optional[CanonicalUser]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT tenant_id, id, email, password_hash, role, active, "
                        f"display_name, source_metadata, created_at "
                        f"FROM {self._tbl('users')} "
                        "WHERE tenant_id = :tenant_id AND id = :id"
                    ),
                    {"tenant_id": tenant_id, "id": user_id},
                )
                row = res.fetchone()
                return self._row_to_user(row) if row is not None else None

    async def get_user_by_email(
        self,
        tenant_id: str,
        email: str,
    ) -> Optional[CanonicalUser]:
        norm_email = _normalize_email(email)
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT tenant_id, id, email, password_hash, role, active, "
                        f"display_name, source_metadata, created_at "
                        f"FROM {self._tbl('users')} "
                        "WHERE tenant_id = :tenant_id AND email = :email"
                    ),
                    {"tenant_id": tenant_id, "email": norm_email},
                )
                row = res.fetchone()
                return self._row_to_user(row) if row is not None else None

    async def set_user_active(
        self,
        tenant_id: str,
        user_id: str,
        active: bool,
    ) -> Optional[CanonicalUser]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"UPDATE {self._tbl('users')} SET active = :active "
                        "WHERE tenant_id = :tenant_id AND id = :id "
                        "RETURNING tenant_id, id, email, password_hash, role, active, "
                        "display_name, source_metadata, created_at"
                    ),
                    {"tenant_id": tenant_id, "id": user_id, "active": active},
                )
                row = res.fetchone()
                return self._row_to_user(row) if row is not None else None

    async def assign_role_to_user(
        self,
        tenant_id: str,
        user_id: str,
        role_id: str,
        source_metadata: Optional[dict[str, Any]] = None,
    ) -> str:
        """Assign role_id to user_id and return the updated users.role compatibility projection."""
        meta_json = _encode_metadata(source_metadata)
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                await session.execute(
                    text(
                        f"INSERT INTO {self._tbl('user_roles')} "
                        "(tenant_id, user_id, role_id, source_metadata) "
                        "VALUES (:tenant_id, :user_id, :role_id, CAST(:source_metadata AS jsonb)) "
                        "ON CONFLICT (tenant_id, user_id, role_id) DO NOTHING"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "user_id": user_id,
                        "role_id": role_id,
                        "source_metadata": meta_json,
                    },
                )
                return await self._sync_user_role_projection(session, tenant_id, user_id)

    async def revoke_role_from_user(
        self,
        tenant_id: str,
        user_id: str,
        role_id: str,
    ) -> tuple[bool, str]:
        """Revoke role_id from user_id; returns (removed, updated_role_projection)."""
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"DELETE FROM {self._tbl('user_roles')} "
                        "WHERE tenant_id = :tenant_id AND user_id = :user_id "
                        "AND role_id = :role_id"
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id, "role_id": role_id},
                )
                removed = (res.rowcount or 0) > 0
                projected = await self._sync_user_role_projection(session, tenant_id, user_id)
                return removed, projected

    async def get_user_authorization(
        self,
        tenant_id: str,
        user_id: str,
    ) -> Optional[CanonicalUserAuthorization]:
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                user_res = await session.execute(
                    text(
                        f"SELECT tenant_id, id, email, password_hash, role, active, "
                        f"display_name, source_metadata, created_at "
                        f"FROM {self._tbl('users')} "
                        "WHERE tenant_id = :tenant_id AND id = :id"
                    ),
                    {"tenant_id": tenant_id, "id": user_id},
                )
                user_row = user_res.fetchone()
                if user_row is None:
                    return None
                user = self._row_to_user(user_row)

                roles_res = await session.execute(
                    text(
                        f"SELECT r.tenant_id, r.id, r.name, r.source_metadata "
                        f"FROM {self._tbl('user_roles')} ur "
                        f"JOIN {self._tbl('roles')} r "
                        "  ON r.tenant_id = ur.tenant_id AND r.id = ur.role_id "
                        "WHERE ur.tenant_id = :tenant_id AND ur.user_id = :user_id "
                        "ORDER BY r.id ASC"
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id},
                )
                roles = tuple(
                    CanonicalRole(
                        tenant_id=str(r.tenant_id),
                        id=str(r.id),
                        name=str(r.name),
                        source_metadata=_decode_metadata(r.source_metadata),
                    )
                    for r in roles_res.fetchall()
                )

                perms_res = await session.execute(
                    text(
                        f"SELECT DISTINCT rp.permission_id "
                        f"FROM {self._tbl('user_roles')} ur "
                        f"JOIN {self._tbl('role_permissions')} rp "
                        "  ON rp.tenant_id = ur.tenant_id AND rp.role_id = ur.role_id "
                        "WHERE ur.tenant_id = :tenant_id AND ur.user_id = :user_id "
                        "ORDER BY rp.permission_id ASC"
                    ),
                    {"tenant_id": tenant_id, "user_id": user_id},
                )
                permissions = tuple(str(r[0]) for r in perms_res.fetchall())
                return CanonicalUserAuthorization(
                    user=user,
                    roles=roles,
                    permissions=permissions,
                )

    async def has_permission(
        self,
        tenant_id: str,
        user_id: str,
        permission_id: str,
    ) -> bool:
        """Authoritative RBAC check: active user + explicit user_roles/role_permissions join."""
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                await self._set_tenant_context(session, tenant_id)
                res = await session.execute(
                    text(
                        f"SELECT 1 "
                        f"FROM {self._tbl('users')} u "
                        f"JOIN {self._tbl('user_roles')} ur "
                        "  ON ur.tenant_id = u.tenant_id AND ur.user_id = u.id "
                        f"JOIN {self._tbl('role_permissions')} rp "
                        "  ON rp.tenant_id = ur.tenant_id AND rp.role_id = ur.role_id "
                        "WHERE u.tenant_id = :tenant_id "
                        "  AND u.id = :user_id "
                        "  AND u.active = true "
                        "  AND rp.permission_id = :permission_id "
                        "LIMIT 1"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "user_id": user_id,
                        "permission_id": permission_id,
                    },
                )
                return res.fetchone() is not None
