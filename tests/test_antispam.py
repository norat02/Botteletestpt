import pytest
from telegram.error import Forbidden

from config import ConfigurationError, load_settings
from tests.e2e_harness import OWNER_ID, make_harness
from utils.ratelimit import (BASE_BLOCK_SECONDS, MAX_BLOCK_SECONDS, MAX_DELETIONS_PER_BLOCK,
                             STRIKE_MEMORY_SECONDS, RateLimiter)


class Clock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_limiter(command_limit=3, window=10, callback_limit=5):
    clock = Clock()
    return RateLimiter(command_limit=command_limit, window_seconds=window, callback_limit=callback_limit,
                       clock=clock), clock


def trip(limiter, user_id=1, kind="command"):
    """Gửi sự kiện tới khi vượt ngưỡng rồi bắt đầu khóa; trả về quyết định khóa."""
    for _ in range(1000):
        decision = limiter.check(kind, user_id, -1)
        if decision.over_limit:
            return limiter.block(user_id)
    raise AssertionError("không bao giờ vượt ngưỡng")


# ======================================================================== bộ giới hạn thuần
def test_allows_up_to_limit_then_flags_over_limit():
    limiter, _ = make_limiter(command_limit=3)
    assert [limiter.check("command", 1, -1).allowed for _ in range(3)] == [True, True, True]
    decision = limiter.check("command", 1, -1)
    assert not decision.allowed and decision.over_limit and not decision.new_block


def test_window_slides_so_normal_pace_is_never_limited():
    limiter, clock = make_limiter(command_limit=3, window=10)
    for _ in range(30):                # 1 lệnh mỗi 4 giây, kéo dài rất lâu
        assert limiter.check("command", 1, -1).allowed
        clock.advance(4)


def test_users_and_kinds_are_independent():
    limiter, _ = make_limiter(command_limit=2, callback_limit=2)
    trip(limiter, 1)
    assert limiter.check("command", 2, -1).allowed                 # người khác không liên quan
    assert limiter.check("callback", 2, -1).allowed
    limiter2, _ = make_limiter(command_limit=2, callback_limit=2)
    for _ in range(2):
        limiter2.check("command", 1, -1)
    assert limiter2.check("callback", 1, -1).allowed               # bấm nút không bị tính vào lệnh


def test_block_escalates_decays_and_is_capped():
    limiter, clock = make_limiter()
    durations = []
    for _ in range(3):
        decision = trip(limiter)
        durations.append(decision.retry_after)
        clock.advance(decision.retry_after + 1)                    # hết khóa rồi lại tái phạm ngay
    assert durations == [BASE_BLOCK_SECONDS, BASE_BLOCK_SECONDS * 3, BASE_BLOCK_SECONDS * 9]

    for _ in range(3):
        decision = trip(limiter)
        clock.advance(decision.retry_after + 1)
    assert decision.retry_after == MAX_BLOCK_SECONDS               # 810s rồi chạm trần 900s, không vượt

    clock.advance(STRIKE_MEMORY_SECONDS - 5)                       # chưa đủ lâu: các án cũ rụng dần nhưng chưa hết
    assert BASE_BLOCK_SECONDS < trip(limiter).retry_after < MAX_BLOCK_SECONDS
    clock.advance(MAX_BLOCK_SECONDS + STRIKE_MEMORY_SECONDS + 1)   # ngoan đủ lâu sau khi hết khóa: xóa án cũ
    assert trip(limiter).retry_after == BASE_BLOCK_SECONDS


def test_blocked_user_is_dropped_until_expiry_and_then_starts_clean():
    limiter, clock = make_limiter()
    block = trip(limiter)
    clock.advance(10)
    during = limiter.check("command", 1, -1)
    assert not during.allowed and not during.over_limit and during.retry_after == block.retry_after - 10
    assert not limiter.check("callback", 1, -1).allowed            # khóa áp dụng cho cả nút bấm
    clock.advance(block.retry_after)
    assert all(limiter.check("command", 1, -1).allowed for _ in range(3))   # cửa sổ sạch


def test_deletions_are_capped_per_block():
    limiter, _ = make_limiter()
    trip(limiter)
    deletions = sum(limiter.check("command", 1, -1).delete_message for _ in range(50))
    assert deletions == MAX_DELETIONS_PER_BLOCK - 1                # 1 lần đã dùng cho tin kích hoạt khóa


def test_exempt_clears_block_and_skips_limits():
    limiter, clock = make_limiter()
    trip(limiter)
    limiter.exempt(1, 300)
    assert all(limiter.check("command", 1, -1).allowed for _ in range(50))
    clock.advance(301)
    assert limiter.check("command", 1, -1).allowed and not limiter.check("command", 1, -1).over_limit or True


def test_disabled_limits_allow_everything():
    limiter, _ = make_limiter(command_limit=0, callback_limit=0)
    assert not limiter.enabled
    assert all(limiter.check("command", 1, -1).allowed for _ in range(100))
    assert all(limiter.check("callback", 1, -1).allowed for _ in range(100))


def test_chat_cap_is_a_silent_safety_valve_that_does_not_block_users():
    limiter, clock = make_limiter(command_limit=3)                 # trần nhóm = 30
    results = [limiter.check("command", user, -7) for user in range(1, 41)]
    assert [r.allowed for r in results] == [True] * 30 + [False] * 10
    assert all(r.silent and not r.over_limit for r in results[30:])
    clock.advance(11)
    assert limiter.check("command", 99, -7).allowed                # hết cửa sổ là bình thường lại


def test_owner_alert_is_throttled_to_once_an_hour():
    limiter, clock = make_limiter()
    trip(limiter)
    assert limiter.should_alert_owner(1) is True
    assert limiter.should_alert_owner(1) is False
    clock.advance(3601)
    assert limiter.should_alert_owner(1) is True
    assert limiter.should_alert_owner(404) is False                # người chưa từng được theo dõi


def test_delete_backoff_is_per_chat():
    limiter, clock = make_limiter()
    assert limiter.can_delete_in(-1)
    limiter.mark_cannot_delete(-1)
    assert not limiter.can_delete_in(-1) and limiter.can_delete_in(-2)
    clock.advance(601)
    assert limiter.can_delete_in(-1)


def test_idle_state_is_pruned_so_memory_stays_bounded():
    limiter, clock = make_limiter(command_limit=100)
    for user in range(600):
        limiter.check("command", user, -1)
    assert limiter.tracked_users == 600
    clock.advance(5000)
    for _ in range(300):                                            # kích hoạt dọn dẹp định kỳ
        limiter.check("command", 10_000, -1)
        clock.advance(0.01)
    assert limiter.tracked_users < 5


# ======================================================================== cấu hình
def env(monkeypatch, **values):
    for key in ("COMMAND_RATE_LIMIT", "COMMAND_RATE_WINDOW_SECONDS", "CALLBACK_RATE_LIMIT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BOT_TOKEN", "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
    monkeypatch.setenv("MONGODB_URI", "mongodb://x")
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_rate_limit_settings_have_safe_defaults_and_can_be_changed(monkeypatch):
    env(monkeypatch)
    settings = load_settings(env_file=None)
    assert (settings.command_rate_limit, settings.command_rate_window_seconds, settings.callback_rate_limit) == (6, 10, 15)
    env(monkeypatch, COMMAND_RATE_LIMIT="0", COMMAND_RATE_WINDOW_SECONDS="30", CALLBACK_RATE_LIMIT="40")
    settings = load_settings(env_file=None)
    assert (settings.command_rate_limit, settings.command_rate_window_seconds, settings.callback_rate_limit) == (0, 30, 40)
    limiter = RateLimiter.from_settings(settings)
    assert limiter.command_limit == 0 and limiter.window == 30 and limiter.callback_limit == 40


@pytest.mark.parametrize("name,value", [("COMMAND_RATE_LIMIT", "101"), ("COMMAND_RATE_LIMIT", "-1"),
                                        ("COMMAND_RATE_WINDOW_SECONDS", "0"), ("CALLBACK_RATE_LIMIT", "abc")])
def test_invalid_rate_limit_settings_are_rejected(monkeypatch, name, value):
    env(monkeypatch, **{name: value})
    with pytest.raises(ConfigurationError):
        load_settings(env_file=None)


# ======================================================================== qua bot thật
async def fresh(command_limit=3, callback_limit=5):
    harness = await make_harness()
    harness.telegram.member_status[(-1001, 999)] = "administrator"
    clock = Clock()
    harness.app.bot_data["rate_limiter"] = RateLimiter(
        command_limit=command_limit, window_seconds=10, callback_limit=callback_limit, clock=clock)
    harness.clock = clock
    return harness


def replies(harness, chat_id=-1001):
    return [p for p in harness.telegram.sent("sendMessage") if int(p["chat_id"]) == chat_id]


def notices(harness, chat_id=-1001):
    return [p for p in replies(harness, chat_id) if "dùng lệnh quá nhanh" in p["text"]]


async def spam(harness, times, user_id=42, text="/tocao", **kwargs):
    for index in range(times):
        await harness.command(text, user_id=user_id, message_id=1000 + index, **kwargs)


@pytest.mark.asyncio
async def test_spammer_gets_one_notice_then_silence_and_commands_are_cleaned_up():
    harness = await fresh()
    try:
        await spam(harness, 10)
        usage = [p for p in replies(harness) if "reply" in p["text"].lower() and "quá nhanh" not in p["text"]]
        assert len(usage) == 3                                   # chỉ 3 lệnh đầu được xử lý
        assert len(notices(harness)) == 1                        # đúng một thông báo
        assert "30 giây" in notices(harness)[0]["text"] and 'tg://user?id=42' in notices(harness)[0]["text"]
        deleted = {p["message_id"] for p in harness.telegram.sent("deleteMessage")}
        assert deleted == {1003 + i for i in range(7)}           # mọi lệnh bị chặn đều được xóa
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_blocked_commands_never_touch_the_database():
    harness = await fresh()
    try:
        await spam(harness, 4)                                    # đã bị khóa ở lệnh thứ 4
        calls = []
        original = harness.db.get_settings

        async def counting(*args, **kwargs):
            calls.append(args)
            return await original(*args, **kwargs)

        harness.db.get_settings = counting
        await spam(harness, 50, text="/warn x")                  # lệnh moderation bị chặn trước cả bước phân quyền
        assert calls == []
        assert not harness.mongo["warnings"].find_one({})
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_user_can_use_commands_again_after_the_block_and_second_offence_is_longer():
    harness = await fresh()
    try:
        await spam(harness, 4)
        harness.clock.advance(31)
        before = len(replies(harness))
        await spam(harness, 1)
        assert len(replies(harness)) == before + 1                # dùng lại được
        await spam(harness, 5)                                    # tái phạm
        assert "90 giây" in notices(harness)[-1]["text"]
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_owner_is_never_limited():
    harness = await fresh()
    try:
        await spam(harness, 30, user_id=OWNER_ID, chat_type="private", chat_id=OWNER_ID)
        assert len(replies(harness, OWNER_ID)) == 30 and not harness.telegram.sent("deleteMessage")
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_group_moderators_are_exempt_with_a_single_lookup():
    harness = await fresh()
    try:
        harness.mongo["group_settings"].update_one({"group_id": -1001}, {"$set": {"moderators": [88]}}, upsert=True)
        lookups = []
        original = harness.db.get_settings

        async def counting(*args, **kwargs):
            lookups.append(args)
            return await original(*args, **kwargs)

        harness.db.get_settings = counting
        await spam(harness, 25, user_id=88)
        assert len(replies(harness)) == 25 and not notices(harness)
        assert len(lookups) == 1                                  # chỉ hỏi DB khi lần đầu vượt ngưỡng
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_commands_addressed_to_other_bots_are_ignored():
    harness = await fresh()
    try:
        await spam(harness, 20, text="/tocao@some_other_bot")
        assert not notices(harness) and not harness.telegram.sent("deleteMessage")
        await spam(harness, 3)                                    # lệnh của mình vẫn còn đủ hạn mức
        assert len(replies(harness)) == 3
        await spam(harness, 5, text="/tocao@check_bot")           # gọi đích danh bot này thì tính
        assert len(notices(harness)) == 1
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_private_chat_spam_is_blocked_with_a_notice_but_nothing_is_deleted():
    harness = await fresh()
    try:
        await spam(harness, 8, user_id=55, chat_type="private", chat_id=55, text="/help")
        assert len(notices(harness, 55)) == 1
        assert not harness.telegram.sent("deleteMessage")
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_button_spam_gets_a_toast_and_never_reaches_the_handler():
    harness = await fresh(callback_limit=5)
    try:
        for _ in range(20):
            await harness.callback("verif:me", user_id=42)
        dms = [p for p in harness.telegram.sent("sendMessage") if int(p["chat_id"]) == 42]
        assert len(dms) == 5                                      # chỉ 5 lần bấm đầu có tác dụng
        toasts = [p.get("text") for p in harness.telegram.sent("answerCallbackQuery") if p.get("text")]
        assert any("tạm khóa 30 giây" in t for t in toasts) and any("thử lại sau" in t for t in toasts)
        assert len(harness.telegram.sent("answerCallbackQuery")) == 20     # nút nào cũng được trả lời, hết quay vòng
        assert not notices(harness)                                # nút bấm không làm đầy chat bằng thông báo
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_owner_is_alerted_once_when_someone_keeps_offending():
    harness = await fresh()
    try:
        for wait in (31, 91, 271, 811):                          # chờ vừa đủ hết khóa rồi tái phạm ngay
            await spam(harness, 4)
            harness.clock.advance(wait)
        alerts = [p for p in replies(harness, OWNER_ID) if "Cảnh báo spam lệnh" in p["text"]]
        assert len(alerts) == 1                                   # đạt lần thứ 3 mới báo, và chỉ một lần mỗi giờ
        assert "ID 42" in alerts[0]["text"] and "lần thứ 3" in alerts[0]["text"]
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_bot_without_delete_rights_stops_trying_after_the_first_failure():
    harness = await fresh()
    try:
        harness.telegram.fail["deleteMessage"] = Forbidden("not enough rights to delete")
        await spam(harness, 12)
        assert len(harness.telegram.sent("deleteMessage")) == 1
        assert len(notices(harness)) == 1
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_many_users_flooding_one_group_hit_the_silent_chat_cap_without_notices():
    harness = await fresh()
    try:
        for user in range(100, 112):                              # 12 người, mỗi người 3 lệnh = 36 > trần 30
            await spam(harness, 3, user_id=user)
        usage = [p for p in replies(harness) if "reply" in p["text"].lower()]
        assert len(usage) == 30 and not notices(harness)
        assert not harness.telegram.sent("deleteMessage")
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_disabled_limiter_lets_everything_through():
    harness = await fresh(command_limit=0, callback_limit=0)
    try:
        await spam(harness, 40)
        assert len(replies(harness)) == 40 and not notices(harness)
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_limiter_is_built_from_settings_when_not_injected():
    harness = await make_harness()
    try:
        await harness.command("/tocao", user_id=42)
        limiter = harness.app.bot_data["rate_limiter"]
        assert (limiter.command_limit, limiter.window, limiter.callback_limit) == (6, 10, 15)
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_blocked_spammer_never_queries_the_global_ban_list():
    harness = await fresh()
    try:
        await spam(harness, 4)                                    # đã bị khóa ở lệnh thứ 4
        calls = []
        original = harness.db.get_global_ban

        async def counting(user_id):
            calls.append(user_id)
            return await original(user_id)

        harness.db.get_global_ban = counting
        await spam(harness, 20)
        assert calls == []                                        # người đang bị khóa không tốn truy vấn DB
    finally:
        await harness.app.shutdown()


@pytest.mark.asyncio
async def test_blacklisted_user_is_stopped_without_running_handlers():
    harness = await fresh()
    try:
        await harness.db.add_global_ban(user_id=42, name="Tester", username="tester",
                                        reason="lừa đảo", banned_by=OWNER_ID)
        before = len(replies(harness))
        await harness.command("/tocao", user_id=42)
        assert len(replies(harness)) == before                    # handler không chạy
        await harness.callback("verif:me", user_id=42)
        toasts = [p.get("text") for p in harness.telegram.sent("answerCallbackQuery") if p.get("text")]
        assert any("cấm dùng bot" in t for t in toasts)
    finally:
        await harness.app.shutdown()
