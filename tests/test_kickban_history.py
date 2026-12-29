from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.constants import ChatMemberStatus, ChatType

from handlers.moderation import kickban_history, track_chat_member_ban


def make_member_update(*, old_status=ChatMemberStatus.MEMBER,
                       new_status=ChatMemberStatus.BANNED, actor_id=20,
                       update_id=901):
    target = SimpleNamespace(id=77, first_name="Target", last_name="User", username="target")
    actor = SimpleNamespace(id=actor_id, first_name="Admin", last_name="One", username="admin")
    event = SimpleNamespace(
        chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP, title="Group"),
        old_chat_member=SimpleNamespace(status=old_status),
        new_chat_member=SimpleNamespace(status=new_status, user=target),
        from_user=actor,
        date=datetime.now(timezone.utc),
    )
    return SimpleNamespace(chat_member=event, update_id=update_id), event


def make_tracking_context(db, bot_id=999):
    return SimpleNamespace(
        bot=SimpleNamespace(id=bot_id),
        application=SimpleNamespace(bot_data={"db": db}),
    )


@pytest.mark.asyncio
async def test_external_admin_ban_is_recorded_and_operational_data_is_purged():
    db = SimpleNamespace(
        enqueue_kickban_history=AsyncMock(),
        purge_kickban_history_event=AsyncMock(),
        log_action=AsyncMock(),
    )
    update, _ = make_member_update()

    await track_chat_member_ban(update, make_tracking_context(db))

    saved = db.enqueue_kickban_history.await_args.kwargs
    assert saved["event_id"] == "telegram-chat-member:901"
    assert saved["group_id"] == -100 and saved["user_id"] == 77
    assert saved["action"] == "admin_ban_kick"
    assert saved["actor_id"] == 20
    assert "Telegram không gửi lý do" in saved["reason"]
    assert saved["source"] == "telegram_admin"
    db.purge_kickban_history_event.assert_awaited_once_with("telegram-chat-member:901")
    db.log_action.assert_awaited_once()


@pytest.mark.asyncio
async def test_bot_generated_ban_update_is_ignored_to_avoid_duplicate_history():
    db = SimpleNamespace(
        enqueue_kickban_history=AsyncMock(),
        purge_kickban_history_event=AsyncMock(),
        log_action=AsyncMock(),
    )
    update, _ = make_member_update(actor_id=999)

    await track_chat_member_ban(update, make_tracking_context(db, bot_id=999))

    db.enqueue_kickban_history.assert_not_awaited()
    db.purge_kickban_history_event.assert_not_awaited()
    db.log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_self_leave_and_non_ban_member_updates_are_not_logged():
    db = SimpleNamespace(
        enqueue_kickban_history=AsyncMock(),
        purge_kickban_history_event=AsyncMock(),
        log_action=AsyncMock(),
    )
    update, _ = make_member_update(new_status=ChatMemberStatus.LEFT)

    await track_chat_member_ban(update, make_tracking_context(db))

    db.enqueue_kickban_history.assert_not_awaited()
    db.log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_kickban_history_is_group_scoped_and_sent_privately_to_owner():
    record = {
        "timestamp": datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
        "action": "admin_ban_kick", "user_id": 77, "target_name": "Target User",
        "actor_id": 20, "actor_name": "Admin One",
        "reason": "Không có lý do: Telegram không gửi lý do trong cập nhật thành viên.",
    }
    db = SimpleNamespace(list_kickban_history=AsyncMock(return_value=[record]))
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP, title="Group"),
        effective_message=message,
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    context = SimpleNamespace(
        args=["5"], bot=bot,
        application=SimpleNamespace(bot_data={
            "settings": SimpleNamespace(owner_id=1), "db": db,
        }),
    )

    await kickban_history(update, context)

    db.list_kickban_history.assert_awaited_once_with(-100, 5)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs["chat_id"] == 1
    sent = bot.send_message.await_args.kwargs["text"]
    assert "Target User (ID 77)" in sent
    assert "Admin One (ID 20)" in sent
    assert "Telegram không gửi lý do" in sent
    message.reply_text.assert_awaited_once_with("Đã gửi lịch sử kick/ban của nhóm qua chat riêng.")


@pytest.mark.asyncio
async def test_non_owner_cannot_query_kickban_history():
    db = SimpleNamespace(list_kickban_history=AsyncMock())
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=2),
        effective_chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP, title="Group"),
        effective_message=message,
    )
    context = SimpleNamespace(
        args=[], bot=SimpleNamespace(send_message=AsyncMock()),
        application=SimpleNamespace(bot_data={
            "settings": SimpleNamespace(owner_id=1), "db": db,
        }),
    )

    await kickban_history(update, context)

    db.list_kickban_history.assert_not_awaited()
    context.bot.send_message.assert_not_awaited()
    assert "Chỉ OWNER_ID" in message.reply_text.await_args.args[0]
