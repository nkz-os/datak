"""Routing engine: accepts or rejects a platform routing document and holds the accepted one.

The engine decides nothing about *when* a document is fetched or reported; it applies
steps 2-6 of the contract's decision procedure and keeps the result in memory so the
publisher can look a route up per reading without any I/O.

Safety properties:
- a rejected document changes nothing (memory and file);
- an accepted document is persisted first and then swapped in with ONE assignment, so a
  crash in between leaves a stored document that ``load()`` applies on the next start;
- the in-memory table is only ever read (``route_for``): no file, no network.

Also here: ``legacy_publications``, the routes ``gateway.yaml`` gives today, which the
cut-over check and "published now" are computed against.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import structlog

from app.config import Settings
from app.core.platform_wire import (
    Publication,
    Rejection,
    cutover_check,
    evaluate_routing,
    is_other_destination,
    publications_of,
)
from app.core.sdm import get_sdm_attribute
from app.models.sensor import Sensor
from app.services.link_store import AppliedRouting, LinkState, LinkStore

logger = structlog.get_logger()

ALARM_APPLIED_LOST = "applied_document_lost"
STORAGE_FAILED = "storage_failed"


def legacy_publications(
    settings: Settings, sensors: Sequence[Sensor], install_id: str
) -> tuple[dict[str, Publication], list[dict[str, str]]]:
    """Routes ``gateway.yaml`` gives today, per output uid.

    Mirrors ``CloudSync.send_reading`` + ``_resolve_route`` for what the telemetry
    pipeline passes: a register reading carries its register's driver attribute
    (``twin_attribute`` or the name inferred from the REGISTER name, see
    ``SensorRegister.to_driver_config``); a register-less sensor passes none, so the
    attribute is inferred from the SENSOR name. The enabled flag is not consulted: a
    paired logger publishes whatever ``gateway.yaml`` routes. ``install_id`` is
    accepted for the caller's interface only (uids are the stored ones).

    Second value: readings that would be published but have no stored output uid.
    """
    del install_id
    publications: dict[str, Publication] = {}
    unmatched: list[dict[str, str]] = []

    def route(entity_id: str | None, attribute: str) -> Publication | None:
        devices = settings.digital_twin_devices
        if not devices:
            topic = settings.digital_twin_topic
            return Publication(topic, attribute, {}, None) if topic else None
        if not entity_id:
            topic = settings.digital_twin_topic
            return Publication(topic, attribute, {}, None) if topic else None
        external_id = entity_id.rsplit(":", 1)[-1]
        device = next((d for d in devices if d.externalId == external_id), None)
        if device is None:
            return None
        measurement = next((m for m in device.measurements if m.sdmAttribute == attribute), None)
        if measurement is None:
            measurement = next((m for m in device.measurements if m.key == attribute), None)
        if measurement is None:
            return None
        return Publication(
            device.topic, measurement.key, dict(measurement.statistics), device.windowSeconds
        )

    def add(uid: str | None, label: str, publication: Publication | None) -> None:
        if publication is None:
            return
        if not uid:
            unmatched.append({"name": label, "problem": "unmatched"})
            return
        publications[uid] = publication

    for sensor in sensors:
        if sensor.deleted_at is not None or not sensor.is_active:
            continue
        if sensor.registers:
            for reg in sensor.registers:
                attribute = reg.twin_attribute or get_sdm_attribute(reg.name)
                add(reg.output_uid, f"{sensor.name}/{reg.name}", route(sensor.twin_entity_id, attribute))
        else:
            attribute = get_sdm_attribute(sensor.name)
            add(
                sensor.value_output_uid,
                f"{sensor.name}/{sensor.name}",
                route(sensor.twin_entity_id, attribute),
            )
    return publications, unmatched



def same_destination(
    legacy: dict[str, Publication], yaml_account: str | None, link: LinkState
) -> dict[str, Publication]:
    """The gateway.yaml routes that still belong to the link's destination.

    After a move to another tenant (``is_other_destination``) the yaml routes of the old
    tenant are neither a cut-over baseline nor "published now": the new tenant's first
    document is considered as on a logger without gateway.yaml. Everything else is kept.
    """
    return {
        uid: p
        for uid, p in legacy.items()
        if not is_other_destination(p.topic, yaml_account, link.apikey, link.mqtt_username)
    }

class RoutingEngine:
    def __init__(self, store: LinkStore, apikey: str) -> None:
        self._store = store
        self._apikey = apikey
        self._log = logger.bind(component="platform_routing")
        # Whole table replaced by one assignment; None = no applied document.
        self._table: dict[str, Publication] | None = None
        self.alarm: str | None = None

    @property
    def has_document(self) -> bool:
        return self._table is not None

    def load(self) -> None:
        """Read the stored applied document; an unreadable one raises the alarm."""
        self.alarm = None
        if self._store.applied_is_corrupt():
            self._table = None
            self.alarm = ALARM_APPLIED_LOST
            self._log.error("Stored routing document unreadable; publishing from gateway.yaml")
            return
        applied = self._store.load_applied()
        if applied is None:
            self._table = None
            return
        try:
            self._table = publications_of(applied.document, self._apikey)
        except (KeyError, TypeError, ValueError):
            self._table = None
            self.alarm = ALARM_APPLIED_LOST
            self._log.error("Stored routing document unusable; publishing from gateway.yaml")

    def route_for(self, output_uid: str) -> Publication | None:
        table = self._table
        return None if table is None else table.get(output_uid)

    def published_now(
        self, known: dict[str, set[str]], legacy: dict[str, Publication]
    ) -> set[str]:
        table = self._table
        outputs = set(legacy) if table is None else set(table)
        existing: set[str] = set().union(*known.values()) if known else set()
        return outputs & existing

    def consider(
        self,
        doc: dict[str, Any],
        doc_hash: str,
        known: dict[str, set[str]],
        legacy: dict[str, Publication],
        default_window_s: int,
    ) -> Rejection | None:
        """Steps 2-5, then 6. A rejection changes nothing; an acceptance persists, then swaps."""
        rejection = evaluate_routing(doc, known, self.published_now(known, legacy))
        if rejection is not None:
            return rejection
        try:
            if self._table is None and legacy:
                rejection = cutover_check(doc, self._apikey, legacy, default_window_s)
                if rejection is not None:
                    return rejection
            table = publications_of(doc, self._apikey)
        except ValueError:
            # The stored apikey cannot build a topic: nothing can be applied.
            return Rejection("malformed", [{"problem": "apikey_unusable"}])
        try:
            self._store.save_applied(
                AppliedRouting(
                    version=doc["version"], hash=doc_hash, document=doc, applied_at=datetime.now(UTC)
                )
            )
        except OSError as exc:
            # Nothing was swapped in: the previous table keeps publishing and the next
            # tick tries again.
            self._log.error("Routing document not stored", error_type=type(exc).__name__)
            return Rejection("malformed", [{"problem": STORAGE_FAILED}])
        self._table = table  # one assignment
        self.alarm = None
        return None

    def clear(self) -> None:
        """Unpair: forget the applied document and go back to the legacy path."""
        self._store.clear_applied()
        self._table = None
        self.alarm = None


_engine: RoutingEngine | None = None


def get_engine() -> RoutingEngine | None:
    return _engine


def set_engine(engine: RoutingEngine | None) -> None:
    global _engine
    _engine = engine
