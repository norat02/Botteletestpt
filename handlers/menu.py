from __future__ import annotations

import re
from typing import Awaitable, Callable

from telegram import ReplyKeyboardMarkup, Update
from telegram.ext import ContextTypes, MessageHandler, filters

from handlers import admin, cultivation, private_send, reports, send_library
from handlers import security as security_handlers
from handlers import settings as group_settings_handlers
from services import rules

# Bảng menu nút bấm (2 cột) trong chat riêng với chủ bot: (nhãn nút, tên thao tác).
MENU_ROWS: list[list[tuple[str, str]]] = [
    [("📢 Gửi tin", "sendto"), ("🕒 Lịch gửi", "scheduled_sendto")],
    [("📜 Lịch sử gửi", "sendto_history"), ("📚 Thư viện gửi", "sendto_library")],
    [("📈 Báo cáo", "report"), ("🚫 Danh sách đen", "gbans")],
    [("🛡 Nội quy", "noiquy"), ("🧹 Hủy gửi", "cancel_sendto")],
    [("⚙️ Trạng thái", "status"), ("❓ Trợ giúp", "help")],
    [("💎 Tu tiên", "tu_tien"), ("🌙 Khóa đêm", "khoadem")],
    [("👋 Lời chào", "loichao"), ("🧾 Nhật ký", "kenh_nhatky")],
]

LABEL_TO_ACTION = {label: action for row in MENU_ROWS for label, action in row}

MENU_TEXT = "Chọn thao tác trong bảng menu bên dưới."


def _actions() -> dict[str, Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]]:
    return {
        "sendto": private_send.send_to,
        "scheduled_sendto": private_send.list_scheduled_send_to,
        "sendto_history": private_send.send_history,
        "sendto_library": send_library.library_view,
        "report": reports.report_menu,
        "gbans": security_handlers.gbans_command,
        "noiquy": rules.command,
        "cancel_sendto": private_send.cancel_send_to,
        "status": admin.status,
        "help": admin.help_command,
        "tu_tien": cultivation.profile,
        "khoadem": group_settings_handlers.night_lock_command,
        "loichao": group_settings_handlers.welcome_command,
        "kenh_nhatky": group_settings_handlers.log_channel_command,
    }


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[label for label, _ in row] for row in MENU_ROWS],
        resize_keyboard=True,
    )


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await private_send._require_owner_private(update, context):
        return
    await update.effective_message.reply_text(MENU_TEXT, reply_markup=main_keyboard())


def text_handler() -> MessageHandler:
    """Bấm nút menu (chữ trùng nhãn) sẽ chạy đúng thao tác như gõ lệnh."""
    pattern = "^(" + "|".join(re.escape(label) for label in LABEL_TO_ACTION) + ")$"

    async def handle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        action = LABEL_TO_ACTION.get((message.text or "").strip()) if message else None
        if action is None:
            return
        context.args = []
        await _actions()[action](update, context)

    return MessageHandler(
        filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND & filters.Regex(pattern),
        handle,
    )
