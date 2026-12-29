import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden

from handlers import verification_menu as menu

OWNER = 7
MEMBER = 42
CHAT_ID = -1001


def make_db(enabled=True):
    return SimpleNamespace(
        get_settings=AsyncMock(return_value={"verification_enabled": enabled, "verification_hours": 24}),
        verification=SimpleNamespace(count_documents=AsyncMock(return_value=3)),
        set_verification_enabled=AsyncMock(), update_settings=AsyncMock(), log_action=AsyncMock(),
        set_verification_reminder_minutes=AsyncMock(return_value=15),
        get_verification_record=AsyncMock(return_value={"verification_status": "verified"}),
        get_verification_reminder_minutes=AsyncMock(return_value=10),
        list_pending=AsyncMock(return_value=[]), list_whitelist=AsyncMock(return_value=[]),
    )


def make_context(db):
    settings = SimpleNamespace(owner_id=OWNER, verification_enabled=True, verification_hours=24,
                               warning_limit=3)
    return SimpleNamespace(
        application=SimpleNamespace(bot_data={"db": db, "settings": settings}),
        bot=SimpleNamespace(id=999, send_message=AsyncMock()),
    )


def make_callback(data, user_id, chat_type=ChatType.SUPERGROUP):
    message = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT_ID, type=chat_type), delete=AsyncMock(),
    )
    query = SimpleNamespace(
        data=data, message=message, from_user=SimpleNamespace(id=user_id),
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(
        callback_query=query, effective_user=query.from_user, effective_chat=message.chat,
    )
    return update, query


def make_command(user_id, chat_type=ChatType.SUPERGROUP):
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_message=message, effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=CHAT_ID, type=chat_type),
    )
    return update, message


def button_data(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def test_every_menu_button_matches_the_registered_callback_pattern():
    markup = menu._main_markup(is_admin=True, enabled=True, opener_id=MEMBER)
    markup_pages = [markup, menu._main_markup(is_admin=False, enabled=False, opener_id=MEMBER)]
    data = [d for m in markup_pages for d in button_data(m)]
    data += [f"verif:settime:{h}" for h in menu.TIME_PRESETS] + ["verif:home", "verif:time"]
    assert all(re.match(menu.CALLBACK_PATTERN, d) for d in data), data
    assert all(len(d.encode()) <= 64 for d in data)


@pytest.mark.asyncio
async def test_owner_sees_admin_buttons_with_live_counts():
    db = make_db()
    update, message = make_command(OWNER)

    await menu.verification_menu(update, make_context(db))

    text = message.reply_text.await_args.args[0]
    markup = message.reply_text.await_args.kwargs["reply_markup"]
    assert "Xác minh: bật" in text and "Đang chờ: 3" in text
    assert {"verif:toggle", "verif:time", "verif:pending", "verif:exempt", "verif:me"} <= set(button_data(markup))


@pytest.mark.asyncio
async def test_regular_member_only_gets_personal_buttons_and_no_db_stats():
    db = make_db()
    update, message = make_command(MEMBER)

    await menu.verification_menu(update, make_context(db))

    data = set(button_data(message.reply_text.await_args.kwargs["reply_markup"]))
    assert "verif:me" in data and "verif:setrem:15" in data
    assert data.isdisjoint({"verif:toggle", "verif:time", "verif:pending", "verif:exempt"})
    db.get_settings.assert_not_awaited()


@pytest.mark.asyncio
async def test_menu_in_private_chat_is_refused():
    update, message = make_command(OWNER, chat_type=ChatType.PRIVATE)

    await menu.verification_menu(update, make_context(make_db()))

    assert "trong nhóm" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["verif:toggle", "verif:time", "verif:settime:6",
                                  "verif:pending", "verif:exempt"])
async def test_admin_buttons_are_rejected_for_non_owner(data):
    db = make_db()
    update, query = make_callback(data, MEMBER)

    await menu.menu_callback(update, make_context(db))

    assert query.answer.await_args.args[0] == menu.ADMIN_ONLY_TEXT
    assert query.answer.await_args.kwargs["show_alert"] is True
    db.set_verification_enabled.assert_not_awaited()
    db.update_settings.assert_not_awaited()
    query.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_toggle_flips_state_logs_and_redraws():
    db = make_db(enabled=True)
    update, query = make_callback("verif:toggle", OWNER)

    await menu.menu_callback(update, make_context(db))

    db.set_verification_enabled.assert_awaited_once_with(CHAT_ID, False)
    assert db.log_action.await_args.kwargs["action"] == "verification_disabled"
    query.edit_message_text.assert_awaited_once()
    query.answer.assert_awaited_once_with("Đã tắt xác minh.")


@pytest.mark.asyncio
async def test_owner_cannot_turn_verification_on_without_bot_admin_rights():
    db = make_db(enabled=False)
    context = make_context(db)
    context.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
    update, query = make_callback("verif:toggle", OWNER)

    await menu.menu_callback(update, context)

    db.set_verification_enabled.assert_not_awaited()
    assert query.answer.await_args.kwargs["show_alert"] is True
    assert "quản trị viên" in query.answer.await_args.args[0]
    query.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_sets_time_preset_and_rejects_forged_value():
    db = make_db()
    update, query = make_callback("verif:settime:48", OWNER)
    await menu.menu_callback(update, make_context(db))
    db.update_settings.assert_awaited_once_with(CHAT_ID, {"verification_hours": 48})

    db.update_settings.reset_mock()
    update, query = make_callback("verif:settime:999", OWNER)
    await menu.menu_callback(update, make_context(db))
    db.update_settings.assert_not_awaited()


@pytest.mark.asyncio
async def test_personal_status_goes_to_presser_dm_not_group_message():
    db = make_db()
    context = make_context(db)
    update, query = make_callback("verif:me", MEMBER)

    await menu.menu_callback(update, context)

    db.get_verification_record.assert_awaited_once_with(CHAT_ID, MEMBER)
    assert context.bot.send_message.await_args.kwargs["chat_id"] == MEMBER
    query.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_personal_status_when_dm_blocked_shows_alert():
    context = make_context(make_db())
    context.bot.send_message.side_effect = Forbidden("blocked")
    update, query = make_callback("verif:me", MEMBER)

    await menu.menu_callback(update, context)

    assert "/start" in query.answer.await_args.args[0]
    assert query.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
async def test_reminder_preset_applies_to_presser_and_validates_value():
    db = make_db()
    update, query = make_callback("verif:setrem:30", MEMBER)
    await menu.menu_callback(update, make_context(db))
    db.set_verification_reminder_minutes.assert_awaited_once_with(CHAT_ID, MEMBER, 30)
    query.edit_message_text.assert_not_awaited()

    db.set_verification_reminder_minutes.reset_mock()
    update, query = make_callback("verif:setrem:7", MEMBER)
    await menu.menu_callback(update, make_context(db))
    db.set_verification_reminder_minutes.assert_not_awaited()


@pytest.mark.asyncio
async def test_close_only_for_opener_or_owner():
    db = make_db()
    update, query = make_callback(f"verif:close:{MEMBER}", 99)
    await menu.menu_callback(update, make_context(db))
    query.message.delete.assert_not_awaited()

    update, query = make_callback(f"verif:close:{MEMBER}", MEMBER)
    await menu.menu_callback(update, make_context(db))
    query.message.delete.assert_awaited_once()

    update, query = make_callback(f"verif:close:{MEMBER}", OWNER)
    await menu.menu_callback(update, make_context(db))
    query.message.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_not_modified_error_is_ignored_but_other_bad_requests_are_reported():
    db = make_db()
    update, query = make_callback("verif:pending", OWNER)
    query.edit_message_text.side_effect = BadRequest("Message is not modified")
    await menu.menu_callback(update, make_context(db))
    assert query.answer.await_args.kwargs.get("show_alert") is not True

    update, query = make_callback("verif:pending", OWNER)
    query.edit_message_text.side_effect = BadRequest("Message to edit not found")
    await menu.menu_callback(update, make_context(db))
    assert query.answer.await_args.kwargs["show_alert"] is True
