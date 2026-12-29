from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import BotCommandScopeChatMember
from telegram.constants import ChatType

from handlers.settings import mod_help, moderator_add, moderator_remove, warning_limit


GROUP_ID = -100123
OWNER_ID = 7
TARGET_ID = 456


def make_case(
    *,
    args=None,
    chat_type=ChatType.SUPERGROUP,
    owner_id=OWNER_ID,
    user_id=OWNER_ID,
    member_status="member",
):
    message = SimpleNamespace(reply_text=AsyncMock())
    chat = SimpleNamespace(id=GROUP_ID, type=chat_type) if chat_type is not None else None
    update = SimpleNamespace(
        effective_message=message,
        effective_chat=chat,
        effective_user=SimpleNamespace(id=user_id),
    )
    db = SimpleNamespace(
        update_settings=AsyncMock(),
        log_action=AsyncMock(),
        change_moderator=AsyncMock(),
        get_settings=AsyncMock(return_value={"moderators": []}),
    )
    bot = SimpleNamespace(
        get_chat_member=AsyncMock(return_value=SimpleNamespace(status=member_status)),
        set_my_commands=AsyncMock(return_value=True),
        delete_my_commands=AsyncMock(return_value=True),
    )
    context = SimpleNamespace(
        args=list(args or []),
        bot=bot,
        application=SimpleNamespace(
            bot_data={
                "settings": SimpleNamespace(owner_id=owner_id),
                "db": db,
            }
        ),
    )
    return update, context, message, db, bot


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", [None, ChatType.PRIVATE])
async def test_warning_limit_rejects_missing_or_non_group_chat(chat_type):
    update, context, message, db, _ = make_case(args=["5"], chat_type=chat_type)
    if chat_type is None:
        update.effective_chat = None

    await warning_limit(update, context)

    message.reply_text.assert_awaited_once_with("Lệnh này chỉ dùng trong nhóm.")
    db.update_settings.assert_not_awaited()
    db.log_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_id", "owner_id", "expected"),
    [
        (99, OWNER_ID, "Chỉ OWNER_ID"),
        (OWNER_ID, None, "chưa cấu hình OWNER_ID"),
    ],
)
async def test_warning_limit_denies_non_owner_or_unconfigured_owner(user_id, owner_id, expected):
    update, context, message, db, _ = make_case(
        args=["5"], user_id=user_id, owner_id=owner_id
    )

    await warning_limit(update, context)

    assert expected in message.reply_text.await_args.args[0]
    db.update_settings.assert_not_awaited()
    db.log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_warning_limit_requires_argument():
    update, context, message, db, _ = make_case()

    await warning_limit(update, context)

    message.reply_text.assert_awaited_once_with("Dùng /warning_limit <1-100>.")
    db.update_settings.assert_not_awaited()
    db.log_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["abc", "0", "101", "-1"])
async def test_warning_limit_rejects_non_integer_and_out_of_range_values(value):
    update, context, message, db, _ = make_case(args=[value])

    await warning_limit(update, context)

    message.reply_text.assert_awaited_once_with("Giới hạn phải là số từ 1 đến 100.")
    db.update_settings.assert_not_awaited()
    db.log_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [1, 100])
async def test_warning_limit_accepts_range_boundaries_and_writes_group_audit(value):
    update, context, message, db, _ = make_case(args=[str(value)])

    await warning_limit(update, context)

    db.update_settings.assert_awaited_once_with(GROUP_ID, {"warning_limit": value})
    db.log_action.assert_awaited_once_with(
        group_id=GROUP_ID,
        moderator_id=OWNER_ID,
        target_user_id=None,
        action="warning_limit_changed",
        reason=str(value),
    )
    message.reply_text.assert_awaited_once_with(
        f"Đã đặt ngưỡng kick sau {value} cảnh cáo."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", [moderator_add, moderator_remove])
@pytest.mark.parametrize("chat_type", [None, ChatType.PRIVATE])
async def test_moderator_commands_reject_non_group_chat(handler, chat_type):
    update, context, message, db, bot = make_case(args=[str(TARGET_ID)], chat_type=chat_type)
    if chat_type is None:
        update.effective_chat = None

    await handler(update, context)

    message.reply_text.assert_awaited_once_with("Lệnh này chỉ dùng trong nhóm.")
    bot.get_chat_member.assert_not_awaited()
    db.change_moderator.assert_not_awaited()
    db.log_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", [moderator_add, moderator_remove])
async def test_moderator_commands_deny_non_owner_before_telegram_or_database(handler):
    update, context, message, db, bot = make_case(
        args=[str(TARGET_ID)], user_id=99
    )

    await handler(update, context)

    assert "Chỉ OWNER_ID" in message.reply_text.await_args.args[0]
    bot.get_chat_member.assert_not_awaited()
    db.change_moderator.assert_not_awaited()
    db.log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_moderator_commands_require_user_id():
    update, context, message, db, bot = make_case()

    await moderator_add(update, context)

    message.reply_text.assert_awaited_once_with(
        "Dùng /moderator_add <user_id> hoặc /moderator_remove <user_id>."
    )
    bot.get_chat_member.assert_not_awaited()
    db.change_moderator.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["abc", "0", "-7"])
async def test_moderator_add_rejects_invalid_or_non_positive_user_id(value):
    update, context, message, db, bot = make_case(args=[value])

    await moderator_add(update, context)

    message.reply_text.assert_awaited_once_with("user_id không hợp lệ.")
    bot.get_chat_member.assert_not_awaited()
    db.change_moderator.assert_not_awaited()
    db.log_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["left", "kicked", "restricted"])
async def test_moderator_add_rejects_target_not_currently_in_group(status):
    update, context, message, db, bot = make_case(
        args=[str(TARGET_ID)], member_status=status
    )

    await moderator_add(update, context)

    bot.get_chat_member.assert_awaited_once_with(GROUP_ID, TARGET_ID)
    message.reply_text.assert_awaited_once_with(
        "Người được chọn phải đang là thành viên của nhóm."
    )
    db.change_moderator.assert_not_awaited()
    db.log_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["member", "administrator", "creator"])
async def test_moderator_add_accepts_live_members_and_audits_group_update(status):
    update, context, message, db, bot = make_case(
        args=[str(TARGET_ID)], member_status=status
    )

    await moderator_add(update, context)

    bot.get_chat_member.assert_awaited_once_with(GROUP_ID, TARGET_ID)
    db.change_moderator.assert_awaited_once_with(GROUP_ID, TARGET_ID, add=True)
    bot.set_my_commands.assert_awaited_once()
    scope = bot.set_my_commands.await_args.kwargs["scope"]
    assert isinstance(scope, BotCommandScopeChatMember)
    assert scope.chat_id == GROUP_ID
    assert scope.user_id == TARGET_ID
    assert {"mod_help", "ban", "warn", "userinfo"} <= {
        item.command for item in bot.set_my_commands.await_args.args[0]
    }
    db.log_action.assert_awaited_once_with(
        group_id=GROUP_ID,
        moderator_id=OWNER_ID,
        target_user_id=TARGET_ID,
        action="moderator_added",
    )
    message.reply_text.assert_awaited_once_with(
        f"Đã thêm user {TARGET_ID} làm moderator riêng cho nhóm này."
    )


@pytest.mark.asyncio
async def test_moderator_remove_uses_atomic_group_update_even_if_target_left():
    update, context, message, db, bot = make_case(
        args=[str(TARGET_ID)], member_status="left"
    )

    await moderator_remove(update, context)

    bot.get_chat_member.assert_not_awaited()
    db.change_moderator.assert_awaited_once_with(GROUP_ID, TARGET_ID, add=False)
    bot.delete_my_commands.assert_awaited_once()
    scope = bot.delete_my_commands.await_args.kwargs["scope"]
    assert isinstance(scope, BotCommandScopeChatMember)
    assert scope.chat_id == GROUP_ID
    assert scope.user_id == TARGET_ID
    db.log_action.assert_awaited_once_with(
        group_id=GROUP_ID,
        moderator_id=OWNER_ID,
        target_user_id=TARGET_ID,
        action="moderator_removed",
    )
    message.reply_text.assert_awaited_once_with(
        f"Đã gỡ user {TARGET_ID} khỏi danh sách moderator của nhóm này."
    )


@pytest.mark.asyncio
async def test_mod_help_is_available_to_an_assigned_group_moderator():
    update, context, message, db, _ = make_case(user_id=TARGET_ID)
    db.get_settings.return_value = {"moderators": [TARGET_ID]}

    await mod_help(update, context)

    assert "LỆNH MODERATOR" in message.reply_text.await_args.args[0]
    assert "/ban" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_mod_help_denies_unassigned_group_user():
    update, context, message, db, _ = make_case(user_id=TARGET_ID)

    await mod_help(update, context)

    assert "Chỉ OWNER_ID hoặc moderator" in message.reply_text.await_args.args[0]
