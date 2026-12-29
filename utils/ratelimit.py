"""Giới hạn tốc độ lệnh và nút bấm theo từng người dùng (chống spam lệnh).

- Cửa sổ trượt: tối đa `command_limit` lệnh (và `callback_limit` lần bấm nút) trong `window` giây.
- Vượt ngưỡng thì khóa tạm, thời gian khóa tăng dần nếu tái phạm: 30s, 90s, 270s, ... tối đa 15 phút.
  Tái phạm tính trong 1 giờ kể từ lúc khóa trước KẾT THÚC; ngoan lâu hơn thì được tính lại từ đầu.
- Khóa chỉ gắn với một lần vượt ngưỡng nên người dùng bình thường không bao giờ bị ảnh hưởng.
- Trần theo nhóm (chat) là van an toàn khi nhiều người cùng spam: vượt trần thì bỏ qua im lặng.
- Chỉ lưu trong bộ nhớ (một tiến trình); tự dọn các bản ghi không còn dùng.
"""
from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

BASE_BLOCK_SECONDS = 30
MAX_BLOCK_SECONDS = 900
STRIKE_MEMORY_SECONDS = 3600  # đủ dài để người spam dai ở trần 15 phút không "được tha" giữa các lần khóa
MAX_DELETIONS_PER_BLOCK = 10
DELETE_BACKOFF_SECONDS = 600
ALERT_COOLDOWN_SECONDS = 3600
PRUNE_EVERY = 256


@dataclass(slots=True)
class Decision:
    allowed: bool
    over_limit: bool = False      # vừa vượt ngưỡng nhưng CHƯA bị khóa (chờ kiểm tra miễn trừ)
    new_block: bool = False       # lần khóa vừa bắt đầu: gửi thông báo đúng một lần
    silent: bool = False          # bỏ qua im lặng (trần theo nhóm)
    delete_message: bool = False  # nên xóa tin lệnh này khỏi nhóm
    retry_after: int = 0
    strikes: int = 0


@dataclass(slots=True)
class _UserState:
    command_events: deque = field(default_factory=deque)
    callback_events: deque = field(default_factory=deque)
    blocked_until: float = 0.0
    exempt_until: float = 0.0
    strikes: list = field(default_factory=list)
    deletions: int = 0
    last_alert: float = -ALERT_COOLDOWN_SECONDS
    last_seen: float = 0.0


class RateLimiter:
    def __init__(
        self, *, command_limit: int = 6, window_seconds: int = 10, callback_limit: int = 15,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.command_limit = max(0, int(command_limit))
        self.callback_limit = max(0, int(callback_limit))
        self.window = max(1, int(window_seconds))
        self.chat_limit = max(30, self.command_limit * 5)
        self._clock = clock
        self._users: dict[int, _UserState] = {}
        self._chats: dict[int, deque] = {}
        self._no_delete_until: dict[int, float] = {}
        self._calls = 0

    @classmethod
    def from_settings(cls, settings) -> "RateLimiter":
        return cls(
            command_limit=getattr(settings, "command_rate_limit", 6),
            window_seconds=getattr(settings, "command_rate_window_seconds", 10),
            callback_limit=getattr(settings, "callback_rate_limit", 15),
        )

    @property
    def enabled(self) -> bool:
        return self.command_limit > 0 or self.callback_limit > 0

    # ------------------------------------------------------------------
    def check(self, kind: str, user_id: int, chat_id: int | None = None) -> Decision:
        """Ghi nhận một sự kiện (kind = "command" hoặc "callback") và cho biết có được xử lý không."""
        now = self._clock()
        self._maybe_prune(now)
        state = self._users.get(user_id)
        if state is None:
            state = self._users[user_id] = _UserState()
        state.last_seen = now

        if state.exempt_until > now:
            return Decision(True)
        if state.blocked_until > now:
            decision = Decision(False, retry_after=math.ceil(state.blocked_until - now), strikes=len(state.strikes))
            if kind == "command" and state.deletions < MAX_DELETIONS_PER_BLOCK:
                state.deletions += 1
                decision.delete_message = True
            return decision

        limit = self.command_limit if kind == "command" else self.callback_limit
        if limit <= 0:
            return Decision(True)
        events = state.command_events if kind == "command" else state.callback_events
        self._expire(events, now)
        if len(events) >= limit:
            return Decision(False, over_limit=True, strikes=len(self._recent_strikes(state, now)))

        if kind == "command" and chat_id is not None and self._chat_full(chat_id, now):
            return Decision(False, silent=True)
        events.append(now)
        return Decision(True)

    def block(self, user_id: int) -> Decision:
        """Bắt đầu khóa người dùng vừa vượt ngưỡng (gọi sau khi đã loại trừ moderator)."""
        now = self._clock()
        state = self._users.setdefault(user_id, _UserState(last_seen=now))
        strikes = self._recent_strikes(state, now)
        duration = min(MAX_BLOCK_SECONDS, BASE_BLOCK_SECONDS * 3 ** len(strikes))
        # Ghi nhớ theo thời điểm KẾT THÚC khóa: khóa dài không tự xóa lịch sử phạm lỗi của chính nó.
        strikes.append(now + duration)
        state.strikes = strikes
        state.blocked_until = now + duration
        state.command_events.clear()
        state.callback_events.clear()
        state.deletions = 1
        return Decision(False, new_block=True, delete_message=True, retry_after=duration, strikes=len(strikes))

    def exempt(self, user_id: int, seconds: float) -> None:
        now = self._clock()
        state = self._users.setdefault(user_id, _UserState(last_seen=now))
        state.exempt_until = now + seconds
        state.blocked_until = 0.0
        state.command_events.clear()
        state.callback_events.clear()

    def should_alert_owner(self, user_id: int) -> bool:
        """Mỗi người chỉ báo owner tối đa một lần mỗi giờ."""
        now = self._clock()
        state = self._users.get(user_id)
        if state is None or now - state.last_alert < ALERT_COOLDOWN_SECONDS:
            return False
        state.last_alert = now
        return True

    def can_delete_in(self, chat_id: int) -> bool:
        return self._no_delete_until.get(chat_id, 0.0) <= self._clock()

    def mark_cannot_delete(self, chat_id: int) -> None:
        """Bot không xóa được tin ở nhóm này (thiếu quyền): đừng gọi API vô ích trong một lúc."""
        self._no_delete_until[chat_id] = self._clock() + DELETE_BACKOFF_SECONDS

    # ------------------------------------------------------------------
    def _expire(self, events: deque, now: float) -> None:
        while events and now - events[0] >= self.window:
            events.popleft()

    @staticmethod
    def _recent_strikes(state: _UserState, now: float) -> list:
        return [end for end in state.strikes if now - end < STRIKE_MEMORY_SECONDS]

    def _chat_full(self, chat_id: int, now: float) -> bool:
        events = self._chats.setdefault(chat_id, deque())
        self._expire(events, now)
        if len(events) >= self.chat_limit:
            return True
        events.append(now)
        return False

    def _maybe_prune(self, now: float) -> None:
        self._calls += 1
        if self._calls % PRUNE_EVERY:
            return
        horizon = max(STRIKE_MEMORY_SECONDS, MAX_BLOCK_SECONDS) + self.window
        for user_id in [uid for uid, st in self._users.items()
                        if st.blocked_until <= now and st.exempt_until <= now and now - st.last_seen > horizon]:
            del self._users[user_id]
        for chat_id in [cid for cid, events in self._chats.items() if not events or now - events[-1] > self.window]:
            del self._chats[chat_id]
        for chat_id in [cid for cid, until in self._no_delete_until.items() if until <= now]:
            del self._no_delete_until[chat_id]

    @property
    def tracked_users(self) -> int:
        return len(self._users)
