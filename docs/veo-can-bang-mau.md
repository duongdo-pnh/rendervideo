# Cân bằng màu khi ghép: mọi đoạn theo clip màu đậm nhất

> Trạng thái: **đề xuất, chưa làm**. Chỉ đụng tới bước ghép (CPU). Không đổi cách tạo clip trên Flow, không tốn thêm
> tín dụng, áp được cho cả job cũ bằng nút "Ghép lại".

## 1. Mục tiêu

Source ghép từ nhiều clip Veo hiện bị lệch màu giữa các đoạn: đoạn này đậm, đoạn kia nhạt, nhìn như ánh sáng thay đổi
liên tục. Mục tiêu:

- Chọn ra clip có màu **đậm nhất** (tươi, rõ nhất) làm **màu chuẩn**.
- Chỉnh mọi đoạn khác về đúng màu đó, để cả video đồng đều.
- Chỗ nối giữa các đoạn không được nhảy màu.

## 2. Hiện trạng

**Cách đang làm:**
- Lúc tạo clip: ảnh nối gửi cho clip sau được kéo màu về **ảnh gốc** (`prepare_next`).
- Lúc ghép: mỗi clip được kéo dần từ màu khung đầu tới màu ảnh gốc ở khung cắt (`_ramps`, `_start_ramp`,
  `render._frames`).
- Màu được đo trên **cả khung** (`color_transfer`), trong đó nền xanh chiếm hơn nửa diện tích.

**Số đo job 17** (C = độ đậm màu trong không gian LAB; L = độ sáng):

| Nguồn | C người | C nền xanh | L người |
|---|---|---|---|
| Ảnh gốc | 15,6 | 81,0 | 33,3 |
| Clip Lite (1, 3, 5, 6, 8, 9, 11, 12, 13): đầu → cuối | 16,3 → 18,9 | 79,5 → 82,8 | 29,7 → 33,8 |
| Clip Omni (4, 7, 10) | 14,5 – 15,5 | 75,3 – 77,4 | 30,2 – 31,1 |
| source.mp4, đo mỗi 10 giây | 15,4 – 17,5 | 78,5 – 81,5 | 29,6 – 32,5 |

**Rút ra:**
- **Clip Omni nhạt rõ rệt**, nhất là nền (thấp hơn Lite 5–7 điểm). Đây là chỗ mắt thấy "đoạn này bị bạc màu".
- **Clip Lite đậm dần trong từng clip** (+1 đến +1,4 điểm C người mỗi clip). Kéo màu về ảnh gốc ở cuối clip thì
  video đậm lên rồi nhạt đi theo nhịp 8 giây.
- Ảnh gốc thuộc loại **nhạt** so với các clip. Kéo tất cả về ảnh gốc làm video nhạt hơn mức Veo tạo được.

## 3. Giải pháp

### 3.1 Tách hai việc: tạo clip giữ theo ảnh gốc, ghép mới theo màu chuẩn

**Phía tạo clip giữ nguyên:** ảnh nối gửi cho Veo vẫn kéo màu về ảnh gốc. Nếu gửi ảnh đậm hơn, Veo sẽ đẩy màu thêm ở
mỗi clip (đã thấy +1 điểm mỗi clip), và sau vài clip màu bị cháy. Ảnh gốc là mốc ổn định nhất để chặn trôi màu.

**Bước ghép mới đổi:** đổi mốc kéo màu từ "ảnh gốc" sang "màu chuẩn". Đây chỉ là bước chỉnh màu cuối cùng, không ảnh
hưởng tới clip nào được tạo.

### 3.2 Đo độ đậm từng clip

Với mỗi clip được dùng, lấy 1 khung mỗi 12 khung trong đoạn giữ lại (`keep_frames`), khoảng 16 khung mỗi clip. Đo trên
từng khung:

- **Mặt nạ người**: điểm ảnh *không* phải nền xanh. Dùng ngưỡng HSV như `clean_green`, hoặc tốt hơn là mặt nạ
  MediaPipe Selfie Segmentation (đã có MediaPipe).
- **C người**: trung bình `sqrt(a² + b²)` (a, b của LAB, lấy 128 làm gốc) trên vùng người.
- **C nền**: như trên, trên vùng nền xanh.
- **L và độ tương phản** của vùng người.

Độ đậm của clip = **trung vị** các khung, để một khung lỗi không kéo lệch kết quả.

### 3.3 Chọn màu chuẩn

1. **Clip chuẩn** = clip có điểm đậm cao nhất. Điểm = `C người`, cộng thêm một phần nhỏ `C nền` (đề xuất trọng số
   0,2) để clip nền bạc không được chọn.
2. **Khung chuẩn** = khung có điểm gần trung vị nhất trong clip đó. Đây là "ảnh màu chuẩn" (lưu `color_ref.png` trong
   thư mục job, có thể xem trên giao diện).
3. **Chặn quá đậm:** nếu clip chuẩn đậm hơn ảnh gốc quá 30% (Veo đôi khi làm cháy màu), lấy clip đậm kế tiếp. Nếu
   không clip nào đạt, giới hạn màu chuẩn ở mức ảnh gốc × 1,3.

Với job 17, màu chuẩn rơi vào khoảng C người ≈ 18, C nền ≈ 82: đậm hơn ảnh gốc khoảng 15%, nằm trong giới hạn.

### 3.4 Phép chỉnh màu cho từng khung

Thay `color_transfer` (khớp trung bình và độ lệch từng kênh LAB trên cả khung) bằng phép chỉnh đo trên **vùng người**:

- **Độ đậm:** nhân (a, b) với `k = C_chuẩn / C_khung`. Màu chỉ đậm hoặc nhạt đi, **không đổi tông** (da không ngả
  sang màu khác). Giới hạn k trong 0,85 – 1,30.
- **Ám màu:** dịch trung bình (a, b) của vùng người về trung bình của khung chuẩn, tối đa 6 điểm. Cách này sửa được
  việc Omni vẽ lại khung đầu ngả đỏ.
- **Độ sáng và tương phản:** khớp trung bình và độ lệch L vùng người, trong giới hạn hẹp (gain 0,9 – 1,1, dịch tối đa
  5) để không làm đổi khối mặt.
- **Nền xanh:** áp cùng phép chỉnh với cả khung, không tách vùng, để không có viền quanh người. Nếu sau khi áp, C nền
  vẫn lệch chuẩn quá 4 điểm, thêm một hệ số k riêng cho nền, làm mềm mép bằng mặt nạ mờ 15 px. Phần này chỉ làm khi
  thử thật thấy cần.

### 3.5 Áp dần trong clip, không nhảy ở chỗ nối

Dùng lại cơ chế đang có trong `render._frames`: mỗi clip có tham số màu ở khung đầu và ở khung cắt, ở giữa thì nội suy
tuyến tính. Chỉ khác ở chỗ mốc là khung chuẩn thay vì ảnh gốc.

- Khung cuối clip i và khung đầu clip i+1 gần như là một ảnh. Cả hai đều được chỉnh về cùng màu chuẩn, nên chỗ nối
  liền màu.
- **Clip dài đậm dần** (Lite +1 điểm/clip): đo thêm tham số ở 1 khung mỗi giây rồi làm mượt (trung bình trượt 3 mốc),
  thay vì chỉ đo đầu và cuối. Như vậy video không đậm dần rồi nhạt trong 8 giây.
- Chỗ bắt đầu lại từ ảnh gốc và chỗ vào clip Omni: hai khung hai bên được chỉnh về cùng màu chuẩn trước khi nội suy,
  nên đoạn nội suy cũng không đổi màu.

### 3.6 Code cần đổi (ước lượng)

| File | Việc |
|---|---|
| `veo_source/continuation.py` | `person_mask`, `color_stats(frame)` (C người, C nền, L, tương phản), `grade_transfer(frame, ref_stats)` thay `color_transfer` khi ghép; `color_reference(paths, keeps)` chọn clip và khung chuẩn |
| `veo_worker.py` | `assemble_job` (chế độ nối tiếp): tính màu chuẩn một lần, truyền vào `_ramps` / `_start_ramp` thay `job["image_path"]`; tham số màu theo mốc mỗi giây |
| `veo_source/render.py` | `_frames` nhận danh sách mốc màu `[(khung, tham số)]` thay cặp đầu/cuối (vẫn đọc được kiểu cũ) |
| `veo_source/jobs.py`, `backend/veo.py` | cài đặt `color_match`: `"reference"` (mới, mặc định) \| `"original"` (như hiện tại) \| `"off"`, lưu trong `settings` của job; cho chọn lại khi "Ghép lại" |
| Frontend `CreateVeoTab`, `VeoJobsTab` | ô chọn "Cân bằng màu"; ở job xong: hiện ảnh màu chuẩn, nút "Dùng clip này làm màu chuẩn" ở từng clip |
| `akali_bridge.py`, `AKALI_VEO.md` | `params.color_match` (tuỳ chọn, mặc định như app) |
| Test | khung giả nhạt / đậm → sau ghép cùng C; chỗ nối không nhảy; chặn quá đậm; job cũ không có cài đặt vẫn ghép như trước |

Cài đặt nằm trong `settings` của job, giống `reset_every`; không dùng biến môi trường.

## 4. Kiểm tra trước khi bật mặc định

Không tốn tín dụng: ghép lại **job 17** (và job 16) bằng cách mới, so với bản hiện tại.

1. Đo C người, C nền, L mỗi giây trên cả video. Đạt khi C người dao động **≤ ±0,5** quanh màu chuẩn (hiện 15,4 – 17,5)
   và C nền **≤ ±1,5** (hiện 78,5 – 81,5).
2. Đo bước đổi màu giữa hai khung liền nhau ở mọi chỗ nối: không lớn hơn bước trung bình trong clip.
3. Xem bằng mắt bảng khung mỗi giây, ghép cạnh nhau cũ / mới: da không đỏ hay cam lên, áo không đổi màu, nền không
   loang.
4. Thời gian ghép tăng thêm bao nhiêu (ước lượng dưới 10%: chỉ đo khoảng 16 khung mỗi clip, áp màu thì bản cũ cũng
   đang làm).

## 5. Rủi ro

| Rủi ro | Cách chặn |
|---|---|
| Chọn nhầm clip cháy màu làm chuẩn | giới hạn ≤ ảnh gốc × 1,3; nút chọn lại clip chuẩn bằng tay |
| Tăng độ đậm làm da đỏ hoặc cam | chỉ nhân độ đậm, không đổi tông; k ≤ 1,30; đo trên vùng người |
| Mặt nạ người sai (tay cầm sản phẩm màu xanh lá) | mặt nạ MediaPipe thay ngưỡng HSV; trung vị nhiều khung |
| Nền xanh đậm hơn làm khó tách nền về sau | theo dõi C nền; nếu cần, không tăng nền quá màu chuẩn |
| Video nhấp nháy màu do đo từng khung | không chỉnh từng khung: dùng mốc mỗi giây đã làm mượt rồi nội suy |

## 6. Cần bạn chốt

1. **Mặc định:** bật "theo clip đậm nhất" cho mọi job mới, hay để "theo ảnh gốc" như hiện tại và chỉ bật khi chọn?
2. **"Đậm nhất" tính theo gì:** chỉ người mẫu (đề xuất, vì người xem nhìn người và sản phẩm) hay cả nền xanh?
3. **Giới hạn đậm hơn ảnh gốc:** 30% có hợp không? Thấp hơn thì an toàn hơn nhưng ít tươi hơn.
4. **Akali:** có cho akali gửi `color_match` không, hay luôn dùng mặc định của máy?
