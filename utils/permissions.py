from __future__ import annotations

import logging
import weakref
from time import monotonic

from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError

from utils.network import retry_network_call

logger = logging.getLogger(__name__)

ADMIN_STATUSES = {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}
SECONDARY_ADMIN_COMMANDS = frozenset({
    "/ban", "/unban", "/kick", "/mute", "/unmute", "/warn", "/unwarn",
    "/userinfo", "/mod_help",
})


async def get_live_member(bot, chat_id: int, user_id: int):
    return await retry_network_call(
        lambda: bot.get_chat_member(chat_id=chat_id, user_id=user_id),
        label=f"Telegram getChatMember ({chat_id})", max_attempts=3,
        initial_delay=0.5, max_delay=2.0,
    )


def is_bot_owner(update, context) -> bool:
    user = update.effective_user
    owner_id = context.application.bot_data["settings"].owner_id
    return owner_id is not None and user is not None and int(user.id) == int(owner_id)


async def require_owner(update, context) -> bool:
    if is_bot_owner(update, context):
        return True
    message = update.effective_message
    if message:
        owner_id = context.application.bot_data["settings"].owner_id
        if owner_id is None:
            await message.reply_text("Lệnh quản trị chưa khả dụng: chưa cấu hình OWNER_ID.")
        else:
            await message.reply_text("Chỉ OWNER_ID được sử dụng các lệnh quản trị.")
    return False


async def is_protected_target(bot, chat_id: int, user_id: int) -> tuple[bool, str]:
    member = await get_live_member(bot, chat_id, user_id)
    status = member.status
    if status == ChatMemberStatus.OWNER:
        return True, "Chủ nhóm"
    if status == ChatMemberStatus.ADMINISTRATOR:
        return True, "Quản trị viên"
    return False, ""


BOT_RIGHTS_TTL_SECONDS = 30.0
# Chỉ nhớ kết quả ĐẠT (bot đủ quyền), theo từng đối tượng bot: cấp lại quyền thì có hiệu lực ngay,
# còn nếu bị gỡ quyền trong 30 giây thì lệnh Telegram báo lỗi và được trả về cho người dùng.
# Khóa theo id() của đối tượng bot (không dùng ==: PTB coi hai Bot cùng ID là bằng nhau nên sẽ dùng chung cache).
_bot_rights_ok: dict[int, tuple[weakref.ref, dict[int, float]]] = {}


def _rights_cache_for(bot) -> dict[int, float] | None:
    key = id(bot)
    entry = _bot_rights_ok.get(key)
    if entry is not None and entry[0]() is bot:
        return entry[1]

    def forget(reference, key=key):
        if _bot_rights_ok.get(key, (None,))[0] is reference:
            _bot_rights_ok.pop(key, None)

    try:
        reference = weakref.ref(bot, forget)
    except TypeError:  # đối tượng bot không hỗ trợ weakref: bỏ qua cache
        return None
    cache: dict[int, float] = {}
    _bot_rights_ok[key] = (reference, cache)
    return cache


async def bot_can_restrict(bot, chat_id: int) -> tuple[bool, str]:
    cache = _rights_cache_for(bot)
    if cache is not None and cache.get(int(chat_id), 0.0) > monotonic():
        return True, ""
    result = await _check_bot_rights(bot, chat_id)
    if cache is not None and result[0]:
        cache[int(chat_id)] = monotonic() + BOT_RIGHTS_TTL_SECONDS
    return result


async def _fetch_bot_member(bot, chat_id: int):
    try:
        return await get_live_member(bot, chat_id, bot.id), None
    except Exception as exc:
        return None, exc


def _missing_kick_rights(member) -> str | None:
    if member.status not in ADMIN_STATUSES:
        return "not_admin"
    if member.status == ChatMemberStatus.ADMINISTRATOR and not getattr(member, "can_restrict_members", False):
        return "restrict"
    return None


async def _check_bot_rights(bot, chat_id: int) -> tuple[bool, str]:
    member, error = await _fetch_bot_member(bot, chat_id)
    if error is not None:
        return False, f"Không kiểm tra được quyền bot: {error}"
    missing = _missing_kick_rights(member)
    if missing == "not_admin":
        return False, "Bot cần là quản trị viên của nhóm."
    if missing:
        return False, "Bot cần quyền hạn chế thành viên."
    return True, ""


JOIN_GATE_RIGHTS_HINT = (
    "Vào Quản trị viên nhóm, cấp quyền quản trị viên cho bot, bật Xóa tin nhắn và Hạn chế thành viên, rồi thử lại."
)


async def check_join_gate_rights(bot, chat_id: int) -> tuple[bool, str]:
    """Kiểm tra bot đủ quyền gửi tin "chỉ hiện với bạn", xóa tin nhắc và kick người quá hạn."""
    member, error = await _fetch_bot_member(bot, chat_id)
    if error is not None:
        return False, f"Không kiểm tra được quyền của bot trong nhóm ({error.__class__.__name__}). Hãy thử lại sau."
    if member.status not in ADMIN_STATUSES:
        return False, (
            "Bot chưa là quản trị viên của nhóm nên chưa gửi được tin \"chỉ hiện với bạn\" và chưa kick được. "
            + JOIN_GATE_RIGHTS_HINT
        )
    if member.status == ChatMemberStatus.ADMINISTRATOR:
        missing = []
        if not getattr(member, "can_delete_messages", False):
            missing.append("Xóa tin nhắn (để gửi tin \"chỉ hiện với bạn\" và xóa tin nhắc)")
        if not getattr(member, "can_restrict_members", False):
            missing.append("Hạn chế thành viên (để khóa chat và kick người quá hạn)")
        if missing:
            return False, "Bot thiếu quyền quản trị viên: " + "; ".join(missing) + ". " + JOIN_GATE_RIGHTS_HINT
    return True, ""


async def check_kick_rights(bot, chat_id: int) -> tuple[bool, str]:
    """Bot có quyền kick không? Không kiểm tra được thì trả True để luồng bình thường tự thử và retry."""
    member, error = await _fetch_bot_member(bot, chat_id)
    if error is not None:
        logger.warning("Không kiểm tra được quyền kick của bot ở nhóm %s: %s", chat_id, error.__class__.__name__)
        return True, ""
    missing = _missing_kick_rights(member)
    if missing == "not_admin":
        return False, "Bot chưa là quản trị viên của nhóm."
    if missing:
        return False, "Bot thiếu quyền Hạn chế thành viên."
    return True, ""


async def notify_owner_kick_paused(bot, owner_id: int | None, group_id: int,
                                    group_name: str | None, why: str) -> None:
    if owner_id is None:
        return
    title = f"{group_name} ({group_id})" if group_name else str(group_id)
    text = (f"⚠️ Bot chưa kick được thành viên quá hạn trong nhóm {title}: {why}\n"
            "Bot đã tạm dừng thử lại và sẽ tự chạy lại khi có quyền. "
            "Hãy cấp quyền quản trị viên kèm quyền Hạn chế thành viên cho bot.")
    try:
        await bot.send_message(chat_id=owner_id, text=text)
    except TelegramError:
        logger.info("Không gửi được thông báo thiếu quyền kick nhóm %s cho chủ bot", group_id)


async def can_moderate(update, context, *, permission: str = "moderate") -> tuple[bool, str]:
    """Allow owner or explicitly assigned group moderators for limited actions."""
    user = update.effective_user
    chat = update.effective_chat
    if user is None or chat is None:
        return False, "Lệnh này chỉ dùng trong nhóm."
    if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return False, "Lệnh này chỉ dùng trong nhóm."
    owner_id = context.application.bot_data["settings"].owner_id
    if owner_id is None:
        return False, "Lệnh quản trị chưa khả dụng: chưa cấu hình OWNER_ID."
    if int(user.id) == int(owner_id):
        return True, "owner"
    if permission != "moderate":
        return False, "Chỉ OWNER_ID được sử dụng lệnh quản lý cấu hình."

    # Cùng một update bị kiểm tra nhiều lần (authorize_command rồi tới chính handler): chỉ hỏi DB một lần.
    # Khóa theo update_id nên không bao giờ dùng lại kết quả cũ cho update khác.
    update_id = getattr(update, "update_id", None)
    cache = context.application.bot_data.setdefault("_permission_cache", {})
    cache_key = (update_id, int(chat.id), int(user.id), permission)
    if update_id is not None and cache_key in cache:
        return cache[cache_key]
    result = await _moderator_decision(update, context, chat, user)
    if update_id is not None:
        if len(cache) > 256:
            cache.clear()
        cache[cache_key] = result
    return result


async def _moderator_decision(update, context, chat, user) -> tuple[bool, str]:
    db = context.application.bot_data.get("db")
    if db is None:
        return False, "Không thể xác minh quyền moderator; lệnh bị từ chối."
    try:
        settings = await db.get_settings(
            chat.id, context.application.bot_data.get("group_defaults", {})
        )
    except Exception:
        logger.exception("Không kiểm tra được danh sách moderator của nhóm %s", chat.id)
        return False, "Không thể xác minh quyền moderator; lệnh bị từ chối."
    moderators = settings.get("moderators", []) or []
    if isinstance(moderators, (str, int)):
        moderators = [moderators]
    if not isinstance(moderators, (list, tuple, set)):
        return False, "Không thể xác minh quyền moderator; lệnh bị từ chối."
    is_moderator = False
    for moderator_id in moderators:
        try:
            if int(moderator_id) == int(user.id):
                is_moderator = True
                break
        except (TypeError, ValueError):
            continue
    if is_moderator:
        return True, "moderator"
    return False, "Chỉ OWNER_ID hoặc moderator được chỉ định riêng cho nhóm này mới được dùng lệnh."
