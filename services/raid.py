"""Chống raid: phát hiện nhiều người vào cùng lúc, bật chế độ bảo vệ, dọn dẹp và kết thúc."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from datetime import timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import TelegramError

from services.moderation_actions import perform_ban
from utils.helpers import as_utc, format_vn, utc_now
from utils.permissions import bot_can_restrict

logger = logging.getLogger(__name__)

STATE_CACHE_TTL = 5.0
PURGE_CONCURRENCY = 3
MAX_TRACKED_JOINS = 500


def raid_config(settings, group_settings: dict) -> dict:
    return {
        "enabled": bool(group_settings.get("raid_enabled", settings.antiraid_enabled)),
        "threshold": int(group_settings.get("raid_threshold", settings.antiraid_threshold)),
        "window": int(settings.antiraid_window_seconds),
        "lockdown_minutes": int(settings.antiraid_lockdown_minutes),
        "verification_minutes": int(settings.antiraid_verification_minutes),
    }


async def notify_owner(bot, settings, text: str, markup=None, *, html: bool = False) -> None:
    if settings.owner_id is None:
        return
    try:
        await bot.send_message(
            chat_id=int(settings.owner_id), text=text, reply_markup=markup,
            parse_mode=ParseMode.HTML if html else None, disable_web_page_preview=True,
        )
    except TelegramError as exc:
        logger.info("Không gửi được cảnh báo bảo mật cho chủ bot: %s", exc.__class__.__name__)


def _raid_buttons(group_id: int, *, purge_count: int | None = None) -> InlineKeyboardMarkup:
    rows = []
    if purge_count is None or purge_count:
        label = "Dọn người vào đợt này" if purge_count is None else f"Dọn {purge_count} người còn chờ"
        rows.append([InlineKeyboardButton(label, callback_data=f"raid:purge:{group_id}")])
    return InlineKeyboardMarkup(rows)


class RaidGuard:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._joins: dict[int, deque] = {}
        self._cache: dict[int, tuple[float, dict | None]] = {}

    def invalidate(self, group_id: int) -> None:
        self._cache.pop(int(group_id), None)

    async def active_state(self, db, group_id: int) -> dict | None:
        now = self._clock()
        entry = self._cache.get(int(group_id))
        if entry and entry[0] > now:
            state = entry[1]
        else:
            state = await db.get_raid_state(group_id)
            self._cache[int(group_id)] = (now + STATE_CACHE_TTL, state)
        if state and state.get("active") and as_utc(state["until"]) > utc_now():
            return state
        return None

    async def on_join(self, context, chat, user, group_settings: dict) -> dict | None:
        bot_data = context.application.bot_data
        config = raid_config(bot_data["settings"], group_settings)
        db = bot_data["db"]
        active = await self.active_state(db, chat.id)
        if active or not config["enabled"]:
            return active
        now = self._clock()
        joins = self._joins.setdefault(int(chat.id), deque(maxlen=MAX_TRACKED_JOINS))
        while joins and now - joins[0][0] > config["window"]:
            joins.popleft()
        if all(uid != int(user.id) for _, uid in joins):   # cùng một lần vào có thể được báo qua 2 đường
            joins.append((now, int(user.id)))
        if len(joins) < config["threshold"]:
            return None
        trigger_ids = [uid for _, uid in joins]
        joins.clear()
        return await start_lockdown(
            context.bot, db, bot_data["settings"], chat, guard=self, source="auto",
            trigger_user_ids=trigger_ids, group_settings=group_settings,
        )


async def _restrict_many(bot, chat_id: int, user_ids: list[int]) -> None:
    from services.security import MEDIA_ONLY  # tránh import vòng

    semaphore = asyncio.Semaphore(5)

    async def one(user_id: int) -> None:
        async with semaphore:
            try:
                await bot.restrict_chat_member(chat_id, user_id, MEDIA_ONLY, use_independent_chat_permissions=True)
            except TelegramError:
                logger.info("Không hạn chế được user %s trong đợt raid ở nhóm %s", user_id, chat_id)

    await asyncio.gather(*(one(uid) for uid in user_ids))


async def start_lockdown(
    bot, db, settings, chat, *, guard: RaidGuard | None, source: str,
    trigger_user_ids: list[int] = (), group_settings: dict | None = None, minutes: int | None = None,
) -> dict | None:
    config = raid_config(settings, group_settings or {})
    duration = int(minutes or config["lockdown_minutes"])
    now = utc_now()
    raid_id = uuid.uuid4().hex[:12]
    state = await db.start_raid(
        group_id=chat.id, until=now + timedelta(minutes=duration), trigger_count=len(trigger_user_ids),
        source=source, raid_id=raid_id,
    )
    if state is None:  # đã có đợt khác đang chạy
        return await guard.active_state(db, chat.id) if guard else await db.get_raid_state(chat.id)
    if guard:
        guard.invalidate(chat.id)
    affected = await db.mark_raid_members(
        chat.id, list(trigger_user_ids), raid_id, now + timedelta(minutes=config["verification_minutes"]),
    )
    await _restrict_many(bot, chat.id, affected)
    try:
        await bot.send_message(
            chat_id=chat.id,
            text=(f"Phát hiện nhiều người vào nhóm cùng lúc. Nhóm đang ở chế độ bảo vệ trong {duration} phút: "
                  f"thành viên mới chỉ gửi được ảnh/video để xác minh, hạn {config['verification_minutes']} phút."),
        )
    except TelegramError:
        logger.info("Không thông báo được chế độ bảo vệ trong nhóm %s", chat.id)
    title = getattr(chat, "title", None) or chat.id
    manual = "Bật thủ công" if source == "manual" else f"Phát hiện {len(trigger_user_ids)} người vào trong {config['window']} giây"
    await notify_owner(
        bot, settings,
        f"CẢNH BÁO RAID tại {title}\n{manual}. Đã bật chế độ bảo vệ {duration} phút (đến {format_vn(state['until'])}); "
        f"{len(affected)} người vào gần đây đã bị hạn chế (chỉ gửi ảnh/video) và rút ngắn hạn xác minh.\n"
        "Kết thúc sớm hoặc dọn dẹp bằng /antiraid trong nhóm, hoặc bấm nút dưới.",
        InlineKeyboardMarkup([[
            InlineKeyboardButton("Dọn người vào đợt này", callback_data=f"raid:purge:{chat.id}"),
            InlineKeyboardButton("Kết thúc bảo vệ", callback_data=f"raid:end:{chat.id}"),
        ]]),
    )
    return state


async def finish_raid(bot, db, settings, state: dict, *, reason: str, guard: RaidGuard | None = None) -> bool:
    ended = await db.end_raid(state["group_id"], state["raid_id"], reason=reason)
    if not ended:
        return False
    if guard:
        guard.invalidate(state["group_id"])
    group, summary = await asyncio.gather(
        db.get_group(state["group_id"]),
        db.raid_summary(state["group_id"], state["raid_id"]),
    )
    title = (group or {}).get("group_name") or state["group_id"]
    try:
        await bot.send_message(chat_id=state["group_id"], text="Đã kết thúc chế độ bảo vệ chống raid.")
    except TelegramError:
        logger.info("Không thông báo được kết thúc bảo vệ ở nhóm %s", state["group_id"])
    await notify_owner(
        bot, settings,
        f"Kết thúc chế độ bảo vệ tại {title} ({reason}).\nTrong đợt: {summary['joined']} người vào, "
        f"{summary['verified']} đã xác minh, {summary['pending']} còn chờ.",
        _raid_buttons(state["group_id"], purge_count=summary["pending"]),
    )
    return True


async def process_raid_expirations(bot, db, settings) -> None:
    for state in await db.list_due_raid_ends(utc_now()):
        try:
            await finish_raid(bot, db, settings, state, reason="hết thời gian")
        except Exception:
            logger.exception("Không kết thúc được đợt raid ở nhóm %s", state.get("group_id"))


async def purge_raid(bot, db, group_id: int, actor_id: int) -> dict[str, int | str]:
    """Ban những người vào trong đợt raid gần nhất mà vẫn chưa xác minh."""
    state = await db.get_raid_state(group_id)
    if not state or not state.get("raid_id"):
        return {"error": "Nhóm này chưa có đợt raid nào được ghi nhận."}
    ok, reason = await bot_can_restrict(bot, group_id)
    if not ok:
        return {"error": reason}
    pending = await db.list_raid_pending(group_id, state["raid_id"])
    semaphore = asyncio.Semaphore(PURGE_CONCURRENCY)
    banned, failed = 0, 0

    async def one(user_id: int) -> None:
        nonlocal banned, failed
        async with semaphore:
            try:
                await perform_ban(
                    bot, db, group_id=group_id, user_id=user_id, actor_id=actor_id,
                    reason="Dọn đợt raid chưa xác minh", event_id=f"raid-ban:{state['raid_id']}:{user_id}",
                    source="bot_command", details={"raid_id": state["raid_id"]},
                )
                await db.log_action(group_id=group_id, moderator_id=actor_id, target_user_id=user_id,
                                    action="raid_purge", reason=f"raid {state['raid_id']}")
                banned += 1
            except TelegramError:
                failed += 1

    await asyncio.gather(*(one(uid) for uid in pending))
    return {"banned": banned, "failed": failed, "total": len(pending)}
