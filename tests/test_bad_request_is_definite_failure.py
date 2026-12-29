"""python-telegram-bot: BadRequest kế thừa NetworkError. Nó là lời từ chối rõ ràng, không phải mất kết nối."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, NetworkError, TimedOut

from handlers import private_send
from services import scheduler
from tests.test_private_send import make_context, make_update
from utils.network import is_ambiguous_network_error, retry_network_call


def test_classification():
    assert is_ambiguous_network_error(TimedOut("t")) is True
    assert is_ambiguous_network_error(NetworkError("n")) is True
    assert is_ambiguous_network_error(BadRequest("Chat not found")) is False
    assert is_ambiguous_network_error(ValueError()) is False


@pytest.mark.asyncio
async def test_retry_network_call_does_not_retry_bad_request(monkeypatch):
    monkeypatch.setattr("utils.network.asyncio.sleep", AsyncMock())
    operation = AsyncMock(side_effect=BadRequest("User not found"))
    with pytest.raises(BadRequest):
        await retry_network_call(operation, label="x")
    assert operation.await_count == 1

    flaky = AsyncMock(side_effect=[TimedOut("t"), "ok"])
    assert await retry_network_call(flaky, label="y") == "ok"  # lỗi mạng thật vẫn được retry


@pytest.mark.asyncio
async def test_sendto_bad_request_in_one_group_keeps_session_and_continues():
    message = SimpleNamespace(text="Hi", photo=None, video=None, document=None, chat_id=7,
                              message_id=9, media_group_id=None, reply_text=AsyncMock())
    context, _ = make_context()
    context.user_data["sendto_session"] = {
        "groups": [{"group_id": -1, "group_name": "A"}, {"group_id": -2, "group_name": "B"}],
        "group_id": -1, "group_name": "A", "expires_at": private_send.monotonic() + 60,
    }
    context.bot.copy_message = AsyncMock(side_effect=[BadRequest("Chat not found"), None])

    await private_send.send_content(make_update(message=message), context)

    assert "sendto_session" in context.user_data  # không bị đóng như lỗi mạng
    text = message.reply_text.await_args.args[0]
    assert "Không gửi được tới: A." in text and "không tìm thấy nhóm" in text
    assert context.bot.copy_message.await_count == 2


@pytest.mark.asyncio
async def test_scheduler_bad_request_is_a_failed_group_not_an_uncertain_run():
    record = {"_id": "s1", "group_ids": [-1, -2], "message_ids": [11], "source_chat_id": 7}
    db = SimpleNamespace(
        list_stale_recurring_send_schedules=AsyncMock(return_value=[]),
        mark_stale_send_schedules_uncertain=AsyncMock(return_value=0),
        claim_due_send_schedule=AsyncMock(side_effect=[record, None]),
        finish_send_schedule=AsyncMock(),
    )
    bot = SimpleNamespace(copy_message=AsyncMock(side_effect=[BadRequest("Not enough rights"), None]),
                          copy_messages=AsyncMock())

    await scheduler.process_due_send_schedules(bot, db, "w")

    assert bot.copy_message.await_count == 2
    args = db.finish_send_schedule.await_args.args
    assert args[2] == "partial" and "thiếu quyền" in args[3]


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [
    (BadRequest("Chat not found"), "failed"),
    (TimedOut("t"), "uncertain"),
])
async def test_reminder_status_depends_on_whether_delivery_is_ambiguous(error, expected):
    from datetime import datetime, timedelta, timezone
    pending = {"verification_status": "pending", "reminder_claimed_by": "w", "kick_status": "pending",
               "deadline": datetime.now(timezone.utc) + timedelta(hours=1), "reminder_minutes": 10,
               "group_name": "G"}
    other = {"group_id": -2, "user_id": 6}
    db = SimpleNamespace(
        claim_due_verification_reminder=AsyncMock(side_effect=[{"group_id": -1, "user_id": 5}, other, None]),
        get_verification_record=AsyncMock(return_value=pending),
        finish_verification_reminder=AsyncMock(),
    )
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[error, None]))

    await scheduler.process_due_verification_reminders(bot, db, "w")

    statuses = [call.args[3] for call in db.finish_verification_reminder.await_args_list]
    # lỗi ở người đầu không được dừng việc xử lý người kế tiếp trong cùng chu kỳ
    assert statuses == [expected, "sent"]
