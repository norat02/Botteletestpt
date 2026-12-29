from __future__ import annotations

from telegram import Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from utils.helpers import format_vn
from utils.permissions import can_moderate, require_owner


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, context):
        return
    chat = update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await update.effective_message.reply_text("Lệnh này chỉ dùng trong nhóm.")
        return
    values = await context.application.bot_data["db"].stats(chat.id)
    await update.effective_message.reply_text(
        "Thống kê nhóm (MongoDB)\n"
        f"Đã xác minh: {values['verified']}\nĐang chờ: {values['pending']}\n"
        f"Bị kick do hết hạn: {values['kicked']}\nTổng cảnh cáo hiện tại: {values['warnings']}\n"
        f"Lượt xác minh thành công: {values['verification_successes']}"
    )


async def logs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    allowed, reason = await can_moderate(update, context, permission="admin")
    if not allowed:
        await update.effective_message.reply_text(reason)
        return
    rows = await context.application.bot_data["db"].recent_logs(update.effective_chat.id, 20)
    if not rows:
        await update.effective_message.reply_text("Nhóm chưa có nhật ký.")
        return
    lines = ["Nhật ký gần đây:"]
    for row in rows:
        stamp = format_vn(row["timestamp"])
        target = row.get("target_user_id")
        reason_text = f" — {row['reason']}" if row.get("reason") else ""
        lines.append(f"{stamp}: {row['action']}" + (f" — user {target}" if target else "") + reason_text)
    await update.effective_message.reply_text("\n".join(lines))
