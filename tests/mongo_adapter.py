"""Facade async mỏng trên mongomock để chạy DatabaseService bằng truy vấn Mongo thật."""
import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import mongomock
from pymongo import AsyncMongoClient, MongoClient

from services.database_service import DatabaseService


class AsyncCursor:
    def __init__(self, cursor, collection=None, query=None):
        self.cursor, self.collection, self.query = cursor, collection, query

    def collation(self, _collation):
        # mongomock không có collation: giả lập so khớp chuỗi không phân biệt hoa thường.
        query = {key: {"$regex": f"^{re.escape(value)}$", "$options": "i"} if isinstance(value, str) else value
                 for key, value in self.query.items()}
        self.cursor = self.collection.find(query)
        return self

    def sort(self, key, direction=None):
        self.cursor = self.cursor.sort(key, direction) if direction is not None else self.cursor.sort(key)
        return self

    def limit(self, value):
        self.cursor = self.cursor.limit(value)
        return self

    async def to_list(self, length=None):
        return list(self.cursor)[:length]


class AsyncCollection:
    def __init__(self, collection):
        self.collection = collection

    def __getattr__(self, name):
        target = getattr(self.collection, name)

        async def call(*args, **kwargs):
            return target(*args, **kwargs)

        return call

    async def bulk_write(self, operations, ordered=True):
        # mongomock chưa nhận tham số `sort` của pymongo mới nên chạy từng UpdateOne.
        upserted = modified = 0
        for op in operations:
            result = self.collection.update_one(op._filter, op._doc, upsert=op._upsert)
            upserted += result.upserted_id is not None
            modified += result.modified_count
        return SimpleNamespace(upserted_count=upserted, modified_count=modified)

    def find(self, *args, **kwargs):
        return AsyncCursor(self.collection.find(*args, **kwargs), self.collection, args[0] if args else {})

    async def aggregate(self, *args, **kwargs):
        return AsyncCursor(iter(list(self.collection.aggregate(*args, **kwargs))))


class AsyncDatabase:
    def __init__(self, database):
        self.database, self.cache = database, {}

    def __getitem__(self, name):
        return self.cache.setdefault(name, AsyncCollection(self.database[name]))


TEST_ENCRYPTION_KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


def make_service(name="adapter_test"):
    """Mặc định dùng mongomock; đặt REAL_MONGO_URI để chạy cùng bộ test trên MongoDB thật (database bị xóa trước)."""
    uri = os.getenv("REAL_MONGO_URI")
    if not uri:
        mongo = mongomock.MongoClient(tz_aware=True)[name]
        return DatabaseService(AsyncDatabase(mongo), TEST_ENCRYPTION_KEY), mongo
    name = f"showbot_test_{name}"
    sync = MongoClient(uri, tz_aware=True)
    sync.drop_database(name)

    async def create_indexes():
        async with AsyncMongoClient(uri, tz_aware=True) as client:
            await DatabaseService(client[name], TEST_ENCRYPTION_KEY).ensure_indexes()

    with ThreadPoolExecutor(1) as pool:
        pool.submit(asyncio.run, create_indexes()).result()
    return DatabaseService(AsyncMongoClient(uri, tz_aware=True)[name], TEST_ENCRYPTION_KEY), sync[name]
