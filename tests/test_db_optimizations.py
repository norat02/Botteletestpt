from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.database_service import DatabaseService


def make_service():
    collections = {}

    class FakeDb(dict):
        def __missing__(self, name):
            collections[name] = MagicMock()
            return collections[name]

    return DatabaseService(FakeDb(), "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="), collections


@pytest.mark.asyncio
async def test_get_settings_existing_group_uses_single_query():
    service, _ = make_service()
    service.group_settings.find_one = AsyncMock(return_value={"group_id": -1, "warning_limit": 5})
    service.group_settings.update_one = AsyncMock()

    result = await service.get_settings(-1, {"warning_limit": 3, "verification_hours": 24})

    assert result["warning_limit"] == 5 and result["verification_hours"] == 24
    service.group_settings.find_one.assert_awaited_once()
    service.group_settings.update_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_settings_creates_defaults_when_missing():
    service, _ = make_service()
    service.group_settings.find_one = AsyncMock(side_effect=[None, {"group_id": -1, "warning_limit": 3}])
    service.group_settings.update_one = AsyncMock()

    result = await service.get_settings(-1, {"warning_limit": 3})

    assert result["warning_limit"] == 3
    service.group_settings.update_one.assert_awaited_once()


@pytest.mark.asyncio
async def test_remove_warning_is_one_atomic_operation():
    service, _ = make_service()
    service.warnings.find_one_and_update = AsyncMock(return_value={"warning_count": 1})
    service.warnings.find_one = AsyncMock()
    service.warnings.update_one = AsyncMock()

    assert await service.remove_warning(-1, 9) == 1
    service.warnings.find_one.assert_not_awaited()
    service.warnings.update_one.assert_not_awaited()

    service.warnings.find_one_and_update = AsyncMock(return_value=None)
    assert await service.remove_warning(-1, 9) == 0


@pytest.mark.asyncio
async def test_stats_awaits_aggregate_like_the_real_async_driver():
    service, _ = make_service()
    service.verification.count_documents = AsyncMock(side_effect=[4, 2, 1])
    cursor = SimpleNamespace(to_list=AsyncMock(return_value=[{"total": 6}]))
    service.warnings.aggregate = AsyncMock(return_value=cursor)  # coroutine, như AsyncCollection

    values = await service.stats(-1)

    assert values == {"verified": 4, "pending": 2, "kicked": 1, "warnings": 6,
                      "verification_successes": 4}
