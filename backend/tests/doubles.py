"""Test doubles shared by several test files."""

from __future__ import annotations

import asyncio
from typing import Any


class QuietMqtt:
    """The part of an aiomqtt client that only listens: no message ever comes."""

    @property
    def messages(self) -> QuietMqtt:
        return self

    def __aiter__(self) -> QuietMqtt:
        return self

    async def __anext__(self) -> Any:
        await asyncio.Event().wait()
