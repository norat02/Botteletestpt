from __future__ import annotations

from datetime import datetime

from utils.helpers import as_utc


def parse_user_id(value: str) -> int | None:
    try:
        user_id = int(value)
    except (TypeError, ValueError):
        return None
    return user_id if user_id > 0 else None


_DURATION_UNITS = {"": 1, "m": 1, "p": 1, "h": 60, "g": 60, "d": 1440, "w": 10080}
MAX_MUTE_MINUTES = 525600


def parse_duration_minutes(value: str) -> int | None:
    """"30" hoặc "30m" = 30 phút, "2h" = 2 giờ, "1d" = 1 ngày, "1w" = 1 tuần. Không hợp lệ thì trả về None."""
    text = (value or "").strip().lower()
    digits = text.rstrip("mphgdw")
    unit = text[len(digits):]
    if not digits.isdigit() or unit not in _DURATION_UNITS:
        return None
    return int(digits) * _DURATION_UNITS[unit]


def is_allowed_verification_media(message: object) -> str | None:
    """Return the accepted Telegram media type, or None for all other content."""
    if getattr(message, "photo", None):
        return "photo"
    if getattr(message, "video", None):
        return "video"
    return None


def media_is_in_window(sent_at: datetime, joined_at: datetime, deadline: datetime) -> bool:
    sent_at, joined_at, deadline = map(as_utc, (sent_at, joined_at, deadline))
    return joined_at <= sent_at <= deadline
