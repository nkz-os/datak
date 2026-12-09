"""HTTPS client for the platform link (wire contract v1).

Four calls and nothing else: no storage, no background task, no retry. The
caller decides when to try again. Safety properties:

* the platform is reached only over ``https://``;
* certificates are always verified and nothing can turn that off;
* redirects are never followed;
* the logger credential travels only in ``X-Datalogger-Credential``, never in
  a URL, a log line or an exception message;
* an error body from the platform is reduced to short ``error`` and ``reason``
  strings.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

import httpx

API_PATH = "/api/datalogger-link/v1"
CREDENTIAL_HEADER = "X-Datalogger-Credential"
TIMEOUT_SECONDS = 15.0
_MAX_TEXT = 64
_URL_ERROR = "The platform address must start with https://"


class PlatformError(Exception):
    """A failed call. ``status`` is None when no response was received."""

    def __init__(self, status: int | None, error: str, reason: str | None = None) -> None:
        self.status = status
        self.error = error
        self.reason = reason
        super().__init__(f"platform error: status={status} error={error} reason={reason}")


def normalise_platform_url(text: str) -> str:
    """Trim, drop a trailing slash, require ``https`` and a host."""
    raw = text.strip()
    # Raw text: a bare "?" or "#" has an empty query or fragment after parsing.
    if "?" in raw or "#" in raw:
        raise ValueError(_URL_ERROR)
    value = raw.rstrip("/")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        parts.port  # noqa: B018  (raises ValueError for a bad or out-of-range port)
    except ValueError:
        raise ValueError(_URL_ERROR) from None
    if parts.scheme != "https" or not host or parts.username or parts.password:
        raise ValueError(_URL_ERROR)
    return value


def _short(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value[:_MAX_TEXT]
    return None


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


class PlatformClient:
    def __init__(
        self,
        base_url: str,
        credential: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base = normalise_platform_url(base_url)
        self._credential = credential
        self._client = httpx.AsyncClient(
            # The environment must not change which certificates are trusted
            # or where the credential is sent.
            verify=True,
            trust_env=False,
            timeout=TIMEOUT_SECONDS,
            follow_redirects=False,
            transport=transport,
        )

    async def __aenter__(self) -> PlatformClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _url(self, name: str) -> str:
        return f"{self._base}{API_PATH}/{name}"

    def _credential_headers(self) -> dict[str, str]:
        if not self._credential:
            raise PlatformError(None, "no_credential", None)
        return {CREDENTIAL_HEADER: self._credential, "Content-Type": "application/json"}

    async def _send(
        self,
        method: str,
        name: str,
        *,
        headers: dict[str, str],
        content: bytes | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        try:
            response = await self._client.request(
                method, self._url(name), headers=headers, content=content, params=params
            )
        except Exception:  # CancelledError is a BaseException and passes through
            # Any failure while sending or reading, dropped on purpose: the
            # original message may carry request detail.
            raise PlatformError(None, "unreachable", None) from None
        if not response.is_success:
            body = _json_object(response)
            error = _short(body.get("error")) if body is not None else None
            if body is None or error is None:
                raise PlatformError(response.status_code, "unexpected_response", None)
            raise PlatformError(response.status_code, error, _short(body.get("reason")))
        return response

    @staticmethod
    def _ok_object(response: httpx.Response) -> dict[str, Any]:
        body = _json_object(response)
        if body is None:
            raise PlatformError(response.status_code, "unexpected_response", None)
        return body

    async def pair(
        self,
        code: str,
        install_id: str,
        mqtt_username: str | None,
        software: dict[str, str],
    ) -> dict[str, Any]:
        payload = {
            "code": code,
            "installId": install_id,
            "mqttUsername": mqtt_username,
            "software": software,
        }
        response = await self._send(
            "POST",
            "pair",
            headers={"Content-Type": "application/json"},
            content=json.dumps(payload).encode("utf-8"),
        )
        return self._ok_object(response)

    async def put_declaration(self, doc: dict[str, Any]) -> str:
        # Same serialisation as canonical_hash, so the platform hashes what we hash.
        raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        response = await self._send(
            "PUT", "declaration", headers=self._credential_headers(), content=raw.encode("utf-8")
        )
        digest = self._ok_object(response).get("hash")
        if not isinstance(digest, str) or not digest:
            raise PlatformError(response.status_code, "unexpected_response", None)
        return digest

    async def get_routing(
        self, version: int | None, doc_hash: str | None, declaration_hash: str
    ) -> dict[str, Any]:
        params: dict[str, str] = {"declarationHash": declaration_hash}
        if version is not None:
            params["version"] = str(version)
        if doc_hash is not None:
            params["hash"] = doc_hash
        response = await self._send(
            "GET", "routing", headers=self._credential_headers(), params=params
        )
        return self._ok_object(response)

    async def post_applied(self, report: dict[str, Any]) -> None:
        await self._send(
            "POST",
            "applied",
            headers=self._credential_headers(),
            content=json.dumps(report).encode("utf-8"),
        )
