"""Chọn khung nối và mô tả chuyển động bằng MediaPipe Holistic trên CPU.

Nối tiếp nhiều clip làm lỗi tích tụ: mỗi clip bắt đầu từ khung cuối do Veo tạo ở clip trước. Đo trên một job
12 clip (18/12/2026): chữ "Veo" nhỏ ở góc bị Veo vẽ lại thành chữ to từ clip thứ 4; màu lệch tăng đều
(ΔE trung bình 0,8 ở clip 1 -> 47 ở clip 11, độ bão hoà +2,5 mỗi clip); sản phẩm cầm trên tay mất ở clip 11.
Vì vậy trước khi gửi khung nối cho Veo: xoá chữ Veo (clean_watermark) và đưa màu về ảnh gốc (prepare_next);
clip có khung cuối lệch xa ảnh gốc (drift > DRIFT_MAX) bị loại.

Loop: KHÔNG nhờ Veo quay về ảnh gốc. Thử khung "Kết thúc" = ảnh gốc (18/12, Veo 3.1 Lite): 6/6 clip cuối không
về ảnh gốc (lệch ~27,5, START_MAX = 3), mỗi lần mất 10 tín dụng. Thay vào đó khi ghép: cắt clip cuối ở khung
giống ảnh gốc nhất trong 3 s cuối (loop_cut) rồi nội suy optical flow về khung đầu (render, seam_frames).
"""
import os
from pathlib import Path

from . import assemble, quality

# Hình khác ảnh gốc (độ sáng đã chuẩn hoá nên không tính màu), 72x128. Job 18/12: clip 1: 0,12; clip 8 (còn
# sản phẩm): 0,48; clip 11 (mất sản phẩm): 0,64.
DRIFT_MAX = float(os.environ.get("VEO_DRIFT_MAX", "0.5"))
# Clip cuối: tìm điểm cắt trong chừng này giây cuối phần giữ; hơi ưu tiên cắt muộn (giữ nhiều chuyển động hơn).
LOOP_SEARCH_SECONDS = 3.0
LOOP_LATE_BONUS = 0.01  # điểm drift mỗi giây cắt sớm hơn
# Chữ "Veo" nhỏ ở góc dưới phải, khung 720p: cách mép phải 8–44 px, mép dưới 10–32 px (render.clean_green).
WATERMARK_BOX = (48, 36, 4, 6)  # trái, trên, phải, dưới (tính từ mép phải/dưới), có lề
# Giới hạn chỉnh màu: chỉ sửa trôi màu, không bẻ màu khi khung khác ảnh gốc vì nội dung đổi.
GAIN_RANGE = (0.75, 1.33)
SHIFT_MAX = 25.0


def anchor(path):
    return Path(path).with_suffix(".end.png")


def next_image(path):
    """Ảnh gửi Veo làm khung đầu của clip sau: khung nối đã xoá chữ Veo và chỉnh màu về ảnh gốc."""
    return Path(path).with_suffix(".next.png")


def first_frame(path):
    """Khung đầu của clip (đã xoá chữ Veo) -> `<clip>.first.png`: khung "Kết thúc" cho clip cuối, để source
    kết thúc đúng khung mở đầu và lặp lại liền mạch."""
    import cv2
    out = Path(path).with_suffix(".first.png")
    if not out.exists():
        cap = cv2.VideoCapture(str(path))
        ok, frame = cap.read()
        cap.release()
        if not ok:
            raise ValueError(f"Không đọc được khung đầu của {Path(path).name}")
        cv2.imwrite(str(out), clean_watermark(frame))
    return out


def clean_watermark(frame):
    """Xoá chữ "Veo" nhỏ ở góc dưới phải (inpaint). Không xoá thì Veo vẽ lại nó thành chữ to ở clip sau."""
    import cv2
    import numpy as np
    h, w = frame.shape[:2]
    scale = min(w, h) / 720
    left, top, right, bottom = (round(v * scale) for v in WATERMARK_BOX)
    mask = np.zeros((h, w), np.uint8)
    mask[h-top:h-bottom, w-left:w-right] = 255
    return cv2.inpaint(frame, mask, 5, cv2.INPAINT_TELEA)


def _lab_stats(frame):
    import cv2
    import numpy as np
    small = cv2.resize(frame, (90, 160), interpolation=cv2.INTER_AREA)
    lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB).astype(np.float32).reshape(-1, 3)
    return lab.mean(0), lab.std(0) + 1e-3


def color_transfer(frame, reference):
    """(gain, shift) theo từng kênh LAB để màu `frame` về màu `reference` (có giới hạn)."""
    import numpy as np
    mu, sd = _lab_stats(frame)
    mu_r, sd_r = _lab_stats(reference)
    gain = np.clip(sd_r / sd, *GAIN_RANGE)
    # Màu trung bình sau khi chỉnh = của ảnh gốc, nhưng dịch tối đa SHIFT_MAX mỗi kênh.
    moved = np.clip(mu_r - mu, -SHIFT_MAX, SHIFT_MAX)
    return gain, mu + moved - gain * mu


def apply_transfer(frame, gain, shift, t=1.0):
    """Áp (gain, shift) với cường độ t (0 = giữ nguyên, 1 = đủ)."""
    import cv2
    import numpy as np
    if t <= 0:
        return frame
    g = 1 + t * (np.asarray(gain) - 1)
    b = t * np.asarray(shift)
    lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB).astype(np.float32)
    lab = lab * g + b
    return cv2.cvtColor(np.clip(lab, 0, 255).astype(np.uint8), cv2.COLOR_LAB2BGR)


def mix_transfer(start, end, t):
    """(gain, shift) đi dần từ `start` (t=0) tới `end` (t=1); None = giữ nguyên màu."""
    import numpy as np
    g0, b0 = start if start is not None else (1.0, 0.0)
    g1, b1 = end if end is not None else (1.0, 0.0)
    return (np.asarray(g0) + t * (np.asarray(g1) - np.asarray(g0)),
            np.asarray(b0) + t * (np.asarray(b1) - np.asarray(b0)))


def read_image(path, size=None):
    """Ảnh (hoặc khung đầu video) dạng BGR, đổi cỡ nếu cần."""
    import cv2
    img = cv2.imread(str(path))
    if img is None:
        cap = cv2.VideoCapture(str(path))
        ok, img = cap.read()
        cap.release()
        if not ok:
            raise assemble.AssembleError(f"Không đọc được ảnh {Path(path).name}")
    if size and (img.shape[1], img.shape[0]) != tuple(size):
        img = cv2.resize(img, tuple(size), interpolation=cv2.INTER_AREA)
    return img


def drift(frame, reference):
    """Hình khác ảnh gốc bao nhiêu (tư thế, vị trí, sản phẩm), không tính màu: độ sáng chuẩn hoá, 72x128."""
    import cv2
    import numpy as np

    def norm(img):
        lum = cv2.cvtColor(cv2.resize(img, (72, 128), interpolation=cv2.INTER_AREA),
                           cv2.COLOR_BGR2LAB)[..., 0].astype(np.float32)
        return (lum - lum.mean()) / (lum.std() + 1e-6)
    return float(np.abs(norm(frame) - norm(reference)).mean())


# Neo vị trí: người mẫu trôi dần trong khung (job 18/12: vai lệch +13 px ở clip 1 -> +40 px ở clip 5-8, cỡ người
# giữ 0,96-1,0). Chỉ dịch (và co giãn nhẹ) cả khung, giới hạn để không kéo sai khi đo nhầm tư thế.
MOVE_MAX = 0.12      # dịch tối đa, theo cạnh ngắn của khung
SCALE_RANGE = (0.9, 1.1)
MOVE_GAIN_MIN = 0.01   # phép dịch phải giảm độ lệch ít nhất chừng này mới dùng


def _body(frame):
    """(tâm thân, chiều dài thân) theo vai + hông (MediaPipe Pose, ảnh tĩnh); None nếu không thấy người."""
    import cv2
    import mediapipe as mp
    import numpy as np
    h, w = frame.shape[:2]
    small = cv2.resize(frame, (round(w * 512 / max(w, h)), round(h * 512 / max(w, h))))
    with mp.solutions.pose.Pose(static_image_mode=True) as pose:
        r = pose.process(cv2.cvtColor(small, cv2.COLOR_BGR2RGB)).pose_landmarks
    if not r:
        return None
    pts = [r.landmark[k] for k in (11, 12, 23, 24)]
    if min(p.visibility for p in pts) < 0.5:
        return None
    xy = np.array([[p.x * w, p.y * h] for p in pts])
    shoulders, hips = xy[:2].mean(0), xy[2:].mean(0)
    return (shoulders + hips) / 2, float(np.linalg.norm(shoulders - hips))


def body_transform(frame, reference):
    """Ma trận 2x3 đưa người trong `frame` về đúng vị trí/cỡ trong `reference` (cùng kích thước khung với `frame`);
    None nếu không đo được người ở một trong hai ảnh."""
    import numpy as np
    h, w = frame.shape[:2]
    a = _body(frame)
    b = _body(read_image(reference, (w, h)))
    if a is None or b is None or a[1] < 1:
        return None
    scale = float(np.clip(b[1] / a[1], *SCALE_RANGE))
    # Tâm thân dịch từ a[0] tới b[0] (giới hạn); co giãn quanh tâm thân.
    target = a[0] + np.clip(b[0] - a[0], -MOVE_MAX * min(w, h), MOVE_MAX * min(w, h))
    offset = target - scale * a[0]
    matrix = np.array([[scale, 0, offset[0]], [0, scale, offset[1]]], np.float32)
    # Chỉ dùng khi thật sự đưa khung về gần ảnh gốc hơn. Người bị che (ngồi sau bàn: không thấy hông) làm
    # MediaPipe đoán sai thân -> dịch cả khung (cả nền đứng yên) ra xa ảnh gốc, clip tốt bị loại oan (job 3).
    ref = read_image(reference, (w, h))
    if drift(apply_move(frame, matrix), ref) >= drift(frame, ref) - MOVE_GAIN_MIN:
        return None
    return matrix


def apply_move(frame, matrix, t=1.0):
    """Áp ma trận dịch/co giãn với cường độ t (0 = giữ nguyên, 1 = đủ)."""
    import cv2
    import numpy as np
    if matrix is None or t <= 0:
        return frame
    m = np.float32([[1, 0, 0], [0, 1, 0]]) + t * (np.asarray(matrix, np.float32) - np.float32([[1, 0, 0], [0, 1, 0]]))
    h, w = frame.shape[:2]
    return cv2.warpAffine(frame, m, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def prepare_next(clip_path, reference):
    """Khung nối của clip -> ảnh khung đầu cho clip sau (next_image): xoá chữ Veo, đưa người về đúng vị trí và
    màu về ảnh gốc. Không làm mờ/làm nét: Veo giữ độ nét của ảnh đầu vào, nên mỗi lần làm mờ ảnh nối (thử ở
    job 10: chuẩn hoá chi tiết theo cả khung) cộng dồn qua các clip — mặt nét 281 ở clip 1 còn 65 ở clip 8."""
    import cv2
    frame = read_image(anchor(clip_path))
    gain, shift = color_transfer(frame, read_image(reference))
    out = apply_transfer(apply_move(clean_watermark(frame), body_transform(frame, reference)), gain, shift)
    path = next_image(clip_path)
    if not cv2.imwrite(str(path), out):
        raise assemble.AssembleError("Không lưu được ảnh nối đã xử lý.")
    return path


def motion(vector, scale):
    import numpy as np
    x, y = vector
    if not np.isfinite(vector).all():
        return "giữ tư thế như trong ảnh"
    if np.linalg.norm(vector) < scale * .006:
        return "gần như đứng yên"
    if abs(x) > abs(y):
        return "đang dịch nhẹ sang " + ("phải" if x > 0 else "trái") + " khung hình"
    return "đang dịch nhẹ " + ("lên trên" if y < 0 else "xuống dưới")


def describe(points, scale):
    import numpy as np
    delta = points[-2:].mean(axis=0) - points[:2].mean(axis=0)
    head = motion(delta[0], scale)
    hands = motion(delta[1:].mean(axis=0), scale)
    if np.isfinite(delta[1:]).all() and delta[1] @ delta[2] < 0:
        hands = "tiếp tục cử động nhẹ theo tư thế hiện tại"
    return (f"Tiếp nối từ đúng tư thế trong ảnh đầu vào. Đầu người mẫu {head}, hai tay {hands}. "
            "Duy trì đà chuyển động này, không đặt lại tư thế hay đổi góc máy. "
            "Cuối đoạn giảm tốc tự nhiên, mắt mở, giữ nguyên đạo cụ nếu có. " + KEEP_LINE)


# Thêm vào mọi prompt nối tiếp: những gì không được trôi qua các clip.
KEEP_LINE = ("Giữ nguyên góc máy, khoảng cách và khung hình như ảnh đầu vào. Người mẫu ở yên đúng chỗ như ảnh "
             "đầu vào: không nhoài người, không cúi hay tiến lại gần máy quay, không lùi xa; cỡ người và khuôn mặt "
             "trong khung giữ đúng như ảnh đầu vào, khuôn mặt luôn sắc nét. Giữ đúng màu sắc của người mẫu, "
             "trang phục và sản phẩm như ảnh gốc, không làm màu đậm hay nhạt đi. Sản phẩm đang cầm luôn ở trên tay "
             "trong suốt đoạn: đúng sản phẩm đó, không biến mất, không bị che hết, không đổi sang sản phẩm khác. "
             "Không thêm chữ, logo hay hình mờ.")

FINAL_LINE = ("Đây là đoạn cuối: chuyển động chậm dần và kết thúc đúng như ảnh khung kết thúc (cùng tư thế, vị trí, "
              "cỡ người mẫu, trang phục và sản phẩm), để video lặp lại liền mạch.")


def analyze(path, reference, check_cancel, original=None):
    """Kiểm một clip nối tiếp. `reference` = ảnh đã gửi làm khung đầu; `original` = ảnh gốc của job."""
    import cv2
    import mediapipe as mp
    import numpy as np

    info = assemble.probe(path)
    fps = info["fps"]
    if fps != 24:
        raise assemble.AssembleError(f"Nối tiếp cần clip Veo 24 FPS, nhận được {fps} FPS.")
    size = quality.small_size(info["width"], info["height"])
    start = quality.diff(quality.first_frame(path, size), quality.first_frame(reference, size))
    steps = quality.frame_steps(path, size)
    n = len(steps) + 1
    if n < 24:
        raise assemble.AssembleError("Clip Veo quá ngắn để phân tích.")
    # Giữ 12 khung khởi động bộ theo dõi trước cửa sổ 24 khung cuối.
    cap = cv2.VideoCapture(str(path))
    cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, n - 36))
    frames, points = [], []
    scale = 512 / max(info["width"], info["height"])
    w, h = round(info["width"] * scale), round(info["height"] * scale)
    try:
        with mp.solutions.holistic.Holistic() as model:
            for i in range(min(n, 36)):
                if i % 12 == 0:
                    check_cancel()
                ok, frame = cap.read()
                if not ok:
                    raise assemble.AssembleError("Không đọc được khung cuối clip Veo.")
                small = cv2.resize(frame, (w, h))
                r = model.process(cv2.cvtColor(small, cv2.COLOR_BGR2RGB))
                landmarks = [r.face_landmarks.landmark[1] if r.face_landmarks else None]
                for k in (15, 16):
                    wrist = r.pose_landmarks.landmark[k] if r.pose_landmarks else None
                    landmarks.append(wrist if wrist and wrist.visibility >= .5 else None)
                points.append([[p.x*w, p.y*h] if p else [np.nan, np.nan] for p in landmarks])
                frames.append(frame)
    finally:
        cap.release()
    a = np.array(points[-24:])
    pixels = np.array(steps[-23:])
    speed = np.linalg.norm(a[3:] - a[:-3], axis=2).max(axis=1)
    valid = np.isfinite(speed)
    typical = max(.01, np.median(speed[valid])) if valid.any() else 1
    baseline = max(.01, np.median(pixels))
    candidates = [j for j in range(6, 24) if np.isfinite(a[j-6:j+1]).all()]
    # Ưu tiên khung muộn. Khi mất dấu tay hoặc mặt, chỉ dùng chuyển động ảnh.
    def cost(j):
        tracking = speed[j-3] / typical if candidates else 0
        return tracking + pixels[j-3:j].mean()/baseline + (23-j)/24

    j = min(candidates or range(6, 24), key=cost)
    keep = n - 23 + j
    peak, at, med, problem = quality.judge_steps(steps[:keep-1], fps)
    if start > quality.START_MAX:
        problem = f"Khung đầu lệch ảnh nối ({start:.1f})"
    # Đo sau khi neo vị trí (prepare_next/render tự đưa người về chỗ cũ): chỉ loại clip sai tư thế/sản phẩm.
    gone = drift(apply_move(frames[j-24], body_transform(frames[j-24], original)),
                 read_image(original)) if original else 0.0
    if problem is None and gone > DRIFT_MAX:
        problem = (f"Lệch xa ảnh gốc ({gone:.2f}): mất hoặc đổi sản phẩm, đổi tư thế hay góc máy")
    if not cv2.imwrite(str(anchor(path)), frames[j-24]):
        raise assemble.AssembleError("Không lưu được ảnh nối.")
    return {"ok": problem is None, "problem": problem, "start": round(start, 2),
            "jump": round(peak, 2), "jump_at": at, "motion": round(med, 2),
            "keep_frames": keep, "tracking": bool(candidates), "drift": round(gone, 3),
            "next_prompt": describe(a[j-6:j+1], min(w, h))}


# Chế độ "từ ảnh gốc": mọi clip bắt đầu đúng ảnh gốc (khung đầu clip Veo = ảnh gửi vào), không clip nào kế thừa
# lỗi của clip trước. Đo 18/12 (job 10, 11, clip 1 Veo 3.1 Lite từ ảnh gốc): suốt 8 giây người mẫu chỉ lệch
# 0,17-0,19 so với ảnh gốc, trong khi nối tiếp 8 clip thì khung cuối lệch 0,40-0,43 (mặt đổi người, nền nhiễu).
# Mỗi clip được cắt ở khung giống ảnh gốc nhất từ giây ANCHOR_EARLIEST, rồi nội suy sang khung đầu clip sau.
ANCHOR_EARLIEST = 5.0
ANCHOR_CLIP_SECONDS = 7.5   # ước tính mỗi clip góp: cắt quanh giây 7 + đoạn nội suy 0,5 s
ANCHOR_DRIFT_MAX = float(os.environ.get("VEO_ANCHOR_DRIFT_MAX", "0.3"))

ANCHOR_LINE = ("Video bắt đầu đúng như ảnh đầu vào. Cuối đoạn chuyển động chậm dần và trở về gần đúng tư thế, vị "
               "trí, hướng nhìn và vị trí hai tay như ảnh đầu vào. ")
ANCHOR_MOTIONS = (
    "Trong đoạn này người mẫu chủ yếu cười tươi và gật đầu rất nhẹ.",
    "Trong đoạn này người mẫu nghiêng đầu rất nhẹ sang một bên rồi trở lại.",
    "Trong đoạn này hai tay đưa nhẹ sang một bên vài centimet rồi trở lại vị trí cũ.",
    "Trong đoạn này người mẫu chớp mắt tự nhiên, hít thở nhẹ và mỉm cười thân thiện.",
)


def anchor_hint(index):
    """Dòng thêm vào prompt lượt thứ `index` (0, 1, …) của chế độ từ ảnh gốc: về lại tư thế ảnh gốc, chuyển động
    đổi theo lượt để các đoạn không giống hệt nhau."""
    return ANCHOR_LINE + ANCHOR_MOTIONS[index % len(ANCHOR_MOTIONS)] + " " + KEEP_LINE


def anchor_check(path, original, check_cancel):
    """Kiểm một clip của chế độ từ ảnh gốc và chọn điểm cắt: khung (từ giây ANCHOR_EARLIEST) giống ảnh gốc nhất.
    Lưu khung đó làm ảnh nối (anchor) để chỉnh màu khi ghép."""
    import cv2

    info = assemble.probe(path)
    fps = info["fps"]
    if fps != 24:
        raise assemble.AssembleError(f"Chế độ từ ảnh gốc cần clip Veo 24 FPS, nhận được {fps} FPS.")
    size = quality.small_size(info["width"], info["height"])
    start = quality.diff(quality.first_frame(path, size), quality.first_frame(original, size))
    ref = read_image(original, (info["width"], info["height"]))
    lo = int(ANCHOR_EARLIEST * fps)
    cap = cv2.VideoCapture(str(path))
    best, count, last = (float("inf"), None, None), 0, None
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            count += 1
            if count % 48 == 0:
                check_cancel()
            if count >= lo:
                d = drift(frame, ref)
                score = d - LOOP_LATE_BONUS * count / fps  # hơi ưu tiên khung muộn: clip dài hơn, ít clip hơn
                if score < best[0]:
                    best, last = (score, count, d), frame
    finally:
        cap.release()
    if best[1] is None:
        raise assemble.AssembleError("Clip Veo quá ngắn để phân tích.")
    _, keep, gone = best
    steps = quality.frame_steps(path, size)
    peak, at, med, problem = quality.judge_steps(steps[:keep-1], fps)
    if start > quality.START_MAX:
        problem = f"Khung đầu lệch ảnh gốc ({start:.1f})"
    elif problem is None and gone > ANCHOR_DRIFT_MAX:
        problem = f"Không trở về gần ảnh gốc (lệch {gone:.2f}), chỗ nối sẽ trông như biến hình"
    if not cv2.imwrite(str(anchor(path)), last):
        raise assemble.AssembleError("Không lưu được ảnh nối.")
    return {"ok": problem is None, "problem": problem, "start": round(start, 2), "jump": round(peak, 2),
            "jump_at": at, "motion": round(med, 2), "keep_frames": keep, "drift": round(gone, 3)}


def loop_cut(path, original, keep, fps=24, move=None):
    """Điểm cắt clip cuối để loop: số khung giữ (trong LOOP_SEARCH_SECONDS cuối phần `keep`) mà khung cuối giống
    ảnh gốc nhất (sau khi neo vị trí bằng `move`). Trả về (số khung giữ, drift của khung đó)."""
    import cv2
    ref = read_image(original)
    lo = max(2, keep - int(LOOP_SEARCH_SECONDS * fps))
    cap = cv2.VideoCapture(str(path))
    cap.set(cv2.CAP_PROP_POS_FRAMES, lo - 1)
    best = (float("inf"), keep, None)
    try:
        for count in range(lo, keep + 1):
            ok, frame = cap.read()
            if not ok:
                break
            d = drift(apply_move(frame, move), ref)
            score = d + LOOP_LATE_BONUS * (keep - count) / fps
            if score < best[0]:
                best = (score, count, d)
    finally:
        cap.release()
    return best[1], best[2]


def restore_anchor(path, keep):
    """Phục hồi ảnh nối đã mất mà không thay đổi khung đã chọn."""
    import cv2
    cap = cv2.VideoCapture(str(path))
    try:
        cap.set(cv2.CAP_PROP_POS_FRAMES, keep-1)
        ok, frame = cap.read()
        if not ok or not cv2.imwrite(str(anchor(path)), frame):
            raise assemble.AssembleError("Không phục hồi được ảnh cuối clip.")
    finally:
        cap.release()


def hybrid_turn(path, steps, fps, earliest, check_cancel):
    """Kết hợp độ dịch chuyển lớn nhất của người với thay đổi của toàn ảnh."""
    import cv2
    import mediapipe as mp
    import numpy as np

    n = len(steps) + 1
    lo = max(4, round(earliest * fps) - 1)
    if lo >= n-4:
        return None
    cap = cv2.VideoCapture(str(path))
    first = max(0, lo-16)
    cap.set(cv2.CAP_PROP_POS_FRAMES, first)
    points = []
    try:
        with mp.solutions.holistic.Holistic() as model:
            for i in range(first, n):
                if (i-first) % 12 == 0:
                    check_cancel()
                ok, frame = cap.read()
                if not ok:
                    return None
                scale = 512 / max(frame.shape[:2])
                rgb = cv2.cvtColor(cv2.resize(frame, None, fx=scale, fy=scale), cv2.COLOR_BGR2RGB)
                r = model.process(rgb)
                row = []
                for obj, ids in [(r.face_landmarks, (1, 33, 263, 152, 10)),
                                 (r.pose_landmarks, (11, 12, 13, 14, 15, 16)),
                                 (r.left_hand_landmarks, (0, 5, 9, 13, 17)),
                                 (r.right_hand_landmarks, (0, 5, 9, 13, 17))]:
                    for idx in ids:
                        p = obj.landmark[idx] if obj else None
                        if p and (obj is not r.pose_landmarks or p.visibility >= .5):
                            row.append([p.x * rgb.shape[1], p.y * rgb.shape[0]])
                        else:
                            row.append([np.nan, np.nan])
                points.append(row)
    finally:
        cap.release()
    a = np.asarray(points)
    delta = np.ma.masked_invalid(np.linalg.norm(a[4:] - a[:-4], axis=2)/4)
    groups = [(0, 5), (5, 7), (7, 9), (9, 10), (10, 11), (11, 16), (16, 21)]
    speeds = []
    for start, stop in groups:
        v = np.ma.median(delta[:, start:stop], axis=1)
        if v.count() > len(v)/2:
            speeds.append(v.filled(np.ma.median(v)))
    if not speeds:
        return None
    score = np.convolve(np.max(speeds, axis=0), np.ones(5)/5, mode="valid")
    before = np.convolve(steps[first:], [.4, .3, .2, .1], mode="valid")[:len(score)]
    cost = score/max(.01, np.median(score)) + before/max(.01, np.median(before))
    return min(range(lo, n-4), key=lambda j: cost[j-first-4]/(j+1)) + 1
