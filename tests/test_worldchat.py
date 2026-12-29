import pytest
from telegram.error import Forbidden

from tests.e2e_harness import OWNER_ID, make_harness


async def say(h, chat_id=-1001, user_id=42, title="Tông A", **message):
    message.setdefault("text", "xin chào")
    if "photo" in message:
        message.pop("text")
    await h.send(chat={"id": chat_id, "type": "supergroup", "title": title},
                 **{"from": {"id": user_id, "is_bot": False, "first_name": f"U{user_id}"}}, **message)


async def enable(h, *chat_ids):
    for chat_id in chat_ids:
        await h.command("/chatthegioi bat", user_id=OWNER_ID, chat_id=chat_id)
    h.telegram.calls.clear()


def relayed(h):
    return [(int(c["chat_id"]), c["text"]) for c in h.telegram.sent("sendMessage") if c["text"].startswith("✦")]


@pytest.mark.asyncio
async def test_messages_reach_other_enabled_groups_only():
    h = await make_harness()
    try:
        await enable(h, -1001, -1002, -1003)
        await say(h)
        assert sorted(relayed(h)) == [(-1003, "✦ U42「Tông A」\nxin chào"), (-1002, "✦ U42「Tông A」\nxin chào")]
        h.telegram.calls.clear()
        await say(h, chat_id=-1009)                                   # nhóm chưa bật
        assert not relayed(h)
        await h.command("/chatthegioi tat", user_id=OWNER_ID, chat_id=-1002)
        h.telegram.calls.clear()
        await say(h)
        assert [g for g, _ in relayed(h)] == [-1003]
        await h.command("/chatthegioi bat", user_id=42, chat_id=-1009)  # không phải chủ bot
        assert not h.mongo["group_settings"].find_one({"group_id": -1009, "world_chat": True})
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_links_unverified_members_and_flooding_are_not_relayed():
    h = await make_harness()
    try:
        await enable(h, -1001, -1002)
        await say(h, text="vào t.me/abc", entities=[{"type": "url", "offset": 4, "length": 8}])
        h.mongo["verification"].insert_one({"group_id": -1001, "user_id": 43, "verification_status": "pending"})
        await say(h, user_id=43)
        assert not relayed(h)
        for index in range(9):
            await say(h, user_id=44, text=f"tin {index}")
        assert len(relayed(h)) == 5
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_media_is_copied_topics_are_respected_and_dead_groups_drop_out():
    h = await make_harness()
    try:
        await enable(h, -1001, -1002)
        await say(h, photo=[{"file_id": "a", "file_unique_id": "a", "width": 1, "height": 1}], caption="ảnh nè")
        copied = h.telegram.sent("copyMessage")[0]
        assert int(copied["chat_id"]) == -1002 and copied["caption"] == "✦ U42「Tông A」\nảnh nè"
        h.telegram.calls.clear()
        await say(h, is_topic_message=True, message_thread_id=5)       # topic khác với kênh đã bật
        assert not relayed(h)
        h.telegram.reject = lambda name, params: Forbidden("kicked") if int(params.get("chat_id", 0)) == -1002 else None
        await say(h)
        assert h.mongo["group_settings"].find_one({"group_id": -1002})["world_chat"] is False
    finally:
        await h.app.shutdown()
