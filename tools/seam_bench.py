#!/usr/bin/env python
"""Bộ đo mối nối Veo cố định (bước 0 của đợt làm lại cách nối clip). Chỉ đọc clip/video, không đổi code sản xuất.

Đo mỗi mối nối trên video đã xuất bằng đúng các chỉ số của baseline (measure.py / aggregate.py / extra.py, đã kiểm
chứng trên job 27-45) để mọi bước sau so được với cùng một thước:
  - vị trí mối nối: lấy từ frame_map của plan nếu có (chính xác), không thì dò bằng cách khớp từng khung xuất với
    khung clip thô (DP đơn điệu theo thứ tự clip). seams_at ghi trong DB lệch tới 39 khung nên không dùng.
  - ngưỡng tự nhiên: đóng băng trong tests/veo_bench/baseline.json (p95/p05 của 20 vị trí ngẫu nhiên x 13 video),
    để video dựng lại được chấm bằng cùng ngưỡng với bản gốc. `calibrate` tính lại để đối chiếu.
  - "lỗi thấy được" = từ 2 cờ trở lên hoặc 1 cờ mạnh (vượt ngưỡng 1.5 lần).

Kết quả là JSON xác định (cv2 1 luồng, làm tròn cố định, sort_keys): chạy lại hai lần phải giống từng byte.

Lệnh:
  freeze --db <bản sao jobs.db>          ghi tests/veo_bench/manifest.json (clip, keep, settings, target, bộ cặp)
  check                                  kiểm tra file trong manifest còn đúng sha1, các bộ cặp đều tìm được clip
  measure --job N [--video V] [--plan P] [--align] --out DIR    đo một video -> DIR/job_N.json
  run [--jobs 37,38] [--videos DIR] [--plans DIR] --out DIR     đo các job bench rồi tổng hợp -> DIR/bench.json
  aggregate --out DIR                    chỉ tổng hợp lại từ DIR/job_*.json
  calibrate --out DIR                    tính lại ngưỡng tự nhiên từ DIR/job_*.json, so với baseline
  contact --out DIR                      seams_contact.mp4: mỗi mối nối ±1 s có nhãn, để duyệt bằng mắt
  baseline --out DIR [--eye-checked]     ghi baseline.json từ DIR (ghi đè chỉ khi đã duyệt contact sheet)
Chạy nặng luôn bọc: systemd-run --user --scope -q -p MemoryMax=8G -p MemorySwapMax=0 ...
"""
import argparse
import hashlib
import json
import math
import os
import sqlite3
import sys
from pathlib import Path

# BLAS nhiều luồng có thể cộng theo thứ tự khác tuỳ số lõi -> kết quả lệch bit giữa hai lần chạy/hai máy
for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[_v] = "1"
# mediapipe tự mở EGL context trên GPU dù suy luận chạy CPU (XNNPACK): giấu vendor EGL để bộ đo chỉ dùng CPU,
# không đụng GPU đang render. Kết quả dò mặt giống hệt (đã so).
os.environ["__EGL_VENDOR_LIBRARY_DIRS"] = "/nonexistent"
import numpy as np  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "tests" / "veo_bench"
VEO = ROOT / "uploads" / "veo"
FPS = 24

GW, GH = 180, 320          # ảnh xám để đo (dọc)
TW, TH = 54, 96            # thumbnail để khớp khung
WIN = 3                    # nửa cửa sổ quanh mối nối, tính theo bước
REF = 12                   # số bước tham chiếu mỗi bên
NRAND = 20                 # vị trí ngẫu nhiên mỗi video để lấy phân bố tự nhiên
JS = (0, 3, 6, 9, 12, 15, 18)
FLAGS = ["JUMP", "MORPH", "REVERSE", "SPEED", "SHARP", "FREEZE", "STALL"]
HI = ["jump_whole", "jump_face", "d12_face", "freeze_n", "speed_dev", "sharp_dev"]
LO = ["field_cos", "slow_min"]

# Bộ cặp clip cố định (design §3 bước 0). Dạng "job/clip" = clip_XX của job đó.
D_DIRECT = ["42/02", "44/03", "44/07", "45/02", "45/06", "32/04"]   # B của các mối nối thẳng Lite->Lite
D_TWO_B = ("44/01", ["44/02", "44/03"])                             # hai B sinh từ cùng một khung neo
M_MIXED = [(43, 3), (44, 2)]                                         # job·mối nối Lite->Omni
RETURNS = ["42/03", "43/02", "43/05", "44/04", "44/05"]             # Omni quay về ảnh gốc
LOOP_B = "41/01"                                                     # Omni bắt đầu từ ảnh gốc: giả lập mode loop
LITE_STARTS = ["42/04", "43/03", "44/06", "45/03", "45/05"]          # Lite bắt đầu từ ảnh gốc (đối chứng phải hỏng)
CHAIN = ["42/02", "44/03", "45/02", "45/06", "41/04"]               # clip giữa chuỗi (không quay về)
STARTS = ["41/01", "42/01", "42/04", "42/05", "43/01", "43/03", "43/04", "44/01", "44/06", "45/01", "45/03",
          "45/04", "45/05"]
BENCH_JOBS = [37, 38, 39, 41, 42, 43, 44, 45]                       # 40 bị huỷ, không có video
CALIB_JOBS = [27, 28, 29, 31, 32] + BENCH_JOBS                      # 13 video cho phân bố tự nhiên


def _cv2():
    import cv2
    cv2.setNumThreads(1)  # DIS/resize nhiều luồng có thể lệch bit -> JSON không còn giống hệt
    return cv2


def _dump(obj):
    return json.dumps(obj, sort_keys=True, indent=1, ensure_ascii=False) + "\n"


def _r(x, nd=3):
    return None if x is None else round(float(x), nd)


def sha1(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_manifest():
    return json.loads((BENCH / "manifest.json").read_text())


def load_baseline():
    p = BENCH / "baseline.json"
    return json.loads(p.read_text()) if p.exists() else None


def natural_table(nat):
    """Khoá J trong JSON là chuỗi; đổi về int để chọn J gần nhất."""
    return {int(k): v for k, v in nat.items()}


# ---------------------------------------------------------------- manifest

def _ref(s):
    job, clip = s.split("/")
    return int(job), f"clip_{int(clip):02d}.mp4"


def _clip_entry(c, job):
    qa = c.get("qa") or {}

    def rel(p):
        if not p:
            return None
        p = Path(p)
        jd = VEO / str(job)
        try:
            return str(p.resolve().relative_to(jd.resolve()))
        except ValueError:
            parts = p.parts
            return "/".join(parts[parts.index(str(job)) + 1:]) if str(job) in parts else str(p)

    f = VEO / str(job) / "clips" / c["file"]
    return {
        "file": c["file"], "use": bool(c.get("use", True)), "model": c.get("model"),
        "final": bool(c.get("final")), "restart": bool(c.get("restart")), "regen": bool(c.get("regen")),
        "start": rel(c.get("start")), "returns": rel(c.get("returns")),
        "qa": {k: qa.get(k) for k in ("keep_frames", "start", "ok", "drift", "face_median", "motion")},
        "sha1": sha1(f) if f.exists() else None,
    }


def freeze(db):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    jobs = {}
    for jid in CALIB_JOBS:
        row = con.execute("select settings, clips, output_info, target_seconds, status from veo_jobs where id=?",
                          (jid,)).fetchone()
        st, cl, info, target, status = json.loads(row[0]), json.loads(row[1]), json.loads(row[2] or "{}"), row[3], row[4]
        src = VEO / str(jid) / "source.mp4"
        jobs[str(jid)] = {
            "status": status, "settings": st, "target_seconds": target,
            "target_frames": int(round(target * FPS)) if target else None,
            "clips": [_clip_entry(c, jid) for c in cl],
            "stored": {"source": "source.mp4", "sha1": sha1(src), "frames": info.get("frames"),
                       "seams_at": info.get("seams_at"), "seams": info.get("seams") or [],
                       "pace": {k: v for k, v in (info.get("pace") or {}).items() if k != "stalls"}},
        }
    con.close()

    def clip(ref):
        job, f = _ref(ref)
        c = next(c for c in jobs[str(job)]["clips"] if c["file"] == f)
        return job, c

    def pair(a, b, **extra):
        ja, ca = clip(a)
        jb, cb = clip(b)
        return {"a": a, "b": b, "a_file": f"{ja}/clips/{ca['file']}", "b_file": f"{jb}/clips/{cb['file']}",
                "keep_a": ca["qa"]["keep_frames"], "model_a": _model(ca), "model_b": _model(cb), **extra}

    def used_pairs(job):
        u = [c for c in jobs[str(job)]["clips"] if c["use"]]
        return list(zip(u, u[1:]))

    D = []
    for ref in D_DIRECT:
        job, f = _ref(ref)
        k, (a, b) = next((k, p) for k, p in enumerate(used_pairs(job)) if p[1]["file"] == f)
        assert not (b["restart"] or b["regen"] or _model(b) == "omni"), ref
        D.append(pair(f"{job}/{a['file'][5:7]}", ref, seam=k + 1, kind="direct"))
    for b in D_TWO_B[1]:
        D.append(pair(D_TWO_B[0], b, kind="two_b"))
    M = []
    for job, s in M_MIXED:
        a, b = used_pairs(job)[s - 1]
        M.append(pair(f"{job}/{a['file'][5:7]}", f"{job}/{b['file'][5:7]}", seam=s, kind="mixed"))
    L1 = [pair(a, LOOP_B, kind="loop") for a in RETURNS]
    L2 = [pair(a, b, kind="loop_control") for a in RETURNS for b in LITE_STARTS]
    R = [pair(a, b, kind="restart") for a in CHAIN for b in STARTS]
    return {
        "version": 1,
        "note": "Bộ đo cố định cho việc làm lại mối nối Veo. Job 40 bị huỷ (không có video). Ngưỡng tự nhiên lấy "
                "từ 13 video calib_jobs; 25 mối nối của bench_jobs là thước chính.",
        "fps": FPS, "bench_jobs": BENCH_JOBS, "calib_jobs": CALIB_JOBS, "jobs": jobs,
        "pairs": {"D": D, "M": M, "L1": L1, "L2": L2, "R": R},
    }


def _model(c):
    return "omni" if "omni" in str(c.get("model") or "").lower() else "lite"


def check(man):
    bad = []
    for jid, j in man["jobs"].items():
        jd = VEO / jid
        if sha1(jd / j["stored"]["source"]) != j["stored"]["sha1"]:
            bad.append(f"{jid}/source.mp4 sha1")
        for c in j["clips"]:
            f = jd / "clips" / c["file"]
            if c["sha1"] and (not f.exists() or sha1(f) != c["sha1"]):
                bad.append(f"{jid}/{c['file']} sha1")
    n = 0
    for name, pairs in man["pairs"].items():
        for p in pairs:
            n += 1
            for k in ("a_file", "b_file"):
                if not (VEO / p[k]).exists():
                    bad.append(f"{name} {p[k]} missing")
    return bad, n


# ---------------------------------------------------------------- đo một video

def join_for(c):
    """Bản sao veo_worker._join_for: số khung bắc cầu mà pipeline cũ chèn trước clip B."""
    if c.get("restart"):
        return 12
    if c.get("regen"):
        return 6
    start = (c.get("qa") or {}).get("start")
    return 6 if "omni" in str(c.get("model") or "").lower() and start and start > 3.0 else 0


def _thumb(cv2, frame):
    g = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (TW, TH), interpolation=cv2.INTER_AREA).astype(np.float32)
    g -= g.mean()
    return (g / (g.std() + 1e-6)).ravel()


def _clip_thumbs(cv2, path, limit):
    cap = cv2.VideoCapture(str(path))
    out = []
    while len(out) < limit:
        ok, f = cap.read()
        if not ok:
            break
        out.append(_thumb(cv2, f))
    cap.release()
    return np.array(out, dtype=np.float32)


def align(thumbs, cts):
    """Khớp từng khung xuất vào khung clip thô (DTW đơn điệu). Trong một clip chỉ số nguồn tiến 0..6 mỗi khung
    (lặp/cắt/tăng tốc của pace); sang clip k+1 chỉ từ khung >= 60 của clip k vào 25 khung đầu clip k+1.
    Trả (labels, srcidx, match, bounds)."""
    MAXADV, TAIL_FROM, HEADN = 6, 60, 25
    n, K = len(thumbs), len(cts)
    clip_len = [len(c) for c in cts]
    owner = np.concatenate([[k] * len(c) for k, c in enumerate(cts)]).astype(int)
    local = np.concatenate([np.arange(len(c)) for c in cts]).astype(int)
    C = np.vstack(cts)
    N = len(C)
    sim = (thumbs @ C.T / C.shape[1]).astype(np.float32)
    del C
    starts = np.r_[0, np.cumsum(clip_len)[:-1]]
    lens = np.array(clip_len)
    NEG = -1e9
    score = np.full(N, NEG, dtype=np.float64)
    score[:6] = sim[0, :6]
    back = np.zeros((n, N), dtype=np.int32)
    for t in range(1, n):
        best_prev = np.full(N, NEG)
        arg_prev = np.arange(N)
        for d in range(MAXADV + 1):
            src_i = np.arange(N) - d
            ok = src_i >= 0
            ok[ok] &= owner[src_i[ok]] == owner[ok]
            cand = np.where(ok, score[np.clip(src_i, 0, N - 1)], NEG) - 0.003 * max(0, d - 2)
            better = cand > best_prev
            best_prev[better], arg_prev[better] = cand[better], src_i[better]
        for k in range(1, K):
            tail = np.arange(starts[k - 1] + min(TAIL_FROM, lens[k - 1] - 1), starts[k - 1] + lens[k - 1])
            i = tail[int(np.argmax(score[tail]))]
            heads = np.arange(starts[k], starts[k] + min(HEADN, lens[k]))
            better = score[i] > best_prev[heads]
            best_prev[heads[better]], arg_prev[heads[better]] = score[i], i
        score = best_prev + sim[t]
        back[t] = arg_prev
    last = np.arange(starts[K - 1] + max(0, lens[K - 1] - 40), starts[K - 1] + lens[K - 1])
    c = int(last[np.argmax(score[last])])
    path = [c]
    for t in range(n - 1, 0, -1):
        c = int(back[t, c])
        path.append(c)
    path = np.array(path[::-1])
    labels, srcidx = owner[path], local[path]
    msim = sim[np.arange(n), path]
    bounds = [int(np.argmax(labels >= k)) for k in range(1, K)]
    return labels, srcidx, msim, bounds


def from_plan(plan, files, n):
    """frame_map[k] = [clip, src] | ["bridge", seam, q]; clip là chỉ số trong danh sách clip dùng hoặc tên file.
    Khung bắc cầu của mối nối s (1-based) gán nhãn clip s-1, src -1. Trả (labels, srcidx, bounds, bridges)."""
    fm = plan["frame_map"]
    if len(fm) != n:
        raise ValueError(f"frame_map {len(fm)} khung, video {n} khung")
    idx = {f: i for i, f in enumerate(files)}
    labels, srcidx = np.zeros(n, int), np.zeros(n, int)
    K = len(files)
    bridges = [0] * (K - 1)
    for t, e in enumerate(fm):
        if e[0] == "bridge":
            s = int(e[1])
            labels[t], srcidx[t] = s - 1, -1
            bridges[s - 1] += 1
        else:
            labels[t] = idx[e[0]] if isinstance(e[0], str) else int(e[0])
            srcidx[t] = int(e[1])
    recs = plan.get("seams") or []
    bounds = []
    for k in range(1, K):
        r = recs[k - 1] if k - 1 < len(recs) else {}
        bounds.append(int(r["out"]) if r.get("out") is not None else int(np.argmax(labels >= k)))
        if r.get("bridge") is not None:
            bridges[k - 1] = int(r["bridge"])
    return labels, srcidx, bounds, bridges


def measure(job, man, video=None, plan=None, also_align=False):
    cv2 = _cv2()
    import mediapipe as mp
    J0 = man["jobs"][str(job)]
    jdir = VEO / str(job)
    video = Path(video) if video else jdir / J0["stored"]["source"]
    if plan is not None and plan.get("clips"):
        byname = {c["file"]: c for c in J0["clips"]}
        used = [byname[f] for f in plan["clips"]]
        keeps = plan.get("keeps") or [(c["qa"] or {}).get("keep_frames") for c in used]
    else:
        used = [c for c in J0["clips"] if c["use"]]
        keeps = [(c["qa"] or {}).get("keep_frames") for c in used]

    # ---- lượt 1: thumbnail, ảnh xám, dò mặt (mỗi 2 khung)
    fd = mp.solutions.face_detection.FaceDetection(model_selection=1, min_detection_confidence=0.5)
    cap = cv2.VideoCapture(str(video))
    thumbs, grays, boxes = [], [], []
    W = H = None
    while True:
        ok, f = cap.read()
        if not ok:
            break
        H, W = f.shape[:2]
        thumbs.append(_thumb(cv2, f))
        grays.append(cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (GW, GH), interpolation=cv2.INTER_AREA))
        if len(grays) % 2 == 1:
            r = fd.process(cv2.cvtColor(cv2.resize(f, (W // 2, H // 2)), cv2.COLOR_BGR2RGB))
            if r.detections:
                bb = max(r.detections, key=lambda d: d.score[0]).location_data.relative_bounding_box
                boxes.append((bb.xmin, bb.ymin, bb.width, bb.height))
    cap.release()
    fd.close()
    n = len(grays)
    thumbs = np.array(thumbs, dtype=np.float32)
    G = np.array(grays, dtype=np.float32)
    del grays
    if len(boxes) >= 0.5 * (n / 2):
        x, y, w, h = np.median(np.array(boxes), axis=0)
        face_src = "mediapipe"
    else:
        x, y, w, h = 0.3, 0.12, 0.4, 0.25
        face_src = "fallback"
    cx, cy = x + w / 2, y + h / 2
    fw, fh = w * 1.4, h * 1.4
    face = (max(0, cx - fw / 2), max(0, cy - fh / 2), min(1, cx + fw / 2), min(1, cy + fh / 2))
    person = (max(0, cx - 2.5 * w), max(0, y - 0.5 * h), min(1, cx + 2.5 * w), 0.97)

    def px(box, ww, hh):
        return (int(box[0] * ww), int(box[1] * hh), max(int(box[2] * ww), int(box[0] * ww) + 2),
                max(int(box[3] * hh), int(box[1] * hh) + 2))

    fx0, fy0, fx1, fy1 = px(face, GW, GH)
    qx0, qy0, qx1, qy1 = px(person, GW, GH)

    # ---- chênh lệch xám từng bước
    Dd = np.abs(np.diff(G, axis=0))
    d_whole = Dd.mean(axis=(1, 2))
    d_face = Dd[:, fy0:fy1, fx0:fx1].mean(axis=(1, 2))
    del Dd
    Gf = G[:, fy0:fy1, fx0:fx1]

    # ---- flow từng bước (DIS 180x320) trong khung người
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    G8 = G.astype(np.uint8)
    fields, mvec, mag = [], [], []
    for t in range(n - 1):
        fl = dis.calc(G8[t], G8[t + 1], None)[qy0:qy1, qx0:qx1]
        m = np.linalg.norm(fl, axis=2)
        mag.append(float(np.percentile(m, 90)))  # phần đang chuyển động của người, không phải cả khung tĩnh
        mov = m > 0.2
        mvec.append(fl[mov].mean(axis=0) if mov.sum() > 20 else np.zeros(2))
        fields.append(cv2.resize(fl, (fl.shape[1] // 2, fl.shape[0] // 2)).astype(np.float16))
    del G8
    mag, mvec = np.array(mag), np.array(mvec)
    fields = np.array(fields)
    mag_med = float(np.median(mag))
    zero = (mag < 0.25 * mag_med) | (d_whole < 0.15)
    speed5 = np.convolve(mag, np.ones(5) / 5, mode="same")

    # ---- lượt 2: độ nét (độ phân giải gốc)
    fX0, fY0, fX1, fY1 = px(face, W, H)
    cap = cv2.VideoCapture(str(video))
    lap_w, lap_f = [], []
    while True:
        ok, f = cap.read()
        if not ok:
            break
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
        lap_w.append(float(cv2.Laplacian(g, cv2.CV_64F).var()))
        lap_f.append(float(cv2.Laplacian(g[fY0:fY1, fX0:fX1], cv2.CV_64F).var()))
    cap.release()
    lap_w, lap_f = np.array(lap_w), np.array(lap_f)

    # ---- vị trí mối nối
    files = [c["file"] for c in used]
    K = len(used)
    aligned = None
    if plan is None or also_align:
        cts = [_clip_thumbs(cv2, jdir / "clips" / c["file"], int(k or 192) + 2) for c, k in zip(used, keeps)]
        clip_len = [len(c) for c in cts]
        a_labels, a_src, msim, a_bounds = align(thumbs, cts)
        del cts
        aligned = {"bounds": a_bounds, "match_mean": _r(msim.mean()), "match_min": _r(msim.min())}
    if plan is not None:
        labels, srcidx, bounds, bridges = from_plan(plan, files, n)
        source = "plan"
        if aligned:
            aligned["agree"] = _r(float(np.mean((a_labels == labels) & ((a_src == srcidx) | (srcidx < 0)))), 4)
        clip_len = [int(srcidx[labels == k].max()) + 1 if (labels == k).any() else 0 for k in range(K)]
        msim = None
    else:
        labels, srcidx, bounds, bridges = a_labels, a_src, a_bounds, None
        source = "aligner"
    del thumbs

    d12_med = {}

    def gap_med(g):
        if g not in d12_med:
            d12_med[g] = float(np.median(np.abs(Gf[g:] - Gf[:-g]).mean(axis=(1, 2))))
        return d12_med[g]

    def metrics(p, J=0):
        """p = khung đầu của clip B. J = số khung bắc cầu: mối nối nằm đâu đó trong cầu, nên cửa sổ nhảy nới J mỗi
        bên và chuyển động trước/sau lấy ngoài ±J."""
        s = p - 1
        lo, hi = max(0, s - WIN - J), min(n - 2, s + WIN + J)
        ref = np.r_[np.arange(max(0, lo - REF), lo), np.arange(hi + 1, min(n - 1, hi + 1 + REF))]
        rw, rf = np.median(d_whole[ref]), np.median(d_face[ref])
        b_steps = np.arange(max(0, s - 3 - J), max(1, s - J))
        a_steps = np.arange(min(n - 2, s + 1 + J), min(n - 1, s + 4 + J))
        Fb = fields[b_steps].astype(np.float32).sum(0)
        Fa = fields[a_steps].astype(np.float32).sum(0)
        mb, ma = mag[b_steps].mean(), mag[a_steps].mean()
        valid = mb > 0.5 * mag_med and ma > 0.5 * mag_med
        den = math.sqrt(float((Fb ** 2).sum()) * float((Fa ** 2).sum())) + 1e-9
        fcos = float((Fb * Fa).sum() / den)
        vb, va = mvec[b_steps].mean(0), mvec[a_steps].mean(0)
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
        return {
            "jump_whole": _r(d_whole[lo:hi + 1].max() / max(rw, 1e-3)),
            "jump_face": _r(d_face[lo:hi + 1].max() / max(rf, 1e-3)),
            "jump_at": int(lo + np.argmax(d_face[lo:hi + 1]) - s),
            "d12_face": _r(np.abs(Gf[pb] - Gf[pa]).mean() / max(gap_med(pb - pa), 1e-3)),
            "field_cos": _r(fcos) if valid else None,
            "vec_cos": _r(vcos) if valid else None,
            "field_cos_raw": _r(fcos),
            "speed_ratio": _r(ma / max(mb, 1e-4)),
            "speed_before": _r(mb / mag_med), "speed_after": _r(ma / mag_med),
            "freeze_n": fz, "freeze_exp": _r(exp, 2),
            "freeze_x": _r(fz / max(exp, 0.5), 2),
            "slow_min": _r(speed5[z0:z1].min() / max(mag_med, 1e-4)),
            "sharp_face": _r(la / max(lb, 1e-3)),
            "sharp_whole": _r(wa / max(wb, 1e-3)),
        }

    recs = {r.get("clip"): r for r in (J0["stored"]["seams"] if plan is None else [])}
    seams_at = J0["stored"].get("seams_at") if plan is None else None
    seams = []
    for k, p_first in enumerate(bounds):
        a, b = used[k], used[k + 1]
        r = recs.get(b["file"], {})
        if plan is None:
            J = join_for(b) + int(r.get("added_frames") or 0)
            # Job cũ (27-32) kéo đuôi A về khung đầu B hàng giây: bộ khớp gán khung A đã kéo cho "B khung 0".
            # Mối nối thấy được là chỗ B bắt đầu chuyển động.
            seg = np.where(labels == k + 1)[0]
            adv = seg[srcidx[seg] >= srcidx[p_first] + 3]
            p_motion = int(adv[0]) if len(adv) else p_first
            p = p_first if p_motion - p_first <= J + 4 else p_motion - 2
        else:
            J = bridges[k]
            p_motion = p = p_first
        la_ = srcidx[p - 3:p]
        lb_ = srcidx[p:p + 3]
        seams.append({
            "job": job, "seam": k + 1, "frame": int(p), "time": round(p / FPS, 3),
            "p_first": int(p_first), "p_motion": int(p_motion), "hold": int(p_motion - p_first),
            "clip_a": a["file"], "clip_b": b["file"], "model_a": _model(a), "model_b": _model(b),
            "kind": "restart" if b.get("restart") else "regen" if b.get("regen") else "direct",
            "join_frames": int(J),
            "by": r.get("by"), "cut_tail": r.get("cut_tail"), "cut_head": r.get("cut_head"),
            "added_frames": r.get("added_frames"), "rec_before": r.get("before"), "rec_after": r.get("after"),
            "agent_rejected": bool(r.get("agent_rejected")),
            "a_end_src": int(la_[-1]) if len(la_) else None, "a_keep": int(clip_len[k]),
            "b_start_src": int(lb_[0]) if len(lb_) else None,
            "match_a": _r(msim[p - 1]) if msim is not None else None,
            "match_b": _r(msim[p]) if msim is not None else None,
            "recorded_seams_at_prepace": seams_at[k] if seams_at and k < len(seams_at) else None,
            **metrics(p, J),
        })
    rng = np.random.default_rng(job)
    seam_frames = [x["frame"] for x in seams] + list(bounds)
    cand = [t for t in range(40, n - 40) if all(abs(t - p) > 40 for p in seam_frames)]
    rand = [{"job": job, "frame": int(t), "J": J, **metrics(int(t), J)}
            for t in sorted(rng.choice(cand, NRAND, replace=False)) for J in JS]
    series = {"d_face": np.round(d_face, 3).tolist(), "mag": np.round(mag, 3).tolist(),
              "lap_face": np.round(lap_f, 1).tolist(), "labels": labels.tolist(), "src_idx": srcidx.tolist()}
    if msim is not None:
        series["match"] = np.round(msim, 3).tolist()
    out = {
        "job": job, "video": str(video), "video_sha1": sha1(video), "positions": source,
        "frames": n, "fps": FPS, "target_frames": J0.get("target_frames"),
        "face_src": face_src, "face_box": [_r(v) for v in face], "person_box": [_r(v) for v in person],
        "face_detect_frac": _r(len(boxes) / max(1, n / 2), 2),
        "bounds": [int(b) for b in bounds], "aligner": aligned,
        "bridge_frames": int(sum(bridges)) if bridges else None,
        "median_step_whole": _r(np.median(d_whole)), "median_flow_mag": _r(mag_med),
        "zero_rate": _r(zero.mean()), "lap_face_median": _r(np.median(lap_f), 1),
        "seams": seams, "random": rand, "series": series,
    }
    for s in out["seams"]:
        s.update(extra(s, series))
    return out


def extra(s, S):
    """Chẩn đoán thêm (extra.py): tốc độ phát đuôi A / đầu B (khung nguồn mỗi khung xuất), chỗ chậm nhất sau mối
    nối, độ nét B so với A."""
    src, lab = np.array(S["src_idx"]), np.array(S["labels"])
    mag, lap = np.array(S["mag"]), np.array(S["lap_face"])
    n, p = len(src), s["frame"]
    med = np.median(mag)

    def same(i, j):
        return 0 <= i < n and 0 <= j < n and lab[i] == lab[j] and src[i] >= 0 and src[j] >= 0

    sm = np.convolve(mag, np.ones(5) / 5, mode="same")
    k = int(np.argmin(sm[p:p + 24]))
    return {
        "a_tail": _r((src[p - 1] - src[p - 7]) / 6, 4) if same(p - 7, p - 1) else None,
        "b_head": _r((src[p + 5] - src[p]) / 5, 4) if same(p, p + 5) else None,
        "b_late": _r((src[p + 36] - src[p + 12]) / 24, 4) if same(p + 12, p + 36) else None,
        "stall_after_at": k, "stall_after": _r(sm[p + k] / med, 2),
        "sharp_b0_vs_a": _r(lap[p] / lap[p - 1], 2),
        "sharp_b12_vs_b0": _r(lap[p + 12:p + 18].mean() / lap[p:p + 3].mean(), 2),
    }


# ---------------------------------------------------------------- tổng hợp

def derived(r):
    r = dict(r)
    r["speed_dev"] = abs(math.log2(max(r["speed_ratio"], 1e-3)))
    r["sharp_dev"] = abs(math.log2(max(r["sharp_face"], 1e-3)))
    return r


def calibrate(jobs):
    """Phân bố tự nhiên theo J từ các vị trí ngẫu nhiên (cùng cách aggregate.py)."""
    rand = {}
    for j in jobs:
        for r in j["random"]:
            rand.setdefault(r["J"], []).append(derived(r))
    nat = {}
    for J in sorted(rand):
        rows = rand[J]
        nat[J] = {}
        for k in HI:
            v = np.array([r[k] for r in rows if r[k] is not None], float)
            nat[J][k] = {"p50": float(np.percentile(v, 50)), "p95": float(np.percentile(v, 95)),
                         "p99": float(np.percentile(v, 99))}
        for k in LO:
            v = np.array([r[k] for r in rows if r[k] is not None], float)
            nat[J][k] = {"p50": float(np.percentile(v, 50)), "p05": float(np.percentile(v, 5)),
                         "p01": float(np.percentile(v, 1))}
    return nat


def nearest(nat, J):
    return min(nat, key=lambda x: (abs(x - J), x))


def ratios(r, n):
    """Tỉ số so với ngưỡng tự nhiên (1 = đúng ngưỡng); > 1 là cờ, > 1.5 là cờ mạnh."""
    x = {"JUMP": max(r["jump_face"] / n["jump_face"]["p95"], r["jump_whole"] / n["jump_whole"]["p95"]),
         "MORPH": r["d12_face"] / n["d12_face"]["p95"],
         "SPEED": r["speed_dev"] / max(n["speed_dev"]["p95"], 1e-3),
         "SHARP": r["sharp_dev"] / max(n["sharp_dev"]["p95"], 1e-3),
         "FREEZE": r["freeze_n"] / max(n["freeze_n"]["p95"], 1.0) if r["freeze_n"] else 0.0}
    if r["field_cos"] is not None:
        x["REVERSE"] = (1 - r["field_cos"]) / max(1 - n["field_cos"]["p05"], 1e-3)
    x["STALL"] = n["slow_min"]["p05"] / max(r["slow_min"], 1e-3)
    return x


def judge(r, nat):
    r = derived(r)
    x = ratios(r, nat[nearest(nat, r.get("join_frames", r.get("J", 0)))])
    flags = [k for k in FLAGS if x.get(k, 0) > 1.0]
    strong = [k for k in FLAGS if x.get(k, 0) > 1.5]
    return {"flags": flags, "strong": strong, "severity": round(max(x.values()), 2),
            "ratios": {k: round(v, 3) for k, v in sorted(x.items())},
            "two_flags": len(flags) >= 2, "visibly_bad": len(flags) >= 2 or bool(strong)}


SEAM_COLS = ["job", "seam", "frame", "clip_a", "clip_b", "model_a", "model_b", "kind", "join_frames", "jump_whole",
             "jump_face", "jump_at", "d12_face", "field_cos", "speed_ratio", "freeze_n", "slow_min", "sharp_face",
             "sharp_whole", "a_tail", "b_head", "b_late", "stall_after", "sharp_b0_vs_a", "sharp_b12_vs_b0"]


def aggregate(jobs, nat, label="bench"):
    rows = []
    for j in jobs:
        for s in j["seams"]:
            rows.append({**{k: s.get(k) for k in SEAM_COLS}, **judge(s, nat)})
    count = lambda key: {f: sum(f in r[key] for r in rows) for f in FLAGS}
    # vị trí ngẫu nhiên J=0 chấm bằng cùng luật: mức "báo nhầm" (sàn may rủi)
    r0 = [judge(r, nat) for j in jobs for r in j["random"] if r["J"] == 0]
    bh = [r["b_head"] for r in rows if r["b_head"] is not None]
    return {
        "label": label, "n_jobs": len(jobs), "n_seams": len(rows),
        "visibly_bad": sum(r["visibly_bad"] for r in rows),
        "two_flags": sum(r["two_flags"] for r in rows),
        "strong": sum(bool(r["strong"]) for r in rows),
        "any_flag": sum(bool(r["flags"]) for r in rows),
        "flag_counts": count("flags"), "strong_counts": count("strong"),
        "random_rates": {"n": len(r0), "any": _r(np.mean([bool(r["flags"]) for r in r0]) if r0 else 0),
                         "visibly_bad": _r(np.mean([r["visibly_bad"] for r in r0]) if r0 else 0)},
        "b_head_median": _r(np.median(bh)) if bh else None, "b_head_max": _r(max(bh)) if bh else None,
        "duration": {str(j["job"]): {"frames": j["frames"], "target": j.get("target_frames"),
                                     "error": (j["frames"] - j["target_frames"]) if j.get("target_frames") else None}
                     for j in jobs},
        "synthetic_frames": {str(j["job"]): j.get("bridge_frames") for j in jobs},
        "positions": {str(j["job"]): j["positions"] for j in jobs},
        "seams": rows,
    }


def read_jobs(out, ids):
    jobs = []
    for jid in ids:
        p = Path(out) / f"job_{jid}.json"
        if p.exists():
            jobs.append(json.loads(p.read_text()))
    return jobs


def table(summary):
    lines = []
    for r in summary["seams"]:
        lines.append(f"  j{r['job']} s{r['seam']} @{r['frame']:4d} {r['kind']:7s} J={r['join_frames']:2d} "
                     f"{r['model_a'][0]}>{r['model_b'][0]} jw={r['jump_whole']:.2f} slow={r['slow_min']:.2f} "
                     f"frz={r['freeze_n']} cos={r['field_cos']} shp={r['sharp_face']:.2f} | "
                     f"{'|'.join(r['flags']) or '-'} [{'|'.join(r['strong'])}] sev={r['severity']}"
                     f"{'  BAD' if r['visibly_bad'] else ''}")
    lines.append(f"visibly_bad {summary['visibly_bad']}/{summary['n_seams']}  two_flags {summary['two_flags']}  "
                 f"strong {summary['strong']}  any {summary['any_flag']}")
    lines.append(f"flags {summary['flag_counts']}")
    lines.append(f"strong {summary['strong_counts']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- contact sheet

def contact(out, summary, secs=1.0):
    """Mỗi mối nối ±secs, có nhãn job·mối nối + cờ; viết vào out/seams_contact.mp4 (không bao giờ vào repo)."""
    cv2 = _cv2()
    dst = Path(out) / "seams_contact.mp4"
    wr = None
    jobs = {j["job"]: j for j in read_jobs(out, sorted({r["job"] for r in summary["seams"]}))}
    for r in summary["seams"]:
        j = jobs[r["job"]]
        cap = cv2.VideoCapture(j["video"])
        lo = max(0, r["frame"] - int(secs * FPS))
        cap.set(cv2.CAP_PROP_POS_FRAMES, lo)
        for t in range(lo, min(j["frames"], r["frame"] + int(secs * FPS))):
            ok, f = cap.read()
            if not ok:
                break
            f = cv2.resize(f, (360, 640), interpolation=cv2.INTER_AREA)
            tag = f"{r['job']}.{r['seam']} {'|'.join(r['flags']) or 'ok'}"
            cv2.putText(f, tag, (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 3)
            cv2.putText(f, tag, (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)
            if t == r["frame"]:
                cv2.rectangle(f, (0, 0), (359, 639), (0, 0, 255), 4)
            if wr is None:
                wr = cv2.VideoWriter(str(dst), cv2.VideoWriter_fourcc(*"mp4v"), FPS, (360, 640))
            wr.write(f)
        cap.release()
    if wr is not None:
        wr.release()
    return dst


# ---------------------------------------------------------------- CLI

def _write(path, obj):
    Path(path).write_text(_dump(obj))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("freeze")
    p.add_argument("--db", required=True)
    sub.add_parser("check")
    p = sub.add_parser("measure")
    p.add_argument("--job", type=int, required=True)
    p.add_argument("--video")
    p.add_argument("--plan")
    p.add_argument("--align", action="store_true", help="có plan vẫn chạy bộ khớp để đối chiếu")
    p.add_argument("--out", required=True)
    p = sub.add_parser("run")
    p.add_argument("--jobs", help="mặc định bench_jobs; 'calib' = cả 13 video")
    p.add_argument("--videos", help="thư mục chứa job_<id>.mp4 (video dựng lại); mặc định source.mp4 đã lưu")
    p.add_argument("--plans", help="thư mục chứa plan_<id>.json có frame_map")
    p.add_argument("--out", required=True)
    p.add_argument("--natural", help="bảng ngưỡng tự nhiên khác baseline (summary.json/natural.json)")
    for name in ("aggregate", "calibrate", "contact"):
        p = sub.add_parser(name)
        p.add_argument("--out", required=True)
        p.add_argument("--jobs")
        p.add_argument("--natural", help="bảng ngưỡng tự nhiên khác baseline (summary.json/natural.json)")
    p = sub.add_parser("baseline")
    p.add_argument("--out", required=True)
    p.add_argument("--natural", help="bảng ngưỡng tự nhiên để đóng băng; mặc định giữ bảng của baseline hiện có")
    p.add_argument("--eye-checked", action="store_true",
                   help="bắt buộc khi ghi đè baseline.json: seams_contact.mp4 trong --out đã được người xem ở 1x")
    a = ap.parse_args(argv)

    if a.cmd == "freeze":
        BENCH.mkdir(parents=True, exist_ok=True)
        _write(BENCH / "manifest.json", freeze(a.db))
        print("ghi", BENCH / "manifest.json")
        return 0
    man = load_manifest()
    if a.cmd == "check":
        bad, n = check(man)
        print(f"{len(man['jobs'])} job, {n} cặp;", "OK" if not bad else "LỖI: " + ", ".join(bad))
        return 1 if bad else 0

    def ids(spec):
        if not spec:
            return man["bench_jobs"]
        if spec == "calib":
            return man["calib_jobs"]
        return [int(x) for x in spec.split(",")]

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    base = load_baseline()
    src_nat = getattr(a, "natural", None)
    nat_raw = json.loads(Path(src_nat).read_text())["natural"] if src_nat else (base or {}).get("natural")
    nat = natural_table(nat_raw) if nat_raw else None
    if a.cmd == "measure":
        plan = json.loads(Path(a.plan).read_text()) if a.plan else None
        j = measure(a.job, man, a.video, plan, a.align)
        _write(out / f"job_{a.job}.json", j)
        print(a.job, "frames", j["frames"], "bounds", j["bounds"], "positions", j["positions"], "aligner", j["aligner"])
        return 0
    if a.cmd == "run":
        for jid in ids(a.jobs):
            video = Path(a.videos) / f"job_{jid}.mp4" if a.videos else None
            pp = Path(a.plans) / f"plan_{jid}.json" if a.plans else None
            plan = json.loads(pp.read_text()) if pp and pp.exists() else None
            j = measure(jid, man, video, plan)
            _write(out / f"job_{jid}.json", j)
            print(jid, "frames", j["frames"], "bounds", j["bounds"], j["positions"], flush=True)
        a.cmd = "aggregate"
    jobs = read_jobs(out, ids(getattr(a, "jobs", None)))
    if a.cmd == "calibrate":
        new = calibrate(read_jobs(out, man["calib_jobs"]))
        res = {"natural": {str(k): v for k, v in new.items()}}
        if nat:
            res["max_abs_diff_vs_baseline"] = {
                str(J): {m: round(max(abs(new[J][m][q] - nat[J][m][q]) for q in new[J][m]), 4) for m in new[J]}
                for J in new if J in nat}
        _write(out / "natural.json", res)
        n0, b0 = new[0], (nat or {}).get(0)
        for m, q in [("jump_whole", "p95"), ("field_cos", "p05"), ("slow_min", "p05"), ("freeze_n", "p95"),
                     ("sharp_dev", "p95"), ("d12_face", "p95"), ("speed_dev", "p95")]:
            print(f"  {m:10s} {q} {n0[m][q]:.4f}" + (f"  baseline {b0[m][q]:.4f}" if b0 else ""))
        return 0
    if nat is None:
        print("chưa có baseline.json: chạy calibrate rồi baseline trước", file=sys.stderr)
        return 1
    if a.cmd == "aggregate":
        summary = aggregate(jobs, nat)
        _write(out / "bench.json", summary)
        print(table(summary))
        return 0
    if a.cmd == "contact":
        print("ghi", contact(out, json.loads((out / "bench.json").read_text())))
        return 0
    if a.cmd == "baseline":
        dst = BENCH / "baseline.json"
        if dst.exists() and not (a.eye_checked and (out / "seams_contact.mp4").exists()):
            print("baseline.json chỉ được ghi đè kèm seams_contact.mp4 đã duyệt (--eye-checked)", file=sys.stderr)
            return 1
        summary = json.loads((out / "bench.json").read_text())
        _write(dst, {
            "version": 1,
            "note": "Thước cố định: ngưỡng tự nhiên (p95/p05 theo J, 20 vị trí ngẫu nhiên x 13 video) và kết quả "
                    "các mối nối trên source.mp4 đã lưu. Chỉ ghi đè kèm seams_contact.mp4 đã duyệt bằng mắt.",
            "natural_source": "calibrate: %d vị trí ngẫu nhiên x %d video calib_jobs (source.mp4 đã lưu), J=%s"
                              % (NRAND, len(man["calib_jobs"]), list(JS)) if src_nat else base["natural_source"],
            "natural": {str(k): nat[k] for k in sorted(nat)},
            "bench": summary,
        })
        print("ghi", dst)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
