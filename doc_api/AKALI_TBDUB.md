# akali × máy render — Engine lip-sync mới `tbdub` (TBDub)

Ngày 03/12/2026. Hợp đồng API chung vẫn là `RENDER_SERVER_INTEGRATION.md` (akali giữ bản gốc).
Tài liệu này chỉ mô tả phần thêm để akali giao được job cho engine mới `tbdub`.

---

## 0. Tóm tắt

**TBDub** là engine lip-sync thứ ba, chạy cùng loại job với `musetalk` và `latentsync`:

- Đầu vào: 1 video avatar và 1 file Excel. Máy render tự đọc TTS từng dòng.
- Đầu ra: mỗi dòng Excel thành một video.

Phía akali **không phải đổi** gì ở endpoint, folder đầu vào, các bước báo tiến độ / xong / hỏng / huỷ hay đối soát.
Chỉ khác ở chỗ job được tạo với **`params.engine = "tbdub"`**.

So với hai engine hiện có, đo trên cùng 1 video 34 giây, 720p, RTX 3090:

| | `tbdub` | `musetalk` | `latentsync` |
|---|---|---|---|
| Thời gian render 1 video 34 s | **~3 phút 40 giây** | ~2 phút 20 giây (avatar đã có cache) | ~20 phút |
| Độ khớp môi (SyncNet LSE-C, cao hơn = tốt hơn) | **6,2**, đúng nhịp | 4,9, môi chậm 2 khung | 6,7, đúng nhịp |
| VRAM cần | ~17 GB (chế độ low-VRAM: RTX 3080 10 GB ~6 GB, RTX 3080 Ti 12 GB ~8,5 GB) | ~7 GB | ~20 GB |

Tóm lại: TBDub khớp môi gần bằng `latentsync` mà nhanh gấp ~5 lần. Nó chạy trên máy **đã cài TBDub** và có GPU từ
**20 GB VRAM** trở lên, hoặc là card đã được đo và có cấu hình low-VRAM riêng. Hiện có **RTX 3080 10 GB** và
**RTX 3080 Ti 12 GB**: cùng model, cùng chất lượng, trọng số nằm trong RAM máy. Video 35 giây: RTX 3080 ~4 phút 40 giây
(VRAM đỉnh ~6 GB); RTX 3080 Ti ~4 phút 15 giây tới ~7 phút 35 giây (VRAM đỉnh ~8,5 GB, RAM máy ~18 GB).

### Việc phía akali cần làm

| # | Việc | Mục |
|---|---|---|
| 1 | `/claim` chỉ giao job `tbdub` cho máy có `"tbdub"` trong trường `engines` (cơ chế đã làm cho `wan2`) | §1 |
| 2 | Thêm engine `tbdub` vào dashboard: form nạp job, tab Phân nhóm (`blocked_engines` / `deferred_engines`), trang công suất | §4 |
| 3 | Form nạp job: thêm lựa chọn TBDub, gửi `params.engine = "tbdub"`, các khoá khác giữ nguyên | §2 |
| 4 | Đơn giá point cho `tbdub` (akali chốt nội bộ) | — |
| 5 | Cảnh báo hoặc chặn khi nhóm của người dùng chưa có máy nào khai báo `tbdub` | §4 |

### Thứ tự triển khai

1. Máy render lên bản có TBDub và cài TBDub. Từ lúc đó, mỗi lần claim máy gửi thêm `"tbdub"` trong `engines`.
2. akali làm xong việc #1 (lọc theo `engines`), rồi mới mở lựa chọn TBDub trên form (việc #2–#5).

> **Không được mở form trước khi lọc theo `engines`.** Máy bản cũ không biết `tbdub`. Nếu vẫn bị giao job, máy đó
> sẽ đọc TTS xong rồi mới hỏng ở bước thêm job render, từng dòng một. Tốn thời gian máy và tiền TTS mà không ra video.

---

## 1. Xin việc — trường `engines`

Không đổi so với hợp đồng hiện tại (`RENDER_SERVER_INTEGRATION.md` §3.1). Máy có TBDub gửi:

```
POST /api/worker/claim
{"worker_id": "render-01", "engines": ["musetalk", "latentsync", "tbdub"]}
```

Máy chỉ đưa `tbdub` vào `engines` khi **cả hai** điều kiện đúng ngay lúc claim:

- đã cài TBDub đầy đủ: model, venv và các file chạy;
- GPU có từ 20 GB VRAM trở lên (RTX 3090 / 4090 / A5000…), hoặc là RTX 3080 10 GB / RTX 3080 Ti 12 GB (chế độ
  low-VRAM). Các card khác dưới 20 GB chưa khai báo `tbdub` cho tới khi được đo và thêm cấu hình riêng.

Máy tính lại danh sách ở **mỗi lần claim**. Nếu bước kiểm tra TBDub gặp lỗi, máy chỉ bỏ `tbdub` khỏi danh sách,
không làm hỏng lần claim. akali vẫn áp `blocked_engines` / `deferred_engines` của tab Phân nhóm như với các engine khác.

---

## 2. Tạo job — `params`

Gửi đủ 11 khoá như job lip-sync hiện tại; chỉ `engine` đổi giá trị:

```json
"params": {
  "engine": "tbdub",
  "input_type": "real",
  "model_res": "512",
  "out_res": "720",
  "guidance": 1.5,
  "steps": 24,
  "seed": 1247,
  "enhance_mouth": 1,
  "enhance_region": "mouth",
  "tts_provider": "autovoice",
  "voice_id": "pv-…"
}
```

| Khoá | Với `tbdub` |
|---|---|
| `engine` | **bắt buộc** `"tbdub"` |
| `out_res` | có tác dụng: `"480 Nhanh"` / `"720"` / `"1080"`, như các engine khác |
| `seed` | có tác dụng (cùng seed + cùng đầu vào = cùng kết quả) |
| `tts_provider`, `voice_id`, `tts_speed` | có tác dụng, như hiện tại (đè giọng cho cả batch) |
| `model_res`, `guidance`, `steps`, `enhance_mouth`, `enhance_region`, `input_type` | vẫn nhận nhưng **không ảnh hưởng**: TBDub dùng cấu hình cố định đã đo trên máy render. Cứ gửi giá trị mặc định |

Folder Drive đầu vào **giữ nguyên quy ước** (`RENDER_SERVER_INTEGRATION.md` §5): đúng 1 file video avatar và đúng 1
file `.xlsx`.

---

## 3. Kết quả máy render trả về

- **Video:** MP4 H.264, **25 fps**, có tiếng (AAC), độ phân giải theo `out_res`. Video avatar 30 fps được chuẩn hoá về
  25 fps trước khi render, giống `musetalk` và `latentsync`.
- **Drive:** giống job lip-sync hiện tại. Thư mục con tên `<tên file Excel>__job<id>`, mỗi dòng một video. Các bước
  `heartbeat`, `complete` (kèm `drive_link`), `fail`, `cancel` và đối soát **không đổi**.
- **Lỗi từng dòng:** báo như hiện tại. Lỗi hay gặp riêng của TBDub là video avatar không thấy rõ mặt người trong nhiều
  khung liền nhau. Khung mất mặt ngắn (dưới ~0,4 giây) thì máy tự nội suy.
- **Video avatar ngắn hơn câu thoại:** máy tự cho video chạy xuôi rồi ngược để đủ độ dài, không cần akali xử lý.

---

## 4. Dashboard

- **Tên hiển thị:** akali tự chọn (ví dụ đặt cạnh MT-Fast / LS-Pro). Giá trị gửi trong `params` vẫn là tên kỹ thuật
  `tbdub`.
- **Công suất để ước lượng hàng chờ:** khoảng 6,5 giây máy cho mỗi giây video, cộng khoảng 1 phút khởi động mỗi video.

  | Độ dài video | Thời gian |
  |---|---|
  | 15 s | ~2 phút |
  | 30 s | ~3,5 phút |
  | 60 s | ~6,5 phút |

- **Một máy chạy lần lượt từng video.** Trong lúc chạy TBDub, máy tạm tắt MuseTalk để nhường VRAM. Video `musetalk`
  ngay sau đó trên cùng máy chậm thêm khoảng 30–60 giây để MuseTalk khởi động lại.
- **Cảnh báo nhóm:** nếu nhóm của người dùng chưa có máy nào khai báo `tbdub` ở lần claim gần nhất, nên báo ngay trên
  form, như đã làm với `wan2`, để job không nằm chờ mãi.

---

## 5. Phía máy render đảm bảo

- Chỉ khai báo `tbdub` khi chạy được thật (§1). Mỗi máy kiểm tra lại ở mọi lần claim.
- Job `tbdub` đi đúng luồng Excel → TTS → render → Drive như `musetalk` / `latentsync`. Hàng chờ, huỷ, thử lại và đối
  soát dùng chung cơ chế.
- Đã chạy thử trên máy dev: tạo job qua giao diện / API, render, kiểm tra độ khớp môi. Bridge gửi `engines` có
  `tbdub` đã có test tự động.
