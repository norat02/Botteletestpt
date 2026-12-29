import json

import pytest

from handlers import admin, menu
from tests.e2e_harness import OWNER_ID, make_harness


def _keyboard(params):
    markup = params.get("reply_markup")
    return json.loads(markup) if isinstance(markup, str) else markup


@pytest.mark.asyncio
async def test_owner_start_in_private_chat_shows_two_column_menu():
    h = await make_harness()

    await h.command("/start", chat_type="private", chat_id=7, user_id=OWNER_ID)

    keyboard = _keyboard(h.telegram.sent("sendMessage")[-1])
    assert keyboard["resize_keyboard"] is True
    rows = [[button["text"] for button in row] for row in keyboard["keyboard"]]
    assert rows == [[label for label, _ in row] for row in menu.MENU_ROWS]
    assert all(len(row) == 2 for row in rows)


@pytest.mark.asyncio
async def test_non_owner_start_in_private_chat_has_no_menu():
    h = await make_harness()

    await h.command("/start", chat_type="private", chat_id=42, user_id=42)

    assert "reply_markup" not in h.telegram.sent("sendMessage")[-1]


@pytest.mark.asyncio
async def test_menu_command_shows_keyboard_for_owner_only():
    h = await make_harness()

    await h.command("/menu", chat_type="private", chat_id=7, user_id=OWNER_ID)
    assert "reply_markup" in h.telegram.sent("sendMessage")[-1]

    await h.command("/menu", chat_type="private", chat_id=42, user_id=42)
    assert "reply_markup" not in h.telegram.sent("sendMessage")[-1]


@pytest.mark.asyncio
async def test_pressing_menu_button_runs_the_linked_action():
    h = await make_harness()
    owner = {"id": OWNER_ID, "is_bot": False, "first_name": "Owner"}
    chat = {"id": OWNER_ID, "type": "private"}

    await h.send(text="❓ Trợ giúp", chat=chat, **{"from": owner})

    parts = [p["text"] for p in h.telegram.sent("sendMessage")]
    assert all(len(part) <= admin.TELEGRAM_MESSAGE_LIMIT for part in parts)
    assert "\n".join(parts) == admin.HELP_TEXT


@pytest.mark.asyncio
async def test_group_only_menu_buttons_reply_in_private_chat():
    h = await make_harness()
    owner = {"id": OWNER_ID, "is_bot": False, "first_name": "Owner"}
    chat = {"id": OWNER_ID, "type": "private"}

    for label in ("💎 Tu tiên", "🌙 Khóa đêm", "👋 Lời chào", "🧾 Nhật ký"):
        await h.send(text=label, chat=chat, **{"from": owner})
        assert "chỉ dùng trong nhóm" in h.telegram.sent("sendMessage")[-1]["text"]
