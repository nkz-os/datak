"""Routing engine: accepting or rejecting a platform routing document."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from app.config import DeviceRoute, Settings
from app.core.platform_wire import Publication, canonical_hash
from app.models.sensor import Sensor, SensorRegister
from app.services import platform_routing as pr
from app.services.link_store import LinkStore
from app.services.platform_routing import RoutingEngine, legacy_publications

G = json.loads((Path(__file__).parents[1] / "data" / "platform_link_golden.json").read_text())
APIKEY = G["topic"]["apikey"]
INSTALL = G["installId"]
SA = G["declaration"]["sensors"][0]
SB = G["declaration"]["sensors"][1]
SENSOR_A, SENSOR_B = SA["sensorUid"], SB["sensorUid"]
TEMP, HUM = SA["outputs"][0]["outputUid"], SA["outputs"][1]["outputUid"]
METER = SB["outputs"][0]["outputUid"]
TOPIC_A = f"/{APIKEY}/dev-a/attrs"
TOPIC_B = f"/{APIKEY}/dev-b/attrs"
DEFAULT_WINDOW = 0


def _settings(devices: list[DeviceRoute] | None = None, topic: str = "") -> Settings:
    if devices is None:
        devices = [
            DeviceRoute(
                externalId="dev-a",
                topic=TOPIC_A,
                measurements=[
                    {"key": "t", "sdmAttribute": "airTemperature", "statistics": {"mean": "t", "max": "tMax"}},
                    {"key": "h", "sdmAttribute": "relativeHumidity"},
                ],
                windowSeconds=60,
            ),
            DeviceRoute(
                externalId="dev-b",
                topic=TOPIC_B,
                measurements=[{"key": "waterConsumption", "sdmAttribute": "meter_b"}],
            ),
        ]
    return Settings(digital_twin_devices=devices, digital_twin_topic=topic)


def _sensors() -> list[Sensor]:
    probe = Sensor(
        name="probe-a",
        sensor_uid=SENSOR_A,
        protocol="MODBUS_TCP",
        connection_params={},
        is_active=True,
        twin_entity_id="urn:ngsi-ld:Device:dev-a",
    )
    probe.registers = [
        SensorRegister(name="temp", output_uid=TEMP, address=0, twin_attribute="airTemperature"),
        SensorRegister(name="hum", output_uid=HUM, address=1),
    ]
    meter = Sensor(
        name="meter-b",
        sensor_uid=SENSOR_B,
        value_output_uid=METER,
        protocol="MODBUS_TCP",
        connection_params={},
        is_active=True,
        twin_entity_id="dev-b",
    )
    return [probe, meter]


def _known() -> dict[str, set[str]]:
    return {SENSOR_A: {TEMP, HUM}, SENSOR_B: {METER}}


def _legacy() -> dict[str, Publication]:
    return legacy_publications(_settings(), _sensors(), INSTALL)[0]


def _doc(**over: Any) -> dict[str, Any]:
    doc = copy.deepcopy(G["routing"])
    doc.update(over)
    return doc


def _engine(tmp_path: Path) -> RoutingEngine:
    engine = RoutingEngine(LinkStore(tmp_path), APIKEY)
    engine.load()
    return engine


def _consider(engine: RoutingEngine, doc: dict[str, Any], known=None, legacy=None):
    return engine.consider(
        doc,
        canonical_hash(doc),
        _known() if known is None else known,
        _legacy() if legacy is None else legacy,
        DEFAULT_WINDOW,
    )


def _applied_file(tmp_path: Path) -> Path:
    return tmp_path / "platform_routing.json"


def _apply_golden(engine: RoutingEngine) -> None:
    assert _consider(engine, _doc()) is None


# --- the ten sequences -------------------------------------------------------


def test_seq01_unknown_sensor_uid_on_published_output_rejects_and_keeps_publishing(tmp_path):
    engine = _engine(tmp_path)
    _apply_golden(engine)
    doc = _doc()
    doc["devices"][0]["outputs"][0]["sensorUid"] = "00000000-0000-4000-8000-0000000000aa"
    rejection = _consider(engine, doc)
    assert rejection is not None and rejection.reason == "unknown_id"
    assert engine.route_for(TEMP) == Publication(TOPIC_A, "t", {"max": "tMax", "mean": "t"}, 60)


def test_seq01b_bad_external_id_rejects(tmp_path):
    engine = _engine(tmp_path)
    doc = _doc()
    doc["devices"][0]["externalId"] = "a/b"
    rejection = _consider(engine, doc)
    assert rejection is not None and rejection.reason == "bad_external_id"
    assert not engine.has_document


def test_seq02_same_version_other_hash_is_considered_not_skipped(tmp_path):
    engine = _engine(tmp_path)
    _apply_golden(engine)
    doc = _doc()
    doc["devices"][0]["outputs"][1]["key"] = "h2"  # same version 7, other content
    assert _consider(engine, doc) is None
    assert engine.route_for(HUM).key == "h2"


def test_seq03_output_unknown_to_platform_rejects_until_listed_in_removed(tmp_path):
    engine = _engine(tmp_path)
    doc = _doc(removed=[])
    doc["devices"][0]["outputs"] = [o for o in doc["devices"][0]["outputs"] if o["outputUid"] != HUM]
    rejection = _consider(engine, doc)
    assert rejection is not None and rejection.reason == "omits_published"
    assert rejection.details == [{"outputUid": HUM, "problem": "omitted"}]
    assert not engine.has_document

    doc["removed"] = [HUM]
    assert _consider(engine, doc) is None
    assert engine.route_for(HUM) is None
    assert engine.route_for(TEMP) is not None


def test_seq04_output_in_removed_and_devices_rejects(tmp_path):
    engine = _engine(tmp_path)
    rejection = _consider(engine, _doc(removed=[TEMP]))
    assert rejection is not None and rejection.reason == "duplicate_output"


def test_seq05_sensor_deleted_locally_is_not_published_now(tmp_path):
    engine = _engine(tmp_path)
    _apply_golden(engine)
    known = {SENSOR_A: {TEMP, HUM}}  # meter-b deleted locally
    assert METER not in engine.published_now(known, _legacy())
    doc = _doc()
    doc["devices"] = doc["devices"][:1]
    assert _consider(engine, doc, known=known) is None
    assert engine.route_for(TEMP) is not None and engine.route_for(HUM) is not None
    assert engine.route_for(METER) is None


def test_seq06_first_document_equal_to_gateway_yaml_is_applied(tmp_path):
    engine = _engine(tmp_path)
    assert not engine.has_document
    assert _consider(engine, _doc()) is None
    assert engine.has_document
    assert engine.route_for(METER) == Publication(TOPIC_B, "waterConsumption", {}, None)


def test_seq06b_first_document_changing_a_key_rejects_cutover_mismatch_and_legacy_path_stays(tmp_path):
    engine = _engine(tmp_path)
    doc = _doc()
    doc["devices"][0]["outputs"][0]["key"] = "other"
    rejection = _consider(engine, doc)
    assert rejection is not None and rejection.reason == "cutover_mismatch"
    assert rejection.details == [{"outputUid": TEMP, "problem": "key"}]
    assert not engine.has_document
    assert engine.route_for(TEMP) is None
    assert not _applied_file(tmp_path).exists()


def test_seq06c_first_document_with_published_output_in_removed_is_applied(tmp_path):
    engine = _engine(tmp_path)
    doc = _doc(removed=[HUM])
    doc["devices"][0]["outputs"] = [o for o in doc["devices"][0]["outputs"] if o["outputUid"] != HUM]
    assert _consider(engine, doc) is None
    assert engine.route_for(HUM) is None


def test_seq07_restart_offline_loads_stored_document(tmp_path):
    first = _engine(tmp_path)
    _apply_golden(first)
    second = _engine(tmp_path)  # new process, same data directory, no network
    assert second.has_document
    assert second.route_for(TEMP) == first.route_for(TEMP)
    assert second.alarm is None


def test_seq07b_newer_document_failing_step4_keeps_stored_one(tmp_path):
    engine = _engine(tmp_path)
    _apply_golden(engine)
    before = _applied_file(tmp_path).read_bytes()
    doc = _doc(version=8, removed=[])
    doc["devices"][1]["outputs"] = []  # meter-b published and omitted
    rejection = _consider(engine, doc)
    assert rejection is not None and rejection.reason == "omits_published"
    assert _applied_file(tmp_path).read_bytes() == before
    assert _engine(tmp_path).route_for(METER) is not None


def test_seq08_disabled_sensor_still_known_keeps_route(tmp_path):
    engine = _engine(tmp_path)
    sensors = _sensors()
    sensors[0].is_active = False
    legacy_inactive, _ = legacy_publications(_settings(), sensors, INSTALL)
    assert TEMP not in legacy_inactive  # not published now, but still declared
    assert _consider(engine, _doc(), legacy=legacy_inactive) is None
    assert engine.route_for(TEMP) is not None
    assert TEMP in engine.published_now(_known(), legacy_inactive)


def test_seq09_new_sensor_added_while_another_deleted(tmp_path):
    engine = _engine(tmp_path)
    _apply_golden(engine)
    new_sensor, new_output = "00000000-0000-4000-8000-0000000000b1", "00000000-0000-4000-8000-0000000000b2"
    known = {SENSOR_A: {TEMP, HUM}, new_sensor: {new_output}}  # meter-b deleted, new one added
    doc = _doc(version=8)
    doc["devices"][0]["outputs"].append(
        {"key": "x", "outputUid": new_output, "sensorUid": new_sensor, "statistics": {}}
    )
    doc["devices"][0]["outputs"][0]["sensorUid"] = new_sensor  # stale id first
    assert _consider(engine, doc, known=known).reason == "unknown_id"
    doc["devices"][0]["outputs"][0]["sensorUid"] = SENSOR_A
    doc["devices"] = doc["devices"][:1]
    assert _consider(engine, doc, known=known) is None
    assert engine.route_for(new_output).key == "x"
    assert engine.route_for(METER) is None


def test_seq10_rejected_document_changes_nothing(tmp_path):
    engine = _engine(tmp_path)
    _apply_golden(engine)
    before = _applied_file(tmp_path).read_bytes()
    table = {u: engine.route_for(u) for u in (TEMP, HUM, METER)}
    doc = _doc(version=9)
    doc["devices"][0]["externalId"] = "bad id"
    assert _consider(engine, doc) is not None
    assert _applied_file(tmp_path).read_bytes() == before
    assert {u: engine.route_for(u) for u in table} == table


# --- engine behaviour --------------------------------------------------------


def test_corrupt_stored_document_sets_alarm_and_next_document_is_first(tmp_path):
    _applied_file(tmp_path).write_text("{not json")
    engine = _engine(tmp_path)
    assert engine.alarm == "applied_document_lost"
    assert not engine.has_document
    assert engine.route_for(TEMP) is None
    # the next document is treated as the first one: cutover against gateway.yaml applies
    doc = _doc()
    doc["devices"][0]["outputs"][0]["key"] = "other"
    assert _consider(engine, doc).reason == "cutover_mismatch"
    assert engine.alarm == "applied_document_lost"
    assert _consider(engine, _doc()) is None
    assert engine.alarm is None and engine.has_document


def test_clear_forgets_the_applied_document(tmp_path):
    engine = _engine(tmp_path)
    _apply_golden(engine)
    engine.clear()
    assert not engine.has_document and engine.route_for(TEMP) is None
    assert not _applied_file(tmp_path).exists()
    assert not _engine(tmp_path).has_document


def test_first_document_is_not_cut_over_checked_without_legacy_publications(tmp_path):
    engine = _engine(tmp_path)
    doc = _doc()
    doc["devices"][0]["outputs"][0]["key"] = "other"
    assert _consider(engine, doc, legacy={}) is None  # nothing was publishing


def test_persisted_before_memory_swap_crash_is_recovered_by_load(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    real_save = engine._store.save_applied

    def save_then_crash(applied):
        real_save(applied)
        raise RuntimeError("crash between persist and swap")

    monkeypatch.setattr(engine._store, "save_applied", save_then_crash)
    with pytest.raises(RuntimeError):
        _consider(engine, _doc())
    assert not engine.has_document  # memory untouched
    recovered = _engine(tmp_path)  # the file is a complete document
    assert recovered.has_document and recovered.route_for(TEMP) is not None


def test_persist_failure_changes_nothing_in_memory(tmp_path, monkeypatch):
    engine = _engine(tmp_path)

    def boom(applied):
        raise OSError("disk full")

    monkeypatch.setattr(engine._store, "save_applied", boom)
    rejection = _consider(engine, _doc())  # a write failure is a rejection, not an exception
    assert rejection is not None
    assert (rejection.reason, rejection.details) == ("malformed", [{"problem": "storage_failed"}])
    assert not engine.has_document


def test_unusable_apikey_rejects_without_changing_anything(tmp_path):
    engine = RoutingEngine(LinkStore(tmp_path), "bad/key")
    engine.load()
    assert _consider(engine, _doc()) is not None
    assert not engine.has_document and not _applied_file(tmp_path).exists()


def test_stored_document_unusable_with_current_apikey_sets_alarm(tmp_path):
    _apply_golden(_engine(tmp_path))
    engine = RoutingEngine(LinkStore(tmp_path), "bad/key")
    engine.load()
    assert engine.alarm == "applied_document_lost" and not engine.has_document


def test_get_set_engine(tmp_path):
    assert pr.get_engine() is None
    engine = _engine(tmp_path)
    pr.set_engine(engine)
    try:
        assert pr.get_engine() is engine
    finally:
        pr.set_engine(None)
    assert pr.get_engine() is None


# --- legacy_publications -----------------------------------------------------


def test_legacy_publications_match_resolve_route():
    from app.services import cloud_sync as cs

    settings = _settings()
    sensors = _sensors()
    legacy, unmatched = legacy_publications(settings, sensors, INSTALL)
    assert unmatched == []
    assert set(legacy) == {TEMP, HUM, METER}

    sync = cs.CloudSync()
    original = cs.settings
    cs.settings = settings
    try:
        calls = []
        for sensor in sensors:
            twin = sensor.twin_entity_id
            if sensor.registers:
                for reg in sensor.registers:
                    cfg = reg.to_driver_config()  # what the pipeline passes as attribute
                    calls.append((reg.output_uid, sensor.name, twin, cfg["twin_attribute"]))
            else:
                calls.append((sensor.value_output_uid, sensor.name, twin, None))
        for uid, name, twin, attribute in calls:
            attr = attribute or cs._get_sdm_attribute(name)
            route = sync._resolve_route(name, twin, attr)
            assert route is not None
            assert legacy[uid] == Publication(route.topic, route.key, route.statistics, route.window_s)
    finally:
        cs.settings = original


def test_legacy_publications_single_topic_without_device_list():
    settings = _settings(devices=[], topic="/legacy/topic")
    legacy, unmatched = legacy_publications(settings, _sensors(), INSTALL)
    assert unmatched == []
    assert legacy[TEMP] == Publication("/legacy/topic", "airTemperature", {}, None)
    assert legacy[HUM] == Publication("/legacy/topic", "relativeHumidity", {}, None)
    assert legacy[METER] == Publication("/legacy/topic", "meter_b", {}, None)


def test_legacy_publications_nothing_without_device_list_and_topic():
    assert legacy_publications(_settings(devices=[], topic=""), _sensors(), INSTALL) == ({}, [])


def test_legacy_skips_inactive_and_deleted_sensors():
    from datetime import UTC, datetime

    sensors = _sensors()
    sensors[0].is_active = False
    sensors[1].deleted_at = datetime(2026, 1, 1, tzinfo=UTC)
    assert legacy_publications(_settings(), sensors, INSTALL) == ({}, [])


def test_unmatched_legacy_publication_is_reported_by_name():
    sensors = _sensors()
    sensors[0].registers[1].output_uid = None
    legacy, unmatched = legacy_publications(_settings(), sensors, INSTALL)
    assert unmatched == [{"name": "probe-a/hum", "problem": "unmatched"}]
    assert set(legacy) == {TEMP, METER}


def test_register_without_measurement_on_its_device_is_absent_and_not_unmatched():
    sensors = _sensors()
    sensors[0].registers.append(SensorRegister(name="aux_raw", output_uid="aux-uid", address=2))
    legacy, unmatched = legacy_publications(_settings(), sensors, INSTALL)
    assert "aux-uid" not in legacy
    assert unmatched == []


def test_output_published_only_through_name_inference_is_in_legacy_and_first_document_omits_it(tmp_path):
    # hum has no explicit twin_attribute: the declaration says legacy.key null, yet today it publishes.
    legacy = _legacy()
    assert HUM in legacy
    engine = _engine(tmp_path)
    doc = _doc(removed=[])
    doc["devices"][0]["outputs"] = [o for o in doc["devices"][0]["outputs"] if o["outputUid"] != HUM]
    assert _consider(engine, doc).reason == "omits_published"


def test_legacy_sensor_without_entity_uses_single_topic_and_unknown_device_is_absent():
    sensors = _sensors()
    sensors[0].twin_entity_id = None  # no platform device assigned
    sensors[1].twin_entity_id = "dev-zzz"  # not in the device list
    legacy, _ = legacy_publications(_settings(topic="/legacy/topic"), sensors, INSTALL)
    assert legacy[TEMP] == Publication("/legacy/topic", "airTemperature", {}, None)
    assert METER not in legacy
    assert TEMP not in legacy_publications(_settings(), sensors, INSTALL)[0]  # no topic: skipped
