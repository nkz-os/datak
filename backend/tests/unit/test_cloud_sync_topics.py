"""Per-device topic routing for the northbound MQTT publisher."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import structlog

from app.config import DeviceRoute
from app.services import cloud_sync as cs
from app.services import outbox
from tests.doubles import QuietMqtt

TOPIC_A = "/0123456789abcdef/dev-a/attrs"
TOPIC_B = "/0123456789abcdef/dev-b/attrs"

DEVICES = [
    DeviceRoute(
        externalId="dev-a",
        name="A",
        topic=TOPIC_A,
        measurements=[
            {"key": "temp", "sdmAttribute": "airTemperature", "unit": "CEL"},
        ],
    ),
    DeviceRoute(
        externalId="dev-b",
        name="B",
        topic=TOPIC_B,
        measurements=[
            {"key": "relativeHumidity", "sdmAttribute": "relativeHumidity", "unit": "P1"},
        ],
    ),
]


@pytest.fixture(autouse=True)
def _in_january(monkeypatch):
    """These readings are dated; a queued window is dropped when it is too old."""
    monkeypatch.setattr(outbox, "_wall", lambda: datetime(2026, 1, 1, tzinfo=UTC).timestamp())


@pytest.fixture
def sync(monkeypatch):
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", True)
    monkeypatch.setattr(cs.settings, "digital_twin_topic", "")
    monkeypatch.setattr(cs.settings, "digital_twin_devices", list(DEVICES))
    monkeypatch.setattr(cs.settings, "digital_twin_send_timestamp", False)
    s = cs.CloudSync()
    s._connected = True
    s._client = AsyncMock()
    return s


async def _send(s, name="Air temp", attribute="airTemperature", twin=None, value=21.5):
    return await s.send_reading(
        sensor_id=1,
        sensor_name=name,
        value=value,
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        entity_id=twin,
        attribute=attribute,
    )


async def test_reading_goes_to_its_device_topic(sync):
    assert await _send(sync, twin="dev-a") is True
    topic, payload = sync._client.publish.call_args.args
    assert topic == TOPIC_A
    # platform maps the measurement key, not the SDM attribute
    assert payload == '{"temp": 21.5}'

    sync._client.publish.reset_mock()
    assert await _send(sync, name="Hum", attribute="relativeHumidity", twin="dev-b", value=50)
    topic, payload = sync._client.publish.call_args.args
    assert topic == TOPIC_B
    assert payload == '{"relativeHumidity": 50}'


async def test_twin_entity_urn_resolves_by_external_id(sync):
    assert await _send(sync, twin="urn:ngsi-ld:Device:acme:dev-a")
    assert sync._client.publish.call_args.args[0] == TOPIC_A


async def test_unknown_twin_entity_is_not_published_and_logged(sync):
    with structlog.testing.capture_logs() as logs:
        assert await _send(sync, twin="dev-zzz") is False
    sync._client.publish.assert_not_called()
    skipped = [entry for entry in logs if entry["event"] == "Sensor skipped: not a platform device"]
    assert skipped and skipped[0]["twin_entity_id"] == "dev-zzz"
    assert skipped[0]["sensor_name"] == "Air temp"


async def test_attribute_without_measurement_is_not_published(sync):
    assert await _send(sync, attribute="windSpeed", twin="dev-a") is False
    sync._client.publish.assert_not_called()


async def test_legacy_single_topic_when_no_twin_entity(sync, monkeypatch):
    monkeypatch.setattr(cs.settings, "digital_twin_devices", [])
    monkeypatch.setattr(cs.settings, "digital_twin_topic", "/legacy/topic")
    assert await _send(sync, twin="whatever")
    topic, payload = sync._client.publish.call_args.args
    assert topic == "/legacy/topic"
    assert payload == '{"airTemperature": 21.5}'


async def test_sensor_without_twin_entity_uses_legacy_topic_if_set(sync, monkeypatch):
    monkeypatch.setattr(cs.settings, "digital_twin_topic", "/legacy/topic")
    assert await _send(sync, twin=None)
    assert sync._client.publish.call_args.args[0] == "/legacy/topic"


async def test_sensor_without_twin_entity_and_no_legacy_topic_is_skipped(sync):
    assert await _send(sync, twin=None) is False
    sync._client.publish.assert_not_called()


async def test_timestamp_sent_only_if_supported(sync, monkeypatch):
    await _send(sync, twin="dev-a")
    assert "TimeInstant" not in sync._client.publish.call_args.args[1]

    monkeypatch.setattr(cs.settings, "digital_twin_send_timestamp", True)
    await _send(sync, twin="dev-a")
    assert '"TimeInstant": "2026-01-01T00:00:00Z"' in sync._client.publish.call_args.args[1]


async def test_payload_carries_timeinstant_when_enabled(sync, monkeypatch):
    """TimeInstant is UTC with a Z suffix, whatever the reading's tz."""
    import json
    from datetime import timedelta, timezone

    monkeypatch.setattr(cs.settings, "digital_twin_send_timestamp", True)
    cases = [
        datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 1, 1, 2, 0, 0, tzinfo=timezone(timedelta(hours=2))),
        datetime(2025, 12, 31, 23, 0, 0, tzinfo=timezone(timedelta(hours=-1))),
        datetime(2026, 1, 1, 0, 0, 0),  # naive is taken as UTC
    ]
    for ts in cases:
        await sync.send_reading(
            sensor_id=1, sensor_name="Air temp", value=21.5, timestamp=ts,
            entity_id="dev-a", attribute="airTemperature",
        )
        body = json.loads(sync._client.publish.call_args.args[1])
        assert body["TimeInstant"] == "2026-01-01T00:00:00Z"


# --- platform link: paired logger and applied routing document ----------------

import json as _json
from pathlib import Path

from app.config import Settings
from app.core.platform_wire import canonical_hash
from app.services import platform_routing as pr
from app.services.link_store import LinkState, LinkStore

_G = _json.loads((Path(__file__).parents[1] / "data" / "platform_link_golden.json").read_text())
_APIKEY = _G["topic"]["apikey"]
_TEMP = _G["declaration"]["sensors"][0]["outputs"][0]["outputUid"]
_SENSOR_A = _G["declaration"]["sensors"][0]["sensorUid"]
_HUM = _G["declaration"]["sensors"][0]["outputs"][1]["outputUid"]
_SENSOR_B = _G["declaration"]["sensors"][1]["sensorUid"]
_METER = _G["declaration"]["sensors"][1]["outputs"][0]["outputUid"]
_KNOWN = {_SENSOR_A: {_TEMP, _HUM}, _SENSOR_B: {_METER}}
_NOW = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)


def _link(**over):
    data = {
        "platform_url": "https://platform.example",
        "datalogger_id": "dev-a",
        "credential": "nkz_dl_SECRETSECRET",
        "apikey": _APIKEY,
        "mqtt_host": "mqtt.platform.example",
        "mqtt_port": 8883,
        "mqtt_username": "tenant-a",
        "mqtt_password": "pw-SECRET",
        "paired_at": _NOW,
    }
    data.update(over)
    return LinkState(**data)


@pytest.fixture
def engine(tmp_path):
    e = pr.RoutingEngine(LinkStore(tmp_path), _APIKEY)
    e.load()
    pr.set_engine(e)
    yield e
    pr.set_engine(None)


def _apply(engine, doc=None, known=None):
    doc = doc or _json.loads(_json.dumps(_G["routing"]))
    assert engine.consider(doc, canonical_hash(doc), known or _KNOWN, {}, 0) is None


class _FakeClient(QuietMqtt):
    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.publish = AsyncMock()
        _FakeClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None


async def test_paired_without_document_publishes_exactly_as_gateway_yaml(sync, monkeypatch, engine):
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", False)  # the link enables it
    sync.set_link(_link())
    assert not engine.has_document
    assert await _send(sync, twin="dev-a", attribute="airTemperature") is True
    topic, payload = sync._client.publish.call_args.args
    assert topic == TOPIC_A  # gateway.yaml topic, not one built from the apikey
    assert payload == '{"temp": 21.5, "TimeInstant": "2026-01-01T00:00:00Z"}'  # link: timestamp on


async def test_unpaired_ignores_an_engine_without_document(sync, engine):
    assert await _send(sync, twin="dev-a") is True
    assert sync._client.publish.call_args.args == (TOPIC_A, '{"temp": 21.5}')


async def test_with_document_routes_by_output_uid_and_builds_topic_from_apikey(sync, engine):
    sync.set_link(_link())
    _apply(engine)
    # no entity, no attribute match in gateway.yaml: only the uid decides
    ok = await sync.send_reading(
        sensor_id=1, sensor_name="whatever", value=3.0, timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        entity_id=None, attribute=None, output_uid=_METER,
    )
    assert ok is True
    topic, payload = sync._client.publish.call_args.args
    assert topic == f"/{_APIKEY}/dev-b/attrs"
    assert _json.loads(payload) == {"waterConsumption": 3.0, "TimeInstant": "2026-01-01T00:00:00Z"}


async def test_unrouted_output_is_dropped_and_logged_once(sync, engine):
    sync.set_link(_link())
    _apply(engine)
    with structlog.testing.capture_logs() as logs:
        for _ in range(3):
            ok = await sync.send_reading(
                sensor_id=1, sensor_name="Air temp", value=1.0, timestamp=_NOW,
                entity_id="dev-a", attribute="airTemperature", output_uid="not-in-document",
            )
            assert ok is False
        assert await sync.send_reading(
            sensor_id=1, sensor_name="Air temp", value=1.0, timestamp=_NOW,
            entity_id="dev-a", attribute="airTemperature", output_uid=None,
        ) is False
    sync._client.publish.assert_not_called()
    skipped = [e for e in logs if e["event"] == "Reading skipped: output not in routing document"]
    assert len(skipped) == 2  # one per cause (the unknown uid; the missing uid)


async def test_apply_keeps_open_window_of_unchanged_output(sync, engine):
    sync.set_link(_link())
    _apply(engine)
    ts = datetime(2026, 1, 1, 0, 0, 10, tzinfo=UTC)
    assert await sync.send_reading(
        sensor_id=1, sensor_name="probe-a", value=20.0, timestamp=ts,
        entity_id=None, attribute=None, output_uid=_TEMP,
    )
    new_sensor, new_output = "00000000-0000-4000-8000-0000000000b1", "00000000-0000-4000-8000-0000000000b2"
    doc = _json.loads(_json.dumps(_G["routing"]))
    doc["version"] = 8
    doc["devices"][1]["outputs"].append(
        {"key": "extra", "outputUid": new_output, "sensorUid": new_sensor, "statistics": {}}
    )
    _apply(engine, doc, known={**_KNOWN, new_sensor: {new_output}})
    assert engine.route_for(new_output) is not None
    sent = await sync.flush_closed(datetime(2026, 1, 1, 0, 2, 0, tzinfo=UTC))
    assert sent == 1
    topic, payload = sync._client.publish.call_args.args
    assert topic == f"/{_APIKEY}/dev-a/attrs"
    assert _json.loads(payload) == {"t": 20.0, "tMax": 20.0, "TimeInstant": "2026-01-01T00:01:00Z"}
    sync._window.discard_open()
    if sync._flush_task:
        sync._flush_task.cancel()


async def test_paired_mqtt_uses_tls_on_any_port(monkeypatch):
    _FakeClient.instances = []
    monkeypatch.setattr(cs, "ConfirmedClient", _FakeClient)
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", False)
    s = cs.CloudSync()
    s.set_link(_link(mqtt_port=1883))
    await s.start()
    kwargs = _FakeClient.instances[0].kwargs
    assert kwargs["tls_context"] is not None
    assert (kwargs["hostname"], kwargs["port"], kwargs["username"]) == ("mqtt.platform.example", 1883, "tenant-a")
    assert s._connected
    await s.stop()


async def test_unpaired_start_is_unchanged_for_a_plain_port(monkeypatch):
    _FakeClient.instances = []
    monkeypatch.setattr(cs, "ConfirmedClient", _FakeClient)
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", True)
    monkeypatch.setattr(cs.settings, "digital_twin_host", "broker.example")
    monkeypatch.setattr(cs.settings, "digital_twin_port", 1883)
    monkeypatch.setattr(cs.settings, "digital_twin_username", "u")
    monkeypatch.setattr(cs.settings, "digital_twin_password", "p")
    monkeypatch.setattr(cs.settings, "data_dir", Path("/nonexistent-dir-for-test"))
    s = cs.CloudSync()
    await s.start()
    kwargs = _FakeClient.instances[0].kwargs
    assert kwargs["tls_context"] is None and kwargs["hostname"] == "broker.example"
    assert (kwargs["username"], kwargs["password"]) == ("u", "p")
    await s.stop()


async def test_fresh_logger_pairs_applies_and_publishes_dated(monkeypatch, tmp_path):
    _FakeClient.instances = []
    monkeypatch.setattr(cs, "ConfirmedClient", _FakeClient)
    monkeypatch.setattr(cs, "settings", Settings(data_dir=tmp_path))  # no digital_twin section
    LinkStore(tmp_path).save_link(_link())
    e = pr.RoutingEngine(LinkStore(tmp_path), _APIKEY)
    e.load()
    pr.set_engine(e)
    s = cs.CloudSync()
    try:
        await s.start()
        assert s._connected
        _apply(e)
        assert await s.send_reading(
            sensor_id=1, sensor_name="probe-a", value=18.0, timestamp=datetime(2026, 1, 1, 0, 0, 5, tzinfo=UTC),
            output_uid=_TEMP,
        )
        assert await s.flush_closed(datetime(2026, 1, 1, 0, 2, 0, tzinfo=UTC)) == 1
        topic, payload = _FakeClient.instances[0].publish.call_args.args
        assert topic == f"/{_APIKEY}/dev-a/attrs"
        assert _json.loads(payload)["TimeInstant"] == "2026-01-01T00:01:00Z"
    finally:
        pr.set_engine(None)
        await s.close()


# --- log lines name a document route by externalId, never by its topic -----------


@pytest.mark.parametrize("connected", [True, False])
async def test_document_route_log_lines_carry_the_external_id_not_the_topic(sync, engine, monkeypatch, connected):
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", False)
    sync.set_link(_link())
    _apply(engine)
    sync._connected = connected
    assert await sync.send_reading(
        sensor_id=1, sensor_name="probe-a", value=20.0, timestamp=datetime(2026, 1, 1, 0, 0, 10, tzinfo=UTC),
        entity_id=None, attribute=None, output_uid=_TEMP,
    )
    with structlog.testing.capture_logs() as logs:
        await sync.flush_closed(datetime(2026, 1, 1, 0, 2, 0, tzinfo=UTC))
    sent = [e for e in logs if e["event"] == "Twin window"]
    queued = [e for e in logs if e["event"] == "Twin windows queued: not connected"]
    assert (len(sent), len(queued)) == ((1, 0) if connected else (0, 1))
    assert all(e["external_id"] == "dev-a" and "topic" not in e for e in sent)
    assert _APIKEY not in _json.dumps(logs, default=str)
    sync._window.discard_open()
    if sync._flush_task:
        sync._flush_task.cancel()


@pytest.mark.parametrize("connected", [True, False])
async def test_gateway_yaml_route_log_lines_still_carry_the_topic(sync, monkeypatch, connected):
    monkeypatch.setattr(cs.settings, "digital_twin_publish_interval_s", 60)
    sync._connected = connected
    assert await _send(sync, twin="dev-a")
    with structlog.testing.capture_logs() as logs:
        await sync.flush_closed(datetime(2026, 1, 1, 0, 2, 0, tzinfo=UTC))
    events = [e for e in logs if e["event"] in ("Twin window", "Twin window not sent")]
    assert len(events) == 1 and events[0]["topic"] == TOPIC_A and "external_id" not in events[0]
    sync._window.discard_open()
    if sync._flush_task:
        sync._flush_task.cancel()


async def test_unpair_forgets_the_external_id_map_so_yaml_logs_as_on_main(sync, engine, monkeypatch):
    monkeypatch.setattr(cs.settings, "digital_twin_publish_interval_s", 60)
    sync.set_link(_link())
    _apply(engine)
    assert await sync.send_reading(
        sensor_id=1, sensor_name="probe-a", value=1.0, timestamp=_NOW,
        entity_id=None, attribute=None, output_uid=_TEMP,
    )
    assert sync._external_by_topic
    sync.set_link(None)
    assert sync._external_by_topic == {}
    assert await _send(sync, twin="dev-a")
    with structlog.testing.capture_logs() as logs:
        await sync.flush_closed(datetime(2026, 1, 1, 0, 2, 0, tzinfo=UTC))
    events = [e for e in logs if e["event"] == "Twin window"]
    assert events and events[0]["topic"] == TOPIC_A and "external_id" not in events[0]
    sync._window.discard_open()
    if sync._flush_task:
        sync._flush_task.cancel()


_DOC_TOPIC = f"/{_APIKEY}/dev-a/attrs"


async def _document_reading(sync):
    return await sync.send_reading(
        sensor_id=1, sensor_name="probe-a", value=20.0, timestamp=_NOW,
        entity_id=None, attribute=None, output_uid=_TEMP,
    )


def _stop_flusher(sync):
    if sync._flush_task:
        sync._flush_task.cancel()


async def test_unpair_drops_open_document_windows_with_yaml_off(sync, engine, monkeypatch):
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", False)
    sync.set_link(_link())
    _apply(engine)
    assert await _document_reading(sync)
    with structlog.testing.capture_logs() as logs:
        sync.set_link(None)
        sync._connected = False  # unpairing to a disabled yaml stops the publisher
        sent = await sync.flush_closed(_NOW + timedelta(hours=1))
    assert sent == 0 and sync._client.publish.await_count == 0
    assert _APIKEY not in _json.dumps(logs, default=str)
    assert [e for e in logs if e["event"] == "Twin window not sent"] == []
    dropped = [e for e in logs if "dropped" in e["event"].lower()]
    assert dropped and dropped[0]["count"] == 1
    _stop_flusher(sync)


async def test_unpair_with_yaml_on_keeps_yaml_windows_and_drops_document_ones(sync, engine, monkeypatch):
    monkeypatch.setattr(cs.settings, "digital_twin_publish_interval_s", 60)
    sync.set_link(_link())
    _apply(engine)
    assert await _document_reading(sync)
    sync.set_link(None)
    assert await _send(sync, twin="dev-a")  # the yaml route's own window
    with structlog.testing.capture_logs() as logs:
        sent = await sync.flush_closed(_NOW + timedelta(hours=1))
    topics = [c.args[0] for c in sync._client.publish.await_args_list]
    assert sent == 1 and topics == [TOPIC_A]
    assert _APIKEY not in _json.dumps([e for e in logs if e["event"] != "Twin window"], default=str)
    _stop_flusher(sync)


async def test_repair_with_another_apikey_drops_the_old_document_windows(sync, engine, monkeypatch):
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", False)
    sync.set_link(_link())
    _apply(engine)
    assert await _document_reading(sync)
    with structlog.testing.capture_logs() as logs:
        sync.set_link(_link(apikey="fedcba9876543210"))
        sent = await sync.flush_closed(_NOW + timedelta(hours=1))
    assert sent == 0 and sync._client.publish.await_count == 0
    assert _APIKEY not in _json.dumps(logs, default=str)
    _stop_flusher(sync)


async def test_set_link_with_the_same_apikey_keeps_open_windows(sync, engine, monkeypatch):
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", False)
    sync.set_link(_link())
    _apply(engine)
    assert await _document_reading(sync)
    sync.set_link(_link(mqtt_password="other"))
    assert await sync.flush_closed(_NOW + timedelta(hours=1)) == 1
    assert sync._client.publish.call_args.args[0] == _DOC_TOPIC
    _stop_flusher(sync)


class _Recorder(QuietMqtt):
    """aiomqtt client double that records creation and closing."""

    created: list = []

    def __init__(self, **kwargs):
        self.open = False
        _Recorder.created.append(self)

    async def __aenter__(self):
        await asyncio.sleep(0)  # a real connect yields: this is where restarts interleave
        self.open = True
        return self

    async def __aexit__(self, *exc):
        await asyncio.sleep(0)
        self.open = False


async def test_overlapping_restarts_never_leave_an_unclosed_client(monkeypatch):
    _Recorder.created = []
    monkeypatch.setattr(cs, "ConfirmedClient", _Recorder)
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", True)
    monkeypatch.setattr(cs.settings, "digital_twin_host", "broker.example")
    s = cs.CloudSync()
    s.set_link(None)
    await s.start()
    await asyncio.gather(s.restart(), s.restart(), s.restart())
    live = [c for c in _Recorder.created if c.open]
    assert len(live) == 1 and live[0] is s._client and s.is_healthy
    await s.stop()
    assert not any(c.open for c in _Recorder.created)


async def test_unserialised_stop_start_would_leak(monkeypatch):
    """Negative control: the old pattern, concurrent, leaves clients open."""
    _Recorder.created = []
    monkeypatch.setattr(cs, "ConfirmedClient", _Recorder)
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", True)
    monkeypatch.setattr(cs.settings, "digital_twin_host", "broker.example")
    s = cs.CloudSync()
    s.set_link(None)
    await s.start()

    async def old_way():
        await s.stop()
        await s.start()

    await asyncio.gather(old_way(), old_way())
    assert len([c for c in _Recorder.created if c.open]) > 1


async def test_reconnect_loop_ends_when_the_target_is_no_longer_enabled(monkeypatch):
    _Recorder.created = []
    monkeypatch.setattr(cs, "_BASE_BACKOFF", 0)
    monkeypatch.setattr(cs, "ConfirmedClient", _Recorder)
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", False)
    monkeypatch.setattr(cs.settings, "digital_twin_host", "broker.example")
    s = cs.CloudSync()
    s.set_link(_link())  # enabled through the link
    s._trigger_reconnect()
    s.set_link(None)  # unpaired to a disabled yaml before the first attempt
    await asyncio.wait_for(s._reconnect_task, timeout=5)  # ends, instead of looping for ever
    assert s._reconnect_task.done() and _Recorder.created == []


async def test_reconnect_loop_ends_when_the_host_is_gone(monkeypatch):
    monkeypatch.setattr(cs, "_BASE_BACKOFF", 0)
    monkeypatch.setattr(cs.settings, "digital_twin_enabled", True)
    monkeypatch.setattr(cs.settings, "digital_twin_host", "")
    s = cs.CloudSync()
    s.set_link(None)
    s._trigger_reconnect()
    await asyncio.wait_for(s._reconnect_task, timeout=5)


# --- moving the logger to another tenant (PND-686) ---------------------------------
# gateway.yaml routes and its account belong to tenant A. A link to tenant B (other apikey
# AND other account) must not send A's readings, and drops A's open windows with a count
# and their interval in the log.

_OTHER_APIKEY = "fedcba9876543210"


def _link_b(**over):
    return _link(datalogger_id="dl-b", apikey=_OTHER_APIKEY, mqtt_username="tenant-b", **over)


async def test_paired_with_another_tenant_without_document_sends_nothing_of_gateway_yaml(sync, monkeypatch, engine):
    monkeypatch.setattr(cs.settings, "digital_twin_username", "tenant-a")
    sync.set_link(_link_b())
    assert not engine.has_document
    assert await _send(sync, twin="dev-a", attribute="airTemperature") is False
    sync._client.publish.assert_not_called()
    assert sync._window is None or not sync._window.dump_open()


async def test_other_apikey_on_the_same_account_keeps_gateway_yaml_routes(sync, monkeypatch, engine):
    # Negative control: a key change on the same account is not a move.
    monkeypatch.setattr(cs.settings, "digital_twin_username", "tenant-a")
    sync.set_link(_link(apikey=_OTHER_APIKEY))
    assert await _send(sync, twin="dev-a", attribute="airTemperature") is True
    assert sync._client.publish.call_args.args[0] == TOPIC_A


async def test_pairing_with_another_tenant_drops_open_gateway_yaml_windows_with_count_and_interval(sync, monkeypatch):
    monkeypatch.setattr(cs.settings, "digital_twin_username", "tenant-a")
    monkeypatch.setattr(cs.settings, "digital_twin_publish_interval_s", 60)
    assert await _send(sync, twin="dev-a", attribute="airTemperature") is True
    assert [t for t, _, _ in sync._window.dump_open()] == [TOPIC_A]
    with structlog.testing.capture_logs() as logs:
        sync.set_link(_link_b())
    assert not sync._window.dump_open()
    [line] = [x for x in logs if x["event"] == "Open gateway.yaml windows of another destination dropped"]
    assert line["count"] == 1
    assert line["first_window_end"] == line["last_window_end"] == "2026-01-01T00:01:00+00:00"
    assert TOPIC_A not in str(line)  # the topic holds the apikey


async def test_pairing_with_the_same_destination_keeps_open_gateway_yaml_windows(sync, monkeypatch):
    monkeypatch.setattr(cs.settings, "digital_twin_username", "tenant-a")
    monkeypatch.setattr(cs.settings, "digital_twin_publish_interval_s", 60)
    assert await _send(sync, twin="dev-a", attribute="airTemperature") is True
    sync.set_link(_link())
    assert [t for t, _, _ in sync._window.dump_open()] == [TOPIC_A]


async def test_a_reading_skipped_after_a_move_is_logged_once_per_link(sync, monkeypatch, engine):
    monkeypatch.setattr(cs.settings, "digital_twin_username", "tenant-a")
    skipped = "Reading skipped: gateway.yaml route of another destination"
    with structlog.testing.capture_logs() as logs:
        sync.set_link(_link_b())
        await _send(sync, twin="dev-a", attribute="airTemperature")
        await _send(sync, twin="dev-a", attribute="airTemperature")
        sync.set_link(_link(datalogger_id="dl-c", apikey="0011223344556677", mqtt_username="tenant-c"))
        await _send(sync, twin="dev-a", attribute="airTemperature")
    assert [x["event"] for x in logs].count(skipped) == 2  # once for B, once again for C
    assert TOPIC_A not in str(logs)


async def test_a_move_drops_open_document_windows_with_count_and_interval(sync, monkeypatch, engine):
    # On a logger paired and with a document (the bench), the old tenant's windows are document ones.
    monkeypatch.setattr(cs.settings, "digital_twin_username", "tenant-a")
    sync.set_link(_link())
    _apply(engine)
    assert await _document_reading(sync)
    with structlog.testing.capture_logs() as logs:
        sync.set_link(_link_b())
    [line] = [x for x in logs if x["event"] == "Open platform windows dropped"]
    assert line["count"] == 1
    assert line["first_window_end"] == line["last_window_end"] == "2026-12-09T10:01:00+00:00"
    assert _APIKEY not in _json.dumps(logs, default=str)
    _stop_flusher(sync)
