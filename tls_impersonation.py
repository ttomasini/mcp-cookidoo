"""Browser-TLS impersonation for Cookidoo's write endpoints.

Cookidoo serves its API behind an edge (Cloudflare) that fingerprints the
TLS / HTTP-2 handshake. A plain aiohttp/Python client is let through for
reads, login and endpoint discovery, but the *mutating* custom-recipe calls
(``POST``/``PATCH``/``DELETE`` on ``created-recipes/...``) are rejected at the
edge with a ``403`` HTML error page -- the request never reaches the
application. A client presenting a real browser's TLS fingerprint passes, and
the application answers normally (verified: plain -> 403, ``impersonate=chrome``
-> 200 on the identical request).

``cookidoo-api`` is built entirely on :class:`aiohttp.ClientSession`, so this
module keeps aiohttp for everything and transparently routes *only* the
mutating requests aimed at the Cookidoo API host through ``curl_cffi`` with a
Chrome fingerprint. It subclasses :class:`aiohttp.ClientSession` and overrides
:meth:`request`; the ``.get()``/``.post()`` helpers call the private
``_request`` internally, so the login flow -- which uses those helpers and one
``.request()`` call against the separate CIAM host -- is untouched. Reads go
through ``.request()`` with ``GET`` and are excluded by verb.

Set ``COOKIDOO_TLS_IMPERSONATE`` to pick the target (default ``chrome``) or to
``off`` (also ``""``/``none``/``false``/``0``) to disable and fall back to
plain aiohttp.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, cast

import aiohttp
from aiohttp import ClientResponseError, ClientSession, RequestInfo
from curl_cffi.requests import AsyncSession
from curl_cffi.requests import exceptions as curl_exceptions
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_DISABLED_VALUES = frozenset({"", "off", "none", "false", "0", "disable", "disabled", "no"})

# Request timeout (seconds) for the impersonated write calls. Writes are quick;
# this only guards against a hung connection, mirroring aiohttp's own default
# being generous rather than absent.
_WRITE_TIMEOUT_S = 60.0


def impersonation_target() -> str | None:
    """Return the configured ``curl_cffi`` impersonate target, or None if disabled.

    Unset defaults to ``chrome`` (impersonation on). Setting the variable to a blank
    value or to one of ``off``/``none``/``false``/``0``/``disable``/``disabled``/``no``
    turns it off; any other value is used as the impersonate target verbatim.
    """
    raw = os.getenv("COOKIDOO_TLS_IMPERSONATE")
    if raw is None:
        return "chrome"
    return None if raw.strip().lower() in _DISABLED_VALUES else raw.strip()


def _host_of(url: Any) -> str | None:
    """The host of a yarl URL or a URL string."""
    return (url if isinstance(url, URL) else URL(str(url))).host


class _CurlResponseAdapter:
    """Expose the subset of the aiohttp response API that ``_request_json`` uses.

    ``cookidoo_api`` reads ``.status``, awaits ``.text()``/``.json()`` and calls
    ``.raise_for_status()``; nothing else on the response is touched for the
    write endpoints (response headers are only read in the login flow, which is
    never impersonated).
    """

    def __init__(self, response: Any, method: str, url: URL) -> None:
        self._response = response
        self._method = method
        self._url = url

    @property
    def status(self) -> int:
        return self._response.status_code

    async def text(self) -> str:
        return self._response.text

    async def json(self, *args: Any, **kwargs: Any) -> Any:
        return self._response.json()

    def raise_for_status(self) -> None:
        status = self._response.status_code
        if status < 400:
            return
        request_info = RequestInfo(
            url=self._url,
            method=self._method,
            headers=CIMultiDictProxy(CIMultiDict()),
            real_url=self._url,
        )
        raise ClientResponseError(
            request_info,
            (),
            status=status,
            message=self._response.reason or "",
            headers=None,
        )


class _ImpersonatedRequestContextManager:
    """Async context manager mirroring aiohttp's ``_RequestContextManager``.

    Performs one ``curl_cffi`` request on ``__aenter__`` and maps its failures
    onto the aiohttp exception types that ``cookidoo_api`` already handles, so
    the surrounding error pipeline (including ``security.network_cause``) sees
    the same errors it would from a native aiohttp call.
    """

    def __init__(
        self, session: ImpersonatingClientSession, method: str, url: URL, kwargs: dict[str, Any]
    ) -> None:
        self._session = session
        self._method = method
        self._url = url
        self._kwargs = kwargs

    async def __aenter__(self) -> _CurlResponseAdapter:
        curl_session = await self._session.ensure_curl_session()
        try:
            response = await curl_session.request(
                cast(Any, self._method),
                str(self._url),
                params=self._kwargs.get("params"),
                json=self._kwargs.get("json"),
                data=self._kwargs.get("data"),
                headers=self._kwargs.get("headers"),
                timeout=_WRITE_TIMEOUT_S,
            )
        except curl_exceptions.Timeout as error:
            # Mapped to the builtin TimeoutError that cookidoo_api catches as
            # "connection timeout".
            raise TimeoutError(str(error)) from error
        except curl_exceptions.RequestException as error:
            # Any other transport failure: surface as an aiohttp ClientError so
            # cookidoo_api wraps it as a request exception, like a native call.
            raise aiohttp.ClientConnectionError(str(error)) from error
        return _CurlResponseAdapter(response, self._method, self._url)

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class ImpersonatingClientSession(ClientSession):
    """An aiohttp session that routes mutating API-host writes via ``curl_cffi``.

    Only ``POST``/``PUT``/``PATCH``/``DELETE`` requests whose host matches
    ``api_host`` are impersonated; every other request -- reads, login, endpoint
    discovery -- uses the normal aiohttp path unchanged.
    """

    def __init__(self, *args: Any, api_host: str, impersonate: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._api_host = api_host
        self._impersonate = impersonate
        self._curl_session: AsyncSession | None = None
        self._curl_lock = asyncio.Lock()

    async def ensure_curl_session(self) -> AsyncSession:
        """The pooled browser-impersonating curl session, created once on first use.

        The lock serializes the lazy creation so that concurrent first writes share a
        single curl session rather than each building (and leaking) their own.
        """
        async with self._curl_lock:
            if self._curl_session is None:
                # trust_env keeps the egress-proxy support new_session relies on;
                # verify keeps TLS certificate verification on (both default True).
                self._curl_session = AsyncSession(
                    impersonate=cast(Any, self._impersonate), trust_env=True, verify=True
                )
        return self._curl_session

    def _should_impersonate(self, method: str, url: Any) -> bool:
        return method.upper() in _MUTATING_METHODS and _host_of(url) == self._api_host

    def request(self, method: str, url: Any, **kwargs: Any) -> Any:
        if self._should_impersonate(method, url):
            target = url if isinstance(url, URL) else URL(str(url))
            return _ImpersonatedRequestContextManager(self, method.upper(), target, kwargs)
        return super().request(method, url, **kwargs)

    async def close(self) -> None:
        if self._curl_session is not None:
            curl_session, self._curl_session = self._curl_session, None
            try:
                await curl_session.close()
            finally:
                await super().close()
            return
        await super().close()
