"""Menu /report: bật tắt báo cáo tự động và gửi thử."""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from handlers import private_send as ps
from services.reports import MODE_SPANS, build_report
from utils.helpers import format_vn, next_report_time, utc_now

logger = logging.getLogger(__name__)

HOURS = (6, 8, 12, 18, 20, 22)
MODE_LABELS = {"off": "đang tắt", "daily": "hàng ngày", "weekly": "hàng tuần (sáng thứ Hai)"}
CALLBACK_PATTERN = r"^report_(?:set:(?:off|daily|weekly)|hour:\d{1,2}|now)$"


def _markup(settings: dict) -> InlineKeyboardMarkup:
    mode, hour = settings["mode"], settings["hour"]

    def mark(label: str, active: bool) -> str:
        return f"✓ {label}" if active else label

    return InlineKeyboardMarkup([
        [InlineKeyboardButton(mark("Tắt", mode == "off"), callback_data="report_set:off"),
         InlineKeyboardButton(mark("Hàng ngày", mode == "daily"), callback_data="report_set:daily"),
         InlineKeyboardButton(mark("Hàng tuần", mode == "weekly"), callback_data="report_set:weekly")],
        [InlineKeyboardButton(mark(f"{h}h", h == hour), callback_data=f"report_hour:{h}") for h in HOURS[:3]],
        [InlineKeyboardButton(mark(f"{h}h", h == hour), callback_data=f"report_hour:{h}") for h in HOURS[3:]],
        [InlineKeyboardButton("Gửi thử báo cáo ngay", callback_data="report_now")],
    ])


def _text(settings: dict) -> str:
    lines = ["BÁO CÁO TỰ ĐỘNG", f"Chế độ: {MODE_LABELS[settings['mode']]}",
             f"Giờ gửi: {settings['hour']:02d}:00 (giờ VN)"]
    if settings["mode"] != "off" and settings.get("next_run_at"):
        lines.append(f"Lần gửi tiếp theo: {format_vn(settings['next_run_at'])}")
    lines.append("\nNội dung: số người xác minh, kick, ban, cảnh cáo, mute theo từng nhóm và số người đang chờ.")
    return "\n".join(lines)


async def report_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ps._require_owner_private(update, context):
        return
    db = context.application.bot_data["db"]
    settings = await db.get_report_settings(ps._owner_id(context))
    await update.effective_message.reply_text(_text(settings), reply_markup=_markup(settings))


async def report_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not await ps._require_owner_private(update, context):
        await query.answer(ps.DENIED_TEXT, show_alert=True)
        return
    db = context.application.bot_data["db"]
    owner_id = ps._owner_id(context)
    action, _, value = (query.data or "").removeprefix("report_").partition(":")

    if action == "now":
        settings = await db.get_report_settings(owner_id)
        mode = settings["mode"] if settings["mode"] in MODE_SPANS else "daily"
        now = utc_now()
        text = await build_report(db, now - MODE_SPANS[mode], now, mode)
        await query.answer("Đang gửi báo cáo thử.")
        await query.message.reply_text(text)
        return

    settings = await db.get_report_settings(owner_id)
    mode, hour = settings["mode"], settings["hour"]
    if action == "set":
        mode = value
    elif action == "hour":
        hour = int(value)
        if hour not in HOURS:
            await query.answer("Giờ không hợp lệ.", show_alert=True)
            return
    next_run = None if mode == "off" else next_report_time(utc_now(), mode, hour)
    await db.set_report_settings(owner_id, mode=mode, hour=hour, next_run_at=next_run)
    settings = {"mode": mode, "hour": hour, "next_run_at": next_run}
    await query.answer("Đã lưu.")
    try:
        await query.edit_message_text(_text(settings), reply_markup=_markup(settings))
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise
