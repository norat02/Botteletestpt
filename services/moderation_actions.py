"""Hành động quản trị dùng chung cho tố cáo, danh sách đen và chống raid."""
from __future__ import annotations

import logging

from services.audit_channel import notify_log_channel
from services.telegram_service import remove_member
from utils.permissions import bot_can_restrict

logger = logging.getLogger(__name__)


async def perform_ban(
    bot, db, *, group_id: int, user_id: int, actor_id: int | None, reason: str, event_id: str,
    source: str, details: dict | None = None,
) -> None:
    """Ban một người rồi ghi lịch sử kick/ban và dọn dữ liệu xác minh của họ (giống lệnh /ban).

    Lỗi của chính lệnh ban (TelegramError) được ném lên cho người gọi xử lý; lỗi ghi lịch sử sau đó chỉ được log
    vì người dùng đã thực sự bị ban rồi.
    """
    await bot.ban_chat_member(group_id, user_id)
    try:
        await db.enqueue_kickban_history(
            event_id=event_id, group_id=group_id, user_id=user_id, action="ban", reason=reason,
            actor_id=actor_id, source=source, details=details or {}, cleanup_ready=True,
        )
        await db.purge_kickban_history_event(event_id)
    except Exception:
        logger.exception("Đã ban user %s ở nhóm %s nhưng chưa lưu/dọn được dữ liệu (%s)", user_id, group_id, event_id)
    await notify_log_channel(bot, db, group_id=group_id, action="ban", target_id=user_id,
                             actor_id=actor_id, reason=reason)


async def warn_member(bot, bot_data: dict, group_id: int, user_id: int, actor_id: int, reason: str,
                      *, request_id: str, details: dict | None = None) -> tuple[int, int, str]:
    """Cảnh cáo, đủ giới hạn thì kick. Trả về (số cảnh cáo, giới hạn, ghi chú về việc kick)."""
    db = bot_data["db"]
    settings = await db.get_settings(group_id, bot_data.get("group_defaults", {}))
    limit = int(settings.get("warning_limit", bot_data["settings"].warning_limit))
    count = await db.add_warning(group_id, user_id, actor_id, reason)

    async def audit(action: str, extra: dict) -> None:
        try:
            await db.log_action(group_id=group_id, moderator_id=actor_id, target_user_id=user_id, action=action,
                                reason=reason, details={**(details or {}), **extra}, event_id=f"{request_id}:{action}")
        except Exception:
            logger.exception("Thao tác %s đã chạy nhưng không lưu được audit log", action)

    await audit("warn", {"warning_count": count, "warning_limit": limit})
    if count < limit:
        return count, limit, ""
    ok, why = await bot_can_restrict(bot, group_id)
    if not ok:
        return count, limit, f" Chưa kick được: {why}"
    try:
        await remove_member(bot, group_id, user_id, db=db, request_id=request_id,
                            reason=f"Đủ {limit} cảnh cáo", actor_id=actor_id)
    except Exception as exc:
        return count, limit, f" Kick lỗi: {exc}"
    await audit("kick", {"auto": "đủ cảnh cáo"})
    return count, limit, " Đủ giới hạn nên đã kick."
