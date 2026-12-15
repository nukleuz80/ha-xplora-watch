"""The unread-message count falls back to the fetched chat window when deviceList reports 0."""

from __future__ import annotations

from custom_components.xplora_watch.coordinator import XploraDataUpdateCoordinator


def _msg(sender: str, read_flag: int | None) -> dict:
    return {"msgId": f"{sender}-{read_flag}", "readFlag": read_flag, "sender": {"id": sender}, "receiver": {"id": "x"}}


async def test_counts_only_unread_messages_from_the_watch(coordinator_with_data: XploraDataUpdateCoordinator) -> None:
    """readFlag 2 from someone else counts; own messages and readFlag 0/1/None do not."""
    coordinator_with_data.user_id = "me"
    chats = {
        "list": [
            _msg("watch", 2),
            _msg("watch", 2),
            _msg("watch", 1),
            _msg("watch", 0),
            _msg("watch", None),
            _msg("me", 2),
            {"msgId": "no-sender", "readFlag": 2},
        ]
    }

    assert coordinator_with_data._count_unread_incoming(chats) == 2


async def test_empty_chats_count_zero(coordinator_with_data: XploraDataUpdateCoordinator) -> None:
    """No list (chats not fetched yet) gives 0, so the deviceList count stays untouched."""
    assert coordinator_with_data._count_unread_incoming({}) == 0
