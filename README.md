# Tu tiên 

tutienbotpttsh là bot quản lý nhóm Telegram viết bằng Python 3.11+. Bot lưu dữ liệu trong MongoDB Atlas, không dùng SQLite/PostgreSQL. Bot chỉ gửi lời chào khi chủ bot đặt bằng `/loichao`.

## Tính năng

- Yêu cầu thành viên mới xác minh bằng ít nhất một ảnh Telegram hoặc video Telegram gửi trực tiếp trong nhóm trong thời hạn cấu hình.
- Cổng nội quy (mặc định tắt): khi bật, người mới bị khóa chat và phải bấm **✅ Tôi đồng ý** trong 8 giờ; quá hạn thì bị kick. Xác minh chỉ bắt đầu sau khi đồng ý.
- Khi bot bị gỡ quyền quản trị viên, bị thu hồi quyền **Xóa tin nhắn** hoặc **Hạn chế thành viên**, hoặc bị gỡ khỏi nhóm, bot nhắn riêng cho chủ bot biết ngay vì nội quy và xác minh có thể ngừng hoạt động. Nếu bot thiếu quyền kick, bot tạm dừng kick người quá hạn, báo chủ bot một lần, rồi tự chạy lại khi bot có quyền trở lại.
- Thông báo "chỉ hiện với bạn": yêu cầu xác minh, nhắc sai định dạng và xác nhận thành công chỉ người đó thấy. Kèm tin nhắc ngắn trong nhóm có nút **🛡 Xem yêu cầu xác minh** để người đang offline vẫn thấy yêu cầu và bấm mở lại.
- Bảng menu nút bấm 2 cột trong chat riêng với chủ bot, mở bằng `/start` hoặc `/menu`.
- Lưu deadline và trạng thái trong MongoDB; quét lại sau khi bot khởi động lại. Claim lease và cập nhật nguyên tử hạn chế xử lý trùng khi chạy nhiều worker.
- Tự loại thành viên quá hạn sau khi kiểm tra trạng thái thành viên, whitelist và quyền quản trị thực tế trên Telegram.
- Thành viên có thể tự xem trạng thái và chọn mốc cảnh báo riêng từ 1–60 phút; mặc định là 10 phút.
- Lệnh ban, unban, kick, mute, unmute, warn, unwarn và userinfo. Cảnh cáo mặc định đạt 3 lần sẽ kick.
- Khi kick/ban được xác nhận, bot lưu lịch sử tối thiểu rồi xóa hồ sơ xác minh và cảnh cáo của nhóm; whitelist và tùy chọn nhắc riêng được giữ. Thao tác admin trực tiếp trong Telegram cũng được ghi nhận.
- Cấu hình xác minh riêng theo nhóm, whitelist, nhật ký và thống kê từ MongoDB.
- Chống spam lệnh, lọc từ cấm, chống raid và báo cáo thành viên theo cấu hình từng nhóm.
- Tu tiên trong nhóm: chat được +1 linh thạch, `/diem_danh` nhận +50 linh thạch mỗi ngày, có cảnh giới và bảng xếp hạng; linh thạch âm trong dữ liệu cũ được kẹp về 0.
- Khóa chat ban đêm theo giờ Việt Nam bằng `/khoadem`, lời chào riêng từng nhóm bằng `/loichao`, và kênh nhật ký mute/kick/ban bằng `/kenh_nhatky`.
- Duyệt tay hoặc gia hạn xác minh cho thành viên bằng `/duyet_xacminh` và `/giahan_xacminh`.
- Mã hóa AES-256-GCM cho các trường cá nhân trong MongoDB bằng `DATA_ENCRYPTION_KEY`; có script migrate dữ liệu cũ và index `username_hash` để tìm theo username.

## Yêu cầu và phiên bản

Cần Python 3.11 trở lên, MongoDB Atlas và một bot Telegram được tạo qua BotFather. Các phiên bản thư viện đã pin trong `requirements.txt`: python-telegram-bot 22.8 và PyMongo 4.20.2. PTB có API asyncio và hỗ trợ webhook; dự án dùng `AsyncMongoClient` của PyMongo thay cho Motor. [Tài liệu PTB](https://docs.python-telegram-bot.org/en/stable/telegram.ext.application.html) [Tài liệu PyMongo Async](https://www.mongodb.com/docs/languages/python/pymongo-driver/current/reference/migration/)

## Tạo bot và MongoDB Atlas

1. Trong Telegram, nhắn `@BotFather`, chạy `/newbot` và lưu token riêng tư.
2. Tạo cluster MongoDB Atlas. Tạo database user có mật khẩu mạnh và cấp access từ IP của hosting. Nếu IP không cố định, cấu hình network access theo chính sách bảo mật của Atlas.
3. Sao chép connection string dạng `mongodb+srv://...`, thay thông tin user/database phù hợp. Không đưa URI vào GitHub hoặc nhật ký.
4. Thêm bot vào nhóm và cấp quyền administrator gồm quyền ban/restrict members và xóa tin nhắn. Bot cần quyền quản trị viên để gửi thông báo "chỉ hiện với bạn", xóa tin nhắc trong nhóm và kick. Bot cần nhận được tin nhắn thành viên mới và ảnh/video trong nhóm.
5. Tắt Privacy Mode trong BotFather nếu bot không nhận được media thông thường trong nhóm. Kiểm tra quyền quản trị sau khi đổi cấu hình.

## Cấu hình môi trường

Sao chép `.env.example` thành `.env` khi chạy cục bộ. Điền `BOT_TOKEN`, `MONGODB_URI`, `DATA_ENCRYPTION_KEY` (32 byte, mã base64; thiếu hoặc sai bot sẽ dừng) và `OWNER_ID` (Telegram user ID của chủ bot). Nếu để trống `OWNER_ID`, mọi lệnh quản trị và `/sendto` đều bị từ chối. Không chia sẻ tệp `.env`.

Các giá trị chính:

- `BOT_NAME` là tên hiển thị của bot; khi khởi động bot tự đặt tên này trên Telegram (không đổi được username `@...`, phải đổi trong BotFather).
- `VERIFICATION_ENABLED`, `VERIFICATION_HOURS` và `WARNING_LIMIT` là giá trị mặc định cho nhóm mới.
- `VERIFICATION_GRACE_SECONDS` mặc định là 60 giây để xử lý update Telegram đến trễ. Media vẫn phải có timestamp không muộn hơn deadline đã lưu.
- `WEBHOOK_URL` để trống thì bot chạy polling. Để dùng webhook, điền URL gốc HTTPS công khai đã xác minh, `WEBHOOK_SECRET` ngẫu nhiên dài ít nhất 32 ký tự và `PORT` của hosting. Bot đăng ký URL bằng cách nối `WEBHOOK_PATH` vào URL gốc; URL có query, fragment hoặc userinfo bị từ chối.
- `PORT` phải khớp cổng được panel hosting cấp. Endpoint sức khỏe là `/healthz`.

Không gửi token hay mật khẩu trong hội thoại. Dùng tệp `.env` trên máy riêng hoặc mục Environment Variables của hosting.

## Chạy local, kể cả Android

Trên Android có thể dùng Termux nếu phiên bản Python và dependencies cài được trên thiết bị. Cách ổn định hơn là quản lý source trên GitHub rồi chạy bot liên tục trên hosting.

```bash
git clone <URL_REPOSITORY_GITHUB>
cd tutienbotpttsh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Điền giá trị riêng tư vào .env
python bot.py
```

Trên Termux, dùng `python bot.py` thay cho lệnh kích hoạt môi trường Linux nếu shell không hỗ trợ `source`. Android có thể dừng tiến trình nền theo chế độ tiết kiệm pin; không coi điện thoại là nơi lưu dữ liệu chính.

## GitHub

1. Tạo repository riêng tư hoặc công khai tùy nhu cầu.
2. Từ thư mục dự án, chạy `git init`, kiểm tra `git status` và xác nhận `.env` không nằm trong danh sách.
3. Commit source rồi thêm remote GitHub và push theo hướng dẫn của GitHub.
4. Không commit token, URI, tệp backup hoặc thông tin người dùng. Bật xác thực hai lớp cho tài khoản.
5. Trên Android, GitHub Mobile hoặc trình duyệt có thể dùng để quản lý repository; sửa source dài thuận tiện hơn qua editor hỗ trợ Git.

## Triển khai trên Wispbyte

Wispbyte có hướng dẫn chọn port từ trường **Address**, bind web server Python vào `0.0.0.0`, đặt script làm startup, và cấu hình biến môi trường trong mục Startup. [Wispbyte: Host a Simple Website](https://wispbyte.com/kb/static-web-server) [Wispbyte: Startup Settings](https://wispbyte.com/kb/startup-settings)

Tài liệu đó không xác nhận HTTPS cho custom subdomain hay khả năng nhận inbound webhook trên mọi gói/port. Vì vậy không mặc định rằng URL Wispbyte dùng được cho Telegram webhook. Trước khi bật webhook, xác nhận endpoint công khai nhận HTTPS POST từ Telegram, TLS được kết thúc đúng cách và port của ứng dụng được ánh xạ tới URL đó. Nếu chưa xác nhận đủ điều kiện, để `WEBHOOK_URL` trống để dùng polling; đây là fallback vận hành, không phải cách giả lập webhook.

1. Tạo Python server trong Wispbyte và chọn runtime Python tương thích với Python 3.11+.
2. Đưa source lên repository GitHub. Nếu panel có tích hợp GitHub, clone/pull repository; nếu không, tải source qua SFTP hoặc File Manager.
3. Cài `requirements.txt` bằng Startup additional packages hoặc lệnh khởi động phù hợp.
4. Trong Startup command đặt `python bot.py` (hoặc `python3 bot.py` theo image).
5. Trong Server Configuration khai báo `BOT_TOKEN`, `MONGODB_URI`, `MONGODB_DATABASE`, `DATA_ENCRYPTION_KEY`, `OWNER_ID`, `PORT`, `WEBHOOK_URL` và `WEBHOOK_SECRET` khi cần.
6. Dùng port hiển thị trong **Console → Server info → Address** làm `PORT`. Để webhook hoạt động, port ứng dụng và public HTTPS URL phải được ánh xạ tương ứng.
7. Theo dõi log startup và truy cập `/healthz` nếu hosting cho phép gọi endpoint HTTP.

Khi `WEBHOOK_URL` được đặt, bot chạy HTTP listener trong cùng tiến trình, đăng ký webhook Telegram và không chạy polling. Webhook kiểm tra MongoDB trước khi nhận update; nếu database lỗi, endpoint trả 503 để Telegram thử gửi lại. Khi biến này trống, bot xóa webhook cũ nhưng giữ update đang chờ rồi khởi động polling. Không dùng request giả để giữ hosting thức.

## Lệnh

| Lệnh | Chức năng |
| --- | --- |
| `/start`, `/help` | Giới thiệu và trợ giúp; dùng công khai. `/start` trong chat riêng với chủ bot mở bảng menu |
| `/menu` | Mở lại bảng menu nút bấm 2 cột; chỉ chủ bot, trong chat riêng |
| `/noiquy` | Xem nội quy và hướng dẫn dùng bot; dùng công khai. Chủ bot: `/noiquy dat <nội quy>`, `/noiquy bat`, `/noiquy tat` |
| `/verification` | Menu xác minh trong nhóm; mục cá nhân cho mọi người, mục quản trị cho `OWNER_ID` |
| `/status`, `/info` | Trạng thái bot và cấu hình nhóm; chỉ `OWNER_ID` |
| `/sendto`, `/cancel_sendto` | Chỉ chủ bot dùng trong chat riêng để chọn một, nhiều hoặc tất cả nhóm rồi gửi nhiều tin văn bản, ảnh, video hoặc tài liệu; phiên hết hạn sau 15 phút không hoạt động |
| `/schedule_sendto`, `/cancel_scheduled_sendto` | Hẹn nội dung tiếp theo gửi tới các nhóm đang chọn theo giờ Việt Nam (thêm hậu tố `UTC` nếu muốn nhập theo giờ UTC); hủy bản nháp trước khi gửi nội dung |
| `/ban`, `/unban`, `/kick` | Ban, gỡ ban, hoặc kick; chỉ `OWNER_ID` hoặc moderator được gán trong đúng nhóm |
| `/mute [phút]`, `/unmute` | Hạn chế hoặc khôi phục quyền gửi; chỉ `OWNER_ID` hoặc moderator được gán trong đúng nhóm |
| `/warn`, `/unwarn` | Thêm hoặc gỡ cảnh cáo; chỉ `OWNER_ID` hoặc moderator được gán trong đúng nhóm; đủ ngưỡng có thể kick |
| `/userinfo`, `/mod_help` | Chủ bot hoặc moderator được gán trong nhóm; xem thông tin thành viên hoặc quyền moderator |
| `/verification_on`, `/verification_off` | Bật/tắt xác minh cho nhóm; chỉ `OWNER_ID` |
| `/verification_status` | Xem trạng thái xác minh; chỉ `OWNER_ID` |
| `/verification_time <1-168>` | Đặt số giờ cho thành viên mới; chỉ `OWNER_ID` |
| `/verification_pending` | Liệt kê thành viên đang chờ; chỉ `OWNER_ID` |
| `/verification_exempt <user_id> [lý do]` | Thêm/gỡ whitelist bằng `remove <user_id>`; chỉ `OWNER_ID` |
| `/my_verification` | Mỗi thành viên tự xem trạng thái trong nhóm bằng tin nhắn riêng |
| `/my_verification_reminder [1-60]` | Xem hoặc đặt mốc cảnh báo riêng theo nhóm; mặc định 10 phút |
| `/stats` | Thống kê nhóm truy vấn từ MongoDB; chỉ `OWNER_ID` |
| `/logs` | 20 nhật ký gần đây; chỉ `OWNER_ID` |
| `/kickban_history [1-20]` | Lịch sử kick/ban của nhóm hiện tại; chỉ `OWNER_ID`, kết quả gửi riêng qua chat bot |
| `/moderator_add <user_id>`, `/moderator_remove <user_id>` | Chỉ `OWNER_ID` quản lý moderator riêng của nhóm |
| `/warning_limit <1-100>` | Đặt ngưỡng cảnh cáo trước khi kick; chỉ `OWNER_ID` |
| `/duyet_xacminh [user_id]` | Duyệt tay xác minh cho thành viên; chỉ `OWNER_ID` |
| `/giahan_xacminh <giờ> [user_id]` | Cộng thêm giờ vào hạn xác minh đang chờ; chỉ `OWNER_ID` |
| `/khoadem [bat\|tat\|dat HH:MM-HH:MM]` | Khóa chat ban đêm theo giờ Việt Nam; chủ bot hoặc moderator có quyền admin trong nhóm |
| `/loichao <nội dung> \| tat` | Đặt hoặc tắt lời chào riêng của nhóm, có `{name}` là tên người mới; chủ bot hoặc moderator có quyền admin trong nhóm |
| `/kenh_nhatky [tat]` | Đặt nhóm hiện tại làm kênh nhật ký mute/kick/ban; chủ bot hoặc moderator có quyền admin trong nhóm |
| `/tu_tien` | Xem cảnh giới, linh thạch, hạng và bảng xếp hạng tu tiên của nhóm |
| `/diem_danh` | Điểm danh mỗi ngày nhận +50 linh thạch; chat trong nhóm được +1 linh thạch |

`OWNER_ID` là chủ bot và có toàn quyền. Chỉ những Telegram user ID được `OWNER_ID` thêm bằng `/moderator_add <user_id>` trong một nhóm cụ thể mới có quyền moderator phụ trong chính nhóm đó; vai trò admin Telegram không tự động cấp quyền bot. Moderator phụ chỉ được dùng `/ban`, `/unban`, `/kick`, `/mute`, `/unmute`, `/warn`, `/unwarn`, `/userinfo` và `/mod_help`. Quyền này không áp dụng sang nhóm khác. Các lệnh thay đổi cấu hình xác minh, whitelist, ngưỡng cảnh cáo hoặc danh sách moderator, cùng báo cáo/log và `/sendto`, vẫn chỉ dành cho `OWNER_ID`. Gỡ quyền bằng `/moderator_remove <user_id>`; thao tác này vẫn dùng được nếu người đó đã rời nhóm. Mọi lệnh quản trị bị từ chối sẽ được báo riêng cho người dùng khi Telegram cho phép.

`/start` và `/help` dùng công khai; `/my_verification` và `/my_verification_reminder` là lệnh tự phục vụ, mỗi người chỉ thao tác dữ liệu của chính mình. Hai lệnh này dùng trong nhóm cần tra cứu; kết quả và xác nhận gửi riêng. Đặt `/my_verification_reminder 5` hoặc `15` để nhận cảnh báo tương ứng số phút trước hạn; mặc định là 10 phút, phạm vi cho phép 1–60 phút. Người dùng cần mở chat riêng với bot và gửi `/start` để nhận cảnh báo chủ động. Lệnh nhắm thành viên nhận đối số user ID dạng số hoặc reply vào tin nhắn. Bot vẫn kiểm tra vai trò Telegram thực tế của mục tiêu và không kick/ban owner hoặc admin nhóm.

### Nội quy nhóm

Cổng nội quy mặc định **tắt**. Chủ bot bật bằng `/noiquy bat`, tắt bằng `/noiquy tat`, đổi nội quy bằng `/noiquy dat <nội quy>` hoặc reply vào tin mẫu (tối đa 3000 ký tự). Trước khi bật nội quy hoặc xác minh (`/noiquy bat`, `/verification_on`, nút **Bật xác minh** trong `/verification`), bot kiểm tra quyền quản trị viên của mình trong nhóm. Nếu bot chưa là quản trị viên hoặc thiếu quyền **Xóa tin nhắn** hay **Hạn chế thành viên**, bot báo ngay lý do và không bật. Khi bật, người mới vào nhóm bị khóa quyền gửi và nhận nội quy dạng tin "chỉ hiện với bạn" kèm nút **✅ Tôi đồng ý**. Họ phải bấm đồng ý trong 8 giờ, nếu không sẽ bị kick. Sau khi đồng ý, bot mở chat và bắt đầu tính hạn xác minh. Nội quy cũng gửi kèm một tin nhắc ngắn trong nhóm có nút **📜 Xem nội quy**; chỉ đúng người đó bấm được nút này.

### Thông báo "chỉ hiện với bạn"

Yêu cầu xác minh khi vào nhóm, tin nhắc sai định dạng và tin xác nhận thành công được gửi dạng "chỉ hiện với bạn", chỉ thành viên đó thấy. Telegram không đảm bảo người đang offline nhận được tin này, nên bot gửi thêm một tin nhắc ngắn trong nhóm có nhắc tên và nút **🛡 Xem yêu cầu xác minh**. Bấm nút, bot gửi lại yêu cầu dạng "chỉ hiện với bạn". Tin nhắc trong nhóm bị xóa khi người đó xác minh xong hoặc bị kick. Cảnh báo trước hạn vẫn gửi riêng; nếu Telegram không cho gửi riêng (người đó chưa mở chat với bot hoặc đã chặn bot), bot nhắc ngắn trong nhóm. Bot cần là quản trị viên để gửi và xóa các tin này.

### Bảng menu `/start` và `/menu`

Trong chat riêng với bot, chủ bot gửi `/start` hoặc `/menu` để mở bảng menu nút bấm 2 cột (thay cho việc gõ lệnh):

- 📢 Gửi tin | 🕒 Lịch gửi
- 📜 Lịch sử gửi | 📚 Thư viện gửi
- 📈 Báo cáo | 🚫 Danh sách đen
- 🛡 Nội quy | 🧹 Hủy gửi
- ⚙️ Trạng thái | ❓ Trợ giúp
- 💎 Tu tiên | 🌙 Khóa đêm
- 👋 Lời chào | 🧾 Nhật ký

Các nút nhóm như Khóa đêm, Lời chào, Nhật ký và Tu tiên cần dùng trong nhóm; bấm trong chat riêng sẽ được báo dùng trong nhóm.

Bấm nút nào thì bot chạy đúng thao tác đó, giống như gõ lệnh. Người khác gửi `/start` trong chat riêng không thấy bảng menu này.

### Gửi nội dung từ chat riêng

Chủ bot cần đặt `OWNER_ID` trong `.env` hoặc Environment Variables. Mở chat riêng với bot, gửi `/sendto`, bấm chọn một hoặc nhiều nhóm trong danh sách, hoặc dùng **Chọn tất cả**, rồi bấm **Gửi đến ... nhóm** để xác nhận. Bot mở menu thao tác gồm **Gửi ngay**, **Hẹn giờ gửi** và **Hủy phiên**. Khi chọn gửi ngay, gửi liên tiếp nhiều tin văn bản, ảnh, video hoặc tài liệu; mỗi nội dung được gửi tuần tự tới tất cả nhóm đã chọn. Album ảnh/video được sao chép thành album ở từng nhóm. Phiên tự hết hạn sau 15 phút không hoạt động; dùng `/cancel_sendto` để kết thúc sớm. Danh sách chỉ gồm nhóm bot đã biết mà chủ bot hiện còn tham gia; bot kiểm tra quyền thành viên lúc xác nhận và trước mỗi lần gửi. Bot sao chép nội dung vào nhóm mà không lưu tệp hay nội dung vào MongoDB.

Nếu mất kết nối khi sao chép ngay, kết quả có thể chưa rõ. Bot đóng phiên để tránh gửi trùng; hãy kiểm tra nhóm trước khi chạy lại `/sendto`. Telegram không hỗ trợ khóa chống trùng cho thao tác sao chép này.

### Hẹn giờ gửi nội dung

Sau khi dùng `/sendto` và xác nhận một hoặc nhiều nhóm, dùng cú pháp sau trong chat riêng với bot:

```text
/schedule_sendto 2026-12-20 15:30
```

Giờ nhập theo giờ Việt Nam (UTC+7). Nếu muốn nhập theo giờ UTC, thêm hậu tố `UTC`, ví dụ `/schedule_sendto 2026-12-20 15:30 UTC`. Có thể thêm `daily` hoặc `weekly` để gửi lặp hàng ngày hoặc hàng tuần. Sau đó gửi **một văn bản, ảnh, video, tài liệu hoặc album**. Nội dung được lưu bằng `chat_id` và `message_id`, không tải tệp vào MongoDB; scheduler sẽ gửi tới các nhóm đã chọn tại thời điểm đã hẹn. Lịch vẫn tồn tại sau khi bot restart. Dùng `/cancel_scheduled_sendto` để hủy bản nháp trước khi gửi nội dung. Nếu lỗi mạng xảy ra khi lịch đang chạy, lịch chuyển sang `uncertain` và không tự gửi lại để tránh trùng; cần kiểm tra các nhóm rồi xử lý thủ công.

### Triển khai bản cập nhật lên server

1. Sao lưu `.env` và xác nhận MongoDB Atlas đã bật backup/point-in-time nếu đang dùng cho production. Không commit `.env`.
2. Dừng bot cũ hoặc đưa service vào maintenance để tránh chạy hai scheduler cùng lúc trong lúc cập nhật. Thiết kế claim lease vẫn bảo vệ lịch khỏi worker trùng, nhưng chỉ nên chạy một instance bot Telegram.
3. Giải nén bản phát hành, cài đúng dependencies và chạy kiểm tra:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pytest -q
python3 -m compileall -q .
```

4. Sao chép `.env.example` thành `.env`, điền `BOT_TOKEN`, `MONGODB_URI`, `MONGODB_DATABASE`, `OWNER_ID`, rồi để `WEBHOOK_URL` trống nếu server chưa có HTTPS public ổn định. Với webhook, bắt buộc dùng HTTPS public, `WEBHOOK_SECRET` ngẫu nhiên 32–256 ký tự và `PORT` đúng port được cấp.
5. Khởi động bằng `python3 bot.py`, kiểm tra log kết nối MongoDB/Telegram và gọi `/healthz` nếu bật webhook. Khi khởi động, bot tự tạo index `send_schedules`; không cần tạo collection thủ công.
6. Kiểm thử trên một nhóm riêng: chọn nhóm bằng `/sendto`, gửi ngay một tin, sau đó đặt lịch cách hiện tại vài phút theo giờ Việt Nam. Xác nhận tin được gửi và record lịch chuyển sang `sent` trong MongoDB. Không kiểm thử bằng nội dung nhạy cảm.
7. Cấu hình process manager để tự khởi động lại, ví dụ systemd:

```ini
[Unit]
Description=tutienbotpttsh
After=network-online.target

[Service]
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

Sau khi cập nhật file service, chạy `sudo systemctl daemon-reload`, `sudo systemctl enable --now check-showbot` và xem `journalctl -u check-showbot -f`. Không chạy đồng thời polling và webhook; chọn đúng một chế độ trong `.env`.

Nếu người khác dùng bất kỳ slash command nào, bot sẽ thử gửi riêng thông báo “Bạn không có quyền sử dụng lệnh này.” Telegram chỉ cho bot bắt đầu cuộc trò chuyện riêng khi người dùng đã mở chat và nhấn Start; nếu Telegram chặn tin nhắn riêng, bot sẽ báo trong chat nguồn cách mở chat với bot.

## MongoDB và khôi phục

Các collection gồm `users`, `groups`, `verification`, `verification_preferences`, `warnings`, `whitelist`, `moderation_logs`, `kickban_history`, `group_settings` và `kick_recovery`. Mốc nhắc được lưu riêng theo cặp nhóm/người dùng trong `verification_preferences`; bản ghi xác minh có `reminder_at` để scheduler tìm các cảnh báo đến hạn bằng index. Index unique theo user/group ngăn bản ghi xác minh, cảnh cáo hoặc whitelist trùng; `kick_recovery` dùng mã yêu cầu duy nhất để không phát lại thao tác kick. `kickban_history` lưu lịch sử tối thiểu theo nhóm và một hàng đợi MongoDB để thử lại việc xóa dữ liệu nếu database tạm thời lỗi. Mọi bản ghi liên quan nhóm đều lưu `group_id`; thời gian lưu theo UTC.

Sau khi thao tác kick/ban thành công và lịch sử được ghi bền vững, bot xóa dữ liệu trong `verification` và `warnings` của đúng nhóm đó. Lịch sử vẫn giữ ID nhóm/người dùng, tên nếu Telegram cung cấp, action, lý do, tác nhân và thời gian để tra cứu. `whitelist`, tùy chọn nhắc riêng và hồ sơ `users` dùng chung được giữ nguyên. Dữ liệu mới hơn thời điểm action không bị xóa bởi một tác vụ cleanup chạy trễ. `/kickban_history` chỉ truy vấn nhóm nơi lệnh được gọi và gửi kết quả riêng cho `OWNER_ID`.

Với `/ban` hoặc `/kick` do bot thực hiện, lịch sử lưu lý do được cung cấp. Telegram không gửi lý do trong `ChatMemberUpdated` khi một admin khác thao tác trực tiếp; trường hợp này được ghi với thông báo rõ rằng lý do không được Telegram cung cấp. Cập nhật bot tự thực hiện được bỏ qua ở listener để tránh ghi trùng vì lệnh và scheduler đã ghi sự kiện của mình.

Scheduler đọc deadline và recovery đã lưu trong MongoDB sau mỗi lần khởi động. Nếu MongoDB tạm thời mất kết nối, vòng lặp sẽ ghi log và thử lại ở chu kỳ sau. Tác vụ dùng lease có hạn và retry với backoff. Khi admin tắt xác minh, các task pending chưa bắt đầu kick được đánh dấu dừng; thao tác Telegram đã chuyển sang trạng thái executing có thể hoàn tất.

Lệnh kick thủ công ghi `ban_started` vào MongoDB trước khi gọi Telegram. Chỉ sau khi Telegram xác nhận ban và MongoDB lưu được `unban_pending`, scheduler mới tự khôi phục bước unban. Nếu tiến trình dừng khi còn `ban_started` và Telegram báo người đó đang bị ban, bot đánh dấu `uncertain_ban`, ghi lịch sử và không tự unban vì không thể chứng minh lệnh ban hiện tại thuộc bot. Admin cần kiểm tra trạng thái rồi tự quyết định có unban hay không. Nếu đã ở `unban_pending` nhưng người đó không còn bị ban, tác vụ được kết thúc mà không ban lại. Khi kick hoàn tất, recovery row kết thúc sau khi sự kiện lịch sử đã được lưu; nếu xóa hồ sơ bị gián đoạn, scheduler thử lại từ `kickban_history`.

Telegram không cung cấp danh tính tác nhân của trạng thái ban trong `get_chat_member`. Vì vậy, nếu một admin khác áp lệnh ban đúng lúc bot đang phục hồi trạng thái `unban_pending`, API không cho phép phân biệt lệnh ban đó với lệnh ban của bot; cần tránh thao tác ban song song trong lúc recovery.

MongoDB bật retry cho thao tác đọc/ghi có thể retry an toàn. Khi khởi động, bot tự thử lại lỗi kết nối MongoDB với exponential backoff có jitter, tối đa 60 giây; lỗi URI hoặc xác thực dừng ngay để tránh chờ vô hạn do cấu hình sai. Telegram dùng timeout kết nối/đọc/ghi riêng; polling dùng long-poll 30 giây và thử lại bootstrap vô hạn. Khởi tạo Telegram và đăng ký webhook cũng tự thử lại khi gặp lỗi mạng. Các lần đọc trạng thái thành viên dùng tối đa 3 lần thử. Handler xác minh thử tối đa 6 lần cho thao tác đọc/upsert MongoDB idempotent; log và lệnh gửi/ban/cảnh cáo không bị tự phát lại sau timeout vì Telegram có thể đã nhận yêu cầu.

Webhook trả HTTP 503 nếu MongoDB chưa sẵn sàng trước khi update vào hàng đợi. Sau khi endpoint trả 200, PTB giữ update trong hàng đợi của tiến trình; bot chưa có hàng đợi update bền vững riêng. Nếu MongoDB mất kết nối sau thời điểm đó và handler hết số lần retry, Telegram không tự gửi lại update đã được xác nhận. Scheduler vẫn phục hồi deadline đã lưu trong MongoDB sau khi kết nối hoạt động lại.

## Kiểm thử và xử lý lỗi

```bash
pip install -r requirements-dev.txt
pytest -q
python -m compileall -q .
./scripts/test_coverage.sh
```

`tests/test_cleanup_integration.py` dùng `mongomock` để chạy các truy vấn MongoDB cleanup trên database giả lập trong bộ nhớ, không kết nối Atlas. Chạy riêng bằng `pytest -q tests/test_cleanup_integration.py`.

Script coverage chạy toàn bộ bộ test, in phần trăm bao phủ theo từng tệp và tạo `htmlcov/index.html` cùng `coverage.xml`. Có thể đặt ngưỡng tối thiểu, ví dụ `COVERAGE_MIN=70 ./scripts/test_coverage.sh`; báo cáo được tạo nhưng ngưỡng mặc định không chặn build.

Lỗi `BOT_TOKEN`/`MONGODB_URI`: kiểm tra Environment Variables hoặc `.env`. Lỗi MongoDB timeout: kiểm tra URI, database user, network access và quyền cluster. Bot không thấy ảnh/video: kiểm tra privacy mode, quyền admin và loại media. Webhook không tới: kiểm tra URL HTTPS từ bên ngoài, secret header, port ánh xạ và log Wispbyte; xóa `WEBHOOK_URL` để chuyển về polling khi chưa xác minh được webhook.

## Nguồn kỹ thuật

- [python-telegram-bot Application API](https://docs.python-telegram-bot.org/en/stable/telegram.ext.application.html)
- [MongoDB: Migrate to PyMongo Async](https://www.mongodb.com/docs/languages/python/pymongo-driver/current/reference/migration/)
- [Wispbyte: Host a Simple Website](https://wispbyte.com/kb/static-web-server)
- [Wispbyte: Startup Settings](https://wispbyte.com/kb/startup-settings)
