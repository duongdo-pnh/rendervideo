# Đề nghị cho máy render: khoanh vùng nhân vật (`person_box`) cho job `wan2`

**Ngày:** 22/12/2026 · **Phía gửi:** akali · **Áp dụng cho:** engine `wan2`, cả job Chuyển động lẻ lẫn bước 1 của chuỗi Tự động

## 1. Vấn đề

Máy tìm nhân vật trong ảnh bằng tách nền (`wan2/crop.py::reference_box`: RVM, alpha > 0.5). Ảnh chụp ở cửa hàng
thường có **ma-nơ-canh, tượng hoặc người khác** đứng cạnh. Tách nền coi đó cũng là người, nên khung nhân vật bị kéo
rộng ra hoặc bắt nhầm sang ma-nơ-canh.

## 2. akali đã gửi gì

Cả hai form nạp job có nút **Tuỳ chỉnh** cho người nạp kéo một khung quanh nhân vật: tab **Chuyển động nhân vật**
(phần Cấu hình) và tab **Tự động** (bước 2). akali gửi khung đó trong `params` của job `wan2`:

```json
"person_box": [27, 20, 72, 96]
```

| | |
|---|---|
| Kiểu | mảng 4 số nguyên `[x0, y0, x1, y1]`, hoặc `null` |
| Đơn vị | **% của khung 5:9**, gốc ở góc trên trái, `0 ≤ x0 < x1 ≤ 100`, `0 ≤ y0 < y1 ≤ 100` |
| Khung | đúng khung `table_line` đang dùng: ảnh fit giữa kiểu cover vào 640×1152 / 720×1280 (`fit_out`, `fit_render`) |
| Kích thước tối thiểu | mỗi cạnh ≥ 5% |
| `null` hoặc thiếu khoá | giữ hành vi hiện tại: máy tự tìm |

Quy đổi sang px out: `x = x% / 100 × 720`, `y = y% / 100 × 1280`. Đây cũng chính là cách đổi `table_line` hiện có.

akali kiểm `person_box` lúc nạp (`backend/engines.py::person_box_error`). Giá trị sai bị trả 400 ngay, nên máy render
chỉ nhận `null` hoặc khung hợp lệ như bảng trên.

Hiện `_wan2_options` (akali_bridge.py) **bỏ qua** khoá này, nên job có `person_box` vẫn chạy như cũ. Không có gì hỏng,
nhưng khoanh vùng chưa có tác dụng.

## 3. Đề nghị phía máy render

1. `_wan2_options` nhận `person_box` và kiểm tra hợp lệ như `table_line`. Sai thì `BridgeFailure(retryable=False)`,
   ví dụ `person_box phải là [x0, y0, x1, y1] trong 0–100`.
2. Khi có `person_box`, **chỉ tính người nằm trong khung** ở ảnh nhân vật. Ví dụ: đặt alpha = 0 ngoài khung trước
   `_extents` trong `reference_box`, và ở mọi chỗ dùng mask người của ảnh tham chiếu (ẩn tay, tô nền sạch).
3. Phần ngoài khung coi là cảnh nền: giữ nguyên như ảnh gốc, giống phần dưới `table_line`.

## 4. Kiểm thử đề xuất

- [ ] Ảnh có 1 người + 1 ma-nơ-canh, khoanh người → video chỉ người cử động, ma-nơ-canh đứng yên.
- [ ] Cùng ảnh, `person_box: null` → hành vi như hiện tại.
- [ ] `person_box: [80, 10, 20, 90]` (x0 > x1) → `/fail`, `retryable: false`, lý do đọc được.
- [ ] Có cả `person_box` lẫn `table_line` → cả hai cùng có tác dụng.
