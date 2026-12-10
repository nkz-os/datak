"""Local stores for the platform link and the applied routing document."""

from __future__ import annotations

import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.config import Settings
from app.services.link_store import AppliedRouting, LinkState, LinkStore, effective_mqtt

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)


def _link(**over: object) -> LinkState:
    data: dict[str, object] = {
        "platform_url": "https://platform.example",
        "datalogger_id": "dev-a",
        "credential": "nkz_dl_SECRETSECRET",
        "apikey": "key-a",
        "mqtt_host": "mqtt.platform.example",
        "mqtt_port": 8883,
        "mqtt_username": "tenant-a",
        "mqtt_password": "pw-SECRET",
        "paired_at": NOW,
    }
    data.update(over)
    return LinkState(**data)  # type: ignore[arg-type]


def _applied() -> AppliedRouting:
    return AppliedRouting(version=3, hash="ab" * 32, document={"routes": [{"a": 1}]}, applied_at=NOW)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_link_round_trip_and_mode(tmp_path: Path) -> None:
    store = LinkStore(tmp_path)
    assert store.load_link() is None
    store.save_link(_link())
    assert store.load_link() == _link()
    assert _mode(tmp_path / "platform_link.json") == 0o600
    store.save_link(_link(datalogger_id="dev-b"))  # replace keeps the mode
    assert store.load_link() == _link(datalogger_id="dev-b")
    assert _mode(tmp_path / "platform_link.json") == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["platform_link.json"]


def test_applied_round_trip_and_mode(tmp_path: Path) -> None:
    store = LinkStore(tmp_path)
    assert store.load_applied() is None
    assert store.applied_is_corrupt() is False
    store.save_applied(_applied())
    assert store.load_applied() == _applied()
    assert store.applied_is_corrupt() is False
    assert _mode(tmp_path / "platform_routing.json") == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["platform_routing.json"]


def test_clear_link_keeps_applied_document(tmp_path: Path) -> None:
    store = LinkStore(tmp_path)
    store.save_link(_link())
    store.save_applied(_applied())
    store.clear_link()
    assert store.load_link() is None
    assert store.load_applied() == _applied()
    store.clear_link()  # idempotent
    store.clear_applied()
    store.clear_applied()
    assert store.load_applied() is None
    assert store.applied_is_corrupt() is False


@pytest.mark.parametrize("content", [b"{not json", b"[]", b'{"version": 1}', b"\xff\xfe"])
def test_corrupt_applied_is_none_and_flagged(tmp_path: Path, content: bytes) -> None:
    (tmp_path / "platform_routing.json").write_bytes(content)
    store = LinkStore(tmp_path)
    assert store.load_applied() is None
    assert store.applied_is_corrupt() is True
    store.clear_applied()
    assert store.applied_is_corrupt() is False


def test_unreadable_applied_is_none_and_flagged(tmp_path: Path) -> None:
    (tmp_path / "platform_routing.json").mkdir()  # reading it raises OSError
    store = LinkStore(tmp_path)
    assert store.load_applied() is None
    assert store.applied_is_corrupt() is True


@pytest.mark.parametrize("content", [b"{not json", b"[]", b'{"platform_url": "x"}', b"\xff\xfe"])
def test_corrupt_link_raises(tmp_path: Path, content: bytes) -> None:
    (tmp_path / "platform_link.json").write_bytes(content)
    with pytest.raises(RuntimeError) as err:
        LinkStore(tmp_path).load_link()
    assert "SECRET" not in str(err.value)


def test_corrupt_link_message_has_no_content(tmp_path: Path) -> None:
    (tmp_path / "platform_link.json").write_text('{"credential": "nkz_dl_SECRETSECRET", "mqtt_port": "x"}')
    with pytest.raises(RuntimeError) as err:
        LinkStore(tmp_path).load_link()
    assert "SECRETSECRET" not in str(err.value)
    assert "SECRETSECRET" not in repr(err.value.__cause__)


def test_unreadable_link_raises(tmp_path: Path) -> None:
    (tmp_path / "platform_link.json").mkdir()
    with pytest.raises(RuntimeError):
        LinkStore(tmp_path).load_link()


def test_secrets_not_in_repr() -> None:
    text = repr(_link())
    assert "SECRETSECRET" not in text
    assert "pw-SECRET" not in text


def test_store_creates_missing_data_dir(tmp_path: Path) -> None:
    store = LinkStore(tmp_path / "nested" / "data")
    store.save_link(_link())
    assert store.load_link() == _link()


def test_effective_mqtt_unpaired_is_todays_behaviour() -> None:
    s = Settings(
        digital_twin_enabled=True,
        digital_twin_host="twin.example",
        digital_twin_port=1883,
        digital_twin_username="u",
        digital_twin_password="legacy-pw",
        digital_twin_send_timestamp=False,
    )
    t = effective_mqtt(s, None)
    assert (t.enabled, t.host, t.port, t.username, t.password) == (True, "twin.example", 1883, "u", "legacy-pw")
    assert t.tls is False
    assert t.send_timestamp is False
    for port, tls in ((8883, True), (443, True), (8884, False)):
        s2 = Settings(digital_twin_enabled=True, digital_twin_host="twin.example", digital_twin_port=port)
        assert effective_mqtt(s2, None).tls is tls
    off = effective_mqtt(Settings(), None)
    assert off.enabled is False
    assert off.send_timestamp is False


def test_effective_mqtt_paired_forces_tls_and_prefers_link_password() -> None:
    s = Settings(digital_twin_host="twin.example", digital_twin_port=1883, digital_twin_password="legacy-pw")
    t = effective_mqtt(s, _link(mqtt_port=1883, mqtt_password="pw-SECRET"))
    assert (t.host, t.port, t.username, t.password) == ("mqtt.platform.example", 1883, "tenant-a", "pw-SECRET")
    assert t.tls is True
    t = effective_mqtt(s, _link(mqtt_port=1883, mqtt_password=None))
    assert t.password == "legacy-pw"
    assert t.tls is True


def test_effective_mqtt_paired_is_enabled_and_dated_with_default_settings() -> None:
    s = Settings()
    assert s.digital_twin_enabled is False and s.digital_twin_send_timestamp is False
    t = effective_mqtt(s, _link())
    assert t.enabled is True
    assert t.send_timestamp is True
    assert t.password == "pw-SECRET"
    assert effective_mqtt(s, _link(mqtt_password=None)).password is None


@pytest.fixture
def untraversable(tmp_path: Path):
    import os

    if os.geteuid() == 0:
        pytest.skip("root can traverse any directory")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    yield locked / "data"
    locked.chmod(0o700)


def test_load_link_in_an_untraversable_directory_raises_runtime_error(untraversable: Path) -> None:
    with pytest.raises(RuntimeError):
        LinkStore(untraversable).load_link()


def test_applied_probe_in_an_untraversable_directory_never_raises(untraversable: Path) -> None:
    store = LinkStore(untraversable)
    assert store.load_applied() is None
    assert store.applied_is_corrupt() is True  # unreadable counts as lost, never as an exception


def test_missing_files_are_still_simply_absent(tmp_path: Path) -> None:
    store = LinkStore(tmp_path / "nothing-here")
    assert store.load_link() is None and store.load_applied() is None and not store.applied_is_corrupt()
    (tmp_path / "afile").write_text("x")
    under_a_file = LinkStore(tmp_path / "afile" / "data")
    assert under_a_file.load_link() is None and under_a_file.load_applied() is None
