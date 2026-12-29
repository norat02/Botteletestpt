from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from telegram.error import BadRequest, Forbidden

from handlers import private_send, reports, send_library
from services import reports as report_service
from services import scheduler
from tests.mongo_adapter import make_service
from tests.test_private_send import make_context, make_update, set_session
from utils.helpers import next_report_time, next_run_after, split_repeat

UTC = timezone.utc


# =============================================================== helpers
@pytest.mark.parametrize("raw,expected", [
    ("2026-12-20 08:00 daily", ("2026-12-20 08:00", "daily")),
    ("2026-12-20 08:00 WEEKLY", ("2026-12-20 08:00", "weekly")),
    ("2026-12-20 08:00 hangngay", ("2026-12-20 08:00", "daily")),
    ("2026-12-20 08:00 UTC daily", ("2026-12-20 08:00 UTC", "daily")),
    ("2026-12-20 08:00", ("2026-12-20 08:00", None)),
])
def test_split_repeat(raw, expected):
    assert split_repeat(raw) == expected


def test_next_run_skips_missed_occurrences_instead_of_bursting():
    run_at = datetime(2026, 12, 1, 1, 0, tzinfo=UTC)
    assert next_run_after(run_at, "daily", run_at + timedelta(seconds=30)) == run_at + timedelta(days=1)
    # bot tắt 3 ngày: nhảy thẳng tới mốc tương lai gần nhất
    assert next_run_after(run_at, "daily", run_at + timedelta(days=3, minutes=5)) == run_at + timedelta(days=4)
    assert next_run_after(run_at, "weekly", run_at + timedelta(days=8)) == run_at + timedelta(days=14)
    # chạy sớm hơn run_at vẫn phải tiến ít nhất 1 chu kỳ
    assert next_run_after(run_at, "daily", run_at - timedelta(hours=1)) == run_at + timedelta(days=1)


def test_next_report_time_uses_vietnam_clock():
    # 2026-12-19 22:00 UTC = 2026-12-20 05:00 giờ VN (Chủ nhật)
    now = datetime(2026, 12, 19, 22, 0, tzinfo=UTC)
    assert next_report_time(now, "daily", 8) == datetime(2026, 12, 20, 1, 0, tzinfo=UTC)   # 08:00 VN cùng ngày
    assert next_report_time(now, "daily", 4) == datetime(2026, 12, 20, 21, 0, tzinfo=UTC)  # 04:00 VN đã qua → mai
    # tuần: thứ Hai 2026-12-21 08:00 VN
    assert next_report_time(now, "weekly", 8) == datetime(2026, 12, 21, 1, 0, tzinfo=UTC)
    monday_9 = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)  # thứ Hai 09:00 VN, đã qua 08:00
    assert next_report_time(monday_9, "weekly", 8) == datetime(2026, 12, 28, 1, 0, tzinfo=UTC)


# =============================================================== /schedule_sendto repeat
@pytest.mark.asyncio
async def test_schedule_command_accepts_repeat_keyword():
    context, _ = make_context()
    set_session(context)
    context.user_data["sendto_session"]["session_id"] = "s"
    target = (datetime.now(UTC) + timedelta(days=10)).astimezone(timezone(timedelta(hours=7)))
    context.args = [target.strftime("%Y-%m-%d"), "08:00", "daily"]
    update = make_update()

    await private_send.schedule_send_to(update, context)

    draft = context.user_data["sendto_schedule_draft"]
    assert draft["repeat"] == "daily"
    assert draft["run_at"] == target.replace(hour=8, minute=0, second=0, microsecond=0).astimezone(UTC)
    assert "lặp hàng ngày" in update.effective_message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_saved_schedule_receives_repeat_value():
    message = SimpleNamespace(text="Chào", photo=None, video=None, document=None, chat_id=7,
                              message_id=99, media_group_id=None, reply_text=AsyncMock())
    context, db = make_context()
    db.create_send_schedule = AsyncMock()
    set_session(context)
    context.user_data["sendto_session"]["session_id"] = "s"
    context.user_data["sendto_schedule_draft"] = {
        "session_id": "s", "run_at": datetime(2099, 1, 1, tzinfo=UTC), "repeat": "weekly"}

    await private_send.send_content(make_update(message=message), context)

    assert db.create_send_schedule.await_args.kwargs["repeat"] == "weekly"
    assert "lặp hàng tuần" in message.reply_text.await_args.args[0]


# =============================================================== scheduler: recurring
def recurring_env(run_at, repeat="daily"):
    record = {"_id": "s1", "owner_id": 7, "group_ids": [-1], "message_ids": [11], "source_chat_id": 7,
              "run_at": run_at, "repeat": repeat}
    db = SimpleNamespace(
        list_stale_recurring_send_schedules=AsyncMock(return_value=[]),
        rearm_stale_send_schedule=AsyncMock(return_value=True),
        mark_stale_send_schedules_uncertain=AsyncMock(return_value=0),
        claim_due_send_schedule=AsyncMock(side_effect=[record, None]),
        finish_send_schedule=AsyncMock(), reschedule_send_schedule=AsyncMock(return_value=True),
        create_send_dispatch=AsyncMock(return_value=ObjectId()),
        get_group=AsyncMock(return_value={"group_name": "A"}),
    )
    return record, db


@pytest.mark.asyncio
async def test_recurring_schedule_is_rearmed_not_finished():
    run_at = datetime.now(UTC) - timedelta(minutes=1)
    _, db = recurring_env(run_at)
    bot = SimpleNamespace(copy_message=AsyncMock(return_value=SimpleNamespace(message_id=3)),
                          copy_messages=AsyncMock(), send_message=AsyncMock())

    await scheduler.process_due_send_schedules(bot, db, "w")

    db.finish_send_schedule.assert_not_awaited()
    args = db.reschedule_send_schedule.await_args.args
    assert args[0] == "s1" and args[1] == "w" and args[3] == "sent"
    assert args[2] == run_at + timedelta(days=1)
    assert "lần gửi tiếp theo" in bot.send_message.await_args.kwargs["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [Forbidden("kicked"), RuntimeError("bug")])
async def test_recurring_series_survives_failed_run(error):
    run_at = datetime.now(UTC) - timedelta(minutes=1)
    _, db = recurring_env(run_at, "weekly")
    bot = SimpleNamespace(copy_message=AsyncMock(side_effect=error), copy_messages=AsyncMock(),
                          send_message=AsyncMock())

    await scheduler.process_due_send_schedules(bot, db, "w")

    db.finish_send_schedule.assert_not_awaited()
    args = db.reschedule_send_schedule.await_args.args
    assert args[3] == "failed" and args[2] == run_at + timedelta(days=7)


@pytest.mark.asyncio
async def test_stale_recurring_schedules_are_rearmed_to_the_future():
    run_at = datetime.now(UTC) - timedelta(days=2, hours=1)
    _, db = recurring_env(run_at)
    db.list_stale_recurring_send_schedules = AsyncMock(
        return_value=[{"_id": "old", "run_at": run_at, "repeat": "daily"}])
    db.claim_due_send_schedule = AsyncMock(return_value=None)

    await scheduler.process_due_send_schedules(SimpleNamespace(), db, "w")

    schedule_id, next_run = db.rearm_stale_send_schedule.await_args.args
    assert schedule_id == "old" and next_run > datetime.now(UTC)


# =============================================================== DB (mongomock)
@pytest.mark.asyncio
async def test_reschedule_goes_back_to_pending_and_only_for_the_claiming_worker():
    service, mongo = make_service("recurring")
    due = datetime.now(UTC) - timedelta(minutes=1)
    created = await service.create_send_schedule(
        owner_id=7, source_chat_id=7, message_ids=[1], group_ids=[-1], run_at=due, repeat="daily")
    claimed = await service.claim_due_send_schedule("w1")
    assert claimed["_id"] == created["_id"]

    assert await service.reschedule_send_schedule(created["_id"], "other", due + timedelta(days=1), "sent") is False
    assert await service.reschedule_send_schedule(created["_id"], "w1", due + timedelta(days=1), "sent") is True

    doc = mongo["send_schedules"].find_one({"_id": created["_id"]})
    assert doc["status"] == "pending" and doc["run_count"] == 1 and doc["last_status"] == "sent"
    assert "claimed_by" not in doc and doc["attempts"] == 0
    assert await service.claim_due_send_schedule("w1") is None  # mốc mới ở tương lai


@pytest.mark.asyncio
async def test_stale_lease_kills_one_off_schedule_but_not_recurring_one():
    service, mongo = make_service("stale")
    past = datetime.now(UTC) - timedelta(minutes=10)
    one_off = (await service.create_send_schedule(
        owner_id=7, source_chat_id=7, message_ids=[1], group_ids=[-1], run_at=past))["_id"]
    recurring = (await service.create_send_schedule(
        owner_id=7, source_chat_id=7, message_ids=[1], group_ids=[-1], run_at=past, repeat="daily"))["_id"]
    mongo["send_schedules"].update_many({}, {"$set": {"status": "processing", "lease_until": past, "claimed_by": "dead"}})

    assert await service.mark_stale_send_schedules_uncertain() == 1
    assert mongo["send_schedules"].find_one({"_id": one_off})["status"] == "uncertain"
    assert mongo["send_schedules"].find_one({"_id": recurring})["status"] == "processing"

    stale = await service.list_stale_recurring_send_schedules()
    assert [s["_id"] for s in stale] == [recurring]
    future = datetime.now(UTC) + timedelta(hours=5)
    assert await service.rearm_stale_send_schedule(recurring, future) is True
    doc = mongo["send_schedules"].find_one({"_id": recurring})
    assert doc["status"] == "pending" and doc["last_status"] == "uncertain"


@pytest.mark.asyncio
async def test_library_is_scoped_by_owner_and_kind_and_names_are_case_insensitive():
    service, _ = make_service("library")
    assert await service.save_library_item(kind="preset", owner_id=7, name="Nhóm VIP", data={"group_ids": [1]}) == "created"
    assert await service.save_library_item(kind="preset", owner_id=7, name="nhóm vip", data={"group_ids": [1, 2]}) == "updated"
    assert await service.save_library_item(kind="template", owner_id=7, name="Nhóm VIP",
                                           data={"source_chat_id": 7, "message_ids": [5]}) == "created"
    await service.save_library_item(kind="preset", owner_id=99, name="khác", data={"group_ids": [9]})

    presets = await service.list_library_items("preset", 7)
    assert len(presets) == 1 and presets[0]["group_ids"] == [1, 2]
    item_id = presets[0]["_id"]
    assert await service.get_library_item("template", 7, item_id) is None   # sai loại
    assert await service.delete_library_item("preset", 99, item_id) is False  # sai chủ
    assert await service.delete_library_item("preset", 7, item_id) is True


@pytest.mark.asyncio
async def test_library_enforces_per_kind_limit_but_allows_updates():
    service, _ = make_service("limit")
    for index in range(service.LIBRARY_LIMIT):
        await service.save_library_item(kind="preset", owner_id=7, name=f"p{index}", data={"group_ids": [index]})
    assert await service.save_library_item(kind="preset", owner_id=7, name="mới", data={"group_ids": [1]}) == "limit"
    assert await service.save_library_item(kind="preset", owner_id=7, name="p3", data={"group_ids": [3, 4]}) == "updated"
    assert await service.save_library_item(kind="template", owner_id=7, name="mới", data={"message_ids": [1]}) == "created"


@pytest.mark.asyncio
async def test_report_scheduling_compare_and_swap_gives_a_single_winner():
    service, _ = make_service("cas")
    due = datetime.now(UTC) - timedelta(minutes=1)
    await service.set_report_settings(7, mode="daily", hour=8, next_run_at=due)
    setting = await service.find_due_report(datetime.now(UTC))
    new_next = datetime.now(UTC) + timedelta(days=1)

    assert await service.advance_report(7, setting["next_run_at"], new_next) is True
    assert await service.advance_report(7, setting["next_run_at"], new_next) is False  # worker thứ hai thua
    assert await service.find_due_report(datetime.now(UTC)) is None


@pytest.mark.asyncio
async def test_report_off_is_never_due_and_defaults_are_off():
    service, _ = make_service("off")
    assert (await service.get_report_settings(7))["mode"] == "off"
    await service.set_report_settings(7, mode="off", hour=8, next_run_at=None)
    assert await service.find_due_report(datetime.now(UTC)) is None


@pytest.mark.asyncio
async def test_report_counts_aggregate_per_group_inside_the_period_only():
    service, mongo = make_service("counts")
    since = datetime(2026, 12, 19, tzinfo=UTC)
    until = since + timedelta(days=1)
    inside, outside = since + timedelta(hours=3), since - timedelta(hours=3)
    mongo["verification"].insert_many([
        {"group_id": -1, "user_id": 1, "verification_status": "verified", "verified_at": inside},
        {"group_id": -1, "user_id": 2, "verification_status": "verified", "verified_at": inside},
        {"group_id": -1, "user_id": 3, "verification_status": "verified", "verified_at": outside},
        {"group_id": -2, "user_id": 4, "verification_status": "pending"},
    ])
    mongo["kickban_history"].insert_many([
        {"event_id": "a", "group_id": -1, "action": "kick", "timestamp": inside},
        {"event_id": "b", "group_id": -1, "action": "ban", "timestamp": inside},
        {"event_id": "c", "group_id": -1, "action": "kick", "timestamp": outside},
    ])
    mongo["moderation_logs"].insert_many([
        {"group_id": -2, "action": "warn", "timestamp": inside}, {"group_id": -2, "action": "warn", "timestamp": inside},
        {"group_id": -2, "action": "mute", "timestamp": inside}, {"group_id": -2, "action": "unwarn", "timestamp": inside},
    ])

    counts = await service.report_counts(since, until)

    assert counts[-1] == {"verified": 2, "kicked": 1, "banned": 1, "warned": 0, "muted": 0, "reported": 0, "pending": 0}
    assert counts[-2] == {"verified": 0, "kicked": 0, "banned": 0, "warned": 2, "muted": 1, "reported": 0, "pending": 1}


# =============================================================== reports service / handler
@pytest.mark.asyncio
async def test_build_report_summarises_totals_and_ranks_groups():
    db = SimpleNamespace(
        report_counts=AsyncMock(return_value={
            -1: {"verified": 1, "kicked": 0, "banned": 0, "warned": 0, "muted": 0, "pending": 2},
            -2: {"verified": 5, "kicked": 1, "banned": 0, "warned": 2, "muted": 0, "pending": 0},
            -3: {"verified": 0, "kicked": 0, "banned": 0, "warned": 0, "muted": 0, "pending": 0},
        }),
        list_groups=AsyncMock(return_value=[{"group_id": -1, "group_name": "Nhóm 1"},
                                            {"group_id": -2, "group_name": "Nhóm 2"}]),
    )
    since = datetime(2026, 12, 19, 1, 0, tzinfo=UTC)

    text = await report_service.build_report(db, since, since + timedelta(days=1), "daily")

    assert text.startswith("BÁO CÁO NGÀY\nTừ 2026-12-19 08:00 (giờ VN) đến 2026-12-20 08:00 (giờ VN)")
    assert "Tổng: xác minh 6 | kick 1 | ban 0 | cảnh cáo 2 | mute 0" in text
    assert "Đang chờ xác minh hiện tại: 2" in text
    assert text.index("Nhóm 2") < text.index("Nhóm 1")
    assert "-3" not in text  # nhóm không hoạt động không xuất hiện


@pytest.mark.asyncio
async def test_build_report_with_no_activity_says_so():
    db = SimpleNamespace(report_counts=AsyncMock(return_value={}), list_groups=AsyncMock(return_value=[]))
    text = await report_service.build_report(db, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC), "weekly")
    assert "BÁO CÁO TUẦN" in text and "Không có hoạt động" in text


@pytest.mark.asyncio
async def test_due_report_is_sent_once_and_next_run_is_scheduled():
    service, _ = make_service("report_flow")
    due = datetime.now(UTC) - timedelta(minutes=1)
    await service.set_report_settings(7, mode="daily", hour=8, next_run_at=due)
    bot = SimpleNamespace(send_message=AsyncMock())

    await report_service.process_due_reports(bot, service)
    await report_service.process_due_reports(bot, service)  # lần hai không còn đến hạn

    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs["chat_id"] == 7
    assert (await service.get_report_settings(7))["next_run_at"] > datetime.now(UTC)


@pytest.mark.asyncio
async def test_report_send_failure_does_not_replay_the_same_slot():
    service, _ = make_service("report_fail")
    await service.set_report_settings(7, mode="daily", hour=8, next_run_at=datetime.now(UTC) - timedelta(minutes=1))
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=Forbidden("blocked")))

    await report_service.process_due_reports(bot, service)
    await report_service.process_due_reports(bot, service)

    assert bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_report_menu_setting_changes_persist_next_run():
    context, db = make_context()
    db.get_report_settings = AsyncMock(return_value={"mode": "off", "hour": 8})
    db.set_report_settings = AsyncMock()

    update = make_update(callback_data="report_set:weekly")
    await reports.report_callback(update, context)
    kwargs = db.set_report_settings.await_args.kwargs
    assert kwargs["mode"] == "weekly" and kwargs["hour"] == 8
    assert kwargs["next_run_at"] > datetime.now(UTC)

    db.set_report_settings.reset_mock()
    update = make_update(callback_data="report_set:off")
    await reports.report_callback(update, context)
    assert db.set_report_settings.await_args.kwargs["next_run_at"] is None


@pytest.mark.asyncio
async def test_report_menu_is_owner_only():
    context, db = make_context()
    db.get_report_settings = AsyncMock()
    update = make_update(user_id=8)
    await reports.report_menu(update, context)
    db.get_report_settings.assert_not_awaited()


# =============================================================== preset / template
def selected_menu(context, ids):
    context.user_data["sendto_menu"] = {
        "groups": [{"group_id": -1001, "group_name": "A"}, {"group_id": -1002, "group_name": "B"}],
        "selected_ids": set(ids), "expires_at": private_send.monotonic() + 60,
    }


@pytest.mark.asyncio
async def test_preset_save_uses_currently_ticked_groups():
    context, db = make_context()
    db.save_library_item = AsyncMock(return_value="created")
    selected_menu(context, {-1002, -1001})
    context.args = ["Nhóm", "VIP"]
    update = make_update()

    await send_library.preset_save(update, context)

    kwargs = db.save_library_item.await_args.kwargs
    assert kwargs["kind"] == "preset" and kwargs["name"] == "Nhóm VIP"
    assert kwargs["data"] == {"group_ids": [-1002, -1001]}


@pytest.mark.asyncio
@pytest.mark.parametrize("args,ticked", [([], {-1001}), (["x"], set())])
async def test_preset_save_needs_name_and_selection(args, ticked):
    context, db = make_context()
    db.save_library_item = AsyncMock()
    selected_menu(context, ticked)
    context.args = args

    await send_library.preset_save(make_update(), context)

    db.save_library_item.assert_not_awaited()


def reply_message(**fields):
    source = SimpleNamespace(**{
        "from_user": SimpleNamespace(id=7), "text": "Xin chào", "photo": None, "video": None,
        "document": None, "chat_id": 7, "message_id": 321, "media_group_id": None, **fields})
    return SimpleNamespace(reply_text=AsyncMock(), reply_to_message=source, chat_id=7)


@pytest.mark.asyncio
async def test_template_save_stores_replied_message_reference():
    context, db = make_context()
    db.save_library_item = AsyncMock(return_value="created")
    context.args = ["Thông", "báo"]
    message = reply_message()

    await send_library.template_save(make_update(message=message), context)

    kwargs = db.save_library_item.await_args.kwargs
    assert kwargs["kind"] == "template" and kwargs["name"] == "Thông báo"
    assert kwargs["data"] == {"source_chat_id": 7, "message_ids": [321], "label": "văn bản"}


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,expected", [
    ({"media_group_id": "album"}, "album"),
    ({"from_user": SimpleNamespace(id=99)}, "chính bạn"),
    ({"text": None}, "văn bản, ảnh"),
])
async def test_template_save_rejects_albums_foreign_messages_and_unsupported_content(fields, expected):
    context, db = make_context()
    db.save_library_item = AsyncMock()
    context.args = ["x"]
    message = reply_message(**fields)

    await send_library.template_save(make_update(message=message), context)

    db.save_library_item.assert_not_awaited()
    assert expected in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_template_save_requires_reply():
    context, db = make_context()
    db.save_library_item = AsyncMock()
    context.args = ["x"]
    message = SimpleNamespace(reply_text=AsyncMock(), reply_to_message=None, chat_id=7)

    await send_library.template_save(make_update(message=message), context)

    db.save_library_item.assert_not_awaited()
    assert "TRẢ LỜI" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_applying_preset_ticks_only_groups_still_available():
    context, db = make_context()
    oid = ObjectId()
    db.get_library_item = AsyncMock(return_value={"name": "VIP", "group_ids": [-1001, -9999]})
    selected_menu(context, {-1002})
    update = make_update(callback_data=f"sendlib_preset:{oid}")

    await send_library.library_callback(update, context)

    assert context.user_data["sendto_menu"]["selected_ids"] == {-1001}
    text = update.callback_query.edit_message_text.await_args.args[0]
    assert "1 nhóm" in text and "không còn khả dụng" in text


@pytest.mark.asyncio
async def test_preset_list_without_presets_shows_hint_not_empty_menu():
    context, db = make_context()
    db.list_library_items = AsyncMock(return_value=[])
    selected_menu(context, set())
    update = make_update(callback_data="sendlib_preset_list")

    await send_library.library_callback(update, context)

    assert update.callback_query.answer.await_args.kwargs["show_alert"] is True
    update.callback_query.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_using_template_delivers_from_stored_source_chat_and_removes_buttons_first():
    context, db = make_context()
    oid = ObjectId()
    db.get_library_item = AsyncMock(return_value={
        "name": "Thông báo", "source_chat_id": 7, "message_ids": [321], "label": "văn bản"})
    set_session(context)
    context.bot.copy_message = AsyncMock(return_value=SimpleNamespace(message_id=1))
    update = make_update(callback_data=f"sendlib_tpl:{oid}")
    update.callback_query.message.chat_id = 7
    update.callback_query.message.reply_text = AsyncMock()

    await send_library.library_callback(update, context)

    update.callback_query.edit_message_text.assert_awaited_once()
    assert "Đang dùng mẫu" in update.callback_query.edit_message_text.await_args.args[0]
    context.bot.copy_message.assert_awaited_once_with(chat_id=-1001, from_chat_id=7, message_id=321)


@pytest.mark.asyncio
async def test_template_with_expired_session_does_nothing():
    context, db = make_context()
    db.get_library_item = AsyncMock()
    update = make_update(callback_data=f"sendlib_tpl:{ObjectId()}")

    await send_library.library_callback(update, context)

    db.get_library_item.assert_not_awaited()
    assert "hết hạn" in update.callback_query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
async def test_deleted_template_source_gives_clear_reason():
    context, db = make_context()
    set_session(context)
    context.bot.copy_message = AsyncMock(side_effect=BadRequest("Message to copy not found"))
    message = SimpleNamespace(chat_id=7, reply_text=AsyncMock())

    await private_send._deliver_content(context, context.user_data["sendto_session"], message, [321],
                                        source_chat_id=7)

    assert "mẫu không còn dùng được" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_library_callbacks_are_owner_only_and_delete_is_scoped():
    context, db = make_context()
    db.delete_library_item = AsyncMock()
    update = make_update(user_id=8, callback_data=f"sendlib_del:p:{ObjectId()}")
    await send_library.library_callback(update, context)
    db.delete_library_item.assert_not_awaited()

    context, db = make_context()
    oid = ObjectId()
    db.delete_library_item = AsyncMock(return_value=True)
    db.list_library_items = AsyncMock(return_value=[])
    update = make_update(callback_data=f"sendlib_del:p:{oid}")
    await send_library.library_callback(update, context)
    db.delete_library_item.assert_awaited_once_with("preset", 7, oid)


# =============================================================== wiring
def test_new_commands_and_callbacks_are_registered_and_patterns_are_tight():
    from telegram.ext import CallbackQueryHandler, CommandHandler
    import bot as bot_module

    handlers = []
    bot_module.register_handlers(SimpleNamespace(
        add_handler=lambda handler, *a, **k: handlers.append(handler), add_error_handler=lambda *a, **k: None))
    commands = {c for h in handlers if isinstance(h, CommandHandler) for c in h.commands}
    assert {"scheduled_sendto", "sendto_history", "sendto_library", "preset_save", "template_save", "report"} <= commands

    patterns = {h.callback: h.pattern for h in handlers if isinstance(h, CallbackQueryHandler)}
    lib, rep = patterns[send_library.library_callback], patterns[reports.report_callback]
    oid = ObjectId()
    for data in ("sendlib_preset_list", "sendlib_preset_back", f"sendlib_preset:{oid}", "sendlib_tpl_list",
                 "sendlib_tpl_back", f"sendlib_tpl:{oid}", f"sendlib_del:p:{oid}", f"sendlib_del:t:{oid}"):
        assert lib.match(data), data
    for data in ("sendlib_del:x:" + str(oid), "sendlib_tpl:123", "sendlib_evil"):
        assert not lib.match(data), data
    for data in ("report_set:daily", "report_set:off", "report_hour:8", "report_now"):
        assert rep.match(data), data
    assert not rep.match("report_set:hourly")
