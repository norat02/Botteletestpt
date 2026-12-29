from __future__ import annotations

from pymongo import AsyncMongoClient

from config import Settings
from services.database_service import DatabaseService


async def create_database(settings: Settings) -> tuple[AsyncMongoClient, DatabaseService]:
    """Create one AsyncMongoClient for the application's single event loop."""
    client = AsyncMongoClient(
        settings.mongodb_uri,
        serverSelectionTimeoutMS=10_000,
        connectTimeoutMS=10_000,
        socketTimeoutMS=20_000,
        retryWrites=True,
        retryReads=True,
        waitQueueTimeoutMS=10_000,
        tz_aware=True,
    )
    try:
        await client.admin.command("ping")
        db = client[settings.mongodb_database]
        service = DatabaseService(db, settings.data_encryption_key)
        await service.ensure_indexes()
        return client, service
    except BaseException:
        await client.close()
        raise
