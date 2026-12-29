from types import SimpleNamespace

import pytest
from pymongo.errors import ConnectionFailure
from telegram.error import NetworkError

import bot
import utils.network as network
from utils.network import retry_network_call


@pytest.mark.asyncio
async def test_retry_network_call_recovers_after_temporary_telegram_error(monkeypatch):
    calls = 0
    sleeps = []

    async def flaky_operation():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise NetworkError("temporary disconnect")
        return "ok"

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(network.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(network.random, "uniform", lambda low, high: low)

    result = await retry_network_call(
        flaky_operation, label="test", max_attempts=3, initial_delay=1, max_delay=4
    )

    assert result == "ok"
    assert calls == 2
    assert sleeps == [0.8]


@pytest.mark.asyncio
async def test_retry_network_call_does_not_retry_non_network_errors(monkeypatch):
    calls = 0

    async def invalid_operation():
        nonlocal calls
        calls += 1
        raise ValueError("invalid configuration")

    async def unexpected_sleep(_seconds):
        pytest.fail("Không được sleep hoặc retry lỗi cấu hình")

    monkeypatch.setattr(network.asyncio, "sleep", unexpected_sleep)

    with pytest.raises(ValueError, match="invalid configuration"):
        await retry_network_call(invalid_operation, label="test", max_attempts=None)
    assert calls == 1


@pytest.mark.asyncio
async def test_connect_database_retries_temporary_mongo_connection_failure(monkeypatch):
    calls = 0
    sleeps = []
    expected = (object(), object())

    async def flaky_database(_settings):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionFailure("temporary MongoDB disconnect")
        return expected

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(bot, "create_database", flaky_database)
    monkeypatch.setattr(network.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(network.random, "uniform", lambda low, high: low)

    result = await bot.connect_database(SimpleNamespace())

    assert result == expected
    assert calls == 2
    assert sleeps == [1.6]


@pytest.mark.asyncio
async def test_connect_database_fails_fast_on_non_network_error(monkeypatch):
    calls = 0

    async def invalid_database(_settings):
        nonlocal calls
        calls += 1
        raise ValueError("invalid MongoDB URI")

    monkeypatch.setattr(bot, "create_database", invalid_database)

    with pytest.raises(ValueError, match="invalid MongoDB URI"):
        await bot.connect_database(SimpleNamespace())
    assert calls == 1
