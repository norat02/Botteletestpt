"""Kiểm tra truy vấn Mongo thật (qua mongomock) cho hủy lịch và thu hồi."""
from datetime import datetime, timedelta, timezone

import mongomock
import pytest

from services.database_service import DatabaseService


class Cursor:
    def __init__(self, cursor):
        self.cursor = cursor

    def sort(self, key, direction):
        self.cursor = self.cursor.sort(key, direction)
        return self

    def limit(self, value):
        self.cursor = self.cursor.limit(value)
        return self

    async def to_list(self, length=None):
        return list(self.cursor)[:length]


class AsyncCollection:
    def __init__(self, collection):
        self.collection = collection

    async def insert_one(self, *a, **k):
        return self.collection.insert_one(*a, **k)

    async def find_one(self, *a, **k):
        return self.collection.find_one(*a, **k)

    async def find_one_and_update(self, *a, **k):
        return self.collection.find_one_and_update(*a, **k)

    async def update_one(self, *a, **k):
        return self.collection.update_one(*a, **k)

    def find(self, *a, **k):
        return Cursor(self.collection.find(*a, **k))


class AsyncDatabase:
    def __init__(self, database):
        self.database, self.cache = database, {}

    def __getitem__(self, name):
        return self.cache.setdefault(name, AsyncCollection(self.database[name]))


def make_service():
    mongo = mongomock.MongoClient(tz_aware=True)["sendto_db_test"]
    return DatabaseService(AsyncDatabase(mongo), "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="), mongo


RUN_AT = datetime.now(timezone.utc) + timedelta(hours=1)


async def schedule(service, owner_id=7, **kw):
    return (await service.create_send_schedule(
        owner_id=owner_id, source_chat_id=7, message_ids=[1], group_ids=[-1], run_at=RUN_AT, **kw))["_id"]


@pytest.mark.asyncio
async def test_schedule_stores_options_and_only_pending_own_schedule_can_be_cancelled():
    service, mongo = make_service()
    pending = await schedule(service, pin=True, silent=True)
    processing = await schedule(service)
    mongo["send_schedules"].update_one({"_id": processing}, {"$set": {"status": "processing"}})
    foreign = await schedule(service, owner_id=99)

    assert mongo["send_schedules"].find_one({"_id": pending})["pin"] is True
    assert mongo["send_schedules"].find_one({"_id": pending})["silent"] is True
    assert await service.cancel_send_schedule(7, foreign) is False      # của người khác
    assert await service.cancel_send_schedule(7, processing) is False   # worker đã nhận
    assert await service.cancel_send_schedule(7, pending) is True
    assert await service.cancel_send_schedule(7, pending) is False      # đã hủy rồi
    assert mongo["send_schedules"].find_one({"_id": pending})["status"] == "cancelled"
    assert mongo["send_schedules"].find_one({"_id": foreign})["status"] == "pending"
    # worker không còn nhặt lịch đã hủy
    assert (await service.claim_due_send_schedule("w") or {}).get("_id") != pending


ITEMS = [{"group_id": -1, "group_name": "A", "message_ids": [5], "pinned": False},
         {"group_id": -2, "group_name": "B", "message_ids": [6], "pinned": False}]


@pytest.mark.asyncio
async def test_recall_can_only_be_claimed_once_at_a_time_and_only_by_owner():
    service, _ = make_service()
    dispatch = await service.create_send_dispatch(owner_id=7, items=ITEMS, source="now")

    assert await service.claim_dispatch_recall(99, dispatch) is None
    claimed = await service.claim_dispatch_recall(7, dispatch)
    assert claimed["status"] == "recalling"
    assert await service.claim_dispatch_recall(7, dispatch) is None


@pytest.mark.asyncio
async def test_partial_recall_can_be_retried_for_remaining_groups_only():
    service, _ = make_service()
    dispatch = await service.create_send_dispatch(owner_id=7, items=ITEMS, source="now")
    await service.claim_dispatch_recall(7, dispatch)

    assert await service.finish_dispatch_recall(dispatch, [-1]) == "recall_partial"
    retry = await service.claim_dispatch_recall(7, dispatch)
    assert [i["group_id"] for i in retry["items"] if not i["recalled"]] == [-2]

    assert await service.finish_dispatch_recall(dispatch, [-2]) == "recalled"
    assert await service.claim_dispatch_recall(7, dispatch) is None


@pytest.mark.asyncio
async def test_history_lists_newest_first_for_the_owner_only():
    service, mongo = make_service()
    first = await service.create_send_dispatch(owner_id=7, items=ITEMS, source="now")
    await service.create_send_dispatch(owner_id=99, items=ITEMS, source="now")
    second = await service.create_send_dispatch(owner_id=7, items=ITEMS[:1], source="scheduled")
    # mongomock làm tròn mili giây nên đặt mốc thời gian rõ ràng để thứ tự không phụ thuộc tốc độ chạy.
    base = datetime(2030, 1, 1, tzinfo=timezone.utc)
    mongo["send_dispatches"].update_one({"_id": first}, {"$set": {"created_at": base}})
    mongo["send_dispatches"].update_one({"_id": second}, {"$set": {"created_at": base + timedelta(hours=1)}})

    rows = await service.list_send_dispatches(7, 5)

    assert [r["_id"] for r in rows] == [second, first]
