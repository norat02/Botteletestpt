from __future__ import annotations


from services.audit_channel import notify_log_channel
from utils.network import retry_network_call


async def remove_member(
    bot, chat_id: int, user_id: int, *, db=None, request_id: str | None = None,
    reason: str | None = None, actor_id: int | None = None,
) -> None:
    """Kick without leaving a permanent ban; the caller must check admin protection."""
    if db is not None and request_id:
        record, created = await db.start_manual_kick(request_id, chat_id, user_id, reason, actor_id)
        if not created:
            if record and record.get("status") == "completed":
                return
            if record and record.get("status") == "uncertain_ban":
                raise RuntimeError("Kết quả ban trước đó còn mơ hồ; admin cần kiểm tra. Bot không phát lại lệnh.")
            raise RuntimeError("Yêu cầu kick này đã được ghi nhận và đang chờ xử lý; không gửi lại lệnh ban.")

        phase = "ban_started"
        try:
            await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
            phase_saved = await db.set_manual_kick_phase(request_id, request_id, "unban_pending")
            if not phase_saved:
                raise RuntimeError("Không xác nhận được quyền sở hữu lease recovery trước bước unban.")
            phase = "unban_pending"
            await retry_network_call(
                lambda: bot.unban_chat_member(chat_id=chat_id, user_id=user_id, only_if_banned=True),
                label=f"Telegram unban sau kick ({chat_id}/{user_id})", max_attempts=3,
                initial_delay=1.0, max_delay=4.0,
            )
            event_id = f"manual-kick:{request_id}"
            await db.enqueue_kickban_history(
                event_id=event_id, group_id=chat_id, user_id=user_id, action="kick",
                reason=reason or "Không nêu lý do", actor_id=actor_id, source="bot_command",
                details={"kick_request_id": str(request_id)}, cleanup_ready=True,
            )
            await db.purge_kickban_history_event(event_id)
            await db.finish_manual_kick_recovery(request_id, request_id, "completed")
            await db.delete_terminal_manual_kick_recovery(request_id)
            await notify_log_channel(bot, db, group_id=chat_id, action="kick", target_id=user_id,
                                     actor_id=actor_id, reason=reason)
            return
        except Exception as exc:
            try:
                await db.defer_manual_kick_recovery(request_id, request_id, 1, exc.__class__.__name__)
            except Exception:
                # The active lease remains in MongoDB and will expire for scheduler recovery.
                pass
            if phase == "unban_pending":
                raise RuntimeError(
                    "Kick đã được ghi nhận; bước gỡ ban đang chờ scheduler khôi phục."
                ) from exc
            raise RuntimeError(
                "Kết quả ban chưa rõ; scheduler sẽ kiểm tra trạng thái và không tự gỡ ban mơ hồ."
            ) from exc

    await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
    try:
        await retry_network_call(
            lambda: bot.unban_chat_member(chat_id=chat_id, user_id=user_id, only_if_banned=True),
            label=f"Telegram unban sau kick ({chat_id}/{user_id})", max_attempts=None,
            initial_delay=1.0, max_delay=30.0,
        )
    except Exception as exc:
        raise RuntimeError(
            "Telegram đã xác nhận ban nhưng không gỡ được ban; thành viên có thể vẫn bị cấm. "
            "Kiểm tra quyền bot và trạng thái thành viên."
        ) from exc
    await notify_log_channel(bot, db, group_id=chat_id, action="kick", target_id=user_id,
                             actor_id=actor_id, reason=reason)
