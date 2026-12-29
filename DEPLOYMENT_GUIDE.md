# Hướng dẫn cấu hình và triển khai tutienbotpttsh

Tài liệu này áp dụng cho bản có `/sendto`, `/schedule_sendto`, xác minh thành viên, tu tiên, khóa đêm, lời chào, kênh nhật ký và mã hóa dữ liệu trong MongoDB.

## 1. Chuẩn bị

Cần Python 3.11+, một bot Telegram, MongoDB Atlas hoặc MongoDB tương thích, và một máy chủ luôn chạy. Tạo user Linux riêng cho bot, ví dụ `bot`, thay vì chạy bằng `root`.

Không đưa các giá trị sau vào GitHub hoặc log:

- `BOT_TOKEN`
- `MONGODB_URI`
- `OWNER_ID` nếu coi đây là thông tin vận hành riêng tư
- `DATA_ENCRYPTION_KEY`
- `WEBHOOK_SECRET`

## 2. Cấu hình `.env`

Tạo file `.env` từ `.env.example`:

```bash
cp .env.example .env
chmod 600 .env
```

Cấu hình tối thiểu:

```dotenv
BOT_TOKEN=123456:replace-with-real-token
MONGODB_URI=mongodb+srv://user:password@cluster.example.mongodb.net/?retryWrites=true&w=majority
MONGODB_DATABASE=check_showbot
DATA_ENCRYPTION_KEY=
OWNER_ID=123456789
VERIFICATION_ENABLED=true
VERIFICATION_HOURS=24
WARNING_LIMIT=3
SCHEDULER_INTERVAL_SECONDS=30
PORT=10000
WEBHOOK_URL=
WEBHOOK_SECRET=
LOG_LEVEL=INFO
```

`OWNER_ID` là Telegram user ID dạng số của chủ bot. Nếu để trống, các lệnh quản trị và `/sendto` bị từ chối.

`DATA_ENCRYPTION_KEY` là 32 byte mã base64, dùng để mã hóa dữ liệu cá nhân trong MongoDB. Thiếu hoặc sai thì bot dừng ngay. Tạo khóa bằng lệnh in trong `.env.example`; giữ khóa riêng và không đổi tùy tiện vì dữ liệu đã mã hóa chỉ đọc được bằng đúng khóa đó.

Với dữ liệu cũ chưa mã hóa, backup database trước rồi chạy `python scripts/migrate_field_encryption.py --dry-run` để xem trước. Lệnh này không ghi gì. Sau đó chạy `python scripts/migrate_field_encryption.py --yes` để mã hóa thật. Script tự tạo index trước khi migrate, nên index `username_hash` có ngay cả khi bot chưa khởi động. Chạy lại script an toàn vì bản ghi đã mã hóa được bỏ qua.

Có thể dùng polling bằng cách để `WEBHOOK_URL` trống. Chỉ dùng webhook khi đã có HTTPS public ổn định, secret dài 32–256 ký tự chỉ gồm chữ, số, `_` hoặc `-`, và `PORT` được ánh xạ đúng.

## 3. Cài đặt và kiểm thử

```bash
git clone <repository-url> /opt/check-showbot
cd /opt/check-showbot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-dev.txt
pytest -q
python3 -m compileall -q .
```

Bộ test phải đạt trước khi dừng bot production. Trong bản hiện tại, test đã bao phủ gửi nhiều nhóm, album, lỗi mạng và lịch gửi.

## 4. Cách dùng gửi ngay

Trong chat riêng với bot, chủ bot thực hiện:

1. Gửi `/sendto`.
2. Bấm từng nhóm cần nhận tin; dấu `✓` cho biết nhóm đang được chọn.
3. Bấm **Chọn tất cả** nếu muốn chọn toàn bộ nhóm hợp lệ.
4. Bấm **Gửi đến N nhóm**.
5. Gửi văn bản, ảnh, video, tài liệu hoặc album.
6. Gửi tiếp các nội dung khác trong cùng phiên nếu cần.
7. Dùng `/cancel_sendto` để đóng phiên.

Bot kiểm tra lại membership trước mỗi lần gửi. Nếu lỗi mạng làm kết quả không rõ, phiên được đóng để tránh gửi trùng.

## 5. Cách hẹn giờ

Sau khi đã xác nhận nhóm bằng `/sendto`, nhập thời gian theo giờ Việt Nam (UTC+7):

```text
/schedule_sendto 2026-12-20 15:30
```

Nếu muốn nhập theo giờ UTC, thêm hậu tố `UTC`, ví dụ `/schedule_sendto 2026-12-20 15:30 UTC`. Có thể thêm `daily` hoặc `weekly` để gửi lặp hàng ngày hoặc hàng tuần.

Sau đó gửi một văn bản, ảnh, video, tài liệu hoặc album. Nội dung không bị tải vào MongoDB; bot chỉ lưu `source_chat_id`, các `message_ids`, danh sách `group_ids` và thời điểm chạy. MongoDB giữ lịch qua restart.

Hủy bản nháp trước khi gửi nội dung:

```text
/cancel_scheduled_sendto
```

Lịch đến hạn được scheduler claim bằng lease để không bị xử lý đồng thời. Nếu Telegram trả lỗi mạng không rõ kết quả, lịch chuyển sang `uncertain` và không tự retry. Nếu worker crash sau khi Telegram có thể đã nhận tin, lease hết hạn cũng chuyển sang `uncertain` thay vì phát lại để tránh gửi trùng.

Các trạng thái trong `send_schedules`:

- `pending`: đã lưu, đang chờ đến thời điểm chạy.
- `processing`: worker đang gửi.
- `sent`: đã gửi tới toàn bộ nhóm.
- `failed`: Telegram từ chối trước khi gửi tới nhóm nào.
- `partial`: đã gửi tới một số nhóm rồi gặp lỗi ở nhóm tiếp theo.
- `uncertain`: lỗi mạng hoặc worker dừng khiến không xác định được Telegram đã nhận hay chưa.

## 6. MongoDB và backup

Khi khởi động, bot tự tạo index cho collection `send_schedules`. Không cần tạo collection thủ công. Trên Atlas:

- Giới hạn Network Access chỉ cho IP server production nếu có thể.
- Dùng database user riêng với quyền tối thiểu trên database bot.
- Bật backup/PITR theo chính sách dữ liệu.
- Kiểm tra timezone và thời gian hệ điều hành của server; lệnh hẹn giờ nhận giờ Việt Nam (UTC+7), còn thời gian lưu trong database theo UTC.

## 7. Chạy bằng systemd

Tạo `/etc/systemd/system/check-showbot.service`:

```ini
[Unit]
Description=tutienbotpttsh
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=bot
WorkingDirectory=/opt/check-showbot
EnvironmentFile=/opt/check-showbot/.env
ExecStart=/opt/check-showbot/.venv/bin/python bot.py
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Kích hoạt:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now check-showbot
sudo systemctl status check-showbot
journalctl -u check-showbot -f
```

Chỉ chạy một instance bot Telegram. Không chạy polling và webhook đồng thời.

## 8. Quy trình cập nhật an toàn

```bash
sudo systemctl stop check-showbot
cd /opt/check-showbot
cp .env /root/check-showbot.env.backup
# giải nén hoặc git pull bản mới
source .venv/bin/activate
pip install -r requirements.txt
pytest -q
python3 -m compileall -q .
sudo systemctl start check-showbot
journalctl -u check-showbot -n 100 --no-pager
```

Sau khi bot lên:

1. Gửi `/status` để kiểm tra kết nối.
2. Chọn một nhóm kiểm thử bằng `/sendto` và gửi một tin không nhạy cảm.
3. Tạo lịch cách hiện tại vài phút theo giờ Việt Nam.
4. Xác nhận lịch được gửi đúng một lần.
5. Kiểm tra log không có lỗi MongoDB/Telegram.

Nếu cần rollback, dừng service, khôi phục source bản trước, cài lại dependencies tương ứng và khởi động lại. Không xóa collection `send_schedules` khi rollback; bản cũ có thể không dùng collection này nhưng dữ liệu lịch vẫn cần giữ để bản mới xử lý tiếp.
