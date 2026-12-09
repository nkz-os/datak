"""Expand-only startup step: add the register decoding columns to an old database."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.db.schema_upgrade import REGISTER_DECODING_COLUMNS, add_missing_register_columns

# sensor_registers exactly as the previous release created it (no decoding columns)
OLD_DDL = """
CREATE TABLE sensor_registers (
    id INTEGER NOT NULL, sensor_id INTEGER NOT NULL, name VARCHAR(100) NOT NULL,
    address INTEGER NOT NULL, count INTEGER NOT NULL, register_type VARCHAR(20) NOT NULL,
    data_formula VARCHAR(200) NOT NULL, unit VARCHAR(20), decimal_places INTEGER NOT NULL,
    last_value FLOAT, last_raw_value FLOAT, twin_attribute VARCHAR(50),
    created_at DATETIME NOT NULL, updated_at DATETIME,
    PRIMARY KEY (id), FOREIGN KEY(sensor_id) REFERENCES sensors (id) ON DELETE CASCADE
)
"""
INSERT = (
    "INSERT INTO sensor_registers (id, sensor_id, name, address, count, register_type, "
    "data_formula, decimal_places, created_at) "
    "VALUES (1, 1, 'temp', 30, 2, 'holding', 'val / 10', 2, '2026-01-01 00:00:00')"
)


@pytest.fixture
async def old_engine(tmp_path: Path) -> AsyncEngine:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    async with engine.begin() as conn:
        await conn.execute(text(OLD_DDL))
        await conn.execute(text(INSERT))
    yield engine  # type: ignore[misc]
    await engine.dispose()


async def _columns(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as conn:
        rows = (await conn.execute(text("PRAGMA table_info(sensor_registers)"))).all()
    return [r[1] for r in rows]


async def test_old_database_gains_the_four_columns_and_keeps_its_rows(old_engine: AsyncEngine) -> None:
    before = await _columns(old_engine)
    assert not set(REGISTER_DECODING_COLUMNS) & set(before)

    async with old_engine.begin() as conn:
        await conn.run_sync(add_missing_register_columns)

    after = await _columns(old_engine)
    assert set(REGISTER_DECODING_COLUMNS) == {"data_type", "word_order", "bit_offset", "bit_length"}
    assert set(REGISTER_DECODING_COLUMNS) <= set(after)
    assert after[: len(before)] == before  # expand only: nothing reordered, dropped or renamed

    async with old_engine.connect() as conn:
        row = (await conn.execute(text("SELECT * FROM sensor_registers"))).mappings().one()
    assert (row["name"], row["address"], row["count"], row["data_formula"]) == ("temp", 30, 2, "val / 10")
    assert row["data_type"] is None  # NULL => today's behaviour
    assert row["word_order"] is None and row["bit_offset"] is None and row["bit_length"] is None


async def test_step_is_idempotent(old_engine: AsyncEngine) -> None:
    for _ in range(3):
        async with old_engine.begin() as conn:
            await conn.run_sync(add_missing_register_columns)
    cols = await _columns(old_engine)
    assert len(cols) == len(set(cols))


async def test_partially_upgraded_database_gets_only_the_missing_columns(old_engine: AsyncEngine) -> None:
    async with old_engine.begin() as conn:
        await conn.execute(text("ALTER TABLE sensor_registers ADD COLUMN data_type VARCHAR(10)"))
        await conn.run_sync(add_missing_register_columns)
    assert set(REGISTER_DECODING_COLUMNS) <= set(await _columns(old_engine))


async def test_missing_table_is_left_alone(tmp_path: Path) -> None:
    """create_all makes the table (with the columns) on a fresh database."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fresh.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(add_missing_register_columns)
            tables = (await conn.execute(text("SELECT name FROM sqlite_master"))).all()
        assert tables == []
    finally:
        await engine.dispose()


async def test_init_db_upgrades_an_old_database_and_orm_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db import session as session_module
    from app.models.sensor import SensorRegister

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'boot.db'}")
    async with engine.begin() as conn:
        await conn.execute(text(OLD_DDL))
        await conn.execute(text(INSERT))
    monkeypatch.setattr(session_module, "engine", engine)
    monkeypatch.setattr(session_module.settings, "data_dir", tmp_path / "data")  # install id goes here
    monkeypatch.setattr(
        session_module, "async_session_factory",
        async_sessionmaker(engine, expire_on_commit=False, autoflush=False),
    )
    try:
        await session_module.init_db()
        await session_module.init_db()  # second boot: still fine
        async with session_module.async_session_factory() as session:
            reg = (await session.execute(text("select 1"))).scalar()
            assert reg == 1
            from sqlalchemy import select

            row = (await session.execute(select(SensorRegister))).scalar_one()
            assert row.name == "temp" and row.data_type is None and row.word_order is None
    finally:
        await engine.dispose()


async def test_non_sqlite_url_logs_a_warning_and_skips(caplog: pytest.LogCaptureFixture) -> None:
    from unittest.mock import MagicMock

    conn = MagicMock()
    conn.dialect.name = "postgresql"
    caplog.set_level("WARNING")
    assert add_missing_register_columns(conn) == []
    conn.execute.assert_not_called()
    assert "skipped" in caplog.text


# ---------------------------------------------------------------- stable identifiers

import json  # noqa: E402
import shutil  # noqa: E402

from app.db.schema_upgrade import add_missing_uid_columns, backfill_uids  # noqa: E402

G = json.loads((Path(__file__).parents[1] / "data" / "platform_link_golden.json").read_text())
INSTALL = G["installId"]
UIDS = G["uids"]

OLD_SENSORS_DDL = """
CREATE TABLE sensors (
    id INTEGER NOT NULL, name VARCHAR(100) NOT NULL, description VARCHAR(500),
    protocol VARCHAR(20) NOT NULL, connection_params JSON NOT NULL, created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
)
"""


async def _make_old_uid_db(path: Path) -> AsyncEngine:
    """Old release: sensors without uid columns; probe-a has temp, hum, temp; meter-b none."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.execute(text(OLD_SENSORS_DDL))
        await conn.execute(text(OLD_DDL))
        for sid, name in ((1, "probe-a"), (2, "meter-b")):
            await conn.execute(
                text("INSERT INTO sensors (id, name, protocol, connection_params, created_at) "
                     "VALUES (:i, :n, 'VIRTUAL', '{}', '2026-01-01 00:00:00')"),
                {"i": sid, "n": name},
            )
        for rid, name in ((1, "temp"), (2, "hum"), (3, "temp")):
            await conn.execute(
                text("INSERT INTO sensor_registers (id, sensor_id, name, address, count, register_type, "
                     "data_formula, decimal_places, created_at) "
                     "VALUES (:i, 1, :n, :i, 1, 'holding', 'val', 2, '2026-01-01 00:00:00')"),
                {"i": rid, "n": name},
            )
    return engine


@pytest.fixture
async def uid_engine(tmp_path: Path) -> AsyncEngine:
    engine = await _make_old_uid_db(tmp_path / "uid.db")
    yield engine  # type: ignore[misc]
    await engine.dispose()


async def _upgrade(engine: AsyncEngine, install_id: str = INSTALL) -> int:
    async with engine.begin() as conn:
        await conn.run_sync(add_missing_uid_columns)
        return await conn.run_sync(lambda c: backfill_uids(c, install_id))


async def _uids(engine: AsyncEngine) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    async with engine.connect() as conn:
        for name, uid, value_uid in (await conn.execute(text("SELECT name, sensor_uid, value_output_uid FROM sensors"))):
            out[f"sensor:{name}"] = uid
            out[f"value:{name}"] = value_uid
        for rid, name, uid in (await conn.execute(text("SELECT id, name, output_uid FROM sensor_registers"))):
            out[f"reg:{rid}:{name}"] = uid
    return out


async def test_old_database_gains_uid_columns_and_keeps_rows(uid_engine: AsyncEngine) -> None:
    async with uid_engine.connect() as conn:
        before = [r[1] for r in (await conn.execute(text("PRAGMA table_info(sensors)"))).all()]
        rows_before = (await conn.execute(text("SELECT * FROM sensor_registers ORDER BY id"))).all()
    async with uid_engine.begin() as conn:
        added = await conn.run_sync(add_missing_uid_columns)
        again = await conn.run_sync(add_missing_uid_columns)
    assert sorted(added) == ["sensor_registers.output_uid", "sensors.sensor_uid", "sensors.value_output_uid"]
    assert again == []
    async with uid_engine.connect() as conn:
        after = [r[1] for r in (await conn.execute(text("PRAGMA table_info(sensors)"))).all()]
        rows_after = (await conn.execute(text("SELECT * FROM sensor_registers ORDER BY id"))).all()
        indexes = {r[1] for r in (await conn.execute(text("SELECT type, name FROM sqlite_master"))).all()}
    assert after[: len(before)] == before
    assert [tuple(r)[:-1] for r in rows_after] == [tuple(r) for r in rows_before]  # old data intact, uid appended
    assert all(tuple(r)[-1] is None for r in rows_after)
    assert {"ix_sensors_sensor_uid", "ix_sensor_registers_output_uid"} <= indexes


async def test_backfill_is_deterministic(uid_engine: AsyncEngine) -> None:
    await _upgrade(uid_engine)
    got = await _uids(uid_engine)
    assert got["sensor:probe-a"] == UIDS["sensor:probe-a"]
    assert got["sensor:meter-b"] == UIDS["sensor:meter-b"]
    assert got["reg:1:temp"] == UIDS["output:probe-a:temp:0"]
    assert got["reg:2:hum"] == UIDS["output:probe-a:hum:0"]


async def test_backfill_duplicate_names_get_distinct_uids_by_position(uid_engine: AsyncEngine) -> None:
    await _upgrade(uid_engine)
    got = await _uids(uid_engine)
    assert got["reg:1:temp"] == UIDS["output:probe-a:temp:0"]
    assert got["reg:3:temp"] == UIDS["output:probe-a:temp:1"]
    assert got["reg:1:temp"] != got["reg:3:temp"]


async def test_backfill_value_output_uid_for_every_sensor(uid_engine: AsyncEngine) -> None:
    from app.core.platform_wire import value_output_uid

    await _upgrade(uid_engine)
    got = await _uids(uid_engine)
    assert got["value:meter-b"] == UIDS["output:meter-b:@value:0"]
    assert got["value:probe-a"] == value_output_uid(INSTALL, "probe-a")  # sensors with registers too


async def test_backfill_twice_changes_nothing(uid_engine: AsyncEngine) -> None:
    assert await _upgrade(uid_engine) == 2 + 2 + 3
    before = await _uids(uid_engine)
    assert await _upgrade(uid_engine) == 0
    assert await _uids(uid_engine) == before


async def test_rename_does_not_change_identifiers(uid_engine: AsyncEngine) -> None:
    await _upgrade(uid_engine)
    before = await _uids(uid_engine)
    async with uid_engine.begin() as conn:
        await conn.execute(text("UPDATE sensors SET name = 'meter-renamed' WHERE name = 'meter-b'"))
        await conn.execute(text("UPDATE sensor_registers SET name = 'temp-renamed' WHERE id = 1"))
    assert await _upgrade(uid_engine) == 0
    after = await _uids(uid_engine)
    assert after["sensor:meter-renamed"] == before["sensor:meter-b"]
    assert after["value:meter-renamed"] == UIDS["output:meter-b:@value:0"]
    assert after["reg:1:temp-renamed"] == before["reg:1:temp"]


async def test_existing_uids_are_not_overwritten_and_k_counts_them(uid_engine: AsyncEngine) -> None:
    async with uid_engine.begin() as conn:
        await conn.run_sync(add_missing_uid_columns)
        await conn.execute(text("UPDATE sensor_registers SET output_uid = 'kept' WHERE id = 1"))
    await _upgrade(uid_engine)
    got = await _uids(uid_engine)
    assert got["reg:1:temp"] == "kept"
    assert got["reg:3:temp"] == UIDS["output:probe-a:temp:1"]  # position still counts the filled row


async def test_restore_and_upgrade_again_gives_same_uids(tmp_path: Path) -> None:
    first = await _make_old_uid_db(tmp_path / "a.db")
    await first.dispose()
    shutil.copy(tmp_path / "a.db", tmp_path / "b.db")  # a restored copy of the old file
    results = []
    for name in ("a.db", "b.db"):
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / name}")
        try:
            await _upgrade(engine)
            results.append(await _uids(engine))
        finally:
            await engine.dispose()
    assert results[0] == results[1]
    assert all(v is not None for v in results[0].values())


async def test_different_install_id_gives_different_uids(tmp_path: Path) -> None:
    other = "00000000-0000-4000-8000-000000000002"
    results = []
    for name, install in (("a.db", INSTALL), ("b.db", other)):
        engine = await _make_old_uid_db(tmp_path / name)
        try:
            await _upgrade(engine, install)
            results.append(await _uids(engine))
        finally:
            await engine.dispose()
    assert results[0]["sensor:probe-a"] != results[1]["sensor:probe-a"]


async def test_init_db_runs_both_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db import session as session_module

    engine = await _make_old_uid_db(tmp_path / "boot.db")
    data_dir = tmp_path / "data"
    monkeypatch.setattr(session_module, "engine", engine)
    monkeypatch.setattr(
        session_module, "async_session_factory",
        async_sessionmaker(engine, expire_on_commit=False, autoflush=False),
    )
    monkeypatch.setattr(session_module.settings, "data_dir", data_dir)
    try:
        await session_module.init_db()
        first = await _uids(engine)
        await session_module.init_db()  # second boot: same ids, same install id
        assert await _uids(engine) == first
        assert all(v is not None for v in first.values())
        from app.core.install_id import get_install_id
        from app.core.platform_wire import sensor_uid

        assert first["sensor:probe-a"] == sensor_uid(get_install_id(data_dir), "probe-a")
    finally:
        await engine.dispose()


# ---------------------------------------------------------------- collisions and degraded boot


async def _make_collision_db(path: Path, with_register: bool) -> AsyncEngine:
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.execute(text(OLD_SENSORS_DDL))
        await conn.execute(text(OLD_DDL))
        await conn.execute(
            text("INSERT INTO sensors (id, name, protocol, connection_params, created_at) "
                 "VALUES (1, 'probe-a', 'VIRTUAL', '{}', '2026-01-01 00:00:00')")
        )
        if with_register:
            await conn.execute(
                text("INSERT INTO sensor_registers (id, sensor_id, name, address, count, register_type, "
                     "data_formula, decimal_places, created_at) "
                     "VALUES (1, 1, 'temp', 1, 1, 'holding', 'val', 2, '2026-01-01 00:00:00')")
            )
    return engine


@pytest.mark.parametrize("with_register", [True, False])
async def test_reused_name_after_rename_gets_fresh_identifiers(tmp_path: Path, with_register: bool) -> None:
    engine = await _make_collision_db(tmp_path / "c.db", with_register)
    try:
        await _upgrade(engine)
        first = await _uids(engine)
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE sensors SET name = 'probe-z' WHERE id = 1"))
            await conn.execute(
                text("INSERT INTO sensors (id, name, protocol, connection_params, created_at) "
                     "VALUES (2, 'probe-a', 'VIRTUAL', '{}', '2026-02-01 00:00:00')")
            )
            if with_register:
                await conn.execute(
                    text("INSERT INTO sensor_registers (id, sensor_id, name, address, count, register_type, "
                         "data_formula, decimal_places, created_at) "
                         "VALUES (2, 2, 'temp', 1, 1, 'holding', 'val', 2, '2026-02-01 00:00:00')")
                )
        changed = await _upgrade(engine)  # must not raise on the unique index
        assert changed == (3 if with_register else 2)
        async with engine.connect() as conn:
            old = (await conn.execute(
                text("SELECT sensor_uid, value_output_uid FROM sensors WHERE id = 1"))).one()
            new = (await conn.execute(
                text("SELECT sensor_uid, value_output_uid FROM sensors WHERE id = 2"))).one()
            regs = {r[0]: r[1] for r in (await conn.execute(
                text("SELECT id, output_uid FROM sensor_registers"))).all()}
        assert old == (first["sensor:probe-a"], first["value:probe-a"])  # first sensor keeps everything
        assert new[0] and new[1] and new[0] != old[0] and new[1] != old[1]
        if with_register:
            assert regs[1] == first["reg:1:temp"]
            assert regs[2] and regs[2] != regs[1]
        assert await _upgrade(engine) == 0
    finally:
        await engine.dispose()


@pytest.mark.parametrize("content", [b"garbage", b"\xff\xfe\x80garbage"])
async def test_corrupt_install_id_degrades_boot_instead_of_stopping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, content: bytes
) -> None:
    from app.db import session as session_module

    engine = await _make_old_uid_db(tmp_path / "boot.db")
    (tmp_path / "data").mkdir()
    id_file = tmp_path / "data" / "install_id"
    id_file.write_bytes(content)
    monkeypatch.setattr(session_module, "engine", engine)
    monkeypatch.setattr(session_module.settings, "data_dir", tmp_path / "data")
    from sqlalchemy.ext.asyncio import async_sessionmaker

    monkeypatch.setattr(
        session_module, "async_session_factory",
        async_sessionmaker(engine, expire_on_commit=False, autoflush=False),
    )
    caplog.set_level("ERROR")
    try:
        await session_module.init_db()  # does not raise
        async with engine.connect() as conn:
            cols = {r[1] for r in (await conn.execute(text("PRAGMA table_info(sensors)"))).all()}
        assert {"sensor_uid", "value_output_uid"} <= cols
        assert all(v is None for v in (await _uids(engine)).values())
        assert id_file.read_bytes() == content
        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1 and str(id_file) in caplog.text and "garbage" not in caplog.text
    finally:
        await engine.dispose()


@pytest.mark.parametrize("failure", ["uncreatable", "no_hard_links"])
async def test_unusable_install_id_directory_degrades_boot_instead_of_stopping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    import os

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db import session as session_module

    engine = await _make_old_uid_db(tmp_path / "boot.db")
    if failure == "uncreatable":
        (tmp_path / "blocker").write_text("a file, not a directory")
        data_dir = tmp_path / "blocker" / "data"
    else:
        data_dir = tmp_path / "data"

        def no_link(*args: object, **kwargs: object) -> None:
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(session_module, "engine", engine)
    monkeypatch.setattr(session_module.settings, "data_dir", data_dir)
    monkeypatch.setattr(
        session_module, "async_session_factory",
        async_sessionmaker(engine, expire_on_commit=False, autoflush=False),
    )
    caplog.set_level("INFO")
    try:
        await session_module.init_db()  # does not raise
        assert all(v is None for v in (await _uids(engine)).values())
        assert "Install id unusable" in caplog.text
        assert str(data_dir.resolve()) in caplog.text  # the resolved data directory is logged
    finally:
        await engine.dispose()


def test_driver_config_carries_output_uid() -> None:
    from app.models.sensor import SensorRegister

    reg = SensorRegister(id=1, sensor_id=1, name="temp", address=1, output_uid="uid-1")
    assert reg.to_driver_config()["output_uid"] == "uid-1"
