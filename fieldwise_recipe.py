"""Populate custom recipes one field per PATCH.

Cookidoo's custom-recipe write endpoint (``created-recipes/{language}/{id}``)
rejects a combined multi-field PATCH body with a generic ``400`` (`clientError`),
while accepting each field on its own — the same way the web editor saves, one
field at a time. The stock ``cookidoo-api`` client sends the whole recipe in a
single PATCH, so create/update fail with that 400.

This subclass overrides only the populate step to send the built payload as an
ordered sequence of single-field PATCHes instead. The transport side (getting
past Cookidoo's edge, which only lets a browser-like TLS fingerprint through) is
handled separately in ``tls_impersonation``; both are needed. Verified against
the live site: single-field PATCH -> 200, multi-field PATCH -> 400, over a Chrome
fingerprint.

Note: this overrides a private method of ``cookidoo-api``; the proper home for the
fix is upstream. Kept narrow so a library change is easy to adopt later. Because it
reaches into private surface, ``_assert_base_contract`` checks that surface at import
and fails loudly if a library upgrade renamed or reshaped it, rather than letting the
override silently stop taking effect.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import inspect
import random
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any

from cookidoo_api import Cookidoo, CookidooRequestException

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


# A freshly created recipe stub is not immediately writable: the first PATCH after
# the create returns 400 for a few seconds (measured ~2-4s) until the stub has
# propagated. So each field PATCH fires once immediately, then retries up to
# _PATCH_RETRIES times; every retry waits _PATCH_RETRY_BASE_S plus a fresh random
# jitter (0.._PATCH_RETRY_JITTER_S seconds), to stay clear of that propagation window
# and spread the load so we stay gentle on the write rate limit. Once the stub is
# ready the retries stop -- later fields succeed on the first try, so only the first
# field of a new recipe normally waits. This also rides out a transient 429.
_PATCH_RETRIES = 4
_PATCH_RETRY_BASE_S = 2.0
_PATCH_RETRY_JITTER_S = 1.5


# FieldwiseCookidoo overrides a private method of cookidoo-api and calls several of its
# private helpers. A library upgrade could rename or reshape them, which would silently
# stop the override from taking effect (recipe writes would then fail again). These are
# the members we depend on; _assert_base_contract() checks them at import so a mismatch
# fails loudly with a clear message instead. Verified against cookidoo-api 0.19.x.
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


def _assert_base_contract(base: type = Cookidoo) -> None:
    """Fail loudly if the cookidoo-api surface we override/rely on has changed."""
    missing = [name for name in _REQUIRED_BASE_MEMBERS if not hasattr(base, name)]
    if missing:
        raise RuntimeError(_contract_error(f"missing member(s): {', '.join(missing)}"))
    params = inspect.signature(base._patch_custom_recipe).parameters
    lost = [name for name in _PATCH_SIGNATURE_PARAMS if name not in params]
    if lost:
        raise RuntimeError(
            _contract_error(f"_patch_custom_recipe no longer takes: {', '.join(lost)}")
        )


class FieldwiseCookidoo(Cookidoo):
    """A Cookidoo client that populates custom recipes one field per PATCH."""

    async def _patch_custom_recipe(
        self, recipe_id: str, payload: dict[str, Any], operation: str
    ) -> None:
        """Send the recipe payload as ordered single-field PATCHes.

        A partial failure leaves the recipe partially populated and raises, same
        as the stock client's single-PATCH behaviour on failure.
        """
        if not isinstance(payload, Mapping):
            raise RuntimeError(
                _contract_error(f"payload is a {type(payload).__name__}, not a mapping")
            )
        await self._ensure_endpoints()
        url = self.api_endpoint / self._path("customer-recipes:recipe-details").format(
            **self._cfg.localization.__dict__, id=recipe_id
        )
        for field, value in _ordered_fields(payload):
            await self._patch_field(url, field, value, operation)

    async def _patch_field(self, url: Any, field: str, value: Any, operation: str) -> None:
        """PATCH a single field, retrying the just-created-stub 400 (and transient 429).

        The first attempt fires immediately; each retry waits _PATCH_RETRY_BASE_S plus
        a fresh random jitter, to stay clear of the ~2-4s stub-propagation window and to
        spread load (gentler on the write rate limit).
        """
        for attempt in range(_PATCH_RETRIES + 1):
            if attempt:
                jitter = random.uniform(0.0, _PATCH_RETRY_JITTER_S)
                await asyncio.sleep(_PATCH_RETRY_BASE_S + jitter)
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
            except CookidooRequestException:
                if attempt == _PATCH_RETRIES:
                    raise


_assert_base_contract()
