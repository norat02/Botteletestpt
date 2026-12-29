from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

# Lưu DB và tính toán bằng UTC; chỉ hiển thị và nhập liệu theo giờ Việt Nam (UTC+7, không có DST).
VN_TZ = timezone(timedelta(hours=7), "ICT")
_SCHEDULE_ZONES = ((" UTC", timezone.utc), (" GMT+7", VN_TZ), (" ICT", VN_TZ), (" VN", VN_TZ))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_vn(value: datetime) -> str:
    """Định dạng một mốc thời gian (UTC hoặc naive-UTC từ MongoDB) theo giờ Việt Nam."""
    return as_utc(value).astimezone(VN_TZ).strftime("%Y-%m-%d %H:%M") + " (giờ VN)"


def parse_schedule_time(raw: str) -> datetime:
    """Đọc "YYYY-MM-DD HH:MM" theo giờ VN; hậu tố " UTC" vẫn được chấp nhận. Trả về UTC-aware."""
    text = raw.strip()
    zone = VN_TZ
    for suffix, candidate in _SCHEDULE_ZONES:
        if text.upper().endswith(suffix):
            text, zone = text[: -len(suffix)].strip(), candidate
            break
    parsed = datetime.strptime(text, "%Y-%m-%d %H:%M")
    return parsed.replace(tzinfo=zone).astimezone(timezone.utc)


REPEAT_ALIASES = {"daily": "daily", "hangngay": "daily", "weekly": "weekly", "hangtuan": "weekly"}
REPEAT_LABELS = {"daily": "hàng ngày", "weekly": "hàng tuần"}
_REPEAT_STEPS = {"daily": timedelta(days=1), "weekly": timedelta(days=7)}


def split_repeat(raw: str) -> tuple[str, str | None]:
    """Tách từ khóa lặp ở cuối ("daily"/"weekly"/"hangngay"/"hangtuan") khỏi chuỗi giờ hẹn."""
    tokens = raw.split()
    if tokens and tokens[-1].lower() in REPEAT_ALIASES:
        return " ".join(tokens[:-1]), REPEAT_ALIASES[tokens[-1].lower()]
    return raw, None


def next_run_after(run_at: datetime, repeat: str, now: datetime) -> datetime:
    """Mốc lặp kế tiếp sau `now`; bỏ qua các mốc đã lỡ để không gửi dồn sau khi bot tắt lâu."""
    step = _REPEAT_STEPS[repeat]
    run_at = as_utc(run_at)
    cycles = max(1, int((as_utc(now) - run_at) / step) + 1)
    return run_at + cycles * step


def next_report_time(now: datetime, mode: str, hour: int) -> datetime:
    """Lần gửi báo cáo kế tiếp (UTC). Hàng ngày vào `hour` giờ VN; hàng tuần vào sáng thứ Hai."""
    local = as_utc(now).astimezone(VN_TZ)
    candidate = local.replace(hour=int(hour), minute=0, second=0, microsecond=0)
    if mode == "weekly":
        candidate += timedelta(days=(0 - candidate.weekday()) % 7)
        if candidate <= local:
            candidate += timedelta(days=7)
    elif candidate <= local:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc)


def user_label(user: Any) -> str:
    name = " ".join(part for part in (getattr(user, "first_name", ""), getattr(user, "last_name", "")) if part)
    username = getattr(user, "username", None)
    if username:
        return f"{name or 'Thành viên'} (@{username})"
    return name or str(getattr(user, "id", "Thành viên"))


def mention(user_id: int, label: str) -> str:
    safe_label = label.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f'<a href="tg://user?id={int(user_id)}">{safe_label}</a>'
