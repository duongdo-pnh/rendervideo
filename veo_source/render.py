"""Ghép tuần tự, nội suy DIS hai chiều và xử lý nền xanh. Chỉ dùng CPU."""
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import assemble


def _frames(parts, width, height, clean, stats):
    import cv2
    for index, (path, keep) in enumerate(parts):
        cap = cv2.VideoCapture(str(path))
        try:
            for i in range(keep):
                ok, frame = cap.read()
                if not ok or frame.shape[:2] != (height, width):
                    raise assemble.AssembleError(f"Thiếu khung hoặc sai kích thước trong {Path(path).name}")
                if index and i == 0:
                    continue  # khung đầu là khung cuối clip trước
                if clean:
                    stats["cleaned_frames"] += int(clean_green(frame))
                yield frame
        finally:
            cap.release()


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


def render(parts, output, settings, progress):
    import cv2
    cv2.setNumThreads(1)
    info = assemble.probe(parts[0][0])
    w, h, fps = info["width"], info["height"], info["fps"]
    if fps != 24:
        raise assemble.AssembleError("Hậu kỳ Veo cần video gốc 24 FPS.")
    total = sum(k for _, k in parts) - len(parts) + 1
    to30 = settings.get("interpolate", False)
    rate = 30 if to30 else 24
    count = (total*rate + 12)//24
    stats = {"cleaned_frames": 0, "frames": count, "fps": rate, "width": w, "height": h,
             "duration": round(count/rate, 3), "clips_used": len(parts), "pairs": 0}
    frames = _frames(parts, w, h, settings.get("clean_logo"), stats)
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
        tmp.unlink(missing_ok=True)
    return stats
