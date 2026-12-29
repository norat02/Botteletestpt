from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from handlers import private_send
from services import scheduler
from tests.test_private_send import make_context, make_update, set_session
from utils import sending

OID = ObjectId()


def make_message(message_id=99):
    return SimpleNamespace(text="Thông báo", photo=None, video=None, document=None,
                           chat_id=7, message_id=message_id, media_group_id=None, reply_text=AsyncMock())


def real_ids(*ids):
    return [SimpleNamespace(message_id=i) for i in ids]


# ------------------------------------------------------------ utils.sending
def test_message_ids_from_ignores_non_integer_ids():
    assert sending.message_ids_from(SimpleNamespace(message_id=5)) == [5]
    assert sending.message_ids_from(tuple(real_ids(5, 6))) == [5, 6]
    assert sending.message_ids_from(AsyncMock()) == []
    assert sending.message_ids_from(None) == []


@pytest.mark.parametrize("exc,expected", [
    (Forbidden("bot was kicked"), "bot bị chặn"),
    (BadRequest("Chat not found"), "không tìm thấy nhóm"),
    (BadRequest("Not enough rights to send"), "thiếu quyền"),
    (BadRequest("Message can't be deleted"), "Telegram không cho xóa"),
    (NetworkError("x"), "lỗi Telegram"),
])
def test_failure_reason_is_human_readable(exc, expected):
    assert expected in sending.failure_reason(exc)


@pytest.mark.asyncio
async def test_copy_to_group_silent_passes_disable_notification():
    bot = SimpleNamespace(copy_message=AsyncMock(return_value=SimpleNamespace(message_id=5)),
                          copy_messages=AsyncMock())
    ids = await sending.copy_to_group(bot, -1, 7, [9], silent=True)
    assert ids == [5]
    bot.copy_message.assert_awaited_once_with(chat_id=-1, from_chat_id=7, message_id=9,
                                              disable_notification=True)


# ------------------------------------------------------------ toggles
@pytest.mark.asyncio
async def test_pin_and_silent_toggle_buttons_flip_session_flags():
    context, _ = make_context()
    set_session(context)
    session = context.user_data["sendto_session"]

    for action, key in (("pin", "pin"), ("silent", "silent")):
        update = make_update(callback_data=f"sendto_action:{action}")
        await private_send.handle_callback(update, context)
        assert session[key] is True
        markup = update.callback_query.edit_message_reply_markup.await_args.kwargs["reply_markup"]
        assert any("BẬT" in b.text for row in markup.inline_keyboard for b in row)

    update = make_update(callback_data="sendto_action:pin")
    await private_send.handle_callback(update, context)
    assert session["pin"] is False


# ------------------------------------------------------------ immediate send
@pytest.mark.asyncio
async def test_send_with_pin_silent_records_dispatch_and_offers_recall():
    message = make_message()
    context, db = make_context()
    db.create_send_dispatch = AsyncMock(return_value=OID)
    set_session(context)
    context.user_data["sendto_session"].update(pin=True, silent=True)
    context.bot.copy_message = AsyncMock(return_value=SimpleNamespace(message_id=500))
    context.bot.pin_chat_message = AsyncMock()

    await private_send.send_content(make_update(message=message), context)

    context.bot.copy_message.assert_awaited_once_with(
        chat_id=-1001, from_chat_id=7, message_id=99, disable_notification=True)
    context.bot.pin_chat_message.assert_awaited_once_with(
        chat_id=-1001, message_id=500, disable_notification=True)
    items = db.create_send_dispatch.await_args.kwargs["items"]
    assert items == [{"group_id": -1001, "group_name": "Nhóm A", "message_ids": [500], "pinned": True}]
    args, kwargs = message.reply_text.await_args
    assert "Đã ghim tin ở 1/1 nhóm." in args[0]
    assert kwargs["reply_markup"].inline_keyboard[0][0].callback_data == f"sendto_recall:{OID}"


@pytest.mark.asyncio
async def test_pin_failure_is_reported_but_message_still_counts_as_sent():
    message = make_message()
    context, db = make_context()
    db.create_send_dispatch = AsyncMock(return_value=OID)
    set_session(context)
    context.user_data["sendto_session"]["pin"] = True
    context.bot.copy_message = AsyncMock(return_value=SimpleNamespace(message_id=500))
    context.bot.pin_chat_message = AsyncMock(side_effect=BadRequest("Not enough rights to pin"))

    await private_send.send_content(make_update(message=message), context)

    text = message.reply_text.await_args.args[0]
    assert text.startswith("Đã gửi 1 nội dung tới nhóm Nhóm A.")
    assert "Không ghim được:" in text and "thiếu quyền ghim tin" in text
    assert db.create_send_dispatch.await_args.kwargs["items"][0]["pinned"] is False


@pytest.mark.asyncio
async def test_failed_groups_get_a_reason_in_the_report():
    message = make_message()
    context, db = make_context()
    db.create_send_dispatch = AsyncMock(return_value=OID)
    context.user_data["sendto_session"] = {
        "groups": [{"group_id": -1, "group_name": "A"}, {"group_id": -2, "group_name": "B"}],
        "group_id": -1, "group_name": "A", "expires_at": private_send.monotonic() + 60,
    }
    context.bot.copy_message = AsyncMock(side_effect=[Forbidden("kicked"), SimpleNamespace(message_id=8)])

    await private_send.send_content(make_update(message=message), context)

    text = message.reply_text.await_args.args[0]
    assert "Không gửi được tới: A." in text
    assert "• A: bot bị chặn" in text


@pytest.mark.asyncio
async def test_network_error_still_saves_dispatch_for_groups_already_delivered():
    message = make_message()
    context, db = make_context()
    db.create_send_dispatch = AsyncMock(return_value=OID)
    context.user_data["sendto_session"] = {
        "groups": [{"group_id": -1, "group_name": "A"}, {"group_id": -2, "group_name": "B"}],
        "group_id": -1, "group_name": "A", "expires_at": private_send.monotonic() + 60,
    }
    context.bot.copy_message = AsyncMock(side_effect=[SimpleNamespace(message_id=8), NetworkError("lost")])

    await private_send.send_content(make_update(message=message), context)

    assert [i["group_id"] for i in db.create_send_dispatch.await_args.kwargs["items"]] == [-1]
    assert "sendto_session" not in context.user_data


@pytest.mark.asyncio
async def test_schedule_draft_stores_pin_and_silent_options():
    message = make_message()
    context, db = make_context()
    db.create_send_schedule = AsyncMock()
    set_session(context)
    session = context.user_data["sendto_session"]
    session.update(session_id="s", pin=True, silent=True)
    from datetime import datetime, timezone
    context.user_data["sendto_schedule_draft"] = {
        "session_id": "s", "run_at": datetime(2030, 1, 1, tzinfo=timezone.utc)}

    await private_send.send_content(make_update(message=message), context)

    kwargs = db.create_send_schedule.await_args.kwargs
    assert kwargs["pin"] is True and kwargs["silent"] is True


# ------------------------------------------------------------ schedules list / cancel
def make_schedule(status="pending", _id=None):
    from datetime import datetime, timezone
    return {"_id": _id or OID, "status": status, "group_ids": [1, 2], "message_ids": [5],
            "run_at": datetime(2030, 1, 1, 8, 0, tzinfo=timezone.utc), "pin": True}


@pytest.mark.asyncio
async def test_schedule_list_shows_vn_time_and_cancel_only_for_pending():
    context, db = make_context()
    other = ObjectId()
    db.list_send_schedules = AsyncMock(return_value=[make_schedule(), make_schedule("sent", other)])
    update = make_update()

    await private_send.list_scheduled_send_to(update, context)

    args, kwargs = update.effective_message.reply_text.await_args
    assert "2030-01-01 15:00 (giờ VN)" in args[0] and "chờ gửi" in args[0] and "đã gửi xong" in args[0]
    buttons = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert buttons == [f"sendto_sched_cancel:{OID}"]


@pytest.mark.asyncio
async def test_cancel_schedule_callback_cancels_then_redraws():
    context, db = make_context()
    db.cancel_send_schedule = AsyncMock(return_value=True)
    db.list_send_schedules = AsyncMock(return_value=[make_schedule("cancelled")])
    update = make_update(callback_data=f"sendto_sched_cancel:{OID}")

    await private_send.handle_callback(update, context)

    db.cancel_send_schedule.assert_awaited_once_with(7, OID)
    assert update.callback_query.edit_message_text.await_args.args[0].startswith("Đã hủy lịch hẹn.")


@pytest.mark.asyncio
async def test_cancel_schedule_callback_rejects_malformed_or_stale_ids():
    context, db = make_context()
    db.cancel_send_schedule = AsyncMock(return_value=False)
    db.list_send_schedules = AsyncMock(return_value=[])
    update = make_update(callback_data="sendto_sched_cancel:not-an-id")

    await private_send.handle_callback(update, context)

    db.cancel_send_schedule.assert_not_awaited()
    assert "Không hủy được" in update.callback_query.edit_message_text.await_args.args[0]


# ------------------------------------------------------------ history / recall
def make_dispatch(status="sent", recalled=False):
    from datetime import datetime, timezone
    return {"_id": OID, "status": status, "source": "now",
            "created_at": datetime(2030, 1, 1, 8, 0, tzinfo=timezone.utc),
            "items": [{"group_id": -1, "group_name": "A", "message_ids": [5, 6], "recalled": recalled},
                      {"group_id": -2, "group_name": "B", "message_ids": [7], "recalled": False}]}


@pytest.mark.asyncio
async def test_history_lists_recall_button_only_for_recallable_dispatches():
    context, db = make_context()
    db.list_send_dispatches = AsyncMock(return_value=[make_dispatch(), make_dispatch("recalled")])
    update = make_update()

    await private_send.send_history(update, context)

    markup = update.effective_message.reply_text.await_args.kwargs["reply_markup"]
    assert [b.callback_data for row in markup.inline_keyboard for b in row] == [f"sendto_recall:{OID}"]


@pytest.mark.asyncio
async def test_recall_asks_for_confirmation_before_deleting():
    context, db = make_context()
    db.get_send_dispatch = AsyncMock(return_value=make_dispatch())
    context.bot.delete_messages = AsyncMock()
    update = make_update(callback_data=f"sendto_recall:{OID}")

    await private_send.handle_callback(update, context)

    context.bot.delete_messages.assert_not_awaited()
    markup = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    assert f"sendto_recall_yes:{OID}" in [b.callback_data for row in markup.inline_keyboard for b in row]


@pytest.mark.asyncio
async def test_recall_confirm_deletes_everywhere_and_reports_partial_failures():
    context, db = make_context()
    db.get_send_dispatch = AsyncMock(return_value=make_dispatch())
    db.claim_dispatch_recall = AsyncMock(return_value=make_dispatch("recalling"))
    db.finish_dispatch_recall = AsyncMock(return_value="recall_partial")
    context.bot.delete_messages = AsyncMock(side_effect=[None, Forbidden("no rights")])
    update = make_update(callback_data=f"sendto_recall_yes:{OID}")

    await private_send.handle_callback(update, context)

    assert context.bot.delete_messages.await_args_list[0].kwargs == {"chat_id": -1, "message_ids": [5, 6]}
    db.finish_dispatch_recall.assert_awaited_once_with(OID, [-1])
    text = update.callback_query.edit_message_text.await_args.args[0]
    assert "Đã thu hồi tin ở 1 nhóm." in text and "• B:" in text


@pytest.mark.asyncio
async def test_recall_treats_already_deleted_message_as_done():
    context, db = make_context()
    db.get_send_dispatch = AsyncMock(return_value=make_dispatch())
    db.claim_dispatch_recall = AsyncMock(return_value=make_dispatch("recalling"))
    db.finish_dispatch_recall = AsyncMock(return_value="recalled")
    context.bot.delete_messages = AsyncMock(side_effect=BadRequest("Message to delete not found"))
    update = make_update(callback_data=f"sendto_recall_yes:{OID}")

    await private_send.handle_callback(update, context)

    db.finish_dispatch_recall.assert_awaited_once_with(OID, [-1, -2])


@pytest.mark.asyncio
async def test_recall_cannot_run_twice():
    context, db = make_context()
    db.get_send_dispatch = AsyncMock(return_value=make_dispatch())
    db.claim_dispatch_recall = AsyncMock(return_value=None)
    context.bot.delete_messages = AsyncMock()
    update = make_update(callback_data=f"sendto_recall_yes:{OID}")

    await private_send.handle_callback(update, context)

    context.bot.delete_messages.assert_not_awaited()
    assert "đang được thu hồi" in update.callback_query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
async def test_recall_for_non_owner_is_denied():
    context, db = make_context()
    db.get_send_dispatch = AsyncMock()
    update = make_update(user_id=8, callback_data=f"sendto_recall_yes:{OID}")

    await private_send.handle_callback(update, context)

    db.get_send_dispatch.assert_not_awaited()


# ------------------------------------------------------------ scheduler report
def sched_env(record_extra=None):
    record = {"_id": "s1", "owner_id": 7, "group_ids": [-1, -2], "message_ids": [11],
              "source_chat_id": 7, "run_at": make_schedule()["run_at"], **(record_extra or {})}
    db = SimpleNamespace(
        mark_stale_send_schedules_uncertain=AsyncMock(return_value=0),
        list_stale_recurring_send_schedules=AsyncMock(return_value=[]),
        claim_due_send_schedule=AsyncMock(side_effect=[record, None]),
        finish_send_schedule=AsyncMock(return_value=True),
        create_send_dispatch=AsyncMock(return_value=OID),
        get_group=AsyncMock(return_value={"group_name": "Nhóm B"}),
    )
    return record, db


@pytest.mark.asyncio
async def test_scheduler_pins_records_dispatch_and_reports_to_owner():
    record, db = sched_env({"pin": True, "silent": True})
    bot = SimpleNamespace(
        copy_message=AsyncMock(side_effect=[SimpleNamespace(message_id=40), Forbidden("kicked")]),
        copy_messages=AsyncMock(), pin_chat_message=AsyncMock(), send_message=AsyncMock(),
    )

    await scheduler.process_due_send_schedules(bot, db, "w")

    bot.pin_chat_message.assert_awaited_once_with(chat_id=-1, message_id=40, disable_notification=True)
    assert db.create_send_dispatch.await_args.kwargs["source"] == "scheduled"
    kwargs = bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == 7
    assert "gửi được một phần" in kwargs["text"] and "Thành công 1/2 nhóm." in kwargs["text"]
    assert "• Nhóm B: bot bị chặn" in kwargs["text"]
    assert kwargs["reply_markup"].inline_keyboard[0][0].callback_data == f"sendto_recall:{OID}"


@pytest.mark.asyncio
async def test_scheduler_report_failure_does_not_change_schedule_status():
    record, db = sched_env()
    bot = SimpleNamespace(copy_message=AsyncMock(return_value=SimpleNamespace(message_id=1)),
                          copy_messages=AsyncMock(), send_message=AsyncMock(side_effect=Forbidden("blocked")))

    await scheduler.process_due_send_schedules(bot, db, "w")

    db.finish_send_schedule.assert_awaited_once_with("s1", "w", "sent")


@pytest.mark.asyncio
async def test_scheduler_uncertain_result_tells_owner_to_check_manually():
    record, db = sched_env()
    bot = SimpleNamespace(copy_message=AsyncMock(side_effect=[SimpleNamespace(message_id=1), NetworkError("x")]),
                          copy_messages=AsyncMock(), send_message=AsyncMock())

    await scheduler.process_due_send_schedules(bot, db, "w")

    assert db.finish_send_schedule.await_args.args[2] == "uncertain"
    assert "kiểm tra thủ công" in bot.send_message.await_args.kwargs["text"]
    assert [i["group_id"] for i in db.create_send_dispatch.await_args.kwargs["items"]] == [-1]


# ------------------------------------------------------------ DB methods
def test_new_callback_data_is_routed_by_the_real_registered_handler():
    from telegram.ext import CallbackQueryHandler
    import bot as bot_module

    handlers = []
    bot_module.register_handlers(SimpleNamespace(
        add_handler=lambda handler, *a, **k: handlers.append(handler),
        add_error_handler=lambda *a, **k: None,
    ))
    sendto_handler = next(
        h for h in handlers
        if isinstance(h, CallbackQueryHandler) and h.callback is private_send.handle_callback
    )
    for data in (f"sendto_sched_cancel:{OID}", f"sendto_recall:{OID}", f"sendto_recall_yes:{OID}",
                 "sendto_recall_no", "sendto_action:pin", "sendto_action:silent", "sendto_action:now"):
        assert sendto_handler.pattern.match(data), data
    for data in ("sendto_recall:xyz", "sendto_sched_cancel:123", "sendto_action:evil"):
        assert not sendto_handler.pattern.match(data), data
