from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tests.mongo_adapter import make_service
from utils.suspicion import assess_user, normalize_name


def person(user_id, first, last=None, username=None, is_bot=False):
    return SimpleNamespace(id=user_id, first_name=first, last_name=last, username=username, is_bot=is_bot)


ADMINS = [person(1, "Nguyễn", "Văn An", "van_an_admin"), person(2, "Hỗ Trợ Viên", username="support_team"),
          person(3, "BotThongBao", username="notice_bot", is_bot=True)]


# ============================================================ chuẩn hóa tên
@pytest.mark.parametrize("raw,expected", [
    ("Nguyễn Văn An", "nguyenvanan"), ("ĐẶNG Thị Bình", "dangthibinh"), ("Аdmin", "admin"),      # A Cyrillic
    ("Adm1n", "admin"), ("  A.d-m_i n ", "admin"), ("", ""), (None, ""), ("😀😀", ""),
])
def test_normalize_name(raw, expected):
    assert normalize_name(raw) == expected


# ============================================================ chấm điểm
def level(user, admins=ADMINS):
    return assess_user(user, admins)


def test_exact_and_lookalike_impersonation_of_an_admin_is_high():
    exact = level(person(10, "Nguyễn", "Văn An"))
    assert exact.level == "high" and "giống quản trị viên" in exact.reasons[0]
    assert level(person(11, "Nguyen Van An")).level == "high"                  # bỏ dấu
    assert level(person(12, "Nguyễn Văn Аn")).level == "high"                  # Cyrillic А
    assert level(person(13, "Nguyen Van Anh")).level == "high"                 # gần giống


def test_username_lookalike_of_an_admin_is_high():
    assert level(person(14, "Ngẫu Nhiên", username="van_an_adm1n")).level == "high"


def test_unrelated_people_are_not_flagged():
    for user in (person(20, "Trần", "Minh Khoa", "khoa_tran"), person(21, "Lan"), person(22, "Hải Yến", username="yen99")):
        assessment = level(user)
        assert assessment.level == "none", (user.first_name, assessment.reasons)


def test_an_admin_is_never_flagged_against_themselves_or_bot_admins():
    assert level(ADMINS[0]).level == "none"
    assert level(person(30, "BotThongBao", username="notice_bot")).level == "none"   # trùng tên admin là bot


def test_short_names_do_not_trigger_similarity():
    assert level(person(31, "An"), [person(1, "An")]).level == "none"          # dưới 4 ký tự: quá dễ trùng
    assert level(person(32, "Bình"), [person(1, "Bình An")]).level == "none"


def test_link_in_name_is_medium_and_keyword_plus_admin_claim_stacks_to_high():
    assert level(person(40, "Kiếm tiền tại t.me/xyz")).level in {"medium", "high"}
    link = level(person(41, "Xem video tại www.abc.vip"))
    assert link.level == "medium" and "link" in link.reasons[0]
    stacked = level(person(42, "Admin Hỗ Trợ Crypto"))
    assert stacked.level == "high" and len(stacked.reasons) >= 2


def test_weak_signals_alone_never_reach_medium():
    assert level(person(50, "🔥🔥🔥🔥🔥")).level == "none"                    # 1 điểm
    assert level(person(51, "Lan", username="user12345678")).level == "none"  # 1 điểm


def test_level_thresholds():
    from utils.suspicion import Assessment
    assert Assessment(2).level == "none" and Assessment(3).level == "medium" and Assessment(4).level == "medium"
    assert Assessment(5).level == "high" and Assessment(9).level == "high"


# ============================================================ DB: raid
@pytest.mark.asyncio
async def test_start_raid_has_a_single_winner_and_can_restart_after_it_ends_or_expires():
    service, mongo = make_service("raid_cas")
    now = datetime.now(timezone.utc)
    first = await service.start_raid(group_id=-1, until=now + timedelta(minutes=30), trigger_count=8,
                                     source="auto", raid_id="r1")
    assert first["active"] and first["raid_id"] == "r1"
    assert await service.start_raid(group_id=-1, until=now + timedelta(minutes=30), trigger_count=8,
                                    source="auto", raid_id="r2") is None            # đang chạy: người thứ hai thua
    assert await service.end_raid(-1, "wrong-id", reason="x") is None               # sai raid_id
    ended = await service.end_raid(-1, "r1", reason="thủ công")
    assert ended["active"] is False and ended["end_reason"] == "thủ công"
    assert await service.end_raid(-1, "r1", reason="x") is None                     # kết thúc hai lần
    assert (await service.start_raid(group_id=-1, until=now + timedelta(minutes=5), trigger_count=1,
                                     source="manual", raid_id="r3"))["raid_id"] == "r3"

    mongo["raid_state"].update_one({"group_id": -1}, {"$set": {"until": now - timedelta(seconds=1)}})
    due = await service.list_due_raid_ends(now)
    assert [d["raid_id"] for d in due] == ["r3"]
    assert (await service.start_raid(group_id=-1, until=now + timedelta(minutes=5), trigger_count=1,
                                     source="auto", raid_id="r4"))["raid_id"] == "r4"   # hết hạn thì bắt đầu lại được


@pytest.mark.asyncio
async def test_mark_raid_members_only_touches_pending_and_only_shortens_deadlines():
    service, mongo = make_service("raid_mark")
    now = datetime.now(timezone.utc)
    soon, late = now + timedelta(minutes=5), now + timedelta(hours=20)
    mongo["verification"].insert_many([
        {"group_id": -1, "user_id": 1, "verification_status": "pending", "deadline": late, "reminder_at": late},
        {"group_id": -1, "user_id": 2, "verification_status": "pending", "deadline": soon, "reminder_at": soon},
        {"group_id": -1, "user_id": 3, "verification_status": "verified", "deadline": late},
        {"group_id": -2, "user_id": 1, "verification_status": "pending", "deadline": late, "reminder_at": late},
    ])
    cap = now + timedelta(minutes=20)

    affected = await service.mark_raid_members(-1, [1, 2, 3, 99], "r1", cap)

    assert sorted(affected) == [1, 2]
    rows = {r["user_id"]: r for r in mongo["verification"].find({"group_id": -1})}
    assert rows[1]["deadline"] == cap.replace(microsecond=cap.microsecond // 1000 * 1000)
    assert rows[2]["deadline"].replace(tzinfo=timezone.utc) == soon.replace(microsecond=soon.microsecond // 1000 * 1000)
    assert rows[1]["security_restricted"] and rows[1]["raid_id"] == "r1" and "raid_id" not in rows[3]
    assert mongo["verification"].find_one({"group_id": -2})["deadline"].replace(tzinfo=timezone.utc) != cap
    assert await service.mark_raid_members(-1, [], "r1", cap) == []


@pytest.mark.asyncio
async def test_raid_summary_and_pending_listing_are_scoped_to_the_raid():
    service, mongo = make_service("raid_summary")
    mongo["verification"].insert_many([
        {"group_id": -1, "user_id": 1, "raid_id": "r1", "verification_status": "pending"},
        {"group_id": -1, "user_id": 2, "raid_id": "r1", "verification_status": "verified"},
        {"group_id": -1, "user_id": 3, "raid_id": "r1", "verification_status": "pending"},
        {"group_id": -1, "user_id": 4, "raid_id": "old", "verification_status": "pending"},
        {"group_id": -1, "user_id": 5, "verification_status": "pending"},
    ])
    assert await service.raid_summary(-1, "r1") == {"joined": 3, "verified": 1, "pending": 2}
    assert sorted(await service.list_raid_pending(-1, "r1")) == [1, 3]


# ============================================================ DB: danh sách đen
@pytest.mark.asyncio
async def test_global_ban_records_are_idempotent_and_track_applied_groups():
    service, _ = make_service("gban_db")
    kwargs = dict(user_id=66, name="Spammer", username="spam", reason="quảng cáo", banned_by=7)
    assert await service.add_global_ban(**kwargs) is True
    assert await service.add_global_ban(**{**kwargs, "reason": "lừa đảo"}) is False      # cập nhật, không nhân đôi
    assert (await service.get_global_ban(66))["reason"] == "lừa đảo"
    await service.record_global_ban_groups(66, [-1, -2])
    await service.record_global_ban_groups(66, [-2, -3])
    assert sorted((await service.get_global_ban(66))["applied_groups"]) == [-3, -2, -1]
    assert await service.count_global_bans() == 1 and len(await service.list_global_bans()) == 1
    removed = await service.remove_global_ban(66)
    assert removed["user_id"] == 66 and await service.get_global_ban(66) is None
    assert await service.remove_global_ban(66) is None


@pytest.mark.asyncio
async def test_extra_fields_are_stored_and_cleared_on_a_fresh_window():
    service, mongo = make_service("extra_fields")
    user = SimpleNamespace(id=5, username="u", first_name="U", last_name=None)
    chat = SimpleNamespace(id=-1, title="G")
    extra = {"raid_id": "r1", "security_restricted": True, "suspicion": {"score": 5, "reasons": ["x"]}}

    record, created = await service.add_member_for_verification(
        user=user, chat=chat, owner_id=7, hours=0.5, join_message_id=1, extra=extra)
    assert created and mongo["verification"].find_one({"user_id": 5})["raid_id"] == "r1"
    delta = mongo["verification"].find_one({"user_id": 5})["deadline"] - mongo["verification"].find_one({"user_id": 5})["joined_at"]
    assert delta == timedelta(minutes=30)                                         # hạn xác minh có thể là phút

    mongo["verification"].update_one({"user_id": 5}, {"$set": {"verification_status": "verified"}})
    await service.add_member_for_verification(user=user, chat=chat, owner_id=7, hours=24, join_message_id=2)
    fresh = mongo["verification"].find_one({"user_id": 5})
    assert fresh["verification_status"] == "pending"
    assert "raid_id" not in fresh and "security_restricted" not in fresh and "suspicion" not in fresh


# ============================================================ cấu hình
def _env(monkeypatch, **values):
    for key in ("ANTIRAID_ENABLED", "ANTIRAID_THRESHOLD", "ANTIRAID_WINDOW_SECONDS", "ANTIRAID_LOCKDOWN_MINUTES",
                "ANTIRAID_VERIFICATION_MINUTES", "SUSPICION_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BOT_TOKEN", "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
    monkeypatch.setenv("MONGODB_URI", "mongodb://x")
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_security_settings_defaults_and_overrides(monkeypatch):
    from config import load_settings
    _env(monkeypatch)
    s = load_settings(env_file=None)
    assert (s.antiraid_enabled, s.antiraid_threshold, s.antiraid_window_seconds, s.antiraid_lockdown_minutes,
            s.antiraid_verification_minutes, s.suspicion_enabled) == (True, 8, 60, 30, 20, True)
    _env(monkeypatch, ANTIRAID_ENABLED="false", ANTIRAID_THRESHOLD="5", ANTIRAID_LOCKDOWN_MINUTES="60",
         SUSPICION_ENABLED="off")
    s = load_settings(env_file=None)
    assert (s.antiraid_enabled, s.antiraid_threshold, s.antiraid_lockdown_minutes, s.suspicion_enabled) == (False, 5, 60, False)


@pytest.mark.parametrize("name,value", [("ANTIRAID_THRESHOLD", "1"), ("ANTIRAID_THRESHOLD", "101"),
                                        ("ANTIRAID_WINDOW_SECONDS", "5"), ("ANTIRAID_LOCKDOWN_MINUTES", "0"),
                                        ("ANTIRAID_VERIFICATION_MINUTES", "1441"), ("ANTIRAID_ENABLED", "maybe")])
def test_invalid_security_settings_are_rejected(monkeypatch, name, value):
    from config import ConfigurationError, load_settings
    _env(monkeypatch, **{name: value})
    with pytest.raises(ConfigurationError):
        load_settings(env_file=None)
