import logging
from datetime import datetime, timedelta, timezone

import pytest

from services import scheduler
from tests.e2e_harness import OWNER_ID, make_harness


@pytest.mark.asyncio
async def test_missing_kick_rights_pauses_kick_and_notifies_owner_once():
    h = await make_harness()
    try:
        h.telegram.member_status[(-1001, 999)] = "administrator"
        await h.join(42)
        h.mongo["verification"].update_one(
            {"user_id": 42}, {"$set": {"deadline": datetime.now(timezone.utc) - timedelta(minutes=1)}}
        )
        h.telegram.member_status[(-1001, 999)] = "member"
        h.telegram.calls.clear()
        settings = h.app.bot_data["settings"]

        record = await h.db.claim_expired("w", grace_seconds=0)
        await scheduler.process_claimed_expiration(h.app.bot, h.db, settings, record, "w")

        assert not h.telegram.sent("banChatMember")
        paused = h.mongo["verification"].find_one({"user_id": 42})
        assert paused["kick_status"] == "paused_rights"
        owner_dms = [p for p in h.telegram.sent("sendMessage") if int(p["chat_id"]) == OWNER_ID]
        assert len(owner_dms) == 1
        assert "chưa kick được" in owner_dms[0]["text"] and "tạm dừng" in owner_dms[0]["text"]

        h.telegram.calls.clear()
        await scheduler.resume_paused_kicks_if_allowed(h.app.bot, h.db)
        assert await h.db.claim_expired("w", grace_seconds=0) is None      # vẫn thiếu quyền: chưa thử lại
        await scheduler.resume_paused_kicks_if_allowed(h.app.bot, h.db)
        assert not [p for p in h.telegram.sent("sendMessage") if int(p["chat_id"]) == OWNER_ID]

        h.telegram.member_status[(-1001, 999)] = "administrator"
        await scheduler.resume_paused_kicks_if_allowed(h.app.bot, h.db)
        assert h.mongo["verification"].find_one({"user_id": 42})["kick_status"] == "retry"
        record = await h.db.claim_expired("w", grace_seconds=0)
        await scheduler.process_claimed_expiration(h.app.bot, h.db, settings, record, "w")
        assert h.telegram.sent("banChatMember")
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_verification_on_is_blocked_when_bot_lacks_rights_in_group():
    harness = await make_harness()
    try:
        harness.telegram.member_status[(-1001, 999)] = "member"
        await harness.command("/verification_off", user_id=OWNER_ID)
        await harness.command("/verification_on", user_id=OWNER_ID)
        settings = await harness.db.get_settings(-1001, {})
        assert settings["verification_enabled"] is False
        reply = harness.telegram.sent("sendMessage")[-1]["text"]
        assert "Chưa bật được xác minh" in reply and "quản trị viên" in reply
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_new_member_gets_verification_prompt_and_photo_verifies(caplog):
    caplog.set_level(logging.ERROR)
    harness = await make_harness()
    try:
        await harness.join()
        record = harness.mongo["verification"].find_one({"user_id": 42, "group_id": -1001})
        assert record and record["verification_status"] == "pending"
        prompts = harness.telegram.sent("sendMessage")
        assert prompts and "YÊU CẦU XÁC MINH" in prompts[0]["text"]
        assert prompts[0]["ephemeral_message_parameters"]["receiver_user_id"] == 42

        await harness.photo()
        record = harness.mongo["verification"].find_one({"user_id": 42, "group_id": -1001})
        assert record["verification_status"] == "verified"
        success = harness.telegram.sent("sendMessage")[-1]
        assert "đã xác minh thành công" in success["text"]
        assert success["ephemeral_message_parameters"]["receiver_user_id"] == 42
    finally:
        await harness.app.shutdown()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], [r.getMessage() for r in caplog.records]


# ---------------------------------------------------------------- các tình huống thực tế
from telegram.error import BadRequest  # noqa: E402


def prompts(harness):
    return [p for p in harness.telegram.sent("sendMessage") if "YÊU CẦU XÁC MINH" in p["text"]]


def record(harness, user_id=42):
    return harness.mongo["verification"].find_one({"user_id": user_id, "group_id": -1001})


async def fresh():
    return await make_harness()


@pytest.mark.asyncio
async def test_verification_prompt_is_only_visible_to_the_new_member():
    harness = await fresh()
    try:
        await harness.join()
        attempts = prompts(harness)
        assert len(attempts) == 1
        assert attempts[0]["ephemeral_message_parameters"]["receiver_user_id"] == 42
        assert int(attempts[0]["chat_id"]) == -1001
        assert "reply_parameters" not in attempts[0]
        assert record(harness)["verification_prompt_status"] == "sent"
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_member_joining_without_service_message_is_caught_by_chat_member_update():
    harness = await fresh()
    try:
        await harness.chat_member("left", "member")
        assert len(prompts(harness)) == 1 and record(harness)["verification_status"] == "pending"
        assert record(harness)["verification_prompt_status"] == "sent"
        await harness.photo()
        assert record(harness)["verification_status"] == "verified"
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("service_first", [True, False])
async def test_two_join_signals_for_one_join_prompt_only_once(service_first):
    harness = await fresh()
    try:
        if service_first:
            await harness.join()
            await harness.chat_member("left", "member")
        else:
            await harness.chat_member("left", "member")
            await harness.join()
        assert len(prompts(harness)) == 1
        assert record(harness)["join_message_id"] is not None  # id tin dịch vụ được ghi nhận
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_chat_member_updates_that_are_not_joins_are_ignored():
    harness = await fresh()
    try:
        await harness.chat_member("member", "administrator")   # thăng quản trị
        await harness.chat_member("member", "left")            # rời nhóm
        await harness.chat_member("member", "kicked")          # bị kick
        await harness.chat_member("member", "member")          # đổi gì đó khác
        assert not prompts(harness) and record(harness) is None
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_rejoining_while_pending_repeats_instructions_without_moving_the_deadline():
    harness = await fresh()
    try:
        await harness.join()
        first_deadline = record(harness)["deadline"]
        await harness.join()                      # vào lại bằng tin dịch vụ khác
        assert len(prompts(harness)) == 2
        assert record(harness)["deadline"] == first_deadline
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_redelivered_join_update_is_not_prompted_twice():
    harness = await fresh()
    try:
        user = {"id": 42, "is_bot": False, "first_name": "Tester"}
        for _ in range(2):  # Telegram/webhook giao lại cùng một tin (cùng message_id)
            await harness.send(message_id=777, new_chat_members=[user], **{"from": user})
        assert len(prompts(harness)) == 1
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_photo_sent_as_file_gets_one_hint_then_real_photo_still_verifies():
    harness = await fresh()
    try:
        await harness.join()
        await harness.document("image/png")
        hints = [p for p in harness.telegram.sent("sendMessage") if "không được tính" in p["text"]]
        assert len(hints) == 1
        assert hints[0]["ephemeral_message_parameters"]["receiver_user_id"] == 42
        await harness.document("image/png")                  # trong thời gian chờ: không nhắc lại
        assert len([p for p in harness.telegram.sent("sendMessage") if "không được tính" in p["text"]]) == 1
        assert record(harness)["verification_status"] == "pending"
        await harness.photo()
        assert record(harness)["verification_status"] == "verified"
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_no_hint_for_members_who_are_not_pending_or_for_other_documents():
    harness = await fresh()
    try:
        await harness.document("image/png", user_id=55)      # chưa từng vào danh sách chờ
        await harness.join()
        await harness.document("application/pdf")            # tài liệu bình thường
        assert not [p for p in harness.telegram.sent("sendMessage") if "không được tính" in p["text"]]
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_disabled_group_does_not_prompt_and_diagnosis_explains_why():
    harness = await fresh()
    try:
        harness.mongo["group_settings"].insert_one({"group_id": -1001, "verification_enabled": False})
        await harness.join()
        assert not prompts(harness) and record(harness) is None
    finally:
        await harness.app.shutdown()


def group_reminders(harness):
    return [p for p in harness.telegram.sent("sendMessage")
            if int(p["chat_id"]) == -1001 and "verif:show:42" in str(p.get("reply_markup", ""))]


@pytest.mark.asyncio
async def test_new_member_also_gets_short_group_reminder_with_reopen_button():
    harness = await fresh()
    try:
        await harness.join()
        reminders = group_reminders(harness)
        assert len(reminders) == 1
        assert "verif:show:42" in str(reminders[0].get("reply_markup", ""))
        assert "ephemeral_message_parameters" not in reminders[0]
        assert record(harness)["prompt_message_id"] is not None
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_reopen_button_only_works_for_that_member_and_resends_only_to_them():
    harness = await fresh()
    try:
        await harness.join()
        harness.telegram.calls.clear()
        await harness.callback("verif:show:42", user_id=77)
        assert not harness.telegram.sent("sendMessage")
        assert "người khác" in harness.telegram.sent("answerCallbackQuery")[-1]["text"]

        harness.telegram.calls.clear()
        await harness.callback("verif:show:42", user_id=42)
        [resent] = harness.telegram.sent("sendMessage")
        assert resent["ephemeral_message_parameters"]["receiver_user_id"] == 42
        assert resent["ephemeral_message_parameters"]["callback_query_id"]
        assert "YÊU CẦU XÁC MINH" in resent["text"]
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_reopen_button_after_verification_is_refused():
    harness = await fresh()
    try:
        await harness.join()
        reminder_id = record(harness)["prompt_message_id"]
        await harness.photo()
        deleted = [int(d["message_id"]) for d in harness.telegram.sent("deleteMessage")]
        assert reminder_id in deleted
        harness.telegram.calls.clear()
        await harness.callback("verif:show:42", user_id=42)
        assert not harness.telegram.sent("sendMessage")
        assert "không còn yêu cầu" in harness.telegram.sent("answerCallbackQuery")[-1]["text"]
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_group_reminder_is_still_sent_when_private_prompt_fails():
    from telegram.error import BadRequest

    harness = await fresh()

    def reject_ephemeral(name, params):
        if name == "sendMessage" and "ephemeral_message_parameters" in params:
            return BadRequest("ephemeral messages not supported here")
        return None

    try:
        harness.telegram.reject = reject_ephemeral
        await harness.join()
        assert group_reminders(harness)
        assert record(harness)["prompt_message_id"] is not None
        assert record(harness)["verification_prompt_status"] == "pending"  # không đánh dấu đã gửi
    finally:
        await harness.app.shutdown()


def last_edit_text(harness):
    return harness.telegram.sent("editMessageText")[-1]["text"]


@pytest.mark.asyncio
async def test_diagnosis_flags_privacy_mode_and_missing_admin_rights():
    harness = await fresh()
    try:
        harness.telegram.member_status[(-1001, 999)] = "member"
        await harness.callback("verif:diag")
        text = last_edit_text(harness)
        assert "Bot là quản trị viên: KHÔNG" in text
        assert "Thấy ảnh/video của thành viên: KHÔNG" in text
        assert "Group Privacy" in text
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_diagnosis_is_clean_for_a_properly_configured_bot():
    harness = await fresh()
    try:
        harness.telegram.member_status[(-1001, 999)] = "administrator"
        await harness.callback("verif:diag")
        text = last_edit_text(harness)
        assert "Thấy ảnh/video của thành viên: có" in text
        assert "Không phát hiện vấn đề cấu hình." in text
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_diagnosis_reports_missing_ban_right_and_disabled_verification():
    harness = await fresh()
    try:
        harness.telegram.member_status[(-1001, 999)] = "administrator"
        harness.telegram.admin_flags = {"can_restrict_members": False}
        harness.mongo["group_settings"].insert_one({"group_id": -1001, "verification_enabled": False})
        await harness.callback("verif:diag")
        text = last_edit_text(harness)
        assert "Xác minh đang TẮT" in text and "Thiếu quyền cấm thành viên" in text
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_diagnosis_button_is_owner_only():
    harness = await fresh()
    try:
        await harness.callback("verif:diag", user_id=42)
        assert not harness.telegram.sent("editMessageText")
    finally:
        await harness.app.shutdown()
