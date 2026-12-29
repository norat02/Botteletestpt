from unittest.mock import AsyncMock

import pytest
from telegram.error import NetworkError

import utils.network as network
from services.telegram_service import remove_member


@pytest.mark.asyncio
async def test_manual_kick_retries_unban_after_transient_network_failure(monkeypatch):
    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(network.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(network.random, "uniform", lambda low, _high: low)
    bot = type("FakeBot", (), {})()
    bot.ban_chat_member = AsyncMock()
    bot.unban_chat_member = AsyncMock(side_effect=[NetworkError("response lost"), None])

    await remove_member(bot, -100, 77)

    bot.ban_chat_member.assert_awaited_once_with(chat_id=-100, user_id=77)
    assert bot.unban_chat_member.await_count == 2
    bot.unban_chat_member.assert_awaited_with(
        chat_id=-100, user_id=77, only_if_banned=True
    )


@pytest.mark.asyncio
async def test_manual_kick_reports_if_unban_has_a_permanent_error(monkeypatch):
    async def fake_sleep(_seconds):
        pytest.fail("Permanent Telegram error must not be retried")

    monkeypatch.setattr(network.asyncio, "sleep", fake_sleep)
    bot = type("FakeBot", (), {})()
    bot.ban_chat_member = AsyncMock()
    bot.unban_chat_member = AsyncMock(side_effect=ValueError("permission revoked"))

    with pytest.raises(RuntimeError, match="thành viên có thể vẫn bị cấm"):
        await remove_member(bot, -100, 77)

    bot.ban_chat_member.assert_awaited_once()
    bot.unban_chat_member.assert_awaited_once()


class FakeRecoveryDatabase:
    def __init__(self):
        self.phases = []
        self.finished = []
        self.deferred = []
        self.history = []
        self.purges = []

    async def start_manual_kick(self, request_id, group_id, user_id, reason=None, actor_id=None):
        return {"request_id": request_id, "status": "processing"}, True

    async def set_manual_kick_phase(self, request_id, worker_id, phase):
        self.phases.append((request_id, phase))
        return True

    async def finish_manual_kick_recovery(self, request_id, worker_id, status, error=None):
        self.finished.append((request_id, worker_id, status, error))

    async def enqueue_kickban_history(self, **kwargs):
        self.history.append(kwargs)

    async def purge_kickban_history_event(self, event_id):
        self.purges.append(event_id)

    async def delete_terminal_manual_kick_recovery(self, request_id):
        pass

    async def defer_manual_kick_recovery(self, request_id, worker_id, attempt, error):
        self.deferred.append((request_id, worker_id, attempt, error))


@pytest.mark.asyncio
async def test_persistent_manual_kick_records_unban_phase_and_completion():
    bot = type("FakeBot", (), {})()
    bot.ban_chat_member = AsyncMock()
    bot.unban_chat_member = AsyncMock()
    db = FakeRecoveryDatabase()

    await remove_member(bot, -100, 77, db=db, request_id="kick:4")

    assert db.phases == [("kick:4", "unban_pending")]
    assert db.finished == [("kick:4", "kick:4", "completed", None)]
    assert db.deferred == []
    assert db.history[0]["event_id"] == "manual-kick:kick:4"
    assert db.history[0]["action"] == "kick"
    assert db.purges == ["manual-kick:kick:4"]


@pytest.mark.asyncio
async def test_persistent_manual_kick_defers_after_unban_error(monkeypatch):
    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(network.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(network.random, "uniform", lambda low, _high: low)
    bot = type("FakeBot", (), {})()
    bot.ban_chat_member = AsyncMock()
    bot.unban_chat_member = AsyncMock(side_effect=NetworkError("response lost"))
    db = FakeRecoveryDatabase()

    with pytest.raises(RuntimeError, match="scheduler khôi phục"):
        await remove_member(bot, -100, 77, db=db, request_id="kick:5")

    assert db.phases == [("kick:5", "unban_pending")]
    assert db.deferred == [("kick:5", "kick:5", 1, "NetworkError")]
    assert bot.unban_chat_member.await_count == 3


@pytest.mark.asyncio
async def test_persistent_manual_kick_marks_ban_request_ambiguous_without_unban():
    bot = type("FakeBot", (), {})()
    bot.ban_chat_member = AsyncMock(side_effect=NetworkError("response lost"))
    bot.unban_chat_member = AsyncMock()
    db = FakeRecoveryDatabase()

    with pytest.raises(RuntimeError, match="Kết quả ban chưa rõ"):
        await remove_member(bot, -100, 77, db=db, request_id="kick:6")

    assert db.phases == []
    assert db.deferred == [("kick:6", "kick:6", 1, "NetworkError")]
    bot.unban_chat_member.assert_not_awaited()
