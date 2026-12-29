from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.constants import ChatType

from handlers.verification import my_verification, my_verification_reminder


@pytest.mark.asyncio
async def test_self_status_is_sent_only_to_calling_user_for_pending_record():
    user_id = 42
    deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
    database = SimpleNamespace(get_verification_record=AsyncMock(return_value={
        "verification_status": "pending", "kick_status": "pending", "deadline": deadline,
    }), get_verification_reminder_minutes=AsyncMock(return_value=15))
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_message=message,
        effective_chat=SimpleNamespace(id=-1001, type=ChatType.SUPERGROUP),
        effective_user=SimpleNamespace(id=user_id),
    )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"db": database}),
        bot=SimpleNamespace(send_message=AsyncMock()),
    )

    await my_verification(update, context)

    database.get_verification_record.assert_awaited_once_with(-1001, user_id)
    context.bot.send_message.assert_awaited_once()
    assert context.bot.send_message.await_args.kwargs["chat_id"] == user_id
    assert "Bạn chưa xác minh" in context.bot.send_message.await_args.kwargs["text"]
    assert "Hạn chót:" in context.bot.send_message.await_args.kwargs["text"]
    assert "Mốc cảnh báo riêng của bạn: 15 phút" in context.bot.send_message.await_args.kwargs["text"]
    message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_self_status_reports_verified_privately():
    user_id = 42
    database = SimpleNamespace(get_verification_record=AsyncMock(return_value={
        "verification_status": "verified",
    }), get_verification_reminder_minutes=AsyncMock(return_value=10))
    update = SimpleNamespace(
        effective_message=SimpleNamespace(reply_text=AsyncMock()),
        effective_chat=SimpleNamespace(id=-1001, type=ChatType.GROUP),
        effective_user=SimpleNamespace(id=user_id),
    )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"db": database}),
        bot=SimpleNamespace(send_message=AsyncMock()),
    )

    await my_verification(update, context)

    assert context.bot.send_message.await_args.kwargs == {
        "chat_id": user_id,
        "text": "Bạn đã xác minh thành công trong nhóm này.\nMốc cảnh báo riêng của bạn: 10 phút trước hạn.",
    }


@pytest.mark.asyncio
async def test_reminder_command_shows_current_group_preference_privately():
    database = SimpleNamespace(get_verification_reminder_minutes=AsyncMock(return_value=5))
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_message=message,
        effective_chat=SimpleNamespace(id=-1001, type=ChatType.GROUP),
        effective_user=SimpleNamespace(id=42),
    )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"db": database}),
        bot=SimpleNamespace(send_message=AsyncMock()),
        args=[],
    )

    await my_verification_reminder(update, context)

    database.get_verification_reminder_minutes.assert_awaited_once_with(-1001, 42)
    assert context.bot.send_message.await_args.kwargs == {
        "chat_id": 42,
        "text": "Cảnh báo riêng hiện đặt ở 5 phút trước hạn. Dùng /my_verification_reminder <1-60> để đổi.",
    }
    message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_reminder_command_sets_only_calling_users_group_preference_privately():
    database = SimpleNamespace(set_verification_reminder_minutes=AsyncMock(return_value=15))
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_message=message,
        effective_chat=SimpleNamespace(id=-1001, type=ChatType.SUPERGROUP),
        effective_user=SimpleNamespace(id=42),
    )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"db": database}),
        bot=SimpleNamespace(send_message=AsyncMock()),
        args=["15"],
    )

    await my_verification_reminder(update, context)

    database.set_verification_reminder_minutes.assert_awaited_once_with(-1001, 42, 15)
    assert context.bot.send_message.await_args.kwargs == {
        "chat_id": 42, "text": "Đã đặt cảnh báo riêng trước hạn 15 phút trong nhóm này."
    }
    message.reply_text.assert_not_awaited()


@pytest.mark.parametrize("args", [["0"], ["61"], ["không-phải-số"], ["5", "15"]])
@pytest.mark.asyncio
async def test_reminder_command_rejects_invalid_values_without_saving(args):
    database = SimpleNamespace(set_verification_reminder_minutes=AsyncMock())
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_message=message,
        effective_chat=SimpleNamespace(id=-1001, type=ChatType.GROUP),
        effective_user=SimpleNamespace(id=42),
    )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"db": database}),
        bot=SimpleNamespace(send_message=AsyncMock()),
        args=args,
    )

    await my_verification_reminder(update, context)

    database.set_verification_reminder_minutes.assert_not_awaited()
    assert context.bot.send_message.await_args.kwargs["chat_id"] == 42
    message.reply_text.assert_not_awaited()
