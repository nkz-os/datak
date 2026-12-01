"""Automation rules API: operator role required, expressions validated, engine never runs eval."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token, hash_password
from app.models.user import User
from app.services.automation import AutomationRule, automation_engine
from app.services.orchestrator import orchestrator


@pytest_asyncio.fixture(autouse=True)
async def _clean() -> AsyncGenerator[None, None]:
    yield
    for sid in list(orchestrator._drivers):
        await orchestrator.remove_sensor(sid)
    automation_engine._rules.clear()
    automation_engine._sensor_values.clear()


async def _user(db: AsyncSession, name: str, role: str) -> User:
    user = User(username=name, password_hash=hash_password("pw-" + name), role=role, is_active=True)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


def _auth(user: Any) -> dict[str, str]:
    token = create_access_token(data={"sub": user.username, "role": user.role})
    return {"Authorization": f"Bearer {token.access_token}"}


async def _writable_sensor(client: AsyncClient, admin: Any) -> int:
    body = {
        "name": "rw",
        "protocol": "MODBUS_TCP",
        "connection_params": {"host": "rw.example", "port": 502, "slave_id": 1, "address": 5},
    }
    response = await client.post("/api/sensors", json=body, headers=_auth(admin))
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


def _rule(sid: int, **over: Any) -> dict[str, Any]:
    return {"name": "r", "condition": "temp > 50", "target_sensor_id": sid, "target_value": 1.0} | over


async def test_viewer_cannot_create_a_rule(
    async_client: AsyncClient, test_user: Any, test_db: AsyncSession
) -> None:
    sid = await _writable_sensor(async_client, test_user)
    viewer = await _user(test_db, "viewer1", "VIEWER")
    response = await async_client.post("/api/automation/rules", json=_rule(sid), headers=_auth(viewer))
    assert response.status_code == 403
    assert automation_engine._rules == {}


async def test_viewer_cannot_delete_a_rule(async_client: AsyncClient, test_db: AsyncSession) -> None:
    automation_engine.add_rule(AutomationRule("rid", "r", "True", 1, 1.0))
    viewer = await _user(test_db, "viewer2", "VIEWER")
    response = await async_client.delete("/api/automation/rules/rid", headers=_auth(viewer))
    assert response.status_code == 403
    assert "rid" in automation_engine._rules


async def test_operator_can_create_and_delete_a_rule(
    async_client: AsyncClient, test_user: Any, test_db: AsyncSession
) -> None:
    sid = await _writable_sensor(async_client, test_user)
    operator = await _user(test_db, "operator1", "OPERATOR")
    response = await async_client.post("/api/automation/rules", json=_rule(sid), headers=_auth(operator))
    assert response.status_code == 200, response.text
    rule_id = response.json()["id"]
    response = await async_client.delete(f"/api/automation/rules/{rule_id}", headers=_auth(operator))
    assert response.status_code == 200


@pytest.mark.parametrize(
    "over",
    [
        {"condition": "__import__('os').system('id')"},
        {"condition": "().__class__"},
        {"target_formula": "open('/etc/passwd')"},
        {"target_formula": "9 ** 9 ** 9"},
    ],
)
async def test_unsafe_expressions_are_refused_with_422(
    async_client: AsyncClient, test_user: Any, over: dict[str, str]
) -> None:
    sid = await _writable_sensor(async_client, test_user)
    response = await async_client.post(
        "/api/automation/rules", json=_rule(sid, **over), headers=_auth(test_user)
    )
    assert response.status_code == 422
    assert automation_engine._rules == {}


async def test_engine_triggers_on_a_valid_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    write = AsyncMock()
    monkeypatch.setattr(orchestrator, "write_sensor", write)
    automation_engine._sensor_values["temp"] = 60.0
    automation_engine.add_rule(AutomationRule("a", "r", "temp > 50", 7, 0.0, target_formula="temp / 2"))
    await automation_engine._evaluate_rules()
    write.assert_awaited_once_with(7, 30.0)


async def test_engine_never_executes_python(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rule stored by any other path is only parsed: Python-only syntax never triggers a write.

    With eval this condition is True (an object's class is not None) and the write would run.
    """
    write = AsyncMock()
    monkeypatch.setattr(orchestrator, "write_sensor", write)
    automation_engine._sensor_values["temp"] = 60.0
    automation_engine.add_rule(
        AutomationRule("x", "bad", "().__class__ is not None and temp > 50", 7, 1.0)
    )
    await automation_engine._evaluate_rules()
    write.assert_not_awaited()
