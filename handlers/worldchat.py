"""Chat thế giới: tin nhắn ở nhóm (hoặc topic) đã bật được chuyển tới mọi nhóm đã bật khác."""
from __future__ import annotations

import asyncio
import logging
from time import monotonic

from telegram import Update
from telegram.constants import ChatType
from telegram.error import Forbidden, TelegramError
from telegram.ext import ContextTypes

from handlers.wordfilters import _norm, rules
from utils.helpers import user_label
from utils.ratelimit import RateLimiter

logger = logging.getLogger(__name__)

GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
CACHE_SECONDS = 30.0


async def _targets(bot_data: dict) -> dict[int, int | None]:
    """{group_id: topic_id} của các nhóm đã bật, nhớ 30 giây để tin nhắn thường không tốn truy vấn."""
    cached = bot_data.get("world_targets")
    if cached and cached[0] > monotonic():
        return cached[1]
    rows = await bot_data["db"].group_settings.find(
        {"world_chat": True}, {"group_id": 1, "world_thread": 1}).to_list(length=None)
    targets = {int(row["group_id"]): row.get("world_thread") for row in rows}
    bot_data["world_targets"] = (monotonic() + CACHE_SECONDS, targets)
    return targets


def _topic(message) -> int | None:
    return message.message_thread_id if message.is_topic_message else None


async def toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/chatthegioi bat|tat — chỉ chủ bot (authorize_command chặn người khác)."""
    message, chat = update.effective_message, update.effective_chat
    if chat.type not in GROUP_TYPES:
        await message.reply_text("Dùng /chatthegioi bat trong nhóm (hoặc topic) muốn làm kênh thế giới.")
        return
    bot_data = context.application.bot_data
    action = (context.args or [""])[0].lower()
    if action not in {"bat", "on", "tat", "off"}:
        on = chat.id in await _targets(bot_data)
        await message.reply_text(f"Chat thế giới đang {'bật' if on else 'tắt'}. Cú pháp: /chatthegioi bat | tat")
        return
    on = action in {"bat", "on"}
    await bot_data["db"].update_settings(chat.id, {"world_chat": on, "world_thread": _topic(message) if on else None})
    bot_data.pop("world_targets", None)
    await message.reply_text(
        "Đã bật chat thế giới ở đây. Tin nhắn sẽ được gửi sang các nhóm đã bật (không gửi link)."
        if on else "Đã tắt chat thế giới."
    )


async def relay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.message, update.effective_chat, update.effective_user
    if not message or not user or user.is_bot or chat.type not in GROUP_TYPES:
        return
    bot_data = context.application.bot_data
    targets = await _targets(bot_data)
    if chat.id not in targets or _topic(message) != targets[chat.id]:
        return
    # Không phát link ra mọi nhóm: đường lan spam/lừa đảo nhanh nhất.
    if any(e.type in {"url", "text_link"} for e in (*message.entities, *message.caption_entities)):
        return
    limiter = bot_data.setdefault("world_limiter", RateLimiter(command_limit=5, window_seconds=10))
    if message.text and not limiter.check("command", user.id).allowed:   # ảnh/video gửi nhiều không tính
        return
    pending, blocked = await asyncio.gather(
        bot_data["db"].verification.find_one(
            {"group_id": chat.id, "user_id": user.id, "verification_status": "pending"}, {"_id": 1}),
        bot_data["db"].is_world_blocked(user.id),
    )
    if pending:
        return  # người chưa xác minh không được nói ra ngoài nhóm
    if blocked:
        return  # đang bị khóa chat thế giới vì spam

    header = f"✦ {user_label(user)}「{chat.title}」"

    async def send(group_id: int, thread_id: int | None) -> None:
        banned = (await rules(bot_data, group_id))[0]   # từ cấm của nhóm nhận cũng được áp dụng
        if banned and banned.search(_norm(message.text or message.caption)):
            return
        try:
            if message.text:
                await context.bot.send_message(
                    group_id, f"{header}\n{message.text}"[:4096], message_thread_id=thread_id,
                    disable_web_page_preview=True)
            else:
                caption = f"{header}\n{message.caption or ''}".strip()[:1024]
                await context.bot.copy_message(
                    group_id, chat.id, message.message_id, caption=caption, message_thread_id=thread_id)
        except Forbidden:  # bot bị xóa khỏi nhóm: ngừng gửi tới đó
            await bot_data["db"].update_settings(group_id, {"world_chat": False})
            bot_data.pop("world_targets", None)
        except TelegramError as exc:
            # shortcut: không xếp hàng khi Telegram giới hạn tốc độ (~20 tin/phút/nhóm), tin đó bị bỏ.
            logger.info("Không chuyển được tin chat thế giới tới %s: %s", group_id, exc)

    await asyncio.gather(*(send(gid, thread) for gid, thread in targets.items() if gid != chat.id))
