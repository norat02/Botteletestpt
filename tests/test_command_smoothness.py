import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.ext import MessageHandler, filters

from services.database_service import DatabaseService
from tests.e2e_harness import OWNER_ID, make_harness
from utils import permissions
from utils.concurrency import PerChatUpdateProcessor, serialization_key
from utils.validators import parse_duration_minutes

TARGET = {"id": 66, "is_bot": False, "first_name": "Spammer", "username": "Spammer"}
REPLY = {"message_id": 321, "from": TARGET}


# ============================================================ mute durations
@pytest.mark.parametrize("raw,expected", [
    ("30", 30), ("30m", 30), ("45p", 45), ("2h", 120), ("2H", 120), ("1d", 1440), ("1w", 10080),
    ("0", 0), ("", None), ("abc", None), ("h", None), ("1.5h", None), ("-5", None), ("5x", None), ("spam", None),
])
def test_parse_duration_minutes(raw, expected):
    assert parse_duration_minutes(raw) == expected


async def fresh(**kwargs):
    harness = await make_harness(**kwargs)
    harness.telegram.member_status[(-1001, 999)] = "administrator"
    return harness


async def mute_until(harness, text):
    harness.telegram.calls.clear()
    await harness.command(text, user_id=OWNER_ID, reply_to=REPLY)
    return harness.telegram.sent("restrictChatMember"), harness.telegram.sent("sendMessage")[-1]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("command,minutes", [("/mute 2h spam", 120), ("/mute 90m", 90), ("/mute 1d x", 1440), ("/mute 30", 30)])
async def test_mute_accepts_friendly_durations(command, minutes):
    harness = await fresh()
    try:
        calls, reply = await mute_until(harness, command)
        assert len(calls) == 1 and f"{minutes} phút" in reply
        until = calls[0]["until_date"]
        until = until if isinstance(until, (int, float)) else until.timestamp()
        expected = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).timestamp()
        assert abs(until - expected) < 30
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_mute_without_duration_is_indefinite_and_absurd_duration_is_refused():
    harness = await fresh()
    try:
        calls, reply = await mute_until(harness, "/mute vi phạm nội quy")
        assert len(calls) == 1 and "không thời hạn" in reply
        calls, reply = await mute_until(harness, "/mute 99999999d")
        assert not calls and "tối đa 1 năm" in reply
    finally:
        await harness.app.shutdown()


# ============================================================ @username targets
async def with_known_user(harness, username="Spammer", live="Spammer"):
    harness.mongo["users"].insert_one({"user_id": 66, "username": username, "first_name": "S",
                                       "updated_at": datetime.now(timezone.utc)})
    harness.telegram.usernames[66] = live


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/ban @Spammer quảng cáo", "/ban @spammer quảng cáo", "/ban @SPAMMER quảng cáo"])
async def test_ban_by_username_is_case_insensitive(command):
    harness = await fresh()
    try:
        await with_known_user(harness)
        await harness.command(command, user_id=OWNER_ID)
        assert harness.telegram.sent("banChatMember")[0]["user_id"] == 66
        stored = harness.mongo["moderation_logs"].find_one({"action": "ban", "target_user_id": 66})["reason"]
        assert stored.startswith("v1:") and "quảng cáo" not in stored
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_username_that_changed_owner_is_refused_instead_of_hitting_the_wrong_person():
    harness = await fresh()
    try:
        await with_known_user(harness, username="Spammer", live="SomethingElse")   # bot lưu tên cũ
        await harness.command("/ban @Spammer", user_id=OWNER_ID)
        assert not harness.telegram.sent("banChatMember")
        assert "không còn khớp" in harness.telegram.sent("sendMessage")[-1]["text"]
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/ban @nobody_here", "/ban @a", "/kick @", "/warn @x!"])
async def test_unknown_or_malformed_usernames_never_act(command):
    harness = await fresh()
    try:
        await harness.command(command, user_id=OWNER_ID)
        assert not harness.telegram.sent("banChatMember") and not harness.mongo["warnings"].find_one({})
        assert "Không tìm thấy" in harness.telegram.sent("sendMessage")[-1]["text"] or \
               "user_id không hợp lệ" in harness.telegram.sent("sendMessage")[-1]["text"]
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_latest_record_wins_when_a_username_was_reused():
    harness = await fresh()
    try:
        old = datetime.now(timezone.utc) - timedelta(days=30)
        harness.mongo["users"].insert_many([
            {"user_id": 11, "username": "reused", "updated_at": old},
            {"user_id": 66, "username": "Reused", "updated_at": datetime.now(timezone.utc)},
        ])
        assert await DatabaseService.find_user_id_by_username(harness.db, "reused") == 66
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_reply_still_wins_over_username_argument():
    harness = await fresh()
    try:
        await with_known_user(harness)
        await harness.command("/warn @someoneelse nói tục", user_id=OWNER_ID, reply_to={"message_id": 5, "from": TARGET})
        assert harness.mongo["warnings"].find_one({"user_id": 66})["warning_count"] == 1
    finally:
        await harness.app.shutdown()


# ============================================================ bot-rights cache
@pytest.mark.asyncio
async def test_bot_rights_are_not_re_fetched_for_every_moderation_command():
    harness = await fresh()
    try:
        counts = []
        for _ in range(3):
            harness.telegram.calls.clear()
            await harness.command("/mute 5", user_id=OWNER_ID, reply_to=REPLY)
            counts.append(len(harness.telegram.sent("getChatMember")))
        assert counts == [2, 1, 1]   # lần đầu hỏi quyền bot, các lần sau chỉ kiểm tra mục tiêu
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_missing_rights_are_never_cached_so_fixing_them_works_immediately():
    harness = await fresh()
    try:
        harness.telegram.member_status[(-1001, 999)] = "member"
        await harness.command("/mute 5", user_id=OWNER_ID, reply_to=REPLY)
        assert not harness.telegram.sent("restrictChatMember")
        harness.telegram.member_status[(-1001, 999)] = "administrator"       # cấp quyền
        await harness.command("/mute 5", user_id=OWNER_ID, reply_to=REPLY)
        assert len(harness.telegram.sent("restrictChatMember")) == 1
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_bot_rights_cache_is_per_bot_object_and_expires(monkeypatch):
    class FakeBot:  # lớp thường (SimpleNamespace không hỗ trợ weakref như ExtBot thật)
        def __init__(self, status):
            self.id = 1
            member = SimpleNamespace(status=status, can_restrict_members=True)
            self.get_chat_member = AsyncMock(return_value=member)

    def make_bot(status="administrator"):
        return FakeBot(status)

    first, second = make_bot(), make_bot("member")
    assert (await permissions.bot_can_restrict(first, -1))[0] is True
    assert (await permissions.bot_can_restrict(first, -1))[0] is True
    assert first.get_chat_member.await_count == 1
    assert (await permissions.bot_can_restrict(second, -1))[0] is False       # bot khác, không dùng chung

    clock = {"now": permissions.monotonic()}
    monkeypatch.setattr(permissions, "monotonic", lambda: clock["now"])
    third = make_bot()
    await permissions.bot_can_restrict(third, -1)
    clock["now"] += permissions.BOT_RIGHTS_TTL_SECONDS + 1
    await permissions.bot_can_restrict(third, -1)
    assert third.get_chat_member.await_count == 2


# ============================================================ permission cache per update
def moderator_context(moderators):
    db = SimpleNamespace(get_settings=AsyncMock(return_value={"moderators": moderators}))
    app = SimpleNamespace(bot_data={"db": db, "settings": SimpleNamespace(owner_id=7), "group_defaults": {}})
    return SimpleNamespace(application=app), db


def moderator_update(update_id):
    chat = SimpleNamespace(id=-1001, type="supergroup")
    return SimpleNamespace(update_id=update_id, effective_user=SimpleNamespace(id=88), effective_chat=chat)


@pytest.mark.asyncio
async def test_same_update_is_authorised_once_but_new_updates_always_recheck():
    context, db = moderator_context([88])
    update = moderator_update(10)
    assert (await permissions.can_moderate(update, context))[0] is True
    assert (await permissions.can_moderate(update, context))[0] is True
    assert db.get_settings.await_count == 1

    # moderator bị gỡ giữa hai update: update sau phải bị từ chối ngay
    db.get_settings.return_value = {"moderators": []}
    assert (await permissions.can_moderate(moderator_update(11), context))[0] is False
    assert db.get_settings.await_count == 2


@pytest.mark.asyncio
async def test_updates_without_an_id_are_never_cached():
    context, db = moderator_context([88])
    update = moderator_update(None)
    await permissions.can_moderate(update, context)
    await permissions.can_moderate(update, context)
    assert db.get_settings.await_count == 2


@pytest.mark.asyncio
async def test_moderator_command_hits_settings_once_for_authorisation():
    harness = await fresh()
    try:
        harness.mongo["group_settings"].update_one({"group_id": -1001}, {"$set": {"moderators": [88]}}, upsert=True)
        calls = []
        original = harness.db.get_settings

        async def counting(group_id, defaults):
            calls.append(group_id)
            return await original(group_id, defaults)

        harness.db.get_settings = counting
        await harness.command("/warn nói tục", user_id=88, reply_to=REPLY)
        assert harness.mongo["warnings"].find_one({"user_id": 66})["warning_count"] == 1
        # 1 lần cho quyền (authorize_command + _check dùng chung) + 1 lần đọc giới hạn cảnh cáo
        assert len(calls) == 2
    finally:
        await harness.app.shutdown()


# ============================================================ per-chat concurrency
def fake_update(chat_id=None, user_id=None):
    chat = SimpleNamespace(id=chat_id) if chat_id is not None else None
    user = SimpleNamespace(id=user_id) if user_id is not None else None
    return SimpleNamespace(effective_chat=chat, effective_user=user)


def test_serialization_key_prefers_chat_then_user_then_global():
    assert serialization_key(fake_update(-5, 1)) == ("chat", -5)
    assert serialization_key(fake_update(None, 1)) == ("user", 1)
    assert serialization_key(fake_update()) == ("global",)


@pytest.mark.asyncio
async def test_slow_update_in_one_chat_does_not_block_other_chats():
    processor = PerChatUpdateProcessor(8)
    release, order = asyncio.Event(), []

    async def slow():
        order.append("slow-start")
        await release.wait()
        order.append("slow-end")

    async def quick():
        order.append("quick")

    slow_task = asyncio.create_task(processor.process_update(fake_update(-1), slow()))
    await asyncio.sleep(0.01)
    await asyncio.wait_for(processor.process_update(fake_update(-2), quick()), 1)   # không bị chặn
    assert order == ["slow-start", "quick"]
    release.set()
    await slow_task
    assert order[-1] == "slow-end"


@pytest.mark.asyncio
async def test_updates_of_one_chat_run_strictly_in_order():
    processor = PerChatUpdateProcessor(8)
    log = []

    async def job(name, delay):
        log.append(f"{name}-start")
        await asyncio.sleep(delay)
        log.append(f"{name}-end")

    tasks = [asyncio.create_task(processor.process_update(fake_update(-1), job(name, delay)))
             for name, delay in (("a", 0.03), ("b", 0.0), ("c", 0.01))]
    await asyncio.gather(*tasks)
    assert log == ["a-start", "a-end", "b-start", "b-end", "c-start", "c-end"]


@pytest.mark.asyncio
async def test_failed_update_releases_the_chat_and_locks_are_cleaned_up():
    processor = PerChatUpdateProcessor(4)

    async def boom():
        raise RuntimeError("handler lỗi")

    async def fine():
        return "ok"

    with pytest.raises(RuntimeError):
        await processor.process_update(fake_update(-1), boom())
    await asyncio.wait_for(processor.process_update(fake_update(-1), fine()), 1)
    assert processor.active_chat_locks == 0


@pytest.mark.asyncio
async def test_busy_chat_backlog_cannot_starve_other_chats_of_slots():
    processor = PerChatUpdateProcessor(2)
    release = asyncio.Event()
    started = []

    async def busy(index):
        started.append(index)
        await release.wait()

    backlog = [asyncio.create_task(processor.process_update(fake_update(-1), busy(i))) for i in range(10)]
    await asyncio.sleep(0.01)

    async def other():
        return "done"

    # 10 update đang xếp hàng ở chat -1 nhưng chat -2 vẫn có slot ngay
    assert await asyncio.wait_for(processor.process_update(fake_update(-2), other()), 1) is None
    assert started == [0]                      # trong chat -1 chỉ một update chạy tại một thời điểm
    release.set()
    await asyncio.gather(*backlog)
    assert started == list(range(10))


@pytest.mark.asyncio
async def test_global_concurrency_limit_is_respected():
    processor = PerChatUpdateProcessor(2)
    running, peak = 0, 0

    async def job():
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1

    await asyncio.gather(*(processor.process_update(fake_update(-i), job()) for i in range(1, 7)))
    assert peak == 2


@pytest.mark.asyncio
async def test_real_application_keeps_serving_other_chats_while_one_handler_is_slow():
    harness = await make_harness(concurrent=True)
    gate, finished = asyncio.Event(), []

    async def slow(update, context):
        await gate.wait()
        finished.append("slow")

    harness.app.add_handler(MessageHandler(filters.Regex("^slow$"), slow), group=99)
    await harness.app.start()
    try:
        def build(chat_id, text, update_id):
            message = {"message_id": update_id, "date": int(datetime.now().timestamp()), "text": text,
                       "chat": {"id": chat_id, "type": "supergroup", "title": "G"},
                       "from": {"id": 42, "is_bot": False, "first_name": "U"}}
            return Update.de_json({"update_id": update_id, "message": message}, harness.app.bot)

        await harness.app.update_queue.put(build(-2001, "slow", 1))
        await asyncio.sleep(0.05)
        await harness.app.update_queue.put(build(-2002, "xin chào", 2))
        await harness.app.update_queue.put(build(-2002, "xin chào 2", 3))
        await asyncio.sleep(0.2)
        assert finished == []                                # nhóm -2001 vẫn đang chờ
        assert harness.app.update_queue.empty()              # các update khác đã được lấy ra xử lý
        gate.set()
        await asyncio.sleep(0.1)
        assert finished == ["slow"]
    finally:
        gate.set()
        await harness.app.stop()
        await harness.app.shutdown()
