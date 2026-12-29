from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden, NetworkError, RetryAfter

from services import scheduler


def make_db(record):
    claims = [record, None]
    return SimpleNamespace(
        mark_stale_send_schedules_uncertain=AsyncMock(return_value=0),
        list_stale_recurring_send_schedules=AsyncMock(return_value=[]),
        claim_due_send_schedule=AsyncMock(side_effect=claims),
        finish_send_schedule=AsyncMock(return_value=True),
    )


def make_record(group_ids, message_ids=(11,)):
    return {"_id": "s1", "group_ids": list(group_ids), "message_ids": list(message_ids),
            "source_chat_id": 7}


@pytest.mark.asyncio
async def test_all_groups_delivered_marks_sent():
    bot = SimpleNamespace(copy_message=AsyncMock(), copy_messages=AsyncMock())
    db = make_db(make_record([-1, -2]))

    await scheduler.process_due_send_schedules(bot, db, "w")

    assert bot.copy_message.await_count == 2
    db.finish_send_schedule.assert_awaited_once_with("s1", "w", "sent")


@pytest.mark.asyncio
async def test_one_failing_group_does_not_block_the_rest():
    bot = SimpleNamespace(
        copy_message=AsyncMock(side_effect=[Forbidden("kicked"), None, None]),
        copy_messages=AsyncMock(),
    )
    db = make_db(make_record([-1, -2, -3]))

    await scheduler.process_due_send_schedules(bot, db, "w")

    assert [c.kwargs["chat_id"] for c in bot.copy_message.await_args_list] == [-1, -2, -3]
    args = db.finish_send_schedule.await_args.args
    assert args[2] == "partial"
    assert "delivered_groups=2" in args[3] and "-1:bot bị chặn" in args[3]


@pytest.mark.asyncio
async def test_every_group_failing_marks_failed():
    bot = SimpleNamespace(copy_message=AsyncMock(side_effect=Forbidden("x")), copy_messages=AsyncMock())
    db = make_db(make_record([-1, -2]))

    await scheduler.process_due_send_schedules(bot, db, "w")

    assert db.finish_send_schedule.await_args.args[2] == "failed"


@pytest.mark.asyncio
async def test_network_error_stops_and_marks_uncertain_without_replay():
    bot = SimpleNamespace(
        copy_message=AsyncMock(side_effect=[None, NetworkError("lost")]), copy_messages=AsyncMock(),
    )
    db = make_db(make_record([-1, -2, -3]))

    await scheduler.process_due_send_schedules(bot, db, "w")

    assert bot.copy_message.await_count == 2
    args = db.finish_send_schedule.await_args.args
    assert args[2] == "uncertain" and "delivered_groups=1" in args[3]


@pytest.mark.asyncio
async def test_retry_after_waits_then_delivers_once(monkeypatch):
    sleeps = []
    monkeypatch.setattr(scheduler.asyncio, "sleep", AsyncMock(side_effect=lambda s: sleeps.append(s)))
    bot = SimpleNamespace(
        copy_message=AsyncMock(side_effect=[RetryAfter(2), None]), copy_messages=AsyncMock(),
    )
    db = make_db(make_record([-1]))

    await scheduler.process_due_send_schedules(bot, db, "w")

    assert bot.copy_message.await_count == 2 and sleeps and sleeps[0] >= 2
    db.finish_send_schedule.assert_awaited_once_with("s1", "w", "sent")


@pytest.mark.asyncio
async def test_album_uses_copy_messages():
    bot = SimpleNamespace(copy_message=AsyncMock(), copy_messages=AsyncMock())
    db = make_db(make_record([-1], message_ids=(11, 12)))

    await scheduler.process_due_send_schedules(bot, db, "w")

    bot.copy_messages.assert_awaited_once_with(chat_id=-1, from_chat_id=7, message_ids=[11, 12])
    bot.copy_message.assert_not_awaited()
