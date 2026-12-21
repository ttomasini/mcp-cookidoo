# Changelog

## [Unreleased]

### Fixed
- **Saving custom recipes**: `upload_custom_recipe` and `update_custom_recipe` failed with
  "Update custom recipe failed due to request exception" (Cookidoo answered `400`), and every
  failed upload left an empty recipe on the account. Cookidoo now rejects a PATCH with several
  recipe fields in one body, and rejects the first write to a just-created recipe for a few
  seconds. The recipe is now saved one field per request, ingredients before the steps that
  link to them; only the first field of a new recipe waits (2 s plus a random 0–1.5 s, at
  most 4 retries), so an upload takes a few seconds longer

### Changed
- A save that fails partway names the field where it stopped and the fields already saved:
  "Stopped at recipe field 'ingredients'; fields already saved: name, yield, tools, prepTime,
  cookTime, totalTime." Cookidoo has no transaction, so those fields are changed
- Saving retries only what a retry can fix: a `400` on the first field, `5xx`, timeouts and
  connection errors. A rate limit (`429`) is reported as such ("try again later"); it is
  waited out once only if Cookidoo's `Retry-After` allows a retry within 10 s
- The fix replaces a private method of cookidoo-api (`fieldwise_recipe.py`). If an upgrade of
  the library changes it, the server still starts and logs that saving custom recipes will
  likely fail; reading is not affected

## [2.3.1] - 2026-12-05

### Fixed
- **Egress proxy**: the connection to Cookidoo now uses `HTTPS_PROXY` / `HTTP_PROXY` /
  `NO_PROXY` from the environment. Before, it ignored them and connected directly; on a host
  that can only go out through a proxy, the login failed with "Authentication failed due to
  request exception". HTTPS goes through the proxy as a `CONNECT` tunnel, with the same
  certificate checks as before

### Changed
- When a call fails on the network, the error names the cause and the host, e.g.
  "Connection failed: Authentication failed due to request exception. (ClientConnectorError to
  ciam.prod.cookidoo.vorwerk-digital.com:443)", and the same line is logged. Only the error
  class and host:port are added, never a URL, header or account detail

## [2.3.0] - 2026-11-30

### Added
- `get_shopping_list(consolidated=true)`: a list to shop with. One line per ingredient across
  all recipes, amounts with the same unit added up (ranges kept as ranges), other units side by
  side, ticked-off items left out. With 10 recipes the normal list had 81 lines, salt 6 times
- `upload_custom_recipe` and `update_custom_recipe` show the steps as Cookidoo will show them:
  the settings written into the text, in the site's language ("Zwiebel dünsten 4 Min./120°C/
  Stufe 3,5."). `get_custom_recipe` returns `{settings}` placeholders, so checking the German
  text needed the website
- **Servings when adding recipes**: `add_recipes_to_shopping_list` and `add_to_meal_plan` take
  `servings`. Many Vorwerk recipes come in several sizes, each its own recipe with the right
  amounts (Bolognesesauce: 2 → r764669, 4 → r100432, 6 → r764671); the matching one is used.
  When a recipe has no Vorwerk version of that size, nothing is added and the error names the
  sizes there are, and the sizes Cookidoo can scale to. A scaled size is only possible as a
  custom copy in "Meine Kreationen" (`copy_recipe_to_custom`), and the error says to tell the
  user first: no Vorwerk success guarantee, and it looks different while cooking
- `get_recipe_details` lists the other Vorwerk serving sizes of a recipe
- `copy_recipe_to_custom` with a size Cookidoo doesn't offer names the sizes it does

### Changed
- `edit_shopping_list_items` and `mark_shopping_list_items` say that recipe ingredients on
  the shopping list are read-only in Cookidoo (the website can't change them either), and how
  to substitute one: tick it off and add the replacement by hand. So does the error for a recipe
  item passed to `edit_shopping_list_items`

### Fixed
- A wrong email or password gave a cryptic error with the reason buried in a URL
  (`Login flow redirected off the authentication host: …?error=invalid_username_password…`).
  It now says: "Cookidoo rejected the email or password. Check COOKIDOO_EMAIL and
  COOKIDOO_PASSWORD; in an --env-file the values are taken literally, so don't put quotes
  around them". Other refusals name Vorwerk's error code. The README says the same about quotes
- `docker stop` and `podman stop` waited 10 s and then killed the container in stdio mode:
  in a container the server is PID 1, which Linux gives no default action for SIGTERM. The
  stdio server now exits at once on SIGTERM and SIGINT (exit code 0). The HTTP transport
  already stopped cleanly (uvicorn handles both signals)

## [2.2.2] - 2026-11-30

### Changed
- fastmcp 4.2.0 (from 4.1.7). Its breaking changes (Python 3.11 or newer, the skills API) don't
  affect this server, and its many security fixes are in fastmcp's own OAuth code, which this
  server doesn't use (the HTTP transport has its own bearer-token check)
- pydantic 2.14.3 (from 2.14.1), and a newer build image (`astral-sh/uv` for Python 3.12 on
  Alpine). The runtime image is unchanged apart from the installed packages

## [2.2.1] - 2026-11-16

### Security
- Raised two indirect dependencies to their fixed versions: dnspython 2.9.2 (CVE-2026-128089,
  memory exhaustion when parsing a malicious WKS record in text form; it comes with pydantic's
  email validation) and opentelemetry-api 1.45.2 (CVE-2026-126360, slow regular expression on a
  long `traceparent`; it comes with `mcp`). Cookidoo's answers reach neither: the server parses
  no DNS zone text, and a `traceparent` only comes from the MCP client itself

## [2.2.0] - 2026-11-11

### Added
- `backup.py`: read-only backup of the account to Markdown (own recipes with a re-uploadable
  JSON copy, collections, the catalogue recipes in them). Downloads only what changed: one
  request (an empty 304 when nothing changed) for all own recipes, each catalogue recipe once
  and again after 90 days. `scripts/cookidoo-backup.sh` runs it with the Docker image and
  commits the changes to git; systemd user units for a weekly run

### Fixed
- The account email appeared in errors and logs: a refused login's redirect URL contains it.
  It is now masked like the password

## [2.1.0] - 2026-11-10

### Added
- Weekly "Upstream changes" workflow: opens (or comments on) an issue when
  alexandrepa/mcp-cookidoo has commits that are not in `main`, each upstream head reported once
- `get_custom_recipe` warns when steps hold machine settings this server cannot represent,
  which `update_custom_recipe` would remove

### Fixed
- `create_thermomix_recipe` prompt failed on dish names containing a backslash
- Steps starting with a quantity lost it: "1.5 l Wasser" became "5 l Wasser", "2-3 Minuten"
  became "3 Minuten". Numbering is only removed when a space follows ("1. ", "2) ", "- ")
- Recipes read with `get_custom_recipe` could not always be saved again: more than 20
  servings, times over 24 h, no active time, or an active time longer than the total.
  Limits are now 200 servings and 30 days (also for `copy_recipe_to_custom`)
- A failed `move_in_meal_plan` to a day the recipe was already planned on removed that entry
  during the rollback; such a move now only removes the recipe from the old day
- `connect_to_cookidoo` closed the session other running calls were using ("Session is
  closed"); a replaced session now stays open for a minute
- Once Cookidoo no longer accepted the refresh token, every call failed until
  `connect_to_cookidoo`; the server now logs in again by itself
- HTML entities (`&amp;`) in catalogue steps and notes are decoded

### Changed
- A refused automatic login is not retried for a minute, and a failed editor-page read falls
  back to the built-in device limits for five minutes, instead of new attempts on every call
- `search_recipes` refuses a `max_total_time` below 1
- Catalogue names, ingredients and steps are kept on one line in `search_recipes`,
  `get_recipe_details` and `list_custom_recipes`, as in the other tools
- `pip-audit` is pinned in CI; the license field reads `MIT AND Apache-2.0`

### Security
- HTTP mode without a token rejects requests whose `Host` or `Origin` is not local (DNS
  rebinding) and refuses WebSocket connections
- URL- and JSON-encoded forms of the password are masked too

## [2.0.0] - 2026-11-10

Major release of the fork: 25 new tools, device-aware recipe validation, a security baseline
and release automation. No existing tool was removed or renamed and no parameter changed.

### Breaking
- Recipe settings are checked against the Cookidoo editor's limits for the target Thermomix
  (see Added). Some recipe JSON accepted by 1.1.0 is refused, e.g. blend at speed 10, dough
  over 20 min, browning or steaming for a TM6, Varoma on a TM7. Recipes already on Cookidoo
  stay readable and are only checked when saved again
- `COOKIDOO_DEVICE` no longer accepts TM31 and no longer defaults to TM6 (see Changed)

### Added
- Release workflow on `v*` tags: full CI and security checks, then the Docker image (signed
  keyless with cosign), a Claude Desktop bundle (`.mcpb`, uv runtime) with build provenance,
  a GitHub Release with this changelog section, and the MCP Registry entry
  `io.github.herp75/mcp-cookidoo` (`server.json`). No PyPI package
- `edge` and `sha-*` Docker images are signed too
- `edge` Docker image (amd64/arm64, provenance and SBOM) pushed to GHCR on every change on
  `main`, besides the version tags of releases
- The scheduled live run opens (or comments on) an issue "Live tests failed"
- `docs/architecture.md` (modules, service/tool split, session, step and device flow, how to
  add a tool) and `CONTRIBUTING.md`; README credits, a fuller disclaimer, Docker with an env
  file and in HTTP mode
- Live tests (`tests/live`) against the real Cookidoo API with a dedicated test account:
  read-only with `--live`, plus create/update/delete round trips with `--live-write` (TM6 and
  TM7 recipes, copy, image upload, collections, shopping list, meal plan), each removing what
  it created. Credentials only from `COOKIDOO_TEST_*` / `.env.live`; every tool output and log
  record of the run is checked for the password and tokens
- Weekly "Live tests" workflow (and on demand), with the secrets in a `live` environment; it
  compares the Cookidoo recipe editor (page and script) with the limits in `devices.py` and
  opens an issue when they differ
- Thermomix device awareness: `generate_recipe_structure`, `upload_custom_recipe` and
  `update_custom_recipe` take an optional `device` (`TM5`, `TM6`, `TM7`) and refuse settings
  the device does not support, with the limits of the Cookidoo recipe editor (browning and
  steaming TM7 only, Varoma temperature TM6 only, turbo pulses TM7 only, blend 10 s – 5 min at
  speed 6–8, warm up 37–90 °C at soft/1/2, dough ≤ 20 min, manual ≤ 99 min and ≤ speed 6 with
  heat; TM5 manual settings only). Errors name the allowed values; off-grid times warn
- Default device: the recipe's own devices (update), `COOKIDOO_DEVICE`, the linked devices
  (TM6 rules if a TM6 is among them), then TM6
- Live mode catalog read from the account's Cookidoo recipe editor page (cached 1 h, built-in
  snapshot as fallback, untrusted input: only known names and values, it can only restrict)
- `get_thermomix_modes(device)`: settings and modes per device with limits and examples
- Prompts (en/fr/de) ask for the target Thermomix and pass it on
- Mode rules, editor parser and editor fixtures from tobilektri/mcp-cookidoo (MIT, see NOTICE);
  analysis in `docs/device-modes-analysis.md`
- `copy_recipe_to_custom`: copy a catalogue recipe into a new custom recipe (keeping its
  serving size unless another is given) and return the new ID for editing
- `move_in_meal_plan`: move a planned recipe to another day; it is added to the new day
  before being removed from the old one, and rolled back if that fails; catalogue or custom
  recipe is detected from the plan
- `upload_custom_recipe_image`: set a custom recipe's photo from a local file, ported from
  vitaliemiron/cookidoo-mcp (Apache-2.0, see NOTICE) and hardened: disabled unless
  `COOKIDOO_IMAGE_DIRS` is set, path allowlist checked after resolving symlinks, JPEG/PNG/WebP
  only (checked by content), 10 MB and 50 MP limits, always re-encoded to JPEG without
  EXIF/GPS metadata, TLS verification on, no Cookidoo credentials sent to Cloudinary
- Pillow 13 dependency
- Guided cooking steps in German: settings are written in the notation of the cookidoo.de
  recipe editor (`3 Min./120°C/Linkslauf/Stufe 1`, `Teig kneten/2 Min.`, `Turbo/1 Sek./3x`)
  when `COOKIDOO_LANGUAGE` is German, and a German `create_thermomix_recipe` prompt
  (`language="de"`)
- Shopping list tools: `get_shopping_list`, `add_recipes_to_shopping_list`,
  `remove_recipes_from_shopping_list`, `add_shopping_list_items`, `edit_shopping_list_items`,
  `mark_shopping_list_items`, `remove_shopping_list_items`, `clear_shopping_list`
- Meal plan tools: `get_meal_plan_week`, `add_to_meal_plan`, `remove_from_meal_plan`
- Collection tools: `list_collections` (paginated), `follow_collection`, `unfollow_collection`,
  `create_collection`, `delete_collection`, `add_to_collection`, `remove_from_collection`
- Account tools: `get_account_info`, `list_devices`; and `delete_custom_recipe`
- Tools that accept recipes take official (`recipe_ids`) and custom (`custom_recipe_ids`) IDs
- `clear_shopping_list`, `delete_collection` and `delete_custom_recipe` refuse to run without
  `confirm=true`; destructive tools say in their description what is lost
- Names coming from Cookidoo are collapsed onto one line in tool output, so they cannot fake
  extra fields
- Tool-contract snapshot test (`tests/snapshots/tools.json`): names, annotations and parameters
  of every tool; destructive/read-only hints and `confirm` checked by naming rules
- HTTP mode via `server.py --transport http`: binds to `127.0.0.1` by default; a non-loopback
  `COOKIDOO_MCP_HOST` requires `COOKIDOO_MCP_TOKEN` (32+ characters), checked as a bearer
  token in constant time on every request; unauthenticated `GET /health`
- Secrets (password, tokens, `Authorization` headers, cookies) are redacted from all log
  records and from tool error messages
- Recipe IDs are validated before being put into a URL; `search_recipes` caps `max_results` at 50
- Server instructions tell the model to treat recipe content as data, not instructions
- `LICENSE` (MIT), `NOTICE`, `SECURITY.md`
- CI: Python 3.12 / 3.13 matrix, pyright, coverage gate (85 %); security workflow
  (pip-audit, gitleaks, insecure-pattern guard, dependency review); CodeQL; Docker image built
  and scanned with Trivy on PRs, pushed with provenance and SBOM on tags; Dependabot.
  All actions pinned by commit SHA with least-privilege permissions

### Fixed
- Several tool calls at once could fail with "Session is closed": each started its own first
  login and closed the session the others were using. They now share one login; a forced
  re-login (`connect_to_cookidoo`) swaps the session only after it succeeded
- Empty optional settings (as passed by Claude Desktop for blank fields) use the defaults
- The Docker workflow did not rebuild the image for changes in `tools/` or the prompts
- The mode catalog read only the first chunk of the editor page, so it fell back to the
  built-in list on real connections (found by the live tests)
- `generate_recipe_structure` accepted steps the upload then refused (a setting written twice
  in one step, e.g. "Reis kochen {settings}"); it now renders the steps as the upload does
- Images under 80 pixels on a side are refused before upload (Cloudinary's moderation rejects
  them), and Cloudinary's reason is shown, cleaned up, when it rejects an upload
- Turbo sends `pulseCount` only for more than one pulse (a TM7 setting), as the Cookidoo
  editor does, and the step text no longer says "1x"
- `get_meal_plan_week` described and labelled the result as the calendar week containing
  `day`; Cookidoo returns the 7 days starting at `day`, which is now what it says

### Changed
- Tool descriptions state their side effects more precisely: `generate_recipe_structure`
  changes nothing, `upload_custom_recipe` / `copy_recipe_to_custom` / `create_collection`
  create another item on each call, `update_custom_recipe` overwrites for good
- `COOKIDOO_DEVICE` no longer defaults to TM6 (unset: detected from the account) and no longer
  accepts TM31
- `generate_recipe_structure` returns the recipe JSON as the first content block, unchanged,
  and the device check notes as a second block
- New tools live in a `tools/` package, one module per group
- Docker image: Alpine-based multi-stage build (uv only in the build stage), runs as a
  non-root user, base images pinned by digest and security updates applied, only server
  files copied

### Security
- Cookidoo's OAuth access and refresh tokens are masked in errors and logs, like the password
- fastmcp upgraded to 4.1.2 (GHSA-7xgj-8392-5q4r, GHSA-vqqp-x5qm-5qp4)

## [1.1.0] - 2026-10-20

### Added
- Guided cooking: a recipe step can be an object whose Thermomix settings are written into its
  text and preset on the machine: manual settings (time, temperature, speed, reverse) and the
  dough, browning, steaming, turbo, rice cooker, warm-up and blend modes, with the limits the
  Cookidoo API accepts. Plain-text steps are unchanged
- Ingredient links: words of a step can be linked to a line of the ingredient list
- `get_custom_recipe` returns steps with settings and links in the same format (read from the
  raw API response, so turbo pulses and sub-second times are kept), so editing a recipe keeps
  them
- The `create_thermomix_recipe` prompt asks for structured steps

## [1.0.0] - 2026-10-20

First stable release, rebuilt on cookidoo-api 0.19 and FastMCP 4.

### Added
- `search_recipes`: search the catalogue by keywords and/or ingredients, with a maximum total time
- `list_custom_recipes`, `get_custom_recipe` and `update_custom_recipe` to read and edit your own recipes
- `create_thermomix_recipe` MCP prompt (English / French) for the guided recipe workflow
- Automatic login on first use; `connect_to_cookidoo` is now optional
- `COOKIDOO_COUNTRY`, `COOKIDOO_LANGUAGE` and `COOKIDOO_DEVICE` settings
- STDIO entrypoint (`uv run server.py`) for Claude Desktop / Claude Code
- Docker image published to `ghcr.io/alexandrepa/mcp-cookidoo`
- Tests and CI

### Changed
- Recipe creation uses cookidoo-api's native custom-recipe API instead of hand-written HTTP calls
- `generate_recipe_structure` accepts lists, and only splits text on new lines, so ingredients like "300 g potatoes, sliced" stay intact
- Tool errors are reported as MCP errors, and tools carry read-only / write annotations
- Requires Python 3.12+; dependencies managed with uv (`pyproject.toml`, `uv.lock`)

### Fixed
- Recipe upload failing with recent cookidoo-api versions (`'Cookidoo' object has no attribute 'auth_data'`)
- TLS certificate verification was disabled
- Debug output on stdout broke the STDIO transport
- Blocking `time.sleep` in async code
- Recipe URLs starting with `https://https://`
- `get_recipe_details` never showed the steps and showed seconds as minutes

## [0.1.0] - 2025-10-12

Initial version: connect, get recipe details, generate and upload custom recipes.

[1.0.0]: https://github.com/alexandrepa/mcp-cookidoo/releases/tag/v1.0.0
