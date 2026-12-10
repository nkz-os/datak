"""Build the declaration document a logger sends to the platform (contract v1).

A pure function from already-loaded ORM objects to the wire document. It issues
no query and never derives an identifier: uids are the stored ones.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from app.core.platform_wire import (
    DECLARATION_SCHEMA,
    MAX_DECLARATION_BYTES,
    MAX_OUTPUTS_PER_SENSOR,
    MAX_SENSORS,
)
from app.drivers.modbus_bus import read_only_requested
from app.models.sensor import Sensor, SensorRegister

_SOFTWARE_NAME = "DaTaK"


def _poll_seconds(poll_interval_ms: int) -> int | float:
    seconds = poll_interval_ms / 1000
    return int(seconds) if seconds == int(seconds) else seconds


def _external_id(twin_entity_id: str | None) -> str | None:
    if not twin_entity_id:
        return None
    return twin_entity_id.rsplit(":", 1)[-1]


def _legacy_key(twin_entity_id: str | None, twin_attribute: str | None) -> str | None:
    """The key published today, verbatim; never inferred from a name."""
    if not twin_entity_id or not twin_attribute:
        return None
    return twin_attribute


def _output(
    *, uid: str | None, name: str, unit: str | None, key: str | None, sensor_name: str
) -> dict[str, Any]:
    if not uid:
        raise ValueError(f"Sensor '{sensor_name}' has an output without a stored identifier")
    return {
        "legacy": {"key": key},
        "name": name,
        "outputUid": uid,
        "unit": unit,
        "valueType": "Number",
    }


def _register_output(sensor: Sensor, reg: SensorRegister) -> dict[str, Any]:
    return _output(
        uid=reg.output_uid,
        name=reg.name,
        unit=reg.unit or sensor.unit,
        key=_legacy_key(sensor.twin_entity_id, reg.twin_attribute),
        sensor_name=sensor.name,
    )


def _sensor_entry(sensor: Sensor) -> dict[str, Any]:
    if not sensor.sensor_uid:
        raise ValueError(f"Sensor '{sensor.name}' has no stored identifier")
    if sensor.registers:
        outputs = [_register_output(sensor, reg) for reg in sensor.registers]
    else:
        outputs = [
            _output(
                uid=sensor.value_output_uid,
                name=sensor.name,
                unit=sensor.unit,
                key=_legacy_key(sensor.twin_entity_id, sensor.twin_attribute),
                sensor_name=sensor.name,
            )
        ]
    outputs.sort(key=lambda o: o["outputUid"])
    return {
        "active": bool(sensor.is_active),
        "description": sensor.description,
        "legacy": {"externalId": _external_id(sensor.twin_entity_id)},
        "maker": {"brand": None, "manufacturer": None, "model": None},
        "name": sensor.name,
        "outputs": outputs,
        "pollSeconds": _poll_seconds(sensor.poll_interval_ms),
        "readOnly": read_only_requested(sensor.connection_params),
        "sensorUid": sensor.sensor_uid,
    }


def build_declaration(
    sensors: Sequence[Sensor], install_id: str, software_version: str
) -> dict[str, Any]:
    """Declaration of every non-deleted sensor; `sensors` must carry their registers.

    The declaration document has no field for the install id (it travels in the
    pairing request), so `install_id` is accepted for the caller's interface only.
    """
    del install_id
    entries = [_sensor_entry(s) for s in sensors if s.deleted_at is None]
    entries.sort(key=lambda e: e["sensorUid"])
    return {
        "schema": DECLARATION_SCHEMA,
        "sensors": entries,
        "software": {"name": _SOFTWARE_NAME, "version": software_version},
    }


def check_limits(doc: dict[str, Any]) -> str | None:
    """Same limits as the platform: size is the canonical serialisation in bytes."""
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if len(raw.encode("utf-8")) > MAX_DECLARATION_BYTES:
        return "too_large"
    sensors = doc.get("sensors", [])
    if len(sensors) > MAX_SENSORS:
        return "too_many_sensors"
    if any(len(s.get("outputs", [])) > MAX_OUTPUTS_PER_SENSOR for s in sensors):
        return "too_many_outputs"
    return None
