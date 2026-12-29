"""Lệnh và nút bấm bảo mật cho chủ bot: /antiraid, /gban, /ungban, /gbans và các thẻ cảnh báo.

Mọi thao tác ở đây chỉ dành cho OWNER_ID và được kiểm tra lại ở MỖI lần bấm nút.
"""
from __future__ import annotations

import logging
import uuid
from time import monotonic
from types import SimpleNamespace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from services import gban
from services.moderation_actions import perform_ban
from services.raid import finish_raid, purge_raid, raid_config, start_lockdown
from services.security import get_guard, lift_media_restriction
from utils.helpers import format_vn, user_label
from utils.permissions import bot_can_restrict
from utils.sending import failure_reason
from utils.validators import parse_user_id

logger = logging.getLogger(__name__)

GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
THRESHOLDS = (5, 8, 12)
CONFIRM_TTL = 600.0
CALLBACK_PATTERN = (
    r"^(?:raid:(?:menu|toggle|sus|start|end|purge|purge_yes):-?\d+|raid:th:-?\d+:(?:5|8|12)"
    r"|sec:(?:ban|trust):-?\d+:\d+|secx:(?:yes|no):[0-9a-f]{8})$"
)
DENIED = "Chức năng này chỉ dành cho OWNER_ID."


def _is_owner(context: ContextTypes.DEFAULT_TYPE, user) -> bool:
    owner_id = context.application.bot_data["settings"].owner_id
    return bool(user) and owner_id is not None and int(user.id) == int(owner_id)


async def _edit(query, text: str, markup=None, *, html: bool = False) -> None:
    try:
        await query.edit_message_text(
            text, reply_markup=markup, parse_mode=ParseMode.HTML if html else None, disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


# ---------------------------------------------------------------------------
# /antiraid
# ---------------------------------------------------------------------------
async def _render_antiraid(context, group_id: int) -> tuple[str, InlineKeyboardMarkup]:
    bot_data = context.application.bot_data
    db, settings = bot_data["db"], bot_data["settings"]
    group_settings = await db.get_settings(group_id, bot_data.get("group_defaults", {}))
    config = raid_config(settings, group_settings)
    suspicion = bool(group_settings.get("suspicion_enabled", settings.suspicion_enabled))
    guard = get_guard(context)
    guard.invalidate(group_id)
    state = await guard.active_state(db, group_id)

    lines = [
        "CHỐNG RAID VÀ TÀI KHOẢN ĐÁNG NGỜ", "",
        f"Phát hiện raid: {'BẬT' if config['enabled'] else 'tắt'} "
        f"(từ {config['threshold']} người vào trong {config['window']} giây)",
        "Trạng thái: " + (f"ĐANG BẢO VỆ đến {format_vn(state['until'])}" if state else "bình thường"),
        f"Gắn cờ tài khoản đáng ngờ: {'BẬT' if suspicion else 'tắt'}",
        f"Khi bảo vệ: {config['lockdown_minutes']} phút, hạn xác minh rút còn {config['verification_minutes']} phút, "
        "người mới chỉ được gửi ảnh/video.",
    ]
    gid = int(group_id)
    rows = [
        [InlineKeyboardButton("Tắt phát hiện raid" if config["enabled"] else "Bật phát hiện raid",
                              callback_data=f"raid:toggle:{gid}")],
        [InlineKeyboardButton(("✓ " if config["threshold"] == n else "") + f"{n} người",
                              callback_data=f"raid:th:{gid}:{n}") for n in THRESHOLDS],
        [InlineKeyboardButton("Tắt gắn cờ đáng ngờ" if suspicion else "Bật gắn cờ đáng ngờ",
                              callback_data=f"raid:sus:{gid}")],
        [InlineKeyboardButton("Kết thúc bảo vệ" if state else "Bật bảo vệ ngay",
                              callback_data=f"raid:{'end' if state else 'start'}:{gid}")],
        [InlineKeyboardButton("Dọn đợt raid gần nhất", callback_data=f"raid:purge:{gid}")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def antiraid_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat:
        return
    if not _is_owner(context, user):
        await message.reply_text(DENIED)
        return
    if chat.type not in GROUP_TYPES:
        await message.reply_text("Dùng /antiraid trong nhóm cần cấu hình.")
        return
    text, markup = await _render_antiraid(context, chat.id)
    await message.reply_text(text, reply_markup=markup)


async def _raid_action(query, context, action: str, group_id: int, arg: str | None) -> None:
    bot_data = context.application.bot_data
    db, settings, bot = bot_data["db"], bot_data["settings"], context.bot
    guard = get_guard(context)
    group_settings = await db.get_settings(group_id, bot_data.get("group_defaults", {}))

    if action == "toggle":
        await db.update_settings(group_id, {"raid_enabled": not raid_config(settings, group_settings)["enabled"]})
    elif action == "th":
        await db.update_settings(group_id, {"raid_threshold": int(arg)})
    elif action == "sus":
        current = bool(group_settings.get("suspicion_enabled", settings.suspicion_enabled))
        await db.update_settings(group_id, {"suspicion_enabled": not current})
    elif action == "start":
        group = await db.get_group(group_id) or {}
        chat = SimpleNamespace(id=group_id, title=group.get("group_name"))
        state = await start_lockdown(bot, db, settings, chat, guard=guard, source="manual",
                                     group_settings=group_settings)
        if state is None:
            await query.answer("Nhóm đang ở chế độ bảo vệ rồi.", show_alert=True)
            return
    elif action == "end":
        state = await guard.active_state(db, group_id) or await db.get_raid_state(group_id)
        if not state or not state.get("active"):
            await query.answer("Nhóm không ở chế độ bảo vệ.", show_alert=True)
            return
        await finish_raid(bot, db, settings, state, reason="kết thúc thủ công", guard=guard)
    elif action == "purge":
        state = await db.get_raid_state(group_id)
        if not state or not state.get("raid_id"):
            await query.answer("Nhóm này chưa có đợt raid nào được ghi nhận.", show_alert=True)
            return
        pending = await db.list_raid_pending(group_id, state["raid_id"])
        await query.answer()
        await _edit(query, f"Ban {len(pending)} người vào trong đợt raid gần nhất mà chưa xác minh?\n"
                           "Họ sẽ bị cấm vào lại nhóm.",
                    InlineKeyboardMarkup([[
                        InlineKeyboardButton("Xác nhận dọn", callback_data=f"raid:purge_yes:{group_id}"),
                        InlineKeyboardButton("Quay lại", callback_data=f"raid:menu:{group_id}"),
                    ]]))
        return
    elif action == "purge_yes":
        result = await purge_raid(bot, db, group_id, int(query.from_user.id))
        await query.answer()
        if "error" in result:
            await _edit(query, f"Không dọn được: {result['error']}")
        else:
            await _edit(query, f"Đã ban {result['banned']}/{result['total']} người chưa xác minh trong đợt raid."
                               + (f" {result['failed']} người lỗi." if result["failed"] else ""))
        return
    text, markup = await _render_antiraid(context, group_id)
    await query.answer()
    await _edit(query, text, markup)


# ---------------------------------------------------------------------------
# Thẻ cảnh báo tài khoản đáng ngờ
# ---------------------------------------------------------------------------
async def _suspicious_action(query, context, action: str, group_id: int, user_id: int) -> None:
    bot_data = context.application.bot_data
    db, bot = bot_data["db"], context.bot
    owner_id = int(query.from_user.id)
    original = getattr(query.message, "text_html", None) or ""
    if action == "trust":
        await db.add_whitelist(group_id, user_id, "Tin cậy sau cảnh báo đáng ngờ", owner_id)
        await db.log_action(group_id=group_id, moderator_id=owner_id, target_user_id=user_id,
                            action="suspicious_trusted", reason="Chủ bot tin cậy")
        await lift_media_restriction(SimpleNamespace(bot=bot), SimpleNamespace(id=group_id), SimpleNamespace(id=user_id))
        await query.answer("Đã tin cậy.")
        await _edit(query, f"{original}\n\n→ ĐÃ TIN CẬY: miễn xác minh và trả quyền chat.", html=True)
        return
    ok, reason = await bot_can_restrict(bot, group_id)
    if not ok:
        await query.answer(reason[:190], show_alert=True)
        return
    try:
        await perform_ban(bot, db, group_id=group_id, user_id=user_id, actor_id=owner_id,
                          reason="Tài khoản đáng ngờ", event_id=f"suspicious-ban:{group_id}:{user_id}",
                          source="bot_command")
    except TelegramError as exc:
        await query.answer(f"Không ban được: {failure_reason(exc, action='ban')}"[:190], show_alert=True)
        return
    await db.log_action(group_id=group_id, moderator_id=owner_id, target_user_id=user_id,
                        action="suspicious_banned", reason="Chủ bot ban sau cảnh báo")
    await query.answer("Đã ban.")
    await _edit(query, f"{original}\n\n→ ĐÃ BAN.", html=True)


# ---------------------------------------------------------------------------
# Danh sách đen toàn cục
# ---------------------------------------------------------------------------
def _pending(context) -> dict:
    store = context.application.bot_data.setdefault("pending_security", {})
    now = monotonic()
    for token in [t for t, item in store.items() if item["expires"] <= now]:
        del store[token]
    return store


async def _user_card(db, user_id: int) -> tuple[str, str | None]:
    record = await db.users.find_one({"user_id": int(user_id)}) or {}
    return str(record.get("first_name") or f"ID {user_id}"), record.get("username")


async def _resolve_global_target(update, context) -> tuple[int | None, str, str | None, str, str | None]:
    """Trả về (user_id, tên, username, lý do, lỗi). Hiểu reply, user_id và @username (tra trong dữ liệu bot)."""
    message = update.effective_message
    args = list(context.args or [])
    db = context.application.bot_data["db"]
    replied = getattr(getattr(message, "reply_to_message", None), "from_user", None)
    if replied is not None:
        return int(replied.id), user_label(replied), getattr(replied, "username", None), " ".join(args).strip(), None
    if not args:
        return None, "", None, "", "Hãy reply tin nhắn của người đó, hoặc gõ user_id / @username."
    target = args[0]
    user_id = parse_user_id(target) if not target.startswith("@") else await db.find_user_id_by_username(target)
    if not user_id:
        return None, "", None, "", (f"Không tìm thấy {target} trong dữ liệu của bot. "
                                    "Hãy reply tin nhắn của họ hoặc dùng ID số.")
    name, username = await _user_card(db, user_id)
    return int(user_id), name, username, " ".join(args[1:]).strip(), None


def _validate_global_target(context, user_id: int) -> str | None:
    owner_id = context.application.bot_data["settings"].owner_id
    if owner_id is not None and int(user_id) == int(owner_id):
        return "Không thể đưa chủ bot vào danh sách đen."
    if int(user_id) == int(context.bot.id):
        return "Không thể đưa chính bot vào danh sách đen."
    if int(user_id) <= 0:
        return "user_id không hợp lệ."
    return None


async def gban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message:
        return
    if not _is_owner(context, update.effective_user):
        await message.reply_text(DENIED)
        return
    db = context.application.bot_data["db"]
    user_id, name, username, reason, error = await _resolve_global_target(update, context)
    error = error or (_validate_global_target(context, user_id) if user_id else None)
    if error:
        await message.reply_text(error + ("\nCú pháp: /gban <user_id|@username> [lý do] hoặc reply tin nhắn." if not user_id else ""))
        return
    existing = await db.get_global_ban(user_id)
    groups = await db.list_groups()
    token = uuid.uuid4().hex[:8]
    _pending(context)[token] = {"kind": "gban", "user_id": user_id, "name": name, "username": username,
                                "reason": reason or "không nêu lý do", "expires": monotonic() + CONFIRM_TTL}
    await message.reply_text(
        f"Đưa {name}{' @' + username if username else ''} (ID {user_id}) vào danh sách đen toàn cục?\n"
        f"Lý do: {reason or 'không nêu lý do'}\n"
        f"• Ban ở {len(groups)} nhóm bot đang quản lý (bỏ qua nhóm mà họ là quản trị viên).\n"
        "• Chặn ngay khi họ vào bất kỳ nhóm nào của bot.\n"
        + ("• Đã có trong danh sách: sẽ cập nhật lý do và ban lại ở các nhóm chưa ban.\n" if existing else "")
        + "Gỡ bằng /ungban.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("Xác nhận", callback_data=f"secx:yes:{token}"),
            InlineKeyboardButton("Hủy", callback_data=f"secx:no:{token}"),
        ]]),
    )


async def _confirm_action(query, context, action: str, token: str) -> None:
    item = _pending(context).pop(token, None)
    if action == "no" or item is None:
        await query.answer()
        await _edit(query, "Đã hủy." if item is not None else "Yêu cầu đã hết hạn, hãy gõ lại lệnh.")
        return
    bot_data = context.application.bot_data
    db, bot = bot_data["db"], context.bot
    owner_id = int(query.from_user.id)
    await query.answer("Đang xử lý...")
    await _edit(query, f"Đang ban {item['name']} ở các nhóm, vui lòng chờ...")
    await db.add_global_ban(user_id=item["user_id"], name=item["name"], username=item["username"],
                            reason=item["reason"], banned_by=owner_id)
    result = await gban.apply_global_ban(bot, db, user_id=item["user_id"],
                                         reason=item["reason"], actor_id=owner_id)
    await _edit(query, await _fan_out_summary(
        db, f"Đã đưa {item['name']} (ID {item['user_id']}) vào danh sách đen.", result, "Ban"))


async def _fan_out_summary(db, headline: str, result, verb: str) -> str:
    names = {int(g["group_id"]): g.get("group_name") or g["group_id"] for g in await db.list_groups()}
    lines = [headline, f"{verb} thành công ở {len(result.done)} nhóm."]
    if result.skipped:
        lines.append(f"Bỏ qua {len(result.skipped)} nhóm:")
        lines += [f"• {names.get(gid, gid)}: {why}" for gid, why in result.skipped[:8]]
    if result.failed:
        lines.append(f"Lỗi {len(result.failed)} nhóm:")
        lines += [f"• {names.get(gid, gid)}: {why}" for gid, why in result.failed[:8]]
    return "\n".join(lines)


async def ungban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message:
        return
    if not _is_owner(context, update.effective_user):
        await message.reply_text(DENIED)
        return
    db = context.application.bot_data["db"]
    user_id, name, _, _, error = await _resolve_global_target(update, context)
    if error:
        await message.reply_text(error)
        return
    forgiven = await db.reset_spam(user_id)   # xóa luôn số lần phạm spam và khóa chat thế giới
    removed = await db.remove_global_ban(user_id)
    if not removed:
        if forgiven:
            await message.reply_text(f"Đã xóa tiền án spam và mở chat thế giới cho ID {user_id}.")
            return
        await message.reply_text(f"ID {user_id} không có trong danh sách đen.")
        return
    owner_id = int(update.effective_user.id)
    result = await gban.lift_global_ban(context.bot, db, user_id=user_id,
                                        applied_groups=list(removed.get("applied_groups") or []), actor_id=owner_id)
    await message.reply_text(await _fan_out_summary(
        db, f"Đã gỡ {name} (ID {user_id}) khỏi danh sách đen. Chỉ gỡ ban ở nhóm do danh sách đen đã ban.",
        result, "Gỡ ban"))


async def gbans_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat = update.effective_message, update.effective_chat
    if not message:
        return
    if not _is_owner(context, update.effective_user):
        await message.reply_text(DENIED)
        return
    db = context.application.bot_data["db"]
    rows = await db.list_global_bans(20)
    total = await db.count_global_bans()
    if not rows:
        await message.reply_text("Danh sách đen toàn cục đang trống.")
        return
    lines = [f"DANH SÁCH ĐEN TOÀN CỤC ({total} người, hiện {len(rows)} mới nhất)"]
    for row in rows:
        handle = f" @{row['username']}" if row.get("username") else ""
        lines.append(f"• {row.get('name')}{handle} (ID {row['user_id']}) | {row.get('reason') or '-'} | "
                     f"ban ở {len(row.get('applied_groups') or [])} nhóm | {format_vn(row['created_at'])}")
    text = "\n".join(lines)
    if chat.type == ChatType.PRIVATE:
        await message.reply_text(text)
        return
    try:  # lý do và danh tính là thông tin nhạy cảm: không đăng công khai trong nhóm
        await context.bot.send_message(chat_id=int(context.application.bot_data["settings"].owner_id), text=text)
        await message.reply_text("Đã gửi danh sách vào tin nhắn riêng.")
    except TelegramError:
        await message.reply_text("Không gửi được tin riêng. Hãy mở chat với bot rồi dùng /gbans ở đó.")


# ---------------------------------------------------------------------------
# Callback
# ---------------------------------------------------------------------------
async def security_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not _is_owner(context, query.from_user):
        await query.answer(DENIED, show_alert=True)
        return
    parts = (query.data or "").split(":")
    try:
        if parts[0] == "raid":
            await _raid_action(query, context, parts[1], int(parts[2]), parts[3] if len(parts) > 3 else None)
        elif parts[0] == "sec":
            await _suspicious_action(query, context, parts[1], int(parts[2]), int(parts[3]))
        elif parts[0] == "secx":
            await _confirm_action(query, context, parts[1], parts[2])
    except TelegramError as exc:
        logger.exception("Telegram lỗi khi xử lý nút bảo mật %s", query.data)
        await query.answer(f"Telegram báo lỗi: {failure_reason(exc)}"[:190], show_alert=True)
