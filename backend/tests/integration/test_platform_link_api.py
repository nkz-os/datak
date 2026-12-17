"""Platform link routes: roles, error mapping, and no secret in responses, logs or audit rows."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes import platform_link as route_module
from app.config import Settings
from app.core.security import create_access_token, hash_password
from app.models.user import User
from app.services import cloud_sync as cs
from app.services import platform_link as pl
from app.services import platform_routing as pr
from app.services.outbox import Outbox
from app.services.platform_client import PlatformError

CREDENTIAL = "nkz_dl_SECRETSECRET"
PASSWORD = "pw-SECRET"
CODE = "NKZ-ABCD-EFGH-JKMN-PQRS"
APIKEY = "0123456789abcdef"
URL = "https://platform.example"
BODY = {"platform_url": URL, "code": CODE}


def _token(user: User) -> dict[str, str]:
    token = create_access_token(data={"sub": user.username, "role": user.role})
    return {"Authorization": f"Bearer {token.access_token}"}


@pytest_asyncio.fixture
async def admin_token(test_user: User) -> dict[str, str]:
    return _token(test_user)


@pytest_asyncio.fixture
async def operator_token(test_db: AsyncSession) -> dict[str, str]:
    user = User(username="operator1", password_hash=hash_password("x"), role="OPERATOR", is_active=True)
    test_db.add(user)
    await test_db.commit()
    await test_db.refresh(user)
    return _token(user)


@pytest.fixture
def platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A fresh service on a temporary data dir, a fake platform and a fake publisher."""
    monkeypatch.setattr(pl, "settings", Settings(data_dir=tmp_path))
    calls: list[str] = []

    class Sync:
        is_healthy = True

        def queue_status(self) -> dict:
            return {"queued": 0}

        def retry_if_down(self) -> None:
            pass

        async def restart(self) -> None:
            calls.append("stop")
            calls.append("start")

        def set_link(self, link: object) -> None:
            calls.append("set_link")

        async def stop(self) -> None:
            calls.append("stop")

        async def start(self) -> None:
            calls.append("start")

    monkeypatch.setattr(pl, "cloud_sync", Sync())
    state = SimpleNamespace(
        reply={
            "dataloggerId": "dev-a",
            "credential": CREDENTIAL,
            "apikey": APIKEY,
            "mqtt": {"host": "mqtt.platform.example", "port": 8883, "username": "tenant-a", "password": PASSWORD},
            "routingState": "declared_only",
        },
        error=None,
        calls=calls,
        path=tmp_path,
    )

    class Client:
        async def pair(self, *args: Any) -> dict[str, Any]:
            if state.error is not None:
                raise state.error
            return dict(state.reply)

        async def aclose(self) -> None:
            pass

    service = pl.PlatformLink()
    service.client_factory = lambda url, credential=None: Client()
    monkeypatch.setattr(route_module, "platform_link", service)
    pr.set_engine(None)
    yield state
    pr.set_engine(None)


async def test_pair_requires_admin(async_client: AsyncClient, operator_token: dict[str, str], platform: Any) -> None:
    response = await async_client.post("/api/platform-link/pair", json=BODY, headers=operator_token)
    assert response.status_code == 403
    response = await async_client.delete("/api/platform-link", headers=operator_token)
    assert response.status_code == 403
    assert not (platform.path / "platform_link.json").exists()


async def test_status_requires_login(async_client: AsyncClient, platform: Any) -> None:
    assert (await async_client.get("/api/platform-link")).status_code == 401
    assert (await async_client.post("/api/platform-link/pair", json=BODY)).status_code == 401
    assert (await async_client.delete("/api/platform-link")).status_code == 401


async def test_any_logged_in_user_reads_the_status(
    async_client: AsyncClient, operator_token: dict[str, str], platform: Any
) -> None:
    response = await async_client.get("/api/platform-link", headers=operator_token)
    assert response.status_code == 200
    assert response.json()["paired"] is False and response.json()["routing"]["mode"] == "gateway_yaml"


async def test_the_status_says_that_nobody_receives_the_data(
    async_client: AsyncClient, operator_token: dict[str, str], platform: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path  # noqa: ARG001
) -> None:
    sync = cs.CloudSync()
    sync._outbox = Outbox(tmp_path / "outbox.db")
    sync._connected = True
    sync._held.hold("/key/dev-a/attrs", False, 0.0, 0.0)
    sync._held.hold("/key/dev-b/attrs", True, 0.0, 0.0)
    monkeypatch.setattr(pl.cloud_sync, "queue_status", sync.queue_status)
    queue = (await async_client.get("/api/platform-link", headers=operator_token)).json()["queue"]
    assert (queue["unheard"], queue["unheard_since"], queue["refused"]) == (1, "1970-01-01T00:00:00+00:00", 1)


async def test_pair_then_status_then_unpair(
    async_client: AsyncClient, admin_token: dict[str, str], platform: Any
) -> None:
    response = await async_client.post("/api/platform-link/pair", json=BODY, headers=admin_token)
    assert response.status_code == 200
    body = response.json()
    assert body["paired"] and body["datalogger_id"] == "dev-a" and body["platform_url"] == URL
    for secret in (CREDENTIAL, PASSWORD, APIKEY, CODE):
        assert secret not in response.text
    assert (await async_client.get("/api/platform-link", headers=admin_token)).json()["paired"] is True
    response = await async_client.delete("/api/platform-link", headers=admin_token)
    assert response.status_code == 204 and response.content == b""
    assert (await async_client.get("/api/platform-link", headers=admin_token)).json()["paired"] is False
    assert not (platform.path / "platform_link.json").exists()
    assert platform.calls[-1] in ("start", "set_link")


async def test_bad_address_is_400_and_nothing_is_stored(
    async_client: AsyncClient, admin_token: dict[str, str], platform: Any
) -> None:
    response = await async_client.post(
        "/api/platform-link/pair", json={"platform_url": "http://platform.example", "code": CODE}, headers=admin_token
    )
    assert response.status_code == 400
    assert CODE not in response.text and not (platform.path / "platform_link.json").exists()


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (PlatformError(401, "pairing_failed"), "pairing_failed"),
        (PlatformError(409, "mqtt_username_mismatch"), "mqtt_username_mismatch"),
        (PlatformError(None, "unreachable"), "unreachable"),
        (PlatformError(500, "something <script>", "text from the network"), "unreachable"),
        (PlatformError(None, "unexpected_response"), "unreachable"),
    ],
)
async def test_pair_failures_map_to_three_strings(
    async_client: AsyncClient, admin_token: dict[str, str], platform: Any, error: PlatformError, detail: str
) -> None:
    platform.error = error
    response = await async_client.post("/api/platform-link/pair", json=BODY, headers=admin_token)
    assert response.status_code == 502 and response.json() == {"detail": detail}
    assert not (platform.path / "platform_link.json").exists() and platform.calls == []


async def test_pair_with_invalid_install_id_is_refused(
    async_client: AsyncClient, admin_token: dict[str, str], platform: Any
) -> None:
    (platform.path / "install_id").write_text("junk\n")
    response = await async_client.post("/api/platform-link/pair", json=BODY, headers=admin_token)
    assert response.status_code == 409 and response.json() == {"detail": "install_id_invalid"}
    assert (await async_client.get("/api/platform-link", headers=admin_token)).json()["routing"]["alarm"] == (
        "install_id_invalid"
    )


async def test_pair_refused_for_a_local_storage_failure_is_409(
    async_client: AsyncClient, admin_token: dict[str, str], platform: Any
) -> None:
    platform.error = PlatformError(None, "storage_failed")
    response = await async_client.post("/api/platform-link/pair", json=BODY, headers=admin_token)
    assert response.status_code == 409 and response.json() == {"detail": "storage_failed"}


async def test_a_platform_answer_named_storage_failed_stays_a_502(
    async_client: AsyncClient, admin_token: dict[str, str], platform: Any
) -> None:
    platform.error = PlatformError(500, "storage_failed")
    response = await async_client.post("/api/platform-link/pair", json=BODY, headers=admin_token)
    assert response.status_code == 502 and response.json() == {"detail": "unreachable"}


async def test_pair_call_leaves_no_secret_in_logs_or_audit(
    async_client: AsyncClient,
    admin_token: dict[str, str],
    platform: Any,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    test_db: AsyncSession,
) -> None:
    with caplog.at_level(logging.DEBUG):
        response = await async_client.post("/api/platform-link/pair", json=BODY, headers=admin_token)
        assert response.status_code == 200
        platform.error = PlatformError(401, "pairing_failed")
        failed = await async_client.post("/api/platform-link/pair", json=BODY, headers=admin_token)
        assert failed.status_code == 502
        assert (await async_client.delete("/api/platform-link", headers=admin_token)).status_code == 204
    captured = capsys.readouterr()
    rows = (await test_db.execute(text("SELECT * FROM audit_logs"))).all()
    audit_text = repr(rows)
    for secret in (CODE, CREDENTIAL, PASSWORD, APIKEY):
        assert secret not in caplog.text and secret not in captured.out + captured.err
        assert secret not in audit_text and secret not in failed.text
    actions = [r.action for r in rows]
    assert actions.count("PLATFORM_PAIR") == 1 and actions.count("PLATFORM_UNPAIR") == 1
    pair_row = next(r for r in rows if r.action == "PLATFORM_PAIR")
    assert pair_row.resource_type == "platform_link" and pair_row.details is None
