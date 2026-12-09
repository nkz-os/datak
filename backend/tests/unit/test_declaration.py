"""Declaration builder: ORM objects in, the wire document out."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.core.platform_wire import (
    MAX_DECLARATION_BYTES,
    MAX_OUTPUTS_PER_SENSOR,
    MAX_SENSORS,
    canonical_hash,
)
from app.models.sensor import Sensor, SensorRegister
from app.services.declaration import build_declaration, check_limits

G = json.loads((Path(__file__).parents[1] / "data" / "platform_link_golden.json").read_text())
INSTALL = G["installId"]
VERSION = G["declaration"]["software"]["version"]
SENSOR_A = G["declaration"]["sensors"][0]
SENSOR_B = G["declaration"]["sensors"][1]


def _reg(name: str, uid: str | None, unit: str | None = None, twin: str | None = None) -> SensorRegister:
    return SensorRegister(
        name=name, output_uid=uid, address=0, unit=unit, twin_attribute=twin
    )


def _golden_sensors() -> list[Sensor]:
    probe = Sensor(
        name="probe-a",
        sensor_uid=SENSOR_A["sensorUid"],
        description="Aire — caseta",
        protocol="MODBUS_TCP",
        connection_params={"host": "probe-host-a", "port": 502, "slave_id": 1},
        data_formula="val * 2",
        poll_interval_ms=1000,
        is_active=True,
        twin_entity_id="urn:ngsi-ld:Device:dev-a",
    )
    probe.registers = [
        _reg("temp", SENSOR_A["outputs"][0]["outputUid"], "°C", "airTemperature"),
        _reg("hum", SENSOR_A["outputs"][1]["outputUid"], "%"),
    ]
    meter = Sensor(
        name="meter-b",
        sensor_uid=SENSOR_B["sensorUid"],
        value_output_uid=SENSOR_B["outputs"][0]["outputUid"],
        description=None,
        protocol="MODBUS_TCP",
        connection_params={"host": "meter-host-b", "read_only": True},
        unit="L",
        poll_interval_ms=60000,
        is_active=True,
    )
    meter.registers = []
    return [probe, meter]


def _build(sensors: list[Sensor]) -> dict[str, Any]:
    return build_declaration(sensors, INSTALL, VERSION)


def _simple(name: str, uid: str, **kw: Any) -> Sensor:
    params: dict[str, Any] = dict(
        name=name,
        sensor_uid=uid,
        value_output_uid=uid[:-1] + "f",
        protocol="VIRTUAL",
        connection_params={},
        poll_interval_ms=1000,
        is_active=True,
    )
    params.update(kw)
    s = Sensor(**params)
    s.registers = kw.get("registers", [])
    return s


def test_golden_sensors_build_golden_declaration() -> None:
    doc = _build(_golden_sensors())
    assert doc == G["declaration"]
    assert canonical_hash(doc) == G["declarationHash"]


def test_order_is_stable_whatever_the_input_order() -> None:
    forward = _golden_sensors()
    backward = list(reversed(_golden_sensors()))
    assert _build(forward) == _build(backward)
    probe = _golden_sensors()[0]
    probe.registers = list(reversed(probe.registers))
    uids = [o["outputUid"] for o in _build([probe])["sensors"][0]["outputs"]]
    assert uids == sorted(uids)
    sensor_uids = [s["sensorUid"] for s in _build(forward)["sensors"]]
    assert sensor_uids == sorted(sensor_uids)


def test_soft_deleted_sensor_is_absent_and_inactive_one_is_present_with_active_false() -> None:
    probe, meter = _golden_sensors()
    probe.deleted_at = datetime(2026, 1, 1, tzinfo=UTC)
    meter.is_active = False
    sensors = _build([probe, meter])["sensors"]
    assert [s["name"] for s in sensors] == ["meter-b"]
    assert sensors[0]["active"] is False


def test_legacy_fields_only_when_a_twin_entity_is_set() -> None:
    s = _golden_sensors()[0]
    s.twin_entity_id = None
    out = _build([s])["sensors"][0]
    assert out["legacy"] == {"externalId": None}
    assert all(o["legacy"] == {"key": None} for o in out["outputs"])
    s.twin_entity_id = ""
    out = _build([s])["sensors"][0]
    assert out["legacy"] == {"externalId": None}
    assert all(o["legacy"] == {"key": None} for o in out["outputs"])


def test_legacy_key_is_null_without_an_explicit_twin_attribute() -> None:
    s = _simple("probe-a", "00000000-0000-4000-8000-0000000000a1", twin_entity_id="dev-a")
    s.registers = [_reg("wind_speed_1", "00000000-0000-4000-8000-0000000000b1")]
    out = _build([s])["sensors"][0]["outputs"][0]
    assert out["legacy"]["key"] is None
    s.registers[0].twin_attribute = ""
    assert _build([s])["sensors"][0]["outputs"][0]["legacy"]["key"] is None


def test_explicit_twin_attribute_is_declared_verbatim() -> None:
    s = _simple("probe-a", "00000000-0000-4000-8000-0000000000a1", twin_entity_id="dev-a")
    s.registers = [_reg("aux", "00000000-0000-4000-8000-0000000000b1", twin="aux_raw")]
    out = _build([s])["sensors"][0]["outputs"][0]
    assert out["legacy"]["key"] == "aux_raw"


def test_register_less_sensor_declares_one_output() -> None:
    s = _simple(
        "meter-b",
        "00000000-0000-4000-8000-0000000000a2",
        unit="L",
        twin_entity_id="urn:x:meter-b",
        twin_attribute="waterConsumption",
    )
    out = _build([s])["sensors"][0]
    assert out["legacy"]["externalId"] == "meter-b"
    assert out["outputs"] == [
        {
            "legacy": {"key": "waterConsumption"},
            "name": "meter-b",
            "outputUid": "00000000-0000-4000-8000-0000000000af",
            "unit": "L",
            "valueType": "Number",
        }
    ]


def test_missing_stored_uid_raises_naming_only_the_sensor() -> None:
    s = _simple("probe-a", "00000000-0000-4000-8000-0000000000a1", twin_entity_id="dev-a")
    s.registers = [_reg("temp", None)]
    with pytest.raises(ValueError, match="probe-a"):
        _build([s])
    s.registers = []
    s.value_output_uid = None
    with pytest.raises(ValueError, match="probe-a"):
        _build([s])
    s.value_output_uid = "00000000-0000-4000-8000-0000000000af"
    s.sensor_uid = None
    with pytest.raises(ValueError, match="probe-a"):
        _build([s])


def test_no_connection_parameters_or_formulas_leak() -> None:
    sensors = _golden_sensors()
    sensors[0].registers[0].data_formula = "val * 31337"
    text = json.dumps(_build(sensors))
    for secret in ("probe-host-a", "meter-host-b", "502", "val * 2", "val * 31337"):
        assert secret not in text


def test_limits() -> None:
    doc = _build(_golden_sensors())
    assert check_limits(doc) is None
    big = {"sensors": [], "pad": "x" * MAX_DECLARATION_BYTES}
    assert check_limits(big) == "too_large"
    many = {"sensors": [{"outputs": []}] * (MAX_SENSORS + 1)}
    assert check_limits(many) == "too_many_sensors"
    assert check_limits({"sensors": [{"outputs": [{}] * MAX_OUTPUTS_PER_SENSOR}]}) is None
    over = {"sensors": [{"outputs": [{}] * (MAX_OUTPUTS_PER_SENSOR + 1)}]}
    assert check_limits(over) == "too_many_outputs"
