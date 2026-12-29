"""Platform link service: pairing, declaration, routing poll (fake client, fake clock)."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import DeviceRoute, Settings
from app.core.platform_wire import canonical_hash
from app.models.base import Base
from app.models.sensor import Sensor, SensorRegister
from app.services import cloud_sync as cs
from app.services import platform_link as pl
from app.services import platform_routing as pr
from app.services.declaration import build_declaration
from app.services.link_store import LinkState, LinkStore
from app.services.platform_client import PlatformError
from tests.doubles import QuietMqtt

G = json.loads((Path(__file__).parents[1] / "data" / "platform_link_golden.json").read_text())
APIKEY = G["topic"]["apikey"]
OTHER_APIKEY = "fedcba9876543210"
INSTALL = G["installId"]
SA, SB = G["declaration"]["sensors"][0], G["declaration"]["sensors"][1]
SENSOR_A, SENSOR_B = SA["sensorUid"], SB["sensorUid"]
TEMP, HUM = SA["outputs"][0]["outputUid"], SA["outputs"][1]["outputUid"]
METER = SB["outputs"][0]["outputUid"]
CREDENTIAL = "nkz_dl_SECRETSECRET"
PASSWORD = "pw-SECRET"
CODE = "NKZ-ABCD-EFGH-JKMN-PQRS"
T0 = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)


def _reply(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "dataloggerId": "dev-a",
        "credential": CREDENTIAL,
        "apikey": APIKEY,
        "mqtt": {"host": "mqtt.platform.example", "port": 8883, "username": "tenant-a", "password": PASSWORD},
        "routingState": "declared_only",
    }
    data.update(over)
    return data


def _devices() -> list[DeviceRoute]:
    return [
        DeviceRoute(
            externalId="dev-a",
            topic=f"/{APIKEY}/dev-a/attrs",
            measurements=[
                {"key": "t", "sdmAttribute": "airTemperature", "statistics": {"mean": "t", "max": "tMax"}},
                {"key": "h", "sdmAttribute": "relativeHumidity"},
            ],
            windowSeconds=60,
        ),
        DeviceRoute(
            externalId="dev-b",
            topic=f"/{APIKEY}/dev-b/attrs",
            measurements=[{"key": "waterConsumption", "sdmAttribute": "meter_b"}],
        ),
    ]


def _sensors() -> list[Sensor]:
    probe = Sensor(
        name="probe-a", sensor_uid=SENSOR_A, description="Aire — caseta", protocol="MODBUS_TCP",
        connection_params={"host": "probe-host-a", "port": 502, "slave_id": 1}, data_formula="val * 2",
        poll_interval_ms=1000, is_active=True, twin_entity_id="urn:ngsi-ld:Device:dev-a",
    )
    probe.registers = [
        SensorRegister(name="temp", output_uid=TEMP, address=0, unit="°C", twin_attribute="airTemperature"),
        SensorRegister(name="hum", output_uid=HUM, address=1, unit="%"),
    ]
    meter = Sensor(
        name="meter-b", sensor_uid=SENSOR_B, value_output_uid=METER, description=None,
        protocol="MODBUS_TCP", connection_params={"host": "meter-host-b", "read_only": True},
        unit="L", poll_interval_ms=60000, is_active=True, twin_entity_id="dev-b",
    )
    return [probe, meter]


class FakeSync:
    def __init__(self) -> None:
        self.links: list[LinkState | None] = []
        self.restarts = 0
        self.retries = 0
        self.is_healthy = True
        self.has_link = False

    def set_link(self, link: LinkState | None) -> None:
        self.links.append(link)
        self.has_link = link is not None

    def queue_status(self) -> dict[str, Any]:
        return {"queued": 3}

    async def stop(self) -> None:
        pass

    async def start(self) -> None:
        self.restarts += 1  # a restart is a stop followed by a start

    async def restart(self) -> None:
        await self.stop()
        await self.start()

    def retry_if_down(self) -> None:
        self.retries += 1


HANG = object()  # a routing answer that never arrives


class World:
    """The platform as the fake client sees it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.pair_reply: dict[str, Any] | Exception = _reply()
        self.put_errors: list[Exception] = []
        self.put_hash: str | None = None
        self.routing: list[Any] = []  # items: dict answers or exceptions; last repeats
        self.applied_errors: list[Exception] = []
        self.clients_built = 0

    def names(self, name: str) -> list[Any]:
        return [arg for call, arg in self.calls if call == name]


class FakeClient:
    def __init__(self, world: World) -> None:
        self.w = world
        world.clients_built += 1

    async def aclose(self) -> None:
        self.w.calls.append(("close", None))

    async def pair(self, code: str, install_id: str, mqtt_username: Any, software: dict[str, str]) -> dict[str, Any]:
        self.w.calls.append(("pair", (code, install_id, mqtt_username, software)))
        if isinstance(self.w.pair_reply, Exception):
            raise self.w.pair_reply
        return copy.deepcopy(self.w.pair_reply)

    async def put_declaration(self, doc: dict[str, Any]) -> str:
        self.w.calls.append(("put", doc))
        if self.w.put_errors:
            raise self.w.put_errors.pop(0)
        return self.w.put_hash or canonical_hash(doc)

    async def get_routing(self, version: int | None, doc_hash: str | None, declaration_hash: str) -> dict[str, Any]:
        self.w.calls.append(("get", (version, doc_hash, declaration_hash)))
        item = self.w.routing[0] if len(self.w.routing) == 1 else self.w.routing.pop(0)
        if item is HANG:
            await asyncio.Event().wait()
        if isinstance(item, Exception):
            raise item
        return copy.deepcopy(item)

    async def post_applied(self, report: dict[str, Any]) -> None:
        self.w.calls.append(("applied", copy.deepcopy(report)))
        if self.w.applied_errors:
            item = self.w.applied_errors.pop(0)
            if item is HANG:
                await asyncio.Event().wait()
            raise item


def _routing_doc(**over: Any) -> dict[str, Any]:
    doc = copy.deepcopy(G["routing"])
    doc.update(over)
    return doc


def _doc_answer(doc: dict[str, Any]) -> dict[str, Any]:
    return {"status": "document", "hash": canonical_hash(doc), "document": doc}


@pytest.fixture
def env(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path, digital_twin_devices=_devices())
    monkeypatch.setattr(pl, "settings", settings)
    monkeypatch.setattr(pl, "software_version", lambda: "0.0.0-test")
    (tmp_path / "install_id").write_text(INSTALL + "\n")
    sync = FakeSync()
    monkeypatch.setattr(pl, "cloud_sync", sync)
    world = World()
    world.routing = [{"status": "unchanged"}]
    clock = SimpleNamespace(t=T0)
    link = pl.PlatformLink()
    link.client_factory = lambda url, credential=None: FakeClient(world)
    link.now = lambda: clock.t
    sensors = _sensors()
    link.load_sensors = AsyncMock(side_effect=lambda: sensors)
    pr.set_engine(None)
    yield SimpleNamespace(
        link=link, world=world, sync=sync, clock=clock, sensors=sensors, settings=settings,
        store=LinkStore(tmp_path), path=tmp_path,
    )
    pr.set_engine(None)


def _decl_hash(env) -> str:
    return canonical_hash(build_declaration(env.sensors, INSTALL, "0.0.0-test"))


async def _pair(env) -> None:
    await env.link.pair("https://platform.example", CODE)


# --- pairing ---------------------------------------------------------------------


async def test_pair_stores_link_and_keeps_publishing_from_gateway_yaml(env):
    await _pair(env)
    stored = env.store.load_link()
    assert stored is not None and stored.datalogger_id == "dev-a" and stored.credential == CREDENTIAL
    code, install_id, username, software = env.world.names("pair")[0]
    assert (code, install_id, software) == (CODE, INSTALL, {"name": "DaTaK", "version": "0.0.0-test"})
    status = env.link.status()
    assert status["paired"] and status["platform_url"] == "https://platform.example"
    assert status["routing"]["mode"] == "gateway_yaml"
    engine = pr.get_engine()
    assert engine is not None and not engine.has_document
    assert env.sync.links == [stored]
    assert env.sync.restarts == 1  # unpaired target (disabled) -> platform broker
    assert ("close", None) in env.world.calls


async def test_pair_with_http_address_is_refused_and_nothing_stored(env):
    with pytest.raises(ValueError):
        await env.link.pair("http://platform.example", CODE)
    assert env.world.clients_built == 0
    assert env.store.load_link() is None and env.sync.links == [] and pr.get_engine() is None


async def test_pair_failure_stores_nothing(env):
    env.world.pair_reply = PlatformError(401, "pairing_failed")
    with pytest.raises(PlatformError):
        await _pair(env)
    assert env.store.load_link() is None and env.sync.links == [] and env.sync.restarts == 0
    assert pr.get_engine() is None and not env.link.status()["paired"]
    assert ("close", None) in env.world.calls


@pytest.mark.parametrize(
    "bad",
    [
        _reply(apikey="a/b"),
        _reply(apikey=None),
        _reply(mqtt=None),
        _reply(mqtt={"host": "h", "port": "8883", "username": "u", "password": None}),
        _reply(credential=""),
        _reply(mqtt={"host": "h", "port": 8883, "username": "u", "password": 7}),
    ],
)
async def test_pair_with_nonsense_answer_stores_nothing(env, bad):
    env.world.pair_reply = bad
    with pytest.raises(PlatformError) as caught:
        await _pair(env)
    assert caught.value.error == "unexpected_response"
    assert env.store.load_link() is None and env.sync.links == [] and pr.get_engine() is None
    assert not env.link.status()["paired"]


async def test_pair_with_kept_password_does_not_restart_mqtt(env, monkeypatch):
    settings = Settings(
        data_dir=env.path, digital_twin_enabled=True, digital_twin_host="mqtt.platform.example",
        digital_twin_port=8883, digital_twin_username="tenant-a", digital_twin_password=PASSWORD,
        digital_twin_send_timestamp=True, digital_twin_devices=_devices(),
    )
    monkeypatch.setattr(pl, "settings", settings)
    env.world.pair_reply = _reply(mqtt={"host": "mqtt.platform.example", "port": 8883, "username": "tenant-a", "password": None})
    await _pair(env)
    assert env.sync.restarts == 0 and len(env.sync.links) == 1
    assert env.store.load_link() is not None


async def test_pair_with_invalid_install_id_is_refused_and_status_shows_alarm(env):
    (env.path / "install_id").write_text("not-a-uuid\n")
    with pytest.raises(pl.InstallIdError):
        await _pair(env)
    assert env.world.clients_built == 0 and env.store.load_link() is None
    assert env.link.status()["routing"]["alarm"] == pl.ALARM_INSTALL_ID
    assert (env.path / "install_id").read_text() == "not-a-uuid\n"  # never replaced


async def _break_install_id(env, monkeypatch, how: str) -> None:
    import os

    if how == "uncreatable":
        (env.path / "install_id").unlink()
        (env.path.parent / (env.path.name + "-blocker")).write_text("x")
        broken = env.path.parent / (env.path.name + "-blocker") / "data"
        monkeypatch.setattr(env.settings, "data_dir", broken)
    else:
        (env.path / "install_id").unlink()

        def no_link(*args: object, **kwargs: object) -> None:
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(os, "link", no_link)


@pytest.mark.parametrize("how", ["uncreatable", "no_hard_links"])
async def test_start_completes_with_alarm_when_install_id_cannot_be_made(env, monkeypatch, how):
    await _break_install_id(env, monkeypatch, how)
    await env.link.start()  # does not raise
    await env.link.stop()
    assert env.link.status()["routing"]["alarm"] == pl.ALARM_INSTALL_ID


@pytest.mark.parametrize("how", ["uncreatable", "no_hard_links"])
async def test_pair_and_tick_refuse_when_install_id_cannot_be_made(env, monkeypatch, how):
    await _break_install_id(env, monkeypatch, how)
    with pytest.raises(pl.InstallIdError):
        await _pair(env)
    assert env.world.clients_built == 0 and env.store.load_link() is None
    assert env.link.status()["routing"]["alarm"] == pl.ALARM_INSTALL_ID


async def test_tick_with_unmakeable_install_id_makes_no_call(env, monkeypatch):
    await _pair(env)
    env.world.calls.clear()
    await _break_install_id(env, monkeypatch, "no_hard_links")
    await env.link.tick()
    assert env.world.names("put") == [] and env.world.names("get") == []
    assert env.link.status()["routing"]["alarm"] == pl.ALARM_INSTALL_ID
    assert env.link.status()["last_error"] is None  # an alarm, not a crashed tick


async def test_tick_with_invalid_install_id_makes_no_call_and_keeps_alarm(env):
    await _pair(env)
    env.world.calls.clear()
    (env.path / "install_id").write_text("not-a-uuid\n")
    await env.link.tick()
    assert env.world.names("put") == [] and env.world.names("get") == []
    assert env.link.status()["routing"]["alarm"] == pl.ALARM_INSTALL_ID


async def test_repair_with_other_apikey_rebuilds_engine_keeping_document(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    first = pr.get_engine()
    assert first is not None and first.has_document
    env.world.pair_reply = _reply(apikey=OTHER_APIKEY)
    await _pair(env)
    second = pr.get_engine()
    assert second is not first and second is not None
    publication = second.route_for(TEMP)
    assert publication is not None and publication.topic == f"/{OTHER_APIKEY}/dev-a/attrs"


async def test_repair_as_other_datalogger_starts_without_document(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    env.world.pair_reply = _reply(dataloggerId="dev-z")
    await _pair(env)
    engine = pr.get_engine()
    assert engine is not None and not engine.has_document
    assert env.store.load_applied() is None and env.link.status()["routing"]["version"] is None


async def test_repair_as_other_datalogger_clears_the_document_before_saving_the_link(env, monkeypatch):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    order: list[str] = []
    real_clear, real_save = LinkStore.clear_applied, LinkStore.save_link
    monkeypatch.setattr(LinkStore, "clear_applied", lambda self: (order.append("clear"), real_clear(self))[1])
    monkeypatch.setattr(LinkStore, "save_link", lambda self, st: (order.append("save"), real_save(self, st))[1])
    env.world.pair_reply = _reply(dataloggerId="dev-z")
    await _pair(env)
    assert order == ["clear", "save"]


async def test_repair_as_other_datalogger_aborts_when_the_document_cannot_be_cleared(env, monkeypatch):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    before = env.store.load_link()
    engine = pr.get_engine()

    def broken(self: LinkStore) -> None:
        raise PermissionError(1, "denied")

    monkeypatch.setattr(LinkStore, "clear_applied", broken)
    env.world.pair_reply = _reply(dataloggerId="dev-z")
    with pytest.raises(PlatformError) as caught:
        await _pair(env)
    assert (caught.value.status, caught.value.error) == (None, "storage_failed")
    assert env.store.load_link() == before  # previous link kept
    assert env.store.load_applied() is not None and pr.get_engine() is engine
    assert env.link.status()["datalogger_id"] == "dev-a"


async def test_repair_as_the_same_datalogger_does_not_touch_the_document(env, monkeypatch):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    monkeypatch.setattr(LinkStore, "clear_applied", lambda self: pytest.fail("document cleared"))
    await _pair(env)
    assert env.store.load_applied() is not None


# --- publisher health ---------------------------------------------------------


class RefusingMqtt(QuietMqtt):
    """Refuses the first connections, then accepts."""

    refusals = 1
    instances: list[RefusingMqtt] = []

    def __init__(self, **kwargs: Any) -> None:
        RefusingMqtt.instances.append(self)

    async def __aenter__(self) -> RefusingMqtt:
        if RefusingMqtt.refusals > 0:
            RefusingMqtt.refusals -= 1
            raise OSError("connection refused")
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def real_sync(env, monkeypatch):
    RefusingMqtt.refusals, RefusingMqtt.instances = 1, []
    monkeypatch.setattr(cs, "settings", env.settings)
    monkeypatch.setattr(cs, "_BASE_BACKOFF", 0)
    monkeypatch.setattr(cs, "ConfirmedClient", RefusingMqtt)
    sync = cs.CloudSync()
    monkeypatch.setattr(pl, "cloud_sync", sync)
    return sync


async def test_pairing_with_a_refused_broker_is_retried_and_visible(env, real_sync):
    await _pair(env)
    assert env.link.status()["mqtt"] == {"connected": False}
    assert real_sync._reconnect_task is not None  # the reconnect loop was triggered
    await asyncio.wait_for(real_sync._reconnect_task, timeout=5)
    assert env.link.status()["mqtt"] == {"connected": True}


@pytest.mark.parametrize("paired", [True, False])
async def test_a_failed_boot_connection_is_retried(env, real_sync, monkeypatch, paired):
    """Paired or not: after a power cut the network may come up later than the logger."""
    if paired:
        await _pair(env)
        await asyncio.wait_for(real_sync._reconnect_task, timeout=5)
        await real_sync.stop()
        real_sync._reconnect_task = None
    else:
        monkeypatch.setattr(env.settings, "digital_twin_enabled", True)
        monkeypatch.setattr(env.settings, "digital_twin_host", "broker.example")
    RefusingMqtt.refusals = 1
    await real_sync.start()  # refused
    assert not real_sync.is_healthy
    await asyncio.wait_for(real_sync._reconnect_task, timeout=5)
    assert real_sync.is_healthy
    await real_sync.close()


async def test_status_reports_what_waits_to_be_sent(env):
    assert env.link.status()["queue"] == {"queued": 3}


async def test_status_reports_the_publisher_state(env):
    env.sync.is_healthy = False
    assert env.link.status()["mqtt"] == {"connected": False}
    env.sync.is_healthy = True
    assert env.link.status()["mqtt"] == {"connected": True}


async def test_pair_and_unpair_ask_for_a_retry_after_the_restart(env):
    await _pair(env)
    assert env.sync.retries == 1
    await env.link.unpair()
    assert env.sync.retries == 2


# --- poll ------------------------------------------------------------------------


async def test_tick_without_link_makes_no_call(env):
    await env.link.tick()
    assert env.world.clients_built == 0


async def test_tick_sends_declaration_once_then_only_on_change(env):
    await _pair(env)
    await env.link.tick()
    assert [canonical_hash(d) for d in env.world.names("put")] == [_decl_hash(env)]
    status = env.link.status()
    assert status["declaration"] == {"hash": _decl_hash(env), "accepted": True, "error": None}
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    assert len(env.world.names("put")) == 1
    env.sensors[1].name = "meter-c"
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    assert len(env.world.names("put")) == 2
    assert env.link.status()["last_poll_at"] == env.clock.t.isoformat()


async def test_declaration_rejection_backs_off_and_shows_reason(env):
    await _pair(env)
    env.world.put_errors = [PlatformError(422, "declaration_rejected", "too_many_sensors") for _ in range(10)]
    seen: list[int] = []
    for offset in (0, 30, 60, 89, 90):
        env.clock.t = T0 + timedelta(seconds=offset)
        await env.link.tick()
        seen.append(len(env.world.names("put")))
    # PUT at 0 (next in 30 s), at 30 (next in 60 s), none at 60 and 89, again at 90
    assert seen == [1, 2, 2, 2, 3]
    status = env.link.status()
    assert status["declaration"]["error"] == "too_many_sensors" and not status["declaration"]["accepted"]


async def test_declaration_acceptance_resets_the_backoff(env):
    await _pair(env)
    env.world.put_errors = [PlatformError(422, "declaration_rejected", "invalid")]
    await env.link.tick()
    assert env.link.status()["declaration"]["error"] == "invalid"
    env.clock.t = T0 + timedelta(seconds=30)
    await env.link.tick()
    assert env.link.status()["declaration"] == {"hash": _decl_hash(env), "accepted": True, "error": None}
    assert env.link._backoff_index == 0


async def test_over_limit_declaration_is_not_sent(env, monkeypatch):
    await _pair(env)
    monkeypatch.setattr(pl, "check_limits", lambda doc: "too_many_outputs")
    await env.link.tick()
    assert env.world.names("put") == []
    assert env.link.status()["declaration"]["error"] == "too_many_outputs"


async def test_resend_declaration_triggers_put_on_next_tick(env):
    await _pair(env)
    env.world.routing = [{"status": "resend_declaration"}, {"status": "unchanged"}]
    await env.link.tick()
    assert len(env.world.names("put")) == 1 and not env.link.status()["declaration"]["accepted"]
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    assert len(env.world.names("put")) == 2 and env.link.status()["declaration"]["accepted"]
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    assert len(env.world.names("put")) == 2


async def test_status_none_keeps_gateway_yaml_mode(env):
    await _pair(env)
    env.world.routing = [{"status": "none"}]
    await env.link.tick()
    assert env.link.status()["routing"]["mode"] == "gateway_yaml"
    engine = pr.get_engine()
    assert engine is not None and not engine.has_document
    assert env.world.names("applied") == []
    # what the poll sends: nothing applied yet
    assert env.world.names("get")[0] == (None, None, _decl_hash(env))


async def test_document_applied_and_reported(env):
    await _pair(env)
    doc = _routing_doc()
    env.world.routing = [_doc_answer(doc)]
    await env.link.tick()
    [report] = env.world.names("applied")
    assert report == {"version": 7, "hash": G["routingHash"], "result": "applied", "reason": None, "details": []}
    status = env.link.status()
    assert status["routing"]["mode"] == "platform" and status["routing"]["version"] == 7
    assert status["routing"]["applied_at"] is not None and status["routing"]["last_rejection"] is None
    engine = pr.get_engine()
    assert engine is not None and engine.route_for(TEMP) is not None
    assert env.store.load_applied() is not None
    by_name = {s["name"]: s for s in status["sensors"]}
    assert by_name["probe-a"]["external_ids"] == ["dev-a"] and by_name["probe-a"]["published_outputs"] == 2
    assert by_name["meter-b"]["external_ids"] == ["dev-b"] and by_name["meter-b"]["published_outputs"] == 1


async def test_document_with_applied_hash_is_skipped(env, monkeypatch):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    engine = pr.get_engine()
    assert engine is not None
    consider = AsyncMock()
    monkeypatch.setattr(engine, "consider", consider)
    before = env.store.load_applied()
    await env.link.tick()
    assert consider.call_count == 0 and len(env.world.names("applied")) == 1
    assert env.store.load_applied() == before
    assert env.world.names("get")[-1] == (7, G["routingHash"], _decl_hash(env))


async def test_document_rejected_is_reported_with_details_and_publishing_continues(env):
    await _pair(env)
    doc = _routing_doc()
    doc["devices"][0]["outputs"][0]["sensorUid"] = "00000000-0000-4000-8000-0000000000aa"
    env.world.routing = [_doc_answer(doc)]
    await env.link.tick()
    [report] = env.world.names("applied")
    assert report["result"] == "rejected" and report["reason"] == "unknown_id" and report["version"] == 7
    assert report["details"] and report["details"][0]["problem"] == "unknown"
    status = env.link.status()
    assert status["routing"]["mode"] == "gateway_yaml"
    assert status["routing"]["last_rejection"]["reason"] == "unknown_id"
    engine = pr.get_engine()
    assert engine is not None and not engine.has_document
    assert env.store.load_applied() is None
    legacy, _ = pr.legacy_publications(env.settings, env.sensors, INSTALL)
    assert TEMP in legacy  # still published by gateway.yaml


async def test_first_rejection_also_reports_unmatched_legacy_publications(env, monkeypatch):
    real = pl.legacy_publications
    monkeypatch.setattr(
        pl, "legacy_publications",
        lambda *a: (real(*a)[0], [{"name": "probe-a/orphan", "problem": "unmatched"}]),
    )
    await _pair(env)
    doc = _routing_doc(schema="other/1")
    env.world.routing = [_doc_answer(doc)]
    await env.link.tick()
    [report] = env.world.names("applied")
    assert report["reason"] == "malformed"
    assert {"name": "probe-a/orphan", "problem": "unmatched"} in report["details"]


async def test_hash_that_does_not_match_the_document_is_rejected_as_malformed(env):
    await _pair(env)
    answer = _doc_answer(_routing_doc())
    answer["hash"] = "0" * 64
    env.world.routing = [answer]
    await env.link.tick()
    [report] = env.world.names("applied")
    assert (report["result"], report["reason"], report["hash"]) == ("rejected", "malformed", "0" * 64)
    assert env.store.load_applied() is None


async def test_output_published_only_by_inference_is_named_in_status(env):
    await _pair(env)
    doc = _routing_doc(removed=[])
    doc["devices"] = doc["devices"][:1]  # meter-b is published today, by name inference only
    env.world.routing = [_doc_answer(doc)]
    await env.link.tick()
    [report] = env.world.names("applied")
    assert report["reason"] == "omits_published"
    rejection = env.link.status()["routing"]["last_rejection"]
    meter = next(d for d in rejection["details"] if d["outputUid"] == METER)
    assert meter["name"] == "meter-b/meter-b" and meter["inferred"] is True
    assert meter["hint"] == "set_twin_attribute"
    assert {"outputUid", "problem", "name"} <= set(next(d for d in report["details"] if d["outputUid"] == METER))
    assert "inferred" not in next(d for d in report["details"] if d["outputUid"] == METER)


async def test_failed_applied_report_is_retried(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    env.world.applied_errors = [PlatformError(None, "unreachable")]
    await env.link.tick()
    assert env.link.status()["last_error"] == "unreachable"
    engine = pr.get_engine()
    assert engine is not None and engine.has_document  # applied locally regardless
    env.world.routing = [{"status": "unchanged"}]
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    reports = env.world.names("applied")
    assert len(reports) == 2 and reports[0] == reports[1] and reports[1]["result"] == "applied"
    assert env.link.status()["last_error"] is None
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    assert len(env.world.names("applied")) == 2


async def test_platform_unreachable_never_stops_publishing(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    engine = pr.get_engine()
    assert engine is not None and engine.route_for(TEMP) is not None
    env.world.routing = [PlatformError(None, "unreachable")]
    env.world.put_errors = [PlatformError(None, "unreachable")]
    env.sensors[1].name = "meter-c"  # forces a PUT too
    await env.link.tick()  # does not raise
    assert env.link.status()["last_error"] == "unreachable"
    assert engine.route_for(TEMP) is not None and env.link.status()["routing"]["mode"] == "platform"
    # answering nonsense
    env.world.routing = [{"status": "what"}]
    await env.link.tick()
    assert env.link.status()["last_error"] == "unexpected_response"
    env.world.routing = [{"status": "document", "document": "x", "hash": 3}]
    await env.link.tick()
    assert env.link.status()["last_error"] == "unexpected_response"
    # a crash inside the client is contained too
    env.world.routing = [RuntimeError("boom " + CREDENTIAL)]
    with structlog.testing.capture_logs() as logs:
        await env.link.tick()
    assert env.link.status()["last_error"] == "internal_error"
    assert CREDENTIAL not in json.dumps(logs, default=str)


def _rejected_doc() -> dict[str, Any]:
    doc = _routing_doc(removed=[])
    doc["devices"] = doc["devices"][:1]  # meter-b is published today and the document omits it
    return doc


def _warnings(logs: list[dict[str, Any]], event: str) -> list[dict[str, Any]]:
    return [e for e in logs if e["event"] == event]


async def test_a_rejected_document_is_reported_and_logged_once_but_considered_every_tick(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_rejected_doc())]
    with structlog.testing.capture_logs() as logs:
        for _ in range(3):
            await env.link.tick()
            env.clock.t += timedelta(seconds=30)
    assert len(env.world.names("applied")) == 1
    assert len(_warnings(logs, "Routing document rejected")) == 1
    assert env.link.status()["routing"]["last_rejection"]["reason"] == "omits_published"
    # a local change makes it pass: applied and reported
    env.sensors[1].is_active = False
    await env.link.tick()
    reports = env.world.names("applied")
    assert len(reports) == 2 and reports[1]["result"] == "applied"
    assert env.link.status()["routing"]["mode"] == "platform" and env.link.status()["routing"]["last_rejection"] is None


async def test_a_rejection_that_changes_is_reported_again(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_rejected_doc())]
    await env.link.tick()
    doc = _rejected_doc()
    doc["devices"][0]["outputs"] = doc["devices"][0]["outputs"][:1]  # now also omits humidity
    env.world.routing = [_doc_answer(doc)]
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    assert len(env.world.names("applied")) == 2


async def test_a_declaration_hash_disagreement_is_visible_and_follows_the_backoff(env):
    await _pair(env)
    env.world.put_hash = "f" * 64
    seen: list[int] = []
    for offset in (0, 10, 20, 29, 30):
        env.clock.t = T0 + timedelta(seconds=offset)
        await env.link.tick()
        seen.append(len(env.world.names("put")))
    assert seen == [1, 1, 1, 1, 2]  # not every tick
    declaration = env.link.status()["declaration"]
    assert declaration["accepted"] is False and declaration["error"] == "hash_disagreement"
    env.world.put_hash = None  # the platform agrees again
    env.clock.t = T0 + timedelta(seconds=100)
    await env.link.tick()
    assert env.link.status()["declaration"] == {"hash": _decl_hash(env), "accepted": True, "error": None}


async def test_a_changed_declaration_is_sent_on_the_next_tick_despite_the_backoff(env):
    await _pair(env)
    env.world.put_errors = [PlatformError(422, "declaration_rejected", "invalid") for _ in range(10)]
    await env.link.tick()
    assert len(env.world.names("put")) == 1
    env.clock.t += timedelta(seconds=5)
    await env.link.tick()
    assert len(env.world.names("put")) == 1  # still backing off
    env.sensors[1].name = "meter-c"  # the person fixed the cause
    env.world.put_errors = []
    env.clock.t += timedelta(seconds=5)
    await env.link.tick()
    assert len(env.world.names("put")) == 2
    assert env.link.status()["declaration"]["accepted"] is True


async def test_a_pending_report_that_is_refused_forever_never_blocks_routing(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    env.world.applied_errors = [PlatformError(None, "unreachable")] + [
        PlatformError(400, "bad_request") for _ in range(20)
    ]
    await env.link.tick()  # applied; the report fails and stays pending
    assert env.link._pending_report is not None
    gets = len(env.world.names("get"))
    for n in range(1, 4):
        env.clock.t += timedelta(seconds=30)
        await env.link.tick()
        assert len(env.world.names("get")) == gets + n  # routing is polled on every tick
    assert env.link._pending_report is None  # the 4xx dropped it
    assert len(env.world.names("applied")) == 2  # one retry, then dropped, not repeated


async def test_a_failing_pending_report_is_recorded_and_the_tick_goes_on(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    env.world.applied_errors = [PlatformError(None, "unreachable"), PlatformError(400, "bad_request")]
    await env.link.tick()
    env.clock.t += timedelta(seconds=30)
    env.world.routing = [{"status": "unchanged"}]
    await env.link.tick()
    status = env.link.status()
    assert status["last_error"] == "bad_request" and status["last_poll_at"] == env.clock.t.isoformat()


async def test_a_pending_report_survives_unreachable_and_unauthorized_answers(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    env.world.applied_errors = [PlatformError(None, "unreachable"), PlatformError(401, "unauthorized"),
                                PlatformError(503, "down")]
    await env.link.tick()
    for _ in range(3):
        env.clock.t += timedelta(seconds=30)
        await env.link.tick()
        if env.world.applied_errors:
            assert env.link._pending_report is not None  # still to be delivered
    assert env.link._pending_report is None  # delivered at last


async def test_a_failed_local_write_is_reported_as_rejected_and_retried(env, monkeypatch):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    real = LinkStore.save_applied

    def broken(self: LinkStore, applied: Any) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(LinkStore, "save_applied", broken)
    await env.link.tick()
    [report] = env.world.names("applied")
    assert report["result"] == "rejected" and report["reason"] == "malformed"
    assert report["details"] == [{"problem": "storage_failed"}]
    status = env.link.status()
    assert status["last_error"] == "storage_failed" and status["routing"]["mode"] == "gateway_yaml"
    assert status["routing"]["last_rejection"]["details"] == [{"problem": "storage_failed"}]
    engine = pr.get_engine()
    assert engine is not None and not engine.has_document and env.store.load_applied() is None
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()  # still failing: reported once, state still visible
    assert len(env.world.names("applied")) == 1 and env.link.status()["last_error"] == "storage_failed"
    monkeypatch.setattr(LinkStore, "save_applied", real)
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()  # retried and applied
    assert [r["result"] for r in env.world.names("applied")] == ["rejected", "applied"]
    assert env.link.status()["last_error"] is None and env.link.status()["routing"]["mode"] == "platform"


async def test_a_report_cut_by_the_tick_deadline_is_delivered_on_the_next_tick(env, monkeypatch):
    await _pair(env)
    monkeypatch.setattr(pl, "TICK_DEADLINE_S", 0.05)
    env.world.routing = [_doc_answer(_routing_doc())]
    env.world.applied_errors = [HANG]
    await env.link.tick()  # the report hangs until the deadline
    assert env.link._pending_report is not None
    assert env.link._last_reported is None  # not counted as sent
    monkeypatch.setattr(pl, "TICK_DEADLINE_S", 5.0)
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    reports = env.world.names("applied")
    assert len(reports) == 2 and reports[0] == reports[1] and reports[1]["result"] == "applied"
    assert env.link._pending_report is None and env.link._last_reported is not None
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    assert len(env.world.names("applied")) == 2


async def test_a_newer_report_replaces_an_older_pending_one(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_rejected_doc())]
    env.world.applied_errors = [PlatformError(None, "unreachable"), PlatformError(None, "unreachable")]
    await env.link.tick()  # rejected report cannot be delivered
    assert env.link._pending_report["result"] == "rejected"
    env.sensors[1].is_active = False  # the same document now passes locally
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()  # the old one fails again; the newer one is built and replaces it
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    results = [r["result"] for r in env.world.names("applied")]
    assert results[:2] == ["rejected", "rejected"]  # the old one, tried while nothing newer existed
    assert results[2:] == ["applied"]  # then only the newer one, and nothing older after it
    assert env.link._pending_report is None


async def test_a_partial_outage_does_not_send_the_same_rejected_report_twice_in_a_tick(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_rejected_doc())]
    env.world.applied_errors = [PlatformError(None, "unreachable")] * 3
    with structlog.testing.capture_logs() as logs:
        await env.link.tick()  # report fails, stays pending
        before = len(env.world.names("applied"))
        env.clock.t += timedelta(seconds=30)
        await env.link.tick()  # pending POST fails again, routing GET works with the same document
        after = len(env.world.names("applied"))
    assert before == 1 and after == 2  # one POST in the second tick (the pending one), not two
    assert len(_warnings(logs, "Routing document rejected")) == 1
    env.world.applied_errors = []
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()  # recovered: delivered once, pending cleared
    assert len(env.world.names("applied")) == 3 and env.link._pending_report is None
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    assert len(env.world.names("applied")) == 3


async def test_a_delivered_pending_report_also_stops_the_same_report_in_that_tick(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_rejected_doc())]
    env.world.applied_errors = [PlatformError(None, "unreachable")]
    await env.link.tick()
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()  # the pending report is delivered; the same document is not reported again
    assert len(env.world.names("applied")) == 2


async def test_a_permanently_refused_report_counts_as_reported(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_rejected_doc())]
    env.world.applied_errors = [PlatformError(400, "bad_request")]
    await env.link.tick()
    assert env.link._pending_report is None and env.link._last_reported is not None
    env.clock.t += timedelta(seconds=30)
    await env.link.tick()
    assert len(env.world.names("applied")) == 1  # not sent again


async def test_pairing_that_fails_after_clearing_the_document_raises_the_alarm(env, monkeypatch):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()

    def broken(self: LinkStore, state: Any) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(LinkStore, "save_link", broken)
    env.world.pair_reply = _reply(dataloggerId="dev-z")
    with pytest.raises(PlatformError) as caught:
        await _pair(env)
    assert caught.value.error == "storage_failed"
    status = env.link.status()
    assert status["datalogger_id"] == "dev-a"
    assert status["routing"]["alarm"] == pr.ALARM_APPLIED_LOST


async def test_a_declaration_that_cannot_be_built_is_not_a_platform_rejection(env, monkeypatch):
    await _pair(env)

    def boom(*args: Any) -> Any:
        raise ValueError("a sensor without an identifier")

    monkeypatch.setattr(pl, "build_declaration", boom)
    await env.link.tick()
    status = env.link.status()
    assert status["declaration"]["error"] is None
    assert status["last_error"] == "declaration_unavailable"


class _AcceptingMqtt(QuietMqtt):
    published: list = []

    def __init__(self, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> _AcceptingMqtt:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def publish(self, topic: str, payload: str, **_kw: Any) -> None:
        _AcceptingMqtt.published.append((topic, payload))


async def test_an_untraversable_data_dir_does_not_stop_an_unpaired_boot(env, monkeypatch):
    import os

    if os.geteuid() == 0:
        pytest.skip("root can traverse any directory")
    locked = env.path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        monkeypatch.setattr(env.settings, "data_dir", locked / "data")
        monkeypatch.setattr(env.settings, "digital_twin_enabled", True)
        monkeypatch.setattr(env.settings, "digital_twin_host", "broker.example")
        monkeypatch.setattr(env.settings, "digital_twin_port", 1883)
        monkeypatch.setattr(cs, "settings", env.settings)
        _AcceptingMqtt.published = []
        monkeypatch.setattr(cs, "ConfirmedClient", _AcceptingMqtt)
        real = cs.CloudSync()
        monkeypatch.setattr(pl, "cloud_sync", real)
        await real.start()  # main.py boot order: publisher first, then the link
        await env.link.start()  # neither raises
        await env.link.stop()
        assert real.is_healthy and real.has_link is False
        assert await real.send_reading(
            sensor_id=1, sensor_name="probe-a", value=21.0, timestamp=T0, entity_id="dev-a",
            attribute="airTemperature", output_uid=TEMP,
        )
        await real.flush_closed(T0 + timedelta(minutes=5))  # the yaml window of dev-a is 60 s
        assert _AcceptingMqtt.published and _AcceptingMqtt.published[0][0] == f"/{APIKEY}/dev-a/attrs"
        status = env.link.status()
        assert status["paired"] is False and status["routing"]["alarm"] == pl.ALARM_INSTALL_ID
        await real.close()
    finally:
        locked.chmod(0o700)


async def test_a_slow_tick_ends_at_its_deadline_and_releases_the_lock(env, monkeypatch):
    await _pair(env)
    monkeypatch.setattr(pl, "TICK_DEADLINE_S", 0.05)
    env.world.routing = [HANG]
    await asyncio.wait_for(env.link.tick(), timeout=5)
    assert env.link.status()["last_error"] == "unreachable"
    assert env.link.status()["last_poll_at"] is None
    assert not env.link._lock.locked()


async def test_unpair_issued_during_a_slow_tick_waits_only_for_the_deadline(env, monkeypatch):
    await _pair(env)
    monkeypatch.setattr(pl, "TICK_DEADLINE_S", 0.05)
    env.world.routing = [HANG]
    tick = asyncio.create_task(env.link.tick())
    while not any(call == "get" for call, _ in env.world.calls):
        await asyncio.sleep(0)  # the tick is inside its routing call
    await asyncio.wait_for(env.link.unpair(), timeout=5)
    await tick
    assert not env.link.status()["paired"] and env.store.load_link() is None


async def test_a_tick_that_is_fast_enough_is_not_cut(env, monkeypatch):
    await _pair(env)
    monkeypatch.setattr(pl, "TICK_DEADLINE_S", 5.0)
    await env.link.tick()
    assert env.link.status()["last_error"] is None and env.link.status()["last_poll_at"] is not None


async def test_network_text_is_logged_with_repr(env):
    await _pair(env)
    env.world.routing = [PlatformError(401, "bad\nerror", "why\nnot")]
    with structlog.testing.capture_logs() as logs:
        await env.link.tick()
    entry = next(e for e in logs if e["event"] == "Platform poll failed")
    assert entry["error"] == repr("bad\nerror") and entry["reason"] == repr("why\nnot")


async def test_poll_loop_survives_a_crashing_tick(env, monkeypatch):
    monkeypatch.setattr(pl, "POLL_INTERVAL_S", 0)
    done = asyncio.Event()
    calls = {"n": 0}

    async def tick() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        if calls["n"] >= 3:
            done.set()

    monkeypatch.setattr(env.link, "tick", tick)
    await env.link.start()
    await asyncio.wait_for(done.wait(), timeout=5)
    await env.link.stop()
    assert calls["n"] >= 3 and env.link._task is None


async def test_start_without_link_creates_no_traffic_and_changes_nothing(env):
    await env.link.start()
    await env.link.tick()
    await env.link.stop()
    assert env.world.clients_built == 0 and pr.get_engine() is None and env.sync.links == []
    assert env.link.status()["paired"] is False and env.link.status()["routing"]["mode"] == "gateway_yaml"


async def test_start_with_link_loads_engine_and_applied_document(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    pr.set_engine(None)
    restarted = pl.PlatformLink()
    restarted.client_factory = env.link.client_factory
    await restarted.start()
    await restarted.stop()
    engine = pr.get_engine()
    assert engine is not None and engine.route_for(TEMP) is not None
    status = restarted.status()
    assert status["paired"] and status["routing"]["mode"] == "platform" and status["routing"]["version"] == 7


async def test_sensors_are_loaded_with_their_registers(env, monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        live, gone = _sensors()[0], _sensors()[1]
        gone.deleted_at = T0
        session.add_all([live, gone])
        await session.commit()
    monkeypatch.setattr(pl, "async_session_factory", factory)
    loaded = await pl.PlatformLink()._load_sensors()
    await engine.dispose()
    assert [s.name for s in loaded] == ["probe-a"]
    assert sorted(r.name for r in loaded[0].registers) == ["hum", "temp"]


# --- unpair ----------------------------------------------------------------------


async def test_unpair_returns_to_gateway_yaml_and_forgets_credential(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    restarts = env.sync.restarts
    await env.link.unpair()
    assert env.store.load_link() is None and env.store.load_applied() is None
    assert not (env.path / "platform_link.json").exists() and not (env.path / "platform_routing.json").exists()
    assert pr.get_engine() is None
    assert env.sync.links[-1] is None
    assert env.sync.restarts == restarts + 1  # back to the environment broker
    status = env.link.status()
    assert not status["paired"] and status["routing"]["mode"] == "gateway_yaml"
    assert status["datalogger_id"] is None and status["sensors"] == []
    built = env.world.clients_built
    await env.link.tick()
    assert env.world.clients_built == built  # no traffic after unpair


async def test_unpair_when_never_paired_is_harmless(env):
    await env.link.unpair()
    assert env.sync.restarts == 0 and pr.get_engine() is None


async def test_unpaired_logger_never_takes_the_document_path(env, monkeypatch):
    """After unpair a document held by a stale engine must not route readings."""
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    engine = pr.get_engine()
    assert engine is not None and engine.has_document

    settings = Settings(
        data_dir=env.path, digital_twin_enabled=True, digital_twin_host="broker.example",
        digital_twin_port=1883,
        digital_twin_devices=[
            DeviceRoute(
                externalId="dev-a", topic="/legacy-key/dev-a/attrs",
                measurements=[{"key": "legacyTemp", "sdmAttribute": "airTemperature"}],
            )
        ],
    )
    monkeypatch.setattr(cs, "settings", settings)
    sync = cs.CloudSync()
    sync._connected = True
    sync._client = SimpleNamespace(publish=AsyncMock())  # type: ignore[assignment]
    sync.set_link(None)  # unpaired, but an engine with a document is still registered
    assert await sync.send_reading(
        sensor_id=1, sensor_name="probe-a", value=18.0, timestamp=T0, entity_id="dev-a",
        attribute="airTemperature", output_uid=TEMP,
    )
    topic, payload = sync._client.publish.call_args.args
    assert topic == "/legacy-key/dev-a/attrs" and json.loads(payload)["legacyTemp"] == 18.0
    await sync.close()


# --- secrets ---------------------------------------------------------------------


async def test_status_has_no_secrets(env):
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    for state in (env.link.status(), ):
        text = json.dumps(state)
        for secret in (CREDENTIAL, PASSWORD, APIKEY, CODE):
            assert secret not in text
    await env.link.unpair()
    assert CREDENTIAL not in json.dumps(env.link.status())


async def test_nothing_secret_in_logs_of_a_whole_session(env):
    with structlog.testing.capture_logs() as logs:
        await _pair(env)
        env.world.routing = [_doc_answer(_routing_doc())]
        await env.link.tick()
        env.world.routing = [PlatformError(401, "unauthorized")]
        await env.link.tick()
        await env.link.unpair()
    text = json.dumps(logs, default=str)
    for secret in (CREDENTIAL, PASSWORD, APIKEY, CODE):
        assert secret not in text


# --- moving the logger to another tenant (PND-686) ---------------------------------
# gateway.yaml routes for tenant A (apikey APIKEY, account "tenant-a"). Pairing with
# tenant B gives another datalogger, another apikey and another account; its first
# document must not be held against A's topics.

ACCOUNT_A, ACCOUNT_B = "tenant-a", "tenant-b"


def _reply_b(**over: Any) -> dict[str, Any]:
    mqtt = {"host": "mqtt.platform.example", "port": 8883, "username": ACCOUNT_B, "password": PASSWORD}
    return _reply(dataloggerId="dl-b", apikey=OTHER_APIKEY, mqtt=mqtt, **over)


def _last_report(env) -> dict[str, Any]:
    return env.world.names("applied")[-1]


async def _paired_and_applied_on_a(env) -> None:
    env.settings.digital_twin_username = ACCOUNT_A
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    assert _last_report(env)["result"] == "applied"


async def test_move_to_another_tenant_applies_its_first_document(env):
    await _paired_and_applied_on_a(env)
    await env.link.unpair()
    env.world.pair_reply = _reply_b()
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    report = _last_report(env)
    assert report["result"] == "applied", report
    engine = pr.get_engine()
    assert engine is not None and engine.route_for(TEMP).topic == f"/{OTHER_APIKEY}/dev-a/attrs"


async def test_move_to_another_tenant_without_unpairing_first_applies_its_first_document(env):
    await _paired_and_applied_on_a(env)
    env.world.pair_reply = _reply_b()
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    assert _last_report(env)["result"] == "applied", _last_report(env)


async def test_move_placing_only_part_of_the_sensors_applies(env):
    await _paired_and_applied_on_a(env)
    await env.link.unpair()
    env.world.pair_reply = _reply_b()
    await _pair(env)
    doc = _routing_doc(removed=[])
    doc["devices"] = [d for d in doc["devices"] if d["externalId"] == "dev-a"]
    env.world.routing = [_doc_answer(doc)]
    await env.link.tick()
    report = _last_report(env)
    assert report["result"] == "applied", report
    engine = pr.get_engine()
    assert engine is not None and engine.route_for(METER) is None


async def test_other_apikey_on_the_same_account_is_still_held_to_gateway_yaml(env):
    # Negative control: a key change that keeps the account is not a move.
    await _paired_and_applied_on_a(env)
    await env.link.unpair()
    mqtt = {"host": "mqtt.platform.example", "port": 8883, "username": ACCOUNT_A, "password": PASSWORD}
    env.world.pair_reply = _reply(dataloggerId="dl-b", apikey=OTHER_APIKEY, mqtt=mqtt)
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    report = _last_report(env)
    assert report["result"] == "rejected" and report["reason"] == "cutover_mismatch", report


async def test_a_gateway_yaml_topic_without_the_platform_shape_is_still_compared(env):
    # Negative control: a topic the rule cannot read keeps today's comparison.
    env.settings.digital_twin_devices[0].topic = "custom/dev-a"
    env.settings.digital_twin_username = ACCOUNT_A
    env.world.pair_reply = _reply_b()
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    report = _last_report(env)
    assert report["result"] == "rejected" and report["reason"] == "cutover_mismatch", report


async def test_moving_back_to_the_first_tenant_applies_its_original_document(env):
    await _paired_and_applied_on_a(env)
    await env.link.unpair()
    env.world.pair_reply = _reply_b()
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    await env.link.unpair()
    env.world.pair_reply = _reply()
    await _pair(env)
    env.world.routing = [_doc_answer(_routing_doc())]
    await env.link.tick()
    report = _last_report(env)
    assert report["result"] == "applied", report
    engine = pr.get_engine()
    assert engine is not None and engine.route_for(TEMP).topic == f"/{APIKEY}/dev-a/attrs"
