"""Kế hoạch ghép clip Veo (plan): dùng clip nào, đọc khung nào, chỗ nối làm gì, và khung xuất thứ k lấy từ đâu.

Plan là dữ liệu thuần (dataclass đóng băng, ra JSON được): cùng clip + cùng cài đặt thì cùng plan, nên ghép lại không
đổi cách nối và bản đã xuất đo lại được đúng chỗ nối (frame_map) mà không phải dò. render.render_plan xuất video từ
plan trong một lượt giải mã, một lần mã hoá.

frame_map[k] = (cut, src): khung xuất k là khung src (đếm từ 0 trong file) của cuts[cut], đã chỉnh màu/vị trí/độ nét;
             = ("bridge", s, q): khung bắc cầu thứ q (0-based) của chỗ nối s, nằm ngay trước cuts[s] (s = 1..).
Chỗ nối s (seams[s - 1]) nối cuts[s - 1] với cuts[s]. Khung bỏ (cắt khựng, khớp thời lượng) chỉ là khung không có
trong frame_map; thứ tự trong frame_map luôn theo thứ tự đọc (clip trước rồi clip sau, khung tăng dần).

null_plan(parts) dựng lại đúng cách nối hiện tại từ parts cũ (render._frames), không rà chỗ nối, không làm đều
nhịp, không chuyển chi tiết: mốc để các bước sau so sánh.
"""
from dataclasses import asdict, dataclass
from pathlib import Path

from . import assemble, render

PLAN_VERSION = 1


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
    khung bắc cầu vẽ bằng `method` ("between": hoà hai khung theo luồng quang học, cách cũ)."""
    kind: str
    bridge: int = 0
    method: str = "between"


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
