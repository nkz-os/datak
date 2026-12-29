"""The queue on disk of windows waiting to reach the platform."""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time

import pytest

from app.services.outbox import Origin, Outbox

PLATFORM = Origin(account="acc-1", datalogger="dl-1", device="dev-a", topic=None)
YAML = Origin(account="acc-1", datalogger=None, device=None, topic="/key/dev-a/attrs")


@pytest.fixture
def box(tmp_path):
    return Outbox(tmp_path / "outbox.db")


def _put(box, n, origin=PLATFORM, start=None, body="{}"):
    start = start if start is not None else time.time()
    return box.put([(origin, start + i, body) for i in range(n)])


def _drain(box):
    out = []
    while (row := box.head()) is not None:
        out.append(row)
        box.delete(row.id)
    return out


def test_comes_back_oldest_first(box):
    now = time.time()
    _put(box, 3, start=now)
    assert [r.window_end for r in _drain(box)] == [now, now + 1, now + 2]


def test_survives_a_process_that_dies_without_closing(tmp_path):
    path = tmp_path / "outbox.db"
    code = (
        "import os, time\nfrom pathlib import Path\nfrom app.services.outbox import Origin, Outbox\n"
        f"Outbox(Path({str(path)!r})).put([(Origin('a', 'd', 'dev', None), time.time(), 'body')])\nos._exit(9)\n"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 9
    assert [r.body for r in _drain(Outbox(path))] == ["body"]


def test_file_is_private(box, tmp_path):
    _put(box, 1)
    for name in os.listdir(tmp_path):
        assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o600, name


def test_too_old_is_dropped_and_counted(tmp_path):
    box = Outbox(tmp_path / "o.db", max_days=7)
    _put(box, 2, start=time.time() - 8 * 86400)
    _put(box, 1)
    assert box.dropped == 2
    assert box.snapshot.queued == 1


def test_full_drops_the_oldest(tmp_path):
    box = Outbox(tmp_path / "o.db", max_bytes=300_000)
    now = time.time()
    for i in range(60):
        _put(box, 10, start=now + i * 10, body="x" * 1000)
    kept = [r.window_end for r in _drain(box)]
    assert 100 < len(kept) < 400
    assert box.dropped == 600 - len(kept)
    assert kept == [now + 600 - len(kept) + i for i in range(len(kept))]  # the newest ones


def test_set_aside_leaves_the_queue_but_is_counted(box):
    _put(box, 2)
    first = box.head()
    box.set_aside([first.id])
    assert box.head().id != first.id
    assert (box.snapshot.queued, box.snapshot.undeliverable) == (1, 1)


def test_discard_other_origins_keeps_only_what_still_has_somewhere_to_go(box):
    _put(box, 1, PLATFORM)
    _put(box, 1, YAML)
    _put(box, 1, Origin("acc-1", "dl-OTHER", "dev-a", None))
    _put(box, 1, Origin("acc-OTHER", None, None, "/t"))
    assert box.discard_other_origins("acc-1", "dl-1").count == 2
    assert [r.origin for r in _drain(box)] == [PLATFORM, YAML]
    _put(box, 1, PLATFORM)
    _put(box, 1, YAML)
    assert box.discard_other_origins("acc-1", None).count == 1  # unpaired
    assert [r.origin for r in _drain(box)] == [YAML]


def test_stats_report_count_and_oldest(box):
    assert (box.snapshot.queued, box.snapshot.oldest_end) == (0, None)
    now = time.time()
    _put(box, 3, start=now)
    assert (box.snapshot.queued, box.snapshot.oldest_end) == (3, now)


def test_open_windows_are_handed_back_once(box, tmp_path):
    box.save_open([(PLATFORM, 120.0, '{"t": {}}')])
    again = Outbox(tmp_path / "outbox.db")
    assert again.take_open() == [(PLATFORM, 120.0, '{"t": {}}')]
    assert again.take_open() == []


@pytest.mark.parametrize("broken", ["directory", "garbage"])
def test_an_unusable_file_never_stops_the_queue(tmp_path, broken):
    path = tmp_path / "outbox.db"
    if broken == "directory":
        path.mkdir()
    else:
        path.write_bytes(b"this is not a database" * 100)
    box = Outbox(path)
    _put(box, 2)
    assert len(_drain(box)) == 2
    assert box.degraded is (broken == "directory")
    if broken == "garbage":  # kept aside, not destroyed
        assert list(tmp_path.glob("outbox.db.corrupt-*"))


def test_a_disk_that_refuses_writes_moves_the_queue_to_memory_in_order(box):
    now = time.time()
    _put(box, 2, start=now)
    box._db.execute("PRAGMA query_only = ON")
    _put(box, 2, start=now + 2)
    assert box.degraded is True
    assert [r.window_end for r in _drain(box)] == [now, now + 1, now + 2, now + 3]


def test_one_passing_error_changes_nothing(box):
    _put(box, 3)
    real, failures = box._transaction, [sqlite3.OperationalError("database is locked")]

    def flaky(work):
        if failures:
            raise failures.pop()
        return real(work)

    box._transaction = flaky
    assert box.head() is not None
    assert box.degraded is False and box.snapshot.queued == 3


def test_the_snapshot_needs_no_disk_and_follows_every_change(box):
    now = time.time()
    _put(box, 3, start=now)
    box._lock.acquire()  # a slow write in another thread
    try:
        done = []
        t = threading.Thread(target=lambda: done.append(box.snapshot))
        t.start()
        t.join(1)
        assert (done[0].queued, done[0].oldest_end) == (3, now)
    finally:
        box._lock.release()
    box.delete(box.head().id)
    box.head()
    assert (box.snapshot.queued, box.snapshot.oldest_end) == (2, now + 1)
    box.set_aside([box.head().id])
    assert (box.snapshot.queued, box.snapshot.undeliverable) == (1, 1)
    box.delete(box.head().id)
    assert (box.snapshot.queued, box.snapshot.oldest_end) == (0, None)


def test_what_was_set_aside_can_go_back_to_its_place(box):
    _put(box, 2)
    first = box.head().id
    box.set_aside([first])
    box.set_aside([first], False)
    assert box.head().id == first


def test_routes_left_out_do_not_hide_the_oldest(box):
    now = time.time()
    _put(box, 2, start=now)
    _put(box, 2, origin=YAML, start=now + 10)
    assert box.head(skip={PLATFORM}).window_end == now + 10
    assert box.snapshot.oldest_end == now  # what waits longest, sendable or not
    assert box.head(skip={YAML}).window_end == now
    assert box.head(skip={PLATFORM, YAML}) is None
    assert box.snapshot.oldest_end == now
    assert box.head("acc-1", skip={YAML}) is None
    assert box.head(skip={Origin("acc-1", "dl-1", f"dev-{i}", None) for i in range(3000)}).window_end == now


def test_a_long_backlog_left_out_is_not_gone_through(box):
    """A Device nobody receives can keep a week of windows; the others are asked for every second."""
    _put(box, 5000, start=time.time())
    _put(box, 1, origin=YAML, start=time.time())
    steps = []
    box._db.set_progress_handler(lambda: steps.append(1) and None, 100)  # every 100 instructions
    assert box.head(skip={PLATFORM}).origin == YAML
    assert box.head(skip={PLATFORM, YAML}) is None
    assert box.head().origin == PLATFORM
    assert len(steps) < 20


def test_routes_left_out_survive_a_restart_and_a_put_back(tmp_path):
    box = Outbox(tmp_path / "outbox.db")
    _put(box, 1)
    _put(box, 1, origin=YAML)
    box = Outbox(tmp_path / "outbox.db")
    row = box.head(skip={PLATFORM})
    assert row.origin == YAML
    box.set_aside([row.id])
    assert box.head(skip={PLATFORM}) is None
    box.set_aside([row.id], False)
    assert box.head(skip={PLATFORM}).id == row.id


def test_a_queue_of_the_previous_version_is_used_as_it_is(tmp_path):
    path = tmp_path / "outbox.db"
    _put(Outbox(path), 2)
    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX queue_route")
    assert len(_drain(Outbox(path))) == 2


def test_discarding_other_origins_tells_how_many_and_their_interval(box):
    # PND-686: the log of a move names the dropped span, so the importer can be asked for it.
    _put(box, 2, Origin("acc-OTHER", None, None, "/t"))
    _put(box, 1, PLATFORM)
    dropped = box.discard_other_origins("acc-1", "dl-1")
    assert dropped.count == 2
    assert dropped.first_window_end is not None and dropped.last_window_end is not None
    assert dropped.first_window_end <= dropped.last_window_end
    assert box.discard_other_origins("acc-1", "dl-1").count == 0
