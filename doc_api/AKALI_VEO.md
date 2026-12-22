# akali × máy render — Job "Tạo source Veo 3" (engine `veo`)

> **Trạng thái (19/12/2026):** phía máy render **đã làm xong** bridge cho engine `veo` (`akali_bridge.py`, nhánh
> `feat/veo-anh-goc`), nhưng **mặc định tắt**: máy chỉ khai báo `veo` khi người vận hành bật ô **"Nhận job Veo từ
> akali"** trong app (phần A). Phía akali chưa xác nhận hợp đồng ở phần B; trong lúc chờ, các máy để tắt nên akali hiện tại không thấy
> gì thay đổi.

Hợp đồng API chung (`/api/worker/*`, heartbeat, `409`, `/cancel`, đối soát, resync) giữ nguyên như
[doc-api-md](doc-api-md) và [AKALI_WAN2.md](AKALI_WAN2.md); ở đây chỉ mô tả phần riêng của engine `veo`.

**1 job akali = 1 ảnh người mẫu = 1 video source** dài ít nhất `target_seconds`, không tiếng, 24 fps, 720×1280 (9:16) hoặc 1280×720 (16:9).

Khác các engine khác:

- **Không dùng GPU.** Video do Veo trên Google Flow tạo; máy render chỉ điều khiển Chrome rồi ghép bằng CPU.
- **Tốn tín dụng Google Flow** của tài khoản Google đăng nhập trên máy đó. Flow báo hết tín dụng thì máy tự ngừng
  khai báo `veo` cho tới khi tạo lại được video.
- **Chậm hơn job GPU, phụ thuộc Google:** mỗi clip 8 giây mất khoảng 2 phút (mở dự án Flow, tạo, tải về, tự kiểm).
  Sửa ảnh nối bằng Nano Banana thêm ~1,5 phút mỗi clip. Source 60 giây ≈ 8 clip ≈ 30 phút; 90 giây ≈ 12 clip ≈ 45
  phút.

---

# Phần A — Bật nhận job Veo trên một máy render (người vận hành)

## A.1 Điều kiện

| # | Việc | Ở đâu |
|---|---|---|
| 1 | Máy chạy bản app có engine `veo` (sau khi nhánh `feat/veo-anh-goc` được gộp và phát hành) | tự cập nhật |
| 2 | Đã kết nối akali như mọi job khác (URL và key đã nhập ở tab **akali**, máy đã kích hoạt) | đã có |
| 3 | **Đăng nhập Google Flow**: tab **Tạo source Veo3** → "Mở trình duyệt" → đăng nhập tài khoản Google có gói AI Pro/Ultra còn tín dụng → "Kiểm tra đăng nhập" | giao diện app |
| 4 | **Bật đẩy Google Drive** (cùng folder kết quả với các job khác) | tab **Google Drive** |
| 5 | Bật ô **"Nhận job Veo từ akali"** ở thẻ "Kết nối Google Flow" (lưu trong app, không cần sửa `.env`, không cần khởi động lại) | tab **Tạo source Veo3** |
| 6 | Hàng chờ Veo của máy trống (không có job Veo tay đang chờ/chạy) | tab **Tạo source Veo3** |

Chỉ bật trên máy có tài khoản Flow riêng: hai máy dùng chung một tài khoản sẽ tiêu chung tín dụng.

## A.2 Kiểm tra máy đã khai báo `veo` chưa

Ngay dưới ô "Nhận job Veo từ akali" (tab **Tạo source Veo3**, cập nhật mỗi lần tải trang):

- **"Sẵn sàng — lần hỏi việc tới máy sẽ nhận job Veo"** → lần claim sau máy gửi `veo` trong `engines`.
- **"Chưa nhận được: …"** kèm lý do: `veo_worker không chạy`, `trình duyệt Veo chưa đăng nhập Google`,
  `tài khoản Flow hết tín dụng`, `máy chưa bật upload Google Drive`, `hàng chờ Veo của máy đang có job` (bình thường khi
  đang chạy job, hết job thì tự sẵn sàng lại), `máy chưa kết nối akali (tab akali)`, `máy không có Google Chrome`,
  `chưa cài Playwright`.

Log bridge: `logs/akali_bridge.log` (dòng `Veo job #… -> Drive/veo__job<id>` khi nhận job). Log tạo clip:
`logs/veo_worker.log`. Job akali hiện ở tab **Tạo source Veo3** với tên `veo_job<id akali>`, xem / chọn clip / ghép lại
được như job tay.

## A.3 Máy làm gì với một job `veo`

1. Claim (cùng lúc với các engine GPU, xem §B.1) → tải folder Drive của job → lấy đúng 1 ảnh.
2. Dọn folder kết quả `veo__job<id>` trên Drive (chạy lại cùng id không để lại source cũ).
3. Tạo job Veo bằng **cách đang dùng ở máy render** (giống mặc định của tab Tạo source Veo3):
   - **nối tiếp bằng khung cuối**: mỗi clip bắt đầu từ khung cuối clip trước (đã xoá chữ Veo, chỉnh màu và vị trí về
     ảnh gốc);
   - **clip nối tiếp dùng Veo 3.1 Lite** (5 tín dụng/clip): Lite giữ khung đầu sát ảnh nối nên chỗ nối liền (Omni vẽ
     lại khung đầu, chỗ nối giật gấp ~4 lần chuyển động thường — job 41, 21/12/2026);
   - **cứ 3 clip thì clip thứ 3 dùng Omni 1.2 Flash** (24 tín dụng) kết thúc đúng ảnh gốc, clip sau bắt đầu lại từ ảnh
     gốc — mặt, màu, nền không trôi dần; ảnh nối hỏng mặt thì quay về sớm hơn;
   - **agent Antigravity** (CLI `agy` đăng nhập trên máy, nếu có) chọn ảnh nối trong vài khung ứng viên, tả động tác
     đang làm dở để prompt clip sau làm tiếp đúng đà (không có agy: MediaPipe tả thô), và chọn cách cắt ở từng chỗ
     nối trong các cách đã đạt điểm chuyển động;
   - ghép bằng CPU, giữ 24 fps như Veo (không nội suy lên 30 fps: khung nội suy mờ hơn). Video **kết thúc ở clip cuối, không lặp lại về khung đầu**.
4. Mỗi clip tải về được tự kiểm (khung đầu đúng ảnh nối, không nhảy hình, không đứng hình, không biến hình giữa
   clip). Clip lỗi bị loại và tạo bù.
5. Ghép xong → source tự đẩy lên Drive vào `veo__job<id>` (tên file `veo_job<id>_veo<số job máy>.mp4`) → `/complete`.

---

# Phần B — Hợp đồng với akali

## B.0a Ai gọi ai — akali không cần mở API mới

Máy render nằm trong mạng nội bộ, không có địa chỉ công khai, nên **akali không bao giờ gọi vào máy render**. Chiều
gọi luôn là máy render → akali, qua đúng các endpoint `/api/worker/*` đã có cho MuseTalk / LatentSync / Wan2. Engine
`veo` chỉ khác ở `params` và nội dung folder đầu vào.

```
 Người dùng            akali                              Máy render                     Google
 ──────────            ─────                              ──────────                     ──────
 nạp job veo ──▶ lưu job: params.engine="veo",
 (ảnh + form)    drive_url = folder có 1 ảnh
                                    ◀── POST /claim {engines:[…,"veo"]}   (máy rảnh tự hỏi, vài giây/lần)
                 200 {id, drive_url, drive_file_id, ──▶
                      claim_token, params}
                                                      tải ảnh từ drive_url ─────────────▶ Drive
                                                      tạo clip trên Flow ───────────────▶ Veo
                                    ◀── POST /jobs/{id}/heartbeat {progress}   (60 s/lần)
                                                      ghép, đẩy source vào folder
                                                      veo__job<id> ────────────────────▶ Drive
                                    ◀── POST /jobs/{id}/complete {output_url, report}
 xem/tải source ◀── hiện output_url
```

- **akali biết lấy đầu vào ở đâu:** chính akali đưa cho máy render trong phản hồi `/claim` (`drive_url` /
  `drive_file_id` — folder người dùng nạp, chứa 1 ảnh) cùng `params` (B.3). Không có gì khác phải gửi.
- **akali biết kết quả nằm ở đâu:** máy render gửi lên trong `/complete` ở trường `output_url` = link folder
  `veo__job<id>` (B.5). akali chỉ lưu link đó và hiện cho người dùng, giống job render.
- **Huỷ:** akali đặt job `canceled`; lần heartbeat sau máy render nhận `409 canceled` và tự dừng.
- **Lỗi:** máy render gọi `/fail` với `retryable` (B.4); akali giao lại hay dừng theo cờ đó như mọi engine.

Vì vậy phía akali không cần thêm endpoint, chỉ cần cho `/claim` giao job `veo` và form nạp job (B.0).

## B.0 Việc phía akali cần làm

| # | Việc | Mục |
|---|---|---|
| 1 | `/claim` nhận engine `veo` trong `engines` (cơ chế lọc đã có từ đợt `wan2`) | B.1 |
| 2 | Form nạp job `veo` + folder đầu vào 1 ảnh, `params.engine = "veo"` | B.2, B.3 |
| 3 | Đơn giá point cho `veo` (gợi ý theo `report.generations` / tín dụng, xem B.6) | B.4, B.6 |
| 4 | Hiện cảnh báo từ `report` (source có chỗ nhảy hình, Veo từng từ chối chính sách) | B.4 |
| 5 | (Tuỳ chọn, đợt sau) cho một máy giữ đồng thời 1 job `veo` và 1 job GPU | B.1 |

## B.1 `/claim` — khai báo `veo`

```
POST /api/worker/claim
{"worker_id": "render-01", "engines": ["musetalk", "latentsync", "veo"]}
```

Máy thêm `veo` vào `engines` **chỉ khi đủ mọi điều kiện ở A.1**, tính lại ở mỗi lần claim. Mất đăng nhập Google hay
hết tín dụng Flow giữa chừng thì từ lần claim sau không còn `veo` — akali không cần làm gì, job sau sang máy khác.

**Bản hiện tại claim tuần tự:** như mọi engine, máy chỉ claim khi đang rảnh (không ôm batch nào, hàng chờ render
trống) và gửi `veo` chung với các engine GPU. Trong lúc làm một job `veo` (15–30 phút), máy **không** claim job GPU.
Nếu akali xác nhận một máy được giữ đồng thời 2 job (`/claim` không từ chối máy đang giữ job khác, và
`GET /api/worker/jobs?worker_id=` trả cả hai), đợt sau máy render sẽ claim `veo` riêng để GPU không phải chờ.

| Trường hợp | akali xử lý |
|---|---|
| `engines` không có `veo` | không giao job `veo` |
| `blocked_engines` có `veo` | không giao (admin chặn máy không có tài khoản Flow) |
| Job không có `params.engine` | vẫn coi là `musetalk` như cũ |

## B.2 Folder đầu vào trên Drive

```
<folder đầu vào của job>/
└── anh.jpg        (bắt buộc — đúng 1 ảnh .png / .jpg / .jpeg / .webp)
```

Nhận theo đuôi file, không bắt buộc tên; file khác bị bỏ qua. 0 hoặc từ 2 ảnh trở lên → `/fail retryable=false`.

Ảnh nên: một người, rõ mặt, bối cảnh và ánh sáng đúng như muốn thấy trong source (Veo giữ nguyên bối cảnh của ảnh).

## B.3 `params`

```jsonc
{
  "engine": "veo",              // bắt buộc
  "target_seconds": 90,         // bắt buộc, số giây 10–600
  "gioi_tinh": "nu",            // nu | nam                         (mặc định nu)
  "tu_the": "dung",             // dung | ngoi                      (mặc định dung)
  "cam_san_pham": false,        // bool (chuỗi "true"/"false" cũng nhận)
  "nhay_cam": false,            // bool — ngành nhạy cảm: thêm câu khẳng định quảng cáo ngay lượt đầu
  "ghi_chu": "",                // ≤ 1000 ký tự, nối vào cuối prompt
  "prompt": null,               // chuỗi ≤ 5000 ký tự = dùng nguyên văn thay mẫu của máy
  "aspect": "9:16"              // 9:16 | 16:9
}
```

Form chỉ cần các khoá trên. Khoá kỹ thuật dưới đây **không nên đưa lên form** (máy có mặc định đã thử trên job thật);
chỉ gửi khi cần chỉnh riêng:

| Khoá | Giá trị | Mặc định | Ý nghĩa |
|---|---|---|---|
| `model` | `lite` \| `omni` \| `fast` \| `quality` | `lite` | model cho clip nối tiếp. Nên giữ `lite`: `omni` vẽ lại khung đầu nên chỗ nối giật. `fast`/`quality` chỉ khi gói có, không có thì Flow dùng Lite |
| `final_model` | như trên | `omni` | model clip quay về ảnh gốc (Lite bỏ qua khung "Kết thúc" nên luôn đổi sang Omni) |
| `reset_every` | `0` hoặc 2–10 | `3` | cứ N clip thì clip thứ N dùng `final_model` (Omni) quay về ảnh gốc (sớm hơn nếu ảnh nối há miệng hoặc mặt dài), clip sau bắt đầu lại từ ảnh gốc; `0` = nối tiếp suốt, chỉ quay về khi mặt ở ảnh nối trôi xa mặt gốc hoặc ảnh nối hỏng mặt |
| `seam_agent` | bool | `true` | dùng agent Antigravity (ảnh nối, động tác, chỗ nối); mỗi clip thêm 1 lượt hỏi agy. Máy không có agy thì bỏ qua |
| `regen_frames` | bool | `false` | trước mỗi clip nối tiếp, sửa ảnh nối bằng Nano Banana trên Flow (0 tín dụng, thêm ~1,5 phút/clip): giữ tư thế, đưa mặt/chi tiết/màu về ảnh gốc. Mặt đổi ngay ở chỗ nối nên có thể nhìn như biến hình; mặc định tắt từ 21/12/2026 |
| `clean_logo` | bool | `false` | xoá chữ Veo ở góc khi nền xanh |

Cách ghép luôn là nối tiếp bằng MediaPipe (khung cuối clip trước làm ảnh đầu clip sau); máy bỏ qua `params.mode` và
`params.interpolate` nếu có gửi. Các khoá cũ `outputs`, `keep_seconds`, `blend_frames`, `turn_min_seconds` cũng không còn dùng.

Giá trị sai (thiếu `target_seconds`, ngoài khoảng, sai kiểu) → `/fail retryable=false` với thông báo tiếng Việt.

**Prompt:** không gửi `prompt` thì máy dựng từ mẫu mặc định của máy (prompt team triển khai đang dùng) theo
`gioi_tinh`, `tu_the`, `cam_san_pham`, rồi nối `ghi_chu`. Veo báo vi phạm chính sách thì máy tự thêm câu khẳng định mục
đích quảng cáo và gửi lại, câu mạnh dần, tối đa 4 lần liên tiếp.

## B.4 Trong lúc chạy và khi kết thúc

Heartbeat 60 giây/lần như mọi job, không gửi `output_url` sớm. `progress`:

| Giai đoạn | `progress` |
|---|---|
| chờ worker, mở Flow | 1 |
| tạo clip | 2 → 90, theo `clip đạt / clip cần` |
| ghép | 93 |
| đẩy source lên Drive | 97 |

Huỷ trên akali (`409 canceled`): máy dừng ở bước kế tiếp, không gọi gì thêm. Lượt Veo đang tạo dở phía Google vẫn có
thể bị tính tín dụng.

| Tình huống | Máy render gọi | `retryable` |
|---|---|---|
| Xong | `/complete` + `report` | — |
| Folder đầu vào sai (0 hoặc nhiều ảnh), `params` sai | `/fail` | `false` |
| Veo từ chối vì chính sách 4 lần liên tiếp (đã thêm câu khẳng định) | `/fail` | `false` |
| Mọi clip đều lỗi (khung đầu lệch, nhảy hình, đứng hình), lỗi ghép | `/fail` | `false` |
| Hết tín dụng Flow, mất đăng nhập Google | `/fail` | `true` — máy này ngừng khai báo `veo` |
| Lỗi giao diện Flow / mạng sau 3 lần thử, `veo_worker` không chạy quá 5 phút | `/fail` | `true` |
| Drive máy render hết dung lượng | `/fail` | `false` |
| Đẩy Drive lỗi sau 4 lần thử | `/fail` | `true` (source vẫn ở máy render) |
| Người dùng huỷ ở máy render | `/cancel` | — |

Lỗi chính sách hay chất lượng **không** `retryable`: máy khác dùng cùng ảnh và prompt cũng hỏng y vậy, chỉ tốn thêm
tín dụng. Người dùng cần sửa ảnh / ghi chú rồi tạo job mới.

`report` gửi kèm `/complete`:

```json
{
  "report": {
    "engine": "veo",
    "duration": 94.5,
    "width": 720,
    "height": 1280,
    "clips_generated": 14,
    "clips_used": 12,
    "clips_rejected": 2,
    "generations": 14,
    "policy_rejections": 0,
    "model": "lite",
    "mode": "continuation",
    "source_check": { "ok": true, "problem": null, "jump": 2.7, "jump_at": 57.5 }
  }
}
```

- `clips_rejected` = clip bị tự loại (vẫn tốn tín dụng); `generations` = số lượt gửi prompt kể cả lượt bị từ chối.
- `source_check.ok = false` → còn chỗ nhảy hình ở giây `jump_at`. Job vẫn `/complete`; akali nên hiện "Source có chỗ
  nhảy hình ở giây X — cần xem lại" thay vì coi là lỗi.
- `policy_rejections > 0` → ghi chú "Veo từng từ chối vì chính sách N lần, đã tự thêm câu khẳng định mục đích".
- akali chưa đọc `report` thì vẫn chạy bình thường.

## B.5 `output_url` — folder kết quả

- Link **folder** `veo__job<id job akali>`, bên trong **đúng 1 file `.mp4`** (source), không kèm ảnh hay clip lẻ.
- "Chạy lại" cùng id an toàn: máy dọn folder lúc nhận job và ngay trước `/complete`.
- Job đã sang máy khác (lease mất, huỷ, `/fail`): máy cũ dừng tạo và rút source khỏi hàng chờ Drive, nên folder không
  bao giờ có 2 video.
- Clip lẻ giữ trên máy render (tab Tạo source Veo3) để xem, chọn lại, ghép lại. `GET /api/worker/resync` với job `veo`
  đẩy lại source còn trên máy như job render.

## B.6 Số clip và tín dụng

Mỗi clip góp ~191 khung (8 giây, 24 fps): `clip = ⌈(target_seconds × 24 − 1) / 191⌉`. Tín dụng đo trên Flow
(12/2026): Lite 5 / clip, Omni 24 / clip; sửa ảnh nối bằng Nano Banana 0 tín dụng. Mặc định Lite nối tiếp,
`reset_every=3`: clip thứ 3, 6, 9… (trừ clip cuối video) quay về ảnh gốc bằng Omni; ảnh nối hỏng mặt thì quay về
sớm hơn.

| `target_seconds` | Clip | Tín dụng, mặc định (chưa tính clip bị loại) | Nếu gửi `model=omni` |
|---|---|---|---|
| 60 | 8 | ≈ 78 | ≈ 192 |
| 90 | 12 | ≈ 117 | ≈ 288 |
| 120 | 16 | ≈ 175 | ≈ 384 |
| 180 | 23 | ≈ 248 | ≈ 552 |

Source dài **ít nhất** `target_seconds`, thường dài hơn vài giây (clip cuối được giữ trọn).

## B.7 Kịch bản nghiệm thu

1. Máy chưa bật "Nhận job Veo từ akali" hoặc chưa đăng nhập Flow → claim không có `veo`; đủ điều kiện A.1 → lần claim
   sau có `veo`.
2. Nạp job `veo` 10 giây (2 clip Lite, ~10 tín dụng) → `progress` tăng; `/complete` có folder `veo__job<id>` chứa 1 mp4
   ≥ 10 giây, không tiếng; `report.clips_used` = 2.
3. Nạp job 30 giây (4 clip: 3 Lite + 1 Omni quay về) → log máy render có dòng "ảnh nối … agent chọn C…; động tác: …"
   cho clip 1, 2 và "chỗ nối vào …" cho từng chỗ nối; mặt người mẫu clip 4 vẫn đúng ảnh gốc.
4. Nạp job `nhay_cam=true` → hoặc xong, hoặc `/fail retryable=false` sau 4 lần bị từ chối.
5. Huỷ trên akali khi đang tạo clip → máy dừng trong ≤ 1 nhịp heartbeat, không gọi `/complete`.
6. Folder đầu vào có 2 ảnh → `/fail retryable=false` với thông báo rõ.
