"""Async SQLAlchemy database session management."""

import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings
from app.core.install_id import INSTALL_ID_FILENAME, get_install_id
from app.db.schema_upgrade import (
    add_missing_register_columns,
    add_missing_uid_columns,
    backfill_uids,
)
from app.models.base import Base

settings = get_settings()
logger = structlog.get_logger()

# How long a write waits for another writer before it fails (per connection).
_BUSY_TIMEOUT_MS = 5000
# Size the write-ahead log is cut back to after a checkpoint. While a long reader holds it the
# log grows with every commit; without a limit the file keeps its largest size for good.
_JOURNAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024
# Whether the WAL switch has already been reported as failing (reported once per failure streak).
_wal_failure_reported = False


def _try_wal(dbapi_connection: Any, record: Any) -> None:
    """Switch the file to write-ahead logging; never raises, never waits.

    In the default rollback-journal mode one long reader (an integrity check, a dump, a copy)
    blocks every write for as long as it reads; in WAL mode readers and the writer do not block
    each other. The mode is stored in the file. Switching needs a moment with no other lock on
    the database: while another process reads or writes, SQLite refuses with "database is
    locked". The connection is then used as it is and the switch is tried again on its next
    checkout.
    """
    global _wal_failure_reported
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA busy_timeout = 0")
        try:
            cursor.execute("PRAGMA journal_mode = WAL")
            mode = str(cursor.fetchone()[0]).lower()
        except sqlite3.Error as exc:
            mode = f"unchanged ({exc})"
        finally:
            cursor.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    finally:
        cursor.close()
    if mode in ("wal", "memory"):
        record.info["journal_ok"] = True
        if _wal_failure_reported:
            _wal_failure_reported = False
            logger.warning("Local database switched to WAL mode")
        return
    if not _wal_failure_reported:
        _wal_failure_reported = True
        logger.error(
            "Local database not in WAL mode: a long reader blocks writes; retried on next use",
            journal_mode=mode,
        )


def _sqlite_on_connect(dbapi_connection: Any, record: Any) -> None:
    """Every new connection: wait for locks instead of failing, and try WAL mode."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        cursor.execute(f"PRAGMA journal_size_limit = {_JOURNAL_SIZE_LIMIT_BYTES}")
    finally:
        cursor.close()
    _try_wal(dbapi_connection, record)


def _sqlite_on_checkout(dbapi_connection: Any, record: Any, _proxy: Any) -> None:
    if not record.info.get("journal_ok"):
        _try_wal(dbapi_connection, record)


def build_engine(url: str, echo: bool = False) -> AsyncEngine:
    """The application engine; SQLite connections get ``_sqlite_on_connect``."""
    built = create_async_engine(
        url,
        echo=echo,
        connect_args={"check_same_thread": False},  # Required for SQLite
    )
    if built.dialect.name == "sqlite":
        event.listen(built.sync_engine, "connect", _sqlite_on_connect)
        event.listen(built.sync_engine, "checkout", _sqlite_on_checkout)
    return built


engine = build_engine(settings.database_url, echo=settings.database_echo)

# Session factory
async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def init_db() -> None:
    """Initialize database tables."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # create_all never alters an existing table: add newer columns (expand only).
        await conn.run_sync(add_missing_register_columns)
        await conn.run_sync(add_missing_uid_columns)
        logger.info("Data directory", data_dir=str(Path(settings.data_dir).resolve()))
        try:
            install_id = get_install_id(settings.data_dir)
        except (RuntimeError, OSError) as exc:
            # Safe state: keep reading and storing locally, only the platform link degrades.
            # The file is left untouched; identifiers stay NULL until it is restored.
            logger.error(
                "Install id unusable: identifier backfill skipped",
                path=str(Path(settings.data_dir) / INSTALL_ID_FILENAME),
                error_type=type(exc).__name__,
            )
        else:
            await conn.run_sync(lambda sync_conn: backfill_uids(sync_conn, install_id))

    # Seed default admin user if not exists
    async with async_session_factory() as session:
        from sqlalchemy import select

        from app.core.security import hash_password

        # Import dynamically to avoid circular imports during startup
        from app.models.user import User, UserRole

        result = await session.execute(select(User).limit(1))
        if not result.scalar_one_or_none():
            admin = User(
                username="admin",
                email="admin@datak.local",
                password_hash=hash_password("admin"),
                role=UserRole.ADMIN.value,
                is_active=True
            )
            session.add(admin)
            await session.commit()


async def close_db() -> None:
    """Close database connections."""
    await engine.dispose()


@asynccontextmanager
async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """Get async database session as context manager."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency for FastAPI to get database session."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
