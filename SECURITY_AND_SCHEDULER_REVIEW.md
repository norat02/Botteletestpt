# Rà soát bảo mật và xử lý xung đột ban/unban

## Kết luận

Source đã có cải tiến về URL webhook, recovery cho kick thủ công và một số nhánh recovery của scheduler. Tuy nhiên, scheduler vẫn có một đường unban từ `ban_started` sau lần đọc trạng thái thành viên thứ hai. Việc tái sử dụng document cho lượt xác minh mới cũng chưa xóa `kick_phase` cũ. Hai lỗi này được phân tích trong kế hoạch khắc phục nhưng chưa được vá trong source; kết luận trước đó rằng scheduler đã loại bỏ unban mơ hồ là chưa chính xác.

## State machine deadline trong `services/scheduler.py`

| Trạng thái | Ý nghĩa | Xử lý khi scheduler khôi phục |
| --- | --- | --- |
| `pending` | Đang đợi hết thời hạn xác minh | Khi quá hạn, scheduler claim bằng lease MongoDB, kiểm tra cài đặt nhóm, whitelist và trạng thái thành viên Telegram. |
| `processing` | Một worker đang xử lý bản ghi đã claim | Lease cho phép worker khác nhận lại nếu tiến trình dừng và lease hết hạn. |
| `executing` | Bản ghi đã vượt qua kiểm tra nguyên tử và đang thực hiện kick | Có thể claim lại sau khi lease hết hạn. `begin_expiration_kick()` ngăn kick nếu thành viên đã xác minh trong lúc scheduler kiểm tra. |
| `ban_started` | Bot đã ghi ý định ban trước khi gọi Telegram; chưa chứng minh Telegram đã thực hiện lệnh | Lần đọc đầu tiên trong nhánh recovery chuyển `BANNED` sang `uncertain_ban`. Nhưng nếu lần đọc đầu chưa thấy ban, lần đọc thứ hai có thể đưa `BANNED` vào nhánh unban. Lỗi còn tồn tại này được mô tả bên dưới. |
| `unban_pending` | Telegram đã trả thành công cho lệnh ban và bot đã lưu trạng thái này trước khi gọi unban | Nếu còn `BANNED`, scheduler chỉ gọi unban, không gọi ban lại. Nếu không còn bị ban, scheduler hoàn tất mà không kick lại. Lỗi tạm thời được retry. |
| `retry` | Một bước xử lý thất bại và có thời điểm thử lại | Scheduler đợi `retry_at`, sau đó claim bằng lease mới. |
| `uncertain_ban` | Không thể xác định ban hiện tại thuộc bot hay admin khác | Đây là trạng thái kết thúc tự động. Admin cần kiểm tra và quyết định có unban hay không. |

### Vì sao `ban_started` và `unban_pending` không thể xử lý giống nhau

Scheduler ghi `ban_started` trước lệnh ban để còn dấu vết nếu tiến trình dừng. Nếu bot bị dừng sau khi Telegram đã nhận lệnh nhưng trước khi MongoDB lưu được `unban_pending`, trạng thái trong MongoDB không chứng minh ai đã ban thành viên. Việc tự unban trong nhánh này có thể hủy một lệnh ban của admin. Bản vá vì vậy ưu tiên không gỡ nhầm và chuyển trường hợp đang bị ban sang `uncertain_ban`.

`unban_pending` chỉ được lưu sau khi Telegram xác nhận lệnh ban thành công. Bản ghi này chứng minh bot đã bắt đầu kick và phải hoàn tất bước unban. Khi khôi phục, scheduler không ban lại; nó chỉ gỡ ban nếu thành viên vẫn đang bị cấm, hoặc kết thúc nếu thành viên đã không còn bị cấm.

Telegram không trả về tác nhân đã tạo trạng thái ban qua `get_chat_member`. Do đó vẫn có một cửa sổ xung đột: admin khác có thể ban người đó sau khi bot lưu `unban_pending` nhưng trước khi bot/scheduler gọi unban. Khi đó API không phân biệt được lệnh ban mới của admin với lệnh ban của bot. README ghi rõ giới hạn này; tránh thao tác ban song song trong lúc recovery.

## Recovery cho lệnh kick thủ công

Lệnh `/kick` và kick do đạt ngưỡng cảnh cáo tạo bản ghi trong collection `kick_recovery` trước khi gọi Telegram. `request_id` duy nhất ngăn cùng một update phát lại lệnh ban. Bản ghi bắt đầu ở `ban_started` với lease. Sau khi Telegram xác nhận ban, bot phải cập nhật có điều kiện sang `unban_pending` bằng đúng `claimed_by` trước khi gọi unban.

Nếu unban lỗi, bot ghi `retry_at`; scheduler sẽ claim lại và thử khôi phục. Nếu tiến trình dừng, lease hết hạn sẽ cho phép scheduler nhận việc. Nếu kết quả ban chưa rõ, scheduler đọc trạng thái Telegram nhưng không tự unban khi bản ghi còn `ban_started` và thành viên đang bị ban. Các trạng thái cuối, lỗi gần nhất và log recovery được giữ trong MongoDB.

## Sáu rủi ro và bản vá

1. **Nối URL webhook sai khi base URL có query hoặc fragment.** `config.py` xác thực HTTPS, hostname, port, userinfo, query, fragment và path. `build_webhook_url()` dùng `urlsplit()`/`urlunsplit()` để giữ prefix của URL và nối route. `WEBHOOK_SECRET` bắt buộc khi bật webhook và phải dài 32–256 ký tự URL-safe. Hosting vẫn phải được xác nhận có endpoint HTTPS công khai trước khi bật.
2. **Tự unban khi `ban_started` không chứng minh ai đã ban.** Kiểm tra recovery đầu tiên chuyển trạng thái đang bị ban sang `uncertain_ban`. Nhưng ở lần đọc thành viên thứ hai, code hiện tại gọi unban nếu `kick_phase` là `ban_started` hoặc `unban_pending`. Do đó, lệnh ban của admin xuất hiện giữa hai lần đọc có thể bị gỡ. Đây là lỗi chưa vá; xem đề xuất ở `SCHEDULER_REMEDIATION_PLAN.md`.
3. **Kick thủ công có thể để người dùng bị cấm nếu unban lỗi hoặc tiến trình dừng.** Bot lưu phase vào collection MongoDB riêng. Lỗi unban được retry có backoff; `unban_pending` được scheduler phục hồi sau restart. Nếu ban chưa được xác nhận, bot không tự gỡ ban mơ hồ.
4. **Write xác minh đã commit nhưng phản hồi DB bị mất, khiến retry bỏ prompt hoặc log.** Xác minh đối soát theo Telegram `message_id`. Log dùng `event_id` với upsert idempotent. Trạng thái prompt được lưu để nhận biết việc gửi hướng dẫn. Các lần retry giới hạn cho thao tác DB có thể lặp an toàn.
5. **Lỗi audit sau khi tăng cảnh cáo làm lệch thông báo hoặc kích hoạt thao tác lặp.** Handler đọc ngưỡng trước khi tăng cảnh cáo. Lỗi audit được ghi log nhưng không biến thao tác moderation đã thành công thành thất bại. Lệnh kick ngưỡng dùng cùng durable recovery như `/kick`.
6. **Kết quả sao chép mơ hồ có thể gửi nội dung trùng.** `/sendto` hỗ trợ nhiều tin liên tiếp và gom album bằng `copy_messages`. Khi gặp `NetworkError` từ `copy_message` hoặc `copy_messages`, bot đóng phiên, không tự gửi lại và yêu cầu chủ bot kiểm tra nhóm trước khi mở phiên mới.

## Lỗ hổng scheduler chưa được vá

Trong `services/scheduler.py`, dòng 61–65 cho phép unban ở lần kiểm tra thành viên thứ hai khi phase là `ban_started`. Test hiện có kiểm tra trường hợp `ban_started` đã bị ban ngay từ lần đọc đầu, nhưng chưa kiểm tra thành viên đổi từ `MEMBER` sang `BANNED` giữa hai lần đọc.

Trong `services/database_service.py`, dòng 124–133 khi tạo lượt xác minh mới chỉ xóa `lease_until`, `claimed_by` và `last_error`. Code chưa xóa `kick_phase`, nên phase của lượt cũ có thể bị giữ lại. Test hiện có chưa xác nhận lượt mới xóa các phase `ban_started` và `unban_pending`.

Các mục về fencing token, audit outbox, hàng chờ review và chính sách unban sau restart trong `SCHEDULER_REMEDIATION_PLAN.md` là đề xuất, không phải bản vá đã áp dụng. Bộ test đạt không bao gồm các trường hợp hồi quy scheduler vừa nêu.

## Cảnh báo xác minh và hiệu suất scheduler

Tùy chọn cảnh báo được lưu trong collection `verification_preferences`, khóa unique theo `group_id` và `user_id`. Giá trị được giới hạn từ 1 đến 60 phút; mặc định là 10. Khi có lượt xác minh pending, trường `reminder_at` ghi mốc đến hạn để worker không phải tính thời gian trên toàn bộ bản ghi.

Truy vấn claim dùng `verification_status`, `reminder_at <= now` và `deadline > now`, có index ghép bắt đầu bằng `verification_status` và `reminder_at`. Scheduler đọc lại đúng một bản ghi theo cặp nhóm/người dùng để xác nhận claim còn hiệu lực; không cần truy vấn tên nhóm từ collection khác. Khi hết bản ghi đến hạn, nhánh tương thích cũ chỉ tìm hồ sơ pending có `reminder_at` còn thiếu và deadline trong tối đa 60 phút tới. Đây là cửa sổ bị chặn theo index deadline, không phải quét không giới hạn cả collection.

## Kiểm tra đã chạy

- `python3 -m compileall -q .` thành công.
- `pytest -q`: 102 test đạt, gồm xem trạng thái và mốc nhắc riêng, đặt mốc tùy chọn, từ chối giá trị sai, quyền lệnh tự phục vụ, index và backfill legacy.
- Smoke test `register_handlers()`: 33 handler được đăng ký, bao gồm `/my_verification` và `/my_verification_reminder`.
- `python3 -m pip check`: không có dependency lỗi.
- ZIP `/home/ubuntu/Check-ShowBot.zip`: CRC đạt, 44 tệp, không chứa `.env` hoặc cache; verifier chạy `compileall`, 102 test và `pip check` từ bản giải nén.
- Smoke test trên bản giải nén: 33 handler đăng ký thành công; hai lệnh tự phục vụ có mặt.

Kiểm thử tự động không xác nhận được TLS, port forwarding hoặc khả năng nhận webhook thực tế trên hosting; các điều kiện public HTTPS cần được kiểm tra ở môi trường triển khai.
