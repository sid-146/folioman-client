"""Lightweight schema initialization and version tracking."""

from __future__ import annotations

import asyncio
import logging
import threading
from weakref import WeakKeyDictionary

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from folioman_client.db.models import Base, SchemaVersion

logger = logging.getLogger(__name__)

CURRENT_SCHEMA_VERSION = 1

_REGISTRY_GUARD = threading.Lock()
_INITIALIZED_ENGINES: WeakKeyDictionary[AsyncEngine, int] = WeakKeyDictionary()
_ENGINE_LOCKS: WeakKeyDictionary[
    AsyncEngine, WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]
] = WeakKeyDictionary()
_URL_LOCKS: dict[str, WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


def _get_engine_lock(engine: AsyncEngine) -> asyncio.Lock:
    """Return an asyncio.Lock scoped to the database target and active event loop.

    File/network URLs serialize across distinct engine instances targeting the same
    database on the same loop; in-memory engines serialize per engine instance.
    """
    loop = asyncio.get_running_loop()
    db_url = engine.url.render_as_string(hide_password=False)
    is_memory = ":memory:" in db_url or "mode=memory" in db_url

    with _REGISTRY_GUARD:
        if is_memory:
            loop_locks = _ENGINE_LOCKS.get(engine)
            if loop_locks is None:
                loop_locks = WeakKeyDictionary()
                _ENGINE_LOCKS[engine] = loop_locks
        else:
            loop_locks = _URL_LOCKS.get(db_url)
            if loop_locks is None:
                loop_locks = WeakKeyDictionary()
                _URL_LOCKS[db_url] = loop_locks

        lock = loop_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            loop_locks[loop] = lock
        return lock


def is_schema_initialized(engine: AsyncEngine) -> bool:
    """Return True if ``engine`` has already passed schema initialization."""
    with _REGISTRY_GUARD:
        return engine in _INITIALIZED_ENGINES


def _mark_initialized(engine: AsyncEngine, version: int) -> None:
    with _REGISTRY_GUARD:
        _INITIALIZED_ENGINES[engine] = version


async def _init_schema_unlocked(engine: AsyncEngine) -> int:
    async with engine.begin() as conn:
        # Create all declared tables
        await conn.run_sync(Base.metadata.create_all)

        # Check existing schema version
        stmt = select(SchemaVersion.version).where(SchemaVersion.id == 1)
        result = await conn.execute(stmt)
        current_version = result.scalar_one_or_none()

        if current_version is None:
            # First initialization; savepoint protects concurrent cross-loop/engine races
            try:
                async with conn.begin_nested():
                    await conn.execute(
                        SchemaVersion.__table__.insert().values(
                            id=1,
                            version=CURRENT_SCHEMA_VERSION,
                        )
                    )
                logger.info(
                    "Initialized Folioman database schema to version %d",
                    CURRENT_SCHEMA_VERSION,
                )
            except IntegrityError:
                pass
            _mark_initialized(engine, CURRENT_SCHEMA_VERSION)
            return CURRENT_SCHEMA_VERSION

        if current_version < CURRENT_SCHEMA_VERSION:
            logger.info(
                "Upgrading database schema from version %d to %d",
                current_version,
                CURRENT_SCHEMA_VERSION,
            )
            # Future version patches will be executed here incrementally
            await conn.execute(
                SchemaVersion.__table__.update()
                .where(SchemaVersion.id == 1)
                .values(version=CURRENT_SCHEMA_VERSION)
            )

        _mark_initialized(engine, CURRENT_SCHEMA_VERSION)
        return CURRENT_SCHEMA_VERSION


async def init_schema(engine: AsyncEngine) -> int:
    """Ensure database schema is created and up to date.

    Idempotently creates all tables if they do not exist and registers the initial
    schema version. Serialized per engine on the active event loop.

    Args:
        engine: The target SQLAlchemy AsyncEngine.

    Returns:
        The active schema version integer.
    """
    lock = _get_engine_lock(engine)
    async with lock:
        return await _init_schema_unlocked(engine)


async def ensure_schema(engine: AsyncEngine) -> int:
    """Initialize database schema once per engine instance.

    Fast-paths via an in-memory per-engine guard once initialized, avoiding
    repeated DDL checks and write transactions on subsequent operations.
    Concurrent callers on an uninitialized engine are serialized safely.

    Args:
        engine: The target SQLAlchemy AsyncEngine.

    Returns:
        The active schema version integer.
    """
    with _REGISTRY_GUARD:
        cached = _INITIALIZED_ENGINES.get(engine)
    if cached is not None:
        return cached

    lock = _get_engine_lock(engine)
    async with lock:
        with _REGISTRY_GUARD:
            cached = _INITIALIZED_ENGINES.get(engine)
        if cached is not None:
            return cached
        return await _init_schema_unlocked(engine)


async def get_schema_version(engine: AsyncEngine) -> int | None:
    """Return the currently recorded schema version or None if uninitialized."""
    async with engine.connect() as conn:
        try:
            stmt = select(SchemaVersion.version).where(SchemaVersion.id == 1)
            result = await conn.execute(stmt)
            return result.scalar_one_or_none()
        except Exception:
            return None


__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "ensure_schema",
    "get_schema_version",
    "init_schema",
    "is_schema_initialized",
]
