"""Khóa nhóm ban đêm: đến giờ thì chỉ quản trị viên chat được, sáng tự mở."""
from __future__ import annotations

import logging
from datetime import datetime

from telegram import ChatPermissions
from telegram.error import TelegramError

from services.security import FALLBACK_DEFAULT
from utils.helpers import VN_TZ, as_utc, utc_now

logger = logging.getLogger(__name__)

DEFAULT_START = "23:00"
DEFAULT_END = "06:00"


def parse_window(text: str) -> tuple[str, str] | None:
    parts = text.strip().split("-")
    if len(parts) != 2:
        return None
    cleaned = []
    for part in parts:
        try:
            hour, minute = (int(piece) for piece in part.strip().split(":"))
        except ValueError:
            return None
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        cleaned.append(f"{hour:02d}:{minute:02d}")
    return cleaned[0], cleaned[1]


def _minutes(value: str) -> int:
    hour, minute = (int(piece) for piece in value.split(":"))
    return hour * 60 + minute


def in_window(now_vn: datetime, start: str, end: str) -> bool:
    current = now_vn.hour * 60 + now_vn.minute
    begin, finish = _minutes(start), _minutes(end)
    if begin == finish:
        return False
    if begin < finish:
        return begin <= current < finish
    return current >= begin or current < finish


async def process_night_lock(bot, db, now: datetime | None = None) -> None:
    now_vn = as_utc(now or utc_now()).astimezone(VN_TZ)
    for group in await db.list_night_lock_groups():
        group_id = int(group["group_id"])
        start = group.get("night_lock_start") or DEFAULT_START
        end = group.get("night_lock_end") or DEFAULT_END
        should_close = in_window(now_vn, start, end)
        current = group.get("night_lock_state") or "open"
        if should_close == (current == "closed"):
            continue
        try:
            if should_close:
                await bot.set_chat_permissions(group_id, ChatPermissions.no_permissions())
            else:
                try:
                    permissions = (await bot.get_chat(group_id)).permissions or FALLBACK_DEFAULT
                except Exception:
                    permissions = FALLBACK_DEFAULT
                await bot.set_chat_permissions(group_id, permissions)
        except TelegramError as exc:
            logger.warning("Không đổi được khóa đêm nhóm %s: %s", group_id, exc.__class__.__name__)
            continue
        await db.update_settings(group_id, {"night_lock_state": "closed" if should_close else "open"})
        try:
            text = ("🌙 Nhóm đã khóa ban đêm: chỉ quản trị viên chat được tới "
                    f"{end} (giờ VN)." if should_close else "☀️ Nhóm đã mở lại chat.")
            await bot.send_message(chat_id=group_id, text=text)
        except TelegramError:
            logger.info("Không báo được khóa đêm nhóm %s", group_id)
