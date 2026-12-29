from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.constants import ChatMemberStatus

from services.scheduler import (process_claimed_expiration, process_claimed_manual_kick_recovery,
                                process_due_verification_reminders, process_pending_kickban_cleanups,
                                reconcile_unready_kickban_cleanups)


class FakeDatabase:
    def __init__(self, *, whitelisted=False, enabled=True, may_begin=True):
        self.whitelisted = whitelisted
        self.enabled = enabled
        self.may_begin = may_begin
        self.finished = []
        self.retries = []
        self.logs = []
        self.phases = []
        self.manual_finished = []
        self.manual_deferred = []
        self.kickban_events = []
        self.cleanup_ready = []
        self.purged = []
        self.order = []
        self.cleanup_finished = []
        self.cleanup_retries = []

    async def get_settings(self, group_id, defaults):
        return {**defaults, "verification_enabled": self.enabled}

    async def is_whitelisted(self, group_id, user_id):
        return self.whitelisted

    async def begin_expiration_kick(self, group_id, user_id, worker_id):
        return self.may_begin

    async def set_kick_phase(self, group_id, user_id, worker_id, phase):
        self.phases.append(phase)

    async def finish_expiration(self, group_id, user_id, worker_id, status, error=None):
        self.finished.append(status)
        self.order.append("finish")
        return True

    async def retry_expiration(self, group_id, user_id, worker_id, attempt, error):
        self.retries.append((attempt, error))

    async def log_action(self, **kwargs):
        self.logs.append(kwargs)

    async def enqueue_kickban_history(self, **kwargs):
        self.kickban_events.append(kwargs)
        self.order.append("history")

    async def mark_kickban_cleanup_ready(self, event_id):
        self.cleanup_ready.append(event_id)
        self.order.append("ready")

    async def purge_kickban_history_event(self, event_id):
        self.purged.append(event_id)
        self.order.append("purge")

    async def purge_member_operational_data(self, group_id, user_id, occurred_at, **kwargs):
        self.purged.append((group_id, user_id, occurred_at, kwargs))

    async def claim_pending_kickban_cleanup(self, worker_id):
        return None

    async def finish_kickban_cleanup(self, event_id, worker_id):
        self.cleanup_finished.append((event_id, worker_id))

    async def retry_kickban_cleanup(self, event_id, worker_id, error):
        self.cleanup_retries.append((event_id, worker_id, error))

    async def finish_manual_kick_recovery(self, request_id, worker_id, status, error=None):
        self.manual_finished.append((request_id, worker_id, status, error))

    async def defer_manual_kick_recovery(self, request_id, worker_id, attempt, error):
        self.manual_deferred.append((request_id, worker_id, attempt, error))

    async def delete_terminal_manual_kick_recovery(self, request_id):
        pass


class FakeBot:
    def __init__(self, status):
        self.status = status
        self.bans = AsyncMock()
        self.unbans = AsyncMock()

    async def get_chat_member(self, group_id, user_id):
        return SimpleNamespace(status=self.status)

    async def ban_chat_member(self, **kwargs):
        await self.bans(**kwargs)

    async def unban_chat_member(self, **kwargs):
        await self.unbans(**kwargs)


@pytest.fixture
def record():
    return {"group_id": -100, "user_id": 77, "attempts": 1}


@pytest.fixture
def settings():
    return SimpleNamespace(verification_enabled=True, verification_hours=24, warning_limit=3,
                           verification_grace_seconds=60)


@pytest.mark.asyncio
async def test_expired_member_is_kicked_once_with_ban_then_unban(record, settings):
    db = FakeDatabase()
    bot = FakeBot(ChatMemberStatus.MEMBER)
    await process_claimed_expiration(bot, db, settings, record, "worker")
    bot.bans.assert_awaited_once_with(chat_id=-100, user_id=77)
    bot.unbans.assert_awaited_once_with(chat_id=-100, user_id=77, only_if_banned=True)
    assert db.finished == ["completed"]
    assert db.kickban_events[0]["action"] == "kick"
    assert db.kickban_events[0]["cleanup_ready"] is False
    assert db.order.index("history") < db.order.index("finish") < db.order.index("ready") < db.order.index("purge")


@pytest.mark.asyncio
async def test_owner_and_admin_are_never_kicked(record, settings):
    for role in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
        db = FakeDatabase()
        bot = FakeBot(role)
        await process_claimed_expiration(bot, db, settings, record, "worker")
        bot.bans.assert_not_awaited()
        assert db.finished == ["protected_admin"]


@pytest.mark.asyncio
async def test_whitelisted_member_is_not_kicked(record, settings):
    db = FakeDatabase(whitelisted=True)
    bot = FakeBot(ChatMemberStatus.MEMBER)
    await process_claimed_expiration(bot, db, settings, record, "worker")
    bot.bans.assert_not_awaited()
    assert db.finished == ["exempt"]


@pytest.mark.asyncio
async def test_left_member_is_not_kicked(record, settings):
    db = FakeDatabase()
    bot = FakeBot(ChatMemberStatus.LEFT)
    await process_claimed_expiration(bot, db, settings, record, "worker")
    bot.bans.assert_not_awaited()
    assert db.finished == ["skipped_left"]


@pytest.mark.asyncio
async def test_disabled_group_does_not_enforce_existing_deadline(record, settings):
    db = FakeDatabase(enabled=False)
    bot = FakeBot(ChatMemberStatus.MEMBER)
    await process_claimed_expiration(bot, db, settings, record, "worker")
    bot.bans.assert_not_awaited()
    assert db.finished == ["disabled"]


@pytest.mark.asyncio
async def test_verified_member_racing_with_claim_is_not_kicked(record, settings):
    db = FakeDatabase(may_begin=False)
    bot = FakeBot(ChatMemberStatus.MEMBER)
    await process_claimed_expiration(bot, db, settings, record, "worker")
    bot.bans.assert_not_awaited()
    assert db.finished == ["not_required"]


@pytest.mark.asyncio
async def test_telegram_failure_is_scheduled_for_retry(record, settings):
    class BrokenBot(FakeBot):
        async def get_chat_member(self, group_id, user_id):
            raise RuntimeError("temporary")

    db = FakeDatabase()
    bot = BrokenBot(ChatMemberStatus.MEMBER)
    await process_claimed_expiration(bot, db, settings, record, "worker")
    assert db.retries == [(1, "RuntimeError")]


@pytest.mark.asyncio
async def test_restart_after_successful_ban_recovers_unban(record, settings):
    record["kick_phase"] = "unban_pending"
    db = FakeDatabase()
    bot = FakeBot(ChatMemberStatus.BANNED)
    await process_claimed_expiration(bot, db, settings, record, "worker")
    bot.bans.assert_not_awaited()
    bot.unbans.assert_awaited_once_with(chat_id=-100, user_id=77, only_if_banned=True)
    assert db.finished == ["completed"]


@pytest.mark.asyncio
async def test_ambiguous_ban_started_never_unbans_a_banned_member(record, settings):
    record["kick_phase"] = "ban_started"
    db = FakeDatabase()
    bot = FakeBot(ChatMemberStatus.BANNED)

    await process_claimed_expiration(bot, db, settings, record, "worker")

    bot.unbans.assert_not_awaited()
    bot.bans.assert_not_awaited()
    assert db.finished == ["uncertain_ban"]
    assert db.logs[-1]["action"] == "verification_expired_ambiguous_ban"


@pytest.mark.asyncio
async def test_second_membership_read_does_not_unban_ambiguous_ban_started(record, settings):
    record["kick_phase"] = "ban_started"

    class ChangesBetweenReads(FakeBot):
        def __init__(self):
            super().__init__(ChatMemberStatus.MEMBER)
            self.reads = 0

        async def get_chat_member(self, group_id, user_id):
            self.reads += 1
            status = ChatMemberStatus.MEMBER if self.reads == 1 else ChatMemberStatus.BANNED
            return SimpleNamespace(status=status)

    db = FakeDatabase()
    bot = ChangesBetweenReads()

    await process_claimed_expiration(bot, db, settings, record, "worker")

    assert bot.unbans.await_count == 0
    assert bot.bans.await_count == 0
    assert db.finished == ["uncertain_ban"]
    assert db.kickban_events[0]["action"] == "uncertain_ban"


@pytest.mark.asyncio
async def test_pending_member_purge_worker_deletes_then_marks_history_complete():
    event = {"event_id": "e1", "group_id": -100, "user_id": 77,
             "timestamp": datetime.now(timezone.utc), "details": {"kick_request_id": "k1"}}
    db = FakeDatabase()
    db.claim_pending_kickban_cleanup = AsyncMock(side_effect=[event, None])

    await process_pending_kickban_cleanups(db, "worker")

    assert db.purged == [(-100, 77, event["timestamp"], {"kick_request_id": "k1"})]
    assert db.cleanup_finished == [("e1", "worker")]
    assert db.cleanup_retries == []


@pytest.mark.asyncio
async def test_pending_member_purge_failure_is_requeued_without_busy_loop():
    event = {"event_id": "e2", "group_id": -100, "user_id": 77,
             "timestamp": datetime.now(timezone.utc), "details": {}}
    db = FakeDatabase()
    db.claim_pending_kickban_cleanup = AsyncMock(return_value=event)
    db.purge_member_operational_data = AsyncMock(side_effect=ConnectionError("offline"))

    await process_pending_kickban_cleanups(db, "worker")

    assert db.cleanup_retries == [("e2", "worker", "ConnectionError")]
    assert db.cleanup_finished == []
    assert db.claim_pending_kickban_cleanup.await_count == 1


@pytest.mark.asyncio
async def test_unready_kickban_cleanup_is_activated_after_terminal_verification_state():
    event = {"event_id": "e3", "group_id": -100, "user_id": 77,
             "action": "kick", "timestamp": datetime.now(timezone.utc)}
    db = SimpleNamespace(
        list_unready_kickban_cleanups=AsyncMock(return_value=[event]),
        get_verification_record=AsyncMock(return_value={"kick_status": "completed"}),
        mark_kickban_cleanup_ready=AsyncMock(),
    )

    await reconcile_unready_kickban_cleanups(db)

    db.mark_kickban_cleanup_ready.assert_awaited_once_with("e3")


@pytest.mark.asyncio
async def test_unban_pending_member_is_completed_without_kicking_again(record, settings):
    record["kick_phase"] = "unban_pending"
    db = FakeDatabase()
    bot = FakeBot(ChatMemberStatus.MEMBER)

    await process_claimed_expiration(bot, db, settings, record, "worker")

    bot.bans.assert_not_awaited()
    bot.unbans.assert_not_awaited()
    assert db.finished == ["completed"]


@pytest.mark.asyncio
async def test_preexisting_manual_ban_is_not_undone(record, settings):
    db = FakeDatabase()
    bot = FakeBot(ChatMemberStatus.BANNED)
    await process_claimed_expiration(bot, db, settings, record, "worker")
    bot.unbans.assert_not_awaited()
    assert db.finished == ["already_banned"]


@pytest.mark.asyncio
async def test_pending_unban_is_recovered_even_if_group_verification_was_disabled(record, settings):
    record["kick_phase"] = "unban_pending"
    db = FakeDatabase(enabled=False)
    bot = FakeBot(ChatMemberStatus.BANNED)
    await process_claimed_expiration(bot, db, settings, record, "worker")
    bot.unbans.assert_awaited_once_with(chat_id=-100, user_id=77, only_if_banned=True)
    assert db.finished == ["completed"]


@pytest.mark.asyncio
async def test_manual_kick_recovery_unbans_confirmed_pending_unban():
    db = FakeDatabase()
    bot = FakeBot(ChatMemberStatus.BANNED)
    record = {"request_id": "kick:1", "group_id": -100, "user_id": 77,
              "phase": "unban_pending", "attempts": 1}

    await process_claimed_manual_kick_recovery(bot, db, record, "worker")

    bot.unbans.assert_awaited_once_with(chat_id=-100, user_id=77, only_if_banned=True)
    assert db.manual_finished[0][2] == "completed"
    assert db.logs[0]["event_id"] == "manual-kick-recovery:kick:1:completed"


@pytest.mark.asyncio
async def test_manual_kick_recovery_never_unbans_ambiguous_ban_started():
    db = FakeDatabase()
    bot = FakeBot(ChatMemberStatus.BANNED)
    record = {"request_id": "kick:2", "group_id": -100, "user_id": 77,
              "phase": "ban_started", "attempts": 1}

    await process_claimed_manual_kick_recovery(bot, db, record, "worker")

    bot.unbans.assert_not_awaited()
    assert db.manual_finished[0][2] == "uncertain_ban"
    assert db.logs[0]["action"] == "manual_kick_ambiguous_ban"


@pytest.mark.asyncio
async def test_manual_kick_recovery_retries_temporary_member_lookup_failure():
    db = FakeDatabase()
    bot = FakeBot(ChatMemberStatus.BANNED)
    bot.get_chat_member = AsyncMock(side_effect=RuntimeError("temporary"))
    record = {"request_id": "kick:3", "group_id": -100, "user_id": 77,
              "phase": "unban_pending", "attempts": 2}

    await process_claimed_manual_kick_recovery(bot, db, record, "worker")

    assert db.manual_deferred == [("kick:3", "worker", 2, "RuntimeError")]
    assert db.manual_finished == []


@pytest.mark.asyncio
async def test_due_verification_reminder_is_sent_only_to_user_and_marked_sent():
    record = {"group_id": -100, "user_id": 77, "group_name": "Nhóm riêng",
              "reminder_minutes": 15,
              "deadline": datetime.now(timezone.utc) + timedelta(minutes=15),
              "verification_status": "pending", "reminder_claimed_by": "worker"}

    class ReminderDatabase:
        def __init__(self):
            self.claims = 0
            self.finished = []

        async def claim_due_verification_reminder(self, worker_id):
            self.claims += 1
            return record if self.claims == 1 else None

        async def get_verification_record(self, group_id, user_id):
            return record

        async def finish_verification_reminder(self, group_id, user_id, worker_id, status, error=None):
            self.finished.append((group_id, user_id, worker_id, status, error))

    db = ReminderDatabase()
    bot = SimpleNamespace(send_message=AsyncMock())

    await process_due_verification_reminders(bot, db, "worker")

    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs["chat_id"] == 77
    assert "Nhóm riêng" in bot.send_message.await_args.kwargs["text"]
    assert "15 phút trước hạn" in bot.send_message.await_args.kwargs["text"]
    assert db.finished == [(-100, 77, "worker", "sent", None)]


@pytest.mark.asyncio
async def test_unopened_private_chat_gets_short_reminder_in_the_group():
    from telegram.error import Forbidden

    deadline = datetime.now(timezone.utc) + timedelta(minutes=15)
    record = {"group_id": -100, "user_id": 77, "username": "tester", "group_name": "Nhóm riêng",
              "reminder_minutes": 15, "deadline": deadline,
              "verification_status": "pending", "reminder_claimed_by": "worker"}

    class ReminderDatabase:
        def __init__(self):
            self.claims = 0
            self.finished = []

        async def claim_due_verification_reminder(self, worker_id):
            self.claims += 1
            return record if self.claims == 1 else None

        async def get_verification_record(self, group_id, user_id):
            return record

        async def finish_verification_reminder(self, group_id, user_id, worker_id, status, error=None):
            self.finished.append((group_id, user_id, worker_id, status, error))

    db = ReminderDatabase()
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[
        Forbidden("Forbidden: bot was blocked by the user"), None,
    ]))

    await process_due_verification_reminders(bot, db, "worker")

    assert bot.send_message.await_count == 2
    private, group = [call.kwargs for call in bot.send_message.await_args_list]
    assert private["chat_id"] == 77
    assert group["chat_id"] == -100
    assert '@tester' in group["text"] and "tg://user?id=77" in group["text"]
    assert "15 phút" in group["text"] and "bị loại khỏi nhóm" in group["text"]
    assert group["parse_mode"] == "HTML"
    assert db.finished == [(-100, 77, "worker", "unavailable", "private_chat_unavailable")]
