"""Local stores for the platform link and the last applied routing document.

Two small files in the data directory (the one place the application can write in
every installation, and the one that survives an update):

- ``platform_link.json``: what pairing gave the logger. It holds secrets.
- ``platform_routing.json``: the last routing document accepted, so that a restart
  without network keeps publishing as before.

Nothing here connects to anything. No secret is put in an exception message, a log
line or a ``repr``.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from app.config import Settings

LINK_FILENAME = "platform_link.json"
APPLIED_FILENAME = "platform_routing.json"
_TLS_PORTS = (8883, 443)  # today's rule, see CloudSync.start()


class LinkState(BaseModel):
    platform_url: str
    datalogger_id: str
    credential: str = Field(repr=False)
    apikey: str = Field(repr=False)
    mqtt_host: str
    mqtt_port: int
    mqtt_username: str
    mqtt_password: str | None = Field(default=None, repr=False)
    paired_at: datetime


class AppliedRouting(BaseModel):
    version: int
    hash: str
    document: dict[str, Any]
    applied_at: datetime


class MqttTarget(BaseModel):
    enabled: bool
    host: str
    port: int
    username: str | None
    password: str | None = Field(repr=False)
    tls: bool
    send_timestamp: bool


def _atomic_write(path: Path, text: str) -> None:
    """Write ``text`` to a private temporary file next to ``path`` and move it over."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)
    _fsync_dir(path.parent)


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class LinkStore:
    def __init__(self, data_dir: Path) -> None:
        self._link_path = Path(data_dir) / LINK_FILENAME
        self._applied_path = Path(data_dir) / APPLIED_FILENAME

    # -- link (secrets) --------------------------------------------------------

    def load_link(self) -> LinkState | None:
        try:
            raw = self._link_path.read_text(encoding="utf-8")
            return LinkState.model_validate_json(raw)
        except (FileNotFoundError, NotADirectoryError):
            return None  # no file (a probe such as exists() could itself raise PermissionError)
        except (OSError, UnicodeDecodeError, ValidationError, ValueError) as exc:
            # Type only: never put file content or validation input in the message.
            raise RuntimeError(
                f"Platform link file {self._link_path} is unreadable or invalid "
                f"({type(exc).__name__}); the logger runs unpaired until it is repaired or paired again"
            ) from None

    def save_link(self, state: LinkState) -> None:
        _atomic_write(self._link_path, state.model_dump_json())

    def clear_link(self) -> None:
        self._link_path.unlink(missing_ok=True)

    # -- applied routing document ---------------------------------------------

    def _read_applied(self) -> tuple[AppliedRouting | None, bool]:
        try:
            raw = self._applied_path.read_text(encoding="utf-8")
            return AppliedRouting.model_validate_json(raw), False
        except (FileNotFoundError, NotADirectoryError):
            return None, False
        except (OSError, UnicodeDecodeError, ValidationError, ValueError):
            return None, True

    def load_applied(self) -> AppliedRouting | None:
        return self._read_applied()[0]

    def applied_is_corrupt(self) -> bool:
        return self._read_applied()[1]

    def save_applied(self, applied: AppliedRouting) -> None:
        _atomic_write(self._applied_path, json.dumps(applied.model_dump(mode="json"), sort_keys=True))

    def clear_applied(self) -> None:
        self._applied_path.unlink(missing_ok=True)


def effective_mqtt(settings: Settings, link: LinkState | None) -> MqttTarget:
    """Broker target and credentials the logger uses, paired or not."""
    if link is None:
        return MqttTarget(
            enabled=settings.digital_twin_enabled,
            host=settings.digital_twin_host,
            port=settings.digital_twin_port,
            username=settings.digital_twin_username,
            password=settings.digital_twin_password,
            tls=settings.digital_twin_port in _TLS_PORTS,
            send_timestamp=settings.digital_twin_send_timestamp,
        )
    return MqttTarget(
        enabled=True,
        host=link.mqtt_host,
        port=link.mqtt_port,
        username=link.mqtt_username,
        password=link.mqtt_password or settings.digital_twin_password,
        tls=True,
        send_timestamp=True,
    )
