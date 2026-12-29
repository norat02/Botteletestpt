"""Kiểm tra mã hóa trường: roundtrip, sửa ciphertext, sai khóa, dữ liệu thô, migrate."""
import asyncio
import base64

import pytest

from services.field_crypto import FieldCrypto
from tests.e2e_harness import make_harness, make_settings
from tests.mongo_adapter import TEST_ENCRYPTION_KEY, make_service

KEY = TEST_ENCRYPTION_KEY
OTHER_KEY = base64.b64encode(b"x" * 32).decode()


def test_roundtrip_vietnamese_and_empty_string():
    crypto = FieldCrypto(KEY)
    for value in ("Nguyễn Văn Ảnh", "", "quảng cáo lừa đảo"):
        sealed = crypto.encrypt("users", "first_name", "text", value)
        assert sealed.startswith("v1:")
        if value:
            assert value not in sealed
        assert crypto.decrypt("users", "first_name", "text", sealed) == value
    details = {"target_name": "Kẻ Xấu", "note": "tiếng Việt"}
    sealed = crypto.encrypt("moderation_logs", "details", "json", details)
    assert crypto.decrypt("moderation_logs", "details", "json", sealed) == details


def test_tampered_ciphertext_or_wrong_key_raises():
    crypto = FieldCrypto(KEY)
    sealed = crypto.encrypt("users", "first_name", "text", "Tester")
    raw = bytearray(base64.b64decode(sealed.split(":", 1)[1]))
    raw[-1] ^= 1
    tampered = "v1:" + base64.b64encode(bytes(raw)).decode()
    with pytest.raises(ValueError, match="Không giải mã được"):
        crypto.decrypt("users", "first_name", "text", tampered)
    with pytest.raises(ValueError, match="Không giải mã được"):
        FieldCrypto(OTHER_KEY).decrypt("users", "first_name", "text", sealed)
    with pytest.raises(ValueError, match="DATA_ENCRYPTION_KEY"):
        FieldCrypto("bad")


@pytest.mark.asyncio
async def test_raw_database_has_no_plaintext_and_service_decrypts():
    db, mongo = make_service("encryption_raw")
    await db.save_user(type("U", (), {"id": 42, "username": "SecretUser", "first_name": "Tên Riêng"})())
    await db.log_action(group_id=-1, moderator_id=7, target_user_id=42, action="ban", reason="lý do bí mật")
    report, _ = await db.create_member_report(
        group_id=-1, group_name="Nhóm Kín", reporter_id=1, reporter_name="Người Tố Cáo",
        target_id=42, target_name="Người Bị Tố", target_message_id=5, reason="lừa đảo",
        snippet="trích đoạn tin nhắn", message_link=None,
    )
    raw_user = mongo["users"].find_one({"user_id": 42})
    assert "SecretUser" not in str(raw_user) and "Tên Riêng" not in str(raw_user)
    assert raw_user["username_hash"] and "SecretUser" not in raw_user["username_hash"]
    raw_log = mongo["moderation_logs"].find_one({"action": "ban"})
    assert "lý do bí mật" not in str(raw_log)
    raw_report = mongo["member_reports"].find_one({"_id": report["_id"]})
    assert "Người Tố Cáo" not in str(raw_report) and "trích đoạn" not in str(raw_report)
    plain = await db.get_member_report(report["_id"])
    assert plain["reporter_name"] == "Người Tố Cáo" and plain["snippet"] == "trích đoạn tin nhắn"
    assert await db.find_user_id_by_username("secretuser") == 42
    rows = await db.recent_logs(-1, 5)
    assert rows[0]["reason"] == "lý do bí mật"


@pytest.mark.asyncio
async def test_migration_dry_run_is_idempotent():
    mongo = make_service("encryption_migration")[1]
    mongo["users"].insert_one({"user_id": 66, "username": "Bad_Actor", "first_name": "Kẻ Xấu"})
    mongo["member_reports"].insert_one({
        "group_id": -1, "reporter_id": 1, "reporter_name": "A", "target_id": 2,
        "target_name": "B", "target_message_id": 1, "reason": "x", "snippet": "y", "status": "open",
    })
    db, mongo = make_service("encryption_migration")
    mongo["users"].insert_one({"user_id": 66, "username": "Bad_Actor", "first_name": "Kẻ Xấu"})
    mongo["member_reports"].insert_one({
        "group_id": -1, "reporter_id": 1, "reporter_name": "A", "target_id": 2,
        "target_name": "B", "target_message_id": 1, "reason": "x", "snippet": "y", "status": "open",
    })
    dry = await db.encrypt_existing_data(dry_run=True)
    assert dry["users"] == 1 and dry["member_reports"] == 1
    assert mongo["users"].find_one({"user_id": 66})["username"] == "Bad_Actor"
    first = await db.encrypt_existing_data()
    assert first["users"] == 1 and first["member_reports"] == 1
    raw = mongo["users"].find_one({"user_id": 66})
    assert raw["username"].startswith("v1:") and "Bad_Actor" not in raw["username"]
    second = await db.encrypt_existing_data()
    assert second["users"] == 0 and second["member_reports"] == 0
    assert await db.find_user_id_by_username("bad_actor") == 66


@pytest.mark.asyncio
async def test_ban_by_username_still_works_with_encryption():
    harness = await make_harness()
    try:
        harness.telegram.member_status[(-1001, 999)] = "administrator"
        harness.mongo["users"].insert_one({"user_id": 66, "username": "Spammer", "first_name": "S",
                                           "updated_at": __import__("datetime").datetime.now()})
        harness.telegram.usernames[66] = "Spammer"
        await harness.command("/ban @spammer quảng cáo", user_id=7)
        assert harness.telegram.sent("banChatMember")[0]["user_id"] == 66
    finally:
        await harness.app.shutdown()
