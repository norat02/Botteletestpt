import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest

from services import scheduler
from utils.logger import SecretRedactionFormatter, configure_logging

TOKEN = "9116632684:AAFnPGsr5Pg-F7trMMZHWx4E-WoaBPcqOho"


def make_env(get_chat_member):
    db = SimpleNamespace(
        get_settings=AsyncMock(return_value={"verification_enabled": True}),
        is_whitelisted=AsyncMock(return_value=False),
        finish_expiration=AsyncMock(return_value=True),
        retry_expiration=AsyncMock(), log_action=AsyncMock(),
        begin_expiration_kick=AsyncMock(),
    )
    bot = SimpleNamespace(
        get_chat_member=AsyncMock(side_effect=get_chat_member),
        ban_chat_member=AsyncMock(), unban_chat_member=AsyncMock(),
    )
    settings = SimpleNamespace(verification_enabled=True, verification_hours=24, warning_limit=3)
    record = {"group_id": -1005952539651, "user_id": 8766553631, "attempts": 1}
    return bot, db, settings, record


@pytest.mark.asyncio
async def test_member_not_found_closes_the_deadline_as_left_without_retry():
    bot, db, settings, record = make_env(BadRequest("Member not found"))

    await scheduler.process_claimed_expiration(bot, db, settings, record, "w")

    db.finish_expiration.assert_awaited_once_with(-1005952539651, 8766553631, "w", "skipped_left")
    assert db.log_action.await_args.kwargs["action"] == "verification_expired_left"
    db.retry_expiration.assert_not_awaited()
    bot.ban_chat_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_bad_requests_still_go_through_retry():
    bot, db, settings, record = make_env(BadRequest("Bad request: invalid request"))

    await scheduler.process_claimed_expiration(bot, db, settings, record, "w")

    db.retry_expiration.assert_awaited_once()
    db.finish_expiration.assert_not_awaited()


def test_formatter_redacts_token_inside_telegram_url():
    record = logging.LogRecord(
        "httpx", logging.INFO, __file__, 1,
        'HTTP Request: POST https://api.telegram.org/bot%s/getMe "HTTP/1.1 200 OK"', (TOKEN,), None,
    )
    rendered = SecretRedactionFormatter("%(message)s").format(record)
    assert TOKEN not in rendered and "AAFnPGsr5Pg" not in rendered
    assert "[REDACTED]" in rendered


def test_httpx_request_logs_are_silenced_by_default():
    configure_logging("INFO")
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING
