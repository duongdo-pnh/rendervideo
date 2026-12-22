"""Một bộ chỉ số mối nối dùng chung cho chọn ứng viên, kiểm tra bản dựng và bộ đo (tools/seam_bench.py).

Port của baseline measure.py (đã kiểm trên 40 mối nối job 27-45): cùng ảnh xám 180x320, cùng flow DIS, cùng cửa sổ,
nên giá trị ở cùng vị trí giống measure.py tới 1e-6. Thêm:
  - inner_rev: đảo chiều *bên trong* B (k trong [s+2, s+24]); ở mối nối không sửa được bằng cách cắt khác nên phải
    biết trước khi chọn ứng viên.
  - pop: bước nhảy độ nét (Laplacian cả khung) lớn nhất từng khung quanh mối nối: texture đổi đột ngột dù tư thế
    liền. Ngưỡng 0.10 của design đo bằng Laplacian cả khung; bản vùng mặt (pop_face) chỉ để chẩn đoán vì trên video
    đã nén nó dao động 0.15-0.35 ngay ở vị trí ngẫu nhiên (khung I/P, khung nội suy), 0.10 sẽ cờ gần như mọi chỗ.
  - ghost: face_id thấp nhất ở khung p+4..p+8 so với median face_id của hai clip (bóng mờ khi trộn hai bản render).
Ngưỡng: p95/p05 của 20 vị trí ngẫu nhiên mỗi video (cùng công thức, theo số khung cầu J); pop và ghost dùng ngưỡng cố
định đo trong thiết kế. "Thấy được" = từ 2 cờ trở lên hoặc 1 cờ mạnh (vượt 1.5 lần ngưỡng).

Mọi hàm là hàm thuần của khung đã giải mã: cùng khung thì cùng số (cv2 một luồng).

Quy ước chỉ số: p = khung đầu tiên sau chỗ cắt (khung đầu của B), s = p-1 = bước cắt (bước t đi từ khung t sang t+1).
"""
import math
from dataclasses import dataclass, field
from functools import cached_property

import numpy as np

GW, GH = 180, 320          # ảnh xám để đo (dọc)
WIN = 3                    # nửa cửa sổ nhảy quanh mối nối, tính theo bước
REF = 12                   # số bước tham chiếu mỗi bên
NRAND = 20                 # vị trí ngẫu nhiên mỗi video để lấy phân bố tự nhiên
JS = (0, 3, 6, 9, 12, 15, 18)
INNER_FROM, INNER_TO = 2, 24   # inner_rev xét k trong [s+2, s+24]
POP_FROM, POP_TO = 2, 14       # pop xét bước độ nét từ khung p-2 tới p+14
GHOST_FRAMES = range(4, 9)     # face_id ở khung p+4..p+8: chỗ bóng mờ rõ nhất khi trộn hai render

FLAGS = ["JUMP", "MORPH", "REVERSE", "SPEED", "SHARP", "FREEZE", "STALL"]   # bộ cờ của baseline (14/25)
EXT_FLAGS = ["INNER", "POP", "GHOST"]                                         # cờ mới của bước 1
HI = ["jump_whole", "jump_face", "d12_face", "freeze_n", "speed_dev", "sharp_dev"]
LO = ["field_cos", "slow_min"]
EXT_HI = ["pop", "pop_face"]     # chỉ ghi phân bố tự nhiên để đối chiếu; cờ POP dùng ngưỡng cố định
EXT_LO = ["inner_rev"]

# Ngưỡng cố định (design §4): pop (cả khung) đo 0.04-0.06 khi có handoff, 0.11-0.19 ở mối nối thẳng;
# ghost -0.05 / mạnh -0.10
POP_MAX = 0.10
GHOST_MIN = -0.05

# Ngưỡng tự nhiên đóng băng để code sản xuất dùng mà không đọc tests/: p95 (HI) / p05 (LO) theo J. Bằng đúng
# tests/veo_bench/baseline.json + natural_ext.json (test_seam_metrics kiểm), tính từ 20 vị trí ngẫu nhiên x 13
# source.mp4 job 27-45. Chỉ đổi cùng hai file đó (luật cập nhật baseline: kèm contact sheet đã duyệt).
NATURAL = {
    0: {"jump_whole": 2.2034999999999996, "jump_face": 4.939949999999998, "d12_face": 1.7948499999999978,
        "freeze_n": 1.0, "speed_dev": 1.4123558025425156, "sharp_dev": 0.28690234073487875, "field_cos": -0.2756,
        "slow_min": 0.34035000000000004, "inner_rev": -0.673},
    3: {"jump_whole": 2.372749999999999, "jump_face": 5.293299999999994, "d12_face": 1.818299999999999,
        "freeze_n": 1.0, "speed_dev": 1.518908044970481, "sharp_dev": 0.46075336641695425,
        "field_cos": -0.6855500000000001, "slow_min": 0.32265, "inner_rev": -0.673},
    6: {"jump_whole": 2.5387499999999994, "jump_face": 6.445199999999994, "d12_face": 1.8112499999999998,
        "freeze_n": 1.049999999999983, "speed_dev": 1.6455136551540448, "sharp_dev": 0.5441413603467065,
        "field_cos": -0.5829, "slow_min": 0.3158, "inner_rev": -0.673},
    9: {"jump_whole": 2.649399999999999, "jump_face": 7.864299999999999, "d12_face": 1.8115999999999997,
        "freeze_n": 2.0, "speed_dev": 1.7008889226412338, "sharp_dev": 0.6784189855835799,
        "field_cos": -0.6960999999999998, "slow_min": 0.304, "inner_rev": -0.673},
    12: {"jump_whole": 2.9268999999999994, "jump_face": 7.047649999999986, "d12_face": 1.8129499999999996,
        "freeze_n": 2.049999999999983, "speed_dev": 1.8168032051215928, "sharp_dev": 0.696774612435395,
        "field_cos": -0.7089, "slow_min": 0.304, "inner_rev": -0.673},
    15: {"jump_whole": 3.0493499999999987, "jump_face": 7.4267, "d12_face": 1.8021499999999995, "freeze_n": 3.0,
        "speed_dev": 1.8018897921785892, "sharp_dev": 0.7845487243988492, "field_cos": -0.7028, "slow_min": 0.2889,
        "inner_rev": -0.673},
    18: {"jump_whole": 3.167649999999999, "jump_face": 6.948149999999991, "d12_face": 1.8051499999999998,
        "freeze_n": 3.0, "speed_dev": 1.6184192128263373, "sharp_dev": 0.7273164577934055,
        "field_cos": -0.7122999999999999, "slow_min": 0.283, "inner_rev": -0.673},
}


def _cv2():
    import cv2
    cv2.setNumThreads(1)  # DIS/resize nhiều luồng có thể lệch bit -> kết quả không còn giống hệt giữa hai lần chạy
    return cv2


def _r(x, nd=3):
    """nd=None: giữ nguyên số (để so với measure.py tới 1e-6); còn lại làm tròn cố định cho JSON."""
    if x is None:
        return None
    return float(x) if nd is None else round(float(x), nd)


# ---------------------------------------------------------------- nguyên liệu dùng chung (design §2b)

def gray(frame):
    """Khung BGR -> xám 180x320 uint8 (INTER_AREA), ảnh dùng cho mọi chỉ số bước/flow."""
    cv2 = _cv2()
    return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (GW, GH), interpolation=cv2.INTER_AREA)


def thumb(frame):
    """Thumbnail float32 180x320 để lập kế hoạch: cùng phép thu nhỏ như ảnh đo, nên bước đo khi lập kế hoạch và
    khi kiểm tra là một."""
    return gray(frame).astype(np.float32)


def step(a, b):
    """Bước d(a, b) = mean|a - b| trên thumbnail."""
    return float(np.abs(np.asarray(a, np.float32) - np.asarray(b, np.float32)).mean())


def local_med(T, s):
    """Bước bình thường quanh mối nối s: median các bước trong [s-60, s-12] và [s+24, s+72] (né cả vùng mối nối
    lẫn đầu B chậm). T: dãy thumbnail của timeline đã render."""
    n = len(T)
    idx = [k for k in list(range(s - 60, s - 12)) + list(range(s + 24, s + 72)) if 0 <= k < n - 1]
    if not idx:
        idx = list(range(max(0, n - 1)))
    return float(np.median([step(T[k], T[k + 1]) for k in idx])) if idx else 0.0


def flow_speed(grays, cuts=()):
    """v(k): p98 độ dài flow DIS-FAST từ k sang k+1 (xám 180x320 uint8) chia median của dãy. Bước ở chỉ số trong
    cuts (bước cắt giữa hai render) lấy trung bình hai bước kề: flow qua hai bản render khác nhau là vô nghĩa."""
    cv2 = _cv2()
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
    v = np.array([float(np.percentile(np.linalg.norm(dis.calc(grays[k], grays[k + 1], None), axis=2), 98))
                  for k in range(len(grays) - 1)])
    for c in sorted(set(cuts)):
        if 0 <= c < len(v):
            nb = [v[i] for i in (c - 1, c + 1) if 0 <= i < len(v) and i not in cuts]
            v[c] = float(np.mean(nb)) if nb else v[c]
    med = float(np.median(v)) if len(v) else 1.0
    return v / max(med, 1e-6)


def pose_image(T):
    """Ảnh tư thế tần số thấp Z: GaussianBlur(σ=3) của thumbnail, thu về 90x160, chuẩn hoá theo mean/std từng khung.
    Không nhạy với grade, detail_levels và texture, nên chỉ còn tư thế."""
    cv2 = _cv2()
    out = []
    for t in T:
        z = cv2.resize(cv2.GaussianBlur(np.asarray(t, np.float32), (0, 0), 3), (GW // 2, GH // 2),
                       interpolation=cv2.INTER_AREA)
        out.append((z - z.mean()) / (z.std() + 1e-6))
    return np.array(out, dtype=np.float32)


# ---------------------------------------------------------------- chuỗi từng khung của một video

def boxes_from_detections(boxes, n):
    """Hộp mặt (nới 1.4 lần) và hộp người (tương đối 0-1) từ median các lần dò mặt mỗi 2 khung. Dò được dưới nửa
    số lần thì dùng hộp mặc định cho khung dọc 9:16."""
    if len(boxes) >= 0.5 * (n / 2):
        x, y, w, h = np.median(np.array(boxes), axis=0)
        src = "mediapipe"
    else:
        x, y, w, h = 0.3, 0.12, 0.4, 0.25
        src = "fallback"
    cx, cy = x + w / 2, y + h / 2
    fw, fh = w * 1.4, h * 1.4
    face = (max(0, cx - fw / 2), max(0, cy - fh / 2), min(1, cx + fw / 2), min(1, cy + fh / 2))
    person = (max(0, cx - 2.5 * w), max(0, y - 0.5 * h), min(1, cx + 2.5 * w), 0.97)
    return face, person, src


def _px(box, ww, hh):
    return (int(box[0] * ww), int(box[1] * hh), max(int(box[2] * ww), int(box[0] * ww) + 2),
            max(int(box[3] * hh), int(box[1] * hh) + 2))


@dataclass
class Series:
    """Các chuỗi từng bước/từng khung mà mọi chỉ số đọc ra. d_* và mag theo bước (n-1), lap_* theo khung (n)."""
    n: int
    face: tuple
    person: tuple
    face_src: str
    detect_frac: float
    d_whole: np.ndarray
    d_face: np.ndarray
    Gf: np.ndarray             # ảnh xám vùng mặt float32 (n, h, w) cho d12
    mag: np.ndarray            # p90 độ dài flow DIS-MEDIUM trong hộp người
    mvec: np.ndarray
    fields: np.ndarray         # trường flow hộp người, nửa độ phân giải, float16
    lap_w: np.ndarray
    lap_f: np.ndarray
    _gap: dict = field(default_factory=dict, repr=False)

    @cached_property
    def mag_med(self):
        return float(np.median(self.mag))

    @cached_property
    def zero(self):
        return (self.mag < 0.25 * self.mag_med) | (self.d_whole < 0.15)

    @cached_property
    def speed5(self):
        return np.convolve(self.mag, np.ones(5) / 5, mode="same")

    def gap_med(self, g):
        if g not in self._gap:
            self._gap[g] = float(np.median(np.abs(self.Gf[g:] - self.Gf[:-g]).mean(axis=(1, 2))))
        return self._gap[g]


def read_frames(path):
    """Khung BGR của một video theo thứ tự (mở lại mỗi lần gọi)."""
    cv2 = _cv2()
    cap = cv2.VideoCapture(str(path))
    try:
        while True:
            ok, f = cap.read()
            if not ok:
                break
            yield f
    finally:
        cap.release()


def analyse(frames, on_frame=None, face_box=None):
    """frames: hàm không đối số trả iterator khung BGR (gọi hai lần: lượt đo bước/flow, lượt độ nét gốc).
    on_frame(f): thêm việc cho lượt 1 (vd thumbnail bộ khớp) để không giải mã thêm lần nữa.
    face_box (x, y, w, h tương đối): bỏ qua dò mặt, dùng hộp có sẵn (cửa sổ ngắn khi xem trước một mối nối)."""
    cv2 = _cv2()
    fd = None
    if face_box is None:
        import mediapipe as mp
        fd = mp.solutions.face_detection.FaceDetection(model_selection=1, min_detection_confidence=0.5)
    grays, boxes = [], []
    W = H = None
    try:
        for f in frames():
            H, W = f.shape[:2]
            if on_frame is not None:
                on_frame(f)
            grays.append(cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (GW, GH), interpolation=cv2.INTER_AREA))
            if fd is not None and len(grays) % 2 == 1:
                r = fd.process(cv2.cvtColor(cv2.resize(f, (W // 2, H // 2)), cv2.COLOR_BGR2RGB))
                if r.detections:
                    bb = max(r.detections, key=lambda d: d.score[0]).location_data.relative_bounding_box
                    boxes.append((bb.xmin, bb.ymin, bb.width, bb.height))
    finally:
        if fd is not None:
            fd.close()
    n = len(grays)
    if n < 8:
        raise ValueError(f"video quá ngắn để đo mối nối ({n} khung)")
    if face_box is not None:
        face, person, face_src = boxes_from_detections([face_box] * n, n)
        face_src = "given"
    else:
        face, person, face_src = boxes_from_detections(boxes, n)
    G = np.array(grays, dtype=np.float32)
    G8 = np.array(grays, dtype=np.uint8)
    del grays
    fx0, fy0, fx1, fy1 = _px(face, GW, GH)
    qx0, qy0, qx1, qy1 = _px(person, GW, GH)

    # ---- chênh lệch xám từng bước
    Dd = np.abs(np.diff(G, axis=0))
    d_whole = Dd.mean(axis=(1, 2))
    d_face = Dd[:, fy0:fy1, fx0:fx1].mean(axis=(1, 2))
    del Dd
    Gf = np.ascontiguousarray(G[:, fy0:fy1, fx0:fx1])
    del G

    # ---- flow từng bước (DIS 180x320) trong hộp người
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    fields, mvec, mag = [], [], []
    for t in range(n - 1):
        fl = dis.calc(G8[t], G8[t + 1], None)[qy0:qy1, qx0:qx1]
        m = np.linalg.norm(fl, axis=2)
        mag.append(float(np.percentile(m, 90)))  # phần đang chuyển động của người, không phải cả khung tĩnh
        mov = m > 0.2
        mvec.append(fl[mov].mean(axis=0) if mov.sum() > 20 else np.zeros(2))
        fields.append(cv2.resize(fl, (fl.shape[1] // 2, fl.shape[0] // 2)).astype(np.float16))
    del G8

    # ---- lượt 2: độ nét ở độ phân giải gốc
    fX0, fY0, fX1, fY1 = _px(face, W, H)
    lap_w, lap_f = [], []
    for f in frames():
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
        lap_w.append(float(cv2.Laplacian(g, cv2.CV_64F).var()))
        lap_f.append(float(cv2.Laplacian(g[fY0:fY1, fX0:fX1], cv2.CV_64F).var()))
    if len(lap_f) != n:
        raise ValueError(f"lượt 2 đọc {len(lap_f)} khung, lượt 1 {n}")
    return Series(n=n, face=face, person=person, face_src=face_src,
                  detect_frac=None if face_box is not None else len(boxes) / max(1, n / 2),
                  d_whole=d_whole, d_face=d_face, Gf=Gf, mag=np.array(mag), mvec=np.array(mvec),
                  fields=np.array(fields), lap_w=np.array(lap_w), lap_f=np.array(lap_f))


# ---------------------------------------------------------------- chỉ số tại một mối nối

def _field_cos(S, b_steps, a_steps):
    Fb = S.fields[b_steps].astype(np.float32).sum(0)
    Fa = S.fields[a_steps].astype(np.float32).sum(0)
    den = math.sqrt(float((Fb ** 2).sum()) * float((Fa ** 2).sum())) + 1e-9
    return float((Fb * Fa).sum() / den)


def inner_rev(S, p):
    """Đảo chiều bên trong B: min theo k trong [s+2, s+24] của cosine trường flow cộng dồn [k-3, k) với [k, k+3),
    chỉ tính khi cả hai phía đi >= 0.5 median. Phía trước không lấy bước cắt s (flow qua hai render vô nghĩa) nên
    chỉ gồm bước của B. Trả (cos, k-s) hoặc (None, None) khi không có k nào đủ nhanh."""
    s, n = p - 1, S.n
    med = S.mag_med
    best = (None, None)
    for k in range(s + INNER_FROM, s + INNER_TO + 1):
        b_steps = np.arange(max(k - 3, s + 1), k)
        a_steps = np.arange(k, min(k + 3, n - 1))
        if len(b_steps) == 0 or len(a_steps) == 0:
            break
        if S.mag[b_steps].mean() < 0.5 * med or S.mag[a_steps].mean() < 0.5 * med:
            continue
        c = _field_cos(S, b_steps, a_steps)
        if best[0] is None or c < best[0]:
            best = (c, k - s)
    return best


def pop(lap, p, J=0):
    """Bước |Δlog2 độ nét| lớn nhất từ khung p-2-J tới p+14 (cầu nằm trước p nên nới J về trước): texture đổi một
    phát thì thấy được dù trung bình trước/sau (sharp_face) gần bằng nhau."""
    lo, hi = max(0, p - POP_FROM - J), min(len(lap) - 1, p + POP_TO)
    if hi <= lo:
        return None
    lg = np.log2(np.maximum(np.asarray(lap[lo:hi + 1], np.float64), 1e-6))
    return float(np.abs(np.diff(lg)).max())


def metrics(S, p, J=0, nd=3):
    """Chỉ số tại khung p (khung đầu của B). J = số khung cầu: mối nối nằm đâu đó trong cầu, nên cửa sổ nhảy nới J
    mỗi bên và chuyển động trước/sau lấy ngoài ±J. Các khoá cũ giống hệt measure.py."""
    n = S.n
    d_whole, d_face, mag, zero, lap_f, lap_w = S.d_whole, S.d_face, S.mag, S.zero, S.lap_f, S.lap_w
    mag_med = S.mag_med
    s = p - 1
    lo, hi = max(0, s - WIN - J), min(n - 2, s + WIN + J)
    ref = np.r_[np.arange(max(0, lo - REF), lo), np.arange(hi + 1, min(n - 1, hi + 1 + REF))]
    rw, rf = np.median(d_whole[ref]), np.median(d_face[ref])
    b_steps = np.arange(max(0, s - 3 - J), max(1, s - J))
    a_steps = np.arange(min(n - 2, s + 1 + J), min(n - 1, s + 4 + J))
    mb, ma = mag[b_steps].mean(), mag[a_steps].mean()
    valid = mb > 0.5 * mag_med and ma > 0.5 * mag_med
    fcos = _field_cos(S, b_steps, a_steps)
    vb, va = S.mvec[b_steps].mean(0), S.mvec[a_steps].mean(0)
    vcos = float(vb @ va / (np.linalg.norm(vb) * np.linalg.norm(va) + 1e-9))
    z0, z1 = max(0, s - 12 - J), min(n - 1, s + 13 + J)
    fz = int(zero[z0:z1].sum())
    mask = np.ones(n - 1, bool)
    mask[z0:z1] = False
    rate = zero[mask].mean() if mask.any() else 0
    exp = rate * (z1 - z0)
    g = 12 + J
    pa, pb = max(0, p - g // 2), min(n - 1, p - g // 2 + g)
    lb, la = lap_f[max(0, p - J - 3):max(1, p - J)].mean(), lap_f[min(n - 3, p + J):min(n, p + J + 3)].mean()
    wb, wa = lap_w[max(0, p - J - 3):max(1, p - J)].mean(), lap_w[min(n - 3, p + J):min(n, p + J + 3)].mean()
    irev, iat = inner_rev(S, p)
    pw, pf = pop(lap_w, p, J), pop(lap_f, p, J)
    nd2 = None if nd is None else 2
    return {
        "jump_whole": _r(d_whole[lo:hi + 1].max() / max(rw, 1e-3), nd),
        "jump_face": _r(d_face[lo:hi + 1].max() / max(rf, 1e-3), nd),
        "jump_at": int(lo + np.argmax(d_face[lo:hi + 1]) - s),
        "d12_face": _r(np.abs(S.Gf[pb] - S.Gf[pa]).mean() / max(S.gap_med(pb - pa), 1e-3), nd),
        "field_cos": _r(fcos, nd) if valid else None,
        "vec_cos": _r(vcos, nd) if valid else None,
        "field_cos_raw": _r(fcos, nd),
        "speed_ratio": _r(ma / max(mb, 1e-4), nd),
        "speed_before": _r(mb / mag_med, nd), "speed_after": _r(ma / mag_med, nd),
        "freeze_n": fz, "freeze_exp": _r(exp, nd2),
        "freeze_x": _r(fz / max(exp, 0.5), nd2),
        "slow_min": _r(S.speed5[z0:z1].min() / max(mag_med, 1e-4), nd),
        "sharp_face": _r(la / max(lb, 1e-3), nd),
        "sharp_whole": _r(wa / max(wb, 1e-3), nd),
        "inner_rev": _r(irev, nd), "inner_at": iat,
        "pop": _r(pw, nd), "pop_face": _r(pf, nd),
    }


def ghost(face_ids, medians):
    """face_ids: face_id các khung p+4..p+8 (None = không thấy mặt); medians: face_id median của hai clip.
    Trả (min face_id, min - min(medians)) hoặc None khi thiếu số."""
    v = [x for x in face_ids if x is not None]
    m = [x for x in medians if x is not None]
    if not v or not m:
        return None, None
    lo = min(v)
    return lo, lo - min(m)


def face_ids(frames, original):
    """face_id (ArcFace, CPU) của từng khung BGR so với ảnh gốc; None nếu không có model."""
    from . import face_id
    if not original or not face_id.available():
        return None
    return [face_id.similarity(f, original) for f in frames]


# ---------------------------------------------------------------- chấm cờ

def derived(r):
    r = dict(r)
    r["speed_dev"] = abs(math.log2(max(r["speed_ratio"], 1e-3)))
    r["sharp_dev"] = abs(math.log2(max(r["sharp_face"], 1e-3)))
    return r


def calibrate(rows):
    """Phân bố tự nhiên theo J từ các vị trí ngẫu nhiên (mỗi dòng có khoá "J"), như aggregate.py của baseline;
    thêm phân bố của inner_rev/pop khi các dòng có các khoá đó."""
    rand = {}
    for r in rows:
        rand.setdefault(r["J"], []).append(derived(r))
    nat = {}
    for J in sorted(rand):
        rs = rand[J]
        nat[J] = {}
        for k in HI + EXT_HI:
            v = np.array([r[k] for r in rs if r.get(k) is not None], float)
            if len(v):
                nat[J][k] = {"p50": float(np.percentile(v, 50)), "p95": float(np.percentile(v, 95)),
                             "p99": float(np.percentile(v, 99))}
        for k in LO + EXT_LO:
            v = np.array([r[k] for r in rs if r.get(k) is not None], float)
            if len(v):
                nat[J][k] = {"p50": float(np.percentile(v, 50)), "p05": float(np.percentile(v, 5)),
                             "p01": float(np.percentile(v, 1))}
    return nat


def nearest(nat, J):
    return min(nat, key=lambda x: (abs(x - J), x))


def _thr(n, k, q):
    """Ngưỡng từ bảng đầy đủ ({k: {p95: ..}}) hoặc bảng gọn NATURAL ({k: số})."""
    v = n.get(k)
    return v.get(q) if isinstance(v, dict) else v


def ratios(r, n):
    """Tỉ số so với ngưỡng (1 = đúng ngưỡng); > 1 là cờ, > 1.5 là cờ mạnh. Bảy cờ cũ giữ đúng công thức baseline."""
    x = {"JUMP": max(r["jump_face"] / _thr(n, "jump_face", "p95"), r["jump_whole"] / _thr(n, "jump_whole", "p95")),
         "MORPH": r["d12_face"] / _thr(n, "d12_face", "p95"),
         "SPEED": r["speed_dev"] / max(_thr(n, "speed_dev", "p95"), 1e-3),
         "SHARP": r["sharp_dev"] / max(_thr(n, "sharp_dev", "p95"), 1e-3),
         "FREEZE": r["freeze_n"] / max(_thr(n, "freeze_n", "p95"), 1.0) if r["freeze_n"] else 0.0}
    if r["field_cos"] is not None:
        x["REVERSE"] = (1 - r["field_cos"]) / max(1 - _thr(n, "field_cos", "p05"), 1e-3)
    x["STALL"] = _thr(n, "slow_min", "p05") / max(r["slow_min"], 1e-3)
    return x


def ext_ratios(r, n):
    """Tỉ số các cờ mới. INNER cùng dạng REVERSE với p05 tự nhiên của chính inner_rev; POP chia ngưỡng cố định;
    GHOST = 1 ở -0.05, 1.5 ở -0.10 (mức mạnh của design)."""
    x = {}
    t = _thr(n, "inner_rev", "p05")
    if r.get("inner_rev") is not None and t is not None:
        x["INNER"] = (1 - r["inner_rev"]) / max(1 - t, 1e-3)
    if r.get("pop") is not None:
        x["POP"] = r["pop"] / POP_MAX
    if r.get("ghost") is not None:
        x["GHOST"] = max(0.0, 1 + 0.5 * (GHOST_MIN - r["ghost"]) / abs(GHOST_MIN))
    return x


def _verdict(x, names):
    flags = [k for k in names if x.get(k, 0) > 1.0]
    strong = [k for k in names if x.get(k, 0) > 1.5]
    return flags, strong


def judge(r, nat):
    """Chấm một mối nối. nat: {J: bảng ngưỡng}. Khoá chính (flags/strong/severity/visibly_bad) chỉ dùng bảy cờ cũ để
    so được với baseline 14/25; "full" gộp cả cờ mới, là luật của design §4 và là severity dùng khi chọn/kiểm."""
    r = derived(r)
    n = nat[nearest(nat, r.get("join_frames", r.get("J", 0)))]
    x = ratios(r, n)
    flags, strong = _verdict(x, FLAGS)
    xe = ext_ratios(r, n)
    eflags, estrong = _verdict(xe, EXT_FLAGS)
    allf, alls = flags + eflags, strong + estrong
    return {"flags": flags, "strong": strong, "severity": round(max(x.values()), 2),
            "ratios": {k: round(v, 3) for k, v in sorted(x.items())},
            "two_flags": len(flags) >= 2, "visibly_bad": len(flags) >= 2 or bool(strong),
            "ext_flags": eflags, "ext_strong": estrong,
            "ext_ratios": {k: round(v, 3) for k, v in sorted(xe.items())},
            "full": {"flags": allf, "strong": alls, "severity": round(max([*x.values(), *xe.values()]), 2),
                     "visibly_bad": len(allf) >= 2 or bool(alls)}}


def severity(r, nat=None):
    """Mức tệ của một mối nối đã render (luật đầy đủ): tỉ số lớn nhất so với ngưỡng. <= 1 là qua."""
    return judge(r, nat or NATURAL)["full"]["severity"]
