"""Cổng chống spam lệnh: chạy trước mọi handler khác (group -2) và chặn người dùng gửi lệnh/bấm nút quá nhanh."""
from __future__ import annotations

import logging

from telegram import Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes

from utils.helpers import mention, user_label
from utils.permissions import can_moderate
from utils.ratelimit import RateLimiter

logger = logging.getLogger(__name__)

GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
MODERATOR_EXEMPT_SECONDS = 300
OWNER_ALERT_STRIKES = 3


def get_limiter(context: ContextTypes.DEFAULT_TYPE) -> RateLimiter:
    bot_data = context.application.bot_data
    limiter = bot_data.get("rate_limiter")
    if limiter is None:
        limiter = bot_data["rate_limiter"] = RateLimiter.from_settings(bot_data["settings"])
    return limiter


async def command_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message:
        return
    token = (message.text or message.caption or "").split(maxsplit=1)
    if token and "@" in token[0]:
        addressed = token[0].split("@", 1)[1].lower()
        if addressed != (getattr(context.bot, "username", None) or "").lower():
            return  # lệnh gửi cho bot khác trong cùng nhóm: không phải việc của ta
    await _gate(update, context, "command")


async def callback_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _gate(update, context, "callback")


async def _gate(update: Update, context: ContextTypes.DEFAULT_TYPE, kind: str) -> None:
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat or user.is_bot:
        return
    owner_id = context.application.bot_data["settings"].owner_id
    if owner_id is not None and int(user.id) == int(owner_id):
        return
    limiter = get_limiter(context)
    decision = limiter.check(kind, int(user.id), int(chat.id)) if limiter.enabled else None
    if decision is not None and not decision.allowed:
        if decision.over_limit:
            # Moderator của nhóm thường gõ nhiều lệnh liên tiếp; chỉ kiểm tra khi thực sự vượt ngưỡng
            # (không tốn truy vấn DB cho người dùng bình thường hay người đã bị khóa).
            if chat.type in GROUP_TYPES and (await can_moderate(update, context))[0]:
                limiter.exempt(int(user.id), MODERATOR_EXEMPT_SECONDS)
                return
            decision = limiter.block(int(user.id))
            logger.info("Khóa %s của user %s trong %ss (lần %s) tại chat %s",
                        kind, user.id, decision.retry_after, decision.strikes, chat.id)
        await _enforce(update, context, kind, decision, limiter)
        raise ApplicationHandlerStop
    # Chỉ người chưa bị khóa tốc độ mới cần hỏi DB danh sách đen: người đang bị khóa không tốn truy vấn.
    if await _is_blacklisted(context, int(user.id)):
        if kind == "callback" and update.callback_query is not None:
            await update.callback_query.answer("Bạn đã bị cấm dùng bot.", show_alert=True)
        raise ApplicationHandlerStop


async def _is_blacklisted(context, user_id: int) -> bool:
    try:
        return await context.application.bot_data["db"].get_global_ban(user_id) is not None
    except Exception:  # lỗi DB không được làm tê liệt mọi lệnh
        logger.exception("Không kiểm tra được danh sách đen cho user %s", user_id)
        return False


async def _enforce(update, context, kind: str, decision, limiter: RateLimiter) -> None:
    user, chat = update.effective_user, update.effective_chat
    if kind == "callback":
        query = update.callback_query
        if query is not None:
            text = (f"Bạn thao tác quá nhanh, tạm khóa {decision.retry_after} giây." if decision.new_block
                    else f"Bạn thao tác quá nhanh, thử lại sau {decision.retry_after} giây."
                    if not decision.silent else None)
            try:
                await query.answer(text)
            except TelegramError:
                logger.debug("Không trả lời được callback bị giới hạn tốc độ")
        if decision.new_block:
            await _alert_owner(context, limiter, user, chat, decision)
        return

    if decision.silent:
        return  # van an toàn theo nhóm: không phản hồi để không làm bão tin nhắn tệ hơn
    message = update.effective_message
    if decision.new_block:
        text = (f"{mention(user.id, user_label(user))} dùng lệnh quá nhanh, "
                f"tạm khóa lệnh {decision.retry_after} giây.")
        try:
            if chat.type in GROUP_TYPES:
                await context.bot.send_message(chat_id=chat.id, text=text, parse_mode=ParseMode.HTML)
            elif message is not None:
                await message.reply_text(text, parse_mode=ParseMode.HTML)
        except TelegramError:
            logger.debug("Không gửi được thông báo khóa lệnh")
        await _alert_owner(context, limiter, user, chat, decision)
    if decision.delete_message and message is not None and chat.type in GROUP_TYPES:
        if limiter.can_delete_in(int(chat.id)):
            try:
                await message.delete()
            except (Forbidden, BadRequest):
                limiter.mark_cannot_delete(int(chat.id))   # thiếu quyền xóa tin: thôi thử trong một lúc
            except TelegramError:
                logger.debug("Không xóa được tin lệnh bị chặn")


async def _alert_owner(context, limiter: RateLimiter, user, chat, decision) -> None:
    owner_id = context.application.bot_data["settings"].owner_id
    if owner_id is None or decision.strikes < OWNER_ALERT_STRIKES or not limiter.should_alert_owner(int(user.id)):
        return
    where = getattr(chat, "title", None) or "chat riêng"
    try:
        await context.bot.send_message(
            chat_id=int(owner_id),
            text=(f"Cảnh báo spam lệnh: {user_label(user)} (ID {user.id}) đã bị khóa lệnh lần thứ "
                  f"{decision.strikes} ({decision.retry_after} giây) tại {where}.\n"
                  "Dùng /mute hoặc /ban nếu cần xử lý."),
        )
    except TelegramError:
        logger.debug("Không gửi được cảnh báo spam cho chủ bot")
