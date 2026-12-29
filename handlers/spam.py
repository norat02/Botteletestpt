"""Chống spam tin nhắn trùng: cùng một người gửi cùng một nội dung chữ nhiều lần. Ảnh/video không tính.

Lần 1: cảnh cáo, mute 1 giờ, khóa chat thế giới 1 giờ. Lần 2: mute 2 ngày, khóa chat thế giới 3 ngày.
Lần 3: vào danh sách đen toàn cục (ban vĩnh viễn ở mọi nhóm của bot, không dùng được bot nữa).
"""
from __future__ import annotations

import logging
from collections import deque
from datetime import timedelta
from time import monotonic

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes

from handlers.member_reports import NO_PERMISSIONS
from handlers.wordfilters import _norm, is_staff
from services import gban
from services.audit_channel import notify_log_channel
from utils.helpers import user_label, utc_now

logger = logging.getLogger(__name__)

REPEATS = 4          # số tin giống nhau ...
WINDOW = 60.0        # ... trong bấy nhiêu giây thì tính là spam
BURST_GRACE = 10     # tin gửi trước khi lệnh mute kịp có hiệu lực không bị tính thêm một lần phạm
PENALTIES = {1: (timedelta(hours=1), timedelta(hours=1), "mute 1 giờ, khóa chat thế giới 1 giờ"),
             2: (timedelta(days=2), timedelta(days=3), "mute 2 ngày, khóa chat thế giới 3 ngày")}


async def check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.message, update.effective_chat, update.effective_user
    if not message or not user or user.is_bot or message.is_automatic_forward:
        return
    bot_data = context.application.bot_data
    ignore = bot_data.setdefault("spam_ignore", {})
    if user.id in ignore and message.date < ignore[user.id]:
        raise ApplicationHandlerStop   # phần đuôi của đợt spam vừa bị phạt: cũng không cho đi tiếp
    # shortcut: đếm trong RAM, khởi động lại bot thì đếm lại (số lần phạm vẫn lưu trong DB).
    seen = bot_data.setdefault("spam_seen", {})
    if len(seen) > 50_000:
        seen.clear()
    key, now = (chat.id, user.id, _norm(message.text)), monotonic()
    times = seen.setdefault(key, deque(maxlen=REPEATS))
    times.append(now)
    if len(times) < REPEATS or now - times[0] > WINDOW or await is_staff(context, chat.id, user.id):
        return
    times.clear()
    ignore[user.id] = utc_now() + timedelta(seconds=BURST_GRACE)
    await punish(context, chat, user)
    raise ApplicationHandlerStop


async def punish(context: ContextTypes.DEFAULT_TYPE, chat, user) -> None:
    bot_data, bot = context.application.bot_data, context.bot
    db, name = bot_data["db"], user_label(user)
    strike = await db.add_spam_strike(user.id)
    if strike in PENALTIES:
        mute, world_block, described = PENALTIES[strike]
        await db.block_world_chat(user.id, utc_now() + world_block)
        try:
            await bot.restrict_chat_member(chat.id, user.id, NO_PERMISSIONS, until_date=utc_now() + mute)
        except TelegramError as exc:
            described += f" (chưa mute được, bot thiếu quyền: {exc})"
        await notify_log_channel(bot, db, group_id=chat.id, action="mute", target_id=user.id,
                                 actor_id=bot.id, reason=f"Spam tin nhắn lần {strike}")
        text = f"⚠️ {name} gửi tin giống nhau liên tục (lần {strike}): cảnh cáo, {described}."
        action = "mute"
    else:
        reason = f"Spam tin nhắn lần {strike}"
        await db.save_group(chat, bot_data["settings"].owner_id)   # nhóm đang đứng cũng phải nằm trong đợt ban
        await db.add_global_ban(user_id=user.id, name=name, username=user.username, reason=reason, banned_by=bot.id)
        result = await gban.apply_global_ban(bot, db, user_id=user.id, reason=reason, actor_id=bot.id)
        text = f"⛔ {name} spam lần {strike}: bị cấm vĩnh viễn khỏi mọi nhóm của bot và không dùng được bot nữa."
        action = "ban"
        owner_id = bot_data["settings"].owner_id
        if owner_id is not None:
            try:
                await bot.send_message(
                    owner_id, f"Tự động ban toàn cục {name} (ID {user.id}) do spam lần {strike}: "
                              f"ban được ở {len(result.done)} nhóm. Gỡ bằng /ungban {user.id}.")
            except TelegramError:
                logger.info("Không báo được cho chủ bot về lệnh ban spam")
    await db.log_action(group_id=chat.id, moderator_id=bot.id, target_user_id=user.id, action="warn",
                        reason=f"Spam tin nhắn lần {strike}")
    await db.log_action(group_id=chat.id, moderator_id=bot.id, target_user_id=user.id, action=action,
                        reason=f"Spam tin nhắn lần {strike}")
    try:
        await bot.send_message(chat.id, text)
    except TelegramError:
        logger.info("Không gửi được thông báo phạt spam ở nhóm %s", chat.id)
