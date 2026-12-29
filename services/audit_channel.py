"""Gửi thông báo mute/kick/ban về kênh nhật ký mà chủ bot đã chọn."""
from __future__ import annotations

import logging

from telegram.error import TelegramError

logger = logging.getLogger(__name__)

ACTION_LABELS = {"mute": "Mute", "kick": "Kick", "ban": "Ban"}


async def notify_log_channel(bot, db, *, group_id: int, action: str, target_id: int | None = None,
                             actor_id: int | None = None, reason: str | None = None) -> None:
    if bot is None or db is None:
        return
    try:
        channel_id = await db.get_log_channel()
    except Exception:
        logger.exception("Không đọc được kênh nhật ký")
        return
    if channel_id is None or channel_id == int(group_id):
        return
    group = await db.get_group(group_id) or {}
    title = group.get("group_name") or str(group_id)
    lines = [f"🔔 {ACTION_LABELS.get(action, action)} tại nhóm {title} ({group_id})"]
    if target_id is not None:
        lines.append(f"Người bị xử lý: {target_id}")
    if actor_id is not None:
        lines.append(f"Người thực hiện: {actor_id}")
    if reason:
        lines.append(f"Lý do: {reason}")
    try:
        await bot.send_message(chat_id=channel_id, text="\n".join(lines))
    except TelegramError as exc:
        logger.info("Không gửi được nhật ký %s nhóm %s: %s", action, group_id, exc.__class__.__name__)
