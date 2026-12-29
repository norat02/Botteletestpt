"""Xử lý nhiều update song song nhưng vẫn giữ thứ tự trong cùng một chat.

PTB mặc định xử lý lần lượt từng update, nên một lệnh chậm (ví dụ /sendto tới nhiều nhóm) làm mọi nhóm
khác phải chờ. Bộ xử lý này cho các chat khác nhau chạy song song, còn update của CÙNG một chat vẫn tuần tự
(phiên /sendto, album, vào nhóm, lệnh moderation... không bị chạy chồng lên nhau).
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Any

from telegram.ext import BaseUpdateProcessor

DEFAULT_MAX_CONCURRENT_UPDATES = 32


def serialization_key(update: object) -> tuple:
    chat = getattr(update, "effective_chat", None)
    if chat is not None:
        return ("chat", int(chat.id))
    user = getattr(update, "effective_user", None)
    if user is not None:
        return ("user", int(user.id))
    return ("global",)


class PerChatUpdateProcessor(BaseUpdateProcessor):
    __slots__ = ("_locks",)

    def __init__(self, max_concurrent_updates: int = DEFAULT_MAX_CONCURRENT_UPDATES):
        super().__init__(max_concurrent_updates)
        self._locks: dict[tuple, list[Any]] = {}

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    async def process_update(self, update: object, coroutine: Awaitable[Any]) -> None:
        # Giữ khóa chat TRƯỚC khi lấy slot đồng thời: update đang xếp hàng trong một chat bận
        # không được chiếm slot của các chat khác.
        key = serialization_key(update)
        entry = self._locks.get(key)
        if entry is None:
            entry = self._locks[key] = [asyncio.Lock(), 0]
        entry[1] += 1
        try:
            async with entry[0]:
                await super().process_update(update, coroutine)
        finally:
            entry[1] -= 1
            if entry[1] == 0 and self._locks.get(key) is entry:
                del self._locks[key]

    async def do_process_update(self, update: object, coroutine: Awaitable[Any]) -> None:
        await coroutine

    @property
    def active_chat_locks(self) -> int:
        return len(self._locks)
