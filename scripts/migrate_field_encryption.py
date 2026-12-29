"""Mã hóa dữ liệu cũ trong MongoDB. Chạy lại nhiều lần không mã hóa chồng.

CẢNH BÁO: hãy backup database (mongodump) trước khi chạy thật.
Ví dụ: python scripts/migrate_field_encryption.py --dry-run
       python scripts/migrate_field_encryption.py --yes
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402
from pymongo import AsyncMongoClient  # noqa: E402

from services.database_service import DatabaseService  # noqa: E402


async def run(dry_run: bool, yes: bool) -> int:
    load_dotenv()
    uri = os.getenv("MONGODB_URI", "").strip()
    key = os.getenv("DATA_ENCRYPTION_KEY", "").strip()
    database = os.getenv("MONGODB_DATABASE", "check_showbot").strip() or "check_showbot"
    if not uri or not key:
        print("Thiếu MONGODB_URI hoặc DATA_ENCRYPTION_KEY.", file=sys.stderr)
        return 2
    print("CẢNH BÁO: hãy backup database trước khi mã hóa dữ liệu thật.")
    if not dry_run and not yes:
        print("Chưa ghi gì. Chạy lại với --yes để mã hóa thật, hoặc --dry-run để xem trước.")
        return 1
    client = AsyncMongoClient(uri, tz_aware=True)
    try:
        service = DatabaseService(client[database], key)
        if not dry_run:
            await service.ensure_indexes()
        stats = await service.encrypt_existing_data(dry_run=dry_run)
    finally:
        await client.close()
    for name, count in stats.items():
        if count:
            print(f"{name}: {count} bản ghi {'sẽ mã hóa' if dry_run else 'đã mã hóa'}")
    print("Xong.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Chỉ đếm, không ghi database")
    parser.add_argument("--yes", action="store_true", help="Xác nhận đã backup và cho phép ghi")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(args.dry_run, args.yes)))


if __name__ == "__main__":
    main()
