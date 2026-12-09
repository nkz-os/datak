"""Install id file: created once, private, never regenerated."""

from __future__ import annotations

import stat
import uuid
from pathlib import Path

import pytest

from app.core.install_id import get_install_id


def test_install_id_created_once_with_0600(tmp_path: Path) -> None:
    first = get_install_id(tmp_path)
    second = get_install_id(tmp_path)
    assert first == second
    assert str(uuid.UUID(first)) == first
    assert uuid.UUID(first).version == 4
    assert stat.S_IMODE((tmp_path / "install_id").stat().st_mode) == 0o600


def test_install_id_creates_missing_data_dir(tmp_path: Path) -> None:
    value = get_install_id(tmp_path / "nested" / "data")
    assert (tmp_path / "nested" / "data" / "install_id").read_text().strip() == value


@pytest.mark.parametrize("content", ["", "not-a-uuid\n", "1234", "{00000000-0000-4000-8000-000000000001}"])
def test_install_id_corrupt_file_raises(tmp_path: Path, content: str) -> None:
    path = tmp_path / "install_id"
    path.write_text(content)
    with pytest.raises(RuntimeError):
        get_install_id(tmp_path)
    assert path.read_text() == content  # never silently regenerated
