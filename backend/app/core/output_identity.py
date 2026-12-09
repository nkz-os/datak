"""Output identifiers of a sensor's registers across an edit.

An edit replaces every register row, so identity is carried over explicitly: by the
``output_uid`` the client sent back, else by register name, else a fresh UUID4.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from typing import Any

DUPLICATE_NAMES_MESSAGE = "Register names must be unique within a sensor"
FOREIGN_UID_MESSAGE = "output_uid belongs to another sensor"


class OutputIdentityError(ValueError):
    """The incoming registers cannot be given identifiers (message is safe to return)."""


def check_unique_names(names: Sequence[str]) -> None:
    if len(set(names)) != len(names):
        raise OutputIdentityError(DUPLICATE_NAMES_MESSAGE)


def assign_output_uids(
    existing: Sequence[tuple[str, str | None]],
    incoming: Sequence[Mapping[str, Any]],
    foreign_uids: Collection[str] = (),
) -> list[str]:
    """Return one output_uid per incoming register, in order.

    ``existing`` holds (name, output_uid) of the sensor's current registers;
    ``foreign_uids`` those among the incoming uids that belong to another sensor.
    Raises OutputIdentityError on a duplicate name or a foreign uid.
    """
    check_unique_names([str(reg["name"]) for reg in incoming])

    own_uids = {uid for _, uid in existing if uid}
    result: list[str | None] = [None] * len(incoming)
    claimed: set[str] = set()

    # 1) The uid the client sent back, when it is one of this sensor's.
    for index, reg in enumerate(incoming):
        sent = reg.get("output_uid")
        if not sent:
            continue
        if sent in foreign_uids:
            raise OutputIdentityError(FOREIGN_UID_MESSAGE)
        if sent in own_uids and sent not in claimed:
            result[index] = sent
            claimed.add(sent)

    # 2) Otherwise the register of the same name, if its uid is still free.
    by_name: dict[str, list[str]] = {}
    for name, uid in existing:
        if uid:
            by_name.setdefault(name, []).append(uid)
    for index, reg in enumerate(incoming):
        if result[index] is not None:
            continue
        for uid in by_name.get(str(reg["name"]), []):
            if uid not in claimed:
                result[index] = uid
                claimed.add(uid)
                break

    # 3) Anything left is a new output.
    return [uid if uid is not None else str(uuid.uuid4()) for uid in result]
