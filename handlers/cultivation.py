"""Tu tiên: chat và điểm danh được linh thạch, lên cảnh giới, có bảng xếp hạng theo nhóm."""
from __future__ import annotations

import asyncio
from datetime import datetime

from telegram import Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from utils.helpers import VN_TZ, utc_now

GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
CHECKIN_STONES = 50
MESSAGE_STONES = 1
GROUP_ONLY = "Lệnh này chỉ dùng trong nhóm."
REALMS = (
    (0, "Luyện Khí"),
    (100, "Trúc Cơ"),
    (300, "Kim Đan"),
    (600, "Nguyên Anh"),
    (1000, "Hóa Thần"),
    (2000, "Đại Thừa"),
    (5000, "Phi Thăng"),
)


def realm_for(stones: int) -> str:
    name = REALMS[0][1]
    for threshold, label in REALMS:
        if stones >= threshold:
            name = label
    return name


def _today_vn() -> str:
    return datetime.now(VN_TZ).date().isoformat()


def _name(user) -> str:
    return getattr(user, "first_name", None) or getattr(user, "username", None) or str(user.id)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.message, update.effective_chat, update.effective_user
    if not message or not chat or not user or user.is_bot or chat.type not in GROUP_TYPES:
        return
    now = utc_now()
    await context.application.bot_data["db"].cultivation.update_one(
        {"group_id": int(chat.id), "user_id": int(user.id)},
        [{"$set": {
            "linh_thach": {"$max": [{"$add": [{"$ifNull": ["$linh_thach", 0]}, MESSAGE_STONES]}, 0]},
            "first_name": _name(user), "username": getattr(user, "username", None), "updated_at": now,
            "created_at": {"$ifNull": ["$created_at", now]},
        }}],
        upsert=True,
    )


async def checkin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user:
        return
    if chat.type not in GROUP_TYPES:
        await message.reply_text(GROUP_ONLY)
        return
    collection = context.application.bot_data["db"].cultivation
    key = {"group_id": int(chat.id), "user_id": int(user.id)}
    today = _today_vn()
    doc = await collection.find_one(key)
    if doc and doc.get("last_checkin") == today:
        await message.reply_text("Hôm nay bạn đã điểm danh rồi. Mai quay lại nhé!")
        return
    total = max(0, int((doc or {}).get("linh_thach", 0) or 0)) + CHECKIN_STONES
    await collection.update_one(
        key,
        {"$set": {"linh_thach": total, "last_checkin": today, "first_name": _name(user),
                  "username": getattr(user, "username", None), "updated_at": utc_now()},
         "$setOnInsert": {"created_at": utc_now()}},
        upsert=True,
    )
    await message.reply_text(
        f"📿 {_name(user)} điểm danh được +{CHECKIN_STONES} linh thạch. "
        f"Tổng: {total} — {realm_for(total)}."
    )


async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user:
        return
    if chat.type not in GROUP_TYPES:
        await message.reply_text(GROUP_ONLY)
        return
    collection = context.application.bot_data["db"].cultivation
    doc = await collection.find_one({"group_id": int(chat.id), "user_id": int(user.id)})
    if not doc:
        await message.reply_text("Bạn chưa có linh thạch. Gửi /diem_danh để bắt đầu tu tiên!")
        return
    stones = max(0, int(doc.get("linh_thach", 0) or 0))
    if stones != doc.get("linh_thach"):
        await collection.update_one({"group_id": int(chat.id), "user_id": int(user.id)},
                                    {"$set": {"linh_thach": 0, "updated_at": utc_now()}})
    higher, top = await asyncio.gather(
        collection.count_documents({"group_id": int(chat.id), "linh_thach": {"$gt": stones}}),
        collection.find({"group_id": int(chat.id)}).sort("linh_thach", -1).limit(5).to_list(None),
    )
    lines = [f"🧘 {_name(user)} — {realm_for(stones)} — {stones} linh thạch — hạng {higher + 1}",
             "Bảng xếp hạng:"]
    for index, row in enumerate(top, start=1):
        row_stones = max(0, int(row.get('linh_thach', 0) or 0))
        lines.append(f"{index}. {row.get('first_name') or row['user_id']}: "
                     f"{row_stones} ({realm_for(row_stones)})")
    await message.reply_text("\n".join(lines))
