from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from services.webhook_service import build_http_app


@pytest.mark.asyncio
async def test_health_check_reports_mongodb_state():
    db = SimpleNamespace(ping=AsyncMock(return_value=True))
    settings = SimpleNamespace(webhook_secret="secret", webhook_path="/tg")
    application = SimpleNamespace(bot=object(), update_queue=SimpleNamespace(put_nowait=lambda update: None))
    client = TestClient(TestServer(build_http_app(application, db, settings)))
    await client.start_server()
    response = await client.get("/healthz")
    assert response.status == 200
    assert (await response.json())["status"] == "ok"
    await client.close()


@pytest.mark.asyncio
async def test_webhook_rejects_invalid_secret():
    db = SimpleNamespace(ping=AsyncMock(return_value=True))
    settings = SimpleNamespace(webhook_secret="secret", webhook_path="/tg")
    application = SimpleNamespace(bot=object(), update_queue=SimpleNamespace(put_nowait=lambda update: None))
    client = TestClient(TestServer(build_http_app(application, db, settings)))
    await client.start_server()
    response = await client.post("/tg", json={}, headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"})
    assert response.status == 401
    await client.close()


@pytest.mark.asyncio
async def test_webhook_does_not_acknowledge_when_database_is_unavailable():
    db = SimpleNamespace(ping=AsyncMock(side_effect=ConnectionError("offline")))
    settings = SimpleNamespace(webhook_secret="secret", webhook_path="/tg")
    application = SimpleNamespace(bot=object(), update_queue=SimpleNamespace(put_nowait=lambda update: None))
    client = TestClient(TestServer(build_http_app(application, db, settings)))
    await client.start_server()
    response = await client.post("/tg", json={}, headers={"X-Telegram-Bot-Api-Secret-Token": "secret"})
    assert response.status == 503
    await client.close()
