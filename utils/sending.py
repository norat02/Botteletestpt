"""Helper dùng chung cho gửi ngay (/sendto) và gửi hẹn giờ (scheduler)."""
from __future__ import annotations

import asyncio

from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from utils.network import _retry_after_seconds


def message_ids_from(result) -> list[int]:
    """Lấy message_id thật từ kết quả copy_message (MessageId) hoặc copy_messages (tuple)."""
    items = result if isinstance(result, (list, tuple)) else [result]
    ids: list[int] = []
    for item in items:
        value = getattr(item, "message_id", None)
        if isinstance(value, int) and not isinstance(value, bool):
            ids.append(value)
    return ids


async def copy_to_group(
    bot, group_id: int, from_chat_id: int, message_ids: list[int], *, silent: bool = False
) -> list[int]:
    """Sao chép nội dung tới một nhóm, trả về message_id mới tạo trong nhóm đó.

    RetryAfter nghĩa là Telegram từ chối trước khi xử lý nên chờ rồi gửi lại không gây trùng.
    NetworkError KHÔNG được retry ở đây vì kết quả có thể đã được gửi.
    """
    extra = {"disable_notification": True} if silent else {}
    for attempt in range(3):
        try:
            if len(message_ids) == 1:
                result = await bot.copy_message(
                    chat_id=group_id, from_chat_id=from_chat_id, message_id=message_ids[0], **extra,
                )
            else:
                result = await bot.copy_messages(
                    chat_id=group_id, from_chat_id=from_chat_id, message_ids=message_ids, **extra,
                )
            return message_ids_from(result)
        except RetryAfter as exc:
            if attempt == 2:
                raise
            await asyncio.sleep(min(60.0, _retry_after_seconds(exc)) + 0.5)
    return []


async def pin_in_group(bot, group_id: int, message_id: int, *, silent: bool = False) -> None:
    await bot.pin_chat_message(chat_id=group_id, message_id=message_id, disable_notification=silent)


async def delete_in_group(bot, group_id: int, message_ids: list[int]) -> None:
    for start in range(0, len(message_ids), 100):  # delete_messages nhận tối đa 100 id
        await bot.delete_messages(chat_id=group_id, message_ids=message_ids[start:start + 100])


def failure_reason(exc: BaseException, *, action: str = "gửi") -> str:
    """Giải thích lỗi Telegram bằng tiếng Việt để chủ bot biết cần làm gì."""
    text = str(exc).lower()
    if isinstance(exc, RetryAfter):
        return "bị Telegram giới hạn tốc độ"
    if isinstance(exc, Forbidden):
        return "bot bị chặn, bị kick hoặc không có quyền " + action
    if isinstance(exc, BadRequest):
        if "chat not found" in text:
            return "không tìm thấy nhóm (bot đã rời hoặc nhóm bị xóa)"
        if "message to delete not found" in text or "message_id_invalid" in text:
            return "tin nhắn đã bị xóa từ trước"
        if "message to copy not found" in text:
            return "tin gốc của mẫu đã bị xóa khỏi chat với bot (mẫu không còn dùng được)"
        if "can't be deleted" in text or "cant be deleted" in text:
            return "Telegram không cho xóa (quá 48 giờ hoặc bot thiếu quyền xóa)"
        if "not enough rights" in text or "have no rights" in text or "administrator rights" in text:
            return "bot thiếu quyền " + action
        return "Telegram từ chối yêu cầu"
    if isinstance(exc, TelegramError):
        return "lỗi Telegram"
    return "lỗi không xác định"
