"""Queue on disk of closed windows waiting to reach the platform.

Contract:
- A window is on disk (fsync) before anything tries to send it, and leaves the file only
  when the caller says the broker confirmed it. A power cut loses nothing queued; it may
  make one confirmed window be sent again.
- Order is the order of arrival: oldest first.
- Limited in age and size. Past the limit the OLDEST windows go, and they are counted.
- A disk that keeps failing moves the queue to memory, with `degraded` set and an error
  logged. A restart then loses what is in memory, and may send again what stayed on disk.

Methods block (disk): call them off the event loop. They are safe from several threads.
`snapshot` does not block.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TypeVar

import structlog

logger = structlog.get_logger()

_T = TypeVar("_T")

_wall = time.time
_TRIES = 3
_RETRY_S = 0.3
_MEMORY_BYTES = 20 * 1024 * 1024  # size limit while the queue lives in memory

_SCHEMA = """
CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL, datalogger TEXT, device TEXT, topic TEXT,
    window_end REAL NOT NULL, body TEXT NOT NULL,
    set_aside INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS open_windows (
    account TEXT NOT NULL, datalogger TEXT, device TEXT, topic TEXT,
    window_end REAL NOT NULL, body TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Origin:
    """Where a window goes. A platform route stores its device, never the topic (it holds the apikey)."""

    account: str  # which broker account it was meant for
    datalogger: str | None
    device: str | None  # platform route
    topic: str | None  # gateway.yaml route


@dataclass(frozen=True)
class QueuedWindow:
    id: int
    origin: Origin
    window_end: float
    body: str


@dataclass(frozen=True)
class OutboxStats:
    queued: int
    oldest_end: float | None
    undeliverable: int


class Outbox:
    def __init__(self, path: Path, max_days: float = 7, max_bytes: int = 100 * 1024 * 1024) -> None:
        self._log = logger.bind(component="outbox")
        self._path = path
        self._max_age_s = max_days * 86400
        self._max_bytes = max_bytes
        self._lock = threading.RLock()
        self.degraded = False
        self.dropped = 0  # over the limit, since this process started
        self.snapshot = OutboxStats(0, None, 0)  # replaced whole on every change
        self._db = self._open()
        self._run(self._look)

    # -- opening ---------------------------------------------------------------

    def _open(self) -> sqlite3.Connection:
        try:
            return self._open_file()
        except sqlite3.DatabaseError as exc:
            if isinstance(exc, sqlite3.OperationalError):
                return self._open_memory(exc)
            spoilt = self._path.with_name(f"{self._path.name}.corrupt-{int(time.time())}")
            self._log.error("Outbox file unreadable; starting an empty one", error=str(exc), kept=spoilt.name)
            try:
                os.replace(self._path, spoilt)
                for suffix in ("-wal", "-shm"):
                    self._path.with_name(self._path.name + suffix).unlink(missing_ok=True)
                return self._open_file()
            except (sqlite3.Error, OSError) as again:
                return self._open_memory(again)
        except OSError as exc:
            return self._open_memory(exc)

    def _open_file(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Created private first: SQLite gives its -wal and -shm files the same mode.
        os.close(os.open(self._path, os.O_WRONLY | os.O_CREAT, 0o600))
        os.chmod(self._path, 0o600)
        db = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None, timeout=5)
        try:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = FULL")
            db.executescript(_SCHEMA)
        except sqlite3.Error:
            db.close()
            raise
        return db

    def _open_memory(self, why: Exception) -> sqlite3.Connection:
        self.degraded = True
        self._max_bytes = min(self._max_bytes, _MEMORY_BYTES)
        self._log.error("Outbox on disk unusable; queue kept in memory, a restart loses it", error=str(why))
        db = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        db.executescript(_SCHEMA)
        return db

    def _move_to_memory(self, why: Exception) -> None:
        old = self._db
        rows: list[tuple[object, ...]] = []
        with contextlib.suppress(sqlite3.Error):  # a disk that no longer writes may still read
            rows = old.execute("SELECT * FROM queue ORDER BY id").fetchall()
        with contextlib.suppress(sqlite3.Error):
            old.close()
        self._db = self._open_memory(why)
        self._db.executemany("INSERT INTO queue VALUES (?,?,?,?,?,?,?,?)", rows)

    def _run(self, work: Callable[[sqlite3.Connection], _T]) -> _T:
        """`work` in one transaction. A disk that keeps failing moves the queue to memory."""
        with self._lock:
            for attempt in range(_TRIES):
                if attempt:
                    time.sleep(_RETRY_S)
                try:
                    return self._transaction(work)
                except sqlite3.Error as exc:
                    if self.degraded:
                        raise
                    error = exc
            self._move_to_memory(error)
            return self._transaction(work)

    def _transaction(self, work: Callable[[sqlite3.Connection], _T]) -> _T:
        db = self._db
        db.execute("BEGIN")
        try:
            result = work(db)
            db.execute("COMMIT")
            return result
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    # -- queue -----------------------------------------------------------------

    def put(self, windows: Sequence[tuple[Origin, float, str]]) -> None:
        """Store windows, durably, and drop what is over the limits."""

        def work(db: sqlite3.Connection) -> int:
            db.executemany(
                "INSERT INTO queue (account, datalogger, device, topic, window_end, body) VALUES (?,?,?,?,?,?)",
                [(o.account, o.datalogger, o.device, o.topic, end, body) for o, end, body in windows],
            )
            dropped = db.execute(
                "DELETE FROM queue WHERE window_end < ?", (_wall() - self._max_age_s,)
            ).rowcount
            dropped += self._trim(db)
            self._look(db)
            return dropped

        dropped = self._run(work)
        if dropped:
            self.dropped += dropped
            self._log.error("Outbox over its limit: oldest windows dropped", count=dropped, total=self.dropped)

    def _trim(self, db: sqlite3.Connection) -> int:
        def one(pragma: str) -> int:
            return int(db.execute(f"PRAGMA {pragma}").fetchone()[0])

        used = (one("page_count") - one("freelist_count")) * one("page_size")
        if used <= self._max_bytes:
            return 0
        total = int(db.execute("SELECT count(*) FROM queue").fetchone()[0])
        # Down to 95 %, so a full queue is not trimmed on every window.
        doomed = min(total, max(1, int(total * (1 - 0.95 * self._max_bytes / used)) + 1))
        return db.execute(
            "DELETE FROM queue WHERE id IN (SELECT id FROM queue ORDER BY id LIMIT ?)", (doomed,)
        ).rowcount

    def head(self, yaml_account: str | None = None) -> QueuedWindow | None:
        """The oldest window still to send; with `yaml_account`, of that account's gateway.yaml routes only."""
        if yaml_account is not None:
            row = self._run(lambda db: db.execute(
                "SELECT id, account, datalogger, device, topic, window_end, body FROM queue "
                "WHERE set_aside = 0 AND account = ? AND device IS NULL ORDER BY id LIMIT 1",
                (yaml_account,),
            ).fetchone())
            return QueuedWindow(row[0], Origin(*row[1:5]), row[5], row[6]) if row else None
        row = self._run(lambda db: db.execute(
            "SELECT id, account, datalogger, device, topic, window_end, body FROM queue "
            "WHERE set_aside = 0 ORDER BY id LIMIT 1"
        ).fetchone())
        with self._lock:
            self.snapshot = replace(self.snapshot, oldest_end=row[5] if row else None)
        return QueuedWindow(row[0], Origin(*row[1:5]), row[5], row[6]) if row else None

    def delete(self, row_id: int) -> None:
        """Confirmed by the broker."""
        with self._lock:
            gone = self._run(lambda db: db.execute("DELETE FROM queue WHERE id = ?", (row_id,)).rowcount)
            left = max(0, self.snapshot.queued - gone)
            self.snapshot = replace(self.snapshot, queued=left, oldest_end=self.snapshot.oldest_end if left else None)

    def set_aside(self, row_ids: Sequence[int], aside: bool = True) -> None:
        """Not sent again, but kept (within the limits) and counted; or, undone, back in its place."""

        def work(db: sqlite3.Connection) -> None:
            db.executemany("UPDATE queue SET set_aside = ? WHERE id = ?", [(int(aside), i) for i in row_ids])
            self._look(db)

        self._run(work)

    def discard_other_origins(self, account: str, datalogger: str | None) -> int:
        """Drop the windows of another broker account or another datalogger."""

        def work(db: sqlite3.Connection) -> int:
            count = db.execute(
                "DELETE FROM queue WHERE account != ? OR (device IS NOT NULL AND datalogger IS NOT ?)",
                (account, datalogger),
            ).rowcount
            self._look(db)
            return count

        return self._run(work)

    def _look(self, db: sqlite3.Connection) -> None:
        """Refresh `snapshot`."""
        queued, aside = db.execute(
            "SELECT coalesce(sum(set_aside = 0), 0), coalesce(sum(set_aside), 0) FROM queue"
        ).fetchone()
        first = db.execute("SELECT window_end FROM queue WHERE set_aside = 0 ORDER BY id LIMIT 1").fetchone()
        self.snapshot = OutboxStats(int(queued), first[0] if first else None, int(aside))

    # -- windows still open at an ordered stop ------------------------------------

    def save_open(self, windows: Sequence[tuple[Origin, float, str]]) -> None:
        def work(db: sqlite3.Connection) -> None:
            db.execute("DELETE FROM open_windows")
            db.executemany(
                "INSERT INTO open_windows VALUES (?,?,?,?,?,?)",
                [(o.account, o.datalogger, o.device, o.topic, end, body) for o, end, body in windows],
            )

        self._run(work)

    def take_open(self) -> list[tuple[Origin, float, str]]:
        """What `save_open` stored, once."""

        def work(db: sqlite3.Connection) -> list[tuple[Origin, float, str]]:
            rows = db.execute("SELECT account, datalogger, device, topic, window_end, body FROM open_windows").fetchall()
            db.execute("DELETE FROM open_windows")
            return [(Origin(*r[:4]), r[4], r[5]) for r in rows]

        return self._run(work)

    def close(self) -> None:
        with self._lock:
            self._db.close()
