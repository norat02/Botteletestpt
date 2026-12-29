import datetime as dt

import pytest

from services import rules, scheduler
from tests.e2e_harness import OWNER_ID, make_harness


async def fresh(rules_on=True):
    h = await make_harness()
    h.telegram.member_status[(-1001, 999)] = "administrator"
    if rules_on:
        await h.command("/noiquy dat 1. Không nói tục\n2. Không spam", user_id=OWNER_ID)
        h.telegram.calls.clear()
    return h


def private_to(h, user_id):
    return [c for c in h.telegram.sent("sendMessage")
            if c.get("ephemeral_message_parameters", {}).get("receiver_user_id") == user_id]


def pending(h):
    return h.mongo["verification"].find_one({"user_id": 42})


@pytest.mark.asyncio
async def test_newcomer_is_muted_until_agreeing_then_verification_starts():
    h = await fresh()
    try:
        await h.join(42)
        await h.chat_member("left", "member", user_id=42)             # tín hiệu vào nhóm thứ hai
        muted = h.telegram.sent("restrictChatMember")
        assert len(muted) == 1 and not muted[0]["permissions"]["can_send_messages"]
        [only_him] = private_to(h, 42)
        assert "Không nói tục" in only_him["text"] and "HƯỚNG DẪN" in only_him["text"]
        assert pending(h) is None                                     # chưa đồng ý: chưa tính xác minh

        await h.callback("noiquy:ok:42", user_id=77)                  # người khác bấm hộ
        assert h.mongo["rules_pending"].find_one({"user_id": 42})
        h.telegram.calls.clear()
        await h.callback("noiquy:ok:42", user_id=42)
        assert h.telegram.sent("restrictChatMember")[0]["permissions"]["can_send_messages"]
        assert pending(h)["verification_status"] == "pending" and h.telegram.sent("deleteMessage")
        assert not h.mongo["rules_pending"].find_one({})
        await h.photo(user_id=42)
        assert pending(h)["verification_status"] == "verified"
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_show_button_replies_privately_and_no_agreement_in_time_means_kick():
    h = await fresh()
    try:
        await h.join(42)
        await h.join(43)
        h.telegram.calls.clear()
        await h.callback("noiquy:show:42", user_id=42)
        assert private_to(h, 42)[0]["ephemeral_message_parameters"]["callback_query_id"]
        await h.callback("noiquy:ok:43", user_id=43)

        await rules.expire(h.app.bot, h.db)                            # chưa tới 8 giờ
        assert not h.telegram.sent("banChatMember")
        h.mongo["rules_pending"].update_many({}, {"$set": {"deadline": dt.datetime.now(dt.timezone.utc)}})
        await rules.expire(h.app.bot, h.db)
        assert [c["user_id"] for c in h.telegram.sent("banChatMember")] == [42]
        assert h.telegram.sent("unbanChatMember")                      # kick: vẫn vào lại được
        assert not h.mongo["rules_pending"].find_one({})
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_rules_kick_pauses_when_bot_lacks_kick_rights_and_resumes_when_restored():
    h = await fresh()
    try:
        await h.join(42)
        h.mongo["rules_pending"].update_many(
            {}, {"$set": {"deadline": dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)}}
        )
        h.telegram.member_status[(-1001, 999)] = "member"
        h.telegram.calls.clear()

        await rules.expire(h.app.bot, h.db, OWNER_ID)

        assert not h.telegram.sent("banChatMember")
        assert h.mongo["rules_pending"].find_one({"user_id": 42})["paused_rights"] is True
        owner_dms = [p for p in h.telegram.sent("sendMessage") if int(p["chat_id"]) == OWNER_ID]
        assert len(owner_dms) == 1 and "chưa kick được" in owner_dms[0]["text"]

        h.telegram.calls.clear()
        await rules.expire(h.app.bot, h.db, OWNER_ID)
        assert not [p for p in h.telegram.sent("sendMessage") if int(p["chat_id"]) == OWNER_ID]
        assert not h.telegram.sent("banChatMember")

        h.telegram.member_status[(-1001, 999)] = "administrator"
        await scheduler.resume_paused_kicks_if_allowed(h.app.bot, h.db)
        await rules.expire(h.app.bot, h.db, OWNER_ID)
        assert [c["user_id"] for c in h.telegram.sent("banChatMember")] == [42]
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_owner_cannot_enable_rules_gate_without_bot_admin_rights():
    h = await make_harness()
    try:
        h.telegram.member_status[(-1001, 999)] = "member"
        await h.command("/noiquy bat", user_id=OWNER_ID)
        reply = h.telegram.sent("sendMessage")[-1]["text"]
        assert "Chưa bật được nội quy" in reply and "quản trị viên" in reply
        assert not (await h.db.get_settings(-1001, {})).get("rules_gate")

        h.telegram.member_status[(-1001, 999)] = "administrator"
        h.telegram.admin_flags = {"can_restrict_members": False}
        await h.command("/noiquy bat", user_id=OWNER_ID)
        reply = h.telegram.sent("sendMessage")[-1]["text"]
        assert "Hạn chế thành viên" in reply
        assert not (await h.db.get_settings(-1001, {})).get("rules_gate")

        h.telegram.admin_flags = {}
        await h.command("/noiquy bat", user_id=OWNER_ID)
        assert (await h.db.get_settings(-1001, {})).get("rules_gate") is True
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_members_can_read_rules_and_gate_is_off_by_default():
    h = await fresh(rules_on=False)
    try:
        await h.command("/noiquy tat", user_id=42)                    # người thường không đổi được, chỉ xem
        assert "NỘI QUY" in private_to(h, 42)[0]["text"]
        await h.join(42)
        assert pending(h) and not h.mongo["rules_pending"].find_one({})
    finally:
        await h.app.shutdown()
