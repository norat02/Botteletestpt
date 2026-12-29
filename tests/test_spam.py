import datetime as dt

import pytest

from tests.e2e_harness import OWNER_ID, make_harness


async def fresh():
    h = await make_harness()
    for chat_id in (-1001, -1002):
        h.telegram.member_status[(chat_id, 999)] = "administrator"
    h.mongo["groups"].insert_many([{"group_id": -1001}, {"group_id": -1002}])
    return h


async def say(h, text="mua hàng đi", user_id=42, chat_id=-1001, **extra):
    await h.send(chat={"id": chat_id, "type": "supergroup", "title": "G"}, text=text,
                 **{"from": {"id": user_id, "is_bot": False, "first_name": "A"}}, **extra)


async def burst(h, **kw):
    """Một đợt spam mới, sau khi đợt trước đã hết thời gian ân hạn."""
    h.app.bot_data.get("spam_ignore", {}).clear()
    for _ in range(4):
        await say(h, **kw)


def mutes(h):
    return [c for c in h.telegram.sent("restrictChatMember")]


def hours(call):
    until = call["until_date"]
    until = until.timestamp() if hasattr(until, "timestamp") else until
    return round((until - dt.datetime.now(dt.timezone.utc).timestamp()) / 3600)


def relayed(h):
    return [c for c in h.telegram.sent("sendMessage") if c["text"].startswith("✦")]


@pytest.mark.asyncio
async def test_three_strikes_escalate_to_permanent_global_ban():
    h = await fresh()
    try:
        await burst(h)
        assert [hours(c) for c in mutes(h)] == [1] and not h.telegram.sent("banChatMember")
        await burst(h)
        assert hours(mutes(h)[-1]) == 48
        record = h.mongo["spam_strikes"].find_one({"user_id": 42})
        assert round((record["world_blocked_until"] - dt.datetime.now(dt.timezone.utc)).total_seconds() / 86400) == 3
        await burst(h)
        assert sorted(int(c["chat_id"]) for c in h.telegram.sent("banChatMember")) == [-1002, -1001]
        assert h.mongo["global_bans"].find_one({"user_id": 42})
        assert any("/ungban 42" in c["text"] for c in h.telegram.sent("sendMessage"))

        h.telegram.calls.clear()                                   # bị cấm thì lệnh nào cũng im lặng
        await h.command("/help", chat_type="private", chat_id=42)
        assert not h.telegram.sent("sendMessage")
        await h.command("/ungban 42", user_id=OWNER_ID, chat_type="private", chat_id=OWNER_ID)
        assert not h.mongo["global_bans"].find_one({}) and not h.mongo["spam_strikes"].find_one({})
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_media_different_texts_and_staff_are_not_spam():
    h = await fresh()
    try:
        for index in range(12):
            await h.photo(user_id=42)
            await say(h, text=f"tin số {index}")
        h.telegram.member_status[(-1001, 77)] = "administrator"
        await burst(h, user_id=77)
        await burst(h, user_id=OWNER_ID)
        assert not mutes(h) and not h.mongo["spam_strikes"].find_one({})
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_one_long_burst_is_one_strike_and_blocks_world_chat_but_not_photos_of_others():
    h = await fresh()
    try:
        for chat_id in (-1001, -1002):
            await h.command("/chatthegioi bat", user_id=OWNER_ID, chat_id=chat_id)
        h.telegram.calls.clear()
        for _ in range(20):
            await say(h)
        assert h.mongo["spam_strikes"].find_one({"user_id": 42})["count"] == 1
        assert len(relayed(h)) == 3                                # 3 tin đầu đi, từ tin thứ 4 bị chặn
        h.app.bot_data["spam_ignore"].clear()
        h.telegram.calls.clear()
        await say(h, text="nói gì đó khác")
        assert not relayed(h)                                      # đang bị khóa chat thế giới
        for _ in range(8):                                         # người khác gửi nhiều ảnh: đi hết
            await h.photo(user_id=50)
        assert len(h.telegram.sent("copyMessage")) == 8
    finally:
        await h.app.shutdown()
