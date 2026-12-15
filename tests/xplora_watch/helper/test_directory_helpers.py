"""Tests for the private media cache and migration at setup."""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xplora_watch.const import CONF_WATCHES, DOMAIN
from custom_components.xplora_watch.media import async_prepare_media


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    return str(tmp_path)


async def test_prepare_media_creates_private_directories(hass: HomeAssistant, tmp_path: Path) -> None:
    await async_prepare_media(hass, set())
    await async_prepare_media(hass, set())

    for directory in ("image", "voice", "video", "video/thumb"):
        assert (tmp_path / "xplora_watch_media" / directory).is_dir()
        assert not (tmp_path / "www" / directory).exists()


async def test_media_migration_moves_only_recognized_files(hass: HomeAssistant, tmp_path: Path) -> None:
    legacy = tmp_path / "www"
    private = tmp_path / "xplora_watch_media"
    msg_id = "0123456789abcdef" * 2
    watch_id = "known-watch"
    moved = {
        f"image/{watch_id}.jpeg",
        f"image/{msg_id}a.jpeg",
        f"video/{msg_id}.mp4",
        f"video/thumb/{msg_id}.jpeg",
        f"voice/{msg_id}.amr",
        f"voice/{msg_id}.mp3",
        "voice/demo-msg-3.mp3",
    }
    untouched = {"image/another-watch.jpeg", "image/holiday.jpeg", f"image/{msg_id}.png", "video/movie.mp4", "voice/song.mp3"}
    for filename in moved | untouched:
        (legacy / filename).parent.mkdir(parents=True, exist_ok=True)
        (legacy / filename).write_text(filename)
    symlink = legacy / f"image/{'a' * 32}.jpeg"
    symlink.symlink_to(legacy / "image/holiday.jpeg")

    await async_prepare_media(hass, {watch_id})
    await async_prepare_media(hass, {watch_id})

    for filename in moved:
        assert not (legacy / filename).exists()
        assert (private / filename).read_text() == filename
        assert (legacy / filename).parent.is_dir()
    for filename in untouched:
        assert (legacy / filename).read_text() == filename
        assert not (private / filename).exists()
    assert symlink.is_symlink()


async def test_media_migration_preserves_existing_private_file(hass: HomeAssistant, tmp_path: Path) -> None:
    filename = f"{'b' * 32}.mp3"
    old = tmp_path / "www/voice" / filename
    cached = tmp_path / "xplora_watch_media/voice" / filename
    for path in (old, cached):
        path.parent.mkdir(parents=True)
    old.write_bytes(b"old")
    cached.write_bytes(b"cached")

    await async_prepare_media(hass, set())
    await async_prepare_media(hass, set())

    assert not old.exists()
    assert cached.read_bytes() == b"cached"
    [migrated] = cached.parent.glob(f"legacy-*/{filename}")
    assert migrated.read_bytes() == b"old"


async def test_component_setup_migrates_configured_watch_picture_without_xplora(hass: HomeAssistant, tmp_path: Path) -> None:
    known_watch = "configured-watch"
    MockConfigEntry(domain=DOMAIN, options={CONF_WATCHES: [known_watch]}, disabled_by=ConfigEntryDisabler.USER).add_to_hass(hass)
    old = tmp_path / "www/image" / f"{known_watch}.jpeg"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"profile picture")

    assert await async_setup_component(hass, DOMAIN, {})

    assert not old.exists()
    assert (tmp_path / "xplora_watch_media/image" / old.name).read_bytes() == b"profile picture"
