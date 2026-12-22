"""Điểm giống mặt người mẫu trong ảnh gốc (0-1): ArcFace của insightface (buffalo_l, đã đi kèm app cho LatentSync
và Wan2), chạy CPU nên không tranh GPU với việc khác. Khoảng 0,2 s mỗi khung 720x1280.

Đo 19/12 trên job 20, 21, 27: clip đầu (từ ảnh gốc) 0,80-0,93; mỗi lần nối tiếp mặt trôi xa thêm (job 27: clip 2
khoảng 0,65, clip 3-4 khoảng 0,60, job 21 khung cuối clip 4 chỉ 0,17 - thấy rõ "đổi người"). Ảnh nối sửa bằng
Nano Banana kéo lại 0,80-0,96 khi nó giữ đúng bố cục.

Không có model hoặc insightface lỗi: mọi hàm trả None, phần chấm điểm mặt tự bỏ qua."""
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL_ROOT = ROOT / "checkpoints" / "auxiliary"
_FILES = ("det_10g.onnx", "w600k_r50.onnx")

_lock = threading.Lock()
_app = None
_failed = False
_refs = {}


def available():
    return not _failed and all((MODEL_ROOT / "models" / "buffalo_l" / f).is_file() for f in _FILES)


def _model():
    global _app, _failed
    with _lock:
        if _app is None and available():
            try:
                from insightface.app import FaceAnalysis
                app = FaceAnalysis(name="buffalo_l", root=str(MODEL_ROOT), providers=["CPUExecutionProvider"],
                                   allowed_modules=["detection", "recognition"])
                app.prepare(ctx_id=-1, det_size=(320, 320))
                _app = app
            except Exception as e:  # thiếu thư viện/model hỏng: chạy tiếp không chấm mặt
                print(f"[veo] không chấm được mặt (insightface): {e}", flush=True)
                _failed = True
        return _app


def embedding(frame):
    """Vector mặt lớn nhất trong khung BGR, hoặc None (không thấy mặt / không có model)."""
    app = _model()
    if app is None or frame is None:
        return None
    with _lock:
        faces = app.get(frame)
    if not faces:
        return None
    return max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])).normed_embedding


def reference(original):
    """Vector mặt ảnh gốc (nhớ theo đường dẫn + thời điểm sửa file)."""
    import cv2
    path = Path(original)
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        return None
    if key not in _refs:
        _refs[key] = embedding(cv2.imread(str(path)))
    return _refs[key]


def similarity(frame, original):
    """Độ giống mặt gốc của khung BGR (cosine ArcFace, 1 = cùng ảnh), None nếu không đo được."""
    ref = reference(original) if available() else None
    if ref is None:
        return None
    e = embedding(frame)
    return None if e is None else round(float(e @ ref), 3)


def box(frame):
    """(x0, y0, x1, y1) mặt lớn nhất trong khung BGR, hoặc None."""
    app = _model() if available() else None
    if app is None or frame is None:
        return None
    with _lock:
        faces = app.get(frame)
    if not faces:
        return None
    b = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])).bbox
    return tuple(int(round(v)) for v in b)
