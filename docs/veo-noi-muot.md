# Nối các clip Veo cho mượt: nhân vật không khựng, động tác liền mạch

Ngày 21/12/2026. Số đo lấy từ job 37 (4 clip Veo 3.1 Lite, chế độ nối tiếp, source 29,3 s) trên máy render.
Tài liệu này để đọc và chốt hướng trước khi sửa code.

## 1. Tóm tắt

Video bị giật và động tác không khớp ở chỗ nối vì **4 nguyên nhân**, đều đo được:

1. **Động tác đảo chiều ở mỗi chỗ nối.** Cuối clip trước người mẫu đang chuyển động xuống. Khoảng 3 khung sau
   chỗ nối, clip sau đã chuyển động lên. Veo chỉ nhận một ảnh tĩnh nên không biết người mẫu đang cử động về
   hướng nào, và tự bắt đầu một động tác mới.
2. **Đầu mỗi clip khởi động chậm.** 5–8 khung đầu chỉ chạy bằng 0,4–0,5 lần tốc độ thường, dù prompt đã dặn
   "không khởi động chậm".
3. **Có khung bị lặp.** Video thành phẩm có 11 khung gần như trùng khung trước, do bước "làm đều nhịp" lấy lại
   cùng một khung khi đi chậm. Mỗi khung lặp là một lần khựng nhỏ.
4. **Bước kiểm tra chỗ nối chỉ đo tốc độ, không đo hướng.** Chỗ nối đảo chiều vẫn được chấm là "đạt". Ở chỗ
   nối thứ 3, agent còn chọn cách cắt làm tệ hơn (1,84 → 2,42 lần tốc độ thường) mà app không chặn lại.

**Đề xuất, làm theo thứ tự:**

| Bước | Việc | Hiệu quả mong đợi | Công |
|---|---|---|---|
| A | Sửa 3 lỗi rõ ràng: khung lặp, agent làm tệ hơn, cắt khựng giữa clip | Hết khựng nhỏ trong clip | ~0,5 ngày |
| B | Chọn điểm nối theo **cả hướng lẫn tốc độ**, ưu tiên nối ở **điểm lặng** | Hết đảo chiều đột ngột | ~1–1,5 ngày |
| C | Chuyển cảnh bằng **chồng hai clip có bù chuyển động** 8–12 khung, thay cho cắt thẳng | Động tác đổi hướng từ từ, mắt không thấy | ~1,5 ngày |
| D | Thử **Extend của Flow** (Veo đọc chuyển động thật của clip trước) | Chữa tận gốc nguyên nhân 1 và 2 | Thử trước ~1 giờ |

A + B + C dùng được ngay với cách tạo clip hiện tại. D là hướng chữa tận gốc, nhưng phải thử trên Flow trước.

## 2. Số đo job 37

Tốc độ đo bằng luồng quang học (phân vị 98 độ dịch chuyển điểm ảnh giữa hai khung liền nhau). "Lần tốc độ
thường" là so với trung vị cả video. Hướng là véc-tơ dịch chuyển trung bình của vùng đang động nhất. Dấu
`+` theo trục dọc là xuống, `−` là lên.

### 2.1 Hướng chuyển động quanh 3 chỗ nối

| Chỗ nối | Giây | 4 khung trước nối (dọc) | Khung +3 đến +5 sau nối (dọc) | Kết luận |
|---|---|---|---|---|
| vào clip 3 | 6,6 | +0,2 … +0,9 (xuống) | −0,8 … −1,1 (lên) | đảo chiều |
| vào clip 4 | 14,3 | +0,3 … +0,9 (xuống) | −0,9 … −1,0 (lên) | đảo chiều |
| vào clip 5 | 22,0 | +0,5 … +0,8 (xuống) | −0,3 … −1,1 (lên) | đảo chiều |

Cả 3 chỗ nối đều cùng một kiểu: người mẫu đang hạ xuống thì bật lên lại trong khoảng 0,15 s. Ở chỗ nối thứ
nhất còn có một khung đứng hẳn (bước 0,0) ở khung +6.

### 2.2 Những con số khác

- Agent cắt đầu clip sau 5–8 khung ở cả 3 chỗ nối, đúng như dự đoán (đầu clip chạy 0,4–0,5 lần tốc độ thường).
- Bước làm đều nhịp: cắt 53 khung ở 9 "đoạn khựng" và nội suy 269/703 khung. Nhiều đoạn bị cắt nằm **giữa**
  clip (giây 3,1–4,1; 11,2; 15,9…), không phải ở chỗ nối.
- 11 khung lặp, ở các giây 3,5 · 6,9 · 7,0 · 12,6 · 13,5 · 14,8 · 21,3 · 21,4 · 25,8 · 26,0 · 27,0.
- Tốc độ trung bình theo từng 0,5 s dao động từ 0,58 đến 2,2 lần tốc độ thường. 5,3% thời gian chạy nhanh hơn
  1,6 lần.
- Chỉ có 2 khung nhảy lớn (hơn 2 lần các khung xung quanh), ở giây 2,4 và 26,2. Vậy cảm giác giật chủ yếu
  đến từ **đổi hướng và khựng nhỏ**, không phải từ những cú nhảy hình lớn.

## 3. Giải pháp chi tiết

### A. Sửa 3 lỗi rõ ràng (làm ngay)

**A1. Không bao giờ xuất một khung hai lần.** Trong `render.even_pace`, khi hai vị trí ra liên tiếp cùng rơi
vào một khung nguồn (do `PACE_SNAP`), khung sau phải lấy khung nội suy (`interp.nudge`) chứ không chép lại
khung trước. Sau khi xuất, kiểm lại: bước chuyển động dưới 0,15 lần trung vị thì đánh dấu và báo trong log.

**A2. Agent làm tệ hơn thì bỏ cách cắt của agent.** Trong `render.tune_seams`, so tốc độ chỗ nối sau khi cắt
theo agent với cách cắt cục bộ. Nếu agent cho kết quả xa mức 1,0 hơn, dùng cách cắt cục bộ và ghi lý do. Chỗ
nối thứ 3 của job 37 sẽ giữ 1,84 thay vì 2,42, và sau bước B còn thấp hơn nữa.

**A3. Chỉ cắt khựng quanh chỗ nối.** Cắt khung ở giữa clip làm động tác tự nhiên (dừng tay, gật đầu) bị
tăng tốc đột ngột. Giới hạn `stall_map` trong khoảng ±1 s quanh chỗ nối và đầu/cuối video. Giữa clip chỉ làm
đều nhịp nhẹ (giảm `PACE_SHIFT_MAX` từ 8 xuống khoảng 3 khung) để bỏ nhịp nhích 8 khung của Veo.

### B. Chọn điểm nối theo hướng và tốc độ

Hiện tại app chọn điểm nối theo **tốc độ** (một con số) và độ giống ảnh. Cần thêm **hướng**.

**B1. Đo véc-tơ chuyển động** ở 6 khung cuối clip trước và 6 khung đầu clip sau, tính riêng cho đầu, hai tay
và thân (điểm MediaPipe đã có sẵn trong `continuation.analyze`; nếu không có thì dùng luồng quang học theo
vùng).

**B2. Điểm phạt cho mỗi cặp (khung cuối A, khung đầu B):**

```
phạt = độ lệch ảnh
     + w_tốc_độ × |tốc độ A − tốc độ B| / tốc độ thường
     + w_hướng  × (1 − cos góc giữa hướng A và hướng B) × min(tốc độ A, tốc độ B) / tốc độ thường
```

Phần phạt hướng nhân với tốc độ nhỏ hơn, nên khi một bên gần đứng yên thì đổi hướng không bị phạt. Đúng như
mắt người: đổi hướng ở chỗ tay dừng thì nhìn tự nhiên, đổi hướng khi tay đang vung thì thấy giật.

**B3. Ưu tiên nối ở điểm lặng.** Khi chọn ảnh nối ở cuối clip trước (`analyze`), cộng điểm cho khung mà cả
đầu và hai tay đang chậm nhất (tay ở cuối một động tác), không chỉ khung "đang cử động đều". Clip sau bắt đầu
từ tư thế đứng yên. Veo khởi động chậm cũng không lộ, vì clip trước cũng vừa chậm lại ở đó.

Việc này **ngược** với prompt hiện tại ("tới khung cuối vẫn đang cử động đều, không chậm dần"). Cần sửa
prompt: "kết thúc mỗi động tác trọn vẹn, tay dừng nhẹ ở cuối động tác rồi mới bắt đầu động tác mới".

**B4. Cho agent xem hướng.** Thêm mũi tên hướng chuyển động lên từng ô của ảnh chỗ nối (`seam_agent.sheet`), và
thêm vào prompt: "không chọn cặp khung có hướng chuyển động ngược nhau khi cả hai đang động". Phạt ở B2 vẫn là
lớp chặn cuối cùng.

### C. Chuyển cảnh chồng hai clip có bù chuyển động

Hiện tại chỗ nối là **cắt thẳng** cộng 0–8 khung nội suy giữa đúng hai khung. Nội suy giữa hai khung chỉ đi
theo đường thẳng, nên không làm mềm được cú đổi hướng.

**Cách mới:**

1. Chọn đoạn chồng N khung (8–12, tức 0,3–0,5 s): N khung cuối của A và N khung đầu của B (sau khi bỏ phần
   khởi động chậm).
2. Với mỗi khung k trong đoạn chồng, tính trọng số `t = ease(k / N)` theo đường cong mềm (smoothstep).
3. Tính luồng quang học giữa A[k] và B[k]. Dịch cả hai về vị trí trung gian theo t rồi trộn: `t` gần 0 thì gần
   như toàn A, gần 1 thì toàn B. Hàm `Interpolator.between` đã làm đúng phép này cho hai khung, chỉ cần gọi
   cho từng cặp.
4. Vùng luồng quang học không tin được (tay che nhau, lệch quá lớn) thì lấy nguyên khung gần hơn (theo t) thay
   vì trộn, để tránh bóng mờ.

Nhờ vậy, vị trí và tốc độ chuyển dần từ chuyển động của A sang chuyển động của B trong 0,3–0,5 s, thay vì đổi
ngay trong một khung.

**Rủi ro:** trộn hai khung có thể làm mờ mặt (đã gặp ở job 29: độ nét 152 → 117). Giảm rủi ro bằng cách
trộn trong đoạn ngắn và dùng `nudge` (dịch không trộn) cho vùng mặt. Phải đo độ nét mặt trước và sau.

### D. Extend của Flow: chữa tận gốc

Nguyên nhân 1 và 2 đều do Veo chỉ thấy **một ảnh tĩnh**. Extend cho model đọc các khung cuối của clip trước
(theo Google, Veo đọc 24 khung, tức giây cuối; Omni đọc tới 10 s), nên nó biết người mẫu đang cử động về hướng
nào và tiếp tục đúng đà đó. Clip trả về là một video liền, không có chỗ nối phải tự ghép.

**Thông tin đang mâu thuẫn, phải thử thật:** tài liệu `docs/veo-noi-tiep-video.md` (19/12) ghi Veo 3.1 Lite
**không** có Extend. Trang hỗ trợ Flow tra ngày 21/12 lại liệt Extend trong các tính năng của **Veo 3.1 Lite**
(và ghi Veo 3.1 Fast, Quality không có). Có thể Google vừa cập nhật.

Thử trên Flow (khoảng 1 giờ, vài chục tín dụng):

1. Chọn một clip Lite → có nút Extend không.
2. Extend 1 lần với prompt chuyển động như hiện tại. Xem chỗ tiếp có liền đà không (đo hướng như mục 2.1).
3. File tải về là cả video hay chỉ phần mới.
4. Extend 3 lần liên tiếp: mặt có giữ được không (đo bằng `face_id` như job 35–37).

Nếu đạt, làm theo mục 4 và 8 của `docs/veo-noi-tiep-video.md` với Lite thay cho Omni. Khi đó A, B, C vẫn có
ích cho chỗ nối giữa các đoạn và chỗ loop.

## 4. Nghiệm thu

Chạy lại cùng ảnh của job 37 (cùng prompt, 30 s), so trước và sau theo các số đo dưới đây (script đo đặt
trong app, ghi vào `output_info`):

| Số đo | Job 37 | Mục tiêu |
|---|---|---|
| Chỗ nối đảo chiều khi đang động (cos < 0 và cả hai bên trên 0,6 lần tốc độ thường) | 3/3 | 0 |
| Tốc độ ở chỗ nối (lần tốc độ thường) | 0,61 / 0,76 / 2,42 | 0,7–1,5 |
| Khung lặp | 11 | 0 |
| Tốc độ trung bình theo 0,5 s | 0,58–2,2 | 0,7–1,6 |
| Độ nét mặt ở chỗ nối so với giữa clip | chưa đo | không giảm quá 10% |

Cuối cùng vẫn phải **xem bằng mắt** ở tốc độ thật. Số đo chỉ để biết đã sửa đúng chỗ.

## 5. Không nên làm

- Thêm nhiều khung nội suy hơn giữa hai khung để "chữa" đảo chiều. Nội suy chỉ đi đường thẳng, kéo dài nó ra
  chỉ biến cú giật thành đoạn trôi chậm rồi giật.
- Ép Veo "không khởi động chậm" bằng prompt. Đã thử, không có tác dụng. Bỏ phần đầu chậm hoặc nối ở điểm lặng
  sẽ chắc hơn.
- Làm đều nhịp mạnh cả video. Động tác tự nhiên có lúc nhanh lúc chậm; ép đều làm động tác trông máy móc và
  sinh khung lặp.

## 6. Cần bạn chốt

1. Làm A + B + C theo thứ tự (khoảng 3–4 ngày) hay thử D trên Flow trước?
2. Đồng ý đổi prompt từ "cử động đều tới cuối" sang "kết thúc động tác trọn vẹn, dừng nhẹ rồi mới chuyển"
   (bước B3)?

## 7. Kết quả triển khai (21/12)

Đã làm A, B và thử C. Kiểm bằng cách ghép lại đúng các clip của job 37 bằng code mới.

| Việc | Trạng thái | Kết quả đo |
|---|---|---|
| A1. Không xuất một khung nguồn hai lần, mỗi khung tiến ít nhất 0,35 khung nguồn | **Đã bật** | Job 37: khung lặp 11 → 0 |
| A2. Bỏ cách cắt của agent nếu kém cách cắt cục bộ | **Đã bật** | Job 37 chỗ nối thứ 3: agent 3,62 điểm, cục bộ 0,29 → giữ nguyên, không bỏ 8 khung |
| A3. Chỉ cắt khựng quanh chỗ nối | **Thử, không dùng** | Các đoạn đứng gần yên giữa clip ở lại, đúng chỗ nhìn "khựng" (tốc độ 0,5 s thấp nhất 0,58 → 0,45) |
| B1–B2. Chấm chỗ nối theo gia tốc (hướng và tốc độ) | **Đã bật** | Bắt được ca đảo chiều mà bước điểm ảnh vẫn nhỏ (test: 2,74 → 1,3 lần); chỗ tăng tốc gấp đôi bị chấm 3,5 so với 1,3 |
| B3. Prompt "làm trọn động tác, chậm lại rất ngắn rồi chuyển" | **Đã bật** | Chỉ có tác dụng với clip tạo mới |
| B4. Mũi tên hướng trên ảnh gửi agent | Chưa làm | Phép chấm cục bộ đã chặn được cách cắt tệ (A2) |
| C. Chồng hai clip có bù chuyển động | **Thử, không dùng** | Trộn vị trí của hai chuyển động lệch nhau làm tốc độ tụt rồi vọt (bước 4,4,3,3,2,1,1,1,3 thay vì 4,4,2,2,2); gia tốc lớn nhất không giảm |

Điều rút ra: ở job 37, ngay tại chỗ nối 1 và 2 chuyển động không đảo chiều (gia tốc 1,44 và 0,97 lần thường).
Cú bật lên nằm **bên trong clip Veo**, 3–4 khung sau chỗ nối. Bước ghép không sửa được phần này. Chỉ prompt mới
(B3) hoặc Extend (D), nơi Veo thấy được đà chuyển động của clip trước, mới chữa tận gốc.

Việc tiếp theo: tạo một job mới để xem prompt mới có giảm cú bật đầu clip không, và thử Extend trên Flow (mục D).

## 8. Lite nối tiếp và agent phân tích lại (21/12, sau job 41)

Job 41 dùng toàn Omni và nối tiếp suốt video. Kết quả là chỗ nối không liền và mặt trôi xa.

| | Lite (job 38, 39) | Omni (job 41) |
|---|---|---|
| Khung đầu lệch ảnh nối | 1,5–1,9 | 2,9–4,1 |
| Bước qua chỗ nối, so với chuyển động thường | 0,3–1,8 | tới 4,4 |
| Giống mặt gốc ở clip cuối | 0,30–0,67 | 0,26 |

Trong job 41, agent đề xuất 3 cách cắt và cả 3 bị bỏ vì làm chỗ nối xấu hơn. Lý do: agent chỉ thấy tốc độ ("x0.6")
trên ảnh 160 px. Nó cắt đoạn chậm, 10–17 khung, trong khi bước sau đã cắt đoạn chậm trên toàn video.

Năm thay đổi:

1. **Clip nối tiếp dùng Lite**, clip quay về ảnh gốc dùng Omni. Đây là mặc định trong giao diện và với akali.
   Clip quay về không bao giờ dùng Lite, vì Lite bỏ qua khung "Kết thúc".
2. **Agent tả động tác cho prompt clip sau** (`seam_agent.ask_anchor`). Agent xem khoảng 1,5 giây cuối clip và tả
   động tác đang làm dở, ví dụ tay bên nào, đi hướng nào, làm tiếp ra sao. Câu tả thay cho câu MediaPipe tả thô.
3. **Agent chọn ảnh nối**, trong cùng lượt gọi ở bước 2. Ứng viên là tối đa 4 khung có điểm không kém khung tốt
   nhất quá 1 điểm, cách nhau ít nhất 4 khung. Agent chỉ được hỏi khi clip đạt kiểm tra, không phải clip quay về
   và không phải clip cuối. Nếu khung agent chọn làm clip hỏng kiểm tra thì giữ khung tốt nhất.
4. **Agent chọn cách cắt chỗ nối trong các cách đã chấm** (`render.tune_seams` → `seam_agent.ask`). Mỗi chỗ nối có
   tối đa 4 cách, không kém cách tốt nhất quá (×1,25 + 0,25). Agent xem mỗi cách ở ảnh 200 px: 4 khung cuối, khung
   giữa đoạn nội suy, 4 khung đầu. Như vậy agent không chọn được cách làm chỗ nối xấu đi.
5. **Nối tiếp suốt video vẫn giữ mặt.** Clip sau quay về ảnh gốc bằng Omni rồi nối tiếp lại khi gặp một trong hai
   trường hợp:
   - mặt ở ảnh nối giống mặt gốc dưới max(0,3; clip đầu − 0,2),
   - ảnh nối hỏng mặt (há miệng, mặt dài).

   Trước đây, trường hợp ảnh nối hỏng mặt nhảy về ảnh gốc rồi nội suy, nên mặt bị "nắn".

Chi phí agy: mỗi clip nối tiếp thêm 1 lượt hỏi, effort `medium`. Mỗi lần ghép có 1 lượt hỏi chung cho mọi chỗ nối,
effort `low`. Hạn mức agy dùng chung với tài khoản. Có ô tắt agent trong giao diện, và khoá `seam_agent=false`
với akali.

## 9. Job 42 (21/12): chỗ nối sạch, mặt trôi trong clip

Sáu agent soi job 42 rồi được kiểm chéo. Chỗ nối không giật, không bóng mờ, không đổi màu. Video không ổn vì mặt bị
trôi bên trong clip. Clip 2 (Lite nối tiếp) chỉ còn giống mặt gốc 0,15–0,27, nhìn như người khác, mà vẫn được qua
kiểm tra: app chỉ so clip với khung đầu của chính nó, vốn đã trôi sẵn. Agent chọn cách cắt và chọn ảnh nối đều
không đổi được kết quả, vì nó luôn chọn đúng cách tốt nhất theo điểm.

Đã sửa:

| Việc | Cách làm |
|---|---|
| Sàn giống mặt gốc | Clip có giống mặt gốc dưới max(0,3; 0,6 × clip đầu) thì bị loại. Kiểm trên job 29–42: chỉ loại đúng clip trôi thật |
| Tạo bù cho clip trôi mặt | Clip tạo bù là Omni quay về ảnh gốc, không tạo lại Lite từ cùng ảnh nối |
| Quay về sớm | Ảnh nối có mặt dưới sàn + 0,15 thì clip sau quay về ngay, cả khi đang bật chu kỳ |
| Clip từ ảnh gốc | Chỉ loại khi vừa tụt quá 0,3 vừa xuống dưới 0,45. Job 42 clip 4 (0,83 → 0,51) trước bị loại oan |
| Ảnh nối | Phải nhận ra được mặt; khung không thấy mặt làm clip sau mất hết phép kiểm mặt |
| FACE_LINE | Cho cười hé răng, cấm há miệng rộng và nheo hay nhắm mắt. Trước đây câu này ngược với prompt "cười tươi hở răng" |
| Agent tả động tác | Chỉ tả chuyển động nhìn thấy, không đoán cử chỉ mới, không bảo đứng yên |
| Agent chọn cách cắt | Chỉ hỏi ở chỗ nối cần sửa |
| Thời lượng | Giới hạn phần cắt khựng để phần giãn còn bù được, rồi giãn tối đa 6% cho đủ mục tiêu. Job 42: 28,96 → 30,0 s |

Hai việc không sửa được bằng code:

- Mặt quá nhỏ trong khung (72–80 px, job 38 là 125 px), nên cả Lite lẫn Omni đều trôi mặt trong 8 giây.
- Ảnh gốc có tư thế và nụ cười khác với yêu cầu trong prompt.

## Nguồn

- Flow Help Center: [Google Flow models & supported features](https://support.google.com/flow/answer/16352836)
  (tra ngày 21/12/2026: Extend nằm trong danh sách tính năng của Veo 3.1 Lite).
- Flow FAQ: [labs.google/fx/tools/flow/faq](https://labs.google/fx/en-gb/tools/flow/faq) (Extend dùng 24
  khung cuối để nối liền cảnh; trang viết từ thời Veo 3).
- Google blog: [Introducing Veo 3.1 and advanced capabilities in Flow](https://blog.google/technology/ai/veo-updates-flow/).
- Số đo nội bộ: job 37 trong `uploads/veo/37/`; tài liệu trước `docs/veo-noi-tiep-video.md`.
