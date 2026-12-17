"""What a QoS 1 confirmation says, against a broker that answers byte by byte what the test wants."""

from __future__ import annotations

import asyncio
import contextlib

import aiomqtt
import pytest

from app.services.confirmed_client import ConfirmedClient, NotReceivedError

V5, V311 = aiomqtt.ProtocolVersion.V5, aiomqtt.ProtocolVersion.V311


@contextlib.asynccontextmanager
async def _client(protocol, puback=None):
    """`puback`: what follows the message id in the confirmation; None, no confirmation."""

    async def broker(reader, writer):
        await reader.read(1024)
        writer.write(b"\x20\x03\x00\x00\x00" if protocol is V5 else b"\x20\x02\x00\x00")
        while packet := await reader.read(1024):
            if packet[0] >> 4 == 3 and packet[0] & 0x06 and puback is not None:
                at = 4 + packet[3]  # fixed header, length of the topic, topic
                writer.write(bytes([0x40, 2 + len(puback)]) + packet[at:at + 2] + puback)
        writer.close()

    server = await asyncio.start_server(broker, "127.0.0.1", 0)
    try:
        async with ConfirmedClient("127.0.0.1", server.sockets[0].getsockname()[1], protocol=protocol, timeout=2) as c:
            yield c
    finally:
        server.close()


@pytest.mark.parametrize("puback", [b"", b"\x00", b"\x00\x00"])
async def test_received(puback):
    async with _client(V5, puback) as c:
        await c.publish("a/b", "x", qos=1)


@pytest.mark.parametrize("code", [0x10, 0x87])
async def test_confirmed_and_received_by_nobody(code):
    async with _client(V5, bytes([code])) as c:
        with pytest.raises(NotReceivedError) as e:
            await c.publish("a/b", "x", qos=1)
        assert e.value.code == code


async def test_with_mqtt_3_1_1_every_confirmation_counts():
    async with _client(V311, b"") as c:
        await c.publish("a/b", "x", qos=1)


async def test_without_a_confirmation_it_is_a_connection_error():
    async with _client(V5) as c:
        with pytest.raises(aiomqtt.MqttError):
            await c.publish("a/b", "x", qos=1, timeout=0.1)
        assert c._confirmations == {}


async def test_without_a_connection_it_is_a_connection_error():
    async with _client(V5, b"") as c:
        pass
    with pytest.raises(aiomqtt.MqttError):
        await c.publish("a/b", "x", qos=1, timeout=0.1)


async def test_qos_0_waits_for_nothing():
    async with _client(V5) as c:
        await c.publish("a/b", "x", timeout=1)
