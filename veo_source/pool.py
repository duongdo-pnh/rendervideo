"""Chế độ "từ ảnh gốc, ghép đoạn giống nhau" (pool): mọi clip Veo đều tạo từ ảnh gốc; video ra ghép từ các đoạn của
bất kỳ clip nào, không theo thứ tự tạo, nhảy từ đoạn này sang đoạn khác ở chỗ hai khung giống nhau (tư thế + hướng
chuyển động) — kiểu "video texture". Thiếu chất liệu thì dùng lại đoạn đã có (loop) ở chỗ nối êm.

Các bước:
1. features: mỗi khung -> ảnh xám nhỏ đã làm mờ (bố cục, tư thế; bỏ chi tiết vẽ lại).
2. transitions: cặp (i, j) — đang phát khung i, khung kế tiếp tự nhiên là i+1; nhảy sang j nếu j giống i+1 trong một
   cửa sổ WINDOW khung (giữ cả hướng chuyển động, không chỉ một khung). Chi phí = lệch / bước chuyển động thường.
3. plan: dò chùm (beam) chuỗi đoạn đủ thời lượng, ít chi phí nhảy, ưu tiên khung chưa dùng, đoạn không ngắn quá.
"""
import math
from pathlib import Path

FEAT_SIZE = (72, 128)      # (rộng, cao) ảnh so khung
WINDOW = (-2, 2)           # so khung i+k với j+k, k trong [-2, 2)
# Đo job 12 (6 clip từ ảnh gốc): khung của hai clip khác nhau chỉ giống nhau ở đầu clip (0,3-0,6 lần bước thường);
# sau đó khung giống nhất ở clip khác vẫn lệch 4-20 lần — người mẫu hiếm khi đi qua cùng tư thế ở hai clip. Nên nhảy
# được tới JUMP_MAX lần, chỗ lệch nhiều thì chèn khung nội suy (tới JOIN_MAX, như chế độ từ ảnh gốc cũ).
JUMP_MAX = 12.0            # nhảy được khi lệch không quá chừng này lần bước chuyển động thường
JUMP_DIRECT = 1.5          # dưới mức này cắt thẳng; trên thì chèn khung nội suy
JOIN_MAX = 12              # khung nội suy tối đa ở một chỗ nhảy
MIN_SEGMENT = 48           # đoạn ngắn nhất (2 s): nhảy dày quá nhìn như giật
GOOD_SEGMENT = 96          # đoạn từ 4 s trở lên không bị phạt
NEAR = 48                  # nhảy trong cùng clip phải cách chỗ phát tự nhiên >= 2 s (lặp lại đoạn ngắn nhìn như giật lùi)
PER_CLIP = 2               # số chỗ nhảy tốt nhất vào mỗi clip giữ cho mỗi khung
BEAM = 200                 # chùm hẹp (24) bỏ sót chuỗi tốt: job 12 điểm 88 -> 45
REUSE_PENALTY = 4.0        # mỗi giây dùng lại khung đã phát: dùng hết chất liệu mới rồi mới lặp lại
DUPLICATE = 0.6            # hai clip lệch trung bình dưới chừng này lần bước thường: Flow trả trùng một video
SHORT_PENALTY = 1.0        # đoạn MIN_SEGMENT: phạt chừng này, giảm dần tới 0 ở GOOD_SEGMENT


def features(clips, check_cancel=lambda: None):
    """clips: [(đường dẫn, khung đầu, khung cuối + 1)] -> (ma trận N x d, [(clip, khung)] cho từng hàng)."""
    import cv2
    import numpy as np
    rows, index = [], []
    for c, (path, lo, hi) in enumerate(clips):
        cap = cv2.VideoCapture(str(path))
        try:
            cap.set(cv2.CAP_PROP_POS_FRAMES, lo)
            for f in range(lo, hi):
                if f % 48 == 0:
                    check_cancel()
                ok, frame = cap.read()
                if not ok:
                    break
                g = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), FEAT_SIZE, interpolation=cv2.INTER_AREA)
                rows.append(cv2.GaussianBlur(g.astype(np.float32), (0, 0), 1.0).ravel())
                index.append((c, f))
        finally:
            cap.release()
    return np.stack(rows) if rows else np.zeros((0, FEAT_SIZE[0] * FEAT_SIZE[1]), np.float32), index


def distances(feats):
    """RMS lệch mức xám giữa mọi cặp khung."""
    import numpy as np
    sq = (feats ** 2).sum(1)
    d2 = sq[:, None] + sq[None, :] - 2.0 * feats @ feats.T
    return np.sqrt(np.maximum(d2, 0.0) / feats.shape[1])


def transitions(index, dist):
    """{i: [(chi phí, j)]} PER_CLIP chỗ nhảy tốt nhất vào mỗi clip sau khi phát khung i (chi phí theo lần bước thường), và bước thường."""
    import numpy as np
    n = len(index)
    cid = np.array([c for c, _ in index])
    frame = np.array([f for _, f in index])
    same_next = np.r_[cid[1:] == cid[:-1], False]
    nxt = np.where(same_next, np.arange(n) + 1, -1)
    prv = np.where(np.r_[False, cid[1:] == cid[:-1]], np.arange(n) - 1, -1)
    steps = dist[np.arange(n)[nxt >= 0], nxt[nxt >= 0]]
    step = max(float(np.median(steps)) if len(steps) else 1.0, 1e-3)

    def shift(rows, by):  # hàng cách `by` khung trong cùng clip, -1 nếu ra ngoài
        rows = rows.copy()
        for _ in range(abs(by)):
            ok = rows >= 0
            rows[ok] = (nxt if by > 0 else prv)[rows[ok]]
        return rows

    all_rows = np.arange(n)
    clip_ids = sorted(set(cid.tolist()))
    clip_rows = {c: np.flatnonzero(cid == c) for c in clip_ids}
    shifted = {k: shift(all_rows, k) for k in range(*WINDOW)}
    need = (WINDOW[1] - WINDOW[0]) - 1  # cho phép thiếu một khung ở mép clip
    out = {}
    for i in range(n):
        a = nxt[i]  # khung tự nhiên sau i
        if a < 0:
            continue
        total, count = np.zeros(n), np.zeros(n)
        for k, js in shifted.items():
            ak = shifted[k][a]
            if ak < 0:
                continue
            ok = js >= 0
            total[ok] += dist[ak, js[ok]]
            count[ok] += 1
        cost = np.where(count >= need, total / np.maximum(count, 1), np.inf) / step
        cost[(cid == cid[i]) & (np.abs(frame - frame[a]) < NEAR)] = np.inf  # không nhảy gần chỗ phát tự nhiên
        keep = []
        for c in clip_ids:  # vài chỗ tốt nhất vào MỖI clip: nhảy trong cùng clip luôn rẻ hơn, chỉ lấy top chung thì
            rows = clip_rows[c]  # không bao giờ sang clip khác
            sub = cost[rows]
            for r in np.argsort(sub)[:PER_CLIP]:
                if sub[r] <= JUMP_MAX:
                    keep.append((float(sub[r]), int(rows[r])))
        keep.sort()
        if keep:
            out[i] = keep
    return out, step


def join_frames(cost):
    """Số khung nội suy cho chỗ nhảy có chi phí `cost` (lần bước thường)."""
    return 0 if cost <= JUMP_DIRECT else min(JOIN_MAX, math.ceil(1.5 * cost))


def _jump_table(jumps):
    """jumps {i: [(chi phí, j)]} -> mảng (từ, tới, chi phí) xếp theo hàng `từ` để cắt lát nhanh."""
    import numpy as np
    rows = [(i, j, cost) for i, lst in jumps.items() for cost, j in lst]
    rows.sort()
    if not rows:
        return np.zeros(0, int), np.zeros(0, int), np.zeros(0)
    arr = np.array(rows, dtype=float)
    return arr[:, 0].astype(int), arr[:, 1].astype(int), arr[:, 2]


def plan(index, jumps, target, start=0, table=None):
    """Dò chùm: chuỗi đoạn [(hàng đầu, hàng cuối, chi phí nhảy vào đoạn)] tổng >= target khung (tính cả khung nội
    suy), bắt đầu ở hàng `start`. Trả về (đoạn, điểm: chi phí nhảy + phạt dùng lại + phạt đoạn ngắn).
    Tính bằng mảng: mỗi trạng thái xét mọi chỗ nhảy trong phần còn lại của clip cùng lúc (bản vòng lặp Python mất
    72 s cho 12 clip, 30 clip sẽ mất hàng chục phút)."""
    import numpy as np
    n = len(index)
    cid = np.array([c for c, _ in index])
    last_row = np.zeros(n, int)
    for k in range(n):
        last_row[k] = k
    for k in range(n - 2, -1, -1):
        if cid[k + 1] == cid[k]:
            last_row[k] = last_row[k + 1]
    j_from, j_to, j_cost = table if table is not None else _jump_table(jumps)
    joins = np.where(j_cost <= JUMP_DIRECT, 0, np.minimum(JOIN_MAX, np.ceil(1.5 * j_cost))).astype(int)
    # trạng thái: (điểm, khung ra, các đoạn, hàng đang bắt đầu, chi phí nhảy vào, khung đã dùng)
    beam = [(0.0, 0, (), start, 0.0, np.zeros(n, bool))]
    done = []
    while beam:
        cand = []  # (điểm mới, khung ra mới, trạng thái, hàng cuối đoạn i, chỗ nhảy k)
        for b, (score, made, segs, s, in_cost, used) in enumerate(beam):
            end = last_row[s]
            if made + end - s + 1 >= target:  # chạy hết clip mà đủ: xong
                stop = s + (target - made) - 1
                done.append((score + _seg_penalty(s, stop, used), segs + ((s, stop, in_cost),)))
                continue
            lo, hi = np.searchsorted(j_from, [s + MIN_SEGMENT - 1, end])
            if lo >= hi:
                continue
            i = j_from[lo:hi]
            length = i - s + 1
            reused = np.cumsum(used[s:end + 1])[i - s]
            short = SHORT_PENALTY * np.clip((GOOD_SEGMENT - length) / (GOOD_SEGMENT - MIN_SEGMENT), 0, None)
            pen = REUSE_PENALTY * reused / 24 + short
            cand.append((score + pen + j_cost[lo:hi], made + length + joins[lo:hi], np.full(hi - lo, b), i,
                         np.arange(lo, hi)))
        if not cand:
            break
        sc, mk, st, ii, kk = (np.concatenate(x) for x in zip(*cand))
        order = np.argsort(sc / np.maximum(1, mk), kind="stable")  # điểm trên mỗi khung ra: không ưu tiên chuỗi ngắn
        keys = j_to[kk[order]].astype(np.int64) * 100000 + mk[order] // 24
        _, first = np.unique(keys, return_index=True)  # mỗi (chỗ vào, giây ra) giữ trạng thái tốt nhất
        chosen = order[np.sort(first)][:BEAM]
        nxt = []
        for c in chosen:
            score, made, segs, s, in_cost, used = beam[st[c]]
            u = used.copy()
            u[s:ii[c] + 1] = True
            nxt.append((float(sc[c]), int(mk[c]), segs + ((s, int(ii[c]), in_cost),), int(j_to[kk[c]]),
                        float(j_cost[kk[c]]), u))
        beam = nxt
    if not done:
        return [], float("inf")
    best = min(done, key=lambda d: d[0])
    return list(best[1]), best[0]  # điểm đủ (nhảy + dùng lại + đoạn ngắn), không chỉ tổng chi phí nhảy


def _seg_penalty(s, e, used):
    """Phạt đoạn [s, e]: mỗi giây phát lại khung đã dùng, và đoạn ngắn dưới GOOD_SEGMENT. used: mảng bool."""
    reused = int(used[s:e + 1].sum())
    length = e - s + 1
    short = SHORT_PENALTY * max(0.0, (GOOD_SEGMENT - length) / (GOOD_SEGMENT - MIN_SEGMENT)) \
        if length < GOOD_SEGMENT else 0.0
    return REUSE_PENALTY * reused / 24 + short


def duplicates(index, dist):
    """Clip trùng clip trước nó (Flow trả cùng một video hai lần): {chỉ số clip}."""
    import numpy as np
    cid = np.array([c for c, _ in index])
    rows = {c: np.flatnonzero(cid == c) for c in sorted(set(cid.tolist()))}
    steps = [dist[k, k + 1] for k in range(len(index) - 1) if cid[k] == cid[k + 1]]
    step = max(float(np.median(steps)) if steps else 1.0, 1e-3)
    out = set()
    for b, rb in rows.items():
        for a, ra in rows.items():
            if a >= b or a in out:
                continue
            m = min(len(ra), len(rb))
            if m and float(np.mean(dist[ra[:m], rb[:m]])) < DUPLICATE * step:
                out.add(b)
                break
    return out


def build(clips, target, check_cancel=lambda: None):
    """clips: [(đường dẫn, khung đầu, khung cuối + 1)] (phần dùng được của mỗi clip). Trả về (parts cho
    render.render, báo cáo). Không tìm được chuỗi (quá ít chất liệu / không chỗ nhảy) -> nối các clip theo thứ tự."""
    import numpy as np
    feats, index = features(clips, check_cancel)
    check_cancel()
    dist = distances(feats)
    dropped = duplicates(index, dist)
    if dropped:
        keep_rows = [k for k, (c, _) in enumerate(index) if c not in dropped]
        feats = feats[keep_rows]
        index = [index[k] for k in keep_rows]
        dist = dist[np.ix_(keep_rows, keep_rows)]
    jumps, step = transitions(index, dist)
    check_cancel()
    best, plan_cost = [], float("inf")
    starts = sorted({next(k for k, (c, _) in enumerate(index) if c == ci) for ci, _ in index})
    table = _jump_table(jumps)
    for s in starts:  # bắt đầu ở khung đầu clip nào (đều là ảnh gốc) cho chuỗi tốt nhất
        check_cancel()
        segs, cost = plan(index, jumps, target, s, table)
        if segs and cost < plan_cost:
            best, plan_cost = segs, cost
    report = {"frames_pool": len(index), "step": round(step, 3), "jump_points": len(jumps),
              "duplicates": sorted(Path(clips[c][0]).name for c in dropped)}
    if not best:
        report["fallback"] = True
        segs = []
        for c, (path, lo, hi) in enumerate(clips):
            segs.append((path, hi, None, None, None, 0 if c == 0 else 12, lo))
        return segs, report
    parts, used, total_jump = [], set(), []
    for k, (a, b, cost) in enumerate(best):
        c, fa = index[a]
        _, fb = index[b]
        path = clips[c][0]
        join = 0 if k == 0 else join_frames(cost)
        # (clip, khung giữ, màu, vị trí, màu đầu, khung nội suy, khung bỏ ở đầu)
        parts.append((path, fb + 1, None, None, None, join, fa))
        if k:
            total_jump.append(round(cost, 2))
        used.update(range(a, b + 1))
    report.update(segments=[{"clip": Path(clips[index[a][0]][0]).name, "from": round(index[a][1] / 24, 2),
                             "to": round((index[b][1] + 1) / 24, 2), "jump": round(cost, 2) if k else None}
                            for k, (a, b, cost) in enumerate(best)],
                  reused_seconds=round((sum(b - a + 1 for a, b, _ in best) - len(used)) / 24, 2),
                  worst_jump=max(total_jump) if total_jump else 0.0)
    return parts, report
