"""Platform link service: pairing, declaration, routing poll.

One background task polls the platform every ``POLL_INTERVAL_S`` seconds. It is
separate from publishing: nothing here is awaited by ``CloudSync.send_reading``,
every network error is caught and recorded, and a crash inside one tick is
logged and the loop goes on. A logger that was never paired creates no traffic.

Secrets (pairing code, credential, MQTT password, apikey) are never logged,
never returned by ``status()`` and never put in an exception message. Text that
comes from the network is logged with ``repr()`` and only after the client has
cut it to a short string.

The platform client is built per use by ``client_factory`` and closed in a
``finally`` right after it; the service keeps none open.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any

import structlog
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.core.install_id import get_install_id
from app.core.platform_wire import Publication, canonical_hash, topic_for
from app.db.session import async_session_factory
from app.models.sensor import Sensor
from app.services.cloud_sync import cloud_sync
from app.services.declaration import build_declaration, check_limits
from app.services.link_store import LinkState, LinkStore, effective_mqtt
from app.services.platform_client import PlatformClient, PlatformError, normalise_platform_url
from app.services.platform_routing import (
    ALARM_APPLIED_LOST,
    STORAGE_FAILED,
    RoutingEngine,
    get_engine,
    legacy_publications,
    same_destination,
    set_engine,
)

logger = structlog.get_logger()
settings = get_settings()

POLL_INTERVAL_S = 30
# The network part of one tick. Pair and unpair wait on the same lock, so this is also
# the longest they wait behind a slow platform.
TICK_DEADLINE_S = 60.0
DECLARATION_BACKOFF_S = (30, 60, 120, 300, 900)

ALARM_INSTALL_ID = "install_id_invalid"
ALARM_LINK_UNREADABLE = "link_unreadable"
_SOFTWARE_NAME = "DaTaK"
_SET_ATTRIBUTE_HINT = "set_twin_attribute"


class InstallIdError(Exception):
    """The stored install id is unreadable or invalid: pairing is refused."""


def software_version() -> str:
    """Version from the installed package metadata."""
    try:
        return importlib.metadata.version("datak-gateway")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _default_client_factory(platform_url: str, credential: str | None = None) -> PlatformClient:
    return PlatformClient(platform_url, credential)


def _short(value: object) -> str:
    return value[:64] if isinstance(value, str) else "unexpected_response"


def _is_permanent(exc: PlatformError) -> bool:
    """A 4xx answer other than 401: sending the same report again cannot succeed."""
    return exc.status is not None and 400 <= exc.status < 500 and exc.status != 401


class PlatformLink:
    def __init__(self) -> None:
        self._log = logger.bind(component="platform_link")
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._lock = asyncio.Lock()
        # Replaced by tests.
        self.client_factory: Callable[[str, str | None], Any] = _default_client_factory
        self.now: Callable[[], datetime] = lambda: datetime.now(UTC)
        self.load_sensors: Callable[[], Awaitable[Sequence[Sensor]]] = self._load_sensors

        self._link: LinkState | None = None
        self._applied_version: int | None = None
        self._applied_hash: str | None = None
        self._applied_at: datetime | None = None
        self._declaration_hash: str | None = None
        self._accepted_hash: str | None = None
        self._declaration_error: str | None = None
        self._backoff_index = 0
        self._next_put_at: float = 0.0
        self._last_poll_at: datetime | None = None
        self._last_error: str | None = None
        self._last_rejection: dict[str, Any] | None = None
        self._pending_report: dict[str, Any] | None = None
        # (hash, result, reason, details) of the last report handed to the platform.
        self._last_reported: tuple[str, str, str | None, str] | None = None
        # The key of the pending report: becomes ``_last_reported`` once it is delivered or refused.
        self._pending_key: tuple[str, str, str | None, str] | None = None
        self._tick_error: str | None = None  # a degraded state that did not end the tick
        self._alarm: str | None = None
        self._sensors_view: list[dict[str, Any]] = []

    # -- lifecycle -------------------------------------------------------------

    def _store(self) -> LinkStore:
        return LinkStore(settings.data_dir)

    async def start(self) -> None:
        """Load the link and the applied document; start polling. No network here."""
        self._load_state()
        self._running = True
        self._task = asyncio.create_task(self._poll_loop())
        if self._link is not None:
            cloud_sync.retry_if_down()  # a failed boot connect of the platform broker is retried
        self._log.info("Platform link started", paired=self._link is not None)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._log.info("Platform link stopped")

    def _load_state(self) -> None:
        store = self._store()
        try:
            get_install_id(settings.data_dir)
        except (RuntimeError, OSError) as exc:
            self._alarm = ALARM_INSTALL_ID
            self._log.error("Install id unusable; pairing refused", error=str(exc))
        try:
            link = store.load_link()
        except RuntimeError as exc:
            # Type only, see LinkStore.load_link.
            self._log.error("Platform link unreadable; running unpaired", error=str(exc))
            self._link = None
            self._alarm = self._alarm or ALARM_LINK_UNREADABLE
            return
        self._link = link
        if link is None:
            return
        engine = RoutingEngine(store, link.apikey)
        engine.load()
        set_engine(engine)
        cloud_sync.set_link(link)
        self._refresh_applied(store)

    def _refresh_applied(self, store: LinkStore) -> None:
        applied = store.load_applied()
        if applied is None:
            self._applied_version = self._applied_hash = self._applied_at = None
        else:
            self._applied_version, self._applied_hash = applied.version, applied.hash
            self._applied_at = applied.applied_at

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a crash in one tick must not end the loop
                self._log.error("Platform link tick crashed", error_type=type(exc).__name__)
            await asyncio.sleep(POLL_INTERVAL_S)

    # -- pairing ---------------------------------------------------------------

    async def pair(self, platform_url: str, code: str) -> None:
        """Pair with the platform. Nothing is stored unless the platform accepted the code."""
        url = normalise_platform_url(platform_url)  # ValueError: nothing happened yet
        async with self._lock:
            try:
                install_id = get_install_id(settings.data_dir)
            except (RuntimeError, OSError) as exc:
                self._alarm = ALARM_INSTALL_ID
                self._log.error("Pairing refused: install id unusable", error=str(exc))
                raise InstallIdError from None

            client = self.client_factory(url, None)
            try:
                reply = await client.pair(
                    code,
                    install_id,
                    settings.digital_twin_username,
                    {"name": _SOFTWARE_NAME, "version": software_version()},
                )
            except PlatformError as exc:
                self._log.warning(
                    "Pairing failed", status=exc.status, error=repr(exc.error), reason=repr(exc.reason)
                )
                raise
            finally:
                await client.aclose()

            link = self._link_from_reply(url, reply)  # PlatformError(unexpected_response)
            old = self._link
            store = self._store()
            cleared = False
            if old is None or old.datalogger_id != link.datalogger_id:
                # A document belongs to one datalogger: clear it BEFORE the new link exists,
                # so a failure here keeps the previous link and its document.
                try:
                    store.clear_applied()
                except OSError as exc:
                    self._log.error(
                        "Pairing could not clear the applied routing", error_type=type(exc).__name__
                    )
                    raise PlatformError(None, "storage_failed", None) from None
                cleared = old is not None
            try:
                store.save_link(link)
            except OSError as exc:
                self._log.error("Pairing could not store the link", error_type=type(exc).__name__)
                if cleared:
                    # The old link stays but its document is gone: say so on the card.
                    self._alarm = ALARM_APPLIED_LOST
                raise PlatformError(None, "storage_failed", None) from None

            await self._adopt(store, old, link)
            self._log.info("Paired with the platform", datalogger_id=link.datalogger_id)

    @staticmethod
    def _link_from_reply(url: str, reply: dict[str, Any]) -> LinkState:
        mqtt = reply.get("mqtt")
        try:
            if not isinstance(mqtt, dict):
                raise ValueError("mqtt")
            apikey = reply.get("apikey")
            if not isinstance(apikey, str):
                raise ValueError("apikey")
            topic_for(apikey, "probe")  # an apikey that cannot form a topic is unusable
            port = mqtt.get("port")
            if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
                raise ValueError("port")
            password = mqtt.get("password")
            if password is not None and not isinstance(password, str):
                raise ValueError("password")
            fields = (reply.get("dataloggerId"), reply.get("credential"), mqtt.get("host"), mqtt.get("username"))
            if not all(isinstance(v, str) and v for v in fields) or not apikey:
                raise ValueError("fields")
            return LinkState(
                platform_url=url,
                datalogger_id=fields[0],  # type: ignore[arg-type]
                credential=fields[1],  # type: ignore[arg-type]
                apikey=apikey,
                mqtt_host=fields[2],  # type: ignore[arg-type]
                mqtt_port=port,
                mqtt_username=fields[3],  # type: ignore[arg-type]
                mqtt_password=password or None,
                paired_at=datetime.now(UTC),
            )
        except (ValueError, ValidationError):
            raise PlatformError(None, "unexpected_response", None) from None

    async def _adopt(self, store: LinkStore, old: LinkState | None, link: LinkState) -> None:
        """The platform accepted and the link is stored: make it live."""
        old_target = effective_mqtt(settings, old)
        new_identity = old is None or old.datalogger_id != link.datalogger_id
        engine = get_engine()
        if engine is None or new_identity or old is None or old.apikey != link.apikey:
            engine = RoutingEngine(store, link.apikey)
            engine.load()
        set_engine(engine)
        cloud_sync.set_link(link)
        self._link = link
        self._refresh_applied(store)
        self._reset_progress()
        if effective_mqtt(settings, link) != old_target:
            await self._restart_publisher()

    def _reset_progress(self) -> None:
        self._declaration_hash = self._accepted_hash = self._declaration_error = None
        self._backoff_index = 0
        self._next_put_at = 0.0
        self._last_error = None
        self._last_rejection = None
        self._pending_report = None
        self._pending_key = None
        self._last_reported = None
        self._tick_error = None
        self._last_poll_at = None
        self._sensors_view = []
        self._alarm = None

    async def _restart_publisher(self) -> None:
        await cloud_sync.restart()
        cloud_sync.retry_if_down()  # start() swallows a connect failure; this makes it retried

    async def unpair(self) -> None:
        """Back to ``gateway.yaml`` and the environment password; the credential is forgotten."""
        async with self._lock:
            store = self._store()
            old_target = effective_mqtt(settings, self._link)
            store.clear_link()  # first: if this fails nothing else has changed
            engine = get_engine()
            try:
                if engine is not None:
                    engine.clear()
                else:
                    store.clear_applied()
            except OSError as exc:
                self._log.error("Applied routing file not removed", error_type=type(exc).__name__)
            set_engine(None)
            cloud_sync.set_link(None)
            self._link = None
            self._reset_progress()
            self._applied_version = self._applied_hash = self._applied_at = None
            if effective_mqtt(settings, None) != old_target:
                await self._restart_publisher()
            self._log.info("Unpaired from the platform")

    # -- poll ------------------------------------------------------------------

    async def _load_sensors(self) -> list[Sensor]:
        async with async_session_factory() as session:
            result = await session.execute(
                select(Sensor).options(selectinload(Sensor.registers)).where(Sensor.deleted_at == None)  # noqa: E711
            )
            return list(result.scalars().all())

    async def tick(self) -> None:
        """One poll cycle. Never raises (except cancellation)."""
        async with self._lock:
            link = self._link
            if link is None:
                return
            try:
                await self._tick(link)
            except PlatformError as exc:
                self._last_error = _short(exc.error)
                self._log.warning(
                    "Platform poll failed", status=exc.status, error=repr(exc.error), reason=repr(exc.reason)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = "internal_error"
                self._log.error("Platform poll crashed", error_type=type(exc).__name__)

    async def _tick(self, link: LinkState) -> None:
        try:
            install_id = get_install_id(settings.data_dir)
        except (RuntimeError, OSError) as exc:
            self._alarm = ALARM_INSTALL_ID
            self._log.error("Platform poll skipped: install id unusable", error=str(exc))
            return
        if self._alarm == ALARM_INSTALL_ID:
            self._alarm = None

        sensors = await self.load_sensors()
        try:
            declaration = build_declaration(sensors, install_id, software_version())
        except ValueError as exc:
            # A sensor without a stored identifier; the message names no secret.
            # Not a platform rejection: only last_error says it.
            self._declaration_error = None
            self._last_error = "declaration_unavailable"
            self._log.error("Declaration not built", error=str(exc))
            return
        declaration_hash = canonical_hash(declaration)
        if declaration_hash != self._declaration_hash:
            # A changed declaration is sent on the next tick, not after the old one's backoff.
            self._declaration_hash = declaration_hash
            self._declaration_error = None
            self._backoff_index = 0
            self._next_put_at = 0.0
        known = {
            s["sensorUid"]: {o["outputUid"] for o in s["outputs"]} for s in declaration["sensors"]
        }
        legacy, unmatched = legacy_publications(settings, sensors, install_id)
        # After a move to another tenant the old tenant's yaml routes are not published (cloud_sync)
        # and are no baseline for the new tenant's first document (PND-686).
        legacy = same_destination(legacy, settings.digital_twin_username, link)
        self._sensors_view = self._summarise(sensors, legacy)

        self._tick_error = None
        client = self.client_factory(link.platform_url, link.credential)
        try:
            try:
                async with asyncio.timeout(TICK_DEADLINE_S):
                    await self._exchange(
                        client, declaration, declaration_hash, known, legacy, unmatched, sensors
                    )
            except TimeoutError:
                raise PlatformError(None, "unreachable", None) from None
        finally:
            await client.aclose()

        self._last_error = self._tick_error
        self._last_poll_at = self.now()

    def _schedule_declaration_retry(self) -> int:
        delay = DECLARATION_BACKOFF_S[min(self._backoff_index, len(DECLARATION_BACKOFF_S) - 1)]
        self._backoff_index += 1
        self._next_put_at = self.now().timestamp() + delay
        return delay

    async def _exchange(
        self,
        client: Any,
        declaration: dict[str, Any],
        declaration_hash: str,
        known: dict[str, set[str]],
        legacy: dict[str, Publication],
        unmatched: list[dict[str, str]],
        sensors: Sequence[Sensor],
    ) -> None:
        # (1) limits
        limit_error = check_limits(declaration)
        if limit_error is not None:
            self._declaration_error = limit_error
        # (2) declaration, only when it changed and the backoff allows
        elif declaration_hash != self._accepted_hash and self.now().timestamp() >= self._next_put_at:
            try:
                returned = await client.put_declaration(declaration)
            except PlatformError as exc:
                if exc.error != "declaration_rejected":
                    raise
                self._declaration_error = _short(exc.reason or exc.error)
                delay = self._schedule_declaration_retry()
                self._log.warning(
                    "Declaration rejected", reason=repr(exc.reason), retry_in_s=delay
                )
            else:
                if returned != declaration_hash:
                    # Not accepted: shown on the card and sent again on the normal schedule.
                    self._accepted_hash = None
                    self._declaration_error = "hash_disagreement"
                    delay = self._schedule_declaration_retry()
                    self._log.warning("Platform hashed the declaration differently", retry_in_s=delay)
                else:
                    self._accepted_hash = declaration_hash
                    self._declaration_error = None
                    self._backoff_index = 0
                    self._next_put_at = 0.0

        # A report that failed last time goes first, but never blocks the routing poll.
        if self._pending_report is not None:
            try:
                await client.post_applied(self._pending_report)
            except PlatformError as exc:
                permanent = _is_permanent(exc)
                if permanent:
                    self._pending_report = None
                    self._last_reported = self._pending_key
                self._tick_error = _short(exc.error)
                self._log.warning(
                    "Pending applied report not delivered",
                    status=exc.status, error=repr(exc.error), dropped=permanent,
                )
            else:
                self._pending_report = None
                self._last_reported = self._pending_key

        # (3) routing
        answer = await client.get_routing(self._applied_version, self._applied_hash, declaration_hash)
        status = answer.get("status")
        if status in ("unchanged", "none"):
            return
        if status == "resend_declaration":
            self._accepted_hash = None
            return
        if status != "document":
            raise PlatformError(None, "unexpected_response", None)
        doc, doc_hash = answer.get("document"), answer.get("hash")
        if not isinstance(doc, dict) or not isinstance(doc_hash, str):
            raise PlatformError(None, "unexpected_response", None)
        if doc_hash == self._applied_hash:
            return  # already applied: no re-validation, no rewrite, no report
        await self._consider(client, doc, doc_hash, known, legacy, unmatched, sensors)

    async def _consider(
        self,
        client: Any,
        doc: dict[str, Any],
        doc_hash: str,
        known: dict[str, set[str]],
        legacy: dict[str, Publication],
        unmatched: list[dict[str, str]],
        sensors: Sequence[Sensor],
    ) -> None:
        link = self._link
        assert link is not None
        engine = get_engine()
        if engine is None:
            engine = RoutingEngine(self._store(), link.apikey)
            engine.load()
            set_engine(engine)
        first = not engine.has_document
        version = doc.get("version")
        report: dict[str, Any] = {
            "version": version if isinstance(version, int) and not isinstance(version, bool) else 0,
            "hash": doc_hash,
        }
        if canonical_hash(doc) != doc_hash:
            reason: str | None = "malformed"
            details: list[dict[str, str]] = [{"problem": "hash_mismatch"}]
        else:
            rejection = engine.consider(
                doc, doc_hash, known, legacy, settings.digital_twin_publish_interval_s
            )
            reason = rejection.reason if rejection else None
            details = list(rejection.details) if rejection else []

        if reason is None:
            self._last_rejection = None
            self._refresh_applied(self._store())
            self._sensors_view = self._summarise(sensors, legacy)
            report.update({"result": "applied", "reason": None, "details": []})
            self._log.info("Routing document applied", version=report["version"])
        else:
            labels = self._output_labels(sensors)
            named = [
                {**d, "name": labels[d["outputUid"]][0]} if d.get("outputUid") in labels else d
                for d in details
            ]
            report_details = named + (unmatched if first else [])
            status_details = [
                {**d, "inferred": True, "hint": _SET_ATTRIBUTE_HINT}
                if reason == "omits_published" and labels.get(d.get("outputUid", ""), ("", False))[1]
                else d
                for d in named
            ] + (unmatched if first else [])
            self._last_rejection = {"reason": reason, "details": status_details}
            report.update({"result": "rejected", "reason": reason, "details": report_details})
            if reason == "malformed" and {"problem": STORAGE_FAILED} in details:
                self._tick_error = STORAGE_FAILED  # a local write failed; the next tick retries
            key = (doc_hash, "rejected", reason, json.dumps(report_details, sort_keys=True))
            if key == self._pending_key and self._pending_report is not None:
                return  # this very report is already waiting to be delivered
            if key == self._last_reported:
                # Considered again (local conditions may change); nothing new to say, and
                # an older pending report is obsolete.
                self._pending_report = self._pending_key = None
                return
            self._log.warning("Routing document rejected", reason=reason, version=report["version"])

        sent_key = (doc_hash, str(report["result"]), reason, json.dumps(report["details"], sort_keys=True))
        # Pending BEFORE the await (a deadline cancels it mid-call) and replacing any older
        # report, so the platform never gets an older one after a newer one.
        self._pending_report, self._pending_key = report, sent_key
        try:
            await client.post_applied(report)
        except PlatformError as exc:
            if _is_permanent(exc):
                self._pending_report = None
                self._last_reported = sent_key
            raise
        self._pending_report = None
        self._last_reported = sent_key

    # -- views -----------------------------------------------------------------

    @staticmethod
    def _output_labels(sensors: Sequence[Sensor]) -> dict[str, tuple[str, bool]]:
        """outputUid -> (label, published only through name inference)."""
        labels: dict[str, tuple[str, bool]] = {}
        for sensor in sensors:
            if sensor.deleted_at is not None:
                continue
            if sensor.registers:
                for reg in sensor.registers:
                    if reg.output_uid:
                        labels[reg.output_uid] = (f"{sensor.name}/{reg.name}", not reg.twin_attribute)
            elif sensor.value_output_uid:
                labels[sensor.value_output_uid] = (
                    f"{sensor.name}/{sensor.name}",
                    not sensor.twin_attribute,
                )
        return labels

    def _summarise(
        self,
        sensors: Sequence[Sensor],
        legacy: dict[str, Publication],
    ) -> list[dict[str, Any]]:
        engine = get_engine()
        store = self._store()
        applied = store.load_applied() if engine is not None and engine.has_document else None
        entries: dict[str, str] = {}  # outputUid -> externalId, from the applied document
        if applied is not None:
            for device in applied.document.get("devices", []):
                for entry in device.get("outputs", []):
                    entries[entry["outputUid"]] = device["externalId"]
        view: list[dict[str, Any]] = []
        for sensor in sensors:
            if sensor.deleted_at is not None or not sensor.sensor_uid:
                continue
            uids = [r.output_uid for r in sensor.registers if r.output_uid] or (
                [sensor.value_output_uid] if sensor.value_output_uid else []
            )
            if applied is not None:
                routed = [u for u in uids if u in entries]
                external = sorted({entries[u] for u in routed})
            else:
                routed = [u for u in uids if u in legacy]
                # What gateway.yaml matched on; a topic is never read back (it may hold the apikey).
                entity = sensor.twin_entity_id
                external = [entity.rsplit(":", 1)[-1]] if routed and entity else []
            view.append(
                {
                    "sensor_uid": sensor.sensor_uid,
                    "name": sensor.name,
                    "external_ids": external,
                    "published_outputs": len(routed),
                }
            )
        view.sort(key=lambda v: v["sensor_uid"])
        return view

    def status(self) -> dict[str, Any]:
        """What the web interface shows. No credential, no password, no apikey."""
        link = self._link
        engine = get_engine()
        platform_mode = link is not None and engine is not None and engine.has_document
        alarm = self._alarm or (engine.alarm if engine is not None else None)
        return {
            "paired": link is not None,
            "platform_url": link.platform_url if link else None,
            "datalogger_id": link.datalogger_id if link else None,
            "last_poll_at": self._last_poll_at.isoformat() if self._last_poll_at else None,
            "last_error": self._last_error,
            "mqtt": {"connected": bool(cloud_sync.is_healthy)},
            "queue": cloud_sync.queue_status(),
            "declaration": {
                "hash": self._declaration_hash,
                "accepted": self._declaration_hash is not None
                and self._declaration_hash == self._accepted_hash,
                "error": self._declaration_error,
            },
            "routing": {
                "version": self._applied_version,
                "applied_at": self._applied_at.isoformat() if self._applied_at else None,
                "last_rejection": self._last_rejection,
                "alarm": alarm,
                "mode": "platform" if platform_mode else "gateway_yaml",
            },
            "sensors": list(self._sensors_view),
        }


# Global instance
platform_link = PlatformLink()
