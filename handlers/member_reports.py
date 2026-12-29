"""Lệnh /tocao: thành viên tố cáo một tin nhắn tới quản trị; quản trị xử lý ngay bằng nút trong tin nhắn riêng.

Đặt tên /tocao vì /report đã dùng cho báo cáo tự động của chủ bot.
Mọi lượt xử lý đều kiểm tra lại quyền ở MỖI lần bấm (owner hoặc moderator của đúng nhóm đó).
"""
from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from bson.errors import InvalidId
from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from handlers import private_send as ps
from services.moderation_actions import perform_ban, warn_member
from services.telegram_service import remove_member
from utils.helpers import format_vn, user_label, utc_now
from utils.permissions import bot_can_restrict, is_protected_target
from utils.sending import failure_reason

logger = logging.getLogger(__name__)

GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
COOLDOWN_SECONDS = 60
DAILY_LIMIT = 10
MUTE_MINUTES = 60
MAX_REASON = 200
MAX_SNIPPET = 300
CALLBACK_PATTERN = r"^tocao(?:_cf)?:(?:del|warn|mute|kick|ban|skip|back):[0-9a-f]{24}$"
ACTION_LABELS = {
    "del": "xóa tin", "warn": "cảnh cáo", "mute": f"mute {MUTE_MINUTES} phút", "kick": "kick",
    "ban": "ban", "skip": "bỏ qua",
}
CONFIRM_ACTIONS = {"kick", "ban"}
NO_PERMISSIONS = ChatPermissions(
    can_send_messages=False, can_send_audios=False, can_send_documents=False, can_send_photos=False,
    can_send_videos=False, can_send_video_notes=False, can_send_voice_notes=False,
    can_send_polls=False, can_send_other_messages=False, can_add_web_page_previews=False,
)


def _object_id(raw: str):
    try:
        return ObjectId(raw)
    except (InvalidId, TypeError):
        return None


def _snippet(message) -> str:
    text = getattr(message, "text", None) or getattr(message, "caption", None)
    if text:
        return " ".join(text.split())[:MAX_SNIPPET]
    for attribute, label in (("photo", "[ảnh]"), ("video", "[video]"), ("document", "[tệp]"),
                             ("sticker", "[sticker]"), ("animation", "[GIF]"), ("voice", "[tin thoại]"),
                             ("video_note", "[video tròn]")):
        if getattr(message, attribute, None):
            return label
    return "[nội dung không hiển thị được]"


def _message_link(chat, message_id: int) -> str | None:
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{message_id}"
    raw = str(int(chat.id))
    if raw.startswith("-100"):
        return f"https://t.me/c/{raw[4:]}/{message_id}"
    return None


# ---------------------------------------------------------------------------
# Thành viên gửi tố cáo
# ---------------------------------------------------------------------------
async def report_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user:
        return
    if chat.type not in GROUP_TYPES:
        await message.reply_text("Dùng /tocao trong nhóm: reply vào tin nhắn cần tố cáo rồi gõ /tocao <lý do>.")
        return
    reported = message.reply_to_message
    target = getattr(reported, "from_user", None)
    if reported is None or target is None:
        await message.reply_text(
            "Hãy reply (trả lời) vào tin nhắn cần tố cáo rồi gõ /tocao <lý do>. Ví dụ: /tocao quảng cáo lừa đảo"
        )
        return
    if int(target.id) == int(user.id):
        await message.reply_text("Bạn không thể tự tố cáo chính mình.")
        return
    if target.is_bot:
        await message.reply_text("Không thể tố cáo bot.")
        return

    try:
        protected, role = await is_protected_target(context.bot, chat.id, target.id)
    except TelegramError:
        protected, role = False, ""  # người bị tố cáo có thể đã rời nhóm; vẫn ghi nhận
    if protected:
        await message.reply_text(f"Không thể tố cáo {role.lower()}. Hãy liên hệ chủ nhóm trực tiếp.")
        return

    db = context.application.bot_data["db"]
    now = utc_now()
    if await db.count_recent_member_reports(chat.id, user.id, now - timedelta(seconds=COOLDOWN_SECONDS)):
        await message.reply_text(f"Bạn vừa gửi tố cáo, hãy chờ {COOLDOWN_SECONDS} giây rồi thử lại.")
        return
    if await db.count_recent_member_reports(chat.id, user.id, now - timedelta(days=1)) >= DAILY_LIMIT:
        await message.reply_text(f"Bạn đã dùng hết {DAILY_LIMIT} lượt tố cáo trong 24 giờ qua.")
        return

    report, created = await db.create_member_report(
        group_id=chat.id, group_name=str(chat.title or chat.id),
        reporter_id=user.id, reporter_name=user_label(user),
        target_id=target.id, target_name=user_label(target),
        target_message_id=reported.message_id, reason=" ".join(context.args or [])[:MAX_REASON],
        snippet=_snippet(reported), message_link=_message_link(chat, reported.message_id),
    )
    if not created:
        await message.reply_text("Tin nhắn này đã được bạn tố cáo trước đó.")
        return

    delivered = await _notify_handlers(context, report)
    if delivered:
        await message.reply_text("Đã gửi tố cáo tới quản trị viên. Cảm ơn bạn.")
    else:
        await message.reply_text(
            "Đã ghi nhận tố cáo nhưng chưa gửi được tới quản trị viên (họ cần mở chat với bot trước)."
        )
    try:  # dọn lệnh để người bị tố cáo không thấy ai tố cáo; cần quyền xóa tin
        await message.delete()
    except TelegramError:
        logger.debug("Không xóa được tin lệnh /tocao (bot thiếu quyền xóa tin)")


async def _handler_ids(context: ContextTypes.DEFAULT_TYPE, group_id: int) -> list[int]:
    """Owner cùng các moderator được chỉ định của nhóm."""
    app_settings = context.application.bot_data["settings"]
    ids: list[int] = []
    if app_settings.owner_id is not None:
        ids.append(int(app_settings.owner_id))
    db = context.application.bot_data["db"]
    try:
        settings = await db.get_settings(group_id, context.application.bot_data.get("group_defaults", {}))
    except Exception:
        logger.exception("Không đọc được danh sách moderator của nhóm %s", group_id)
        return ids
    moderators = settings.get("moderators") or []
    if isinstance(moderators, (str, int)):
        moderators = [moderators]
    for raw in moderators if isinstance(moderators, (list, tuple, set)) else []:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value not in ids:
            ids.append(value)
    return ids


async def _is_handler(context: ContextTypes.DEFAULT_TYPE, group_id: int, user_id: int) -> bool:
    return int(user_id) in await _handler_ids(context, group_id)


def _card_text(report: dict, prior_reports: int | None = None) -> str:
    lines = [
        "<b>TỐ CÁO MỚI</b>",
        f"Nhóm: {html.escape(str(report.get('group_name')))}",
        f"Người tố cáo: {html.escape(str(report.get('reporter_name')))} (ID {report['reporter_id']})",
        f"Người bị tố cáo: <a href=\"tg://user?id={report['target_id']}\">"
        f"{html.escape(str(report.get('target_name')))}</a> (ID {report['target_id']})",
        f"Lý do: {html.escape(report.get('reason') or '(không nêu)')}",
        f"Nội dung: {html.escape(report.get('snippet') or '')}",
        f"Lúc: {format_vn(report['created_at'])}",
    ]
    if prior_reports and prior_reports > 1:
        lines.append(f"Người này đã bị tố cáo {prior_reports} lần trong nhóm.")
    return "\n".join(lines)


def _card_markup(report: dict) -> InlineKeyboardMarkup:
    rid = report["_id"]

    def button(label: str, code: str) -> InlineKeyboardButton:
        prefix = "tocao_cf" if code in CONFIRM_ACTIONS else "tocao"
        return InlineKeyboardButton(label, callback_data=f"{prefix}:{code}:{rid}")

    rows = [
        [button("Xóa tin", "del"), button("Cảnh cáo", "warn")],
        [button(f"Mute {MUTE_MINUTES}p", "mute"), button("Kick", "kick"), button("Ban", "ban")],
        [button("Bỏ qua", "skip")],
    ]
    if report.get("message_link"):
        rows.insert(0, [InlineKeyboardButton("Xem tin gốc", url=report["message_link"])])
    return InlineKeyboardMarkup(rows)


async def _send_card(bot, chat_id: int, report: dict, prior: int | None) -> int | None:
    sent = await bot.send_message(
        chat_id=chat_id, text=_card_text(report, prior), parse_mode=ParseMode.HTML,
        reply_markup=_card_markup(report), disable_web_page_preview=True,
    )
    return getattr(sent, "message_id", None)


async def _notify_handlers(context: ContextTypes.DEFAULT_TYPE, report: dict) -> int:
    db = context.application.bot_data["db"]
    prior = await db.count_reports_about(report["group_id"], report["target_id"])
    notified: list[dict[str, int]] = []
    for handler_id in await _handler_ids(context, report["group_id"]):
        try:
            message_id = await _send_card(context.bot, handler_id, report, prior)
        except TelegramError as exc:
            logger.info("Không gửi được tố cáo tới %s: %s", handler_id, exc.__class__.__name__)
            continue
        if message_id is not None:
            notified.append({"chat_id": handler_id, "message_id": int(message_id)})
    if notified:
        await db.set_member_report_notified(report["_id"], notified)
    return len(notified)


async def list_open_reports(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/tocao_list: gửi lại các tố cáo chưa xử lý (ví dụ khi trước đó chưa mở chat với bot)."""
    if not await ps._require_owner_private(update, context):
        return
    db = context.application.bot_data["db"]
    reports = await db.list_open_member_reports(5)
    if not reports:
        await update.effective_message.reply_text("Không có tố cáo nào đang chờ xử lý.")
        return
    await update.effective_message.reply_text(f"Có {len(reports)} tố cáo chưa xử lý (mới nhất trước):")
    for report in reports:
        prior = await db.count_reports_about(report["group_id"], report["target_id"])
        try:
            message_id = await _send_card(context.bot, update.effective_chat.id, report, prior)
        except TelegramError:
            logger.exception("Không gửi được thẻ tố cáo %s", report["_id"])
            continue
        # Ghi nhận thêm thẻ này để cập nhật cùng lúc khi tố cáo được xử lý.
        notified = list(report.get("notified") or [])
        notified.append({"chat_id": int(update.effective_chat.id), "message_id": int(message_id or 0)})
        await db.set_member_report_notified(report["_id"], notified)


# ---------------------------------------------------------------------------
# Xử lý bằng nút
# ---------------------------------------------------------------------------
async def _edit_cards(bot, report: dict, text: str, *, markup=None, only: tuple[int, int] | None = None) -> None:
    targets = [only] if only else [(int(n["chat_id"]), int(n["message_id"])) for n in report.get("notified", [])]
    for chat_id, message_id in targets:
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=text, parse_mode=ParseMode.HTML,
                reply_markup=markup, disable_web_page_preview=True,
            )
        except BadRequest:
            pass  # đã bị sửa/xóa hoặc không đổi nội dung
        except TelegramError:
            logger.info("Không cập nhật được thẻ tố cáo ở %s", chat_id)


async def report_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message:
        return
    kind, _, rest = (query.data or "").partition(":")
    code, _, raw_id = rest.partition(":")
    report_id = _object_id(raw_id)
    db = context.application.bot_data["db"]
    user = query.from_user
    report = await db.get_member_report(report_id) if report_id is not None else None
    if not report:
        await query.answer("Tố cáo không còn tồn tại.", show_alert=True)
        return
    if not await _is_handler(context, report["group_id"], user.id):
        await query.answer("Bạn không có quyền xử lý tố cáo của nhóm này.", show_alert=True)
        return
    here = (int(query.message.chat_id), int(query.message.message_id))

    if report.get("status") != "open":
        await query.answer("Tố cáo này đã được xử lý.", show_alert=True)
        await _edit_cards(context.bot, report, _resolved_text(report), only=here)
        return

    if code == "back":
        await query.answer()
        await _edit_cards(context.bot, report, _card_text(report), markup=_card_markup(report), only=here)
        return

    if kind == "tocao_cf" and code in CONFIRM_ACTIONS:
        await query.answer()
        await _edit_cards(
            context.bot, report,
            _card_text(report) + f"\n\n<b>Xác nhận {ACTION_LABELS[code]} {html.escape(str(report['target_name']))}?</b>",
            markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(f"Xác nhận {ACTION_LABELS[code]}", callback_data=f"tocao:{code}:{report['_id']}"),
                InlineKeyboardButton("Quay lại", callback_data=f"tocao:back:{report['_id']}"),
            ]]), only=here,
        )
        return

    claimed = await db.claim_member_report(report["_id"], user.id, user_label(user))
    if not claimed:
        await query.answer("Tố cáo này đang được xử lý hoặc đã xong.", show_alert=True)
        return
    try:
        ok, result = await _execute(context, claimed, code, user.id)
    except Exception:
        logger.exception("Lỗi xử lý tố cáo %s", report["_id"])
        await db.release_member_report(report["_id"])
        await query.answer("Có lỗi nội bộ, hãy thử lại.", show_alert=True)
        return
    if not ok:
        await db.release_member_report(report["_id"])
        await query.answer(result[:190], show_alert=True)
        return
    await db.finish_member_report(report["_id"], action=code, result=result)
    claimed.update(status="resolved", action=code, result=result)
    await query.answer("Đã xử lý.")
    await _edit_cards(context.bot, claimed, _resolved_text(claimed))


def _resolved_text(report: dict) -> str:
    return (_card_text(report) + f"\n\n<b>ĐÃ XỬ LÝ</b> bởi {html.escape(str(report.get('handler_name', '')))}: "
            f"{html.escape(str(report.get('result', '')))}")


async def _execute(context: ContextTypes.DEFAULT_TYPE, report: dict, code: str, actor_id: int) -> tuple[bool, str]:
    """Chạy một hành động quản trị cho tố cáo. Trả về (thành công, nội dung). Thất bại thì tố cáo giữ nguyên mở."""
    db = context.application.bot_data["db"]
    bot = context.bot
    group_id, target_id = int(report["group_id"]), int(report["target_id"])
    reason = f"Tố cáo: {report.get('reason') or 'không nêu lý do'}"
    rid = str(report["_id"])

    async def audit(action: str, details: dict | None = None) -> None:
        try:
            await db.log_action(group_id=group_id, moderator_id=actor_id, target_user_id=target_id,
                                action=action, reason=reason, details={"report_id": rid, **(details or {})},
                                event_id=f"report:{rid}:{action}")
        except Exception:
            logger.exception("Thao tác %s đã chạy nhưng không lưu được audit log", action)

    if code == "skip":
        await audit("report_dismissed")
        return True, "đã bỏ qua tố cáo"

    if code == "del":
        try:
            await bot.delete_message(chat_id=group_id, message_id=int(report["target_message_id"]))
        except TelegramError as exc:
            return False, f"Không xóa được tin: {failure_reason(exc, action='xóa tin')}"
        await audit("report_delete_message")
        return True, "đã xóa tin bị tố cáo"

    try:
        protected, role = await is_protected_target(bot, group_id, target_id)
    except TelegramError:
        return False, "Không xác minh được người bị tố cáo qua Telegram; không thực hiện."
    if protected:
        return False, f"Người bị tố cáo là {role.lower()}; không thể xử lý."

    if code == "warn":
        count, limit, note = await warn_member(
            bot, context.application.bot_data, group_id, target_id, actor_id, reason,
            request_id=f"report-warn-kick:{rid}", details={"report_id": rid})
        return True, f"đã cảnh cáo ({count}/{limit}).{note}"

    bot_ok, bot_reason = await bot_can_restrict(bot, group_id)
    if not bot_ok:
        return False, bot_reason

    if code == "mute":
        until = datetime.now(timezone.utc) + timedelta(minutes=MUTE_MINUTES)
        try:
            await bot.restrict_chat_member(group_id, target_id, NO_PERMISSIONS, until_date=until)
        except TelegramError as exc:
            return False, f"Không mute được: {failure_reason(exc, action='mute')}"
        await audit("mute", {"duration_minutes": MUTE_MINUTES})
        from services.audit_channel import notify_log_channel
        await notify_log_channel(bot, db, group_id=group_id, action="mute", target_id=target_id,
                                 actor_id=actor_id, reason=reason)
        return True, f"đã mute {MUTE_MINUTES} phút"

    if code == "kick":
        try:
            await remove_member(bot, group_id, target_id, db=db, request_id=f"report-kick:{rid}",
                                reason=reason, actor_id=actor_id)
        except Exception as exc:
            return False, f"Không kick được: {exc}"
        await audit("kick", {"kick_request_id": f"report-kick:{rid}"})
        return True, "đã kick"

    if code == "ban":
        try:
            await perform_ban(bot, db, group_id=group_id, user_id=target_id, actor_id=actor_id, reason=reason,
                              event_id=f"report-ban:{rid}", source="bot_command", details={"report_id": rid})
        except TelegramError as exc:
            return False, f"Không ban được: {failure_reason(exc, action='ban')}"
        await audit("ban")
        return True, "đã ban"

    return False, "Thao tác không hợp lệ."
