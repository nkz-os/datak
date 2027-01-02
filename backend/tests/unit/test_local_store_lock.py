"""A reader holding the local database must not stop readings being stored or published."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, text

from app.db import session as db_session
from app.services import telemetry_pipeline as tp
from app.services.orchestrator import orchestrator

TS = datetime(2026, 1, 1, tzinfo=UTC)


# -- the engine -------------------------------------------------------------------


def test_the_application_engine_is_built_with_the_sqlite_settings() -> None:
    assert event.contains(db_session.engine.sync_engine, "connect", db_session._sqlite_on_connect)


async def test_a_long_reader_does_not_block_a_write(tmp_path: Path) -> None:
    path = tmp_path / "gateway.db"
    engine = db_session.build_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE r (v INTEGER)"))
            await conn.execute(text("INSERT INTO r VALUES (1)"))

        reader = sqlite3.connect(path, isolation_level=None)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM r").fetchone()  # holds its read lock open

            async def write() -> None:
                async with engine.begin() as conn:
                    await conn.execute(text("INSERT INTO r VALUES (2)"))

            await asyncio.wait_for(write(), timeout=2)
        finally:
            reader.execute("ROLLBACK")
            reader.close()

        async with engine.connect() as conn:
            mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar_one()
            count = (await conn.execute(text("SELECT count(*) FROM r"))).scalar_one()
        assert mode == "wal"
        assert count == 2
    finally:
        await engine.dispose()


# -- the pipeline -----------------------------------------------------------------


@pytest.fixture
def send(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    s = AsyncMock(return_value=True)
    monkeypatch.setattr(tp.cloud_sync, "send_reading", s)
    monkeypatch.setitem(orchestrator._value_output_uids, 7, "value-uid-a")
    return s


async def _started(**kw: Any) -> tp.TelemetryPipeline:
    kw.setdefault("linger_s", 0.0)
    p = tp.TelemetryPipeline(retry_min_s=0.01, retry_max_s=0.02, **kw)
    p._running = True
    p._start_writer()
    return p


async def test_a_local_save_that_hangs_does_not_delay_the_publication(
    monkeypatch: pytest.MonkeyPatch, send: AsyncMock
) -> None:
    released = asyncio.Event()

    async def hanging_add(_batch: list[dict[str, Any]]) -> bool:
        await released.wait()
        return tp.StoreResult.STORED

    monkeypatch.setattr(tp.buffer_queue, "add_many", hanging_add)
    p = await _started()
    try:
        await asyncio.wait_for(p._handle_value(7, 1.0, 2.0, TS), timeout=0.5)
        await asyncio.wait_for(p._handle_value(7, 1.0, 3.0, TS), timeout=0.5)
        assert send.await_count == 2
    finally:
        released.set()
        await p.stop()


@pytest.mark.usefixtures("send")
async def test_a_failed_local_save_is_retried_until_it_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    add = AsyncMock(side_effect=[tp.StoreResult.RETRY, RuntimeError("database is locked"), tp.StoreResult.STORED])
    monkeypatch.setattr(tp.buffer_queue, "add_many", add)
    p = await _started()
    try:
        await p._handle_value(7, 1.0, 2.0, TS)
        await asyncio.wait_for(p._local.join(), timeout=2)
        assert add.await_count == 3
        assert [[r["value"] for r in c.args[0]] for c in add.await_args_list] == [[2.0]] * 3
        assert p.stats()["local_dropped"] == 0
        assert p.stats()["local_retries"] == 2
    finally:
        await p.stop()


@pytest.mark.usefixtures("send")
async def test_readings_are_stored_in_arrival_order_across_a_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[float] = []
    fail_first = [True]

    async def add(batch: list[dict[str, Any]]) -> bool:
        if fail_first[0]:
            fail_first[0] = False
            return tp.StoreResult.RETRY
        stored.extend(r["value"] for r in batch)
        return tp.StoreResult.STORED

    monkeypatch.setattr(tp.buffer_queue, "add_many", add)
    p = await _started()
    try:
        for v in (1.0, 2.0, 3.0):
            await p._handle_value(7, v, v, TS)
        await asyncio.wait_for(p._local.join(), timeout=2)
        assert stored == [1.0, 2.0, 3.0]
    finally:
        await p.stop()


async def test_a_full_local_queue_counts_and_logs_the_drop_and_still_publishes(
    monkeypatch: pytest.MonkeyPatch, send: AsyncMock
) -> None:
    released = asyncio.Event()

    async def hanging_add(_batch: list[dict[str, Any]]) -> bool:
        await released.wait()
        return tp.StoreResult.STORED

    monkeypatch.setattr(tp.buffer_queue, "add_many", hanging_add)
    errors: list[str] = []
    monkeypatch.setattr(tp.TelemetryPipeline, "_log_drop", lambda _self, sid: errors.append(str(sid)))
    p = await _started(local_queue_max=1)
    try:
        for v in (1.0, 2.0, 3.0, 4.0):  # one in the writer, one queued, two dropped
            await asyncio.wait_for(p._handle_value(7, v, v, TS), timeout=0.5)
            await asyncio.sleep(0)
        assert send.await_count == 4
        assert p.stats()["local_dropped"] == 2
        assert errors == ["7", "7"]
    finally:
        released.set()
        await p.stop()


@pytest.mark.usefixtures("send")
async def test_stop_stores_what_is_still_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[float] = []

    async def slow_add(batch: list[dict[str, Any]]) -> bool:
        await asyncio.sleep(0.01)
        stored.extend(r["value"] for r in batch)
        return tp.StoreResult.STORED

    monkeypatch.setattr(tp.buffer_queue, "add_many", slow_add)
    p = await _started()
    for v in (1.0, 2.0, 3.0):
        await p._handle_value(7, v, v, TS)
    await p.stop()
    assert stored == [1.0, 2.0, 3.0]


def test_the_system_status_and_metrics_show_the_local_store_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.routes import system

    p = tp.TelemetryPipeline(local_queue_max=1)
    p._local_dropped = 3
    monkeypatch.setattr(system, "telemetry_pipeline", p)
    system.update_metrics()
    assert system.LOCAL_STORE_DROPPED._value.get() == 3
    assert system.LOCAL_STORE_PENDING._value.get() == 0


async def test_a_database_that_refuses_wal_still_opens_warns_and_takes_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching to WAL needs a moment with no other lock; a long reader makes it raise."""
    path = tmp_path / "gateway.db"
    setup = sqlite3.connect(path, isolation_level=None)
    setup.execute("CREATE TABLE r (v INTEGER)")
    setup.close()
    monkeypatch.setattr(db_session, "_BUSY_TIMEOUT_MS", 200)
    monkeypatch.setattr(db_session, "_wal_failure_reported", False)
    warned: list[str] = []
    monkeypatch.setattr(db_session.logger, "error", lambda msg, **_kw: warned.append(msg))

    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM r").fetchone()
    engine = db_session.build_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.connect() as conn:  # the first connection, as at start-up
            mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar_one()
            assert mode == "delete"
            reader.execute("ROLLBACK")
            await conn.execute(text("INSERT INTO r VALUES (1)"))
            await conn.commit()
        assert any("WAL" in m for m in warned)
        async with engine.connect() as conn:  # next use, the reader gone: switched
            assert (await conn.execute(text("PRAGMA journal_mode"))).scalar_one() == "wal"
            assert (await conn.execute(text("PRAGMA busy_timeout"))).scalar_one() == 200
            assert (await conn.execute(text("PRAGMA journal_size_limit"))).scalar_one() == 64 * 1024 * 1024
    finally:
        reader.close()
        await engine.dispose()


async def test_a_failed_batch_keeps_nothing_in_sqlite_and_the_retry_stores_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real buffer and a real file database: all of a batch or none of it."""
    from app.models.base import Base
    from app.services import buffer as buffer_mod

    engine = db_session.build_engine(f"sqlite+aiosqlite:///{tmp_path / 'gateway.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = db_session.async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(buffer_mod, "async_session_factory", factory)
    monkeypatch.setattr(buffer_mod.influx_client, "_connected", False, raising=False)
    q = buffer_mod.BufferQueue()
    rows = [
        {"sensor_id": 7, "sensor_name": "s", "value": float(v), "raw_value": float(v),
         "timestamp": TS, "register_id": None, "register_name": None}
        for v in range(3)
    ]
    bad = [*rows[:2], {**rows[2], "value": None}]  # NOT NULL column: the whole batch fails
    try:
        assert await q.add_many(bad) is buffer_mod.StoreResult.REJECTED
        assert await q.add_many(rows) is buffer_mod.StoreResult.STORED
        async with engine.connect() as conn:
            values = (await conn.execute(text("SELECT value FROM sensor_readings ORDER BY value"))).scalars().all()
        assert values == [0.0, 1.0, 2.0]
    finally:
        await engine.dispose()


@pytest.mark.usefixtures("send")
async def test_a_reading_that_can_never_be_stored_does_not_block_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch the database refuses for good is split; only the refused reading is dropped."""
    from app.models.base import Base
    from app.services import buffer as buffer_mod

    engine = db_session.build_engine(f"sqlite+aiosqlite:///{tmp_path / 'gateway.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(buffer_mod, "async_session_factory", db_session.async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(tp, "buffer_queue", buffer_mod.BufferQueue())
    real = tp.buffer_queue.add_many

    async def refuse_value_5(batch: list[dict[str, Any]]) -> Any:
        if any(r["value"] == 5.0 for r in batch):  # as a NOT NULL or CHECK failure would
            return await real([{**r, "value": None} if r["value"] == 5.0 else r for r in batch])
        return await real(batch)

    monkeypatch.setattr(tp.buffer_queue, "add_many", refuse_value_5)
    p = await _started()
    try:
        for v in range(10):
            p._queue_local({"sensor_id": 7, "sensor_name": "s", "value": float(v), "raw_value": float(v),
                            "timestamp": TS, "register_id": None, "register_name": None})
        await asyncio.wait_for(p._local.join(), timeout=5)
        async with engine.connect() as conn:
            values = (await conn.execute(text("SELECT value FROM sensor_readings ORDER BY id"))).scalars().all()
        assert values == [0.0, 1.0, 2.0, 3.0, 4.0, 6.0, 7.0, 8.0, 9.0]
        assert p.stats()["local_rejected"] == 1
    finally:
        await p.stop()
        await engine.dispose()


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
async def test_a_non_finite_value_is_published_as_before_but_not_queued_for_local_storage(
    monkeypatch: pytest.MonkeyPatch, send: AsyncMock, bad: float
) -> None:
    add = AsyncMock(return_value=tp.StoreResult.STORED)
    monkeypatch.setattr(tp.buffer_queue, "add_many", add)
    p = await _started()
    try:
        await p._handle_value(7, bad, bad, TS)
        await asyncio.wait_for(p._local.join(), timeout=2)
        assert add.await_count == 0
        assert send.await_count == 1
        assert p.stats()["local_rejected"] == 1
    finally:
        await p.stop()


@pytest.mark.usefixtures("send")
async def test_a_dead_writer_is_reported_and_restarted(monkeypatch: pytest.MonkeyPatch) -> None:
    add = AsyncMock(return_value=tp.StoreResult.STORED)
    monkeypatch.setattr(tp.buffer_queue, "add_many", add)
    p = await _started()
    try:
        assert p._writer is not None
        p._writer.cancel()
        await asyncio.sleep(0)
        await p._handle_value(7, 1.0, 2.0, TS)
        await asyncio.wait_for(p._local.join(), timeout=2)
        assert add.await_count == 1
    finally:
        await p.stop()


@pytest.mark.usefixtures("send")
async def test_readings_arriving_within_the_linger_share_one_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    batches: list[int] = []

    async def add(batch: list[dict[str, Any]]) -> Any:
        batches.append(len(batch))
        return tp.StoreResult.STORED

    monkeypatch.setattr(tp.buffer_queue, "add_many", add)
    p = await _started(linger_s=0.2)
    try:
        for v in range(8):
            await p._handle_value(7, float(v), float(v), TS)
            await asyncio.sleep(0.01)
        await asyncio.wait_for(p._local.join(), timeout=2)
        assert batches == [8]
    finally:
        await p.stop()


# -- the drain limit comes from the configuration ------------------------------------


def test_the_drain_limit_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import Settings

    monkeypatch.setenv("DATAK_LOCAL_STORE_STOP_DRAIN_S", "20")
    assert Settings().local_store_stop_drain_s == 20.0


@pytest.mark.parametrize("bad", ["2O", "-1", "0", "100000", ""])
def test_a_wrong_drain_limit_falls_back_to_the_default_and_is_reported(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    from app import config

    monkeypatch.setattr(config, "CONFIG_FALLBACKS", [])
    monkeypatch.setenv("DATAK_LOCAL_STORE_STOP_DRAIN_S", bad)
    assert config.Settings().local_store_stop_drain_s == config.LOCAL_STORE_STOP_DRAIN_S_DEFAULT == 6.0
    assert [f["setting"] for f in config.CONFIG_FALLBACKS] == ["local_store_stop_drain_s"]


async def test_stop_waits_as_long_as_the_configured_limit(monkeypatch: pytest.MonkeyPatch, send: AsyncMock) -> None:
    from types import SimpleNamespace

    async def slow_add(_batch: list[dict[str, Any]]) -> Any:
        await asyncio.sleep(0.3)
        return tp.StoreResult.STORED

    monkeypatch.setattr(tp.buffer_queue, "add_many", slow_add)
    monkeypatch.setattr(tp, "get_settings", lambda: SimpleNamespace(local_store_stop_drain_s=0.1))
    p = await _started()
    await p._handle_value(7, 1.0, 1.0, TS)
    await asyncio.sleep(0)
    t = asyncio.get_running_loop().time()
    await p.stop()
    took = asyncio.get_running_loop().time() - t
    assert took < 0.25  # gave up at the configured 0.1 s, not the default 6 s
    assert send.await_count == 1


async def test_start_reports_a_configuration_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import config

    reported: list[str] = []
    monkeypatch.setattr(
        config, "CONFIG_FALLBACKS", [{"setting": "local_store_stop_drain_s", "given": "2O", "used": 6.0}]
    )
    p = tp.TelemetryPipeline()
    monkeypatch.setattr(p._log, "warning", lambda msg, **kw: reported.append(f"{msg} {kw['setting']}"))
    monkeypatch.setattr(tp.orchestrator, "on_processed_value", lambda _cb: None)
    await p.start()
    try:
        assert reported == ["Configuration value not valid, default used local_store_stop_drain_s"]
    finally:
        await p.stop()


def test_without_configuration_the_drain_limit_is_six_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import Settings

    monkeypatch.delenv("DATAK_LOCAL_STORE_STOP_DRAIN_S", raising=False)
    assert Settings().local_store_stop_drain_s == 6.0
