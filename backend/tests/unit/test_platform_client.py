"""Platform link HTTP client, exercised only through httpx.MockTransport."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.services import platform_client
from app.services.platform_client import PlatformClient, PlatformError, normalise_platform_url

G = json.loads((Path(__file__).parents[1] / "data" / "platform_link_golden.json").read_text())
BASE = "https://platform.example"
PREFIX = "/api/datalogger-link/v1"
CREDENTIAL = "nkz_dl_fake-credential-for-tests"
CODE = "NKZ-AAAA-BBBB-CCCC-DDDD"
SOFTWARE = {"name": "datak", "version": "0.0.0"}


def make_client(handler: Any, credential: str | None = CREDENTIAL) -> PlatformClient:
    return PlatformClient(BASE, credential, transport=httpx.MockTransport(handler))


def test_url_must_be_https():
    for bad in ("http://x", "x", "", "https://", "ftp://x.example"):
        with pytest.raises(ValueError, match="The platform address must start with https://"):
            normalise_platform_url(bad)
    assert normalise_platform_url("https://api.example.org/") == "https://api.example.org"
    assert normalise_platform_url("  https://api.example.org  ") == "https://api.example.org"


async def test_pair_posts_code_and_returns_body():
    seen: list[httpx.Request] = []
    reply = {"dataloggerId": "dl-a", "credential": CREDENTIAL, "apikey": "k"}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=reply)

    async with make_client(handler, credential=None) as client:
        body = await client.pair(CODE, "install-a", None, SOFTWARE)
    assert body == reply
    (request,) = seen
    assert request.method == "POST"
    assert request.url.path == f"{PREFIX}/pair"
    assert "x-datalogger-credential" not in request.headers
    assert "authorization" not in request.headers
    assert json.loads(request.content) == {
        "code": CODE,
        "installId": "install-a",
        "mqttUsername": None,
        "software": SOFTWARE,
    }


async def test_pair_failure_maps_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "pairing_failed"})

    async with make_client(handler, credential=None) as client:
        with pytest.raises(PlatformError) as caught:
            await client.pair(CODE, "install-a", None, SOFTWARE)
    err = caught.value
    assert (err.status, err.error, err.reason) == (401, "pairing_failed", None)
    assert CODE not in str(err)


async def test_credentialed_calls_send_only_the_credential():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/declaration"):
            return httpx.Response(200, json={"hash": "h"})
        if request.url.path.endswith("/routing"):
            return httpx.Response(200, json={"status": "none"})
        return httpx.Response(204)

    async with make_client(handler) as client:
        await client.put_declaration(G["declaration"])
        await client.get_routing(None, None, "d")
        await client.post_applied({"version": 1, "hash": "h", "result": "applied"})
    assert [r.method for r in seen] == ["PUT", "GET", "POST"]
    for request in seen:
        assert "authorization" not in request.headers
        assert request.headers["x-datalogger-credential"] == CREDENTIAL
        assert CREDENTIAL not in str(request.url)
    assert seen[0].headers["content-type"] == "application/json"
    assert seen[2].headers["content-type"] == "application/json"


async def test_credentialed_call_without_credential_does_not_send():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request may be sent")

    async with make_client(handler, credential=None) as client:
        with pytest.raises(PlatformError) as caught:
            await client.get_routing(None, None, "d")
    assert caught.value.error == "no_credential"


async def test_declaration_body_is_canonical_and_hash_returned():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"hash": G["declarationHash"]})

    # Key order scrambled on purpose: the bytes sent must still be canonical.
    scrambled = dict(reversed(list(G["declaration"].items())))
    async with make_client(handler) as client:
        returned = await client.put_declaration(scrambled)
    assert returned == G["declarationHash"]
    (request,) = seen
    assert request.url.path == f"{PREFIX}/declaration"
    assert hashlib.sha256(request.content).hexdigest() == G["declarationHash"]


async def test_declaration_rejection_carries_reason():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422, json={"error": "declaration_rejected", "reason": "too_many_sensors"}
        )

    async with make_client(handler) as client:
        with pytest.raises(PlatformError) as caught:
            await client.put_declaration(G["declaration"])
    err = caught.value
    assert (err.status, err.error, err.reason) == (422, "declaration_rejected", "too_many_sensors")
    assert CREDENTIAL not in str(err)


async def test_routing_query_parameters():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "unchanged"})

    async with make_client(handler) as client:
        assert await client.get_routing(3, "hash-a", "decl-a") == {"status": "unchanged"}
        await client.get_routing(None, None, "decl-a")
    assert seen[0].url.path == f"{PREFIX}/routing"
    assert dict(seen[0].url.params) == {"version": "3", "hash": "hash-a", "declarationHash": "decl-a"}
    assert dict(seen[1].url.params) == {"declarationHash": "decl-a"}


async def test_post_applied_sends_report():
    seen: list[httpx.Request] = []
    report = {"version": 2, "hash": "h", "result": "rejected", "reason": "malformed", "details": []}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    async with make_client(handler) as client:
        assert await client.post_applied(report) is None
    assert seen[0].url.path == f"{PREFIX}/applied"
    assert json.loads(seen[0].content) == report


async def test_network_error_is_unreachable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom " + CREDENTIAL, request=request)

    async with make_client(handler) as client:
        for call in (
            client.get_routing(None, None, "d"),
            client.pair(CODE, "i", None, SOFTWARE),
        ):
            with pytest.raises(PlatformError) as caught:
                await call
            err = caught.value
            assert (err.status, err.error, err.reason) == (None, "unreachable", None)
            assert CREDENTIAL not in str(err) and CODE not in str(err)


async def test_timeout_is_unreachable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    async with make_client(handler) as client:
        with pytest.raises(PlatformError) as caught:
            await client.post_applied({})
    assert (caught.value.status, caught.value.error) == (None, "unreachable")


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, content=b"<html>" + CREDENTIAL.encode() + b"</html>"),
        httpx.Response(500, json=["not", "an", "object"]),
        httpx.Response(500, json={"message": "no error key"}),
        httpx.Response(500, json={"error": 7}),
        httpx.Response(302, headers={"location": "https://elsewhere.example/"}),
    ],
)
async def test_unexpected_error_bodies(response: httpx.Response):
    async with make_client(lambda request: response) as client:
        with pytest.raises(PlatformError) as caught:
            await client.get_routing(None, None, "d")
    err = caught.value
    assert (err.error, err.reason) == ("unexpected_response", None)
    assert err.status == response.status_code
    assert CREDENTIAL not in str(err)


async def test_error_and_reason_are_capped_and_typed():
    long = "x" * 500

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"error": long, "reason": {"nested": "no"}})

    async with make_client(handler) as client:
        with pytest.raises(PlatformError) as caught:
            await client.put_declaration(G["declaration"])
    err = caught.value
    assert err.error == "x" * 64
    assert err.reason is None
    assert len(str(err)) < 200


async def test_redirect_is_not_followed():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(307, headers={"location": "https://elsewhere.example/x"})

    async with make_client(handler) as client:
        with pytest.raises(PlatformError) as caught:
            await client.put_declaration(G["declaration"])
    assert caught.value.status == 307
    assert len(calls) == 1


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b'"text"', b""])
async def test_success_with_unexpected_body(body: bytes):
    async with make_client(lambda request: httpx.Response(200, content=body)) as client:
        for call in (
            client.get_routing(None, None, "d"),
            client.pair(CODE, "i", None, SOFTWARE),
            client.put_declaration(G["declaration"]),
        ):
            with pytest.raises(PlatformError) as caught:
                await call
            assert (caught.value.status, caught.value.error) == (200, "unexpected_response")


async def test_declaration_response_without_string_hash():
    async with make_client(lambda request: httpx.Response(200, json={"hash": 5})) as client:
        with pytest.raises(PlatformError) as caught:
            await client.put_declaration(G["declaration"])
    assert caught.value.error == "unexpected_response"


def test_client_verifies_certificates(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}
    real = httpx.AsyncClient

    def spy(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        captured.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(platform_client.httpx, "AsyncClient", spy)
    client = PlatformClient(BASE, CREDENTIAL)
    asyncio.run(client.aclose())
    assert captured["verify"] is True
    assert captured["trust_env"] is False
    assert captured["follow_redirects"] is False
    assert captured["timeout"] == 15.0

    import inspect

    for fn in (PlatformClient.__init__, normalise_platform_url):
        names = set(inspect.signature(fn).parameters)
        assert not {n for n in names if "verify" in n or "insecure" in n or "ssl" in n}


def test_plain_http_base_url_is_refused():
    with pytest.raises(ValueError):
        PlatformClient("http://platform.example", CREDENTIAL)


async def test_client_is_closeable():
    client = make_client(lambda request: httpx.Response(204))
    await client.aclose()
    async with make_client(lambda request: httpx.Response(204)):
        pass


@pytest.mark.parametrize(
    "bad",
    [
        "https://platform.example:abc",
        "https://platform.example:99999",
        "https://platform.example?",
        "https://platform.example#",
        "https://platform.example/?",
        "https://platform.example?a=1",
        "https://" + "user:pw" + "@" + "platform.example",
    ],
)
def test_bad_base_urls_are_refused(bad: str):
    with pytest.raises(ValueError, match="The platform address must start with https://") as caught:
        PlatformClient(bad, CREDENTIAL)
    assert "pw" not in str(caught.value)


@pytest.mark.parametrize(
    "exc",
    [httpx.InvalidURL("bad SECRET url"), RuntimeError("bad SECRET"), httpx.StreamConsumed()],
)
async def test_any_send_failure_is_unreachable(exc: Exception):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    async with make_client(handler) as client:
        with pytest.raises(PlatformError) as caught:
            await client.get_routing(None, None, "d")
    err = caught.value
    assert (err.status, err.error, err.reason) == (None, "unreachable", None)
    assert "SECRET" not in str(err)
    assert err.__cause__ is None and err.__suppress_context__


# --- bounds: one call has a deadline and a size cap -------------------------------


class _Stream(httpx.AsyncByteStream):
    def __init__(self, chunks: Any) -> None:
        self._chunks = chunks
        self.served = 0

    async def __aiter__(self) -> Any:
        async for chunk in self._chunks:
            self.served += len(chunk)
            yield chunk


class _StreamTransport(httpx.AsyncBaseTransport):
    def __init__(self, status: int, chunks: Any, headers: dict[str, str] | None = None) -> None:
        self.stream = _Stream(chunks)
        self._status, self._headers = status, headers or {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(self._status, headers=self._headers, stream=self.stream)


async def _dribble() -> Any:
    while True:  # a byte at a time, forever, each well inside the per-phase timeout
        await asyncio.sleep(0)
        yield b" "


async def _blocks(total: int, size: int = 65536) -> Any:
    sent = 0
    while sent < total:
        yield b"x" * size
        sent += size


async def test_a_slow_trickle_ends_at_the_overall_deadline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(platform_client, "DEADLINE_SECONDS", 0.05)
    transport = _StreamTransport(200, _dribble())
    async with PlatformClient(BASE, CREDENTIAL, transport=transport) as client:
        with pytest.raises(PlatformError) as caught:
            await client.get_routing(None, None, "d")
    assert (caught.value.status, caught.value.error, caught.value.reason) == (None, "unreachable", None)


async def test_a_prompt_answer_is_not_cut_by_the_deadline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(platform_client, "DEADLINE_SECONDS", 5.0)
    async with make_client(lambda request: httpx.Response(200, json={"status": "none"})) as client:
        assert await client.get_routing(None, None, "d") == {"status": "none"}


@pytest.mark.parametrize("status", [200, 500])
async def test_an_oversized_body_is_refused_without_buffering_the_rest(status: int):
    transport = _StreamTransport(status, _blocks(50 * 1024 * 1024))
    async with PlatformClient(BASE, CREDENTIAL, transport=transport) as client:
        with pytest.raises(PlatformError) as caught:
            await client.get_routing(None, None, "d")
    assert (caught.value.status, caught.value.error, caught.value.reason) == (status, "unexpected_response", None)
    assert platform_client.MAX_RESPONSE_BYTES < transport.stream.served <= platform_client.MAX_RESPONSE_BYTES + 65536


async def test_a_declared_oversized_body_is_refused_before_reading():
    transport = _StreamTransport(
        200, _blocks(10), headers={"content-length": str(platform_client.MAX_RESPONSE_BYTES + 1)}
    )
    async with PlatformClient(BASE, CREDENTIAL, transport=transport) as client:
        with pytest.raises(PlatformError) as caught:
            await client.get_routing(None, None, "d")
    assert caught.value.error == "unexpected_response" and transport.stream.served == 0


async def test_a_body_exactly_at_the_cap_is_read():
    body = b'{"status":"none","pad":"' + b"x" * (platform_client.MAX_RESPONSE_BYTES - 40) + b'"}'
    assert len(body) <= platform_client.MAX_RESPONSE_BYTES
    async with make_client(lambda request: httpx.Response(200, content=body)) as client:
        assert (await client.get_routing(None, None, "d"))["status"] == "none"


async def test_every_call_asks_for_an_uncompressed_body():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "none"})

    async with make_client(handler) as client:
        await client.get_routing(None, None, "d")
    assert seen[0].headers["accept-encoding"] == "identity"
