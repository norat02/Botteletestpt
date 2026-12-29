from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pymongo.errors import ConnectionFailure

import utils.network as network
from handlers.verification import handle_new_members, verification_exempt
from utils.validators import is_allowed_verification_media, media_is_in_window


def test_photo_and_video_are_accepted():
    assert is_allowed_verification_media(SimpleNamespace(photo=[object()], video=None)) == "photo"
    assert is_allowed_verification_media(SimpleNamespace(photo=None, video=object())) == "video"


def test_text_sticker_animation_and_document_are_rejected():
    for message in [
        SimpleNamespace(text="hello"),
        SimpleNamespace(sticker=object()),
        SimpleNamespace(animation=object()),
        SimpleNamespace(document=object()),
        SimpleNamespace(photo=None, video=None),
    ]:
        assert is_allowed_verification_media(message) is None


def test_deadline_window_is_inclusive_and_uses_join_time():
    joined = datetime(2025, 1, 1, tzinfo=timezone.utc)
    deadline = joined + timedelta(hours=24)
    assert media_is_in_window(joined, joined, deadline)
    assert media_is_in_window(deadline, joined, deadline)
    assert not media_is_in_window(joined - timedelta(seconds=1), joined, deadline)
    assert not media_is_in_window(deadline + timedelta(seconds=1), joined, deadline)


def test_naive_timestamps_are_treated_as_utc():
    joined = datetime(2025, 1, 1)
    assert media_is_in_window(joined + timedelta(hours=1), joined, joined + timedelta(hours=24))


@pytest.mark.asyncio
async def test_new_member_handler_retries_transient_database_read(monkeypatch):
    class FakeDatabase:
        def __init__(self):
            self.settings_calls = 0

        async def get_settings(self, _chat_id, defaults):
            self.settings_calls += 1
            if self.settings_calls == 1:
                raise ConnectionFailure("temporary disconnect")
            return {**defaults, "verification_enabled": False}

        async def save_group(self, _chat, _owner_id):
            return None

        async def is_whitelisted(self, _chat_id, _user_id):
            return False

        async def get_global_ban(self, _user_id):
            return None

        async def get_raid_state(self, _chat_id):
            return None

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(network.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(network.random, "uniform", lambda low, _high: low)

    db = FakeDatabase()
    settings = SimpleNamespace(owner_id=7, verification_enabled=True,
                               verification_hours=24, warning_limit=3, antiraid_enabled=False,
                               antiraid_threshold=8, antiraid_window_seconds=60,
                               antiraid_lockdown_minutes=30, antiraid_verification_minutes=20,
                               suspicion_enabled=False)
    message = SimpleNamespace(
        new_chat_members=[SimpleNamespace(id=9, is_bot=False)],
        message_id=12, date=datetime.now(timezone.utc),
    )
    chat = SimpleNamespace(id=-100, type="supergroup")
    update = SimpleNamespace(effective_message=message, effective_chat=chat)
    context = SimpleNamespace(application=SimpleNamespace(
        bot_data={"db": db, "settings": settings}
    ))

    await handle_new_members(update, context)

    assert db.settings_calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("removed", "expected_reply"),
    [
        (True, "Đã gỡ khỏi whitelist."),
        (False, "ID này không có trong whitelist."),
    ],
)
async def test_verification_exempt_remove_uses_current_group_and_reports_result(
    monkeypatch, removed, expected_reply
):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        "utils.permissions.can_moderate", AsyncMock(return_value=(True, ""))
    )
    db = SimpleNamespace(remove_whitelist=AsyncMock(return_value=removed))
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_message=message,
        effective_chat=SimpleNamespace(id=-100123),
        effective_user=SimpleNamespace(id=7),
    )
    context = SimpleNamespace(
        args=["ReMoVe", "456"],
        application=SimpleNamespace(bot_data={"db": db}),
    )

    await verification_exempt(update, context)

    db.remove_whitelist.assert_awaited_once_with(-100123, 456)
    message.reply_text.assert_awaited_once_with(expected_reply)
