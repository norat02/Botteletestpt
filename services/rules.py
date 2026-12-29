"""Cổng nội quy: người mới phải bấm đồng ý mới được chat và xác minh; quá 8 giờ thì bị kick.

Nội quy gửi bằng tin "chỉ hiện với bạn" (ephemeral, Bot API 10.2+, bot cần là quản trị viên). Telegram không
đảm bảo người đang offline nhận được tin đó, nên có thêm một dòng công khai kèm nút để mở lại.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from services.telegram_service import remove_member
from utils.helpers import mention, user_label, utc_now

logger = logging.getLogger(__name__)

GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
CONFIRM_HOURS = 8
MAX_RULES = 3000
CALLBACK_PATTERN = r"^noiquy:(?:ok|show):\d+$"
MUTED = ChatPermissions.no_permissions()
DEFAULT_RULES = ("1. Tôn trọng mọi người.\n2. Không spam: gửi nhiều tin giống nhau sẽ bị mute.\n"
                 "3. Không quảng cáo, lừa đảo hay gửi link lạ.")
GUIDE = ("🤖 HƯỚNG DẪN DÙNG BOT\n• Gửi 1 ảnh hoặc video trong nhóm để xác minh (nếu nhóm yêu cầu).\n"
         "• /verification: xem trạng thái xác minh, đặt giờ nhắc.\n"
         "• /tocao <lý do>: reply vào tin xấu để tố cáo.\n• /noiquy: xem lại nội quy.")


def rules_text(group_settings: dict) -> str:
    return f"📜 NỘI QUY NHÓM\n{group_settings.get('rules_text') or DEFAULT_RULES}\n\n{GUIDE}"


async def send_only_to(bot, chat_id: int, user_id: int, text: str, *, markup=None,
                       callback_id: str | None = None, parse_mode=None,
                       disable_web_page_preview: bool | None = None):
    """Tin chỉ một người thấy. PTB 22.8 chưa có tham số này nên truyền thẳng cho Bot API."""
    params = {"receiver_user_id": user_id, **({"callback_query_id": callback_id} if callback_id else {})}
    extra = {}
    if parse_mode is not None:
        extra["parse_mode"] = parse_mode
    if disable_web_page_preview is not None:
        extra["disable_web_page_preview"] = disable_web_page_preview
    await bot.send_message(chat_id, text, reply_markup=markup,
                           api_kwargs={"ephemeral_message_parameters": params}, **extra)


def _agree(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Tôi đồng ý", callback_data=f"noiquy:ok:{user_id}")]])


async def _settings(context, chat_id: int) -> dict:
    bot_data = context.application.bot_data
    return await bot_data["db"].get_settings(chat_id, bot_data.get("group_defaults", {}))


async def hold(context, chat, user, group_settings: dict) -> None:
    """Khóa chat người mới và gửi nội quy. Hai tín hiệu "vào nhóm" cho cùng một người chỉ gửi một lần."""
    db, bot = context.application.bot_data["db"], context.bot
    if not await db.hold_for_rules(chat.id, user.id, utc_now() + timedelta(hours=CONFIRM_HOURS)):
        return
    try:
        await bot.restrict_chat_member(chat.id, user.id, MUTED)
    except TelegramError as exc:
        logger.warning("Không khóa chat được user %s ở nhóm %s (bot thiếu quyền?): %s", user.id, chat.id, exc)
    try:
        await send_only_to(bot, chat.id, user.id, rules_text(group_settings), markup=_agree(user.id))
    except TelegramError as exc:
        logger.info("Không gửi được nội quy riêng cho user %s: %s", user.id, exc)
    try:
        prompt = await bot.send_message(
            chat.id,
            f"{mention(user.id, user_label(user))}, hãy đọc và đồng ý nội quy trong {CONFIRM_HOURS} giờ để được chat.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "📜 Xem nội quy", callback_data=f"noiquy:show:{user.id}")]]))
        await db.set_rules_prompt(chat.id, user.id, prompt.message_id)
    except TelegramError:
        logger.warning("Không gửi được lời mời đọc nội quy ở nhóm %s", chat.id)


async def _delete_prompt(bot, record: dict) -> None:
    if record.get("prompt_message_id"):
        try:
            await bot.delete_message(record["group_id"], record["prompt_message_id"])
        except TelegramError:
            pass


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    _, action, raw_id = query.data.split(":")
    chat, user = query.message.chat, query.from_user
    if user.id != int(raw_id):
        await query.answer("Nút này dành cho người khác.", show_alert=True)
        return
    db = context.application.bot_data["db"]
    if action == "show":
        if not await db.find_rules_pending(chat.id, user.id):
            await query.answer("Bạn đã xác nhận rồi.")
            return
        await query.answer()
        await send_only_to(context.bot, chat.id, user.id, rules_text(await _settings(context, chat.id)),
                           markup=_agree(user.id), callback_id=query.id)
        return
    record = await db.take_rules_pending(chat.id, user.id)
    if not record:
        await query.answer("Bạn đã xác nhận rồi hoặc lượt này đã hết hạn.", show_alert=True)
        return
    await query.answer("Cảm ơn bạn! Đã mở chat.")
    from handlers.verification import _begin_verification, _group_settings_for  # tránh import vòng
    from services.security import lift_media_restriction

    await lift_media_restriction(context, chat, user)
    await _delete_prompt(context.bot, record)
    # Giờ mới bắt đầu tính hạn xác minh. Bỏ phần lẻ giây vì message.date của Telegram chỉ tính đến giây.
    await _begin_verification(context, chat, user, await _group_settings_for(context, chat),
                              join_message_id=None, joined_at=utc_now().replace(microsecond=0), confirmed=True)


async def expire(bot, db, owner_id: int | None = None) -> None:
    """Kick người quá 8 giờ chưa đồng ý nội quy (scheduler gọi)."""
    from utils.permissions import check_kick_rights, notify_owner_kick_paused
    rights: dict[int, tuple[bool, str]] = {}
    while record := await db.claim_due_rules_pending():
        group_id, user_id = record["group_id"], record["user_id"]
        if group_id not in rights:
            rights[group_id] = await check_kick_rights(bot, group_id)
        ok, why = rights[group_id]
        if not ok:
            paused = await db.pause_due_rules_pending(group_id, why)
            if paused:
                await notify_owner_kick_paused(bot, owner_id, group_id, None, why)
            logger.warning("Tạm dừng kick quá hạn nội quy nhóm %s: %s", group_id, why)
            continue
        try:
            member = await bot.get_chat_member(group_id, user_id)
            if member.status in {"member", "restricted"} and getattr(member, "is_member", True):
                await remove_member(bot, group_id, user_id, db=db, reason="Không đồng ý nội quy trong 8 giờ",
                                    request_id=f"rules:{group_id}:{user_id}:{record['deadline']:%Y%m%d%H%M}")
        except Exception:
            logger.exception("Chưa kick được user %s ở nhóm %s; thử lại sau 10 phút", user_id, group_id)
            continue
        await db.take_rules_pending(group_id, user_id)
        await _delete_prompt(bot, record)


async def command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/noiquy (ai cũng xem được) | /noiquy bat | tat | dat <nội quy> (chỉ chủ bot)."""
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type not in GROUP_TYPES:
        await message.reply_text(rules_text({}))
        return
    bot_data = context.application.bot_data
    parts = (message.text or "").split(maxsplit=2)
    action = parts[1].lower() if len(parts) > 1 else ""
    if action in {"bat", "tat", "dat"} and user.id == bot_data["settings"].owner_id:
        changes = {"rules_gate": action != "tat"}
        if action == "bat":
            from utils.permissions import check_join_gate_rights
            ok, why = await check_join_gate_rights(context.bot, chat.id)
            if not ok:
                await message.reply_text(f"Chưa bật được nội quy. {why}")
                return
        if action == "dat":
            replied = message.reply_to_message
            text = parts[2].strip() if len(parts) > 2 else ((replied.text or "").strip() if replied else "")
            if not text or len(text) > MAX_RULES:
                await message.reply_text(f"Gõ /noiquy dat <nội quy> (tối đa {MAX_RULES} ký tự) hoặc reply tin mẫu.")
                return
            changes["rules_text"] = text
        await _settings(context, chat.id)  # tạo đủ mặc định nếu chưa có
        await bot_data["db"].update_settings(chat.id, changes)
        await message.reply_text(
            f"Đã bật: người mới phải đồng ý nội quy trong {CONFIRM_HOURS} giờ mới được chat, quá hạn bị kick."
            if changes["rules_gate"] else "Đã tắt yêu cầu đồng ý nội quy.")
        return
    text = rules_text(await _settings(context, chat.id))
    try:
        await send_only_to(context.bot, chat.id, user.id, text)
    except TelegramError:
        await message.reply_text(text)
