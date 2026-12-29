import json
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from telegram.error import BadRequest, Forbidden

from services.raid import process_raid_expirations
from tests.e2e_harness import OWNER_ID, make_harness

GROUP = -1001
UTC = timezone.utc


@pytest_asyncio.fixture
async def harness():
    h = await make_harness(antiraid_threshold=3, antiraid_window_seconds=60,
                           antiraid_lockdown_minutes=30, antiraid_verification_minutes=20)
    h.telegram.member_status[(GROUP, 999)] = "administrator"
    yield h
    await h.app.shutdown()


def prompts(h, chat=GROUP):
    return [p for p in h.telegram.sent("sendMessage")
            if int(p["chat_id"]) == chat and "YÊU CẦU XÁC MINH" in p["text"]]


def owner_dms(h, needle):
    return [p for p in h.telegram.sent("sendMessage") if int(p["chat_id"]) == OWNER_ID and needle in p["text"]]


def restricts(h, user_id=None):
    calls = h.telegram.sent("restrictChatMember")
    return [c for c in calls if user_id is None or int(c["user_id"]) == user_id]


def record(h, user_id, group=GROUP):
    return h.mongo["verification"].find_one({"user_id": user_id, "group_id": group})


def raid(h, group=GROUP):
    return h.mongo["raid_state"].find_one({"group_id": group})


def button_data(message):
    markup = message["reply_markup"]
    markup = json.loads(markup) if isinstance(markup, (str, bytes)) else markup
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row if "callback_data" in b]


async def joins(h, *user_ids, chat_id=GROUP, **fields):
    for user_id in user_ids:
        await h.join(user_id, f"Thành viên {user_id}", chat_id=chat_id, **fields)


# ===================================================================== chống raid
@pytest.mark.asyncio
async def test_raid_is_detected_at_the_threshold_and_protects_new_and_recent_members(harness):
    await joins(harness, 101, 102)
    assert not raid(harness) or not raid(harness)["active"]
    assert "24 giờ" in prompts(harness)[0]["text"] and not restricts(harness)

    await joins(harness, 103)                                   # người thứ 3 chạm ngưỡng
    state = raid(harness)
    assert state["active"] and state["source"] == "auto" and state["trigger_count"] == 3
    announce = [p for p in harness.telegram.sent("sendMessage") if "chế độ bảo vệ" in p["text"] and "20 phút" in p["text"]]
    assert announce and int(announce[0]["chat_id"]) == GROUP

    alert = owner_dms(harness, "CẢNH BÁO RAID")[0]
    assert f"raid:end:{GROUP}" in button_data(alert) and f"raid:purge:{GROUP}" in button_data(alert)

    for user_id in (101, 102):                                  # người vào trước đó bị áp dụng hồi tố
        row = record(harness, user_id)
        assert row["raid_id"] == state["raid_id"] and row["security_restricted"] is True
        assert row["deadline"].replace(tzinfo=UTC) - datetime.now(UTC) < timedelta(minutes=21)
    media_only = restricts(harness, 101)[0]["permissions"]
    assert media_only["can_send_photos"] and media_only["can_send_videos"] and not media_only["can_send_messages"]

    third = record(harness, 103)
    assert third["raid_id"] == state["raid_id"] and third["security_restricted"] is True
    assert restricts(harness, 103)
    assert "20 phút" in prompts(harness)[-1]["text"] and "chống raid" in prompts(harness)[-1]["text"]


@pytest.mark.asyncio
async def test_joiners_during_the_raid_are_protected_but_only_one_alert_is_sent(harness):
    await joins(harness, 101, 102, 103, 104, 105)
    assert len(owner_dms(harness, "CẢNH BÁO RAID")) == 1
    for user_id in (104, 105):
        assert record(harness, user_id)["security_restricted"] is True
        assert "20 phút" in [p for p in prompts(harness) if f"user?id={user_id}" in p["text"]][0]["text"]
    assert len([p for p in harness.telegram.sent("sendMessage") if "Phát hiện nhiều người" in p["text"]]) == 1


@pytest.mark.asyncio
async def test_verifying_during_a_raid_gives_chat_permissions_back(harness):
    await joins(harness, 101, 102, 103)
    harness.telegram.calls.clear()
    await harness.photo(user_id=102)
    assert record(harness, 102)["verification_status"] == "verified"
    lifted = restricts(harness, 102)[0]["permissions"]
    assert lifted["can_send_messages"] is True                  # quyền mặc định của nhóm được trả lại
    assert any("đã xác minh thành công" in p["text"] for p in harness.telegram.sent("sendMessage"))


@pytest.mark.asyncio
async def test_normal_verification_does_not_touch_permissions(harness):
    await harness.join(201, "Người thường")
    await harness.photo(user_id=201)
    assert record(harness, 201)["verification_status"] == "verified" and not restricts(harness)


@pytest.mark.asyncio
async def test_lifting_never_breaks_the_success_flow_even_if_telegram_refuses(harness):
    await joins(harness, 101, 102, 103)
    harness.telegram.reject = lambda name, params: Forbidden("not enough rights") if name == "restrictChatMember" else None
    await harness.photo(user_id=101)
    assert record(harness, 101)["verification_status"] == "verified"
    assert any("đã xác minh thành công" in p["text"] for p in harness.telegram.sent("sendMessage"))


@pytest.mark.asyncio
async def test_failed_restriction_is_not_remembered_as_restricted(harness):
    harness.telegram.reject = lambda name, params: Forbidden("not enough rights") if name == "restrictChatMember" else None
    await joins(harness, 101, 102, 103)
    assert raid(harness)["active"]                              # vẫn phát hiện và cảnh báo dù không hạn chế được
    assert record(harness, 103)["security_restricted"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["group_setting", "env"])
async def test_raid_detection_can_be_disabled(how):
    h = await make_harness(antiraid_threshold=3, antiraid_enabled=(how != "env"))
    try:
        if how == "group_setting":
            h.mongo["group_settings"].update_one({"group_id": GROUP}, {"$set": {"raid_enabled": False}}, upsert=True)
        await joins(h, 101, 102, 103, 104, 105)
        assert not raid(h) or not raid(h)["active"]
        assert not owner_dms(h, "CẢNH BÁO RAID")
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_group_threshold_override_beats_the_default(harness):
    harness.mongo["group_settings"].update_one({"group_id": GROUP}, {"$set": {"raid_threshold": 5}}, upsert=True)
    await joins(harness, 101, 102, 103, 104)
    assert not raid(harness) or not raid(harness)["active"]
    await joins(harness, 105)
    assert raid(harness)["active"]


@pytest.mark.asyncio
async def test_one_join_reported_twice_counts_once(harness):
    harness.mongo["group_settings"].update_one({"group_id": GROUP}, {"$set": {"raid_threshold": 2}}, upsert=True)
    await harness.join(101)
    await harness.chat_member("left", "member", user_id=101)     # cùng một người, đường báo thứ hai
    assert not raid(harness) or not raid(harness)["active"]
    await harness.join(102)
    assert raid(harness)["active"]


@pytest.mark.asyncio
async def test_whitelisted_members_are_trusted_and_not_counted(harness):
    for uid in (101, 102, 103):
        harness.mongo["whitelist"].insert_one({"group_id": GROUP, "user_id": uid, "reason": "tin cậy"})
    await joins(harness, 101, 102, 103, 104)
    assert not raid(harness) or not raid(harness)["active"]
    assert not prompts(harness)[0:0] and record(harness, 101) is None


@pytest.mark.asyncio
async def test_raid_forces_verification_even_when_the_group_turned_it_off(harness):
    harness.mongo["group_settings"].update_one({"group_id": GROUP}, {"$set": {"verification_enabled": False}}, upsert=True)
    await joins(harness, 101, 102)
    assert not prompts(harness)                                  # chưa raid: tôn trọng cài đặt của nhóm
    await joins(harness, 103, 104)
    assert len(prompts(harness)) == 2                            # đang raid: bắt buộc xác minh
    assert record(harness, 104)["security_restricted"] is True


@pytest.mark.asyncio
async def test_raid_ends_by_itself_with_a_summary_and_only_once(harness):
    await joins(harness, 101, 102, 103)
    await harness.photo(user_id=101)
    harness.mongo["raid_state"].update_one({"group_id": GROUP}, {"$set": {"until": datetime.now(UTC) - timedelta(seconds=1)}})
    harness.telegram.calls.clear()

    await process_raid_expirations(harness.app.bot, harness.db, harness.app.bot_data["settings"])
    await process_raid_expirations(harness.app.bot, harness.db, harness.app.bot_data["settings"])

    assert raid(harness)["active"] is False and raid(harness)["end_reason"] == "hết thời gian"
    summary = owner_dms(harness, "Kết thúc chế độ bảo vệ")
    assert len(summary) == 1
    assert "3 người vào, 1 đã xác minh, 2 còn chờ" in summary[0]["text"]
    assert f"raid:purge:{GROUP}" in button_data(summary[0])
    assert len([p for p in harness.telegram.sent("sendMessage") if "Đã kết thúc chế độ bảo vệ" in p["text"]]) == 1


@pytest.mark.asyncio
async def test_a_new_raid_can_start_after_the_previous_one_ended(harness):
    await joins(harness, 101, 102, 103)
    first = raid(harness)["raid_id"]
    await harness.callback(f"raid:end:{GROUP}", chat_type="private", chat_id=OWNER_ID)
    assert raid(harness)["active"] is False
    await joins(harness, 111, 112, 113)
    assert raid(harness)["active"] and raid(harness)["raid_id"] != first


@pytest.mark.asyncio
async def test_purge_bans_only_unverified_members_of_that_raid(harness):
    harness.mongo["verification"].insert_one({"group_id": GROUP, "user_id": 900, "verification_status": "pending"})
    await joins(harness, 101, 102, 103)
    await harness.photo(user_id=101)                              # đã xác minh: được giữ lại
    harness.telegram.calls.clear()

    await harness.callback(f"raid:purge:{GROUP}", chat_type="private", chat_id=OWNER_ID)
    assert "Ban 2 người" in harness.telegram.sent("editMessageText")[-1]["text"]
    assert not harness.telegram.sent("banChatMember")             # chưa xác nhận thì chưa ban

    await harness.callback(f"raid:purge_yes:{GROUP}", chat_type="private", chat_id=OWNER_ID)
    banned = sorted(int(c["user_id"]) for c in harness.telegram.sent("banChatMember"))
    assert banned == [102, 103]
    assert "Đã ban 2/2" in harness.telegram.sent("editMessageText")[-1]["text"]
    assert harness.mongo["moderation_logs"].find_one({"action": "raid_purge", "target_user_id": 102})
    assert record(harness, 101) is not None and record(harness, 900) is not None


@pytest.mark.asyncio
async def test_purge_refuses_when_the_bot_cannot_ban_or_no_raid_was_recorded(harness):
    await harness.callback(f"raid:purge:{GROUP}", chat_type="private", chat_id=OWNER_ID)
    assert not harness.telegram.sent("editMessageText")           # chưa có raid: chỉ báo bằng alert
    await joins(harness, 101, 102, 103)
    harness.telegram.member_status[(GROUP, 999)] = "member"
    await harness.callback(f"raid:purge_yes:{GROUP}", chat_type="private", chat_id=OWNER_ID)
    assert not harness.telegram.sent("banChatMember")
    assert "Không dọn được" in harness.telegram.sent("editMessageText")[-1]["text"]


@pytest.mark.asyncio
async def test_security_buttons_are_owner_only(harness):
    await joins(harness, 101, 102, 103)
    for data in (f"raid:end:{GROUP}", f"raid:purge_yes:{GROUP}", f"raid:toggle:{GROUP}", f"sec:ban:{GROUP}:101",
                 "secx:yes:abcdef12"):
        await harness.callback(data, user_id=42, chat_type="private", chat_id=42)
    assert raid(harness)["active"] and not harness.telegram.sent("banChatMember")


# ===================================================================== /antiraid
@pytest.mark.asyncio
async def test_antiraid_menu_toggles_threshold_and_manual_lockdown(harness):
    await harness.command("/antiraid", user_id=OWNER_ID)
    menu = harness.telegram.sent("sendMessage")[-1]
    assert "Phát hiện raid: BẬT" in menu["text"] and "bình thường" in menu["text"]
    assert f"raid:start:{GROUP}" in button_data(menu)

    await harness.callback(f"raid:toggle:{GROUP}")
    assert harness.mongo["group_settings"].find_one({"group_id": GROUP})["raid_enabled"] is False
    assert "Phát hiện raid: tắt" in harness.telegram.sent("editMessageText")[-1]["text"]
    await harness.callback(f"raid:toggle:{GROUP}")
    await harness.callback(f"raid:th:{GROUP}:12")
    assert harness.mongo["group_settings"].find_one({"group_id": GROUP})["raid_threshold"] == 12
    await harness.callback(f"raid:sus:{GROUP}")
    assert harness.mongo["group_settings"].find_one({"group_id": GROUP})["suspicion_enabled"] is False

    await harness.callback(f"raid:start:{GROUP}")
    assert raid(harness)["active"] and raid(harness)["source"] == "manual"
    assert "ĐANG BẢO VỆ" in harness.telegram.sent("editMessageText")[-1]["text"]
    await harness.callback(f"raid:start:{GROUP}")                 # bật lần hai: báo đang chạy, không tạo đợt mới
    assert len(owner_dms(harness, "CẢNH BÁO RAID")) == 1


@pytest.mark.asyncio
async def test_antiraid_command_is_owner_only_and_group_only(harness):
    await harness.command("/antiraid", user_id=42)
    assert not [p for p in harness.telegram.sent("sendMessage") if "CHỐNG RAID" in p["text"]]
    await harness.command("/antiraid", user_id=OWNER_ID, chat_type="private", chat_id=OWNER_ID)
    assert "trong nhóm" in harness.telegram.sent("sendMessage")[-1]["text"]


@pytest.mark.asyncio
async def test_manual_lockdown_protects_the_next_joiners_and_reports_zero_affected(harness):
    await harness.callback(f"raid:start:{GROUP}")
    alert = owner_dms(harness, "CẢNH BÁO RAID")[0]
    assert "Bật thủ công" in alert["text"] and "0 người" in alert["text"]
    await harness.join(301)
    assert record(harness, 301)["security_restricted"] is True


# ===================================================================== danh sách đen toàn cục
async def setup_groups(h):
    h.mongo["groups"].insert_many([{"group_id": -1001, "group_name": "Nhóm A"}, {"group_id": -1002, "group_name": "Nhóm B"},
                                   {"group_id": -1003, "group_name": "Nhóm C"}])
    h.telegram.member_status[(-1001, 999)] = "administrator"
    h.telegram.member_status[(-1002, 999)] = "member"            # bot thiếu quyền ở nhóm B
    h.telegram.member_status[(-1003, 999)] = "administrator"
    h.telegram.member_status[(-1003, 66)] = "administrator"      # đối tượng là quản trị ở nhóm C


async def owner_cmd(h, text, **kwargs):
    await h.command(text, user_id=OWNER_ID, chat_type="private", chat_id=OWNER_ID, **kwargs)


def last_card(h):
    return h.telegram.sent("sendMessage")[-1]


async def confirm_gban(h, text="/gban 66 quảng cáo lừa đảo"):
    await owner_cmd(h, text)
    card = last_card(h)
    token = next(d for d in button_data(card) if d.startswith("secx:yes:"))
    await h.callback(token, chat_type="private", chat_id=OWNER_ID)


@pytest.mark.asyncio
async def test_gban_needs_confirmation_then_bans_where_possible_and_reports(harness):
    await setup_groups(harness)
    harness.mongo["users"].insert_one({"user_id": 66, "first_name": "Kẻ Xấu", "username": "bad_actor"})
    await owner_cmd(harness, "/gban 66 quảng cáo lừa đảo")
    card = last_card(harness)
    assert "Kẻ Xấu" in card["text"] and "3 nhóm" in card["text"]
    assert not harness.telegram.sent("banChatMember") and harness.mongo["global_bans"].find_one({}) is None

    await harness.callback(next(d for d in button_data(card) if d.startswith("secx:yes:")),
                           chat_type="private", chat_id=OWNER_ID)
    bans = harness.telegram.sent("banChatMember")
    assert [(int(b["chat_id"]), int(b["user_id"])) for b in bans] == [(-1001, 66)]
    entry = harness.mongo["global_bans"].find_one({"user_id": 66})
    assert entry["reason"].startswith("v1:") and entry["applied_groups"] == [-1001] and entry["banned_by"] == OWNER_ID
    plain = await harness.db.get_global_ban(66)
    assert plain["reason"] == "quảng cáo lừa đảo"
    report = harness.telegram.sent("editMessageText")[-1]["text"]
    assert "Ban thành công ở 1 nhóm" in report
    assert "Nhóm B: bot thiếu quyền ban" in report and "Nhóm C: quản trị viên" in report
    assert harness.mongo["moderation_logs"].find_one({"action": "gban", "group_id": -1001})


@pytest.mark.asyncio
async def test_gban_confirmation_can_be_cancelled_expires_and_is_single_use(harness):
    await setup_groups(harness)
    await owner_cmd(harness, "/gban 66 x")
    no = next(d for d in button_data(last_card(harness)) if d.startswith("secx:no:"))
    await harness.callback(no, chat_type="private", chat_id=OWNER_ID)
    assert "Đã hủy" in harness.telegram.sent("editMessageText")[-1]["text"]
    assert harness.mongo["global_bans"].find_one({}) is None

    await owner_cmd(harness, "/gban 66 x")
    yes = next(d for d in button_data(last_card(harness)) if d.startswith("secx:yes:"))
    await harness.callback(yes, chat_type="private", chat_id=OWNER_ID)
    bans_before = len(harness.telegram.sent("banChatMember"))
    await harness.callback(yes, chat_type="private", chat_id=OWNER_ID)    # bấm lần hai
    assert len(harness.telegram.sent("banChatMember")) == bans_before
    assert "hết hạn" in harness.telegram.sent("editMessageText")[-1]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("command,expected", [
    (f"/gban {OWNER_ID} test", "chủ bot"), ("/gban 999 test", "chính bot"), ("/gban 0 test", "Không tìm thấy"),
    ("/gban abc", "Không tìm thấy"), ("/gban @khong_ton_tai", "Không tìm thấy"), ("/gban", "reply"),
])
async def test_gban_refuses_dangerous_or_unclear_targets(harness, command, expected):
    await setup_groups(harness)
    await owner_cmd(harness, command)
    assert expected in last_card(harness)["text"]
    assert not any(d.startswith("secx:") for d in (button_data(last_card(harness)) if "reply_markup" in last_card(harness) else []))
    assert harness.mongo["global_bans"].find_one({}) is None


@pytest.mark.asyncio
async def test_gban_accepts_username_and_reply_targets(harness):
    await setup_groups(harness)
    harness.mongo["users"].insert_one({"user_id": 66, "first_name": "Kẻ Xấu", "username": "Bad_Actor"})
    await owner_cmd(harness, "/gban @bad_actor lừa đảo")
    assert "ID 66" in last_card(harness)["text"] and "Kẻ Xấu" in last_card(harness)["text"]
    await owner_cmd(harness, "/gban spam", reply_to={"message_id": 5, "from": {"id": 77, "is_bot": False, "first_name": "Người Khác"}})
    assert "ID 77" in last_card(harness)["text"] and "Người Khác" in last_card(harness)["text"]


@pytest.mark.asyncio
async def test_non_owner_cannot_gban_or_ungban_or_list(harness):
    await setup_groups(harness)
    for text in ("/gban 66 x", "/ungban 66", "/gbans"):
        await harness.command(text, user_id=42, chat_type="private", chat_id=42)
    assert harness.mongo["global_bans"].find_one({}) is None
    assert not [p for p in harness.telegram.sent("sendMessage") if "danh sách đen" in p["text"].lower() and "Xác nhận" in str(p.get("reply_markup"))]


@pytest.mark.asyncio
async def test_globally_banned_user_is_banned_on_arrival_without_a_prompt(harness):
    await setup_groups(harness)
    await confirm_gban(harness)
    harness.telegram.calls.clear()

    await harness.join(66, "Kẻ Xấu", chat_id=-1001)

    assert [int(b["user_id"]) for b in harness.telegram.sent("banChatMember")] == [66]
    assert not prompts(harness) and record(harness, 66) is None
    assert harness.mongo["moderation_logs"].find_one({"action": "gban_join_block", "target_user_id": 66})


@pytest.mark.asyncio
async def test_gban_beats_whitelist_and_disabled_verification(harness):
    await setup_groups(harness)
    await confirm_gban(harness)
    harness.mongo["whitelist"].insert_one({"group_id": -1001, "user_id": 66, "reason": "nhầm"})
    harness.mongo["group_settings"].update_one({"group_id": -1001}, {"$set": {"verification_enabled": False}}, upsert=True)
    harness.telegram.calls.clear()
    await harness.join(66, "Kẻ Xấu", chat_id=-1001)
    assert harness.telegram.sent("banChatMember")


@pytest.mark.asyncio
async def test_owner_is_told_when_a_blacklisted_user_cannot_be_banned_on_arrival(harness):
    await setup_groups(harness)
    await confirm_gban(harness)
    harness.telegram.reject = lambda name, params: Forbidden("not enough rights") if name == "banChatMember" else None
    harness.telegram.calls.clear()
    await harness.join(66, "Kẻ Xấu", chat_id=-1001)
    assert owner_dms(harness, "không ban được")


@pytest.mark.asyncio
async def test_ungban_lifts_only_bans_that_the_blacklist_applied(harness):
    await setup_groups(harness)
    await confirm_gban(harness)
    harness.telegram.calls.clear()

    await owner_cmd(harness, "/ungban 66")

    unbans = harness.telegram.sent("unbanChatMember")
    assert [(int(u["chat_id"]), u["only_if_banned"]) for u in unbans] == [(-1001, True)]   # chỉ nhóm A
    assert harness.mongo["global_bans"].find_one({"user_id": 66}) is None
    assert "Gỡ ban thành công ở 1 nhóm" in last_card(harness)["text"]
    await harness.join(66, "Kẻ Xấu", chat_id=-1001)                          # được vào lại và xác minh như thường
    assert record(harness, 66)["verification_status"] == "pending"
    await owner_cmd(harness, "/ungban 66")
    assert "không có trong danh sách" in last_card(harness)["text"]


@pytest.mark.asyncio
async def test_gbans_list_is_private_even_when_asked_in_a_group(harness):
    await setup_groups(harness)
    await confirm_gban(harness)
    harness.telegram.calls.clear()
    await harness.command("/gbans", user_id=OWNER_ID)                       # gõ trong nhóm
    dms = owner_dms(harness, "DANH SÁCH ĐEN")
    assert dms and "ID 66" in dms[0]["text"] and "quảng cáo lừa đảo" in dms[0]["text"]
    assert not [p for p in harness.telegram.sent("sendMessage") if int(p["chat_id"]) == GROUP and "ID 66" in p["text"]]
    await owner_cmd(harness, "/gbans")
    assert "ID 66" in last_card(harness)["text"]


# ===================================================================== tài khoản đáng ngờ
@pytest.mark.asyncio
async def test_admin_lookalike_gets_short_window_media_only_and_an_owner_alert(harness):
    await harness.join(401, "Chủ Nhóm")                                        # trùng tên chủ nhóm
    row = record(harness, 401)
    assert row["security_restricted"] is True and row["suspicion"]["score"] >= 5
    assert row["deadline"].replace(tzinfo=UTC) - datetime.now(UTC) < timedelta(minutes=21)
    assert restricts(harness, 401)
    assert "20 phút" in prompts(harness)[0]["text"] and "gắn cờ" in prompts(harness)[0]["text"]
    alert = owner_dms(harness, "TÀI KHOẢN ĐÁNG NGỜ")
    assert len(alert) == 1 and "giống quản trị viên" in alert[0]["text"]
    assert set(button_data(alert[0])) == {f"sec:ban:{GROUP}:401", f"sec:trust:{GROUP}:401"}


@pytest.mark.asyncio
async def test_second_join_signal_does_not_repeat_the_alert(harness):
    await harness.join(401, "Chủ Nhóm")
    await harness.chat_member("left", "member", user_id=401)
    assert len(owner_dms(harness, "TÀI KHOẢN ĐÁNG NGỜ")) == 1 and len(prompts(harness)) == 1


@pytest.mark.asyncio
async def test_medium_suspicion_is_recorded_but_changes_nothing_for_the_user(harness):
    await harness.join(402, "Xem phim www.abc.vip")
    row = record(harness, 402)
    assert row["suspicion"]["score"] == 3 and "security_restricted" not in row
    assert "24 giờ" in prompts(harness)[0]["text"] and not restricts(harness) and not owner_dms(harness, "ĐÁNG NGỜ")


@pytest.mark.asyncio
async def test_ordinary_members_are_untouched(harness):
    await harness.join(403, "Trần Minh Khoa", username="khoa_tran")
    row = record(harness, 403)
    assert "suspicion" not in row and "security_restricted" not in row and not restricts(harness)


@pytest.mark.asyncio
async def test_suspicion_can_be_turned_off_per_group_or_globally(harness):
    harness.mongo["group_settings"].update_one({"group_id": GROUP}, {"$set": {"suspicion_enabled": False}}, upsert=True)
    await harness.join(401, "Chủ Nhóm")
    assert "suspicion" not in record(harness, 401) and not restricts(harness)
    other = await make_harness(suspicion_enabled=False)
    try:
        other.telegram.member_status[(GROUP, 999)] = "administrator"
        await other.join(401, "Chủ Nhóm")
        assert "suspicion" not in record(other, 401)
    finally:
        await other.app.shutdown()


@pytest.mark.asyncio
async def test_trust_button_whitelists_and_restores_chat_rights(harness):
    await harness.join(401, "Chủ Nhóm")
    harness.telegram.calls.clear()
    await harness.callback(f"sec:trust:{GROUP}:401", chat_type="private", chat_id=OWNER_ID)
    assert harness.mongo["whitelist"].find_one({"group_id": GROUP, "user_id": 401})
    assert restricts(harness, 401)[0]["permissions"]["can_send_messages"] is True
    assert "ĐÃ TIN CẬY" in harness.telegram.sent("editMessageText")[-1]["text"]
    assert harness.mongo["moderation_logs"].find_one({"action": "suspicious_trusted"})


@pytest.mark.asyncio
async def test_ban_button_bans_and_logs(harness):
    await harness.join(401, "Chủ Nhóm")
    harness.telegram.calls.clear()
    await harness.callback(f"sec:ban:{GROUP}:401", chat_type="private", chat_id=OWNER_ID)
    assert [int(b["user_id"]) for b in harness.telegram.sent("banChatMember")] == [401]
    assert "ĐÃ BAN" in harness.telegram.sent("editMessageText")[-1]["text"]
    assert harness.mongo["moderation_logs"].find_one({"action": "suspicious_banned", "target_user_id": 401})


@pytest.mark.asyncio
async def test_during_a_raid_suspicious_members_do_not_flood_the_owner(harness):
    await harness.callback(f"raid:start:{GROUP}")
    await joins(harness, 411, 412)
    await harness.join(401, "Chủ Nhóm")
    assert not owner_dms(harness, "TÀI KHOẢN ĐÁNG NGỜ")
    assert record(harness, 401)["suspicion"]


# ===================================================================== không bao giờ chặn xác minh cơ bản
@pytest.mark.asyncio
async def test_screening_failures_never_block_the_basic_verification_prompt(harness):
    harness.telegram.fail["getChatAdministrators"] = Forbidden("no access")
    await harness.join(501)
    assert len(prompts(harness)) == 1

    async def broken(_user_id):
        raise RuntimeError("DB lỗi")

    harness.db.get_global_ban = broken
    await harness.join(502)
    assert len(prompts(harness)) == 2 and record(harness, 502)["verification_status"] == "pending"


@pytest.mark.asyncio
async def test_bots_joining_are_ignored_by_all_security_checks(harness):
    await harness.join(601, "Bot Khác", is_bot=True)
    assert record(harness, 601) is None and not prompts(harness) and not restricts(harness)


# ===================================================================== đăng ký handler
def test_security_commands_and_callbacks_are_registered():
    from types import SimpleNamespace
    from telegram.ext import CallbackQueryHandler, CommandHandler
    import bot as bot_module
    from handlers import security as sec

    handlers = []
    bot_module.register_handlers(SimpleNamespace(
        add_handler=lambda handler, *a, **k: handlers.append(handler), add_error_handler=lambda *a, **k: None))
    commands = {c for h in handlers if isinstance(h, CommandHandler) for c in h.commands}
    assert {"antiraid", "gban", "ungban", "gbans"} <= commands
    pattern = next(h.pattern for h in handlers if isinstance(h, CallbackQueryHandler)
                   and h.callback is sec.security_callback)
    for data in (f"raid:menu:{GROUP}", f"raid:th:{GROUP}:8", f"raid:purge_yes:{GROUP}", "raid:end:-1005952539651",
                 f"sec:ban:{GROUP}:401", "secx:yes:0a1b2c3d", "secx:no:0a1b2c3d"):
        assert pattern.match(data), data
    for data in (f"raid:th:{GROUP}:99", "raid:nuke:-1", "sec:kick:-1:1", "secx:yes:ZZZ", "raid:end:abc"):
        assert not pattern.match(data), data
