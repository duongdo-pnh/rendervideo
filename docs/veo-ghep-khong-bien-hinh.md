# Ghép clip Veo3 liền mạch, hạn chế nhảy hình và biến dạng

**Đề xuất ngày 22/12/2026** · Đối chiếu nhánh `feat/veo-anh-goc`, commit `579b50d`. Phạm vi là các clip đã tải về máy. Mục bên dưới ghi cách thử bản đã tích hợp. Các mục 1–6 giữ lại thiết kế và số liệu trước khi sửa.

## Thử trên một job có sẵn

1. Nạp lại backend và worker Veo đã sửa. Mở **Tạo source Veo3**, vào danh sách job và chọn một job đã dừng có ít nhất hai clip thuộc chế độ Vòng Omni, Ghép đoạn hoặc Nối tiếp.
2. Nếu muốn giữ bản cũ để so sánh, tải source trước khi ghép lại. Bật **Dựng thử mối nối** và **AGY chọn cách nối**, sau đó bấm **Ghép lại**. Bước này dùng clip đã lưu, có thể dùng hạn mức AGY. Nếu đã cấu hình Drive, quy trình đẩy source sau khi ghép vẫn hoạt động như trước.
3. Khi hoàn tất, bấm từng mốc trong **Xem mối nối**. Video lặp hai giây ở tốc độ 0,5×. Xem thêm ở tốc độ thường trước khi chốt. Ký hiệu **AGY** hoặc **CPU** cho biết bên chọn, số 2/4 nghĩa là chọn cách thứ hai trong bốn cách đã đưa ra.
4. Nếu thấy **Cần xem**, kiểm tra lý do. Khi AGY từ chối cả nhóm, app có thể hỏi thêm một nhóm chưa xem nếu còn ít nhất hai phương án đạt. Nếu vẫn không đạt, giữ biên ban đầu để xem lại. Nếu bản xuất có bước nhảy lớn và còn phương án dự phòng, app thử xuất lại một lần. Chỉ thay bản đầu nếu kiểm tra đạt và không hụt thêm so với mục tiêu.

**Giới hạn bản này.** Web mặc định bật dựng thử cho job mới. Các job cũ có thể bật khi ghép lại. Bản hiện tại xuất 24 FPS. Vùng sản phẩm được ước tính giữa hai cổ tay khi bật cầm sản phẩm. CPU đo chuyển động, độ lệch hình và sai số luồng quang học, có thể so mặt hai bên và khung giữa khi có model. CPU chưa đọc nhãn sản phẩm. Nếu không tìm được điểm cơ thể, vẫn đo toàn ảnh. AGY xem các ảnh đại diện. Kết quả cần kiểm tra bằng mắt, đặc biệt khi hai tay che nhau.

## 1. Nên làm gì trước?

**Giữ AGY (Antigravity) để quyết định cách nối khi có nhiều phương án hợp lệ.** CPU tìm hai đoạn có cùng tư thế và cùng đà chuyển động, dựng thử rồi kiểm tra chính các khung đã ghép. Nếu hai đầu không khớp, đổi điểm cắt hoặc đổi clip. Chỉ nội suy khi hình dạng đã khớp và còn một khoảng dịch chuyển nhỏ.

Ví dụ, clip A kết thúc khi hai tay đang nâng hộp lên. Clip B bắt đầu với hộp ở đúng độ cao nhưng đang hạ xuống. Nối đúng hai ảnh này vẫn làm hộp giật ngược. Hãy tìm một đoạn khác của B lúc hộp đang đi lên, hoặc nối ở hai thời điểm hộp cùng dừng. Nếu B đã đổi tay cầm, đổi nhãn hộp hoặc che mất ngón tay, loại cặp đó. Kéo dài đoạn chuyển tiếp có thể khiến người xem thấy rõ quá trình hộp biến dạng.

| Nguồn clip | Phương án ưu tiên | Khi không khớp |
|---|---|---|
| Nhiều clip cùng ảnh gốc, không bắt buộc thứ tự | Dùng `pool` để tìm các đoạn tương thích, cho phép bỏ đầu và đuôi | Thử clip khác, ưu tiên tư thế nghỉ và giữ đa dạng động tác |
| Clip kể chuyện hoặc cử động nối tiếp có thứ tự | Giữ thứ tự `continuation`, tìm điểm cắt quanh từng biên | Tìm rộng hơn trong hai clip, báo vị trí cần xem nếu vẫn lệch |
| Clip được tạo với ảnh đầu và cuối giống nhau | Dùng `loop`, kiểm tra cả nhịp về và nhịp đi | Bỏ các khung giữ ảnh quá lâu, tránh thêm nhịp đứng yên ở mỗi lần nối |
| Chỉ còn video đã ghép | Xác định đoạn lỗi, ưu tiên lấy lại clip gốc để dựng | Nếu thiếu khung gốc thì chỉ xử lý được lỗi nhỏ, không bảo đảm phục hồi được chi tiết đã mất |

**Chọn cho video người mẫu quảng cáo của dự án:** Với clip đã có cùng ảnh gốc và động tác độc lập, thử `pool` trước. Với ba clip mẫu đã tạo nối tiếp, giữ nguyên thứ tự. Mọi phân tích và dựng thử chạy trên CPU, không cần tạo thêm clip để thử phương án này.

## 2. Đo trên bản thử đã có

Tệp cục bộ [Veo-Continuation-24fps.mp4](../uploads/veo/1/continuation-trial/Veo-Continuation-24fps.mp4) gồm 573 khung, 720 × 1280, 24 FPS. Đây là bản thử trước đây, không phải kết quả chạy lại worker ở commit trên. File video nằm trong thư mục dữ liệu của máy và không đi kèm Git.

| Mối nối | Toàn ảnh | Vùng mặt | Vùng tay và đùi | Dải nền trái |
|---|---:|---:|---:|---:|
| 1 → 2, giây 8,000 | 3,02 / 1,06 | 7,15 / 3,76 | 3,78 / 1,87 | 1,79 / 0,08 |
| 2 → 3, giây 15,917 | 3,66 / 1,12 | 9,74 / 5,03 | 4,75 / 1,89 | 2,01 / 0,10 |

Mỗi ô ghi **độ lệch tại mối nối / trung vị lân cận**. Đo trung bình trị tuyệt đối chênh lệch mức xám giữa hai khung liền nhau, thang 0–255. Với khung đầu của đoạn mới có chỉ số 192 và 382, đánh số từ 0, so với khung ngay trước đó. Trung vị lấy từ 12 bước trước và 12 bước sau, bỏ bước qua mối nối.

Để đo lại bằng OpenCV, chuyển BGR sang xám rồi chuyển sang số thực trước khi trừ. Các vùng theo cú pháp Python `ảnh[y0:y1, x0:x1]` lần lượt là `[240:540, 220:500]`, `[820:1130, 140:580]` và `[100:900, :120]`. Đây là vùng đo riêng cho mẫu này. Khi chạy hàng loạt phải bám theo người và vật trong từng clip.

**Ưu tiên xem giây 15,917.** Tại đây toàn ảnh thay đổi gấp 3,27 lần bình thường, vùng tay khoảng 2,51 lần. Cả nền cũng đổi nhẹ. Nền gần đứng yên có mẫu số rất nhỏ nên tỷ lệ dễ phóng đại. Cần xét cả độ lệch tuyệt đối. Các số này giúp khoanh vùng, chưa chứng minh mặt đổi người hoặc tay biến dạng.

## 3. Vì sao code hiện tại vẫn có thể để lọt lỗi?

| Nơi xử lý | Đã có | Điểm cần bổ sung |
|---|---|---|
| [pool.py](../veo_source/pool.py) | So cửa sổ nhiều khung qua ảnh xám 72 × 128, tìm chuỗi đoạn ít lệch | Mặt, ngón tay và chữ trên hộp chiếm ít diện tích. Điểm toàn ảnh tốt vẫn có thể đi kèm sai chi tiết. Hiện có thể chèn tới 12 khung, tương đương 0,5 giây ở 24 FPS |
| [render.py](../veo_source/render.py), `_SeamMotion.score` và `tune_seams` | Đo thay đổi hướng, tốc độ và độ lệch ảnh khi thử cắt | Điểm dự đoán chia độ lệch cho số bước chuyển. Nhiều khung trung gian có thể hạ điểm dù một khung giữa bị méo. Cần chấm cả hình đã dựng |
| [veo_worker.py](../veo_worker.py), `assemble_job` | Các nhánh ghép khác nhau, có chỉnh màu, làm đều nhịp và kiểm tra source | `loop` dùng mặc định 4 khung nối, `pool` tự chọn độ dài, `continuation` có thể bỏ qua `tune_seams` khi agent đã chọn điểm cắt. Cần một bước kiểm tra chung |
| [face_id.py](../veo_source/face_id.py) | Có thể so mặt với ảnh gốc khi máy có model | Cần so cả hai bên và khung giữa mối nối. Điểm giống người cao vẫn có thể đi kèm mắt, miệng hoặc tay bị méo |

## 4. Quy trình đề xuất

### Bước 1 — Chuẩn hóa và tìm các cặp có khả năng nối

1. Giữ nguyên file tải về. Dùng cùng kích thước, hướng, tỷ lệ và thời gian khung hình. Với nguồn 24 FPS, chọn và kiểm tra điểm cắt ở 24 FPS trước.
2. Với `continuation` và `loop`, quét 24 khung cuối A và 24 khung đầu B. Nếu cần mở rộng lên 48 khung mỗi phía, kiểm tra không cắt mất động tác chính. Với `pool`, tái sử dụng danh sách ứng viên từ `transitions` trên toàn clip.
3. Xếp hạng sơ bộ bằng ảnh thu nhỏ và hướng chuyển động. Giữ khoảng 5 cặp khác biệt về thời điểm cho mỗi biên. Lưu kết quả theo clip và số khung để tránh chạy MediaPipe lặp lại.
4. Nếu B bắt đầu từ ảnh cuối A, kiểm tra xem hai khung có thực sự trùng trước khi bỏ một khung. Nếu cả hai bên đang đứng yên, rút bớt đoạn giữ hình nhưng giữ nhịp nghỉ tự nhiên.

### Bước 2 — Loại cặp dễ biến dạng trước khi tính điểm

| Vùng | Kiểm tra trên các khung quanh điểm cắt | Quyết định |
|---|---|---|
| Mặt | So với ảnh gốc và giữa A/B, đo tâm, kích thước, góc đầu, mắt và miệng | Đổi người rõ rệt hoặc nét mặt thay đổi vô lý thì loại. Ưu tiên hai bên cùng mở mắt |
| Tay và thân | Theo dõi vai, khuỷu, cổ tay và bàn tay bằng MediaPipe. Chia khoảng cách cho bề rộng vai | Không nối trực tiếp khi đổi tay cầm hoặc tay đột ngột đi xuyên thân |
| Sản phẩm | Khi bật cầm sản phẩm, theo dõi vùng giữa hai tay và vùng vật mẫu, so đường viền, hướng và chi tiết nhãn | Nếu bị che, mất vật hoặc nhãn thay đổi, thử cặp khác. Nếu không xác định được vật thì yêu cầu xem lại |
| Phông nền | Đo dịch chuyển và màu ở vùng ngoài người, bỏ qua logo | Chỉ cân màu hoặc căn vị trí khi sai lệch nhất quán. Không kéo giãn riêng khuôn mặt để khớp |

Đo tốc độ và hướng trên 4–6 khung mỗi phía. Nếu cả hai phía gần đứng yên, bỏ qua so góc vì hướng rất dễ nhiễu. Nếu cả hai đang chuyển động, ưu tiên hướng giống nhau, tốc độ tương đương và bước qua biên phù hợp với quỹ đạo. Hai tay cần được xét riêng để tránh triệt tiêu nhau khi chuyển động ngược hướng.

Khi mất dấu một vùng, ghi rõ thiếu dữ liệu. Không cho điểm hoàn hảo vì không phát hiện ra tay. Nếu thiếu model mặt, vẫn so được vị trí và chuyển động nhưng không xác nhận được danh tính.

### Bước 3 — Dựng ngắn rồi mới chọn cách nối

Dựng thử khoảng nửa giây mỗi phía cho các cặp tốt nhất sau khi áp dụng cùng phép chỉnh màu, vị trí và độ nét như bản cuối.

| Trường hợp | Cách dựng thử |
|---|---|
| Tư thế, màu và chuyển động khớp | Cắt thẳng, không chèn khung. Đây là phương án đối chứng |
| Chỉ lệch sáng hoặc cân bằng trắng | Điều chỉnh màu tăng dần trong từng clip, đo lại rồi cắt thẳng |
| Dịch chuyển nhỏ, không có vùng che khuất mới | Thử thêm 1, 2 hoặc 3 khung bằng luồng quang học hai chiều. Chỉ giữ nếu kết quả tốt hơn cắt thẳng |
| Hai mặt chồng lên nhau, tay đổi hình, hộp bị kéo dài hoặc chuyển động đảo đột ngột | Loại cách nối, quay lại tìm cặp khác. Không tăng số khung hòa trộn để che lỗi |

Các con số trên là **cấu hình thử ban đầu**. Không áp một mức lệch pixel cho mọi người mẫu. Lấy trung vị và độ phân tán của chuyển động bình thường ngay quanh từng mối nối làm chuẩn, có mức sàn theo nhiễu nền. Kiểm tra riêng từng vùng và giữ cả kết quả xấu nhất. Cặp đã bị loại vì biến dạng không được chọn lại chỉ vì tổng điểm thấp.

### Bước 4 — Kiểm tra từng khung trung gian

- Theo dõi điểm mặt, cổ tay và biên sản phẩm xuyên suốt đoạn thử. Tìm khung mắt, miệng, bàn tay bị nhân đôi, co giãn đột ngột hoặc mất rồi xuất hiện lại.
- Đo luồng từ A sang B và ngược lại. Vùng đi rồi quay lại không khớp có thể bị che khuất. Nếu nằm trên mặt, tay hoặc vật quan trọng, bỏ phương án nội suy đó.
- So từng phương án với cắt thẳng ở cùng vị trí và với mối nối ban đầu. Ưu tiên phương án ít khung nhân tạo nhất khi chất lượng tương đương.
- Chỉ chọn sau khi xét chuỗi. Nếu cắt đầu B để khớp A làm đoạn B quá ngắn để nối C, quay lại chọn cặp kế tiếp. Tính lại thời lượng từ số khung thực giữ, trừ phần trùng và cộng khung chèn.

### Bước 5 — Giữ AGY quyết định mối nối

**Hiện tại**, [seam_agent.py](../veo_source/seam_agent.py) đã có ba chức năng. Giữ `review_clip` để duyệt đoạn dùng được, `ask_anchor` để chọn ảnh nối và mô tả chuyển động khi cần tạo clip kế tiếp, `ask` để chọn phương án ghép. Trong chế độ nối tiếp thông thường, `tune_seams` đã hỏi AGY khi mối nối cần sửa và có nhiều phương án. Riêng tùy chọn thử nghiệm `agent_cuts` đang bỏ qua lượt rà mối nối này.

**Đề xuất** giữ lựa chọn hiện có của người dùng và dùng chung bước kiểm tra sau dựng cho mọi chế độ.

| Tình huống | Cách quyết định |
|---|---|
| Mối nối hiện tại đạt, hoặc chỉ còn một phương án đạt | Giữ phương án đạt, không gọi thêm AGY |
| Có nhiều cách sửa đạt yêu cầu, đã bật AGY | CPU gửi 2–4 phương án tốt nhất, kèm chuỗi ảnh trước, giữa và sau điểm nối, ảnh cận mặt, tay, sản phẩm và số đo. AGY chọn phương án cuối cùng hoặc đề nghị loại tất cả, kèm lý do |
| AGY chọn khác phương án đứng đầu theo điểm CPU | Dùng lựa chọn của AGY nếu vẫn đạt kiểm tra sau dựng. Điểm CPU chỉ dùng để lọc và xếp thứ tự ban đầu |
| AGY thấy lỗi ở tất cả phương án | Tìm cặp khác. Nếu hết ứng viên, đánh dấu **Cần xem**. Phân biệt rõ với lỗi gọi AGY |
| Tắt AGY, chưa đăng nhập, hết hạn mức, quá thời gian hoặc trả lời sai định dạng | Dùng phương án CPU tốt nhất đã qua kiểm tra và ghi lý do. Nếu không có phương án đạt, báo **Không có cặp phù hợp** |

Với `agent_cuts`, giữ quyết định cắt ban đầu của AGY. Nếu bản dựng có dấu hiệu biến dạng, đưa phương án gốc và các cách sửa đạt yêu cầu cho AGY xét lại, đánh dấu rõ phương án gốc nếu nó bị loại. Với `pool`, chỉ đưa các cách nối vẫn giữ được chuỗi A → B → C và thời lượng. Với `loop`, so cả cách cắt thẳng và cách chèn ít khung quanh tư thế về ảnh gốc.

Ví dụ tại mối nối thứ hai, CPU có thể xếp phương án chèn hai khung lên đầu vì chuyển động đều hơn. Nếu AGY thấy ngón tay bị nhòe ở khung giữa và chọn cắt thẳng ở vị trí khác đã đạt, worker dùng cách cắt thẳng. Đây là ví dụ minh họa. Báo cáo cần lưu lựa chọn ban đầu của CPU, lựa chọn và lý do của AGY, phương án thực xuất và kết quả kiểm tra lại.

### Bước 6 — Xuất và kiểm tra lại video cuối

1. Ghép ở FPS gốc. Nếu cần làm đều nhịp, lưu ánh xạ chỉ số khung trước và sau chỉnh nhịp. Nếu yêu cầu 30 FPS, nội suy một lần ở cuối. Tăng FPS không khắc phục được việc đổi người hoặc sai tư thế.
2. Từ ánh xạ trên, đo lại từng mối nối sau mã hóa, kể cả các khung vừa nội suy. Không dùng nguyên `seams_at` trước chỉnh nhịp cho bản đã cắt khung.
3. Nếu một mối nối hỏng, dựng lại vị trí đó bằng phương án kế tiếp và kiểm tra lại hai biên lân cận. Nếu không còn phương án đạt, lưu bản xem trước, báo đúng giây lỗi và đề xuất clip cần thay. Không tự tốn thêm tín dụng Flow để xử lý lỗi ghép.
4. Giao diện nên có nút **Xem mối nối** phát lặp một giây trước và sau, ở tốc độ 1× và 0,5×. Cho phép chọn phương án khác rồi ghép lại từ clip đã lưu.

## 5. Kế hoạch đưa vào dự án

| Thứ tự | Thay đổi | Cách xác minh |
|---|---|---|
| 1 | Thêm bộ đo dùng chung trong `veo_source/quality.py`. Lưu báo cáo từng biên vào `output_info` | Dùng hai mốc 8,000 và 15,917 giây làm mẫu kiểm tra. Chưa đổi kết quả render |
| 2 | Thêm bộ chọn cặp dùng chung cho `pool.py`, `render.py` và `veo_worker.py`. So mặt, tay, sản phẩm và hướng trước khi dựng | Thử cả trường hợp cùng tư thế nhưng ngược hướng, mất dấu tay, khác người và thay nhãn |
| 3 | Dựng thử cắt thẳng và nội suy ngắn. Mở rộng `seam_agent.ask` để AGY có thể chọn hoặc loại tất cả. Kiểm tra lại sau `even_pace` và chuyển FPS | Thử AGY chọn khác CPU, từ chối tất cả, hết hạn mức và tắt AGY. So chất lượng, thời gian CPU, số lượt gọi và thời lượng cuối |
| 4 | Hiển thị báo cáo trong `frontend/src/pages/veo/VeoJobsTab.tsx`, thêm tùy chọn ghép lại | Nhấp vào lỗi phải tới đúng khung kể cả khi đã xuất 30 FPS. Ghép lại không gọi Flow |

Mỗi mối nối nên lưu tên hai clip, chỉ số khung A/B, số khung cắt và chèn, thời điểm trên file cuối, điểm trước/sau theo vùng, vùng thiếu dữ liệu và lý do chọn hoặc loại. Phân loại thành **Đạt**, **Cần xem** và **Không có cặp phù hợp**.

## 6. Điều kiện để bật mặc định

- So sánh mù bản hiện tại và bản đề xuất trên cùng nguồn. Bao gồm người ngồi, đứng, cầm hàng, tay che mặt, nền xanh, nền nhiều chi tiết, video ngang và dọc. Tách bộ dùng để chỉnh tham số khỏi bộ đánh giá.
- Đếm số mối nối bị người xem phát hiện trên tổng số mối nối, tách lỗi khựng, đổi màu, biến dạng và đổi danh tính. Xem ở tốc độ thường trước, sau đó xem chậm để xác định nguyên nhân.
- Chỉ bật khi số mối nối bị phát hiện giảm, không tăng lỗi biến dạng nghiêm trọng và không âm thầm lặp đoạn hoặc thiếu thời lượng. Những ca chưa đủ dữ liệu phải hiện cảnh báo.
- Nếu chưa có cặp đạt, chấp nhận trả về vị trí cần thay clip. Không thể bảo đảm mọi cặp video sinh độc lập đều ghép liền mạch.

**Đề nghị làm trước:** chạy bộ đo và dựng thử trên hai mối nối có sẵn, ưu tiên mối nối thứ hai. Sau đó thử `pool` trên bộ 8 clip cùng ảnh gốc để đo lợi ích của việc đổi thứ tự. Chỉ cân nhắc tạo thêm clip khi đã biết chính xác tư thế hoặc chuyển động còn thiếu.

Tài liệu liên quan gồm [phân tích chuyển động job 37](veo-noi-muot.md), [cân bằng màu](veo-can-bang-mau.md) và [quy trình nối tiếp](veo-noi-tiep-video.md).
