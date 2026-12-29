from __future__ import annotations

import hmac
import logging

from aiohttp import web
from telegram import Update

logger = logging.getLogger(__name__)


def build_http_app(application, db, settings) -> web.Application:
    http_app = web.Application(client_max_size=1_000_000)

    async def health(_request: web.Request) -> web.Response:
        try:
            await db.ping()
        except Exception:
            return web.json_response({"status": "degraded"}, status=503)
        return web.json_response({"status": "ok"})

    async def telegram_webhook(request: web.Request) -> web.Response:
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        expected = settings.webhook_secret or ""
        if not hmac.compare_digest(supplied, expected):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            await db.ping()
        except Exception:
            logger.exception("MongoDB không sẵn sàng; webhook update chưa được nhận")
            return web.json_response({"error": "temporarily unavailable"}, status=503)
        try:
            payload = await request.json()
            update = Update.de_json(payload, application.bot)
            if update is None:
                return web.json_response({"error": "invalid update"}, status=400)
            application.update_queue.put_nowait(update)
        except (ValueError, TypeError):
            return web.json_response({"error": "invalid json"}, status=400)
        except Exception:
            logger.exception("Không thể nhận update webhook")
            return web.json_response({"error": "temporarily unavailable"}, status=503)
        return web.Response(status=200)

    http_app.router.add_get("/healthz", health)
    http_app.router.add_post(settings.webhook_path, telegram_webhook)
    return http_app
