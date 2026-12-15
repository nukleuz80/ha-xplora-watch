"""Single-watch actions for the Xplora chat."""

from __future__ import annotations

import asyncio
from base64 import b64decode, b64encode, encodebytes
from binascii import Error as Base64Error
from contextlib import suppress
from typing import TYPE_CHECKING
from uuid import uuid4

from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .media import MEDIA_ID, cached_media_file
from .pyxplora_api.exception_classes import AuthError, RateLimitError
from .pyxplora_api.exception_classes import ConnectionError as XploraConnectionError

if TYPE_CHECKING:
    from .coordinator import XploraDataUpdateCoordinator

CHAT_ACTIONS_KEY = "xplora_watch_chat_actions"
_MAX_BASE64 = 2_000_000
_MAX_MEDIA_BYTES = _MAX_BASE64 // 4 * 3
_AUDIO_INPUTS = {"audio/webm": "matroska", "audio/ogg": "ogg", "audio/mp4": "mov"}


def _error(key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


def _read_cached_media(hass: HomeAssistant, directory: str, filename: str) -> bytes | None:
    """Read an existing attachment without exposing a public URL."""
    path = cached_media_file(hass, directory, filename)
    if path is None:
        return None
    try:
        with path.open("rb") as attachment:
            data = attachment.read(_MAX_MEDIA_BYTES + 1)
    except OSError:
        return None
    return data if 0 < len(data) <= _MAX_MEDIA_BYTES else None


async def _resolve_chat(
    hass: HomeAssistant, entity_id: str, user_id: str, permission: str
) -> tuple[XploraDataUpdateCoordinator, str]:
    """Resolve the target via the same account mapping as the other watch actions."""
    from .services import _resolve_device  # noqa: PLC0415

    entity = er.async_get(hass).async_get(entity_id)
    if entity is None or entity.platform != DOMAIN or entity.disabled or not entity.device_id:
        raise _error("no_xplora_device")
    user = await hass.auth.async_get_user(user_id)
    if user is None or not user.permissions.check_entity(entity_id, permission):
        raise Unauthorized
    resolved = _resolve_device(hass, entity.device_id)
    if resolved is None:
        raise _error("no_xplora_device")
    _, coordinator, uid = resolved
    return coordinator, uid


def _voice_duration(content: bytes) -> int:
    """Count complete AMR-NB frames and return whole seconds."""
    header = b"#!AMR\n"
    if not content.startswith(header):
        raise _error("chat_media_invalid")
    frame_bytes = {0: 13, 1: 14, 2: 16, 3: 18, 4: 20, 5: 21, 6: 27, 7: 32, 8: 6, 15: 1}
    offset = len(header)
    frames = 0
    while offset < len(content):
        frame_header = content[offset]
        size = frame_bytes.get((frame_header >> 3) & 15)
        if size is None or frame_header & 0x83 or offset + size > len(content):
            raise _error("chat_media_invalid")
        offset += size
        frames += 1
        if frames > 750:
            raise _error("chat_media_invalid")
    if not frames:
        raise _error("chat_media_invalid")
    return frames // 50


async def _ffmpeg(
    binary: str, source: bytes, input_options: tuple[str, ...],
    output_options: tuple[str, ...], *, max_seconds: int = 15,
) -> bytes | None:
    """Run a bounded conversion using only pipes."""
    try:
        process = await asyncio.create_subprocess_exec(
            binary, "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "pipe",
            *input_options, "-i", "pipe:0", "-map", "0:a:0", "-t", str(max_seconds),
            "-vn", "-map_metadata", "-1", *output_options, "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:
        raise _error("chat_audio_encoder") from exc
    try:
        async with asyncio.timeout(12):
            encoded, _ = await process.communicate(source)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
        raise
    return encoded if process.returncode == 0 and encoded else None


async def _encode_voice(
    hass: HomeAssistant, source: bytes, input_format: str
) -> tuple[bytes, dict[str, str | int]]:
    """Use AMR when available and the app's MP3 path on other builds."""
    try:
        binary = get_ffmpeg_manager(hass).binary
        decoded = await _ffmpeg(binary, source, ("-f", input_format), ("-ac", "1", "-ar", "8000", "-f", "s16le"))
        if not decoded:
            raise _error("chat_audio_encoder")
        input_options = ("-f", "s16le", "-ar", "8000", "-ac", "1")
        amr = await _ffmpeg(binary, decoded, input_options, ("-c:a", "libopencore_amrnb", "-b:a", "12.2k", "-f", "amr"))
        if amr:
            return amr, {"type": "VOICE", "duration": _voice_duration(amr)}
        mp3 = await _ffmpeg(binary, decoded, input_options, ("-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k", "-f", "mp3"))
    except (KeyError, TimeoutError) as exc:
        raise _error("chat_audio_encoder") from exc
    if not mp3:
        raise _error("chat_audio_encoder")
    return mp3, {"type": "MP3", "duration": len(decoded) // 16000, "fileName": f"audio-{uuid4().hex}.mp3"}


def register_chat_actions(hass: HomeAssistant) -> None:
    """Expose local callbacks without putting media on the HA event bus."""

    async def get_phrases(entity_id: str, user_id: str) -> list[str]:
        coordinator, uid = await _resolve_chat(hass, entity_id, user_id, POLICY_READ)
        try:
            rows = await coordinator._with_recovery(lambda: coordinator.controller.get_chat_phrases(uid))
        except (AuthError, RateLimitError, XploraConnectionError) as exc:
            raise _error("chat_api_failed") from exc
        if rows is None:
            raise _error("chat_api_failed")
        texts: list[str] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            text = item.get("phrase")
            status = item.get("status")
            if isinstance(status, str) and status.lower() in {"deleted", "inactive", "disabled"}:
                continue
            if isinstance(text, str) and (text := text.strip()) and len(text) <= 512 and text not in texts:
                texts.append(text)
        return texts[:5]

    async def send_media(entity_id: str, user_id: str, mime_type: str, content_base64: str) -> None:
        coordinator, uid = await _resolve_chat(hass, entity_id, user_id, POLICY_CONTROL)
        if mime_type not in {"image/jpeg", "audio/amr", *_AUDIO_INPUTS} or not 0 < len(content_base64) <= _MAX_BASE64:
            raise _error("chat_media_invalid")
        try:
            raw = b64decode(content_base64, validate=True)
        except (ValueError, Base64Error) as exc:
            raise _error("chat_media_invalid") from exc
        if mime_type == "image/jpeg":
            if not raw.startswith(b"\xff\xd8\xff") or not raw.endswith(b"\xff\xd9"):
                raise _error("chat_media_invalid")
            variables = {"type": "IMAGE", "format": "jpg"}
        else:
            if mime_type == "audio/amr":
                variables = {"type": "VOICE", "duration": _voice_duration(raw)}
            else:
                raw, variables = await _encode_voice(hass, raw, _AUDIO_INPUTS[mime_type])
        variables["body"] = encodebytes(raw).decode("ascii")
        try:
            reference = await coordinator._with_recovery(
                lambda: coordinator.controller.send_chat_media(uid, variables)
            )
        except (AuthError, RateLimitError, XploraConnectionError) as exc:
            raise _error("chat_api_failed") from exc
        if not reference:
            raise _error("chat_api_failed")
    async def get_media(
        entity_id: str, user_id: str, message_id: str, kind: str
    ) -> dict[str, str]:
        coordinator, uid = await _resolve_chat(hass, entity_id, user_id, POLICY_READ)
        if not MEDIA_ID.fullmatch(message_id):
            raise _error("chat_media_invalid")
        if kind == "IMAGE":
            mime_type = "image/jpeg"
            directory, filename = "image", f"{message_id}.jpeg"
            fetch = coordinator.controller.get_chat_image
        elif kind in {"VOICE", "MP3"}:
            mime_type = "audio/mpeg"
            directory, filename = "voice", f"{message_id}.mp3"
            fetch = (
                coordinator.controller.get_chat_voice
                if kind == "VOICE"
                else coordinator.controller.get_chat_mp3
            )
        else:
            raise _error("chat_media_invalid")

        raw = await hass.async_add_executor_job(_read_cached_media, hass, directory, filename)
        if raw is None:
            try:
                body = await coordinator._with_recovery(lambda: fetch(uid, message_id))
            except (AuthError, RateLimitError, XploraConnectionError) as exc:
                raise _error("chat_api_failed") from exc
            if not isinstance(body, str) or not 0 < len(body) <= _MAX_BASE64 + 30_000:
                raise _error("chat_media_invalid")
            try:
                raw = b64decode("".join(body.split()), validate=True)
            except (ValueError, Base64Error) as exc:
                raise _error("chat_media_invalid") from exc
            if not 0 < len(raw) <= _MAX_MEDIA_BYTES:
                raise _error("chat_media_invalid")
            if kind == "VOICE":
                try:
                    raw = await _ffmpeg(
                        get_ffmpeg_manager(hass).binary, raw, ("-f", "amr"),
                        ("-c:a", "libmp3lame", "-b:a", "32k", "-f", "mp3"),
                        max_seconds=120,
                    )
                except (KeyError, TimeoutError) as exc:
                    raise _error("chat_audio_encoder") from exc
        if not raw or len(raw) > _MAX_MEDIA_BYTES:
            raise _error("chat_media_invalid")
        if kind == "IMAGE" and not raw.startswith(b"\xff\xd8\xff"):
            raise _error("chat_media_invalid")
        return {"mime_type": mime_type, "content_base64": b64encode(raw).decode("ascii")}

    hass.data[CHAT_ACTIONS_KEY] = {
        "get_phrases": get_phrases, "send_media": send_media, "get_media": get_media,
    }
