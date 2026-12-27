# TDTU Calendar Bot

Telegram bot hỗ trợ sinh viên TDTU kết nối tài khoản TDTU portal và Google Calendar, xem lịch học/lịch thi/deadline, đồng bộ dữ liệu và thêm lịch cá nhân bằng Smart Paste.

## Kiến trúc hiện tại

```text
Telegram → Render Web Service (FastAPI / webhook_app.py)
                         ├── Supabase: users, sync_snapshots, sync_logs
                         ├── Google OAuth: Calendar riêng cho từng user
                         └── TDTU/eLearning crawler

GitHub Actions → run_hour.py --morning → đồng bộ lịch cho toàn bộ user
```

Google Calendar là nơi lưu trữ lịch. Telegram là giao diện thao tác.

## Tính năng Telegram

| Lệnh | Chức năng |
| --- | --- |
| `/start` | Mở menu và hướng dẫn kết nối |
| `/status` | Xem trạng thái kết nối |
| `/today` | Xem lịch hôm nay |
| `/schedule` | Cào và xem lịch tuần này |
| `/deadline` | Xem deadline eLearning |
| `/exam` | Xem lịch thi |
| `/add` | Thêm lịch thủ công |

Khi chọn **Lịch tuần này** hoặc dùng `/schedule` không kèm ngày, bot lấy lịch trực tiếp từ cổng TDTU. Bạn có thể xem lịch trước khi kết nối Google Calendar. Nếu đã kết nối, bạn có thể đồng bộ riêng tuần có lớp đang hiển thị. Lệnh kèm ngày như `/schedule mai` đọc lịch từ Google Calendar của bạn.

Vào tháng 5, 7 và 12, nếu các tuần được kiểm tra đều trống, bot thử học kỳ chính khóa tiếp theo và bỏ qua kỳ dự thính. Nếu cổng vẫn chọn kỳ cũ vào tháng 1, 6 hoặc 8, bot tiếp tục kiểm tra kỳ tiếp theo khi lịch trống. Khi cổng trả về tuần sắp tới, bot ghi rõ ngày của tuần đó. Đặt `TARGET_SEMESTER` để cố định học kỳ và tắt chuyển kỳ tự động.

Lượt đồng bộ buổi sáng mặc định kiểm tra tuần này và hai tuần tiếp theo. Có thể đặt `CRAWLER_WEEKS_AHEAD` từ 0 đến 12 và `TARGET_SEMESTER` trong GitHub Actions Variables. Webhook trên Render đọc `TARGET_SEMESTER` từ môi trường của dịch vụ.

Để kiểm tra riêng việc lấy lịch, chạy `python run_hour.py --check` hoặc chọn **check_only** khi chạy thủ công workflow **Morning Schedule Sync**. Chế độ này báo số buổi học và số lịch thi, không cập nhật cơ sở dữ liệu, ghi Calendar hay gửi Telegram.

Menu **Cài đặt** gồm:

- **Trạng thái kết nối**: kiểm tra kết nối TDTU, Google Calendar và Smart Paste.
- **Đăng xuất tất cả**: xóa thông tin kết nối TDTU/Google khỏi bot và vô hiệu hóa tài khoản.

Mỗi môn học được hiển thị với ca và giờ theo bảng phân tiết chính thức của TDTU.
Trong luồng tự động 05:00, bot nhận diện thay đổi về môn, giờ, phòng và trạng thái;
sau khi đồng bộ sẽ gửi thông báo chi tiết cho user.

Người dùng mới chọn **Bắt đầu kết nối**, nhập MSSV/mật khẩu TDTU portal trong Mini App, sau đó cấp quyền Google Calendar.



## Bảo mật
- Mật khẩu TDTU portal và Google refresh token được mã hóa thành `ENCRYPTION_KEY` bằng Fernet trước khi lưu Supabase, kể cả admin cũng không thể đọc được ở dạng plain text.
- Cam kết không dùng `GOOGLE_CALENDAR_ID=primary`; Google OAuth sẽ tạo/chọn Calendar riêng cho từng user.

## Lưu ý 
- **Bot không có giá trị và quyền thay thế hoàn toàn lịch học chính thức trên portal và app TDT student.**
- **Mọi hành động đăng nhập và cung cấp thông tin đều do người dùng quyết định.**


## Bản fork được chỉnh sửa lại từ bản chính với mục đích chính là dễ dùng hơn cho non-tech users.


## Mọi thắc mắc về bản fork này liên hệ về gmail : [nguyenntienndungg18@gmail.com](https://mail.google.com/mail/u/0/?fs=1&to=nguyenntienndungg18@gmail.com&tf=cm)
