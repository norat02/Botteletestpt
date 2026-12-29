from __future__ import annotations

import logging

from telegram import BotCommand, BotCommandScopeChatMember, Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from utils.permissions import can_moderate
from utils.validators import parse_user_id

logger = logging.getLogger(__name__)

MODERATOR_MENU_COMMANDS = [
    BotCommand("start", "Bắt đầu sử dụng bot"),
    BotCommand("help", "Xem hướng dẫn các lệnh"),
    BotCommand("verification", "Menu xác minh thành viên"),
    BotCommand("mod_help", "Xem quyền và lệnh của moderator nhóm"),
    BotCommand("ban", "Cấm thành viên trong nhóm này"),
    BotCommand("unban", "Gỡ cấm thành viên trong nhóm này"),
    BotCommand("kick", "Mời thành viên rời nhóm này"),
    BotCommand("mute", "Tắt quyền gửi tin nhắn trong nhóm này"),
    BotCommand("unmute", "Mở lại quyền gửi tin nhắn trong nhóm này"),
    BotCommand("warn", "Cảnh cáo thành viên trong nhóm này"),
    BotCommand("unwarn", "Gỡ cảnh cáo trong nhóm này"),
    BotCommand("userinfo", "Xem thông tin thành viên trong nhóm này"),
]

MODERATOR_HELP_TEXT = (
    "LỆNH MODERATOR — CHỈ CÓ HIỆU LỰC TRONG NHÓM ĐƯỢC CHỦ BOT GÁN QUYỀN\n\n"
    "/ban, /unban, /kick — Cấm, gỡ cấm hoặc kick thành viên.\n"
    "/mute <user_id> [phút] [lý do], /unmute <user_id> — Hạn chế hoặc mở lại quyền gửi.\n"
    "/warn <user_id> [lý do], /unwarn <user_id> — Thêm hoặc gỡ cảnh cáo. Đạt ngưỡng cảnh cáo của nhóm có thể tự động kick.\n"
    "/userinfo <user_id> — Xem thông tin thành viên.\n"
    "/mod_help — Xem hướng dẫn này. Có thể reply tin nhắn thay cho user_id.\n\n"
    "Moderator không được đổi cấu hình xác minh, whitelist, ngưỡng cảnh cáo, danh sách moderator, xem báo cáo/log hoặc gửi nội dung tới nhóm."
)


async def moderator_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _change_moderator(update, context, add=True)


async def moderator_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _change_moderator(update, context, add=False)


async def mod_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat = update.effective_message, update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("/mod_help chỉ dùng trong nhóm.")
        return
    allowed, reason = await can_moderate(update, context)
    if not allowed:
        await message.reply_text(reason)
        return
    await message.reply_text(MODERATOR_HELP_TEXT)


async def warning_limit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat = update.effective_message, update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("Lệnh này chỉ dùng trong nhóm.")
        return
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await message.reply_text(reason)
        return
    if not context.args:
        await message.reply_text("Dùng /warning_limit <1-100>.")
        return
    try:
        limit = int(context.args[0])
    except ValueError:
        limit = 0
    if not 1 <= limit <= 100:
        await message.reply_text("Giới hạn phải là số từ 1 đến 100.")
        return
    db = context.application.bot_data["db"]
    await db.update_settings(chat.id, {"warning_limit": limit})
    await db.log_action(group_id=chat.id, moderator_id=update.effective_user.id, target_user_id=None,
                        action="warning_limit_changed", reason=str(limit))
    await message.reply_text(f"Đã đặt ngưỡng kick sau {limit} cảnh cáo.")


async def _sync_moderator_menu(context, group_id: int, user_id: int, *, add: bool) -> bool:
    """A chat-member command scope shows commands only to this assigned moderator."""
    scope = BotCommandScopeChatMember(chat_id=int(group_id), user_id=int(user_id))
    try:
        if add:
            await context.bot.set_my_commands(MODERATOR_MENU_COMMANDS, scope=scope)
        else:
            await context.bot.delete_my_commands(scope=scope)
        return True
    except Exception:
        logger.exception(
            "Không cập nhật được menu moderator group=%s user=%s add=%s",
            group_id, user_id, add,
        )
        return False


async def _change_moderator(update: Update, context: ContextTypes.DEFAULT_TYPE, *, add: bool) -> None:
    message, chat = update.effective_message, update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("Lệnh này chỉ dùng trong nhóm.")
        return
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await message.reply_text(reason)
        return
    if not context.args:
        await message.reply_text("Dùng /moderator_add <user_id> hoặc /moderator_remove <user_id>.")
        return
    user_id = parse_user_id(context.args[0])
    if not user_id:
        await message.reply_text("user_id không hợp lệ.")
        return
    if add:
        member = await context.bot.get_chat_member(chat.id, user_id)
        if member.status not in {"member", "administrator", "creator"}:
            await message.reply_text("Người được chọn phải đang là thành viên của nhóm.")
            return

    db = context.application.bot_data["db"]
    await db.change_moderator(chat.id, user_id, add=add)
    menu_updated = await _sync_moderator_menu(context, chat.id, user_id, add=add)
    action = "moderator_added" if add else "moderator_removed"
    await db.log_action(
        group_id=chat.id, moderator_id=update.effective_user.id, target_user_id=user_id, action=action
    )
    if add:
        result = f"Đã thêm user {user_id} làm moderator riêng cho nhóm này."
        if not menu_updated:
            result += " Quyền đã lưu; menu Telegram chưa cập nhật, có thể dùng /mod_help."
    else:
        result = f"Đã gỡ user {user_id} khỏi danh sách moderator của nhóm này."
        if not menu_updated:
            result += " Quyền đã bị gỡ; Telegram có thể còn hiện menu cũ nhưng lệnh sẽ bị từ chối."
    await message.reply_text(result)


async def night_lock_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/khoadem [bat|tat|dat HH:MM-HH:MM]: khóa chat ban đêm theo giờ Việt Nam."""
    message, chat = update.effective_message, update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("Lệnh này chỉ dùng trong nhóm.")
        return
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await message.reply_text(reason)
        return
    from services.night_lock import DEFAULT_END, DEFAULT_START, parse_window
    from services.security import FALLBACK_DEFAULT

    db = context.application.bot_data["db"]
    settings = await db.get_settings(chat.id, context.application.bot_data.get("group_defaults", {}))
    parts = (message.text or "").split(maxsplit=2)
    action = parts[1].lower() if len(parts) > 1 else ""
    if action in {"bat", "on"}:
        await db.update_settings(chat.id, {"night_lock_enabled": True})
        await message.reply_text(
            f"Đã bật khóa đêm {settings.get('night_lock_start') or DEFAULT_START}–"
            f"{settings.get('night_lock_end') or DEFAULT_END} (giờ VN)."
        )
    elif action in {"tat", "off"}:
        await db.update_settings(chat.id, {"night_lock_enabled": False})
        if settings.get("night_lock_state") == "closed":
            try:
                permissions = (await context.bot.get_chat(chat.id)).permissions or FALLBACK_DEFAULT
            except Exception:
                permissions = FALLBACK_DEFAULT
            await context.bot.set_chat_permissions(chat.id, permissions)
            await db.update_settings(chat.id, {"night_lock_state": "open"})
        await message.reply_text("Đã tắt khóa đêm.")
    elif action == "dat":
        window = parse_window(parts[2] if len(parts) > 2 else "")
        if not window:
            await message.reply_text("Cú pháp: /khoadem dat HH:MM-HH:MM (ví dụ 23:00-06:00).")
            return
        await db.update_settings(chat.id, {"night_lock_start": window[0], "night_lock_end": window[1],
                                           "night_lock_enabled": True})
        await message.reply_text(f"Đã đặt khóa đêm {window[0]}–{window[1]} (giờ VN).")
    else:
        state = "đang bật" if settings.get("night_lock_enabled") else "đang tắt"
        await message.reply_text(
            f"Khóa đêm {state}: {settings.get('night_lock_start') or DEFAULT_START}–"
            f"{settings.get('night_lock_end') or DEFAULT_END} (giờ VN).\n"
            "Dùng /khoadem bat | tat | dat HH:MM-HH:MM."
        )


async def welcome_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/loichao <nội dung> | tat: lời chào riêng từng nhóm, có {name} là tên người mới."""
    message, chat = update.effective_message, update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("Lệnh này chỉ dùng trong nhóm.")
        return
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await message.reply_text(reason)
        return
    db = context.application.bot_data["db"]
    parts = (message.text or "").split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    if not arg:
        settings = await db.get_settings(chat.id, context.application.bot_data.get("group_defaults", {}))
        current = settings.get("welcome_text")
        if current:
            await message.reply_text(f"Lời chào hiện tại:\n{current}")
        else:
            await message.reply_text("Chưa đặt lời chào. Dùng /loichao <nội dung>, có {name} là tên người mới.")
        return
    if arg.lower() in {"tat", "off"}:
        await db.update_settings(chat.id, {"welcome_text": None})
        await message.reply_text("Đã tắt lời chào.")
        return
    if len(arg) > 500:
        await message.reply_text("Lời chào tối đa 500 ký tự.")
        return
    await db.update_settings(chat.id, {"welcome_text": arg})
    await message.reply_text("Đã lưu lời chào. Dùng {name} để chèn tên người mới.")


async def log_channel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/kenh_nhatky [tat]: đặt nhóm hiện tại làm kênh nhật ký mute/kick/ban."""
    message, chat = update.effective_message, update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("Lệnh này chỉ dùng trong nhóm.")
        return
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await message.reply_text(reason)
        return
    db = context.application.bot_data["db"]
    action = (context.args or [""])[0].lower()
    if action in {"tat", "off"}:
        await db.set_log_channel(None)
        await message.reply_text("Đã tắt kênh nhật ký.")
        return
    await db.set_log_channel(chat.id)
    await message.reply_text("Đã đặt nhóm này làm kênh nhật ký mute/kick/ban.")
