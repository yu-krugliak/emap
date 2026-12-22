"""Async SQLAlchemy engine and session helpers (using asyncpg)."""

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def make_engine(
    url: str, *, echo: bool = False, command_timeout_s: float | None = None
) -> AsyncEngine:
    """Create an async engine.

    ``command_timeout_s`` caps individual statements so a hung-but-reachable DB doesn't
    block writes forever and bypass our outage limit.
    """
    connect_args: dict[str, float] = {"timeout": 10}
    if command_timeout_s is not None:
        connect_args["command_timeout"] = command_timeout_s
    return create_async_engine(url, echo=echo, pool_pre_ping=True, connect_args=connect_args)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


def asyncpg_dsn(sqlalchemy_url: str) -> str:
    """Strip the SQLAlchemy driver prefix to get a raw asyncpg DSN (used for advisory locks and
    LISTEN).
    """
    return sqlalchemy_url.replace("postgresql+asyncpg://", "postgresql://", 1)
