"""Verify the optional chat callbacks without network requests."""

from __future__ import annotations

from base64 import b64decode, b64encode
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.xplora_watch import chat_actions
from custom_components.xplora_watch.demo_voice import DEMO_VOICE_AMR_B64


async def test_chat_actions_keep_media_inside_the_selected_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve the watch before reading phrases or submitting media."""
    controller = SimpleNamespace(
        get_chat_phrases=AsyncMock(return_value=[
            {"phrase": "Saved reply"},
            {"phrase": "Saved reply"},
            {"phrase": "Deleted reply", "status": "DELETED"},
        ]),
        send_chat_media=AsyncMock(return_value="message-id"),
    )
    async def recover(operation):
        return await operation()

    resolve = AsyncMock(return_value=(SimpleNamespace(controller=controller, _with_recovery=recover), "watch-id"))
    monkeypatch.setattr(chat_actions, "_resolve_chat", resolve)
    hass = SimpleNamespace(data={})
    chat_actions.register_chat_actions(hass)
    actions = hass.data[chat_actions.CHAT_ACTIONS_KEY]
    assert await actions["get_phrases"]("sensor.messages", "test-user") == ["Saved reply"]
    resolve.assert_awaited_with(hass, "sensor.messages", "test-user", "read")

    voice = b64decode(DEMO_VOICE_AMR_B64)
    await actions["send_media"]("sensor.messages", "test-user", "audio/amr", b64encode(voice).decode())
    resolve.assert_awaited_with(hass, "sensor.messages", "test-user", "control")
    uid, variables = controller.send_chat_media.await_args.args
    assert uid == "watch-id"
    assert variables["type"] == "VOICE"
    assert variables["duration"] == 1
    assert b64decode(variables["body"]) == voice

    controller.send_chat_media.reset_mock()
    with pytest.raises(chat_actions.ServiceValidationError):
        await actions["send_media"]("sensor.messages", "test-user", "image/jpeg", "invalid")
    controller.send_chat_media.assert_not_awaited()


async def test_browser_audio_falls_back_to_observed_mp3_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use MP3 when the installed FFmpeg lacks an AMR encoder."""
    monkeypatch.setattr(chat_actions, "get_ffmpeg_manager", lambda _: SimpleNamespace(binary="ffmpeg"))
    transcode = AsyncMock(side_effect=[b"\x00" * 24_000, None, b"mp3"])
    monkeypatch.setattr(chat_actions, "_ffmpeg", transcode)
    content, variables = await chat_actions._encode_voice(SimpleNamespace(), b"input", "mov")
    assert content == b"mp3"
    assert variables["type"] == "MP3"
    assert variables["duration"] == 1
    assert variables["fileName"].endswith(".mp3")


async def test_chat_media_reads_cache_and_converts_amr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reuse an existing JPEG and make uncached AMR playable through MP3."""
    controller = SimpleNamespace(
        get_chat_image=AsyncMock(),
        get_chat_voice=AsyncMock(return_value=DEMO_VOICE_AMR_B64),
        get_chat_mp3=AsyncMock(return_value="SUQz"),
    )

    async def recover(operation):
        return await operation()

    resolve = AsyncMock(return_value=(
        SimpleNamespace(controller=controller, _with_recovery=recover), "watch-id"
    ))
    monkeypatch.setattr(chat_actions, "_resolve_chat", resolve)
    monkeypatch.setattr(chat_actions, "get_ffmpeg_manager", lambda _: SimpleNamespace(binary="ffmpeg"))
    transcode = AsyncMock(return_value=b"ID3")
    monkeypatch.setattr(chat_actions, "_ffmpeg", transcode)
    hass = SimpleNamespace(
        data={}, config=SimpleNamespace(path=lambda path: str(tmp_path / path)),
        async_add_executor_job=AsyncMock(side_effect=lambda func, *args: func(*args)),
    )
    image = tmp_path / "xplora_watch_media/image/photo.jpeg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"\xff\xd8\xff\x00")
    chat_actions.register_chat_actions(hass)
    read = hass.data[chat_actions.CHAT_ACTIONS_KEY]["get_media"]

    photo = await read("sensor.messages", "test-user", "photo", "IMAGE")
    assert photo == {"mime_type": "image/jpeg", "content_base64": "/9j/AA=="}
    controller.get_chat_image.assert_not_awaited()
    voice = await read("sensor.messages", "test-user", "voice", "VOICE")
    assert voice == {"mime_type": "audio/mpeg", "content_base64": "SUQz"}
    resolve.assert_awaited_with(hass, "sensor.messages", "test-user", "read")
    controller.get_chat_voice.assert_awaited_once_with("watch-id", "voice")
    assert transcode.await_args.args[1] == b64decode(DEMO_VOICE_AMR_B64)
    assert await read("sensor.messages", "test-user", "clip", "MP3") == voice
    controller.get_chat_mp3.assert_awaited_once_with("watch-id", "clip")
    with pytest.raises(chat_actions.ServiceValidationError):
        await read("sensor.messages", "test-user", "../another-file", "IMAGE")
    controller.get_chat_image.assert_not_awaited()
