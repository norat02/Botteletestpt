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
