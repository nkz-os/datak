"""Wire rules for the platform link (contract v1, frozen).

Pure functions, standard library only. They hash documents, derive identifiers,
build topics and decide whether a routing document may be applied. The platform
runs the same rules against the same golden vectors, so the hash rule and the
reason strings must not drift.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any

DECLARATION_SCHEMA = "nkz-datalogger-declaration/1"
ROUTING_SCHEMA = "nkz-datalogger-routing/1"
MAX_DECLARATION_BYTES = 1_048_576
MAX_SENSORS = 256
MAX_OUTPUTS_PER_SENSOR = 256
EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
# Same bounds as gateway.yaml and the same statistic names as the window aggregator.
MIN_WINDOW_S = 60
MAX_WINDOW_S = 86_400
STATISTIC_NAMES = frozenset({"mean", "sum", "min", "max", "last", "stddev"})

_APIKEY_FORBIDDEN = re.compile(r"[+#/\s]")


def _valid_external_id(value: object) -> bool:
    # fullmatch: "$" alone would accept a trailing newline.
    return isinstance(value, str) and EXTERNAL_ID_RE.fullmatch(value) is not None


def canonical_hash(doc: dict[str, Any]) -> str:
    """sha256 hex of the canonical JSON form of a document."""
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sensor_uid(install_id: str, sensor_name: str) -> str:
    return str(uuid.uuid5(uuid.UUID(install_id), "sensor:" + sensor_name))


def output_uid(install_id: str, sensor_name: str, register_name: str, k: int) -> str:
    """k = 0-based position among same-named registers of the sensor, by register id."""
    name = "output:" + sensor_name + ":" + register_name + ":" + str(k)
    return str(uuid.uuid5(uuid.UUID(install_id), name))


def value_output_uid(install_id: str, sensor_name: str) -> str:
    """Output of a sensor that has no registers."""
    return str(uuid.uuid5(uuid.UUID(install_id), "output:" + sensor_name + ":@value:0"))


def topic_for(apikey: str, external_id: str) -> str:
    if not _valid_external_id(external_id):
        raise ValueError("externalId outside the allowed rule")
    if not apikey or _APIKEY_FORBIDDEN.search(apikey):
        raise ValueError("apikey is empty or contains a forbidden character")
    return f"/{apikey}/{external_id}/attrs"


_PLATFORM_TOPIC = re.compile(r"^/([^/]+)/([^/]+)/attrs$")


def is_other_destination(
    yaml_topic: str | None, yaml_account: str | None, apikey: str, account: str
) -> bool:
    """True when a gateway.yaml route belongs to another tenant than the link: a move.

    Both must differ: the apikey in the topic AND the broker account of gateway.yaml. A new
    apikey on the same account (a key change in the same tenant) is not a move, and nor is
    anything the rule cannot read (no account, a topic without the platform shape): those
    keep being held to gateway.yaml as before.
    """
    if not yaml_topic or not yaml_account:
        return False
    match = _PLATFORM_TOPIC.match(yaml_topic)
    if match is None:
        return False
    return match.group(1) != apikey and yaml_account != account


@dataclass(frozen=True)
class Rejection:
    reason: str
    details: list[dict[str, str]]


@dataclass(frozen=True)
class Publication:
    topic: str
    key: str
    statistics: dict[str, str]
    window_s: int | None
    # Only set for routes that come from a platform document: log lines name it instead of
    # the topic (which holds the apikey). Not part of what a route publishes.
    external_id: str | None = dataclass_field(default=None, compare=False)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _malformed(problem: str, name: str | None = None) -> Rejection:
    detail = {"problem": problem}
    if name is not None:
        detail["name"] = name
    return Rejection("malformed", [detail])


def _check_shape(doc: object) -> Rejection | None:
    if not isinstance(doc, dict):
        return _malformed("document is not an object")
    if doc.get("schema") != ROUTING_SCHEMA:
        return _malformed("schema")
    if not _is_int(doc.get("version")):
        return _malformed("version")
    devices = doc.get("devices")
    if not isinstance(devices, list):
        return _malformed("devices")
    removed = doc.get("removed", [])
    if not isinstance(removed, list) or not all(isinstance(r, str) for r in removed):
        return _malformed("removed")
    for device in devices:
        if not isinstance(device, dict):
            return _malformed("devices")
        if not isinstance(device.get("externalId"), str):
            return _malformed("externalId")
        window = device.get("windowSeconds")
        if window is not None and not _is_int(window):
            return _malformed("windowSeconds")
        if window is not None and not MIN_WINDOW_S <= window <= MAX_WINDOW_S:
            return _malformed("window_out_of_range", device["externalId"])
        outputs = device.get("outputs")
        if not isinstance(outputs, list):
            return _malformed("outputs")
        published: set[str] = set()
        entry_keys: set[str] = set()
        for entry in outputs:
            if not isinstance(entry, dict):
                return _malformed("outputs")
            for field in ("sensorUid", "outputUid", "key"):
                if not isinstance(entry.get(field), str):
                    return _malformed(field)
            stats = entry.get("statistics", {})
            if not isinstance(stats, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in stats.items()
            ):
                return _malformed("statistics")
            if not set(stats) <= STATISTIC_NAMES:
                return _malformed("unknown_statistic", device["externalId"])
            keys = set(stats.values()) or {entry["key"]}
            # Rule 4: the window is kept per entry key, so two entries sharing one would merge.
            if entry["key"] in entry_keys or keys & published:
                return _malformed("duplicate_key", device["externalId"])
            entry_keys.add(entry["key"])
            published |= keys
    return None


def _entries(doc: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return [(d, e) for d in doc["devices"] for e in d["outputs"]]


def evaluate_routing(
    doc: dict[str, Any], known: dict[str, set[str]], published: set[str]
) -> Rejection | None:
    """Steps 2-4 of the decision procedure; the first failure wins.

    known: sensorUid -> outputUids the logger has. published: outputUids
    published now (the caller already dropped those whose sensor or register is gone).
    Unknown fields are ignored.
    """
    shape = _check_shape(doc)
    if shape is not None:
        return shape

    entries = _entries(doc)
    removed = set(doc.get("removed", []))

    # Step 2: the same output twice, or in both an entry and "removed".
    seen: set[str] = set()
    duplicated: list[str] = []
    for _, entry in entries:
        uid = entry["outputUid"]
        if (uid in seen or uid in removed) and uid not in duplicated:
            duplicated.append(uid)
        seen.add(uid)
    if duplicated:
        return Rejection("duplicate_output", [{"outputUid": u, "problem": "duplicate"} for u in duplicated])

    # Step 3: ids the logger does not have, then externalIds outside the rule.
    unknown = [
        {"sensorUid": e["sensorUid"], "outputUid": e["outputUid"], "problem": "unknown"}
        for _, e in entries
        if e["outputUid"] not in known.get(e["sensorUid"], set())
    ]
    if unknown:
        return Rejection("unknown_id", unknown)
    bad = [
        {"name": d["externalId"], "problem": "bad_external_id"}
        for d in doc["devices"]
        if not _valid_external_id(d["externalId"])
    ]
    if bad:
        return Rejection("bad_external_id", bad)

    # Step 4: nothing published now may silently disappear.
    omitted = sorted(published - seen - removed)
    if omitted:
        return Rejection("omits_published", [{"outputUid": u, "problem": "omitted"} for u in omitted])
    return None


def publications_of(doc: dict[str, Any], apikey: str) -> dict[str, Publication]:
    """outputUid -> what the document would publish. Expects a document that passed evaluate_routing."""
    result: dict[str, Publication] = {}
    for device, entry in _entries(doc):
        window = device.get("windowSeconds")
        result[entry["outputUid"]] = Publication(
            topic=topic_for(apikey, device["externalId"]),
            key=entry["key"],
            statistics=dict(entry.get("statistics", {})),
            window_s=window,
            external_id=device["externalId"],
        )
    return result


def cutover_check(
    doc: dict[str, Any], apikey: str, legacy: dict[str, Publication], default_window_s: int
) -> Rejection | None:
    """Step 5: the first document must keep what the legacy configuration publishes."""
    removed = set(doc.get("removed", []))
    proposed = publications_of(doc, apikey)
    mismatches: list[dict[str, str]] = []
    for uid in sorted(set(proposed) & set(legacy)):
        if uid in removed:
            continue
        new, old = proposed[uid], legacy[uid]
        for field, equal in (
            ("topic", new.topic == old.topic),
            ("key", new.key == old.key),
            ("statistics", new.statistics == old.statistics),
            (
                "window",
                (new.window_s or default_window_s) == (old.window_s or default_window_s),
            ),
        ):
            if not equal:
                mismatches.append({"outputUid": uid, "problem": field})
    if mismatches:
        return Rejection("cutover_mismatch", mismatches)
    return None
