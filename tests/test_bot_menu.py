from unittest.mock import AsyncMock

import pytest
from telegram import (
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
)
from telegram.error import BadRequest

from bot import apply_bot_name, configure_command_menu


@pytest.mark.asyncio
async def test_command_menu_limits_management_commands_to_owner_private_chat():
    bot = AsyncMock()

    await configure_command_menu(bot, owner_id=123456)

    assert bot.set_my_commands.await_count == 3
    calls = bot.set_my_commands.await_args_list
    by_scope = {call.kwargs["scope"].__class__: call for call in calls}

    private_commands = {command.command for command in by_scope[BotCommandScopeAllPrivateChats].args[0]}
    group_commands = {command.command for command in by_scope[BotCommandScopeAllGroupChats].args[0]}
    owner_call = by_scope[BotCommandScopeChat]
    owner_commands = {command.command for command in owner_call.args[0]}

    assert private_commands == {"start", "help"}
    assert group_commands == {"start", "help", "verification", "tocao", "noiquy", "tu_tien", "diem_danh"}
    assert {"ban", "verification_on", "moderator_add", "sendto", "logs"}.isdisjoint(group_commands)
    assert {"ban", "verification", "moderator_add", "sendto", "logs"} <= owner_commands
    assert {"verification_on", "verification_off", "my_verification"}.isdisjoint(owner_commands)
    assert owner_call.kwargs["scope"].chat_id == 123456


@pytest.mark.asyncio
async def test_command_menu_without_owner_does_not_publish_management_commands():
    bot = AsyncMock()

    await configure_command_menu(bot, owner_id=None)

    assert bot.set_my_commands.await_count == 2
    all_public_commands = {
        command.command
        for call in bot.set_my_commands.await_args_list
        for command in call.args[0]
    }
    assert all_public_commands == {"start", "help", "verification", "tocao", "noiquy", "tu_tien", "diem_danh"}
    assert "ban" not in all_public_commands
    assert "verification_on" not in all_public_commands


@pytest.mark.asyncio
async def test_admin_menu_is_sent_only_to_the_configured_owner_chat():
    owner_id = 987654321
    bot = AsyncMock()

    await configure_command_menu(bot, owner_id=owner_id)

    owner_scoped_calls = [
        call for call in bot.set_my_commands.await_args_list
        if isinstance(call.kwargs["scope"], BotCommandScopeChat)
    ]
    assert len(owner_scoped_calls) == 1
    owner_call = owner_scoped_calls[0]
    assert owner_call.kwargs["scope"].chat_id == owner_id

    owner_commands = {command.command for command in owner_call.args[0]}
    expected_admin_commands = {
        "status", "info", "userinfo", "sendto", "cancel_sendto", "ban", "unban",
        "kick", "mute", "unmute", "warn", "unwarn", "kickban_history",
        "moderator_add", "moderator_remove", "warning_limit", "stats", "logs",
    }
    assert expected_admin_commands <= owner_commands
    assert "verification" in owner_commands

    public_commands = {
        command.command
        for call in bot.set_my_commands.await_args_list
        if isinstance(call.kwargs["scope"], (BotCommandScopeAllPrivateChats, BotCommandScopeAllGroupChats))
        for command in call.args[0]
    }
    assert expected_admin_commands.isdisjoint(public_commands)


@pytest.mark.asyncio
async def test_bot_name_is_applied_to_telegram_profile():
    bot = AsyncMock()
    bot.set_my_name.return_value = True

    assert await apply_bot_name(bot, " tutienbotpttsh ") is True

    bot.set_my_name.assert_awaited_once_with(name="tutienbotpttsh")


@pytest.mark.asyncio
async def test_bot_name_update_failure_does_not_stop_startup():
    bot = AsyncMock()
    bot.set_my_name.side_effect = BadRequest("invalid name")

    assert await apply_bot_name(bot, "tutienbotpttsh") is False


@pytest.mark.asyncio
async def test_empty_bot_name_is_skipped():
    bot = AsyncMock()

    assert await apply_bot_name(bot, "  ") is False

    bot.set_my_name.assert_not_awaited()
