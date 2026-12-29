import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest
from telegram import Update

from services.members import scan_group
from tests.e2e_harness import OWNER_ID, admin_payload, make_harness

BOT = {"id": 999, "is_bot": True, "first_name": "Bot"}


def person(uid, **kw):
    return SimpleNamespace(**{"id": uid, "username": f"u{uid}", "first_name": f"U{uid}", "bot": False,
                              "deleted": False, **kw})


class FakeMtproto:
    def __init__(self, users=(), error=None):
        self.users, self.error = list(users), error

    async def iter_participants(self, _chat_id):
        if self.error:
            raise self.error
        for user in self.users:
            yield user


def dms(h):
    return [p["text"] for p in h.telegram.sent("sendMessage") if int(p["chat_id"]) == OWNER_ID]


async def membership(h, old, new, chat_id=-1001, old_flags=None, new_flags=None):
    def member(status, flags):
        return admin_payload(BOT, **(flags or {})) if status == "administrator" else {"status": status, "user": BOT}
    member_old, member_new = member(old, old_flags), member(new, new_flags)
    event = {"chat": {"id": chat_id, "type": "supergroup", "title": "G"}, "from": {"id": 7, "is_bot": False, "first_name": "O"},
             "date": int(dt.datetime.now().timestamp()), "old_chat_member": member_old, "new_chat_member": member_new}
    await h.app.process_update(Update.de_json({"update_id": h._next_id(), "my_chat_member": event}, h.app.bot))
    await asyncio.sleep(0.05)   # quét chạy nền


@pytest.mark.asyncio
async def test_members_accumulate_group_ids_without_duplicates():
    h = await make_harness()
    try:
        assert await h.db.add_members(-1, [person(1), person(2)]) == 2
        before = h.mongo["users"].find_one({"user_id": 1})
        assert await h.db.add_members(-1, [person(1), person(2)]) == 0          # đã có: không ghi gì
        assert h.mongo["users"].find_one({"user_id": 1}) == before
        assert await h.db.add_members(-2, [person(1)]) == 1                     # nhóm khác: cộng dồn id
        assert h.mongo["users"].find_one({"user_id": 1})["group_ids"] == [-1, -2]
        assert h.mongo["users"].count_documents({}) == 2
        assert (await h.db.count_members(-1), await h.db.count_members(-2)) == (2, 1)
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_being_added_scans_admins_when_mtproto_is_not_configured():
    h = await make_harness()
    try:
        await membership(h, "left", "member")
        assert h.mongo["users"].find_one({"user_id": OWNER_ID})["group_ids"] == [-1001]
        assert h.mongo["groups"].find_one({"group_id": -1001})
        assert "tổng 1" in dms(h)[-1] and "TELEGRAM_API_ID" in dms(h)[-1]
        calls = len(dms(h))
        await membership(h, "member", "left")                                    # bị xóa khỏi nhóm: không quét
        assert len(dms(h)) == calls
        await membership(h, "member", "administrator")                           # được cấp quyền: quét lại
        assert len(dms(h)) == calls + 1 and "ghi thêm 0" in dms(h)[-1]
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_owner_is_warned_when_bot_loses_admin_rights_or_is_removed():
    h = await make_harness()
    try:
        await membership(h, "administrator", "member")
        assert "gỡ quyền quản trị viên" in dms(h)[-1]
        assert "Nội quy và xác minh có thể ngừng hoạt động" in dms(h)[-1]
        calls = len(dms(h))

        await membership(h, "administrator", "left")
        assert len(dms(h)) == calls + 1
        assert "gỡ khỏi nhóm" in dms(h)[-1]
        calls = len(dms(h))

        await membership(h, "member", "left")
        assert len(dms(h)) == calls                                      # không phải admin từ trước: không báo

        await membership(h, "administrator", "administrator")
        assert len(dms(h)) == calls                                      # còn đủ quyền: không báo

        await membership(h, "administrator", "administrator",
                         new_flags={"can_delete_messages": False, "can_restrict_members": False})
        assert len(dms(h)) == calls + 1
        assert "vẫn là quản trị viên" in dms(h)[-1]
        assert "Xóa tin nhắn" in dms(h)[-1] and "Hạn chế thành viên" in dms(h)[-1]
        assert "thu hồi quyền" in dms(h)[-1]
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_regaining_admin_rights_resumes_paused_kicks_and_notifies_owner():
    h = await make_harness()
    try:
        h.mongo["verification"].insert_one({
            "group_id": -1001, "user_id": 42, "verification_status": "pending",
            "kick_status": "paused_rights",
        })
        h.mongo["rules_pending"].insert_one({
            "group_id": -1001, "user_id": 43, "paused_rights": True,
            "deadline": dt.datetime.now(dt.timezone.utc),
        })

        await membership(h, "member", "administrator")

        assert h.mongo["verification"].find_one({"user_id": 42})["kick_status"] == "retry"
        assert not h.mongo["rules_pending"].find_one({"user_id": 43}).get("paused_rights")
        assert any("Đã chạy lại 2 lượt kick" in text for text in dms(h))
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_full_list_via_mtproto_skips_bots_and_deleted_and_falls_back_on_error():
    h = await make_harness(telegram_api_id=1, telegram_api_hash="x")
    try:
        h.app.bot_data["mtproto"] = FakeMtproto([person(1), person(2), person(3, bot=True), person(4, deleted=True)])
        chat = SimpleNamespace(id=-1001, title="G")
        await scan_group(h.app.bot, h.app.bot_data, chat)
        assert await h.db.count_members(-1001) == 2 and "TELEGRAM_API_ID" not in dms(h)[-1]
        h.app.bot_data["mtproto"] = FakeMtproto(error=ValueError("CHAT_ADMIN_REQUIRED"))
        await scan_group(h.app.bot, h.app.bot_data, chat)
        assert "Mới đọc được quản trị viên" in dms(h)[-1]
    finally:
        await h.app.shutdown()


@pytest.mark.asyncio
async def test_scan_command_is_owner_only_and_seen_members_are_written_once():
    h = await make_harness()
    try:
        await h.command("/scan_members", user_id=42)
        assert not dms(h)
        writes = []
        original = h.db.add_members

        async def counting(*args):
            writes.append(args)
            return await original(*args)

        h.db.add_members = counting
        await h.send(text="xin chào", **{"from": {"id": 50, "is_bot": False, "first_name": "A"}})
        await h.send(text="chào lần nữa", **{"from": {"id": 50, "is_bot": False, "first_name": "A"}})
        assert len(writes) == 1 and h.mongo["users"].find_one({"user_id": 50})["group_ids"] == [-1001]
        await h.command("/scan_members", user_id=OWNER_ID)
        await asyncio.sleep(0.05)
        assert "ghi thêm" in dms(h)[-1]
    finally:
        await h.app.shutdown()
