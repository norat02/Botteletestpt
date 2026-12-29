from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import NetworkError

import utils.network as network
from utils.permissions import can_moderate, get_live_member, is_protected_target, require_owner


class FakeBot:
    def __init__(self, statuses=None):
        self.statuses = statuses or {}
        self.calls = []

    async def get_chat_member(self, chat_id, user_id):
        self.calls.append((chat_id, user_id))
        return SimpleNamespace(status=self.statuses[user_id])


class FakeMessage:
    def __init__(self):
        self.reply_text = _async_noop
        self.replies = []

    async def _reply(self, text):
        self.replies.append(text)


async def _async_noop(text):
    return None


def make_update(user_id, chat_type=ChatType.GROUP, chat_id=-1):
    message = FakeMessage()
    message.reply_text = message._reply
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_message=message,
    )


def make_context(owner_id, bot=None, group_moderators=None, db_error=None):
    group_moderators = group_moderators or {}

    async def get_settings(group_id, defaults):
        if db_error:
            raise db_error
        return {**defaults, "moderators": group_moderators.get(group_id, [])}

    db = SimpleNamespace(get_settings=AsyncMock(side_effect=get_settings))
    return SimpleNamespace(
        bot=bot or FakeBot(),
        application=SimpleNamespace(bot_data={
            "settings": SimpleNamespace(owner_id=owner_id),
            "db": db,
            "group_defaults": {},
        }),
    )


@pytest.mark.asyncio
async def test_configured_owner_can_use_group_admin_commands_without_role_lookup():
    update = make_update(7)
    context = make_context(7)
    db = context.application.bot_data["db"]

    assert await can_moderate(update, context) == (True, "owner")
    db.get_settings.assert_not_awaited()
    assert await require_owner(update, context)


@pytest.mark.asyncio
async def test_telegram_group_admin_is_denied_when_not_owner_or_assigned_moderator():
    update = make_update(10)
    bot = FakeBot({10: ChatMemberStatus.ADMINISTRATOR})
    context = make_context(7, bot)

    allowed, message = await can_moderate(update, context)

    assert not allowed
    assert "OWNER_ID" in message and "moderator" in message
    assert bot.calls == []


@pytest.mark.asyncio
async def test_unassigned_group_member_is_denied():
    update = make_update(44)
    context = make_context(7)

    allowed, message = await can_moderate(update, context)

    assert not allowed
    assert "moderator" in message


@pytest.mark.asyncio
async def test_assigned_moderator_is_allowed_only_in_assigned_group():
    update = make_update(44, chat_id=-1001)
    context = make_context(7, group_moderators={-1001: [44]})

    assert await can_moderate(update, context) == (True, "moderator")


@pytest.mark.asyncio
async def test_moderator_assignment_does_not_grant_access_to_another_group():
    update = make_update(44, chat_id=-1001)
    context = make_context(7, group_moderators={-1002: [44]})

    allowed, reason = await can_moderate(update, context)

    assert not allowed
    assert "moderator" in reason


@pytest.mark.asyncio
async def test_group_moderator_cannot_use_owner_only_configuration_permission():
    update = make_update(44, chat_id=-1001)
    context = make_context(7, group_moderators={-1001: [44]})

    allowed, reason = await can_moderate(update, context, permission="admin")

    assert not allowed
    assert "Chỉ OWNER_ID" in reason
    context.application.bot_data["db"].get_settings.assert_not_awaited()


@pytest.mark.asyncio
async def test_moderator_permission_check_fails_closed_when_database_is_unavailable():
    update = make_update(44)
    context = make_context(7, db_error=ConnectionError("MongoDB unavailable"))

    allowed, reason = await can_moderate(update, context)

    assert not allowed
    assert "Không thể xác minh" in reason


@pytest.mark.asyncio
async def test_no_owner_configured_disables_moderator_permissions():
    update = make_update(44)
    context = make_context(None, group_moderators={-1: [44]})

    allowed, message = await can_moderate(update, context)

    assert not allowed
    assert "OWNER_ID" in message
    assert not await require_owner(update, context)
    assert "chưa cấu hình OWNER_ID" in update.effective_message.replies[-1]
    context.application.bot_data["db"].get_settings.assert_not_awaited()


@pytest.mark.asyncio
async def test_private_admin_command_does_not_pass_group_moderation_check():
    update = make_update(7, ChatType.PRIVATE)
    context = make_context(7)

    allowed, message = await can_moderate(update, context)

    assert not allowed
    assert "chỉ dùng trong nhóm" in message


@pytest.mark.asyncio
async def test_owner_and_admin_are_protected_targets():
    bot = FakeBot({1: ChatMemberStatus.OWNER, 2: ChatMemberStatus.ADMINISTRATOR})
    assert (await is_protected_target(bot, -1, 1)) == (True, "Chủ nhóm")
    assert (await is_protected_target(bot, -1, 2)) == (True, "Quản trị viên")


@pytest.mark.asyncio
async def test_get_live_member_retries_transient_telegram_network_error(monkeypatch):
    class FlakyBot:
        def __init__(self):
            self.calls = 0

        async def get_chat_member(self, chat_id, user_id):
            self.calls += 1
            if self.calls == 1:
                raise NetworkError("temporary disconnect")
            return SimpleNamespace(status=ChatMemberStatus.MEMBER)

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(network.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(network.random, "uniform", lambda low, _high: low)
    bot = FlakyBot()

    member = await get_live_member(bot, -100, 77)

    assert member.status == ChatMemberStatus.MEMBER
    assert bot.calls == 2


@pytest.mark.asyncio
async def test_malformed_moderator_storage_fails_closed():
    update = make_update(44, chat_id=-1001)
    context = make_context(7, group_moderators={-1001: {"unexpected": 44}})

    allowed, reason = await can_moderate(update, context)

    assert not allowed
    assert "Không thể xác minh" in reason
