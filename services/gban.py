"""Danh sách đen toàn cục: ban một lần, chặn ở mọi nhóm của bot và chặn ngay khi vào nhóm."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from telegram.error import TelegramError

from services.moderation_actions import perform_ban
from utils.permissions import bot_can_restrict, is_protected_target
from utils.sending import failure_reason

logger = logging.getLogger(__name__)

CONCURRENCY = 4


@dataclass(slots=True)
class FanOut:
    done: list[int] = field(default_factory=list)       # nhóm đã ban/gỡ ban
    skipped: list[tuple[int, str]] = field(default_factory=list)   # (nhóm, lý do bỏ qua)
    failed: list[tuple[int, str]] = field(default_factory=list)    # (nhóm, lý do lỗi)


async def _fan_out(groups: list[dict], worker) -> FanOut:
    result = FanOut()
    semaphore = asyncio.Semaphore(CONCURRENCY)

    async def run(group: dict) -> None:
        group_id = int(group["group_id"])
        async with semaphore:
            try:
                outcome = await worker(group_id)
            except TelegramError as exc:
                result.failed.append((group_id, failure_reason(exc, action="ban")))
                return
        if outcome is None:
            result.done.append(group_id)
        else:
            result.skipped.append((group_id, outcome))

    await asyncio.gather(*(run(group) for group in groups))
    return result


async def apply_global_ban(bot, db, *, user_id: int, reason: str, actor_id: int) -> FanOut:
    """Ban người này ở mọi nhóm bot quản lý. Bỏ qua nhóm mà họ là quản trị hoặc bot thiếu quyền."""
    groups = await db.list_groups()

    async def worker(group_id: int) -> str | None:
        ok, why = await bot_can_restrict(bot, group_id)
        if not ok:
            return "bot thiếu quyền ban"
        try:
            protected, role = await is_protected_target(bot, group_id, user_id)
        except TelegramError:
            protected = False  # chưa từng ở nhóm này: vẫn ban chặn trước được
        if protected:
            return role.lower()
        await perform_ban(
            bot, db, group_id=group_id, user_id=user_id, actor_id=actor_id, reason=f"Danh sách đen: {reason}",
            event_id=f"gban:{user_id}:{group_id}", source="bot_command", details={"gban": True},
        )
        await db.log_action(group_id=group_id, moderator_id=actor_id, target_user_id=user_id,
                            action="gban", reason=reason)
        return None

    result = await _fan_out(groups, worker)
    await db.record_global_ban_groups(user_id, result.done)
    return result


async def lift_global_ban(bot, db, *, user_id: int, applied_groups: list[int], actor_id: int) -> FanOut:
    """Gỡ ban ở những nhóm mà chính danh sách đen đã ban (không đụng tới ban khác của quản trị nhóm)."""

    async def worker(group_id: int) -> str | None:
        await bot.unban_chat_member(group_id, user_id, only_if_banned=True)
        await db.log_action(group_id=group_id, moderator_id=actor_id, target_user_id=user_id,
                            action="ungban", reason="Gỡ khỏi danh sách đen")
        return None

    return await _fan_out([{"group_id": gid} for gid in applied_groups], worker)


async def enforce_on_join(context, chat, user, ban: dict) -> bool:
    """Người trong danh sách đen vừa vào nhóm: ban ngay. Trả về True nếu đã ban."""
    db = context.application.bot_data["db"]
    settings = context.application.bot_data["settings"]
    try:
        await perform_ban(
            context.bot, db, group_id=chat.id, user_id=user.id, actor_id=ban.get("banned_by"),
            reason=f"Danh sách đen: {ban.get('reason') or 'không nêu lý do'}",
            event_id=f"gban-join:{chat.id}:{user.id}", source="bot_command", details={"gban": True},
        )
    except TelegramError as exc:
        logger.warning("Người trong danh sách đen %s vào nhóm %s nhưng không ban được: %s", user.id, chat.id, exc)
        from services.raid import notify_owner
        await notify_owner(
            context.bot, settings,
            f"Người trong danh sách đen (ID {user.id}) vừa vào {chat.title or chat.id} nhưng bot không ban được: "
            f"{failure_reason(exc, action='ban')}",
        )
        return False
    await db.log_action(group_id=chat.id, moderator_id=ban.get("banned_by"), target_user_id=user.id,
                        action="gban_join_block", reason=str(ban.get("reason") or ""))
    await db.record_global_ban_groups(user.id, [int(chat.id)])
    return True
