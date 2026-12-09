"""Expand-only schema steps run at startup (DaTaK has no migration tool).

Each step only ADDS what is missing; nothing is dropped, renamed or rewritten,
and running it again is a no-op.
"""

from __future__ import annotations

import uuid

import structlog
from sqlalchemy import text
from sqlalchemy.engine import Connection

logger = structlog.get_logger()

# column name -> SQL type (all nullable: NULL = behaviour of the previous release)
REGISTER_DECODING_COLUMNS: dict[str, str] = {
    "data_type": "VARCHAR(10)",
    "word_order": "VARCHAR(10)",
    "bit_offset": "INTEGER",
    "bit_length": "INTEGER",
}

# table -> identifier columns (all nullable VARCHAR(36))
UID_COLUMNS: dict[str, list[str]] = {
    "sensors": ["sensor_uid", "value_output_uid"],
    "sensor_registers": ["output_uid"],
}
# table -> (index name, unique, column); names match what create_all generates
UID_INDEXES: dict[str, list[tuple[str, bool, str]]] = {
    "sensors": [("ix_sensors_sensor_uid", True, "sensor_uid")],
    "sensor_registers": [("ix_sensor_registers_output_uid", False, "output_uid")],
}


def add_missing_register_columns(conn: Connection) -> list[str]:
    """Add the register decoding columns to ``sensor_registers`` if absent (SQLite).

    Returns the names of the columns added (none, with a warning, on other databases). A missing table is left alone:
    ``create_all`` creates it with the columns.
    """
    if conn.dialect.name != "sqlite":
        # Startup must not fail where it worked before; the columns must then be added by hand.
        logger.warning(
            "Schema upgrade skipped: only SQLite is supported",
            dialect=conn.dialect.name,
        )
        return []
    existing = {row[1] for row in conn.execute(text("PRAGMA table_info(sensor_registers)"))}
    if not existing:
        return []
    added: list[str] = []
    for name, sql_type in REGISTER_DECODING_COLUMNS.items():
        if name not in existing:
            conn.execute(text(f"ALTER TABLE sensor_registers ADD COLUMN {name} {sql_type}"))
            added.append(name)
    if added:
        logger.info("Schema upgraded: sensor_registers columns added", columns=added)
    return added


def add_missing_uid_columns(conn: Connection) -> list[str]:
    """Add the stable identifier columns (and their indexes) if absent (SQLite).

    Returns the columns added, as ``table.column``. Tables that do not exist yet are left alone:
    ``create_all`` creates them with the columns and indexes.
    """
    if conn.dialect.name != "sqlite":
        logger.warning(
            "Schema upgrade skipped: only SQLite is supported",
            dialect=conn.dialect.name,
        )
        return []
    added: list[str] = []
    for table, columns in UID_COLUMNS.items():
        existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
        if not existing:
            continue
        for name in columns:
            if name not in existing:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} VARCHAR(36)"))
                added.append(f"{table}.{name}")
        for index_name, unique, column in UID_INDEXES[table]:
            kind = "UNIQUE INDEX" if unique else "INDEX"
            conn.execute(text(f"CREATE {kind} IF NOT EXISTS {index_name} ON {table} ({column})"))
    if added:
        logger.info("Schema upgraded: identifier columns added", columns=added)
    return added


def backfill_uids(conn: Connection, install_id: str) -> int:
    """Fill the identifier columns that are still NULL with the derived UUIDv5 values.

    Never overwrites a value, so renames after the first fill do not change identifiers.
    ``k`` of a register is its position among the same-named registers of its sensor,
    by register id, counting rows that already have an identifier. Returns rows changed.
    """
    from app.core.platform_wire import output_uid, sensor_uid, value_output_uid

    changed = 0
    # A derived value can already be held by another row (a sensor renamed, then its old
    # name reused): two rows never share an identifier, so such a row gets a random one.
    used: dict[str, set[str]] = {
        column: {
            row[0]
            for row in conn.execute(text(f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL"))
        }
        for table, column in (
            ("sensors", "sensor_uid"),
            ("sensors", "value_output_uid"),
            ("sensor_registers", "output_uid"),
        )
    }

    def unused(column: str, derived: str) -> str:
        value = derived if derived not in used[column] else str(uuid.uuid4())
        used[column].add(value)
        return value

    sensors = conn.execute(
        text("SELECT id, name, sensor_uid, value_output_uid FROM sensors ORDER BY id")
    ).all()
    for sensor_id, name, current_uid, current_value_uid in sensors:
        if current_uid is None:
            conn.execute(
                text("UPDATE sensors SET sensor_uid = :uid WHERE id = :id AND sensor_uid IS NULL"),
                {"uid": unused("sensor_uid", sensor_uid(install_id, name)), "id": sensor_id},
            )
            changed += 1
        if current_value_uid is None:
            conn.execute(
                text(
                    "UPDATE sensors SET value_output_uid = :uid "
                    "WHERE id = :id AND value_output_uid IS NULL"
                ),
                {"uid": unused("value_output_uid", value_output_uid(install_id, name)), "id": sensor_id},
            )
            changed += 1

    names = {sensor_id: name for sensor_id, name, _, _ in sensors}
    seen: dict[tuple[int, str], int] = {}
    registers = conn.execute(
        text("SELECT id, sensor_id, name, output_uid FROM sensor_registers ORDER BY sensor_id, id")
    ).all()
    for register_id, sensor_id, register_name, current in registers:
        k = seen.get((sensor_id, register_name), 0)
        seen[(sensor_id, register_name)] = k + 1
        if current is not None or sensor_id not in names:
            continue
        conn.execute(
            text(
                "UPDATE sensor_registers SET output_uid = :uid "
                "WHERE id = :id AND output_uid IS NULL"
            ),
            {"uid": unused(
                    "output_uid", output_uid(install_id, names[sensor_id], register_name, k)
                ), "id": register_id},
        )
        changed += 1
    if changed:
        logger.info("Identifiers backfilled", rows=changed)
    return changed
