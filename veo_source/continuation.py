"""Chọn khung nối và mô tả chuyển động bằng MediaPipe Holistic trên CPU.

Nối tiếp nhiều clip làm lỗi tích tụ: mỗi clip bắt đầu từ khung cuối do Veo tạo ở clip trước. Đo trên một job
12 clip (18/12/2026): chữ "Veo" nhỏ ở góc bị Veo vẽ lại thành chữ to từ clip thứ 4; màu lệch tăng đều
(ΔE trung bình 0,8 ở clip 1 -> 47 ở clip 11, độ bão hoà +2,5 mỗi clip); sản phẩm cầm trên tay mất ở clip 11.
Vì vậy trước khi gửi khung nối cho Veo: xoá chữ Veo (clean_watermark) và đưa màu về ảnh gốc (prepare_next);
clip có khung cuối lệch xa ảnh gốc (drift > DRIFT_MAX) bị loại.

Quay về ảnh gốc (chu kỳ, settings["reset_every"]): Veo 3.1 Lite bỏ qua khung "Kết thúc" (18/12: 6/6 clip không về
ảnh gốc, lệch ~27,5, START_MAX = 3), nên clip quay về dùng Omni và được cắt ở khung giống ảnh gốc nhất trong 3 s
cuối (return_cut). Video không lặp lại về khung đầu.
"""
import os
from pathlib import Path

from . import assemble, face_id, quality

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
    # Lanczos: dịch lẻ điểm ảnh + phóng ~2% bằng bilinear làm mặt mờ gần một nửa (job 20: độ nét 102 -> 56; Lanczos
    # 92). Ảnh nối mờ thì Veo giữ nguyên độ mờ đó cho cả clip sau, nên cả chuỗi mờ theo từ clip 2.
    return cv2.warpAffine(frame, m, (w, h), flags=cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REPLICATE)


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


# Sửa ảnh nối bằng Nano Banana (tạo ảnh trên Flow, 0 tín dụng 12/2026): ảnh 1 = ảnh nối đã xử lý (prepare_next),
# ảnh 2 = ảnh gốc. Thử 19/12 trên job 17 (khung cuối clip 13, mặt đã trôi thành người khác): prompt "chỉ sửa, giữ
# nguyên bố cục" giữ đúng tư thế/vị trí (lệch ảnh nối 0,022, ngang khung đầu Veo) và đưa mặt về đúng người mẫu, độ nét
# mặt 39 -> 114. Prompt "vẽ lại theo ảnh 2" thì đổi cả bố cục (lệch 0,25: chỗ nối sẽ biến hình) -> không dùng.
REGEN_PROMPT = (
    "Edit image 1 only. Keep image 1 pixel-aligned: the exact same pose, hands, arms, head angle, body size, body "
    "position, the position and size of any product or object, framing and crop. Do not move, resize or redraw the "
    "layout. Only restore details to match image 2: the person's face and identity, hair, skin tone, sharpness, "
    "clothing texture, product details and colours. Mouth gently closed with the lips together and a relaxed jaw, and "
    "the exact face shape and proportions of image 2 (face length, jaw and chin). Keep the same background as image "
    "2. Photorealistic, no text.")
# Lượt thử lại: Nano Banana hay trả về gần nguyên ảnh 2 (lệch ảnh gốc ~0,02, bố cục lệch 0,10-0,28: job 20 cả 4 lần,
# job 23 clip 1, job 27 clip 3) thay vì sửa ảnh 1.
REGEN_RETRY_LINE = (
    " Image 2 is only a reference for identity and colours: do not return image 2 or its pose. The result must "
    "overlay image 1 exactly, with the arms, hands, head and product exactly where they are in image 1.")
REGEN_MOUTH_LINE = (
    " The mouth in the result must be closed: lips together, no teeth showing, relaxed jaw, the same face length as "
    "image 2.")
REGEN_TRIES = 2
REGEN_FACE_WORSE = 0.02  # ảnh sửa được kém giống mặt gốc hơn ảnh nối cũ tối đa chừng này
REGEN_LAYOUT_MAX = float(os.environ.get("VEO_REGEN_LAYOUT_MAX", "0.06"))   # lệch ảnh nối tối đa (bố cục giữ nguyên)
REGEN_WORSE_MAX = 0.03   # được lệch ảnh gốc hơn ảnh nối cũ tối đa chừng này


# Ảnh nối (khung đầu clip sau) vẫn há miệng / mặt dài hơn ảnh gốc sau khi sửa: clip sau bắt đầu lại từ ảnh gốc (nội suy
# chỗ nối) thay vì kế thừa mặt dài. Đo job 31: ảnh nối há 0,11-0,16 (ảnh gốc 0,03), dài/rộng mặt 1,31 (gốc 1,28).
START_MOUTH_MAX = 0.08      # độ há miệng tối đa của ảnh nối (hoặc ảnh gốc + 0,05 nếu ảnh gốc đang nói)
START_FACE_LONG_MAX = 0.025  # mặt dài/rộng hơn ảnh gốc tối đa chừng này (tỉ lệ): 1,28 -> 1,312
_shape_cache = {}


def face_shape(image):
    """{"mouth": độ há miệng, "length": dài/rộng mặt (trán 10 - cằm 152 / gò má 234 - 454)} của ảnh (đường dẫn hoặc
    mảng BGR) theo lưới mặt MediaPipe; None nếu không thấy mặt."""
    import cv2
    import mediapipe as mp
    import numpy as np
    key = None
    if isinstance(image, (str, Path)):
        key = (str(image), Path(image).stat().st_mtime)
        if key in _shape_cache:
            return _shape_cache[key]
        image = read_image(image)
    h, w = image.shape[:2]
    scale = 1280 / max(h, w)
    small = cv2.resize(image, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
    sh, sw = small.shape[:2]
    with mp.solutions.face_mesh.FaceMesh(static_image_mode=True) as mesh:
        r = mesh.process(cv2.cvtColor(small, cv2.COLOR_BGR2RGB)).multi_face_landmarks
    shape = None
    if r:
        p = np.array([[q.x * sw, q.y * sh] for q in r[0].landmark])
        width = np.linalg.norm(p[234] - p[454])
        if width > 1:
            shape = {"mouth": round(mouth_open(r[0], sw, sh), 3),
                     "length": round(float(np.linalg.norm(p[10] - p[152]) / width), 3)}
    if key:
        _shape_cache[key] = shape
    return shape


def start_face_problem(image, original):
    """Ảnh nối `image` có mặt khác dáng ảnh gốc (đang há miệng / mặt dài hơn)? Trả về lý do hoặc None (đạt, hoặc không
    đo được mặt / đọc được ảnh ở một trong hai ảnh: không làm hỏng job vì bước kiểm này)."""
    try:
        got, ref = face_shape(image), face_shape(original)
    except Exception:
        return None
    if got is None or ref is None:
        return None
    limit = max(START_MOUTH_MAX, ref["mouth"] + 0.05)
    if got["mouth"] > limit:
        return f"miệng đang há {got['mouth']:.2f} (ảnh gốc {ref['mouth']:.2f})"
    if got["length"] > ref["length"] * (1 + START_FACE_LONG_MAX):
        return f"mặt dài {got['length']:.3f} (ảnh gốc {ref['length']:.3f})"
    return None


def regen_name(path):
    """Ảnh nối đã sửa bằng Nano Banana của clip `path` (clip_03.mp4 -> clip_03.regen.png)."""
    path = Path(path)
    return path.with_name(path.stem + ".regen.png")


def regen_check(raw, prepared, original, out):
    """Kiểm ảnh Nano Banana `raw` so với ảnh nối `prepared`: đổi về đúng cỡ ảnh nối, lưu vào `out` nếu đạt.
    Trả về (đạt, {"layout": lệch ảnh nối, "drift": lệch ảnh gốc, "before": lệch ảnh gốc của ảnh nối cũ,
    "face"/"face_before": điểm giống mặt gốc của ảnh sửa / ảnh nối cũ (khi bố cục đạt)})."""
    import cv2
    base = read_image(prepared)
    h, w = base.shape[:2]
    img = cv2.imread(str(raw))
    if img is None:
        return False, {"problem": "không đọc được ảnh"}
    img = cv2.resize(img, (w, h), interpolation=cv2.INTER_AREA)
    ref = read_image(original, (w, h))
    info = {"layout": round(drift(img, base), 3), "drift": round(drift(img, ref), 3),
            "before": round(drift(base, ref), 3)}
    ok = info["layout"] <= REGEN_LAYOUT_MAX and info["drift"] <= info["before"] + REGEN_WORSE_MAX
    if ok:  # chỉ chấm mặt khi bố cục đạt (mỗi lần ~0,4 s)
        info["face"], info["face_before"] = face_id.similarity(img, original), face_id.similarity(base, original)
        if None not in (info["face"], info["face_before"]):
            ok = info["face"] >= info["face_before"] - REGEN_FACE_WORSE
    if ok:  # Nano Banana giữ nguyên miệng há của ảnh nối: chưa khép thì sửa lại (lượt sau nhắc mạnh hơn)
        info["face_shape"] = face_shape(img)
        problem = start_face_problem(img, original)
        if problem:
            ok, info["problem"] = False, problem
    if ok:  # màu Nano Banana tự chọn (job 31: nền bão hoà 167 so với 159 ảnh gốc) -> về màu ảnh gốc như prepare_next
        img = apply_transfer(img, *color_transfer(img, ref))
    if ok and not cv2.imwrite(str(out), img):
        raise assemble.AssembleError("Không lưu được ảnh nối đã sửa.")
    return ok, info


def _first(path):
    import cv2
    cap = cv2.VideoCapture(str(path))
    try:
        ok, frame = cap.read()
    finally:
        cap.release()
    if not ok:
        raise assemble.AssembleError(f"Không đọc được khung đầu của {Path(path).name}")
    return frame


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


def continue_prompt(movement):
    """Đoạn đầu prompt clip nối tiếp: `movement` = câu tả động tác đang làm dở ở ảnh nối."""
    return (f"Tiếp nối từ đúng tư thế trong ảnh đầu vào. {movement} "
            "Duy trì đà chuyển động này, không đặt lại tư thế hay đổi góc máy. "
            "Mắt mở, giữ nguyên đạo cụ nếu có. " + KEEP_LINE)


def describe(points, scale):
    """Tả thô động tác từ điểm MediaPipe (mũi, hai cổ tay) — dùng khi không có agent (seam_agent.ask_anchor)."""
    import numpy as np
    delta = points[-2:].mean(axis=0) - points[:2].mean(axis=0)
    head = motion(delta[0], scale)
    hands = motion(delta[1:].mean(axis=0), scale)
    if np.isfinite(delta[1:]).all() and delta[1] @ delta[2] < 0:
        hands = "tiếp tục cử động nhẹ theo tư thế hiện tại"
    return continue_prompt(f"Đầu người mẫu {head}, hai tay {hands}.")


# Ảnh nối do agent chọn (advisor của analyze): tới ANCHOR_OPTIONS khung ứng viên, cách nhau ít nhất ANCHOR_SPACING
# khung, điểm (cost trong analyze) không kém khung tốt nhất quá ANCHOR_AGENT_SLACK — 1 điểm ~ mặt kém giống 0,03,
# hoặc tay nhanh gấp đôi thường, hoặc cắt sớm 1 giây. Agent xem ANCHOR_CONTEXT khung trước ứng viên sớm nhất tới
# hết clip (tối đa ANCHOR_CONTEXT_MAX khung, cách đều) để thấy động tác đang đi về đâu.
ANCHOR_OPTIONS = 4
ANCHOR_SPACING = 4
ANCHOR_AGENT_SLACK = 1.0
ANCHOR_CONTEXT = 24
ANCHOR_CONTEXT_MAX = 24


# Thêm vào mọi clip nối tiếp (trừ clip quay về ảnh gốc, cần chậm dần để khớp khung kết thúc). Veo hay khởi động chậm
# ở đầu clip và chậm dần tới gần đứng yên ở cuối (prompt cũ còn dặn "cuối đoạn giảm tốc"), nên mỗi chỗ nối thành
# "dừng rồi chạy" (job 29: đứng 14,5-15,1 s, giật ở chỗ nối 16,0 s, lại đứng 16,3 s).
# Job 37 (21/12): prompt cũ "cử động đều tới khung cuối, không chậm dần" vẫn cho đầu clip khởi động chậm 5-8 khung, và
# clip sau đảo chiều ngay sau chỗ nối (đang hạ tay thì bật lên). Chỗ nối đẹp nhất là lúc một động tác vừa xong (tay
# chậm lại tự nhiên): analyze đã phạt chuyển động nhanh ở điểm cắt, render.tune_seams đo hướng chuyển động.
PACE_LINE = ("Chuyển động liền mạch, tự nhiên từ khung đầu tới khung cuối của đoạn video: ngay từ khung đầu tiên người "
             "mẫu đã đang cử động tiếp, không đứng yên chờ, không khởi động chậm. Mỗi động tác làm trọn vẹn rồi mới "
             "chuyển sang động tác khác, không đổi hướng đột ngột giữa chừng; giữa hai động tác tay chỉ chậm lại rất "
             "ngắn rồi chuyển tiếp ngay. Tốc độ vừa phải, không vung tay nhanh. Tới cuối đoạn vẫn cử động nhẹ, "
             "không đứng im.")


# Thêm vào mọi prompt nối tiếp: những gì không được trôi qua các clip.
# Mặt dài dần qua chỗ nối: Veo coi mặt ở ảnh nối là mặt thật, ảnh nối há miệng/cười lộ răng thì clip sau cằm dài hơn
# 11-16% kể cả lúc ngậm (job 31). Clip 2 job 31 cười há miệng suốt 3 giây cuối nên không có khung ngậm để cắt.
# Job 42: prompt người dùng "luôn cười tươi hở răng" + câu cũ "không cười lộ răng kéo dài" -> Veo nhận hai lệnh ngược
# nhau, mặt clip 2 rộng ra, mắt nheo, cười nhắm mắt (giống mặt gốc 0,26). Giữ phần chống kéo dài cằm (job 31), cho phép
# cười hở răng nhẹ, cấm há miệng rộng và nheo/nhắm mắt.
FACE_LINE = ("Giữ đúng khuôn mặt người mẫu như ảnh đầu vào trong suốt đoạn: cùng một người, cùng dáng mặt, cằm và má, "
             "không kéo dài hay làm tròn mặt, mắt mở tự nhiên, không nheo hay nhắm mắt khi cười. Cười nhẹ nhàng: nếu "
             "cười hở răng thì chỉ hé răng nhẹ, không há miệng rộng, không cười to; tới cuối đoạn miệng khép lại.")
KEEP_LINE = ("Giữ nguyên góc máy, khoảng cách và khung hình như ảnh đầu vào. Người mẫu ở yên đúng chỗ như ảnh "
             "đầu vào: không nhoài người, không cúi hay tiến lại gần máy quay, không lùi xa; cỡ người và khuôn mặt "
             "trong khung giữ đúng như ảnh đầu vào, khuôn mặt luôn sắc nét. Giữ đúng màu sắc của người mẫu, "
             "trang phục và sản phẩm như ảnh gốc, không làm màu đậm hay nhạt đi. Sản phẩm đang cầm luôn ở trên tay "
             "trong suốt đoạn: đúng sản phẩm đó, không biến mất, không bị che hết, không đổi sang sản phẩm khác. "
             "Không thêm chữ, logo hay hình mờ.")

# Nối tiếp có chu kỳ quay về ảnh gốc (settings["reset_every"] = N): clip thứ N của mỗi chu kỳ dùng model clip cuối
# (Omni, bám khung "Kết thúc") để kết thúc đúng ảnh gốc, rồi clip sau lại bắt đầu từ ảnh gốc. Mặt, màu và nền chỉ
# trôi qua N-1 lần nối rồi được xoá sạch (job 10: tới clip 3 nối tiếp đã thấy mờ và lệch màu, cả nền).
# Job 43: "cuối đoạn chuyển động chậm dần" -> Omni về gần tư thế gốc từ giây 4 rồi lởn vởn đứng gần im 3-4 s trước chỗ
# bắt đầu lại. Giữ cử động tới gần hết, chỉ về đúng tư thế trong khoảng một giây cuối.
RETURN_LINE = ("Người mẫu vẫn cử động tự nhiên như bình thường tới gần hết đoạn, không đứng chờ; chỉ trong khoảng một "
               "giây cuối mới nhẹ nhàng về đúng như ảnh khung kết thúc: cùng tư thế, vị trí, hướng nhìn, vị trí hai "
               "tay, cỡ người mẫu, trang phục và sản phẩm.")
# Khung cắt clip quay về lệch ảnh gốc hơn mức này thì loại và tạo lại (chỗ nối sang clip từ ảnh gốc sẽ như biến hình).
# Chỗ nối clip quay về -> clip bắt đầu lại từ ảnh gốc được nội suy 12 khung: hai khung lệch nhau ~0,23 (job 17: tay
# đang chỉ áo -> tay buông) thì nội suy trộn hai tư thế, tay thành mảng mờ xanh như biến hình. Omni bám đúng khung
# "Kết thúc" thì khung cuối chỉ lệch ~0,02 như khung đầu.
RETURN_DRIFT_MAX = float(os.environ.get("VEO_RETURN_DRIFT_MAX", "0.12"))


def restart_hint(cycle):
    """Prompt clip mở đầu chu kỳ thứ `cycle` (bắt đầu lại từ ảnh gốc): chuyển động đổi theo chu kỳ để các đoạn
    không giống hệt nhau."""
    return ("Video bắt đầu đúng như ảnh đầu vào. " + ANCHOR_MOTIONS[cycle % len(ANCHOR_MOTIONS)] + " " + KEEP_LINE)


def return_cut(path, target, check_cancel, fps=24):
    """Clip quay về ảnh gốc: (số khung giữ, drift) — khung trong LOOP_SEARCH_SECONDS cuối giống `target` nhất (sau
    khi neo vị trí). Lưu khung đó làm ảnh nối."""
    import cv2
    cap = cv2.VideoCapture(str(path))
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()
    check_cancel()
    keep, gone = loop_cut(path, target, n, fps, move=None, early=RETURN_EARLY)
    restore_anchor(path, keep)
    move = body_transform(read_image(anchor(path)), target)
    if move is not None:  # đo lại sau khi neo vị trí, như khi ghép
        keep, gone = loop_cut(path, target, n, fps, move=move, early=RETURN_EARLY)
        restore_anchor(path, keep)
    return keep, gone


# Clip Omni quay về thường về tới tư thế ảnh gốc từ giây 5-6 rồi đứng im tới hết clip; cắt ở khung giống nhất (hay
# rơi vào cuối) giữ cả đoạn đứng im: job 43 đứng im 3-4 s ở tư thế gốc trước chỗ bắt đầu lại (giây 11,5-15,5). Lấy khung
# sớm nhất đã về sát ảnh gốc: drift không quá khung tốt nhất + RETURN_EARLY.
RETURN_EARLY = 0.02


# Omni vẽ lại cả khung đầu (kết cấu, chi tiết) dù giữ đúng bố cục: job 16, 6/6 clip Omni lệch ảnh nối 3,7-3,9 điểm
# ảnh (START_MAX 3; Lite 1,4-1,9) mà drift chỉ 0,074 -> clip model đó được đo khung đầu bằng drift.
REPAINT_START_DRIFT_MAX = float(os.environ.get("VEO_REPAINT_START_DRIFT_MAX", "0.15"))

# Biến hình giữa clip: Veo đôi khi làm sản phẩm/người méo đi rồi trở lại (job 17 clip 6: áo trên móc co lại, lệch ảnh
# gốc 0,49 ở giây 5) mà không có bước nhảy nào giữa hai khung liền nhau. Các clip bình thường lệch tối đa 0,22-0,30.
PEAK_DRIFT_MAX = float(os.environ.get("VEO_PEAK_DRIFT_MAX", "0.4"))
PEAK_EVERY = 4  # đo mỗi 4 khung
# Biến hình thoáng qua: độ lệch ảnh gốc vọt lên rồi về lại trong vài khung (áo trên móc lật/bóp méo, tay nhòe).
# Đo bằng độ lệch trừ trung vị của nó trong cửa sổ ~1,5 s quanh đó, nên đổi tư thế từ từ không bị tính.
# Đo 19/12 trên 85 clip (job 15-27): clip bình thường tối đa 0,045; clip méo thấy bằng mắt 0,075-0,28
# (job 27 clip 2: 0,089 ở giây 4,7; job 17 clip 2, 6; job 19 clip 3, 10; job 20 clip 4).
MORPH_MAX = 0.06
MORPH_WINDOW = 9  # số mẫu (mỗi PEAK_EVERY khung) trong cửa sổ trung vị


def peak_drift(path, original, keep, check_cancel):
    """(độ lệch ảnh gốc lớn nhất, giây, biến hình thoáng qua lớn nhất, giây) trong `keep` khung đầu của clip."""
    import cv2
    import numpy as np
    ref = read_image(original)
    cap = cv2.VideoCapture(str(path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 24
    values = []
    try:
        for i in range(keep):
            if not cap.grab():
                break
            if i % PEAK_EVERY:
                continue
            if i % (PEAK_EVERY * 12) == 0:
                check_cancel()
            ok, frame = cap.retrieve()
            if not ok:
                break
            if (frame.shape[1], frame.shape[0]) != (ref.shape[1], ref.shape[0]):
                ref = cv2.resize(ref, (frame.shape[1], frame.shape[0]), interpolation=cv2.INTER_AREA)
            values.append(drift(frame, ref))
    finally:
        cap.release()
    if not values:
        return 0.0, 0.0, 0.0, 0.0
    d = np.array(values)
    half = MORPH_WINDOW // 2
    padded = np.pad(d, half, mode="edge")
    rise = d - np.array([np.median(padded[k:k + MORPH_WINDOW]) for k in range(len(d))])
    k, m = int(d.argmax()), int(rise.argmax())
    return float(d[k]), k * PEAK_EVERY / fps, float(rise[m]), m * PEAK_EVERY / fps


# Không cắt clip ngay sau một cú vung tay nhanh ở cuối (job 27 clip 2: 0,4 s cuối tay vung ngang người, nhòe,
# chuyển động 2-3 lần mức thường của clip): khung nào giữ lại đoạn chuyển động vượt BURST_RATIO lần trung vị cả clip
# thì bị phạt theo phần vượt, nên điểm cắt lùi về trước cú vung.
BURST_RATIO = 1.5
# Điểm mặt (face_id, 0-1) ở điểm cắt: kém khung giống nhất FACE_STEP thì phạt 1 (ngang một lần chuyển động thường).
# Mặt cùng một người dao động 0,02-0,05 giữa các khung liền nhau (chớp mắt, nghiêng đầu); quay mặt đi tụt 0,2-0,4.
FACE_STEP = 0.03
FACE_MISSING = 3.0  # khung không thấy mặt (quay đi, che mặt) khi khung khác thấy
# Veo đổi mặt người mẫu ngay trong clip: điểm mặt trung vị của clip thấp hơn điểm mặt ảnh khung đầu quá mức này thì
# loại. Đo 19/12 trên 50 clip: clip bình thường tụt 0,04-0,22 (clip đầu từ ảnh gốc ~0,2); job 21 (mặt khác hẳn)
# tụt 0,36-0,49. Không đặt mức sàn tuyệt đối: mặt trôi dồn qua chuỗi clip, tạo lại không kéo lên được.
FACE_DROP_MAX = 0.3
# ...và chỉ khi cả clip còn dưới mức này: clip bắt đầu từ ảnh gốc (khung đầu 0,83) tụt về 0,51 vẫn là đúng người, loại
# đi thì tốn lượt tạo vô ích (job 42 clip 4). Trôi dần qua các clip do sàn giống mặt gốc trong veo_worker bắt.
FACE_KEEP_MIN = 0.45
FACE_EVERY = 12  # chấm mặt mỗi 12 khung (0,5 s) khi tính trung vị
# Mặt dài dần qua từng chỗ nối (job 31, đo 21/12): ảnh nối toàn khung đang nói giữa câu (độ há miệng 0,11-0,16
# so với 0,03 ở ảnh gốc), Veo coi mặt há miệng là mặt thật nên lúc ngậm miệng cằm vẫn dài hơn 11-16% (cằm/mắt 0,80-0,84
# so với 0,72), clip sau lại nối từ khung há miệng -> dài thêm. Giây cuối 7/8 clip có khung ngậm (0,02-0,04): phạt
# khung há miệng hơn MOUTH_CLOSED, mỗi MOUTH_STEP thêm 1 (ngang một lần chuyển động thường).
MOUTH_CLOSED = 0.06  # khoảng hở hai môi trong / khoảng hai khoé mắt ngoài
MOUTH_SEARCH = 72   # 18 khung cuối không có khung ngậm miệng: tìm tiếp tới 3 giây cuối clip
MOUTH_STEP = 0.03  # 0,04: clip 3 job 31 vẫn chọn khung há 0,15 (4,67) hơn khung ngậm 0,065 lúc tay bắt đầu vung (4,77)


def mouth_open(face_landmarks, w, h):
    """Độ há miệng từ lưới mặt MediaPipe (468 điểm): khoảng môi trong 13-14 / khoảng khoé mắt ngoài 33-263."""
    import numpy as np
    if face_landmarks is None:
        return None
    p = face_landmarks.landmark
    gap = np.hypot((p[13].x - p[14].x) * w, (p[13].y - p[14].y) * h)
    eyes = np.hypot((p[33].x - p[263].x) * w, (p[33].y - p[263].y) * h)
    return float(gap / eyes) if eyes > 1 else None


def face_points(path, original, keep, check_cancel, every=6):
    """[(khung, điểm giống mặt gốc)] mỗi `every` khung trong `keep` khung đầu (khung không thấy mặt: bỏ)."""
    import cv2
    cap = cv2.VideoCapture(str(path))
    out = []
    try:
        for i in range(keep):
            if not cap.grab():
                break
            if i % every:
                continue
            check_cancel()
            ok, frame = cap.retrieve()
            if not ok:
                break
            v = face_id.similarity(frame, original)
            if v is not None:
                out.append((i, v))
    finally:
        cap.release()
    return out


def face_curve(path, original, keep, check_cancel):
    """Điểm giống mặt gốc mỗi FACE_EVERY khung trong `keep` khung đầu (bỏ khung không thấy mặt)."""
    import cv2
    cap = cv2.VideoCapture(str(path))
    values = []
    try:
        for i in range(keep):
            if not cap.grab():
                break
            if i % FACE_EVERY:
                continue
            check_cancel()
            ok, frame = cap.retrieve()
            if not ok:
                break
            v = face_id.similarity(frame, original)
            if v is not None:
                values.append(v)
    finally:
        cap.release()
    return values


def analyze(path, reference, check_cancel, original=None, repaint=False, advisor=None, until=None, motion=None):
    """Kiểm một clip nối tiếp. `reference` = ảnh đã gửi làm khung đầu; `original` = ảnh gốc của job.
    repaint: model vẽ lại khung đầu (Omni) -> khung đầu chỉ cần đúng bố cục (drift), không cần giống từng điểm ảnh.
    advisor(context, candidates) -> {"choice", "motion", "reason"} | None (seam_agent.ask_anchor): chọn ảnh nối trong
    các ứng viên và tả động tác đang làm dở cho prompt clip sau. None: lấy khung điểm tốt nhất, MediaPipe tả thô.
    until: chỉ xét `until` khung đầu (agent duyệt clip thấy hỏng từ sau đó: seam_agent.review_clip); motion: lời tả
    động tác của agent cho prompt clip sau."""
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
    if until:
        steps = steps[:max(1, int(until) - 1)]
    n = len(steps) + 1
    if n < 24:
        raise assemble.AssembleError("Clip Veo quá ngắn để phân tích.")
    # Cửa sổ W khung cuối (tới MOUTH_SEARCH để còn tìm khung ngậm miệng) + 12 khung khởi động bộ theo dõi. Điểm cắt
    # thường chọn trong 18 khung cuối; khung sớm hơn chỉ khi 18 khung cuối không có khung nào ngậm miệng.
    win = max(24, min(MOUTH_SEARCH, n - 12))
    span = min(n, win + 12)
    cap = cv2.VideoCapture(str(path))
    cap.set(cv2.CAP_PROP_POS_FRAMES, n - span)
    frames, points, mouths = [], [], []
    scale = 512 / max(info["width"], info["height"])
    w, h = round(info["width"] * scale), round(info["height"] * scale)
    try:
        with mp.solutions.holistic.Holistic() as model:
            for i in range(span):
                if i % 12 == 0:
                    check_cancel()
                ok, frame = cap.read()
                if not ok:
                    raise assemble.AssembleError("Không đọc được khung cuối clip Veo.")
                small = cv2.resize(frame, (w, h))
                r = model.process(cv2.cvtColor(small, cv2.COLOR_BGR2RGB))
                mouths.append(mouth_open(r.face_landmarks, w, h))
                landmarks = [r.face_landmarks.landmark[1] if r.face_landmarks else None]
                for k in (15, 16):
                    wrist = r.pose_landmarks.landmark[k] if r.pose_landmarks else None
                    landmarks.append(wrist if wrist and wrist.visibility >= .5 else None)
                points.append([[p.x*w, p.y*h] if p else [np.nan, np.nan] for p in landmarks])
                frames.append(frame)
    finally:
        cap.release()
    a = np.array(points[-win:])
    pixels = np.array(steps[-(win - 1):])
    speed = np.linalg.norm(a[3:] - a[:-3], axis=2).max(axis=1)
    valid = np.isfinite(speed)
    typical = max(.01, np.median(speed[valid])) if valid.any() else 1
    baseline = max(.01, np.median(pixels))
    recent = range(win - 18, win)
    candidates = [j for j in recent if np.isfinite(a[j-6:j+1]).all()]
    # Ưu tiên khung muộn. Khi mất dấu tay hoặc mặt, chỉ dùng chuyển động ảnh.
    burst = np.concatenate([[0.0], np.cumsum(np.maximum(0, pixels / max(.01, np.median(steps)) - BURST_RATIO))])
    pool = candidates or list(recent)
    mouth_at = lambda j: mouths[j - win]
    # Cả 18 khung cuối đều đang nói (job 31 clip 2: há 0,17-0,20 suốt giây cuối): thêm các khung ngậm miệng sớm hơn,
    # tới MOUTH_SEARCH khung cuối; phần cắt sớm vẫn bị phạt (mỗi 24 khung sớm hơn thêm 1).
    seen = [mouth_at(j) for j in pool if mouth_at(j) is not None]
    earlier = []
    if seen and min(seen) > MOUTH_CLOSED:
        earlier = [j for j in range(6, win - 18) if mouth_at(j) is not None and mouth_at(j) <= MOUTH_CLOSED
                   and (not candidates or np.isfinite(a[j-6:j+1]).all())]
        pool = pool + earlier
    # Ảnh nối là khung đầu clip sau: chọn khung mặt giống ảnh gốc nhất trong các khung yên (mặt trôi dồn qua từng clip).
    faces = {}
    # Chỉ chấm khi ảnh khung đầu có mặt nhận ra được (không có model / không thấy mặt: bỏ qua, ~0 s).
    face_ref = face_id.similarity(read_image(reference), original) if original and face_id.available() else None
    if face_ref is not None:
        for k in pool:
            if k % 6 == 0:
                check_cancel()
            faces[k] = face_id.similarity(frames[k - win], original)
    known = [v for v in faces.values() if v is not None]
    best_face = max(known) if known else None

    def cost(j):
        tracking = speed[j-3] / typical if candidates else 0
        face = 0.0
        if best_face is not None:
            face = (best_face - faces[j]) / FACE_STEP if faces.get(j) is not None else FACE_MISSING
        mouth = mouth_at(j)
        lips = max(0.0, mouth - MOUTH_CLOSED) / MOUTH_STEP if mouth is not None else 0.0
        return tracking + pixels[j-3:j].mean()/baseline + (win - 1 - j)/24 + burst[j] + face + lips

    ranked = sorted(pool, key=cost)
    if best_face is not None and any(faces.get(k) is not None for k in ranked):
        # Ảnh nối phải thấy mặt: khung không nhận ra mặt làm clip sau mất hết phép kiểm mặt (face_ref None) và
        # veo_worker không biết mặt đã trôi tới đâu.
        ranked = [k for k in ranked if faces.get(k) is not None]
    options = []
    for k in ranked:
        if len(options) >= ANCHOR_OPTIONS or cost(k) > cost(ranked[0]) + ANCHOR_AGENT_SLACK:
            break
        if all(abs(k - o) >= ANCHOR_SPACING for o in options):
            options.append(k)

    def judge(j):
        """Các phép kiểm phụ thuộc điểm cắt j."""
        keep = n - win + 1 + j
        peak, at, med, problem = quality.judge_steps(steps[:keep-1], fps)
        if start > quality.START_MAX:
            layout = drift(_first(path), read_image(reference)) if repaint else None
            if layout is None or layout > REPAINT_START_DRIFT_MAX:
                problem = f"Khung đầu lệch ảnh nối ({start:.1f})"
        # Đo sau khi neo vị trí (prepare_next/render tự đưa người về chỗ cũ): chỉ loại clip sai tư thế/sản phẩm.
        gone = drift(apply_move(frames[j - win], body_transform(frames[j - win], original)),
                     read_image(original)) if original else 0.0
        if problem is None and gone > DRIFT_MAX:
            problem = (f"Lệch xa ảnh gốc ({gone:.2f}): mất hoặc đổi sản phẩm, đổi tư thế hay góc máy")
        peak, peak_at, morph, morph_at = peak_drift(path, original, keep, check_cancel) if original else (0.0,) * 4
        if problem is None and peak > PEAK_DRIFT_MAX:
            problem = (f"Biến hình ở giây {peak_at:.1f} (lệch ảnh gốc {peak:.2f}): sản phẩm hoặc người bị méo")
        if problem is None and morph > MORPH_MAX:
            problem = (f"Biến hình thoáng qua ở giây {morph_at:.1f} (vọt {morph:.2f} so với xung quanh): "
                       f"sản phẩm hoặc tay bị méo, nhòe")
        face_median = face_start = None
        if known:
            curve = face_curve(path, original, keep, check_cancel)
            face_median = round(float(np.median(curve)), 3) if curve else None
            # So với khung đầu của chính clip, không với ảnh gửi vào: mặt nhỏ (quay toàn thân, ~70 px) qua mã hoá
            # của Veo đã chỉ còn 0,64-0,74 ở khung đầu dù đúng người (job 35, 36: ảnh gốc so với chính nó = 1,00
            # nên clip nào cũng bị tính tụt quá 0,3 và bị loại hết).
            face_start = face_id.similarity(_first(path), original) if face_median is not None else None
            base = face_start if face_start is not None else face_ref
            if problem is None and None not in (base, face_median) and base - face_median > FACE_DROP_MAX \
                    and face_median < FACE_KEEP_MIN:
                problem = (f"Mặt đổi người: giống mặt gốc {base:.2f} ở khung đầu, cả clip chỉ còn "
                           f"{face_median:.2f}")
        return keep, problem, peak, at, med, gone, morph, face_start, face_median

    j, agent = options[0], None
    keep, problem, peak, at, med, gone, morph, face_start, face_median = judge(j)
    # Hỏi agent chỉ khi clip đạt (clip bị loại thì ảnh nối không dùng, khỏi tốn hạn mức agy).
    if advisor and problem is None:
        when = lambda k: (n - win + k) / fps  # giây của khung k (chỉ số trong cửa sổ W khung cuối)
        first = max(0, min(options) - ANCHOR_CONTEXT)
        step = max(1, -(-(win - first) // ANCHOR_CONTEXT_MAX))
        shown = sorted(set(range(first, win, step)) | set(options))
        mark = {k: f"C{options.index(k) + 1}" for k in options}
        agent = advisor([(frames[k - win], when(k), mark.get(k, "")) for k in shown],
                        [(frames[k - win], when(k)) for k in options],
                        info={"original": original, "faces": [faces.get(k) for k in options]})
        if agent and agent["choice"]:
            other = judge(options[agent["choice"]])
            if other[1] is None:
                j = options[agent["choice"]]
                keep, problem, peak, at, med, gone, morph, face_start, face_median = other
            else:  # khung agent chọn làm clip hỏng kiểm tra: giữ khung tốt nhất, lời tả không còn đúng
                agent = None
    if not cv2.imwrite(str(anchor(path)), frames[j - win]):
        raise assemble.AssembleError("Không lưu được ảnh nối.")
    return {"ok": problem is None, "problem": problem, "start": round(start, 2),
            "jump": round(peak, 2), "jump_at": at, "motion": round(med, 2),
            "keep_frames": keep, "tracking": bool(candidates), "drift": round(gone, 3),
            "peak_drift": round(peak, 3), "morph": round(morph, 3),
            "face": faces.get(j), "face_ref": face_ref, "face_start": face_start, "face_median": face_median,
            "mouth": None if mouth_at(j) is None else round(mouth_at(j), 3),
            "cut_back": round((win - 1 - j) / fps, 2) if j in earlier else 0.0,
            "next_prompt": (continue_prompt(agent["motion"]) if agent and agent.get("motion")
                            else continue_prompt(motion) if motion else describe(a[j-6:j+1], min(w, h))),
            **({"anchor_agent": {"choice": agent["choice"] + 1, "options": len(options),
                                 "motion": agent["motion"], "reason": agent["reason"]}} if agent else {})}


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


# Chế độ ghép đoạn (pool): khung của hai clip khác nhau chỉ giống nhau khi người mẫu đi qua cùng tư thế (job 12: chỉ
# ở đầu clip). Dặn quay về đúng tư thế ảnh gốc nhiều lần trong đoạn để có nhiều chỗ nhảy êm giữa các clip; giữ phông
# nền (job 12: poster sau lưng đổi hồng -> xanh giữa các clip, nhảy giữa hai clip thấy nền đổi).
POOL_LINE = ("Video bắt đầu đúng như ảnh đầu vào. Người mẫu làm động tác nhẹ nhàng rồi trở về đúng tư thế ban đầu như "
             "ảnh đầu vào, lặp lại vài lần trong đoạn: cứ khoảng 2 đến 3 giây lại về đúng tư thế, vị trí hai tay và "
             "hướng nhìn như ảnh đầu vào rồi mới làm động tác tiếp. Phông nền, sản phẩm và đồ vật phía sau giữ "
             "nguyên như ảnh đầu vào, không đổi màu, không đổi hình. ")


# Chế độ vòng Omni: mỗi clip Omni "Khung hình" Bắt đầu = Kết thúc = ảnh gốc. Đo job 42–44: khung cuối Omni lệch ảnh
# gốc 0,05, chỗ nối khung cuối clip này -> khung đầu clip sau 0,036–0,039 (nhỏ hơn 6 khung chuyển động thường 0,044);
# chỗ bắt đầu lại từ ảnh gốc của Lite lệch 0,178 (job 45, nhìn thấy rõ).
LOOP_LINE = ("Video bắt đầu đúng như ảnh đầu vào và kết thúc đúng như ảnh khung kết thúc. Người mẫu cử động tự nhiên, "
             "liên tục trong suốt đoạn, không đứng chờ; chỉ trong khoảng một giây cuối mới nhẹ nhàng về đúng tư thế, "
             "vị trí, hướng nhìn và vị trí hai tay như ảnh khung kết thúc. ")
LOOP_MOTIONS = (
    "Trong đoạn này người mẫu cười tươi, nói chuyện thân thiện với người xem, gật đầu nhẹ.",
    "Trong đoạn này người mẫu nghiêng đầu nhẹ sang một bên, mỉm cười rồi nhìn lại máy quay.",
    "Trong đoạn này người mẫu đưa một tay ra giới thiệu nhẹ nhàng rồi thu tay về.",
    "Trong đoạn này người mẫu hít thở nhẹ, chớp mắt tự nhiên, khẽ lắc lư người theo nhịp nói.",
    "Trong đoạn này người mẫu hơi xoay vai sang một bên rồi trở lại, ánh mắt vui vẻ.",
    "Trong đoạn này hai tay người mẫu cử động nhẹ theo lời nói, như đang giải thích cho người xem.",
)


def loop_hint(index):
    """Dòng thêm vào prompt lượt `index` của chế độ vòng Omni: về đúng ảnh kết thúc, động tác đổi theo lượt."""
    return LOOP_LINE + LOOP_MOTIONS[index % len(LOOP_MOTIONS)] + " " + KEEP_LINE + "\n" + FACE_LINE


def pool_hint(index):
    """Dòng thêm vào prompt lượt thứ `index` của chế độ ghép đoạn: hay về lại tư thế ảnh gốc, động tác đổi theo lượt."""
    return POOL_LINE + ANCHOR_MOTIONS[index % len(ANCHOR_MOTIONS)] + " " + KEEP_LINE


def anchor_hint(index):
    """Dòng thêm vào prompt lượt thứ `index` (0, 1, …) của chế độ từ ảnh gốc: về lại tư thế ảnh gốc, chuyển động
    đổi theo lượt để các đoạn không giống hệt nhau."""
    return ANCHOR_LINE + ANCHOR_MOTIONS[index % len(ANCHOR_MOTIONS)] + " " + KEEP_LINE


def anchor_check(path, original, check_cancel, start_max=None, earliest=None, drift_max=None):
    """Kiểm một clip của chế độ từ ảnh gốc và chọn điểm cắt: khung (từ giây `earliest`, mặc định ANCHOR_EARLIEST)
    giống ảnh gốc nhất. Lưu khung đó làm ảnh nối (anchor) để chỉnh màu khi ghép.
    start_max: ngưỡng khung đầu lệch ảnh gốc (Omni vẽ lại khung đầu: lệch 3–4, trên ngưỡng của Lite)."""
    import cv2

    info = assemble.probe(path)
    fps = info["fps"]
    if fps != 24:
        raise assemble.AssembleError(f"Chế độ từ ảnh gốc cần clip Veo 24 FPS, nhận được {fps} FPS.")
    size = quality.small_size(info["width"], info["height"])
    start = quality.diff(quality.first_frame(path, size), quality.first_frame(original, size))
    ref = read_image(original, (info["width"], info["height"]))
    lo = int((ANCHOR_EARLIEST if earliest is None else earliest) * fps)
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
    if start > (quality.START_MAX if start_max is None else start_max):
        problem = f"Khung đầu lệch ảnh gốc ({start:.1f})"
    elif problem is None and gone > (ANCHOR_DRIFT_MAX if drift_max is None else drift_max):
        problem = f"Không trở về gần ảnh gốc (lệch {gone:.2f}), chỗ nối sẽ trông như biến hình"
    if not cv2.imwrite(str(anchor(path)), last):
        raise assemble.AssembleError("Không lưu được ảnh nối.")
    return {"ok": problem is None, "problem": problem, "start": round(start, 2), "jump": round(peak, 2),
            "jump_at": at, "motion": round(med, 2), "keep_frames": keep, "drift": round(gone, 3)}


def loop_cut(path, original, keep, fps=24, move=None, early=None):
    """Điểm cắt clip quay về ảnh gốc: số khung giữ (trong LOOP_SEARCH_SECONDS cuối phần `keep`) mà khung cuối giống
    ảnh gốc nhất (sau khi neo vị trí bằng `move`). Trả về (số khung giữ, drift của khung đó).
    early: lấy khung SỚM NHẤT có drift không quá drift tốt nhất + early (thay vì ưu tiên khung muộn)."""
    import cv2
    ref = read_image(original)
    lo = max(2, keep - int(LOOP_SEARCH_SECONDS * fps))
    cap = cv2.VideoCapture(str(path))
    cap.set(cv2.CAP_PROP_POS_FRAMES, lo - 1)
    best, seen = (float("inf"), keep, None), []
    try:
        for count in range(lo, keep + 1):
            ok, frame = cap.read()
            if not ok:
                break
            d = drift(apply_move(frame, move), ref)
            seen.append((count, d))
            score = d + LOOP_LATE_BONUS * (keep - count) / fps
            if score < best[0]:
                best = (score, count, d)
    finally:
        cap.release()
    if early is not None and seen:
        # Khung sớm nhất của đoạn đã về sát ảnh gốc liền tới khung khớp nhất (không lấy khung chỉ lướt qua gần ảnh
        # gốc giữa lúc đang cử động rồi lại đi xa).
        floor = min(d for _, d in seen)
        at = next(i for i, (_, d) in enumerate(seen) if d == floor)
        while at and seen[at - 1][1] <= floor + early:
            at -= 1
        return seen[at]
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
