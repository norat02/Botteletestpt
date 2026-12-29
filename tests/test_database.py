from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.database_service import DatabaseService

KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


class FakeCollection:
    def __init__(self, existing=None, modified_count=1):
        self.existing = existing
        self.modified_count = modified_count
        self.last_filter = None
        self.last_update = None
        self.last_find_filter = None
        self.last_projection = None
        self.indexes = []
        self.deleted_many = []
        self.deleted_one = []
        self.find_results = []

    async def create_index(self, keys, **kwargs):
        self.indexes.append((keys, kwargs))

    async def update_one(self, query, update, upsert=False):
        self.last_filter, self.last_update = query, update
        return SimpleNamespace(modified_count=self.modified_count)

    async def find_one(self, query, projection=None, **kwargs):
        self.last_find_filter = query
        self.last_projection = projection
        return self.existing

    async def insert_one(self, document):
        self.inserted = document
        return SimpleNamespace(inserted_id="id")

    async def delete_many(self, query):
        self.deleted_many.append(query)
        return SimpleNamespace(deleted_count=1)

    async def delete_one(self, query):
        self.deleted_one.append(query)
        return SimpleNamespace(deleted_count=1)

    def find(self, query, projection=None):
        self.last_find_filter = query
        self.last_projection = projection
        return FakeCursor(self.find_results)


class FakeCursor:
    def __init__(self, results):
        self.results = results
        self.sort_value = None
        self.limit_value = None

    def sort(self, key, direction):
        self.sort_value = (key, direction)
        return self

    def limit(self, limit):
        self.limit_value = limit
        return self

    async def to_list(self, length=None):
        return self.results[:length]


class FakeDatabase:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        self.collections.setdefault(name, FakeCollection())
        return self.collections[name]


@pytest.mark.asyncio
async def test_reminder_scheduler_indexes_cover_due_time_and_group_user_preference():
    database = FakeDatabase()
    service = DatabaseService(database, KEY)

    await service.ensure_indexes()

    verification_indexes = [keys for keys, _ in database.collections["verification"].indexes]
    preference_indexes = database.collections["verification_preferences"].indexes
    assert [("verification_status", 1), ("reminder_at", 1), ("kick_status", 1)] in verification_indexes
    assert preference_indexes == [(
        [("group_id", 1), ("user_id", 1)], {"unique": True}
    )]
    history_indexes = database.collections["kickban_history"].indexes
    assert ([("event_id", 1)], {"unique": True}) in history_indexes
    assert ([("group_id", 1), ("timestamp", -1)], {}) in history_indexes


@pytest.mark.asyncio
async def test_verify_query_is_scoped_to_group_user_and_original_deadline():
    database = FakeDatabase()
    service = DatabaseService(database, KEY)
    sent_at = datetime.now(timezone.utc)
    assert await service.verify_member(-1001, 42, "photo", sent_at)
    query = database.collections["verification"].last_filter
    assert query["group_id"] == -1001
    assert query["user_id"] == 42
    assert query["verification_status"] == "pending"
    assert query["kick_status"]["$nin"] == ["executing", "completed", "exempt", "skipped_left", "protected_admin", "disabled"]
    assert query["joined_at"] == {"$lte": sent_at}
    assert query["deadline"] == {"$gte": sent_at}
    unset = database.collections["verification"].last_update["$unset"]
    assert "reminder_status" in unset
    assert "kick_phase" in unset


@pytest.mark.asyncio
async def test_unchanged_database_record_does_not_claim_verification():
    database = FakeDatabase()
    database.collections["verification"] = FakeCollection(modified_count=0)
    service = DatabaseService(database, KEY)
    assert not await service.verify_member(5, 9, "video", datetime.now(timezone.utc))


@pytest.mark.asyncio
async def test_finish_expiration_reports_if_fencing_claim_was_lost():
    database = FakeDatabase()
    database.collections["verification"] = FakeCollection(modified_count=0)
    service = DatabaseService(database, KEY)

    assert not await service.finish_expiration(-100, 9, "stale-worker", "completed")
    assert database.collections["verification"].last_filter["claimed_by"] == "stale-worker"


@pytest.mark.asyncio
async def test_ambiguous_verification_write_reconciles_by_message_id():
    database = FakeDatabase()
    database.collections["verification"] = FakeCollection(
        existing={"verification_status": "verified", "verification_message_id": 501},
        modified_count=0,
    )
    service = DatabaseService(database, KEY)

    changed = await service.verify_member(
        5, 9, "photo", datetime.now(timezone.utc), message_id=501
    )

    assert changed
    assert database.collections["verification"].last_filter["verification_status"] == "pending"


@pytest.mark.asyncio
async def test_duplicate_join_with_pending_prompt_requests_delivery_recovery():
    existing = {
        "user_id": 9, "group_id": -100, "join_message_id": 77,
        "verification_status": "pending", "verification_prompt_status": "pending",
    }
    database = FakeDatabase()
    database.collections["verification"] = FakeCollection(existing=existing)
    service = DatabaseService(database, KEY)

    record, needs_prompt = await service.add_member_for_verification(
        user=SimpleNamespace(id=9, username=None, first_name="Test"),
        chat=SimpleNamespace(id=-100, title="group"), owner_id=None,
        hours=24, join_message_id=77,
    )

    assert record is existing
    assert needs_prompt


@pytest.mark.asyncio
async def test_event_id_log_uses_idempotent_upsert():
    database = FakeDatabase()
    service = DatabaseService(database, KEY)

    await service.log_action(
        group_id=-100, moderator_id=None, target_user_id=9,
        action="verification_success", event_id="verify:-100:9:501",
    )

    collection = database.collections["moderation_logs"]
    assert collection.last_filter == {"event_id": "verify:-100:9:501"}
    assert collection.last_update["$setOnInsert"]["event_id"] == "verify:-100:9:501"


@pytest.mark.asyncio
async def test_duplicate_pending_join_keeps_original_deadline():
    deadline = datetime.now(timezone.utc) + timedelta(hours=12)
    pending = {"user_id": 9, "group_id": -100, "verification_status": "pending",
               "kick_status": "pending", "join_message_id": 77, "deadline": deadline}
    database = FakeDatabase()
    database.collections["verification"] = FakeCollection(existing=pending)
    service = DatabaseService(database, KEY)
    user = SimpleNamespace(id=9, username="test", first_name="Test")
    chat = SimpleNamespace(id=-100, title="group")
    record, created = await service.add_member_for_verification(
        user=user, chat=chat, owner_id=None, hours=24, join_message_id=77
    )
    assert not created
    assert record["deadline"] == deadline


@pytest.mark.asyncio
async def test_new_verification_episode_resets_old_private_reminder_state():
    existing = {
        "user_id": 9, "group_id": -100, "verification_status": "verified",
        "kick_status": "not_required", "reminder_status": "sent",
        "reminder_claimed_by": "old-worker", "reminder_lease_until": datetime.now(timezone.utc),
    }
    database = FakeDatabase()
    collection = database.collections["verification"] = FakeCollection(existing=existing)
    service = DatabaseService(database, KEY)

    _, created = await service.add_member_for_verification(
        user=SimpleNamespace(id=9, username=None, first_name="Test"),
        chat=SimpleNamespace(id=-100, title="group"), owner_id=None, hours=24,
        join_message_id=78,
    )

    assert created
    update = collection.last_update
    assert update["$set"]["reminder_attempts"] == 0
    assert {"reminder_status", "reminder_claimed_by", "reminder_lease_until"} <= set(update["$unset"])


@pytest.mark.asyncio
@pytest.mark.parametrize("old_phase", ["ban_started", "unban_pending"])
async def test_new_verification_episode_clears_old_kick_state(old_phase):
    existing = {
        "user_id": 9, "group_id": -100, "verification_status": "verified",
        "kick_status": "completed", "kick_phase": old_phase, "attempts": 3,
        "verification_message_id": 501,
        "retry_at": datetime.now(timezone.utc), "processed_at": datetime.now(timezone.utc),
    }
    database = FakeDatabase()
    collection = database.collections["verification"] = FakeCollection(existing=existing)
    service = DatabaseService(database, KEY)

    _, created = await service.add_member_for_verification(
        user=SimpleNamespace(id=9, username=None, first_name="Test"),
        chat=SimpleNamespace(id=-100, title="group"), owner_id=None, hours=24,
        join_message_id=78,
    )

    assert created
    update = collection.last_update
    assert {"kick_phase", "processed_at", "retry_at", "verification_message_id"} <= set(update["$unset"])
    assert update["$set"]["kick_status"] == "pending"
    assert update["$set"]["attempts"] == 0


@pytest.mark.asyncio
async def test_due_verification_reminder_claim_is_deadline_scoped_and_leased():
    database = FakeDatabase()
    collection = database.collections["verification"] = FakeCollection()
    collection.find_one_and_update = AsyncMock(return_value={"group_id": -100, "user_id": 9})
    service = DatabaseService(database, KEY)

    result = await service.claim_due_verification_reminder("worker")

    assert result == {"group_id": -100, "user_id": 9}
    query, update = collection.find_one_and_update.await_args.args[:2]
    assert query["verification_status"] == "pending"
    assert set(query["reminder_at"]) == {"$lte"}
    assert isinstance(query["reminder_at"]["$lte"], datetime)
    assert query["deadline"]["$gt"] == query["reminder_at"]["$lte"]
    assert query["kick_status"]["$nin"] == [
        "disabled", "exempt", "completed", "skipped_left", "protected_admin"
    ]
    assert {"reminder_status": "sending", "reminder_claimed_by": "worker"}.items() <= update["$set"].items()
    assert update["$inc"]["reminder_attempts"] == 1


@pytest.mark.asyncio
async def test_reminder_finish_is_conditional_on_current_claim():
    database = FakeDatabase()
    collection = database.collections["verification"] = FakeCollection()
    service = DatabaseService(database, KEY)

    assert await service.finish_verification_reminder(-100, 9, "worker", "sent")

    assert collection.last_filter == {
        "group_id": -100, "user_id": 9,
        "reminder_status": "sending", "reminder_claimed_by": "worker",
    }
    assert collection.last_update["$set"]["reminder_status"] == "sent"


@pytest.mark.asyncio
async def test_reminder_preference_defaults_to_ten_and_is_scoped_to_group_user():
    database = FakeDatabase()
    prefs = database.collections["verification_preferences"] = FakeCollection()
    service = DatabaseService(database, KEY)

    assert await service.get_verification_reminder_minutes(-100, 9) == 10
    assert prefs.last_find_filter == {"group_id": -100, "user_id": 9}
    assert prefs.last_projection == {"reminder_minutes": 1}


@pytest.mark.asyncio
async def test_set_reminder_preference_updates_active_deadline_time():
    deadline = datetime.now(timezone.utc) + timedelta(hours=1)
    database = FakeDatabase()
    prefs = database.collections["verification_preferences"] = FakeCollection()
    prefs.update_one = AsyncMock(return_value=SimpleNamespace(modified_count=1))
    verification = database.collections["verification"] = FakeCollection(
        existing={"deadline": deadline}
    )
    verification.update_one = AsyncMock(return_value=SimpleNamespace(modified_count=1))
    service = DatabaseService(database, KEY)

    assert await service.set_verification_reminder_minutes(-100, 9, 15) == 15

    assert prefs.update_one.await_args.kwargs["upsert"] is True
    update = verification.update_one.await_args.args[1]
    assert update["$set"]["reminder_minutes"] == 15
    assert update["$set"]["reminder_at"] == deadline - timedelta(minutes=15)
    assert "reminder_status" in update["$unset"]


@pytest.mark.asyncio
async def test_set_reminder_preference_rejects_values_outside_one_to_sixty():
    service = DatabaseService(FakeDatabase(), KEY)

    with pytest.raises(ValueError, match="1 đến 60"):
        await service.set_verification_reminder_minutes(-100, 9, 61)


@pytest.mark.asyncio
async def test_same_preference_repairs_missing_reminder_at_without_clearing_sent_state():
    deadline = datetime.now(timezone.utc) + timedelta(minutes=45)
    database = FakeDatabase()
    prefs = database.collections["verification_preferences"] = FakeCollection(
        existing={"reminder_minutes": 15}
    )
    prefs.update_one = AsyncMock(return_value=SimpleNamespace(modified_count=1))
    verification = database.collections["verification"] = FakeCollection(
        existing={"deadline": deadline, "reminder_minutes": 15}
    )
    verification.update_one = AsyncMock(return_value=SimpleNamespace(modified_count=1))
    service = DatabaseService(database, KEY)

    assert await service.set_verification_reminder_minutes(-100, 9, 15) == 15

    update = verification.update_one.await_args.args[1]
    assert update["$set"]["reminder_at"] == deadline - timedelta(minutes=15)
    assert "reminder_status" not in update.get("$unset", {})


@pytest.mark.asyncio
async def test_legacy_reminder_backfill_is_bounded_to_maximum_preference_window():
    now = datetime.now(timezone.utc)
    database = FakeDatabase()
    verification = database.collections["verification"] = FakeCollection(existing={
        "group_id": -100, "user_id": 9, "deadline": now + timedelta(minutes=55),
        "verification_status": "pending",
    })
    verification.find_one_and_update = AsyncMock(return_value=None)
    service = DatabaseService(database, KEY)

    await service.claim_due_verification_reminder("worker")

    legacy_query = verification.last_find_filter
    window = legacy_query["deadline"]
    assert timedelta(minutes=59) < window["$lte"] - now <= timedelta(minutes=61)
    assert window["$lte"] - window["$gt"] == timedelta(minutes=60)
    assert legacy_query["reminder_at"] == {"$exists": False}
    assert verification.find_one_and_update.await_count == 2


@pytest.mark.asyncio
async def test_manual_kick_creation_is_idempotent_and_phase_is_lease_scoped():
    database = FakeDatabase()
    recovery = database.collections["kick_recovery"] = FakeCollection(
        existing={"request_id": "kick:99", "status": "processing"}
    )
    recovery.update_one = AsyncMock(return_value=SimpleNamespace(upserted_id="new-record", modified_count=1))
    service = DatabaseService(database, KEY)

    record, created = await service.start_manual_kick("kick:99", -100, 77)
    assert record["request_id"] == "kick:99"
    assert created
    start_query, start_update = recovery.update_one.await_args.args[:2]
    assert start_query == {"request_id": "kick:99"}
    assert start_update["$setOnInsert"]["phase"] == "ban_started"
    assert start_update["$setOnInsert"]["claimed_by"] == "kick:99"

    recovery.update_one = AsyncMock(return_value=SimpleNamespace(modified_count=1))
    assert await service.set_manual_kick_phase("kick:99", "kick:99", "unban_pending")
    phase_query = recovery.update_one.await_args.args[0]
    assert phase_query == {"request_id": "kick:99", "status": "processing", "claimed_by": "kick:99"}


@pytest.mark.asyncio
async def test_kickban_history_upserts_stable_event_before_cleanup():
    database = FakeDatabase()
    service = DatabaseService(database, KEY)
    now = datetime.now(timezone.utc)

    await service.enqueue_kickban_history(
        event_id="manual-kick:k1", group_id=-100, user_id=9, action="kick",
        reason="quá hạn", actor_id=7, source="bot_command", occurred_at=now,
        details={"kick_request_id": "k1"}, cleanup_ready=False,
    )

    history = database.collections["kickban_history"]
    assert history.last_filter == {"event_id": "manual-kick:k1"}
    saved = history.last_update["$setOnInsert"]
    assert saved["group_id"] == -100 and saved["user_id"] == 9
    assert saved["action"] == "kick" and saved["reason"].startswith("v1:")
    assert service._crypto.decrypt("kickban_history", "reason", "text", saved["reason"]) == "quá hạn"
    assert saved["cleanup_ready"] is False
    assert saved["event_id"] == "manual-kick:k1"


@pytest.mark.asyncio
async def test_purge_is_group_scoped_and_does_not_delete_newer_operational_state():
    database = FakeDatabase()
    service = DatabaseService(database, KEY)
    cutoff = datetime.now(timezone.utc)

    await service.purge_member_operational_data(-100, 9, cutoff)

    timestamp_fields = {"verification": "joined_at", "warnings": "updated_at"}
    for collection_name, timestamp_field in timestamp_fields.items():
        query = database.collections[collection_name].deleted_many[0]
        assert query["group_id"] == -100
        assert query["user_id"] == 9
        assert query["$or"][0][timestamp_field]["$lte"] == cutoff
    assert database.collections["users"].deleted_one == []
    assert database.collections["whitelist"].deleted_many == []
    assert database.collections["verification_preferences"].deleted_many == []


@pytest.mark.asyncio
async def test_list_kickban_history_is_group_scoped_and_bounded():
    database = FakeDatabase()
    history = database.collections["kickban_history"] = FakeCollection()
    history.find_results = [{"user_id": i} for i in range(60)]
    service = DatabaseService(database, KEY)

    result = await service.list_kickban_history(-100, 200)

    assert len(result) == 50
    assert history.last_find_filter == {"group_id": -100}
    assert history.find_results[0] == result[0]
