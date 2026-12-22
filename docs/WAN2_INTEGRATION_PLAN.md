# Engine `wan2`: Chuyển động nhân vật (FireRed + Wan-Animate-2)

> Engine này thay cho engine Fun-5B trước đây (khoá cũ `fun5b`); app tự chuyển job, cột DB và thư mục cài cũ sang `wan2`.

Người dùng đưa **1 ảnh nhân vật + 1 video chuyển động mẫu**. Máy render tạo video nhân vật trong ảnh làm theo động tác
của video mẫu, giữ nguyên nền và ánh sáng của ảnh. Video ra **H.264 720×1280 (9:16), 30 fps, không tiếng** (BT.709).

- **FireRed-Image-Edit 1.1** vẽ **nền sạch** (xoá người khỏi ảnh), lưu lại theo từng ảnh để dùng lại.
- **Wan-Animate-2** (bản Distilled int8, 6 bước) vẽ nhân vật theo động tác, chạy trong **một tiến trình con ComfyUI**
  (checkout gốc, không vá, không custom node), trên vùng crop quanh người.
- Kết quả được ghép lại lên nền sạch bằng RVM, rồi **face lock** (inswapper_128 + GFPGAN) đưa nhận dạng khuôn mặt của
  ảnh gốc trở lại.

Tốc độ trên RTX 3090: **~10–12 phút / 10 giây video mẫu**, cộng **~8.5 phút FireRed** một lần cho mỗi ảnh mới (lần sau
dùng lại nền đã lưu), cộng ~1–2 phút khởi động ComfyUI nếu server chưa chạy.

---

## 1. Kiến trúc

```
UI (POST /api/jobs/animate)  ─┐
akali_bridge (engine "wan2") ─┴─► db.add_wan2_job ─► queue_worker ─► core/render_job.py --engine wan2
                                                                         │ gpu_lock() + tạm tắt server MuseTalk
                                                                         ▼
                                    wan2_adapter.render()  (venv chính, gọi qua Unix socket .wan2.sock)
                                                                         ▼
          wan2/render_server.py  (engines/Wan2/.venv, thường trú)
             ├─ ComfyUI con  127.0.0.1:8189  (Wan-Animate-2, mỗi đoạn một prompt)
             ├─ RVM (tách người), DWPose (điểm mắt / tay), LaMa (nền dự phòng)
             └─ FireRed: subprocess wan2/edit_worker.py trong engines/Wan2/.venv-edit
                                                                         ▼
          render_job: face lock (wan2/faceswap.py, venv chính) ─► queue_worker: đẩy Drive
```

| File | Vai trò |
|---|---|
| `wan2/render_server.py` | Server socket thường trú: nạp RVM/DWPose, sở hữu ComfyUI, chạy cả luồng một job (§3) |
| `wan2/adapter.py` | Phía venv chính: bật server (lazy), gửi job, nhận tiến độ, huỷ, tắt server; `missing_files()`, `unavailable_reason()` |
| `wan2/comfy.py` | `ComfyProcess` (khởi động/tắt ComfyUI, ghi `extra_model_paths.yaml`) và `ComfyClient` (gửi prompt, đọc tiến độ qua websocket, `/interrupt`, `/free`) |
| `wan2/graph.py` | Graph API của blueprint "Motion Transfer (Wan Animate 2 Distilled)" và cách chia video thành đoạn; `PRESET_STEPS` |
| `wan2/crop.py` | Hình học: khung người (RVM), căn mặt (DWPose), vùng crop, tô tay khỏi ảnh gốc, ghi input, `Compositor` ghép lên nền, ghi video |
| `wan2/dwpose.py` | `PoseDetector` (rtmlib: `yolox_l.onnx` + `dw-ll_ucoco_384.onnx`) |
| `wan2/matting.py` | RVM, LaMa, mặt nạ tay của ảnh gốc (`reference_hands`) |
| `wan2/plate.py`, `wan2/plate_key.py`, `wan2/edit_worker.py` | Nền sạch FireRed: khoá cache, lưu/đọc `wan2_cache/plates`, worker chạy trong `.venv-edit` |
| `wan2/faceswap.py` | Face lock sau khi render |
| `wan2/config.py` | Đường dẫn (đổi được bằng biến `WAN2_*`), cổng ComfyUI, thông số video ra |
| `wan2/installer.py`, `install/setup_wan2.sh`, `install/download_wan2_models.sh` | Tự cài, chuyển layout cũ (§8) |
| `backend/engines.py` | `/api/engines/wan2*` |
| `backend/jobs.py` | `POST /api/jobs/animate`, `GET /api/jobs/{id}/ref-image` |
| `akali_bridge.py` | Nhánh job akali `engine = "wan2"` (xem `doc_api/AKALI_WAN2.md`) |

---

## 2. Bố trí dưới thư mục cài (`~/.local/share/byscom-render`, viết `$I`)

```
$I/engines/Wan2/ComfyUI/          ComfyUI @1332fab (0.44.0), pin trong install/wan2-source.json, không vá
$I/engines/Wan2/.venv/            CPython 3.11.15, torch 2.14.1+cu130, sageattention, rtmlib, onnxruntime-gpu…
                                  (install/wan2-comfy-requirements.lock) — dùng cho server và ComfyUI
$I/engines/Wan2/.venv-edit/       FireRed: torch 2.8 cu128, diffusers (install/wan2-edit-requirements.lock)
$I/checkpoints/wan2/
   wan-animate-2/{diffusion_models,text_encoders,clip_vision,vae}/   4 file, ~25 GB
   firered-image-edit/            FireRed-Image-Edit-1.1 Q5_K_M GGUF (~14 GB)
   qwen-image-edit/               text encoder + VAE dùng chung cho FireRed (~16 GB)
   faceswap/                      inswapper_128.onnx (giấy phép InsightFace: phi thương mại, đã chọn có chủ ý)
   rvm/  dwpose/  lama/           RVM resnet50, DWPose, big-lama.pt
$I/wan2_cache/plates/             nền sạch đã lưu: <key>.png, <key>_source.jpg, <key>.json
$I/wan2_cache/comfy/{input,output}/job_<id>/   thư mục làm việc của từng job, xoá trong finally
$I/wan2_cache/comfy/extra_model_paths.yaml     server ghi lại mỗi lần khởi động ComfyUI
$I/wan2_cache/compile/            cache Triton/Inductor
$I/logs/wan2_server.log, logs/wan2_comfy.log, logs/wan2-setup.log
```

Tổng model ~58 GB. `engines/` và `checkpoints/` không đi theo `.deb`; máy tự cài sau khi cập nhật (§8).

---

## 3. Luồng một job

1. **Nạp:** ComfyUI chưa chạy thì khởi động (~20–30 s; trọng số nạp lười ở prompt đầu); nạp RVM và DWPose.
2. **Nền sạch** (chỉ khi `keep_background`):
   - có ảnh `background` tải lên → fit 720×1280, dùng luôn;
   - `auto_background` và đã cài FireRed → dùng nền đã lưu nếu có; chưa có thì **tắt ComfyUI** (FireRed cần ~19 GB),
     vẽ bằng FireRed (~8.5 phút), lưu lại; ComfyUI được bật lại trước bước render;
   - còn lại, hoặc FireRed lỗi → LaMa xoá người khỏi ảnh.
3. **Căn khung** (`pose`): video mẫu lấy mẫu lại 30 fps; khung chuyển động của người trong video và khung người trong
   ảnh qua RVM; căn mặt video → ảnh bằng điểm mắt DWPose (frame 0, 5, …, 25), không thấy mắt thì theo tỉ lệ khung
   người; tính vùng crop quanh người (bội 16). Ảnh gốc đưa cho model được **tô cẳng tay / bàn tay dang ra ngoài thân
   bằng nền sạch** (`crop.hide_arms`), để model không vẽ thêm "tay ma" ở chỗ tay cũ. Ghi ảnh gốc đã crop và video mẫu đã
   crop theo từng đoạn.
4. **Render:** từng đoạn 81 frame; mỗi đoạn sau nhận frame cuối của đoạn trước làm `continue_motion` (thêm 80 frame
   mới). `noise_seed = seed + số đoạn`, 6 bước, sampler `lcm`, `WanAnimate2Cache` int4. Xong thì `/free` để nhả VRAM.
5. **Ghép:** từng frame nhân vật được dán lên nền sạch ở 720×1280 bằng RVM; những gì đứng trước người (bàn, sản phẩm) và
   phần dưới mép bàn lấy từ ảnh gốc. Ngoài vùng crop chỉ có nền, nên cảnh giữ y như ảnh.
6. **Face lock** (`render_job`, nếu `face_lock`): dò mặt từng frame (buffalo_l), làm mượt điểm mốc, ghép nhận dạng ảnh gốc
   bằng inswapper_128, khớp màu, làm nét GFPGAN. Lỗi ở bước này (thiếu model, ảnh không thấy mặt) **không** làm hỏng job:
   giữ video chưa ghép mặt.

GPU dùng lần lượt, không chồng nhau: FireRed (ComfyUI đã tắt) → RVM/DWPose → ComfyUI (~16 GB) → `/free` → ghép → face
lock.

---

## 4. Server, ComfyUI và khoá GPU

| Việc | Cách làm |
|---|---|
| Bật | **Lazy:** job wan2 đầu tiên mới spawn `engines/Wan2/.venv/bin/python wan2/render_server.py` (flock `.wan2_start.lock`, socket `.wan2.sock`, log `logs/wan2_server.log`). Server khởi động ComfyUI và nạp model nhỏ **trước** khi mở socket, nên đã trả lời `status` là render được. Chờ tối đa `WAN2_START_TIMEOUT` (600 s). |
| Giới hạn RAM | Có systemd user thì chạy trong scope `MemoryMax=26G` (`WAN2_MEMORY_MAX`), `OOMPolicy=continue`: OOM chỉ giết server, không giết desktop hay queue worker. |
| Giữ | Thường trú giữa các job, không có hẹn giờ tự tắt. ComfyUI giữ trọng số giữa các job. |
| Tắt | (a) Job **MuseTalk/LatentSync** gọi `wan2_adapter.ensure_stopped()`: chờ render wan2 đang chạy xong (khoá `.wan2_active.lock`), tắt cả nhóm tiến trình (server + ComfyUI + FireRed), rồi nhả khoá ngay. (b) `POST /api/engines/wan2/server/stop` (409 nếu đang render). (c) Lỗi CUDA / ComfyUI chết: adapter tắt server, job kế tiếp bật lại. Model không bao giờ bị xoá. |
| Khoá | `render_job` giữ `gpu_lock()` (`.gpu.lock`) và tạm tắt server MuseTalk trong suốt job wan2; mỗi render giữ `.wan2_active.lock` ở chế độ shared. Server chỉ chạy một render một lúc (`RENDER_LOCK`); job đến khi server còn bận (job vừa huỷ đang dừng) sẽ chờ tối đa 10 phút. |
| ComfyUI | Cổng **8189** (không phải 8188, để không đụng ComfyUI riêng của người dùng), chỉ nghe 127.0.0.1, `--use-sage-attention`; model qua `extra_model_paths.yaml`; input/output đặt trong `wan2_cache/comfy`. |

Protocol socket (một dòng JSON mỗi message):

```jsonc
→ {"op":"render","job_id":4100,"image":"...","video":"...","out":"work/4100/out.mp4","preset":"natural",
   "seed":42,"keep_background":true,"auto_background":true,"background":null,"table_line":null,"sharp_hands":true}
→ {"op":"cancel"}                         (hoặc chỉ cần đóng kết nối)
→ {"op":"status"}  ← {"ok":true,"loaded":true,"busy":false,"job_id":null,"vram_mb":..,"gpu_free_mb":..,"gpu_total_mb":..}
← {"event":"progress","stage":"load|plate|pose|render","progress":0.42,"message":"..."}
← {"event":"done","frames":901}
← {"event":"error","message":"...","retryable":false,"cancelled":?,"cuda":?,"busy":?}
```

---

## 5. Tiến độ, huỷ và lỗi

| Giai đoạn | `jobs.progress` (0..1) |
|---|---|
| `load`: khởi động ComfyUI, nạp RVM/DWPose, bật lại ComfyUI sau FireRed | 0.01 |
| `plate`: FireRed / nền đã lưu / LaMa | 0.03 |
| `pose`: 30 fps, khung người, crop | 0.05 |
| `render`: các bước sampling của mọi đoạn (đến 90% của giai đoạn), rồi ghép | 0.05 → 0.90 |
| face lock | 0.90 → 0.96 |
| (akali) render xong, đang đẩy Drive | 0.97 |

Tiến độ không bao giờ lùi. Adapter in log ít nhất 30 s/lần nên watchdog "stall" của `queue_worker` không kích hoạt
trong các đoạn dài.

**Huỷ:** người dùng huỷ → `queue_worker` giết `render_job` → socket đóng → server dừng giữa các frame/đoạn và gửi
`/interrupt` cho ComfyUI (xoá prompt khỏi hàng đợi). FireRed đang vẽ cũng bị dừng. Thường dừng trong vài giây.

**Lỗi:**
- Lỗi đầu vào — không tìm thấy người trong ảnh hoặc video mẫu, video không đọc được, preset lạ, ComfyUI từ chối
  prompt/input (`ComfyGraphError`) — `render_job` thoát mã 3 (`[render_job] REJECTED: …`), `queue_worker` đánh dấu
  failed ngay, **không retry**; akali nhận `retryable: false`.
- Hết VRAM, lỗi CUDA, ComfyUI hoặc server chết — adapter tắt server, `queue_worker` thử lại (tối đa `MAX_RETRIES` = 2).

---

## 6. Tham số

| Tham số | Mặc định | Tác dụng |
|---|---|---|
| `preset` | `natural` | Cả 4 khoá `fast` / `balanced` / `natural` / `natural_light` (`db.WAN2_PRESETS`) vẫn hợp lệ và **đều chạy 6 bước** (`wan2/graph.PRESET_STEPS`, chỗ duy nhất cần sửa nếu sau này đo thêm). `/api/engines/wan2` chỉ liệt kê `natural`, nên UI ẩn ô chọn. Giá trị khác bị từ chối. |
| `seed` | 42 | `noise_seed = seed + số đoạn`. Không ảnh hưởng FireRed (nền đã lưu không phụ thuộc seed). |
| `keep_background` | true | `true`: crop quanh người + nền sạch + ghép. `false`: model vẽ cả khung 576×1024 (nền tự vẽ) rồi phóng Lanczos lên 720×1280, không ghép. |
| `auto_background` | true | `true`: FireRed (có lưu), chưa cài FireRed hoặc FireRed lỗi thì LaMa. `false`: LaMa. |
| `background` | — | Ảnh nền sạch tải lên (akali: `background.*`): fit 720×1280, dùng thẳng, bỏ qua FireRed. UI máy này không có ô tải lên. |
| `table_line` | tự động | Tỉ lệ 0..1 chiều cao khung (UI/akali gửi % 1–99). Phần dưới vạch giữ y như ảnh gốc suốt video; tay đưa xuống dưới vạch bị bàn che. UI mở modal đặt vạch (khung 640×1152, `object-cover`) ngay khi chọn ảnh. |
| `face_lock` | true | Ghép lại nhận dạng khuôn mặt của ảnh gốc (~0.25 s/frame). |
| `sharp_hands` | true | Vẫn nhận, lưu và ghi log, **không còn tác dụng**. UI không hiện ô này. |

Lưu trong bảng `jobs`: `ref_image_path`, `background_path`, `wan2_preset`, `keep_background`, `auto_background`,
`table_line`, `sharp_hands`, `face_lock`, `progress`. DB cũ có cột `fun5b_preset` / `engine = 'fun5b'` được
`core/database.py` tự đổi sang `wan2_preset` / `wan2` khi khởi động.

---

## 7. API

| Method | Path | Mục đích |
|---|---|---|
| GET | `/api/engines/wan2` | `available`, `reason`, `missing`, `plate_available`, `presets`, `defaults`, `install` (trạng thái cài) |
| POST | `/api/engines/wan2/install` | Chạy lại cài đặt nền (409 nếu đã đủ, 422 nếu máy không đạt `preflight`) |
| GET | `/api/engines/wan2/server` | `running`, `loaded`, `busy`, `job_id`, `vram_mb`… |
| POST | `/api/engines/wan2/server/stop` | Tắt server + ComfyUI (409 nếu đang render) |
| GET / DELETE | `/api/engines/wan2/plates`, `/plates/{id}`, `/plates/{id}/image?kind=plate\|source` | Quản lý nền sạch đã lưu |
| POST | `/api/engines/wan2/plates/lookup` | Ảnh này đã có nền sạch chưa (UI báo "ảnh mới: ~8–9 phút") |
| POST | `/api/jobs/animate` | Tạo job từ UI (multipart: `image`, `video`, `background?`, tên, các tham số §6) |
| GET | `/api/jobs/{id}/ref-image` | Ảnh nhân vật làm thumbnail trong hàng đợi |

UI: trang "Chuyển động nhân vật" (`/animate`, tab Tạo và Nền đã lưu). Khi engine chưa cài thì hiện thẻ tiến độ cài
(`InstallCard`) thay cho form. Hàng đợi hiện thanh tiến độ và thumbnail.

---

## 8. Cài đặt và chuyển layout cũ

- **Tự cài:** mỗi lần backend khởi động, `backend/workers.start_all()` gọi `wan2_setup.auto_start()`:
  1. `migrate_layout()` chuyển bản cài cũ (thời Fun-5B): **chuyển** FireRed, Qwen-Image-Edit, face swap, RVM, DWPose, LaMa
     và nền sạch đã lưu sang layout mới; **xoá** model video cũ, venv cũ, VideoX-Fun, cache cũ và các file khoá/socket cũ.
     Chỉ xoá khi mọi thứ cần chuyển đã chuyển xong; chạy lại nhiều lần vẫn an toàn.
  2. Thiếu engine và máy chạy được → chạy `install/setup_wan2.sh` ở chế độ nền (tách khỏi app; dở dang thì lần sau chạy
     tiếp). Có file `.wan2-no-auto-install` thì không tự cài.
- **Bỏ qua** (ghi lý do cho UI, không tải gì): không có GPU NVIDIA hoặc GPU < 20 GB VRAM (vd 3080 Ti 12 GB).
- **Lỗi sửa được rồi thử lại** (nút "Cài lại"): **driver NVIDIA < 580** (torch cu130 cần CUDA 13), thiếu `git/curl/tar/gcc…`,
  thiếu dung lượng, mất mạng.
- **7 bước của `setup_wan2.sh`:** (1) `wan2/installer.py preflight`; (2) `uv` + Python 3.11.15; (3) clone ComfyUI theo pin
  trong `install/wan2-source.json` rồi `wan2/installer.py migrate`; (4) `engines/Wan2/.venv` từ
  `install/wan2-comfy-requirements.lock` (index cu130); (5) `.venv-edit` từ `install/wan2-edit-requirements.lock`
  (cu128); (6) `install/download_wan2_models.sh` (~58 GB, pin commit Hugging Face, kiểm md5/sha256, tự thử lại);
  (7) `wan2/installer.py verify` + kiểm tra CUDA trong venv.
- Venv và checkout dựng dưới tên `*.partial`, đủ rồi mới đổi tên. Engine coi là sẵn sàng khi
  `wan2_adapter.missing_files()` rỗng; `wan2_setup.installed()` đòi thêm FireRed và `inswapper_128.onnx`.
- Máy đang cài thì `akali_bridge` **không** khai báo `wan2` khi claim; cài xong là tự khai báo ở lần claim kế tiếp.
- Máy cũ chuyển sang: giải phóng ~31 GB (model Fun-5B), tải ~25 GB Wan-Animate-2 và dựng ~10 GB venv.
- Máy fleet chỉ nhận bản mới qua `.deb` **số phiên bản mới**, build trong container ubuntu:22.04 (chỉ build khi được yêu cầu).

---

## 9. Rủi ro và điểm còn thiếu

1. **Driver < 580** trên máy Ubuntu 22.04 của fleet: engine không chạy và không khai báo `wan2` cho tới khi nâng driver
   (cần sudo và khởi động lại).
2. **Tay ma:** ảnh gốc có tay dang ra ngoài thân được xử lý bằng `hide_arms`; nhưng ảnh có **tay khoanh / để trước thân**
   không được tô (tô vào thì model vẽ mảng nền đè lên tay), nên vẫn có thể thấy **một cẳng tay mờ** ở chỗ tay cũ.
3. **Chuỗi dài:** nhân vật có thể lệch dần khỏi ảnh gốc sau nhiều đoạn; UI cảnh báo video mẫu > 90 s.
4. **Job dài chiếm GPU:** job MuseTalk/LatentSync phía sau phải chờ; mỗi lần đổi qua lại giữa engine mất thêm ~1–2 phút
   khởi động ComfyUI.
5. **RAM:** ComfyUI giữ ~10 GB RAM; server giới hạn 26 GB qua systemd scope.
6. **VRAM:** ghép và face lock chạy khi ComfyUI vẫn sống (đã `/free`); mới kiểm chứng trên card 24 GB, card 20 GB chưa thử.
7. **Một cấu hình duy nhất** đã kiểm chứng (6 bước); `preset` và `sharp_hands` chỉ còn để tương thích.
8. **Ghim phiên bản:** không cập nhật ComfyUI khi chưa kiểm tra lại graph (tên node, `video_frame_offset`) trong
   `wan2/graph.py`.
9. Face lock dùng inswapper_128 (giấy phép phi thương mại của InsightFace).
