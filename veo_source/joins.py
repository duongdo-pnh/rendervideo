"""Kế hoạch ghép clip Veo (plan): dùng clip nào, đọc khung nào, chỗ nối làm gì, và khung xuất thứ k lấy từ đâu.

Plan là dữ liệu thuần (dataclass đóng băng, ra JSON được): cùng clip + cùng cài đặt thì cùng plan, nên ghép lại không
đổi cách nối và bản đã xuất đo lại được đúng chỗ nối (frame_map) mà không phải dò. render.render_plan xuất video từ
plan trong một lượt giải mã, một lần mã hoá.

frame_map[k] = (cut, src): khung xuất k là khung src (đếm từ 0 trong file) của cuts[cut], đã chỉnh màu/vị trí/độ nét;
             = ("bridge", s, q): khung bắc cầu thứ q (0-based) của chỗ nối s, nằm ngay trước cuts[s] (s = 1..).
Chỗ nối s (seams[s - 1]) nối cuts[s - 1] với cuts[s]. Khung bỏ (cắt khựng, khớp thời lượng) chỉ là khung không có
trong frame_map; thứ tự trong frame_map luôn theo thứ tự đọc (clip trước rồi clip sau, khung tăng dần).

null_plan(parts) dựng lại đúng cách nối hiện tại từ parts cũ (render._frames), không rà chỗ nối, không làm đều
nhịp, không chuyển chi tiết: mốc để các bước sau so sánh. plan(parts) = null_plan + chuyển chi tiết ở MỌI chỗ nối
(seams[].handoff = K khung, chọn theo độ tin của luồng quang học), render_seam vẽ từng khung chuyển.
"""
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import assemble, render

PLAN_VERSION = 2   # 2: Seam.handoff (chuyển chi tiết) — cùng clip, plan bản 1 cho khung khác

# Chuyển chi tiết (texture handoff) ở mọi chỗ nối: hai bên là hai lần render khác nhau (khung đầu B vẽ lại từ ảnh
# nối) nên tư thế liền mà ren áo/tóc/phông là bản vẽ khác -> bước qua chỗ nối 2,3-3,8 lần bước thường dù cắt đúng chỗ.
# Trong K khung đầu B: chuyển động là của B, chi tiết lấy khung cuối A dịch (carry) về đúng tư thế B rồi nhạt dần
# sang B (w = smoothstep(k/(K+1))). Bỏ cổng HANDOFF_GATE/HANDOFF_JOIN_MAX cũ: cổng chỉ bật ở 1-2 chỗ nối mỗi job, các
# chỗ nối thẳng Lite->Lite (cùng model) vẫn giật. Đo (design D, 6 chỗ nối thẳng): 2,30-3,84 -> 1,22-1,67.
HANDOFF_K = (10, 8, 6)        # K dài nhất còn tin được luồng; không có thì K ngắn nhất
HANDOFF_MOTION_MAX = 5.0      # tổng bước B[head-1] -> B[head+K-1] (x bước thường): đi xa hơn thì warp lệch
HANDOFF_ROUNDTRIP_MAX = 1.5   # median lỗi đi-về của luồng carry (px, ảnh 1/2) ở vùng mặt/tay khung B cuối
# Trộn hai bản vẽ lệch nhau làm khung mềm đi (độ nét 0,79-0,88, nhảy độ nét 0,23-0,29): làm nét lại (unsharp σ 1,2,
# lượng nhỏ nhất trong [0, 2], chia đôi 8 lần) tới độ nét nội suy nhân giữa khung nguồn A và khung B.
RESTORE_MAX = 2.0
RESTORE_STEPS = 8
FACE_HALF, HAND_HALF = 0.12, 0.09   # nửa cạnh hộp mặt/tay, theo cạnh ngắn của khung


def _floats(x, shape):
    """Mảng số (gain/shift, ma trận) -> tuple số thực lồng nhau (ra JSON được, so sánh được). None giữ None."""
    import numpy as np
    if x is None:
        return None
    a = np.asarray(x, np.float64).reshape(shape)
    return tuple(tuple(float(v) for v in row) for row in a)


def _ramp(x):
    """(gain, shift) mỗi kênh LAB: hai mảng 3 số, hoặc None."""
    if x is None:
        return None
    gain, shift = x
    return _floats(gain, (1, 3))[0], _floats(shift, (1, 3))[0]


def _array(x):
    """Ngược lại của _floats: float32 như continuation tạo ra (_lab_stats, body_transform), để màu ra giống từng bit."""
    import numpy as np
    return None if x is None else np.asarray(x, np.float32)


@dataclass(frozen=True)
class Cut:
    """Một đoạn clip trong video: đọc khung [0, keep) của file, dùng từ khung head. Màu/vị trí kéo dần theo
    t = i / (keep - 1) như render._grade (keep chỉ chuẩn hoá đường chỉnh màu; khung nào được xuất do frame_map)."""
    clip: str
    keep: int
    head: int = 0
    ramp: tuple = None     # (gain, shift) màu khung keep-1 về ảnh gốc
    move: tuple = None     # ma trận 2x3 đưa người về vị trí ảnh gốc
    start: tuple = None    # (gain, shift) màu khung đầu về ảnh đầu vào (Omni vẽ lại khung đầu)
    detail: float = 0.0    # mức chỉnh độ nét (render.detail_levels)

    def part(self):
        """Dạng part cũ cho render._grade."""
        ramp = None if self.ramp is None else tuple(_array(v) for v in self.ramp)
        start = None if self.start is None else tuple(_array(v) for v in self.start)
        return (self.clip, self.keep, ramp, _array(self.move), start)


@dataclass(frozen=True)
class Seam:
    """Chỗ nối vào một cut. kind "direct": khung đầu clip sau sinh từ khung cuối clip trước (nối thẳng);
    "free": hai clip không nối tiếp (bắt đầu lại từ ảnh gốc, khung đầu bị vẽ lại, ghép đoạn) -> chèn `bridge`
    khung bắc cầu vẽ bằng `method` ("between": hoà hai khung theo luồng quang học, cách cũ).
    handoff: số khung nguồn đầu clip sau (từ head) chuyển chi tiết từ khung nguồn A (render_seam); 0 = cắt thẳng."""
    kind: str
    bridge: int = 0
    method: str = "between"
    handoff: int = 0


@dataclass(frozen=True)
class Plan:
    cuts: tuple
    seams: tuple
    frame_map: tuple
    target: int = None     # số khung mục tiêu (chỉ ghi lại; frame_map quyết định độ dài)
    version: int = PLAN_VERSION

    def outs(self):
        """Vị trí (khung xuất) của khung đầu tiên lấy từ clip sau ở mỗi chỗ nối (sau khung bắc cầu)."""
        first = {}
        for k, e in enumerate(self.frame_map):
            if e[0] != "bridge":
                first.setdefault(e[0], k)
        return [first.get(s) for s in range(1, len(self.cuts))]

    def to_json(self):
        """Dạng lưu trong output_info.plan; clips/keeps/seams[].out/.bridge là các khoá tools/seam_bench.py đọc."""
        outs = self.outs()
        return {
            "version": self.version, "target": self.target,
            "clips": [Path(c.clip).name for c in self.cuts], "keeps": [c.keep for c in self.cuts],
            "cuts": [_listed(asdict(c)) for c in self.cuts],
            "seams": [dict(asdict(s), out=o) for s, o in zip(self.seams, outs)],
            "frame_map": [list(e) for e in self.frame_map],
        }

    @classmethod
    def from_json(cls, data):
        if data.get("version") != PLAN_VERSION:
            raise ValueError(f"plan phiên bản {data.get('version')}, code đọc phiên bản {PLAN_VERSION}")
        return cls(cuts=tuple(Cut(**_tupled(c)) for c in data["cuts"]),
                   seams=tuple(Seam(**{k: v for k, v in s.items() if k != "out"}) for s in data["seams"]),
                   frame_map=tuple(tuple(e) for e in data["frame_map"]), target=data.get("target"),
                   version=data["version"])


def _listed(x):
    return [_listed(v) for v in x] if isinstance(x, (list, tuple)) else (
        {k: _listed(v) for k, v in x.items()} if isinstance(x, dict) else x)


def _tupled(x):
    return tuple(_tupled(v) for v in x) if isinstance(x, list) else (
        {k: _tupled(v) for k, v in x.items()} if isinstance(x, dict) else x)


def null_plan(parts, check_cancel=lambda: None, target=None):
    """Plan đúng như render._frames ghép `parts` hôm nay (khung nối thẳng bỏ khung đầu trùng, khung bắc cầu
    `between` ở chỗ có join, độ nét cân theo detail_levels), nhưng không chuyển chi tiết ở chỗ nối."""
    detail = render.detail_levels(parts, check_cancel) if len(parts) > 1 else []
    cuts, seams, fmap = [], [], []
    for k, p in enumerate(parts):
        head, keep = render._head(p, k), int(p[1])
        if keep <= head:
            raise assemble.AssembleError(f"{Path(p[0]).name}: không còn khung nào (giữ {keep}, bỏ đầu {head})")
        get = lambda i: p[i] if len(p) > i else None  # noqa: E731
        cuts.append(Cut(clip=str(p[0]), keep=keep, head=head, ramp=_ramp(get(2)), move=_floats(get(3), (2, 3)),
                        start=_ramp(get(4)), detail=float(detail[k]) if k < len(detail) else 0.0))
        if k:
            join = render._join(p)
            seams.append(Seam(kind="free" if join else "direct", bridge=join))
            fmap += [("bridge", k, q) for q in range(join)]
        fmap += [(k, i) for i in range(head, keep)]
    return Plan(cuts=tuple(cuts), seams=tuple(seams), frame_map=tuple(fmap), target=target)


# ---------------------------------------------------------------- chuyển chi tiết ở chỗ nối

def handoff_source(interp, last, first, seam):
    """Khung nguồn chi tiết A_x: nối thẳng = khung cuối A đã chỉnh (đúng ảnh nối B bắt đầu); có khung bắc cầu = khung
    bắc cầu cuối (cùng phép tính plan_frames xuất). Không phụ thuộc khung nào bị bỏ sau này (frame_map)."""
    return interp.between(last, first, seam.bridge / (seam.bridge + 1)) if seam.bridge else last


def restore(frame, target):
    """Làm nét lại `frame` tới độ nét (phương sai Laplacian) `target`: lượng unsharp nhỏ nhất trong [0, RESTORE_MAX]
    (chia đôi RESTORE_STEPS lần). Đã đủ nét thì giữ nguyên; không bao giờ làm nét hơn đích."""
    import cv2
    if render._sharpness(frame) >= target:
        return frame
    blur = cv2.GaussianBlur(frame, (0, 0), 1.2)
    usm = lambda a: cv2.addWeighted(frame, 1 + a, blur, -a, 0)  # noqa: E731  (= render.adjust_detail)
    lo, hi = 0.0, RESTORE_MAX
    for _ in range(RESTORE_STEPS):
        mid = (lo + hi) / 2
        if render._sharpness(usm(mid)) < target:
            lo = mid
        else:
            hi = mid
    return usm(hi)


def _mix(moved, frame, w, source_lap):
    """Trộn khung A đã dịch (`moved`) với khung B theo w rồi làm nét lại tới lap(A)^(1-w) * lap(B)^w."""
    import cv2
    out = cv2.addWeighted(moved, 1 - w, frame, w, 0)
    return restore(out, source_lap ** (1 - w) * render._sharpness(frame) ** w)


def render_seam(interp, source, frame, j, k, source_lap=None):
    """Khung nguồn thứ j (0 = khung head của clip sau) trong k khung chuyển chi tiết từ `source` (handoff_source).
    Trọng số theo khung nguồn, không theo khung xuất: bỏ bớt khung (làm đều nhịp) không đổi các khung còn lại."""
    w = render._ease((j + 1) / (k + 1))
    lap = render._sharpness(source) if source_lap is None else source_lap
    return _mix(interp.carry(source, frame), frame, w, lap)


def _carry_flow(dis, a, b):
    """Luồng b -> a đúng như Interpolator.carry tính (xám 1/2 làm mờ, luồng làm mượt σ 6), ở độ phân giải 1/2."""
    import cv2
    def gray(frame):
        return cv2.GaussianBlur(cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), None, fx=.5, fy=.5,
                                           interpolation=cv2.INTER_AREA), (0, 0), 1.5)
    return cv2.GaussianBlur(dis.calc(gray(b), gray(a), None), (0, 0), 6)


def roundtrip(a, b, boxes=()):
    """Median lỗi đi-về |F_ba(x) + F_ab(x + F_ba(x))| (px, ảnh 1/2) của luồng carry giữa a và b, trong các hộp
    (tương đối 0-1, toạ độ của b); không có hộp thì cả khung. Lớn = carry(a -> b) không tin được (bám nhầm)."""
    import cv2
    import numpy as np
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    ba, ab = _carry_flow(dis, a, b), _carry_flow(dis, b, a)
    h, w = ba.shape[:2]
    grid = np.stack(np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32)), axis=2)
    back = cv2.remap(ab, grid + ba, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    err = np.linalg.norm(ba + back, axis=2)
    mask = np.zeros((h, w), bool)
    for x0, y0, x1, y1 in boxes:
        mask[int(y0 * h):max(int(y1 * h), int(y0 * h) + 1), int(x0 * w):max(int(x1 * w), int(x0 * w) + 1)] = True
    return float(np.median(err[mask] if mask.any() else err))


def regions(frame):
    """Hộp mặt và hai bàn tay (tương đối 0-1) theo MediaPipe Pose ảnh tĩnh: chỗ warp sai nhìn thấy rõ nhất.
    [] nếu không thấy (khi đó roundtrip lấy cả khung)."""
    import cv2
    import mediapipe as mp
    h, w = frame.shape[:2]
    small = cv2.resize(frame, (round(w * 512 / max(w, h)), round(h * 512 / max(w, h))))
    with mp.solutions.pose.Pose(static_image_mode=True) as pose:
        r = pose.process(cv2.cvtColor(small, cv2.COLOR_BGR2RGB)).pose_landmarks
    if not r:
        return []
    out = []
    short = min(w, h)
    for idx, half in ((0, FACE_HALF), (15, HAND_HALF), (16, HAND_HALF)):   # mũi, cổ tay trái/phải
        p = r.landmark[idx]
        if p.visibility < 0.5:
            continue
        hx, hy = half * short / w, half * short / h
        out.append((max(0.0, p.x - hx), max(0.0, p.y - hy), min(1.0, p.x + hx), min(1.0, p.y + hy)))
    return out


def handoff_len(source, ref, heads, med, boxes=(), fixed=None):
    """Chọn K: dài nhất trong HANDOFF_K mà B đi chưa quá HANDOFF_MOTION_MAX bước thường từ `ref` (khung trước khung
    head) tới khung chuyển cuối, và luồng carry nguồn -> khung đó còn khớp đi-về (<= HANDOFF_ROUNDTRIP_MAX).
    heads: khung B từ head (đã chỉnh), med: bước thường quanh chỗ nối. fixed: K cố định (bộ đo). Trả (K, chi tiết)."""
    from . import seam_metrics as sm
    thumbs = [sm.thumb(f) for f in [ref, *heads]]
    motion, run = [], 0.0
    for a, b in zip(thumbs, thumbs[1:]):
        run += sm.step(a, b)
        motion.append(run / max(med, 1e-6))
    tried = []
    if fixed:
        k = min(int(fixed), len(heads))
        return k, {"k": k, "fixed": True, "motion": round(motion[k - 1], 3) if k else None}
    for k in HANDOFF_K:
        if k > len(heads):
            continue
        rt = roundtrip(source, heads[k - 1], boxes) if motion[k - 1] <= HANDOFF_MOTION_MAX else None
        tried.append({"k": k, "motion": round(motion[k - 1], 3), "roundtrip": None if rt is None else round(rt, 3)})
        if rt is not None and rt <= HANDOFF_ROUNDTRIP_MAX:
            return k, {"k": k, "tried": tried}
    k = min(min(HANDOFF_K), len(heads))
    return k, {"k": k, "tried": tried, "fallback": True}


def _probe(plan, width, height, clean, check_cancel):
    """Một lượt đọc mỗi clip cho việc chọn K: thumbnail đã chỉnh đuôi A [keep-61, keep) và đầu B [head-1, head+72),
    khung đầy đủ A[keep-1] và B[head-1 .. head+max(K)). Trả (tails, heads) theo chỉ số cut."""
    from . import seam_metrics as sm
    kmax = max(HANDOFF_K)
    want = [dict() for _ in plan.cuts]   # i -> có giữ khung đầy đủ không
    for s in range(1, len(plan.cuts)):
        a, b = plan.cuts[s - 1], plan.cuts[s]
        for i in range(max(0, a.keep - 61), a.keep):
            want[s - 1][i] = want[s - 1].get(i, False) or i == a.keep - 1
        for i in range(max(0, b.head - 1), min(b.keep, b.head + 72)):
            want[s][i] = want[s].get(i, False) or i < b.head + kmax
    thumbs, full = [dict() for _ in plan.cuts], [dict() for _ in plan.cuts]
    for c, cut in enumerate(plan.cuts):
        check_cancel()
        for i, frame in render.graded_frames(cut, sorted(want[c]), width, height, clean):
            thumbs[c][i] = sm.gray(frame)
            if want[c][i]:
                full[c][i] = frame
    return thumbs, full


def _seam_med(ta, a, tb, b):
    """Bước thường của cặp clip: median bước trong [s-60, s-12) (đuôi A) và [s+24, s+72) (đầu B), như
    seam_metrics.local_med nhưng đếm trong từng clip (không có bước qua chỗ nối)."""
    import numpy as np
    from . import seam_metrics as sm
    st = [sm.step(ta[i], ta[i + 1]) for i in range(a.keep - 61, a.keep - 13) if i in ta and i + 1 in ta]
    st += [sm.step(tb[i], tb[i + 1]) for i in range(b.head + 23, b.head + 71) if i in tb and i + 1 in tb]
    if not st:  # clip quá ngắn: mọi bước có được
        st = [sm.step(t[i], t[i + 1]) for t in (ta, tb) for i in sorted(t) if i + 1 in t]
    return float(np.median(st)) if st else 1.0


def plan(parts, check_cancel=lambda: None, target=None, clean=False, fixed_k=None, find_regions=regions,
         report=None):
    """Plan ghép: null_plan + chuyển chi tiết ở mọi chỗ nối (nối thẳng, regen, bắt đầu lại), K thích nghi theo
    handoff_len. Hàm thuần của khung đã giải mã (cv2 một luồng): cùng clip + cùng cài đặt thì cùng plan.
    fixed_k: K cố định (đối chứng của bộ đo). report: list nhận chi tiết chọn K từng chỗ nối."""
    import cv2
    cv2.setNumThreads(1)
    base = null_plan(parts, check_cancel, target)
    if len(base.cuts) < 2:
        return base
    info = assemble.probe(base.cuts[0].clip)
    width, height = info["width"], info["height"]
    interp = render.Interpolator(width, height)
    thumbs, full = _probe(base, width, height, clean, check_cancel)
    seams = []
    for s, seam in enumerate(base.seams, 1):
        check_cancel()
        a, b = base.cuts[s - 1], base.cuts[s]
        heads = [full[s][i] for i in range(b.head, min(b.keep, b.head + max(HANDOFF_K)))]
        if not heads or a.keep - 1 not in full[s - 1]:
            seams.append(seam)
            continue
        source = handoff_source(interp, full[s - 1][a.keep - 1], heads[0], seam)
        ref = full[s].get(b.head - 1, heads[0]) if not seam.bridge else heads[0]
        med = _seam_med(thumbs[s - 1], a, thumbs[s], b)
        k, why = handoff_len(source, ref, heads, med, () if fixed_k else find_regions(source), fixed_k)
        seams.append(replace(seam, handoff=k))
        if report is not None:
            report.append({"seam": s, "clip": Path(b.clip).name, "med": round(med, 4), **why})
    return replace(base, seams=tuple(seams))
