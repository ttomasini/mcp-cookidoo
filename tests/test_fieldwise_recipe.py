"""Field-by-field custom-recipe populate (fieldwise_recipe)."""

import importlib.util
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientConnectionError, ClientResponseError
from cookidoo_api import (
    CookidooAuthException,
    CookidooConfig,
    CookidooCreateCustomRecipe,
    CookidooCustomRecipe,
    CookidooLocalizationConfig,
    CookidooRequestException,
    CookidooUpdateCustomRecipe,
)
from yarl import URL

import fieldwise_recipe
from fieldwise_recipe import (
    _FIELD_ORDER,
    FieldwiseCookidoo,
    _base_contract_problem,
    _check_base_contract,
    _ordered_fields,
)
from security import tool_error


def test_ordered_fields_puts_ingredients_before_instructions():
    payload = {"instructions": [1], "name": "X", "ingredients": [2], "yield": {}}
    order = [field for field, _ in _ordered_fields(payload)]
    assert order == ["name", "yield", "ingredients", "instructions"]


def test_ordered_fields_keeps_unknown_fields_last_in_payload_order():
    payload = {"zzz": 1, "name": "X", "aaa": 2}
    order = [field for field, _ in _ordered_fields(payload)]
    assert order == ["name", "zzz", "aaa"]


class _Stripped:
    async def _patch_custom_recipe(self, recipe_id, payload, operation): ...

    # the private helpers the override calls are gone


class _Renamed:
    _ensure_endpoints = _request_json = _path = api_endpoint = None

    async def _patch_custom_recipe(self, recipe_id, body):  # payload/operation gone
        ...


def test_base_contract_holds_for_the_installed_client(caplog):
    # The real cookidoo-api must satisfy the private surface the override relies on.
    assert _base_contract_problem() is None
    with caplog.at_level(logging.WARNING, logger="cookidoo_mcp"):
        assert _check_base_contract() is True
    assert caplog.records == []


def test_base_contract_reports_a_missing_member():
    problem = _base_contract_problem(_Stripped)
    assert problem is not None
    assert "missing member" in problem
    assert "_ensure_endpoints" in problem


def test_base_contract_reports_a_changed_patch_signature():
    problem = _base_contract_problem(_Renamed)
    assert problem is not None
    assert "no longer takes: payload, operation" in problem


@pytest.mark.parametrize("base", [_Stripped, _Renamed])
def test_base_contract_mismatch_warns_instead_of_raising(base, caplog):
    # A mismatch must not stop the server (reads don't depend on the override);
    # it is logged once, naming the cause and that saving recipes is affected.
    with caplog.at_level(logging.WARNING, logger="cookidoo_mcp"):
        assert _check_base_contract(base) is False
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert "not compatible with fieldwise_recipe" in record.getMessage()
    assert "saving custom recipes will likely fail" in record.getMessage()


def test_import_with_an_incompatible_library_still_succeeds(monkeypatch, caplog):
    # Load the module afresh (under another name, so the real one stays untouched) while
    # cookidoo_api.Cookidoo lacks the private helpers: the import must succeed, so the
    # server still starts, and the import-time check must only warn.
    import cookidoo_api

    monkeypatch.setattr(cookidoo_api, "Cookidoo", _Stripped)
    spec = importlib.util.spec_from_file_location(
        "fieldwise_recipe_incompatible", fieldwise_recipe.__file__
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with caplog.at_level(logging.WARNING, logger="cookidoo_mcp"):
        spec.loader.exec_module(module)  # must not raise
    assert issubclass(module.FieldwiseCookidoo, _Stripped)
    assert any("missing member" in r.getMessage() for r in caplog.records)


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


# --- Retry rules (fieldwise_recipe._retry_wait) -------------------------------------
_URL = URL("https://cookidoo.de/r")


def _http_error(status: int, headers: dict[str, str] | None = None) -> CookidooRequestException:
    """A request error as cookidoo-api raises it: the aiohttp error is its __cause__."""
    exc = CookidooRequestException("Update custom recipe failed due to request exception.")
    exc.__cause__ = ClientResponseError(
        MagicMock(), (), status=status, message="x", headers=headers
    )
    return exc


def _transport_error(cause: BaseException) -> CookidooRequestException:
    exc = CookidooRequestException("Update custom recipe failed due to connection timeout.")
    exc.__cause__ = cause
    return exc


@pytest.fixture
def sleep(monkeypatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(fieldwise_recipe.asyncio, "sleep", mock)
    return mock


def _delays(sleep: AsyncMock) -> list[float]:
    return [c.args[0] for c in sleep.await_args_list]


def _is_backoff(delay: float) -> bool:
    base = fieldwise_recipe._PATCH_RETRY_BASE_S
    return base <= delay <= base + fieldwise_recipe._PATCH_RETRY_JITTER_S


async def test_first_field_400_is_retried_until_the_stub_is_writable(sleep):
    inst = _probe()
    inst._request_json = AsyncMock(side_effect=[_http_error(400), _http_error(400), None])
    await inst._patch_field(_URL, "name", "X", "op", first_field=True)
    assert inst._request_json.await_count == 3
    assert len(_delays(sleep)) == 2 and all(map(_is_backoff, _delays(sleep)))


async def test_first_field_400_fires_at_once_then_gives_up_after_the_budget(sleep):
    inst = _probe()
    inst._request_json = AsyncMock(
        side_effect=[_http_error(400)] * (1 + fieldwise_recipe._PATCH_RETRIES)
    )
    with pytest.raises(CookidooRequestException):
        await inst._patch_field(_URL, "name", "X", "op", first_field=True)
    assert inst._request_json.await_count == 1 + fieldwise_recipe._PATCH_RETRIES
    # first attempt is immediate: one wait per retry, each base + jitter
    assert len(_delays(sleep)) == fieldwise_recipe._PATCH_RETRIES
    assert all(map(_is_backoff, _delays(sleep)))


async def test_later_field_400_gives_up_at_once(sleep):
    inst = _probe()
    error = _http_error(400)
    inst._request_json = AsyncMock(side_effect=[error])
    with pytest.raises(CookidooRequestException) as raised:
        await inst._patch_field(_URL, "ingredients", [], "op", first_field=False)
    assert raised.value is error  # the library's own error, unchanged
    assert inst._request_json.await_count == 1
    sleep.assert_not_awaited()


async def test_populate_retries_400_only_on_the_first_field(sleep):
    inst = _probe()
    # name: 400 then accepted; yield: accepted; ingredients: 400 -> stop
    inst._request_json = AsyncMock(side_effect=[_http_error(400), None, None, _http_error(400)])
    payload = {"name": "X", "yield": {}, "ingredients": [], "instructions": []}
    with pytest.raises(CookidooRequestException):
        await inst._patch_custom_recipe("01ABC", payload, "op")
    sent = [next(iter(c.kwargs["json"])) for c in inst._request_json.await_args_list]
    assert sent == ["name", "name", "yield", "ingredients"]  # instructions never sent
    assert len(_delays(sleep)) == 1


async def test_429_with_a_short_retry_after_waits_that_long_once(sleep):
    inst = _probe()
    inst._request_json = AsyncMock(side_effect=[_http_error(429, {"Retry-After": "3"}), None])
    await inst._patch_field(_URL, "yield", {}, "op", first_field=False)
    assert inst._request_json.await_count == 2
    assert _delays(sleep) == [3.0]


async def test_429_twice_gives_up_with_a_rate_limit_message(sleep):
    inst = _probe()
    inst._request_json = AsyncMock(
        side_effect=[_http_error(429, {"Retry-After": "3"}), _http_error(429, {"Retry-After": "3"})]
    )
    with pytest.raises(CookidooRequestException, match="rate limit") as raised:
        await inst._patch_field(_URL, "yield", {}, "op", first_field=True)
    assert inst._request_json.await_count == 2
    # the aiohttp error stays the cause, so the tool error still names the host
    assert isinstance(raised.value.__cause__, ClientResponseError)
    assert raised.value.__cause__.status == 429


@pytest.mark.parametrize(
    "headers",
    [None, {"Retry-After": "25200"}, {"Retry-After": "11"}, {"Retry-After": "soon"}],
    ids=["no-header", "hours", "just-over-limit", "unparseable"],
)
async def test_429_without_a_short_retry_after_gives_up_at_once(sleep, headers):
    inst = _probe()
    inst._request_json = AsyncMock(side_effect=[_http_error(429, headers)])
    with pytest.raises(CookidooRequestException, match="hit Cookidoo's rate limit"):
        await inst._patch_field(_URL, "name", "X", "op", first_field=True)
    assert inst._request_json.await_count == 1
    sleep.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        _http_error(500),
        _http_error(503),
        _transport_error(TimeoutError()),
        _transport_error(ClientConnectionError()),
    ],
    ids=["500", "503", "timeout", "connection"],
)
async def test_transient_errors_are_retried_on_any_field(sleep, error):
    inst = _probe()
    inst._request_json = AsyncMock(side_effect=[error, None])
    await inst._patch_field(_URL, "instructions", [], "op", first_field=False)
    assert inst._request_json.await_count == 2
    assert all(map(_is_backoff, _delays(sleep)))


@pytest.mark.parametrize(
    "error",
    [_http_error(403), _http_error(404), _http_error(409), _http_error(422)],
    ids=["403", "404", "409", "422"],
)
async def test_other_client_errors_give_up_at_once_even_on_the_first_field(sleep, error):
    inst = _probe()
    inst._request_json = AsyncMock(side_effect=[error])
    with pytest.raises(CookidooRequestException) as raised:
        await inst._patch_field(_URL, "name", "X", "op", first_field=True)
    assert raised.value is error
    assert inst._request_json.await_count == 1
    sleep.assert_not_awaited()


async def test_an_error_without_a_known_cause_is_not_retried(sleep):
    inst = _probe()
    error = CookidooRequestException("no cause attached")
    inst._request_json = AsyncMock(side_effect=[error])
    with pytest.raises(CookidooRequestException):
        await inst._patch_field(_URL, "name", "X", "op", first_field=True)
    assert inst._request_json.await_count == 1


async def test_a_429_on_the_last_attempt_still_reports_the_rate_limit(sleep):
    inst = _probe()
    budget = fieldwise_recipe._PATCH_RETRIES
    inst._request_json = AsyncMock(
        side_effect=[_http_error(503)] * budget + [_http_error(429, {"Retry-After": "1"})]
    )
    with pytest.raises(CookidooRequestException, match="rate limit"):
        await inst._patch_field(_URL, "name", "X", "op", first_field=True)
    assert inst._request_json.await_count == 1 + budget


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (None, None),
        ({}, None),
        ({"Retry-After": ""}, None),
        ({"Retry-After": "3"}, 3),
        ({"Retry-After": " 3 "}, 3),
        ({"Retry-After": "0"}, 0),
        ({"Retry-After": "25200"}, 25200),
        # only the delta-seconds form counts; everything else means "no usable header"
        ({"Retry-After": "2.5"}, None),
        ({"Retry-After": "-5"}, None),
        ({"Retry-After": "nan"}, None),
        ({"Retry-After": "inf"}, None),
        ({"Retry-After": "soon"}, None),
        ({"Retry-After": "Sun, 21 Dec 2026 14:00:00 GMT"}, None),
    ],
)
def test_retry_after_parsing(headers, expected):
    assert fieldwise_recipe._retry_after_s(headers) == expected


async def test_429_with_an_http_date_retry_after_gives_up_at_once(sleep):
    inst = _probe()
    error = _http_error(429, {"Retry-After": "Sun, 21 Dec 2026 14:00:00 GMT"})
    inst._request_json = AsyncMock(side_effect=[error])
    with pytest.raises(CookidooRequestException, match="rate limit"):
        await inst._patch_field(_URL, "name", "X", "op", first_field=True)
    assert inst._request_json.await_count == 1
    sleep.assert_not_awaited()


# --- Through the library's public methods ---------------------------------------------
# The tests above call the override directly. These go through the real
# create_custom_recipe / update_custom_recipe of cookidoo-api (payload building, stub
# create, merge with the existing recipe, URL building), with only the HTTP layer and the
# endpoint discovery replaced. They fail if a library upgrade stops routing the populate
# step through the override, e.g. by inlining the PATCH, which the import-time contract
# check (_check_base_contract) cannot see.

_LOCALIZATION = CookidooLocalizationConfig(
    country_code="de", language="de-DE", url="https://cookidoo.de/foundation/de-DE"
)


def _client() -> FieldwiseCookidoo:
    client = FieldwiseCookidoo(MagicMock(), CookidooConfig(localization=_LOCALIZATION))
    client._ensure_endpoints = AsyncMock()
    client._endpoint_overrides = {
        "customer-recipes:recipe-create": "created-recipes/{language}",
        "customer-recipes:recipe-details": "created-recipes/{language}/{id}",
    }

    async def fake_request(method, url, operation, **kwargs):
        return {"recipeId": "01NEW"} if method == "post" else None

    client._request_json = AsyncMock(side_effect=fake_request)
    return client


def _patches(client: FieldwiseCookidoo) -> list:
    return [c for c in client._request_json.await_args_list if c.args[0] == "patch"]


async def test_public_create_populates_one_field_per_patch():
    client = _client()
    client.get_custom_recipe = AsyncMock(return_value="reloaded")
    recipe = CookidooCreateCustomRecipe(
        name="Suppe",
        ingredients=["100 g Wasser", "1 Prise Salz"],
        instructions=["Wasser erhitzen", "Salz zugeben"],
        serving_size=4,
        total_time=600,
        active_time=300,
        tools=["TM7"],
        hints=["Heiss servieren"],
    )

    assert await client.create_custom_recipe(recipe) == "reloaded"

    calls = client._request_json.await_args_list
    # exactly one stub POST, before any PATCH
    assert [c.args[0] for c in calls].count("post") == 1
    assert calls[0].args[0] == "post"
    assert calls[0].kwargs["json"] == {"recipeName": "Suppe"}

    patches = _patches(client)
    bodies = [c.kwargs["json"] for c in patches]
    # never a combined body: one field per PATCH, each field once
    assert all(len(body) == 1 for body in bodies)
    sent = [next(iter(body)) for body in bodies]
    assert len(sent) == len(set(sent))
    # every field the library builds is sent. If this fails after a cookidoo-api upgrade,
    # its payload changed: review _FIELD_ORDER (new fields would be sent last).
    assert sorted(sent) == sorted(_FIELD_ORDER)
    assert sent.index("ingredients") < sent.index("instructions")
    # all to the new recipe's URL, with the library's real payload values
    assert {str(c.args[1]) for c in patches} == {"https://cookidoo.de/created-recipes/de-DE/01NEW"}
    by_field = {next(iter(b)): next(iter(b.values())) for b in bodies}
    assert by_field["name"] == "Suppe"
    assert by_field["ingredients"] == [
        {"type": "INGREDIENT", "text": "100 g Wasser"},
        {"type": "INGREDIENT", "text": "1 Prise Salz"},
    ]
    client.get_custom_recipe.assert_awaited_once_with("01NEW")


async def test_public_update_merges_then_populates_one_field_per_patch():
    client = _client()
    existing = CookidooCustomRecipe(
        id="01OLD",
        name="Alt",
        ingredients=["100 g Wasser"],
        instructions=["Wasser erhitzen"],
        tools=["TM7"],
        serving_size=2,
        active_time=300,
        total_time=600,
        thumbnail=None,
        image=None,
        url="https://cookidoo.de/created-recipes/de-DE/01OLD",
    )
    client.get_custom_recipe = AsyncMock(side_effect=[existing, "reloaded"])

    update = CookidooUpdateCustomRecipe(name="Neu", ingredients=["200 g Wasser"])
    assert await client.update_custom_recipe("01OLD", update) == "reloaded"

    # an update creates nothing
    assert all(c.args[0] == "patch" for c in client._request_json.await_args_list)
    bodies = [c.kwargs["json"] for c in _patches(client)]
    assert all(len(body) == 1 for body in bodies)
    assert sorted(next(iter(b)) for b in bodies) == sorted(_FIELD_ORDER)
    by_field = {next(iter(b)): next(iter(b.values())) for b in bodies}
    # changed fields carry the new values, the others keep the existing ones
    assert by_field["name"] == "Neu"
    assert by_field["ingredients"] == [{"type": "INGREDIENT", "text": "200 g Wasser"}]
    assert by_field["yield"] == {"value": 2, "unitText": "portion"}
    assert {str(c.args[1]) for c in _patches(client)} == {
        "https://cookidoo.de/created-recipes/de-DE/01OLD"
    }
    # read before (for the merge) and after (to return the saved recipe)
    assert client.get_custom_recipe.await_count == 2


# --- Error after a partial save ---------------------------------------------------------
# Cookidoo has no transaction: a save that fails partway leaves the recipe partly written.
# The error says where it stopped and which fields were already saved (names only).


async def test_partial_save_error_names_the_failed_and_the_saved_fields():
    inst = _probe()
    original = _http_error(422)
    inst._request_json = AsyncMock(side_effect=[None, None, original])
    payload = {"name": "X", "yield": {}, "ingredients": [], "instructions": []}

    with pytest.raises(CookidooRequestException) as raised:
        await inst._patch_custom_recipe("01ABC", payload, "update custom recipe")

    message = str(raised.value)
    assert message.startswith(str(original))  # the library's own text comes first
    assert "Stopped at recipe field 'ingredients'" in message
    assert message.endswith("fields already saved: name, yield.")
    # the original stays chained, so the network cause behind it is still reachable
    assert raised.value.__cause__ is original
    assert inst._request_json.await_count == 3  # instructions never sent


async def test_partial_save_error_says_when_nothing_was_saved():
    inst = _probe()
    inst._request_json = AsyncMock(side_effect=[_http_error(403)])
    with pytest.raises(CookidooRequestException, match="'name'; no field was saved"):
        await inst._patch_custom_recipe("01ABC", {"name": "X", "yield": {}}, "op")


async def test_partial_save_error_keeps_the_exception_type():
    inst = _probe()
    inst._request_json = AsyncMock(side_effect=[None, CookidooAuthException("token gone")])
    with pytest.raises(CookidooAuthException, match="token gone Stopped at recipe field 'yield'"):
        await inst._patch_custom_recipe("01ABC", {"name": "X", "yield": {}}, "op")


async def test_public_update_failing_partway_reports_it_in_the_tool_error(sleep):
    client = _client()
    existing = CookidooCustomRecipe(
        id="01OLD",
        name="Alt",
        ingredients=["100 g Wasser"],
        instructions=["Wasser erhitzen"],
        tools=["TM7"],
        serving_size=2,
        active_time=300,
        total_time=600,
        thumbnail=None,
        image=None,
        url="https://cookidoo.de/created-recipes/de-DE/01OLD",
    )
    client.get_custom_recipe = AsyncMock(return_value=existing)
    rejected = _http_error(400)
    rejected.__cause__.request_info.real_url = URL("https://cookidoo.de:443/x")

    async def fake_request(method, url, operation, **kwargs):
        if "ingredients" in kwargs["json"]:
            raise rejected
        return None

    client._request_json = AsyncMock(side_effect=fake_request)

    with pytest.raises(CookidooRequestException) as raised:
        await client.update_custom_recipe("01OLD", CookidooUpdateCustomRecipe(name="Neu"))

    text = str(tool_error("Update failed", raised.value))
    assert "Stopped at recipe field 'ingredients'" in text
    assert "fields already saved: name, yield, tools, prepTime, cookTime, totalTime." in text
    assert text.endswith("(ClientResponseError to cookidoo.de:443)")
    sleep.assert_not_awaited()  # a 400 after the first field is not retried
