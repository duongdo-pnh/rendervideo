# Xây lại cách chọn điểm cắt khi ghép clip: trạng thái để làm tiếp

**Tạm dừng ngày 22/12/2026** trên nhánh `feat/veo-seam-rebuild`. Nhánh này tách từ `0df3305` của `feat/veo-anh-goc`.

## Đang ở đâu

| Bước | Nội dung | Trạng thái |
|---|---|---|
| 0 | Bộ đo cố định (`tools/seam_bench.py`, `tests/veo_bench/`) | Xong, `f6aeca1` |
| 1 | `veo_source/seam_metrics.py`, bộ chỉ số dùng chung | Xong, `3a563d3` |
| 2 | Plan/Seam/Cut + `frame_map`, `render_plan` mã hoá một lần (null plan) | Xong, `a5e400a` |
| 3 | Chuyển kết cấu hình ở mọi mối nối, giữ độ nét, K tự chọn (`joins.render_seam`) | **Dở dang**, commit WIP, chưa qua kiểm tra |
| 4 | Làm đều nhịp chỉ bỏ khung, có chặn bước nhảy (`retime.py`) | Chưa làm |
| 5 | Mối nối tự do: so tư thế, cầu ≤ 3 khung, báo không nối được | Chưa làm |
| 6 | Nối `assemble_job` vào một đường duy nhất, xoá code cũ, bỏ công tắc UI | Chưa làm |
| 7 | AGY chỉ phủ quyết (có cache), xoá phần AGY xếp hạng | Chưa làm |
| 8 | Ảnh neo ở điểm đổi động tác (G1), có công tắc, mặc định bật | Chưa làm |
| — | Mặc định UI về Nối tiếp, chuẩn bị job thử khoảng 85 credit | Chưa làm |

Thiết kế đầy đủ (phần 2–4 là đặc tả) nằm ở [thiet-ke.md](thiet-ke.md). Mỗi bước có điều kiện đạt ở phần 3 của tài liệu đó. Bước sau chỉ bắt đầu khi bước trước đạt.

## Quyết định của người dùng (22/12)

- Neo ở điểm đổi động tác (G1): **bật**, có công tắc.
- **Giữ `lite_only`**, không chèn Omni để làm mới mặt (G3). Mối nối Lite bắt đầu lại từ ảnh gốc được xử lý như mối nối tự do và bị gắn cờ khi không nối được.
- Mặc định UI về **Nối tiếp**, cho tới khi chạy thử loop đạt benchmark.
- **Job thử trả phí:** chỉ chuẩn bị cài đặt và script đo, người dùng tự bấm. Không tự gọi Flow.
- K=2 output mỗi lượt (G2): tắt mặc định.

## Số liệu gốc để so

Trên `source.mp4` của jobs 37–45 (25 mối nối), có **14/25 mối nối lỗi rõ**:

| Loại lỗi | Số mối nối |
|---|---|
| Nhảy hình | 10 |
| Độ nét đổi | 10 |
| Khựng | 7 |
| Đứng hình | 5 |
| Đảo chiều | 3–4 |

**Mục tiêu sau phần ghép:** tối đa 6/25 lỗi rõ, nhảy hình tối đa 3, độ nét tối đa 4, khựng tối đa 2, đứng hình tối đa 2. Khung tổng hợp không quá 2%. Chạy hai lần phải cho kết quả giống hệt từng byte.

## Dữ liệu thử nghiệm (`research/`)

- `research/understand/reports/`: bản đồ hệ thống cũ đã được đối chiếu lại với code. Đọc `critique.md` trước.
- `research/understand/baseline/`: script đo baseline, `seams.csv`, `random.csv`, `summary.json`, `job_<id>.json`.
- `research/design/<hướng>/`: script và kết quả đo của bốn hướng thiết kế.
- `research/design/out/`: từng thiết kế và điểm của các giám khảo.

Không có trong repo vì quá nặng hoặc tạo lại được: thumbnail `.npz`/`.npy`, video bench, bản sao DB. Một số script trong `research/` vẫn ghi đường dẫn scratchpad cũ (`/tmp/claude-1000/...`). Khi chạy lại, sửa đường dẫn vào/ra cho đúng.

## Cách làm tiếp

1. Mở worktree `/home/render-3090-tk/code/rendervideo-seam`, hoặc tạo lại bằng `git worktree add <dir> feat/veo-seam-rebuild`. Tạo symlink `venv`, `checkpoints` và `uploads` (uploads trỏ tới `rendervideo/uploads` và chỉ được đọc), rồi tạo file `.wan2-no-auto-install`.
2. Xem lại commit WIP bước 3 (`git show HEAD~1`). Chạy kiểm tra của bước 3 theo phần 3 của thiết kế:
   - tập D: jump_whole ≤ 1,7 trên ít nhất 5/6 mối nối;
   - pop ≤ 0,10;
   - sharp_dip ≥ 0,95;
   - không ghost.
3. Mọi lần chạy nặng đều bọc trong `systemd-run --user --scope -q -p MemoryMax=8G -p MemorySwapMax=0 ...`. Chạy từng cái một, chỉ dùng CPU. Video bench xuất ra ngoài repo, không ghi vào `uploads/`.
