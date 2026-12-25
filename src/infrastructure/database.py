from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool
from sqlalchemy import text
from fastapi import Header, Request, HTTPException, status
import os


def is_serverless_env() -> bool:
    return bool(os.getenv("AWS_LAMBDA_FUNCTION_NAME")) or os.getenv("SERVERLESS", "").lower() == "true"


# Security: Do not add fallback default credentials here to prevent hardcoded secrets
DATABASE_URL = os.getenv('DATABASE_URL')
if not DATABASE_URL:
    raise ValueError("DATABASE_URL environment variable is not set")
if DATABASE_URL.startswith('postgresql://'):
    DATABASE_URL = DATABASE_URL.replace('postgresql://', 'postgresql+asyncpg://', 1)

_engine_kwargs: dict = {"echo": False}
if is_serverless_env():
    _engine_kwargs["poolclass"] = NullPool
    if DATABASE_URL.startswith("postgresql+asyncpg://"):
        _engine_kwargs["connect_args"] = {"statement_cache_size": 0}

engine = create_async_engine(DATABASE_URL, **_engine_kwargs)
async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

Base = declarative_base()

async def get_db_session(request: Request, x_tenant_id: str = Header(default=None)):
    # Mitigate Tenant Authorization Bypass (IDOR)
    user_tenant = getattr(request.state, "tenant_id", None)

    if x_tenant_id and user_tenant and x_tenant_id != user_tenant:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant ID mismatch: You are not authorized to access this tenant's data."
        )

    if x_tenant_id and not user_tenant:
        raise HTTPException(status_code=401, detail='Invalid or missing token')
    # Explicit row scopes are enforced by repositories. Do not redirect models
    # into unprovisioned schemas or leak a session setting through pooled connections.
    async with async_session() as session:
        if user_tenant and session.bind.dialect.name == 'postgresql':
            await session.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {'tenant': user_tenant})
        yield session
