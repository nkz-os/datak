"""CloudSync and the queue on disk: what is sent, when, and what happens when it cannot be."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from app.config import DeviceRoute, Settings
from app.core.platform_wire import topic_for
from app.main import configure_stdlib_logging
from app.services import cloud_sync as cs
from app.services import platform_routing as pr
from app.services.link_store import LINK_FILENAME, LinkState, LinkStore
from app.services.outbox import Origin

APIKEY = "0123456789abcdef"
NOW = datetime.now(UTC).replace(second=0, microsecond=0)
TOPICS = {d: f"/{APIKEY}/{d}/attrs" for d in ("dev-a", "dev-b", "dev-c")}


@pytest.fixture
def settings(tmp_path, monkeypatch):
    s = Settings(
        data_dir=tmp_path, digital_twin_enabled=True, digital_twin_host="broker.example",
        digital_twin_username="logger", digital_twin_password="x",
        digital_twin_send_timestamp=True, digital_twin_publish_interval_s=60,
        digital_twin_devices=[
            DeviceRoute(externalId=d, topic=t, measurements=[{"key": "temp", "sdmAttribute": "airTemperature"}])
            for d, t in TOPICS.items()
        ],
    )
    monkeypatch.setattr(cs, "settings", s)
    return s


def _sync(connected=True):
    s = cs.CloudSync()
    s._connected = connected
    s._client = AsyncMock()
    return s


@pytest.fixture
async def sync(settings):
    s = _sync()
    s._trigger_reconnect = lambda: None  # the loop itself is tested elsewhere
    yield s
    await s.close()


async def _read(sync, minute, dev="dev-a", value=20.0):
    assert await sync.send_reading(
        sensor_id=1, sensor_name="x", value=value, timestamp=NOW + timedelta(minutes=minute, seconds=5),
        entity_id=dev, attribute="airTemperature",
    )


def _after(minute):
    return NOW + timedelta(minutes=minute + 1, seconds=10)


def _sent(sync):
    return [(c.args[0].split("/")[2], json.loads(c.args[1])["TimeInstant"]) for c in sync._client.publish.await_args_list]


def _sender():
    """The current connection, in the shape `_sent` reads."""
    return SimpleNamespace(_client=_Client.last)


def _iso(minute):
    return (NOW + timedelta(minutes=minute + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")


async def test_a_window_is_sent_with_confirmation(sync):
    await _read(sync, 0)
    assert await sync.flush_closed(_after(0)) == 1
    assert sync._client.publish.await_args.kwargs["qos"] == 1
    assert sync.queue_status()["queued"] == 0


async def test_windows_closed_while_disconnected_are_kept_and_sent_in_order(sync):
    sync._connected = False
    for minute in range(3):
        await _read(sync, minute)
        assert await sync.flush_closed(_after(minute)) == 0
    status = sync.queue_status()
    assert status["queued"] == 3
    assert status["oldest_at"] == (NOW + timedelta(minutes=1)).isoformat()
    sync._connected = True
    await _read(sync, 3)  # a new one goes to the end
    for _ in range(4):
        await sync.flush_closed(_after(3))
    assert _sent(sync) == [("dev-a", _iso(m)) for m in range(4)]


async def test_a_failed_send_is_repeated_and_nothing_overtakes_it(sync):
    sync._connected = False
    await _read(sync, 0)
    await sync.flush_closed(_after(0))
    await _read(sync, 1, dev="dev-b")
    sync._connected = True
    sync._client.publish.side_effect = [cs.aiomqtt.MqttError("down"), None, None]
    assert await sync.flush_closed(_after(1)) == 0
    assert sync._connected is False
    sync._connected = True
    assert await sync.flush_closed(_after(1)) == 2
    assert _sent(sync) == [("dev-a", _iso(0)), ("dev-a", _iso(0)), ("dev-b", _iso(1))]


async def test_rate_is_limited_per_second_and_per_device(sync, settings):
    sync._connected = False
    for minute in range(4):
        for dev in TOPICS:
            await _read(sync, minute, dev)
        await sync.flush_closed(_after(minute))
    sync._connected = True
    rounds = []
    while sync.queue_status()["queued"]:
        rounds.append(await sync.flush_closed(_after(4)))
    assert max(rounds) == 2  # two a second
    for dev in TOPICS:
        times = [t for d, t in _sent(sync) if d == dev]
        assert times == [_iso(m) for m in range(4)]
    # Never two messages of one Device in the same second, whatever the rate.
    settings.digital_twin_outbox_rate = 50
    sync._connected = False
    for minute in (5, 6):
        await _read(sync, minute)
        await sync.flush_closed(_after(minute))
    sync._connected = True
    assert await sync.flush_closed(_after(6)) == 1


async def test_without_timestamp_nothing_is_queued(sync, settings):
    """Sent late it would be dated on arrival: a false time is worse than a gap."""
    settings.digital_twin_send_timestamp = False
    sync._connected = False
    await _read(sync, 0)
    await sync.flush_closed(_after(0))
    assert sync.queue_status()["queued"] == 0


async def test_a_day_without_connection_arrives_complete_and_in_order(sync, settings):
    settings.digital_twin_outbox_rate = 10
    devices = [f"dev-{i}" for i in range(11)]
    account = sync._account()
    start = time.time() - 86400
    per_minute = [
        [(Origin(account, None, None, f"/{APIKEY}/{d}/attrs"), start + m * 60, json.dumps({"TimeInstant": f"{m:05d}"})) for d in devices]
        for m in range(1440)
    ]
    for windows in per_minute:
        sync._outbox_open().put(windows)
    assert sync.queue_status()["queued"] == 15840
    rounds = 0
    while sync.queue_status()["queued"]:
        rounds += 1
        assert await sync._send_queued() <= 10
        assert rounds <= 1584
    sent = _sent(sync)
    assert len(sent) == 15840
    assert sent == sorted(sent, key=lambda s: (s[1], devices.index(s[0])))


# --- a message that can never be delivered ------------------------------------------


async def _fail_on(sync, bad):
    async def publish(_topic, body, **_kw):
        if bad in body:
            raise cs.aiomqtt.MqttError("broker hung up")
    sync._client.publish.side_effect = publish


async def test_a_poison_message_is_set_aside_after_several_failures(sync):
    await _read(sync, 0, value=666.0)
    await _read(sync, 1, dev="dev-b")
    await _fail_on(sync, "666")
    for _ in range(10):
        sync._connected = True  # each time the connection itself comes back
        await sync.flush_closed(_after(1))
    assert sync.queue_status() | {"oldest_at": None} == sync.queue_status()
    assert (sync.queue_status()["queued"], sync.queue_status()["undeliverable"]) == (0, 1)
    assert ("dev-b", _iso(1)) in _sent(sync)
    assert len([s for s in _sent(sync) if s[0] == "dev-a"]) == 1 + cs._MAX_FAILURES


async def test_a_connection_that_does_not_work_never_sets_a_message_aside(sync):
    await _read(sync, 0)
    await _fail_on(sync, "temp")
    sync._client.unsubscribe.side_effect = cs.aiomqtt.MqttError("no answer")  # nothing else works either
    for _ in range(20):
        sync._connected = True
        await sync.flush_closed(_after(0))
    assert (sync.queue_status()["queued"], sync.queue_status()["undeliverable"]) == (1, 0)


async def test_a_link_that_only_passes_small_messages_sets_nothing_aside(sync):
    """Every real message fails although the probe passes: that is the link, not the messages."""
    sync._connected = False
    for minute in range(6):
        await _read(sync, minute)
        await sync.flush_closed(_after(minute))
    await _fail_on(sync, "temp")
    for _ in range(100):
        sync._connected = True
        await sync.flush_closed(_after(6))
    sync._client.publish.side_effect = None
    sync._client.publish.reset_mock()
    for _ in range(12):
        sync._connected = True
        await sync.flush_closed(_after(6))
    # At most the two under suspicion when the link came back are missing.
    assert len(_sent(sync)) >= 4
    assert sync.queue_status()["undeliverable"] <= 2


async def test_a_store_that_fails_is_repeated_and_never_breaks_the_stop(sync, monkeypatch):
    box = sync._outbox_open()
    real, failures = box.put, [sqlite3.OperationalError("disk")]

    def put(rows):
        if failures:
            raise failures.pop()
        real(rows)

    monkeypatch.setattr(box, "put", put)
    await _read(sync, 0)
    with pytest.raises(sqlite3.OperationalError):
        await sync.flush_closed(_after(0))
    assert await sync.flush_closed(_after(0)) == 1  # the next round stores and sends it
    failures.append(sqlite3.OperationalError("disk"))
    await _read(sync, 1)
    with pytest.raises(sqlite3.OperationalError):
        await sync.flush_closed(_after(1))
    await sync.close()
    assert sync._client is None


async def test_a_message_the_library_refuses_is_set_aside_at_once(sync):
    await _read(sync, 0)
    sync._client.publish.side_effect = ValueError("Payload too large.")
    await sync.flush_closed(_after(0))
    assert (sync.queue_status()["queued"], sync.queue_status()["undeliverable"]) == (0, 1)


# --- whose windows they are ----------------------------------------------------------


def _link(**over):
    data = {
        "platform_url": "https://platform.example", "datalogger_id": "dl-1", "credential": "c", "apikey": APIKEY,
        "mqtt_host": "mqtt.example", "mqtt_port": 8883, "mqtt_username": "logger", "mqtt_password": "p",
        "paired_at": NOW,
    }
    return LinkState(**(data | over))


@pytest.fixture
def document(tmp_path):
    class Engine:
        has_document = True

        def route_for(self, uid):
            return pr.Publication(topic_for(APIKEY, uid), "temp", {"mean": "temp"}, 60, uid)

    pr.set_engine(Engine())
    yield
    pr.set_engine(None)


async def _read_doc(sync, minute, dev="dev-a"):
    assert await sync.send_reading(
        sensor_id=1, sensor_name="x", value=1.0, timestamp=NOW + timedelta(minutes=minute, seconds=5), output_uid=dev)


async def test_platform_windows_are_stored_without_the_key(sync, document, tmp_path):
    sync.set_link(_link())
    sync._connected = False
    await _read_doc(sync, 0)
    await sync.flush_closed(_after(0))
    await _read_doc(sync, 1)
    await sync.close()  # an open window too
    for f in tmp_path.glob("outbox.db*"):
        assert APIKEY.encode() not in f.read_bytes(), f.name


async def test_a_new_key_of_the_same_datalogger_still_sends_the_queue(sync, document):
    sync.set_link(_link())
    sync._connected = False
    await _read_doc(sync, 0)
    await sync.flush_closed(_after(0))
    sync.set_link(_link(apikey="fedcba9876543210"))
    sync._connected = True
    assert await sync.flush_closed(_after(0)) == 1
    assert sync._client.publish.await_args.args[0] == "/fedcba9876543210/dev-a/attrs"


@pytest.mark.parametrize("new", [None, {"datalogger_id": "dl-2"}, {"mqtt_host": "other.example"}])
async def test_unpairing_or_changing_datalogger_empties_the_queue(sync, document, new):
    sync.set_link(_link())
    sync._connected = False
    await _read_doc(sync, 0)
    await sync.flush_closed(_after(0))
    sync.set_link(_link(**new) if new is not None else None)
    sync._connected = True
    assert await sync.flush_closed(_after(0)) == 0
    assert sync._client.publish.await_count == 0
    assert sync.queue_status()["queued"] == 0


@pytest.mark.parametrize("key", [APIKEY, "fedcba9876543210"])
async def test_sending_the_queue_after_a_restart_never_logs_the_key(sync, document, key):
    sync.set_link(_link())
    sync._connected = False
    await _read_doc(sync, 0)
    await sync.flush_closed(_after(0))
    await sync.close()
    again = _sync()  # before any new reading of that Device
    again.set_link(_link(apikey=key))
    again._outbox_open()
    with capture_logs() as logs:
        assert await again.flush_closed(_after(0)) == 1
    await again.close()
    assert key not in str(logs)
    assert [e["external_id"] for e in logs if e["event"] == "Twin window"] == ["dev-a"]


# --- stopping and starting ------------------------------------------------------------


class _Client:
    """A broker that accepts everything until told to hang up."""

    last: _Client

    def __init__(self, **kwargs):
        self.kwargs, self.publish, self.unsubscribe = kwargs, AsyncMock(), AsyncMock()
        self.hang_up = asyncio.Event()
        _Client.last = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.hang_up.set()

    @property
    def messages(self):
        return self

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.hang_up.wait()
        raise cs.aiomqtt.MqttError("Disconnected during message iteration")


@pytest.fixture
def broker(monkeypatch):
    monkeypatch.setattr(cs.aiomqtt, "Client", _Client)


async def test_open_windows_survive_an_ordered_restart(settings, broker):
    first = cs.CloudSync()
    await first.start()
    await _read(first, 0, value=10.0)
    await first.close()
    second = cs.CloudSync()
    await second.start()
    try:
        await _read(second, 0, value=20.0)  # the same minute goes on
        assert await second.flush_closed(_after(0)) == 1
        assert json.loads(_Client.last.publish.await_args.args[1])["temp"] == 15.0
    finally:
        await second.close()


async def test_a_queue_from_before_the_start_is_sent_without_waiting_for_a_reading(settings, broker, monkeypatch):
    monkeypatch.setattr(cs, "_TICK_S", 0.01)
    first = _sync(connected=False)
    await _read(first, 0)
    await first.flush_closed(_after(0))
    second = cs.CloudSync()
    await second.start()
    try:
        await asyncio.sleep(0.1)
        assert _Client.last.publish.await_count == 1
    finally:
        await second.close()
        await first.close()


async def test_a_lost_connection_is_noticed_without_publishing(settings, broker, monkeypatch):
    monkeypatch.setattr(cs, "_FIRST_RETRY_S", 0)
    s = cs.CloudSync()
    await s.start()
    old = _Client.last
    try:
        old.hang_up.set()
        await asyncio.sleep(0.05)
        assert _Client.last is not old and s.is_healthy
    finally:
        await s.close()


async def test_a_failed_boot_connection_is_retried(settings, monkeypatch):
    monkeypatch.setattr(cs, "_FIRST_RETRY_S", 0)
    failures = [OSError("no network")]

    class Flaky(_Client):
        async def __aenter__(self):
            if failures:
                raise failures.pop()
            return self

    monkeypatch.setattr(cs.aiomqtt, "Client", Flaky)
    s = cs.CloudSync()
    await s.start()
    try:
        assert not s.is_healthy
        await asyncio.sleep(0.05)
        assert s.is_healthy
    finally:
        await s.close()


async def test_two_reports_of_one_lost_connection_start_one_reconnect_that_a_stop_ends(settings, monkeypatch):
    class Refusing(_Client):
        async def __aenter__(self):
            raise OSError("no network")

    monkeypatch.setattr(cs.aiomqtt, "Client", Refusing)
    s = cs.CloudSync()
    await s.start()
    s.retry_if_down()
    s._trigger_reconnect()
    loops = [t for t in asyncio.all_tasks() if "_reconnect_loop" in repr(t)]
    assert len(loops) == 1
    await s.close()
    assert loops[0].done()


async def _with_an_unreadable_link(settings, document):
    """A paired logger leaves a queued and an open window; at the next start the link file is damaged."""
    LinkStore(settings.data_dir).save_link(_link())
    paired = cs.CloudSync()
    paired._load_link_once()
    await _read_doc(paired, 0)
    await paired.flush_closed(_after(0))
    await _read_doc(paired, 1)
    await paired.close()
    pr.set_engine(None)  # no link, no routing document
    (settings.data_dir / LINK_FILENAME).write_text("{")
    s = cs.CloudSync()
    await s.start()
    return s


async def test_an_unreadable_link_keeps_the_queue_until_it_is_repaired(settings, broker, document):
    damaged = await _with_an_unreadable_link(settings, document)
    await _read(damaged, 2, dev="dev-b")  # gateway.yaml goes on meanwhile
    assert await damaged.flush_closed(_after(2)) == 1
    assert _sent(_sender()) == [("dev-b", _iso(2))]
    assert damaged.queue_status()["queued"] == 1
    await damaged.close()

    LinkStore(settings.data_dir).save_link(_link())
    repaired = cs.CloudSync()
    await repaired.start()
    for _ in range(2):
        await repaired.flush_closed(_after(2))
    assert _sent(_sender()) == [("dev-a", _iso(0)), ("dev-a", _iso(1))]
    await repaired.close()


async def test_unpairing_an_unreadable_link_empties_the_queue(settings, broker, document):
    s = await _with_an_unreadable_link(settings, document)
    s.set_link(None)
    await s.flush_closed(_after(2))
    assert s.queue_status()["queued"] == 0 and _Client.last.publish.await_count == 0
    await s.close()


async def test_the_kept_queue_of_an_unreadable_link_is_no_growth_alarm(settings, broker, document, monkeypatch):
    s = await _with_an_unreadable_link(settings, document)
    now = time.time()
    for minute in range(20):
        monkeypatch.setattr(cs, "_wall", lambda m=minute: now + m * 60)
        s._watch_growth(minute * 60.0)
    assert s.queue_status()["growing"] is False
    await s.close()


async def test_a_reconnection_already_made_by_a_restart_is_not_repeated(settings, broker, monkeypatch):
    monkeypatch.setattr(cs, "_FIRST_RETRY_S", 0)
    s = cs.CloudSync()
    await s.start()
    s._trigger_reconnect()
    await s.restart()
    restarted = _Client.last
    await s._reconnect_task
    assert _Client.last is restarted and s.is_healthy
    await s.close()


# --- a queue that grows while connected --------------------------------------------------


async def test_alarm_when_the_queue_grows_while_connected(sync, monkeypatch):
    sync._outbox_open().put([(Origin(sync._account(), None, None, TOPICS["dev-a"]), time.time(), "{}")])
    clock = time.time()
    monkeypatch.setattr(cs, "_wall", lambda: clock)
    sync._watch_growth(0.0)
    clock += 200  # the oldest message gets older: nothing catches up
    sync._watch_growth(200.0)
    assert sync.queue_status()["growing"] is False  # not several minutes yet
    clock += 200
    sync._watch_growth(400.0)
    assert sync.queue_status()["growing"] is True
    sync._connected = False  # without a connection growing is the normal thing
    sync._watch_growth(430.0)
    assert sync.queue_status()["growing"] is False


async def test_no_alarm_while_a_long_queue_drains(sync, monkeypatch):
    box = sync._outbox_open()
    start = time.time() - 80000
    origin = Origin(sync._account(), None, None, TOPICS["dev-a"])
    box.put([(origin, start + i * 60, "{}") for i in range(50)])
    for step in range(20):
        monkeypatch.setattr(cs, "_wall", lambda s=step: start + 80000 + s * 30)
        sync._watch_growth(step * 30.0)
        for _ in range(2):  # two minutes of data every half minute
            box.delete(box.head().id)
        box.head()
    assert sync.queue_status()["growing"] is False


def test_limits_come_from_the_digital_twin_section_and_are_saved(tmp_path):
    path = tmp_path / "gateway.yaml"
    path.write_text("digital_twin:\n  outbox_rate: 5\n  outbox_max_days: 3\n  outbox_max_mb: 50\n")
    s = Settings.from_yaml(path)
    assert (s.digital_twin_outbox_rate, s.digital_twin_outbox_max_days, s.digital_twin_outbox_max_mb) == (5, 3, 50)
    s.save_to_yaml(path)
    again = Settings.from_yaml(path)
    assert (again.digital_twin_outbox_rate, again.digital_twin_outbox_max_days) == (5, 3)


def test_the_mqtt_library_never_logs_topics():
    """At DEBUG it writes every topic it publishes to, and a platform topic carries the key."""
    root = logging.getLogger()
    level, handlers = root.level, root.handlers[:]
    try:
        configure_stdlib_logging("DEBUG")
        assert not cs.aiomqtt.client.MQTT_LOGGER.isEnabledFor(logging.DEBUG)
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
