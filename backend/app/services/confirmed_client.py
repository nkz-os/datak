"""MQTT client that tells "the broker has it" from "somebody has it".

In MQTT 5 the confirmation of a QoS 1 message carries a reason. A broker that has no
subscriber for the message says so (0x10) and drops it; one that does not let the account
publish there answers 0x80 or above. aiomqtt ignores the reason; here it is an exception.
With MQTT 3.1.1 there is no reason, and every confirmation counts as received.

Two internals of aiomqtt 2.x are used (`_client` and `_on_publish`), hence the version
limit in pyproject.toml.
"""

from __future__ import annotations

import asyncio
from typing import Any

import aiomqtt
from paho.mqtt.client import MQTT_ERR_SUCCESS

# CONNACK of a broker that only speaks MQTT 3.
UNSUPPORTED_PROTOCOL = 0x84


class NotReceivedError(Exception):
    """Confirmed by the broker, received by nobody. The connection and the message are fine."""

    def __init__(self, code: int) -> None:
        super().__init__(f"reason code 0x{code:02x}")
        self.code = code


class ConfirmedClient(aiomqtt.Client):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._confirmations: dict[int, asyncio.Future[int]] = {}

    async def publish(
        self,
        /,
        topic: str,
        payload: Any = None,
        qos: int = 0,
        retain: bool = False,
        properties: Any = None,
        *args: Any,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> None:
        """As aiomqtt's; with QoS 1, raise NotReceivedError unless a subscriber took the message."""
        if qos != 1:
            await super().publish(topic, payload, qos, retain, properties, *args, timeout=timeout, **kwargs)
            return
        info = self._client.publish(topic, payload, qos, retain, properties, *args, **kwargs)
        if info.rc != MQTT_ERR_SUCCESS:
            raise aiomqtt.MqttCodeError(info.rc, "Could not publish message")
        confirmation: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self._confirmations[info.mid] = confirmation
        try:
            code = await asyncio.wait_for(confirmation, self.timeout if timeout is None else timeout)
        except TimeoutError:
            raise aiomqtt.MqttError("The broker did not confirm the message") from None
        finally:
            del self._confirmations[info.mid]
        if code:
            raise NotReceivedError(code)

    def _on_publish(self, client: Any, userdata: Any, mid: int, reason_code: Any, properties: Any) -> None:
        confirmation = self._confirmations.get(mid)
        if confirmation is None:
            super()._on_publish(client, userdata, mid, reason_code, properties)
        elif not confirmation.done():
            confirmation.set_result(int(reason_code.value))
