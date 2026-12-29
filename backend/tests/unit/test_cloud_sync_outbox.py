"""CloudSync and the queue on disk: what is sent, when, and what happens when it cannot be."""

from __future__ import annotations

import asyncio
import json
import logging
import random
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
async def sync(settings, monkeypatch):
    monkeypatch.setattr(cs, "_TICK_S", 3600)  # the tests make every tick themselves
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


# --- nobody receives them ---------------------------------------------------------------


NOBODY = cs.NotReceivedError(0x10)


@pytest.fixture
def clock(monkeypatch):
    """Seconds of the monotonic clock, moved by hand."""
    now = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(cs, "_mono", lambda: now.t)
    return now


def _deaf(sync, *devices):
    """The broker confirms, and says that nobody is subscribed, for these Devices."""
    deaf = set(devices)

    async def publish(topic, *_args, **_kwargs):
        if topic.split("/")[2] in deaf:
            raise NOBODY

    sync._client.publish.side_effect = publish
    return deaf


async def _queue(sync, minutes, devices):
    sync._connected = False
    for minute in minutes:
        for dev in devices:
            await _read(sync, minute, dev)
        await sync.flush_closed(_after(minute))
    sync._connected = True
    sync._client.publish.reset_mock()


async def test_a_window_nobody_receives_is_kept_and_sent_later(sync, clock):
    await _queue(sync, range(2), ["dev-a"])
    deaf = _deaf(sync, "dev-a")
    with capture_logs() as logs:
        assert await sync.flush_closed() == 0
        status = sync.queue_status()
        assert (status["queued"], status["unheard"], status["undeliverable"]) == (2, 1, 0)
        assert status["unheard_since"] is not None
        assert sync._connected is True  # the connection is fine: no reconnection
        deaf.clear()
        clock.t += 5
        for _ in range(2):
            await sync.flush_closed()
    assert _sent(sync) == [("dev-a", _iso(0)), ("dev-a", _iso(0)), ("dev-a", _iso(1))]
    status = sync.queue_status()
    assert (status["queued"], status["unheard"], status["unheard_since"]) == (0, 0, None)
    assert [e["event"] for e in logs if e["log_level"] in ("warning", "error")] == [
        "Windows kept: the broker has no subscriber for their topic"]


async def test_what_is_said_about_a_platform_device_never_carries_the_key(sync, document, clock):  # noqa: ARG001
    sync.set_link(_link())
    await _read_doc(sync, 0)
    deaf = _deaf(sync, "dev-a")
    with capture_logs() as logs:
        await sync.flush_closed(_after(0))
        deaf.clear()
        clock.t += 5
        assert await sync.flush_closed() == 1
    said = [e for e in logs if e["event"].startswith("Windows")]
    assert [e["external_id"] for e in said] == ["dev-a", "dev-a"]
    assert APIKEY not in str(logs)


async def test_a_device_nobody_receives_never_holds_up_the_others(sync, clock):
    await _queue(sync, range(5), ["dev-a", "dev-b"])
    _deaf(sync, "dev-a")  # for ever
    for _ in range(600):
        await sync.flush_closed()
        clock.t += 1
    assert [x for x in _sent(sync) if x[0] == "dev-b"] == [("dev-b", _iso(m)) for m in range(5)]
    assert sync.queue_status()["queued"] == 5  # dev-a keeps its place, within the limits of the queue
    assert {x for x in _sent(sync) if x[0] == "dev-a"} == {("dev-a", _iso(0))}


async def test_no_permission_is_not_reported_as_nobody_there(sync, clock):
    await _queue(sync, range(1), ["dev-a", "dev-b"])
    reasons = {"dev-a": 0x87, "dev-b": 0x10}

    async def publish(topic, *_args, **_kwargs):
        raise cs.NotReceivedError(reasons[topic.split("/")[2]])

    sync._client.publish.side_effect = publish
    with capture_logs() as logs:
        await sync.flush_closed()
        assert (sync.queue_status()["unheard"], sync.queue_status()["refused"]) == (1, 1)
        reasons["dev-a"] = 0x10  # allowed again, and the agent is away
        clock.t += 5
        await sync.flush_closed()
    assert (sync.queue_status()["unheard"], sync.queue_status()["refused"]) == (2, 0)
    assert [e["event"] for e in logs if e["log_level"] == "warning"] == [
        "Windows kept: the broker does not let this account publish them",
        "Windows kept: the broker has no subscriber for their topic", "Windows kept: the broker has no subscriber for their topic"]


async def test_the_wait_grows_up_to_a_minute(sync, clock):
    await _queue(sync, range(1), ["dev-a"])
    _deaf(sync, "dev-a")
    tried = []
    for _ in range(300):
        before = sync._client.publish.await_count
        await sync.flush_closed()
        if sync._client.publish.await_count > before:
            tried.append(clock.t)
        clock.t += 1
    assert [b - a for a, b in zip(tried, tried[1:], strict=False)] == [5, 10, 20, 40, 60, 60, 60]


async def test_tries_nobody_receives_count_for_the_rate(sync, clock):  # noqa: ARG001
    await _queue(sync, range(2), list(TOPICS))
    _deaf(sync, *TOPICS)
    await sync.flush_closed()
    assert sync._client.publish.await_count == 2


async def _until(done, sync, clock, each=None):
    for _ in range(300):
        if done():
            return
        await _ticks(sync, clock, 1, each)
    raise AssertionError("it never happens")


async def _ticks(sync, clock, n, each=None):
    for second in range(n):
        if each is not None:
            each(second)
        await sync._send_queued()
        sync._watch_growth(clock.t)
        clock.t += 1


def _put(sync, dev, end, n=1):
    """`n` windows straight into the queue, a minute apart."""
    sync._outbox_open().put([
        (Origin(sync._account(), None, None, f"/{APIKEY}/{dev}/attrs"), end + i * 60, json.dumps({"TimeInstant": i}))
        for i in range(n)])


def _tried(sync, start):
    return [c.args[0].split("/")[2] for c in sync._client.publish.await_args_list if c.args[0].split("/")[2].startswith(start)]


async def test_when_one_is_received_again_the_others_do_not_wait(sync, clock):
    names = [f"dev-{i}" for i in range(6)]
    deaf = _deaf(sync, *names)
    for name in names:  # their turns come ten seconds apart
        _put(sync, name, time.time())
        await _ticks(sync, clock, 10)
    await _ticks(sync, clock, 300)
    deaf.clear()
    await _until(lambda: sync.queue_status()["queued"] < 6, sync, clock)
    await _ticks(sync, clock, 3)
    assert sync.queue_status()["queued"] == 0


async def test_many_that_return_are_not_slowed_down_by_those_that_do_not(sync, clock):
    for i in range(60):
        _put(sync, f"never-{i}", time.time())
        _put(sync, f"back-{i}", time.time())
    deaf = _deaf(sync, *(f"{k}-{i}" for i in range(60) for k in ("never", "back")))
    await _ticks(sync, clock, 400)
    deaf -= {f"back-{i}" for i in range(60)}
    sync._client.publish.reset_mock()
    await _ticks(sync, clock, 180)
    assert len(_tried(sync, "back")) == 60


async def _reconnecting(sync, clock, n, each=None):
    """Ticks of a broker that takes the connection again at once. Returns how many times."""
    times = 0
    for second in range(n):
        if not sync._connected:
            sync._held.retry_all()
            sync._connected, times = True, times + 1
        await _ticks(sync, clock, 1, each and (lambda _, s=second: each(s)))
    return times


def _broken(sync, broken, deaf=()):
    """The broker hangs up on the topics of `broken`; nobody receives those of `deaf`."""
    async def publish(topic, *_args, **_kwargs):
        dev = topic.split("/")[2]
        if dev in deaf:
            raise NOBODY
        if dev in broken:
            raise cs.aiomqtt.MqttError("the broker hung up")
        received.append(dev)

    received: list[str] = []
    sync._client.publish.side_effect = publish
    return received


async def test_a_held_device_does_not_hide_the_message_that_breaks_the_connection(sync, clock):
    _put(sync, "dev-a", time.time())  # older, and nobody receives it
    _put(sync, "dev-b", time.time())
    _put(sync, "dev-c", time.time(), 3)
    received = _broken(sync, {"dev-b"}, {"dev-a"})
    assert await _reconnecting(sync, clock, 300) <= 5
    status = sync.queue_status()
    assert (status["undeliverable"], status["queued"], status["unheard"]) == (1, 1, 1)
    assert received == ["dev-c"] * 3


async def test_others_that_arrive_do_not_clear_the_suspicion(sync, clock):
    held = [f"held-{i}" for i in range(20)]
    for name in held:
        _put(sync, name, time.time())
    _put(sync, "dev-b", time.time())
    deaf = set(held)
    _broken(sync, {"dev-b"}, deaf)
    await _until(lambda: not sync._connected, sync, clock)
    failures = 1
    while not sync.queue_status()["undeliverable"]:
        assert failures < cs._MAX_FAILURES + 1
        deaf.discard(next(iter(sorted(deaf))))  # on every connection something older gets through
        sync._held.retry_all()
        sync._connected = True
        await _until(lambda: not sync._connected, sync, clock)
        failures += 1


@pytest.mark.parametrize("backlog", [2, 4, 6])
async def test_many_impossible_messages_of_one_device_do_not_stop_the_others(sync, clock, backlog):
    for _ in range(backlog):
        for name in ("broken", "good-0", "good-1"):
            _put(sync, name, time.time())
    received = _broken(sync, {"broken"})

    def live(second):
        if second % 60 == 0:
            _put(sync, "good-0", time.time())

    await _reconnecting(sync, clock, 600, live)
    assert len(received) == 2 * backlog + 10
    assert sync.queue_status()["undeliverable"] == backlog


async def test_a_link_that_drops_every_window_condemns_none_even_if_a_held_one_is_answered(sync, clock):
    names = {f"dev-{i}" for i in range(8)}
    _put(sync, "held", time.time())
    for _ in range(3):
        for name in sorted(names):
            _put(sync, name, time.time())
    broken = set(names)
    received = _broken(sync, broken, {"held"})
    await _reconnecting(sync, clock, 300)
    broken.clear()
    await _reconnecting(sync, clock, 300)
    assert len(received) == 24


@pytest.mark.parametrize("seed", range(12))
async def test_whatever_happens_every_window_arrives_once_and_in_order(sync, clock, seed):
    """Topics held and released, refused, connections cut before or after the delivery, and a few
    messages the broker hangs up on. Afterwards everything works."""
    chance = random.Random(seed)
    devices = [f"dev-{i}" for i in range(6)]
    held: dict[str, int] = {}
    poison, received, unsure, calm, made = set(), [], set(), False, 0

    async def publish(topic, body, **_kwargs):
        window = (topic.split("/")[2], json.loads(body)["TimeInstant"])
        if window in poison:
            raise cs.aiomqtt.MqttError("the broker hung up")
        if window[0] in held:
            raise cs.NotReceivedError(held[window[0]])
        if not calm and chance.random() < 0.02:
            if chance.random() < 0.5:  # it arrived, and the confirmation did not
                received.append(window)
                unsure.add(window)
            raise cs.aiomqtt.MqttError("no confirmation")
        received.append(window)

    sync._client.publish.side_effect = publish

    def happen(_second):
        nonlocal made
        if chance.random() < 0.15:
            window = (chance.choice(devices), made)
            made += 1
            if chance.random() < 0.05:
                poison.add(window)
            sync._outbox_open().put([(Origin(sync._account(), None, None, f"/{APIKEY}/{window[0]}/attrs"),
                                      time.time(), json.dumps({"TimeInstant": window[1]}))])
        if chance.random() < 0.02:
            held[chance.choice(devices)] = chance.choice([0x10, 0x87])
        if held and chance.random() < 0.02:
            held.pop(chance.choice(sorted(held)))

    await _reconnecting(sync, clock, 1200, happen)
    held.clear()
    calm = True
    await _reconnecting(sync, clock, 900)
    assert sync.queue_status()["queued"] == 0
    assert sync.queue_status()["undeliverable"] == len(poison)
    once = [w for i, w in enumerate(received) if w not in received[:i]]
    assert len(once) == made - len(poison)
    assert {w for w in once if received.count(w) > 1} <= unsure
    for device in devices:
        mine = [n for d, n in once if d == device]
        assert mine == sorted(mine), device


@pytest.mark.parametrize("before_ms", [1, 5, 9])
async def test_a_topic_whose_turn_comes_while_the_queue_is_read_is_not_forgotten(sync, clock, monkeypatch, before_ms):
    _put(sync, "dev-a", time.time())
    _deaf(sync, "dev-a")
    await _ticks(sync, clock, 1)
    head = sync._outbox.head

    def slow(*args):
        row = head(*args)
        clock.t += 0.004
        return row

    monkeypatch.setattr(sync._outbox, "head", slow)
    clock.t = 1005 - before_ms / 1000
    await sync._send_queued()
    assert sync.queue_status()["unheard"] == 1


async def test_an_unreadable_link_does_not_make_held_topics_be_forgotten(sync, clock):
    _put(sync, "dev-a", time.time())
    _deaf(sync, "dev-a")
    await _ticks(sync, clock, 1)
    sync._account, sync._link_unreadable = lambda: "what can be told from gateway.yaml", True
    clock.t += 60
    await sync._send_queued()
    assert sync.queue_status()["unheard"] == 1


async def test_a_hold_that_begins_is_not_taken_for_growth(sync, clock, monkeypatch):
    wall = time.time()
    monkeypatch.setattr(cs, "_wall", lambda: wall + clock.t - 1000)
    _put(sync, "dev-a", cs._wall())
    deaf = _deaf(sync, "dev-a")
    await _ticks(sync, clock, 10)
    deaf.clear()

    def live(_second):  # others still have something to send when it ends
        _put(sync, "live-0", cs._wall())
        _put(sync, "live-1", cs._wall())

    await _until(lambda: not sync._held, sync, clock, live)
    await _ticks(sync, clock, 1200)
    deaf.add("dev-a")
    # the sample falls on the very tick in which it begins
    await _until(lambda: clock.t - sync._growth[-1][0] >= 30, sync, clock)
    _put(sync, "dev-a", cs._wall())
    await _ticks(sync, clock, 1)
    assert sync.queue_status()["unheard"] == 1
    assert sync._growth[-1][1] == 0


async def test_a_long_backlog_of_one_device_does_not_delay_the_others(sync, clock):
    _put(sync, "dev-a", time.time() - 80000, 1200)
    _put(sync, "dev-b", time.time() - 80000, 1200)
    for i in range(10):
        _put(sync, f"live-{i}", time.time())
    await _ticks(sync, clock, 10)
    assert len(_tried(sync, "live")) == 10


async def test_two_routes_to_the_same_topic_keep_their_order_across_a_hold(sync, document, clock):  # noqa: ARG001
    """A logger that published from gateway.yaml and then received its first platform document."""
    sync.set_link(_link())
    topic, end = topic_for(APIKEY, "dev-a"), time.time()

    def put(name, *origin):
        sync._outbox_open().put([
            (Origin(sync._account(), *origin), end, json.dumps({"TimeInstant": f"{name}{i}"})) for i in range(2)])

    put("old", None, None, topic)
    deaf = _deaf(sync, "dev-a")
    await _ticks(sync, clock, 40)
    put("new", "dl-1", "dev-a", None)
    deaf.clear()
    sync._client.publish.reset_mock()
    await _ticks(sync, clock, 100)
    assert [t for _, t in _sent(sync)] == ["old0", "old1", "new0", "new1"]


async def test_a_device_never_received_is_not_tried_on_every_message_of_the_others(sync, clock):
    await _queue(sync, range(60), ["dev-a", "dev-b"])
    _deaf(sync, "dev-a")
    for _ in range(60):
        await sync.flush_closed()
        clock.t += 1
    assert sum(d == "dev-b" for d, _ in _sent(sync)) == 60
    assert sum(d == "dev-a" for d, _ in _sent(sync)) <= 5


async def test_a_new_connection_tries_at_once(settings, broker, clock, monkeypatch):  # noqa: ARG001
    s = cs.CloudSync()
    await s.start()
    await _queue(s, range(1), ["dev-a"])
    _Client.last.publish.side_effect = NOBODY
    for _ in range(100):
        await s.flush_closed()
        clock.t += 1
    await s.restart()
    assert await s.flush_closed() == 1
    await s.close()


@pytest.mark.parametrize(("held", "live"), [(1, 1), (2, 1), (12, 0)])
async def test_nobody_receiving_is_no_growth_alarm_not_even_when_they_return(sync, clock, monkeypatch, held, live):
    wall = time.time()
    monkeypatch.setattr(cs, "_wall", lambda: wall + clock.t - 1000)
    deaf = _deaf(sync, *(f"held-{i}" for i in range(held)))

    def produce(second):
        if second % 60 == 0:
            for name in [f"held-{i}" for i in range(held)] + [f"live-{i}" for i in range(live)]:
                _put(sync, name, cs._wall())

    with capture_logs() as logs:
        await _ticks(sync, clock, 1200, produce)
        deaf.clear()
        await _ticks(sync, clock, 600, produce)
    assert [e for e in logs if e["log_level"] == "error"] == []
    assert sync.queue_status()["unheard"] == 0


async def test_a_held_device_does_not_hide_a_queue_that_really_grows(sync, clock, monkeypatch):
    wall = time.time()
    monkeypatch.setattr(cs, "_wall", lambda: wall + clock.t - 1000)
    monkeypatch.setattr(cs.settings, "digital_twin_outbox_rate", 1)
    _deaf(sync, "held")

    def produce(second):
        if second % 60 == 0:
            for name in ["held"] + [f"live-{i}" for i in range(90)]:  # 90 a minute, room for 60
                _put(sync, name, cs._wall())

    await _ticks(sync, clock, 900, produce)
    assert sync.queue_status()["growing"] is True


async def test_the_log_repeats_every_hour_what_is_kept_and_why(sync, clock):
    _put(sync, "dev-a", time.time(), 3)
    _deaf(sync, "dev-a")
    with capture_logs() as logs:
        for _ in range(3 * 3600 // 30 + 1):
            await sync._send_queued()
            sync._remind_held(clock.t)
            clock.t += 30
    said = [e for e in logs if e["log_level"] == "warning"]
    assert [e["event"] for e in said] == ["Windows kept: the broker has no subscriber for their topic"] + [
        "Windows still kept: the broker has no subscriber, or no permission, for their topics"] * 3
    assert (said[-1]["no_subscriber"], said[-1]["no_permission"], said[-1]["queued"]) == (1, 0, 3)


async def test_reconnecting_often_does_not_silence_the_reminder(sync, clock):
    _put(sync, "dev-a", time.time())
    _deaf(sync, "dev-a")
    with capture_logs() as logs:
        for step in range(2 * 3600 // 30 + 10):
            sync._connected = step % 20 != 0
            await sync._send_queued()
            sync._remind_held(clock.t)
            clock.t += 30
    assert [e["event"][:18] for e in logs if e["log_level"] == "warning"] == ["Windows kept: the ", "Windows still kept", "Windows still kept"]


async def test_without_a_connection_nobody_is_reported_as_unheard(sync, clock):
    _put(sync, "dev-a", time.time())
    _deaf(sync, "dev-a")
    await _ticks(sync, clock, 1)
    assert sync.queue_status()["unheard"] == 1
    sync._connected = False
    status = sync.queue_status()
    assert (status["unheard"], status["unheard_since"], status["refused"]) == (0, None, 0)


async def test_a_device_without_windows_left_is_no_longer_reported(sync, clock):
    await _queue(sync, range(1), ["dev-a"])
    _deaf(sync, "dev-a")
    await sync.flush_closed()
    sync._outbox.delete(sync._outbox.head().id)  # over the limit of the queue
    clock.t += 5
    await sync.flush_closed()
    assert sync.queue_status()["unheard"] == 0


async def test_a_new_device_goes_out_at_once_even_if_the_queue_is_as_long_as_before(sync, clock):
    await _queue(sync, range(3), ["dev-a", "dev-b"])
    _deaf(sync, "dev-a", "dev-b")
    for _ in range(200):  # both wait a minute by now
        await sync.flush_closed()
        clock.t += 1
    sync._outbox.delete(sync._outbox.head().id)  # over the limit of the queue
    await _read(sync, 5, "dev-c")
    assert await sync.flush_closed(_after(5)) == 1


async def test_a_broker_without_mqtt_5_is_used_with_3_1_1(settings, monkeypatch):
    levels = []

    async def old_broker(reader, writer):
        packet = await reader.read(1024)
        levels.append(packet[packet.index(b"MQTT") + 4])
        writer.write(b"\x20\x02\x00" + (b"\x00" if levels[-1] == 4 else b"\x01"))
        if levels[-1] == 4:
            await reader.read()
        writer.close()

    server = await asyncio.start_server(old_broker, "127.0.0.1", 0)
    monkeypatch.setattr(settings, "digital_twin_host", "127.0.0.1")
    monkeypatch.setattr(settings, "digital_twin_port", server.sockets[0].getsockname()[1])
    s = cs.CloudSync()
    try:
        await s.start()
        assert s.is_healthy
        await s.restart()
        assert s.is_healthy
        assert levels == [5, 4, 5, 4]  # asked again every time: the broker may have been updated
    finally:
        await s.close()
        server.close()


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
    monkeypatch.setattr(cs, "ConfirmedClient", _Client)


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
    monkeypatch.setattr(cs, "_TICK_S", 3600)  # only this test makes the first one store
    first = _sync(connected=False)
    await _read(first, 0)
    await first.flush_closed(_after(0))
    monkeypatch.setattr(cs, "_TICK_S", 0.01)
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

    monkeypatch.setattr(cs, "ConfirmedClient", Flaky)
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

    monkeypatch.setattr(cs, "ConfirmedClient", Refusing)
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


# --- what a move to another tenant drops is named in the log (PND-686) --------------


def _end(minute):
    """The end of the window of a reading of that minute, as the drop logs name it."""
    return (NOW + timedelta(minutes=minute + 1)).isoformat()


async def test_dropping_the_queue_of_another_link_logs_how_many_and_their_interval(sync, document):
    sync.set_link(_link())
    sync._connected = False
    await _read_doc(sync, 0)
    await _read_doc(sync, 1)
    await sync.flush_closed(_after(1))
    sync.set_link(_link(datalogger_id="dl-2"))
    sync._connected = True
    with capture_logs() as logs:
        await sync.flush_closed(_after(1))
    [line] = [e for e in logs if e["event"] == "Queued windows of another link dropped"]
    assert line["count"] == 2
    assert (line["first_window_end"], line["last_window_end"]) == (_end(0), _end(1))
    assert APIKEY not in str(line)


async def test_open_windows_of_another_link_at_start_are_dropped_in_one_line_with_their_interval(settings):
    first = _sync(connected=False)
    await _read(first, 0, dev="dev-a")
    await _read(first, 1, dev="dev-b")
    await first.close()  # ordered stop: open windows kept for the next start
    second = _sync()
    second.set_link(_link(mqtt_host="other.example"))  # another account
    with capture_logs() as logs:
        await second._resume_stored()
    await second.close()
    [line] = [e for e in logs if e["event"] == "Open windows of another link dropped"]
    assert line["count"] == 2
    assert (line["first_window_end"], line["last_window_end"]) == (_end(0), _end(1))
    assert APIKEY not in str(line)
