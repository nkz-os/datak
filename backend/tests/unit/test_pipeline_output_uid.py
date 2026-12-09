"""The pipeline hands the output identifier to the northbound publisher."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services import telemetry_pipeline as tp
from app.services.orchestrator import orchestrator


@pytest.fixture
def pipeline(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(tp.buffer_queue, "add", AsyncMock())
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(tp.cloud_sync, "send_reading", send)
    monkeypatch.setitem(orchestrator._value_output_uids, 7, "value-uid-a")
    p = tp.TelemetryPipeline()
    p._running = True
    p.send = send  # type: ignore[attr-defined]
    return p


async def test_register_reading_carries_its_output_uid(pipeline: Any) -> None:
    ctx = {"register_id": 1, "name": "temp", "output_uid": "out-uid-a", "twin_attribute": "t"}
    await pipeline._handle_value(7, 1.0, 2.0, datetime(2026, 1, 1, tzinfo=UTC), ctx)
    assert pipeline.send.call_args.kwargs["output_uid"] == "out-uid-a"


async def test_reading_without_register_carries_the_stored_value_output_uid(pipeline: Any) -> None:
    await pipeline._handle_value(7, 1.0, 2.0, datetime(2026, 1, 1, tzinfo=UTC))
    assert pipeline.send.call_args.kwargs["output_uid"] == "value-uid-a"
