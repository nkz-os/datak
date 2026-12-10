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


def test_install_id_leaves_no_temporary_file(tmp_path: Path) -> None:
    get_install_id(tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["install_id"]
    assert stat.S_IMODE((tmp_path / "install_id").stat().st_mode) == 0o600


def test_install_id_file_appearing_during_creation_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another process publishes its id between our existence check and our link."""
    import os

    other = "00000000-0000-4000-8000-0000000000aa"
    real_link = os.link

    def racing_link(src: str | Path, dst: str | Path, *args: object, **kwargs: object) -> None:
        Path(dst).write_text(other + "\n")
        real_link(src, dst, *args, **kwargs)  # type: ignore[arg-type]  # fails: target exists

    monkeypatch.setattr(os, "link", racing_link)
    assert get_install_id(tmp_path) == other
    assert (tmp_path / "install_id").read_text().strip() == other
    assert [p.name for p in tmp_path.iterdir()] == ["install_id"]  # temporary file removed


def test_install_id_non_utf8_file_raises_runtime_error(tmp_path: Path) -> None:
    path = tmp_path / "install_id"
    path.write_bytes(b"\xff\xfe\x80garbage")
    with pytest.raises(RuntimeError) as info:
        get_install_id(tmp_path)
    assert "garbage" not in str(info.value)
    assert path.read_bytes() == b"\xff\xfe\x80garbage"


def test_install_id_unreadable_file_raises_runtime_error(tmp_path: Path) -> None:
    path = tmp_path / "install_id"
    path.write_text("00000000-0000-4000-8000-000000000001\n")
    path.chmod(0o000)
    try:
        with pytest.raises(RuntimeError):
            get_install_id(tmp_path)
    finally:
        path.chmod(0o600)
    assert path.read_text() == "00000000-0000-4000-8000-000000000001\n"
