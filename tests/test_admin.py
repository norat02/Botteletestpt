from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.ext import ChatMemberHandler, CommandHandler

from handlers.admin import HELP_TEXT, TELEGRAM_MESSAGE_LIMIT, help_command, split_help_text
from bot import register_handlers


@pytest.mark.asyncio
async def test_help_command_shows_clear_groups_and_sendto_usage():
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    context = SimpleNamespace()

    await help_command(update, context)

    parts = [call.args[0] for call in message.reply_text.await_args_list]
    assert all(len(part) <= TELEGRAM_MESSAGE_LIMIT for part in parts)
    assert len(parts) >= 2
    text = "\n".join(parts)
    assert text == HELP_TEXT
    assert text.startswith("TUTIENBOTPTTSH — HƯỚNG DẪN LỆNH")
    assert "XÁC MINH THÀNH VIÊN" in text
    assert "CẤU HÌNH ADMIN" in text
    assert "QUẢN TRỊ THÀNH VIÊN" in text
    assert "BÁO CÁO VÀ TRẠNG THÁI" in text
    assert "/my_verification" in text
    assert "/my_verification_reminder [1-60]" in text
    assert "mặc định 10" in text
    assert "xác nhận gửi riêng" in text
    assert "/verification_time <giờ>" in text
    assert "/verification_exempt <user_id> [lý do]" in text
    assert "/verification_exempt remove <user_id>" in text
    assert "/mod_help" in text
    assert "/sendto — Chọn nhóm để gửi văn bản, ảnh, video hoặc tài liệu." in text
    assert "/cancel_sendto — Hủy phiên gửi." in text
    assert "/kickban_history [1-20]" in text
    assert "không được Telegram cung cấp" in text


def test_help_text_is_split_under_the_telegram_limit():
    parts = split_help_text()
    assert len(parts) >= 2
    assert all(len(part) <= TELEGRAM_MESSAGE_LIMIT for part in parts)
    assert "\n".join(parts) == HELP_TEXT


def test_help_retains_all_user_requested_command_names():
    commands = [
        "/verification_status", "/verification_on", "/verification_off",
        "/verification_time", "/verification_pending", "/verification_exempt",
        "/warning_limit", "/moderator_add", "/moderator_remove", "/ban", "/unban",
        "/kick", "/mute", "/unmute", "/warn", "/unwarn", "/userinfo",
        "/stats", "/logs", "/status", "/info", "/sendto", "/cancel_sendto",
        "/my_verification", "/my_verification_reminder", "/kickban_history",
        "/tu_tien", "/diem_danh", "/duyet_xacminh", "/giahan_xacminh",
        "/khoadem", "/loichao", "/kenh_nhatky",
    ]
    for command in commands:
        assert command in HELP_TEXT


def test_self_service_commands_are_registered():
    application = SimpleNamespace(add_handler=Mock(), add_error_handler=Mock())

    register_handlers(application)

    commands = {
        command
        for call in application.add_handler.call_args_list
        if isinstance((handler := call.args[0]), CommandHandler)
        for command in handler.commands
    }
    assert {"my_verification", "my_verification_reminder", "verification"} <= commands
    assert "kickban_history" in commands
    assert "mod_help" in commands
    assert any(isinstance(call.args[0], ChatMemberHandler) for call in application.add_handler.call_args_list)
