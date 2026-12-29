from __future__ import annotations

from telegram import Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes
from utils.permissions import require_owner


HELP_TEXT = (
    "TUTIENBOTPTTSH — HƯỚNG DẪN LỆNH\n\n"
    "XÁC MINH THÀNH VIÊN\n"
    "/verification — Mở menu nút bấm gộp mọi thao tác: bật/tắt, đổi thời hạn, xem đang chờ, "
    "danh sách miễn, trạng thái và mốc nhắc riêng của bạn. Ai cũng dùng được mục cá nhân; "
    "mục quản trị chỉ OWNER_ID.\n"
    "Các lệnh riêng lẻ bên dưới vẫn dùng được:\n"
    "/verification_status — Xem trạng thái xác minh của nhóm.\n"
    "/verification_on — Bật xác minh thành viên mới.\n"
    "/verification_off — Tắt xác minh thành viên mới.\n"
    "/verification_time <giờ> — Đặt thời hạn xác minh từ 1 đến 168 giờ.\n"
    "/verification_pending — Xem danh sách đang chờ xác minh.\n"
    "/verification_exempt <user_id> [lý do] — Thêm thành viên vào whitelist, miễn xác minh.\n"
    "/verification_exempt remove <user_id> — Gỡ thành viên khỏi whitelist.\n"
    "/duyet_xacminh [user_id] — Chủ bot duyệt tay xác minh cho thành viên.\n"
    "/giahan_xacminh <giờ> [user_id] — Gia hạn thêm giờ cho người đang chờ xác minh.\n\n"
    "TỰ KIỂM TRA (KẾT QUẢ GỬI RIÊNG)\n"
    "/my_verification — Xem trạng thái xác minh của chính bạn trong nhóm; dùng lệnh tại nhóm đó.\n"
    "/my_verification_reminder [1-60] — Xem hoặc đặt mốc cảnh báo trước hạn theo phút; mặc định 10, cho phép 1–60.\n"
    "Cảnh báo và xác nhận gửi riêng; hãy mở chat bot và gửi /start trước.\n\n"
    "CẤU HÌNH ADMIN\n"
    "/warning_limit <1-100> — Đặt số cảnh cáo trước khi kick.\n"
    "/moderator_add <user_id> — Thêm moderator cho nhóm.\n"
    "/moderator_remove <user_id> — Gỡ moderator khỏi nhóm.\n\n"
    "QUẢN TRỊ THÀNH VIÊN\n"
    "/ban, /unban, /kick, /mute, /unmute\n"
    "/warn, /unwarn, /userinfo\n"
    "Các lệnh này chỉ OWNER_ID hoặc moderator được chủ bot gán trong đúng nhóm mới dùng được.\n"
    "Lệnh nhắm đến thành viên: reply tin nhắn, hoặc gõ @username / user_id "
    "(@username chỉ dùng được với người bot đã từng thấy và còn đúng tên hiện tại).\n"
    "/mute nhận thời hạn linh hoạt: 30 (phút), 30m, 2h, 1d, 1w. Ví dụ: /mute @user 2h spam\n\n"
    "TU TIÊN (TRONG NHÓM)\n"
    "/tu_tien — Xem cảnh giới, linh thạch, hạng và bảng xếp hạng của nhóm.\n"
    "/diem_danh — Điểm danh mỗi ngày nhận +50 linh thạch; chat trong nhóm được +1 linh thạch.\n\n"
    "TIỆN ÍCH NHÓM\n"
    "/khoadem [bat|tat|dat HH:MM-HH:MM] — Khóa chat ban đêm theo giờ Việt Nam.\n"
    "/loichao <nội dung> | tat — Đặt hoặc tắt lời chào; {name} là tên người mới.\n"
    "/kenh_nhatky [tat] — Đặt nhóm hiện tại làm kênh nhật ký mute/kick/ban.\n\n"
    "ADMIN PHỤ TRONG NHÓM\n"
    "/mod_help — Xem quyền hạn và danh sách lệnh moderator.\n"
    "Moderator chỉ được quản lý thành viên trong nhóm được gán; /warn có thể dẫn tới kick khi đạt ngưỡng.\n\n"
    "BÁO CÁO VÀ TRẠNG THÁI\n"
    "/stats, /logs, /status, /info\n"
    "/kickban_history [1-20] — Xem lịch sử kick/ban của nhóm; kết quả gửi riêng cho chủ bot.\n"
    "Lý do do admin thao tác trực tiếp trong Telegram có thể không được Telegram cung cấp.\n\n"
    "GỬI NỘI DUNG VÀO NHÓM\n"
    "/sendto — Chọn nhóm để gửi văn bản, ảnh, video hoặc tài liệu. Có thể gửi nhiều tin liên tiếp.\n"
    "/cancel_sendto — Hủy phiên gửi.\n"
    "/schedule_sendto YYYY-MM-DD HH:MM — Hẹn giờ gửi (giờ Việt Nam).\n"
    "/scheduled_sendto — Xem các lịch hẹn và hủy từng lịch.\n"
    "/sendto_history — Lịch sử các lượt gửi, thu hồi (xóa) tin đã gửi khỏi mọi nhóm.\n"
    "Trong menu /sendto có thêm: Ghim tin ở mọi nhóm, Gửi im lặng (không thông báo).\n"
    "/schedule_sendto YYYY-MM-DD HH:MM daily|weekly — Hẹn gửi lặp hàng ngày hoặc hàng tuần.\n"
    "/preset_save <tên> — Lưu các nhóm đang tick trong /sendto thành preset (nút Preset nhóm).\n"
    "/template_save <tên> — Reply vào một tin của bạn để lưu thành mẫu (nút Dùng mẫu tin).\n"
    "/sendto_library — Xem và xóa preset, mẫu tin.\n"
    "/report — Báo cáo tự động hàng ngày hoặc hàng tuần gửi riêng cho bạn.\n"
    "/tocao_list — Xem lại các tố cáo của thành viên chưa xử lý.\n\n"
    "BẢO MẬT (CHỈ OWNER)\n"
    "/antiraid — Menu chống raid trong nhóm: bật/tắt, ngưỡng, bật/kết thúc bảo vệ, dọn đợt raid. "
    "Khi bảo vệ, người mới chỉ gửi được ảnh/video với hạn xác minh ngắn.\n"
    "/gban <user_id|@username> [lý do] — Danh sách đen toàn cục: ban ở mọi nhóm và chặn ngay khi vào nhóm. "
    "/ungban gỡ, /gbans xem danh sách.\n"
    "Tài khoản đáng ngờ (giả tên quản trị, tên chứa link...) tự bị rút ngắn hạn xác minh và báo cho bạn "
    "với nút Ban / Tin cậy.\n\n"
    "/scan_members — Gõ trong nhóm để lưu thành viên vào database (tự chạy khi bot được thêm vào nhóm).\n\n"
    "/chatthegioi bat|tat — Gõ trong nhóm hoặc topic để nối vào chat thế giới (tin chứa link không được chuyển).\n\n"
    "/tucam them|xoa <từ> — Từ cấm của nhóm: tin vi phạm bị xóa và người gửi bị cảnh cáo.\n"
    "/traloi them <từ khóa> | <câu trả lời> — Bot tự trả lời khi có người nhắc từ khóa; /traloi xoa <từ khóa>.\n\n"
    "CHỐNG SPAM TỰ ĐỘNG: cùng một người gửi 4 tin chữ giống nhau trong 60 giây. Lần 1 mute 1 giờ, "
    "lần 2 mute 2 ngày, lần 3 ban vĩnh viễn mọi nhóm. /ungban <user_id> xóa tiền án.\n\n"
    "/noiquy — Xem nội quy. Chủ bot: /noiquy dat <nội quy> | bat | tat. Khi bật, người mới phải bấm đồng ý "
    "trong 8 giờ mới được chat và xác minh, quá hạn bị kick.\n\n"
    "TỐ CÁO (MỌI THÀNH VIÊN)\n"
    "/tocao <lý do> — Reply vào tin cần tố cáo. Owner và moderator nhận thẻ tố cáo riêng với nút "
    "Xóa tin, Cảnh cáo, Mute, Kick, Ban, Bỏ qua.\n\n"
    "Chỉ OWNER_ID được đổi cấu hình, quản lý moderator, xem báo cáo/log và gửi nội dung vào nhóm. "
    "/start, /help dùng công khai; /my_verification và /my_verification_reminder là lệnh tự phục vụ cho chính bạn. "
    "Xác minh chỉ nhận ảnh hoặc video Telegram gửi trực tiếp trong nhóm "
    "trước hạn chót."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = context.application.bot_data["settings"]
    user, chat = update.effective_user, update.effective_chat
    markup = None
    if chat and chat.type == ChatType.PRIVATE and user and settings.owner_id == user.id:
        from handlers.menu import main_keyboard
        markup = main_keyboard()
    await update.effective_message.reply_text(
        f"Xin chào. Đây là {settings.bot_name}.\nDùng /help để xem lệnh.",
        reply_markup=markup,
    )


TELEGRAM_MESSAGE_LIMIT = 4096


def split_help_text(text: str = HELP_TEXT, limit: int = TELEGRAM_MESSAGE_LIMIT) -> list[str]:
    """Chia hướng dẫn thành nhiều tin vì Telegram chỉ nhận mỗi tin tối đa 4096 ký tự."""
    parts: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            if current:
                parts.append(current)
            current = line
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    for part in split_help_text():
        await update.effective_message.reply_text(part)


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, context):
        return
    settings = context.application.bot_data["settings"]
    transport = "webhook" if settings.webhook_url else "polling"
    db = context.application.bot_data["db"]
    try:
        await db.ping()
        db_status = "kết nối"
    except Exception:
        db_status = "mất kết nối"
    await update.effective_message.reply_text(f"{settings.bot_name}\nTelegram: hoạt động\nMongoDB: {db_status}\nNhận update: {transport}")


async def info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_owner(update, context):
        return
    chat = update.effective_chat
    if not chat or chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await update.effective_message.reply_text("/info dùng trong nhóm để xem thông tin cấu hình.")
        return
    settings = await context.application.bot_data["db"].get_settings(
        chat.id, context.application.bot_data["group_defaults"]
    )
    await update.effective_message.reply_text(
        f"Nhóm: {chat.title or chat.id}\nID: {chat.id}\n"
        f"Xác minh: {'bật' if settings.get('verification_enabled') else 'tắt'}\n"
        f"Thời hạn: {settings.get('verification_hours')} giờ\n"
        f"Giới hạn cảnh cáo: {settings.get('warning_limit')}"
    )


async def userinfo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from utils.permissions import can_moderate
    from utils.validators import parse_user_id
    chat, message = update.effective_chat, update.effective_message
    if not chat or not message:
        return
    if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("Lệnh này chỉ dùng trong nhóm.")
        return
    allowed, reason = await can_moderate(update, context)
    if not allowed:
        await message.reply_text(reason)
        return
    if message.reply_to_message and message.reply_to_message.from_user:
        target_id = message.reply_to_message.from_user.id
    elif context.args:
        target_id = parse_user_id(context.args[0])
        if not target_id:
            await message.reply_text("Dùng /userinfo <user_id> hoặc reply tin nhắn của thành viên.")
            return
    else:
        await message.reply_text("Dùng /userinfo <user_id> hoặc reply tin nhắn của thành viên.")
        return
    try:
        member = await context.bot.get_chat_member(chat.id, target_id)
    except Exception as exc:
        await message.reply_text(f"Không lấy được thông tin thành viên: {exc}")
        return
    warnings = await context.application.bot_data["db"].warning_count(chat.id, target_id)
    name = " ".join(part for part in (member.user.first_name, member.user.last_name) if part)
    username = f"@{member.user.username}" if member.user.username else "không có"
    await message.reply_text(
        f"Thành viên: {name or target_id}\nID: {target_id}\nUsername: {username}\n"
        f"Trạng thái Telegram: {member.status}\nCảnh cáo: {warnings}"
    )
