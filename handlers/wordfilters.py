"""Lọc từ cấm (/tucam) và tự trả lời theo từ khóa (/traloi), cài riêng cho từng nhóm."""
from __future__ import annotations

import logging
import re
import unicodedata
from time import monotonic

from telegram import Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes

from services.moderation_actions import warn_member
from utils.helpers import user_label
from utils.permissions import is_protected_target

logger = logging.getLogger(__name__)

GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
CACHE_SECONDS = 30.0
REPLY_COOLDOWN = 10.0
MAX_WORDS, MAX_REPLIES, MAX_WORD, MAX_REPLY = 100, 50, 50, 1000


def _norm(text: str) -> str:
    # Giữ dấu tiếng Việt: "đu" và "đụ" là hai từ khác nhau.
    return " ".join(unicodedata.normalize("NFC", text or "").casefold().split())


def _pattern(words) -> re.Pattern | None:
    """Khớp nguyên từ/cụm từ, để từ cấm "lừa" không bắt nhầm "lừac"."""
    words = sorted(words, key=len, reverse=True)
    return re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, words))})(?!\w)") if words else None


async def rules(bot_data: dict, chat_id: int) -> tuple[re.Pattern | None, re.Pattern | None, dict, list]:
    """(mẫu từ cấm, mẫu từ khóa, {từ khóa: trả lời}, moderators), nhớ 30 giây để khỏi hỏi DB mỗi tin."""
    cache = bot_data.setdefault("word_rules", {})
    hit = cache.get(chat_id)
    if hit and hit[0] > monotonic():
        return hit[1]
    doc = await bot_data["db"].group_settings.find_one({"group_id": chat_id}) or {}
    replies = {item["word"]: item["reply"] for item in doc.get("auto_replies", [])}
    value = (_pattern(doc.get("banned_words", [])), _pattern(replies), replies, doc.get("moderators") or [])
    cache[chat_id] = (monotonic() + CACHE_SECONDS, value)
    return value


async def _load(context, chat_id: int, key: str) -> list:
    bot_data = context.application.bot_data
    doc = await bot_data["db"].group_settings.find_one({"group_id": chat_id}) or {}
    return list(doc.get(key, []))


async def _save(context, chat_id: int, key: str, value: list) -> None:
    bot_data = context.application.bot_data
    await bot_data["db"].get_settings(chat_id, bot_data.get("group_defaults", {}))  # tạo đủ mặc định nếu chưa có
    await bot_data["db"].update_settings(chat_id, {key: value})
    bot_data.get("word_rules", {}).pop(chat_id, None)


def _command_parts(message) -> tuple[str, str]:
    """"/lenh them phần còn lại" -> ("them", "phần còn lại"), giữ nguyên xuống dòng."""
    parts = (message.text or "").split(maxsplit=2)
    return (parts[1].lower() if len(parts) > 1 else ""), (parts[2].strip() if len(parts) > 2 else "")


async def tucam(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Chỉ chủ bot (authorize_command chặn người khác)."""
    message, chat = update.effective_message, update.effective_chat
    if chat.type not in GROUP_TYPES:
        await message.reply_text("Dùng /tucam trong nhóm cần cài.")
        return
    action, rest = _command_parts(message)
    word = _norm(rest)
    words = await _load(context, chat.id, "banned_words")
    if action == "them" and word:
        if len(word) > MAX_WORD or (word not in words and len(words) >= MAX_WORDS):
            await message.reply_text(f"Tối đa {MAX_WORDS} từ, mỗi từ {MAX_WORD} ký tự.")
            return
        await _save(context, chat.id, "banned_words", sorted({*words, word}))
        await message.reply_text("Đã thêm từ cấm.")
    elif action == "xoa" and word:
        await _save(context, chat.id, "banned_words", [w for w in words if w != word])
        await message.reply_text("Đã xóa từ cấm." if word in words else "Không có từ đó trong danh sách.")
        return
    else:
        text = "Từ cấm của nhóm: " + (", ".join(words) if words else "(trống)")
        await message.reply_text(f"{text}\nCú pháp: /tucam them <từ> | /tucam xoa <từ>"[:4096])
        return
    try:
        await message.delete()  # đừng để từ cấm nằm lại trong nhóm
    except TelegramError:
        pass


async def traloi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat = update.effective_message, update.effective_chat
    if chat.type not in GROUP_TYPES:
        await message.reply_text("Dùng /traloi trong nhóm cần cài.")
        return
    action, rest = _command_parts(message)
    items = await _load(context, chat.id, "auto_replies")
    if action == "them":
        word, _, reply = rest.partition("|")
        word, reply = _norm(word), reply.strip()
        if not reply and message.reply_to_message:
            reply = (message.reply_to_message.text or "").strip()
        if word and reply:
            others = [item for item in items if item["word"] != word]
            if len(word) > MAX_WORD or len(reply) > MAX_REPLY or len(others) >= MAX_REPLIES:
                await message.reply_text(
                    f"Tối đa {MAX_REPLIES} từ khóa; từ khóa {MAX_WORD} và câu trả lời {MAX_REPLY} ký tự.")
                return
            await _save(context, chat.id, "auto_replies", [*others, {"word": word, "reply": reply}])
            await message.reply_text(f"Đã lưu. Ai nhắc \"{word}\" bot sẽ trả lời.")
            return
    elif action == "xoa" and rest:
        kept = [item for item in items if item["word"] != _norm(rest)]
        await _save(context, chat.id, "auto_replies", kept)
        await message.reply_text("Đã xóa." if len(kept) < len(items) else "Không có từ khóa đó.")
        return
    listed = ", ".join(item["word"] for item in items) or "(trống)"
    await message.reply_text(
        f"Từ khóa đang có: {listed}\nCú pháp: /traloi them <từ khóa> | <câu trả lời>  "
        "(hoặc reply vào tin mẫu)\n/traloi xoa <từ khóa>"[:4096])


async def is_staff(context, chat_id: int, user_id: int) -> bool:
    """Chủ bot, moderator và quản trị viên nhóm được miễn lọc từ cấm và chống spam."""
    bot_data = context.application.bot_data
    moderators = (await rules(bot_data, chat_id))[3]
    if user_id == bot_data["settings"].owner_id or user_id in [int(m) for m in moderators]:
        return True
    try:
        return (await is_protected_target(context.bot, chat_id, user_id))[0]
    except TelegramError:
        logger.info("Không kiểm tra được quyền của user %s; coi như thành viên thường", user_id)
        return False


async def check_banned(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tin mới lẫn tin đã sửa. Chặn luôn các handler sau (chat thế giới) nếu vi phạm."""
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not user or user.is_bot or message.is_automatic_forward or chat.type not in GROUP_TYPES:
        return
    bot_data = context.application.bot_data
    banned = (await rules(bot_data, chat.id))[0]
    if not banned or not banned.search(_norm(message.text or message.caption)):
        return
    if await is_staff(context, chat.id, user.id):
        return
    try:
        await message.delete()
    except TelegramError:
        logger.info("Không xóa được tin chứa từ cấm ở nhóm %s (thiếu quyền?)", chat.id)
    count, limit, note = await warn_member(
        context.bot, bot_data, chat.id, user.id, context.bot.id, "Dùng từ cấm",
        request_id=f"badword:{chat.id}:{message.message_id}")
    try:
        await context.bot.send_message(
            chat.id, f"{user_label(user)}: tin nhắn chứa từ cấm, cảnh cáo {count}/{limit}.{note}")
    except TelegramError:
        pass
    raise ApplicationHandlerStop


async def auto_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.message, update.effective_chat, update.effective_user
    if not message or not user or user.is_bot or chat.type not in GROUP_TYPES:
        return
    bot_data = context.application.bot_data
    _, pattern, replies, _ = await rules(bot_data, chat.id)
    found = pattern and pattern.search(_norm(message.text or message.caption))
    if not found:
        return
    cooldown = bot_data.setdefault("reply_cooldown", {})
    key = (chat.id, found.group())
    if cooldown.get(key, 0) > monotonic():
        return  # nhiều người nhắc cùng lúc thì chỉ đáp một lần
    cooldown[key] = monotonic() + REPLY_COOLDOWN
    await message.reply_text(replies[found.group()], disable_web_page_preview=True)
