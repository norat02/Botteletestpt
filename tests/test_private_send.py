import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import NetworkError
from telegram.ext import ApplicationHandlerStop

from handlers import private_send


class FakeDatabase:
    def __init__(self, moderators_by_group=None):
        self.moderators_by_group = moderators_by_group or {}
        self.list_groups = AsyncMock(return_value=[
            {"group_id": -1001, "group_name": "Nhóm A"},
            {"group_id": -1002, "group_name": "Nhóm B"},
        ])
        self.get_group = AsyncMock(return_value={"group_id": -1001, "group_name": "Nhóm A"})
        self.get_settings = AsyncMock(side_effect=self._get_settings)

    async def _get_settings(self, group_id, defaults):
        return {**defaults, "moderators": self.moderators_by_group.get(group_id, [])}


def make_update(*, user_id=7, callback_data=None, message=None, chat_type=ChatType.PRIVATE, chat_id=None):
    message = message or SimpleNamespace(
        reply_text=AsyncMock(), chat_id=user_id, message_id=55, media_group_id=None
    )
    callback = None
    if callback_data is not None:
        callback = SimpleNamespace(
            data=callback_data,
            message=message,
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=chat_id if chat_id is not None else user_id, type=chat_type),
        effective_message=message,
        callback_query=callback,
    )


def make_context(*, statuses=None, owner_id=7, database=None, moderators_by_group=None):
    statuses = statuses or {}
    tasks = []

    def create_task(coroutine, **_kwargs):
        task = asyncio.create_task(coroutine)
        tasks.append(task)
        return task

    bot = SimpleNamespace(
        get_chat_member=AsyncMock(side_effect=lambda chat_id, user_id: SimpleNamespace(
            status=statuses.get(chat_id, ChatMemberStatus.MEMBER), is_member=True
        )),
        copy_message=AsyncMock(),
        copy_messages=AsyncMock(),
        send_message=AsyncMock(),
    )
    database = database or FakeDatabase(moderators_by_group)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"settings": SimpleNamespace(owner_id=owner_id), "db": database},
            create_task=create_task,
        ),
        bot=bot,
        user_data={},
        tasks=tasks,
    )
    return context, database


def set_session(context, group_id=-1001, group_name="Nhóm A"):
    context.user_data["sendto_session"] = {
        "group_id": group_id,
        "group_name": group_name,
        "expires_at": private_send.monotonic() + 60,
    }


@pytest.mark.asyncio
async def test_only_configured_owner_can_open_send_menu_and_denial_is_sent_by_dm():
    update = make_update(user_id=8)
    context, database = make_context()

    await private_send.send_to(update, context)

    context.bot.send_message.assert_awaited_once_with(
        chat_id=8, text="Bạn không có quyền sử dụng lệnh này."
    )
    update.effective_message.reply_text.assert_not_awaited()
    database.list_groups.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_owner_invoking_sendto_in_group_is_dmed_not_replied_in_group():
    update = make_update(user_id=8, chat_type=ChatType.GROUP)
    context, database = make_context()

    await private_send.send_to(update, context)

    context.bot.send_message.assert_awaited_once_with(
        chat_id=8, text="Bạn không có quyền sử dụng lệnh này."
    )
    update.effective_message.reply_text.assert_not_awaited()
    database.list_groups.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_owner_self_verification_command_passes_owner_gate():
    update = make_update(user_id=8, chat_type=ChatType.GROUP,
                         message=SimpleNamespace(text="/my_verification@CheckShowBot", reply_text=AsyncMock()))
    context, _ = make_context(owner_id=7)

    await private_send.authorize_command(update, context)

    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_owner_personal_reminder_command_passes_owner_gate():
    update = make_update(user_id=8, chat_type=ChatType.GROUP,
                         message=SimpleNamespace(text="/my_verification_reminder 15", reply_text=AsyncMock()))
    context, _ = make_context(owner_id=7)

    await private_send.authorize_command(update, context)

    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_assigned_moderator_command_passes_gate_in_its_group():
    update = make_update(user_id=8, chat_type=ChatType.GROUP, chat_id=-1001,
                         message=SimpleNamespace(text="/ban 99", reply_text=AsyncMock()))
    context, database = make_context(
        owner_id=7, moderators_by_group={-1001: [8]},
    )

    await private_send.authorize_command(update, context)

    database.get_settings.assert_awaited_once_with(-1001, {})
    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_assigned_moderator_command_is_denied_in_another_group():
    update = make_update(user_id=8, chat_type=ChatType.GROUP, chat_id=-1002,
                         message=SimpleNamespace(text="/ban 99", reply_text=AsyncMock()))
    context, database = make_context(
        owner_id=7, moderators_by_group={-1001: [8]},
    )

    with pytest.raises(ApplicationHandlerStop):
        await private_send.authorize_command(update, context)

    database.get_settings.assert_awaited_once_with(-1002, {})
    context.bot.send_message.assert_awaited_once_with(
        chat_id=8, text=private_send.DENIED_TEXT
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("command_text, chat_type", [
    ("/start", ChatType.PRIVATE),
    ("/verification", ChatType.SUPERGROUP),
    ("/help@CheckShowBot", ChatType.GROUP),
])
async def test_non_owner_public_navigation_commands_pass_owner_gate(command_text, chat_type):
    update = make_update(
        user_id=8,
        chat_type=chat_type,
        message=SimpleNamespace(text=command_text, reply_text=AsyncMock()),
    )
    context, _ = make_context(owner_id=7)

    await private_send.authorize_command(update, context)

    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_owner_management_commands_remain_denied():
    update = make_update(user_id=8, chat_type=ChatType.GROUP,
                         message=SimpleNamespace(text="/ban", reply_text=AsyncMock()))
    context, _ = make_context(owner_id=7)

    with pytest.raises(ApplicationHandlerStop):
        await private_send.authorize_command(update, context)

    context.bot.send_message.assert_awaited_once_with(
        chat_id=8, text=private_send.DENIED_TEXT
    )


@pytest.mark.asyncio
async def test_send_menu_only_shows_groups_owner_still_belongs_to():
    update = make_update()
    context, _ = make_context(statuses={-1002: ChatMemberStatus.LEFT})

    await private_send.send_to(update, context)

    markup = update.effective_message.reply_text.await_args.kwargs["reply_markup"]
    callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert "sendto_toggle:-1001" in callbacks
    assert "sendto_toggle:-1002" not in callbacks
    assert len(context.user_data["sendto_menu"]["groups"]) == 1


@pytest.mark.asyncio
async def test_selecting_group_rechecks_owner_membership_and_starts_session():
    update = make_update(callback_data="sendto_select:-1001")
    context, _ = make_context()
    context.user_data["sendto_menu"] = {
        "groups": [{"group_id": -1001, "group_name": "Nhóm A"}],
        "expires_at": private_send.monotonic() + 60,
    }

    await private_send.handle_callback(update, context)

    assert context.user_data["sendto_session"]["group_id"] == -1001
    update.callback_query.edit_message_text.assert_awaited_once()


@pytest.mark.parametrize(
    ("message_fields", "expected_label"),
    [
        ({"photo": [object()], "video": None, "document": None, "text": None}, "ảnh"),
        ({"photo": [], "video": object(), "document": None, "text": None}, "video"),
        ({"photo": [], "video": None, "document": object(), "text": None}, "tài liệu"),
        ({"photo": [], "video": None, "document": None, "text": "Thông báo"}, "văn bản"),
    ],
)
@pytest.mark.asyncio
async def test_allowed_content_is_copied_to_selected_group(message_fields, expected_label):
    message = SimpleNamespace(
        **message_fields, chat_id=7, message_id=99, reply_text=AsyncMock()
    )
    update = make_update(message=message)
    context, _ = make_context()
    set_session(context)

    await private_send.send_content(update, context)

    context.bot.copy_message.assert_awaited_once_with(
        chat_id=-1001, from_chat_id=7, message_id=99
    )
    assert "sendto_session" in context.user_data
    message.reply_text.assert_awaited_once_with(
        "Đã gửi 1 nội dung tới nhóm Nhóm A. Bạn có thể gửi tiếp; dùng /cancel_sendto để kết thúc."
    )


@pytest.mark.asyncio
async def test_ambiguous_copy_failure_closes_session_to_prevent_immediate_duplicate():
    message = SimpleNamespace(
        text="Thông báo", photo=None, video=None, document=None,
        chat_id=7, message_id=99, media_group_id=None, reply_text=AsyncMock(),
    )
    update = make_update(message=message)
    context, _ = make_context()
    set_session(context)
    context.bot.copy_message.side_effect = NetworkError("response lost")

    await private_send.send_content(update, context)

    context.bot.copy_message.assert_awaited_once()
    assert "sendto_session" not in context.user_data
    assert "Kết quả gửi chưa xác định" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_sendto_keeps_session_open_for_multiple_individual_messages():
    context, _ = make_context()
    set_session(context)
    messages = [
        SimpleNamespace(photo=[object()], video=None, document=None, text=None,
                        media_group_id=None, chat_id=7, message_id=100, reply_text=AsyncMock()),
        SimpleNamespace(photo=[], video=object(), document=None, text=None,
                        media_group_id=None, chat_id=7, message_id=101, reply_text=AsyncMock()),
        SimpleNamespace(photo=[], video=None, document=object(), text=None,
                        media_group_id=None, chat_id=7, message_id=102, reply_text=AsyncMock()),
    ]

    for message in messages:
        await private_send.send_content(make_update(message=message), context)

    assert context.bot.copy_message.await_count == 3
    assert "sendto_session" in context.user_data
    assert all("Đã gửi 1 nội dung" in message.reply_text.await_args.args[0] for message in messages)


@pytest.mark.asyncio
async def test_sendto_copies_one_message_to_all_selected_groups():
    message = SimpleNamespace(
        text="Thông báo", photo=None, video=None, document=None,
        chat_id=7, message_id=110, media_group_id=None, reply_text=AsyncMock(),
    )
    context, _ = make_context()
    context.user_data["sendto_session"] = {
        "groups": [
            {"group_id": -1001, "group_name": "Nhóm A"},
            {"group_id": -1002, "group_name": "Nhóm B"},
        ],
        "group_id": -1001,
        "group_name": "Nhóm A",
        "expires_at": private_send.monotonic() + 60,
        "session_id": "multi-group",
    }

    await private_send.send_content(make_update(message=message), context)

    assert context.bot.copy_message.await_count == 2
    assert context.bot.copy_message.await_args_list[0].kwargs["chat_id"] == -1001
    assert context.bot.copy_message.await_args_list[1].kwargs["chat_id"] == -1002
    assert "tới 2 nhóm" in message.reply_text.await_args.args[0]
    assert "sendto_session" in context.user_data


@pytest.mark.asyncio
async def test_sendto_schedule_saves_next_message_without_copying_immediately():
    from datetime import datetime, timezone

    message = SimpleNamespace(
        text="Tin hẹn giờ", photo=None, video=None, document=None,
        chat_id=7, message_id=111, media_group_id=None, reply_text=AsyncMock(),
    )
    context, database = make_context()
    database.create_send_schedule = AsyncMock()
    context.user_data["sendto_session"] = {
        "groups": [
            {"group_id": -1001, "group_name": "Nhóm A"},
            {"group_id": -1002, "group_name": "Nhóm B"},
        ],
        "group_id": -1001, "group_name": "Nhóm A",
        "expires_at": private_send.monotonic() + 60, "session_id": "scheduled",
    }
    context.user_data["sendto_schedule_draft"] = {
        "session_id": "scheduled",
        "run_at": datetime(2026, 12, 20, 15, 30, tzinfo=timezone.utc),
    }

    await private_send.send_content(make_update(message=message), context)

    database.create_send_schedule.assert_awaited_once()
    context.bot.copy_message.assert_not_awaited()
    assert "sendto_schedule_draft" not in context.user_data
    assert "Đã hẹn gửi 1 nội dung tới 2 nhóm" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_sendto_action_menu_works_after_group_menu_is_closed():
    update = make_update(callback_data="sendto_action:now")
    context, _ = make_context()
    set_session(context)

    await private_send.handle_callback(update, context)

    update.callback_query.edit_message_text.assert_awaited_once()
    assert "chế độ gửi ngay" in update.callback_query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
async def test_sendto_copies_album_as_group_and_keeps_session(monkeypatch):
    monkeypatch.setattr(private_send, "ALBUM_SETTLE_SECONDS", 0.001)
    context, _ = make_context()
    set_session(context)
    album_messages = [
        SimpleNamespace(photo=[object()], video=None, document=None, text=None,
                        media_group_id="album-1", chat_id=7, message_id=message_id,
                        reply_text=AsyncMock())
        for message_id in (203, 201, 202)
    ]

    for message in album_messages:
        await private_send.send_content(make_update(message=message), context)
    await asyncio.gather(*context.tasks, return_exceptions=True)

    context.bot.copy_message.assert_not_awaited()
    context.bot.copy_messages.assert_awaited_once_with(
        chat_id=-1001, from_chat_id=7, message_ids=[201, 202, 203]
    )
    assert "sendto_session" in context.user_data
    album_messages[-1].reply_text.assert_awaited_once_with(
        "Đã gửi 3 nội dung tới nhóm Nhóm A. Bạn có thể gửi tiếp; dùng /cancel_sendto để kết thúc."
    )


@pytest.mark.asyncio
async def test_sendto_denies_everyone_by_dm_when_owner_id_is_unconfigured():
    update = make_update(user_id=8)
    context, database = make_context(owner_id=None)

    await private_send.send_to(update, context)

    context.bot.send_message.assert_awaited_once_with(
        chat_id=8, text="Bạn không có quyền sử dụng lệnh này."
    )
    database.list_groups.assert_not_awaited()


@pytest.mark.asyncio
async def test_global_command_gate_denies_non_owner_and_stops_command_dispatch():
    update = make_update(user_id=8, chat_type=ChatType.GROUP)
    context, _ = make_context()

    with pytest.raises(ApplicationHandlerStop):
        await private_send.authorize_command(update, context)

    context.bot.send_message.assert_awaited_once_with(
        chat_id=8, text="Bạn không có quyền sử dụng lệnh này."
    )


@pytest.mark.asyncio
async def test_global_command_gate_allows_configured_owner():
    update = make_update(user_id=7)
    context, _ = make_context()

    await private_send.authorize_command(update, context)

    context.bot.send_message.assert_not_awaited()
