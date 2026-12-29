from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from handlers.moderation import _audit, _resolve_target, warn


def make_context(args):
    return SimpleNamespace(args=args)


def test_target_from_numeric_id_and_optional_reason():
    update = SimpleNamespace(effective_message=SimpleNamespace(reply_to_message=None))
    assert _resolve_target(update, make_context(["12345", "vi", "phạm"])) == (12345, "vi phạm", None)


def test_target_from_reply():
    target = SimpleNamespace(id=7)
    update = SimpleNamespace(effective_message=SimpleNamespace(
        reply_to_message=SimpleNamespace(from_user=target)
    ))
    assert _resolve_target(update, make_context(["lý", "do"])) == (7, "lý do", None)


def test_missing_or_invalid_target_is_rejected():
    update = SimpleNamespace(effective_message=SimpleNamespace(reply_to_message=None))
    assert _resolve_target(update, make_context([]))[0] is None
    assert "không hợp lệ" in _resolve_target(update, make_context(["@someone"]))[2]


@pytest.mark.asyncio
async def test_warning_limit_read_failure_happens_before_counter_increment(monkeypatch):
    database = SimpleNamespace(
        get_settings=AsyncMock(side_effect=ConnectionError("MongoDB unavailable")),
        add_warning=AsyncMock(return_value=1),
    )
    message = SimpleNamespace(reply_to_message=None, reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_message=message,
        effective_chat=SimpleNamespace(id=-100),
        effective_user=SimpleNamespace(id=7),
    )
    context = SimpleNamespace(
        args=["99"],
        application=SimpleNamespace(bot_data={
            "db": database, "group_defaults": {},
            "settings": SimpleNamespace(warning_limit=3),
        }),
    )
    monkeypatch.setattr("handlers.moderation._check", AsyncMock(return_value=(True, "")))

    with pytest.raises(ConnectionError, match="MongoDB unavailable"):
        await warn(update, context)

    database.add_warning.assert_not_awaited()


@pytest.mark.asyncio
async def test_audit_failure_does_not_raise_after_moderation_action():
    database = SimpleNamespace(log_action=AsyncMock(side_effect=ConnectionError("offline")))
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=-100),
        effective_user=SimpleNamespace(id=7),
    )
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"db": database}))

    history_saved = await _audit(update, context, "ban", 99, "test")

    assert history_saved is False
    database.log_action.assert_awaited_once()
