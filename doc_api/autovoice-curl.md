# AutoVoice — gọi tạo voice bằng curl

Các lệnh dưới đây gửi đúng request mà app gửi trong `latentsync/tts/autovoice.py`.

Thay hai chỗ sau trước khi chạy:

- `<AUTOVOICE_API_KEY>`: key thật, lấy trong `.env` hoặc tab Cấu hình TTS.
- `<VOICE_ID>`: mã giọng, lấy ở bước 1.

## 1. Lấy danh sách giọng

```bash
curl -sS "https://autovoice.vn/rest/tts/voices" \
  -H "X-API-Key: <AUTOVOICE_API_KEY>"
```

- App tự suy ra đường dẫn này từ URL tạo voice. Có thể đặt đường dẫn khác bằng `AUTOVOICE_VOICES_URL`.
- Mã giọng nằm ở trường `voiceId`. Tùy dạng dữ liệu trả về, nó có thể nằm ở `voice_id`, `code` hoặc `id`.

## 2. Tạo voice

```bash
curl -sS -X POST "https://autovoice.vn/rest/tts/synthesize" \
  -H "X-API-Key: <AUTOVOICE_API_KEY>" \
  -H "Content-Type: application/json" \
  --max-time 300 \
  -D headers.txt \
  -o response.bin \
  -w "HTTP %{http_code}  type=%{content_type}\n" \
  -d '{"text":"Xin chào, đây là thử nghiệm giọng đọc.","voiceId":"<VOICE_ID>","speed":1.2}'
```

| Trường | Ý nghĩa |
|---|---|
| `text` | Nội dung cần đọc, tối đa **5000 ký tự** mỗi lần gọi |
| `voiceId` | Mã giọng. App lấy từ job, nếu không có thì dùng `AUTOVOICE_DEFAULT_VOICE` |
| `speed` | Tốc độ đọc, mặc định 1.2 (`AUTOVOICE_SPEED` hoặc `TTS_SPEED`). Job akali có `params.tts_speed` thì dùng giá trị đó, trong khoảng 1.0–2.0 |

`--max-time 300` giống thời gian chờ mặc định của app (`AUTOVOICE_TIMEOUT`).

Nếu văn bản có dấu nháy hoặc xuống dòng, tạo body bằng `jq` rồi gửi file:

```bash
jq -n --arg t "$(cat noidung.txt)" --arg v "<VOICE_ID>" \
   '{text:$t, voiceId:$v, speed:1.2}' > body.json

curl -sS -X POST "https://autovoice.vn/rest/tts/synthesize" \
  -H "X-API-Key: <AUTOVOICE_API_KEY>" \
  -H "Content-Type: application/json" \
  --max-time 300 -D headers.txt -o response.bin \
  -w "HTTP %{http_code}  type=%{content_type}\n" \
  -d @body.json
```

## 3. Đọc kết quả trả về

Xem dòng `HTTP ... type=...` mà lệnh ở bước 2 in ra. Kết quả là một trong ba dạng dưới đây, và app kiểm tra theo đúng thứ tự này.

### a) Trả thẳng file âm thanh

Dấu hiệu: content-type là `audio/*`, `audio/mpeg` hoặc `application/octet-stream`. Khi đó `response.bin` chính là file âm thanh.

```bash
ffmpeg -y -i response.bin -ar 44100 -ac 1 out.wav
```

### b) Trả JSON có link âm thanh

Dấu hiệu: trong JSON có một link http chứa `.mp3`, `.wav` hoặc chữ `audio`. App tải link đó về với thời gian chờ 120 giây.

```bash
URL=$(jq -r '.. | strings | select(test("^http") and test("\\.mp3|\\.wav|audio"))' response.bin | head -1)
curl -sSL --max-time 120 "$URL" -o audio.mp3
ffmpeg -y -i audio.mp3 out.wav
```

### c) Trả JSON có âm thanh dạng base64

Dấu hiệu: một trong các trường `audio_base64`, `audioBase64`, `audioContent`, `audio_content`, `audio`, `data`, `content` chứa chuỗi base64.

```bash
jq -r '.audio_base64 // .audioBase64 // .audioContent // .audio_content // .audio // .data // .content' response.bin \
  | sed 's/^data:[^,]*,//' | base64 -d > audio.bin
ffmpeg -y -i audio.bin out.wav
```

## 4. Mã lỗi

| HTTP | Ý nghĩa | Cách app xử lý |
|---|---|---|
| 401 / 403 | Sai `AUTOVOICE_API_KEY` | Báo lỗi "Sai AUTOVOICE_API_KEY", không thử lại |
| 503 | Máy chủ AutoVoice đang bận | Thử lại tối đa 3 lần (`AUTOVOICE_503_RETRIES`). Chờ theo header `Retry-After` trong `headers.txt`, không có header thì chờ 5 giây |
| 4xx / 5xx khác | Lỗi request hoặc lỗi máy chủ | Báo lỗi. Trong lúc batch akali còn chạy, bridge cho các hàng voice lỗi chạy lại tối đa 3 vòng, mỗi vòng cách nhau 60 giây |

## 5. Biến môi trường app dùng

| Biến | Mặc định | Ghi chú |
|---|---|---|
| `AUTOVOICE_API_KEY` | (trống) | Bắt buộc |
| `AUTOVOICE_URL` | `https://autovoice.vn/rest/tts/synthesize` | URL tạo voice |
| `AUTOVOICE_VOICES_URL` | suy ra từ `AUTOVOICE_URL` | URL danh sách giọng |
| `AUTOVOICE_DEFAULT_VOICE` | (trống) | Giọng dùng khi job không ghi giọng |
| `AUTOVOICE_SPEED` / `TTS_SPEED` | 1.2 | Tốc độ đọc |
| `AUTOVOICE_TIMEOUT` | 300 | Giây, tối thiểu 30 |
| `AUTOVOICE_503_RETRIES` | 3 | Số lần thử lại khi gặp 503 |
