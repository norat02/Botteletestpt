"""Preset nhóm và mẫu tin cho /sendto.

- Preset: danh sách nhóm đặt tên, chọn 1 chạm trong menu chọn nhóm.
- Mẫu tin: một tin trong chat riêng với bot, lưu theo (chat_id, message_id) và gửi lại bằng copyMessage.
  Vì vậy mẫu chỉ dùng được khi tin gốc còn trong chat với bot; xóa tin gốc thì mẫu hết tác dụng.
"""
from __future__ import annotations

import logging

from bson import ObjectId
from bson.errors import InvalidId
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from handlers import private_send as ps
from handlers.private_send import _content_label  # noqa: PLC2701 (dùng chung cách nhận diện nội dung)

logger = logging.getLogger(__name__)

PRESET, TEMPLATE = "preset", "template"
EXPIRED_MENU = "Danh sách đã hết hạn. Gửi lại /sendto để chọn nhóm."
EXPIRED_SESSION = "Phiên gửi đã hết hạn. Gửi lại /sendto để chọn nhóm."
CALLBACK_PATTERN = (
    r"^sendlib_(?:preset_list|preset_back|preset:[0-9a-f]{24}|tpl_list|tpl_back|tpl:[0-9a-f]{24}"
    r"|del:[pt]:[0-9a-f]{24})$"
)


def _object_id(raw: str):
    try:
        return ObjectId(raw)
    except (InvalidId, TypeError):
        return None


def _name_from_args(context: ContextTypes.DEFAULT_TYPE) -> str:
    return " ".join(" ".join(context.args or []).split())[:40]


# ---------------------------------------------------------------------------
# Lệnh lưu
# ---------------------------------------------------------------------------
async def preset_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ps._require_owner_private(update, context):
        return
    message = update.effective_message
    name = _name_from_args(context)
    if not name:
        await message.reply_text(
            "Cú pháp: /preset_save <tên preset>\n"
            "Mở /sendto, chọn các nhóm cần lưu rồi gõ lệnh này (chưa cần bấm xác nhận)."
        )
        return

    group_ids: list[int] = []
    menu = context.user_data.get("sendto_menu")
    if menu and ps.monotonic() <= menu.get("expires_at", 0) and menu.get("selected_ids"):
        group_ids = sorted(int(group_id) for group_id in menu["selected_ids"])
    else:
        session = context.user_data.get("sendto_session")
        if session and ps.monotonic() <= session.get("expires_at", 0):
            group_ids = ps._schedule_group_ids(session)
    if not group_ids:
        await message.reply_text("Chưa có nhóm nào được chọn. Mở /sendto, tick các nhóm rồi gõ lại lệnh.")
        return

    db = context.application.bot_data["db"]
    outcome = await db.save_library_item(
        kind=PRESET, owner_id=ps._owner_id(context), name=name, data={"group_ids": group_ids},
    )
    if outcome == "limit":
        await message.reply_text(
            f"Đã đủ {db.LIBRARY_LIMIT} preset. Xóa bớt trong /sendto_library rồi lưu lại."
        )
        return
    verb = "Đã cập nhật" if outcome == "updated" else "Đã lưu"
    await message.reply_text(f"{verb} preset \"{name}\" ({len(group_ids)} nhóm). Dùng nút Preset nhóm trong /sendto.")


async def template_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ps._require_owner_private(update, context):
        return
    message = update.effective_message
    name = _name_from_args(context)
    source = getattr(message, "reply_to_message", None)
    if not name or source is None:
        await message.reply_text(
            "Cú pháp: /template_save <tên mẫu>, gõ bằng cách TRẢ LỜI (reply) vào tin muốn lưu "
            "(văn bản, ảnh, video hoặc tài liệu do chính bạn gửi cho bot)."
        )
        return
    sender = getattr(source, "from_user", None)
    if sender is None or int(sender.id) != int(ps._owner_id(context)):
        await message.reply_text("Chỉ lưu được tin do chính bạn gửi cho bot.")
        return
    label = _content_label(source)
    if label is None:
        await message.reply_text("Chỉ lưu văn bản, ảnh, video hoặc tài liệu.")
        return
    if getattr(source, "media_group_id", None):
        await message.reply_text("Chưa hỗ trợ lưu album. Hãy lưu từng ảnh hoặc video riêng.")
        return

    db = context.application.bot_data["db"]
    outcome = await db.save_library_item(
        kind=TEMPLATE, owner_id=ps._owner_id(context), name=name,
        data={"source_chat_id": int(source.chat_id), "message_ids": [int(source.message_id)], "label": label},
    )
    if outcome == "limit":
        await message.reply_text(
            f"Đã đủ {db.LIBRARY_LIMIT} mẫu tin. Xóa bớt trong /sendto_library rồi lưu lại."
        )
        return
    verb = "Đã cập nhật" if outcome == "updated" else "Đã lưu"
    await message.reply_text(
        f"{verb} mẫu \"{name}\" ({label}). Đừng xóa tin gốc khỏi chat với bot, "
        "xóa là mẫu không gửi được nữa."
    )


# ---------------------------------------------------------------------------
# Xem / xóa
# ---------------------------------------------------------------------------
async def _render_library(db, owner_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    presets = await db.list_library_items(PRESET, owner_id)
    templates = await db.list_library_items(TEMPLATE, owner_id)
    if not presets and not templates:
        return (
            "Thư viện đang trống.\n"
            "• Preset nhóm: /sendto, tick nhóm rồi /preset_save <tên>\n"
            "• Mẫu tin: reply vào một tin của bạn bằng /template_save <tên>",
            None,
        )
    lines = ["THƯ VIỆN /SENDTO"]
    buttons = []
    if presets:
        lines.append("\nPreset nhóm:")
        for item in presets:
            lines.append(f"• {item['name']} ({len(item.get('group_ids', []))} nhóm)")
            buttons.append([InlineKeyboardButton(
                f"Xóa preset: {item['name'][:30]}", callback_data=f"sendlib_del:p:{item['_id']}",
            )])
    if templates:
        lines.append("\nMẫu tin:")
        for item in templates:
            lines.append(f"• {item['name']} ({item.get('label', 'nội dung')})")
            buttons.append([InlineKeyboardButton(
                f"Xóa mẫu: {item['name'][:30]}", callback_data=f"sendlib_del:t:{item['_id']}",
            )])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def library_view(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ps._require_owner_private(update, context):
        return
    db = context.application.bot_data["db"]
    try:
        text, markup = await _render_library(db, ps._owner_id(context))
    except Exception:
        logger.exception("Không tải được thư viện /sendto")
        await update.effective_message.reply_text("Chưa tải được thư viện. Hãy thử lại sau.")
        return
    await update.effective_message.reply_text(text, reply_markup=markup)


# ---------------------------------------------------------------------------
# Callback
# ---------------------------------------------------------------------------
def _action_text(session: dict) -> str:
    names = ", ".join(str(group.get("group_name") or group["group_id"]) for group in session.get("groups", []))
    return f"Đã chọn {len(session.get('groups', []))} nhóm: {names}\nChọn thao tác gửi nội dung:"


async def library_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not await ps._require_owner_private(update, context):
        await query.answer(ps.DENIED_TEXT, show_alert=True)
        return
    db = context.application.bot_data["db"]
    owner_id = ps._owner_id(context)
    data = query.data or ""
    name = data.removeprefix("sendlib_")

    if name.startswith("del:"):
        _, kind_code, raw_id = name.split(":")
        item_id = _object_id(raw_id)
        deleted = False
        if item_id is not None:
            deleted = await db.delete_library_item(PRESET if kind_code == "p" else TEMPLATE, owner_id, item_id)
        text, markup = await _render_library(db, owner_id)
        await query.answer("Đã xóa." if deleted else "Mục này không còn tồn tại.")
        await query.edit_message_text(text, reply_markup=markup)
        return

    if name in {"preset_list", "preset_back"} or name.startswith("preset:"):
        await _preset_callback(query, context, db, owner_id, name)
        return
    await _template_callback(query, context, db, owner_id, name)


async def _preset_callback(query, context, db, owner_id: int, name: str) -> None:
    menu = context.user_data.get("sendto_menu")
    if not menu or ps.monotonic() > menu.get("expires_at", 0):
        context.user_data.pop("sendto_menu", None)
        await query.answer()
        await query.edit_message_text(EXPIRED_MENU)
        return
    selected = {int(group_id) for group_id in menu.get("selected_ids", set())}

    if name == "preset_back":
        await query.answer()
        await query.edit_message_text(ps.MENU_TEXT, reply_markup=ps._keyboard(menu["groups"], 0, selected))
        return

    if name == "preset_list":
        items = await db.list_library_items(PRESET, owner_id)
        if not items:
            await query.answer(
                "Chưa có preset. Chọn nhóm rồi gõ /preset_save <tên> để lưu.", show_alert=True,
            )
            return
        rows = [[InlineKeyboardButton(
            f"{item['name'][:30]} ({len(item.get('group_ids', []))} nhóm)",
            callback_data=f"sendlib_preset:{item['_id']}",
        )] for item in items]
        rows.append([InlineKeyboardButton("‹ Quay lại", callback_data="sendlib_preset_back")])
        await query.answer()
        await query.edit_message_text(
            "Chọn preset để tick nhanh các nhóm (thay thế lựa chọn hiện tại):",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    item_id = _object_id(name.split(":", 1)[1])
    item = await db.get_library_item(PRESET, owner_id, item_id) if item_id is not None else None
    if not item:
        await query.answer("Preset không còn tồn tại.", show_alert=True)
        return
    available = {int(group["group_id"]) for group in menu["groups"]}
    wanted = {int(group_id) for group_id in item.get("group_ids", [])}
    applied = wanted & available
    menu["selected_ids"] = applied
    note = f"\nĐã chọn preset \"{item['name']}\": {len(applied)} nhóm."
    if wanted - available:
        note += f" {len(wanted - available)} nhóm không còn khả dụng nên bị bỏ qua."
    await query.answer()
    await query.edit_message_text(
        ps.MENU_TEXT + note, reply_markup=ps._keyboard(menu["groups"], 0, applied),
    )


async def _template_callback(query, context, db, owner_id: int, name: str) -> None:
    session = context.user_data.get("sendto_session")
    if not session or ps.monotonic() > session.get("expires_at", 0):
        await query.answer()
        await query.edit_message_text(EXPIRED_SESSION)
        return

    if name == "tpl_back":
        await query.answer()
        await query.edit_message_text(_action_text(session), reply_markup=ps._send_action_keyboard(session))
        return

    if name == "tpl_list":
        items = await db.list_library_items(TEMPLATE, owner_id)
        if not items:
            await query.answer(
                "Chưa có mẫu tin. Reply vào một tin của bạn bằng /template_save <tên>.", show_alert=True,
            )
            return
        rows = [[InlineKeyboardButton(
            f"{item['name'][:30]} ({item.get('label', 'nội dung')})",
            callback_data=f"sendlib_tpl:{item['_id']}",
        )] for item in items]
        rows.append([InlineKeyboardButton("‹ Quay lại", callback_data="sendlib_tpl_back")])
        draft = context.user_data.get("sendto_schedule_draft")
        hint = "Chọn mẫu tin để hẹn giờ theo lịch đã đặt:" if draft else "Chọn mẫu tin để GỬI NGAY tới các nhóm đã chọn:"
        await query.answer()
        await query.edit_message_text(hint, reply_markup=InlineKeyboardMarkup(rows))
        return

    item_id = _object_id(name.split(":", 1)[1])
    item = await db.get_library_item(TEMPLATE, owner_id, item_id) if item_id is not None else None
    if not item:
        await query.answer("Mẫu tin không còn tồn tại.", show_alert=True)
        return
    await query.answer()
    # Gỡ nút trước khi gửi để bấm đúp không gửi hai lần.
    await query.edit_message_text(f"Đang dùng mẫu \"{item['name']}\"...")
    await ps._deliver_content(
        context, session, query.message, [int(m) for m in item["message_ids"]],
        source_chat_id=int(item["source_chat_id"]),
    )
