"""Ghi thành viên từng nhóm vào collection `users`: mỗi người một bản ghi, `group_ids` cộng dồn các nhóm."""
from __future__ import annotations

import asyncio
import logging

from telegram import Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
SEEN_LIMIT = 100_000


async def _mtproto(bot_data: dict):
    """Client MTProto đăng nhập bằng bot token, tạo một lần rồi dùng lại."""
    async with bot_data.setdefault("mtproto_lock", asyncio.Lock()):
        if bot_data.get("mtproto") is None:
            from telethon import TelegramClient
            from telethon.sessions import StringSession

            settings = bot_data["settings"]
            client = TelegramClient(StringSession(), settings.telegram_api_id, settings.telegram_api_hash,
                                    receive_updates=False)
            await client.start(bot_token=settings.bot_token)
            bot_data["mtproto"] = client
    return bot_data["mtproto"]


async def fetch_members(bot, bot_data: dict, chat_id: int) -> tuple[list, bool]:
    """Trả về (thành viên, đủ danh sách?). Bot API chỉ cho đọc quản trị viên; đủ danh sách cần MTProto."""
    settings = bot_data["settings"]
    if settings.telegram_api_id and settings.telegram_api_hash:
        try:
            client = await _mtproto(bot_data)
            # shortcut: Telegram trả tối đa khoảng 10.000 người mỗi nhóm; nhóm lớn hơn được bù dần khi họ nhắn tin.
            return [user async for user in client.iter_participants(chat_id)
                    if not user.bot and not user.deleted], True
        except Exception:
            logger.exception("Không đọc được danh sách thành viên nhóm %s qua MTProto", chat_id)
    admins = await bot.get_chat_administrators(chat_id)
    return [member.user for member in admins if not member.user.is_bot], False


async def scan_group(bot, bot_data: dict, chat) -> None:
    """Đọc thành viên của một nhóm, ghi những người chưa có rồi báo chủ bot."""
    db, owner_id = bot_data["db"], bot_data["settings"].owner_id
    title = chat.title or chat.id
    try:
        members, complete = await fetch_members(bot, bot_data, chat.id)
        added = await db.add_members(chat.id, members)
        text = f"Nhóm {title} ({chat.id}): ghi thêm {added} thành viên, tổng {await db.count_members(chat.id)}."
        if not complete:
            text += ("\nMới đọc được quản trị viên. Để đọc đủ danh sách: đặt TELEGRAM_API_ID, TELEGRAM_API_HASH "
                     "và cấp quyền quản trị cho bot, rồi gõ /scan_members trong nhóm.")
    except Exception:
        logger.exception("Quét thành viên nhóm %s thất bại", chat.id)
        text = f"Không quét được thành viên nhóm {title} ({chat.id}). Xem log để biết lý do."
    if owner_id is None:
        return
    try:
        await bot.send_message(chat_id=owner_id, text=text)
    except TelegramError:
        logger.info("Không gửi được kết quả quét thành viên cho chủ bot")


async def _start_scan(context: ContextTypes.DEFAULT_TYPE, chat) -> None:
    bot_data = context.application.bot_data
    await bot_data["db"].save_group(chat, bot_data["settings"].owner_id)
    # Chạy nền: quét nhóm lớn mất nhiều giây, không được giữ chân các update khác của nhóm.
    context.application.create_task(scan_group(context.bot, bot_data, chat))


async def _notify_owner_lost_admin(context: ContextTypes.DEFAULT_TYPE, chat, text: str) -> None:
    owner_id = context.application.bot_data["settings"].owner_id
    if owner_id is None:
        return
    try:
        await context.bot.send_message(chat_id=owner_id, text=text)
    except TelegramError:
        logger.info("Không gửi được thông báo mất quyền quản trị nhóm %s cho chủ bot", chat.id)


async def _resume_paused_kicks(context: ContextTypes.DEFAULT_TYPE, chat) -> None:
    """Bot có lại quyền: chạy tiếp các lượt kick đang tạm dừng và báo chủ bot."""
    bot_data = context.application.bot_data
    db = bot_data.get("db")
    if db is None:
        return
    try:
        resumed = await db.resume_paused_verifications(chat.id)
        resumed += await db.resume_paused_rules_pending(chat.id)
    except Exception:
        logger.exception("Không chạy lại được kick đang tạm dừng của nhóm %s", chat.id)
        return
    owner_id = bot_data["settings"].owner_id
    if not resumed or owner_id is None:
        return
    title = chat.title or chat.id
    try:
        await context.bot.send_message(
            chat_id=owner_id,
            text=f"✅ Bot đã có lại quyền trong nhóm {title} ({chat.id}). Đã chạy lại {resumed} lượt kick đang tạm dừng.",
        )
    except TelegramError:
        logger.info("Không gửi được thông báo chạy lại kick nhóm %s cho chủ bot", chat.id)


async def bot_membership_changed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Quét khi bot được thêm vào nhóm hoặc được cấp quyền quản trị; báo chủ bot khi bị gỡ quyền."""
    event = update.my_chat_member
    if not event or event.chat.type not in GROUP_TYPES:
        return
    old, new = event.old_chat_member.status, event.new_chat_member.status
    title = event.chat.title or event.chat.id
    joined = old in {"left", "kicked"} and new in {"member", "administrator", "restricted"}
    promoted = old != "administrator" and new == "administrator"
    if joined or promoted:
        await _start_scan(context, event.chat)
    regained_kick_rights = (new == "administrator"
                            and bool(getattr(event.new_chat_member, "can_restrict_members", False))
                            and (old != "administrator"
                                 or not getattr(event.old_chat_member, "can_restrict_members", False)))
    if regained_kick_rights:
        await _resume_paused_kicks(context, event.chat)
    if old != "administrator":
        return
    if new == "administrator":
        lost = []
        if (getattr(event.old_chat_member, "can_delete_messages", False)
                and not getattr(event.new_chat_member, "can_delete_messages", True)):
            lost.append("Xóa tin nhắn")
        if (getattr(event.old_chat_member, "can_restrict_members", False)
                and not getattr(event.new_chat_member, "can_restrict_members", True)):
            lost.append("Hạn chế thành viên")
        if not lost:
            return
        text = (f"⚠️ Bot vẫn là quản trị viên nhóm {title} ({event.chat.id}) nhưng bị thu hồi quyền: "
                f"{', '.join(lost)}. Nội quy và xác minh có thể ngừng hoạt động: bot không gửi được tin "
                "\"chỉ hiện với bạn\", không khóa chat hoặc không kick được người quá hạn. "
                "Hãy cấp lại quyền này cho bot.")
        await _notify_owner_lost_admin(context, event.chat, text)
        return
    if new in {"left", "kicked"}:
        text = (f"⚠️ Bot đã bị gỡ khỏi nhóm {title} ({event.chat.id}). "
                "Nội quy và xác minh đã ngừng hoạt động. Hãy thêm lại bot và cấp quyền quản trị viên.")
    elif new == "member" or new == "restricted":
        text = (f"⚠️ Bot đã bị gỡ quyền quản trị viên trong nhóm {title} ({event.chat.id}). "
                "Nội quy và xác minh có thể ngừng hoạt động: bot không gửi được tin \"chỉ hiện với bạn\", "
                "không khóa chat và không kick được người quá hạn. Hãy cấp lại quyền quản trị viên "
                "(Xóa tin nhắn, Hạn chế thành viên).")
    else:
        text = f"⚠️ Bot không còn là quản trị viên trong nhóm {title} ({event.chat.id}). Nội quy và xác minh có thể ngừng hoạt động."
    await _notify_owner_lost_admin(context, event.chat, text)


async def scan_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/scan_members: quét lại, dùng cho nhóm bot đã ở sẵn. Chỉ chủ bot (authorize_command chặn người khác)."""
    chat, message = update.effective_chat, update.effective_message
    if chat.type not in GROUP_TYPES:
        await message.reply_text("Dùng /scan_members trong nhóm cần quét.")
        return
    await message.reply_text("Đang quét thành viên, kết quả sẽ gửi riêng cho bạn.")
    await _start_scan(context, chat)


async def record_seen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ghi người bot nhìn thấy (nhắn tin, vào nhóm) để bù cho phần quét thiếu và người vào sau."""
    chat = update.effective_chat
    if not chat or chat.type not in GROUP_TYPES:
        return
    users = []
    if update.message:
        users = [update.effective_user, *update.message.new_chat_members]
    elif update.chat_member and update.chat_member.new_chat_member.status in {"member", "restricted"}:
        users = [update.chat_member.new_chat_member.user]
    bot_data = context.application.bot_data
    # shortcut: cache trong RAM để không ghi DB mỗi tin nhắn; đầy thì xóa, chỉ tốn thêm vài lần ghi thừa.
    seen = bot_data.setdefault("members_seen", set())
    new = [user for user in users if user and not user.is_bot and (chat.id, user.id) not in seen]
    if not new:
        return
    await bot_data["db"].add_members(chat.id, new)
    if len(seen) >= SEEN_LIMIT:
        seen.clear()
    seen.update((chat.id, user.id) for user in new)
