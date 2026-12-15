"""HelperClasses Xplora® Watch Version 2."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp
from geopy import distance
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.const import ATTR_LATITUDE, ATTR_LONGITUDE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    DATA_FRONTEND_REGISTERED,
    DAYS,
    DEFAULT_LANGUAGE,
    DOMAIN,
    FRONTEND_SCRIPT_FILE,
    FRONTEND_SCRIPT_URL,
    HOME,
    WEEKDAY_KEYS,
)
from .media import MEDIA_ID, cached_media_file, safe_media_path

if TYPE_CHECKING:
    from .pyxplora_api.pyxplora_api_async import PyXploraApi

_LOGGER = logging.getLogger(__name__)


def watch_user_label(controller: PyXploraApi, wuid: str) -> str:
    """Human-readable label for a watch id: the child's name, falling back to the id.

    `getWatchUserNames(str)` returns the child's name when the watch is known, but `[]`
    when it is not, so guard for a non-empty string before using it.
    """
    name = controller.getWatchUserNames(wuid)
    return name if isinstance(name, str) and name else wuid


def account_token(alias: str, display_name: str, user_id: str) -> str:
    """Per-account differentiator for a watch's device name (and, when it slugifies, its entity slug).

    The same physical watch can be linked to several accounts (dad + mom + brother); the token
    tells those copies apart in the UI. Resolution order is **Account alias -> Account display
    name (`getUserName()`) -> opaque account id (`getUserID()`)**: the user-set alias wins when
    present, then the Account display name when non-empty, otherwise the opaque account id (which
    always exists, so the returned *string* is never empty and the device name always has a label).

    That non-empty string drives the device name verbatim ("Dana Watch (👍)"). It does **not**
    guarantee an entity-slug segment: a non-slugifiable alias (emoji / punctuation-only) is returned
    as-is here but drops out of the slug (see `entity.branded_object_id`), so the entity id falls
    back to its pre-token form and Home Assistant de-duplicates any collision with a numeric suffix.
    That is cosmetic; we deliberately do not reject or rewrite such an alias.
    """
    if alias.strip():
        return alias
    if display_name.strip():
        return display_name
    return user_id


async def async_register_frontend_card(hass: HomeAssistant) -> None:
    """Serve the bundled custom Lovelace card and register it as a storage-mode Lovelace resource (once).

    Registers a static path for `www/xplora-watch-card.js` and, deferred to HA start, adds the bundle
    as a Lovelace *resource* so the card is available in dashboards without the user adding one by
    hand. It is deliberately NOT loaded via `add_extra_js_url` (see the body for why -- issue #5). The
    `DATA_FRONTEND_REGISTERED` flag makes this idempotent across config entries and reloads (the
    static-path registration would otherwise raise on the second call).
    """
    from homeassistant.components.http import StaticPathConfig
    from homeassistant.helpers.start import async_at_started
    from homeassistant.loader import async_get_integration

    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(DATA_FRONTEND_REGISTERED):
        return

    # The HTTP integration may not be ready (or present at all, e.g. in unit tests). The card is
    # optional polish -- the sensors + services work without it -- so never let a missing/failed
    # frontend registration abort the whole config-entry setup.
    if getattr(hass, "http", None) is None:
        _LOGGER.debug("hass.http unavailable; skipping frontend card registration")
        return

    card_path = os.path.join(os.path.dirname(__file__), "www", FRONTEND_SCRIPT_FILE)
    try:
        # Cache-bust the module URL with the integration version so browsers fetch the new card
        # after an update instead of serving a stale cached file. The static path stays the plain
        # URL -- the HTTP static handler ignores the query string when matching.
        try:
            integration = await async_get_integration(hass, DOMAIN)
            version = str(integration.version or "0")
        except Exception:  # noqa: BLE001 -- the version is only a cache hint; fall back if unavailable
            version = "0"
        versioned_url = f"{FRONTEND_SCRIPT_URL}?v={version}"
        await hass.http.async_register_static_paths([StaticPathConfig(FRONTEND_SCRIPT_URL, card_path, False)])

        # Register the card bundle ONLY as a storage-mode Lovelace *resource* -- deliberately NOT via
        # `add_extra_js_url`.
        #
        # Why: HA installs the scoped-custom-element-registry polyfill, which REPLACES
        # `window.customElements` with a fresh registry early in app boot. `add_extra_js_url` loads
        # the bundle during that early boot, so its `customElements.define(...)` calls run against the
        # ORIGINAL (native) registry -- which the polyfill then swaps out. HA looks cards up in the
        # polyfilled registry and never finds ours, rendering "Custom element doesn't exist" on every
        # view (worst after a hard refresh, but really on every render). Lovelace resources are loaded
        # later, when the dashboard panel initialises -- after the polyfill is in place -- so the
        # definitions land on the registry HA actually uses.
        #
        # Deferred to HA-start so the `lovelace` resource collection is ready (runs immediately if HA
        # has already started, e.g. the integration was added at runtime). Best-effort: a no-op in
        # YAML mode, where resources are user-managed.
        async def _register_resource(_hass: HomeAssistant) -> None:
            try:
                await _register_lovelace_resource(_hass, versioned_url)
            except Exception as err:  # noqa: BLE001 -- resource is best-effort; never break startup
                _LOGGER.debug("Could not register Lovelace resource for the card (%s)", err)

        async_at_started(hass, _register_resource)
        domain_data[DATA_FRONTEND_REGISTERED] = True
        _LOGGER.debug("Scheduled Xplora® Watch frontend card resource registration for %s", versioned_url)
    except Exception as err:  # noqa: BLE001 -- best-effort; card is optional, must not block setup
        _LOGGER.warning("Could not register Xplora® Watch frontend card (%s)", err)


async def _register_lovelace_resource(hass: HomeAssistant, versioned_url: str) -> None:
    """Add (or version-update) the card bundle as a storage-mode Lovelace resource.

    Storage-mode resources are loaded by the dashboard panel after the scoped-custom-element-registry
    polyfill is installed, so the bundle's `customElements.define(...)` calls land on the registry HA
    actually uses. No-op when Lovelace runs in YAML mode (resources are user-managed and the
    collection is read-only) or when the data isn't available yet.
    """
    lovelace = hass.data.get("lovelace")
    # Newer HA exposes a `LovelaceData` dataclass with `.resources`; older builds used a dict.
    resources = getattr(lovelace, "resources", None)
    if resources is None and isinstance(lovelace, dict):
        resources = lovelace.get("resources")
    # Only storage-mode collections are writable (they expose `async_create_item`).
    if resources is None or not hasattr(resources, "async_create_item"):
        return

    if not getattr(resources, "loaded", True):
        await resources.async_load()

    base_url = versioned_url.split("?", 1)[0]
    for item in resources.async_items():
        if str(item.get("url", "")).split("?", 1)[0] == base_url:
            # Already present -- keep the `?v=` cache-bust current so an upgrade isn't served stale.
            if item.get("url") != versioned_url and hasattr(resources, "async_update_item"):
                await resources.async_update_item(item["id"], {"url": versioned_url})
            return

    await resources.async_create_item({"res_type": "module", "url": versioned_url})
    _LOGGER.debug("Registered Xplora® Watch card as a Lovelace resource: %s", versioned_url)


def time_str_to_minutes(value: str) -> int:
    """Convert a ``HH:MM`` (or ``HH:MM:SS``) time string to minutes since midnight.

    Inverse of ``PyXplora._helperTime``; used to turn the time entered in the CRUD services
    into the integer the GraphQL alarm/silent mutations expect.
    """
    parts = value.strip().split(":")
    if len(parts) < 2:
        raise ValueError(f"Invalid time '{value}', expected HH:MM")
    hours, minutes = int(parts[0]), int(parts[1])
    if not (0 <= hours < 24 and 0 <= minutes < 60):
        raise ValueError(f"Time out of range '{value}'")
    return hours * 60 + minutes


def weekdays_to_week_repeat(weekdays: list[str]) -> str:
    """Convert a list of canonical weekday keys (see ``WEEKDAY_KEYS``) to the 7-char
    ``weekRepeat`` "0"/"1" string the watch uses (index 0 = Sunday .. 6 = Saturday)."""
    selected = {str(day).strip().lower() for day in weekdays}
    return "".join("1" if key in selected else "0" for key in WEEKDAY_KEYS)


def week_repeat_to_weekdays(week_repeat: str) -> list[str]:
    """Inverse of ``weekdays_to_week_repeat``: 7-char ``weekRepeat`` -> canonical weekday keys."""
    return [WEEKDAY_KEYS[i] for i, flag in enumerate(week_repeat) if i < len(WEEKDAY_KEYS) and flag == "1"]


def week_repeat_to_localized_days(week_repeat: str, language: str) -> str:
    """Render a ``weekRepeat`` string as a localized, comma-separated day list (e.g. "Mo, Tu")."""
    names = DAYS.get(language, DAYS[DEFAULT_LANGUAGE])
    return ", ".join(names[i] for i, flag in enumerate(week_repeat) if i < len(names) and flag == "1")


def get_location_distance_meter(hass: HomeAssistant, lat_lng: tuple[float, float]) -> int:
    """Get the distance in meters between two lat / lng points."""
    home_state = hass.states.get(HOME)
    if home_state is None:
        raise HomeAssistantError(f"Zone '{HOME}' not found")
    home_zone = home_state.attributes
    return int(
        distance.distance(
            (home_zone[ATTR_LATITUDE], home_zone[ATTR_LONGITUDE]),
            lat_lng,
        ).m
    )


def is_distance_in_radius(home_lat_lng: tuple[float, float], lat_lng: tuple[float, float], radius: int) -> bool:
    """Checks if distance is within radius of home."""
    if radius >= int(distance.distance(home_lat_lng, lat_lng).m):
        return True
    return False


async def chat_media_cached(hass: HomeAssistant, file_name: str, file_type: str, file_dir: str) -> bool:
    """Whether a downloaded chat attachment already exists in the private cache."""
    path = await hass.async_add_executor_job(cached_media_file, hass, file_dir, f"{file_name}.{file_type}")
    return path is not None


async def encoded_base64_string_to_file(hass: HomeAssistant, base64_string: str, file_name: str, file_type: str, file_dir: str) -> None:
    """Convert a base64-encoded string to a file in the private cache.

    The write runs in the executor so a large attachment (image/video) can't block the event loop.
    """
    if not isinstance(base64_string, str) or not MEDIA_ID.fullmatch(file_name):
        return

    def _write() -> None:
        target = safe_media_path(hass, file_dir, f"{file_name}.{file_type}")
        if target is not None and not target.exists():
            target.write_bytes(base64.b64decode(base64_string))

    await hass.async_add_executor_job(_write)


async def encoded_base64_string_to_mp3_file(hass: HomeAssistant, base64_string: str, file_name: str) -> None:
    """Convert a base64-encoded AMR voice message to an mp3 file.

    The conversion runs Home Assistant's configured ffmpeg binary in a subprocess (ffmpeg decodes
    AMR natively), off the event loop -- the watch returns voice messages as AMR, which browsers
    can't play, so we transcode to mp3 once and cache it in the private voice directory.
    """
    if not MEDIA_ID.fullmatch(file_name):
        return

    def _write_amr() -> tuple[Path, Path] | None:
        mp3_path = safe_media_path(hass, "voice", f"{file_name}.mp3")
        amr_path = safe_media_path(hass, "voice", f"{file_name}.amr")
        if mp3_path is None or amr_path is None or mp3_path.exists():
            return None
        amr_path.write_bytes(base64.b64decode(base64_string))
        return amr_path, mp3_path

    paths = await hass.async_add_executor_job(_write_amr)
    if paths is None:
        return
    amr_path, mp3_path = paths
    try:
        try:
            ffmpeg_binary = get_ffmpeg_manager(hass).binary
        except KeyError, ValueError:
            # The `ffmpeg` integration isn't set up (it's an `after_dependency`, not forced). Most
            # installs get it via `default_config`; on a minimal one the user must add `ffmpeg:` to
            # configuration.yaml. Skip gracefully rather than crash the read.
            _LOGGER.warning(
                "Home Assistant's ffmpeg integration is not set up, so voice message %s can't be "
                "converted to mp3. Enable it via `default_config:` or add `ffmpeg:` to configuration.yaml.",
                file_name,
            )
            return
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_binary,
            "-y",
            "-i",
            str(amr_path),
            str(mp3_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            _LOGGER.error("ffmpeg failed converting %s (exit %s): %s", amr_path, proc.returncode, stderr.decode("utf-8", "replace"))
    finally:
        await hass.async_add_executor_job(lambda: amr_path.unlink(missing_ok=True))


async def download_image_to_file(hass: HomeAssistant, session: aiohttp.ClientSession, url: str, file_name: str) -> bool:
    """Cache the watch profile picture in the private image directory.

    Mirrors the skip-if-exists behaviour of :func:`encoded_base64_string_to_file`: once a watch's
    icon is cached, it is served locally instead of re-hitting the remote URL on every setup.
    Returns whether the file is present locally afterwards, so the caller can fall back to a
    default icon on failure.
    """
    if not MEDIA_ID.fullmatch(file_name):
        return False
    target = await hass.async_add_executor_job(safe_media_path, hass, "image", f"{file_name}.jpeg")
    if target is None:
        return False
    if await hass.async_add_executor_job(target.is_file):
        return True

    try:
        resp = await session.get(url=url, timeout=aiohttp.ClientTimeout(total=5))
        if resp.status != 200:
            return False
        content = await resp.read()
    except aiohttp.ClientError as exc:
        _LOGGER.warning("Failed to download watch icon from %s: %s", url, exc)
        return False

    await hass.async_add_executor_job(target.write_bytes, content)
    return True
