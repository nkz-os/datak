"""Cloud synchronization and Digital Twin integration via MQTT.

Northbound FIWARE IoT Agent JSON integration: collects local sensor
readings and publishes them to a remote MQTT broker using the standard
FIWARE topic format (/<apikey>/<device_id>/attrs).

Delivery of windows (publish_interval_s > 0, with timestamps): every closed window goes
to the queue on disk (services/outbox.py) and leaves it when the broker confirms it
(QoS 1, one message at a time, oldest first). Oldest first because the platform keeps the
last message to arrive as the current value: while a queue drains, "now" on the platform
is late, but it never goes back in time. The rate limit is there because what is behind the
broker loses messages sent in a burst.

A broker that confirms a message nobody is subscribed to has dropped it (the platform's
agent is down, or comes back later than the broker). With MQTT 5 it says so: the window
stays in the queue, its topic waits, and the others go on. Not covered: an agent that is
subscribed and loses the message itself, or another subscriber to the same topic.

Readings published one by one (no window) are sent once and not kept, and neither are
windows without a timestamp: sent late, they would be dated on arrival.
"""

import asyncio
import contextlib
import hashlib
import json
import random
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiomqtt
import structlog

from app.config import get_settings
from app.core.platform_wire import is_other_destination, topic_for
from app.core.sdm import get_sdm_attribute as _get_sdm_attribute
from app.db.session import async_session_factory
from app.models.sensor import Sensor
from app.services.confirmed_client import UNSUPPORTED_PROTOCOL, ConfirmedClient, NotReceivedError
from app.services.held_topics import HeldTopics
from app.services.link_store import LinkState, LinkStore, MqttTarget, effective_mqtt
from app.services.northbound_window import ClosedWindow, WindowAggregator
from app.services.outbox import Origin, Outbox, QueuedWindow
from app.services.platform_routing import get_engine

logger = structlog.get_logger()
settings = get_settings()

# Maximum reconnect backoff in seconds (caps exponential growth)
_MAX_BACKOFF = 60
_BASE_BACKOFF = 5
_FIRST_RETRY_S = 1.0  # a kicked client is normally welcome at once
_KEEPALIVE_S = 15  # a connection that died silently is noticed in about this long
_CONFIRM_TIMEOUT_S = 10.0
_TICK_S = 1.0  # the send rate is per tick
# Failures of one message, on a connection that answered just before, until it is set aside.
_MAX_FAILURES = 3
_MAX_ASIDE_RUN = 3
# While messages are kept because nobody receives them, the log repeats it this often.
_REMIND_HELD_S = 3600.0
_REFUSED = 0x80  # from here on, the reason of a confirmation is an error; below, nobody subscribed
# The queue is said to grow when its oldest message got older over this long, connected.
_GROWTH_WINDOW_S = 300.0
_GROWTH_SAMPLE_S = 30.0
_OUTBOX_FILENAME = "outbox.db"
# Seconds a window stays open past its end, so readings polled right at the
# boundary still land in it.
_WINDOW_GRACE_S = 3.0


_wall = time.time
_mono = time.monotonic


def _iso(epoch: float | None) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, UTC).isoformat()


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
    is serialized (one task, one lifecycle lock) to prevent concurrent stop/start
    races when multiple publish errors arrive simultaneously.
    """

    def __init__(self) -> None:
        self._log = logger.bind(component="cloud_sync")
        self._client: ConfirmedClient | None = None
        self._connected = False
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
        # The link file exists but cannot be read. Nobody unpaired the logger, so what waits for
        # the platform is kept (not sent, not dropped) until it is repaired, paired or unpaired.
        self._link_unreadable = False
        self._kept_open: list[tuple[Origin, float, str]] = []
        self._outbox: Outbox | None = None
        self._open_restored = False
        self._unstored: list[tuple[Origin, float, str]] = []  # closed windows not yet on disk
        self._storing: asyncio.Future[None] | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._lost = asyncio.Event()  # set when the current connection is gone
        # Messages set aside since the last one that arrived. Too many in a row means it is the
        # connection after all, and they go back.
        self._aside_run: list[int] = []
        # The message at the head of the queue that failed last: (row id, failures that count).
        self._suspect: tuple[int, int] | None = None
        self._held = HeldTopics()
        self._held_reminded: float | None = None
        self._sendable_end: float | None = None  # oldest window of the topics that are not held
        self._round: set[str] = set()  # topics that had their turn
        self._growth: list[tuple[float, float]] = []  # (monotonic, age of the oldest message)
        self._growing = False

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
            # are other topics and stay. The count and the span of their window ends are logged
            # (never the topic), so that span can be asked of the importer.
            ends = [end for topic, end, _ in self._window.dump_open() if topic in self._external_by_topic]
            dropped = self._window.discard_topics(self._external_by_topic)
            if dropped:
                self._log.info(
                    "Open platform windows dropped",
                    count=dropped,
                    first_window_end=_iso(min(ends)),
                    last_window_end=_iso(max(ends)),
                )
        self._link = link
        self._drop_windows_of_other_destination()
        self._link_loaded = True
        self._link_unreadable = False
        if link is None:
            self._kept_open.clear()
        if link is None or (old is not None and link.apikey != old.apikey):
            # Back to gateway.yaml (or a new key): its log lines name topics again, as before the link.
            self._external_by_topic.clear()

    def _is_other_destination(self, yaml_topic: str) -> bool:
        """A gateway.yaml route of another tenant than the current link (a move)."""
        link = self._link
        return link is not None and is_other_destination(
            yaml_topic, settings.digital_twin_username, link.apikey, link.mqtt_username
        )

    def _drop_windows_of_other_destination(self) -> None:
        """After a move, the old tenant's open gateway.yaml windows go nowhere: drop them.

        The log says how many and the span of their window ends (never the topic, it holds
        the apikey), so that span can be asked of the importer. The readings themselves stay
        in the local database.
        """
        if self._window is None or self._link is None:
            return
        doomed = [
            (topic, end)
            for topic, end, _ in self._window.dump_open()
            if topic not in self._external_by_topic and self._is_other_destination(topic)
        ]
        if not doomed:
            return
        dropped = self._window.discard_topics({topic for topic, _ in doomed})
        ends = [end for _, end in doomed]
        self._log.warning(
            "Open gateway.yaml windows of another destination dropped",
            count=dropped,
            first_window_end=_iso(min(ends)),
            last_window_end=_iso(max(ends)),
        )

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
            self._link_unreadable = True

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
        await self._resume_stored()

        if not target.host:
            self._log.warning("Digital Twin enabled but no host configured")
            return

        try:
            tls_context = None
            if target.tls:
                import ssl
                tls_context = ssl.create_default_context()

            try:
                self._client = await self._connect(target, tls_context, aiomqtt.ProtocolVersion.V5)
            except aiomqtt.exceptions.MqttConnectError as e:
                if e.rc != UNSUPPORTED_PROTOCOL:
                    raise
                self._log.warning("The broker does not speak MQTT 5: it cannot tell when nobody receives the data")
                self._client = await self._connect(target, tls_context, aiomqtt.ProtocolVersion.V311)
            self._held.retry_all()
            self._lost = asyncio.Event()
            self._connected = True
            self._watch_task = asyncio.create_task(self._watch_connection(self._client))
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
            self._client = None
            self._trigger_reconnect()

    async def _connect(
        self, target: MqttTarget, tls_context: Any, protocol: aiomqtt.ProtocolVersion
    ) -> ConfirmedClient:
        client = ConfirmedClient(
            hostname=target.host,
            port=target.port,
            username=target.username,
            password=target.password,
            protocol=protocol,
            transport="tcp",
            timeout=10,
            keepalive=_KEEPALIVE_S,
            tls_context=tls_context,
        )
        await client.__aenter__()
        return client

    async def restart(self) -> None:
        """Stop then start, one restart at a time (settings, pairing and reconnect use this)."""
        async with self._lifecycle_lock:
            await self.stop()
            await self.start()

    async def stop(self) -> None:
        """Disconnect from the remote MQTT broker."""
        self._connected = False
        self._lost.set()
        if self._watch_task is not None:
            self._watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watch_task
            self._watch_task = None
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
        True then means "accounted", not "sent". Windows accumulate, and are
        queued when they close, with or without a connection.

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
            if route is not None and self._is_other_destination(route.topic):
                # Moved to another tenant (PND-686): the old tenant's gateway.yaml route is not
                # sent with the new link, to no tenant. The reading stays in the local database.
                assert self._link is not None
                self._skip_once(
                    ("other_destination", self._link.datalogger_id, sensor_name, final_attr),
                    "Reading skipped: gateway.yaml route of another destination",
                    sensor_name=sensor_name,
                    attribute=final_attr,
                )
                return False
        if route is None:
            return False

        interval = route.window_s or settings.digital_twin_publish_interval_s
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
        """Store every closed window and send what the rate allows. Returns how many were sent."""
        sent = 0
        if self._window is not None:
            now = now or datetime.now(UTC)
            closed = self._window.pop_closed(now, grace_s=_WINDOW_GRACE_S)
            if self._target().send_timestamp:
                await self._store(closed)
            else:
                sent = await self._send_unstored(closed)
            if self._window.late_dropped:
                self._log.warning("Late readings dropped", count=self._window.late_dropped)
                self._window.late_dropped = 0
        return sent + await self._send_queued()

    async def _send_unstored(self, closed: list[ClosedWindow]) -> int:
        """Windows without a timestamp: now or never."""
        sent = 0
        for window in closed:
            if await self._publish(window.topic, dict(window.values)):
                sent += 1
                self._log.debug("Twin window", **self._where(window.topic), end=None, keys=len(window.values))
            else:
                self._log.warning("Twin window not sent", **self._where(window.topic),
                                  window_end=_iso_utc(window.end), keys=len(window.values))
        return sent

    # -- the queue on disk -----------------------------------------------------------

    def _outbox_open(self) -> Outbox:
        if self._outbox is None:
            self._outbox = Outbox(
                Path(settings.data_dir) / _OUTBOX_FILENAME,
                max_days=settings.digital_twin_outbox_max_days,
                max_bytes=settings.digital_twin_outbox_max_mb * 1024 * 1024,
            )
        return self._outbox

    def _account(self) -> str:
        """Fingerprint of the broker account windows are meant for."""
        target = self._target()
        return hashlib.sha256(f"{target.host}|{target.port}|{target.username}".encode()).hexdigest()[:16]

    def _origin(self, topic: str) -> Origin:
        device = self._external_by_topic.get(topic)
        if device is not None and self._link is not None:
            return Origin(self._account(), self._link.datalogger_id, device, None)
        return Origin(self._account(), None, None, topic)

    def _topic_of(self, origin: Origin) -> str | None:
        """The topic to send it on; None when it belongs to another account or datalogger."""
        if origin.account != self._account():
            return None
        if origin.device is None:
            return origin.topic
        if self._link is None or origin.datalogger != self._link.datalogger_id:
            return None
        return topic_for(self._link.apikey, origin.device)

    async def _store(self, closed: list[ClosedWindow]) -> None:
        self._unstored += [
            (self._origin(w.topic), w.end.timestamp(),
             json.dumps({**w.values, "TimeInstant": _iso_utc(w.end)}))
            for w in closed
        ]
        if not self._unstored:
            return
        rows = list(self._unstored)
        # Out of the aggregator and not yet on disk: a cancelled flusher must not lose them.
        self._storing = asyncio.ensure_future(asyncio.to_thread(self._outbox_open().put, rows))
        await asyncio.shield(self._storing)
        del self._unstored[: len(rows)]  # on failure they stay, for the next round
        if not self._connected:
            self._log.warning("Twin windows queued: not connected", count=len(rows))

    async def _send_queued(self) -> int:
        """Send what the rate allows, the oldest first, in turns. Returns how many were received.

        In turns: a topic with a long backlog does not delay those that are up to date.
        """
        if self._outbox is None:
            return 0
        box, sent, tried = self._outbox, 0, 0
        account = self._account() if self._link_unreadable else None
        topics: set[str] = set()
        while tried < settings.digital_twin_outbox_rate and self._connected and self._client is not None:
            now = _mono()
            row = await asyncio.to_thread(
                box.head, account, self._origins_of(self._held.waiting(now) | self._round))
            if row is None and self._round:
                self._round.clear()  # everyone had a turn
                continue
            if row is None:
                if account is None:
                    self._held.forget_due(now)
                break
            topic = self._topic_of(row.origin)
            if topic is None:
                if self._link_unreadable:
                    break
                link = self._link
                dropped = await asyncio.to_thread(
                    box.discard_other_origins, self._account(), link.datalogger_id if link else None
                )
                self._log.warning(
                    "Queued windows of another link dropped",
                    count=dropped.count,
                    first_window_end=_iso(dropped.first_window_end),
                    last_window_end=_iso(dropped.last_window_end),
                )
                continue
            if topic in topics:
                break  # at most one message per Device per tick, so they cannot overtake each other
            tried += 1
            try:
                if not await self._deliver(box, row, topic):
                    break
            except NotReceivedError as e:
                refused = e.code >= _REFUSED
                if self._held.hold(topic, refused, _mono(), _wall()):
                    self._log.warning("Windows kept: the broker does not let this account publish them" if refused
                                      else "Windows kept: the broker has no subscriber for their topic",
                                      **self._where(topic, row.origin.device), error=str(e))
                continue
            self._round.add(topic)
            topics.add(topic)
            sent += 1
        if self._held:
            first = await asyncio.to_thread(box.head, account, self._origins_of(self._held.topics()))
            self._sendable_end = first.window_end if first else None
        return sent

    def _origins_of(self, topics: set[str]) -> set[Origin]:
        """By topic, not by origin: gateway.yaml and a platform document can lead to the same one."""
        if not topics or self._outbox is None:
            return set()
        return {o for o in self._outbox.origins if self._topic_of(o) in topics}

    async def _deliver(self, box: Outbox, row: QueuedWindow, topic: str) -> bool:
        """Send one queued window; delete it once confirmed. Raise NotReceivedError if nobody has it."""
        client = self._client
        if client is None:  # a restart in the meantime
            return False
        suspect = self._suspect is not None and self._suspect[0] == row.id
        try:
            if suspect:
                # It failed before. Is it the message or the connection? Ask for an answer first.
                await self._unless_lost(client.unsubscribe("datak/alive", timeout=_CONFIRM_TIMEOUT_S))
        except Exception as e:
            self._connection_failed(client, e)
            return False
        try:
            await self._unless_lost(client.publish(topic, row.body, qos=1, timeout=_CONFIRM_TIMEOUT_S))
        except NotReceivedError:  # this message works; whether others do, only one received tells
            if suspect:
                self._suspect = None
            raise
        except ValueError as e:  # the MQTT library itself refuses the message
            await self._put_aside(box, row, topic, str(e))
            return False
        except Exception as e:
            if client is self._client:  # not a restart of ours in the middle
                failures = self._suspect[1] + 1 if suspect and self._suspect is not None else 0
                self._suspect = (row.id, failures)
                if failures >= _MAX_FAILURES:
                    await self._put_aside(box, row, topic, str(e))
            self._connection_failed(client, e)
            return False
        if suspect:  # another one that arrives proves nothing about it
            self._suspect = None
        self._aside_run.clear()
        await asyncio.to_thread(box.delete, row.id)
        self._log.debug("Twin window", **self._where(topic, row.origin.device), end=row.window_end)
        if (held := self._held.release(topic)) is not None:
            self._log.info("Windows received again", **self._where(topic, row.origin.device),
                           after_s=round(_wall() - held.since))
            self._growth = []  # what was held counts again: start measuring anew
        return True

    async def _put_aside(self, box: Outbox, row: QueuedWindow, topic: str, error: str) -> None:
        self._suspect = None
        self._round.add(topic)  # its next one may be as bad: first the others
        self._aside_run.append(row.id)
        if len(self._aside_run) >= _MAX_ASIDE_RUN:
            await asyncio.to_thread(box.set_aside, self._aside_run, False)
            self._log.error("No message gets through: the connection is at fault, not the messages",
                            put_back=len(self._aside_run), error=error)
            self._aside_run = []
            return
        await asyncio.to_thread(box.set_aside, [row.id])
        self._log.error("Window set aside: the broker never accepts it", device=row.origin.device,
                        window_end=row.window_end, size=len(row.body), error=error)

    async def _unless_lost(self, call: Any) -> None:
        """Await `call`, giving up as soon as the connection is lost."""
        work = asyncio.ensure_future(call)
        lost = asyncio.ensure_future(self._lost.wait())
        try:
            await asyncio.wait({work, lost}, return_when=asyncio.FIRST_COMPLETED)
            if not work.done():
                raise aiomqtt.MqttError("Connection lost")
            await work
        finally:
            lost.cancel()
            if not work.done():
                work.cancel()

    def _connection_failed(self, client: aiomqtt.Client, error: Exception) -> None:
        if client is not self._client:
            return  # an old connection: whoever replaced it is already at work
        if self._connected:
            self._log.error("Cloud connection lost", error=str(error))
        self._connected = False
        self._lost.set()
        self._trigger_reconnect()

    async def _watch_connection(self, client: aiomqtt.Client) -> None:
        """Notice a lost connection at once, not at the next publication."""
        try:
            async for _ in client.messages:
                pass
        except aiomqtt.MqttError as e:
            self._connection_failed(client, e)

    async def _resume_stored(self) -> None:
        """Once per process: take up the windows left by the previous run."""
        if self._open_restored:
            return
        self._open_restored = True
        box = await asyncio.to_thread(self._outbox_open)
        dropped: list[float] = []
        for origin, end, body in await asyncio.to_thread(box.take_open):
            topic = self._topic_of(origin)
            if topic is None and self._link_unreadable:
                self._kept_open.append((origin, end, body))
                continue
            if topic is None:
                dropped.append(end)
                continue
            if origin.device is not None:
                self._external_by_topic[topic] = origin.device
            self._ensure_window()
            assert self._window is not None
            self._window.restore_open(topic, end, json.loads(body))
        if dropped:
            # How many and their span (never the topic), so that span can be asked of the importer.
            self._log.warning(
                "Open windows of another link dropped",
                count=len(dropped),
                first_window_end=_iso(min(dropped)),
                last_window_end=_iso(max(dropped)),
            )
        if self._kept_open:
            await asyncio.to_thread(box.save_open, self._kept_open)
        queued = box.snapshot.queued
        if queued:
            self._log.info("Windows queued from before the start", count=queued)
            self._ensure_window()  # its loop also sends the queue

    async def _store_open(self) -> None:
        """Ordered stop: keep the windows still open for the next start."""
        if self._window is None or not self._target().send_timestamp:
            return
        rows = [(self._origin(topic), end, json.dumps(series)) for topic, end, series in self._window.dump_open()]
        if rows:
            await asyncio.to_thread(self._outbox_open().save_open, self._kept_open + rows)

    def _watch_growth(self, now: float) -> None:
        """Alarm when the oldest message keeps getting older although there is a connection."""
        if self._outbox is None or not self._connected or self._link_unreadable:
            self._growth, self._growing = [], False
            return
        if self._growth and now - self._growth[-1][0] < _GROWTH_SAMPLE_S:
            return
        # What nobody receives has its own report; here, only what could be sent.
        oldest = self._sendable_end if self._held else self._outbox.snapshot.oldest_end
        self._growth.append((now, _wall() - oldest if oldest is not None else 0.0))
        while len(self._growth) > 1 and now - self._growth[1][0] >= _GROWTH_WINDOW_S:
            self._growth.pop(0)
        since, age = self._growth[0]
        growing = now - since >= _GROWTH_WINDOW_S and self._growth[-1][1] > age + _GROWTH_SAMPLE_S
        if growing and not self._growing:
            self._log.error("The queue grows while connected: more messages than the send rate allows",
                            rate=settings.digital_twin_outbox_rate)
        self._growing = growing

    def _remind_held(self, now: float) -> None:
        """Say it again now and then, so a queue that waits is not taken for one that is stuck."""
        if not self._held or self._outbox is None:
            self._held_reminded = None
            return
        if not self._connected:
            return
        if self._held_reminded is None:  # said when it began
            self._held_reminded = now
        if now - self._held_reminded < _REMIND_HELD_S:
            return
        self._held_reminded = now
        self._log.warning("Windows still kept: the broker has no subscriber, or no permission, for their topics",
                          no_subscriber=len(self._held.since(refused=False)),
                          no_permission=len(self._held.since(refused=True)),
                          queued=self._outbox.snapshot.queued)

    def queue_status(self) -> dict[str, Any]:
        """What waits to reach the platform, for the status page."""
        if self._outbox is None:
            return {"queued": 0, "oldest_at": None, "undeliverable": 0, "dropped": 0,
                    "growing": False, "disk_error": False, "unheard": 0, "unheard_since": None, "refused": 0}
        stats = self._outbox.snapshot
        # Without a connection nobody knows whether somebody receives them.
        unheard = self._held.since(refused=False) if self._connected else []
        return {
            "queued": stats.queued,
            "oldest_at": datetime.fromtimestamp(stats.oldest_end, UTC).isoformat()
            if stats.oldest_end is not None else None,
            "undeliverable": stats.undeliverable,
            "dropped": self._outbox.dropped,
            "growing": self._growing,
            "disk_error": self._outbox.degraded,
            "unheard": len(unheard),
            "unheard_since": datetime.fromtimestamp(min(unheard), UTC).isoformat() if unheard else None,
            "refused": len(self._held.since(refused=True)) if self._connected else 0,
        }

    def _where(self, topic: str, device: str | None = None) -> dict[str, str]:
        """Log field naming a route: externalId for a document route, else the topic as before."""
        external_id = device or self._external_by_topic.get(topic)
        return {"external_id": external_id} if external_id else {"topic": topic}

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(_TICK_S)
            try:
                await self.flush_closed()
                self._watch_growth(_mono())
                self._remind_held(_mono())
            except Exception as e:  # never let the loop die silently
                self._log.exception("Window flush failed", error=str(e))

    async def close(self) -> None:
        """Shutdown: stop the window flusher, keep the open windows for the next start, disconnect."""
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reconnect_task
            self._reconnect_task = None
        if self._flush_task is not None:
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
            self._flush_task = None
        if self._storing is not None:
            stored = (await asyncio.gather(self._storing, return_exceptions=True))[0]
            if stored is None:
                self._unstored.clear()
            self._storing = None
        try:
            if self._unstored:
                await asyncio.to_thread(self._outbox_open().put, self._unstored)
            await self._store_open()
        except Exception as e:  # the disk must not keep the rest of the stop from happening
            self._log.error("Windows not kept at shutdown", error=str(e))
        if self._window is not None:
            self._window.discard_open()
        await self.stop()
        if self._outbox is not None:
            self._outbox.close()
            self._outbox = None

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

        Used after the publisher is restarted. A failed connection already starts it.
        """
        target = self._target()
        if target.enabled and target.host and not self.is_healthy:
            self._trigger_reconnect()

    def _trigger_reconnect(self) -> None:
        """Schedule a reconnection attempt if one isn't already running."""
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(self._reconnect_loop())


    async def _reconnect_loop(self) -> None:
        """
        Single serialized reconnection loop with capped exponential backoff.

        Retries indefinitely — an edge gateway must recover autonomously.
        ``_trigger_reconnect`` never starts a second one while this runs.
        """
        while True:
            self._reconnect_attempts += 1
            if self._reconnect_attempts == 1:
                # Jitter: a broker restart disconnects every logger at the same time.
                delay = min(_FIRST_RETRY_S, _BASE_BACKOFF) * (1 + random.random())
            else:
                delay = min(_BASE_BACKOFF * (2 ** (self._reconnect_attempts - 2)), _MAX_BACKOFF)

            self._log.info(
                "Reconnect scheduled",
                attempt=self._reconnect_attempts,
                delay_s=delay,
            )
            await asyncio.sleep(delay)

            if self.is_healthy:  # a planned restart has connected meanwhile
                break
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
