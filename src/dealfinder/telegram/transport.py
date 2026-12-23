"""The only file that talks to Telegram, and it can talk to nothing else.

The token is part of the request URL, and httpx logs URLs and attaches them to its exceptions. So
the client only ever sees URLs without it; `_TelegramOnly`, below all of that, puts it in.
"""

import json
import ssl
from collections.abc import Mapping
from urllib.parse import quote

import httpx
import truststore
from pydantic import SecretStr

from contracts.errors import DeliveryUnknown, NotDelivered

HOST = "api.telegram.org"
# These fail before any byte of the request leaves.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)


class RefusedHost(NotDelivered):
    """Something tried to reach a host other than Telegram's."""


class Rejected(NotDelivered):
    """Telegram answered with a 4xx error, so it did nothing."""

    def __init__(self, message: str, status: int, retry_after: int) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after  # seconds; 0 = not given


class _TelegramOnly(httpx.AsyncBaseTransport):
    """Every request passes here, redirects included."""

    def __init__(self, token: SecretStr, inner: httpx.AsyncBaseTransport) -> None:
        self._token = token
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (url.scheme, url.host, url.port) != ("https", HOST, None):
            raise RefusedHost("refused a request to a host that is not Telegram's")
        token = quote(self._token.get_secret_value().strip(), safe=":")
        return await self._inner.handle_async_request(
            httpx.Request(
                request.method,
                url.copy_with(raw_path=f"/bot{token}".encode() + url.raw_path),
                headers=request.headers,
                stream=request.stream,
                extensions=request.extensions,
            )
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


class Api:
    def __init__(self, token: SecretStr, inner: httpx.AsyncBaseTransport | None = None) -> None:
        # No connection is kept for reuse: after the Mac slept, an old one would be dead, and
        # sending on it would end as DeliveryUnknown, a lost alert. A new one fails cleanly.
        # Certificates are checked against the Mac's own list, as browsers do. A managed Mac may
        # have a gateway that signs traffic anew, which the public list in httpx does not know.
        inner = inner or httpx.AsyncHTTPTransport(
            verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=0),
        )
        self._client = httpx.AsyncClient(
            transport=_TelegramOnly(token, inner), follow_redirects=False, trust_env=False
        )

    async def call(
        self,
        method: str,
        params: Mapping[str, object],
        *,
        photo: tuple[bytes, str] | None = None,
        read_timeout: float = 30.0,
    ) -> object:
        """The `result` field. `photo` is (bytes, media type). Raises Rejected or NotDelivered if
        Telegram certainly did nothing, DeliveryUnknown for everything unclear."""
        url = f"https://{HOST}/{method}"
        timeout = httpx.Timeout(20.0, read=read_timeout)
        try:
            if photo is None:
                response = await self._client.post(url, json=dict(params), timeout=timeout)
            else:
                fields = {
                    k: v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
                    for k, v in params.items()
                }
                files = {"photo": ("photo", *photo)}
                response = await self._client.post(url, data=fields, files=files, timeout=timeout)
        except _NOT_SENT as e:
            raise NotDelivered(f"{method}: no connection ({type(e).__name__})") from None
        except httpx.HTTPError as e:
            raise DeliveryUnknown(f"{method}: broke off ({type(e).__name__})") from None

        status = response.status_code
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        if status == 200 and body.get("ok") is True:
            return body.get("result")
        if 400 <= status < 500:
            parameters = body.get("parameters")
            wait = parameters.get("retry_after") if isinstance(parameters, dict) else None
            raise Rejected(
                f"{method}: {status} {str(body.get('description', ''))[:200]}",
                status,
                wait if isinstance(wait, int) else 0,
            )
        raise DeliveryUnknown(f"{method}: unclear answer, status {status}")
