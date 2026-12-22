"""Ghép tuần tự, nội suy DIS hai chiều và xử lý nền xanh. Chỉ dùng CPU."""
import math
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import assemble


def _join(part):
    """Số khung nội suy chèn trước clip (phần tử thứ 6); 0 = khung đầu clip là khung cuối clip trước."""
    return int(part[5]) if len(part) > 5 and part[5] else 0


def _head(part, index):
    """Số khung bỏ ở đầu clip (phần tử thứ 7 nếu có). Mặc định: clip nối thẳng (không nội suy) bỏ khung đầu vì nó
    chính là khung cuối clip trước; clip đầu tiên và clip có nội suy giữ khung đầu."""
    if len(part) > 6 and part[6] is not None:
        return int(part[6])
    return 1 if index and not _join(part) else 0


def _frame_count(parts):
    """Số khung 24 FPS `_frames` sinh ra."""
    return sum(p[1] - _head(p, i) + (_join(p) if i else 0) for i, p in enumerate(parts))


def _grade(frame, i, keep, part):
    """Chỉnh vị trí/màu khung thứ `i` của clip như khi ghép (kéo dần theo t = i / (keep - 1))."""
    from .continuation import apply_move, apply_transfer, mix_transfer
    ramp = part[2] if len(part) > 2 else None
    move = part[3] if len(part) > 3 else None
    start = part[4] if len(part) > 4 else None
    t = i / max(1, keep - 1)
    if move is not None:
        frame = apply_move(frame, move, t)
    if start is not None:
        frame = apply_transfer(frame, *mix_transfer(start, ramp, t))
    elif ramp is not None:
        frame = apply_transfer(frame, *ramp, t=t)
    return frame


# Rà chỗ nối trước khi ghép: chỗ nối có bước chuyển > SEAM_RATIO_MAX lần chuyển động bình thường (trung vị bước hai
# clip hai bên) thì bỏ tới SEAM_TRIM_MAX khung cuối clip trước / đầu clip sau để chọn cặp khớp nhất; vẫn lệch thì
# chèn SEAM_JOIN_RANGE khung nội suy. Job 19: 10/11 chỗ nối 1,6-2,4 lần, chỗ vào clip 9 giật 5,1 lần.
SEAM_RATIO_MAX = 2.0  # job 44: chỗ nối 2,24 lần không được sửa, nhìn rõ tay/mặt nhảy
SEAM_TRIM_MAX = 3
SEAM_JOIN_RANGE = (3, 6)
# Hướng chuyển động ở chỗ nối (job 37, 21/12): cả 3 chỗ nối cuối clip trước người mẫu đang hạ xuống, 3 khung sau chỗ
# nối đã bật lên (Veo chỉ thấy ảnh tĩnh, không biết đà), và đầu clip sau khởi động chậm 5-8 khung (0,4-0,5 lần thường).
# Chỉ đo tốc độ (một con số) thì chỗ nối đảo chiều vẫn "đạt". Đo gia tốc: vận tốc trung bình SEAM_HORIZON khung cuối
# clip trước, bước qua chỗ nối, vận tốc SEAM_HORIZON khung đầu clip sau (trường luồng quang học, so từng điểm ảnh);
# gia tốc ở chỗ nối / gia tốc thường trong clip > SEAM_MOTION_MAX thì tìm cách cắt khác (bỏ tới SEAM_HEAD_MAX khung
# đầu clip sau, phần khởi động chậm).
SEAM_HEAD_MAX = 8
SEAM_HORIZON = 3
SEAM_MOTION_MAX = 2.0
# Dưới mức này coi như mượt ngang trong clip: không chấm hơn thua nữa, chọn cách ít can thiệp nhất. (Chia bước qua chỗ
# nối cho số khung nội suy cũng chia nhỏ nhiễu luồng quang học, nên so thẳng thì cách chèn nội suy luôn "đẹp" hơn.)
SEAM_MOTION_OK = 1.5
SEAM_AGENT_SLACK = (1.25, 0.25)  # cách cắt đưa agent chọn không kém cách tốt nhất theo điểm quá chừng này (x, +)
SEAM_OPTIONS = 4  # số cách cắt tối đa mỗi chỗ nối đưa agent chọn


def _small(frame):
    import cv2
    import numpy as np
    from .quality import small_size
    h, w = frame.shape[:2]
    return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), small_size(w, h),
                      interpolation=cv2.INTER_AREA).astype(np.float32)


def _step(a, b):
    import numpy as np
    return float(np.abs(a - b).mean())


def _flow_gray(frame):
    import cv2
    h, w = frame.shape[:2]
    size = (180, 320) if h >= w else (320, 180)
    return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), size, interpolation=cv2.INTER_AREA)


def _motion_gray(frame):
    """Ảnh xám 360x640 để đo hướng chuyển động ở chỗ nối: ở 180x320 cử động thường chỉ ~0,5 điểm ảnh, nhiễu luồng
    quang học lấn át phép trừ vận tốc."""
    import cv2
    h, w = frame.shape[:2]
    size = (360, 640) if h >= w else (640, 360)
    return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), size, interpolation=cv2.INTER_AREA)


def _flow_step(dis, a, b):
    """Phân vị 98 độ dài luồng quang học giữa hai ảnh xám nhỏ (phần đang động nhất)."""
    import numpy as np
    return float(np.percentile(np.linalg.norm(dis.calc(a, b, None), axis=2), 98))


def _scan(part, index, check_cancel, window=SEAM_TRIM_MAX + 1, flow=False):
    """Một lượt đọc clip: (trung vị bước trong đoạn giữ, {i: khung} của `window` khung cuối và đầu, tốc độ luồng
    quang học từng bước — chỉ khi flow, phần tử i-1 là bước vào khung i)."""
    import cv2
    import numpy as np
    path, keep = part[0], part[1]
    head = _head(part, index)
    want = set(range(max(0, keep - window), keep)) | set(range(head, min(keep, head + window)))
    frames, steps, flows, prev, prev_gray = {}, [], [], None, None
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST) if flow else None
    cap = cv2.VideoCapture(str(path))
    try:
        for i in range(keep):
            ok, frame = cap.read()
            if not ok:
                break
            if i % 48 == 0:
                check_cancel()
            small = _small(frame)
            if prev is not None:
                steps.append(_step(prev, small))
            prev = small
            if flow:
                gray = _flow_gray(frame)
                if prev_gray is not None:
                    flows.append(_flow_step(dis, prev_gray, gray))
                prev_gray = gray
            if i in want:
                frames[i] = frame
    finally:
        cap.release()
    return (float(np.median(steps)) if steps else 0.0), frames, flows


def _agent_views(parts, scans, choices, detail=None):
    """Cho từng chỗ nối i: mỗi cách cắt (m, n, bridge, head[, số đo]) trong choices[i] -> đúng các khung sẽ có trong
    video (đã chỉnh màu/vị trí, cân độ nét `detail`, chuyển chi tiết như _frames): seam_agent.SEAM_TAIL khung cuối
    clip trước, khung giữa đoạn nội suy (None khi nối thẳng), seam_agent.SEAM_HEAD khung đầu clip sau; kèm số đo."""
    from . import seam_agent
    views, interp = {}, None
    level = lambda k: detail[k] if detail and k < len(detail) else 0.0
    for i, options in choices.items():
        (_, fa, _), (_, fb, _) = scans[i - 1], scans[i]
        pa, pb = parts[i - 1], parts[i]
        rows = []
        for m, n, bridge, head, *facts in options:
            ka, first = pa[1] - m, head + n
            tail = [k for k in range(ka - seam_agent.SEAM_TAIL - 1, ka) if k in fa]
            lead = [k for k in range(first, first + seam_agent.SEAM_HEAD) if k in fb]
            if len(tail) < 2 or not lead:
                break
            tail = [adjust_detail(_grade(fa[k], k, pa[1], pa), level(i - 1)) for k in tail]
            lead = [adjust_detail(_grade(fb[k], k, pb[1], pb), level(i)) for k in lead]
            if interp is None:
                interp = Interpolator(tail[-1].shape[1], tail[-1].shape[0])
            follow = _handoff(interp, tail[-2], tail[-1], lead[0]) if bridge < HANDOFF_JOIN_MAX else None
            mid = _bridge_frame(interp, tail[-1], lead[0], 0.5, follow) if bridge else None
            if follow is not None and (follow or not bridge):
                lead = [_handed(interp, tail[-1], follow, f, j) for j, f in enumerate(lead)]
            row = {"tail": tail[1:], "mid": mid, "head": lead, "bridge": bridge, "cut_tail": m, "cut_head": n,
                   "handoff": follow is not None}
            if facts:
                row.update(motion=round(facts[0][1], 2), step=round(facts[0][2], 2))
            rows.append(row)
        else:
            views[i] = rows
    return views


def _p98(field):
    import numpy as np
    return float(np.percentile(np.linalg.norm(field, axis=2), 98))


class _SeamMotion:
    """Chấm một chỗ nối: (tổng điểm, gia tốc / gia tốc thường, bước điểm ảnh / chuyển động thường) cho mỗi cách cắt
    (m khung cuối clip trước, n khung đầu clip sau, bridge khung nội suy). Ảnh và luồng quang học được nhớ lại."""

    def __init__(self, part_a, part_b, scan_a, scan_b, head):
        import cv2
        import numpy as np
        self.pa, self.pb = part_a, part_b
        (med_a, self.fa, _), (med_b, self.fb, _) = scan_a, scan_b
        self.normal = max(1e-3, (med_a + med_b) / 2)
        self.keep_a, self.keep_b, self.head = part_a[1], part_b[1], head
        self.dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
        self.images, self.fields = {}, {}
        # Gia tốc thường: cùng phép đo như ở chỗ nối (SEAM_HORIZON khung trước, một bước, SEAM_HORIZON khung sau) đặt ở
        # giữa đoạn liền của một clip: cuối clip trước và sau phần khởi động của clip sau.
        h, samples, speeds = SEAM_HORIZON, [], []
        for side, frames, ka, centers in (("a", self.fa, self.keep_a, [self.keep_a - 1 - h - d for d in (0, 2, 4)]),
                                          ("b", self.fb, None, [head + h + 1 + d for d in (4, 6, 8)])):
            for k in centers:
                if not all(x in frames for x in range(k - 1 - h, k + h + 1)):
                    continue
                key = lambda x: (side, x, ka)
                va = self._field(key(k - 1 - h), key(k - 1)) / h
                j = self._field(key(k - 1), key(k))
                vb = self._field(key(k), key(k + h)) / h
                samples.append((_p98(j - va) + _p98(vb - j)) / 2)
                speeds.append(_p98(va))
        floor = 0.25 * float(np.median(speeds)) if speeds else 0.05
        self.typical = max(.05, floor, float(np.median(samples))) if samples else None

    def _image(self, key):
        if key not in self.images:
            side, k, ka = key
            frame = (_grade(self.fa[k], k, ka, self.pa) if side == "a" else
                     _grade(self.fb[k], k, self.keep_b, self.pb))
            self.images[key] = (_small(frame), _motion_gray(frame))
        return self.images[key]

    def _field(self, x, y):
        if (x, y) not in self.fields:
            self.fields[(x, y)] = self.dis.calc(self._image(x)[1], self._image(y)[1], None)
        return self.fields[(x, y)]

    def score(self, m, n, bridge):
        h = SEAM_HORIZON
        ka, first = self.keep_a - m, self.head + n
        if ka < 2 or first >= self.keep_b - 1 or (ka - 1) not in self.fa or first not in self.fb:
            return None
        last, start = ("a", ka - 1, ka), ("b", first, None)
        ratio = _step(self._image(last)[0], self._image(start)[0]) / (bridge + 1) / self.normal
        motion = None
        if self.typical and all(ka - 1 - d in self.fa for d in range(h + 1)) and \
                all(first + d in self.fb for d in range(h + 1)):
            va = self._field(("a", ka - 1 - h, ka), last) / h
            vb = self._field(start, ("b", first + h, None)) / h
            j = self._field(last, start) / (bridge + 1)
            motion = (_p98(j - va) + _p98(vb - j)) / (2 * self.typical)
        if motion is None:  # không đủ khung để đo hướng: quy bước điểm ảnh về cùng thang
            motion = ratio / SEAM_RATIO_MAX * SEAM_MOTION_MAX
        return max(0.0, motion - SEAM_MOTION_OK) + max(0.0, ratio - SEAM_RATIO_MAX), motion, ratio


def tune_seams(parts, check_cancel=lambda: None, advisor=None):
    """Rà mọi chỗ nối. Trả về (parts đã chỉnh, báo cáo từng chỗ nối). parts trả về có đủ 7 phần tử: (clip, khung giữ,
    màu, vị trí, màu đầu, khung nội suy, khung bỏ ở đầu).

    Chấm theo gia tốc (đảo chiều, đổi tốc độ) và bước điểm ảnh (_SeamMotion). Chỗ nối vượt SEAM_MOTION_MAX hoặc
    SEAM_RATIO_MAX thì thử bỏ tới SEAM_TRIM_MAX khung cuối / SEAM_HEAD_MAX khung đầu, chèn SEAM_JOIN_RANGE khung nội
    suy, chọn cách điểm thấp nhất.

    advisor({i: [cách cắt, xem _agent_views]}) -> {i: {"option": chỉ số, "reason"}} (seam_agent.ask): mỗi chỗ nối đưa
    agent tới SEAM_OPTIONS cách cắt đã chấm — cách tốt nhất theo điểm đứng đầu, các cách khác không kém nó quá
    SEAM_AGENT_SLACK — để agent chọn theo mắt (tay, mặt, sản phẩm, khung nội suy có nhoè không). Agent không chọn
    được cách xấu hơn ngưỡng đó (job 37, 41: agent tự đặt số khung cắt làm chỗ nối xấu hơn, 6/6 lần bị bỏ).

    Đã thử (21/12) chồng hai clip N khung trộn có bù chuyển động thay cho cắt thẳng: trộn vị trí của hai chuyển động
    lệch nhau thì khung trộn phải "đuổi" về quỹ đạo clip sau, tốc độ tụt dưới cả clip sau rồi vọt lại (thử: bước
    4,4,3,3,2,1,1,1,3 thay vì 4,4,2,2,2), gia tốc lớn nhất không giảm. Không dùng."""
    parts = [tuple(p) + (None,) * (7 - len(p)) for p in parts]
    window = SEAM_HEAD_MAX + SEAM_HORIZON + 2
    scans = [_scan(p, i, check_cancel, window, flow=True) for i, p in enumerate(parts)]
    out = [list(p) for p in parts]
    for i, p in enumerate(out):
        p[5] = _join(parts[i]) if i else 0
        p[6] = _head(parts[i], i)
    entries, picks, choices = {}, {}, {}
    x, plus = SEAM_AGENT_SLACK
    for i in range(1, len(parts)):
        b = out[i]
        join = b[5]
        seam = _SeamMotion(parts[i - 1], parts[i], scans[i - 1], scans[i], b[6])
        base = seam.score(0, 0, join)
        if base is None:
            continue
        entries[i] = {"clip": Path(b[0]).name, "before": round(base[2], 2), "motion_before": round(base[1], 2)}
        # bỏ khung / chèn khung nội suy chỉ khi thật sự khớp hơn
        cost = lambda s, m, n, bridge: s[0] + 0.04 * (m + n) + 0.03 * (bridge - join)
        tried = [(cost(base, 0, 0, join), 0, 0, join, base)]
        need = base[1] > SEAM_MOTION_MAX or base[2] > SEAM_RATIO_MAX
        if need:
            bridges = sorted({join, *range(max(join, SEAM_JOIN_RANGE[0]), SEAM_JOIN_RANGE[1] + 1)})
            for m in range(SEAM_TRIM_MAX + 1):
                check_cancel()
                for n in range(SEAM_HEAD_MAX + 1):
                    for bridge in bridges:
                        if (m, n, bridge) == (0, 0, join):
                            continue
                        s = seam.score(m, n, bridge)
                        if s is not None:
                            tried.append((cost(s, m, n, bridge), m, n, bridge, s))
        ranked = sorted(tried, key=lambda t: t[0])  # sắp xếp ổn định: hoà điểm thì giữ nguyên chỗ nối
        picks[i] = local = ranked[0] if need else tried[0]
        # Chỉ hỏi agent ở chỗ nối cần sửa: chỗ nối đã mượt thì agent luôn chọn giữ nguyên (job 39, 41, 42: 7/7 lần
        # "tied, lowest number"), tốn hạn mức agy vô ích.
        if advisor and need:
            options, seen = [local], {local[1:3]}
            for t in ranked:
                if len(options) >= SEAM_OPTIONS:
                    break
                if t[1:3] not in seen and t[4][0] <= local[4][0] * x + plus:
                    options.append(t)
                    seen.add(t[1:3])
            if len(options) > 1:
                choices[i] = options
    if choices:
        views = _agent_views(parts, scans, {i: [(t[1], t[2], t[3], out[i][6], t[4]) for t in options]
                                            for i, options in choices.items()}, detail_levels(parts, check_cancel))
        check_cancel()
        advice = (advisor(views) or {}) if views else {}
        check_cancel()
        for i, options in choices.items():
            entries[i]["options"] = len(options)
            answer = advice.get(i)
            if answer and 0 <= answer.get("option", -1) < len(options):
                picks[i] = options[answer["option"]]
                entries[i].update(by="agent", option=answer["option"] + 1, reason=answer.get("reason", ""))
    for i, entry in entries.items():
        a, b = out[i - 1], out[i]
        join = b[5]
        _, m, n, bridge, s = picks[i]
        if (m, n, bridge) != (0, 0, join):
            a[1] = parts[i - 1][1] - m
            b[6] = b[6] + n
            b[5] = bridge
            entry.update(cut_tail=m, cut_head=n, added_frames=bridge - join, changed=True)
        entry.update(after=round(s[2], 2), motion_after=round(s[1], 2))
    return [tuple(p) for p in out], [entries[i] for i in sorted(entries)]


# Chỗ nối giữa hai clip do model vẽ chi tiết khác nhau (Omni vẽ lại cả khung, mềm hơn Lite ~2 lần): tư thế/vị trí
# hai bên đã khớp (job 43: lệch < 0,1 px, 0,5% điểm ảnh) nhưng ren áo, hoa văn, phông nền là bản vẽ khác -> không có
# cặp khung nào trùng (lệch 4-8 lần bước thường, cắt thẳng hay nội suy 6 khung đều thấy "giật" ở đúng 1 khung).
# Cách xử lý: trong HANDOFF_FRAMES khung đầu clip sau, chuyển động lấy của clip sau, chi tiết chuyển dần từ khung cuối
# clip trước (dịch theo luồng quang học về đúng tư thế khung clip sau) sang clip sau. Job 43: 4,6-7,9 -> 1,3-1,8 lần.
HANDOFF_FRAMES = 18
HANDOFF_JOIN_MAX = 12   # chỗ nối có từ chừng này khung nội suy trở lên (bắt đầu lại từ ảnh gốc) giữ cách nội suy cũ
HANDOFF_GATE = (3.0, 1.0)  # chỉ chuyển chi tiết khi lệch chi tiết > x lần bước thường + y (cùng model: tắt)
# Cân độ nét giữa các clip (Lite ~2300, Omni ~1100 phương sai Laplacian): clip lệch nét quá DETAIL_RATIO_MIN lần
# thì kéo mọi clip về trung bình nhân (làm mềm nhẹ clip nét, làm nét nhẹ clip mềm), để video không nét/mềm xen kẽ.
DETAIL_RATIO_MIN = 1.2
DETAIL_LIMIT = (-1.0, 1.0)
DETAIL_SAMPLES = 6


def _sharpness(frame):
    import cv2
    return float(cv2.Laplacian(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())


def adjust_detail(frame, amount):
    """amount > 0: làm nét (unsharp), < 0: làm mềm (Gauss sigma = -amount), 0: giữ nguyên."""
    import cv2
    if amount > 0.01:
        return cv2.addWeighted(frame, 1 + amount, cv2.GaussianBlur(frame, (0, 0), 1.2), -amount, 0)
    if amount < -0.01:
        return cv2.GaussianBlur(frame, (0, 0), -amount)
    return frame


def detail_levels(parts, check_cancel=lambda: None):
    """Mức chỉnh độ nét cho từng clip (theo thứ tự parts) để các clip nét như nhau; [] = các clip đã đều nét."""
    import cv2
    import numpy as np
    samples = []
    for index, part in enumerate(parts):
        check_cancel()
        head, keep = _head(part, index), part[1]
        cap = cv2.VideoCapture(str(part[0]))
        frames = []
        try:
            for i in np.linspace(head, max(head, keep - 1), DETAIL_SAMPLES).astype(int):
                cap.set(cv2.CAP_PROP_POS_FRAMES, int(i))
                ok, frame = cap.read()
                if ok:
                    frames.append(frame)
        finally:
            cap.release()
        if not frames:
            return []
        samples.append(frames)
    level = [float(np.median([_sharpness(f) for f in fs])) for fs in samples]
    if len(level) < 2 or max(level) < DETAIL_RATIO_MIN * min(level) or min(level) <= 0:
        return []
    target = float(np.exp(np.mean(np.log(level))))
    out = []
    for frames, cur in zip(samples, level):
        lo, hi = (0.0, DETAIL_LIMIT[1]) if cur < target else (DETAIL_LIMIT[0], 0.0)
        for _ in range(12):
            mid = (lo + hi) / 2
            got = float(np.median([_sharpness(adjust_detail(f, mid)) for f in frames]))
            if (got < target) == (cur < target):  # chưa tới đích: chỉnh mạnh hơn
                lo, hi = (mid, hi) if cur < target else (lo, mid)
            else:
                lo, hi = (lo, mid) if cur < target else (mid, hi)
        out.append(round((lo + hi) / 2, 3))
    return out


HANDOFF_TRUST = 0.5  # dịch khung cuối clip trước làm nó đổi quá chừng này phần độ lệch hai clip: luồng không đáng tin


def _handoff(interp, prev, last, first):
    """None: không cần chuyển chi tiết. Ngược lại True/False: có dịch khung cuối clip trước theo luồng quang học
    không. Cần chuyển khi khung đầu clip sau (`first`), sau khi dịch `last` về đúng tư thế, vẫn khác chi tiết hẳn so
    với bước chuyển động thường (`prev` -> `last`): hai clip là hai bản vẽ khác nhau. Luồng giữa hai bản vẽ khác chi
    tiết có thể bám nhầm hoa văn (phông trơn): dịch làm `last` đổi quá HANDOFF_TRUST phần lệch thì chỉ hoà hình."""
    import cv2
    import numpy as np
    small = lambda f: cv2.resize(f, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA).astype(np.float32)
    diff = lambda x, y: float(np.abs(small(x) - small(y)).mean())
    step = diff(prev, last) if prev is not None else 0.0
    moved = interp.carry(last, first)
    rest, gap = diff(moved, first), diff(last, first)
    if min(rest, gap) <= HANDOFF_GATE[0] * step + HANDOFF_GATE[1]:
        return None
    return diff(moved, last) <= HANDOFF_TRUST * gap


def _ease(t):
    return t * t * (3 - 2 * t)


def _bridge_frame(interp, last, frame, t, follow):
    """Khung nội suy thứ t (0-1) từ `last` tới `frame`. follow None: nội suy cũ (trộn hai khung); True: chỉ dịch hình
    `last` (chi tiết chuyển sau, trong HANDOFF_FRAMES khung); False: hoà hình (luồng không đáng tin)."""
    import cv2
    if follow is None:
        return interp.between(last, frame, t)
    return interp.carry(last, frame, _ease(t)) if follow else cv2.addWeighted(last, 1 - t, frame, t, 0)


def _handed(interp, source, follow, frame, j):
    """Khung thứ j (0 = khung đầu giữ lại) của clip sau trong đoạn chuyển chi tiết từ `source`."""
    import cv2
    w = _ease((j + 1) / (HANDOFF_FRAMES + 1))
    return cv2.addWeighted(interp.carry(source, frame) if follow else source, 1 - w, frame, w, 0)


def _frames(parts, width, height, clean, stats, interp=None, detail=None):
    """parts: (clip, số khung giữ[, (gain, shift)[, ma trận dịch[, (gain, shift) đầu clip[, số khung nội suy]]]]).
    Màu và vị trí được kéo dần từ khung đầu tới khung cuối (đủ mức chỉnh), để khung nối khớp ảnh nối đã chỉnh mà
    clip sau bắt đầu. Màu khung đầu: giữ nguyên, hoặc chỉnh theo phần tử thứ 5 khi model đổi màu ngay ảnh đầu vào
    (vd. Omni). Phần tử thứ 6 > 0: clip không nối tiếp khung cuối clip trước (bắt đầu lại từ ảnh gốc) -> giữ khung
    đầu và chèn chừng ấy khung nội suy optical flow từ khung cuối clip trước.
    detail: mức chỉnh độ nét từng clip (detail_levels). Chỗ nối hai bản vẽ khác nhau: chuyển dần chi tiết
    (HANDOFF_FRAMES); khi đó khung nội suy ngắn chỉ dịch hình khung cuối clip trước, không trộn chi tiết."""
    import cv2
    last = prev = None
    for index, part in enumerate(parts):
        path, keep = part[0], part[1]
        head = _head(part, index)
        join = _join(part) if index else 0
        amount = detail[index] if detail and index < len(detail) else 0.0
        if index and last is not None and interp is None:
            interp = Interpolator(width, height)
        source, left, follow = None, 0, False  # khung cuối clip trước (chi tiết), số khung còn chuyển, dịch?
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
                if i < head:
                    continue  # khung đầu là khung cuối clip trước / bị bỏ khi rà chỗ nối
                frame = adjust_detail(_grade(frame, i, keep, part), amount)
                if clean:
                    stats["cleaned_frames"] += int(clean_green(frame))
                if i == head and index and last is not None and join < HANDOFF_JOIN_MAX:
                    follow = _handoff(interp, prev, last, frame)
                    if follow is not None:
                        source, left = last, HANDOFF_FRAMES
                        stats["handoff"] = stats.get("handoff", 0) + 1
                if i == head and join and last is not None:
                    for k in range(1, join + 1):
                        yield _bridge_frame(interp, last, frame, k / (join + 1), None if source is None else follow)
                    if source is not None and not follow:
                        left = 0  # đã hoà hình trong các khung nội suy
                if left:
                    frame = _handed(interp, source, follow, frame, HANDOFF_FRAMES - left)
                    left -= 1
                prev, last = last, frame
                yield frame
        finally:
            cap.release()


def graded_frames(cut, indices, width, height, clean=False):
    """(i, khung đã chỉnh màu/vị trí/độ nét như plan_frames xuất) cho các khung `indices` (tăng dần) của một cut,
    giải mã tuần tự: để lập kế hoạch chỗ nối trên đúng khung sẽ xuất."""
    import cv2
    want = set(indices)
    if not want:
        return
    part = cut.part()
    cap = cv2.VideoCapture(str(cut.clip))
    try:
        for i in range(max(want) + 1):
            ok, frame = cap.read()
            if not ok:
                raise assemble.AssembleError(
                    f"{Path(cut.clip).name} thiếu khung: cần {max(want) + 1}, chỉ đọc được {i}")
            if frame.shape[:2] != (height, width):
                raise assemble.AssembleError(
                    f"{Path(cut.clip).name} có kích thước {frame.shape[1]}x{frame.shape[0]}, "
                    f"khác các clip khác ({width}x{height})")
            if i in want:
                frame = adjust_detail(_grade(frame, i, cut.keep, part), cut.detail)
                if clean:
                    clean_green(frame)
                yield i, frame
    finally:
        cap.release()


def plan_frames(plan, width, height, clean=False, stats=None):
    """Khung xuất theo plan.frame_map (veo_source.joins). Mỗi clip giải mã tuần tự một lần; chỉ khung frame_map dùng
    (và hai đầu khung bắc cầu / chuyển chi tiết) mới được chỉnh màu/vị trí/độ nét. Khung bắc cầu chỗ nối s đi từ khung
    keep-1 của clip trước tới khung head của clip sau; seam.handoff > 0: khung head..head+handoff-1 của clip sau
    chuyển chi tiết từ joins.handoff_source (joins.render_seam). Không có cổng: mọi chỗ nối plan ghi handoff đều
    chuyển. null_plan (handoff 0) cho đúng từng bit khung của _frames khi không chuyển chi tiết."""
    import cv2
    from . import joins
    stats = {"cleaned_frames": 0} if stats is None else stats
    fmap = plan.frame_map
    need = [set() for _ in plan.cuts]
    for e in fmap:
        if e[0] != "bridge":
            need[e[0]].add(e[1])
    for s, seam in enumerate(plan.seams, 1):
        if seam.bridge or seam.handoff:
            need[s - 1].add(plan.cuts[s - 1].keep - 1)
            need[s].add(plan.cuts[s].head)
    if any(seam.handoff for seam in plan.seams):
        stats["handoff"] = sum(1 for seam in plan.seams if seam.handoff)
    pos, last, interp = 0, None, None
    for index, cut in enumerate(plan.cuts):
        seam = plan.seams[index - 1] if index else None
        source = source_lap = None
        part = cut.part()
        stop = max(need[index]) + 1 if need[index] else 0
        if stop > cut.keep:
            raise assemble.AssembleError(f"plan đọc khung {stop - 1} của {Path(cut.clip).name}, chỉ giữ {cut.keep}")
        cap = cv2.VideoCapture(str(cut.clip))
        try:
            for i in range(stop):
                ok, frame = cap.read()
                if not ok:
                    raise assemble.AssembleError(f"{Path(cut.clip).name} thiếu khung: cần {stop}, chỉ đọc được {i}")
                if frame.shape[:2] != (height, width):
                    raise assemble.AssembleError(
                        f"{Path(cut.clip).name} có kích thước {frame.shape[1]}x{frame.shape[0]}, "
                        f"khác các clip khác ({width}x{height})")
                if i < cut.head or i not in need[index]:
                    continue
                frame = adjust_detail(_grade(frame, i, cut.keep, part), cut.detail)
                if clean:
                    stats["cleaned_frames"] += int(clean_green(frame))
                if i == cut.head and seam is not None and (seam.bridge or seam.handoff):
                    if seam.bridge and seam.method != "between":
                        raise assemble.AssembleError(f"plan: chưa hỗ trợ khung bắc cầu kiểu {seam.method}")
                    if last is None:
                        raise assemble.AssembleError("plan: chỗ nối cần khung cuối clip trước nhưng chưa có")
                    interp = interp or Interpolator(width, height)
                    for q in range(seam.bridge):
                        if pos < len(fmap) and fmap[pos] == ("bridge", index, q):
                            pos += 1
                            yield interp.between(last, frame, (q + 1) / (seam.bridge + 1))
                    if seam.handoff:
                        source = joins.handoff_source(interp, last, frame, seam)
                        source_lap = _sharpness(source)
                if pos < len(fmap) and fmap[pos] == (index, i):
                    pos += 1
                    if seam is not None and seam.handoff and i - cut.head < seam.handoff:
                        # khung nguồn cho chỗ nối sau vẫn là khung đã chỉnh chưa trộn (như joins.plan đã đo)
                        yield joins.render_seam(interp, source, frame, i - cut.head, seam.handoff, source_lap)
                    else:
                        yield frame
                if i == cut.keep - 1:
                    last = frame
        finally:
            cap.release()
    if pos != len(fmap):
        raise assemble.AssembleError(f"frame_map sai thứ tự đọc ở khung xuất {pos}: {fmap[pos]}")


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

    def carry(self, a, b, t=1.0):
        """Khung `a` dịch về đúng tư thế khung `b` (t = 1; t < 1: một phần), giữ chi tiết của `a`. Luồng tính trên
        ảnh làm mờ và được làm mượt: hai bản vẽ khác chi tiết (Omni/Lite) thì luồng thô bám nhầm vào hoa văn."""
        import cv2
        if not hasattr(self.local, "dis"):
            self.local.dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
        def gray(frame):
            return cv2.GaussianBlur(cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), None, fx=.5, fy=.5,
                                               interpolation=cv2.INTER_AREA), (0, 0), 1.5)
        flow = cv2.GaussianBlur(self.local.dis.calc(gray(b), gray(a), None), (0, 0), 6)
        flow = cv2.resize(flow, self.size) * 2
        return cv2.remap(a, self.grid + t * flow, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)

    def nudge(self, a, b, t):
        """Khung `a` dịch một phần t (0-1) về phía `b` theo luồng quang học, KHÔNG trộn với `b`: giữ độ nét. Trộn hai
        khung (between) làm mờ chỗ luồng lệch: làm đều nhịp bằng between làm mặt job 29 nét 152 -> 117."""
        import cv2
        if not hasattr(self.local, "dis"):
            self.local.dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
        def gray(frame):
            return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), None, fx=.5, fy=.5,
                              interpolation=cv2.INTER_AREA)
        flow = cv2.resize(self.local.dis.calc(gray(a), gray(b), None), self.size) * 2
        return cv2.remap(a, self.grid - t * flow, None, cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


# Xuất video: FFmpeg mặc định nén kênh màu (4:2:0) kiểu nhanh làm nền xanh đậm thêm ~4 (bão hoà 162 -> 166,5) và
# tối đi ~2 mỗi lần mã hoá; ghép + làm đều nhịp là hai lần (job 31: 162 -> 171, sáng 116 -> 112) — "màu càng ngày
# càng đậm". Tính chính xác (accurate_rnd, full_chroma_int) còn ~1,7; bản trung gian giữ 4:4:4 (gần như không lệch)
# nên chỉ nén 4:2:0 một lần. Gắn hệ màu như clip Veo (tv, ma trận BT.601/smpte170m — đúng ma trận FFmpeg dùng khi
# đổi từ BGR — primaries/transfer bt709): không gắn thì trình phát tự đoán (thường BT.709 cho video HD) và lệch màu.
COLOR_ARGS = ["-sws_flags", "bicubic+accurate_rnd+full_chroma_int", "-colorspace", "smpte170m",
              "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]


def _encoder(output, w, h, rate, intermediate=False):
    """Lệnh FFmpeg nhận khung BGR qua stdin. intermediate: bản trung gian (4:4:4, gần không mất) cho lượt sau."""
    quality = ["-crf", "8", "-pix_fmt", "yuv444p"] if intermediate else ["-crf", "15", "-pix_fmt", "yuv420p"]
    return [assemble.ffmpeg_bin(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
            "-s", f"{w}x{h}", "-r", str(rate), "-i", "-", "-an", *COLOR_ARGS, "-c:v", "libx264", *quality,
            "-preset", "veryfast", "-movflags", "+faststart", str(output)]


# Làm đều nhịp: Veo có nhịp nhích 8 khung (cứ 8 khung một bước lớn hơn ~35%, thấy rõ khi chuyển động chậm) và mỗi
# chỗ nối thành "dừng rồi chạy" (clip trước giảm tốc ở cuối, clip sau khởi động chậm, job 29 giây 14-16). Dàn lại
# thời gian theo lượng chuyển động: tích luỹ chuyển động từng khung, làm trơn trong cửa sổ PACE_WINDOW khung, đọc
# khung theo thời gian mới (khung lẻ nội suy bằng luồng quang học). Số khung giữ nguyên, không khung nào lệch quá
# PACE_SHIFT_MAX khung. Job 29: hết nhịp 8 khung, đoạn gần đứng 0,4-0,5 -> 0,6-0,7, cú vung mạnh nhất 6,5 -> 3,2
# lần chuyển động thường.
PACE_WINDOW = 24
PACE_SHIFT_MAX = 8.0
PACE_NOISE = 0.25   # phần chuyển động dưới mức này (x trung vị) coi là nhiễu nén, không phải cử động
PACE_FLOOR = 0.15   # thời gian vẫn trôi tối thiểu chừng này ở đoạn đứng yên (x trung vị)
PACE_SNAP = 0.3     # lệch thời gian dưới chừng này khung (12 ms) thì lấy nguyên khung gần nhất
# Mỗi khung ra tiến ít nhất chừng này khung nguồn, và không bao giờ xuất một khung nguồn hai lần: job 37 có 11 khung
# lặp (đoạn chậm, hai vị trí liền nhau cùng làm tròn về một khung) — mỗi khung lặp là một lần khựng nhỏ.
PACE_MIN_ADVANCE = 0.35
PACE_STRETCH_MAX = 1.06  # giãn cả video tối đa chừng này cho đủ thời lượng mục tiêu (even_pace min_frames)


def pace_map(steps, window=PACE_WINDOW, shift_max=PACE_SHIFT_MAX):
    """Chuyển động giữa các khung liền nhau (n-1 giá trị) -> vị trí khung nguồn (số thực) cho từng khung ra."""
    import numpy as np
    steps = np.asarray(steps, dtype=float)
    n = len(steps) + 1
    t = np.arange(n, dtype=float)
    if n < window + 2:
        return t
    med = max(float(np.median(steps)), 1e-6)
    c = np.concatenate([[0.0], np.cumsum(np.maximum(steps - PACE_NOISE*med, 0) + PACE_FLOOR*med)])
    k = window // 2
    padded = np.concatenate([2*c[0] - c[k:0:-1], c, 2*c[-1] - c[-2:-k-2:-1]])  # phản chiếu lẻ: giữ đà ở hai đầu
    smooth = np.convolve(padded, np.ones(window + 1)/(window + 1), mode="valid")
    pos = np.interp(smooth, c, t)
    pos = np.maximum.accumulate(np.clip(pos, t - shift_max, t + shift_max))
    pos[0], pos[-1] = 0.0, n - 1.0
    return pos


# Cắt đoạn khựng: người gần đứng yên (chuyển động trung bình 5 khung < STALL_RATIO lần trung vị cả video; job 29:
# 0,7 cắt 27 khung ở 7 đoạn, job 27 vốn đều nhịp chỉ 5 khung) từ
# STALL_MIN khung trở lên thì bỏ bớt khung cho đoạn đó chạy nhanh lên tới STALL_TARGET (tối đa STALL_SPEEDUP lần),
# tổng cộng bỏ không quá STALL_CUT_MAX số khung. Khung gần như đứng yên nên bỏ đi không thành cú nhảy.
# Đo bằng luồng quang học (pixel thật sự dịch chuyển), không bằng chênh lệch điểm ảnh: nhiễu nén và nếp vải làm
# chênh lệch điểm ảnh đoạn đứng yên vẫn ở 0,6 lần bình thường (job 29 giây 14,5-15,0: luồng quang học 0,43-0,57).
STALL_RATIO = 0.7
STALL_MIN = 6
STALL_TARGET = 0.9
STALL_SPEEDUP = 2.5
STALL_CUT_MAX = 0.1


def flow_motion(path, check_cancel=lambda: None):
    """Chuyển động giữa từng cặp khung liền nhau: phân vị 98 độ dài luồng quang học (phần đang động nhất), 180x320."""
    import cv2
    import numpy as np
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
    cap = cv2.VideoCapture(str(path))
    prev, out = None, []
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if len(out) % 120 == 0:
                check_cancel()
            h, w = frame.shape[:2]
            size = (180, 320) if h >= w else (320, 180)
            gray = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), size, interpolation=cv2.INTER_AREA)
            if prev is not None:
                out.append(float(np.percentile(np.linalg.norm(dis.calc(prev, gray, None), axis=2), 98)))
            prev = gray
    finally:
        cap.release()
    return np.array(out)


STALL_SEAM_GUARD = 12  # không cắt khựng trong chừng này khung quanh chỗ nối (job 44: cắt đúng chỗ nối -> nhảy 2,8 lần)


def stall_map(steps, max_cut=None, protect=()):
    """Chuyển động (n-1 giá trị) -> (vị trí khung nguồn cho từng khung ra sau khi cắt bớt đoạn khựng,
    [(khung đầu, khung cuối) các đoạn khựng]). max_cut: cắt tổng cộng không quá chừng này khung (thấp hơn
    STALL_CUT_MAX * n thì dùng nó) — để even_pace còn giãn được tới thời lượng mục tiêu. protect: các khung chỗ nối,
    không cắt trong STALL_SEAM_GUARD khung quanh đó."""
    import numpy as np
    steps = np.asarray(steps, dtype=float)
    n = len(steps) + 1
    idx = np.arange(n, dtype=float)
    if n < 3 * STALL_MIN:
        return idx, []
    r = steps / max(float(np.median(steps)), 1e-6)
    rs = np.convolve(r, np.ones(5) / 5, mode="same")
    cost = np.ones(len(steps))  # thời gian ra cho mỗi bước nguồn (1 = giữ nguyên)
    runs, i = [], 0
    while i < len(rs):
        if rs[i] >= STALL_RATIO:
            i += 1
            continue
        j = i
        while j < len(rs) and rs[j] < STALL_RATIO:
            j += 1
        if j - i >= STALL_MIN:
            runs.append((i, j))
            cost[i:j] = np.clip(rs[i:j] / STALL_TARGET, 1 / STALL_SPEEDUP, 1)
        i = j
    for k in protect or ():
        cost[max(0, int(k) - STALL_SEAM_GUARD):max(0, int(k) + STALL_SEAM_GUARD)] = 1.0
    cut = float((1 - cost).sum())
    limit = STALL_CUT_MAX * n if max_cut is None else max(0.0, min(STALL_CUT_MAX * n, float(max_cut)))
    if cut > limit:  # bớt cắt đều mọi đoạn cho vừa giới hạn
        cost = 1 - (1 - cost) * (limit / cut)
    t = np.concatenate([[0.0], np.cumsum(cost)])
    m = int(np.floor(t[-1] + 1e-6)) + 1
    return np.interp(np.arange(m, dtype=float), t, idx), runs


def even_pace(path, check_cancel=lambda: None, progress=lambda done, total: None, min_frames=None, seams=(),
              cut_stalls=True):
    """Cắt bớt đoạn khựng rồi làm đều nhịp video `path` (ghi đè). Trả về {"max_shift", "frames_interpolated",
    "cut_frames", "stalls" (giây), "frames", "duration", "duplicates_avoided", "stretched"}.

    min_frames: thời lượng mục tiêu (khung). Cắt khựng làm video hụt (job 42: 768 -> 695 khung, 28,96 s cho mục tiêu
    30 s): hụt không quá PACE_STRETCH_MAX thì giãn đều cả video cho đủ (chuyển động chậm đi chừng ấy, không thấy được).

    Đã thử (21/12, job 37) chỉ cắt khựng / dàn nhịp mạnh quanh chỗ nối để giữ nhịp tự nhiên giữa clip: các đoạn
    người mẫu đứng gần yên giữa clip ở lại, đúng chỗ nhìn "khựng" (tốc độ 0,5 s thấp nhất 0,58 -> 0,45), nên vẫn
    làm cả video như nhau."""
    import cv2
    import numpy as np
    cv2.setNumThreads(1)
    path = Path(path)
    info = assemble.probe(path)
    w, h, rate = info["width"], info["height"], info["fps"]
    steps = flow_motion(path, check_cancel)
    n = len(steps) + 1
    # Cắt khựng không quá mức even_pace còn giãn bù được (cắt tới 10% mà chỉ giãn 6% thì video vẫn hụt).
    # Clip ghép được đã ngắn hơn mục tiêu (vd. bỏ chọn bớt clip): không giữ khựng lại vì thời lượng, cắt như thường.
    floor = math.ceil(min_frames / PACE_STRETCH_MAX) if min_frames and n >= min_frames else None
    first, runs = (stall_map(steps, None if floor is None else n - floor, seams) if cut_stalls
                   else (np.arange(n, dtype=float), []))  # cut_stalls False: không cắt đoạn khựng
    # Chuyển động giữa các khung sau khi cắt, rồi làm đều nhịp trên đó; ghép hai ánh xạ thành vị trí khung nguồn.
    moved = np.concatenate([[0.0], np.cumsum(steps)])
    after = np.diff(np.interp(first, np.arange(n), moved))
    second = pace_map(after) if len(after) else np.zeros(1)
    pos = np.interp(second, np.arange(len(first)), first)
    m = len(pos)
    if m > 1:  # mỗi khung ra tiến ít nhất PACE_MIN_ADVANCE khung nguồn (không đứng hình ở đoạn chậm)
        k = np.arange(m) * PACE_MIN_ADVANCE
        pos = np.maximum.accumulate(pos - k) + k
        if pos[-1] > n - 1:
            pos = pos * ((n - 1) / pos[-1])
    shift = float(np.abs(second - np.arange(m)).max()) if m else 0.0
    cut = n - m
    stretched = 1.0
    want = min(min_frames, int(m * PACE_STRETCH_MAX)) if min_frames else 0
    if 1 < m < want:  # hụt nhiều hơn PACE_STRETCH_MAX (clip ghép được đã ngắn sẵn): giãn hết mức cho phép
        stretched = want / m
        pos = np.interp(np.linspace(0, m - 1, want), np.arange(m), pos)
        m = want
    stats = {"max_shift": round(shift, 2), "frames_interpolated": 0, "cut_frames": cut,
             "stalls": [[round(a / rate, 2), round(b / rate, 2)] for a, b in runs],
             "frames": m, "duration": round(m / rate, 3), "duplicates_avoided": 0,
             "stretched": round(stretched, 4)}
    # pos[k] là vị trí khung nguồn của khung ra k. Đổi mốc sau cả cắt, dàn nhịp và giãn.
    stats["seams_at"] = [int(np.argmin(np.abs(pos-x))) for x in seams]
    # Luôn xuất lại (kể cả không đổi nhịp): đầu vào là bản trung gian 4:4:4 của render(intermediate=True).
    n = m  # số khung ra
    interp = Interpolator(w, h)
    tmp = path.with_suffix(".pace.mp4")
    cmd = _encoder(tmp, w, h, rate)
    cap = cv2.VideoCapture(str(path))
    try:
        with subprocess.Popen(cmd, stdin=subprocess.PIPE) as enc, ThreadPoolExecutor(6) as pool:
            ok, a = cap.read()
            ok, b = cap.read()
            b = b if ok else a
            left, pending, shown = 0, [], None
            for k, x in enumerate(pos):
                j, frac = int(x), x - int(x)
                while left < j:
                    ok, nxt = cap.read()
                    left, a, b = left + 1, b, (nxt if ok else b)
                # Lệch dưới PACE_SNAP khung: dùng nguyên khung gần nhất (không nhìn thấy, giữ nét); lệch hơn: dịch
                # khung gần nhất về đúng thời điểm, không trộn hai khung. Khung gần nhất vừa xuất rồi: dịch đúng thời
                # điểm thay vì lặp lại.
                snap = j if frac < PACE_SNAP or j >= len(steps) else j + 1 if frac > 1 - PACE_SNAP else None
                if snap is not None and snap == shown and j < len(steps) and frac > 0:
                    stats["duplicates_avoided"] += 1
                    snap = None
                shown = snap
                if snap == j:
                    pending.append(a)
                elif snap == j + 1:
                    pending.append(b)
                else:
                    near, far, t = (a, b, frac) if frac <= 0.5 else (b, a, 1 - frac)
                    pending.append(pool.submit(interp.nudge, near, far, float(t)))
                    stats["frames_interpolated"] += 1
                if len(pending) == 12 or k == n - 1:
                    check_cancel()
                    for item in pending:
                        enc.stdin.write(item.result() if hasattr(item, "result") else item)
                    pending.clear()
                    if k % 120 == 119 or k == n - 1:
                        progress(k + 1, n)
        if enc.returncode:
            raise assemble.AssembleError("FFmpeg không xuất được video Veo (làm đều nhịp).")
        os.replace(tmp, path)
    finally:
        cap.release()
        tmp.unlink(missing_ok=True)
    return stats


def render(parts, output, settings, progress, join_frames=0, intermediate=False):
    """join_frames > 0 (chế độ từ ảnh gốc): giữ khung đầu mỗi clip và nội suy chừng ấy khung giữa hai clip."""
    import cv2
    cv2.setNumThreads(1)
    info = assemble.probe(parts[0][0])
    w, h, fps = info["width"], info["height"], info["fps"]
    if fps != 24:
        raise assemble.AssembleError("Hậu kỳ Veo cần video gốc 24 FPS.")
    if join_frames:  # chế độ từ ảnh gốc: mọi clip đều bắt đầu từ ảnh gốc
        parts = [(*p[:5], *(None,) * (5 - len(p[:5])), join_frames) for p in parts]
    total = _frame_count(parts)
    to30 = settings.get("interpolate", False)
    rate = 30 if to30 else 24
    count = (total*rate + 12)//24
    stats = {"cleaned_frames": 0, "frames": count, "fps": rate, "width": w, "height": h,
             "duration": round(count/rate, 3), "clips_used": len(parts), "pairs": 0}
    # Vị trí từng chỗ nối trong video ra (khung, theo `rate`, trước khi làm đều nhịp): để đo lại chỗ nối sau này.
    seams, at = [], 0
    for index, p in enumerate(parts):
        if index:
            seams.append(round((at + _join(p) / 2) * rate / 24))
        at += p[1] - _head(p, index) + (_join(p) if index else 0)
    stats["seams_at"] = seams
    detail = detail_levels(parts) if len(parts) > 1 else []
    if detail:
        stats["detail"] = detail
    frames = _frames(parts, w, h, settings.get("clean_logo"), stats, detail=detail)
    tmp = Path(output).with_suffix(".part.mp4")
    cmd = _encoder(tmp, w, h, rate, intermediate)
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


def render_plan(plan, output, settings, progress=lambda done, total: None):
    """Xuất video theo plan (veo_source.joins): đủ độ phân giải, 24 FPS, MỘT lần mã hoá (không bản trung gian, không
    làm đều nhịp sau). Trả thông tin như render(); seams_at là vị trí đúng khung đầu clip sau ở mỗi chỗ nối (lấy từ
    frame_map), plan lưu nguyên trong "plan" (output_info.plan)."""
    import cv2
    cv2.setNumThreads(1)
    info = assemble.probe(plan.cuts[0].clip)
    w, h, fps = info["width"], info["height"], info["fps"]
    if fps != 24:
        raise assemble.AssembleError("Hậu kỳ Veo cần video gốc 24 FPS.")
    count = len(plan.frame_map)
    if not count:
        raise assemble.AssembleError("Plan không có khung nào để xuất.")
    stats = {"cleaned_frames": 0, "frames": count, "fps": 24, "width": w, "height": h,
             "duration": round(count / 24, 3), "clips_used": len(plan.cuts), "pairs": 0, "seams_at": plan.outs()}
    if any(c.detail for c in plan.cuts):
        stats["detail"] = [c.detail for c in plan.cuts]
    frames = plan_frames(plan, w, h, settings.get("clean_logo"), stats)
    tmp = Path(output).with_suffix(".part.mp4")
    try:
        with subprocess.Popen(_encoder(tmp, w, h, 24), stdin=subprocess.PIPE) as enc:
            for k, frame in enumerate(frames):
                enc.stdin.write(frame)
                if k % 60 == 59 or k == count - 1:
                    progress(k + 1, count)
        if enc.returncode:
            raise assemble.AssembleError("FFmpeg không xuất được video Veo.")
        os.replace(tmp, output)
    finally:
        frames.close()
        tmp.unlink(missing_ok=True)
    stats["plan"] = plan.to_json()
    return stats
