# akali × máy render — Job "Tạo source Veo 3" (engine `veo`)

> **Trạng thái (17/12/2026):** máy render đã có tính năng chạy tay (tab **Tạo source Veo3**, API ở §7) nhưng **chưa
> nối vào akali**. Tài liệu này là **đề xuất hợp đồng** để hai bên chốt. Phía máy render chỉ làm phần bridge (§1–§4)
> sau khi akali đồng ý; trong lúc chờ, máy **không** khai báo `veo` khi claim, nên không có gì thay đổi với akali hiện tại.

Hợp đồng API chung (`/api/worker/*`, heartbeat, `409`, `/cancel`, đối soát) giữ nguyên như
[doc-api-md](doc-api-md) và [AKALI_WAN2.md](AKALI_WAN2.md); ở đây chỉ mô tả phần thêm cho engine `veo`.

---

## 0. Tóm tắt

**Tạo source Veo 3 (`veo`)** làm thay quy trình tay của team triển khai:

| Quy trình tay hiện nay | Máy render tự làm |
|---|---|
| Đưa ảnh đã chốt với khách vào Veo 3, tạo 8–10 short 8 giây | Mở Google Flow, gắn ảnh làm khung đầu, gửi prompt, tải video về — lặp tới khi đủ số clip cần |
| Sửa prompt theo ảnh (nam/nữ, đứng/ngồi, cầm sản phẩm) | Dựng prompt từ mẫu của team theo các tuỳ chọn trong `params` |
| Thêm câu "đây là video quảng cáo…" khi Veo báo vi phạm | Tự thêm (ngành nhạy cảm: ngay lượt đầu) và gửi lại, câu mạnh dần, tối đa 4 lần liên tiếp |
| CapCut: cắt mỗi clip còn 7:19, nhân đôi, đảo ngược, ghép | Cắt mỗi clip tại khoảnh khắc người mẫu chậm nhất (6,0–7,63 s) để đảo chiều không giật, ghép xuôi + đảo ngược, nối các cặp, hoà trộn 2 khung ở mối nối |

**1 job akali = 1 ảnh người mẫu = 1 video source** dài ít nhất `target_seconds`, **không có tiếng**, 24 fps, khung
720×1280 (9:16) hoặc 1280×720 (16:9) theo kích thước Flow trả về.

Khác các engine khác:

- **Không dùng GPU.** Video do Veo 3 tạo trên máy chủ Google; máy render chỉ điều khiển trình duyệt và ghép bằng ffmpeg.
  Máy 3080 / 3080 Ti cũng chạy được.
- **Tốn credit Google Flow** của tài khoản Google đăng nhập trên máy render đó (gói Google AI Pro / Ultra), không tốn
  GPU. Mỗi máy dùng một tài khoản; credit hết thì máy ngừng khai báo `veo` (§1).
- **Thời gian phụ thuộc Google.** Đo trên Flow thật (17/12/2026, Veo 3.1 - Lite, 2 video/lượt): ~1–1,5 phút mỗi lượt;
  source 120 giây (8 clip = 4 lượt) xong trong ~5 phút kể cả mở Flow và ghép. Tốn 10 tín dụng Flow mỗi video
  (8 clip = 80 tín dụng).

### Việc phía akali cần làm

| # | Việc | Mục |
|---|---|---|
| 1 | `/claim` nhận engine `veo` (đã có cơ chế lọc theo `engines` từ đợt `wan2`, chỉ cần thêm tên) | §1 |
| 2 | Cho phép **một máy giữ đồng thời** 1 job `veo` và 1 job GPU (musetalk / latentsync / wan2) — xem §1.1 | §1.1 |
| 3 | Form nạp job `veo` | §2 |
| 4 | Folder đầu vào trên Drive (1 ảnh), tạo job với `params.engine = "veo"` | §3, §4 |
| 5 | Hiển thị `report` (số clip, số lần bị từ chối chính sách…) và đơn giá point cho `veo` (akali chốt) | §4.4, §5 |

---

## 1. `/claim` — khai báo `veo`

```
POST /api/worker/claim
{"worker_id": "render-01", "engines": ["veo"]}
```

Máy render khai báo `veo` **chỉ khi đủ cả 4 điều kiện**, tính lại ở mỗi lần claim:

| Điều kiện | Máy kiểm tra |
|---|---|
| Đã cài thư viện điều khiển trình duyệt (Playwright) và có Google Chrome / Chromium | tự động sau khi cập nhật app |
| Worker `veo_worker.py` đang chạy | tự động |
| Trình duyệt Veo **đã đăng nhập Google** (lần kiểm tra gần nhất) | người vận hành bấm "Mở trình duyệt" một lần, đăng nhập |
| Hàng chờ Veo của máy đang trống (không có job `veo` nào chờ hay đang chạy) | tự động |

Khi Flow báo hết credit hoặc mất đăng nhập giữa chừng, máy ghi nhận và **ngừng khai báo `veo`** cho tới khi người vận
hành xử lý (đăng nhập lại, nạp credit) — akali không cần làm gì, job sẽ sang máy khác.

### 1.1 Claim song song với job GPU

Job `veo` không chiếm GPU, nên máy render claim `veo` **riêng**, không đợi GPU rảnh:

```
POST /api/worker/claim  {"worker_id": "render-01", "engines": ["musetalk", "latentsync", "wan2"]}   ← khi GPU rảnh
POST /api/worker/claim  {"worker_id": "render-01", "engines": ["veo"]}                              ← khi hàng chờ Veo trống
```

Cùng `worker_id`, có thể cùng lúc giữ 2 job. **akali cần xác nhận** `/claim` không từ chối máy đang giữ job khác, và
`GET /api/worker/jobs?worker_id=` trả **cả hai** job (đối soát dựa vào danh sách này). Nếu akali chỉ cho mỗi máy giữ 1
job, máy render sẽ chỉ claim `veo` khi GPU cũng rảnh — vẫn chạy được nhưng phí thời gian máy.

| Trường hợp | akali xử lý |
|---|---|
| `engines` không có `veo` (máy cũ, chưa đăng nhập, hết credit) | không giao job `veo` |
| `blocked_engines` có `veo` | không giao (admin chặn máy không có tài khoản Flow) |
| Job không có `params.engine` | vẫn coi là `musetalk` như cũ |

---

## 2. Form nạp job `veo`

| Trường | Bắt buộc | Kiểu / giá trị | Mặc định | Gửi vào |
|---|---|---|---|---|
| Ảnh người mẫu (đã chốt với khách) | ✔ | `.png` `.jpg` `.jpeg` `.webp` | — | file `anh.<đuôi>` (§3) |
| Thời lượng source | ✔ | số giây 10–600; nút nhanh 1p, 1p30, 2p, 3p | `90` | `params.target_seconds` |
| Người mẫu | ✖ | `nu` \| `nam` | `nu` | `params.gioi_tinh` |
| Tư thế | ✖ | `dung` \| `ngoi` | `dung` | `params.tu_the` |
| Người mẫu cầm sản phẩm | ✖ | bool | `false` | `params.cam_san_pham` |
| Ngành hàng nhạy cảm (đồ lót, mút dán ngực…) | ✖ | bool | `false` | `params.nhay_cam` |
| Ghi chú thêm vào prompt | ✖ | chuỗi ≤ 1000 ký tự | — | `params.ghi_chu` |
| Prompt tự viết (thay cả mẫu) | ✖ | chuỗi ≤ 5000 ký tự | — | `params.prompt` |
| Tỉ lệ khung | ✖ | `9:16` \| `16:9` | `9:16` | `params.aspect` |
| Model Veo | ✖ | `fast` \| `quality` | `fast` | `params.model` — máy chọn model Veo có trong gói của tài khoản: `fast` = Veo Fast, không có thì Veo Lite; `quality` = Veo Quality, không có thì Fast/Lite. Tài khoản không có model Veo nào → `/fail retryable=false` |

Các khoá kỹ thuật dưới đây **không nên đưa lên form** (máy có mặc định đã khớp quy trình tay); chỉ gửi khi cần chỉnh
riêng:

| Khoá | Giá trị | Mặc định | Ý nghĩa |
|---|---|---|---|
| `params.outputs` | 1–4 | `2` | số video Flow tạo mỗi lượt gửi prompt |
| `params.keep_seconds` | 3–8 | `7.633` | giữ bao nhiêu giây đầu mỗi clip 8s ("7:19" trên CapCut 30 fps) |
| `params.blend_frames` | 0–12 | `2` | số khung hoà trộn ở mối nối giữa hai cặp |
| `params.turn_min_seconds` | 0 hoặc 3–8 | `6.0` | điểm quay đầu: máy chọn khoảnh khắc người mẫu cử động chậm nhất trong [`turn_min_seconds`, `keep_seconds`] để đảo chiều không giật; `0` = cắt cứng ở `keep_seconds` (đúng 7:19 như CapCut, ít clip nhất nhưng hay khựng ở điểm quay đầu) |

### 2.1 Prompt

- Không gửi `params.prompt`: máy dựng prompt từ **mẫu mặc định của máy** (chính là prompt team triển khai đang dùng),
  điền theo `gioi_tinh`, `tu_the`, `cam_san_pham`, rồi nối `ghi_chu` vào cuối.
- Có `params.prompt`: dùng nguyên văn, bỏ qua mẫu; `gioi_tinh` / `tu_the` / `cam_san_pham` / `ghi_chu` không có tác dụng.
- `nhay_cam = true` hoặc Veo báo vi phạm chính sách: máy **tự thêm** câu khẳng định mục đích quảng cáo vào cuối prompt
  (cả khi dùng `params.prompt`). Form không cần nhắc người dùng tự viết câu này.

### 2.2 Gợi ý kiểm tra ở form

- Ảnh: một người, rõ mặt, nền và ánh sáng như mong muốn ở source — Veo giữ nguyên bối cảnh của ảnh.
- Hiện số clip dự kiến cho người dùng: 90 giây → 6 clip, 120 giây → 8 clip, 180 giây → 12 clip (công thức §6).

---

## 3. Folder đầu vào trên Drive

```
<folder đầu vào của job>/
└── anh.jpg        (bắt buộc — đúng 1 ảnh .png/.jpg/.jpeg/.webp)
```

- Nhận diện theo **đuôi file**, không bắt buộc đúng tên. File khác bị bỏ qua.
- Dành sẵn cho bản sau (job cầm sản phẩm nhiều ảnh): `anh_1.jpg`, `anh_2.jpg`… Bản đầu **chỉ nhận đúng 1 ảnh**; nhiều
  hơn thì `/fail retryable=false`.

---

## 4. Job, params và kết quả

### 4.1 `params`

```jsonc
{
  "engine": "veo",              // bắt buộc
  "target_seconds": 90,         // bắt buộc, 10–600
  "gioi_tinh": "nu",            // nu | nam
  "tu_the": "dung",             // dung | ngoi
  "cam_san_pham": false,
  "nhay_cam": false,
  "ghi_chu": "",
  "prompt": null,               // chuỗi = dùng nguyên văn thay mẫu
  "aspect": "9:16",             // 9:16 | 16:9
  "model": "fast"               // fast | quality
}
```

Thiếu khoá → mặc định ở §2. Các khoá của engine khác (`tts_*`, `voice_id`, `guidance`, `preset`…) bị bỏ qua.

### 4.2 Trong lúc chạy

- Heartbeat 60 giây/lần như mọi job. Không gửi `output_url` sớm (job chỉ có 1 video).
- `progress`:

  | Giai đoạn | `progress` |
  |---|---|
  | mở Flow, tạo dự án | 1 |
  | tạo clip trên Flow | 2 → 90, theo `clip đã tải / clip cần` |
  | ghép xuôi + đảo ngược | 90 → 96 |
  | đẩy source lên Drive | 97 |

- **Huỷ trên akali** (`409 canceled`): máy dừng ở bước kế tiếp (≤ 5 giây khi đang chờ Veo), không gọi gì thêm. Lượt
  Veo đang tạo dở trên Google vẫn có thể tính credit — máy không huỷ được phía Google.

### 4.3 Kết thúc

| Tình huống | Máy render gọi | `retryable` | Ví dụ `error` |
|---|---|---|---|
| Xong | `/complete` + `report` | — | — |
| Folder đầu vào sai (0 hoặc nhiều ảnh) | `/fail` | `false` | `cần đúng 1 ảnh người mẫu (.png/.jpg/.webp), thấy 2` |
| `params` sai | `/fail` | `false` | `target_seconds phải trong khoảng 10–600` |
| Veo từ chối vì chính sách 4 lần liên tiếp (đã thêm câu khẳng định) | `/fail` | `false` | `Veo 3 từ chối 4 lần liên tiếp vì chính sách… Thử sửa prompt hoặc ảnh` |
| Mất đăng nhập Google / hết credit Flow | `/fail` | `true` | `Tài khoản Flow trên máy hết credit` — akali giao cho máy khác; máy này ngừng khai báo `veo` |
| Lỗi giao diện Flow / mạng sau 3 lần thử | `/fail` | `true` | `Không thấy nút “Cắt và lưu” trên Flow (giao diện có thể đã đổi)` |
| Người dùng huỷ trên máy render | `/cancel` | — | `người dùng dừng job ở máy render` |

> Job bị từ chối chính sách **không nên** `retryable=true`: máy khác dùng cùng prompt và ảnh sẽ bị từ chối y như vậy,
> chỉ tốn thêm lượt. Người dùng cần sửa ảnh/ghi chú rồi tạo job mới.

### 4.4 `report` gửi kèm `/complete`

```json
{
  "report": {
    "engine": "veo",
    "duration": 91.2,
    "width": 720,
    "height": 1280,
    "clips_generated": 7,
    "clips_used": 6,
    "clips_rejected": 1,
    "generations": 4,
    "policy_rejections": 0,
    "model": "fast",
    "source_check": { "ok": true, "problem": null, "jump": 2.7, "jump_at": 57.5 }
  }
}
```

- **Tự kiểm chất lượng (không cần người xem):** mỗi clip tải về được máy đo:
  - khung đầu có đúng ảnh gốc không (mối nối giữa các cặp xuôi + ngược là khung đầu clip này nối khung đầu clip kia);
  - trong đoạn giữ lại có cắt cảnh hay nhảy hình không;
  - có đứng hình không.
  Clip lỗi bị loại và tạo bù, tối đa `VEO_MAX_BAD_CLIPS` (mặc định 6) clip lỗi mỗi job. Quá mức thì ghép bằng clip đạt
  (lặp lại cho đủ thời lượng); không clip nào đạt thì `/fail retryable=false`. Ghép xong máy đo lại cả source:
  `source_check.ok=false` nghĩa là vẫn còn chỗ nhảy hình ở giây `jump_at`. Job vẫn `/complete`; akali nên hiện cảnh báo
  "cần xem lại" thay vì coi là lỗi.
- `clips_rejected` = số clip bị tự loại (vẫn tốn credit Flow).

- `generations` = số lượt gửi prompt (kể cả lượt bị từ chối); `clips_generated` = số video Veo đã tải về. akali dùng
  hai số này nếu muốn tính point theo credit Flow đã tốn thay vì theo độ dài source.
- akali chưa đọc `report` thì vẫn chạy bình thường (giống job Excel).

### 4.5 `output_url` — folder kết quả

- Link **folder** tên **`veo__job<id job akali>`**, bên trong có **đúng 1 file `.mp4`** (source), không kèm ảnh hay clip
  lẻ — akali tính độ dài video trong folder như các job khác.
- "Chạy lại" cùng id an toàn: máy dọn folder lúc bắt đầu và ngay trước `/complete`.
- Clip lẻ (để chọn lại / ghép lại) giữ trên máy render, xem được ở tab **Tạo source Veo3**.

---

## 5. Dashboard

- Engine `veo` trong: form nạp job, tab Phân nhóm (`blocked_engines` / `deferred_engines`), trang công suất.
- Cột máy: hiện máy nào đang khai báo `veo` (= đã đăng nhập Flow, còn credit). Nếu nhóm của người dùng không có máy nào
  khai báo `veo`, cảnh báo trước khi nạp job.
- Chi tiết job: `report.source_check.ok == false` thì cảnh báo "Source có chỗ nhảy hình ở giây X — cần xem lại".
- Chi tiết job: `report.policy_rejections > 0` thì ghi chú "Veo từng từ chối vì chính sách N lần, đã tự thêm câu khẳng
  định mục đích".

---

## 6. Số clip cần cho một thời lượng

Mỗi clip 8 giây (24 fps) giữ `keep` khung, khung cuối là điểm quay đầu. Một cặp xuôi + ngược dài `2 × keep − 1`
khung; mỗi mối nối giữa hai cặp mất `blend_frames` khung (0 → mất 1 khung trùng).

```
tổng_khung = Σ (2 × keep_i − 1) − (n − 1) × max(blend_frames, 1)
```

- Cắt cứng (`turn_min_seconds = 0`): `keep = round(keep_seconds × 24)` = 183 với mọi clip, số clip biết trước.
- Tự chọn điểm quay đầu (mặc định): `keep_i` khác nhau theo từng clip (đo trên clip thật: 6,0–6,7 giây). Lúc tạo job máy
  ước theo `turn_min + 0,3 × (keep_seconds − turn_min)` ≈ 6,5 giây; khi đã có clip thật, máy tính lại theo điểm quay đầu
  đã đo và tạo thêm nếu còn thiếu thời lượng. Số clip thực tế có thể lệch ±1 so với bảng.

| `target_seconds` | Cắt cứng 7:19 | Tự chọn điểm quay đầu (mặc định) |
|---|---|---|
| 60 | 4 clip (≈ 60.6 giây) | ≈ 5 clip |
| 90 | 6 clip (≈ 90.8 giây) | ≈ 7 clip |
| 120 | 8 clip (≈ 121.1 giây) | ≈ 10 clip |
| 180 | 12 clip (≈ 181.6 giây) | ≈ 14 clip |

Đo trên 8 clip Veo thật: cắt cứng 7:19 thì lúc quay đầu người mẫu đang cử động ở trung bình 93% tốc độ thường (tệ nhất
127%) → thấy khựng khi đảo chiều; tự chọn thì còn 41% (tệ nhất 61%). Mối nối giữa hai cặp không bị ảnh hưởng: Veo bắt
đầu từ ảnh tĩnh nên đầu clip nào cũng gần đứng yên.

Source luôn bắt đầu và kết thúc ở khung ảnh gốc, nên phát lặp (loop) cũng liền mạch.

---

## 7. API trên máy render (dùng tay / giao diện)

Chỉ mở trên `127.0.0.1` của máy render (cùng backend với giao diện app), **không** dành cho akali gọi. Liệt kê để
người vận hành và đội máy render thử nhanh bằng `curl`. Máy chưa kích hoạt (thiếu Ingest Token) trả `403` cho mọi
đường dưới.

| Method | Đường dẫn | Dùng để |
|---|---|---|
| `GET` | `/api/veo/status` | Chrome, Playwright, worker, đăng nhập Flow, mặc định |
| `POST` | `/api/veo/browser/open` | mở cửa sổ Chrome của Veo ở trang Flow để đăng nhập Google |
| `POST` | `/api/veo/browser/check` | kiểm tra đã đăng nhập Flow chưa |
| `POST` | `/api/veo/browser/close` | đóng Chrome của Veo (từ chối khi có job đang chạy) |
| `GET` | `/api/veo/prompts` | danh sách mẫu prompt + chỗ trống |
| `POST` | `/api/veo/prompts` | tạo / sửa mẫu (`{"id"?, "name", "body", "is_default"}`) |
| `DELETE` | `/api/veo/prompts/{id}` | xoá mẫu (phải còn ít nhất 1) |
| `POST` | `/api/veo/prompt/preview` | xem prompt dựng từ mẫu + tuỳ chọn |
| `POST` | `/api/veo/jobs` | tạo job (multipart) |
| `GET` | `/api/veo/jobs` | 50 job gần nhất |
| `GET` | `/api/veo/jobs/{id}` | một job |
| `POST` | `/api/veo/jobs/{id}/cancel` | huỷ |
| `POST` | `/api/veo/jobs/{id}/retry` | chạy lại (giữ clip đã có) |
| `POST` | `/api/veo/jobs/{id}/more` | tạo thêm clip (`{"count": 2}`) |
| `POST` | `/api/veo/jobs/{id}/assemble` | ghép lại với clip chọn (`{"use": ["clip_01.mp4", …], "target_seconds"?}`) |
| `DELETE` | `/api/veo/jobs/{id}` | xoá job và file |
| `GET` | `/api/veo/jobs/{id}/files/{image\|clip\|source\|debug}/{tên}` | tải ảnh, clip, source, ảnh chụp lỗi |

Tạo job:

```bash
curl -sS -X POST http://127.0.0.1:8000/api/veo/jobs \
  -F "image=@anh.jpg" \
  -F "name=Vay hoa xanh - mau Linh" \
  -F "target_seconds=90" \
  -F 'options={"gioi_tinh":"nu","tu_the":"dung","cam_san_pham":true,"nhay_cam":false,"ghi_chu":""}' \
  -F "aspect=9:16" -F "model=fast" -F "outputs=2"
```

(Thay `8000` bằng cổng backend của máy.) Trường `prompt` để trống thì máy dựng từ mẫu mặc định; `template_id` chọn mẫu
khác. Trạng thái job: `pending` → `running` → `assembling` → `done` | `failed` | `cancelled` (và `reassemble` khi ghép
lại).

Xem prompt sẽ gửi:

```bash
curl -sS -X POST http://127.0.0.1:8000/api/veo/prompt/preview \
  -H "Content-Type: application/json" \
  -d '{"options":{"gioi_tinh":"nam","tu_the":"ngoi","cam_san_pham":true,"nhay_cam":true}}'
# → {"prompt": "...", "first_send": "... + câu khẳng định mục đích quảng cáo"}
```

---

## 8. Kịch bản nghiệm thu chung

1. Máy render chưa đăng nhập Flow → claim **không** có `veo`; đăng nhập xong → lần claim sau có `veo`.
2. Nạp job `veo` 10 giây (1 clip, ít credit) → máy claim song song khi đang chạy job musetalk; `progress` tăng; `/complete`
   có folder `veo__job<id>` chứa 1 file mp4 ≥ 10 giây, không tiếng.
3. Nạp job `nhay_cam=true` → `report.generations` ≥ 1; nếu bị từ chối, job vẫn xong sau khi máy tự thêm câu khẳng định,
   hoặc `/fail retryable=false` sau 4 lần.
4. Huỷ trên akali khi đang tạo clip → máy dừng trong ≤ 1 nhịp heartbeat, không gọi `/complete`.
5. Folder đầu vào có 2 ảnh → `/fail retryable=false` với thông báo rõ.
