"""Báo cáo tự động gửi riêng cho chủ bot (hàng ngày hoặc hàng tuần)."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from telegram.error import TelegramError

from utils.helpers import format_vn, next_report_time, utc_now

logger = logging.getLogger(__name__)

METRICS = (("verified", "xác minh"), ("kicked", "kick"), ("banned", "ban"),
           ("warned", "cảnh cáo"), ("muted", "mute"), ("reported", "tố cáo"))
MAX_GROUP_LINES = 20
MODE_TITLES = {"daily": "BÁO CÁO NGÀY", "weekly": "BÁO CÁO TUẦN"}
MODE_SPANS = {"daily": timedelta(days=1), "weekly": timedelta(days=7)}


async def build_report(db, since: datetime, until: datetime, mode: str) -> str:
    counts, groups = await asyncio.gather(db.report_counts(since, until), db.list_groups())
    names = {int(group["group_id"]): str(group.get("group_name") or group["group_id"])
             for group in groups}
    totals = {key: sum(group.get(key, 0) for group in counts.values()) for key, _ in METRICS}
    pending_total = sum(group.get("pending", 0) for group in counts.values())

    lines = [MODE_TITLES.get(mode, "BÁO CÁO"),
             f"Từ {format_vn(since)} đến {format_vn(until)}", ""]
    if any(totals.values()):
        lines.append("Tổng: " + " | ".join(f"{label} {totals[key]}" for key, label in METRICS))
    else:
        lines.append("Không có hoạt động xác minh hoặc xử lý nào trong kỳ này.")
    lines.append(f"Đang chờ xác minh hiện tại: {pending_total}")

    active = [
        (group_id, data) for group_id, data in counts.items()
        if any(data.get(key, 0) for key, _ in METRICS) or data.get("pending", 0)
    ]
    # Nhóm nhiều hoạt động nhất lên đầu.
    active.sort(key=lambda item: (-sum(item[1].get(key, 0) for key, _ in METRICS), -item[1].get("pending", 0)))
    if active:
        lines += ["", "Theo nhóm:"]
        for group_id, data in active[:MAX_GROUP_LINES]:
            parts = [f"{label} {data[key]}" for key, label in METRICS if data.get(key, 0)]
            if data.get("pending", 0):
                parts.append(f"chờ {data['pending']}")
            lines.append(f"• {names.get(group_id, group_id)}: {', '.join(parts)}")
        if len(active) > MAX_GROUP_LINES:
            lines.append(f"... và {len(active) - MAX_GROUP_LINES} nhóm khác")
    return "\n".join(lines)


async def process_due_reports(bot, db) -> None:
    """Gửi báo cáo đến hạn. Chỉ worker giành được mốc (compare-and-swap) mới gửi nên không bị gửi trùng."""
    for _ in range(5):  # chặn vòng lặp vô hạn nếu dữ liệu cấu hình bất thường
        now = utc_now()
        setting = await db.find_due_report(now)
        if not setting:
            return
        mode, hour = setting["mode"], int(setting.get("hour", 8))
        owner_id = int(setting["owner_id"])
        if not await db.advance_report(owner_id, setting["next_run_at"], next_report_time(now, mode, hour)):
            continue
        try:
            text = await build_report(db, now - MODE_SPANS[mode], now, mode)
            await bot.send_message(chat_id=owner_id, text=text)
        except TelegramError:
            logger.exception("Không gửi được báo cáo tự động cho chủ bot")
        except Exception:
            logger.exception("Không dựng được báo cáo tự động")
