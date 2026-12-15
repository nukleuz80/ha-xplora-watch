"""Private storage and authenticated delivery for Xplora media."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from collections.abc import Collection
from pathlib import Path
from tempfile import mkdtemp
from typing import Final

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

MEDIA_DIRECTORY: Final = "xplora_watch_media"
MEDIA_URL: Final = f"/api/{DOMAIN}/media"
MEDIA_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,160}")

_MEDIA_KINDS: Final = {
    "image": ("image", "jpeg"),
    "video": ("video", "mp4"),
    "video_thumb": ("video/thumb", "jpeg"),
    "voice": ("voice", "mp3"),
}
_LEGACY_MSG_ID: Final = re.compile(r"[0-9a-fA-F]{32,33}|demo-msg-3")
_MIGRATION_LOCK: HassKey[asyncio.Lock] = HassKey("xplora_watch_media_migration_lock")
_LOGGER = logging.getLogger(__name__)


def safe_media_path(hass: HomeAssistant, directory: str, filename: str) -> Path | None:
    """Resolve a cache path without following symlinks inside the config root (executor only)."""
    try:
        path = Path(hass.config.path("")).resolve() / MEDIA_DIRECTORY / directory / filename
        if path.resolve() == path:
            return path
    except OSError:
        pass
    return None


def cached_media_file(hass: HomeAssistant, directory: str, filename: str) -> Path | None:
    """Find an existing regular file in the private media cache (executor only)."""
    path = safe_media_path(hass, directory, filename)
    return path if path is not None and path.is_file() else None


class XploraMediaView(HomeAssistantView):
    """Serve cached attachments and profile pictures via HA authentication."""

    url = f"{MEDIA_URL}/{{kind}}/{{filename}}"
    name = f"api:{DOMAIN}:media"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request, kind: str, filename: str) -> web.FileResponse:
        """Return a regular file of the requested media kind."""
        media = _MEDIA_KINDS.get(kind)
        if media is None:
            raise web.HTTPNotFound
        directory, extension = media
        stem, dot, suffix = filename.rpartition(".")
        if not dot or suffix != extension or not MEDIA_ID.fullmatch(stem):
            raise web.HTTPNotFound

        path = await self._hass.async_add_executor_job(cached_media_file, self._hass, directory, filename)
        if path is None:
            raise web.HTTPNotFound
        # aiohttp opens the file and handles range requests in FileResponse.
        return web.FileResponse(path, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


def _remove_message_media(hass: HomeAssistant, msg_id: str) -> int:
    removed = 0
    for directory, extension in _MEDIA_KINDS.values():
        path = cached_media_file(hass, directory, f"{msg_id}.{extension}")
        if path is None:
            continue
        try:
            path.unlink()
            removed += 1
        except OSError as err:
            _LOGGER.warning("Could not remove cached media %s: %s", path.name, err)
    return removed


async def async_remove_message_media(hass: HomeAssistant, msg_id: str) -> int:
    """Delete every cached attachment of a message (image, voice, video and its thumbnail)."""
    if not MEDIA_ID.fullmatch(msg_id):
        return 0
    return await hass.async_add_executor_job(_remove_message_media, hass, msg_id)


async def async_prepare_media(hass: HomeAssistant, known_wuids: Collection[str]) -> None:
    """Create the cache and migrate legacy files, serializing concurrent entry setups."""
    lock = hass.data.setdefault(_MIGRATION_LOCK, asyncio.Lock())
    async with lock:
        await hass.async_add_executor_job(_prepare_media, Path(hass.config.path()), frozenset(known_wuids))


def _prepare_media(config_root: Path, known_wuids: frozenset[str]) -> None:
    for kind, (directory, extension) in _MEDIA_KINDS.items():
        try:
            root = config_root.resolve()
            destination = root / MEDIA_DIRECTORY / directory
            if destination.resolve() != destination:
                _LOGGER.warning("Skipping Xplora media setup for symlinked directory %s", destination)
                continue
            destination.mkdir(parents=True, exist_ok=True)
            legacy = root / "www" / directory
            if legacy.resolve() != legacy or not legacy.is_dir():
                continue
            extensions = {f".{extension}", ".amr"} if kind == "voice" else {f".{extension}"}
            for source in legacy.iterdir():
                if source.suffix not in extensions:
                    continue
                stem = source.stem
                if not _LEGACY_MSG_ID.fullmatch(stem) and not (kind == "image" and stem in known_wuids and MEDIA_ID.fullmatch(stem)):
                    continue
                _move_legacy_media(source, destination)
        except OSError:
            _LOGGER.warning("Could not prepare or migrate the Xplora %s directory", directory, exc_info=True)


def _move_legacy_media(source: Path, destination: Path) -> None:
    try:
        if source.is_symlink() or not source.is_file():
            return
        target = destination / source.name
        if target.exists() or target.is_symlink():
            # Preserve both copies and remove public access to the legacy one.
            target = Path(mkdtemp(prefix="legacy-", dir=destination)) / source.name
        shutil.move(source, target)
    except OSError:
        _LOGGER.warning("Could not move legacy Xplora media file %s", source, exc_info=True)
