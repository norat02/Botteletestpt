from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from time import monotonic

from bson import ObjectId
from bson.errors import InvalidId
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes

from utils.helpers import REPEAT_LABELS, format_vn, parse_schedule_time, split_repeat
from utils.network import is_ambiguous_network_error
from utils.permissions import SECONDARY_ADMIN_COMMANDS, can_moderate, get_live_member
from utils.sending import (copy_to_group, delete_in_group, failure_reason, pin_in_group)

logger = logging.getLogger(__name__)

MENU_TTL_SECONDS = 900
MENU_TEXT = "Chọn một hoặc nhiều nhóm nhận nội dung. Bạn có thể chọn tất cả nhóm rồi xác nhận."
MEMBERSHIP_CHECK_CONCURRENCY = 8
ALBUM_SETTLE_SECONDS = 1.0
PAGE_SIZE = 8
MAX_SCHEDULE_DAYS = 365
DENIED_TEXT = "Bạn không có quyền sử dụng lệnh này."

SCHEDULE_STATUS = {
    "pending": "chờ gửi", "processing": "đang gửi", "sent": "đã gửi xong", "partial": "gửi một phần",
    "failed": "thất bại", "uncertain": "chưa rõ kết quả", "cancelled": "đã hủy",
}
DISPATCH_STATUS = {
    "sent": "đã gửi", "recalling": "đang thu hồi", "recalled": "đã thu hồi",
    "recall_partial": "thu hồi một phần",
}
RECALLABLE = {"sent", "recall_partial"}


def _owner_id(context: ContextTypes.DEFAULT_TYPE) -> int | None:
    return context.application.bot_data["settings"].owner_id


def _is_group_member(member) -> bool:
    status = getattr(member, "status", None)
    if status in {ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER}:
        return True
    return status == ChatMemberStatus.RESTRICTED and bool(getattr(member, "is_member", False))


def _close_send_session(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("sendto_session", None)
    context.user_data.pop("sendto_schedule_draft", None)
    batches = context.user_data.pop("sendto_album_batches", {})
    current = asyncio.current_task()
    for batch in batches.values():
        task = batch.get("task")
        if task and task is not current and not task.done():
            task.cancel()


def _schedule_group_ids(session: dict) -> list[int]:
    groups = session.get("groups") or [{"group_id": session["group_id"]}]
    return [int(group["group_id"]) for group in groups]


def _content_label(message) -> str | None:
    if message.photo:
        return "ảnh"
    if message.video:
        return "video"
    if message.document:
        return "tài liệu"
    if message.text and not message.text.startswith("/"):
        return "văn bản"
    return None


async def _deliver_content(
    context, session: dict, source_message, message_ids: list[int], *, source_chat_id: int | None = None,
) -> None:
    from_chat_id = int(source_chat_id if source_chat_id is not None else source_message.chat_id)
    if context.user_data.get("sendto_session") is not session:
        return
    if monotonic() > session.get("expires_at", 0):
        _close_send_session(context)
        await source_message.reply_text("Phiên gửi đã hết hạn. Dùng lại /sendto để chọn nhóm.")
        return

    draft = context.user_data.get("sendto_schedule_draft")
    if draft and draft.get("session_id") == session.get("session_id"):
        db = context.application.bot_data["db"]
        group_ids = _schedule_group_ids(session)
        try:
            await db.create_send_schedule(
                owner_id=_owner_id(context), source_chat_id=from_chat_id,
                message_ids=message_ids, group_ids=group_ids, run_at=draft["run_at"],
                pin=bool(session.get("pin")), silent=bool(session.get("silent")),
                repeat=draft.get("repeat"),
            )
        except Exception:
            logger.exception("Không lưu được lịch gửi")
            await source_message.reply_text("Không lưu được lịch gửi. Vui lòng thử lại.")
            return
        context.user_data.pop("sendto_schedule_draft", None)
        session["expires_at"] = monotonic() + MENU_TTL_SECONDS
        await source_message.reply_text(
            f"Đã hẹn gửi {len(message_ids)} nội dung tới {len(group_ids)} nhóm "
            f"lúc {format_vn(draft['run_at'])}"
            + (f", lặp {REPEAT_LABELS[draft['repeat']]}" if draft.get("repeat") else "")
            + ". Xem hoặc hủy bằng /scheduled_sendto. "
            "Dùng /cancel_sendto để kết thúc phiên chọn nhóm."
        )
        return

    groups = session.get("groups") or [{
        "group_id": session["group_id"], "group_name": session["group_name"]
    }]
    pin = bool(session.get("pin"))
    silent = bool(session.get("silent"))
    delivered: list[str] = []
    failed: list[tuple[str, str]] = []
    pin_failed: list[tuple[str, str]] = []
    sent_items: list[dict] = []
    for group in groups:
        group_id = int(group["group_id"])
        title = str(group.get("group_name") or group_id)
        try:
            membership = await get_live_member(context.bot, group_id, _owner_id(context))
        except TelegramError:
            failed.append((title, "không kiểm tra được chủ bot trong nhóm"))
            continue
        if not _is_group_member(membership):
            failed.append((title, "chủ bot không còn trong nhóm"))
            continue
        try:
            new_ids = await copy_to_group(
                context.bot, group_id, from_chat_id, message_ids, silent=silent,
            )
            delivered.append(title)
        except TelegramError as exc:
            if is_ambiguous_network_error(exc):
                _close_send_session(context)
                logger.exception("Kết quả copy tới nhóm %s chưa rõ do lỗi mạng", group_id)
                await _record_dispatch(context, sent_items)
                await source_message.reply_text(
                    "Kết quả gửi chưa xác định do mất kết nối. Phiên gửi đã bị đóng để tránh gửi trùng; "
                    "hãy kiểm tra các nhóm trước khi dùng /sendto lần nữa."
                )
                return
            logger.exception("Không sao chép được nội dung của chủ bot tới nhóm %s", group_id)
            failed.append((title, failure_reason(exc)))
            continue
        pinned = False
        if new_ids:
            if pin:
                try:
                    await pin_in_group(context.bot, group_id, new_ids[0], silent=silent)
                    pinned = True
                except TelegramError as exc:
                    pin_failed.append((title, failure_reason(exc, action="ghim tin")))
            sent_items.append({
                "group_id": group_id, "group_name": title, "message_ids": new_ids, "pinned": pinned,
            })

    if not delivered:
        await source_message.reply_text(
            "Không gửi được tới nhóm nào. Kiểm tra bot còn trong nhóm và có quyền gửi nội dung không. "
            "Phiên vẫn mở để bạn thử lại sau khi kiểm tra."
            + _failure_lines(failed)
        )
        return

    session["expires_at"] = monotonic() + MENU_TTL_SECONDS
    if len(delivered) == 1 and not failed:
        result = f"Đã gửi {len(message_ids)} nội dung tới nhóm {delivered[0]}."
    else:
        result = f"Đã gửi {len(message_ids)} nội dung tới {len(delivered)} nhóm: {', '.join(delivered)}."
        if failed:
            result += f" Không gửi được tới: {', '.join(title for title, _ in failed)}."
    text = result + " Bạn có thể gửi tiếp; dùng /cancel_sendto để kết thúc."
    text += _failure_lines(failed)
    if pin:
        pinned_count = sum(1 for item in sent_items if item["pinned"])
        text += f"\n\nĐã ghim tin ở {pinned_count}/{len(delivered)} nhóm."
        text += _failure_lines(pin_failed, header="Không ghim được:")
    dispatch_id = await _record_dispatch(context, sent_items)
    if dispatch_id is None:
        await source_message.reply_text(text)
        return
    await source_message.reply_text(text, reply_markup=_recall_markup(dispatch_id))


def _failure_lines(items: list[tuple[str, str]], header: str = "Chi tiết lỗi:") -> str:
    if not items:
        return ""
    return "\n\n" + header + "\n" + "\n".join(f"• {title}: {reason}" for title, reason in items)


def _recall_markup(dispatch_id) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "Thu hồi lượt gửi này", callback_data=f"sendto_recall:{dispatch_id}",
    )]])


async def _record_dispatch(context, items: list[dict]):
    """Lưu id tin đã gửi để có thể thu hồi. Lỗi ở đây không được làm hỏng kết quả gửi."""
    if not items:
        return None
    db = context.application.bot_data["db"]
    try:
        return await db.create_send_dispatch(owner_id=_owner_id(context), items=items, source="now")
    except Exception:
        logger.exception("Không lưu được lịch sử lượt gửi (không thể thu hồi lượt này)")
        return None


async def _flush_album(context, batch_key: str, session: dict) -> None:
    try:
        await asyncio.sleep(ALBUM_SETTLE_SECONDS)
        batches = context.user_data.get("sendto_album_batches", {})
        batch = batches.get(batch_key)
        if not batch or batch.get("session_id") != session.get("session_id"):
            return
        batches.pop(batch_key, None)
        await _deliver_content(context, session, batch["source_message"], sorted(batch["message_ids"]))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Lỗi khi gom/gửi album qua /sendto")


def _queue_album_message(update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict) -> None:
    message = update.effective_message
    batches = context.user_data.setdefault("sendto_album_batches", {})
    batch_key = str(message.media_group_id)
    batch = batches.setdefault(batch_key, {
        "message_ids": set(), "source_message": message,
        "session_id": session.get("session_id"), "task": None,
    })
    batch["message_ids"].add(int(message.message_id))
    batch["source_message"] = message
    previous = batch.get("task")
    if previous and not previous.done():
        previous.cancel()
    batch["task"] = context.application.create_task(
        _flush_album(context, batch_key, session),
        update=update,
        name=f"sendto-album-{batch_key}",
    )


async def _send_denial_dm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user:
        try:
            await context.bot.send_message(chat_id=user.id, text=DENIED_TEXT)
            return
        except TelegramError:
            logger.info("Không thể nhắn riêng thông báo từ chối tới user %s", user.id)
    if message:
        fallback = DENIED_TEXT
        if update.effective_chat and update.effective_chat.type != ChatType.PRIVATE:
            fallback += " Hãy mở chat riêng với bot và gửi /start để bot có thể nhắn cho bạn."
        try:
            await message.reply_text(fallback)
        except TelegramError:
            logger.info("Không thể gửi phản hồi từ chối lệnh /sendto")


async def authorize_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    owner_id = _owner_id(context)
    message = update.effective_message
    text = getattr(message, "text", "") if message else ""
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
    public_commands = {
        "/start", "/help", "/verification", "/tocao", "/noiquy", "/my_verification", "/my_verification_reminder",
        "/tu_tien", "/diem_danh",
    }
    if command in public_commands and user:
        return
    if user and owner_id is not None and int(user.id) == int(owner_id):
        return
    chat = update.effective_chat
    if (user and command in SECONDARY_ADMIN_COMMANDS and chat
            and chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}):
        allowed, _ = await can_moderate(update, context)
        if allowed:
            return
    await _send_denial_dm(update, context)
    raise ApplicationHandlerStop


async def _require_owner_private(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not chat:
        return False
    owner_id = _owner_id(context)
    if owner_id is None:
        await _send_denial_dm(update, context)
        return False
    if not user or user.id != owner_id:
        await _send_denial_dm(update, context)
        return False
    if chat.type != ChatType.PRIVATE:
        await message.reply_text("Lệnh này chỉ dùng trong chat riêng với bot.")
        return False
    return True


def _keyboard(
    groups: list[dict], page: int, selected_ids: set[int] | None = None
) -> InlineKeyboardMarkup:
    selected_ids = selected_ids or set()
    start = page * PAGE_SIZE
    current = groups[start:start + PAGE_SIZE]
    rows = []
    for index in range(0, len(current), 2):
        row = []
        for group in current[index:index + 2]:
            group_id = int(group["group_id"])
            title = str(group.get("group_name") or f"Nhóm {group_id}")
            prefix = "✓ " if group_id in selected_ids else ""
            label = f"{prefix}{title[:34]} ({group_id})"
            row.append(InlineKeyboardButton(label, callback_data=f"sendto_toggle:{group_id}"))
        rows.append(row)
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("‹ Trước", callback_data=f"sendto_page:{page - 1}"))
    if start + PAGE_SIZE < len(groups):
        navigation.append(InlineKeyboardButton("Tiếp ›", callback_data=f"sendto_page:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([
        InlineKeyboardButton("Chọn tất cả", callback_data="sendto_select_all"),
        InlineKeyboardButton("Bỏ chọn tất cả", callback_data="sendto_clear_all"),
    ])
    if selected_ids:
        rows.append([InlineKeyboardButton(
            f"Gửi đến {len(selected_ids)} nhóm", callback_data="sendto_confirm"
        )])
    rows.append([InlineKeyboardButton("Preset nhóm", callback_data="sendlib_preset_list")])
    rows.append([InlineKeyboardButton("Hủy", callback_data="sendto_cancel")])
    return InlineKeyboardMarkup(rows)


def _send_action_keyboard(session: dict | None = None) -> InlineKeyboardMarkup:
    session = session or {}
    pin_label = "Ghim tin: " + ("BẬT" if session.get("pin") else "tắt")
    silent_label = "Im lặng: " + ("BẬT" if session.get("silent") else "tắt")
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Gửi ngay", callback_data="sendto_action:now")],
        [InlineKeyboardButton("Hẹn giờ gửi", callback_data="sendto_action:schedule")],
        [InlineKeyboardButton("Dùng mẫu tin", callback_data="sendlib_tpl_list")],
        [InlineKeyboardButton(pin_label, callback_data="sendto_action:pin"),
         InlineKeyboardButton(silent_label, callback_data="sendto_action:silent")],
        [InlineKeyboardButton("Hủy phiên", callback_data="sendto_action:cancel")],
    ])


def _options_note(session: dict) -> str:
    notes = []
    if session.get("pin"):
        notes.append("ghim tin ở mọi nhóm")
    if session.get("silent"):
        notes.append("gửi im lặng (không thông báo)")
    return f"\nTùy chọn đang bật: {', '.join(notes)}." if notes else ""


async def send_to(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_owner_private(update, context):
        return
    _close_send_session(context)
    db = context.application.bot_data["db"]
    try:
        stored_groups = await db.list_groups()
    except Exception:
        logger.exception("Không tải được danh sách nhóm cho /sendto")
        await update.effective_message.reply_text("Chưa tải được danh sách nhóm. Hãy thử lại sau.")
        return

    owner_id = _owner_id(context)
    semaphore = asyncio.Semaphore(MEMBERSHIP_CHECK_CONCURRENCY)

    async def owner_is_member(group: dict) -> bool:
        group_id = int(group["group_id"])
        async with semaphore:
            try:
                member = await get_live_member(context.bot, group_id, owner_id)
            except TelegramError:
                logger.info("Bỏ qua nhóm %s khi kiểm tra chủ bot cho /sendto", group_id)
                return False
        return _is_group_member(member)

    # Kiểm tra song song (giới hạn 8 request cùng lúc); gather giữ nguyên thứ tự danh sách.
    flags = await asyncio.gather(*(owner_is_member(group) for group in stored_groups))
    eligible = [
        {"group_id": int(group["group_id"]), "group_name": group.get("group_name")}
        for group, ok in zip(stored_groups, flags) if ok
    ]

    if not eligible:
        context.user_data.pop("sendto_menu", None)
        await update.effective_message.reply_text(
            "Không tìm thấy nhóm đã biết mà chủ bot hiện còn tham gia và bot có thể kiểm tra."
        )
        return

    context.user_data["sendto_menu"] = {
        "groups": eligible,
        "selected_ids": set(),
        "expires_at": monotonic() + MENU_TTL_SECONDS,
    }
    await update.effective_message.reply_text(
        MENU_TEXT,
        reply_markup=_keyboard(eligible, 0, set()),
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not await _require_owner_private(update, context):
        await query.answer(DENIED_TEXT, show_alert=True)
        return
    await query.answer()
    data = query.data or ""
    menu = context.user_data.get("sendto_menu")
    if data == "sendto_cancel":
        context.user_data.pop("sendto_menu", None)
        _close_send_session(context)
        await query.edit_message_text("Đã hủy gửi nội dung.")
        return
    if data.startswith("sendto_sched_cancel:"):
        await _cancel_schedule_callback(query, context, data.split(":", 1)[1])
        return
    if data.startswith("sendto_recall"):
        await _recall_callback(query, context, data)
        return
    is_action_callback = data.startswith("sendto_action:")
    if not is_action_callback and (not menu or monotonic() > menu.get("expires_at", 0)):
        context.user_data.pop("sendto_menu", None)
        await query.edit_message_text("Danh sách đã hết hạn. Gửi lại /sendto để chọn nhóm.")
        return

    selected_ids = {
        int(group_id) for group_id in (menu or {}).get("selected_ids", set())
    }

    if data in {"sendto_select_all", "sendto_clear_all"}:
        if data == "sendto_select_all":
            selected_ids = {int(group["group_id"]) for group in menu["groups"]}
        else:
            selected_ids = set()
        menu["selected_ids"] = selected_ids
        await query.edit_message_reply_markup(
            reply_markup=_keyboard(menu["groups"], 0, selected_ids)
        )
        return

    if data == "sendto_confirm":
        if not selected_ids:
            await query.answer("Hãy chọn ít nhất một nhóm.", show_alert=True)
            return
        selected_groups = [
            group for group in menu["groups"]
            if int(group["group_id"]) in selected_ids
        ]
        db = context.application.bot_data["db"]
        owner_id = _owner_id(context)
        semaphore = asyncio.Semaphore(MEMBERSHIP_CHECK_CONCURRENCY)

        async def verify_selected(selected_group: dict) -> dict | None:
            group_id = int(selected_group["group_id"])
            group = await db.get_group(group_id)
            if not group:
                return None
            async with semaphore:
                try:
                    member = await get_live_member(context.bot, group_id, owner_id)
                except TelegramError:
                    return None
            if not _is_group_member(member):
                return None
            return {
                "group_id": group_id,
                "group_name": str(group.get("group_name") or selected_group.get("group_name") or group_id),
            }

        verified_groups = [
            item for item in await asyncio.gather(*(verify_selected(g) for g in selected_groups))
            if item
        ]
        if not verified_groups:
            context.user_data.pop("sendto_menu", None)
            await query.edit_message_text("Không còn nhóm nào hợp lệ. Gửi lại /sendto để chọn lại.")
            return
        context.user_data["sendto_session"] = {
            "pin": False, "silent": False,
            "groups": verified_groups,
            # Giữ các khóa cũ để tương thích với phiên đơn nhóm và dữ liệu test.
            "group_id": verified_groups[0]["group_id"],
            "group_name": verified_groups[0]["group_name"],
            "expires_at": monotonic() + MENU_TTL_SECONDS,
            "session_id": uuid.uuid4().hex,
        }
        context.user_data.pop("sendto_menu", None)
        names = ", ".join(group["group_name"] for group in verified_groups)
        await query.edit_message_text(
            f"Đã chọn {len(verified_groups)} nhóm: {names}\n"
            "Chọn thao tác gửi nội dung:",
            reply_markup=_send_action_keyboard(context.user_data["sendto_session"]),
        )
        return

    if data.startswith("sendto_action:"):
        action = data.split(":", 1)[1]
        session = context.user_data.get("sendto_session")
        if not session:
            await query.edit_message_text("Phiên gửi đã hết hạn. Gửi lại /sendto để chọn nhóm.")
            return
        if action == "cancel":
            _close_send_session(context)
            context.user_data.pop("sendto_menu", None)
            await query.edit_message_text("Đã hủy phiên gửi nội dung.")
            return
        if action in {"pin", "silent"}:
            session[action] = not session.get(action)
            await query.edit_message_reply_markup(reply_markup=_send_action_keyboard(session))
            return
        if action == "schedule":
            await query.edit_message_text(
                "Để hẹn giờ, gửi lệnh theo mẫu:\n"
                "/schedule_sendto YYYY-MM-DD HH:MM [daily|weekly]\n\n"
                "Giờ tính theo giờ Việt Nam (GMT+7).\n"
                "Ví dụ: /schedule_sendto 2026-12-20 15:30\n"
                "Lặp hàng ngày: /schedule_sendto 2026-12-20 08:00 daily\n"
                "Sau đó gửi nội dung cần hẹn." + _options_note(session)
            )
            return
        if action == "now":
            await query.edit_message_text(
                "Đang ở chế độ gửi ngay. Hãy gửi văn bản, ảnh, video hoặc tài liệu. "
                "Album ảnh/video sẽ được giữ thành album. Dùng /cancel_sendto để kết thúc."
                + _options_note(session)
            )
            return
        await query.edit_message_text("Thao tác không hợp lệ. Gửi lại /sendto.")
        return

    # Callback cũ được giữ để các menu đã gửi trước khi nâng cấp không bị hỏng.
    if data.startswith("sendto_select:"):
        try:
            group_id = int(data.split(":", 1)[1])
        except ValueError:
            await query.edit_message_text("Nhóm không hợp lệ. Gửi lại /sendto.")
            return
        selected = next(
            (group for group in menu["groups"] if int(group["group_id"]) == group_id),
            None,
        )
        if not selected:
            await query.edit_message_text("Nhóm không nằm trong danh sách. Gửi lại /sendto.")
            return
        db = context.application.bot_data["db"]
        group = await db.get_group(group_id)
        if not group:
            context.user_data.pop("sendto_menu", None)
            await query.edit_message_text("Bot không còn nhận diện nhóm này. Gửi lại /sendto.")
            return
        title = str(group.get("group_name") or selected.get("group_name") or group_id)
        context.user_data["sendto_session"] = {
            "groups": [{"group_id": group_id, "group_name": title}],
            "group_id": group_id,
            "group_name": title,
            "expires_at": monotonic() + MENU_TTL_SECONDS,
            "session_id": uuid.uuid4().hex,
        }
        context.user_data.pop("sendto_menu", None)
        await query.edit_message_text(
            f"Đã chọn nhóm: {title}\nGửi văn bản, ảnh, video hoặc tài liệu trong chat này trong 15 phút. "
            "Có thể gửi nhiều tin liên tiếp; album ảnh/video sẽ được giữ thành album. "
            "Dùng /cancel_sendto để kết thúc."
        )
        return

    if data.startswith("sendto_toggle:"):
        try:
            group_id = int(data.split(":", 1)[1])
        except ValueError:
            await query.edit_message_text("Nhóm không hợp lệ. Gửi lại /sendto.")
            return
        if not any(int(group["group_id"]) == group_id for group in menu["groups"]):
            await query.edit_message_text("Nhóm không nằm trong danh sách. Gửi lại /sendto.")
            return
        if group_id in selected_ids:
            selected_ids.remove(group_id)
        else:
            selected_ids.add(group_id)
        menu["selected_ids"] = selected_ids
        page = next(
            (index // PAGE_SIZE for index, group in enumerate(menu["groups"])
             if int(group["group_id"]) == group_id),
            0,
        )
        await query.edit_message_reply_markup(
            reply_markup=_keyboard(menu["groups"], page, selected_ids)
        )
        return

    if data.startswith("sendto_page:"):
        try:
            page = int(data.split(":", 1)[1])
        except ValueError:
            await query.edit_message_text("Trang không hợp lệ. Gửi lại /sendto.")
            return
        groups = menu["groups"]
        if page < 0 or page * PAGE_SIZE >= len(groups):
            await query.edit_message_text("Trang không hợp lệ. Gửi lại /sendto.")
            return
        await query.edit_message_reply_markup(
            reply_markup=_keyboard(groups, page, selected_ids)
        )
        return
    await query.edit_message_text("Lựa chọn không hợp lệ. Gửi lại /sendto.")


async def cancel_send_to(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_owner_private(update, context):
        return
    _close_send_session(context)
    context.user_data.pop("sendto_menu", None)
    await update.effective_message.reply_text("Đã hủy gửi nội dung.")


async def schedule_send_to(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_owner_private(update, context):
        return
    session = context.user_data.get("sendto_session")
    if not session:
        await update.effective_message.reply_text("Trước tiên hãy dùng /sendto và chọn nhóm.")
        return
    raw = " ".join(" ".join(context.args or []).split())
    raw_time, repeat = split_repeat(raw)
    try:
        run_at = parse_schedule_time(raw_time)
    except ValueError:
        await update.effective_message.reply_text(
            "Cú pháp: /schedule_sendto YYYY-MM-DD HH:MM [daily|weekly] (giờ Việt Nam)\n"
            "Ví dụ: /schedule_sendto 2026-12-20 15:30\n"
            "Lặp lại: /schedule_sendto 2026-12-20 08:00 daily (hoặc weekly)"
        )
        return
    if run_at <= datetime.now(timezone.utc):
        await update.effective_message.reply_text("Thời điểm hẹn phải ở tương lai.")
        return
    if run_at > datetime.now(timezone.utc) + timedelta(days=MAX_SCHEDULE_DAYS):
        await update.effective_message.reply_text(
            f"Chỉ được hẹn tối đa {MAX_SCHEDULE_DAYS} ngày kể từ hiện tại."
        )
        return
    context.user_data["sendto_schedule_draft"] = {
        "session_id": session.get("session_id"), "run_at": run_at, "repeat": repeat,
    }
    await update.effective_message.reply_text(
        f"Đã đặt lịch lúc {format_vn(run_at)}"
        + (f", lặp {REPEAT_LABELS[repeat]}" if repeat else "") + ". "
        "Hãy gửi một văn bản, ảnh, video, tài liệu hoặc album tiếp theo để lưu vào lịch. "
        "Dùng /cancel_scheduled_sendto để hủy bản nháp."
    )


async def cancel_scheduled_send_to(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_owner_private(update, context):
        return
    context.user_data.pop("sendto_schedule_draft", None)
    await update.effective_message.reply_text("Đã hủy bản nháp hẹn giờ.")


async def send_content(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not await _require_owner_private(update, context):
        return
    session = context.user_data.get("sendto_session")
    if not session:
        await message.reply_text("Trước tiên hãy dùng /sendto và chọn nhóm.")
        return
    if monotonic() > session.get("expires_at", 0):
        _close_send_session(context)
        await message.reply_text("Lựa chọn nhóm đã hết hạn. Dùng lại /sendto.")
        return

    if _content_label(message) is None:
        await message.reply_text("Chỉ nhận văn bản, ảnh, video hoặc tài liệu. Dùng /cancel_sendto để hủy.")
        return

    if getattr(message, "media_group_id", None):
        _queue_album_message(update, context, session)
        return

    await _deliver_content(context, session, message, [int(message.message_id)])


async def reject_non_content(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    session = context.user_data.get("sendto_session")
    if not message or not session:
        return
    if monotonic() > session.get("expires_at", 0):
        _close_send_session(context)
        await message.reply_text("Lựa chọn nhóm đã hết hạn. Dùng lại /sendto.")
        return
    if update.effective_user and update.effective_user.id == _owner_id(context):
        await message.reply_text("Chỉ nhận văn bản, ảnh, video hoặc tài liệu. Dùng /cancel_sendto để hủy.")


# ---------------------------------------------------------------------------
# Xem / hủy lịch hẹn
# ---------------------------------------------------------------------------
def _object_id(raw: str):
    try:
        return ObjectId(raw)
    except (InvalidId, TypeError):
        return None


async def _render_schedules(db, owner_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    rows = await db.list_send_schedules(owner_id, 8)
    if not rows:
        return "Chưa có lịch hẹn gửi nào. Tạo bằng /sendto rồi chọn Hẹn giờ gửi.", None
    lines = ["LỊCH HẸN GỬI (mới tạo xếp trước)"]
    buttons = []
    for index, row in enumerate(rows, 1):
        status = str(row.get("status", ""))
        options = [name for key, name in (("pin", "ghim"), ("silent", "im lặng")) if row.get(key)]
        lines.append(
            f"{index}) {format_vn(row['run_at'])} | {len(row.get('group_ids', []))} nhóm | "
            f"{len(row.get('message_ids', []))} nội dung | {SCHEDULE_STATUS.get(status, status)}"
            + (f" | {', '.join(options)}" if options else "")
            + (f" | lặp {REPEAT_LABELS.get(row.get('repeat'), row.get('repeat'))}"
               f" (đã chạy {row.get('run_count', 0)} lần)" if row.get("repeat") else "")
        )
        if status == "pending":
            buttons.append([InlineKeyboardButton(
                f"Hủy lịch {index}", callback_data=f"sendto_sched_cancel:{row['_id']}",
            )])
    return "\n".join(lines), InlineKeyboardMarkup(buttons) if buttons else None


async def list_scheduled_send_to(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_owner_private(update, context):
        return
    db = context.application.bot_data["db"]
    try:
        text, markup = await _render_schedules(db, _owner_id(context))
    except Exception:
        logger.exception("Không tải được danh sách lịch hẹn gửi")
        await update.effective_message.reply_text("Chưa tải được danh sách lịch hẹn. Hãy thử lại sau.")
        return
    await update.effective_message.reply_text(text, reply_markup=markup)


async def _cancel_schedule_callback(query, context, raw_id: str) -> None:
    db = context.application.bot_data["db"]
    schedule_id = _object_id(raw_id)
    cancelled = False
    if schedule_id is not None:
        cancelled = await db.cancel_send_schedule(_owner_id(context), schedule_id)
    note = ("Đã hủy lịch hẹn." if cancelled
            else "Không hủy được: lịch đã chạy, đã hủy hoặc không còn tồn tại.")
    text, markup = await _render_schedules(db, _owner_id(context))
    await query.edit_message_text(f"{note}\n\n{text}", reply_markup=markup)


# ---------------------------------------------------------------------------
# Lịch sử gửi / thu hồi
# ---------------------------------------------------------------------------
async def _render_history(db, owner_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    rows = await db.list_send_dispatches(owner_id, 5)
    if not rows:
        return "Chưa có lượt gửi nào được lưu để thu hồi.", None
    lines = ["LỊCH SỬ GỬI (5 lượt gần nhất)"]
    buttons = []
    for index, row in enumerate(rows, 1):
        status = str(row.get("status", ""))
        source = "hẹn giờ" if row.get("source") == "scheduled" else "gửi ngay"
        lines.append(
            f"{index}) {format_vn(row['created_at'])} | {len(row.get('items', []))} nhóm | "
            f"{source} | {DISPATCH_STATUS.get(status, status)}"
        )
        if status in RECALLABLE:
            buttons.append([InlineKeyboardButton(
                f"Thu hồi lượt {index}", callback_data=f"sendto_recall:{row['_id']}",
            )])
    lines.append("\nThu hồi = xóa tin bot đã gửi khỏi các nhóm. Telegram thường chỉ cho xóa trong 48 giờ.")
    return "\n".join(lines), InlineKeyboardMarkup(buttons) if buttons else None


async def send_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_owner_private(update, context):
        return
    db = context.application.bot_data["db"]
    try:
        text, markup = await _render_history(db, _owner_id(context))
    except Exception:
        logger.exception("Không tải được lịch sử gửi")
        await update.effective_message.reply_text("Chưa tải được lịch sử gửi. Hãy thử lại sau.")
        return
    await update.effective_message.reply_text(text, reply_markup=markup)


async def _recall_callback(query, context, data: str) -> None:
    db = context.application.bot_data["db"]
    owner_id = _owner_id(context)
    action, _, raw_id = data.partition(":")

    if action == "sendto_recall_no":
        await query.edit_message_text("Đã giữ nguyên các tin đã gửi.")
        return
    dispatch_id = _object_id(raw_id)
    record = await db.get_send_dispatch(owner_id, dispatch_id) if dispatch_id is not None else None
    if not record or record.get("status") not in RECALLABLE:
        await query.edit_message_text(
            "Lượt gửi này không còn thu hồi được (đã thu hồi, đang thu hồi hoặc đã hết hạn lưu)."
        )
        return
    pending_items = [item for item in record.get("items", []) if not item.get("recalled")]

    if action == "sendto_recall":
        names = ", ".join(str(item.get("group_name") or item["group_id"]) for item in pending_items[:10])
        more = f" và {len(pending_items) - 10} nhóm khác" if len(pending_items) > 10 else ""
        await query.edit_message_text(
            f"Thu hồi lượt gửi lúc {format_vn(record['created_at'])}?\n"
            f"Tin sẽ bị xóa khỏi {len(pending_items)} nhóm: {names}{more}.\n"
            "Telegram thường chỉ cho xóa tin trong 48 giờ.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Xác nhận thu hồi", callback_data=f"sendto_recall_yes:{dispatch_id}"),
                InlineKeyboardButton("Giữ lại", callback_data="sendto_recall_no"),
            ]]),
        )
        return

    if action != "sendto_recall_yes":
        await query.edit_message_text("Thao tác không hợp lệ.")
        return
    claimed = await db.claim_dispatch_recall(owner_id, dispatch_id)
    if not claimed:
        await query.edit_message_text("Lượt gửi này đang được thu hồi hoặc đã xong.")
        return
    recalled_ids: list[int] = []
    failures: list[tuple[str, str]] = []
    try:
        for item in [i for i in claimed.get("items", []) if not i.get("recalled")]:
            group_id = int(item["group_id"])
            title = str(item.get("group_name") or group_id)
            try:
                await delete_in_group(context.bot, group_id, [int(m) for m in item["message_ids"]])
                recalled_ids.append(group_id)
            except TelegramError as exc:
                if "message to delete not found" in str(exc).lower():
                    recalled_ids.append(group_id)  # đã bị xóa từ trước coi như xong
                else:
                    failures.append((title, failure_reason(exc, action="xóa tin")))
    finally:
        status = await db.finish_dispatch_recall(dispatch_id, recalled_ids)
    text = f"Đã thu hồi tin ở {len(recalled_ids)} nhóm."
    if status != "recalled":
        text += " Có thể bấm lại /sendto_history để thử thu hồi các nhóm còn lại."
    await query.edit_message_text(text + _failure_lines(failures, header="Không thu hồi được:"))
