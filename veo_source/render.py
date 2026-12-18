"""Ghép tuần tự, nội suy DIS hai chiều và xử lý nền xanh. Chỉ dùng CPU."""
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import assemble


def _frames(parts, width, height, clean, stats):
    """parts: (clip, số khung giữ[, (gain, shift)[, ma trận dịch[, (gain, shift) đầu clip]]]). Màu và vị trí được
    kéo dần từ khung đầu tới khung cuối (đủ mức chỉnh), để khung nối khớp ảnh nối đã chỉnh mà clip sau bắt đầu.
    Màu khung đầu: giữ nguyên, hoặc chỉnh theo phần tử thứ 5 khi model đổi màu ngay ảnh đầu vào (vd. Omni)."""
    import cv2
    from .continuation import apply_move, apply_transfer, mix_transfer
    for index, (path, keep, *rest) in enumerate(parts):
        ramp = rest[0] if rest else None
        move = rest[1] if len(rest) > 1 else None
        start = rest[2] if len(rest) > 2 else None
        cap = cv2.VideoCapture(str(path))
        try:
            for i in range(keep):
                ok, frame = cap.read()
                if not ok:
                    raise assemble.AssembleError(f"{Path(path).name} thiếu khung: cần {keep}, chỉ đọc được {i}")
                if frame.shape[:2] != (height, width):
                    raise assemble.AssembleError(
                        f"{Path(path).name} có kích thước {frame.shape[1]}x{frame.shape[0]}, "
                        f"khác các clip khác ({width}x{height})")
                if index and i == 0:
                    continue  # khung đầu là khung cuối clip trước
                t = i / max(1, keep - 1)
                if move is not None:
                    frame = apply_move(frame, move, t)
                if start is not None:
                    frame = apply_transfer(frame, *mix_transfer(start, ramp, t))
                elif ramp is not None:
                    frame = apply_transfer(frame, *ramp, t=t)
                if clean:
                    stats["cleaned_frames"] += int(clean_green(frame))
                yield frame
        finally:
            cap.release()


def _joined(parts, width, height, clean, stats, n, interp):
    """Chế độ từ ảnh gốc: các clip giữ nguyên khung đầu (đều là ảnh gốc); giữa hai clip thêm n khung nội suy
    optical flow từ khung cắt của clip trước sang khung đầu clip sau."""
    last = None
    for part in parts:
        first = True
        for frame in _frames([part], width, height, clean, stats):
            if first and last is not None:
                for k in range(1, n + 1):
                    yield interp.between(last, frame, k / (n + 1))
            first = False
            last = frame
            yield frame


def _with_seam(frames, n, interp):
    """Sau khung cuối, thêm n khung nội suy optical flow về khung đầu: source lặp lại liền mạch."""
    first = last = None
    for frame in frames:
        if first is None:
            first = frame
        last = frame
        yield frame
    for k in range(1, n + 1):
        yield interp.between(last, first, k / (n + 1))


def clean_green(frame):
    """Chỉ thay vùng chữ trắng trên nền xanh đều ở góc dưới bên phải."""
    import cv2
    import numpy as np
    h, w = frame.shape[:2]
    if min(h, w) < 240:
        return False
    # Hai kích thước chữ Veo quan sát được trên video 720p.
    scale = min(w, h) / 720
    changed = False
    for left, top, right, bottom in [(190, 118, 10, 39), (44, 32, 8, 10)]:
        roi = frame[h-round(top*scale):h-round(bottom*scale),
                    w-round(left*scale):w-round(right*scale)]
        b, g, r = cv2.split(roi.astype(np.int16))
        green = (g > r+14) & (g > b+14)
        border = np.concatenate([green[0], green[-1], green[:, 0], green[:, -1]])
        if border.mean() < .98 or green.mean() < .45:
            continue
        white = (np.minimum(r, b) > 135) & (g > 150)
        if not .015 < white.mean() < .53 or (green | white).mean() < .94:
            continue
        # Nội suy từ hai biên sạch để tránh sót viền chữ do nén.
        weights = np.linspace(0, 1, len(roi))[:, None, None]
        fill = (1-weights)*roi[:1] + weights*roi[-1:]
        roi[:] = fill
        changed = True
    return changed


class Interpolator:
    def __init__(self, width, height):
        import numpy as np
        self.local = threading.local()
        self.size = (width, height)
        self.grid = np.stack(np.meshgrid(np.arange(width, dtype=np.float32),
                                         np.arange(height, dtype=np.float32)), axis=2)

    def between(self, a, b, t):
        import cv2
        if not hasattr(self.local, "dis"):
            self.local.dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
        dis = self.local.dis
        def gray(frame):
            return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), None, fx=.5, fy=.5,
                              interpolation=cv2.INTER_AREA)
        x, y = gray(a), gray(b)
        ab = dis.calc(x, y, None)
        ba = dis.calc(y, x, None)
        v = cv2.resize(t*ba - (1-t)*ab, self.size)*2
        def warp(frame, offset):
            return cv2.remap(frame, self.grid + offset*v, None, cv2.INTER_LINEAR,
                             borderMode=cv2.BORDER_REPLICATE)
        return cv2.addWeighted(warp(a, t), 1-t, warp(b, t-1), t, 0)


def render(parts, output, settings, progress, seam_frames=0, join_frames=0):
    """seam_frames > 0: thêm đoạn chuyển chừng ấy khung (24 FPS) từ khung cuối về khung đầu, để lặp lại không giật.
    join_frames > 0 (chế độ từ ảnh gốc): giữ khung đầu mỗi clip và nội suy chừng ấy khung giữa hai clip."""
    import cv2
    cv2.setNumThreads(1)
    info = assemble.probe(parts[0][0])
    w, h, fps = info["width"], info["height"], info["fps"]
    if fps != 24:
        raise assemble.AssembleError("Hậu kỳ Veo cần video gốc 24 FPS.")
    if join_frames:
        total = sum(p[1] for p in parts) + join_frames * (len(parts) - 1) + seam_frames
    else:
        total = sum(p[1] for p in parts) - len(parts) + 1 + seam_frames
    to30 = settings.get("interpolate", False)
    rate = 30 if to30 else 24
    count = (total*rate + 12)//24
    stats = {"cleaned_frames": 0, "frames": count, "fps": rate, "width": w, "height": h,
             "duration": round(count/rate, 3), "clips_used": len(parts), "pairs": 0}
    source = (_joined(parts, w, h, settings.get("clean_logo"), stats, join_frames, Interpolator(w, h)) if join_frames
              else _frames(parts, w, h, settings.get("clean_logo"), stats))
    frames = _with_seam(source, seam_frames, Interpolator(w, h)) if seam_frames else source
    tmp = Path(output).with_suffix(".part.mp4")
    cmd = [assemble.ffmpeg_bin(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
           "-s", f"{w}x{h}", "-r", str(rate), "-i", "-", "-an", "-c:v", "libx264", "-crf", "15",
           "-preset", "veryfast", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(tmp)]
    interp = Interpolator(w, h) if to30 else None
    try:
        with subprocess.Popen(cmd, stdin=subprocess.PIPE) as enc, ThreadPoolExecutor(6) as pool:
            a = next(frames)
            b = next(frames, a)
            left = 0
            pending = []
            for k in range(count):
                j, frac = divmod(k*24, rate)
                if j > left:
                    left, a, b = j, b, next(frames, b)
                pending.append(pool.submit(interp.between, a, b, frac/rate)
                               if frac and j < total-1 else a)
                if len(pending) == 12 or k == count-1:
                    for item in pending:
                        enc.stdin.write(item.result() if hasattr(item, "result") else item)
                    pending.clear()
                    if k % 60 == 59 or k == count-1:
                        progress(k+1, count)
        if enc.returncode:
            raise assemble.AssembleError("FFmpeg không xuất được video Veo.")
        os.replace(tmp, output)
    finally:
        frames.close()
        source.close()
        tmp.unlink(missing_ok=True)
    return stats
