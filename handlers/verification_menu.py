"""Menu nút bấm gộp mọi thao tác xác minh vào một lệnh /verification.

- Callback không giữ state: mọi thông tin nằm trong callback_data và MongoDB.
- Mục quản trị chỉ OWNER_ID dùng được (kiểm tra lại ở MỖI lần bấm).
- Mục cá nhân luôn áp dụng cho người bấm, không phải người mở menu.
- Các lệnh cũ (/verification_on, /my_verification...) vẫn hoạt động.
"""
from __future__ import annotations

import asyncio
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from handlers.verification import (_retry_database_operation, build_my_verification_text,
                                   group_defaults)
from utils.helpers import format_vn
from utils.permissions import can_moderate, check_join_gate_rights

logger = logging.getLogger(__name__)

CALLBACK_PATTERN = r"^verif:(?:home|toggle|time|settime:\d{1,3}|pending|exempt|diag|me|setrem:\d{1,2}|close:\d+)$"
TIME_PRESETS = (6, 12, 24, 48, 72, 168)
REMINDER_PRESETS = (5, 10, 15, 30, 60)
GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
ADMIN_ONLY_TEXT = "Mục này chỉ dành cho OWNER_ID."


def _button(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=f"verif:{data}")


def _back_row() -> list[InlineKeyboardButton]:
    return [_button("‹ Quay lại", "home")]


def _main_markup(*, is_admin: bool, enabled: bool, opener_id: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if is_admin:
        rows.append([_button("Tắt xác minh" if enabled else "Bật xác minh", "toggle")])
        rows.append([_button("Đổi thời hạn", "time"), _button("Đang chờ", "pending")])
        rows.append([_button("Danh sách miễn xác minh", "exempt"), _button("Kiểm tra bot", "diag")])
    rows.append([_button("Trạng thái của tôi", "me")])
    rows.append([_button(f"Nhắc {m}p", f"setrem:{m}") for m in REMINDER_PRESETS[:3]])
    rows.append([_button(f"Nhắc {m}p", f"setrem:{m}") for m in REMINDER_PRESETS[3:]])
    rows.append([_button("Đóng", f"close:{opener_id}")])
    return InlineKeyboardMarkup(rows)


async def _is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    allowed, _ = await can_moderate(update, context, permission="admin")
    return allowed


async def _render_main(
    update: Update, context: ContextTypes.DEFAULT_TYPE, chat, opener_id: int
) -> tuple[str, InlineKeyboardMarkup]:
    db = context.application.bot_data["db"]
    if not await _is_admin(update, context):
        text = (
            "MENU XÁC MINH\n\n"
            "Trạng thái của tôi: nhận kết quả qua tin nhắn riêng.\n"
            "Nhắc 5p-60p: đặt mốc nhắc riêng trước hạn chót."
        )
        return text, _main_markup(is_admin=False, enabled=True, opener_id=opener_id)

    settings, pending = await asyncio.gather(
        _retry_database_operation(
            lambda: db.get_settings(chat.id, group_defaults(context)), "Đọc cài đặt xác minh"
        ),
        _retry_database_operation(
            lambda: db.verification.count_documents(
                {"group_id": int(chat.id), "verification_status": "pending"}
            ),
            "Đếm thành viên chờ xác minh",
        ),
    )
    enabled = bool(settings.get("verification_enabled", True))
    text = (
        "MENU XÁC MINH\n\n"
        f"Xác minh: {'bật' if enabled else 'tắt'}\n"
        f"Thời hạn: {settings.get('verification_hours', 24)} giờ\n"
        f"Đang chờ: {pending}\n\n"
        "Nhắc 5p-60p: đặt mốc nhắc riêng của bạn trước hạn chót."
    )
    return text, _main_markup(is_admin=True, enabled=enabled, opener_id=opener_id)


async def _edit(query, text: str, markup: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except BadRequest as exc:
        # Bấm lại đúng trang đang mở: Telegram báo "not modified", không phải lỗi thật.
        if "not modified" not in str(exc).lower():
            raise


async def verification_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user:
        return
    if chat.type not in GROUP_TYPES:
        await message.reply_text("Dùng /verification trong nhóm cần quản lý xác minh.")
        return
    try:
        text, markup = await _render_main(update, context, chat, int(user.id))
    except Exception:
        logger.exception("Không dựng được menu xác minh cho nhóm %s", chat.id)
        await message.reply_text("Chưa mở được menu xác minh. Hãy thử lại sau.")
        return
    await message.reply_text(text, reply_markup=markup)


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message:
        return
    chat = query.message.chat
    if chat.type not in GROUP_TYPES:
        await query.answer()
        return

    action, _, arg = (query.data or "").removeprefix("verif:").partition(":")
    try:
        await _dispatch(update, context, query, chat, action, arg)
    except TelegramError:
        logger.exception("Telegram lỗi khi xử lý menu xác minh (%s)", action)
        await _safe_answer(query, "Telegram báo lỗi, hãy thử lại.", alert=True)
    except Exception:
        logger.exception("Lỗi xử lý menu xác minh (%s)", action)
        await _safe_answer(query, "Có lỗi xảy ra, hãy thử lại sau.", alert=True)


async def _safe_answer(query, text: str | None = None, *, alert: bool = False) -> None:
    try:
        await query.answer(text, show_alert=alert)
    except TelegramError:
        logger.info("Không trả lời được callback query")


async def _dispatch(update, context, query, chat, action: str, arg: str) -> None:
    db = context.application.bot_data["db"]
    user = query.from_user

    # ---- mục cá nhân: luôn áp dụng cho người bấm, không đụng tới tin nhắn chung ----
    if action == "me":
        text = await build_my_verification_text(db, chat.id, user.id)
        try:
            await context.bot.send_message(chat_id=user.id, text=text)
        except TelegramError:
            await query.answer(
                "Không gửi được tin riêng. Hãy mở chat với bot, gửi /start rồi bấm lại.",
                show_alert=True,
            )
            return
        await query.answer("Đã gửi trạng thái vào tin nhắn riêng.")
        return

    if action == "setrem":
        minutes = int(arg)
        if minutes not in REMINDER_PRESETS:
            await query.answer("Mốc nhắc không hợp lệ.", show_alert=True)
            return
        await _retry_database_operation(
            lambda: db.set_verification_reminder_minutes(chat.id, user.id, minutes),
            "Lưu thời gian nhắc xác minh",
        )
        await query.answer(f"Đã đặt nhắc riêng trước hạn {minutes} phút.")
        return

    if action == "close":
        opener_id = int(arg)
        if user.id != opener_id and not await _is_admin(update, context):
            await query.answer("Chỉ người mở menu hoặc OWNER_ID mới đóng được.", show_alert=True)
            return
        await query.answer()
        try:
            await query.message.delete()
        except TelegramError:
            await _edit(query, "Đã đóng menu xác minh.", InlineKeyboardMarkup([]))
        return

    if action == "home":
        text, markup = await _render_main(update, context, chat, user.id)
        await _edit(query, text, markup)
        await query.answer()
        return

    # ---- mục quản trị: kiểm tra owner ở mỗi lần bấm ----
    if not await _is_admin(update, context):
        await query.answer(ADMIN_ONLY_TEXT, show_alert=True)
        return

    if action == "toggle":
        settings = await db.get_settings(chat.id, group_defaults(context))
        new_state = not bool(settings.get("verification_enabled", True))
        if new_state:
            ok, why = await check_join_gate_rights(context.bot, chat.id)
            if not ok:
                await query.answer(f"Chưa bật được xác minh. {why}", show_alert=True)
                return
        await db.set_verification_enabled(chat.id, new_state)
        await db.log_action(
            group_id=chat.id, moderator_id=user.id, target_user_id=None,
            action="verification_enabled" if new_state else "verification_disabled",
        )
        text, markup = await _render_main(update, context, chat, user.id)
        await _edit(query, text, markup)
        await query.answer("Đã bật xác minh." if new_state else "Đã tắt xác minh.")
        return

    if action == "time":
        settings = await db.get_settings(chat.id, group_defaults(context))
        current = int(settings.get("verification_hours", 24))
        buttons = [_button(f"{h} giờ", f"settime:{h}") for h in TIME_PRESETS]
        markup = InlineKeyboardMarkup([buttons[:3], buttons[3:], _back_row()])
        await _edit(
            query,
            f"Thời hạn hiện tại: {current} giờ.\nChọn thời hạn mới (áp dụng cho thành viên tham gia sau này).\n"
            "Cần số khác: /verification_time <1-168>.",
            markup,
        )
        await query.answer()
        return

    if action == "settime":
        hours = int(arg)
        if not 1 <= hours <= 168:
            await query.answer("Thời gian phải từ 1 đến 168 giờ.", show_alert=True)
            return
        await db.update_settings(chat.id, {"verification_hours": hours})
        await db.log_action(
            group_id=chat.id, moderator_id=user.id, target_user_id=None,
            action="verification_time_changed", reason=f"{hours} giờ",
        )
        text, markup = await _render_main(update, context, chat, user.id)
        await _edit(query, text, markup)
        await query.answer(f"Đã đặt thời hạn {hours} giờ.")
        return

    if action == "pending":
        rows = await db.list_pending(chat.id, 25)
        if not rows:
            text = "Không có thành viên nào đang chờ xác minh."
        else:
            lines = ["Đang chờ xác minh:"]
            for item in rows:
                deadline = format_vn(item["deadline"])
                lines.append(f"• {item.get('username') or item['user_id']} | ID {item['user_id']} | hạn {deadline}")
            text = "\n".join(lines)
        await _edit(query, text, InlineKeyboardMarkup([_back_row()]))
        await query.answer()
        return

    if action == "diag":
        text = await _diagnose(context, chat)
        await _edit(query, text, InlineKeyboardMarkup([_back_row()]))
        await query.answer()
        return

    if action == "exempt":
        rows = await db.list_whitelist(chat.id, 20)
        lines = ["Danh sách miễn xác minh:"]
        lines += [f"• ID {item['user_id']}" + (f" | {item['reason']}" if item.get("reason") else "")
                  for item in rows] or ["(trống)"]
        lines.append("\nThêm: /verification_exempt <user_id> [lý do]\nGỡ: /verification_exempt remove <user_id>")
        await _edit(query, "\n".join(lines), InlineKeyboardMarkup([_back_row()]))
        await query.answer()
        return

    await query.answer("Thao tác không hợp lệ.", show_alert=True)


async def _diagnose(context: ContextTypes.DEFAULT_TYPE, chat) -> str:
    """Giải thích vì sao bot có thể không bắt xác minh hoặc không thấy ảnh/video của thành viên."""
    db = context.application.bot_data["db"]
    bot_user = context.bot.bot
    try:
        member = await context.bot.get_chat_member(chat.id, bot_user.id)
    except TelegramError as exc:
        return f"Không đọc được quyền của bot trong nhóm ({exc.__class__.__name__}). Hãy kiểm tra bot còn trong nhóm."
    is_admin = member.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}
    can_delete = is_admin and bool(getattr(member, "can_delete_messages", True))
    can_restrict = is_admin and bool(getattr(member, "can_restrict_members", True))
    reads_all = is_admin or bool(getattr(bot_user, "can_read_all_group_messages", False))
    settings, pending = await asyncio.gather(
        db.get_settings(chat.id, group_defaults(context)),
        db.verification.count_documents({"group_id": int(chat.id), "verification_status": "pending"}),
    )
    enabled = bool(settings.get("verification_enabled", True))

    def yes(value: bool) -> str:
        return "có" if value else "KHÔNG"

    lines = [
        "KIỂM TRA BOT TRONG NHÓM", "",
        f"Bot là quản trị viên: {yes(is_admin)}",
        f"Quyền xóa tin nhắn: {yes(can_delete)}",
        f"Quyền cấm/kick thành viên: {yes(can_restrict)}",
        f"Thấy ảnh/video của thành viên: {yes(reads_all)}",
        f"Xác minh: {'bật' if enabled else 'TẮT'} | thời hạn {settings.get('verification_hours', 24)} giờ | đang chờ {pending}",
    ]
    problems = []
    if not enabled:
        problems.append("Xác minh đang TẮT nên người vào nhóm không bị yêu cầu. Bật lại ở menu chính.")
    if not reads_all:
        problems.append(
            "Bot không thấy ảnh/video của thành viên (Group Privacy đang bật) nên không xác minh được. "
            "Hãy cấp quyền quản trị viên cho bot, hoặc tắt Group Privacy ở BotFather rồi xóa và thêm lại bot."
        )
    if not is_admin:
        problems.append(
            "Bot chưa là quản trị viên: không nhận được thông báo thành viên vào nhóm dự phòng, "
            "có thể bỏ sót người vào ở nhóm lớn hoặc khi bot khác xóa tin vào nhóm."
        )
    elif not can_restrict:
        problems.append("Thiếu quyền cấm thành viên nên bot không kick được người quá hạn.")
    lines += ["", "Vấn đề phát hiện:"] + [f"• {item}" for item in problems] if problems else \
        ["", "Không phát hiện vấn đề cấu hình."]
    return "\n".join(lines)
