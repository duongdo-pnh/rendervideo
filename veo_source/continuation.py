"""Chọn khung nối và mô tả chuyển động bằng MediaPipe Holistic trên CPU."""
from pathlib import Path

from . import assemble, quality


def anchor(path):
    return Path(path).with_suffix(".end.png")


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
            "Cuối đoạn giảm tốc tự nhiên, mắt mở, giữ nguyên đạo cụ nếu có.")


def analyze(path, reference, check_cancel):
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
    if not cv2.imwrite(str(anchor(path)), frames[j-24]):
        raise assemble.AssembleError("Không lưu được ảnh nối.")
    return {"ok": problem is None, "problem": problem, "start": round(start, 2),
            "jump": round(peak, 2), "jump_at": at, "motion": round(med, 2),
            "keep_frames": keep, "tracking": bool(candidates),
            "next_prompt": describe(a[j-6:j+1], min(w, h))}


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
