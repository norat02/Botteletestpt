"""Kiểm tra 5 tính năng mới: Tu tiên, khóa đêm, duyệt/gia hạn xác minh, lời chào, kênh nhật ký."""
import datetime as dt

import pytest

from services.night_lock import process_night_lock
from tests.e2e_harness import make_harness

GROUP = -1001
OWNER = 7


@pytest.mark.asyncio
async def test_checkin_and_cultivation_profile():
    h = await make_harness()
    await h.command("/diem_danh")
    await h.command("/diem_danh")
    record = h.mongo["cultivation"].find_one({"group_id": GROUP, "user_id": 42})
    assert record["linh_thach"] == 50
    replies = [p["text"] for p in h.telegram.sent()]
    assert any("+50" in text for text in replies)
    assert any("đã điểm danh rồi" in text for text in replies)
    await h.command("/tu_tien")
    assert any("Luyện Khí" in text and "hạng 1" in text for text in [p["text"] for p in h.telegram.sent()])


@pytest.mark.asyncio
async def test_chat_adds_cultivation_stones():
    h = await make_harness()
    await h.send(text="hello")
    await h.send(text="hello again")
    record = h.mongo["cultivation"].find_one({"group_id": GROUP, "user_id": 42})
    assert record["linh_thach"] == 2


@pytest.mark.asyncio
async def test_negative_stones_are_clamped_zero_and_repaired():
    h = await make_harness()
    h.mongo["cultivation"].insert_one({"group_id": GROUP, "user_id": 42, "first_name": "Tester",
                                       "linh_thach": -7, "last_checkin": None})
    await h.command("/tu_tien")
    assert "0 linh thạch" in h.telegram.sent("sendMessage")[-1]["text"]
    assert h.mongo["cultivation"].find_one({"user_id": 42})["linh_thach"] == 0
    h.mongo["cultivation"].update_one({"user_id": 42}, {"$set": {"linh_thach": -5}})
    await h.command("/diem_danh")
    assert h.mongo["cultivation"].find_one({"user_id": 42})["linh_thach"] == 50
    h.mongo["cultivation"].update_one({"user_id": 42}, {"$set": {"linh_thach": -3}})
    await h.send(text="xin chào")
    assert h.mongo["cultivation"].find_one({"user_id": 42})["linh_thach"] == 0


@pytest.mark.asyncio
async def test_welcome_custom_text_has_new_member_name():
    h = await make_harness()
    await h.command("/loichao Xin chào {name}!", user_id=OWNER)
    await h.join(user_id=42, name="Tester")
    assert any("Xin chào Tester!" in p["text"] for p in h.telegram.sent())
    assert h.mongo["group_settings"].find_one({"group_id": GROUP})["welcome_text"].startswith("v1:")


@pytest.mark.asyncio
async def test_night_lock_closes_and_opens_by_vietnam_time():
    h = await make_harness()
    await h.command("/khoadem bat", user_id=OWNER)
    assert h.mongo["group_settings"].find_one({"group_id": GROUP})["night_lock_enabled"] is True
    inside = dt.datetime(2026, 12, 20, 17, 0, tzinfo=dt.timezone.utc)   # 00:00 giờ VN
    await process_night_lock(h.app.bot, h.db, now=inside)
    assert h.mongo["group_settings"].find_one({"group_id": GROUP})["night_lock_state"] == "closed"
    assert h.telegram.sent("setChatPermissions")
    outside = dt.datetime(2026, 12, 20, 3, 0, tzinfo=dt.timezone.utc)  # 10:00 giờ VN
    await process_night_lock(h.app.bot, h.db, now=outside)
    assert h.mongo["group_settings"].find_one({"group_id": GROUP})["night_lock_state"] == "open"
    assert len(h.telegram.sent("setChatPermissions")) == 2


@pytest.mark.asyncio
async def test_owner_approves_and_extends_verification():
    h = await make_harness()
    deadline = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2)
    h.mongo["verification"].insert_many([
        {"group_id": GROUP, "user_id": 42, "verification_status": "pending", "kick_status": "pending",
         "deadline": deadline, "joined_at": dt.datetime.now(dt.timezone.utc), "reminder_minutes": 10},
        {"group_id": GROUP, "user_id": 43, "verification_status": "pending", "kick_status": "pending",
         "deadline": deadline, "joined_at": dt.datetime.now(dt.timezone.utc), "reminder_minutes": 10},
    ])
    await h.command("/duyet_xacminh 42", user_id=OWNER)
    assert h.mongo["verification"].find_one({"user_id": 42})["verification_status"] == "verified"
    await h.command("/giahan_xacminh 3 43", user_id=OWNER)
    extended = h.mongo["verification"].find_one({"user_id": 43})
    assert abs((extended["deadline"] - deadline) - dt.timedelta(hours=3)) < dt.timedelta(seconds=1)


@pytest.mark.asyncio
async def test_mute_and_kick_are_sent_to_log_channel():
    h = await make_harness()
    h.telegram.member_status[(GROUP, 999)] = "administrator"
    channel = -2002
    await h.command("/kenh_nhatky", user_id=OWNER, chat_id=channel)
    assert h.mongo["bot_config"].find_one({"_id": "log_channel"})["chat_id"] == channel
    await h.command("/mute 42 5 spam", user_id=OWNER)
    logs = [p["text"] for p in h.telegram.sent() if int(p["chat_id"]) == channel]
    assert any("Mute" in text and "42" in text for text in logs)
    await h.command("/kick 42", user_id=OWNER)
    logs = [p["text"] for p in h.telegram.sent() if int(p["chat_id"]) == channel]
    assert any("Kick" in text and "42" in text for text in logs)
