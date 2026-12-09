"""Install id: a UUID4 kept in a file in the data directory.

It is the namespace of the UUIDv5 identifiers given to sensors and registers that
existed before the platform link. Losing or changing it would change every one of
them, so a damaged file is an error and is never replaced.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

INSTALL_ID_FILENAME = "install_id"


def get_install_id(data_dir: Path) -> str:
    """Return the install id, creating the file (mode 0600) when absent."""
    path = Path(data_dir) / INSTALL_ID_FILENAME
    if path.exists():
        return _parse(path)

    path.parent.mkdir(parents=True, exist_ok=True)
    new_id = str(uuid.uuid4())
    try:
        # O_EXCL: two processes starting together never overwrite each other's id.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _parse(path)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(new_id + "\n")
    return new_id


def _parse(path: Path) -> str:
    raw = path.read_text(encoding="utf-8").strip()
    try:
        value = uuid.UUID(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"Install id file {path} does not contain a UUID; "
            "restore it from a backup, it is never regenerated automatically"
        ) from exc
    if str(value) != raw.lower():
        raise RuntimeError(f"Install id file {path} is not a canonical UUID")
    return str(value)
