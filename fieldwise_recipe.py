"""Populate custom recipes one field per PATCH.

Cookidoo's custom-recipe write endpoint (``created-recipes/{language}/{id}``)
rejects a combined multi-field PATCH body with a generic ``400`` (`clientError`),
while accepting each field on its own — the same way the web editor saves, one
field at a time. The stock ``cookidoo-api`` client sends the whole recipe in a
single PATCH, so create/update fail with that 400.

This subclass overrides only the populate step to send the built payload as an
ordered sequence of single-field PATCHes instead, and retries the first write to a
freshly created stub, which Cookidoo rejects for a few seconds until the stub has
propagated. Verified against the live site over the library's normal aiohttp
transport: single-field PATCH -> 200, multi-field PATCH -> 400.

Note: this overrides a private method of ``cookidoo-api``; the proper home for the
fix is upstream. Kept narrow so a library change is easy to adopt later. Because it
reaches into private surface, ``_check_base_contract`` checks that surface at import
and logs a clear warning if a library upgrade renamed or reshaped it, rather than
letting the override silently stop taking effect. It warns instead of failing so that
reads keep working; only saving custom recipes depends on the override.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import inspect
import logging
import random
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any

from aiohttp import ClientError, ClientResponseError
from cookidoo_api import Cookidoo, CookidooException, CookidooRequestException

_log = logging.getLogger("cookidoo_mcp")

# Order of the single-field PATCHes. Ingredients precede instructions because step
# annotations reference ingredient text. Fields not listed here are sent last, in
# the payload's own order.
_FIELD_ORDER: tuple[str, ...] = (
    "name",
    "yield",
    "tools",
    "prepTime",
    "cookTime",
    "totalTime",
    "ingredients",
    "instructions",
    "hints",
    "image",
    "isImageOwnedByUser",
    "workStatus",
    "recipeMetadata",
)


def _ordered_fields(payload: dict[str, Any]) -> list[tuple[str, Any]]:
    """The payload's items ordered for field-by-field PATCHing (stable for extras)."""
    rank = {name: i for i, name in enumerate(_FIELD_ORDER)}
    return sorted(payload.items(), key=lambda kv: rank.get(kv[0], len(_FIELD_ORDER)))


# Each field PATCH fires once immediately. Whether a failure is retried depends on why
# it failed (see _retry_wait); a retry waits _PATCH_RETRY_BASE_S plus a fresh random
# jitter of 0.._PATCH_RETRY_JITTER_S seconds, at most _PATCH_RETRIES times per field.
#
# - 400 on the first field: a freshly created stub is rejected with 400 for a few
#   seconds (measured ~2-4s) until it has propagated, so this is retried. Updates send
#   the first field the same way; a genuine 400 there costs the retries, nothing more.
# - 400 on a later field: the first field went through, so the stub is writable and the
#   400 rejects the content itself. Sending the same body again cannot help: give up.
# - 429: Cookidoo's write rate limit; the ones seen lasted hours. Retried once only if
#   the response says, via Retry-After, that it may be retried within
#   _RETRY_AFTER_MAX_S; otherwise give up at once instead of adding to the limit.
# - 5xx, timeouts, connection errors: transient. Setting one field to a value can be
#   repeated safely, so these are retried.
# - Anything else (403, 404, 409, 422, ...): a retry won't change it: give up.
_PATCH_RETRIES = 4
_PATCH_RETRY_BASE_S = 2.0
_PATCH_RETRY_JITTER_S = 1.5
_RETRY_AFTER_MAX_S = 10.0


def _backoff_s() -> float:
    """The wait before a retry: the base delay plus a fresh random jitter."""
    return _PATCH_RETRY_BASE_S + random.uniform(0.0, _PATCH_RETRY_JITTER_S)


def _retry_after_s(headers: Mapping[str, str] | None) -> int | None:
    """Seconds from a Retry-After header in its delta-seconds form, or None.

    The HTTP-date form is ignored (treated as no header, i.e. give up): we have never
    seen Cookidoo send one, and comparing it with the local clock is too imprecise
    for a 10 s limit.
    """
    value = (headers.get("Retry-After") or "").strip() if headers else ""
    return int(value) if value.isdecimal() else None


def _status_of(exc: CookidooRequestException) -> int | None:
    """The HTTP status behind a failed request, or None if no response came back."""
    cause = exc.__cause__
    return cause.status if isinstance(cause, ClientResponseError) else None


def _retry_wait(
    exc: CookidooRequestException, *, first_field: bool, waited_for_429: bool
) -> float | None:
    """Seconds to wait before retrying a failed field PATCH, or None to give up."""
    cause = exc.__cause__
    if isinstance(cause, ClientResponseError):
        status = cause.status
        if status == HTTPStatus.BAD_REQUEST:
            return _backoff_s() if first_field else None
        if status == HTTPStatus.TOO_MANY_REQUESTS:
            retry_after = _retry_after_s(cause.headers)
            if waited_for_429 or retry_after is None or retry_after > _RETRY_AFTER_MAX_S:
                return None
            return retry_after
        return _backoff_s() if status >= HTTPStatus.INTERNAL_SERVER_ERROR else None
    if isinstance(cause, (TimeoutError, ClientError)):
        return _backoff_s()
    return None


# FieldwiseCookidoo overrides a private method of cookidoo-api and calls several of its
# private helpers. A library upgrade could rename or reshape them, which would silently
# stop the override from taking effect (recipe writes would then fail again). These are
# the members we depend on; _check_base_contract() checks them at import and logs a
# clear warning on a mismatch. Verified against cookidoo-api 0.19.x.
_REQUIRED_BASE_MEMBERS: tuple[str, ...] = (
    "_patch_custom_recipe",
    "_ensure_endpoints",
    "_request_json",
    "_path",
    "api_endpoint",
)
_PATCH_SIGNATURE_PARAMS: tuple[str, ...] = ("recipe_id", "payload", "operation")


def _contract_error(detail: str) -> str:
    """A clear message naming the installed version when the base contract breaks."""
    try:
        version = importlib.metadata.version("cookidoo-api")
    except importlib.metadata.PackageNotFoundError:  # pragma: no cover - always installed
        version = "unknown"
    return (
        f"cookidoo-api {version} is not compatible with fieldwise_recipe: {detail}. "
        "FieldwiseCookidoo overrides the private _patch_custom_recipe to PATCH a custom "
        "recipe one field at a time, because Cookidoo rejects a combined body. The "
        "library's private surface has changed, so this override may no longer take "
        "effect. Re-check fieldwise_recipe against the installed version (see the "
        "upstream issue in miaucl/cookidoo-api)."
    )


def _base_contract_problem(base: type = Cookidoo) -> str | None:
    """Why the cookidoo-api surface we override/rely on no longer fits, or None if it does."""
    missing = [name for name in _REQUIRED_BASE_MEMBERS if not hasattr(base, name)]
    if missing:
        return _contract_error(f"missing member(s): {', '.join(missing)}")
    params = inspect.signature(base._patch_custom_recipe).parameters
    lost = [name for name in _PATCH_SIGNATURE_PARAMS if name not in params]
    if lost:
        return _contract_error(f"_patch_custom_recipe no longer takes: {', '.join(lost)}")
    return None


def _check_base_contract(base: type = Cookidoo) -> bool:
    """Warn (don't fail) if the library surface changed; True if it still fits.

    Only custom-recipe writes depend on it, so a mismatch must not take reads down
    with it: the server keeps running and the log says why saving recipes may fail.
    """
    problem = _base_contract_problem(base)
    if problem is None:
        return True
    _log.warning(
        "%s Reading recipes is unaffected; saving custom recipes will likely fail.", problem
    )
    return False


def _partial_save_error(
    error: CookidooException, field: str, saved: list[str]
) -> CookidooException:
    """The same kind of error, extended by where saving stopped and what was saved.

    Keeps the exception type (an auth error stays an auth error); the caller chains the
    original, so the network cause behind it is still found for the tool error.
    """
    done = f"fields already saved: {', '.join(saved)}" if saved else "no field was saved"
    return type(error)(f"{error} Stopped at recipe field {field!r}; {done}.")


class FieldwiseCookidoo(Cookidoo):
    """A Cookidoo client that populates custom recipes one field per PATCH."""

    async def _patch_custom_recipe(
        self, recipe_id: str, payload: dict[str, Any], operation: str
    ) -> None:
        """Send the recipe payload as ordered single-field PATCHes.

        Cookidoo has no transaction, so a failure partway leaves the recipe partly
        written. The error raised then says at which field it stopped and which fields
        were already saved (names only, no content), so the user knows what changed.
        """
        if not isinstance(payload, Mapping):
            raise RuntimeError(
                _contract_error(f"payload is a {type(payload).__name__}, not a mapping")
            )
        await self._ensure_endpoints()
        url = self.api_endpoint / self._path("customer-recipes:recipe-details").format(
            **self._cfg.localization.__dict__, id=recipe_id
        )
        saved: list[str] = []
        for index, (field, value) in enumerate(_ordered_fields(payload)):
            try:
                await self._patch_field(url, field, value, operation, first_field=index == 0)
            except CookidooException as exc:
                raise _partial_save_error(exc, field, saved) from exc
            saved.append(field)

    async def _patch_field(
        self, url: Any, field: str, value: Any, operation: str, *, first_field: bool
    ) -> None:
        """PATCH a single field, retrying only failures a retry can fix (see _retry_wait).

        The first attempt fires immediately. A 429 that is not retried is re-raised with
        a message saying it is Cookidoo's rate limit, so the user knows to wait.
        """
        wait: float | None = None
        waited_for_429 = False
        for attempt in range(_PATCH_RETRIES + 1):
            if wait is not None:
                await asyncio.sleep(wait)
            try:
                await self._request_json(
                    "patch",
                    url,
                    operation,
                    json={field: value},
                    headers={"CONTENT-TYPE": "application/json"},
                    accepted_statuses=(HTTPStatus.OK, HTTPStatus.NO_CONTENT),
                )
                return
            except CookidooRequestException as exc:
                status = _status_of(exc)
                wait = _retry_wait(exc, first_field=first_field, waited_for_429=waited_for_429)
                if wait is None or attempt == _PATCH_RETRIES:
                    if status == HTTPStatus.TOO_MANY_REQUESTS:
                        raise CookidooRequestException(
                            "Saving the recipe hit Cookidoo's rate limit (HTTP 429); "
                            "try again later."
                        ) from exc.__cause__
                    raise
                waited_for_429 = waited_for_429 or status == HTTPStatus.TOO_MANY_REQUESTS


_check_base_contract()
