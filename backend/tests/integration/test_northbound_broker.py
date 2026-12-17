"""Northbound delivery against a real Mosquitto with dynamic security.

Windows of two seconds are published while the broker misbehaves; a subscriber on the
same broker counts what really arrived. Skipped when Docker is not available.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import socket
import subprocess
import time
import uuid
from collections import Counter
from datetime import UTC, datetime

import aiomqtt
import pytest

from app.config import DeviceRoute, Settings
from app.services import cloud_sync as cs

IMAGE = "eclipse-mosquitto:2.0"
WINDOW_S = 2
TOPIC_A = "/0123456789abcdef/dev-a/attrs"
TOPIC_B = "/0123456789abcdef/dev-b/attrs"
CONF = """listener 1883
allow_anonymous false
plugin /usr/lib/mosquitto_dynamic_security.so
plugin_opt_config_file /mosquitto/data/dynamic-security.json
max_packet_size 4000
persistence true
persistence_location /mosquitto/data/
autosave_on_changes true
autosave_interval 1
"""


def _docker(*args: str, text: str | None = None) -> str:
    done = subprocess.run(["docker", *args], input=text, capture_output=True, text=True, timeout=120)
    if done.returncode:
        raise RuntimeError(f"docker {args[0]}: {done.stderr.strip()}")
    return done.stdout.strip()


def _docker_works() -> bool:
    if shutil.which("docker") is None:
        return False
    with contextlib.suppress(Exception):
        _docker("info", "--format", "{{.ID}}")
        return True
    return False


pytestmark = pytest.mark.skipif(not _docker_works(), reason="Docker is not available")


class Broker:
    def __init__(self) -> None:
        self.name = f"datak-test-{uuid.uuid4().hex[:8]}"
        setup = (
            f"printf '%s' '{CONF}' > /mosquitto/config/mosquitto.conf; "
            "[ -f /mosquitto/data/dynamic-security.json ] || mosquitto_ctrl dynsec init /mosquitto/data/dynamic-security.json admin test >/dev/null; "
            "chown -R mosquitto:mosquitto /mosquitto/data; "
            "exec mosquitto -c /mosquitto/config/mosquitto.conf"
        )
        with socket.socket() as s:  # fixed, so it is the same after a restart
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        _docker("run", "-d", "--name", self.name, "-p", f"127.0.0.1:{self.port}:1883", IMAGE, "sh", "-c", setup)
        self.wait()
        for role in ("logger", "reader"):
            self.ctl("createRole", role)
        for topic in (TOPIC_A, TOPIC_B):
            self.allow(topic)
        self.ctl("addRoleACL", "reader", "subscribePattern", "#", "allow")
        self.ctl("addRoleACL", "reader", "publishClientReceive", "#", "allow")
        for user, role in (("logger", "logger"), ("reader", "reader")):
            self.ctl("createClient", user, "-c", user, "-p", "test")
            self.ctl("addClientRole", user, role)

    def wait(self) -> None:
        for _ in range(100):
            with contextlib.suppress(RuntimeError):
                self.ctl("listClients")
                return
            time.sleep(0.2)
        raise RuntimeError("the broker does not answer")

    def die_silently_and_come_back(self, seconds: float) -> None:
        """Frozen first: what is sent meanwhile is accepted by the network and never read."""
        _docker("pause", self.name)
        time.sleep(seconds)
        _docker("kill", self.name)
        _docker("start", self.name)
        self.wait()

    def ctl(self, *args: str) -> None:
        if args[0] == "createClient":  # the password is asked for on the terminal
            _docker("exec", "-i", self.name, "mosquitto_ctrl", "-u", "admin", "-P", "test", "dynsec",
                    "createClient", args[1], text="test\ntest\n")
            _docker("exec", self.name, "mosquitto_ctrl", "-u", "admin", "-P", "test", "dynsec",
                    "setClientPassword", args[1], "test")
            return
        _docker("exec", self.name, "mosquitto_ctrl", "-u", "admin", "-P", "test", "dynsec", *args)

    def allow(self, topic: str) -> None:
        """What placing a sensor does. The broker disconnects the logger's account."""
        self.ctl("addRoleACL", "logger", "publishClientSend", topic, "allow")

    def stop(self) -> None:
        with contextlib.suppress(Exception):
            _docker("rm", "-f", "-v", self.name)


@pytest.fixture
def broker():
    b = Broker()
    yield b
    b.stop()


@pytest.fixture
def settings(broker, tmp_path, monkeypatch):
    s = Settings(
        data_dir=tmp_path, digital_twin_enabled=True, digital_twin_host="127.0.0.1",
        digital_twin_port=broker.port, digital_twin_username="logger", digital_twin_password="test",
        digital_twin_send_timestamp=True, digital_twin_publish_interval_s=WINDOW_S,
        digital_twin_devices=[
            DeviceRoute(externalId=ext, topic=topic, measurements=[{"key": "temp", "sdmAttribute": "airTemperature"}])
            for ext, topic in (("dev-a", TOPIC_A), ("dev-b", TOPIC_B))
        ],
    )
    monkeypatch.setattr(cs, "settings", s)
    monkeypatch.setattr(cs, "_WINDOW_GRACE_S", 0.3)
    return s


class Reader:
    """Everything the broker delivered, in order: (device, window end).

    `like_the_agent`: as the platform's IoT Agent subscribes, in a shared group and with no
    session kept, so what is published while it is away is gone.
    """

    def __init__(self, port: int, like_the_agent: bool = False) -> None:
        self.got: list[tuple[str, int]] = []
        self._port = port
        self._agent = like_the_agent
        self._ready = asyncio.Event()
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(aiomqtt.MqttError):
                # A session the broker keeps: nothing is missed while the reader reconnects.
                async with aiomqtt.Client("127.0.0.1", self._port, username="reader", password="test",
                                          identifier="reader", clean_session=self._agent, timeout=2) as c:
                    await c.subscribe("$share/json//+/+/attrs" if self._agent else "#", qos=0 if self._agent else 1)
                    self._ready.set()
                    async for m in c.messages:
                        end = datetime.fromisoformat(json.loads(m.payload)["TimeInstant"])
                        self.got.append((str(m.topic).split("/")[2], int(end.timestamp())))
            await asyncio.sleep(0.05)

    async def ready(self) -> Reader:
        await asyncio.wait_for(self._ready.wait(), 10)
        return self

    async def stop(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


async def _measure(sync, seconds: float) -> None:
    """Both devices read five times a second."""
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        for dev in ("dev-a", "dev-b"):
            await sync.send_reading(sensor_id=1, sensor_name=dev, value=20.0, timestamp=datetime.now(UTC),
                                    entity_id=dev, attribute="airTemperature")
        await asyncio.sleep(0.2)


def _missing(got, dev: str) -> list[int]:
    ends = sorted({e for d, e in got if d == dev})
    return [e for e in range(ends[0], ends[-1], WINDOW_S) if e not in ends]


def _assert_complete(reader, windows_at_least: int, duplicates_at_most: int = 0) -> None:
    for dev in ("dev-a", "dev-b"):
        ends = [e for d, e in reader.got if d == dev]
        assert len(set(ends)) >= windows_at_least, (dev, ends)
        assert _missing(reader.got, dev) == []
        assert ends == sorted(ends), f"{dev} out of order"
    extra = sum(n - 1 for n in Counter(reader.got).values())
    assert extra <= duplicates_at_most


async def test_placing_a_sensor_in_the_middle_of_a_window_loses_none(broker, settings):
    reader = await Reader(broker.port).ready()
    sync = cs.CloudSync()
    await sync.start()
    try:
        await _measure(sync, 3)
        await asyncio.gather(_measure(sync, 11), asyncio.to_thread(broker.allow, "/0123456789abcdef/new/attrs"))
        await asyncio.sleep(4)
        _assert_complete(reader, 6)
    finally:
        await sync.close()
        await reader.stop()


async def test_windows_of_a_broker_outage_arrive_afterwards_in_order(broker, settings):
    reader = await Reader(broker.port).ready()
    sync = cs.CloudSync()
    await sync.start()
    try:
        await _measure(sync, 3)
        await asyncio.to_thread(broker.ctl, "disableClient", "logger")  # kicked and refused
        await _measure(sync, 8)
        await asyncio.to_thread(broker.ctl, "enableClient", "logger")
        await _measure(sync, 8)
        await asyncio.sleep(14)
        _assert_complete(reader, 8)
    finally:
        await sync.close()
        await reader.stop()


async def test_half_dead_connection_is_noticed_and_nothing_is_lost(broker, settings):
    reader = await Reader(broker.port).ready()
    sync = cs.CloudSync()
    await sync.start()
    try:
        await _measure(sync, 3)
        dying = asyncio.create_task(asyncio.to_thread(broker.die_silently_and_come_back, 5))
        while not dying.done():  # however long Docker takes: without readings there are no windows
            await _measure(sync, 1)
        await dying
        await _measure(sync, 8)
        await asyncio.sleep(16)
        _assert_complete(reader, 6, duplicates_at_most=1)
    finally:
        await sync.close()
        await reader.stop()


async def test_restart_while_the_broker_refuses_loses_no_window(broker, settings):
    reader = await Reader(broker.port).ready()
    first = cs.CloudSync()
    await first.start()
    await _measure(first, 3)
    await asyncio.to_thread(broker.ctl, "disableClient", "logger")
    await _measure(first, 5)
    await first.close()  # an ordered stop, in the middle of a window
    second = cs.CloudSync()
    await second.start()  # the broker still refuses: the boot connection fails
    try:
        await _measure(second, 4)
        await asyncio.to_thread(broker.ctl, "enableClient", "logger")
        await _measure(second, 6)
        await asyncio.sleep(16)
        _assert_complete(reader, 7)
    finally:
        await second.close()
        await reader.stop()


async def test_windows_published_while_nobody_receives_them_arrive_afterwards(broker, settings):
    """The broker is up and the platform's agent is not: the broker confirms, and nobody has the message."""
    agent = await Reader(broker.port, like_the_agent=True).ready()
    sync = cs.CloudSync()
    await sync.start()
    try:
        await _measure(sync, 3)
        await agent.stop()
        await _measure(sync, 12)
        status = sync.queue_status()
        assert status["unheard"] == 2 and status["unheard_since"]
        back = await Reader(broker.port, like_the_agent=True).ready()
        await _measure(sync, 6)
        await asyncio.sleep(22)
        agent.got += back.got
        _assert_complete(agent, 8)
        assert (sync.queue_status()["queued"], sync.queue_status()["unheard"]) == (0, 0)
        await back.stop()
    finally:
        await sync.close()
        await agent.stop()


async def test_a_device_nobody_receives_does_not_stop_the_others(broker, settings):
    agent = await Reader(broker.port, like_the_agent=True).ready()
    settings.digital_twin_devices.append(DeviceRoute(
        externalId="dev-odd", topic="/0123456789abcdef/dev-odd/elsewhere",
        measurements=[{"key": "temp", "sdmAttribute": "airTemperature"}]))
    settings.digital_twin_devices.append(DeviceRoute(
        externalId="dev-denied", topic=TOPIC_A.replace("dev-a", "dev-denied"),
        measurements=[{"key": "temp", "sdmAttribute": "airTemperature"}]))
    await asyncio.to_thread(broker.allow, "/0123456789abcdef/dev-odd/elsewhere")
    sync = cs.CloudSync()
    await sync.start()
    try:
        until = time.monotonic() + 16
        while time.monotonic() < until:
            for dev in ("dev-odd", "dev-denied", "dev-a", "dev-b"):
                await sync.send_reading(sensor_id=1, sensor_name=dev, value=20.0, timestamp=datetime.now(UTC),
                                        entity_id=dev, attribute="airTemperature")
            await asyncio.sleep(0.2)
        await asyncio.sleep(12)
        _assert_complete(agent, 7)
        status = sync.queue_status()
        assert (status["unheard"], status["refused"]) == (1, 1)  # nobody subscribed; no permission
        assert status["queued"] >= 14 and status["undeliverable"] == 0
    finally:
        await sync.close()
        await agent.stop()


@pytest.mark.parametrize("held", [False, True])
async def test_a_message_the_broker_never_accepts_does_not_block_the_rest(broker, settings, held):
    reader = await Reader(broker.port, like_the_agent=held).ready()
    sync = cs.CloudSync()
    await sync.start()
    try:
        if held:  # and an older one that nobody receives
            settings.digital_twin_devices.append(DeviceRoute(
                externalId="dev-odd", topic="/0123456789abcdef/dev-odd/elsewhere",
                measurements=[{"key": "temp", "sdmAttribute": "airTemperature"}]))
            await asyncio.to_thread(broker.allow, "/0123456789abcdef/dev-odd/elsewhere")
            await sync.send_reading(sensor_id=1, sensor_name="x", value=1.0, timestamp=datetime.now(UTC),
                                    entity_id="dev-odd", attribute="airTemperature")
        await _measure(sync, 3)
        # max_packet_size is 4000: the broker drops the connection on a longer message.
        for i in range(400):
            await sync.send_reading(sensor_id=1, sensor_name="x", value=1.0, timestamp=datetime.now(UTC),
                                    entity_id="dev-huge", attribute=f"airTemperature{i:04d}")
        await _measure(sync, 14)
        await asyncio.sleep(14)
        _assert_complete(reader, 7, duplicates_at_most=1)
        assert sync.queue_status()["undeliverable"] >= 1
        assert sync.queue_status()["unheard"] == held
    finally:
        await sync.close()
        await reader.stop()


@pytest.fixture(autouse=True)
def _huge_device(request):
    """The oversized device exists only where a test asks for it."""
    if "never_accepts" not in request.node.name:
        return
    s = request.getfixturevalue("settings")
    s.digital_twin_devices.append(DeviceRoute(
        externalId="dev-huge", topic=TOPIC_A.replace("dev-a", "dev-huge"),
        measurements=[{"key": f"measurement{i:04d}", "sdmAttribute": f"airTemperature{i:04d}"} for i in range(400)],
    ))
