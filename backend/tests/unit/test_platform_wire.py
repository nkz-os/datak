"""Platform link wire rules, checked against the frozen golden vectors."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest

from app.core.platform_wire import (
    EXTERNAL_ID_RE,
    MAX_DECLARATION_BYTES,
    MAX_OUTPUTS_PER_SENSOR,
    MAX_SENSORS,
    Publication,
    canonical_hash,
    cutover_check,
    evaluate_routing,
    output_uid,
    publications_of,
    sensor_uid,
    topic_for,
    value_output_uid,
)

G = json.loads((Path(__file__).parents[1] / "data" / "platform_link_golden.json").read_text())
APIKEY = "0123456789abcdef"
OUT_TEMP = "97542a55-aea1-57fb-a29a-5bf6ab6b094b"
OUT_HUM = "b90b1680-9791-57ef-b712-e8126a4fa640"
OUT_METER = "bff0a016-66ad-55ee-a79f-04db50464aae"
OUT_REMOVED = G["routing"]["removed"][0]


def _known() -> dict[str, set[str]]:
    return {s["sensorUid"]: {o["outputUid"] for o in s["outputs"]} for s in G["declaration"]["sensors"]}


def _routing() -> dict[str, Any]:
    return copy.deepcopy(G["routing"])


def test_limits_and_rule():
    assert MAX_DECLARATION_BYTES == 1_048_576
    assert MAX_SENSORS == 256 and MAX_OUTPUTS_PER_SENSOR == 256
    assert EXTERNAL_ID_RE.pattern == G["externalIdRule"]


def test_hashes_match_golden():
    assert canonical_hash(G["declaration"]) == G["declarationHash"]
    assert canonical_hash(G["routing"]) == G["routingHash"]


def test_hash_is_key_order_independent_and_keeps_unicode():
    assert canonical_hash({"a": 1, "b": "ñ"}) == canonical_hash({"b": "ñ", "a": 1})
    assert canonical_hash({"b": "ñ"}) != canonical_hash({"b": "n"})


def test_uids_match_golden():
    u = G["uids"]
    i = G["installId"]
    assert sensor_uid(i, "probe-a") == u["sensor:probe-a"]
    assert output_uid(i, "probe-a", "temp", 0) == u["output:probe-a:temp:0"]
    assert output_uid(i, "probe-a", "temp", 1) == u["output:probe-a:temp:1"]
    assert output_uid(i, "probe-a", "hum", 0) == u["output:probe-a:hum:0"]
    assert value_output_uid(i, "meter-b") == u["output:meter-b:@value:0"]
    assert sensor_uid(i, "meter-b") == u["sensor:meter-b"]


def test_external_id_rule():
    for ok in G["externalIdValid"]:
        assert EXTERNAL_ID_RE.match(ok)
    for bad in G["externalIdInvalid"]:
        assert not EXTERNAL_ID_RE.match(bad)


def test_topic_for():
    t = G["topic"]
    assert topic_for(t["apikey"], t["externalId"]) == t["expected"]
    for apikey, ext in [
        ("a/b", "dev-a"),
        ("a+b", "dev-a"),
        ("a#b", "dev-a"),
        ("a b", "dev-a"),
        ("a\tb", "dev-a"),
        ("", "dev-a"),
        (APIKEY, "a b"),
        (APIKEY, "a/b"),
        (APIKEY, ""),
        (APIKEY, "dev-a\n"),
    ]:
        with pytest.raises(ValueError):
            topic_for(apikey, ext)


def test_golden_routing_is_accepted():
    assert evaluate_routing(G["routing"], _known(), set()) is None


def test_unknown_fields_are_ignored():
    doc = _routing()
    doc["extra"] = {"x": 1}
    doc["devices"][0]["extra"] = 1
    doc["devices"][0]["outputs"][0]["extra"] = [1]
    assert evaluate_routing(doc, _known(), set()) is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("devices"),
        lambda d: d.update(version="7"),
        lambda d: d.update(version=True),
        lambda d: d["devices"][0].update(outputs={}),
        lambda d: d.update(devices={}),
        lambda d: d.update(removed="x"),
        lambda d: d["devices"][0]["outputs"][0].pop("outputUid"),
        lambda d: d["devices"][0]["outputs"][0].update(statistics=[]),
        lambda d: d["devices"][0].update(windowSeconds="60"),
        lambda d: d.update(schema="other/1"),
    ],
)
def test_malformed(mutate):
    doc = _routing()
    mutate(doc)
    r = evaluate_routing(doc, _known(), set())
    assert r is not None and r.reason == "malformed"
    assert evaluate_routing([], _known(), set()).reason == "malformed"  # type: ignore[arg-type, union-attr]


def _problem(doc):
    r = evaluate_routing(doc, _known(), set())
    assert r is not None and r.reason == "malformed"
    return r.details


@pytest.mark.parametrize("window", [59, 86401, 0, -5, 10**9])
def test_window_out_of_range_is_malformed(window):
    doc = _routing()
    doc["devices"][0]["windowSeconds"] = window
    assert _problem(doc) == [{"problem": "window_out_of_range", "name": "dev-a"}]


@pytest.mark.parametrize("window", [None, 60, 3600, 86400])
def test_window_in_range_or_null_passes(window):
    doc = _routing()
    doc["devices"][0]["windowSeconds"] = window
    assert evaluate_routing(doc, _known(), set()) is None


def test_unknown_statistic_is_malformed():
    doc = _routing()
    doc["devices"][0]["outputs"][0]["statistics"] = {"median": "t"}
    assert _problem(doc) == [{"problem": "unknown_statistic", "name": "dev-a"}]


@pytest.mark.parametrize("name", ["mean", "sum", "min", "max", "last", "stddev"])
def test_every_known_statistic_passes(name):
    doc = _routing()
    doc["devices"][0]["outputs"][0]["statistics"] = {name: "t"}
    assert evaluate_routing(doc, _known(), set()) is None


def test_two_entries_publishing_the_same_key_is_malformed():
    doc = _routing()
    doc["devices"][0]["outputs"][1]["key"] = "t"  # "h" -> "t": the first entry publishes "t" too
    assert _problem(doc) == [{"problem": "duplicate_key", "name": "dev-a"}]


def test_a_statistic_key_colliding_with_a_plain_key_is_malformed():
    doc = _routing()
    doc["devices"][0]["outputs"][1]["key"] = "tMax"  # the first entry publishes "tMax" as a statistic
    assert _problem(doc) == [{"problem": "duplicate_key", "name": "dev-a"}]


def test_the_same_key_on_two_devices_is_allowed():
    doc = _routing()
    doc["devices"][1]["outputs"][0]["key"] = "t"  # dev-b is another device
    assert evaluate_routing(doc, _known(), set()) is None


def test_two_entries_with_the_same_key_but_different_statistics_are_malformed():
    doc = _routing()
    first, second = doc["devices"][0]["outputs"]
    first["key"], first["statistics"] = "t", {"mean": "tA"}
    second["key"], second["statistics"] = "t", {"mean": "tB"}
    assert _problem(doc) == [{"problem": "duplicate_key", "name": "dev-a"}]


def test_a_statistics_entrys_own_key_is_not_a_published_key():
    doc = _routing()
    first, second = doc["devices"][0]["outputs"]
    first["key"], first["statistics"] = "h", {"mean": "x"}
    second["key"], second["statistics"] = "k2", {"mean": "h"}  # "h" is published by this one only
    assert evaluate_routing(doc, _known(), set()) is None


def test_several_statistics_inside_one_entry_pass():
    doc = _routing()
    doc["devices"][0]["outputs"][0]["statistics"] = {"mean": "a", "last": "b", "sum": "c"}
    assert evaluate_routing(doc, _known(), set()) is None


def test_output_in_removed_and_devices():
    doc = _routing()
    doc["removed"].append(OUT_TEMP)
    r = evaluate_routing(doc, _known(), set())
    assert r is not None and r.reason == "duplicate_output"
    assert any(d.get("outputUid") == OUT_TEMP for d in r.details)


def test_output_twice_in_devices():
    doc = _routing()
    doc["devices"][1]["outputs"].append(dict(doc["devices"][0]["outputs"][0]))
    r = evaluate_routing(doc, _known(), set())
    assert r is not None and r.reason == "duplicate_output"


def test_unknown_sensor_or_output():
    doc = _routing()
    doc["devices"][0]["outputs"][0]["outputUid"] = "00000000-0000-4000-8000-0000000000aa"
    r = evaluate_routing(doc, _known(), set())
    assert r is not None and r.reason == "unknown_id"
    assert r.details[0]["outputUid"] == "00000000-0000-4000-8000-0000000000aa"

    doc = _routing()
    doc["devices"][0]["outputs"][0]["sensorUid"] = "00000000-0000-4000-8000-0000000000bb"
    r = evaluate_routing(doc, _known(), set())
    assert r is not None and r.reason == "unknown_id"
    assert r.details[0]["outputUid"] == OUT_TEMP

    # an output of another sensor is unknown under this sensor
    doc = _routing()
    doc["devices"].pop()
    doc["devices"][0]["outputs"][0]["outputUid"] = OUT_METER
    r = evaluate_routing(doc, _known(), set())
    assert r is not None and r.reason == "unknown_id"


def test_bad_external_id():
    doc = _routing()
    doc["devices"][0]["externalId"] = "a b"
    r = evaluate_routing(doc, _known(), set())
    assert r is not None and r.reason == "bad_external_id"
    assert r.details[0]["name"] == "a b"


def test_unknown_id_in_removed_is_ignored():
    assert OUT_REMOVED not in {o for s in _known().values() for o in s}
    assert evaluate_routing(_routing(), _known(), set()) is None


def test_omits_published():
    missing = {"00000000-0000-4000-8000-0000000000c1", "00000000-0000-4000-8000-0000000000c2"}
    published = {OUT_TEMP, OUT_HUM, OUT_METER, OUT_REMOVED} | missing
    r = evaluate_routing(_routing(), _known(), published)
    assert r is not None and r.reason == "omits_published"
    assert {d["outputUid"] for d in r.details} == missing
    assert len(r.details) == 2


def test_published_output_in_removed_is_accepted():
    assert evaluate_routing(_routing(), _known(), {OUT_TEMP, OUT_REMOVED}) is None


def test_first_failure_wins_in_procedure_order():
    doc = _routing()
    doc["devices"][0]["outputs"][0]["outputUid"] = "00000000-0000-4000-8000-0000000000aa"
    doc["devices"][1]["externalId"] = "a b"
    r = evaluate_routing(doc, _known(), {"00000000-0000-4000-8000-0000000000c1"})
    assert r is not None and r.reason == "unknown_id"
    doc["devices"][0]["outputs"][0]["outputUid"] = OUT_TEMP
    r = evaluate_routing(doc, _known(), {"00000000-0000-4000-8000-0000000000c1"})
    assert r is not None and r.reason == "bad_external_id"
    doc["devices"][1]["externalId"] = "dev-b"
    r = evaluate_routing(doc, _known(), {"00000000-0000-4000-8000-0000000000c1"})
    assert r is not None and r.reason == "omits_published"


def test_publications_of():
    p = publications_of(G["routing"], APIKEY)
    assert set(p) == {OUT_TEMP, OUT_HUM, OUT_METER}
    assert p[OUT_TEMP] == Publication(
        topic="/0123456789abcdef/dev-a/attrs", key="t", statistics={"max": "tMax", "mean": "t"}, window_s=60
    )
    assert p[OUT_METER].window_s is None
    assert p[OUT_METER].topic == "/0123456789abcdef/dev-b/attrs"


def _legacy() -> dict[str, Publication]:
    return publications_of(G["routing"], APIKEY)


def test_cutover_equal_passes():
    assert cutover_check(G["routing"], APIKEY, _legacy(), 60) is None


@pytest.mark.parametrize(
    "change",
    [
        {"key": "other"},
        {"statistics": {"mean": "t"}},
        {"window_s": 300},
        {"topic": "/0123456789abcdef/dev-z/attrs"},
    ],
)
def test_cutover_detects_key_statistics_window_and_topic_changes(change):
    legacy = _legacy()
    old = legacy[OUT_TEMP]
    legacy[OUT_TEMP] = Publication(
        topic=change.get("topic", old.topic),
        key=change.get("key", old.key),
        statistics=change.get("statistics", old.statistics),
        window_s=change.get("window_s", old.window_s),
    )
    r = cutover_check(G["routing"], APIKEY, legacy, 60)
    assert r is not None and r.reason == "cutover_mismatch"
    assert r.details[0]["outputUid"] == OUT_TEMP


def test_cutover_uses_default_window_when_document_has_none():
    legacy = _legacy()
    legacy[OUT_METER] = Publication(
        topic=legacy[OUT_METER].topic, key="waterConsumption", statistics={}, window_s=60
    )
    assert cutover_check(G["routing"], APIKEY, legacy, 60) is None
    r = cutover_check(G["routing"], APIKEY, legacy, 30)
    assert r is not None and r.reason == "cutover_mismatch"
    assert r.details[0]["outputUid"] == OUT_METER


def test_cutover_ignores_outputs_listed_in_removed():
    doc = _routing()
    legacy = _legacy()
    old = legacy[OUT_HUM]
    legacy[OUT_HUM] = Publication(old.topic, "changed", old.statistics, old.window_s)
    assert cutover_check(doc, APIKEY, legacy, 60) is not None
    doc["devices"][0]["outputs"] = [o for o in doc["devices"][0]["outputs"] if o["outputUid"] != OUT_HUM]
    doc["removed"].append(OUT_HUM)
    assert cutover_check(doc, APIKEY, legacy, 60) is None


def test_cutover_ignores_legacy_outputs_absent_from_document():
    legacy = _legacy()
    legacy["00000000-0000-4000-8000-0000000000d1"] = Publication("/x/y/attrs", "k", {}, None)
    assert cutover_check(G["routing"], APIKEY, legacy, 60) is None


def test_re_is_compiled_pattern():
    assert isinstance(EXTERNAL_ID_RE, re.Pattern)
