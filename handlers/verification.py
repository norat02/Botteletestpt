from __future__ import annotations

import asyncio
import logging
from datetime import timezone
from time import monotonic

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from services import rules, security
from utils.helpers import as_utc, format_vn, mention, user_label, utc_now
from utils.network import is_ambiguous_network_error, retry_network_call
from utils.validators import is_allowed_verification_media, media_is_in_window

logger = logging.getLogger(__name__)

# Nút trong tin nhắc ngắn ở nhóm để mở lại yêu cầu "chỉ hiện với bạn" khi tin đó không tới.
PROMPT_CALLBACK_PATTERN = r"^verif:show:\d+$"


async def _retry_database_operation(operation, label: str):
    """Retry bounded network failures for idempotent verification DB reads/upserts only."""
    return await retry_network_call(
        operation, label=label, max_attempts=6, initial_delay=1.0, max_delay=15.0,
    )


def group_defaults(context: ContextTypes.DEFAULT_TYPE) -> dict:
    settings = context.application.bot_data["settings"]
    return {"verification_enabled": settings.verification_enabled,
            "verification_hours": settings.verification_hours,
            "warning_limit": settings.warning_limit,
            "moderators": [], "other_settings": {}}


async def _group_settings_for(context: ContextTypes.DEFAULT_TYPE, chat) -> dict:
    db = context.application.bot_data["db"]
    app_settings = context.application.bot_data["settings"]
    defaults = group_defaults(context)
    group_settings = await _retry_database_operation(
        lambda: db.get_settings(chat.id, defaults), "Đọc cài đặt xác minh"
    )
    await _retry_database_operation(
        lambda: db.save_group(chat, app_settings.owner_id), "Lưu thông tin nhóm"
    )
    return group_settings


async def _send_prompt(context: ContextTypes.DEFAULT_TYPE, chat, user, text: str) -> None:
    """Gửi yêu cầu xác minh dạng tin "chỉ hiện với bạn" cho đúng thành viên đó."""
    await rules.send_only_to(context.bot, chat.id, user.id, text,
                             parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def _begin_verification(
    context: ContextTypes.DEFAULT_TYPE, chat, user, group_settings: dict, *,
    join_message_id: int | None, joined_at, message=None, confirmed: bool = False,
) -> None:
    db = context.application.bot_data["db"]
    app_settings = context.application.bot_data["settings"]
    if user.is_bot:
        return
    whitelisted = await _retry_database_operation(
        lambda: db.is_whitelisted(chat.id, user.id), "Đọc whitelist xác minh"
    )
    # Sàng lọc bảo mật: danh sách đen toàn cục, chống raid, tài khoản đáng ngờ.
    screen = await security.screen_join(context, chat, user, group_settings, whitelisted=whitelisted)
    if screen.blocked or whitelisted:
        return
    if group_settings.get("rules_gate") and not confirmed:
        await rules.hold(context, chat, user, group_settings)   # xác minh bắt đầu sau khi đồng ý nội quy
        return
    if not group_settings.get("verification_enabled", True) and not screen.strict:
        return
    hours = int(group_settings.get("verification_hours", app_settings.verification_hours))
    window_hours: float = hours
    if screen.window_minutes is not None:
        window_hours = min(hours * 60, screen.window_minutes) / 60
    record, created = await _retry_database_operation(
        lambda: db.add_member_for_verification(
            user=user, chat=chat, owner_id=app_settings.owner_id, hours=window_hours,
            join_message_id=join_message_id, joined_at=joined_at, extra=screen.extra or None,
        ),
        "Lưu yêu cầu xác minh thành viên",
    )
    if not created:
        return
    if not confirmed and group_settings.get("welcome_text"):
        welcome = str(group_settings["welcome_text"]).replace("{name}", user.first_name or "bạn")
        try:
            await context.bot.send_message(chat.id, welcome[:4096])
        except TelegramError:
            logger.info("Không gửi được lời chào nhóm %s", chat.id)
    if screen.extra.get("security_restricted") and not await security.restrict_media_only(context, chat, user):
        # Bot không hạn chế được (thiếu quyền): đừng ghi nhớ là đã hạn chế để khỏi gỡ thừa sau này.
        await db.verification.update_one(
            {"group_id": int(chat.id), "user_id": int(user.id)}, {"$set": {"security_restricted": False}},
        )
    await security.alert_suspicious(context, chat, user, screen)
    if screen.window_minutes is not None:
        window_text = f"{max(1, round(window_hours * 60))} phút"
    else:
        window_text = f"{hours} giờ"
    text = (
        "<b>YÊU CẦU XÁC MINH THÀNH VIÊN</b>\n\n"
        f"{mention(user.id, user_label(user))}, bạn cần gửi ít nhất một ảnh hoặc video trực tiếp trong nhóm "
        f"trong vòng {window_text}.\n\n"
        "Nếu không hoàn thành trước thời hạn, bạn sẽ bị loại khỏi nhóm.\n"
        "Chỉ chấp nhận ảnh Telegram hoặc video Telegram; tin nhắn, URL, sticker, GIF và tệp tài liệu không hợp lệ.\n"
        + (f"{screen.notice} Bạn chỉ gửi được ảnh/video cho tới khi xác minh xong.\n" if screen.strict else "")
        + f"Hạn chót: {format_vn(record['deadline'])}."
    )
    prompt_error: TelegramError | None = None
    try:
        await _send_prompt(context, chat, user, text)
    except TelegramError as exc:
        if is_ambiguous_network_error(exc):
            await _retry_database_operation(
                lambda: db.set_verification_prompt_status(chat.id, user.id, join_message_id, "uncertain"),
                "Đánh dấu kết quả gửi hướng dẫn chưa rõ",
            )
        prompt_error = exc
    # Tin "chỉ hiện với bạn" có thể không tới người đang offline: nhắc ngắn trong nhóm kèm nút mở lại.
    await _send_group_reminder(context, chat, user, record, window_text)
    if prompt_error is not None:
        raise prompt_error
    await _retry_database_operation(
        lambda: db.set_verification_prompt_status(chat.id, user.id, join_message_id, "sent"),
        "Đánh dấu đã gửi hướng dẫn xác minh",
    )


async def _send_group_reminder(
    context: ContextTypes.DEFAULT_TYPE, chat, user, record: dict, window_text: str,
) -> None:
    """Nhắc công khai ngắn gọn trong nhóm, chỉ người mới bấm được nút mở lại yêu cầu."""
    db = context.application.bot_data["db"]
    previous = record.get("prompt_message_id")
    if previous:
        try:
            await context.bot.delete_message(chat.id, previous)
        except TelegramError:
            pass
    try:
        message = await context.bot.send_message(
            chat.id,
            f"{mention(user.id, user_label(user))}, hãy xem yêu cầu xác minh bằng nút bên dưới "
            f"và gửi ảnh hoặc video trong {window_text} để không bị loại khỏi nhóm.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "🛡 Xem yêu cầu xác minh", callback_data=f"verif:show:{user.id}")]]),
        )
    except TelegramError:
        logger.warning("Không gửi được nhắc xác minh trong nhóm %s", chat.id)
        return
    await _retry_database_operation(
        lambda: db.set_verification_group_prompt(chat.id, user.id, record.get("join_message_id"), message.message_id),
        "Lưu tin nhắc xác minh trong nhóm",
    )


async def show_prompt_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bấm nút trong tin nhắc nhóm: gửi lại yêu cầu xác minh dạng "chỉ hiện với bạn"."""
    query = update.callback_query
    if not query or not query.message:
        return
    chat, user = query.message.chat, query.from_user
    target_id = int((query.data or "").rsplit(":", 1)[1])
    if user.id != target_id:
        await query.answer("Nút này dành cho người khác.", show_alert=True)
        return
    db = context.application.bot_data["db"]
    record = await _retry_database_operation(
        lambda: db.get_verification_record(chat.id, user.id), "Đọc yêu cầu xác minh",
    )
    if (not record or record.get("verification_status") != "pending"
            or record.get("kick_status") in {"completed", "exempt", "skipped_left", "protected_admin", "disabled"}):
        await query.answer("Bạn không còn yêu cầu xác minh nào.", show_alert=True)
        return
    deadline = as_utc(record["deadline"])
    if deadline <= utc_now():
        await query.answer("Đã hết hạn xác minh.", show_alert=True)
        return
    text = (
        "<b>YÊU CẦU XÁC MINH THÀNH VIÊN</b>\n\n"
        f"{mention(user.id, user_label(user))}, bạn cần gửi ít nhất một ảnh hoặc video trực tiếp trong nhóm "
        "trước hạn chót.\n\n"
        "Nếu không hoàn thành trước thời hạn, bạn sẽ bị loại khỏi nhóm.\n"
        "Chỉ chấp nhận ảnh Telegram hoặc video Telegram; tin nhắn, URL, sticker, GIF và tệp tài liệu không hợp lệ.\n"
        + ("Bạn chỉ gửi được ảnh/video cho tới khi xác minh xong.\n" if record.get("security_restricted") else "")
        + f"Hạn chót: {format_vn(deadline)}."
    )
    try:
        await rules.send_only_to(
            context.bot, chat.id, user.id, text, callback_id=query.id,
            parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        )
    except TelegramError:
        logger.info("Không gửi lại được yêu cầu xác minh cho user %s", user.id)
        await query.answer("Không gửi được yêu cầu. Hãy gửi ảnh hoặc video trong nhóm.", show_alert=True)
        return
    await query.answer()


async def handle_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return
    group_settings = await _group_settings_for(context, chat)
    for user in message.new_chat_members or []:
        await _begin_verification(
            context, chat, user, group_settings,
            join_message_id=message.message_id, joined_at=message.date, message=message,
        )


def _is_in_chat(member) -> bool:
    if member.status in {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}:
        return True
    return member.status == ChatMemberStatus.RESTRICTED and bool(getattr(member, "is_member", False))


async def handle_member_joined(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Đường dự phòng: nhóm lớn hoặc bot dọn dẹp có thể làm mất tin dịch vụ "vào nhóm".

    Cập nhật chat_member (bot cần là quản trị viên) vẫn báo có người vào. Cả hai đường dùng chung
    một bản ghi xác minh nên không nhắc hai lần.
    """
    event = getattr(update, "chat_member", None)
    if not event or event.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return
    if _is_in_chat(event.old_chat_member) or not _is_in_chat(event.new_chat_member):
        return
    if event.new_chat_member.status not in {ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED}:
        return
    group_settings = await _group_settings_for(context, event.chat)
    await _begin_verification(
        context, event.chat, event.new_chat_member.user, group_settings,
        join_message_id=None, joined_at=event.date, message=None,
    )


HINT_COOLDOWN_SECONDS = 300


async def hint_wrong_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Người đang chờ xác minh gửi ảnh dạng tệp/GIF/video tròn: nhắc gửi ảnh hoặc video trực tiếp."""
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return
    if is_allowed_verification_media(message) is not None:
        return
    hints = context.application.bot_data.setdefault("verification_hint_at", {})
    key = (int(chat.id), int(user.id))
    now = monotonic()
    if now - hints.get(key, -HINT_COOLDOWN_SECONDS) < HINT_COOLDOWN_SECONDS:
        return
    db = context.application.bot_data["db"]
    record = await _retry_database_operation(
        lambda: db.verification.find_one(
            {"group_id": key[0], "user_id": key[1], "verification_status": "pending"}, {"deadline": 1},
        ),
        "Tìm trạng thái xác minh",
    )
    if not record:
        return
    if len(hints) > 1000:
        hints.clear()
    hints[key] = now
    try:
        await rules.send_only_to(
            context.bot, chat.id, user.id,
            f"{mention(user.id, user_label(user))}, tệp, GIF và video tròn không được tính. "
            "Hãy gửi ảnh hoặc video bằng mục Ảnh/Video của Telegram (không chọn gửi dạng Tệp).",
            parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        )
    except TelegramError:
        logger.info("Không gửi được nhắc định dạng xác minh cho user %s", user.id)


async def verify_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return
    media_type = is_allowed_verification_media(message)
    if media_type is None:
        return
    db = context.application.bot_data["db"]
    record = await _retry_database_operation(
        lambda: db.verification.find_one(
            {"group_id": int(chat.id), "user_id": int(user.id), "verification_status": "pending"},
            {"joined_at": 1, "deadline": 1, "security_restricted": 1, "prompt_message_id": 1},
        ),
        "Tìm trạng thái xác minh",
    )
    if not record:
        return
    sent_at = message.date.astimezone(timezone.utc) if message.date.tzinfo else message.date.replace(tzinfo=timezone.utc)
    if not media_is_in_window(sent_at, record["joined_at"], record["deadline"]):
        return
    changed = await _retry_database_operation(
        lambda: db.verify_member(chat.id, user.id, media_type, sent_at, message_id=message.message_id),
        "Cập nhật trạng thái xác minh",
    )
    if not changed:
        return
    if record.get("security_restricted"):
        await security.lift_media_restriction(context, chat, user)   # trả quyền chat sau khi xác minh
    await _retry_database_operation(
        lambda: db.log_action(
            group_id=chat.id, moderator_id=None, target_user_id=user.id,
            action="verification_success", reason=f"Telegram {media_type}",
            event_id=f"verification_success:{chat.id}:{user.id}:{message.message_id}",
        ),
        "Ghi log xác minh thành công",
    )
    try:
        await rules.send_only_to(
            context.bot, chat.id, user.id,
            f"{mention(user.id, user_label(user))} đã xác minh thành công bằng {media_type}.",
            parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        )
    except TelegramError:
        logger.info("Không gửi được xác nhận xác minh cho user %s", user.id)
    if record.get("prompt_message_id"):
        try:
            await context.bot.delete_message(chat.id, record["prompt_message_id"])
        except TelegramError:
            pass


def _remaining_time(deadline, now) -> str:
    seconds = max(0, int((as_utc(deadline) - now).total_seconds()))
    hours, remainder = divmod(seconds, 3600)
    minutes = (remainder + 59) // 60
    if hours:
        return f"{hours} giờ {minutes} phút" if minutes else f"{hours} giờ"
    return f"{max(1, minutes)} phút" if seconds else "đã hết hạn"


async def build_my_verification_text(db, chat_id: int, user_id: int) -> str:
    """Trạng thái xác minh của một người trong một nhóm (dùng chung cho lệnh và menu)."""
    record, reminder_minutes = await asyncio.gather(
        _retry_database_operation(
            lambda: db.get_verification_record(chat_id, user_id), "Đọc trạng thái xác minh cá nhân"
        ),
        _retry_database_operation(
            lambda: db.get_verification_reminder_minutes(chat_id, user_id), "Đọc thời gian nhắc xác minh"
        ),
    )
    now = utc_now()
    if not record:
        result = "Không tìm thấy lượt xác minh của bạn trong nhóm này."
    elif record.get("verification_status") == "verified":
        result = "Bạn đã xác minh thành công trong nhóm này."
    elif record.get("kick_status") == "exempt":
        result = "Bạn được miễn xác minh trong nhóm này."
    elif record.get("verification_status") == "pending":
        deadline = as_utc(record["deadline"])
        if deadline <= now:
            result = ("Bạn chưa xác minh trong nhóm này và hạn chót đã qua. Bot sẽ xử lý lượt xác minh theo cấu hình nhóm.\n"
                      "Hạn chót: " + format_vn(deadline) + ".")
        else:
            remaining = _remaining_time(deadline, now)
            result = (f"Bạn chưa xác minh trong nhóm này.\nCòn {remaining} để gửi ảnh hoặc video Telegram trực tiếp "
                      "trong nhóm.\nHạn chót: " + format_vn(deadline) + ".")
    else:
        result = "Bạn hiện không có lượt xác minh đang chờ trong nhóm này."
    return result + f"\nMốc cảnh báo riêng của bạn: {reminder_minutes} phút trước hạn."


async def my_verification(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return
    if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("Dùng /my_verification trong nhóm cần kiểm tra; kết quả sẽ được gửi riêng.")
        return

    db = context.application.bot_data["db"]
    result = await build_my_verification_text(db, chat.id, user.id)

    try:
        await context.bot.send_message(chat_id=user.id, text=result)
    except TelegramError:
        logger.info("Không thể gửi trạng thái xác minh riêng cho user %s", user.id)
        await message.reply_text("Không gửi được tin riêng. Hãy mở chat với bot, gửi /start rồi thử lại.")


async def my_verification_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return
    if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("Dùng /my_verification_reminder trong nhóm cần cấu hình; xác nhận sẽ được gửi riêng.")
        return

    db = context.application.bot_data["db"]
    if not context.args:
        minutes = await _retry_database_operation(
            lambda: db.get_verification_reminder_minutes(chat.id, user.id),
            "Đọc thời gian nhắc xác minh",
        )
        result = f"Cảnh báo riêng hiện đặt ở {minutes} phút trước hạn. Dùng /my_verification_reminder <1-60> để đổi."
    elif len(context.args) != 1:
        result = "Cú pháp: /my_verification_reminder <1-60> — thời gian tính bằng phút trước hạn."
    else:
        try:
            minutes = int(context.args[0])
        except ValueError:
            minutes = 0
        if not 1 <= minutes <= 60:
            result = "Thời gian cảnh báo phải là số phút từ 1 đến 60."
        else:
            await _retry_database_operation(
                lambda: db.set_verification_reminder_minutes(chat.id, user.id, minutes),
                "Lưu thời gian nhắc xác minh",
            )
            result = f"Đã đặt cảnh báo riêng trước hạn {minutes} phút trong nhóm này."

    try:
        await context.bot.send_message(chat_id=user.id, text=result)
    except TelegramError:
        logger.info("Không thể gửi xác nhận thời gian nhắc riêng cho user %s", user.id)
        await message.reply_text("Không gửi được xác nhận riêng. Hãy mở chat với bot, gửi /start rồi thử lại.")


async def verification_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await update.effective_message.reply_text("Lệnh này chỉ dùng trong nhóm.")
        return
    from utils.permissions import can_moderate
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await update.effective_message.reply_text(reason)
        return
    db = context.application.bot_data["db"]
    values = group_defaults(context)
    settings, pending = await asyncio.gather(
        db.get_settings(chat.id, values),
        db.verification.count_documents({"group_id": chat.id, "verification_status": "pending"}),
    )
    await update.effective_message.reply_text(
        f"Xác minh: {'bật' if settings.get('verification_enabled', True) else 'tắt'}\n"
        f"Thời hạn: {settings.get('verification_hours', 24)} giờ\nĐang chờ: {pending}"
    )


async def verification_on(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from utils.permissions import can_moderate, check_join_gate_rights
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await update.effective_message.reply_text(reason)
        return
    chat = update.effective_chat
    ok, why = await check_join_gate_rights(context.bot, chat.id)
    if not ok:
        await update.effective_message.reply_text(f"Chưa bật được xác minh. {why}")
        return
    await context.application.bot_data["db"].set_verification_enabled(chat.id, True)
    await context.application.bot_data["db"].log_action(group_id=chat.id, moderator_id=update.effective_user.id,
                                                          target_user_id=None, action="verification_enabled")
    await update.effective_message.reply_text("Đã bật xác minh cho nhóm.")


async def verification_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from utils.permissions import can_moderate
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await update.effective_message.reply_text(reason)
        return
    chat = update.effective_chat
    await context.application.bot_data["db"].set_verification_enabled(chat.id, False)
    await context.application.bot_data["db"].log_action(group_id=chat.id, moderator_id=update.effective_user.id,
                                                          target_user_id=None, action="verification_disabled")
    await update.effective_message.reply_text("Đã tắt xác minh. Thành viên đang chờ sẽ không bị kick khi hết hạn.")


async def verification_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from utils.permissions import can_moderate
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await update.effective_message.reply_text(reason)
        return
    chat = update.effective_chat
    db = context.application.bot_data["db"]
    if not context.args:
        current = await db.get_settings(chat.id, group_defaults(context))
        await update.effective_message.reply_text(f"Thời hạn hiện tại: {current.get('verification_hours', 24)} giờ. Dùng /verification_time <1-168> để đổi.")
        return
    try:
        hours = int(context.args[0])
    except ValueError:
        hours = 0
    if not 1 <= hours <= 168:
        await update.effective_message.reply_text("Thời gian phải là số giờ từ 1 đến 168.")
        return
    await db.update_settings(chat.id, {"verification_hours": hours})
    await db.log_action(group_id=chat.id, moderator_id=update.effective_user.id, target_user_id=None,
                        action="verification_time_changed", reason=f"{hours} giờ")
    await update.effective_message.reply_text(f"Đã đặt thời hạn xác minh mới là {hours} giờ. Áp dụng với thành viên tham gia sau thời điểm này.")


async def verification_pending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from utils.permissions import can_moderate
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await update.effective_message.reply_text(reason)
        return
    chat = update.effective_chat
    rows = await context.application.bot_data["db"].list_pending(chat.id, 25)
    if not rows:
        await update.effective_message.reply_text("Không có thành viên nào đang chờ xác minh.")
        return
    lines = ["Đang chờ xác minh:"]
    for item in rows:
        deadline = format_vn(item["deadline"])
        lines.append(f"• {item.get('username') or item['user_id']} — ID {item['user_id']} — hạn {deadline}")
    await update.effective_message.reply_text("\n".join(lines))


async def verification_exempt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from utils.permissions import can_moderate
    from utils.validators import parse_user_id
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await update.effective_message.reply_text(reason)
        return
    chat = update.effective_chat
    db = context.application.bot_data["db"]
    if not context.args:
        await update.effective_message.reply_text("Dùng /verification_exempt <user_id> [lý do] hoặc /verification_exempt remove <user_id>.")
        return
    if context.args[0].lower() == "remove" and len(context.args) >= 2:
        user_id = parse_user_id(context.args[1])
        if not user_id:
            await update.effective_message.reply_text("user_id không hợp lệ.")
            return
        removed = await db.remove_whitelist(chat.id, user_id)
        await update.effective_message.reply_text("Đã gỡ khỏi whitelist." if removed else "ID này không có trong whitelist.")
        return
    user_id = parse_user_id(context.args[0])
    if not user_id:
        await update.effective_message.reply_text("user_id không hợp lệ.")
        return
    reason_text = " ".join(context.args[1:]).strip() or "Miễn xác minh theo quyết định quản trị"
    await db.add_whitelist(chat.id, user_id, reason_text, update.effective_user.id)
    await db.log_action(group_id=chat.id, moderator_id=update.effective_user.id, target_user_id=user_id,
                        action="verification_exempt_added", reason=reason_text)
    await update.effective_message.reply_text(f"Đã miễn xác minh cho user {user_id} trong nhóm này.")


async def _owner_target(update: Update, context: ContextTypes.DEFAULT_TYPE, *, skip_arg: int = 0) -> tuple[int | None, str]:
    from utils.validators import parse_user_id

    message = update.effective_message
    replied = message.reply_to_message.from_user if message and message.reply_to_message else None
    if replied:
        return int(replied.id), ""
    args = context.args or []
    if len(args) > skip_arg:
        target = parse_user_id(args[skip_arg])
        if target:
            return target, ""
        return None, "user_id không hợp lệ."
    return None, "Hãy reply tin nhắn của thành viên hoặc nhập user_id."


async def verify_approve(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/duyet_xacminh [user_id]: chủ bot duyệt tay xác minh cho một thành viên."""
    from types import SimpleNamespace

    from utils.permissions import can_moderate

    message, chat = update.effective_message, update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("Lệnh này chỉ dùng trong nhóm.")
        return
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await message.reply_text(reason)
        return
    target, error = await _owner_target(update, context)
    if error or target is None:
        await message.reply_text(error)
        return
    db = context.application.bot_data["db"]
    record = await db.approve_verification(chat.id, target)
    if not record:
        await message.reply_text(f"User {target} không có lượt xác minh nào đang chờ.")
        return
    if record.get("security_restricted"):
        await security.lift_media_restriction(context, chat, SimpleNamespace(id=target))
    await db.log_action(group_id=chat.id, moderator_id=update.effective_user.id, target_user_id=target,
                        action="verification_approved", reason="Chủ bot duyệt tay")
    if record.get("prompt_message_id"):
        try:
            await context.bot.delete_message(chat.id, record["prompt_message_id"])
        except TelegramError:
            pass
    await message.reply_text(f"Đã duyệt xác minh cho user {target}.")


async def verify_extend(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/giahan_xacminh <giờ> [user_id] hoặc reply: cộng thêm giờ vào hạn xác minh đang chờ."""
    from utils.permissions import can_moderate

    message, chat = update.effective_message, update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("Lệnh này chỉ dùng trong nhóm.")
        return
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await message.reply_text(reason)
        return
    args = context.args or []
    try:
        hours = int(args[0])
    except (IndexError, ValueError):
        hours = 0
    if not 1 <= hours <= 168:
        await message.reply_text("Cú pháp: /giahan_xacminh <1-168> [user_id] hoặc reply tin nhắn thành viên.")
        return
    replied = bool(message.reply_to_message and message.reply_to_message.from_user)
    target, error = await _owner_target(update, context, skip_arg=1 if len(args) > 1 and not replied else 99)
    if error or target is None:
        await message.reply_text(error)
        return
    db = context.application.bot_data["db"]
    record = await db.extend_verification(chat.id, target, hours)
    if not record:
        await message.reply_text(f"User {target} không có lượt xác minh nào đang chờ.")
        return
    await db.log_action(group_id=chat.id, moderator_id=update.effective_user.id, target_user_id=target,
                        action="verification_extended", reason=f"+{hours} giờ")
    await message.reply_text(f"Đã gia hạn xác minh cho user {target} thêm {hours} giờ. Hạn mới: {format_vn(record['deadline'])}.")
