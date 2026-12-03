# Anna Discord Music Bot

[English](../README.md)

Anna là bot nhạc Discord cho server nhỏ, chạy trên máy hoặc VPS của bạn. Bot phát nhạc từ YouTube và SoundCloud trong kênh thoại. Bạn có thể tìm theo tên, gửi link để thêm vào hàng đợi và dùng bảng **Now Playing** để điều khiển.

Mỗi server có hàng đợi và playlist chung. Danh sách yêu thích thuộc về người đã lưu bài. Bot lưu cài đặt, playlist và bài yêu thích trong SQLite.

## Cài bot

Cần Python 3.11 hoặc 3.12, FFmpeg hỗ trợ HTTPS/HLS và AAC, cùng libopus. Để phát YouTube, thêm [Deno 2.3+ hoặc Node.js 22+](https://github.com/yt-dlp/yt-dlp/wiki/EJS) vào PATH của tiến trình bot. yt-dlp và các script dành cho YouTube được cài cùng thư viện Python.

1. Tạo app trong [Discord Developer Portal](https://discord.com/developers/applications). Bật **Guild Install** và chọn scope `bot` cùng `applications.commands`.
2. Mời app vào server. Cấp quyền **View Channel**, **Send Messages**, **Embed Links**, **Attach Files**, **Read Message History**, **Connect** và **Speak** ở các kênh bot sử dụng.
3. Tải repo, cài thư viện và sao chép tệp cấu hình mẫu.

   ```bash
   git clone https://github.com/PhamCarrot/Anna-Discord-Music-Bot.git
   cd Anna-Discord-Music-Bot
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   cp .env.example .env
   ```

4. Điền `DISCORD_TOKEN` vào `.env`. Nếu bot chỉ phục vụ các server riêng, đặt `MUSICBOT_ALLOWED_GUILDS` thành ID server hoặc danh sách ID phân cách bằng dấu phẩy. Bắt đầu với một luồng phát.

   ```bash
   .venv/bin/python main.py --preflight
   .venv/bin/python main.py
   ```

   Trên Windows, dùng `py -3.11 -m venv .venv`, `Copy-Item .env.example .env` và `.venv\Scripts\python.exe` thay cho `.venv/bin/python`.

5. Trong Discord, dùng tài khoản có quyền **Manage Server** để chạy `/setup`. Chọn kênh chat nhạc và các kênh thoại cho phép. Vào một kênh thoại đã chọn rồi dùng `/play` trong kênh chat nhạc.

## Lệnh thường dùng

| Lệnh | Tác dụng |
| --- | --- |
| `/play` | Hiện tối đa năm kết quả YouTube, mỗi bài có nút Queue. Chọn `source:SoundCloud` để tìm trên SoundCloud. Link dùng nền tảng tương ứng. |
| `/nowplaying` | Mở bảng điều khiển, xem bài đang phát và hàng đợi. |
| `/queue list`, `/queue remove`, `/queue move` | Xem, xóa hoặc đổi vị trí bài chờ. |
| `/seek`, `/shuffle`, `/loop`, `/volume` | Tua bài, xáo trộn, lặp và chỉnh âm lượng. |
| `/playlist`, `/favourite` | Quản lý playlist chung và bài yêu thích cá nhân. |
| `/setup`, `/settings`, `/help` | Cấu hình kênh nhạc và xem hướng dẫn lệnh. |

Anna nhận link video YouTube riêng lẻ, link bài và playlist SoundCloud. YouTube có thể trả kết quả tìm kiếm nhưng từ chối phát audio trên một số host. Hãy dùng nội dung bạn có quyền chia sẻ trong kênh thoại.

Bot hiển thị giao diện tiếng Anh. Xem [hướng dẫn triển khai](DEPLOYMENT.md) nếu chạy Linux hoặc BotKeep Cloud, hoặc [tài liệu phát triển](DEVELOPMENT.md) để xem cấu trúc mã và cách chạy test.

Mã nguồn dùng giấy phép [GNU AGPL v3.0](../LICENSE).
