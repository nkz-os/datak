"""Sensor and output identifiers through the API: created at creation, kept across edits."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest_asyncio
from httpx import AsyncClient

from app.core.security import create_access_token
from app.services.orchestrator import orchestrator

UNIQUE_MSG = "Register names must be unique within a sensor"


@pytest_asyncio.fixture(autouse=True)
async def _clean() -> AsyncGenerator[None, None]:
    yield
    for sid in list(orchestrator._drivers):
        await orchestrator.remove_sensor(sid)


@pytest_asyncio.fixture
async def admin_token(test_user: Any) -> dict[str, str]:
    token = create_access_token(data={"sub": test_user.username, "role": test_user.role})
    return {"Authorization": f"Bearer {token.access_token}"}


def _body(name: str, registers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "protocol": "MODBUS_TCP",
        "connection_params": {"host": "dev-a.example", "port": 502, "slave_id": 1},
        "registers": registers if registers is not None else [],
    }


def _reg(name: str, address: int, **extra: Any) -> dict[str, Any]:
    return {"name": name, "address": address, **extra}


async def _create(client: AsyncClient, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    response = await client.post("/api/sensors", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _uids(sensor: dict[str, Any]) -> dict[str, str]:
    return {r["name"]: r["output_uid"] for r in sensor["registers"]}


def _is_uuid4(value: str) -> bool:
    return str(uuid.UUID(value, version=4)) == value


async def test_create_returns_uids(async_client: AsyncClient, admin_token: dict[str, str]) -> None:
    sensor = await _create(
        async_client, admin_token, _body("acme-a", [_reg("temp", 0), _reg("hum", 1)])
    )
    assert _is_uuid4(sensor["sensor_uid"])
    assert _is_uuid4(sensor["value_output_uid"])
    uids = _uids(sensor)
    assert set(uids) == {"temp", "hum"}
    assert all(_is_uuid4(u) for u in uids.values())
    assert len(set(uids.values()) | {sensor["sensor_uid"], sensor["value_output_uid"]}) == 4


async def test_create_ignores_client_supplied_output_uid(
    async_client: AsyncClient, admin_token: dict[str, str]
) -> None:
    chosen = str(uuid.uuid4())
    sensor = await _create(async_client, admin_token, _body("acme-b", [_reg("temp", 0, output_uid=chosen)]))
    assert _uids(sensor)["temp"] != chosen


async def test_patch_without_uids_keeps_them_by_name(
    async_client: AsyncClient, admin_token: dict[str, str]
) -> None:
    sensor = await _create(
        async_client, admin_token, _body("acme-c", [_reg("temp", 0), _reg("hum", 1)])
    )
    before = _uids(sensor)
    response = await async_client.patch(
        f"/api/sensors/{sensor['id']}",
        json={"registers": [_reg("hum", 1, unit="%"), _reg("temp", 5)]},
        headers=admin_token,
    )
    assert response.status_code == 200, response.text
    after = response.json()
    assert _uids(after) == before
    assert after["sensor_uid"] == sensor["sensor_uid"]
    assert {r["name"]: r["address"] for r in after["registers"]} == {"hum": 1, "temp": 5}


async def test_patch_with_uid_allows_rename(async_client: AsyncClient, admin_token: dict[str, str]) -> None:
    sensor = await _create(async_client, admin_token, _body("acme-d", [_reg("temp", 0)]))
    temp_uid = _uids(sensor)["temp"]
    response = await async_client.patch(
        f"/api/sensors/{sensor['id']}",
        json={"registers": [_reg("air_temp", 0, output_uid=temp_uid)]},
        headers=admin_token,
    )
    assert response.status_code == 200, response.text
    assert _uids(response.json()) == {"air_temp": temp_uid}


async def test_patch_accepts_whole_register_objects_back(
    async_client: AsyncClient, admin_token: dict[str, str]
) -> None:
    sensor = await _create(async_client, admin_token, _body("acme-e", [_reg("temp", 0)]))
    # What the current screen does: send the response objects back, read-only fields included.
    response = await async_client.patch(
        f"/api/sensors/{sensor['id']}",
        json={"registers": sensor["registers"]},
        headers=admin_token,
    )
    assert response.status_code == 200, response.text
    assert _uids(response.json()) == _uids(sensor)


async def test_patch_new_register_gets_new_uid_and_removed_one_disappears(
    async_client: AsyncClient, admin_token: dict[str, str]
) -> None:
    sensor = await _create(
        async_client, admin_token, _body("acme-f", [_reg("temp", 0), _reg("hum", 1)])
    )
    before = _uids(sensor)
    response = await async_client.patch(
        f"/api/sensors/{sensor['id']}",
        json={"registers": [_reg("temp", 0), _reg("wind", 2)]},
        headers=admin_token,
    )
    assert response.status_code == 200, response.text
    after = _uids(response.json())
    assert set(after) == {"temp", "wind"}
    assert after["temp"] == before["temp"]
    assert _is_uuid4(after["wind"])
    assert after["wind"] not in before.values()


async def test_patch_with_foreign_uid_is_422(async_client: AsyncClient, admin_token: dict[str, str]) -> None:
    one = await _create(async_client, admin_token, _body("acme-g", [_reg("temp", 0)]))
    other = await _create(async_client, admin_token, _body("acme-h", [_reg("temp", 0)]))
    response = await async_client.patch(
        f"/api/sensors/{one['id']}",
        json={"registers": [_reg("temp", 0, output_uid=_uids(other)["temp"])]},
        headers=admin_token,
    )
    assert response.status_code == 422, response.text
    # Nothing changed on either sensor.
    check = await async_client.get(f"/api/sensors/{one['id']}", headers=admin_token)
    assert _uids(check.json()) == _uids(one)


async def test_duplicate_register_names_rejected_on_create_and_patch(
    async_client: AsyncClient, admin_token: dict[str, str]
) -> None:
    response = await async_client.post(
        "/api/sensors",
        json=_body("acme-i", [_reg("temp", 0), _reg("temp", 1)]),
        headers=admin_token,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == UNIQUE_MSG
    listing = await async_client.get("/api/sensors", headers=admin_token)
    assert all(s["name"] != "acme-i" for s in listing.json())

    sensor = await _create(async_client, admin_token, _body("acme-j", [_reg("temp", 0)]))
    response = await async_client.patch(
        f"/api/sensors/{sensor['id']}",
        json={"registers": [_reg("a", 0), _reg("a", 1)]},
        headers=admin_token,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == UNIQUE_MSG
    check = await async_client.get(f"/api/sensors/{sensor['id']}", headers=admin_token)
    assert _uids(check.json()) == _uids(sensor)


async def test_import_keeps_uids_by_name(async_client: AsyncClient, admin_token: dict[str, str]) -> None:
    sensor = await _create(
        async_client, admin_token, _body("acme-k", [_reg("temp", 0), _reg("hum", 1)])
    )
    before = _uids(sensor)
    config = {
        "version": "1.0",
        "sensors": [
            {
                "name": "acme-k",
                "description": "edited",
                "sensor_uid": str(uuid.uuid4()),  # identifiers in a document never win
                "value_output_uid": str(uuid.uuid4()),
                "registers": [_reg("hum", 1), _reg("temp", 0), _reg("wind", 2)],
            },
            {
                "name": "acme-new",
                "protocol": "MODBUS_TCP",
                "connection_params": {"host": "dev-a.example", "port": 502, "slave_id": 1},
                "registers": [_reg("temp", 0)],
            },
        ],
    }
    response = await async_client.post("/api/config/import", json={"config": config}, headers=admin_token)
    assert response.status_code == 200, response.text
    assert response.json()["errors"] == []

    after = (await async_client.get(f"/api/sensors/{sensor['id']}", headers=admin_token)).json()
    uids = _uids(after)
    assert {n: uids[n] for n in ("temp", "hum")} == before
    assert _is_uuid4(uids["wind"])
    assert after["sensor_uid"] == sensor["sensor_uid"]
    assert after["value_output_uid"] == sensor["value_output_uid"]
    assert after["description"] == "edited"

    listing = (await async_client.get("/api/sensors", headers=admin_token)).json()
    new = next(s for s in listing if s["name"] == "acme-new")
    assert _is_uuid4(new["sensor_uid"]) and _is_uuid4(new["value_output_uid"])
    assert new["sensor_uid"] != sensor["sensor_uid"]
    assert all(_is_uuid4(u) for u in _uids(new).values())


async def test_registerless_sensor_keeps_value_output_uid_on_edit(
    async_client: AsyncClient, admin_token: dict[str, str]
) -> None:
    sensor = await _create(async_client, admin_token, _body("acme-l"))
    assert _is_uuid4(sensor["value_output_uid"])
    response = await async_client.patch(
        f"/api/sensors/{sensor['id']}",
        json={"name": "acme-l-renamed", "description": "edited", "unit": "C"},
        headers=admin_token,
    )
    assert response.status_code == 200, response.text
    edited = response.json()
    assert edited["description"] == "edited"
    assert edited["value_output_uid"] == sensor["value_output_uid"]
    assert edited["sensor_uid"] == sensor["sensor_uid"]


async def test_orchestrator_hands_value_output_uid_to_pipeline(
    async_client: AsyncClient, admin_token: dict[str, str]
) -> None:
    sensor = await _create(async_client, admin_token, _body("acme-m", [_reg("temp", 0)]))
    assert orchestrator.get_value_output_uid(sensor["id"]) == sensor["value_output_uid"]
    driver_regs = orchestrator._drivers[sensor["id"]]._registers
    assert driver_regs[0]["output_uid"] == _uids(sensor)["temp"]


async def test_import_with_duplicate_register_names_is_reported_and_changes_nothing(
    async_client: AsyncClient, admin_token: dict[str, str]
) -> None:
    sensor = await _create(async_client, admin_token, _body("acme-n", [_reg("temp", 0)]))
    config = {
        "version": "1.0",
        "sensors": [
            {"name": "acme-n", "description": "edited", "registers": [_reg("a", 0), _reg("a", 1)]},
            {
                "name": "acme-o",
                "protocol": "MODBUS_TCP",
                "connection_params": {"host": "dev-a.example", "port": 502, "slave_id": 1},
                "registers": [_reg("a", 0), _reg("a", 1)],
            },
        ],
    }
    response = await async_client.post("/api/config/import", json={"config": config}, headers=admin_token)
    assert response.status_code == 200, response.text
    assert len(response.json()["errors"]) == 2
    assert UNIQUE_MSG in response.json()["errors"][0]
    listing = (await async_client.get("/api/sensors", headers=admin_token)).json()
    assert [s["name"] for s in listing] == ["acme-n"]
    assert _uids(listing[0]) == _uids(sensor)
    assert listing[0]["description"] is None
