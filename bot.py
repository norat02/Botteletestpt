from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import suppress

from aiohttp import web
from telegram import (BotCommand, BotCommandScopeAllGroupChats,
                      BotCommandScopeAllPrivateChats, BotCommandScopeChat, Update)
from telegram.error import TelegramError
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler,
                          ChatMemberHandler, CommandHandler, MessageHandler, TypeHandler, filters)
from telegram.request import HTTPXRequest

from config import ConfigurationError, Settings, build_webhook_url, load_settings
from database import create_database
from handlers import (admin, menu, moderation, private_send,
                      settings as group_settings_handlers, statistics, verification,
                      verification_menu)
from handlers import antispam, cultivation, member_reports, reports, send_library
from handlers import security as security_handlers
from handlers import spam, wordfilters, worldchat
from services import members, rules
from services.scheduler import scheduler_loop
from services.webhook_service import build_http_app
from utils.concurrency import PerChatUpdateProcessor
from utils.logger import configure_logging
from utils.network import retry_network_call

logger = logging.getLogger(__name__)


PRIVATE_MENU_COMMANDS = [
    BotCommand("start", "Bắt đầu sử dụng bot"),
    BotCommand("help", "Xem hướng dẫn các lệnh"),
]

VERIFICATION_MENU_COMMAND = BotCommand("verification", "Menu xác minh thành viên")
REPORT_MEMBER_COMMAND = BotCommand("tocao", "Tố cáo tin nhắn (reply vào tin)")

RULES_COMMAND = BotCommand("noiquy", "Xem nội quy và hướng dẫn dùng bot")

TU_TIEN_COMMANDS = [BotCommand("tu_tien", "Xem cảnh giới và bảng xếp hạng tu tiên"),
                    BotCommand("diem_danh", "Điểm danh nhận linh thạch mỗi ngày")]
GROUP_MENU_COMMANDS = [*PRIVATE_MENU_COMMANDS, VERIFICATION_MENU_COMMAND, REPORT_MEMBER_COMMAND, RULES_COMMAND,
                       *TU_TIEN_COMMANDS]

OWNER_MENU_COMMANDS = [
    BotCommand("start", "Bắt đầu sử dụng bot"),
    BotCommand("help", "Xem hướng dẫn các lệnh"),
    BotCommand("status", "Kiểm tra tình trạng bot và MongoDB"),
    BotCommand("info", "Xem cấu hình nhóm"),
    BotCommand("userinfo", "Xem thông tin thành viên"),
    BotCommand("sendto", "Gửi nội dung đến nhóm đã chọn"),
    BotCommand("cancel_sendto", "Hủy phiên gửi nội dung"),
    BotCommand("menu", "Mở bảng menu thao tác"),
    BotCommand("schedule_sendto", "Hẹn giờ gửi nội dung"),
    BotCommand("cancel_scheduled_sendto", "Hủy bản nháp hẹn giờ"),
    BotCommand("scheduled_sendto", "Xem và hủy lịch hẹn gửi"),
    BotCommand("sendto_history", "Lịch sử gửi và thu hồi tin"),
    BotCommand("sendto_library", "Preset nhóm và mẫu tin"),
    BotCommand("preset_save", "Lưu nhóm đang chọn thành preset"),
    BotCommand("template_save", "Lưu tin (reply) thành mẫu tin"),
    BotCommand("report", "Cài báo cáo tự động"),
    BotCommand("tocao_list", "Xem tố cáo chưa xử lý"),
    BotCommand("antiraid", "Chống raid và tài khoản đáng ngờ"),
    BotCommand("gban", "Đưa vào danh sách đen toàn cục"),
    BotCommand("ungban", "Gỡ khỏi danh sách đen"),
    BotCommand("gbans", "Xem danh sách đen"),
    BotCommand("scan_members", "Quét và lưu thành viên nhóm"),
    BotCommand("chatthegioi", "Bật/tắt chat thế giới"),
    BotCommand("tucam", "Quản lý từ cấm của nhóm"),
    BotCommand("traloi", "Quản lý tự trả lời theo từ khóa"),
    RULES_COMMAND,
    BotCommand("ban", "Cấm thành viên"),
    BotCommand("unban", "Gỡ cấm thành viên"),
    BotCommand("kick", "Mời thành viên rời nhóm"),
    BotCommand("mute", "Tắt quyền gửi tin nhắn"),
    BotCommand("unmute", "Mở lại quyền gửi tin nhắn"),
    BotCommand("warn", "Cảnh cáo thành viên"),
    BotCommand("unwarn", "Gỡ cảnh cáo thành viên"),
    BotCommand("kickban_history", "Xem lịch sử kick và ban"),
    VERIFICATION_MENU_COMMAND,
    BotCommand("moderator_add", "Thêm moderator cho nhóm"),
    BotCommand("moderator_remove", "Gỡ moderator khỏi nhóm"),
    BotCommand("warning_limit", "Đặt ngưỡng cảnh cáo trước khi kick"),
    BotCommand("stats", "Xem thống kê nhóm"),
    BotCommand("logs", "Xem nhật ký hoạt động"),
    BotCommand("duyet_xacminh", "Duyệt tay xác minh cho thành viên"),
    BotCommand("giahan_xacminh", "Gia hạn xác minh thêm giờ"),
    BotCommand("khoadem", "Khóa chat ban đêm theo giờ Việt Nam"),
    BotCommand("loichao", "Đặt lời chào riêng cho nhóm"),
    BotCommand("kenh_nhatky", "Đặt nhóm làm kênh nhật ký mute/kick/ban"),
    *TU_TIEN_COMMANDS,
]


async def configure_command_menu(bot, owner_id: int | None) -> None:
    """Set menu visibility scopes; handlers remain the source of command authorization."""
    await bot.set_my_commands(
        PRIVATE_MENU_COMMANDS, scope=BotCommandScopeAllPrivateChats()
    )
    await bot.set_my_commands(
        GROUP_MENU_COMMANDS, scope=BotCommandScopeAllGroupChats()
    )
    if owner_id is not None:
        await bot.set_my_commands(
            OWNER_MENU_COMMANDS, scope=BotCommandScopeChat(chat_id=owner_id)
        )


async def apply_bot_name(bot, bot_name: str | None) -> bool:
    """Đặt tên hiển thị của bot trên Telegram theo BOT_NAME; lỗi không chặn khởi động."""
    name = (bot_name or "").strip()
    if not name:
        return False
    try:
        return bool(await bot.set_my_name(name=name))
    except TelegramError as exc:
        logger.warning("Không cập nhật được tên bot trên Telegram: %s", exc.__class__.__name__)
        return False


def group_defaults(settings: Settings) -> dict:
    return settings.group_defaults()


def register_handlers(application: Application) -> None:
    # Group -2 chạy đầu tiên: chặn spam lệnh/nút bấm trước cả bước kiểm tra quyền (không tốn truy vấn DB).
    application.add_handler(MessageHandler(filters.COMMAND, antispam.command_gate), group=-2)
    application.add_handler(CallbackQueryHandler(antispam.callback_gate), group=-2)
    application.add_handler(
        MessageHandler(filters.COMMAND, private_send.authorize_command), group=-1
    )
    application.add_handler(CommandHandler("start", admin.start))
    application.add_handler(CommandHandler("help", admin.help_command))
    application.add_handler(CommandHandler("status", admin.status))
    application.add_handler(CommandHandler("info", admin.info))
    application.add_handler(CommandHandler("userinfo", admin.userinfo))
    application.add_handler(CommandHandler("menu", menu.menu_command))
    application.add_handler(menu.text_handler())
    application.add_handler(CommandHandler("sendto", private_send.send_to))
    application.add_handler(CommandHandler("cancel_sendto", private_send.cancel_send_to))
    application.add_handler(CommandHandler("schedule_sendto", private_send.schedule_send_to))
    application.add_handler(CommandHandler("cancel_scheduled_sendto", private_send.cancel_scheduled_send_to))
    application.add_handler(CommandHandler("scheduled_sendto", private_send.list_scheduled_send_to))
    application.add_handler(CommandHandler("sendto_history", private_send.send_history))
    application.add_handler(CommandHandler("sendto_library", send_library.library_view))
    application.add_handler(CommandHandler("preset_save", send_library.preset_save))
    application.add_handler(CommandHandler("template_save", send_library.template_save))
    application.add_handler(CallbackQueryHandler(
        send_library.library_callback, pattern=send_library.CALLBACK_PATTERN,
    ))
    application.add_handler(CommandHandler("scan_members", members.scan_command))
    application.add_handler(CommandHandler("chatthegioi", worldchat.toggle))
    application.add_handler(CommandHandler("noiquy", rules.command))
    application.add_handler(CallbackQueryHandler(rules.callback, pattern=rules.CALLBACK_PATTERN))
    application.add_handler(CommandHandler("tucam", wordfilters.tucam))
    application.add_handler(CommandHandler("traloi", wordfilters.traloi))
    application.add_handler(CommandHandler("tu_tien", cultivation.profile))
    application.add_handler(CommandHandler("diem_danh", cultivation.checkin))
    application.add_handler(MessageHandler(
        filters.ChatType.GROUPS & filters.UpdateType.MESSAGE & ~filters.COMMAND & (filters.TEXT | filters.CAPTION),
        cultivation.on_message,
    ), group=6)
    application.add_handler(CommandHandler("duyet_xacminh", verification.verify_approve))
    application.add_handler(CommandHandler("giahan_xacminh", verification.verify_extend))
    application.add_handler(CommandHandler("khoadem", group_settings_handlers.night_lock_command))
    application.add_handler(CommandHandler("loichao", group_settings_handlers.welcome_command))
    application.add_handler(CommandHandler("kenh_nhatky", group_settings_handlers.log_channel_command))
    application.add_handler(MessageHandler(
        filters.ChatType.GROUPS & filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, spam.check), group=1)
    # group 2 chạy trước chat thế giới (group 4): tin vi phạm không được chuyển đi.
    application.add_handler(MessageHandler(
        filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION), wordfilters.check_banned), group=2)
    application.add_handler(MessageHandler(
        filters.ChatType.GROUPS & filters.UpdateType.MESSAGE & ~filters.COMMAND & (filters.TEXT | filters.CAPTION),
        wordfilters.auto_reply), group=5)
    application.add_handler(MessageHandler(
        filters.ChatType.GROUPS & filters.UpdateType.MESSAGE & ~filters.COMMAND
        & (filters.TEXT | filters.PHOTO | filters.VIDEO | filters.Document.ALL | filters.ANIMATION
           | filters.AUDIO | filters.VOICE),
        worldchat.relay,
    ), group=4)
    application.add_handler(ChatMemberHandler(
        members.bot_membership_changed, chat_member_types=ChatMemberHandler.MY_CHAT_MEMBER,
    ))
    application.add_handler(TypeHandler(Update, members.record_seen), group=3)
    application.add_handler(CommandHandler("antiraid", security_handlers.antiraid_menu))
    application.add_handler(CommandHandler("gban", security_handlers.gban_command))
    application.add_handler(CommandHandler("ungban", security_handlers.ungban_command))
    application.add_handler(CommandHandler("gbans", security_handlers.gbans_command))
    application.add_handler(CallbackQueryHandler(
        security_handlers.security_callback, pattern=security_handlers.CALLBACK_PATTERN,
    ))
    application.add_handler(CommandHandler("tocao", member_reports.report_member))
    application.add_handler(CommandHandler("tocao_list", member_reports.list_open_reports))
    application.add_handler(CallbackQueryHandler(
        member_reports.report_callback, pattern=member_reports.CALLBACK_PATTERN,
    ))
    application.add_handler(CommandHandler("report", reports.report_menu))
    application.add_handler(CallbackQueryHandler(reports.report_callback, pattern=reports.CALLBACK_PATTERN))
    application.add_handler(CallbackQueryHandler(
        private_send.handle_callback,
        pattern=(r"^sendto_(?:select:-?\d+|toggle:-?\d+|select_all|clear_all|confirm|"
                 r"action:(?:now|schedule|cancel|pin|silent)|page:\d+|cancel|"
                 r"sched_cancel:[0-9a-f]{24}|recall:[0-9a-f]{24}|recall_yes:[0-9a-f]{24}|recall_no)$"),
    ))

    application.add_handler(CommandHandler("ban", moderation.ban))
    application.add_handler(CommandHandler("unban", moderation.unban))
    application.add_handler(CommandHandler("kick", moderation.kick))
    application.add_handler(CommandHandler("mute", moderation.mute))
    application.add_handler(CommandHandler("unmute", moderation.unmute))
    application.add_handler(CommandHandler("warn", moderation.warn))
    application.add_handler(CommandHandler("unwarn", moderation.unwarn))
    application.add_handler(CommandHandler("kickban_history", moderation.kickban_history))
    application.add_handler(ChatMemberHandler(
        moderation.track_chat_member_ban, chat_member_types=ChatMemberHandler.CHAT_MEMBER,
    ))

    application.add_handler(CallbackQueryHandler(
        verification.show_prompt_callback, pattern=verification.PROMPT_CALLBACK_PATTERN,
    ))
    application.add_handler(CommandHandler("verification", verification_menu.verification_menu))
    application.add_handler(CallbackQueryHandler(
        verification_menu.menu_callback, pattern=verification_menu.CALLBACK_PATTERN,
    ))
    # Các lệnh cũ vẫn dùng được (ẩn khỏi menu lệnh, gom vào /verification).
    application.add_handler(CommandHandler("verification_on", verification.verification_on))
    application.add_handler(CommandHandler("verification_off", verification.verification_off))
    application.add_handler(CommandHandler("verification_status", verification.verification_status))
    application.add_handler(CommandHandler("verification_time", verification.verification_time))
    application.add_handler(CommandHandler("verification_pending", verification.verification_pending))
    application.add_handler(CommandHandler("verification_exempt", verification.verification_exempt))
    application.add_handler(CommandHandler("my_verification", verification.my_verification))
    application.add_handler(CommandHandler("my_verification_reminder", verification.my_verification_reminder))
    application.add_handler(CommandHandler("moderator_add", group_settings_handlers.moderator_add))
    application.add_handler(CommandHandler("moderator_remove", group_settings_handlers.moderator_remove))
    application.add_handler(CommandHandler("mod_help", group_settings_handlers.mod_help))
    application.add_handler(CommandHandler("warning_limit", group_settings_handlers.warning_limit))
    application.add_handler(CommandHandler("stats", statistics.stats))
    application.add_handler(CommandHandler("logs", statistics.logs))

    private_content_filter = (
        filters.PHOTO | filters.VIDEO | filters.Document.ALL | (filters.TEXT & ~filters.COMMAND)
    )
    application.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & private_content_filter, private_send.send_content
    ))
    application.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & ~filters.COMMAND, private_send.reject_non_content
    ))
    application.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, verification.handle_new_members))
    # Đường dự phòng khi tin "vào nhóm" bị mất (nhóm lớn, bot khác xóa): group=1 để chạy song song với
    # handler ban/kick ở group 0 (cùng group chỉ handler khớp đầu tiên được chạy).
    application.add_handler(ChatMemberHandler(
        verification.handle_member_joined, chat_member_types=ChatMemberHandler.CHAT_MEMBER,
    ), group=1)
    application.add_handler(MessageHandler(
        filters.ChatType.GROUPS & (filters.Document.IMAGE | filters.Document.VIDEO
                                   | filters.ANIMATION | filters.VIDEO_NOTE),
        verification.hint_wrong_media,
    ))
    application.add_handler(MessageHandler(
        filters.ChatType.GROUPS & (filters.PHOTO | filters.VIDEO), verification.verify_media
    ))
    application.add_error_handler(error_handler)


async def error_handler(update: object, context) -> None:
    logger.error("Lỗi xử lý update", exc_info=context.error)
    try:
        chat = getattr(update, "effective_chat", None)
        if chat:
            await context.application.bot_data["db"].log_action(
                group_id=chat.id, moderator_id=None, target_user_id=None,
                action="system_error", reason=context.error.__class__.__name__ if context.error else "unknown",
            )
    except Exception:
        logger.exception("Không lưu được log lỗi vào MongoDB")


def polling_error_callback(error) -> None:
    logger.warning("Polling Telegram gặp lỗi %s; PTB sẽ tiếp tục thử lại.",
                   error.__class__.__name__)


async def connect_database(settings: Settings):
    return await retry_network_call(
        lambda: create_database(settings), label="Kết nối MongoDB", max_attempts=None,
        initial_delay=2.0, max_delay=60.0,
    )


async def run(settings: Settings) -> None:
    client, db = await connect_database(settings)
    telegram_request = HTTPXRequest(
        connection_pool_size=32, connect_timeout=10, read_timeout=30,
        write_timeout=30, pool_timeout=10, media_write_timeout=60,
    )
    polling_request = HTTPXRequest(
        connection_pool_size=2, connect_timeout=10, read_timeout=40,
        write_timeout=30, pool_timeout=10,
    )
    application = (ApplicationBuilder().token(settings.bot_token)
                   .request(telegram_request).get_updates_request(polling_request)
                   .concurrent_updates(PerChatUpdateProcessor()).build())
    application.bot_data.update({"settings": settings, "db": db,
                                 "group_defaults": group_defaults(settings)})
    register_handlers(application)

    scheduler_stop = asyncio.Event()
    scheduler_task: asyncio.Task | None = None
    runner: web.AppRunner | None = None
    polling_started = False
    application_initialized = False
    try:
        await retry_network_call(
            application.initialize, label="Khởi tạo Telegram", max_attempts=None,
            initial_delay=2.0, max_delay=60.0,
        )
        application_initialized = True
        await retry_network_call(
            lambda: configure_command_menu(application.bot, settings.owner_id),
            label="Cấu hình menu lệnh", max_attempts=None,
            initial_delay=2.0, max_delay=60.0,
        )
        await apply_bot_name(application.bot, settings.bot_name)
        if not settings.webhook_url:
            if application.updater is None:
                raise RuntimeError("PTB Updater không khả dụng cho polling.")
            await retry_network_call(
                lambda: application.bot.delete_webhook(drop_pending_updates=False),
                label="Xóa webhook cũ", max_attempts=None,
                initial_delay=2.0, max_delay=60.0,
            )
            await application.updater.start_polling(
                allowed_updates=Update.ALL_TYPES, drop_pending_updates=False,
                bootstrap_retries=-1, timeout=30, error_callback=polling_error_callback,
            )
            polling_started = True
        await application.start()

        if settings.webhook_url:
            endpoint = build_webhook_url(settings.webhook_url, settings.webhook_path)
            runner = web.AppRunner(build_http_app(application, db, settings), access_log=None)
            await runner.setup()
            site = web.TCPSite(runner, host="0.0.0.0", port=settings.port)
            await site.start()
            await retry_network_call(
                lambda: application.bot.set_webhook(
                    url=endpoint, secret_token=settings.webhook_secret,
                    allowed_updates=Update.ALL_TYPES, drop_pending_updates=False,
                ),
                label="Đăng ký webhook", max_attempts=None,
                initial_delay=2.0, max_delay=60.0,
            )
            logger.info("Webhook listener đã chạy tại port %s; URL công khai được cấu hình.", settings.port)
        else:
            logger.info("Bot chạy bằng polling; không có WEBHOOK_URL được cấu hình.")

        scheduler_task = asyncio.create_task(scheduler_loop(application.bot, db, settings, scheduler_stop))
        logger.info("%s đã khởi động", settings.bot_name)
        await asyncio.Event().wait()
    finally:
        logger.info("Đang dừng bot")
        scheduler_stop.set()
        if scheduler_task:
            scheduler_task.cancel()
            with suppress(asyncio.CancelledError):
                await scheduler_task
        try:
            if runner:
                await runner.cleanup()
            if polling_started and application.updater:
                await application.updater.stop()
            if application.running:
                await application.stop()
            if application_initialized:
                await application.shutdown()
        finally:
            await client.close()
        logger.info("Bot đã dừng")


def main() -> None:
    try:
        settings = load_settings()
    except ConfigurationError as exc:
        print(f"Lỗi cấu hình: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    configure_logging(settings.log_level)
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        logger.info("Nhận yêu cầu dừng từ hệ điều hành")


if __name__ == "__main__":
    main()
