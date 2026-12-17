"""Saving System Settings restarts the publisher through the effective target."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.api.routes import config as config_module
from app.config import Settings
from app.services import cloud_sync as cs
from app.services.link_store import LinkState
from tests.doubles import QuietMqtt


class FakeMqtt(QuietMqtt):
    instances: list[FakeMqtt] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.open = False
        FakeMqtt.instances.append(self)

    async def __aenter__(self) -> FakeMqtt:
        self.open = True
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.open = False


def _link() -> LinkState:
    return LinkState(
        platform_url="https://platform.example", datalogger_id="dev-a", credential="nkz_dl_fake",
        apikey="0123456789abcdef", mqtt_host="mqtt.platform.example", mqtt_port=8883,
        mqtt_username="tenant-a", mqtt_password=None, paired_at=datetime(2026, 12, 9, tzinfo=UTC),
    )


@pytest.fixture
def world(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path)  # digital_twin_enabled is off
    monkeypatch.setattr(config_module, "settings", settings)
    monkeypatch.setattr(cs, "settings", settings)
    monkeypatch.setattr(Settings, "save_to_yaml", lambda *a, **k: None)
    FakeMqtt.instances = []
    monkeypatch.setattr(cs, "ConfirmedClient", FakeMqtt)

    class Influx:
        async def update_retention_policy(self, days: int) -> None:
            pass

    import app.db.influx as influx_module

    monkeypatch.setattr(influx_module, "influx_client", Influx())
    sync = cs.CloudSync()
    monkeypatch.setattr(config_module, "cloud_sync", sync)
    return sync


def _body(enabled: bool) -> config_module.SystemConfig:
    return config_module.SystemConfig(
        influxdb_retention_days=30, digital_twin_enabled=enabled, digital_twin_host="broker.example",
        digital_twin_port=1883, digital_twin_topic="/k/d/attrs",
    )


async def test_save_on_a_paired_logger_with_the_yaml_flag_off_keeps_publishing(world):
    world.set_link(_link())
    await world.start()
    assert world.is_healthy
    await config_module.update_system_config(_body(False), None)  # type: ignore[arg-type]
    assert world.is_healthy
    assert FakeMqtt.instances[0].open is False and FakeMqtt.instances[-1].open is True
    assert FakeMqtt.instances[-1].kwargs["hostname"] == "mqtt.platform.example"


async def test_save_on_an_unpaired_logger_with_the_flag_off_stops_the_publisher(world):
    world.set_link(None)
    await world.start()  # disabled: nothing connects
    world._connected = True  # as if a connection had been open before the save
    before = FakeMqtt()
    world._client = before  # type: ignore[assignment]
    await config_module.update_system_config(_body(False), None)  # type: ignore[arg-type]
    assert not world.is_healthy and world._client is None
    assert FakeMqtt.instances == [before]  # stopped, and no new connection was made


async def test_save_on_an_unpaired_logger_with_the_flag_on_reconnects(world):
    world.set_link(None)
    await config_module.update_system_config(_body(True), None)  # type: ignore[arg-type]
    assert world.is_healthy and FakeMqtt.instances[-1].kwargs["hostname"] == "broker.example"


async def test_save_on_a_paired_logger_that_cannot_connect_retries(world, monkeypatch):
    class Refusing(FakeMqtt):
        async def __aenter__(self) -> FakeMqtt:
            raise OSError("refused")

    monkeypatch.setattr(cs, "ConfirmedClient", Refusing)
    world.set_link(_link())
    await config_module.update_system_config(_body(False), None)  # type: ignore[arg-type]
    assert not world.is_healthy and world._reconnect_task is not None
    world._reconnect_task.cancel()


async def test_save_on_an_unpaired_logger_that_cannot_connect_keeps_trying(world, monkeypatch):
    class Refusing(FakeMqtt):
        async def __aenter__(self) -> FakeMqtt:
            raise OSError("refused")

    monkeypatch.setattr(cs, "ConfirmedClient", Refusing)
    world.set_link(None)
    await config_module.update_system_config(_body(True), None)  # type: ignore[arg-type]
    assert not world.is_healthy and not world._reconnect_task.done()
    await world.close()


def test_has_link_is_public_state(world):
    assert world.has_link is False
    world.set_link(_link())
    assert world.has_link is True
