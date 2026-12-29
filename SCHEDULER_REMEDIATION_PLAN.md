# Kế hoạch khắc phục scheduler và rà soát gói ZIP

## Ưu tiên sửa hai lỗi state machine trước

Nên sửa hai lỗi xử lý trạng thái trước khi dựa vào recovery tự động trong production: nhánh `ban_started` có một đường rẽ có thể unban nhầm sau lần đọc trạng thái thứ hai, và dữ liệu `kick_phase` cũ chưa được xóa khi thành viên tạo lượt xác minh mới. Tiếp theo nên gia cố fencing token, hàng đợi rà soát thủ công và audit bền vững.

## 1. Chặn đường unban nhầm từ `ban_started`

Trong `process_claimed_expiration()`, scheduler đọc trạng thái thành viên khi có `ban_started` hoặc `unban_pending`. Nếu lần đọc đầu tiên thấy `BANNED` trong `ban_started`, code đánh dấu `uncertain_ban`, đây là hành vi đúng.

Nhưng nếu lần đọc đầu tiên thấy thành viên chưa bị ban, scheduler tiếp tục đọc settings/whitelist rồi gọi `get_chat_member()` lần nữa. Nếu admin ban thành viên trong khoảng đó, nhánh sau hiện unban khi `kick_phase` thuộc `{"ban_started", "unban_pending"}`. Tình huống đó có thể gỡ lệnh ban vừa được admin áp dụng.

Sửa nhánh sau để chỉ cho phép unban tự động khi `kick_phase == "unban_pending"`. Nếu phase vẫn là `ban_started` và lần đọc ở bất kỳ vị trí nào thấy `BANNED`, kết thúc bằng `uncertain_ban`, ghi sự kiện review và không gọi unban. Trước khi tạo lệnh ban mới, giữ một lần kiểm tra thành viên sát với API call nhất có thể. Thêm test cho trạng thái đổi từ `MEMBER` sang `BANNED` giữa hai lần đọc; khẳng định bot không gọi unban.

## 2. Xóa phase của lượt xác minh cũ khi thành viên tham gia lại

`add_member_for_verification()` tái sử dụng document cũ khi mở lượt mới, nhưng update hiện tại không `$unset` `kick_phase`. Nếu lượt trước kết thúc với `unban_pending`, lượt mới có thể bị hiểu nhầm là tác vụ phục hồi cũ và được đánh dấu hoàn tất mà không xử lý deadline mới.

Khi mở lượt mới, xóa `kick_phase`, `lease_until`, `claimed_by`, `retry_at`, `last_error` và dữ liệu kết thúc cũ trong cùng thao tác MongoDB cập nhật deadline. Tốt hơn là cấp mỗi lượt một `episode_id` mới. Mọi claim, đổi phase, finish và retry phải lọc theo `episode_id`, tránh worker cũ hoàn tất nhầm lượt mới.

Thêm test tái tham gia sau các phase cũ `ban_started` và `unban_pending`. Xác nhận lượt mới có deadline mới, trạng thái `pending` và không mang phase cũ.

## 3. Dùng fencing token cho lease

Lease 120 giây hạn chế hai worker cùng claim, nhưng không dừng một worker cũ đang chờ Telegram API khi lease hết hạn. Worker mới có thể nhận việc trong khi worker cũ vẫn tiếp tục lệnh ban/unban. Các hàm `set_kick_phase()`, `finish_expiration()` và `retry_expiration()` hiện không trả trạng thái thành công/thất bại cho caller.

Mỗi lần claim nên tạo `claim_token` ngẫu nhiên hoặc tăng `claim_generation`. Gia hạn lease trước các thao tác mạng dài. Mọi thay đổi phase phải dùng compare-and-set theo `group_id`, `user_id`, `episode_id`, `claim_token` và phase trước đó. Kiểm tra `modified_count`; nếu claim đã mất thì dừng mọi side effect chưa gửi. Worker cũ không thể bị hủy lệnh Telegram đã gửi, nên khi mất claim sau một kết quả API mơ hồ phải chuyển sang review thay vì tự suy đoán.

Kiểm thử hai worker cùng claim, lease hết hạn khi worker đầu đang chờ API và worker cũ ghi phase sau khi token đã đổi.

## 4. Chọn chính sách unban khi khôi phục

`unban_pending` ghi nhận Telegram từng xác nhận lệnh ban của bot. Tuy nhiên `get_chat_member()` chỉ trả trạng thái hiện tại, không cho biết ai đã áp lệnh ban gần nhất. Admin có thể ban người đó sau khi bot lưu `unban_pending` nhưng trước lúc recovery unban.

Có hai chính sách:

- **Ưu tiên tuyệt đối không gỡ ban của admin:** khi tiến trình khởi động lại và thấy thành viên vẫn `BANNED`, chuyển sang `unban_review_required`. Báo cho chủ bot và chỉ unban sau xác nhận thủ công. Cách này có thể để ban của bot tồn tại lâu hơn nếu không ai xử lý hàng chờ.
- **Ưu tiên tự khôi phục:** tiếp tục unban tự động ở `unban_pending`, đồng thời ghi audit, cảnh báo admin khi recovery bắt đầu và chấp nhận rõ ràng rủi ro ban song song. Khóa MongoDB theo group/user giúp tuần tự hóa các thao tác của bot, nhưng không khóa được admin dùng Telegram trực tiếp.

Nếu mục tiêu là bảo đảm không bao giờ unban nhầm lệnh của người thật, chọn chính sách review thủ công cho mọi trường hợp restart còn `BANNED`. Telegram không có API compare-and-unban theo tác nhân hoặc revision.

## 5. Làm rõ retry và hàng chờ xử lý thủ công

Phân loại lỗi Telegram. Retry `NetworkError`, timeout, rate limit và lỗi máy chủ tạm thời với backoff/jitter. Lỗi quyền, tham số hoặc cấu hình nên chuyển sang `needs_admin` thay vì retry vô hạn. Với unban chưa hoàn tất, giữ bản ghi bền vững và báo trạng thái rõ thay vì đóng task như thành công.

Thêm truy vấn hoặc lệnh chỉ chủ bot có thể dùng để liệt kê `uncertain_ban`, `unban_review_required` và `needs_admin`. Mỗi mục nên hiển thị group, user, thời gian, phase và lỗi cuối. Ghi log có `event_id` ổn định; thao tác xác nhận unban thủ công cũng phải có audit event riêng. Thông báo nhóm hoặc chủ bot khi task chuyển vào hàng chờ review, không chỉ dựa vào 20 log gần nhất.

## 6. Gắn audit với trạng thái bền vững

Một số nhánh scheduler ghi trạng thái terminal rồi mới gọi `log_action()`. Nếu DB log lỗi, record đã terminal nên không được claim lại; sự kiện audit có thể mất. Dùng outbox nhỏ trong MongoDB: trong cùng cập nhật trạng thái lưu `audit_pending` cùng event data, sau đó worker ghi log bằng `event_id` idempotent rồi đánh dấu outbox hoàn tất. Nếu deployment hỗ trợ transaction MongoDB, có thể ghi state và log trong cùng transaction.

## Rà soát sáu rủi ro

1. **Webhook URL:** bản vá dùng `urlsplit()`/`urlunsplit()` và từ chối query, fragment, userinfo cùng cấu hình URL không hợp lệ. Secret được bắt buộc khi bật webhook và giới hạn 32–256 ký tự URL-safe. Dùng secret ngẫu nhiên như `secrets.token_urlsafe(32)`; độ dài kiểm tra không thể tự chứng minh entropy. HTTPS công khai, TLS và port Wispbyte vẫn cần kiểm tra ở hosting.
2. **`ban_started` mơ hồ:** bản vá đã tránh unban ở nhánh khôi phục ban đầu. Cần thêm chỉnh sửa ở mục 1 để đóng đường unban còn lại sau lần đọc thành viên thứ hai.
3. **Kick thủ công:** đã có collection MongoDB `kick_recovery`, request ID, lease, phase `unban_pending` và retry. Cần bổ sung hàng chờ review hiển thị, kiểm tra kết quả CAS khi finish/defer và chọn chính sách restart unban ở mục 4.
4. **Write xác minh và audit:** đối soát xác minh theo Telegram message ID, log sự kiện theo `event_id` và lưu trạng thái prompt. Hãy giữ test mô phỏng commit thành công nhưng response mất. Nên đối chiếu đường audit scheduler bằng outbox như mục 6.
5. **Cảnh cáo:** handler đã đọc ngưỡng trước khi tăng và lỗi audit không biến moderation thành thất bại. `add_warning()` vẫn dùng `$inc` mà không nhận ID update idempotent; nếu cùng Telegram update được xử lý lại sau write mơ hồ, counter có thể tăng lần nữa. Dùng collection `warning_events` có unique key `(group_id, update_id)` hoặc event ledger và đọc lại kết quả đã commit trước khi tăng.
6. **`/sendto`:** source hiện hỗ trợ gửi nhiều tin liên tiếp và gom album ảnh/video bằng `copy_messages`. Khi `copy_message` hoặc `copy_messages` gặp `NetworkError`, phiên đóng và bot không gửi lại tự động. Chủ bot phải kiểm tra nhóm trước khi tạo phiên mới; Telegram không cung cấp idempotency key cho các lần sao chép này. Cần kiểm thử cả album có kết quả một phần mơ hồ vì vài message có thể đã tới nhóm trước khi lỗi xảy ra.

## Giới hạn kỹ thuật còn lại

Bot có thể serialize các thao tác của chính nó bằng MongoDB lease. Bot không thể khóa thao tác admin trong Telegram. API hiện tại cũng không cho biết tác nhân sở hữu trạng thái ban. Vì vậy chỉ review thủ công mới đáp ứng yêu cầu nghiêm ngặt “không tự gỡ lệnh ban của admin”; recovery tự động có thể giảm thời gian bị ban nhưng không loại bỏ race này.

## Kết quả kiểm tra ZIP

Scheduler cảnh báo dùng index ghép có `reminder_at`; truy vấn chính chỉ claim bản ghi đến mốc nhắc và chưa hết hạn. Backfill bản ghi cũ được giới hạn trong cửa sổ deadline tối đa 60 phút, tương ứng giới hạn tùy chọn của người dùng. Preference riêng dùng khóa unique theo nhóm và người dùng.

ZIP `/home/ubuntu/Check-ShowBot.zip` có 44 tệp, CRC đạt và không chứa `.env` hay cache. Trên bản giải nén, `compileall`, 102 test và `pip check` đều đạt; smoke test đăng ký 33 handler, gồm hai lệnh tự phục vụ.
