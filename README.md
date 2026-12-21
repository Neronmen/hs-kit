# hs-kit: harness cá nhân, cài lên máy mới trong một lần dán

Gồm:
- `harness/`: bộ harness của anh Hiếu.
- `BI-KIP.md`: bí kíp dùng harness.
- File này: cách cài lên máy mới.

## Cài lên máy mới

**Bạn tự làm trước (5 phút):**
1. Cài app Claude, đăng nhập tài khoản của bạn, mở tab **Code**.
2. Tạo phiên mới ở thư mục bất kỳ (không cần mở dự án nào).
3. Dán nguyên prompt dưới đây. AI sẽ làm hết; chỗ nào cần bạn (cài phần mềm, đăng nhập GitHub) nó sẽ dừng lại chỉ.

```
Cài bộ harness cá nhân của tôi cho máy này, từ đầu tới cuối, đúng thứ tự.
Mỗi bước báo kết quả ngắn. Bước nào cần tôi tự làm (cài phần mềm, đăng nhập) thì dừng lại chỉ tôi,
tôi báo xong mới đi tiếp. Không đụng vào repo dự án nào trên máy.

Repo kit: https://github.com/Neronmen/hs-kit
KIT = thư mục hs-kit trong thư mục người dùng (ví dụ C:/Users/<tên>/hs-kit). Luôn dùng đường dẫn tuyệt đối, dấu "/".

1. Kiểm git và Python 3.10 trở lên. Thiếu cái nào thì chỉ tôi cách cài (máy công ty có thể phải nhờ IT), rồi dừng chờ.
2. Lấy kit: KIT chưa có thì `git clone https://github.com/Neronmen/hs-kit KIT`; có rồi thì `git -C KIT pull`.
   Cần đăng nhập GitHub thì để tôi tự đăng nhập trong cửa sổ hiện ra. Không hỏi mật khẩu hay token của tôi.
3. Cài thư viện: python -m pip install --user -r KIT/harness/requirements-runtime.txt
   Lỗi mạng hay proxy thì dừng lại báo tôi.
4. Sao lưu ~/.claude/settings.json thành ~/.claude/settings.backup-truoc-harness.json.
   Chưa có file thì ghi lại là chưa có.
5. Tạo một thư mục nháp trống trong thư mục tạm, chạy `git init` trong đó, rồi chạy:
   python KIT/harness/install/install.py --target <nháp> --global --yes
   Cài vào thư mục nháp chỉ để lấy cấu hình chuẩn do trình cài sinh ra.
6. Từ <nháp>/.claude/settings.json lấy 4 phần: hooks, env.HARNESS_BIN_ROOT,
   extraKnownMarketplaces["hs-local"], enabledPlugins["hs@hs-local"].
   Gộp vào ~/.claude/settings.json (chưa có thì tạo): giữ nguyên mọi cài đặt cũ, chỉ thêm 4 phần này.
   KHÔNG lấy env.HARNESS_DATA_ROOT.
   Kiểm lại: HARNESS_BIN_ROOT là KIT, đường dẫn plugin là KIT/harness/plugins, file là JSON hợp lệ.
7. Xoá thư mục nháp.
8. Thêm 2 dòng `.harness/` và `plans/` vào gitignore chung của git
   (xem `git config --global core.excludesFile`; chưa có thì tạo ~/.gitignore_global và trỏ tới nó).
9. Báo tôi đã làm gì, rồi dặn tôi tắt hẳn app Claude, mở lại, và kiểm theo mục "Sau khi cài" trong KIT/BI-KIP.md.

Nếu bước nào bị chặn bởi floor_bash_guard hoặc write_guard: máy này đã có harness đang chạy.
Dừng lại báo tôi, không tìm cách khác.
```

## Cập nhật harness về sau
Chạy `git -C <KIT> pull`, rồi tắt hẳn app Claude và mở lại.
