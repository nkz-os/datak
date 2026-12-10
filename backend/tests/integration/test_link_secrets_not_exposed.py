"""The link credential and the link MQTT password never leave through the application."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient

from app.config import get_settings
from app.core.security import create_access_token
from app.services.link_store import LinkState, LinkStore

CREDENTIAL = "nkz_dl_SECRETSECRET"
MQTT_PASSWORD = "pw-SECRET"


@pytest_asyncio.fixture
async def admin_token(test_user: Any) -> dict[str, str]:
    token = create_access_token(data={"sub": test_user.username, "role": test_user.role})
    return {"Authorization": f"Bearer {token.access_token}"}


async def test_credential_absent_from_config_api_export_and_logs(
    async_client: AsyncClient,
    admin_token: dict[str, str],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    store = LinkStore(tmp_path)
    store.save_link(
        LinkState(
            platform_url="https://platform.example",
            datalogger_id="dev-a",
            credential=CREDENTIAL,
            apikey="key-a",
            mqtt_host="mqtt.platform.example",
            mqtt_port=8883,
            mqtt_username="tenant-a",
            mqtt_password=MQTT_PASSWORD,
            paired_at=datetime(2026, 12, 9, tzinfo=UTC),
        )
    )
    assert store.load_link() is not None
    with caplog.at_level(logging.DEBUG):
        for path in (
            "/api/config/system",
            "/api/config/export",
            "/api/config/export?include_credentials=true",
            "/api/config/device-profile",
            "/api/config/device-profile/download",
        ):
            response = await async_client.get(path, headers=admin_token)
            assert response.status_code == 200, (path, response.status_code)
            assert CREDENTIAL not in response.text, path
            assert MQTT_PASSWORD not in response.text, path
    assert CREDENTIAL not in caplog.text
    assert MQTT_PASSWORD not in caplog.text
