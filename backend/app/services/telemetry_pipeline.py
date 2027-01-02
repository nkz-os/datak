"""Telemetry pipeline: persist locally and forward northbound."""

from __future__ import annotations

import asyncio
import contextlib
import math
from datetime import datetime
from typing import Any

import structlog

from app import config
from app.config import get_settings
from app.services.buffer import StoreResult, buffer_queue
from app.services.cloud_sync import cloud_sync
from app.services.orchestrator import orchestrator

logger = structlog.get_logger()

# Readings waiting to be stored locally. Bounded: when the local store is down longer than the
# queue lasts, readings are dropped from it (counted and logged), never from the publication.
LOCAL_QUEUE_MAX = 10_000
# Wait after a failed local save before trying the same reading again (doubles up to the max).
RETRY_MIN_S = 0.5
RETRY_MAX_S = 5.0
# Readings stored per transaction: one commit per reading costs ~3 ms, too slow to catch up
# after the store was unavailable or to empty the queue within a container stop.
STORE_BATCH_MAX = 500
# A small batch waits this long for more readings before its commit: at ~8 readings/s one
# commit per second instead of one per reading, so the write-ahead log grows ~8x less while
# a long reader holds it.
STORE_LINGER_S = 1.0
# On shutdown, how long queued readings may take to be stored: the setting
# ``local_store_stop_drain_s`` (default 6 s, below the 10 s a container stop waits).


class TelemetryPipeline:
    """
    Connects orchestrator values to:
    - Local persistence (InfluxDB via buffer queue)
    - Northbound forwarding (Digital Twin / NKZ via MQTT)

    The two are independent: a reading is queued for local persistence and published at once.
    A local store that is slow, locked or failing never delays the publication; its own writer
    retries each reading, in arrival order, until it is stored.
    """

    def __init__(
        self,
        local_queue_max: int = LOCAL_QUEUE_MAX,
        retry_min_s: float = RETRY_MIN_S,
        retry_max_s: float = RETRY_MAX_S,
        linger_s: float = STORE_LINGER_S,
    ) -> None:
        self._running = False
        self._log = logger.bind(component="telemetry_pipeline")
        self._local: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=local_queue_max)
        self._local_max = local_queue_max
        self._retry_min_s = retry_min_s
        self._retry_max_s = retry_max_s
        self._linger_s = linger_s
        self._writer: asyncio.Task[None] | None = None
        self._in_flight = 0
        self._local_dropped = 0
        self._local_rejected = 0
        self._local_retries = 0

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        for fallback in config.CONFIG_FALLBACKS:
            self._log.warning("Configuration value not valid, default used", **fallback)
        self._start_writer()
        orchestrator.on_processed_value(self._handle_value)
        self._log.info(
            "Telemetry pipeline started", stop_drain_s=get_settings().local_store_stop_drain_s
        )

    async def stop(self) -> None:
        self._running = False
        if self._writer is not None:
            try:
                await asyncio.wait_for(
                    self._local.join(), timeout=get_settings().local_store_stop_drain_s
                )
            except TimeoutError:
                self._log.error("Readings not stored locally at shutdown", pending=self._pending())
            self._writer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._writer
            self._writer = None
        self._log.info("Telemetry pipeline stopped")

    def _pending(self) -> int:
        """Readings not yet stored: queued plus the batch being stored."""
        return self._local.qsize() + self._in_flight

    def stats(self) -> dict[str, int]:
        """Local persistence counters, for the system status."""
        return {
            "local_pending": self._pending(),
            "local_queue_max": self._local_max,
            "local_dropped": self._local_dropped,
            "local_rejected": self._local_rejected,
            "local_retries": self._local_retries,
        }

    # -- local persistence -----------------------------------------------------------

    def _start_writer(self) -> None:
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._write_loop())
            self._writer.add_done_callback(self._writer_ended)

    def _writer_ended(self, task: asyncio.Task[None]) -> None:
        if not self._running:
            return
        error = None if task.cancelled() else task.exception()
        self._log.error(
            "Local store writer stopped unexpectedly; restarted with the next reading",
            error=repr(error) if error else "cancelled",
            pending=self._pending(),
        )

    def _queue_local(self, reading: dict[str, Any]) -> None:
        value = reading["value"]
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            # The local database can never store it (NOT NULL / REAL); published as before.
            self._local_rejected += 1
            self._log.error("Reading not stored locally: not a finite number", sensor_id=reading["sensor_id"])
            return
        if self._running:
            self._start_writer()  # no-op while it is alive
        try:
            self._local.put_nowait(reading)
        except asyncio.QueueFull:
            self._local_dropped += 1
            self._log_drop(reading["sensor_id"])

    def _log_drop(self, sensor_id: int) -> None:
        self._log.error(
            "Local store queue full: reading NOT stored locally",
            sensor_id=sensor_id,
            queue_max=self._local_max,
            dropped_total=self._local_dropped,
        )

    async def _write_loop(self) -> None:
        while True:
            batch = [await self._local.get()]
            if self._linger_s > 0 and self._running and self._local.qsize() < STORE_BATCH_MAX - 1:
                await asyncio.sleep(self._linger_s)
            while len(batch) < STORE_BATCH_MAX and not self._local.empty():
                batch.append(self._local.get_nowait())
            self._in_flight = len(batch)
            try:
                await self._store(batch)
            finally:
                self._in_flight = 0
                for _ in batch:
                    self._local.task_done()

    async def _store(self, batch: list[dict[str, Any]]) -> None:
        """Store a batch, retrying with backoff until it is stored (keeps the order).

        A batch the database refuses for good is stored one reading at a time, so only the
        refused reading is dropped (counted) and the rest are kept.
        """
        delay = self._retry_min_s
        failures = 0
        while True:
            try:
                result = await buffer_queue.add_many(batch)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                result = StoreResult.RETRY
                self._log.error("Local save raised", error_type=type(exc).__name__, error=str(exc))
            if result is StoreResult.REJECTED:
                if len(batch) > 1:
                    for reading in batch:
                        await self._store([reading])
                    return
                self._local_rejected += 1
                self._log.error(
                    "Reading refused by the local database: dropped locally",
                    sensor_id=batch[0]["sensor_id"], rejected_total=self._local_rejected,
                )
                return
            if result is StoreResult.STORED:
                if failures:
                    self._log.warning(
                        "Local save recovered", readings=len(batch), retries=failures,
                        pending=self._local.qsize(),
                    )
                return
            failures += 1
            self._local_retries += 1
            if failures == 1:
                self._log.error(
                    "Local save failed, retrying", readings=len(batch),
                    pending=self._local.qsize(),
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._retry_max_s)

    async def _handle_value(
        self,
        sensor_id: int,
        raw_value: float,
        value: float,
        timestamp: datetime,
        register_ctx: dict[str, Any] | None = None,
    ) -> None:
        if not self._running:
            return

        driver = orchestrator._drivers.get(sensor_id)
        sensor_name = driver.sensor_name if driver else f"sensor_{sensor_id}"

        register_id = register_ctx.get("register_id") if register_ctx else None
        register_name = register_ctx.get("name") if register_ctx else None

        # 1) Persist locally (InfluxDB or buffer), by the writer task: never waited on here
        self._queue_local(
            {
                "sensor_id": sensor_id,
                "sensor_name": sensor_name,
                "value": value,
                "raw_value": raw_value,
                "timestamp": timestamp,
                "register_id": register_id,
                "register_name": register_name,
            }
        )

        # 2) Forward northbound (best-effort)
        output_uid = (
            register_ctx.get("output_uid")
            if register_ctx
            else orchestrator.get_value_output_uid(sensor_id)
        )
        ok = await cloud_sync.send_reading(
            sensor_id=sensor_id,
            sensor_name=sensor_name,
            value=value,
            timestamp=timestamp,
            attribute=register_ctx.get("twin_attribute") if register_ctx else None,
            entity_id=orchestrator.get_twin_entity_id(sensor_id),
            output_uid=output_uid,
        )
        if not ok:
            self._log.debug("Northbound publish skipped/failed", sensor_id=sensor_id, sensor_name=sensor_name)


telemetry_pipeline = TelemetryPipeline()

