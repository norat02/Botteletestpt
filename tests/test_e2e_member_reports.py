import json
from datetime import datetime, timedelta, timezone

import pytest
from telegram.error import BadRequest

from tests.e2e_harness import OWNER_ID, make_harness

MOD_ID = 88
TARGET = {"id": 66, "is_bot": False, "first_name": "Spammer", "username": "spammer"}
REPLY = {"message_id": 321, "from": TARGET, "text": "mua hàng giá rẻ http://spam"}


async def fresh(**settings):
    harness = await make_harness(**settings)
    harness.telegram.member_status[(-1001, 999)] = "administrator"  # bot là admin đủ quyền
    return harness


def cards(harness, chat_id=OWNER_ID):
    return [p for p in harness.telegram.sent("sendMessage")
            if int(p["chat_id"]) == chat_id and "TỐ CÁO MỚI" in p["text"]]


def group_replies(harness):
    return [p for p in harness.telegram.sent("sendMessage") if int(p["chat_id"]) == -1001]


def buttons(card):
    markup = card["reply_markup"]
    markup = json.loads(markup) if isinstance(markup, (str, bytes)) else markup
    return [b.get("callback_data") for row in markup["inline_keyboard"] for b in row if b.get("callback_data")]


def only_report(harness):
    return harness.mongo["member_reports"].find_one({})


async def report_and_get_id(harness):
    await harness.command("/tocao quảng cáo lừa đảo", reply_to=REPLY)
    return str(only_report(harness)["_id"])


@pytest.mark.asyncio
async def test_member_report_creates_record_notifies_owner_and_cleans_up_command():
    harness = await fresh()
    try:
        await harness.command("/tocao quảng cáo lừa đảo", reply_to=REPLY)
        report = only_report(harness)
        assert report["status"] == "open" and report["target_id"] == 66 and report["reporter_id"] == 42
        plain = await harness.db.get_member_report(report["_id"])
        assert report["reason"].startswith("v1:") and "quảng cáo" not in report["reason"]
        assert plain["reason"] == "quảng cáo lừa đảo" and "spam" in plain["snippet"]
        assert report["message_link"].startswith("https://t.me/c/") and report["message_link"].endswith("/321")
        assert len(cards(harness)) == 1
        card = cards(harness)[0]
        assert "Spammer" in card["text"] and "quảng cáo lừa đảo" in card["text"] and "ID 42" in card["text"]
        assert any(b.startswith("tocao:warn:") for b in buttons(card))
        assert any(b.startswith("tocao_cf:ban:") for b in buttons(card))   # ban/kick cần xác nhận
        assert "Đã gửi tố cáo" in group_replies(harness)[-1]["text"]
        assert any(p["message_id"] == 900 for p in harness.telegram.sent("deleteMessage"))
        assert report["notified"][0]["chat_id"] == OWNER_ID
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_moderators_of_that_group_also_get_the_card_but_strangers_do_not():
    harness = await fresh()
    try:
        harness.mongo["group_settings"].update_one({"group_id": -1001}, {"$set": {"moderators": [MOD_ID]}}, upsert=True)
        await harness.command("/tocao spam", reply_to=REPLY)
        assert len(cards(harness, OWNER_ID)) == 1 and len(cards(harness, MOD_ID)) == 1
        assert not cards(harness, 42)
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["no_reply", "self", "bot", "admin", "private"])
async def test_invalid_reports_are_refused_without_storing_anything(scenario):
    harness = await fresh()
    try:
        reply = REPLY
        kwargs = {}
        if scenario == "no_reply":
            reply = None
        elif scenario == "self":
            reply = {**REPLY, "from": {"id": 42, "is_bot": False, "first_name": "Reporter"}}
        elif scenario == "bot":
            reply = {**REPLY, "from": {"id": 77, "is_bot": True, "first_name": "AnotherBot"}}
        elif scenario == "admin":
            harness.telegram.member_status[(-1001, 66)] = "administrator"
        elif scenario == "private":
            kwargs = {"chat_type": "private", "chat_id": 42}
        await harness.command("/tocao x", reply_to=reply, **kwargs)
        assert only_report(harness) is None and not cards(harness)
        assert harness.telegram.sent("sendMessage")  # có phản hồi giải thích
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_duplicate_cooldown_and_daily_limit_protect_against_abuse():
    harness = await fresh()
    try:
        await harness.command("/tocao spam", reply_to=REPLY)
        await harness.command("/tocao spam", reply_to=REPLY)                      # trùng tin
        assert harness.mongo["member_reports"].count_documents({}) == 1
        await harness.command("/tocao lại", reply_to={**REPLY, "message_id": 322})  # trong 60s
        assert harness.mongo["member_reports"].count_documents({}) == 1
        assert "chờ" in group_replies(harness)[-1]["text"]

        # lùi các tố cáo cũ ra ngoài cửa sổ 60s và lấp đầy hạn mức ngày
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        harness.mongo["member_reports"].update_many({}, {"$set": {"created_at": old}})
        for index in range(9):
            harness.mongo["member_reports"].insert_one({
                "group_id": -1001, "reporter_id": 42, "target_message_id": 5000 + index, "target_id": 66,
                "status": "open", "created_at": old})
        await harness.command("/tocao thêm", reply_to={**REPLY, "message_id": 400})
        assert "hết 10 lượt" in group_replies(harness)[-1]["text"]
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_undeliverable_report_is_still_saved_and_reporter_is_told():
    harness = await fresh()
    try:
        harness.telegram.reject = lambda name, params: (
            BadRequest("Chat not found") if name == "sendMessage" and int(params["chat_id"]) == OWNER_ID else None)
        await harness.command("/tocao spam", reply_to=REPLY)
        assert only_report(harness)["status"] == "open"
        assert "chưa gửi được" in group_replies(harness)[-1]["text"]
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_warn_button_warns_resolves_and_cannot_be_pressed_twice():
    harness = await fresh()
    try:
        report_id = await report_and_get_id(harness)
        await harness.callback(f"tocao:warn:{report_id}", chat_type="private", chat_id=OWNER_ID)
        assert harness.mongo["warnings"].find_one({"group_id": -1001, "user_id": 66})["warning_count"] == 1
        report = await harness.db.get_member_report(only_report(harness)["_id"])
        assert report["status"] == "resolved" and report["action"] == "warn" and "1/3" in report["result"]
        edited = harness.telegram.sent("editMessageText")[-1]
        assert "ĐÃ XỬ LÝ" in edited["text"] and "reply_markup" not in edited   # bỏ nút

        before = len(harness.telegram.calls)
        await harness.callback(f"tocao:warn:{report_id}", chat_type="private", chat_id=OWNER_ID)
        assert harness.mongo["warnings"].find_one({"user_id": 66})["warning_count"] == 1
        assert not [c for c in harness.telegram.calls[before:] if c[0] in {"banChatMember", "restrictChatMember"}]
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_warning_at_the_limit_kicks_the_member():
    harness = await fresh(warning_limit=1)
    try:
        report_id = await report_and_get_id(harness)
        await harness.callback(f"tocao:warn:{report_id}", chat_type="private", chat_id=OWNER_ID)
        names = [c[0] for c in harness.telegram.calls]
        assert "banChatMember" in names and "unbanChatMember" in names   # kick = ban rồi unban
        report = await harness.db.get_member_report(only_report(harness)["_id"])
        assert "kick" in report["result"]
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_kick_and_ban_ask_for_confirmation_first():
    harness = await fresh()
    try:
        report_id = await report_and_get_id(harness)
        await harness.callback(f"tocao_cf:ban:{report_id}", chat_type="private", chat_id=OWNER_ID)
        prompt = harness.telegram.sent("editMessageText")[-1]
        assert "Xác nhận ban" in prompt["text"] and f"tocao:ban:{report_id}" in json.dumps(prompt)
        assert only_report(harness)["status"] == "open"
        assert not harness.telegram.sent("banChatMember")

        await harness.callback(f"tocao:back:{report_id}", chat_type="private", chat_id=OWNER_ID)
        assert "TỐ CÁO MỚI" in harness.telegram.sent("editMessageText")[-1]["text"]

        await harness.callback(f"tocao:ban:{report_id}", chat_type="private", chat_id=OWNER_ID)
        assert harness.telegram.sent("banChatMember")[0]["user_id"] == 66
        report = await harness.db.get_member_report(only_report(harness)["_id"])
        assert report["result"] == "đã ban"
        assert harness.mongo["moderation_logs"].find_one({"action": "ban", "target_user_id": 66})
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_mute_delete_and_skip_actions():
    harness = await fresh()
    try:
        for action, expected_call in (("mute", "restrictChatMember"), ("del", "deleteMessage"), ("skip", None)):
            harness.mongo["member_reports"].delete_many({})
            harness.telegram.calls.clear()
            report_id = await report_and_get_id(harness)
            harness.telegram.calls.clear()
            await harness.callback(f"tocao:{action}:{report_id}", chat_type="private", chat_id=OWNER_ID)
            assert only_report(harness)["status"] == "resolved", action
            names = [c[0] for c in harness.telegram.calls]
            if expected_call:
                assert expected_call in names, action
            else:
                assert not {"restrictChatMember", "deleteMessage", "banChatMember"} & set(names)
        # lần "del" cuối cùng xóa đúng tin bị tố cáo trong đúng nhóm
        # (chạy lại riêng để đọc tham số)
        harness.mongo["member_reports"].delete_many({})
        report_id = await report_and_get_id(harness)
        harness.telegram.calls.clear()
        await harness.callback(f"tocao:del:{report_id}", chat_type="private", chat_id=OWNER_ID)
        deleted = harness.telegram.sent("deleteMessage")[0]
        assert deleted["chat_id"] == -1001 and deleted["message_id"] == 321
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_failed_action_keeps_report_open_and_explains():
    harness = await fresh()
    try:
        report_id = await report_and_get_id(harness)
        harness.telegram.member_status[(-1001, 999)] = "member"       # bot mất quyền admin
        await harness.callback(f"tocao:mute:{report_id}", chat_type="private", chat_id=OWNER_ID)
        assert only_report(harness)["status"] == "open"
        assert not harness.telegram.sent("restrictChatMember")
        assert not harness.telegram.sent("editMessageText")
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_target_promoted_to_admin_after_report_cannot_be_punished():
    harness = await fresh()
    try:
        report_id = await report_and_get_id(harness)
        harness.telegram.member_status[(-1001, 66)] = "administrator"
        await harness.callback(f"tocao:warn:{report_id}", chat_type="private", chat_id=OWNER_ID)
        assert only_report(harness)["status"] == "open"
        assert harness.mongo["warnings"].find_one({"user_id": 66}) is None
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_only_owner_or_that_groups_moderators_may_press_buttons():
    harness = await fresh()
    try:
        report_id = await report_and_get_id(harness)
        await harness.callback(f"tocao:warn:{report_id}", user_id=42, chat_type="private", chat_id=42)
        await harness.callback(f"tocao:warn:{report_id}", user_id=MOD_ID, chat_type="private", chat_id=MOD_ID)
        assert only_report(harness)["status"] == "open"          # moderator của nhóm khác không có quyền

        harness.mongo["group_settings"].update_one({"group_id": -1001}, {"$set": {"moderators": [MOD_ID]}}, upsert=True)
        await harness.callback(f"tocao:warn:{report_id}", user_id=MOD_ID, chat_type="private", chat_id=MOD_ID)
        report = only_report(harness)
        assert report["status"] == "resolved" and report["handler_id"] == MOD_ID
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_resolving_updates_every_copy_of_the_card():
    harness = await fresh()
    try:
        harness.mongo["group_settings"].update_one({"group_id": -1001}, {"$set": {"moderators": [MOD_ID]}}, upsert=True)
        report_id = await report_and_get_id(harness)
        harness.telegram.calls.clear()
        await harness.callback(f"tocao:skip:{report_id}", chat_type="private", chat_id=OWNER_ID)
        edited_chats = {int(p["chat_id"]) for p in harness.telegram.sent("editMessageText")}
        assert edited_chats == {OWNER_ID, MOD_ID}
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_open_reports_can_be_resent_with_tocao_list():
    harness = await fresh()
    try:
        await harness.command("/tocao spam", reply_to=REPLY)
        harness.telegram.calls.clear()
        await harness.command("/tocao_list", user_id=OWNER_ID, chat_type="private", chat_id=OWNER_ID)
        assert len(cards(harness)) == 1
        await harness.command("/tocao_list", user_id=42, chat_type="private", chat_id=42)   # người lạ bị chặn
        assert len(cards(harness)) == 1
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_repeat_offender_count_is_shown_to_admins():
    harness = await fresh()
    try:
        await harness.command("/tocao spam", reply_to=REPLY)
        harness.mongo["member_reports"].update_many({}, {"$set": {"created_at": datetime.now(timezone.utc) - timedelta(hours=1)}})
        await harness.command("/tocao lại", user_id=43, reply_to={**REPLY, "message_id": 330})
        assert "đã bị tố cáo 2 lần" in cards(harness)[-1]["text"]
    finally:
        await harness.app.shutdown()


def test_message_links_for_real_supergroup_ids_and_public_usernames():
    from types import SimpleNamespace
    from handlers.member_reports import _message_link

    assert _message_link(SimpleNamespace(id=-1005952539651, username=None), 321) == "https://t.me/c/5952539651/321"
    assert _message_link(SimpleNamespace(id=-1005952539651, username="nhomvui"), 321) == "https://t.me/nhomvui/321"
    assert _message_link(SimpleNamespace(id=-4567, username=None), 321) is None   # nhóm thường không có link


@pytest.mark.asyncio
async def test_report_count_appears_in_automatic_reports_and_duplicate_is_blocked_by_index():
    from tests.mongo_adapter import make_service
    service, mongo = make_service("tocao_counts")
    mongo["member_reports"].create_index(
        [("group_id", 1), ("reporter_id", 1), ("target_message_id", 1)], unique=True)
    kwargs = dict(group_id=-1, group_name="G", reporter_id=1, reporter_name="R", target_id=2, target_name="T",
                  target_message_id=9, reason="x", snippet="y", message_link=None)

    first, created = await service.create_member_report(**kwargs)
    again, created_again = await service.create_member_report(**kwargs)
    assert created and not created_again and again["_id"] == first["_id"]

    now = datetime.now(timezone.utc)
    counts = await service.report_counts(now - timedelta(hours=1), now + timedelta(hours=1))
    assert counts[-1]["reported"] == 1
    assert await service.count_reports_about(-1, 2) == 1

    claimed = await service.claim_member_report(first["_id"], 7, "Owner")
    assert claimed["status"] == "handling"
    assert await service.claim_member_report(first["_id"], 8, "Other") is None      # đã có người nhận
    await service.release_member_report(first["_id"])
    assert (await service.claim_member_report(first["_id"], 8, "Other"))["handler_id"] == 8
