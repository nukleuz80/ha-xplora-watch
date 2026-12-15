"""The media route uses Home Assistant's HTTP authentication and signed paths."""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator, WebSocketGenerator
from yarl import URL

from custom_components.xplora_watch.const import DOMAIN

_MEDIA_URL = "/api/xplora_watch/media"


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    return str(tmp_path)


@pytest.fixture
async def media_cache(hass: HomeAssistant, tmp_path: Path) -> Path:
    assert await async_setup_component(hass, DOMAIN, {})
    return tmp_path / "xplora_watch_media"


async def test_media_requires_authentication(media_cache: Path, hass_client_no_auth: ClientSessionGenerator) -> None:
    (media_cache / "image/photo.jpeg").write_bytes(b"photo")
    client = await hass_client_no_auth()
    async with client.get(f"{_MEDIA_URL}/image/photo.jpeg") as response:
        assert response.status == 401


@pytest.mark.parametrize(
    ("kind", "filename", "directory", "content_type"),
    [
        ("image", "photo-1.jpeg", "image", "image/jpeg"),
        ("video_thumb", "thumb_1.jpeg", "video/thumb", "image/jpeg"),
        ("video", "clip.mp4", "video", "video/mp4"),
        ("voice", "clip.mp3", "voice", "audio/mpeg"),
    ],
)
async def test_authenticated_media_response(
    media_cache: Path, hass_client: ClientSessionGenerator, kind: str, filename: str, directory: str, content_type: str
) -> None:
    (media_cache / directory / filename).write_bytes(b"0123456789")
    client = await hass_client()
    async with client.get(f"{_MEDIA_URL}/{kind}/{filename}", headers={"Range": "bytes=1-3"}) as response:
        assert response.status == 206
        assert response.content_type == content_type
        assert await response.read() == b"123"
        assert response.headers["Cache-Control"] == "private, no-store"


async def test_media_accepts_ha_websocket_signed_paths(
    hass: HomeAssistant, media_cache: Path, hass_ws_client: WebSocketGenerator, hass_client_no_auth: ClientSessionGenerator
) -> None:
    path = f"{_MEDIA_URL}/voice/clip.mp3"
    (media_cache / "voice/clip.mp3").write_bytes(b"audio")
    assert await async_setup_component(hass, "auth", {})
    ws = await hass_ws_client()
    await ws.send_json_auto_id({"type": "auth/sign_path", "path": path, "expires": 3600})
    result = await ws.receive_json()
    assert result["success"]
    signed_path = result["result"]["path"]
    assert signed_path.startswith(f"{path}?authSig=")

    client = await hass_client_no_auth()
    async with client.get(signed_path) as response:
        assert response.status == 200
        assert await response.read() == b"audio"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("sound/photo.jpeg", {404}),
        ("voice/clip.amr", {404}),
        ("image/missing.jpeg", {404}),
        ("image/bad.name.jpeg", {404}),
        ("image/..%2fsecret.jpeg", {400, 404}),
    ],
)
async def test_invalid_or_missing_media_is_rejected(
    media_cache: Path, hass_client: ClientSessionGenerator, path: str, expected: set[int]
) -> None:
    (media_cache / "secret.jpeg").write_bytes(b"outside the image directory")
    client = await hass_client()
    async with client.get(URL(f"{_MEDIA_URL}/{path}", encoded=True)) as response:
        assert response.status in expected


async def test_media_rejects_symlink(media_cache: Path, hass_client: ClientSessionGenerator) -> None:
    secret = media_cache.parent / "secret.jpeg"
    secret.write_bytes(b"outside the media cache")
    (media_cache / "image/photo.jpeg").symlink_to(secret)
    client = await hass_client()
    async with client.get(f"{_MEDIA_URL}/image/photo.jpeg") as response:
        assert response.status == 404


async def test_remove_message_media_deletes_every_attachment(hass: HomeAssistant, media_cache: Path) -> None:
    from custom_components.xplora_watch.media import async_remove_message_media

    files = [media_cache / name for name in ("image/m1.jpeg", "voice/m1.mp3", "video/m1.mp4", "video/thumb/m1.jpeg")]
    keep = media_cache / "image/m2.jpeg"
    for path in [*files, keep]:
        path.write_bytes(b"x")

    assert await async_remove_message_media(hass, "m1") == 4
    assert not any(path.exists() for path in files)
    assert keep.exists()
    assert await async_remove_message_media(hass, "m1") == 0
    assert await async_remove_message_media(hass, "../m2") == 0
    assert keep.exists()
