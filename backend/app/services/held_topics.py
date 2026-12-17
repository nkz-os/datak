"""Topics the broker confirms and nobody receives, and when to try each of them again.

A topic is tried again after 5 s, then 10, 20, 40 and every 60. When one is received again,
whoever was missing is probably back for all: the others get one try ahead of time. Only
one until their next turn, so those that never come back do not use up the send rate.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

_FIRST_WAIT_S = 5.0
_MAX_WAIT_S = 60.0
_AT_ONCE = -math.inf


@dataclass(frozen=True)
class Held:
    refused: bool  # the account may not publish there; otherwise, nobody is subscribed
    since: float  # wall clock
    wait_s: float
    next_try: float  # monotonic clock
    hurried: bool = False  # the last try was ahead of time, and failed


class HeldTopics:
    def __init__(self) -> None:
        self._held: dict[str, Held] = {}

    def __bool__(self) -> bool:
        return bool(self._held)

    def topics(self) -> set[str]:
        return set(self._held)

    def waiting(self, now: float) -> set[str]:
        return {t for t, h in self._held.items() if h.next_try > now}

    def hold(self, topic: str, refused: bool, now: float, wall: float) -> bool:
        """A message got no receiver. Returns whether that, or the reason, is new."""
        before = self._held.get(topic)
        wait_s = min(before.wait_s * 2, _MAX_WAIT_S) if before else _FIRST_WAIT_S
        self._held[topic] = Held(
            refused, before.since if before else wall, wait_s, now + wait_s,
            hurried=before is not None and before.next_try == _AT_ONCE,
        )
        return before is None or before.refused != refused

    def release(self, topic: str) -> Held | None:
        """A message was received. Returns what was held, if it was."""
        released = self._held.pop(topic, None)
        if released is not None:
            self._held = {t: h if h.hurried else replace(h, next_try=_AT_ONCE) for t, h in self._held.items()}
        return released

    def retry_all(self) -> None:
        """A new connection: everything may be different."""
        self._held = {t: replace(h, next_try=_AT_ONCE) for t, h in self._held.items()}

    def forget_due(self, now: float) -> None:
        """Those whose turn came and have nothing left to send."""
        self._held = {t: h for t, h in self._held.items() if h.next_try > now}

    def since(self, refused: bool) -> list[float]:
        return [h.since for h in self._held.values() if h.refused is refused]
