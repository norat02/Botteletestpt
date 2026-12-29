"""Sàng lọc người mới vào nhóm: danh sách đen toàn cục, chống raid và tài khoản đáng ngờ."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from time import monotonic

from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from services import gban
from services.raid import RaidGuard, notify_owner
from utils.helpers import user_label
from utils.suspicion import assess_user

logger = logging.getLogger(__name__)

ADMIN_CACHE_TTL = 600.0
ADMIN_CACHE_FAILURE_TTL = 60.0
# Chỉ được gửi ảnh/video (để xác minh); mọi quyền khác bị tắt cho tới khi xác minh xong.
MEDIA_ONLY = ChatPermissions(
    can_send_messages=False, can_send_audios=False, can_send_documents=False, can_send_photos=True,
    can_send_videos=True, can_send_video_notes=False, can_send_voice_notes=False, can_send_polls=False,
    can_send_other_messages=False, can_add_web_page_previews=False,
)
FALLBACK_DEFAULT = ChatPermissions(
    can_send_messages=True, can_send_audios=True, can_send_documents=True, can_send_photos=True,
    can_send_videos=True, can_send_video_notes=True, can_send_voice_notes=True, can_send_polls=True,
    can_send_other_messages=True, can_add_web_page_previews=True,
)


@dataclass(slots=True)
class JoinScreen:
    blocked: bool = False                 # đã bị ban vì nằm trong danh sách đen
    lockdown: bool = False                # nhóm đang ở chế độ bảo vệ chống raid
    suspicious: bool = False              # tài khoản đáng ngờ mức cao
    window_minutes: int | None = None     # hạn xác minh rút gọn (phút)
    extra: dict = field(default_factory=dict)  # trường thêm vào bản ghi xác minh
    notice: str = ""                      # dòng giải thích thêm trong tin hướng dẫn
    assessment: object | None = None      # kết quả chấm điểm, dùng để báo chủ bot khi tạo hướng dẫn

    @property
    def strict(self) -> bool:
        return self.lockdown or self.suspicious


def get_guard(context) -> RaidGuard:
    bot_data = context.application.bot_data
    guard = bot_data.get("raid_guard")
    if guard is None:
        guard = bot_data["raid_guard"] = RaidGuard()
    return guard


async def _admins(context, chat) -> list:
    cache = context.application.bot_data.setdefault("_admin_cache", {})
    entry = cache.get(int(chat.id))
    if entry and entry[0] > monotonic():
        return entry[1]
    try:
        members = await context.bot.get_chat_administrators(chat.id)
        users, ttl = [member.user for member in members], ADMIN_CACHE_TTL
    except Exception:  # lỗi Telegram hay dữ liệu lạ đều không được làm hỏng việc đón người mới
        logger.info("Không đọc được danh sách quản trị viên của nhóm %s", chat.id)
        users, ttl = [], ADMIN_CACHE_FAILURE_TTL
    cache[int(chat.id)] = (monotonic() + ttl, users)
    return users


def _suspicion_enabled(context, group_settings: dict) -> bool:
    default = context.application.bot_data["settings"].suspicion_enabled
    return bool(group_settings.get("suspicion_enabled", default))


async def screen_join(context, chat, user, group_settings: dict, *, whitelisted: bool) -> JoinScreen:
    """Sàng lọc người mới. Mọi lỗi bất ngờ đều "mở cửa" (fail-open): bảo mật bổ sung không được chặn xác minh cơ bản."""
    try:
        return await _screen_join(context, chat, user, group_settings, whitelisted=whitelisted)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Sàng lọc bảo mật lỗi (user %s, nhóm %s); tiếp tục xác minh bình thường", user.id, chat.id)
        return JoinScreen()


async def _screen_join(context, chat, user, group_settings: dict, *, whitelisted: bool) -> JoinScreen:
    db = context.application.bot_data["db"]
    settings = context.application.bot_data["settings"]

    ban = await db.get_global_ban(user.id)
    if ban:
        if await gban.enforce_on_join(context, chat, user, ban):
            return JoinScreen(blocked=True)
    if whitelisted:
        return JoinScreen()  # đã được tin cậy: không áp biện pháp bảo vệ

    screen = JoinScreen()
    raid = await get_guard(context).on_join(context, chat, user, group_settings)
    assessment = None
    if _suspicion_enabled(context, group_settings):
        assessment = assess_user(user, await _admins(context, chat))
        if assessment.level != "none":
            screen.extra["suspicion"] = {"score": assessment.score, "reasons": assessment.reasons}

    window = int(settings.antiraid_verification_minutes)
    if raid:
        screen.lockdown = True
        screen.extra.update(raid_id=raid["raid_id"], security_restricted=True)
        screen.window_minutes = window
        screen.notice = "Nhóm đang ở chế độ bảo vệ chống raid."
    if assessment is not None and assessment.level == "high":
        screen.suspicious = True
        screen.extra["security_restricted"] = True
        screen.window_minutes = window
        screen.notice = screen.notice or "Tài khoản của bạn bị gắn cờ cần xác minh nhanh."
        screen.assessment = assessment
    return screen


async def alert_suspicious(context, chat, user, screen: JoinScreen) -> None:
    """Báo chủ bot về tài khoản đáng ngờ (bỏ qua khi đang có raid: cảnh báo raid đã bao quát)."""
    assessment = screen.assessment
    if assessment is None or screen.lockdown:
        return
    text = (
        f"<b>TÀI KHOẢN ĐÁNG NGỜ</b> vừa vào {chat.title or chat.id}\n"
        f"{user_label(user)} (ID {user.id}), điểm {assessment.score}:\n"
        + "\n".join(f"• {reason}" for reason in assessment.reasons)
        + "\nĐã rút ngắn hạn xác minh và chỉ cho gửi ảnh/video."
    )
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("Ban", callback_data=f"sec:ban:{chat.id}:{user.id}"),
        InlineKeyboardButton("Tin cậy", callback_data=f"sec:trust:{chat.id}:{user.id}"),
    ]])
    await notify_owner(context.bot, context.application.bot_data["settings"], text, markup, html=True)


async def restrict_media_only(context, chat, user) -> bool:
    """Chỉ cho người mới gửi ảnh/video. Trả về False nếu bot không đủ quyền."""
    try:
        await context.bot.restrict_chat_member(
            chat.id, user.id, MEDIA_ONLY, use_independent_chat_permissions=True,
        )
        return True
    except TelegramError as exc:
        logger.info("Không hạn chế được user %s ở nhóm %s: %s", user.id, chat.id, exc.__class__.__name__)
        return False


async def lift_media_restriction(context, chat, user) -> None:
    """Trả quyền mặc định của nhóm sau khi xác minh xong."""
    try:
        permissions = (await context.bot.get_chat(chat.id)).permissions or FALLBACK_DEFAULT
    except Exception:
        permissions = FALLBACK_DEFAULT
    try:
        await context.bot.restrict_chat_member(
            chat.id, user.id, permissions, use_independent_chat_permissions=True,
        )
    except Exception as exc:  # không bao giờ làm hỏng bước xác nhận xác minh thành công
        logger.warning("Không gỡ được hạn chế cho user %s ở nhóm %s: %s", user.id, chat.id, exc)
