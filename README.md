# Byscom Render

Máy render của team, chạy 24/7. Nhận job từ giao diện desktop, từ file Excel và từ hàng đợi akali, rồi render bằng các engine:

| Engine | Làm gì |
|---|---|
| LatentSync | Lip-sync video theo giọng (engine gốc của repo) |
| MuseTalk | Lip-sync nhanh, render server thường trú, có livestream |
| TBDub | Lip-sync model student của TaoLiveAIGC |
| Wan2 | Diễn hoạt nhân vật: ảnh tham chiếu + video chuyển động (ComfyUI) |
| Veo | Tạo video source người mẫu trên Google Flow rồi ghép nối |

Bản phát hành là gói `.deb` của app desktop (Tauri). App bung mã nguồn ra `~/.local/share/byscom-render` và chạy `python -m backend.run` ở đó.

## Chạy khi phát triển

```bash
bash install/setup.sh                  # cài môi trường và model (một lần), xem install/README.md
venv/bin/python -m backend.run         # backend FastAPI, cổng 8000 (đổi bằng BACKEND_PORT)
cd frontend && npm run dev             # giao diện React (Vite)
venv/bin/python -m unittest tests.test_wan2   # chạy test theo module
```

Nếu chạy bản dev trên máy đang có app thật, phải đặt `BACKEND_PORT` khác 8000 và dùng `jobs.db` riêng.

Chạy một module trong package bằng `-m` từ gốc repo, ví dụ `venv/bin/python -m latentsync_tools.precompute_avatar …`. Gọi theo đường dẫn (`python core/render_job.py …`) cũng chạy được.

## Cấu trúc

```
queue_worker.py   tts_worker.py   veo_worker.py   akali_bridge.py   app_updater.py
backend/            API FastAPI (python -m backend.run là điểm vào của app)
frontend/           giao diện React + TypeScript
desktop/            app desktop Tauri, đóng gói .deb
core/               hàng đợi render và hạ tầng dùng chung
tts/                Excel -> TTS -> hàng đợi render
veo_source/         tạo và ghép source Veo
wan2/               engine Wan2 (diễn hoạt nhân vật)
musetalk_engine/    engine MuseTalk (render server, livestream)
tbdub_engine/       engine TBDub
latentsync/         mã model LatentSync          ┐
configs/  scripts/  cấu hình và inference        ├ engine LatentSync
latentsync_tools/   hậu kỳ và avatar cache       ┘
gradio_ui/          giao diện Gradio cũ
install/            bộ cài môi trường, model, engine
tests/  docs/  doc_api/  eval/  systemd/  assets/
```

### Ở gốc: 5 tiến trình chạy chính

Các file này phải nằm ở gốc, không dời đi, không đổi tên. Updater của các bản đã cài kiểm tra đúng các tên này, rồi chạy lại chúng theo đường dẫn. Nếu dời, máy render sẽ không tự cập nhật được nữa. Tương tự với `backend/app.py`, `backend/run.py` và `requirements.txt`.

| File | Vai trò |
|---|---|
| `queue_worker.py` | Worker render 24/7: lấy job, render, đẩy Drive, backup DB, tự dọn file cũ |
| `tts_worker.py` | Tạo giọng TTS cho các dòng Excel, có giới hạn tốc độ và retry |
| `veo_worker.py` | Tạo source Veo trên Google Flow |
| `akali_bridge.py` | Nhận job từ hàng đợi akali và báo kết quả |
| `app_updater.py` | Tự cập nhật từ thư mục Google Drive; dọn file cũ còn sót ở gốc sau khi cập nhật |

### Package

| Package | File |
|---|---|
| `core/` | `database.py` (SQLite `jobs.db`), `job_files.py` (file upload), `job_naming.py`, `render_limits.py` (giới hạn thời gian render), `rendered_videos.py`, `render_job.py` (render một job trong tiến trình riêng), `gpu_info.py`, `env_path.py` (chỗ để `.env`), `google_drive_upload.py`, `dashboard_reporter.py` |
| `tts/` | `excel_import.py`, `db.py` (hàng đợi `tts_jobs`), `config.py` (nhà cung cấp TTS trong `.env`), `voice.py` + `voice_config.json`, `errors.py` |
| `musetalk_engine/` | `adapter.py` (hàng đợi ↔ server), `render_server.py` (chạy trong venv MuseTalk), `stream_api.py` + `streaming/` + `stream_ui.py` (livestream), `avatar_cache.py` |
| `tbdub_engine/` | `adapter.py`, `installer.py` (tự cài engine); `tbdub_fast.py`, `tbdub_mp_worker.py` chạy trong venv TBDub |
| `wan2/` | `adapter.py`, `installer.py`, `plate_key.py` chạy ở venv chính; `render_server.py` và phần còn lại chạy trong venv Wan2 |
| `latentsync_tools/` | Hậu kỳ: `extend_video.py`, `color_correct_mouth.py`, `restore_mouth_gfpgan.py`, `postprocess_mouth.py`. Avatar cache chạy tay: `precompute_avatar.py` → `render_with_cache.py` / `batch_render.py` → `merge_clips.py` |
| `gradio_ui/` | `web_ui.py` (giao diện Gradio cũ, unit `systemd/latentsync-web.service`), `gradio_app.py` (demo LatentSync) |
| `backend/` | Mỗi file một nhóm endpoint: `jobs`, `excel`, `veo`, `engines`, `tbdub`, `livestream`, `drive`, `update`… |

**Tạo lúc chạy, không đưa vào git.** `venv/`, `checkpoints/`, `engines/`, `jobs.db*`, `uploads/`, `work/`, `logs/`, `backups/`, `wan2_cache/`, `.env`, các file khoá `.*.lock`.

## Lưu ý

- Đường dẫn dữ liệu (`jobs.db`, `uploads/`, `.env`…) luôn tính từ gốc repo. File nằm trong package dùng `Path(__file__).resolve().parents[1]`.
- `core/google_drive_upload.py` trên máy build có Client ID và secret Google Drive thật. Không commit hai giá trị này. Commit bằng cách `git add` từng file.
- Mã nguồn đóng vào `.deb` lấy từ cây làm việc hiện tại (file đã track và file chưa bị ignore), không phải từ commit.
- Hướng dẫn kết nối Google Drive: [docs/GOOGLE_DRIVE_SETUP.md](docs/GOOGLE_DRIVE_SETUP.md).
- Giấy phép: [LICENSE](LICENSE).
