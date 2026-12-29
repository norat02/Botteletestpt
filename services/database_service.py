from __future__ import annotations

import asyncio
import copy
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from pymongo import ASCENDING, DESCENDING, ReturnDocument, UpdateOne

from services.field_crypto import ENCRYPTED_FIELDS, FieldCrypto, is_encrypted
from utils.helpers import utc_now


USERNAME_COLLATION = {"locale": "en", "strength": 2}

# Trạng thái của lượt xác minh cũ phải xóa hẳn khi thành viên tham gia lại.
_EPISODE_RESET_UNSET = (
    "kick_phase", "processed_at", "retry_at", "lease_until", "claimed_by", "last_error",
    "reminder_status", "reminder_claimed_by", "reminder_lease_until", "reminder_error",
    "reminder_10m_status", "verification_message_id", "prompt_message_id",
)
_SCREEN_FIELDS = ("raid_id", "security_restricted", "suspicion")


def _encrypt_doc(name: str, doc: dict[str, Any], crypto: FieldCrypto) -> dict[str, Any]:
    if not doc:
        return doc
    result = {**doc}
    raw_username = doc.get("username")
    raw_name = doc.get("name")
    for field, kind in ENCRYPTED_FIELDS[name].items():
        if "[]." in field:
            list_field, sub = field.split("[].", 1)
            items = result.get(list_field)
            if isinstance(items, list):
                result[list_field] = [
                    {**item, sub: crypto.encrypt(name, field, kind, item.get(sub))}
                    if isinstance(item, dict) and sub in item else item
                    for item in items
                ]
        elif field in result:
            result[field] = crypto.encrypt(name, field, kind, result[field])
    if name == "users" and "username" in result and not is_encrypted(raw_username):
        result["username_hash"] = crypto.username_hash(raw_username)
    if name == "send_library" and isinstance(raw_name, str) and not is_encrypted(raw_name):
        result["name_key"] = crypto.library_name_key(raw_name)
    return result


def _decrypt_doc(name: str, doc: dict[str, Any], crypto: FieldCrypto) -> dict[str, Any]:
    if not doc:
        return doc
    result = {**doc}
    changed = False
    for field, kind in ENCRYPTED_FIELDS[name].items():
        if "[]." in field:
            list_field, sub = field.split("[].", 1)
            items = result.get(list_field)
            if isinstance(items, list):
                new_items = [
                    {**item, sub: crypto.decrypt(name, field, kind, item.get(sub))}
                    if isinstance(item, dict) and sub in item else item
                    for item in items
                ]
                if new_items != items:
                    result[list_field] = new_items
                    changed = True
        elif field in result:
            decrypted = crypto.decrypt(name, field, kind, result[field])
            if decrypted != result[field]:
                result[field] = decrypted
                changed = True
    return result if changed else doc


def _encrypt_update(name: str, update: Any, crypto: FieldCrypto) -> Any:
    if isinstance(update, list):  # aggregation pipeline
        return [
            {**stage, "$set": _encrypt_doc(name, stage["$set"], crypto)}
            if isinstance(stage, dict) and isinstance(stage.get("$set"), dict) else stage
            for stage in update
        ]
    update = copy.deepcopy(update)
    for op in ("$set", "$setOnInsert"):
        values = update.get(op)
        if isinstance(values, dict):
            encrypted = _encrypt_doc(name, values, crypto)
            values.update(encrypted)
    push = update.get("$push")
    if isinstance(push, dict):
        for field, kind in ENCRYPTED_FIELDS[name].items():
            if "[]." not in field:
                continue
            list_field, sub = field.split("[].", 1)
            item = push.get(list_field)
            if isinstance(item, dict) and sub in item:
                push[list_field] = {**item, sub: crypto.encrypt(name, field, kind, item[sub])}
    return update


class _DecryptingCursor:
    def __init__(self, cursor, name: str, crypto: FieldCrypto) -> None:
        self._cursor, self._name, self._crypto = cursor, name, crypto

    def __getattr__(self, item):
        return getattr(self._cursor, item)

    def sort(self, *args, **kwargs):
        self._cursor.sort(*args, **kwargs)
        return self

    def limit(self, *args, **kwargs):
        self._cursor.limit(*args, **kwargs)
        return self

    def collation(self, *args, **kwargs):
        self._cursor.collation(*args, **kwargs)
        return self

    async def to_list(self, length=None):
        rows = await self._cursor.to_list(length)
        return [_decrypt_doc(self._name, row, self._crypto) for row in rows]


class _EncryptedCollection:
    """Bọc collection MongoDB: mã hóa khi ghi, giải mã khi đọc."""

    def __init__(self, collection, name: str, crypto: FieldCrypto) -> None:
        self._col, self._name, self._crypto = collection, name, crypto

    def __getattr__(self, item):
        return getattr(self._col, item)

    async def insert_one(self, document, *args, **kwargs):
        return await self._col.insert_one(_encrypt_doc(self._name, document, self._crypto), *args, **kwargs)

    async def update_one(self, filt, update, *args, **kwargs):
        return await self._col.update_one(filt, _encrypt_update(self._name, update, self._crypto), *args, **kwargs)

    async def update_many(self, filt, update, *args, **kwargs):
        return await self._col.update_many(filt, _encrypt_update(self._name, update, self._crypto), *args, **kwargs)

    async def find_one_and_update(self, filt, update, *args, **kwargs):
        row = await self._col.find_one_and_update(filt, _encrypt_update(self._name, update, self._crypto), *args, **kwargs)
        return _decrypt_doc(self._name, row, self._crypto) if row else row

    async def find_one_and_delete(self, *args, **kwargs):
        row = await self._col.find_one_and_delete(*args, **kwargs)
        return _decrypt_doc(self._name, row, self._crypto) if row else row

    async def find_one(self, *args, **kwargs):
        row = await self._col.find_one(*args, **kwargs)
        return _decrypt_doc(self._name, row, self._crypto) if row else row

    def find(self, *args, **kwargs):
        return _DecryptingCursor(self._col.find(*args, **kwargs), self._name, self._crypto)

    async def aggregate(self, *args, **kwargs):
        cursor = await self._col.aggregate(*args, **kwargs)
        return _DecryptingCursor(cursor, self._name, self._crypto)

    async def bulk_write(self, operations, *args, **kwargs):
        converted = [
            UpdateOne(op._filter, _encrypt_update(self._name, op._doc, self._crypto), upsert=op._upsert)
            for op in operations
        ]
        return await self._col.bulk_write(converted, *args, **kwargs)


class DatabaseService:
    """Group-scoped MongoDB operations used by handlers and the scheduler."""

    def __init__(self, database: Any, encryption_key: str | None = None) -> None:
        self.db = database
        self._crypto = FieldCrypto(encryption_key)
        names = ("users", "groups", "verification", "warnings", "whitelist", "moderation_logs",
                 "kickban_history", "group_settings", "kick_recovery", "verification_preferences",
                 "send_schedules", "send_dispatches", "send_library", "report_settings", "member_reports",
                 "global_bans", "raid_state", "spam_strikes", "rules_pending", "cultivation", "bot_config")
        self._raw: dict[str, Any] = {}
        for name in names:
            collection = database[name]
            self._raw[name] = collection
            attr = "logs" if name == "moderation_logs" else name
            setattr(self, attr, _EncryptedCollection(collection, name, self._crypto)
                    if name in ENCRYPTED_FIELDS else collection)

    async def ensure_indexes(self) -> None:
        await self.users.create_index([("user_id", ASCENDING)], unique=True)
        await self.users.create_index([("group_ids", ASCENDING)])
        await self.users.create_index([("username_hash", ASCENDING)])
        await self.logs.create_index([("action", ASCENDING), ("timestamp", ASCENDING)])
        await self.kickban_history.create_index([("action", ASCENDING), ("timestamp", ASCENDING)])
        await self.verification.create_index([("group_id", ASCENDING), ("raid_id", ASCENDING)],
                                             partialFilterExpression={"raid_id": {"$exists": True}})
        await self.groups.create_index([("group_id", ASCENDING)], unique=True)
        await self.verification.create_index([("user_id", ASCENDING), ("group_id", ASCENDING)], unique=True)
        await self.verification.create_index([("verification_status", ASCENDING), ("deadline", ASCENDING), ("kick_status", ASCENDING)])
        await self.verification.create_index([("verification_status", ASCENDING), ("reminder_at", ASCENDING), ("kick_status", ASCENDING)])
        await self.warnings.create_index([("user_id", ASCENDING), ("group_id", ASCENDING)], unique=True)
        await self.whitelist.create_index([("group_id", ASCENDING), ("user_id", ASCENDING)], unique=True)
        await self.logs.create_index([("group_id", ASCENDING), ("timestamp", DESCENDING)])
        await self.logs.create_index([("event_id", ASCENDING)], unique=True,
                                     partialFilterExpression={"event_id": {"$exists": True}})
        await self.kickban_history.create_index([("event_id", ASCENDING)], unique=True)
        await self.kickban_history.create_index([("group_id", ASCENDING), ("timestamp", DESCENDING)])
        await self.kickban_history.create_index(
            [("cleanup_status", ASCENDING), ("cleanup_ready", ASCENDING), ("cleanup_lease_until", ASCENDING)]
        )
        await self.group_settings.create_index([("group_id", ASCENDING)], unique=True)
        await self.kick_recovery.create_index([("request_id", ASCENDING)], unique=True)
        await self.kick_recovery.create_index([("status", ASCENDING), ("retry_at", ASCENDING),
                                               ("lease_until", ASCENDING)])
        await self.verification_preferences.create_index(
            [("group_id", ASCENDING), ("user_id", ASCENDING)], unique=True
        )
        await self.send_schedules.create_index(
            [("status", ASCENDING), ("run_at", ASCENDING), ("lease_until", ASCENDING)]
        )
        await self.send_schedules.create_index([("owner_id", ASCENDING), ("created_at", DESCENDING)])
        await self.send_dispatches.create_index([("owner_id", ASCENDING), ("created_at", DESCENDING)])
        await self.send_library.create_index(
            [("owner_id", ASCENDING), ("kind", ASCENDING), ("name_key", ASCENDING)], unique=True
        )
        await self.member_reports.create_index(
            [("group_id", ASCENDING), ("reporter_id", ASCENDING), ("target_message_id", ASCENDING)], unique=True
        )
        await self.member_reports.create_index([("status", ASCENDING), ("created_at", DESCENDING)])
        await self.member_reports.create_index([("group_id", ASCENDING), ("target_id", ASCENDING)])
        # Tố cáo chỉ cần giữ để xử lý và đối chiếu, tự xóa sau 60 ngày.
        await self.member_reports.create_index([("created_at", ASCENDING)], expireAfterSeconds=60 * 86400)
        await self.global_bans.create_index([("user_id", ASCENDING)], unique=True)
        await self.raid_state.create_index([("group_id", ASCENDING)], unique=True)
        await self.spam_strikes.create_index([("user_id", ASCENDING)], unique=True)
        await self.rules_pending.create_index([("group_id", ASCENDING), ("user_id", ASCENDING)], unique=True)
        await self.rules_pending.create_index([("deadline", ASCENDING)])
        await self.cultivation.create_index([("group_id", ASCENDING), ("user_id", ASCENDING)], unique=True)
        await self.cultivation.create_index([("group_id", ASCENDING), ("linh_thach", DESCENDING)])
        await self.raid_state.create_index([("active", ASCENDING), ("until", ASCENDING)])
        await self.report_settings.create_index([("owner_id", ASCENDING)], unique=True)
        await self.report_settings.create_index([("mode", ASCENDING), ("next_run_at", ASCENDING)])
        # Lịch sử gửi chỉ phục vụ thu hồi, tự xóa sau 14 ngày.
        await self.send_dispatches.create_index([("created_at", ASCENDING)], expireAfterSeconds=14 * 86400)

    async def ping(self) -> bool:
        await self.db.command("ping")
        return True

    async def encrypt_existing_data(self, dry_run: bool = False) -> dict[str, int]:
        """Mã hóa dữ liệu cũ; chạy lại nhiều lần không mã hóa chồng."""
        stats: dict[str, int] = {}
        for name in ENCRYPTED_FIELDS:
            raw = self._raw[name]
            changed = 0
            docs = await raw.find({}).to_list(None)
            for doc in docs:
                plain = _decrypt_doc(name, doc, self._crypto)
                new_doc = _encrypt_doc(name, doc, self._crypto)
                if name == "users":
                    new_doc["username_hash"] = self._crypto.username_hash(plain.get("username"))
                if name == "send_library":
                    new_doc["name_key"] = self._crypto.library_name_key(plain.get("name") or "")
                diff = {key: value for key, value in new_doc.items()
                        if key != "_id" and doc.get(key) != value}
                if not diff:
                    continue
                changed += 1
                if not dry_run:
                    await raw.update_one({"_id": doc["_id"]}, {"$set": diff})
            stats[name] = changed
        return stats

    async def save_user(self, user: Any) -> None:
        now = utc_now()
        await self.users.update_one(
            {"user_id": int(user.id)},
            {"$set": {"username": getattr(user, "username", None),
                      "first_name": getattr(user, "first_name", ""),
                      "updated_at": now},
             "$setOnInsert": {"created_at": now}},
            upsert=True,
        )

    async def find_user_id_by_username(self, username: str) -> int | None:
        """Tìm user_id theo @username (không phân biệt hoa thường), ưu tiên bản ghi mới cập nhật nhất."""
        name = username.lstrip("@").strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name):
            return None
        cursor = self.users.find(
            {"username_hash": self._crypto.username_hash(name)}, {"user_id": 1}
        ).sort("updated_at", DESCENDING).limit(1)
        rows = await cursor.to_list(length=1)
        if not rows:
            # Dữ liệu cũ chưa migrate: vẫn tìm theo username chữ rõ như trước.
            # collation strength 2 = không phân biệt hoa thường mà vẫn dùng được index.
            cursor = self.users.find({"username": name}, {"user_id": 1}).collation(
                USERNAME_COLLATION).sort("updated_at", DESCENDING).limit(1)
            rows = await cursor.to_list(length=1)
        return int(rows[0]["user_id"]) if rows else None

    async def add_members(self, group_id: int, users: list[Any]) -> int:
        """Gắn group_id vào từng người; ai đã có nhóm này thì không ghi gì. Trả về số người mới của nhóm."""
        now = utc_now()
        operations = [UpdateOne(
            {"user_id": int(user.id)},
            {"$setOnInsert": {"username": getattr(user, "username", None),
                              "first_name": getattr(user, "first_name", "") or "",
                              "created_at": now, "updated_at": now},
             "$addToSet": {"group_ids": int(group_id)}},
            upsert=True,
        ) for user in users]
        added = 0
        for start in range(0, len(operations), 1000):
            result = await self.users.bulk_write(operations[start:start + 1000], ordered=False)
            added += result.upserted_count + result.modified_count
        return added

    async def count_members(self, group_id: int) -> int:
        return await self.users.count_documents({"group_ids": int(group_id)})

    async def save_group(self, chat: Any, owner_id: int | None = None) -> None:
        now = utc_now()
        await self.groups.update_one(
            {"group_id": int(chat.id)},
            {"$set": {"group_name": getattr(chat, "title", ""), "updated_at": now},
             "$setOnInsert": {"owner_id": owner_id, "created_at": now}},
            upsert=True,
        )

    async def list_groups(self, limit: int = 1000) -> list[dict[str, Any]]:
        cursor = self.groups.find({}, {"group_id": 1, "group_name": 1}).limit(limit)
        rows = await cursor.to_list(length=limit)
        rows.sort(key=lambda row: str(row.get("group_name") or ""))
        return rows

    async def get_group(self, group_id: int) -> dict[str, Any] | None:
        return await self.groups.find_one(
            {"group_id": int(group_id)}, {"group_id": 1, "group_name": 1}
        )

    async def create_send_schedule(
        self, *, owner_id: int, source_chat_id: int, message_ids: list[int],
        group_ids: list[int], run_at: datetime, pin: bool = False, silent: bool = False,
        repeat: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        document = {
            "owner_id": int(owner_id), "source_chat_id": int(source_chat_id),
            "message_ids": [int(message_id) for message_id in message_ids],
            "group_ids": [int(group_id) for group_id in group_ids],
            "run_at": run_at.astimezone(timezone.utc), "status": "pending",
            "pin": bool(pin), "silent": bool(silent), "repeat": repeat, "run_count": 0,
            "attempts": 0, "created_at": now, "updated_at": now,
        }
        result = await self.send_schedules.insert_one(document)
        document["_id"] = result.inserted_id
        return document

    async def claim_due_send_schedule(
        self, worker_id: str, lease_seconds: int = 300
    ) -> dict[str, Any] | None:
        now = utc_now()
        return await self.send_schedules.find_one_and_update(
            {"status": "pending", "run_at": {"$lte": now}},
            {"$set": {"status": "processing", "claimed_by": worker_id,
                      "lease_until": now + timedelta(seconds=lease_seconds), "updated_at": now},
             "$inc": {"attempts": 1}},
            sort=[("run_at", ASCENDING)], return_document=ReturnDocument.AFTER,
        )

    async def mark_stale_send_schedules_uncertain(self) -> int:
        """Close abandoned leases without replaying a possibly delivered message."""
        result = await self.send_schedules.update_many(
            # Lịch lặp được xử lý riêng (rearm) để một lần lỗi không giết cả chuỗi.
            {"status": "processing", "lease_until": {"$lte": utc_now()}, "repeat": None},
            {"$set": {
                "status": "uncertain", "last_error": "worker lease expired; delivery result unknown",
                "updated_at": utc_now(),
            }, "$unset": {"lease_until": "", "claimed_by": ""}},
        )
        return int(result.modified_count)

    async def finish_send_schedule(self, schedule_id: Any, worker_id: str, status: str, error: str | None = None) -> bool:
        fields: dict[str, Any] = {"status": status, "updated_at": utc_now()}
        if error:
            fields["last_error"] = str(error)[:500]
        result = await self.send_schedules.update_one(
            {"_id": schedule_id, "status": "processing", "claimed_by": worker_id},
            {"$set": fields, "$unset": {"lease_until": "", "claimed_by": ""}},
        )
        return result.modified_count == 1

    async def list_send_schedules(self, owner_id: int, limit: int = 20) -> list[dict[str, Any]]:
        cursor = self.send_schedules.find(
            {"owner_id": int(owner_id)},
            {"message_ids": 1, "group_ids": 1, "run_at": 1, "status": 1, "last_error": 1,
             "pin": 1, "silent": 1, "repeat": 1, "run_count": 1},
        ).sort("created_at", DESCENDING).limit(limit)
        return await cursor.to_list(length=limit)

    async def reschedule_send_schedule(
        self, schedule_id: Any, worker_id: str, next_run_at: datetime, last_status: str,
        error: str | None = None,
    ) -> bool:
        """Kết thúc một lượt chạy của lịch lặp và đặt lại về pending cho mốc kế tiếp."""
        now = utc_now()
        fields: dict[str, Any] = {
            "status": "pending", "run_at": next_run_at.astimezone(timezone.utc),
            "last_status": last_status, "last_run_at": now, "attempts": 0, "updated_at": now,
        }
        if error:
            fields["last_error"] = str(error)[:500]
        result = await self.send_schedules.update_one(
            {"_id": schedule_id, "status": "processing", "claimed_by": worker_id},
            {"$set": fields, "$inc": {"run_count": 1}, "$unset": {"lease_until": "", "claimed_by": ""}},
        )
        return result.modified_count == 1

    async def list_stale_recurring_send_schedules(self) -> list[dict[str, Any]]:
        cursor = self.send_schedules.find(
            {"status": "processing", "lease_until": {"$lte": utc_now()}, "repeat": {"$ne": None}},
            {"run_at": 1, "repeat": 1},
        ).limit(50)
        return await cursor.to_list(length=50)

    async def rearm_stale_send_schedule(self, schedule_id: Any, next_run_at: datetime) -> bool:
        now = utc_now()
        result = await self.send_schedules.update_one(
            {"_id": schedule_id, "status": "processing", "lease_until": {"$lte": now}},
            {"$set": {"status": "pending", "run_at": next_run_at.astimezone(timezone.utc),
                      "last_status": "uncertain", "attempts": 0, "updated_at": now},
             "$unset": {"lease_until": "", "claimed_by": ""}},
        )
        return result.modified_count == 1

    async def cancel_send_schedule(self, owner_id: int, schedule_id: Any) -> bool:
        """Hủy lịch còn đang chờ. Lịch đã được worker nhận (processing) thì không hủy được."""
        record = await self.send_schedules.find_one_and_update(
            {"_id": schedule_id, "owner_id": int(owner_id), "status": "pending"},
            {"$set": {"status": "cancelled", "updated_at": utc_now()}},
            return_document=ReturnDocument.AFTER,
        )
        return record is not None

    # ---- lịch sử các lượt gửi, dùng để thu hồi ----
    async def create_send_dispatch(
        self, *, owner_id: int, items: list[dict[str, Any]], source: str,
    ) -> Any:
        """items: [{group_id, group_name, message_ids, pinned}]. Trả về _id của lượt gửi."""
        now = utc_now()
        result = await self.send_dispatches.insert_one({
            "owner_id": int(owner_id), "source": source, "status": "sent",
            "items": [{**item, "recalled": False} for item in items],
            "created_at": now, "updated_at": now,
        })
        return result.inserted_id

    async def get_send_dispatch(self, owner_id: int, dispatch_id: Any) -> dict[str, Any] | None:
        return await self.send_dispatches.find_one({"_id": dispatch_id, "owner_id": int(owner_id)})

    async def list_send_dispatches(self, owner_id: int, limit: int = 5) -> list[dict[str, Any]]:
        cursor = self.send_dispatches.find(
            {"owner_id": int(owner_id)}, {"items": 1, "status": 1, "source": 1, "created_at": 1},
        ).sort("created_at", DESCENDING).limit(limit)
        return await cursor.to_list(length=limit)

    async def claim_dispatch_recall(self, owner_id: int, dispatch_id: Any) -> dict[str, Any] | None:
        """Chuyển sent/recall_partial sang recalling để hai lần bấm không xóa trùng nhau."""
        return await self.send_dispatches.find_one_and_update(
            {"_id": dispatch_id, "owner_id": int(owner_id),
             "status": {"$in": ["sent", "recall_partial"]}},
            {"$set": {"status": "recalling", "updated_at": utc_now()}},
            return_document=ReturnDocument.AFTER,
        )

    async def finish_dispatch_recall(self, dispatch_id: Any, recalled_group_ids: list[int]) -> str:
        """Đánh dấu các nhóm đã thu hồi xong; trả về trạng thái mới của lượt gửi."""
        record = await self.send_dispatches.find_one({"_id": dispatch_id}) or {}
        done = {int(group_id) for group_id in recalled_group_ids}
        items = [{**item, "recalled": bool(item.get("recalled")) or int(item["group_id"]) in done}
                 for item in record.get("items", [])]
        status = "recalled" if items and all(item["recalled"] for item in items) else "recall_partial"
        await self.send_dispatches.update_one(
            {"_id": dispatch_id},
            {"$set": {"items": items, "status": status, "updated_at": utc_now()}},
        )
        return status

    async def get_verification_record(self, group_id: int, user_id: int) -> dict[str, Any] | None:
        return await self.verification.find_one(
            {"group_id": int(group_id), "user_id": int(user_id)}
        )

    async def get_verification_reminder_minutes(self, group_id: int, user_id: int) -> int:
        preference = await self.verification_preferences.find_one(
            {"group_id": int(group_id), "user_id": int(user_id)}, {"reminder_minutes": 1}
        )
        try:
            minutes = int((preference or {}).get("reminder_minutes", 10))
        except (TypeError, ValueError):
            return 10
        return minutes if 1 <= minutes <= 60 else 10

    async def set_verification_reminder_minutes(
        self, group_id: int, user_id: int, minutes: int
    ) -> int:
        minutes = int(minutes)
        if not 1 <= minutes <= 60:
            raise ValueError("Thời gian cảnh báo phải từ 1 đến 60 phút.")
        group_id, user_id = int(group_id), int(user_id)
        old_minutes = await self.get_verification_reminder_minutes(group_id, user_id)
        now = utc_now()
        await self.verification_preferences.update_one(
            {"group_id": group_id, "user_id": user_id},
            {"$set": {"reminder_minutes": minutes, "updated_at": now},
             "$setOnInsert": {"group_id": group_id, "user_id": user_id}},
            upsert=True,
        )
        active = await self.verification.find_one(
            {"group_id": group_id, "user_id": user_id, "verification_status": "pending",
             "deadline": {"$gt": now}},
            {"deadline": 1},
        )
        if active:
            deadline = active["deadline"]
            deadline = deadline.astimezone(timezone.utc) if deadline.tzinfo else deadline.replace(tzinfo=timezone.utc)
            update = {"$set": {"reminder_minutes": minutes,
                                "reminder_at": deadline - timedelta(minutes=minutes),
                                "updated_at": now}}
            if old_minutes != minutes:
                update["$unset"] = {
                    "reminder_status": "", "reminder_claimed_by": "",
                    "reminder_lease_until": "", "reminder_error": "",
                    "reminder_10m_status": "",
                }
            await self.verification.update_one(
                {"group_id": group_id, "user_id": user_id, "verification_status": "pending",
                 "deadline": active["deadline"]},
                update,
            )
        return minutes

    async def get_settings(self, group_id: int, defaults: dict[str, Any]) -> dict[str, Any]:
        group_id = int(group_id)
        # Hot path: nhóm đã có settings thì chỉ cần 1 query (trước đây luôn upsert + find).
        record = await self.group_settings.find_one({"group_id": group_id})
        if record is None:
            await self.group_settings.update_one(
                {"group_id": group_id},
                {"$setOnInsert": {"group_id": group_id, **defaults}},
                upsert=True,
            )
            record = await self.group_settings.find_one({"group_id": group_id}) or {}
        return {**defaults, **record}

    async def update_settings(self, group_id: int, values: dict[str, Any]) -> None:
        await self.group_settings.update_one(
            {"group_id": int(group_id)},
            {"$set": {**values, "updated_at": utc_now()}, "$setOnInsert": {"group_id": int(group_id)}},
            upsert=True,
        )

    async def change_moderator(self, group_id: int, user_id: int, *, add: bool) -> None:
        """Atomically add/remove one moderator ID without a read-modify-write race."""
        group_id, user_id = int(group_id), int(user_id)
        update: dict[str, Any] = {
            "$set": {"updated_at": utc_now()},
            "$setOnInsert": {"group_id": group_id},
        }
        if add:
            update["$addToSet"] = {"moderators": user_id}
        else:
            update["$pull"] = {"moderators": {"$in": [user_id, str(user_id)]}}
        await self.group_settings.update_one(
            {"group_id": group_id}, update, upsert=True
        )

    async def set_verification_enabled(self, group_id: int, enabled: bool) -> None:
        await self.update_settings(group_id, {"verification_enabled": bool(enabled)})
        if enabled:
            await self.verification.update_many(
                {"group_id": int(group_id), "verification_status": "pending", "kick_status": "disabled"},
                {"$set": {"kick_status": "pending", "updated_at": utc_now()},
                 "$unset": {"processed_at": "", "last_error": ""}},
            )
        else:
            await self.verification.update_many(
                {"group_id": int(group_id), "verification_status": "pending",
                 "kick_status": {"$nin": ["executing", "completed"]}},
                {"$set": {"kick_status": "disabled", "updated_at": utc_now()},
                 "$unset": {"lease_until": "", "claimed_by": ""}},
            )

    async def add_member_for_verification(
        self, *, user: Any, chat: Any, owner_id: int | None, hours: float,
        join_message_id: int | None = None, joined_at: datetime | None = None,
        extra: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a join episode once; duplicate delivery of the same join is harmless."""
        now = utc_now()
        joined_at = joined_at or now
        joined_at = joined_at.astimezone(timezone.utc) if joined_at.tzinfo else joined_at.replace(tzinfo=timezone.utc)
        _, _, reminder_minutes, existing = await asyncio.gather(
            self.save_user(user),
            self.save_group(chat, owner_id),
            self.get_verification_reminder_minutes(int(chat.id), int(user.id)),
            self.verification.find_one({"user_id": int(user.id), "group_id": int(chat.id)}),
        )
        deadline = joined_at + timedelta(hours=hours)
        if existing:
            if join_message_id is not None and existing.get("join_message_id") == int(join_message_id):
                return existing, existing.get("verification_prompt_status") == "pending"
            # A repeated update for a pending member must never move the deadline.
            if existing.get("verification_status") == "pending" and existing.get("kick_status") not in {"completed", "exempt", "skipped_left", "protected_admin"}:
                stored_id = existing.get("join_message_id")
                if join_message_id is None or stored_id is None:
                    # Cùng một lần vào nhóm được báo qua hai đường (tin dịch vụ và chat_member):
                    # chỉ ghi nhận id tin dịch vụ, không nhắc lại.
                    if join_message_id is not None and stored_id is None:
                        await self.verification.update_one(
                            {"user_id": int(user.id), "group_id": int(chat.id)},
                            {"$set": {"join_message_id": int(join_message_id), "updated_at": now}},
                        )
                    return existing, False
                # Vào nhóm lần nữa (tin dịch vụ khác) khi vẫn đang chờ: nhắc lại hướng dẫn, KHÔNG dời hạn.
                await self.verification.update_one(
                    {"user_id": int(user.id), "group_id": int(chat.id)},
                    {"$set": {"join_message_id": int(join_message_id),
                              "verification_prompt_status": "pending", "updated_at": now}},
                )
                refreshed = await self.verification.find_one({"user_id": int(user.id), "group_id": int(chat.id)})
                return refreshed or existing, True
            # A new actual join after a terminal episode starts a fresh verification window.
            if existing.get("verification_status") == "verified" or existing.get("kick_status") in {"completed", "exempt", "skipped_left", "protected_admin"}:
                extra_values = extra or {}
                unset = {key: "" for key in _EPISODE_RESET_UNSET}
                unset.update({key: "" for key in _SCREEN_FIELDS if key not in extra_values})
                await self.verification.update_one(
                    {"user_id": int(user.id), "group_id": int(chat.id)},
                    {"$set": {"username": getattr(user, "username", None), "joined_at": joined_at,
                              "join_message_id": join_message_id,
                              "deadline": deadline, "reminder_at": deadline - timedelta(minutes=reminder_minutes),
                              "reminder_minutes": reminder_minutes, "group_name": getattr(chat, "title", ""),
                              "verification_status": "pending",
                              "verification_type": None, "verified_at": None, "kick_status": "pending",
                              "verification_prompt_status": "pending",
                              "attempts": 0, "reminder_attempts": 0,
                              "updated_at": now, **extra_values},
                     "$unset": unset},
                )
                refreshed = await self.verification.find_one({"user_id": int(user.id), "group_id": int(chat.id)})
                return refreshed or {}, True
        document = {
            "user_id": int(user.id), "group_id": int(chat.id),
            "username": getattr(user, "username", None),
            "join_message_id": join_message_id,
            "joined_at": joined_at, "deadline": deadline,
            "reminder_at": deadline - timedelta(minutes=reminder_minutes),
            "reminder_minutes": reminder_minutes, "group_name": getattr(chat, "title", ""),
            "verification_status": "pending", "verification_type": None,
            "verified_at": None, "kick_status": "pending", "processed_at": None,
            "verification_prompt_status": "pending",
            "created_at": now, "updated_at": now, **(extra or {}),
        }
        try:
            await self.verification.insert_one(document)
            return document, True
        except Exception as exc:
            # Concurrent delivery can race on the unique user/group index.
            if exc.__class__.__name__ != "DuplicateKeyError":
                raise
            current = await self.verification.find_one({"user_id": int(user.id), "group_id": int(chat.id)})
            if current:
                return current, False
            raise

    async def set_verification_group_prompt(
        self, group_id: int, user_id: int, join_message_id: int | None, message_id: int
    ) -> None:
        """Lưu id tin nhắc ngắn trong nhóm (kèm nút mở lại yêu cầu xác minh)."""
        await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id),
             "join_message_id": int(join_message_id) if join_message_id is not None else None,
             "verification_status": "pending"},
            {"$set": {"prompt_message_id": int(message_id), "updated_at": utc_now()}},
        )

    async def set_verification_prompt_status(
        self, group_id: int, user_id: int, join_message_id: int | None, status: str
    ) -> None:
        if status not in {"sent", "uncertain"}:
            raise ValueError("Prompt status phải là sent hoặc uncertain.")
        await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id),
             "join_message_id": int(join_message_id) if join_message_id is not None else None,
             "verification_prompt_status": "pending"},
            {"$set": {"verification_prompt_status": status, "updated_at": utc_now()}},
        )

    async def verify_member(
        self, group_id: int, user_id: int, media_type: str, sent_at: datetime,
        message_id: int | None = None,
    ) -> bool:
        sent_at = sent_at.astimezone(timezone.utc) if sent_at.tzinfo else sent_at.replace(tzinfo=timezone.utc)
        result = await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id), "verification_status": "pending",
             "kick_status": {"$nin": ["executing", "completed", "exempt", "skipped_left", "protected_admin", "disabled"]},
             "joined_at": {"$lte": sent_at}, "deadline": {"$gte": sent_at}},
            {"$set": {"verification_status": "verified", "verification_type": media_type,
                      "verified_at": sent_at, "verification_message_id": message_id,
                      "kick_status": "not_required", "updated_at": utc_now()},
             "$unset": {"reminder_at": "", "reminder_status": "",
                        "reminder_claimed_by": "", "reminder_lease_until": "",
                        "reminder_error": "", "reminder_attempts": "", "reminder_minutes": "",
                        "reminder_10m_status": "", "kick_phase": "",
                        "claimed_by": "", "lease_until": "", "retry_at": "", "attempts": "",
                        "processed_at": "", "prompt_message_id": "",
                        "last_error": ""}},
        )
        if result.modified_count == 1:
            return True
        if message_id is None:
            return False
        committed = await self.verification.find_one({
            "group_id": int(group_id), "user_id": int(user_id),
            "verification_status": "verified", "verification_message_id": int(message_id),
        })
        return committed is not None

    async def begin_expiration_kick(self, group_id: int, user_id: int, worker_id: str) -> bool:
        result = await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id),
             "verification_status": "pending", "kick_status": "processing", "claimed_by": worker_id},
            {"$set": {"kick_status": "executing", "updated_at": utc_now()}},
        )
        return result.modified_count == 1

    async def set_kick_phase(self, group_id: int, user_id: int, worker_id: str, phase: str) -> None:
        await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id), "claimed_by": worker_id,
             "kick_status": {"$in": ["executing", "processing"]}},
            {"$set": {"kick_phase": phase, "updated_at": utc_now()}},
        )

    async def start_manual_kick(
        self, request_id: str, group_id: int, user_id: int, reason: str | None = None,
        actor_id: int | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        prior_action = await self.kickban_history.find_one({"event_id": f"manual-kick:{request_id}"})
        if prior_action:
            status = "completed" if prior_action.get("action") == "kick" else "uncertain_ban"
            return {"request_id": str(request_id), "status": status}, False
        now = utc_now()
        result = await self.kick_recovery.update_one(
            {"request_id": str(request_id)},
            {"$setOnInsert": {
                "request_id": str(request_id), "group_id": int(group_id), "user_id": int(user_id),
                "phase": "ban_started", "status": "processing", "claimed_by": str(request_id),
                "lease_until": now + timedelta(seconds=300), "attempts": 0,
                "reason": reason or "Không nêu lý do",
                "actor_id": int(actor_id) if actor_id is not None else None,
                "created_at": now, "updated_at": now,
            }},
            upsert=True,
        )
        record = await self.kick_recovery.find_one({"request_id": str(request_id)})
        return record, getattr(result, "upserted_id", None) is not None

    async def delete_terminal_manual_kick_recovery(self, request_id: str) -> None:
        await self.kick_recovery.delete_one({
            "request_id": str(request_id), "status": {"$in": ["completed", "uncertain_ban", "failed"]},
        })

    async def set_manual_kick_phase(self, request_id: str, worker_id: str, phase: str) -> bool:
        result = await self.kick_recovery.update_one(
            {"request_id": str(request_id), "status": "processing", "claimed_by": str(worker_id)},
            {"$set": {"phase": phase, "updated_at": utc_now()}},
        )
        return result.modified_count == 1

    async def finish_manual_kick_recovery(
        self, request_id: str, worker_id: str, status: str, error: str | None = None
    ) -> None:
        now = utc_now()
        fields: dict[str, Any] = {"status": status, "processed_at": now, "updated_at": now}
        if error:
            fields["last_error"] = error[:500]
        await self.kick_recovery.update_one(
            {"request_id": str(request_id), "status": "processing", "claimed_by": str(worker_id)},
            {"$set": fields, "$unset": {"lease_until": "", "claimed_by": "", "retry_at": ""}},
        )

    async def defer_manual_kick_recovery(
        self, request_id: str, worker_id: str, attempt: int, error: str
    ) -> None:
        delay = min(3600, 15 * (2 ** min(max(0, attempt - 1), 8)))
        now = utc_now()
        await self.kick_recovery.update_one(
            {"request_id": str(request_id), "status": "processing", "claimed_by": str(worker_id)},
            {"$set": {"status": "retry", "retry_at": now + timedelta(seconds=delay),
                      "last_error": error[:500], "updated_at": now},
             "$unset": {"lease_until": "", "claimed_by": ""}},
        )

    async def claim_manual_kick_recovery(self, worker_id: str, lease_seconds: int = 300) -> dict[str, Any] | None:
        now = utc_now()
        return await self.kick_recovery.find_one_and_update(
            {"$or": [
                {"status": "retry", "retry_at": {"$lte": now}},
                {"status": "processing", "lease_until": {"$lte": now}},
            ]},
            {"$set": {"status": "processing", "claimed_by": worker_id,
                      "lease_until": now + timedelta(seconds=lease_seconds), "updated_at": now},
             "$inc": {"attempts": 1}},
            sort=[("created_at", ASCENDING)], return_document=ReturnDocument.AFTER,
        )

    async def is_whitelisted(self, group_id: int, user_id: int) -> bool:
        return await self.whitelist.find_one({"group_id": int(group_id), "user_id": int(user_id)}) is not None

    async def add_whitelist(self, group_id: int, user_id: int, reason: str, moderator_id: int) -> None:
        await self.whitelist.update_one(
            {"group_id": int(group_id), "user_id": int(user_id)},
            {"$set": {"reason": reason, "moderator_id": int(moderator_id), "created_at": utc_now()}},
            upsert=True,
        )
        await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id), "verification_status": "pending",
             "kick_status": {"$nin": ["executing", "completed"]}},
            {"$set": {"kick_status": "exempt", "updated_at": utc_now()},
             "$unset": {"lease_until": "", "claimed_by": ""}},
        )

    async def list_whitelist(self, group_id: int, limit: int = 20) -> list[dict[str, Any]]:
        limit = max(1, min(50, int(limit)))
        cursor = self.whitelist.find(
            {"group_id": int(group_id)}, {"user_id": 1, "reason": 1}
        ).sort("created_at", DESCENDING).limit(limit)
        return await cursor.to_list(length=limit)

    async def remove_whitelist(self, group_id: int, user_id: int) -> bool:
        result = await self.whitelist.delete_one({"group_id": int(group_id), "user_id": int(user_id)})
        await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id),
             "verification_status": "pending", "kick_status": "exempt"},
            {"$set": {"kick_status": "pending", "updated_at": utc_now()}},
        )
        return result.deleted_count == 1

    async def list_pending(self, group_id: int, limit: int = 25) -> list[dict[str, Any]]:
        cursor = self.verification.find({"group_id": int(group_id), "verification_status": "pending"}).sort("deadline", ASCENDING).limit(limit)
        return await cursor.to_list(length=limit)

    async def claim_due_verification_reminder(
        self, worker_id: str, lease_seconds: int = 120
    ) -> dict[str, Any] | None:
        now = utc_now()
        def due_filter():
            return {
                "verification_status": "pending", "reminder_at": {"$lte": now},
                "deadline": {"$gt": now},
                "kick_status": {"$nin": ["disabled", "exempt", "completed", "skipped_left", "protected_admin"]},
                "$or": [
                    {"reminder_status": {"$exists": False}},
                    {"reminder_status": "retry"},
                    {"reminder_status": "sending", "reminder_lease_until": {"$lte": now}},
                ],
            }

        async def claim():
            return await self.verification.find_one_and_update(
                due_filter(),
                {"$set": {"reminder_status": "sending", "reminder_claimed_by": str(worker_id),
                          "reminder_lease_until": now + timedelta(seconds=lease_seconds), "updated_at": now},
                 "$inc": {"reminder_attempts": 1}},
                sort=[("reminder_at", ASCENDING)], return_document=ReturnDocument.AFTER,
            )

        claimed = await claim()
        if claimed:
            return claimed

        # Backfill only near-deadline records created before reminder_at was introduced.
        legacy = await self.verification.find_one(
            {"verification_status": "pending", "reminder_at": {"$exists": False},
             "deadline": {"$gt": now, "$lte": now + timedelta(minutes=60)},
             "reminder_10m_status": {"$nin": ["sent", "unavailable", "uncertain", "failed"]}},
            sort=[("deadline", ASCENDING)],
        )
        if not legacy:
            return None
        minutes = await self.get_verification_reminder_minutes(
            int(legacy["group_id"]), int(legacy["user_id"])
        )
        deadline = legacy["deadline"]
        deadline = deadline.astimezone(timezone.utc) if deadline.tzinfo else deadline.replace(tzinfo=timezone.utc)
        migrated = await self.verification.update_one(
            {"group_id": int(legacy["group_id"]), "user_id": int(legacy["user_id"]),
             "verification_status": "pending", "reminder_at": {"$exists": False}},
            {"$set": {"reminder_at": deadline - timedelta(minutes=minutes),
                      "reminder_minutes": minutes,
                      "group_name": legacy.get("group_name", ""), "updated_at": now}},
        )
        return await claim() if migrated.modified_count == 1 else None

    async def finish_verification_reminder(
        self, group_id: int, user_id: int, worker_id: str, status: str, error: str | None = None
    ) -> bool:
        if status not in {"sent", "unavailable", "uncertain", "failed", "skipped"}:
            raise ValueError("Trạng thái nhắc xác minh không hợp lệ.")
        fields: dict[str, Any] = {"reminder_status": status, "updated_at": utc_now()}
        if error:
            fields["reminder_error"] = error[:500]
        result = await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id),
             "reminder_status": "sending", "reminder_claimed_by": str(worker_id)},
            {"$set": fields, "$unset": {"reminder_lease_until": "", "reminder_claimed_by": ""}},
        )
        return result.modified_count == 1

    async def claim_expired(self, worker_id: str, lease_seconds: int = 120,
                            grace_seconds: int = 60) -> dict[str, Any] | None:
        now = utc_now()
        due_before = now - timedelta(seconds=max(0, grace_seconds))
        eligible = {"$or": [
            {"kick_status": {"$exists": False}}, {"kick_status": None},
            {"kick_status": "pending"},
            {"kick_status": "retry", "retry_at": {"$lte": now}},
            {"kick_status": "processing", "lease_until": {"$lte": now}},
            {"kick_status": "executing", "lease_until": {"$lte": now}},
        ]}
        return await self.verification.find_one_and_update(
            {"verification_status": "pending", "deadline": {"$lte": due_before}, **eligible},
            {"$set": {"kick_status": "processing", "claimed_by": worker_id,
                      "lease_until": now + timedelta(seconds=lease_seconds), "updated_at": now},
             "$inc": {"attempts": 1}},
            sort=[("deadline", ASCENDING)], return_document=ReturnDocument.AFTER,
        )

    async def approve_verification(self, group_id: int, user_id: int) -> dict[str, Any] | None:
        """Owner duyệt tay: người đang chờ xác minh thành đã xác minh."""
        now = utc_now()
        record = await self.verification.find_one(
            {"group_id": int(group_id), "user_id": int(user_id), "verification_status": "pending"}
        )
        if not record:
            return None
        result = await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id), "verification_status": "pending"},
            {"$set": {"verification_status": "verified", "verification_type": "manual",
                      "verified_at": now, "kick_status": "not_required", "updated_at": now},
             "$unset": {"reminder_at": "", "reminder_status": "", "reminder_claimed_by": "",
                        "reminder_lease_until": "", "reminder_error": "", "reminder_attempts": "",
                        "reminder_10m_status": "", "lease_until": "", "claimed_by": "", "retry_at": ""}},
        )
        return record if result.modified_count == 1 else None

    async def extend_verification(self, group_id: int, user_id: int, hours: int) -> dict[str, Any] | None:
        """Cộng thêm giờ vào hạn xác minh còn đang chờ."""
        now = utc_now()
        record = await self.verification.find_one(
            {"group_id": int(group_id), "user_id": int(user_id), "verification_status": "pending"}
        )
        if not record:
            return None
        old_deadline = record.get("deadline") or now
        old_deadline = old_deadline.astimezone(timezone.utc) if old_deadline.tzinfo else old_deadline.replace(tzinfo=timezone.utc)
        deadline = max(old_deadline, now) + timedelta(hours=hours)
        minutes = int(record.get("reminder_minutes", 10))
        fields = {"deadline": deadline, "reminder_at": deadline - timedelta(minutes=minutes), "updated_at": now}
        if record.get("kick_status") in {"paused_rights", "retry"}:
            fields["kick_status"] = "pending"
        result = await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id), "verification_status": "pending",
             "deadline": record.get("deadline")},
            {"$set": fields,
             "$unset": {"reminder_status": "", "reminder_claimed_by": "", "reminder_lease_until": "",
                        "reminder_error": "", "reminder_10m_status": "", "retry_at": "",
                        "lease_until": "", "claimed_by": ""}},
        )
        return {**record, **fields} if result.modified_count == 1 else None

    async def list_night_lock_groups(self) -> list[dict[str, Any]]:
        return await self.group_settings.find(
            {"night_lock_enabled": True},
            {"group_id": 1, "night_lock_start": 1, "night_lock_end": 1, "night_lock_state": 1},
        ).to_list(None)

    async def get_log_channel(self) -> int | None:
        doc = await self.bot_config.find_one({"_id": "log_channel"})
        return int(doc["chat_id"]) if doc and doc.get("chat_id") else None

    async def set_log_channel(self, chat_id: int | None) -> None:
        if chat_id is None:
            await self.bot_config.delete_one({"_id": "log_channel"})
        else:
            await self.bot_config.update_one(
                {"_id": "log_channel"}, {"$set": {"chat_id": int(chat_id), "updated_at": utc_now()}}, upsert=True
            )

    async def finish_expiration(
        self, group_id: int, user_id: int, worker_id: str, status: str,
        error: str | None = None,
    ) -> bool:
        now = utc_now()
        fields: dict[str, Any] = {"kick_status": status, "processed_at": now, "updated_at": now}
        if error:
            fields["last_error"] = error[:500]
        else:
            fields["last_error"] = None
        result = await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id),
             "kick_status": {"$in": ["processing", "executing", "not_required"]}, "claimed_by": worker_id},
            {"$set": fields, "$unset": {"lease_until": "", "claimed_by": ""}},
        )
        return result.modified_count == 1

    async def pause_expired_verifications(self, group_id: int, reason: str) -> int:
        """Tạm dừng kick người quá hạn của nhóm khi bot thiếu quyền."""
        now = utc_now()
        result = await self.verification.update_many(
            {"group_id": int(group_id), "verification_status": "pending",
             "kick_status": {"$in": ["pending", "retry", "processing", "executing", None]}},
            {"$set": {"kick_status": "paused_rights", "last_error": reason[:500], "updated_at": now},
             "$unset": {"lease_until": "", "claimed_by": ""}},
        )
        return result.modified_count

    async def resume_paused_verifications(self, group_id: int) -> int:
        now = utc_now()
        result = await self.verification.update_many(
            {"group_id": int(group_id), "verification_status": "pending", "kick_status": "paused_rights"},
            {"$set": {"kick_status": "retry", "retry_at": now, "updated_at": now}},
        )
        return result.modified_count

    async def list_rights_paused_groups(self) -> list[int]:
        """Các nhóm đang có lượt kick bị tạm dừng vì bot thiếu quyền."""
        groups: set[int] = set()
        for doc in await self.verification.find(
            {"verification_status": "pending", "kick_status": "paused_rights"}, {"group_id": 1}
        ).to_list(None):
            groups.add(int(doc["group_id"]))
        for doc in await self.rules_pending.find({"paused_rights": True}, {"group_id": 1}).to_list(None):
            groups.add(int(doc["group_id"]))
        return sorted(groups)

    async def retry_expiration(self, group_id: int, user_id: int, worker_id: str, attempt: int, error: str) -> None:
        delay = min(3600, 15 * (2 ** min(max(0, attempt - 1), 8)))
        now = utc_now()
        await self.verification.update_one(
            {"group_id": int(group_id), "user_id": int(user_id),
             "kick_status": {"$in": ["processing", "executing"]}, "claimed_by": worker_id},
            {"$set": {"kick_status": "retry", "retry_at": now + timedelta(seconds=delay),
                      "last_error": error[:500], "updated_at": now},
             "$unset": {"lease_until": "", "claimed_by": ""}},
        )

    async def log_action(self, *, group_id: int, moderator_id: int | None, target_user_id: int | None,
                         action: str, reason: str | None = None, details: dict[str, Any] | None = None,
                         event_id: str | None = None) -> None:
        document = {
            "group_id": int(group_id), "moderator_id": int(moderator_id) if moderator_id is not None else None,
            "target_user_id": int(target_user_id) if target_user_id is not None else None,
            "action": action, "reason": reason, "details": details or {}, "timestamp": utc_now(),
        }
        if event_id is None:
            await self.logs.insert_one(document)
            return
        document["event_id"] = str(event_id)
        await self.logs.update_one(
            {"event_id": str(event_id)}, {"$setOnInsert": document}, upsert=True
        )

    async def enqueue_kickban_history(
        self, *, event_id: str, group_id: int, user_id: int, action: str,
        reason: str, actor_id: int | None, source: str,
        target_name: str | None = None, actor_name: str | None = None,
        occurred_at: datetime | None = None, details: dict[str, Any] | None = None,
        cleanup_ready: bool = True,
    ) -> None:
        """Persist minimal action history before scheduling the related data purge."""
        timestamp = occurred_at or utc_now()
        timestamp = timestamp.astimezone(timezone.utc) if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)
        document = {
            "event_id": str(event_id), "group_id": int(group_id), "user_id": int(user_id),
            "action": str(action), "reason": (reason or "Không nêu lý do")[:500],
            "actor_id": int(actor_id) if actor_id is not None else None,
            "target_name": (target_name or "")[:160], "actor_name": (actor_name or "")[:160],
            "source": str(source)[:80], "timestamp": timestamp,
            "details": details or {}, "cleanup_status": "pending",
            "cleanup_ready": bool(cleanup_ready),
        }
        await self.kickban_history.update_one(
            {"event_id": str(event_id)}, {"$setOnInsert": document}, upsert=True
        )
        if cleanup_ready:
            await self.kickban_history.update_one(
                {"event_id": str(event_id), "cleanup_status": {"$ne": "completed"}},
                {"$set": {"cleanup_ready": True}},
            )

    async def mark_kickban_cleanup_ready(self, event_id: str) -> None:
        await self.kickban_history.update_one(
            {"event_id": str(event_id), "cleanup_status": {"$ne": "completed"}},
            {"$set": {"cleanup_ready": True}},
        )

    async def list_unready_kickban_cleanups(self, limit: int = 100) -> list[dict[str, Any]]:
        cursor = self.kickban_history.find(
            {"cleanup_ready": False, "cleanup_status": "pending"}
        ).sort("timestamp", ASCENDING).limit(max(1, min(500, int(limit))))
        return await cursor.to_list(length=max(1, min(500, int(limit))))

    async def purge_member_operational_data(
        self, group_id: int, user_id: int, occurred_at: datetime,
        *, kick_request_id: str | None = None,
    ) -> None:
        """Delete only this group's operational records not newer than the action."""
        group_id, user_id = int(group_id), int(user_id)
        cutoff = occurred_at.astimezone(timezone.utc) if occurred_at.tzinfo else occurred_at.replace(tzinfo=timezone.utc)
        old_or_legacy = lambda field: {"$or": [{field: {"$lte": cutoff}}, {field: {"$exists": False}}]}
        await self.verification.delete_many({
            "group_id": group_id, "user_id": user_id,
            **old_or_legacy("joined_at"),
        })
        await self.warnings.delete_many({
            "group_id": group_id, "user_id": user_id,
            **old_or_legacy("updated_at"),
        })
        if kick_request_id:
            await self.kick_recovery.delete_one({
                "request_id": str(kick_request_id), "status": {"$in": ["completed", "uncertain_ban", "failed"]},
            })

    async def purge_kickban_history_event(self, event_id: str) -> bool:
        event = await self.kickban_history.find_one({"event_id": str(event_id)})
        if not event or not event.get("cleanup_ready") or event.get("cleanup_status") == "completed":
            return False
        details = event.get("details") or {}
        await self.purge_member_operational_data(
            int(event["group_id"]), int(event["user_id"]), event["timestamp"],
            kick_request_id=details.get("kick_request_id"),
        )
        await self.kickban_history.update_one(
            {"event_id": str(event_id)},
            {"$set": {"cleanup_status": "completed", "cleanup_completed_at": utc_now()},
             "$unset": {"cleanup_claimed_by": "", "cleanup_lease_until": "", "cleanup_error": ""}},
        )
        return True

    async def claim_pending_kickban_cleanup(
        self, worker_id: str, lease_seconds: int = 120
    ) -> dict[str, Any] | None:
        now = utc_now()
        return await self.kickban_history.find_one_and_update(
            {"cleanup_ready": True, "$or": [
                {"cleanup_status": "pending"},
                {"cleanup_status": "processing", "cleanup_lease_until": {"$lte": now}},
            ]},
            {"$set": {"cleanup_status": "processing", "cleanup_claimed_by": str(worker_id),
                      "cleanup_lease_until": now + timedelta(seconds=lease_seconds)}},
            sort=[("timestamp", ASCENDING)], return_document=ReturnDocument.AFTER,
        )

    async def finish_kickban_cleanup(self, event_id: str, worker_id: str) -> None:
        await self.kickban_history.update_one(
            {"event_id": str(event_id), "cleanup_status": "processing", "cleanup_claimed_by": str(worker_id)},
            {"$set": {"cleanup_status": "completed", "cleanup_completed_at": utc_now()},
             "$unset": {"cleanup_claimed_by": "", "cleanup_lease_until": "", "cleanup_error": ""}},
        )

    async def retry_kickban_cleanup(self, event_id: str, worker_id: str, error: str) -> None:
        await self.kickban_history.update_one(
            {"event_id": str(event_id), "cleanup_status": "processing", "cleanup_claimed_by": str(worker_id)},
            {"$set": {"cleanup_status": "pending", "cleanup_error": str(error)[:500]},
             "$unset": {"cleanup_claimed_by": "", "cleanup_lease_until": ""}},
        )

    async def list_kickban_history(self, group_id: int, limit: int = 10) -> list[dict[str, Any]]:
        limit = max(1, min(50, int(limit)))
        cursor = self.kickban_history.find({"group_id": int(group_id)}).sort("timestamp", DESCENDING).limit(limit)
        return await cursor.to_list(length=limit)

    async def recent_logs(self, group_id: int, limit: int = 20) -> list[dict[str, Any]]:
        cursor = self.logs.find({"group_id": int(group_id)}).sort("timestamp", DESCENDING).limit(limit)
        return await cursor.to_list(length=limit)

    async def warning_count(self, group_id: int, user_id: int) -> int:
        record = await self.warnings.find_one({"group_id": int(group_id), "user_id": int(user_id)})
        return int(record.get("warning_count", 0)) if record else 0

    async def add_warning(self, group_id: int, user_id: int, moderator_id: int, reason: str) -> int:
        now = utc_now()
        record = await self.warnings.find_one_and_update(
            {"group_id": int(group_id), "user_id": int(user_id)},
            {"$inc": {"warning_count": 1}, "$push": {"warning_history": {
                "moderator_id": int(moderator_id), "reason": reason, "timestamp": now}},
             "$set": {"updated_at": now}, "$setOnInsert": {"group_id": int(group_id), "user_id": int(user_id)}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
        return int(record.get("warning_count", 0)) if record else 0

    async def remove_warning(self, group_id: int, user_id: int) -> int:
        record = await self.warnings.find_one_and_update(
            {"group_id": int(group_id), "user_id": int(user_id), "warning_count": {"$gt": 0}},
            {"$inc": {"warning_count": -1}, "$pop": {"warning_history": -1}, "$set": {"updated_at": utc_now()}},
            return_document=ReturnDocument.AFTER,
        )
        return int(record.get("warning_count", 0)) if record else 0

    async def stats(self, group_id: int) -> dict[str, int]:
        group_id = int(group_id)

        async def warning_total() -> list[dict[str, Any]]:
            # AsyncCollection.aggregate là coroutine: phải await để lấy cursor.
            cursor = await self.warnings.aggregate([
                {"$match": {"group_id": group_id}},
                {"$group": {"_id": None, "total": {"$sum": "$warning_count"}}},
            ])
            return await cursor.to_list(length=1)

        verified, pending, kicked, warning_rows = await asyncio.gather(
            self.verification.count_documents({"group_id": group_id, "verification_status": "verified"}),
            self.verification.count_documents({"group_id": group_id, "verification_status": "pending"}),
            self.verification.count_documents({"group_id": group_id, "kick_status": "completed"}),
            warning_total(),
        )
        return {"verified": verified, "pending": pending, "kicked": kicked,
                "warnings": int(warning_rows[0]["total"]) if warning_rows else 0,
                "verification_successes": verified}

    # ---- thư viện preset nhóm / mẫu tin ----
    LIBRARY_LIMIT = 20

    async def save_library_item(self, *, kind: str, owner_id: int, name: str, data: dict[str, Any]) -> str:
        """Lưu (hoặc cập nhật theo tên) một preset/mẫu. Trả về created, updated hoặc limit."""
        name = " ".join(name.split())[:40]
        key = self._crypto.library_name_key(name)
        scope = {"owner_id": int(owner_id), "kind": kind}
        existing = await self.send_library.find_one({**scope, "name_key": key}, {"_id": 1})
        if not existing and await self.send_library.count_documents(scope) >= self.LIBRARY_LIMIT:
            return "limit"
        now = utc_now()
        await self.send_library.update_one(
            {**scope, "name_key": key},
            {"$set": {"name": name, **data, "updated_at": now}, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
        return "updated" if existing else "created"

    async def list_library_items(self, kind: str, owner_id: int) -> list[dict[str, Any]]:
        rows = await self.send_library.find({"owner_id": int(owner_id), "kind": kind}).to_list(None)
        rows.sort(key=lambda row: str(row.get("name") or "").lower())
        return rows[:self.LIBRARY_LIMIT]

    async def get_library_item(self, kind: str, owner_id: int, item_id: Any) -> dict[str, Any] | None:
        return await self.send_library.find_one(
            {"_id": item_id, "owner_id": int(owner_id), "kind": kind}
        )

    async def delete_library_item(self, kind: str, owner_id: int, item_id: Any) -> bool:
        result = await self.send_library.delete_one(
            {"_id": item_id, "owner_id": int(owner_id), "kind": kind}
        )
        return result.deleted_count == 1

    # ---- báo cáo tự động ----
    async def get_report_settings(self, owner_id: int) -> dict[str, Any]:
        record = await self.report_settings.find_one({"owner_id": int(owner_id)}) or {}
        return {"mode": record.get("mode", "off"), "hour": int(record.get("hour", 8)),
                "next_run_at": record.get("next_run_at"), "last_run_at": record.get("last_run_at")}

    async def set_report_settings(
        self, owner_id: int, *, mode: str, hour: int, next_run_at: datetime | None
    ) -> None:
        await self.report_settings.update_one(
            {"owner_id": int(owner_id)},
            {"$set": {"mode": mode, "hour": int(hour), "next_run_at": next_run_at, "updated_at": utc_now()},
             "$setOnInsert": {"owner_id": int(owner_id)}},
            upsert=True,
        )

    async def find_due_report(self, now: datetime) -> dict[str, Any] | None:
        return await self.report_settings.find_one(
            {"mode": {"$in": ["daily", "weekly"]}, "next_run_at": {"$lte": now}}
        )

    async def advance_report(self, owner_id: int, expected_next: datetime, new_next: datetime) -> bool:
        """So sánh-và-đổi: chỉ một worker giành được lượt gửi báo cáo của mốc này."""
        result = await self.report_settings.update_one(
            {"owner_id": int(owner_id), "next_run_at": expected_next},
            {"$set": {"next_run_at": new_next, "last_run_at": utc_now(), "updated_at": utc_now()}},
        )
        return result.modified_count == 1

    async def _count_by_group(self, collection: Any, match: dict[str, Any]) -> dict[int, int]:
        cursor = await collection.aggregate([
            {"$match": match}, {"$group": {"_id": "$group_id", "count": {"$sum": 1}}},
        ])
        rows = await cursor.to_list(length=None)
        return {int(row["_id"]): int(row["count"]) for row in rows if row.get("_id") is not None}

    async def report_counts(self, since: datetime, until: datetime) -> dict[int, dict[str, int]]:
        span = {"$gte": since, "$lt": until}
        metrics = ("verified", "kicked", "banned", "warned", "muted", "reported", "pending")
        results = await asyncio.gather(
            self._count_by_group(self.verification, {"verification_status": "verified", "verified_at": span}),
            self._count_by_group(self.kickban_history, {"action": "kick", "timestamp": span}),
            self._count_by_group(self.kickban_history, {"action": "ban", "timestamp": span}),
            self._count_by_group(self.logs, {"action": "warn", "timestamp": span}),
            self._count_by_group(self.logs, {"action": "mute", "timestamp": span}),
            self._count_by_group(self.member_reports, {"created_at": span}),
            self._count_by_group(self.verification, {"verification_status": "pending"}),
        )
        merged: dict[int, dict[str, int]] = {}
        for metric, counts in zip(metrics, results):
            for group_id, count in counts.items():
                merged.setdefault(group_id, dict.fromkeys(metrics, 0))[metric] = count
        return merged

    # ---- tố cáo của thành viên ----
    async def create_member_report(self, *, group_id: int, group_name: str, reporter_id: int,
                                   reporter_name: str, target_id: int, target_name: str,
                                   target_message_id: int, reason: str, snippet: str,
                                   message_link: str | None) -> tuple[dict[str, Any], bool]:
        """Tạo tố cáo; một người chỉ tố cáo một tin một lần (trả về created=False nếu trùng)."""
        now = utc_now()
        document = {
            "group_id": int(group_id), "group_name": group_name,
            "reporter_id": int(reporter_id), "reporter_name": reporter_name,
            "target_id": int(target_id), "target_name": target_name,
            "target_message_id": int(target_message_id), "reason": reason, "snippet": snippet,
            "message_link": message_link, "status": "open", "notified": [],
            "created_at": now, "updated_at": now,
        }
        try:
            result = await self.member_reports.insert_one(document)
        except Exception as exc:
            if exc.__class__.__name__ != "DuplicateKeyError":
                raise
            current = await self.member_reports.find_one({
                "group_id": int(group_id), "reporter_id": int(reporter_id),
                "target_message_id": int(target_message_id),
            })
            return current or {}, False
        document["_id"] = result.inserted_id
        return document, True

    async def set_member_report_notified(self, report_id: Any, notified: list[dict[str, int]]) -> None:
        await self.member_reports.update_one(
            {"_id": report_id}, {"$set": {"notified": notified, "updated_at": utc_now()}}
        )

    async def get_member_report(self, report_id: Any) -> dict[str, Any] | None:
        return await self.member_reports.find_one({"_id": report_id})

    async def claim_member_report(self, report_id: Any, handler_id: int, handler_name: str) -> dict[str, Any] | None:
        """open -> handling: chỉ một người xử lý được mỗi tố cáo, bấm đúp không chạy hai lần."""
        return await self.member_reports.find_one_and_update(
            {"_id": report_id, "status": "open"},
            {"$set": {"status": "handling", "handler_id": int(handler_id),
                      "handler_name": handler_name, "updated_at": utc_now()}},
            return_document=ReturnDocument.AFTER,
        )

    async def release_member_report(self, report_id: Any) -> None:
        await self.member_reports.update_one(
            {"_id": report_id, "status": "handling"},
            {"$set": {"status": "open", "updated_at": utc_now()}, "$unset": {"handler_id": "", "handler_name": ""}},
        )

    async def finish_member_report(self, report_id: Any, *, action: str, result: str) -> None:
        now = utc_now()
        await self.member_reports.update_one(
            {"_id": report_id, "status": "handling"},
            {"$set": {"status": "resolved", "action": action, "result": result[:500],
                      "handled_at": now, "updated_at": now}},
        )

    async def list_open_member_reports(self, limit: int = 5) -> list[dict[str, Any]]:
        limit = max(1, min(20, int(limit)))
        cursor = self.member_reports.find({"status": "open"}).sort("created_at", DESCENDING).limit(limit)
        return await cursor.to_list(length=limit)

    async def count_recent_member_reports(self, group_id: int, reporter_id: int, since: datetime) -> int:
        return await self.member_reports.count_documents({
            "group_id": int(group_id), "reporter_id": int(reporter_id), "created_at": {"$gte": since},
        })

    async def count_reports_about(self, group_id: int, target_id: int) -> int:
        return await self.member_reports.count_documents(
            {"group_id": int(group_id), "target_id": int(target_id)}
        )

    # ---- danh sách đen toàn cục ----
    async def add_global_ban(self, *, user_id: int, name: str, username: str | None, reason: str,
                             banned_by: int) -> bool:
        """Thêm (hoặc cập nhật lý do) một người vào danh sách đen. Trả về True nếu là mục mới."""
        now = utc_now()
        result = await self.global_bans.update_one(
            {"user_id": int(user_id)},
            {"$set": {"name": name, "username": username, "reason": reason[:300],
                      "banned_by": int(banned_by), "updated_at": now},
             "$setOnInsert": {"user_id": int(user_id), "created_at": now, "applied_groups": []}},
            upsert=True,
        )
        return result.upserted_id is not None

    async def get_global_ban(self, user_id: int) -> dict[str, Any] | None:
        return await self.global_bans.find_one({"user_id": int(user_id)})

    async def remove_global_ban(self, user_id: int) -> dict[str, Any] | None:
        return await self.global_bans.find_one_and_delete({"user_id": int(user_id)})

    async def list_global_bans(self, limit: int = 20) -> list[dict[str, Any]]:
        limit = max(1, min(50, int(limit)))
        cursor = self.global_bans.find({}).sort("created_at", DESCENDING).limit(limit)
        return await cursor.to_list(length=limit)

    async def count_global_bans(self) -> int:
        return await self.global_bans.count_documents({})

    async def record_global_ban_groups(self, user_id: int, group_ids: list[int]) -> None:
        if group_ids:
            await self.global_bans.update_one(
                {"user_id": int(user_id)},
                {"$addToSet": {"applied_groups": {"$each": [int(g) for g in group_ids]}}},
            )

    # ---- chống raid ----
    async def start_raid(self, *, group_id: int, until: datetime, trigger_count: int,
                         source: str, raid_id: str) -> dict[str, Any] | None:
        """Bắt đầu chế độ bảo vệ. Chỉ một worker thắng (so sánh-và-đổi); trả về None nếu đã có đợt đang chạy."""
        now = utc_now()
        await self.raid_state.update_one(
            {"group_id": int(group_id)},
            {"$setOnInsert": {"group_id": int(group_id), "active": False}}, upsert=True,
        )
        return await self.raid_state.find_one_and_update(
            {"group_id": int(group_id), "$or": [{"active": {"$ne": True}}, {"until": {"$lte": now}}]},
            {"$set": {"active": True, "raid_id": raid_id, "started_at": now,
                      "until": until.astimezone(timezone.utc), "trigger_count": int(trigger_count),
                      "source": source, "ended_at": None}},
            return_document=ReturnDocument.AFTER,
        )

    async def get_raid_state(self, group_id: int) -> dict[str, Any] | None:
        return await self.raid_state.find_one({"group_id": int(group_id)})

    async def end_raid(self, group_id: int, raid_id: str, *, reason: str) -> dict[str, Any] | None:
        return await self.raid_state.find_one_and_update(
            {"group_id": int(group_id), "active": True, "raid_id": raid_id},
            {"$set": {"active": False, "ended_at": utc_now(), "end_reason": reason}},
            return_document=ReturnDocument.AFTER,
        )

    async def list_due_raid_ends(self, now: datetime, limit: int = 20) -> list[dict[str, Any]]:
        cursor = self.raid_state.find({"active": True, "until": {"$lte": now}}).limit(limit)
        return await cursor.to_list(length=limit)

    async def mark_raid_members(self, group_id: int, user_ids: list[int], raid_id: str,
                                deadline_cap: datetime) -> list[int]:
        """Gắn đợt raid cho những người đang chờ xác minh, rút ngắn hạn. Trả về các user_id bị ảnh hưởng."""
        if not user_ids:
            return []
        scope = {"group_id": int(group_id), "user_id": {"$in": [int(u) for u in user_ids]},
                 "verification_status": "pending"}
        rows = await self.verification.find(scope, {"user_id": 1}).to_list(length=len(user_ids))
        if not rows:
            return []
        cap = deadline_cap.astimezone(timezone.utc)
        await self.verification.update_many(
            scope,
            {"$set": {"raid_id": raid_id, "security_restricted": True, "updated_at": utc_now()},
             "$min": {"deadline": cap, "reminder_at": cap - timedelta(minutes=5)}},
        )
        return [int(row["user_id"]) for row in rows]

    async def list_raid_pending(self, group_id: int, raid_id: str, limit: int = 500) -> list[int]:
        rows = await self.verification.find(
            {"group_id": int(group_id), "raid_id": raid_id, "verification_status": "pending"},
            {"user_id": 1},
        ).to_list(length=limit)
        return [int(row["user_id"]) for row in rows]

    async def raid_summary(self, group_id: int, raid_id: str) -> dict[str, int]:
        scope = {"group_id": int(group_id), "raid_id": raid_id}
        total, verified, pending = await asyncio.gather(
            self.verification.count_documents(scope),
            self.verification.count_documents({**scope, "verification_status": "verified"}),
            self.verification.count_documents({**scope, "verification_status": "pending"}),
        )
        return {"joined": total, "verified": verified, "pending": pending}

    # ---- phạt spam tin nhắn trùng ----
    async def add_spam_strike(self, user_id: int) -> int:
        record = await self.spam_strikes.find_one_and_update(
            {"user_id": int(user_id)}, {"$inc": {"count": 1}, "$set": {"updated_at": utc_now()}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
        return int(record["count"])

    async def block_world_chat(self, user_id: int, until: datetime) -> None:
        await self.spam_strikes.update_one({"user_id": int(user_id)}, {"$set": {"world_blocked_until": until}})

    async def is_world_blocked(self, user_id: int) -> bool:
        return await self.spam_strikes.find_one(
            {"user_id": int(user_id), "world_blocked_until": {"$gt": utc_now()}}, {"_id": 1}) is not None

    async def reset_spam(self, user_id: int) -> bool:
        return (await self.spam_strikes.delete_one({"user_id": int(user_id)})).deleted_count == 1

    # ---- chờ đồng ý nội quy ----
    async def hold_for_rules(self, group_id: int, user_id: int, deadline: datetime) -> bool:
        """True nếu cần gửi nội quy (mới, hoặc vào lại sau hơn 1 phút). Hạn chót không bị dời."""
        key = {"group_id": int(group_id), "user_id": int(user_id)}
        now = utc_now()
        result = await self.rules_pending.update_one(
            key, {"$setOnInsert": {**key, "deadline": deadline, "sent_at": now}}, upsert=True)
        if result.upserted_id is not None:
            return True
        again = await self.rules_pending.update_one(
            {**key, "sent_at": {"$lte": now - timedelta(seconds=60)}}, {"$set": {"sent_at": now}})
        return again.modified_count == 1

    async def set_rules_prompt(self, group_id: int, user_id: int, message_id: int) -> None:
        await self.rules_pending.update_one(
            {"group_id": int(group_id), "user_id": int(user_id)}, {"$set": {"prompt_message_id": int(message_id)}})

    async def find_rules_pending(self, group_id: int, user_id: int) -> dict[str, Any] | None:
        return await self.rules_pending.find_one({"group_id": int(group_id), "user_id": int(user_id)})

    async def take_rules_pending(self, group_id: int, user_id: int) -> dict[str, Any] | None:
        return await self.rules_pending.find_one_and_delete({"group_id": int(group_id), "user_id": int(user_id)})

    async def claim_due_rules_pending(self) -> dict[str, Any] | None:
        """Lấy một lượt quá hạn; lùi hạn 10 phút để nếu kick lỗi thì thử lại, không bị hai lần."""
        now = utc_now()
        return await self.rules_pending.find_one_and_update(
            {"deadline": {"$lte": now}, "paused_rights": {"$ne": True}},
            {"$set": {"deadline": now + timedelta(minutes=10)}})

    async def pause_due_rules_pending(self, group_id: int, reason: str) -> int:
        result = await self.rules_pending.update_many(
            {"group_id": int(group_id), "paused_rights": {"$ne": True}},
            {"$set": {"paused_rights": True, "last_error": reason[:500]}},
        )
        return result.modified_count

    async def resume_paused_rules_pending(self, group_id: int) -> int:
        now = utc_now()
        result = await self.rules_pending.update_many(
            {"group_id": int(group_id), "paused_rights": True},
            {"$set": {"deadline": now}, "$unset": {"paused_rights": "", "last_error": ""}},
        )
        return result.modified_count

