"""MongoDB-semantics integration tests for kick/ban cleanup.

The async adapter delegates query/update/delete operations to mongomock's real
collection matcher. It exercises the DatabaseService end-to-end without opening
an Atlas connection or requiring mongod; mongomock is an emulator, not a server.
"""
from datetime import datetime, timedelta, timezone

import mongomock
import pytest

from services.database_service import DatabaseService


class AsyncCollectionAdapter:
    """Small async facade over a mongomock collection used by DatabaseService."""

    def __init__(self, collection):
        self.collection = collection

    async def find_one(self, *args, **kwargs):
        return self.collection.find_one(*args, **kwargs)

    async def update_one(self, *args, **kwargs):
        return self.collection.update_one(*args, **kwargs)

    async def delete_many(self, *args, **kwargs):
        return self.collection.delete_many(*args, **kwargs)

    async def delete_one(self, *args, **kwargs):
        return self.collection.delete_one(*args, **kwargs)


class AsyncDatabaseAdapter:
    def __init__(self, database):
        self.database = database
        self.collections = {}

    def __getitem__(self, name):
        if name not in self.collections:
            self.collections[name] = AsyncCollectionAdapter(self.database[name])
        return self.collections[name]


@pytest.mark.asyncio
async def test_kickban_cleanup_uses_mongo_query_semantics_and_preserves_unrelated_data():
    client = mongomock.MongoClient(tz_aware=True)
    mongo = client["check_showbot_cleanup_test"]
    database = AsyncDatabaseAdapter(mongo)
    service = DatabaseService(database, "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")

    group_id, user_id = -100123, 456
    cutoff = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    old = cutoff - timedelta(days=2)
    new = cutoff + timedelta(seconds=1)

    mongo["verification"].insert_many([
        {"_id": "verification-old", "group_id": group_id, "user_id": user_id,
         "verification_status": "pending", "joined_at": old},
        # Legacy rows without joined_at are intentionally included by the cleanup query.
        {"_id": "verification-legacy", "group_id": group_id, "user_id": user_id,
         "verification_status": "pending"},
        {"_id": "verification-new", "group_id": group_id, "user_id": user_id,
         "verification_status": "pending", "joined_at": new},
        {"_id": "verification-other-user", "group_id": group_id, "user_id": 999,
         "verification_status": "pending", "joined_at": old},
        {"_id": "verification-other-group", "group_id": -100999, "user_id": user_id,
         "verification_status": "pending", "joined_at": old},
    ])
    mongo["warnings"].insert_many([
        {"_id": "warning-old", "group_id": group_id, "user_id": user_id,
         "warning_count": 2, "updated_at": old},
        # Legacy warning documents without updated_at are also included.
        {"_id": "warning-legacy", "group_id": group_id, "user_id": user_id,
         "warning_count": 1},
        {"_id": "warning-new", "group_id": group_id, "user_id": user_id,
         "warning_count": 1, "updated_at": new},
        {"_id": "warning-other-user", "group_id": group_id, "user_id": 999,
         "warning_count": 1, "updated_at": old},
        {"_id": "warning-other-group", "group_id": -100999, "user_id": user_id,
         "warning_count": 1, "updated_at": old},
    ])
    mongo["users"].insert_one({"_id": "user-profile", "user_id": user_id, "first_name": "Kept"})
    mongo["whitelist"].insert_one({"_id": "whitelist-entry", "group_id": group_id, "user_id": user_id})
    mongo["verification_preferences"].insert_one(
        {"_id": "reminder-preference", "group_id": group_id, "user_id": user_id, "reminder_minutes": 15}
    )
    mongo["kick_recovery"].insert_many([
        {"_id": "terminal-recovery", "request_id": "request-1", "status": "completed"},
        {"_id": "active-recovery", "request_id": "request-1", "status": "processing"},
        {"_id": "other-terminal-recovery", "request_id": "request-2", "status": "completed"},
    ])

    event_id = "manual-kick:request-1"
    await service.enqueue_kickban_history(
        event_id=event_id,
        group_id=group_id,
        user_id=user_id,
        action="kick",
        reason="Đủ ngưỡng cảnh cáo",
        actor_id=7,
        source="bot_command",
        occurred_at=cutoff,
        details={"kick_request_id": "request-1"},
        cleanup_ready=True,
    )

    assert await service.purge_kickban_history_event(event_id) is True

    assert {row["_id"] for row in mongo["verification"].find()} == {
        "verification-new", "verification-other-user", "verification-other-group",
    }
    assert {row["_id"] for row in mongo["warnings"].find()} == {
        "warning-new", "warning-other-user", "warning-other-group",
    }
    assert mongo["users"].count_documents({"user_id": user_id}) == 1
    assert mongo["whitelist"].count_documents({"group_id": group_id, "user_id": user_id}) == 1
    assert mongo["verification_preferences"].count_documents(
        {"group_id": group_id, "user_id": user_id}
    ) == 1

    # Only the terminal recovery record for this kick request is disposable.
    assert mongo["kick_recovery"].count_documents({"_id": "terminal-recovery"}) == 0
    assert mongo["kick_recovery"].count_documents({"_id": "active-recovery"}) == 1
    assert mongo["kick_recovery"].count_documents({"_id": "other-terminal-recovery"}) == 1

    # The minimal history remains and records that cleanup reached its terminal state.
    history = mongo["kickban_history"].find_one({"event_id": event_id})
    assert history["action"] == "kick"
    assert history["reason"].startswith("v1:")
    assert service._crypto.decrypt("kickban_history", "reason", "text", history["reason"]) == "Đủ ngưỡng cảnh cáo"
    assert history["cleanup_ready"] is True
    assert history["cleanup_status"] == "completed"
    assert "cleanup_completed_at" in history

    # Replaying the completed cleanup is harmless and does not delete the history.
    assert await service.purge_kickban_history_event(event_id) is False
    assert mongo["kickban_history"].count_documents({"event_id": event_id}) == 1

    client.close()


@pytest.mark.asyncio
async def test_moderator_updates_are_atomic_idempotent_and_group_scoped():
    client = mongomock.MongoClient(tz_aware=True)
    mongo = client["check_showbot_moderator_test"]
    service = DatabaseService(AsyncDatabaseAdapter(mongo), "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")

    await service.change_moderator(-1001, 41, add=True)
    await service.change_moderator(-1001, 41, add=True)
    await service.change_moderator(-1001, 42, add=True)
    await service.change_moderator(-1001, 41, add=False)

    current_group = mongo["group_settings"].find_one({"group_id": -1001})
    assert current_group["moderators"] == [42]

    # Removal also tolerates legacy string-form IDs written before normalization.
    mongo["group_settings"].insert_one({"group_id": -1002, "moderators": ["43"]})
    await service.change_moderator(-1002, 43, add=False)
    legacy_group = mongo["group_settings"].find_one({"group_id": -1002})
    assert legacy_group["moderators"] == []

    # Same user ID in a different group is never modified by the first group's action.
    mongo["group_settings"].insert_one({"group_id": -1003, "moderators": [41]})
    await service.change_moderator(-1001, 41, add=False)
    assert mongo["group_settings"].find_one({"group_id": -1003})["moderators"] == [41]

    client.close()
