# Đối chiếu số video kết quả với Excel lúc nạp

Mục đích: khi máy render báo **xong**, akali kiểm tra thư mục kết quả trên Drive có **đủ video** so với số dòng
trong file Excel lúc nạp hay chưa. Thiếu thì báo rõ thiếu bao nhiêu, vì sao, và đánh dấu job cần chạy lại phần thiếu.

Phần 1–3 là những gì akali đã làm. Phần 4 là việc **cần sửa ở bridge trên máy render** để akali biết chính xác lý do
của từng dòng lỗi.

---

## 1. Đếm số video phải có, lúc nạp job

Máy render đọc Excel theo `process_excel` (`rendervideo/excel_import.py`). akali đếm theo đúng luật đó
([backend/video_check.py](../backend/video_check.py) `count_rows`):

- đọc **sheet đầu tiên**, dòng 1 là header;
- một dòng thành **một video** khi có câu trả lời: cột `subText`, hoặc một trong các tên khác của cột này
  (`subtext`, `text`, `Câu trả lời`, `Cau tra loi`, `answer`), không rỗng sau khi bỏ khoảng trắng;
- dòng có dữ liệu nhưng **trống câu trả lời** thì máy bỏ qua (`subText rỗng`). akali đếm riêng thành
  `expected_skipped`, không tính vào số phải có;
- dòng trống hoàn toàn: bỏ qua.

| Khi nào | Ai đếm | Ghi vào |
|---|---|---|
| Job lẻ, lúc bấm Nạp | backend, trong lúc kiểm thư mục nguồn | `jobs.expected_videos`, `jobs.expected_skipped` |
| Job trong lô, hoặc job lẻ mà lúc nạp tải Excel bị lỗi | reaper, ngay vòng sau (khi thư mục nguồn còn) | như trên |

Form Nạp job hiện luôn dòng **"Số video: 25 dòng Excel → 25 video"**, và cảnh báo các dòng trống câu trả lời.
Excel không có dòng nào có câu trả lời (hoặc không có cột câu trả lời) thì **không cho nạp**, vì job đó chắc chắn
ra 0 video.

Phải đếm lúc nạp chứ không đợi lúc xong, vì thư mục nguồn có thể bị xoá sau khi job chạy.

Reaper chỉ đếm job tạo trong 2 ngày gần nhất (job cũ trước tính năng này giữ `NULL`). Thử lại tối đa 5 lần,
giãn cách 1, 2, 4, 8 phút. Không có đúng 1 Excel, hoặc file hỏng, thì dừng ngay và ghi `expected_error`.

Job **Chuyển động nhân vật** (wan2) không có Excel, nên không đối chiếu.

## 2. Đếm số video có, lúc máy render báo xong

Lúc `POST /api/worker/jobs/<id>/complete`, akali vốn đã liệt kê thư mục `output_url` để tính point. Cùng lần liệt kê
đó đếm luôn số video (`jobs.output_videos`):

- video nhận theo mime **hoặc** đuôi file (`.mp4`, `.mov`…), vì file upload qua Lux có thể mang mime
  `application/octet-stream`;
- bỏ shortcut;
- Drive lỗi lúc đếm thì `output_videos = NULL` ("chưa biết"), không đoán là 0.

Phải đếm ở đây vì với job trong lô, ngay sau khi xong reaper chuyển video sang thư mục tổng.

So sánh:

| `expected_videos` | `output_videos` | Kết quả |
|---|---|---|
| NULL | bất kỳ | Chưa đối chiếu được |
| N | ≥ N | Đủ video |
| N | < N | **Thiếu** N − output → cần chạy lại phần thiếu |

Point vẫn tính theo tổng độ dài video **thực có**, nên job thiếu video không bị trừ dư point.

## 3. Tìm lý do thiếu, khi máy render chưa tự báo

Với job thiếu video, reaper đọc **Excel kết quả** mà bridge upload lên thư mục kết quả ở bước 12
(`export_results`, tên `<tên Excel>_ketqua.xlsx`). Excel này vẫn nằm trong thư mục kết quả của job, kể cả job trong lô,
vì reaper chỉ chuyển **video** sang thư mục tổng.

- dòng có dữ liệu mà cột `video_done` trống → máy **không render ra** video dòng này;
- số dòng đã có `video_done` nhiều hơn số video trên Drive → phần chênh là video **đã render xong nhưng không lên được
  Drive** (upload lỗi).

Kết quả lưu ở `jobs.video_report.excel`. Thử tối đa 3 lần nếu Drive lỗi.

**Giới hạn:** cách này biết **dòng nào** hỏng, nhưng không biết **vì sao** (dữ liệu Excel sai, tạo giọng lỗi, render
lỗi). Cũng không biết video nào upload lỗi, chỉ biết số lượng. Muốn biết chính xác thì cần bridge tự báo (phần 4).

Dashboard:

- danh sách job: nhãn **"Thiếu 3/25 video"** cạnh trạng thái "Xong", bấm vào để xem lý do. Dòng lô có nhãn
  "Thiếu N video" cộng dồn cả lô;
- bộ lọc **"Thiếu video"** ở thanh lọc: chỉ hiện job cần chạy lại phần thiếu;
- trang chi tiết job: khung **"Đối chiếu video"** gồm số dòng Excel, số video trên Drive, số thiếu và các lý do.
  Có liệt kê dòng và câu trả lời của dòng hỏng.

---

## 4. Việc cần sửa ở bridge trên máy render

Source bridge không nằm trong repo này, phải sửa trực tiếp trên máy render. Phía akali **đã nhận sẵn**, không cần sửa
gì thêm. Bridge chưa sửa thì akali vẫn chạy theo phần 3.

### 4.1 Gửi kèm `report` trong `/complete`

```
POST /api/worker/jobs/<id>/complete
Authorization: Bearer <WORKER_API_KEY>
{
  "claim_token": "...",
  "output_url": "https://drive.google.com/drive/folders/YYYY",
  "report": {
    "total": 25,
    "done": 22,
    "failed": [
      {"row": 4,  "stage": "excel",  "error": "question_type không hợp lệ: 'giaa'"},
      {"row": 9,  "stage": "tts",    "error": "Vbee 429 Too Many Requests (hết 5 lần thử)"},
      {"row": 17, "stage": "upload", "error": "HttpError 403 storageQuotaExceeded"}
    ]
  }
}
```

| Trường | Kiểu | Ý nghĩa |
|---|---|---|
| `report.total` | số | Số dòng Excel bridge nhận (dòng có dữ liệu) |
| `report.done` | số | Số dòng đã có video **trên Drive** (`drive_link` không rỗng) |
| `report.failed[].row` | số | Số dòng trong Excel, **header = dòng 1** (giống `excel_row` của `tts_jobs`) |
| `report.failed[].stage` | chuỗi | Bước hỏng: `excel` \| `tts` \| `render` \| `upload` |
| `report.failed[].error` | chuỗi | Câu lỗi, akali cắt còn 300 ký tự |

`report` là **tuỳ chọn**. Không gửi thì hành vi như cũ. akali lấy tối đa 100 dòng lỗi và bỏ qua phần sai dạng,
chứ không từ chối `/complete`.

### 4.2 Lấy dữ liệu từ đâu trên máy render

| `stage` | Nguồn | Điều kiện |
|---|---|---|
| `excel` | danh sách `errors` mà `process_excel()` trả về ở bước 7 (`{"row", "error"}`) | mọi phần tử |
| `tts` | `tts_jobs.last_error` | `tts_jobs.status` là failed (không tạo được giọng) |
| `render` | `jobs.error` (bảng render) | `jobs.status = 'failed'` |
| `upload` | `jobs.drive_error` | render xong nhưng `drive_link` rỗng |

Hiện `tts_db.results_for_batch()` chỉ trả `tts_status, render_status, output_path, name`. Cần thêm
`t.last_error, j.error, j.drive_link, j.drive_error` vào câu SELECT (hoặc viết một hàm riêng cho bridge), và **giữ lại**
danh sách `errors` của `process_excel` từ bước 7 tới bước 13. Hiện bước 7 chỉ dùng `rows`, nên các dòng sai dữ liệu
mất dấu.

### 4.3 Kiểm thử

| # | Kịch bản | Kỳ vọng trên dashboard |
|---|---|---|
| 1 | Excel 5 dòng, render đủ | Job "Xong", khung đối chiếu "Đủ video" |
| 2 | Excel 5 dòng, 1 dòng `question_type` sai | "Thiếu 1/5 video", lý do "Dữ liệu Excel: 1 dòng lỗi", có số dòng và câu lỗi |
| 3 | Tắt mạng lúc upload 1 video | "Thiếu 1/5", lý do "Upload Drive: 1 dòng lỗi" |
| 4 | Bridge chưa sửa, như kịch bản 2 | "Thiếu 1/5", lý do "1 dòng máy render không render ra video", kèm câu trả lời của dòng |

---

## 5. Đồng bộ lại lên Drive

Khi job thiếu video, trang chi tiết job có nút **"Đồng bộ Drive"**. Nút này không render lại và không trừ point.

1. akali đếm lại ngay số video trong thư mục kết quả. Đủ rồi thì dừng ở đây (Drive chỉ hiện file chậm).
2. Vẫn thiếu thì akali **đánh dấu** job cần máy render đã chạy nó (`jobs.last_worker_id`) đẩy lại video còn trên máy.
   akali không gọi xuống máy render được (máy tự hỏi, xem RENDER_SERVER_INTEGRATION.md mục 4), nên máy chỉ thấy
   yêu cầu ở lần hỏi kế tiếp của chính nó.

akali **tự đánh dấu**, không đợi ai bấm, khi:

- bridge gửi `report` trong `/complete` có dòng `stage = "upload"`;
- reaper đọc Excel kết quả thấy video đã render (`video_done`) nhiều hơn số video trên Drive (`upload_missing > 0`).

Trạng thái lưu ở `jobs.resync_status`:

| Trạng thái | Nghĩa |
|---|---|
| `requested` | chờ máy nhận |
| `uploading` | máy đã nhận, đang đẩy. Quá 30 phút không báo thì giao lại cho chính máy đó |
| `done` | máy báo xong, akali đã đếm lại |
| `unavailable` | máy không còn file (đã xoá workdir…) — phải chạy lại phần thiếu |
| `failed` | máy đẩy lại bị lỗi |

Chạy lại job (`/retry`) hoặc job báo xong lần mới thì xoá trạng thái này.

### 5.1 Việc bridge phải làm

Hai endpoint mới, cùng `Authorization: Bearer <WORKER_API_KEY>`:

```
GET /api/worker/resync?worker_id=render-01
→ {"worker_id": "render-01", "jobs": [
    {"id": 1680, "name": "vitamin japan.xlsx", "drive_file_id": "...",
     "output_url": "https://drive.google.com/drive/folders/YYYY",
     "expected_videos": 15, "output_videos": 14, "rows_missing": [9],
     "requested_at": "2026-11-18T10:00:00+00:00"}
  ]}

POST /api/worker/jobs/<id>/resync
{"worker_id": "render-01", "status": "uploading" | "done" | "unavailable" | "failed",
 "uploaded": 1, "error": "..."}
→ 200 {"ok": true, "output_videos": 15}
→ 409 {"reason": "not_requested"}   # không còn yêu cầu cho máy này: bỏ qua
```

Chỉ trả job **chính máy này** đã render, vì video chỉ còn trên ổ của nó. Job đã xong nên không có `claim_token`; akali
rào bằng `worker_id` phải trùng máy đã chạy.

Luồng trên máy render, gọi cùng nhịp đối soát (5–10 phút) và lúc rảnh:

```
for job in GET /resync:
    POST /resync status=uploading
    batch = akali_batches[job.id]                  # bảng mục 7 của RENDER_SERVER_INTEGRATION.md
    rows  = dòng của batch có output_path tồn tại trên ổ VÀ drive_link rỗng
    nếu batch không còn / không dòng nào còn file → POST status=unavailable, error="..."
    với mỗi dòng: upload_file(output_path) vào ĐÚNG thư mục output_url (ensure_folder cùng <stem>)
                  ghi lại drive_link / drive_error
    POST status=done, uploaded=<số file vừa lên>   # lỗi hết → status=failed, error=<câu lỗi>
```

- **Không render lại.** Dòng không có file trên ổ (render hỏng) thì bỏ qua — phần đó phải "Chạy lại".
- **Giữ file video vài ngày** sau `/complete` (đừng xoá workdir ngay), không thì luôn rơi vào `unavailable`.
- Upload trùng tên không sao: akali chỉ đếm số video trong thư mục. Nhưng đừng upload lại dòng đã có `drive_link`,
  sẽ ra video trùng.
- Job của lô đã được chuyển video sang thư mục tổng: vẫn upload vào thư mục kết quả của job (`output_url`). akali cộng
  dồn số video và tự chuyển các video mới sang thư mục tổng.
- Point không thay đổi khi đẩy lại (akali chỉ tính point lúc `/complete`).

## 6. Chưa làm

- **Chạy lại phần thiếu** (dòng máy không render ra — đẩy lại ở mục 5 không cứu được). Nút "Chạy lại" cũ chạy lại **cả** Excel, nên sẽ ra video trùng
  và trừ point lần nữa. Hướng làm: akali dựng một thư mục nguồn mới chỉ gồm các dòng thiếu (đã biết từ phần 3 hoặc 4)
  cộng video mẫu, rồi tạo job mới. Không cần sửa bridge.
- Đối chiếu cho job Chuyển động nhân vật: một job một video, chưa cần.
