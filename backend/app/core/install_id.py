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
    # Write the complete id to a private temporary file first, then publish it with a
    # hard link: the link fails if the target exists, and the target is never seen
    # empty or half written, even if this process dies in between.
    tmp_path = path.with_name(f"{INSTALL_ID_FILENAME}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_id + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp_path, path)
        except FileExistsError:
            return _parse(path)  # another process published first; its id wins
    finally:
        tmp_path.unlink(missing_ok=True)
    return new_id


def _parse(path: Path) -> str:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        # Type only: never put file content in the message.
        raise RuntimeError(
            f"Install id file {path} cannot be read ({type(exc).__name__}); "
            "restore it from a backup, it is never regenerated automatically"
        ) from exc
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
