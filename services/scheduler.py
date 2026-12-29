from __future__ import annotations

import asyncio
import logging
import socket
import uuid
from datetime import datetime
from types import SimpleNamespace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, TelegramError

from utils.helpers import REPEAT_LABELS, as_utc, format_vn, mention, next_run_after, utc_now
from services.audit_channel import notify_log_channel
from services.night_lock import process_night_lock
from services.raid import process_raid_expirations
from services.reports import process_due_reports
from services import rules
from utils.network import is_ambiguous_network_error
from utils.permissions import check_kick_rights, notify_owner_kick_paused
from utils.sending import copy_to_group, failure_reason, pin_in_group

logger = logging.getLogger(__name__)


_MEMBER_GONE_MARKERS = ("member not found", "user not found", "participant_id_invalid")
# Lỗi cho thấy nhóm đã bị xóa, bot bị kick hoặc không còn quyền truy cập.
_CHAT_UNAVAILABLE_MARKERS = (
    "chat not found", "forbidden", "bot is not a member",
    "chat not accessible", "not enough rights",
)


async def _get_member_or_left(bot, group_id: int, user_id: int):
    """getChatMember; coi thành viên/nhóm không truy cập được là đã rời nhóm để không retry vô hạn."""
    try:
        return await bot.get_chat_member(group_id, user_id)
    except (BadRequest, Forbidden) as exc:
        text = str(exc).lower()
        if any(marker in text for marker in _MEMBER_GONE_MARKERS):
            return SimpleNamespace(status=ChatMemberStatus.LEFT)
        if any(marker in text for marker in _CHAT_UNAVAILABLE_MARKERS):
            # Nhóm đã bị xóa hoặc bot không còn quyền: không retry vô hạn, chỉ cảnh báo.
            logger.warning("Không truy cập được nhóm %s cho user %s: %s", group_id, user_id,
                           exc.__class__.__name__)
            return SimpleNamespace(status=ChatMemberStatus.LEFT)
        raise


async def _finish_expiration_action(
    db, record: dict, worker_id: str, action: str, reason: str,
) -> None:
    group_id, user_id = int(record["group_id"]), int(record["user_id"])
    episode = record.get("join_message_id") or record.get("deadline") or record.get("joined_at") or "unknown"
    event_id = f"verification-action:{group_id}:{user_id}:{episode}"
    status = "uncertain_ban" if action == "uncertain_ban" else "completed"
    await db.enqueue_kickban_history(
        event_id=event_id, group_id=group_id, user_id=user_id, action=action,
        reason=reason, actor_id=None, source="scheduler",
        details={"verification_episode": str(episode)}, cleanup_ready=False,
    )
    finished = await db.finish_expiration(
        group_id, user_id, worker_id, status,
        reason if action == "uncertain_ban" else None,
    )
    if finished is False:
        raise RuntimeError("Không còn sở hữu lease xác minh; chưa kích hoạt xóa dữ liệu.")
    await db.mark_kickban_cleanup_ready(event_id)
    await db.purge_kickban_history_event(event_id)
    try:
        await db.log_action(
            group_id=group_id, moderator_id=None, target_user_id=user_id,
            action=("verification_expired_ambiguous_ban" if action == "uncertain_ban"
                    else "verification_expired_kick"), reason=reason,
            event_id=f"scheduler-audit:{event_id}",
        )
    except Exception:
        logger.exception("Không lưu được moderation log cho action scheduler %s", event_id)


async def process_pending_kickban_cleanups(db, worker_id: str) -> None:
    while True:
        record = await db.claim_pending_kickban_cleanup(worker_id)
        if not record:
            return
        try:
            details = record.get("details") or {}
            await db.purge_member_operational_data(
                int(record["group_id"]), int(record["user_id"]), record["timestamp"],
                kick_request_id=details.get("kick_request_id"),
            )
            await db.finish_kickban_cleanup(record["event_id"], worker_id)
        except Exception as exc:
            logger.exception("Không hoàn tất purge cho lịch sử kick/ban %s", record.get("event_id"))
            try:
                await db.retry_kickban_cleanup(record["event_id"], worker_id, exc.__class__.__name__)
            except Exception:
                logger.exception("Không ghi được retry purge cho %s", record.get("event_id"))
            return


async def reconcile_unready_kickban_cleanups(db) -> None:
    for event in await db.list_unready_kickban_cleanups():
        current = await db.get_verification_record(int(event["group_id"]), int(event["user_id"]))
        if not current:
            await db.mark_kickban_cleanup_ready(event["event_id"])
            continue
        terminal = "uncertain_ban" if event.get("action") == "uncertain_ban" else "completed"
        episode_time = current.get("joined_at")
        event_time = event.get("timestamp")
        is_newer_episode = bool(episode_time and event_time and as_utc(episode_time) > as_utc(event_time))
        if current.get("kick_status") == terminal or is_newer_episode:
            await db.mark_kickban_cleanup_ready(event["event_id"])


async def process_claimed_expiration(bot, db, settings, record: dict, worker_id: str) -> None:
    group_id, user_id = int(record["group_id"]), int(record["user_id"])
    attempt = int(record.get("attempts", 1))
    kick_phase = record.get("kick_phase")
    try:
        if kick_phase in {"ban_started", "unban_pending"}:
            current = await _get_member_or_left(bot, group_id, user_id)
            if kick_phase == "ban_started" and current.status == ChatMemberStatus.BANNED:
                # The ban request may or may not have reached Telegram before a crash.
                # Do not undo a moderator's independent ban when ownership is unknowable.
                reason = "Trạng thái ban mơ hồ sau gián đoạn; cần admin kiểm tra trước khi gỡ ban"
                await _finish_expiration_action(db, record, worker_id, "uncertain_ban", reason)
                return
            if kick_phase == "unban_pending" and current.status == ChatMemberStatus.BANNED:
                await bot.unban_chat_member(chat_id=group_id, user_id=user_id, only_if_banned=True)
                await _finish_expiration_action(db, record, worker_id, "kick", "Phục hồi unban sau restart")
                return
            if current.status == ChatMemberStatus.LEFT:
                await db.finish_expiration(group_id, user_id, worker_id, "skipped_left")
                await db.log_action(group_id=group_id, moderator_id=None, target_user_id=user_id,
                                    action="verification_expired_left", reason="Thành viên đã rời nhóm trước khi phục hồi")
                return
            if kick_phase == "unban_pending":
                await _finish_expiration_action(db, record, worker_id, "kick", "Đã được unban trước khi phục hồi")
                return

        defaults = {"verification_enabled": settings.verification_enabled,
                    "verification_hours": settings.verification_hours,
                    "warning_limit": settings.warning_limit, "moderators": [], "other_settings": {}}
        group_settings = await db.get_settings(group_id, defaults)
        if not group_settings.get("verification_enabled", True):
            await db.finish_expiration(group_id, user_id, worker_id, "disabled")
            return
        if await db.is_whitelisted(group_id, user_id):
            await db.finish_expiration(group_id, user_id, worker_id, "exempt")
            await db.log_action(group_id=group_id, moderator_id=None, target_user_id=user_id,
                                action="verification_exempt", reason="Whitelist")
            return

        member = await _get_member_or_left(bot, group_id, user_id)
        if member.status == ChatMemberStatus.BANNED:
            # If a prior attempt reached the ban API but did not finish unbanning, recover it.
            if kick_phase == "ban_started":
                reason = "Trạng thái ban mơ hồ sau lần kiểm tra thứ hai; cần admin kiểm tra trước khi gỡ ban"
                await _finish_expiration_action(db, record, worker_id, "uncertain_ban", reason)
            elif kick_phase == "unban_pending":
                await bot.unban_chat_member(chat_id=group_id, user_id=user_id, only_if_banned=True)
                await _finish_expiration_action(db, record, worker_id, "kick", "Phục hồi unban sau restart")
            else:
                # An administrator may have banned this user independently; do not undo that ban.
                await db.finish_expiration(group_id, user_id, worker_id, "already_banned")
                await db.log_action(group_id=group_id, moderator_id=None, target_user_id=user_id,
                                    action="verification_expired_already_banned", reason="Đã bị ban trước khi bot xử lý")
            return
        if member.status == ChatMemberStatus.LEFT:
            if kick_phase == "unban_pending":
                await _finish_expiration_action(db, record, worker_id, "kick", "Đã unban trước khi tiến trình dừng")
            else:
                await db.finish_expiration(group_id, user_id, worker_id, "skipped_left")
                await db.log_action(group_id=group_id, moderator_id=None, target_user_id=user_id,
                                    action="verification_expired_left", reason="Thành viên đã rời nhóm")
            return
        if member.status in {ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR}:
            await db.finish_expiration(group_id, user_id, worker_id, "protected_admin")
            await db.log_action(group_id=group_id, moderator_id=None, target_user_id=user_id,
                                action="verification_admin_exempt", reason="Không kick owner/admin")
            return

        ok, why = await check_kick_rights(bot, group_id)
        if not ok:
            paused = await db.pause_expired_verifications(group_id, why)
            if paused:
                await notify_owner_kick_paused(bot, settings.owner_id, group_id, record.get("group_name"), why)
            logger.warning("Tạm dừng kick quá hạn nhóm %s: %s", group_id, why)
            return
        if not await db.begin_expiration_kick(group_id, user_id, worker_id):
            # A media update may have atomically verified the member after this task was claimed.
            await db.finish_expiration(group_id, user_id, worker_id, "not_required")
            return
        await db.set_kick_phase(group_id, user_id, worker_id, "ban_started")
        await bot.ban_chat_member(chat_id=group_id, user_id=user_id)
        await db.set_kick_phase(group_id, user_id, worker_id, "unban_pending")
        await bot.unban_chat_member(chat_id=group_id, user_id=user_id, only_if_banned=True)
        await _finish_expiration_action(db, record, worker_id, "kick", "Không xác minh trước deadline")
        if record.get("prompt_message_id"):
            try:
                await bot.delete_message(group_id, record["prompt_message_id"])
            except Exception:
                logger.info("Không xóa được tin nhắc xác minh trong nhóm %s", group_id)
        await notify_log_channel(bot, db, group_id=group_id, action="kick", target_id=user_id,
                                 reason="Không xác minh trước deadline")
    except (BadRequest, Forbidden) as exc:
        text = str(exc).lower()
        if any(marker in text for marker in (*_MEMBER_GONE_MARKERS, *_CHAT_UNAVAILABLE_MARKERS)):
            logger.warning("Không truy cập được nhóm %s cho user %s: %s", group_id, user_id,
                           exc.__class__.__name__)
            try:
                await db.finish_expiration(group_id, user_id, worker_id, "skipped_left", str(exc)[:500])
                await db.log_action(group_id=group_id, moderator_id=None, target_user_id=user_id,
                                    action="verification_expired_unavailable", reason=str(exc)[:500])
            except Exception:
                logger.exception("Không lưu được trạng thái bỏ qua cho group=%s user=%s", group_id, user_id)
            return
        logger.warning("Telegram từ chối xử lý deadline group=%s user=%s: %s", group_id, user_id,
                       exc.__class__.__name__)
        try:
            await db.retry_expiration(group_id, user_id, worker_id, attempt, exc.__class__.__name__)
        except Exception:
            logger.exception("Không lưu được trạng thái retry cho group=%s user=%s", group_id, user_id)
        return
    except Exception as exc:
        logger.exception("Xử lý deadline thất bại cho group=%s user=%s", group_id, user_id)
        try:
            await db.retry_expiration(group_id, user_id, worker_id, attempt, exc.__class__.__name__)
        except Exception:
            logger.exception("Không lưu được trạng thái retry cho group=%s user=%s", group_id, user_id)


async def process_claimed_manual_kick_recovery(bot, db, record: dict, worker_id: str) -> None:
    group_id, user_id = int(record["group_id"]), int(record["user_id"])
    request_id = str(record["request_id"])
    attempt = int(record.get("attempts", 1))
    phase = record.get("phase")
    try:
        member = await _get_member_or_left(bot, group_id, user_id)
        if phase == "unban_pending":
            if member.status == ChatMemberStatus.BANNED:
                await bot.unban_chat_member(chat_id=group_id, user_id=user_id, only_if_banned=True)
                reason = "Đã khôi phục bước unban của lệnh kick thủ công"
            else:
                reason = "Thành viên không còn bị ban khi scheduler khôi phục lệnh kick"
            status, action = "completed", "manual_kick_recovered"
        elif phase == "ban_started" and member.status == ChatMemberStatus.BANNED:
            # The API may have succeeded before the process stopped. Ownership is unknowable,
            # so preserve the ban and require an administrator to decide whether to unban.
            reason = "Ban thủ công có kết quả mơ hồ; cần admin kiểm tra trước khi gỡ ban"
            status, action = "uncertain_ban", "manual_kick_ambiguous_ban"
        else:
            reason = "Không xác nhận được lệnh ban thủ công; không tự phát lại lệnh"
            status, action = "failed", "manual_kick_not_confirmed"

        if status == "completed":
            await db.enqueue_kickban_history(
                event_id=f"manual-kick:{request_id}", group_id=group_id, user_id=user_id,
                action="kick", reason=record.get("reason") or reason,
                actor_id=record.get("actor_id"), source="scheduler_recovery",
                details={"kick_request_id": request_id}, cleanup_ready=True,
            )
            await db.purge_kickban_history_event(f"manual-kick:{request_id}")
        elif status == "uncertain_ban":
            await db.enqueue_kickban_history(
                event_id=f"manual-kick:{request_id}", group_id=group_id, user_id=user_id,
                action="uncertain_ban", reason=reason, actor_id=record.get("actor_id"),
                source="scheduler_recovery", details={"kick_request_id": request_id},
                cleanup_ready=True,
            )
            await db.purge_kickban_history_event(f"manual-kick:{request_id}")

        await db.finish_manual_kick_recovery(request_id, worker_id, status, reason if status != "completed" else None)
        if status == "completed":
            await notify_log_channel(bot, db, group_id=group_id, action="kick", target_id=user_id,
                                     actor_id=record.get("actor_id"), reason=record.get("reason"))
        if status in {"completed", "uncertain_ban", "failed"}:
            await db.delete_terminal_manual_kick_recovery(request_id)
        try:
            await db.log_action(
                group_id=group_id, moderator_id=None, target_user_id=user_id,
                action=action, reason=reason,
                event_id=f"manual-kick-recovery:{request_id}:{status}",
            )
        except Exception:
            logger.exception("Không lưu được audit log recovery manual kick %s", request_id)
    except Exception as exc:
        logger.exception("Recovery manual kick thất bại cho group=%s user=%s", group_id, user_id)
        try:
            await db.defer_manual_kick_recovery(request_id, worker_id, attempt, exc.__class__.__name__)
        except Exception:
            logger.exception("Không lưu được retry recovery manual kick %s", request_id)


async def _remind_in_group(bot, record: dict, minutes: int, deadline_text: str) -> None:
    """Tin nhắc ngắn trong nhóm khi không gửi được cảnh báo riêng cho thành viên."""
    group_id, user_id = int(record["group_id"]), int(record["user_id"])
    username = record.get("username")
    label = f"@{username}" if username else "bạn"
    try:
        await bot.send_message(
            chat_id=group_id,
            text=(f"{mention(user_id, label)}, chỉ còn {minutes} phút để gửi ảnh hoặc video trong nhóm "
                  "và hoàn tất xác minh, nếu không bạn sẽ bị loại khỏi nhóm.\n"
                  f"Hạn chót: {deadline_text}."),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except TelegramError:
        logger.warning("Không gửi được nhắc xác minh trong nhóm %s cho user %s", group_id, user_id)


async def process_due_verification_reminders(bot, db, worker_id: str) -> None:
    while True:
        record = await db.claim_due_verification_reminder(worker_id)
        if not record:
            return
        group_id, user_id = int(record["group_id"]), int(record["user_id"])
        try:
            current = await db.get_verification_record(group_id, user_id)
            if (not current or current.get("verification_status") != "pending"
                    or current.get("reminder_claimed_by") != worker_id
                    or current.get("kick_status") in {"disabled", "exempt", "completed", "skipped_left", "protected_admin"}
                    or as_utc(current["deadline"]) <= utc_now()):
                await db.finish_verification_reminder(group_id, user_id, worker_id, "skipped")
                continue

            minutes = int(current.get("reminder_minutes", 10))
            group_name = current.get("group_name") or str(group_id)
            deadline = format_vn(current["deadline"])
            await bot.send_message(
                chat_id=user_id,
                text=(f"Cảnh báo riêng: đã đến mốc nhắc {minutes} phút trước hạn xác minh trong nhóm {group_name}.\n"
                      "Gửi ảnh hoặc video Telegram trực tiếp trong nhóm trước hạn chót.\n"
                      f"Hạn chót: {deadline}."),
            )
            await db.finish_verification_reminder(group_id, user_id, worker_id, "sent")
        except Forbidden:
            logger.info("Không thể gửi nhắc xác minh riêng cho user=%s; bot chưa được mở chat", user_id)
            await db.finish_verification_reminder(group_id, user_id, worker_id, "unavailable", "private_chat_unavailable")
            # Người chưa mở chat với bot không nhận được cảnh báo riêng: nhắc ngắn trong nhóm.
            minutes = int(current.get("reminder_minutes", 10))
            await _remind_in_group(bot, current, minutes, format_vn(current["deadline"]))
        except TelegramError as exc:
            if is_ambiguous_network_error(exc):
                logger.warning("Kết quả gửi nhắc xác minh user=%s chưa rõ; không tự gửi lại", user_id)
                await db.finish_verification_reminder(
                    group_id, user_id, worker_id, "uncertain", exc.__class__.__name__
                )
                continue
            logger.warning("Telegram từ chối nhắc xác minh user=%s: %s", user_id, exc.__class__.__name__)
            await db.finish_verification_reminder(
                group_id, user_id, worker_id, "failed", exc.__class__.__name__
            )


SEND_STATUS_TEXT = {
    "sent": "đã gửi xong", "partial": "gửi được một phần", "failed": "thất bại",
    "uncertain": "chưa rõ kết quả do mất kết nối",
}


async def _notify_owner_of_schedule(
    bot, db, record: dict, status: str, delivered: list[int], failed: list[tuple[int, str]],
    pin_failed: list[tuple[int, str]], sent_items: list[dict], next_run: datetime | None = None,
) -> None:
    """Ghi lượt gửi (để thu hồi được) và nhắn báo cáo cho chủ bot. Lỗi ở đây không đổi kết quả lịch."""
    owner_id = record.get("owner_id")
    if owner_id is None:
        return
    dispatch_id = None
    if sent_items:
        dispatch_id = await db.create_send_dispatch(
            owner_id=int(owner_id), items=sent_items, source="scheduled",
        )
    names = {int(item["group_id"]): item["group_name"] for item in sent_items if item.get("group_name")}
    for group_id in [*(gid for gid, _ in failed), *(gid for gid, _ in pin_failed)]:
        if group_id not in names:
            group = await db.get_group(group_id)
            names[group_id] = str((group or {}).get("group_name") or group_id)

    total = len(record["group_ids"])
    lines = [f"Lịch gửi lúc {format_vn(record['run_at'])}: {SEND_STATUS_TEXT.get(status, status)}.",
             f"Thành công {len(delivered)}/{total} nhóm."]
    if failed:
        lines += ["", "Chi tiết lỗi:"] + [f"• {names.get(gid, gid)}: {reason}" for gid, reason in failed]
    if record.get("pin"):
        pinned = sum(1 for item in sent_items if item.get("pinned"))
        lines += ["", f"Đã ghim tin ở {pinned}/{len(delivered)} nhóm."]
        lines += [f"• {names.get(gid, gid)}: {reason}" for gid, reason in pin_failed]
    if next_run is not None:
        lines += ["", f"Lịch lặp {REPEAT_LABELS.get(record.get('repeat'), '')}: lần gửi tiếp theo lúc "
                      f"{format_vn(next_run)}. Hủy bằng /scheduled_sendto."]
    if status == "uncertain":
        lines += ["", "Hãy kiểm tra thủ công các nhóm chưa rõ kết quả, bot sẽ không tự gửi lại để tránh trùng."]
    markup = None
    if dispatch_id is not None:
        markup = InlineKeyboardMarkup([[InlineKeyboardButton(
            "Thu hồi lượt gửi này", callback_data=f"sendto_recall:{dispatch_id}",
        )]])
    await bot.send_message(chat_id=int(owner_id), text="\n".join(lines), reply_markup=markup)


async def _conclude_schedule(db, record: dict, worker_id: str, status: str, error: str | None = None):
    """Kết thúc một lượt chạy: lịch thường thành trạng thái cuối, lịch lặp được đặt lại mốc kế tiếp."""
    repeat = record.get("repeat")
    if not repeat:
        await db.finish_send_schedule(record["_id"], worker_id, status, *([error] if error else []))
        return None
    next_run = next_run_after(as_utc(record["run_at"]), repeat, utc_now())
    await db.reschedule_send_schedule(record["_id"], worker_id, next_run, status, error)
    return next_run


async def process_due_send_schedules(bot, db, worker_id: str) -> None:
    for stale in await db.list_stale_recurring_send_schedules():
        next_run = next_run_after(as_utc(stale["run_at"]), stale["repeat"], utc_now())
        if await db.rearm_stale_send_schedule(stale["_id"], next_run):
            logger.warning("Lịch lặp %s bị bỏ dở; đặt lại mốc %s", stale["_id"], next_run)
    stale_count = await db.mark_stale_send_schedules_uncertain()
    if stale_count:
        logger.warning("Đã đánh dấu %s lịch gửi có kết quả không rõ sau khi worker dừng", stale_count)
    while True:
        record = await db.claim_due_send_schedule(worker_id)
        if not record:
            return
        schedule_id = record["_id"]
        silent = bool(record.get("silent"))
        delivered: list[int] = []
        failed: list[tuple[int, str]] = []
        pin_failed: list[tuple[int, str]] = []
        sent_items: list[dict] = []
        message_ids = [int(message_id) for message_id in record["message_ids"]]
        status = "failed"
        next_run = None
        try:
            for raw_group_id in record["group_ids"]:
                group_id = int(raw_group_id)
                try:
                    new_ids = await copy_to_group(
                        bot, group_id, int(record["source_chat_id"]), message_ids, silent=silent,
                    )
                    delivered.append(group_id)
                except TelegramError as exc:
                    if is_ambiguous_network_error(exc):
                        raise
                    # Một nhóm lỗi (bot bị kick, hết quyền...) không được chặn các nhóm còn lại.
                    logger.warning("Telegram từ chối lịch gửi %s tại nhóm %s: %s",
                                   schedule_id, group_id, exc.__class__.__name__)
                    failed.append((group_id, failure_reason(exc)))
                    continue
                if new_ids:
                    pinned = False
                    if record.get("pin"):
                        try:
                            await pin_in_group(bot, group_id, new_ids[0], silent=silent)
                            pinned = True
                        except TelegramError as exc:
                            pin_failed.append((group_id, failure_reason(exc, action="ghim tin")))
                    sent_items.append({"group_id": group_id, "group_name": None,
                                       "message_ids": new_ids, "pinned": pinned})
            if not failed:
                status = "sent"
                next_run = await _conclude_schedule(db, record, worker_id, "sent")
            else:
                status = "partial" if delivered else "failed"
                detail = ", ".join(f"{gid}:{reason}" for gid, reason in failed[:10])
                next_run = await _conclude_schedule(
                    db, record, worker_id, status,
                    f"delivered_groups={len(delivered)}; failed_groups={detail}",
                )
        except NetworkError as exc:
            logger.warning("Lịch gửi %s có kết quả không rõ do lỗi mạng; không tự gửi lại", schedule_id)
            status = "uncertain"
            next_run = await _conclude_schedule(
                db, record, worker_id, "uncertain",
                f"{exc.__class__.__name__}; delivered_groups={len(delivered)}",
            )
        except Exception as exc:
            logger.exception("Lịch gửi %s gặp lỗi nội bộ", schedule_id)
            next_run = await _conclude_schedule(db, record, worker_id, "failed", exc.__class__.__name__)
        try:
            await _notify_owner_of_schedule(
                bot, db, record, status, delivered, failed, pin_failed, sent_items, next_run,
            )
        except Exception:
            logger.exception("Không gửi được báo cáo lịch gửi %s cho chủ bot", schedule_id)


async def resume_paused_kicks_if_allowed(bot, db) -> None:
    """Chạy lại các lượt kick đang tạm dừng khi bot đã có quyền trở lại."""
    for group_id in await db.list_rights_paused_groups():
        ok, _ = await check_kick_rights(bot, group_id)
        if not ok:
            continue
        await db.resume_paused_verifications(group_id)
        await db.resume_paused_rules_pending(group_id)


async def scheduler_loop(bot, db, settings, stop_event: asyncio.Event | None = None) -> None:
    worker_id = f"{socket.gethostname()}-{uuid.uuid4().hex[:12]}"
    stop_event = stop_event or asyncio.Event()
    logger.info("Deadline scheduler đã khởi động; interval=%ss", settings.scheduler_interval_seconds)
    while not stop_event.is_set():
        try:
            await resume_paused_kicks_if_allowed(bot, db)
            record = await db.claim_expired(
                worker_id, grace_seconds=settings.verification_grace_seconds
            )
            while record:
                await process_claimed_expiration(bot, db, settings, record, worker_id)
                record = await db.claim_expired(
                    worker_id, grace_seconds=settings.verification_grace_seconds
                )
            recovery = await db.claim_manual_kick_recovery(worker_id)
            while recovery:
                await process_claimed_manual_kick_recovery(bot, db, recovery, worker_id)
                recovery = await db.claim_manual_kick_recovery(worker_id)
            await reconcile_unready_kickban_cleanups(db)
            await process_pending_kickban_cleanups(db, worker_id)
            await process_due_verification_reminders(bot, db, worker_id)
            await process_due_send_schedules(bot, db, worker_id)
            await process_due_reports(bot, db)
            await process_raid_expirations(bot, db, settings)
            await rules.expire(bot, db, settings.owner_id)
            await process_night_lock(bot, db)
        except Exception:
            logger.exception("Không quét được deadline; sẽ thử lại ở chu kỳ kế tiếp")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.scheduler_interval_seconds)
        except asyncio.TimeoutError:
            pass
    logger.info("Deadline scheduler đã dừng")
