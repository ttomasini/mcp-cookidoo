"""Browser-TLS impersonation for Cookidoo's write endpoints (tls_impersonation)."""

import asyncio
from types import SimpleNamespace

import aiohttp
import pytest
from curl_cffi.requests import exceptions as curl_exceptions
from yarl import URL

import cookidoo_service
import tls_impersonation
from cookidoo_service import _api_host_of, new_session
from security import network_cause
from tls_impersonation import (
    ImpersonatingClientSession,
    _CurlResponseAdapter,
    _host_of,
    impersonation_target,
)

API_HOST = "cookidoo.de"
WRITE_URL = f"https://{API_HOST}/created-recipes/de-DE/01ABC"


class FakeCurlResponse:
    def __init__(self, status_code=200, text="{}", reason="OK", payload=None):
        self.status_code = status_code
        self.text = text
        self.reason = reason
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class FakeCurlSession:
    """Stand-in for curl_cffi's AsyncSession, recording the one request it gets."""

    def __init__(self, response=None, error=None):
        self._response = response or FakeCurlResponse()
        self._error = error
        self.calls = []
        self.closed = False

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self._error is not None:
            raise self._error
        return self._response

    async def close(self):
        self.closed = True


# --- impersonation_target -------------------------------------------------


def test_impersonation_target_defaults_to_chrome(monkeypatch):
    monkeypatch.delenv("COOKIDOO_TLS_IMPERSONATE", raising=False)
    assert impersonation_target() == "chrome"


def test_impersonation_target_honours_a_custom_value(monkeypatch):
    monkeypatch.setenv("COOKIDOO_TLS_IMPERSONATE", "chrome131")
    assert impersonation_target() == "chrome131"


@pytest.mark.parametrize("value", ["off", "", "none", "false", "0", "  OFF  "])
def test_impersonation_target_can_be_disabled(monkeypatch, value):
    monkeypatch.setenv("COOKIDOO_TLS_IMPERSONATE", value)
    assert impersonation_target() is None


def test_host_of_accepts_str_and_url():
    assert _host_of(WRITE_URL) == API_HOST
    assert _host_of(URL(WRITE_URL)) == API_HOST


# --- _CurlResponseAdapter -------------------------------------------------


async def test_adapter_delegates_status_text_and_json():
    adapter = _CurlResponseAdapter(
        FakeCurlResponse(status_code=200, text="hi", payload={"recipeId": "x"}),
        "PATCH",
        URL(WRITE_URL),
    )
    assert adapter.status == 200
    assert await adapter.text() == "hi"
    assert await adapter.json() == {"recipeId": "x"}


async def test_adapter_raise_for_status_is_a_noop_below_400():
    adapter = _CurlResponseAdapter(FakeCurlResponse(status_code=204), "DELETE", URL(WRITE_URL))
    adapter.raise_for_status()  # must not raise


def test_adapter_raise_for_status_mirrors_aiohttp_error():
    adapter = _CurlResponseAdapter(
        FakeCurlResponse(status_code=400, reason="Bad Request"), "PATCH", URL(WRITE_URL)
    )
    with pytest.raises(aiohttp.ClientResponseError) as caught:
        adapter.raise_for_status()
    error = caught.value
    assert error.status == 400
    assert error.request_info.real_url.host == API_HOST
    # The error must stay legible to security.network_cause (host, no secrets).
    wrapper = RuntimeError("Update failed.")
    wrapper.__cause__ = error
    assert network_cause(wrapper) == f"ClientResponseError to {API_HOST}:443"


# --- ImpersonatingClientSession routing -----------------------------------


def _session():
    return ImpersonatingClientSession(api_host=API_HOST, impersonate="chrome", trust_env=True)


async def test_should_impersonate_only_mutating_writes_to_the_api_host():
    async with _session() as session:
        assert session._should_impersonate("POST", WRITE_URL)
        assert session._should_impersonate("patch", URL(WRITE_URL))
        assert session._should_impersonate("DELETE", WRITE_URL)
        # reads are never impersonated
        assert not session._should_impersonate("GET", WRITE_URL)
        # writes to another host (e.g. the login/CIAM host) are not impersonated
        assert not session._should_impersonate("POST", "https://ciam.example.com/login-srv/login")


async def test_write_to_api_host_goes_through_curl():
    fake = FakeCurlSession(FakeCurlResponse(status_code=200, payload={"recipeId": "01ABC"}))
    body = {"instructions": [{"type": "STEP", "text": "x"}]}
    async with _session() as session:
        session._curl_session = fake
        async with session.request("PATCH", WRITE_URL, json=body, headers={"A": "b"}) as resp:
            assert resp.status == 200
            assert await resp.json() == {"recipeId": "01ABC"}

    assert len(fake.calls) == 1
    method, url, kwargs = fake.calls[0]
    assert method == "PATCH"
    assert url == WRITE_URL
    assert kwargs["json"] == body
    assert kwargs["headers"] == {"A": "b"}


async def test_read_delegates_to_aiohttp_and_skips_curl(monkeypatch):
    fake = FakeCurlSession()
    sentinel = object()
    seen = {}

    def fake_super_request(self, method, url, **kwargs):
        seen["call"] = (method, url)
        return sentinel

    monkeypatch.setattr(aiohttp.ClientSession, "request", fake_super_request)
    async with _session() as session:
        session._curl_session = fake
        result = session.request("GET", WRITE_URL)

    assert result is sentinel
    assert seen["call"] == ("GET", WRITE_URL)
    assert fake.calls == []


async def test_curl_timeout_is_mapped_to_builtin_timeout():
    async with _session() as session:
        session._curl_session = FakeCurlSession(error=curl_exceptions.Timeout("slow"))
        with pytest.raises(TimeoutError):
            async with session.request("PATCH", WRITE_URL, json={}):
                pass


async def test_curl_transport_error_is_mapped_to_aiohttp_client_error():
    async with _session() as session:
        session._curl_session = FakeCurlSession(error=curl_exceptions.RequestException("boom"))
        with pytest.raises(aiohttp.ClientError):
            async with session.request("PATCH", WRITE_URL, json={}):
                pass


async def test_close_also_closes_the_curl_session():
    fake = FakeCurlSession()
    session = _session()
    session._curl_session = fake
    await session.close()
    assert fake.closed is True


async def test_curl_session_is_created_once_and_reused(monkeypatch):
    """The browser-impersonating curl session is built lazily and pooled across writes."""
    built = []

    class FakeAsyncSession:
        def __init__(self, **kwargs):
            built.append(kwargs)
            self.closed = False

        async def request(self, method, url, **kwargs):
            return FakeCurlResponse(status_code=200, payload={"ok": True})

        async def close(self):
            self.closed = True

    monkeypatch.setattr(tls_impersonation, "AsyncSession", FakeAsyncSession)
    async with _session() as session:
        async with session.request("PATCH", WRITE_URL, json={}) as first:
            assert first.status == 200
        async with session.request("PATCH", WRITE_URL, json={}) as second:
            assert second.status == 200

    assert len(built) == 1  # created once, reused for the second write
    assert built[0] == {"impersonate": "chrome", "trust_env": True, "verify": True}


async def test_concurrent_first_writes_share_one_curl_session(monkeypatch):
    """Concurrent first writes end up with a single shared curl session.

    This documents the invariant the lock protects. Today it also holds without the
    lock, because the create path has no await between the None-check and the
    assignment, so asyncio cannot interleave it; the lock keeps it true should an
    await ever be introduced there.
    """
    built = []

    class FakeAsyncSession:
        def __init__(self, **kwargs):
            built.append(self)
            self.closed = False

        async def request(self, method, url, **kwargs):
            await asyncio.sleep(0)  # yield so the coroutines genuinely interleave
            return FakeCurlResponse(status_code=200, payload={"ok": True})

        async def close(self):
            self.closed = True

    monkeypatch.setattr(tls_impersonation, "AsyncSession", FakeAsyncSession)

    async with _session() as session:

        async def write():
            async with session.request("PATCH", WRITE_URL, json={}) as resp:
                return resp.status

        results = await asyncio.gather(*(write() for _ in range(5)))

    assert results == [200] * 5
    assert len(built) == 1  # one shared session despite five concurrent first writes


async def test_delete_without_a_body_routes_through_curl():
    fake = FakeCurlSession(FakeCurlResponse(status_code=204, text="", reason="No Content"))
    async with _session() as session:
        session._curl_session = fake
        async with session.request("DELETE", WRITE_URL) as resp:
            assert resp.status == 204
            resp.raise_for_status()  # 204 must not raise

    method, url, kwargs = fake.calls[0]
    assert method == "DELETE"
    assert url == WRITE_URL
    assert kwargs["json"] is None
    assert kwargs["data"] is None


# --- cookidoo_service wiring: new_session / _api_host_of ------------------


def test_api_host_of_returns_the_host_of_a_real_url():
    assert _api_host_of(SimpleNamespace(url="https://cookidoo.de/foundation/de-DE")) == API_HOST


def test_api_host_of_is_none_without_a_usable_url():
    assert _api_host_of(object()) is None  # no .url attribute
    assert _api_host_of(SimpleNamespace(url=123)) is None  # non-string url


def test_new_session_impersonates_writes_when_enabled(monkeypatch):
    monkeypatch.delenv("COOKIDOO_TLS_IMPERSONATE", raising=False)
    made = {}

    class RecordingImpersonating:
        def __init__(self, *args, **kwargs):
            made.update(kwargs)

    monkeypatch.setattr(cookidoo_service, "ImpersonatingClientSession", RecordingImpersonating)
    session = new_session(api_host=API_HOST)
    assert isinstance(session, RecordingImpersonating)
    assert made["api_host"] == API_HOST
    assert made["impersonate"] == "chrome"
    assert made["trust_env"] is True


def test_new_session_is_plain_when_impersonation_is_disabled(monkeypatch):
    monkeypatch.setenv("COOKIDOO_TLS_IMPERSONATE", "off")
    made = []

    class Recording:
        def __init__(self, *args, **kwargs):
            made.append(kwargs)

    monkeypatch.setattr(cookidoo_service, "ClientSession", Recording)
    session = new_session(api_host=API_HOST)
    # The plain aiohttp seam is used, not the impersonating session.
    assert isinstance(session, Recording)
    assert not isinstance(session, ImpersonatingClientSession)
    assert made[0]["trust_env"] is True


def test_new_session_is_plain_without_an_api_host(monkeypatch):
    monkeypatch.delenv("COOKIDOO_TLS_IMPERSONATE", raising=False)
    made = []

    class Recording:
        def __init__(self, *args, **kwargs):
            made.append(kwargs)

    monkeypatch.setattr(cookidoo_service, "ClientSession", Recording)
    session = new_session(api_host=None)
    assert isinstance(session, Recording)
    assert made[0]["trust_env"] is True
