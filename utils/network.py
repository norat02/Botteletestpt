from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from pymongo.errors import ConnectionFailure
from telegram.error import BadRequest, NetworkError, RetryAfter

logger = logging.getLogger(__name__)
T = TypeVar("T")
TRANSIENT_NETWORK_ERRORS = (NetworkError, ConnectionFailure, OSError, TimeoutError)


def is_ambiguous_network_error(exc: BaseException) -> bool:
    """True khi yêu cầu có thể đã được Telegram xử lý dù ta không nhận được phản hồi (TimedOut, mất kết nối).

    Trong python-telegram-bot, BadRequest kế thừa NetworkError nhưng là lời từ chối rõ ràng
    (nhóm không tồn tại, thiếu quyền...): kết quả chắc chắn là thất bại nên KHÔNG ambiguous.
    """
    return isinstance(exc, NetworkError) and not isinstance(exc, BadRequest)


def _retry_after_seconds(error: RetryAfter) -> float:
    value = error.retry_after
    if hasattr(value, "total_seconds"):
        return max(0.0, float(value.total_seconds()))
    return max(0.0, float(value))


async def retry_network_call(
    operation: Callable[[], Awaitable[T]],
    *,
    label: str,
    max_attempts: int | None = 4,
    initial_delay: float = 1.0,
    max_delay: float = 30.0,
) -> T:
    """Retry only temporary network/rate-limit errors; max_attempts=None means indefinitely."""
    if max_attempts is not None and max_attempts < 1:
        raise ValueError("max_attempts phải lớn hơn 0 hoặc là None.")

    attempt = 0
    delay = max(0.0, initial_delay)
    while True:
        attempt += 1
        try:
            return await operation()
        except asyncio.CancelledError:
            raise
        except BadRequest:
            raise  # lỗi vĩnh viễn, thử lại chỉ tốn thời gian
        except RetryAfter as exc:
            if max_attempts is not None and attempt >= max_attempts:
                raise
            wait_seconds = max(delay, _retry_after_seconds(exc)) + random.uniform(0.0, 0.25)
            logger.warning("%s bị giới hạn tần suất; thử lại sau %.2f giây (lần %s)", label, wait_seconds, attempt)
        except TRANSIENT_NETWORK_ERRORS as exc:
            if max_attempts is not None and attempt >= max_attempts:
                raise
            wait_seconds = min(
                max_delay, random.uniform(delay * 0.8, delay * 1.2) if delay else 0.0
            )
            logger.warning("%s gặp lỗi mạng %s; thử lại sau %.2f giây (lần %s)",
                           label, exc.__class__.__name__, wait_seconds, attempt)

        await asyncio.sleep(wait_seconds)
        delay = min(max_delay, max(initial_delay, delay * 2))
