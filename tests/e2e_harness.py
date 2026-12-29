"""Chạy bot thật (PTB Application + handler thật + MongoDB giả lập) với transport Telegram giả."""
import datetime as dt
import inspect
import json

from telegram import ChatMemberAdministrator, Update
from telegram.ext import ApplicationBuilder
from telegram.request import BaseRequest

import bot as bot_module
from utils.concurrency import PerChatUpdateProcessor
from config import Settings
from tests.mongo_adapter import make_service

OWNER_ID = 7
BOT_USER = {"id": 999, "is_bot": True, "first_name": "Bot", "username": "check_bot",
            "can_read_all_group_messages": False}


def admin_payload(user, **flags):
    """Dựng ChatMemberAdministrator đủ trường bắt buộc, mặc định mọi quyền = True."""
    payload = {"status": "administrator", "user": user}
    for name, param in inspect.signature(ChatMemberAdministrator.__init__).parameters.items():
        if name.startswith(("can_", "is_")) and param.default is inspect.Parameter.empty:
            payload[name] = flags.get(name, True)
    payload.update({k: v for k, v in flags.items() if k not in payload})
    return payload


class FakeTelegram(BaseRequest):
    """Ghi lại mọi lời gọi Bot API và trả lời kiểu Telegram."""

    def __init__(self):
        self.calls = []
        self.member_status = {}  # (chat_id, user_id) -> status
        self.fail = {}           # method -> Exception cần raise
        self.reject = None       # callable(name, params) -> Exception | None, từ chối theo nội dung
        self.admin_flags = {}    # quyền của bot khi là administrator
        self.usernames = {}      # user_id -> username hiện tại trên Telegram
        self.owner_name = "Chủ Nhóm"
        self.extra_admins = []   # quản trị viên bổ sung (dict user) trả về bởi getChatAdministrators

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    @property
    def read_timeout(self):
        return 5.0

    def sent(self, method="sendMessage"):
        return [params for name, params in self.calls if name == method]

    async def do_request(self, url, method, request_data=None, read_timeout=None, write_timeout=None,
                         connect_timeout=None, pool_timeout=None):
        name = url.rsplit("/", 1)[-1]
        params = dict(request_data.parameters) if request_data else {}
        self.calls.append((name, params))
        if name in self.fail:
            raise self.fail[name]
        if self.reject and (error := self.reject(name, params)):
            raise error
        if name == "getMe":
            result = BOT_USER
        elif name in {"sendMessage", "copyMessage"}:
            result = {"message_id": 5000 + len(self.calls), "date": int(dt.datetime.now().timestamp()),
                      "chat": {"id": int(params["chat_id"]), "type": "supergroup", "title": "G"},
                      "text": params.get("text", "x")}
            if name == "copyMessage":
                result = {"message_id": 6000 + len(self.calls)}
        elif name == "getChat":
            result = {"id": int(params["chat_id"]), "type": "supergroup", "title": "G",
                      "permissions": {"can_send_messages": True, "can_send_photos": True, "can_send_videos": True,
                                      "can_send_other_messages": True}}
        elif name == "getChatAdministrators":
            result = [{"status": "creator", "is_anonymous": False,
                       "user": {"id": OWNER_ID, "is_bot": False, "first_name": self.owner_name}}]
            result += [admin_payload(user) for user in self.extra_admins]
        elif name == "getChatMember":
            status = self.member_status.get((int(params["chat_id"]), int(params["user_id"])), "member")
            user = {"id": int(params["user_id"]), "is_bot": False, "first_name": "U"}
            if int(params["user_id"]) in self.usernames:
                user["username"] = self.usernames[int(params["user_id"])]
            if status == "administrator":
                result = admin_payload(user, **self.admin_flags)
            else:
                result = {"status": status, "user": user}
            if status == "restricted":
                result.update(is_member=True, until_date=0)
        else:
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()


def make_settings(**overrides):
    values = dict(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", mongodb_uri="x", mongodb_database="x",
        bot_name="tutienbotpttsh", bot_language="vi", owner_id=OWNER_ID, verification_enabled=True,
        verification_hours=24, warning_limit=3, verification_grace_seconds=0, port=8080,
        webhook_url=None, webhook_secret=None, webhook_path="telegram", scheduler_interval_seconds=30,
        log_level="INFO", data_encryption_key="MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
    )
    values.update(overrides)
    return Settings(**values)


class Harness:
    def __init__(self, application, telegram, db, mongo):
        self.app, self.telegram, self.db, self.mongo = application, telegram, db, mongo
        self._update_ids = iter(range(1, 10**9))   # update_id thật luôn duy nhất

    def _next_id(self):
        return next(self._update_ids)

    async def send(self, **message):
        """Đưa một tin nhắn (dict kiểu Telegram) qua toàn bộ handler của bot."""
        base = {"message_id": 100 + len(self.telegram.calls), "date": int(dt.datetime.now().timestamp()),
                "chat": {"id": -1001, "type": "supergroup", "title": "Nhóm Test"},
                "from": {"id": 42, "is_bot": False, "first_name": "Tester", "username": "tester"}}
        update = Update.de_json({"update_id": self._next_id(), "message": {**base, **message}}, self.app.bot)
        await self.app.process_update(update)

    async def join(self, user_id=42, name="Tester", chat_id=-1001, **user_fields):
        user = {"id": user_id, "is_bot": False, "first_name": name, **user_fields}
        chat = {"id": chat_id, "type": "supergroup", "title": f"Nhóm {chat_id}"}
        await self.send(new_chat_members=[user], chat=chat, **{"from": user})

    async def chat_member(self, old, new, user_id=42, chat_id=-1001):
        user = {"id": user_id, "is_bot": False, "first_name": "Tester"}
        event = {"chat": {"id": chat_id, "type": "supergroup", "title": "Nhóm Test"}, "from": user,
                 "date": int(dt.datetime.now().timestamp()),
                 "old_chat_member": self._member_payload(old, user),
                 "new_chat_member": self._member_payload(new, user)}
        await self.app.process_update(Update.de_json({"update_id": self._next_id(), "chat_member": event}, self.app.bot))

    @staticmethod
    def _member_payload(status, user):
        if status == "administrator":
            return admin_payload(user)
        if status == "kicked":
            return {"status": status, "user": user, "until_date": 0}
        return {"status": status, "user": user}

    async def command(self, text, *, reply_to=None, user_id=42, chat_type="supergroup", chat_id=-1001,
                      message_id=None):
        """Gõ một lệnh (kèm reply tùy chọn) như người dùng thật."""
        length = len(text.split()[0])
        extra = {"text": text, "entities": [{"type": "bot_command", "offset": 0, "length": length}],
                 "chat": {"id": chat_id, "type": chat_type, "title": "Nhóm Test"},
                 "from": {"id": user_id, "is_bot": False, "first_name": "Reporter"}}
        if reply_to:
            extra["reply_to_message"] = {
                "message_id": reply_to["message_id"], "date": int(dt.datetime.now().timestamp()),
                "chat": extra["chat"], "text": reply_to.get("text", "tin cần tố cáo"),
                "from": reply_to["from"]}
        default_id = reply_to.get("command_id", 900) if reply_to else 900
        await self.send(message_id=message_id or default_id, **extra)

    async def callback(self, data, user_id=OWNER_ID, chat_id=-1001, chat_type="supergroup", message_id=50):
        owner = {"id": user_id, "is_bot": False, "first_name": "Owner"}
        payload = {"id": "1", "from": owner, "chat_instance": "x", "data": data,
                   "message": {"message_id": message_id, "date": int(dt.datetime.now().timestamp()), "text": "menu",
                               "chat": {"id": chat_id, "type": chat_type, "title": "Nhóm Test"},
                               "from": {"id": 999, "is_bot": True, "first_name": "Bot"}}}
        await self.app.process_update(Update.de_json({"update_id": self._next_id(), "callback_query": payload}, self.app.bot))

    async def document(self, mime="image/png", user_id=42):
        await self.send(document={"file_id": "d", "file_unique_id": "d", "mime_type": mime},
                        **{"from": {"id": user_id, "is_bot": False, "first_name": "Tester"}})

    async def photo(self, user_id=42):
        await self.send(photo=[{"file_id": "a", "file_unique_id": "a", "width": 9, "height": 9}],
                        **{"from": {"id": user_id, "is_bot": False, "first_name": "Tester"}})


async def make_harness(concurrent=False, **setting_overrides):
    service, mongo = make_service("e2e")
    telegram = FakeTelegram()
    settings = make_settings(**setting_overrides)
    builder = ApplicationBuilder().token(settings.bot_token).request(telegram).get_updates_request(telegram)
    if concurrent:
        builder = builder.concurrent_updates(PerChatUpdateProcessor())
    application = builder.build()
    application.bot_data.update({"settings": settings, "db": service,
                                 "group_defaults": bot_module.group_defaults(settings)})
    bot_module.register_handlers(application)
    await application.initialize()
    return Harness(application, telegram, service, mongo)
