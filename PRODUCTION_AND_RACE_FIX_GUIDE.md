# Hướng dẫn vá race ban/unban và kiểm tra production

## Kết quả chạy test và coverage

Script `scripts/test_coverage.sh` chạy toàn bộ test bằng `pytest-cov`. Lần chạy hiện tại đạt 102 test và tổng coverage là 51%: 1.717 câu lệnh được đo, 837 câu lệnh chưa chạy. Báo cáo theo tệp nằm trong `htmlcov/index.html`; XML dùng cho CI nằm ở `coverage.xml`.

Cài công cụ kiểm thử và chạy từ thư mục dự án:

```bash
python -m pip install -r requirements-dev.txt
./scripts/test_coverage.sh
```

Muốn đặt ngưỡng tối thiểu, dùng `COVERAGE_MIN=60 ./scripts/test_coverage.sh`. Script trả mã lỗi nếu coverage thấp hơn ngưỡng. Mặc định không áp ngưỡng để báo cáo không làm hỏng build hiện tại.

Kết quả 51% được đo trên Python 3.12 của sandbox. `runtime.txt` của production hiện khai báo Python 3.11; nên chạy lại script trên đúng runtime trước khi phát hành. Production chỉ cần `requirements.txt`; `requirements-dev.txt` dùng cho máy phát triển hoặc CI.

Coverage cao hơn không thay thế test trạng thái hoặc kiểm tra production. Hiện `services/scheduler.py` đạt 68%, còn `handlers/verification.py` đạt 37%; nên ưu tiên test các nhánh phục hồi scheduler trước khi tăng ngưỡng CI.

## Race ban/unban còn trong source hiện tại

Trong `services/scheduler.py`, lần đọc đầu ở đầu hàm xử lý `ban_started` an toàn nếu Telegram trả `BANNED`: bot đánh dấu `uncertain_ban` và không tự unban. Nhưng nếu lần đọc đầu trả `MEMBER`, scheduler tiếp tục đọc settings/whitelist. Ở lần đọc thứ hai, nhánh khoảng dòng 62–68 gọi unban với cả `ban_started` lẫn `unban_pending`.

Nếu admin ban thành viên giữa hai lần đọc, bản ghi vẫn có `kick_phase=ban_started`, nhưng nhánh thứ hai có thể gỡ lệnh ban của admin. Đây là lỗi đã nhận diện trước đó và vẫn còn trong source hiện tại.

### Bản vá tối thiểu cho nhánh thứ hai

Trong mọi nhánh xử lý `ChatMemberStatus.BANNED`, phân loại theo phase một cách tường minh. Không dùng điều kiện `kick_phase in {"ban_started", "unban_pending"}` để cấp quyền unban.

```python
if member.status == ChatMemberStatus.BANNED:
    if kick_phase == "ban_started":
        # Kết quả ban mơ hồ; không được tự unban.
        await db.finish_expiration(
            group_id, user_id, worker_id, "uncertain_ban",
            "Trạng thái ban mơ hồ; cần admin kiểm tra trước khi gỡ ban",
        )
        await db.log_action(
            group_id=group_id, moderator_id=None, target_user_id=user_id,
            action="verification_expired_ambiguous_ban",
            reason="Bản ghi còn ban_started khi Telegram trả BANNED",
        )
        return

    if kick_phase == "unban_pending":
        # Chỉ tự khôi phục nếu chính sách chấp nhận rủi ro còn lại.
        await bot.unban_chat_member(
            chat_id=group_id, user_id=user_id, only_if_banned=True
        )
        await db.finish_expiration(group_id, user_id, worker_id, "completed")
        return

    # Không có phase chứng minh bot vừa ban người này.
    await db.finish_expiration(group_id, user_id, worker_id, "already_banned")
    return
```

Áp dụng cùng nguyên tắc cho lần đọc đầu và lần đọc sau. Tốt nhất trích phần đánh dấu `uncertain_ban` vào helper dùng chung để hai nhánh không khác nhau theo thời gian.

Thêm test hồi quy dùng `get_chat_member.side_effect=[MEMBER, BANNED]` với `record["kick_phase"]="ban_started"`. Khẳng định bot không gọi `unban_chat_member`, ghi `uncertain_ban` và tạo audit log. Test hiện tại chỉ kiểm tra `ban_started` khi lần đọc đầu đã trả `BANNED`, nên chưa bắt được race này.

### Giới hạn không thể loại bỏ khi cho phép tự unban

`unban_pending` chứng minh Telegram từng xác nhận lệnh ban của bot. Nhưng API `get_chat_member` không cho biết ai là người áp dụng trạng thái ban hiện tại. Admin vẫn có thể ban lại thành viên sau khi bot lưu `unban_pending` và trước lúc bot gọi unban.

Nếu yêu cầu là tuyệt đối không gỡ ban do admin tạo, chuyển mọi trường hợp phục hồi `unban_pending` còn `BANNED` sang `unban_review_required`; không gọi Telegram unban tự động. Cần có thao tác review được giới hạn cho OWNER_ID và audit lại quyết định. Nếu tiếp tục tự unban ở `unban_pending`, phải chấp nhận rõ race còn lại này. Lease hoặc khóa MongoDB chỉ tuần tự hóa worker của bot, không khóa hành động trong Telegram của admin.

## `kick_phase` cũ khi thành viên tham gia lại

Trong `services/database_service.py`, nhánh tạo lượt mới cho thành viên cũ đặt lại `kick_status` và deadline nhưng `$unset` hiện chưa xóa `kick_phase`. `retry_at` cũng được đặt thành `None` thay vì xóa hẳn. Phase cũ như `unban_pending` vì vậy có thể bị dùng để diễn giải nhầm lượt mới.

Khi reset episode, thêm các field này vào `$unset` cùng các lease và claim cũ:

```python
"$unset": {
    "kick_phase": "",
    "lease_until": "",
    "claimed_by": "",
    "retry_at": "",
    "last_error": "",
    "reminder_status": "",
    "reminder_claimed_by": "",
    "reminder_lease_until": "",
    "reminder_error": "",
    "reminder_10m_status": "",
}
```

Giữ `kick_status="pending"`, đặt `processed_at` về `None` hoặc `$unset`, đặt lại `attempts=0`, và tạo `episode_id` mới trong cùng update MongoDB. Không xóa các trạng thái nhắc hiện tại nếu cần giữ hành vi của reminder; phần trên chỉ minh họa các trường kick cùng trường nhắc mà source hiện đã reset.

Thêm test parameterized với record cũ lần lượt có `kick_phase="ban_started"` và `kick_phase="unban_pending"`. Sau khi gọi `add_member_for_verification()`, khẳng định update xóa phase, tạo episode ID mới, deadline mới và `kick_status="pending"`.

## Gia cố để worker cũ không sửa lượt mới

Xóa phase giải quyết lỗi tái sử dụng dữ liệu, nhưng không chặn worker cũ đang chờ Telegram API rồi quay lại sau khi lượt mới được tạo. Bản vá bền hơn nên dùng `episode_id` và fencing token cho mọi thao tác scheduler:

1. Tạo `episode_id` ngẫu nhiên mới khi insert hoặc mở lượt xác minh mới.
2. Khi claim hết hạn, sinh `claim_token` mới và lưu nguyên tử cùng `claimed_by` và `lease_until`. Trả token trong record được claim.
3. Thêm `episode_id` và `claim_token` vào filter của `begin_expiration_kick`, `set_kick_phase`, `finish_expiration` và `retry_expiration`.
4. Mỗi thao tác compare-and-set phải kiểm tra `modified_count == 1`. Nếu claim đã mất, worker dừng và không gọi side effect Telegram mới.
5. Gia hạn lease trước các thao tác mạng dài. Token ngăn worker cũ cập nhật MongoDB, nhưng không thể thu hồi Telegram request đã gửi.
6. Backfill `episode_id` cho record pending đang tồn tại trước khi triển khai code mới. Không tự xóa `ban_started` hoặc `unban_pending` cũ trong migration; chuyển chúng qua quy trình review an toàn.

Test concurrency nên mô phỏng worker A claim, lease hết hạn, worker B claim token mới, rồi worker A cố ghi phase hoặc retry. Update của worker A phải bị từ chối và không được phép phát thêm lệnh ban/unban.

## Đánh giá cấu hình production

Đây là rà soát tĩnh source và mẫu cấu hình. Sandbox hiện tại không có biến production nào trong danh sách được kiểm tra, không có tệp `.env`, và không chứa cấu hình panel Wispbyte. Vì vậy chưa thể xác nhận trạng thái đang chạy, quyền MongoDB Atlas, ánh xạ port, TLS công khai hoặc webhook thực tế.

Source có một số kiểm soát phù hợp: `BOT_TOKEN` và `MONGODB_URI` bắt buộc; URL webhook phải dùng HTTPS và không có userinfo/query/fragment; secret webhook bắt buộc khi bật, dài 32–256 ký tự URL-safe và được so sánh constant-time. MongoDB client có timeout, retry read/write và dùng `tz_aware=True`. `.env.example` không có credential thật và `.gitignore` loại `.env`.

Trước khi chạy production, xác nhận các mục sau trong Wispbyte và Atlas mà không gửi secret qua chat:

- Lưu `BOT_TOKEN`, `MONGODB_URI` và `OWNER_ID` trong Environment Variables/secret store của hosting. `OWNER_ID` hiện không bắt buộc khi load config; nếu bỏ trống, các command gate từ chối mọi slash command, nên bot sẽ khóa cả chủ khỏi lệnh.
- Dùng MongoDB Atlas database user có quyền tối thiểu trên đúng database. Giới hạn Network Access theo IP của hosting nếu ổn định; bật backup Atlas và kiểm tra khả năng khôi phục.
- Đặt `PORT` đúng theo panel và startup command `python bot.py`. Chỉ chạy một polling instance cho một bot token; nhiều bản polling có thể xung đột `getUpdates`.
- Giữ `WEBHOOK_URL` trống để dùng polling cho đến khi đã xác nhận URL HTTPS công khai, TLS và port forwarding. Khi dùng webhook, đặt secret ngẫu nhiên mạnh, giữ bí mật, và kiểm tra Telegram POST tới đúng `WEBHOOK_PATH`.
- Giám sát log startup, kết nối MongoDB, scheduler, Telegram 401/403 và tài nguyên hosting. Không bật log debug có thể làm lộ cấu hình.
- Mở chat riêng với bot bằng `/start` cho người cần nhận cảnh báo. Telegram không cho bot chủ động DM người chưa mở chat.
- Đảm bảo repository và ZIP không chứa `.env`, token, Mongo URI, log người dùng hoặc cache. Chỉ deploy bản source đã qua test và kiểm tra dependency.

`/healthz` chỉ báo trạng thái MongoDB, không chứng minh Telegram polling/webhook đang nhận update. Kiểm tra thực tế bằng health endpoint cùng log startup và một lần xác minh/cảnh báo thử trong nhóm test.
