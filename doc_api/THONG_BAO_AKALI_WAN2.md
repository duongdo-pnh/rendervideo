# Thông báo cho akali: engine "Chuyển động nhân vật" đổi từ `fun5b` sang `wan2`

**Ngày:** 09/11/2026 · **Áp dụng từ:** app máy render **v1.3.7**
**Tài liệu hợp đồng đầy đủ:** [AKALI_WAN2.md](AKALI_WAN2.md)

---

## 1. Thay đổi gì

Máy render đã thay mô hình của engine "Chuyển động nhân vật":

| | Trước (≤ v1.3.6) | Từ v1.3.7 |
|---|---|---|
| Khoá engine | `fun5b` | **`wan2`** |
| Mô hình | Fun-5B | FireRed (vẽ nền sạch) + **Wan-Animate-2** |
| Folder kết quả trên Drive | `fun5b__job<id>` | **`wan2__job<id>`** |
| Chế độ (`preset`) | 4 chế độ, tốc độ khác nhau | 4 giá trị vẫn nhận, **chạy như nhau** (chỉ còn 1 cấu hình) |
| `sharp_hands` | có tác dụng | vẫn nhận, **không còn tác dụng** |
| Tốc độ (RTX 3090) | ~12–13 phút / 10 giây video | **~10–12 phút / 10 giây video** |

Chất lượng: tay rõ ngón và đặc, mặt cử động tự nhiên hơn (nói, cười, chớp mắt), nền và nhãn sản phẩm giữ đúng ảnh gốc.

## 2. akali cần làm ngay

> ⚠ Máy v1.3.7 **không nhận** job `fun5b` nữa. Job gửi `fun5b` sẽ **nằm chờ mãi** nếu akali lọc theo `engines`.
> Nếu chưa lọc mà job vẫn được giao, máy coi đó là job Excel và trả `/fail` với `retryable: false`.

- [ ] **Tạo job với `params.engine = "wan2"`** thay cho `"fun5b"`.
- [ ] **Đổi `fun5b` thành `wan2` ở mọi chỗ trên akali:**
  - form nạp job,
  - danh sách engine trên dashboard,
  - `blocked_engines` / `deferred_engines` của các máy,
  - bảng đơn giá point,
  - cảnh báo nhóm không có máy chạy được.
- [ ] **Job `fun5b` còn trong hàng chờ:** đổi `params.engine` sang `wan2`, hoặc tạo lại.
- [ ] **Nhận kết quả** ở folder tên `wan2__job<id>`. Nếu akali có đoán tên folder thì sửa theo.
- [ ] **Form (khuyến nghị):**
  - bỏ ô chọn chế độ (gửi `natural` hoặc bỏ khoá `preset`);
  - bỏ ô "Tay nét khi cử động nhanh".
- [ ] **Ước tính thời gian hiển thị cho người dùng:** `độ dài video mẫu (giây) / 10 × 11 phút`, cộng thêm:
  - ~8.5 phút khi ảnh nhân vật **mới**, vì phải vẽ nền sạch lần đầu;
  - ~1–2 phút khi máy chưa chạy engine này.

## 3. Giữ nguyên (không cần sửa)

- **Các khoá khác trong `params`:** `preset`, `seed`, `keep_background`, `auto_background`, `table_line`, `face_lock`.
  Kiểu dữ liệu và mặc định không đổi.
- **Tên file trong folder đầu vào:** `nhan_vat.<đuôi>`, `video_mau.<đuôi>`, `background.<đuôi>` (tuỳ chọn).
- **Video ra:** 720×1280, 30fps, không tiếng.
- **Không đổi gì khác:**
  - cách máy gửi `engines` khi `/claim`,
  - các mốc `progress`,
  - cách báo lỗi (`retryable: false` cho lỗi đầu vào, ví dụ "Không tìm thấy người trong ảnh/video mẫu"),
  - đồng bộ trạng thái huỷ.

## 4. Máy nào nhận job `wan2`

Máy chỉ khai báo `wan2` trong `engines` khi đủ cả ba điều kiện:

1. GPU ≥ ~20 GB VRAM (RTX 3090/4090/5090). Máy 12 GB (3080 Ti) không bao giờ khai báo.
2. **Driver NVIDIA ≥ 580.** Máy driver cũ hơn phải nâng driver; việc này cần quyền admin và khởi động lại máy.
3. **Đã cài xong** engine mới.

Sau khi cập nhật lên v1.3.7, máy tự làm theo thứ tự:
- tự chuyển dữ liệu cũ: giữ FireRed và nền sạch đã lưu, xoá model Fun-5B cũ;
- tải nền khoảng 25 GB model và khoảng 10 GB môi trường. **Trong lúc đang cài, máy chưa khai báo `wan2`.**

Danh sách `engines` được gửi lại ở mỗi lần `/claim`, nên cài xong là máy nhận job ngay.

## 5. Thứ tự triển khai đề xuất

1. Cập nhật các máy render lên **v1.3.7**. Kiểm tra driver ≥ 580 và chờ máy cài xong engine: trong `/claim`, `engines`
   của máy có `wan2`.
2. akali chuyển sang gửi `engine: "wan2"` và đổi các chỗ ở mục 2.
3. Chạy thử các kịch bản ở mục 6, rồi mở lại form nạp job cho người dùng.

Trong thời gian chuyển: máy còn ở v1.3.6 chỉ nhận `fun5b`, máy đã lên v1.3.7 chỉ nhận `wan2`. akali nên tạm dừng nạp
job loại này cho đến khi xong bước 1–2, tránh job nằm chờ.

## 6. Kịch bản kiểm thử

| # | Kịch bản | Kết quả mong đợi |
|---|---|---|
| 1 | Job `wan2`, ảnh nhân vật đã từng chạy, video 10 giây | Xong sau ~10–12 phút; folder `wan2__job<id>` có đúng 1 file .mp4 720×1280 |
| 2 | Job `wan2`, ảnh nhân vật **mới** | Thêm ~8.5 phút vẽ nền sạch; các lần sau dùng lại nền đã lưu |
| 3 | Job `wan2` có `background.<đuôi>` | Bỏ qua bước vẽ nền, dùng ảnh nền gửi lên |
| 4 | Job `wan2` với `preset` = `fast` / `balanced` / `natural_light` | Nhận bình thường, chạy như `natural` |
| 5 | Ảnh không có người | `/fail` với `retryable: false`, thông báo "Không tìm thấy người…" |
| 6 | Huỷ job đang render | Máy dừng trong vài giây, trạng thái huỷ đồng bộ như trước |
| 7 | Job tạo với `engine: "fun5b"` | Không máy v1.3.7 nào nhận; akali phải đổi sang `wan2` |
| 8 | Máy driver < 580 hoặc GPU 12 GB | `engines` của máy không có `wan2`, không bị giao job |

---

Liên hệ phía máy render nếu cần thêm chi tiết hoặc đổi lịch triển khai.
