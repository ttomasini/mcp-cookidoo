"""Field-by-field custom-recipe populate (fieldwise_recipe)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cookidoo_api import CookidooRequestException
from yarl import URL

import fieldwise_recipe
from fieldwise_recipe import FieldwiseCookidoo, _assert_base_contract, _ordered_fields


def test_ordered_fields_puts_ingredients_before_instructions():
    payload = {"instructions": [1], "name": "X", "ingredients": [2], "yield": {}}
    order = [field for field, _ in _ordered_fields(payload)]
    assert order == ["name", "yield", "ingredients", "instructions"]


def test_ordered_fields_keeps_unknown_fields_last_in_payload_order():
    payload = {"zzz": 1, "name": "X", "aaa": 2}
    order = [field for field, _ in _ordered_fields(payload)]
    assert order == ["name", "zzz", "aaa"]


def test_base_contract_holds_for_the_installed_client():
    # The real cookidoo-api must satisfy the private surface the override relies on.
    _assert_base_contract()  # must not raise


def test_base_contract_rejects_a_missing_member():
    class Stripped:
        async def _patch_custom_recipe(self, recipe_id, payload, operation): ...

        # the private helpers the override calls are gone

    with pytest.raises(RuntimeError, match="missing member"):
        _assert_base_contract(Stripped)


def test_base_contract_rejects_a_changed_patch_signature():
    class Renamed:
        _ensure_endpoints = _request_json = _path = api_endpoint = None

        async def _patch_custom_recipe(self, recipe_id, body):  # payload/operation gone
            ...

    with pytest.raises(RuntimeError, match="no longer takes"):
        _assert_base_contract(Renamed)


class _Probe(FieldwiseCookidoo):
    """A FieldwiseCookidoo with a fixed api_endpoint (a read-only property otherwise)."""

    @property
    def api_endpoint(self) -> URL:
        return URL("https://cookidoo.de")


def _probe() -> _Probe:
    inst = _Probe.__new__(_Probe)
    inst._ensure_endpoints = AsyncMock()
    inst._request_json = AsyncMock()
    inst._path = lambda name: "created-recipes/{language}/{id}"
    inst._cfg = SimpleNamespace(localization=SimpleNamespace(language="de-DE"))
    return inst


async def test_patch_sends_one_field_per_request_in_order():
    inst = _probe()
    payload = {
        "instructions": [{"type": "STEP", "text": "s"}],
        "ingredients": [{"type": "INGREDIENT", "text": "100 g Wasser"}],
        "name": "Suppe",
        "yield": {"value": 4, "unitText": "portion"},
    }
    await inst._patch_custom_recipe("01ABC", payload, "update custom recipe")

    calls = inst._request_json.await_args_list
    # one PATCH per field, each a single-key body, ingredients before instructions
    bodies = [c.kwargs["json"] for c in calls]
    assert all(len(b) == 1 for b in bodies)
    assert [next(iter(b)) for b in bodies] == ["name", "yield", "ingredients", "instructions"]
    # method, url and accepted statuses are the same for each
    first = calls[0]
    assert first.args[0] == "patch"
    assert str(first.args[1]) == "https://cookidoo.de/created-recipes/de-DE/01ABC"
    inst._ensure_endpoints.assert_awaited_once()


async def test_patch_rejects_a_non_mapping_payload():
    inst = _probe()
    # A reshaped payload (library change) is caught before any request is sent.
    with pytest.raises(RuntimeError, match="not a mapping"):
        await inst._patch_custom_recipe("01ABC", ["not", "a", "dict"], "update custom recipe")
    inst._request_json.assert_not_awaited()
    inst._ensure_endpoints.assert_not_awaited()


async def test_patch_propagates_a_failed_field_and_stops():
    inst = _probe()
    inst._request_json = AsyncMock(side_effect=[None, RuntimeError("boom")])
    payload = {"name": "X", "yield": {}, "ingredients": [], "instructions": []}

    # A non-request error is not retried; it propagates at the field that raised.
    with pytest.raises(RuntimeError, match="boom"):
        await inst._patch_custom_recipe("01ABC", payload, "update custom recipe")

    # stopped at the failing (second) field; later fields were not sent
    assert inst._request_json.await_count == 2


async def test_patch_field_retries_a_fresh_stub_rejection_then_succeeds(monkeypatch):
    """The first PATCH after create is retried until the stub is writable."""
    inst = _probe()
    monkeypatch.setattr(fieldwise_recipe.asyncio, "sleep", AsyncMock())
    inst._request_json = AsyncMock(
        side_effect=[
            CookidooRequestException("not ready"),
            CookidooRequestException("not ready"),
            None,
        ]
    )
    await inst._patch_field(URL("https://cookidoo.de/r"), "name", "X", "update custom recipe")
    assert inst._request_json.await_count == 3


async def test_patch_field_gives_up_after_the_retry_budget(monkeypatch):
    inst = _probe()
    monkeypatch.setattr(fieldwise_recipe.asyncio, "sleep", AsyncMock())
    inst._request_json = AsyncMock(side_effect=CookidooRequestException("still 400"))
    with pytest.raises(CookidooRequestException):
        await inst._patch_field(URL("https://cookidoo.de/r"), "name", "X", "update custom recipe")
    # initial attempt + _PATCH_RETRIES retries
    assert inst._request_json.await_count == 1 + fieldwise_recipe._PATCH_RETRIES


async def test_patch_field_fires_first_immediately_then_waits_per_retry(monkeypatch):
    inst = _probe()
    sleep = AsyncMock()
    monkeypatch.setattr(fieldwise_recipe.asyncio, "sleep", sleep)
    # exhaust the budget so every retry delay is observed
    inst._request_json = AsyncMock(side_effect=CookidooRequestException("still 400"))
    with pytest.raises(CookidooRequestException):
        await inst._patch_field(URL("https://cookidoo.de/r"), "name", "X", "update custom recipe")

    delays = [c.args[0] for c in sleep.await_args_list]
    # first attempt is immediate: one sleep per retry, not per attempt
    assert len(delays) == fieldwise_recipe._PATCH_RETRIES
    # each retry waits at least the base and at most base + jitter
    base = fieldwise_recipe._PATCH_RETRY_BASE_S
    assert all(base <= d <= base + fieldwise_recipe._PATCH_RETRY_JITTER_S for d in delays)
