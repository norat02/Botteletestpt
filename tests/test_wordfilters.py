import datetime as dt

import pytest
from telegram import Update

from tests.e2e_harness import OWNER_ID, make_harness

MOD = 88


async def say(h, text, user_id=42, chat_id=-1001, **extra):
    await h.send(chat={"id": chat_id, "type": "supergroup", "title": "G"}, text=text,
                 **{"from": {"id": user_id, "is_bot": False, "first_name": f"U{user_id}"}}, **extra)


async def owner(h, text, **kw):
    await h.command(text, user_id=OWNER_ID, **kw)
    h.telegram.calls.clear()


def sent(h, chat_id=-1001):
    return [p["text"] for p in h.telegram.sent("sendMessage") if int(p["chat_id"]) == chat_id]


async def fresh(**kw):
    h = await make_harness(**kw)
    h.telegram.member_status[(-1001, 999)] = "administrator"
    return h


@pytest.mark.asyncio
async def test_banned_word_is_deleted_and_warned_then_kicked_at_the_limit():
    h = await fresh(warning_limit=2)
    try:
        await owner(h, "/tucam them Lừa Đảo")
        await say(h, "đây không phải lừa đảoo")                      # không nguyên từ: bỏ qua
        assert not h.telegram.sent("deleteMessage")
        await say(h, "kèo LỪA   ĐẢO nè")
        assert h.telegram.sent("deleteMessage") and "cảnh cáo 1/2" in sent(h)[-1]
        await say(h, "lừa đảo nữa", message_id=555)
        assert "đã kick" in sent(h)[-1] and h.telegram.sent("banChatMember")
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_edits_are_checked_and_staff_are_exempt_and_only_owner_manages():
    h = await fresh()
    try:
        await h.command("/tucam them xyz", user_id=42)
        assert not h.mongo["group_settings"].find_one({"group_id": -1001, "banned_words": "xyz"})
        await owner(h, "/tucam them xyz")
        h.mongo["group_settings"].update_one({"group_id": -1001}, {"$set": {"moderators": [MOD]}})
        h.app.bot_data["word_rules"].clear()
        h.telegram.member_status[(-1001, 77)] = "administrator"
        for user_id in (OWNER_ID, MOD, 77):
            await say(h, "xyz", user_id=user_id)
        assert not h.telegram.sent("deleteMessage")
        edited = {"message_id": 9, "date": int(dt.datetime.now().timestamp()), "edit_date": 1, "text": "xyz",
                  "chat": {"id": -1001, "type": "supergroup", "title": "G"},
                  "from": {"id": 42, "is_bot": False, "first_name": "U"}}
        await h.app.process_update(Update.de_json({"update_id": h._next_id(), "edited_message": edited}, h.app.bot))
        assert h.telegram.sent("deleteMessage")
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_world_chat_respects_both_groups_word_lists():
    h = await fresh()
    try:
        for chat_id in (-1001, -1002):
            await owner(h, "/chatthegioi bat", chat_id=chat_id)
        await owner(h, "/tucam them cấm1", chat_id=-1001)
        await owner(h, "/tucam them cấm2", chat_id=-1002)
        await say(h, "cấm1")                                          # nhóm gửi cấm
        await say(h, "cấm2")                                          # nhóm nhận cấm
        assert not sent(h, -1002)
        await say(h, "bình thường")
        assert sent(h, -1002)[-1].endswith("bình thường")
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_auto_reply_add_match_cooldown_and_delete():
    h = await fresh()
    try:
        await owner(h, "/traloi them Nội Quy | 1. Không spam\n2. Không quảng cáo")
        await owner(h, "/traloi them link", reply_to={"message_id": 3, "text": "t.me/nhom",
                                                       "from": {"id": 5, "is_bot": False, "first_name": "A"}})
        await say(h, "cho xin nội quy với")
        await say(h, "nội quy đâu")                                   # trong 10 giây: không đáp lại
        assert sent(h) == ["1. Không spam\n2. Không quảng cáo"]
        await say(h, "xin link")
        assert sent(h)[-1] == "t.me/nhom"
        await owner(h, "/traloi xoa nội quy")
        h.app.bot_data["reply_cooldown"].clear()
        await say(h, "nội quy")
        assert not sent(h)
    finally:
        await h.app.shutdown()
