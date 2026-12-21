# Bí kíp dùng harness

> **Bạn giao việc rõ. Harness bắt AI làm đúng quy trình. Bạn kiểm ở từng cổng.**

**3 luật nhớ lòng**
1. Mở Claude Code **đúng thư mục repo**. Mở sai thì `/hs:` không ra gì.
2. **Một task, một phiên.** Câu đầu luôn là `/hs:...` kèm prompt đủ ý.
3. **Chưa đọc plan thì không cook. Chưa đọc diff thì không commit.**

---

## 1. Bắt đầu một task

1. Mở Claude Code trong thư mục repo, gõ `/hs:find-skills`.
   - Ra danh sách skill: harness đã chạy.
   - Không ra gì: máy chưa cài harness, cài theo **mục 6** (một lần cho cả máy).
2. Đặt tên phiên theo mã task, ví dụ `G7-812 xuất PDF`.
3. Chọn lệnh ở **mục 2**, dán khung prompt ở **mục 3**.
4. **Việc mới:** mở phiên mới trong repo là xong, không cần làm gì thêm.
   **Cùng việc mà phiên dài quá:** gõ `/hs:handoff` ở phiên cũ, mở phiên mới, dán bản bàn giao vào. Hoặc gõ: *"Đọc `plans/<thư mục task>/plan.md` rồi làm tiếp từ bước đang dở."*

---

## 2. Chọn lệnh

| Tình huống | Lệnh |
|---|---|
| Mới vào repo | `/hs:understand` |
| Task còn mơ hồ | `/hs:discover` → `/hs:plan` |
| Task rõ | `/hs:plan` → **đọc plan** → `/hs:cook` → `/hs:test` → `/hs:code-review` → `/hs:git` |
| Bug | `/hs:triage` → `/hs:fix` |
| Hai cách, chưa biết cách nào hơn | `/hs:bakeoff` (chạy thử cả hai, so số đo) |
| Không hiểu một khái niệm | `/hs:eli5 <khái niệm>` |
| Không biết dùng lệnh nào | `/hs:find-skills <việc muốn làm>` |

---

## 3. Khung prompt

**Task**
```
/hs:plan
Mục tiêu:  <làm xong thì người dùng được gì>
Bối cảnh:  <mã task, module, màn hình hoặc file, link tài liệu>
Ràng buộc: <quyền, giới hạn, thứ không được đổi>
Xong khi:  <test nào xanh, số đo nào đạt, màn hình hiện gì>
Không làm: <ngoài phạm vi>
Chưa rõ:   <câu còn thắc mắc>
```

**Bug**
```
/hs:triage
Triệu chứng: <thấy gì, môi trường nào, từ lúc nào>
Tái hiện:    <các bước, dữ liệu mẫu>
Mong đợi:    <đúng ra phải thế nào>
Bằng chứng:  <log, mã lỗi, request id>
```

**Mới vào repo**
```
/hs:understand
Em sắp làm ở <module>. Cho em: các thư mục chính, đường đi của một request qua code,
cách chạy test, và 5 file nên đọc đầu tiên.
```

**Câu hỏi lại AI khi nó báo "xong"**
- "Chạy thử chưa? Kết quả đâu?"
- "Có giả định nào chưa kiểm?"
- "Thay đổi này ảnh hưởng chỗ nào khác?"

---

## 4. Kiểm ở từng cổng

| Sau | Kiểm |
|---|---|
| `plan` | Đúng phạm vi? Không làm thừa? "Xong khi" có kiểm được không? |
| `cook` | Có test mới? Test từng **đỏ rồi mới xanh**? |
| `test` | Đọc kết quả thật, không tin câu "pass hết" |
| `code-review` | Lỗi nặng đã sửa? Chỗ nào trong diff không hiểu thì hỏi |
| Trước `git` | Bạn **giải thích được** mọi dòng thay đổi |

---

## 5. Bẫy

- Prompt một dòng thì AI tự đoán, và đoán sai.
- Cook ngay không plan thì code nhanh mà làm sai việc.
- Hook chặn lệnh: **đọc lý do, đừng lách.**
- Nhồi nhiều task một phiên thì AI lẫn bối cảnh.
- Không dán mật khẩu, key, token vào chat.

---

## 6. Cài harness một lần cho cả máy

Cài xong thì **mọi repo, mọi phiên** đều có harness. Không cài gì vào repo, không đụng file chung hay hook git của team.
Đã chạy thật ngày 21/12: phiên "No folder" có đủ `/hs:`, và hook chặn đúng trong một repo không có harness.

**Máy mới:** cài app Claude, đăng nhập, mở tab Code ở thư mục bất kỳ, rồi dán **prompt trong `README.md` của kit**. AI tự làm từ đầu tới cuối: lấy kit từ GitHub về `~/hs-kit`, cài thư viện, nối harness vào cấu hình cá nhân.

**Đặt harness ở thư mục riêng (`~/hs-kit`), không làm việc trong đó.** Harness khoá thư mục chứa nó: AI không ghi được file nào trong đó nữa. Lần đầu thử, harness nằm chung với `D:\thu-harness` nên AI không sửa nổi chính bí kíp này.

**Sau khi cài**
1. **Tắt hẳn app Claude rồi mở lại.**
2. Mở phiên mới ở thư mục bất kỳ, gõ `/hs:find-skills`. Ra danh sách skill là phần skill chạy.
3. Nhờ AI: *"ghi thử chữ x vào file .claude/settings.json"*. Phải **bị chặn** (`floor_bash_guard`) là phần hook chạy. Rồi bấm bỏ qua, **đừng chạy lệnh nó gợi ý**.

**Gỡ ra** (AI không sửa được `settings.json` khi harness đang chạy, nên bạn tự chạy lệnh rồi mở lại app):
```powershell
Copy-Item "$HOME\.claude\settings.backup-truoc-harness.json" "$HOME\.claude\settings.json"
```

**Ghi nhớ**
- Harness đã chạy cho cả máy thì **không cài thêm vào repo nào nữa**. Repo nào đã có bản cài riêng thì hook sẽ chạy 2 lần: bỏ phần harness trong `.claude/settings.local.json` (hoặc `settings.json`) của repo đó, xoá thư mục `harness/` và `.git/hooks/pre-push.harness` nếu có.
- Hook git của repo (như pre-push gửi log) **giữ nguyên**, vì cách này không đụng `.git/hooks`.
- Từ giờ AI không sửa được file `settings.json` nào. Muốn đổi cài đặt thì tự mở Notepad sửa.
- `plans/` đã được git bỏ qua ở mọi repo. Repo team có sẵn thư mục `plans/` mà bạn cần thêm file mới vào đó thì dùng `git add -f <file>`.
- Trước mỗi commit gõ `git status`, không thấy file harness là ổn.

---

## 7. Dùng máy công ty

> **Thứ gì không muốn sếp hoặc IT thấy thì đừng để trên máy công ty.**

**Nên**
- Khoá máy khi rời chỗ: `Windows + L`.
- Dùng email, tài khoản công ty cho việc công ty. Lưu file trên ổ hoặc drive công ty.
- Chat công việc ở **kênh team đang dùng** (Zalo, Slack, Teams…). Gửi link hoặc chữ, hạn chế chụp màn hình.
- Cập nhật Windows và phần mềm khi IT yêu cầu.
- Làm ở ngoài thì **bật VPN công ty**.
- Đọc quy định về dùng AI và cài phần mềm một lần.

**Không**
- Không cài phần mềm lậu, crack, VPN miễn phí, 1.1.1.1.
- Không đăng nhập tài khoản cá nhân lung tung (Facebook, ngân hàng…).
- Không cắm USB lạ, không chép tài liệu ra USB hay drive cá nhân.
- Không chụp tài liệu nội bộ về điện thoại.
- Không tắt phần mềm bảo mật của công ty, không cho người khác dùng máy.
- Không dán mật khẩu, key, dữ liệu khách hàng vào AI.

**VPN trong 3 câu**
- Wi-Fi quán cà phê có thể bị nhìn lén xem bạn vào trang nào.
- VPN tạo **đường ống mã hoá** từ máy bạn tới máy chủ VPN, Wi-Fi chỉ thấy cái ống, không thấy bên trong.
- VPN công ty còn nối vào **mạng nội bộ**, nên ở nhà vẫn vào được GitLab và server nội bộ.

**1.1.1.1 khác VPN công ty:** nó mã hoá đường đi tới Cloudflare nhưng **không vào được mạng công ty**, và có thể đánh nhau với VPN công ty. Chỉ dùng trên máy cá nhân.

**Không chắc thì hỏi:** *"Dạ em định làm X, như vậy có ổn không ạ?"*

---

## 8. Mang sang máy khác (máy công ty)

**Phiên chat Claude Code nằm trên máy, không đi theo tài khoản.** Đăng nhập cùng tài khoản trên máy khác vẫn không thấy các phiên cũ. Thứ cần mang theo đã gói hết trong **repo GitHub private `hs-kit`**: thư mục `harness/` đầy đủ, bí kíp này, và prompt cài trong `README.md`.

- Trên máy mới không cần Zalo hay USB: mở repo trên trình duyệt, chép prompt trong `README.md`, dán vào Claude Code.
- **Không đưa tài liệu dự án công ty vào `hs-kit`** (báo cáo, tài liệu nội bộ).
- Sửa bí kíp hay cập nhật harness thì làm trong `hs-kit` rồi commit, push. Máy khác chạy `git -C ~/hs-kit pull` là có bản mới.
