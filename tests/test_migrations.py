"""Tests for schema initialization, table generation, and schema version tracking."""

from __future__ import annotations

import asyncio
import gc
import weakref
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import inspect

from folioman_client.db import migrations
from folioman_client.db.engine import create_folioman_engine
from folioman_client.db.migrations import (
    CURRENT_SCHEMA_VERSION,
    ensure_schema,
    get_schema_version,
    init_schema,
    is_schema_initialized,
)
from folioman_client.db.models import SchemaVersion
from folioman_client.services.ledger_service import LedgerService
from folioman_client.services.nav_service import NAVService


@pytest.mark.asyncio
async def test_uninitialized_database_version_is_none() -> None:
    engine = create_folioman_engine("sqlite+aiosqlite:///:memory:")
    version = await get_schema_version(engine)
    assert version is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_init_schema_creates_tables_and_sets_version() -> None:
    engine = create_folioman_engine("sqlite+aiosqlite:///:memory:")

    version = await init_schema(engine)
    assert version == CURRENT_SCHEMA_VERSION

    # Verify get_schema_version returns the active version
    recorded_version = await get_schema_version(engine)
    assert recorded_version == CURRENT_SCHEMA_VERSION

    # Verify all expected tables exist
    expected_tables = {
        "_schema_version",
        "ref_schemes",
        "ref_isins",
        "ref_grandfathering_navs",
        "ref_meta",
        "amcs",
        "securities",
        "nav_history",
        "corporate_action_references",
        "fx_rates",
        "families",
        "investors",
        "folios",
        "transactions",
        "holdings",
        "partial_blocks",
        "investor_values",
        "applied_corporate_actions",
        "security_integrity_statuses",
        "import_jobs",
        "import_quarantines",
    }

    async with engine.connect() as conn:
        tables = await conn.run_sync(
            lambda sync_conn: inspect(sync_conn).get_table_names()
        )
        for expected in expected_tables:
            assert (
                expected in tables
            ), f"Expected table '{expected}' not found in created schema."

    await engine.dispose()


@pytest.mark.asyncio
async def test_init_schema_is_idempotent() -> None:
    engine = create_folioman_engine("sqlite+aiosqlite:///:memory:")

    # First run
    v1 = await init_schema(engine)
    assert v1 == CURRENT_SCHEMA_VERSION

    # Second run should execute cleanly without error and return same version
    v2 = await init_schema(engine)
    assert v2 == CURRENT_SCHEMA_VERSION

    await engine.dispose()


@pytest.mark.asyncio
async def test_init_schema_upgrades_older_version() -> None:
    engine = create_folioman_engine("sqlite+aiosqlite:///:memory:")

    # Initial init
    await init_schema(engine)

    # Manually downgrade recorded version to 0
    async with engine.begin() as conn:
        await conn.execute(
            SchemaVersion.__table__.update()
            .where(SchemaVersion.id == 1)
            .values(version=0)
        )

    # Verify it is 0
    downgraded = await get_schema_version(engine)
    assert downgraded == 0

    # Running init_schema should detect older version and update to CURRENT_SCHEMA_VERSION
    upgraded = await init_schema(engine)
    assert upgraded == CURRENT_SCHEMA_VERSION

    current = await get_schema_version(engine)
    assert current == CURRENT_SCHEMA_VERSION

    await engine.dispose()


@pytest.mark.asyncio
async def test_ensure_schema_initializes_once_per_engine() -> None:
    engine = create_folioman_engine("sqlite+aiosqlite:///:memory:")
    assert is_schema_initialized(engine) is False

    real_unlocked = migrations._init_schema_unlocked
    call_count = 0

    async def _counting_init(eng):
        nonlocal call_count
        call_count += 1
        return await real_unlocked(eng)

    with patch.object(migrations, "_init_schema_unlocked", side_effect=_counting_init):
        for _ in range(5):
            version = await ensure_schema(engine)
            assert version == CURRENT_SCHEMA_VERSION

    assert call_count == 1
    assert is_schema_initialized(engine) is True
    assert await get_schema_version(engine) == CURRENT_SCHEMA_VERSION
    await engine.dispose()


@pytest.mark.asyncio
async def test_ensure_schema_concurrent_startup_same_engine() -> None:
    engine = create_folioman_engine("sqlite+aiosqlite:///:memory:")
    real_unlocked = migrations._init_schema_unlocked
    call_count = 0

    async def _counting_init(eng):
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.01)
        return await real_unlocked(eng)

    with patch.object(migrations, "_init_schema_unlocked", side_effect=_counting_init):
        versions = await asyncio.gather(*(ensure_schema(engine) for _ in range(20)))

    assert versions == [CURRENT_SCHEMA_VERSION] * 20
    assert call_count == 1
    assert is_schema_initialized(engine) is True
    await engine.dispose()


@pytest.mark.asyncio
async def test_ensure_schema_concurrent_separate_engines_same_db(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "concurrent_init.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    engines = [create_folioman_engine(db_url) for _ in range(5)]

    try:
        versions = await asyncio.gather(*(ensure_schema(eng) for eng in engines))
        assert versions == [CURRENT_SCHEMA_VERSION] * 5
        for eng in engines:
            assert is_schema_initialized(eng) is True
            assert await get_schema_version(eng) == CURRENT_SCHEMA_VERSION
    finally:
        for eng in engines:
            await eng.dispose()


@pytest.mark.asyncio
async def test_ensure_schema_tracks_engines_independently_and_releases_weakrefs() -> (
    None
):
    engine1 = create_folioman_engine("sqlite+aiosqlite:///:memory:")
    engine2 = create_folioman_engine("sqlite+aiosqlite:///:memory:")

    await ensure_schema(engine1)
    assert is_schema_initialized(engine1) is True
    assert is_schema_initialized(engine2) is False

    await ensure_schema(engine2)
    assert is_schema_initialized(engine2) is True

    ref1 = weakref.ref(engine1)
    await engine1.dispose()
    del engine1
    gc.collect()
    assert ref1() is None

    await engine2.dispose()


@pytest.mark.asyncio
async def test_read_only_crud_does_not_reinitialize_schema() -> None:
    engine = create_folioman_engine("sqlite+aiosqlite:///:memory:")
    await ensure_schema(engine)

    ledger = LedgerService(engine=engine)
    nav = NAVService(engine=engine)
    inv = await ledger.create_investor(name="Test Investor")

    with patch.object(
        migrations, "_init_schema_unlocked", wraps=migrations._init_schema_unlocked
    ) as spy_init:
        assert len(await ledger.list_investors()) == 1
        assert (await ledger.get_investor(inv["id"]))["name"] == "Test Investor"
        assert await ledger.list_folios(inv["id"]) == []
        assert await ledger.list_transactions(inv["id"]) == []
        assert await ledger.list_holdings(inv["id"]) == []
        freshness = await nav.get_nav_freshness()
        assert freshness["securities"] == []
        spy_init.assert_not_called()

    await engine.dispose()
