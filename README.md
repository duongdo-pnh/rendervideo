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

## Sơ đồ repo

**Tiến trình chạy chính.** Các file này phải nằm ở thư mục gốc, không dời đi, không đổi tên. Updater của các bản đã cài kiểm tra đúng các tên này, rồi chạy lại chúng theo đường dẫn. Nếu dời, máy render sẽ không tự cập nhật được nữa.

| File | Vai trò |
|---|---|
| `backend/run.py` | Điểm vào của app (`python -m backend.run`): API, UI, tự bật các tiến trình nền |
| `queue_worker.py` | Worker render 24/7: lấy job, render, đẩy Drive, backup DB, tự dọn file cũ |
| `tts_worker.py` | Tạo giọng TTS cho các dòng Excel, có giới hạn tốc độ và retry |
| `veo_worker.py` | Tạo source Veo trên Google Flow |
| `akali_bridge.py` | Nhận job từ hàng đợi akali và báo kết quả |
| `app_updater.py` | Tự cập nhật từ thư mục Google Drive |
| `render_job.py` | Render một job trong một tiến trình riêng (worker gọi) |

**Thư mục.**

| Thư mục | Nội dung |
|---|---|
| `backend/` | API FastAPI, mỗi file một nhóm endpoint (jobs, excel, veo, engines, tbdub…) |
| `frontend/` | Giao diện React + TypeScript (Vite); bản build `frontend/dist` được backend phục vụ |
| `desktop/` | App desktop Tauri và script đóng gói `.deb` (`desktop/scripts/bundle-source.sh`) |
| `install/` | Bộ cài môi trường, tải model, cài engine TBDub và Wan2 |
| `latentsync/`, `configs/`, `scripts/inference.py` | Mã LatentSync |
| `musetalk_streaming/` | Phần livestream realtime của MuseTalk |
| `tbdub_engine/` | Bản vá tăng tốc TBDub đi kèm app |
| `wan2/` | Engine Wan2: crop, matting, nền sạch, DWPose, graph ComfyUI |
| `veo_source/` | Tạo và ghép clip Veo: Flow, chọn khung nối, ghép, kiểm tra mối nối |
| `tests/` | Unit test (`python -m unittest`) |
| `docs/` | Ghi chép thiết kế (Veo, Wan2, Drive, MuseTalk streaming…) |
| `doc_api/` | Tài liệu API cho akali và dashboard |
| `eval/` | Script đánh giá chất lượng lip-sync của LatentSync |
| `systemd/` | Unit systemd cho chạy dạng service (không qua app desktop) |
| `assets/` | Video và audio mẫu |

**Module dùng chung ở gốc.**

| Nhóm | File |
|---|---|
| Hàng đợi, job | `database.py` (SQLite `jobs.db`), `job_files.py`, `job_naming.py`, `render_limits.py`, `rendered_videos.py` |
| Excel, TTS | `excel_import.py`, `tts_db.py`, `tts_config.py`, `tts_voice.py`, `tts_errors.py`, `template.xlsx` |
| Engine | `musetalk_adapter.py`, `musetalk_render_server.py`, `musetalk_stream_api.py`, `tbdub_adapter.py`, `tbdub_setup.py`, `wan2_adapter.py`, `wan2_render_server.py`, `wan2_setup.py` |
| LatentSync hậu kỳ | `extend_video.py`, `color_correct_mouth.py`, `restore_mouth_gfpgan.py`, `postprocess_mouth.py` |
| Avatar cache | `avatar_cache.py` (cache MuseTalk), `avatar_cache_lib.py`, `precompute_avatar.py`, `render_with_cache.py`, `batch_render.py`, `merge_clips.py` |
| Hệ thống | `gpu_info.py`, `env_path.py`, `google_drive_upload.py`, `dashboard_reporter.py` |
| Giao diện Gradio cũ | `web_ui.py`, `stream_ui.py`, `gradio_app.py`. Backend mới vẫn dùng lại một số hàm trong đó |

**Tạo lúc chạy, không đưa vào git.** `venv/`, `checkpoints/`, `engines/`, `jobs.db*`, `uploads/`, `work/`, `logs/`, `backups/`, `wan2_cache/`, `.env`, các file khoá `.*.lock`.

## Lưu ý

- `google_drive_upload.py` trên máy build có Client ID và secret Google Drive thật. Không commit hai giá trị này. Commit bằng cách `git add` từng file.
- Mã nguồn đóng vào `.deb` lấy từ cây làm việc hiện tại (file đã track và file chưa bị ignore), không phải từ commit.
- Hướng dẫn kết nối Google Drive: [docs/GOOGLE_DRIVE_SETUP.md](docs/GOOGLE_DRIVE_SETUP.md).
- Giấy phép: [LICENSE](LICENSE).
