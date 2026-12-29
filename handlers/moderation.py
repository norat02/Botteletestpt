from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from telegram import ChatPermissions, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.ext import ContextTypes

from services.audit_channel import notify_log_channel
from services.telegram_service import remove_member
from utils.helpers import format_vn
from utils.permissions import bot_can_restrict, can_moderate, is_protected_target, require_owner
from utils.validators import MAX_MUTE_MINUTES, parse_duration_minutes, parse_user_id

logger = logging.getLogger(__name__)


def _resolve_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> tuple[int | None, str, str | None]:
    message = update.effective_message
    if message and message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user.id, " ".join(context.args).strip(), None
    if not context.args:
        return None, "", "Reply tin nhắn thành viên hoặc dùng user_id."
    target_id = parse_user_id(context.args[0])
    if not target_id:
        return None, "", "user_id không hợp lệ. Hãy reply hoặc dùng ID số."
    return target_id, " ".join(context.args[1:]).strip(), None


async def _resolve_target_flexible(update: Update, context: ContextTypes.DEFAULT_TYPE) -> tuple[int | None, str, str | None]:
    """Như _resolve_target nhưng hiểu thêm `@username` (tra trong dữ liệu bot, rồi đối chiếu lại với Telegram)."""
    message = update.effective_message
    args = context.args or []
    replied = bool(message and message.reply_to_message and message.reply_to_message.from_user)
    if replied or not args or not args[0].startswith("@"):
        return _resolve_target(update, context)

    requested = args[0][1:]
    reason = " ".join(args[1:]).strip()
    db = context.application.bot_data["db"]
    user_id = await db.find_user_id_by_username(requested)
    if user_id is None:
        return None, "", (f"Không tìm thấy {args[0]} trong dữ liệu của bot (người đó chưa từng nhắn hoặc vào nhóm). "
                          "Hãy reply tin nhắn của họ hoặc dùng ID số.")
    # Username có thể đã đổi chủ: đối chiếu với Telegram trước khi xử lý để không trúng nhầm người.
    try:
        member = await context.bot.get_chat_member(update.effective_chat.id, user_id)
    except Exception:
        return None, "", "Không xác minh được người này qua Telegram. Hãy reply tin nhắn của họ hoặc dùng ID số."
    live_name = (getattr(member.user, "username", None) or "").lower()
    if live_name != requested.lower():
        return None, "", (f"{args[0]} không còn khớp với tài khoản bot đã lưu (username đã đổi). "
                          "Hãy reply tin nhắn của họ hoặc dùng ID số.")
    return user_id, reason, None


async def _check(update, context, *, target_id: int, need_bot_rights: bool = True) -> tuple[bool, str]:
    chat = update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return False, "Lệnh này chỉ dùng trong nhóm."
    allowed, text = await can_moderate(update, context)
    if not allowed:
        return False, text
    if target_id == update.effective_user.id:
        return False, "Không thể áp dụng lệnh này cho chính bạn."
    async def target_status() -> tuple[bool, str] | None:
        try:
            return await is_protected_target(context.bot, chat.id, target_id)
        except Exception:
            return None

    # Hai lần gọi Telegram độc lập nên chạy song song; thứ tự xét kết quả giữ nguyên.
    if need_bot_rights:
        status, (bot_ok, bot_text) = await asyncio.gather(
            target_status(), bot_can_restrict(context.bot, chat.id)
        )
    else:
        status, (bot_ok, bot_text) = await target_status(), (True, "")
    if status is None:
        return False, "Không xác minh được trạng thái mục tiêu qua Telegram; không thực hiện thao tác."
    protected, role = status
    if protected:
        return False, f"Không thể xử lý {role.lower()}."
    if not bot_ok:
        return False, bot_text
    return True, ""


async def _audit(update, context, action: str, target_id: int, reason: str, details=None) -> bool:
    db = context.application.bot_data["db"]
    group_id = update.effective_chat.id
    history_saved = True
    request_id = (details or {}).get("kick_request_id")
    event_id = f"manual-kick:{request_id}" if action == "kick" and request_id else (
        f"moderation:{getattr(update, 'update_id', 'unknown')}:{action}:{group_id}:{target_id}"
    )
    if action in {"kick", "ban"}:
        try:
            await db.enqueue_kickban_history(
                event_id=event_id, group_id=group_id, user_id=target_id, action=action,
                reason=reason or "Không nêu lý do", actor_id=update.effective_user.id,
                source="bot_command", details=details or {}, cleanup_ready=True,
            )
            await db.purge_kickban_history_event(event_id)
        except Exception:
            # The durable queue remains pending if it was saved; the scheduler retries cleanup.
            logger.exception("Không lưu/xóa được dữ liệu sau thao tác %s", action)
            history_saved = False
    try:
        await db.log_action(
            group_id=group_id, moderator_id=update.effective_user.id,
            target_user_id=target_id, action=action, reason=reason or None,
            details=details, event_id=event_id,
        )
    except Exception:
        logger.exception("Thao tác %s đã chạy nhưng không lưu được audit log", action)
    if action in {"ban", "mute"}:
        await notify_log_channel(getattr(context, "bot", None), db, group_id=group_id, action=action, target_id=target_id,
                                 actor_id=update.effective_user.id, reason=reason)
    return history_saved


async def ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    target, reason, error = await _resolve_target_flexible(update, context)
    if error or target is None:
        await update.effective_message.reply_text(error or "Thiếu user_id.")
        return
    ok, text = await _check(update, context, target_id=target)
    if not ok:
        await update.effective_message.reply_text(text)
        return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, target)
        history_saved = await _audit(update, context, "ban", target, reason)
        if history_saved:
            await update.effective_message.reply_text(f"Đã ban user {target}." + (f" Lý do: {reason}" if reason else ""))
        else:
            await update.effective_message.reply_text(
                f"Telegram đã xác nhận ban user {target}, nhưng chưa lưu được lịch sử hoặc dọn dữ liệu MongoDB. "
                "Cần kiểm tra thủ công; không thể xác nhận scheduler có thể khôi phục thao tác này."
            )
    except Exception as exc:
        await update.effective_message.reply_text(f"Không thể ban user {target}: {exc}")


async def unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    target, reason, error = await _resolve_target_flexible(update, context)
    if error or target is None:
        await update.effective_message.reply_text(error or "Thiếu user_id.")
        return
    ok, text = await _check(update, context, target_id=target)
    if not ok:
        await update.effective_message.reply_text(text)
        return
    try:
        await context.bot.unban_chat_member(update.effective_chat.id, target, only_if_banned=True)
        await _audit(update, context, "unban", target, reason)
        await update.effective_message.reply_text(f"Đã unban user {target}.")
    except Exception as exc:
        await update.effective_message.reply_text(f"Không thể unban user {target}: {exc}")


async def kick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    target, reason, error = await _resolve_target_flexible(update, context)
    if error or target is None:
        await update.effective_message.reply_text(error or "Thiếu user_id.")
        return
    ok, text = await _check(update, context, target_id=target)
    if not ok:
        await update.effective_message.reply_text(text)
        return
    request_id = f"moderation-kick:{update.update_id}:{update.effective_chat.id}:{target}"
    try:
        await remove_member(
            context.bot, update.effective_chat.id, target,
            db=context.application.bot_data["db"],
            request_id=request_id, reason=reason or "Không nêu lý do",
            actor_id=update.effective_user.id,
        )
        await _audit(update, context, "kick", target, reason, {"kick_request_id": request_id})
        await update.effective_message.reply_text(f"Đã kick user {target}." + (f" Lý do: {reason}" if reason else ""))
    except Exception as exc:
        await update.effective_message.reply_text(f"Không thể kick user {target}: {exc}")


async def mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    target, reason, error = await _resolve_target_flexible(update, context)
    if error or target is None:
        await update.effective_message.reply_text(error or "Thiếu user_id.")
        return
    ok, text = await _check(update, context, target_id=target)
    if not ok:
        await update.effective_message.reply_text(text)
        return
    duration = 0
    if reason:
        first, *rest = reason.split(maxsplit=1)
        parsed = parse_duration_minutes(first)
        if parsed is not None:
            duration = parsed
            reason = rest[0] if rest else ""
    until = None
    if duration:
        if not 1 <= duration <= MAX_MUTE_MINUTES:
            await update.effective_message.reply_text(
                "Thời hạn mute tối đa 1 năm. Ví dụ: 30 (phút), 30m, 2h, 1d, 1w."
            )
            return
        until = datetime.now(timezone.utc) + timedelta(minutes=duration)
    permissions = ChatPermissions(can_send_messages=False, can_send_audios=False, can_send_documents=False,
                                  can_send_photos=False, can_send_videos=False, can_send_video_notes=False,
                                  can_send_voice_notes=False, can_send_polls=False, can_send_other_messages=False,
                                  can_add_web_page_previews=False)
    try:
        await context.bot.restrict_chat_member(update.effective_chat.id, target, permissions, until_date=until)
        await _audit(update, context, "mute", target, reason, {"duration_minutes": duration or None})
        await update.effective_message.reply_text(f"Đã mute user {target}" + (f" trong {duration} phút." if duration else " không thời hạn."))
    except Exception as exc:
        await update.effective_message.reply_text(f"Không thể mute user {target}: {exc}")


async def unmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    target, reason, error = await _resolve_target_flexible(update, context)
    if error or target is None:
        await update.effective_message.reply_text(error or "Thiếu user_id.")
        return
    ok, text = await _check(update, context, target_id=target)
    if not ok:
        await update.effective_message.reply_text(text)
        return
    permissions = ChatPermissions(can_send_messages=True, can_send_audios=True, can_send_documents=True,
                                  can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
                                  can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
                                  can_add_web_page_previews=True)
    try:
        await context.bot.restrict_chat_member(update.effective_chat.id, target, permissions)
        await _audit(update, context, "unmute", target, reason)
        await update.effective_message.reply_text(f"Đã unmute user {target}.")
    except Exception as exc:
        await update.effective_message.reply_text(f"Không thể unmute user {target}: {exc}")


async def warn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    target, reason, error = await _resolve_target_flexible(update, context)
    if error or target is None:
        await update.effective_message.reply_text(error or "Thiếu user_id.")
        return
    ok, text = await _check(update, context, target_id=target, need_bot_rights=False)
    if not ok:
        await update.effective_message.reply_text(text)
        return
    reason = reason or "Không nêu lý do"
    db = context.application.bot_data["db"]
    settings = await db.get_settings(update.effective_chat.id, context.application.bot_data["group_defaults"])
    limit = int(settings.get("warning_limit", context.application.bot_data["settings"].warning_limit))
    count = await db.add_warning(update.effective_chat.id, target, update.effective_user.id, reason)
    await _audit(update, context, "warn", target, reason, {"warning_count": count, "warning_limit": limit})
    if count >= limit:
        bot_ok, bot_reason = await bot_can_restrict(context.bot, update.effective_chat.id)
        if not bot_ok:
            await update.effective_message.reply_text(f"Đã cảnh cáo {target} ({count}/{limit}) nhưng chưa thể kick: {bot_reason}")
            return
        try:
            await remove_member(
                context.bot, update.effective_chat.id, target, db=db,
                request_id=f"warning-kick:{update.update_id}:{update.effective_chat.id}:{target}",
                reason=f"Đủ {limit} cảnh cáo", actor_id=update.effective_user.id,
            )
            request_id = f"warning-kick:{update.update_id}:{update.effective_chat.id}:{target}"
            await _audit(update, context, "kick", target, f"Đủ {limit} cảnh cáo",
                         {"kick_request_id": request_id})
            await update.effective_message.reply_text(f"User {target} đã đạt {count}/{limit} cảnh cáo và bị kick.")
        except Exception as exc:
            await update.effective_message.reply_text(f"Đã cảnh cáo {target} ({count}/{limit}) nhưng kick lỗi: {exc}")
    else:
        await update.effective_message.reply_text(f"Đã cảnh cáo user {target} ({count}/{limit}). Lý do: {reason}")


async def unwarn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    target, reason, error = await _resolve_target_flexible(update, context)
    if error or target is None:
        await update.effective_message.reply_text(error or "Thiếu user_id.")
        return
    ok, text = await _check(update, context, target_id=target, need_bot_rights=False)
    if not ok:
        await update.effective_message.reply_text(text)
        return
    count = await context.application.bot_data["db"].remove_warning(update.effective_chat.id, target)
    await _audit(update, context, "unwarn", target, reason)
    await update.effective_message.reply_text(f"Đã gỡ một cảnh cáo. User {target} hiện có {count} cảnh cáo.")


async def kickban_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, context):
        return
    chat, message = update.effective_chat, update.effective_message
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("Dùng /kickban_history trong nhóm cần tra cứu.")
        return
    limit = 10
    if context.args:
        if len(context.args) != 1 or not context.args[0].isdigit():
            await message.reply_text("Cách dùng: /kickban_history [1-20]")
            return
        limit = int(context.args[0])
        if not 1 <= limit <= 20:
            await message.reply_text("Số bản ghi phải từ 1 đến 20.")
            return
    db = context.application.bot_data["db"]
    try:
        records = await db.list_kickban_history(chat.id, limit)
    except Exception:
        logger.exception("Không đọc được lịch sử kick/ban của nhóm %s", chat.id)
        await message.reply_text("Không đọc được lịch sử lúc này; hãy thử lại sau.")
        return
    if not records:
        await message.reply_text("Nhóm này chưa có lịch sử kick/ban được bot ghi nhận.")
        return

    labels = {"kick": "Kick", "ban": "Ban", "admin_ban_kick": "Ban/kick bởi admin Telegram",
              "uncertain_ban": "Ban chưa xác định (cần kiểm tra)"}
    lines = [f"LỊCH SỬ KICK/BAN — {chat.title or chat.id} ({chat.id})"]
    for record in records:
        timestamp = record.get("timestamp")
        if isinstance(timestamp, datetime):
            when = format_vn(timestamp)
        else:
            when = "không rõ thời gian"
        target_name = " ".join(str(record.get("target_name") or "").split())
        target = f"{target_name} (ID {record.get('user_id')})" if target_name else f"ID {record.get('user_id')}"
        reason = " ".join(str(record.get("reason") or "Không nêu lý do").split())[:180]
        actor = record.get("actor_id")
        actor_name = " ".join(str(record.get("actor_name") or "").split())
        actor_label = f"{actor_name} (ID {actor})" if actor_name and actor else (
            f"ID {actor}" if actor else "bot/scheduler"
        )
        lines.append(f"\n{when} | {labels.get(record.get('action'), record.get('action', ''))}\n"
                     f"Người bị xử lý: {target}\nNgười thực hiện: {actor_label}\nLý do: {reason}")
    owner_id = context.application.bot_data["settings"].owner_id
    try:
        text = "\n".join(lines)
        if len(text) > 3900:
            text = text[:3850].rsplit("\n", 1)[0] + "\n… (đã rút gọn; dùng /kickban_history với số nhỏ hơn)"
        await context.bot.send_message(chat_id=owner_id, text=text)
    except Exception:
        await message.reply_text("Không gửi được lịch sử riêng. Hãy mở chat riêng với bot bằng /start rồi thử lại.")
        return
    await message.reply_text("Đã gửi lịch sử kick/ban của nhóm qua chat riêng.")


async def track_chat_member_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    event = getattr(update, "chat_member", None)
    if not event or event.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return
    if (event.new_chat_member.status != ChatMemberStatus.BANNED
            or event.old_chat_member.status == ChatMemberStatus.BANNED):
        return
    actor, target = event.from_user, event.new_chat_member.user
    if int(actor.id) == int(context.bot.id):
        # Bot commands and scheduler actions already write a more precise reason and event.
        return

    actor_name = getattr(actor, "full_name", None) or getattr(actor, "username", None) or ""
    target_name = getattr(target, "full_name", None) or getattr(target, "username", None) or ""
    event_id = f"telegram-chat-member:{update.update_id}"
    reason = "Không có lý do: Telegram không gửi lý do trong cập nhật thành viên."
    db = context.application.bot_data["db"]
    try:
        await db.enqueue_kickban_history(
            event_id=event_id, group_id=event.chat.id, user_id=target.id,
            action="admin_ban_kick", reason=reason, actor_id=actor.id,
            actor_name=actor_name, target_name=target_name, source="telegram_admin",
            occurred_at=event.date,
        )
        await db.purge_kickban_history_event(event_id)
    except Exception:
        logger.exception("Không lưu/xóa được dữ liệu cho thao tác ban/kick ngoài bot, event=%s", event_id)
    try:
        await db.log_action(
            group_id=event.chat.id, moderator_id=actor.id, target_user_id=target.id,
            action="admin_ban_kick", reason=reason,
            details={"source": "telegram_chat_member", "actor_name": actor_name,
                     "target_name": target_name}, event_id=event_id,
        )
    except Exception:
        logger.exception("Không lưu được moderation audit cho event=%s", event_id)
