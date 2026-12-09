"""Cloud synchronization and Digital Twin integration via MQTT.

Northbound FIWARE IoT Agent JSON integration: collects local sensor
readings and publishes them to a remote MQTT broker using the standard
FIWARE topic format (/<apikey>/<device_id>/attrs).
"""

import asyncio
import contextlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import aiomqtt
import structlog

from app.config import get_settings
from app.core.sdm import get_sdm_attribute as _get_sdm_attribute
from app.db.session import async_session_factory
from app.models.sensor import Sensor
from app.services.link_store import LinkState, LinkStore, MqttTarget, effective_mqtt
from app.services.northbound_window import WindowAggregator
from app.services.platform_routing import get_engine

logger = structlog.get_logger()
settings = get_settings()

# Maximum reconnect backoff in seconds (caps exponential growth)
_MAX_BACKOFF = 60
_BASE_BACKOFF = 5
# Seconds a window stays open past its end, so readings polled right at the
# boundary still land in it.
_WINDOW_GRACE_S = 3.0


@dataclass(frozen=True)
class Route:
    """Where a reading goes and what is sent for it."""

    topic: str
    key: str
    statistics: dict[str, str] = field(default_factory=dict)  # empty = legacy single value
    window_s: int | None = None  # per-Device window; None = gateway-wide interval
    external_id: str | None = None  # set only for routes from a platform document


def _iso_utc(ts: datetime) -> str:
    ts = ts if ts.tzinfo else ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class CloudSync:
    """
    Northbound service for Digital Twin integration via MQTT.

    Thread-safety: all public methods are coroutine-safe. Reconnection
    is serialized via an asyncio.Lock to prevent concurrent stop/start
    races when multiple publish errors arrive simultaneously.
    """

    def __init__(self) -> None:
        self._log = logger.bind(component="cloud_sync")
        self._client: aiomqtt.Client | None = None
        self._connected = False
        self._reconnecting = False
        self._reconnect_lock = asyncio.Lock()
        # Serialises restart(): two overlapping stop/start pairs could leak a client.
        self._lifecycle_lock = asyncio.Lock()
        self._reconnect_attempts = 0
        self._reconnect_task: asyncio.Task[None] | None = None
        self._skip_logged: set[tuple[str, ...]] = set()
        # topic -> externalId, filled only by routes from a platform document, so log lines
        # never carry such a topic (it embeds the apikey). Empty for an unpaired logger.
        self._external_by_topic: dict[str, str] = {}
        self._window: WindowAggregator | None = None
        self._flush_task: asyncio.Task[None] | None = None
        # Platform link: read once by start(), or told by set_link() when it changes.
        self._link: LinkState | None = None
        self._link_loaded = False

    def set_link(self, link: LinkState | None) -> None:
        """Tell the publisher the current link state (None = unpaired).

        Takes effect for readings from now on and for the next (re)connection; it does
        not reconnect by itself.
        """
        old = self._link
        key_gone = old is not None and (link is None or link.apikey != old.apikey)
        if key_gone and self._window is not None and self._external_by_topic:
            # Windows still open on the old document topics must not outlive their link: they
            # would be logged with the apikey or sent to the wrong broker. gateway.yaml windows
            # are other topics and stay. Only the count is logged.
            dropped = self._window.discard_topics(self._external_by_topic)
            if dropped:
                self._log.info("Open platform windows dropped", count=dropped)
        self._link = link
        self._link_loaded = True
        if link is None or (old is not None and link.apikey != old.apikey):
            # Back to gateway.yaml (or a new key): its log lines name topics again, as before the link.
            self._external_by_topic.clear()

    @property
    def has_link(self) -> bool:
        """True while the logger is paired (the publisher follows the platform broker)."""
        return self._link is not None

    def _load_link_once(self) -> None:
        if self._link_loaded:
            return
        self._link_loaded = True
        try:
            self._link = LinkStore(settings.data_dir).load_link()
        except RuntimeError as e:
            # Message carries the exception type only, never file content.
            self._log.error("Platform link unreadable; running unpaired", error=str(e))
            self._link = None

    def _target(self) -> MqttTarget:
        """Connection target, enabled flag and timestamp flag. No I/O."""
        return effective_mqtt(settings, self._link)

    @property
    def is_healthy(self) -> bool:
        """Expose connection health for /health or metrics endpoints."""
        return self._connected and self._client is not None

    async def start(self) -> None:
        """Connect to the remote MQTT broker."""
        self._load_link_once()
        target = self._target()
        if not target.enabled:
            self._log.info("Digital Twin integration disabled")
            return

        if not target.host:
            self._log.warning("Digital Twin enabled but no host configured")
            return

        try:
            tls_context = None
            if target.tls:
                import ssl
                tls_context = ssl.create_default_context()

            self._client = aiomqtt.Client(
                hostname=target.host,
                port=target.port,
                username=target.username,
                password=target.password,
                transport="tcp",
                timeout=10,
                tls_context=tls_context,
            )

            await self._client.__aenter__()
            self._connected = True
            self._reconnect_attempts = 0

            self._log.info(
                "Cloud sync connected",
                host=target.host,
                port=target.port,
                tls=bool(tls_context),
            )

        except Exception as e:
            self._log.error("Failed to connect to Digital Twin MQTT", error=str(e))
            self._connected = False

    async def restart(self) -> None:
        """Stop then start, one restart at a time (settings, pairing and reconnect use this)."""
        async with self._lifecycle_lock:
            await self.stop()
            await self.start()

    async def stop(self) -> None:
        """Disconnect from the remote MQTT broker."""
        self._connected = False
        if self._client:
            with contextlib.suppress(Exception):
                await self._client.__aexit__(None, None, None)
            self._client = None

    async def send_reading(
        self,
        sensor_id: int,  # noqa: ARG002
        sensor_name: str,
        value: float,
        timestamp: datetime,
        entity_id: str | None = None,
        attribute: str | None = None,
        output_uid: str | None = None,
    ) -> bool:
        """
        Publish a sensor reading to the Digital Twin via MQTT.

        With ``publish_interval_s`` > 0 the reading is added to its window and
        published later with the rest of its Device (see northbound_window);
        True then means "accounted", not "sent".

        Returns False (without blocking) if the client is disconnected
        or reconnecting — the reconnect loop will restore service.
        """
        target = self._target()
        if not target.enabled:
            return False

        final_attr = attribute or _get_sdm_attribute(sensor_name)
        engine = get_engine()
        if self._link is not None and engine is not None and engine.has_document:
            # Only a paired logger takes this path. An applied platform document decides everything; no guessing for outputs it lacks.
            publication = engine.route_for(output_uid) if output_uid else None
            if publication is None:
                self._skip_once(
                    ("unrouted", output_uid or ""),
                    "Reading skipped: output not in routing document",
                    sensor_name=sensor_name,
                    output_uid=output_uid,
                )
                return False
            doc_route = Route(
                publication.topic, publication.key, dict(publication.statistics),
                publication.window_s, publication.external_id,
            )
            if doc_route.external_id:
                self._external_by_topic[doc_route.topic] = doc_route.external_id
            route: Route | None = doc_route
        else:
            route = self._resolve_route(sensor_name, entity_id, final_attr)
        if route is None:
            return False

        interval = route.window_s or settings.digital_twin_publish_interval_s
        # Windows keep accumulating while disconnected; what cannot be sent at
        # the window end is dropped there (raw readings stay local).
        if interval <= 0 and (not self._connected or self._client is None):
            return False

        if interval > 0:
            self._ensure_window()
            assert self._window is not None
            return self._window.add(
                route.topic, route.key, value, timestamp, attribute=final_attr,
                interval_s=interval, outputs=route.statistics or None,
            )

        topic, key = route.topic, route.key
        body: dict[str, Any] = {key: value}
        if target.send_timestamp:
            body["TimeInstant"] = _iso_utc(timestamp)
        ok = await self._publish(topic, body)
        if ok:
            self._log.debug("Twin update", attr=final_attr, val=value, origin=sensor_name)
        return ok

    async def _publish(self, topic: str, body: dict[str, Any]) -> bool:
        if not self._connected or self._client is None:
            return False
        try:
            await self._client.publish(topic, json.dumps(body))
            return True
        except Exception as e:
            self._log.error("Cloud publish error", error=str(e))
            self._trigger_reconnect()
            return False

    def _ensure_window(self) -> None:
        if self._window is None:
            self._window = WindowAggregator(
                settings.digital_twin_publish_interval_s,
                settings.digital_twin_last_value_attributes,
            )
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush_loop())

    async def flush_closed(self, now: datetime | None = None) -> int:
        """Publish every closed window. Returns how many messages were sent."""
        if self._window is None:
            return 0
        now = now or datetime.now(UTC)
        sent = 0
        send_timestamp = self._target().send_timestamp
        for window in self._window.pop_closed(now, grace_s=_WINDOW_GRACE_S):
            body: dict[str, Any] = dict(window.values)
            if send_timestamp:
                body["TimeInstant"] = _iso_utc(window.end)
            if await self._publish(window.topic, body):
                sent += 1
                self._log.debug("Twin window", **self._where(window.topic), end=body.get("TimeInstant"),
                                keys=len(window.values))
            else:
                self._log.warning("Twin window not sent", **self._where(window.topic),
                                  window_end=_iso_utc(window.end), keys=len(window.values))
        if self._window.late_dropped:
            self._log.warning("Late readings dropped", count=self._window.late_dropped)
            self._window.late_dropped = 0
        return sent

    def _where(self, topic: str) -> dict[str, str]:
        """Log field naming a route: externalId for a document route, else the topic as before."""
        external_id = self._external_by_topic.get(topic)
        return {"external_id": external_id} if external_id else {"topic": topic}

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                await self.flush_closed()
            except Exception as e:  # never let the loop die silently
                self._log.exception("Window flush failed", error=str(e))

    async def close(self) -> None:
        """Shutdown: stop the window flusher (open windows are dropped) and disconnect."""
        if self._flush_task is not None:
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
            self._flush_task = None
        if self._window is not None:
            dropped = self._window.discard_open()
            if dropped:
                self._log.info("Open windows dropped at shutdown", count=dropped)
        await self.stop()

    def _resolve_route(
        self, sensor_name: str, entity_id: str | None, attribute: str
    ) -> Route | None:
        """Return the Route for a reading, or None if it must not be sent.

        Without a configured device list the legacy single topic is used with the
        attribute as key. With a device list, the broker ACL only accepts the
        listed topics, so anything else is skipped (and logged once).
        """
        devices = settings.digital_twin_devices
        if not devices:
            topic = settings.digital_twin_topic
            return Route(topic, attribute) if topic else None

        if not entity_id:
            topic = settings.digital_twin_topic
            if topic:
                return Route(topic, attribute)
            self._skip_once(
                ("none", sensor_name),
                "Sensor skipped: no platform device assigned",
                sensor_name=sensor_name,
            )
            return None

        # twin_entity_id may be the externalId or a Device URN ending in it.
        external_id = entity_id.rsplit(":", 1)[-1]
        device = next((d for d in devices if d.externalId == external_id), None)
        if device is None:
            self._skip_once(
                ("dev", entity_id),
                "Sensor skipped: not a platform device",
                sensor_name=sensor_name,
                twin_entity_id=entity_id,
            )
            return None

        measurement = next(
            (m for m in device.measurements if m.sdmAttribute == attribute), None
        )
        if measurement is None:
            measurement = next((m for m in device.measurements if m.key == attribute), None)
        if measurement is None:
            self._skip_once(
                ("attr", device.externalId, attribute),
                "Reading skipped: device has no such measurement",
                sensor_name=sensor_name,
                twin_entity_id=entity_id,
                attribute=attribute,
            )
            return None
        return Route(
            device.topic, measurement.key, dict(measurement.statistics), device.windowSeconds
        )

    def _skip_once(self, token: tuple[str, ...], event: str, **ctx: Any) -> None:
        """Log a skipped reading once per cause, not once per reading."""
        if token in self._skip_logged:
            return
        self._skip_logged.add(token)
        self._log.warning(event, **ctx)

    def retry_if_down(self) -> None:
        """Start the reconnect loop when the target is enabled and not connected.

        Used by the platform link after it restarts the publisher; the unpaired boot path
        never calls it (a failed boot connect is not retried, as before the link).
        """
        target = self._target()
        if target.enabled and target.host and not self.is_healthy:
            self._trigger_reconnect()

    def _trigger_reconnect(self) -> None:
        """Schedule a reconnection attempt if one isn't already running."""
        if not self._reconnecting:
            task = asyncio.create_task(self._reconnect_loop())
            # Store reference to prevent GC
            self._reconnect_task = task


    async def _reconnect_loop(self) -> None:
        """
        Single serialized reconnection loop with capped exponential backoff.

        Retries indefinitely — an edge gateway must recover autonomously.
        The lock guarantees only one reconnect loop runs at a time.
        """
        async with self._reconnect_lock:
            if self._reconnecting:
                return  # another coroutine already handling it
            self._reconnecting = True

        try:
            while True:
                self._reconnect_attempts += 1
                delay = min(_BASE_BACKOFF * (2 ** (self._reconnect_attempts - 1)), _MAX_BACKOFF)

                self._log.info(
                    "Reconnect scheduled",
                    attempt=self._reconnect_attempts,
                    delay_s=delay,
                )
                await asyncio.sleep(delay)

                target = self._target()
                if not target.enabled or not target.host:
                    # Switched off or unpaired to a disabled yaml meanwhile: nothing to restore.
                    self._log.info("Reconnect abandoned: publisher disabled or no host")
                    break

                await self.restart()

                if self._connected:
                    self._log.info(
                        "Reconnected successfully",
                        attempt=self._reconnect_attempts,
                    )
                    break
        finally:
            self._reconnecting = False

    async def generate_device_profile(self) -> dict[str, Any]:
        """Generate a device profile JSON for the Nekazari SDM Integration.

        One mapping per published attribute. Multi-register sensors emit one
        mapping per register (``incoming_key`` = the SDM attribute DaTaK actually
        publishes over MQTT); single-register sensors keep one mapping from the
        sensor name. Identity mapping: ``incoming_key`` == ``target_attribute``.
        """
        try:
            async with async_session_factory() as session:
                from sqlalchemy import select
                from sqlalchemy.orm import selectinload

                result = await session.execute(
                    select(Sensor)
                    .options(selectinload(Sensor.registers))
                    .where(Sensor.is_active == True)  # noqa: E712
                    .where(Sensor.deleted_at == None)  # noqa: E711
                )
                sensors = list(result.scalars().all())

            mappings: list[dict[str, Any]] = []
            profile: dict[str, Any] = {
                "name": settings.gateway_name or "DaTaK Gateway",
                "description": "Auto-generated profile from DaTaK Gateway sensors",
                "sdm_entity_type": settings.digital_twin_entity_type or "Device",
                "mappings": mappings,
            }

            seen: set[str] = set()
            for sensor in sensors:
                if sensor.registers:
                    # Multi-register: one mapping per register.
                    sdm_attrs = [
                        reg.twin_attribute or _get_sdm_attribute(reg.name)
                        for reg in sensor.registers
                    ]
                else:
                    # Single-register (legacy): one mapping from the sensor name.
                    sdm_attrs = [sensor.twin_attribute or _get_sdm_attribute(sensor.name)]

                for sdm_attr in sdm_attrs:
                    if sdm_attr in seen:
                        continue
                    seen.add(sdm_attr)
                    mappings.append({
                        "incoming_key": sdm_attr,
                        "target_attribute": sdm_attr,
                        "type": "Number",
                        "transformation": "val",
                    })

            return profile

        except Exception as e:
            self._log.exception("Profile generation failed", error=str(e))
            return {"error": str(e)}


# Global instance
cloud_sync = CloudSync()
