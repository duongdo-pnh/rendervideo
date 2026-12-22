# Nối tiếp video Veo thành source dài — phương án chuẩn

Ngày 19/12/2026. Tài liệu để đọc và chốt hướng trước khi viết code. Mọi con số "đo được" lấy từ các job 7–13
trên máy render; mọi điều về Google có ghi nguồn ở cuối.

## 1. Tóm tắt

**Khuyến nghị: dùng tính năng Extend chính thức của Google (Omni Extend trong Flow) thay cho việc tự nối
bằng khung cuối, và neo mỗi đoạn vào ảnh gốc.**

- Cách app đang làm là lấy **một khung cuối** của clip trước làm ảnh đầu cho clip sau. Model chỉ thấy đúng
  một ảnh tĩnh, nên lỗi cộng dồn qua từng clip: mặt đổi người, nền nhiễu, người mẫu to dần, màu đậm lên.
- Google có tính năng làm đúng việc "nối tiếp" này. **Omni Extend** đọc **tới 10 giây video trước đó** (model
  cũ chỉ đọc giây cuối), nối thêm 3–10 giây mỗi lần, nhận tối đa **3 ảnh tham chiếu** để giữ nhân vật và bối
  cảnh, và trả về **một video liền** gồm cả phần cũ lẫn phần mới. Không có chỗ nối nào phải tự ghép.
- Theo Google, một chuỗi Extend dài tối đa khoảng **40 giây**. Source 60–90 giây vì vậy gồm 2–3 **đoạn**. Mỗi
  đoạn bắt đầu từ ảnh gốc và khép lại đúng ảnh gốc bằng một clip "Khung hình" của Omni (Bắt đầu → Kết thúc).
  Tay chỉ về tư thế ảnh gốc **mỗi 30–40 giây**, và chỗ đó khớp đúng ảnh gốc.
- Veo 3.1 Lite **không** có Extend và **bỏ qua** khung Kết thúc. Lite vẫn dùng được cho phương án dự phòng.
- Còn vài điều phải thử trên Flow trước khi code (mục 7). Ngân sách thử khoảng 150 tín dụng trên 10.035.

## 2. Những gì đã thử và số đo

Độ lệch (`drift`) là khác biệt ảnh sau chuẩn hoá độ sáng, 72x128: 0 là giống hệt, khoảng 0,2 là cử động tự
nhiên trong một clip, từ 0,4 trở lên mắt thấy rõ là khác.

| Cách làm | Kết quả đo | Vấn đề còn lại |
|---|---|---|
| **Nối tiếp bằng khung cuối**, 8 clip Lite (job 8–11) | Lệch khung cuối so với ảnh gốc tăng 0,19 → 0,43. Vai to dần 266 → 306 px (+15%). Bão hoà màu +2,5 mỗi clip, tới clip 11 lệch màu ΔE 47. | Mặt đổi thành người khác, bàn và tường nhiễu hạt, chữ trên biển đổi. Chỗ loop biến hình. |
| Như trên, thêm bước chuẩn hoá chi tiết trên toàn khung (job 10) | Độ nét mặt 281 → 65 | Bước này làm mặt mờ thêm 15–50% mỗi lần nối. **Đã bỏ.** |
| **Mọi clip từ ảnh gốc**, nối bằng nội suy 0,5 s (job 13, 12 clip) | Chỗ nối lệch 0,11–0,18, mặt và nền giữ đúng | **Tay quay về tư thế ảnh gốc mỗi 7,5 s**, nhìn lặp. |
| Clip cuối Lite với khung Kết thúc = khung đầu clip 1 (job 6–9) | Lệch 0,37–0,42 | Lite bỏ qua khung Kết thúc. |
| Clip cuối Omni với khung Kết thúc | Về đúng khung (bạn đã xác nhận) | Omni vẽ lại cả khung đầu và ngả đỏ. Đã có bước chỉnh màu từ khung đầu đến khung cuối. |

Cơ chế của vấn đề: với ảnh tĩnh, model không biết người mẫu **đang** cử động thế nào, cũng không biết nét mặt
"gốc" ra sao. Mỗi lần nó phải đoán lại, và sai số của lần trước thành dữ liệu đầu vào của lần sau. Mọi bước
hậu kỳ (chỉnh màu, neo vị trí, xoá chữ) chỉ chữa được triệu chứng.

## 3. Google hỗ trợ những gì (tháng 12/2026)

| Tính năng | Đầu vào model nhìn thấy | Giới hạn chính | Model |
|---|---|---|---|
| **Omni Extend** (Flow, web) | Tới **10 s cuối** của video trước, cộng tối đa 3 ảnh tham chiếu | +3–10 s mỗi lần. Tổng chuỗi tối đa 40 s (blog Omni 1.1, tài liệu Vertex). Không dùng được các chỉnh sửa khác trên clip đã Extend. | Omni Flash 1.2, gói Plus/Pro/Ultra |
| Veo Extend (cũ) | **Giây cuối** (24 khung) | +7 s mỗi lần | Veo 3.1 và Veo 3.1 Fast. **Lite không có.** Tài khoản chỉ có Lite và Omni. |
| Frames to Video (Khung hình) | Ảnh Bắt đầu, có thể thêm ảnh Kết thúc | Lite: 4/6/8 s. Omni: 3–15 s với gói trả phí. | Lite có ô Kết thúc nhưng thực tế bỏ qua; Omni bám khung Kết thúc |
| Ingredients (Thành phần) | Tối đa 3 ảnh tham chiếu (người, sản phẩm, bối cảnh) | Lite chỉ cho clip 8 s | Cả hai |
| Gemini API (`gemini-omni-1.2-flash`) | Như Omni Extend, gọi bằng API (`previous_interaction_id`) | Cần API key và trả tiền riêng, không dùng tín dụng Flow. Veo 3.1 Preview trên Gemini API đã tắt ngày 22/10/2026. | Omni |

Một số nguồn mâu thuẫn nhau, cần thử thật trên Flow (mục 7):

- Blog Veo năm 2025 viết Extend dựa trên "giây cuối". Blog Omni 1.1 viết "tới 10 giây". Help Center hiện tại
  không ghi rõ Flow dùng bao nhiêu giây.
- Mức tối đa 40 s lấy từ blog Omni 1.1 và tài liệu Vertex; Help Center của Flow không nhắc lại con số này.
- Theo tài liệu Vertex, kết quả Extend là **phần cũ ghép phần mới** (giữ tối đa 30 s cuối của đầu vào).

## 4. Phương án đề xuất: các đoạn Omni Extend neo vào ảnh gốc

### 4.1 Cấu trúc

```
Đoạn 1 (≈ 30–40 s, một video liền do Flow trả về):
  A. Omni "Khung hình": Bắt đầu = ảnh gốc ...................... 8–10 s
  B. Omni Extend (đọc tới 10 s trước đó, tham chiếu = ảnh gốc) ... +10 s
  C. Omni Extend ................................................ +10 s
  D. Omni "Khung hình": Bắt đầu = khung cuối của C, Kết thúc = ảnh gốc ... 8 s
     (hoặc Extend thêm một lần nếu Extend nhận được khung Kết thúc, xem mục 7)
Đoạn 2: như đoạn 1, bắt đầu lại từ ảnh gốc, chuyển động khác (prompt khác)
Đoạn 3: ...
Source = Đoạn 1 + Đoạn 2 + ... ; cuối đoạn cuối = ảnh gốc = khung đầu video, nên loop khớp.
```

### 4.2 Vì sao đây là cách chuẩn

- **Giữ đúng người:** mỗi lần nối, model thấy tới 10 s chuyển động thật **và** ảnh gốc làm tham chiếu. Nó
  không phải đoán lại từ một ảnh đã xuống cấp. Google viết tính năng này cho đúng mục đích "giữ ngữ cảnh hình
  ảnh và nhân vật nhất quán".
- **Không có chỗ nối bên trong đoạn:** Flow trả về một video liền, nên trong đoạn không cần nội suy, không có
  chỗ biến hình hay nhảy màu.
- **Lỗi không kịp tích tụ:** mỗi đoạn tối đa 40 s rồi quay về ảnh gốc. Số lần "kế thừa" trong một đoạn là
  2–3 lần Extend (trước đây là 8 lần nối ảnh).
- **Ít lặp lại:** tay chỉ về tư thế ảnh gốc ở ranh giới đoạn, tức mỗi 30–40 s thay vì 7,5 s. Mỗi đoạn có
  thể dùng một prompt chuyển động khác.
- **Chỗ nối giữa hai đoạn khớp chính xác:** cuối đoạn trước là ảnh gốc (nhờ khung Kết thúc của Omni) và đầu
  đoạn sau cũng là ảnh gốc. App chỉ cần nội suy vài khung, như chỗ loop của chế độ "từ ảnh gốc" (lệch khoảng
  0,1–0,2).

### 4.3 Hậu kỳ trong app (giữ cái đang có)

- **Màu:** Omni vẽ lại khung đầu và có thể ngả đỏ. App đã có bước chỉnh màu từ khung đầu đến khung cuối của
  mỗi phần về màu ảnh gốc (commit `a0573f0`). Áp cho từng đoạn.
- **Chỗ nối giữa các đoạn và chỗ loop:** chọn khung giống ảnh gốc nhất ở cuối đoạn, rồi nội suy 12 khung (hàm
  `render._joined` đã có).
- **Nội suy 24 → 30 FPS, kiểm nhảy hình và đứng hình:** giữ nguyên.
- **Bỏ không dùng cho Omni Extend:** neo vị trí và chỉnh màu ảnh nối trước khi gửi (không còn gửi ảnh nối),
  và phân tích MediaPipe 24 khung cuối để viết prompt (Extend đã tự thấy chuyển động).

### 4.4 Tự kiểm và tạo lại

Sau mỗi lần Extend, app đo khung cuối so với ảnh gốc. Lệch vượt ngưỡng (đề xuất 0,35) thì không Extend tiếp
từ đó. App sẽ làm một trong hai việc:

- Tạo lại lần Extend đó (Flow giữ phiên bản cũ, chọn bản tốt hơn).
- Hoặc khép đoạn sớm bằng bước D (về ảnh gốc).

Không bao giờ để một đoạn đã lệch xa tiếp tục kéo dài.

### 4.5 Chi phí (ước tính, cần xác nhận)

Trên tài khoản Ultra, bảng cài đặt Flow hiện Omni 1.2 Flash 8 s x1 = **24 tín dụng** và Veo 3.1 Lite = 5. Giá
Extend chưa thấy công bố.

| Source | Số lượt Omni (A + 2 Extend + D mỗi đoạn) | Ước tính |
|---|---|---|
| 60 s (2 đoạn) | 8 | khoảng 200 tín dụng |
| 90 s (3 đoạn) | 12 | khoảng 300 tín dụng |

Thêm 20–30% cho các lượt tạo lại. Tài khoản có 10.035 tín dụng, đủ cho khoảng 30 source 90 s mỗi tháng.

## 5. Phương án dự phòng (nếu Omni Extend không dùng được qua Flow)

**Nhóm nối tiếp ngắn, neo ảnh gốc:** 3 clip Lite nối tiếp bằng khung cuối, rồi 1 clip Omni "Khung hình" về
ảnh gốc, rồi nhóm mới bắt đầu từ ảnh gốc.

- Vẫn dùng ảnh tĩnh nên lỗi vẫn tích tụ, nhưng chỉ qua 3 lần (theo số đo: lệch khoảng 0,26 ở clip 3–4, chưa
  thành người khác).
- Tay về ảnh gốc mỗi khoảng 30 s. Rẻ hơn: khoảng 3×5 + 24 = 39 tín dụng mỗi 30 s.
- Code gần như có sẵn: chế độ nối tiếp hiện tại cộng clip cuối Omni, chỉ thêm việc chia nhóm.

**Phương án lâu dài, ổn định nhất: Gemini API thay cho điều khiển trình duyệt.** API Omni có scene extension
chính thức, không phụ thuộc giao diện Flow (vừa đổi hai lần trong tháng 12). Đánh đổi: phải có API key, trả
tiền theo giá API (chưa tra), và không dùng được tín dụng gói Ultra.

## 6. Không nên làm

- Nối bằng khung cuối qua nhiều clip liên tiếp mà không neo lại: lỗi cộng dồn là đặc tính của cách này, hậu
  kỳ không sửa hết được.
- Làm mờ, làm nét hay "chuẩn hoá chi tiết" ảnh nối: cũng cộng dồn (đã đo, đã bỏ).
- Phóng to/thu nhỏ cả khung để chỉnh cỡ người: camera đứng yên, nền sẽ lệch theo (đã đo: lệch tăng 0,25 → 0,82).
- Dựa vào khung Kết thúc của Veo 3.1 Lite: Lite bỏ qua.
- Dựa vào giao diện Tác nhân Flow ("Cuộc trò chuyện") để tự làm video dài: đây là bản thử nghiệm sớm, không
  kiểm soát được từng bước. App chỉ dùng lệnh trực tiếp (`/animate`, `/video`) khi phải dùng giao diện này.

## 7. Cần thử trên Flow trước khi code

Mỗi mục là một lượt thử nhỏ; tổng khoảng 150 tín dụng.

1. **Nút Extend nằm ở đâu** trong giao diện cũ và trong Tác nhân Flow (Help Center: chọn clip → "Extend" →
   chọn thời lượng → nhập prompt), và thao tác được qua Playwright không.
2. **Extend có nhận clip từ "Khung hình"** (ảnh gốc làm Bắt đầu) không, và có nhận ảnh tham chiếu cùng lúc không.
3. **Flow dùng bao nhiêu giây ngữ cảnh** (1 s hay tới 10 s): Extend một clip có cử động rõ, xem chuyển động
   có liền không.
4. **File tải về** sau Extend là cả video liền (phần cũ + mới) hay chỉ phần mới. Ảnh hưởng cách ghép.
5. **Tổng tối đa** của một chuỗi Extend trong Flow (40 s?) và giá mỗi lần Extend.
6. **Extend có ô Kết thúc không.** Nếu có, bước D gộp vào Extend cuối và bỏ được một lần nối.
7. **Độ ổn định của mặt sau 2–3 lần Extend:** đo như bảng ở mục 2 (độ lệch, cỡ người, màu, độ nét mặt), so với
   nối bằng khung cuối.

Nếu bước 1–4 không đạt, chuyển sang phương án dự phòng ở mục 5.

## 8. Kế hoạch triển khai (sau khi bước 7 đạt)

1. `flow.py`: thêm `extend(tile, seconds, prompt, refs)` và đọc ô kết quả Extend, cho cả hai giao diện
   (Flow vừa đổi giao diện, nên giữ cơ chế tự chuyển giao diện vừa làm).
2. Worker: thêm chế độ **"Đoạn Extend neo ảnh gốc"**: tạo A, Extend đủ thời lượng đoạn, tạo D, tải video
   đoạn. Lặp theo số đoạn. Mỗi đoạn có tự kiểm và tạo lại.
3. Ghép: từng đoạn qua bước chỉnh màu từ khung đầu đến khung cuối, nối các đoạn bằng `render._joined`, nội
   suy 30 FPS.
4. Form: chế độ mới thành mặc định; hiện số đoạn và ước tính tín dụng. Giữ các chế độ cũ để so sánh.
5. Test với Flow giả và một job thật 60 s; so số đo với job 11 (nối tiếp) và job 13 (từ ảnh gốc).

## Nguồn

- Flow Help Center: [Edit videos & build scenes in Google Flow](https://support.google.com/flow/answer/16935718?hl=en)
  (Extend: chỉ Omni Flash 1.2, gói Plus/Pro/Ultra; tối đa 3 ảnh tham chiếu "to guide character and
  environmental consistency").
- Flow Help Center: [Google Flow models & supported features](https://support.google.com/flow/answer/16352836?hl=en)
  (Omni Extend 3–10 s, chỉ trên web; Veo 3.1 Lite không có Extend; Lite Frames 4/6/8 s).
- Google blog: [Gemini Omni 1.1 Flash lets you build with more control](https://blog.google/innovation-and-ai/technology/developers-tools/build-with-gemini-omni-1-1-flash/)
  ("analyze up to 10 seconds of prior context… previous models only referenced the final second"; nối 10 s
  mỗi lần, tổng tối đa 40 s; có trong Flow cho Plus/Pro/Ultra).
- Google blog: [Bringing new Veo 3.1 updates into Flow](https://blog.google/innovation-and-ai/products/veo-updates-flow/)
  (Extend cũ dựa trên "the final second of your previous clip"; Frames to Video; Ingredients).
- Google Cloud: [Extend Veo on Vertex AI-generated videos](https://docs.cloud.google.com/vertex-ai/generative-ai/docs/video/extend-a-veo-video)
  (Omni dùng tối đa 10 s cuối, ghép vào tối đa 30 s cuối của đầu vào, tổng ≤ 40 s; Veo +7 s mỗi lần).
- Gemini API: [Generate videos with Veo 3.1](https://ai.google.dev/gemini-api/docs/veo) (Veo 3.1 Preview trên
  Gemini API tắt ngày 22/10/2026; Extend chỉ cho video do Veo tạo; tối đa 3 ảnh tham chiếu).
- Thông báo trong Flow (tài khoản Ultra, 18/12/2026): "A more powerful Flow", lệnh `/image`, `/video`,
  `/animate`, công tắc "Sử dụng Tác nhân Flow mới".
- Số đo nội bộ: job 7–13 trong `uploads/veo/`, ghi chú trong `veo_source/continuation.py`.
