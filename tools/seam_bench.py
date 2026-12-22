#!/usr/bin/env python
"""Bộ đo mối nối Veo cố định (bước 0 của đợt làm lại cách nối clip). Chỉ đọc clip/video, không đổi code sản xuất.

Đo mỗi mối nối trên video đã xuất bằng veo_source/seam_metrics.py (port của baseline measure.py / aggregate.py,
khớp tới 1e-6 trên job 27-45; cùng hàm mà bước chọn ứng viên và kiểm tra bản dựng dùng) để mọi bước sau so được với
cùng một thước:
  - vị trí mối nối: lấy từ frame_map của plan nếu có (chính xác), không thì dò bằng cách khớp từng khung xuất với
    khung clip thô (DP đơn điệu theo thứ tự clip). seams_at ghi trong DB lệch tới 39 khung nên không dùng.
  - ngưỡng tự nhiên: đóng băng trong tests/veo_bench/baseline.json (p95/p05 của 20 vị trí ngẫu nhiên x 13 video),
    để video dựng lại được chấm bằng cùng ngưỡng với bản gốc. `calibrate` tính lại để đối chiếu.
  - "lỗi thấy được" = từ 2 cờ trở lên hoặc 1 cờ mạnh (vượt ngưỡng 1.5 lần). Số chính chỉ dùng bảy cờ của baseline
    (so được với 14/25); cờ mới inner_rev/pop/ghost báo riêng và trong "full" (luật đầy đủ của design §4).
    Ngưỡng inner_rev (p05 tự nhiên) nằm trong tests/veo_bench/natural_ext.json.

Kết quả là JSON xác định (cv2 1 luồng, làm tròn cố định, sort_keys): chạy lại hai lần phải giống từng byte.

Lệnh:
  freeze --db <bản sao jobs.db>          ghi tests/veo_bench/manifest.json (clip, keep, settings, target, bộ cặp)
  check                                  kiểm tra file trong manifest còn đúng sha1, các bộ cặp đều tìm được clip
  measure --job N [--video V] [--plan P] [--align] [--raw] [--no-faces] --out DIR    đo một video -> DIR/job_N.json
  run [--jobs 37,38] [--videos DIR] [--plans DIR] [--align] --out DIR    đo các job bench rồi tổng hợp -> DIR/bench.json
  render --db <bản sao jobs.db> [--jobs ..] [--plan null|handoff] [--blend restore|vp|plain] [--k K]
         [--swap clip_03.mp4=clip_02.mp4] [--compare] --out DIR
                                         dựng lại từ clip thô bằng plan (render_plan) -> DIR/job_N.mp4, plan_N.json,
                                         render_N.json. --plan null: bước 2 (không chuyển chi tiết); handoff (mặc
                                         định): joins.plan. --blend/--k: đối chứng (VPblend, K cố định). --swap: dùng
                                         clip khác thay một clip (cặp hai B từ cùng khung neo). --compare: null plan,
                                         băm từng khung so với render._frames.
  pairs --out DIR [--extra DIR ..]       bộ cặp D/M (manifest) tìm trong job_*.json đã đo -> DIR/pairs.json, kiểm
                                         cổng bước 3 (jump_whole, pop, sharp_dip, ghost, |log2 sharp|)
  strip --out DIR [--side DIR] [--extra DIR ..]   mọi mối nối thẳng, tốc độ thật 1x, -1 s..+2 s, đủ độ phân giải
                                         (--side: video cũ đặt bên trái để so) -> DIR/direct_strip_1x.mp4
  aggregate --out DIR                    chỉ tổng hợp lại từ DIR/job_*.json
  calibrate --out DIR [--write-ext]      tính lại ngưỡng tự nhiên từ DIR/job_*.json, so với baseline
  contact --out DIR                      seams_contact.mp4: mỗi mối nối ±1 s có nhãn, để duyệt bằng mắt
  baseline --out DIR [--eye-checked]     ghi baseline.json từ DIR (ghi đè chỉ khi đã duyệt contact sheet)
Chạy nặng luôn bọc: systemd-run --user --scope -q -p MemoryMax=8G -p MemorySwapMax=0 ...
"""
import argparse
import hashlib
import json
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
sys.path.insert(0, str(ROOT))
from veo_source import seam_metrics as sm  # noqa: E402
from veo_source.seam_metrics import (FLAGS, EXT_FLAGS, JS, NRAND, derived, calibrate, nearest, ratios,  # noqa: E402,F401
                                     judge)

BENCH = ROOT / "tests" / "veo_bench"
VEO = ROOT / "uploads" / "veo"
FPS = 24

TW, TH = 54, 96            # thumbnail để khớp khung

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


_r = sm._r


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


def load_natural_ext():
    """Ngưỡng tự nhiên của chỉ số mới (inner_rev, pop) theo J, tính ở bước 1; tách khỏi baseline.json để không ghi
    đè bảng đã đóng băng."""
    p = BENCH / "natural_ext.json"
    return json.loads(p.read_text())["natural"] if p.exists() else None


def natural_table(nat, ext=None):
    """Khoá J trong JSON là chuỗi; đổi về int để chọn J gần nhất. ext: gộp thêm khoá mới (không đè khoá cũ)."""
    out = {int(k): dict(v) for k, v in nat.items()}
    for k, v in (ext or {}).items():
        if int(k) in out:
            out[int(k)].update({m: q for m, q in v.items() if m not in out[int(k)]})
    return out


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


def _agreement(a_labels, a_src, labels, srcidx, a_bounds, bounds, bridges):
    """So bộ khớp với frame_map. agree (cũ) bắt khung bắc cầu thuộc clip trước; khung bắc cầu là hình giữa hai
    clip nên ở đây tính khớp khi bộ khớp gán nó cho clip trước hoặc clip sau. Mối nối: biên bộ khớp phải đúng out
    của plan, hoặc nằm trong đoạn bắc cầu [out-J, out]."""
    bridge = srcidx < 0
    real = ~bridge
    ok = np.where(bridge, (a_labels == labels) | (a_labels == labels + 1),
                  (a_labels == labels) & (a_src == srcidx))
    seam_ok = [bool(b - J <= a <= b) for a, b, J in zip(a_bounds, bounds, bridges)]
    return {"agree_frames": _r(float(ok.mean()), 4),
            "agree_real": _r(float(ok[real].mean()), 4) if real.any() else None,
            "mismatch_real": [int(t) for t in np.where(real & ~ok)[0]],
            "bounds_plan": [int(b) for b in bounds], "bounds_ok": seam_ok}


def measure(job, man, video=None, plan=None, also_align=False, nd=3, faces=True, clip_faces=False):
    """Đo một video. nd=None: giữ số chưa làm tròn (để so với measure.py tới 1e-6). faces: chấm ghost bằng
    face_id (ArcFace CPU) khi có model. clip_faces: clip thiếu qa.face_median (job agent_cuts) thì tự tính như
    continuation.analyze để vẫn chấm được ghost."""
    cv2 = _cv2()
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

    # ---- một lượt giải mã cho chuỗi đo (seam_metrics) và thumbnail của bộ khớp
    thumbs = []
    S = sm.analyse(lambda: sm.read_frames(video), on_frame=lambda f: thumbs.append(_thumb(cv2, f)))
    n = S.n
    thumbs = np.array(thumbs, dtype=np.float32)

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
            aligned.update(_agreement(a_labels, a_src, labels, srcidx, a_bounds, bounds, bridges))
        clip_len = [int(srcidx[labels == k].max()) + 1 if (labels == k).any() else 0 for k in range(K)]
        msim = None
    else:
        labels, srcidx, bounds, bridges = a_labels, a_src, a_bounds, None
        source = "aligner"
    del thumbs

    def metrics(p, J=0):
        return sm.metrics(S, p, J, nd)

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
            "sharp_dip": sharp_dip(S.lap_w, p, nd),
        })
    rng = np.random.default_rng(job)
    seam_frames = [x["frame"] for x in seams] + list(bounds)
    cand = [t for t in range(40, n - 40) if all(abs(t - p) > 40 for p in seam_frames)]
    rand = [{"job": job, "frame": int(t), "J": J, **metrics(int(t), J)}
            for t in sorted(rng.choice(cand, NRAND, replace=False)) for J in JS]
    if faces:
        _ghosts(seams, video, jdir, used, clip_faces, keeps)
    series = {"d_face": np.round(S.d_face, 3).tolist(), "mag": np.round(S.mag, 3).tolist(),
              "lap_face": np.round(S.lap_f, 1).tolist(), "labels": labels.tolist(), "src_idx": srcidx.tolist()}
    if msim is not None:
        series["match"] = np.round(msim, 3).tolist()
    out = {
        "job": job, "video": str(video), "video_sha1": sha1(video), "positions": source,
        "frames": n, "fps": FPS, "target_frames": J0.get("target_frames"),
        "face_src": S.face_src, "face_box": [_r(v) for v in S.face], "person_box": [_r(v) for v in S.person],
        "face_detect_frac": _r(S.detect_frac, 2),
        "bounds": [int(b) for b in bounds], "aligner": aligned,
        "bridge_frames": int(sum(bridges)) if bridges else None,
        "median_step_whole": _r(np.median(S.d_whole)), "median_flow_mag": _r(S.mag_med),
        "zero_rate": _r(S.zero.mean()), "lap_face_median": _r(np.median(S.lap_f), 1),
        "seams": seams, "random": rand, "series": series,
    }
    for s in out["seams"]:
        s.update(extra(s, series))
    return out


# ---------------------------------------------------------------- dựng lại từ clip thô

def load_job(db, job_id):
    """Một job từ BẢN SAO jobs.db (mở chỉ đọc), dạng dict như veo_source.db trả cho worker."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        r = con.execute("select * from veo_jobs where id = ?", (job_id,)).fetchone()
    finally:
        con.close()
    if r is None:
        raise SystemExit(f"không có job {job_id} trong {db}")
    job = dict(r)
    for k in ("settings", "clips", "options"):
        job[k] = json.loads(job[k]) if job.get(k) else ({} if k != "clips" else [])
    return job


def job_parts(job):
    """parts đúng như veo_worker.assemble_job dựng (nhánh không smart_seams), TRƯỚC tune_seams/advisor. Chỉ đọc:
    _ramps ghi lại ảnh nối nếu thiếu nên thiếu là dừng, không để nó ghi vào uploads."""
    import veo_worker as w
    from veo_source import continuation
    use = [c for c in job["clips"] if c.get("use", True)]
    paths = [VEO / str(job["id"]) / "clips" / c["file"] for c in use]
    missing = [p.name for p in paths if not continuation.anchor(p).exists()]
    if missing:
        raise SystemExit(f"job {job['id']}: thiếu ảnh nối {missing}")
    mode = job["settings"].get("mode")
    if mode == "continuation":
        return [(path, c["qa"]["keep_frames"],
                 *((w._ramps(path, c, job)[0], None) if i == len(use) - 1 else
                   w._ramps(path, c, job) if use[i + 1].get("prepared") else (None, None)),
                 w._start_ramp(path, c, job) if i else None,
                 w._join_for(c) if i else 0)
                for i, (path, c) in enumerate(zip(paths, use))]
    if mode in ("original", "loop"):
        join = w.LOOP_JOIN_FRAMES if mode == "loop" else w.JOIN_FRAMES
        return [(path, c["qa"]["keep_frames"], w._ramps(path, c, job)[0], None,
                 w._start_ramp(path, c, job, default=job["image_path"]), join)   # như render(join_frames=join)
                for path, c in zip(paths, use)]
    raise SystemExit(f"job {job['id']}: chưa dựng lại được mode {mode}")


def _frame_hashes(frames):
    return [hashlib.sha1(f.tobytes()).hexdigest() for f in frames]


def _vp_mix(moved, frame, w, source_lap):
    """Đối chứng VPblend (generation-overlap): tần số thấp trộn tuyến tính, tần số cao (x - Gauss σ2) trộn rồi chia
    sqrt(w_a² + w_b²) để giữ phương sai; không làm nét lại."""
    cv2 = _cv2()
    a, b = moved.astype(np.float32), frame.astype(np.float32)
    la, lb = cv2.GaussianBlur(a, (0, 0), 2.0), cv2.GaussianBlur(b, (0, 0), 2.0)
    hp = ((1 - w) * (a - la) + w * (b - lb)) / np.sqrt((1 - w) ** 2 + w ** 2)
    return np.clip((1 - w) * la + w * lb + hp + 0.5, 0, 255).astype(np.uint8)


def _plain_mix(moved, frame, w, source_lap):
    """Đối chứng: chỉ trộn, không làm nét lại."""
    return _cv2().addWeighted(moved, 1 - w, frame, w, 0)


MIXES = {"restore": None, "vp": _vp_mix, "plain": _plain_mix}


def _swap(job, swap):
    """swap "clip_03.mp4=clip_02.mp4": bỏ clip trước dấu =, dùng clip sau (giữ thứ tự tạo)."""
    old, new = swap.split("=")
    files = [c["file"] for c in job["clips"]]
    if old not in files or new not in files:
        raise SystemExit(f"job {job['id']}: không có {old} hoặc {new}")
    for c in job["clips"]:
        if c["file"] == old:
            c["use"] = False
        elif c["file"] == new:
            c["use"] = True
    return job


def render_job(db, job_id, out, man, compare=False, kind="handoff", blend="restore", k=None, swap=None):
    """Dựng lại job từ clip thô: out/job_N.mp4, out/plan_N.json, out/render_N.json. kind "null": null plan (bước 2);
    "handoff": joins.plan (bước 3, chuyển chi tiết mọi chỗ nối). blend/k: đối chứng (VPblend/chỉ trộn, K cố định).
    compare: băm từng khung plan_frames của null plan, render._frames hôm nay (tắt chuyển chi tiết) và nguyên bản."""
    from contextlib import nullcontext
    from unittest.mock import patch
    from veo_source import joins, render
    _cv2()
    job = load_job(db, job_id)
    if swap:
        job = _swap(job, swap)
    parts = job_parts(job)
    target = man["jobs"][str(job_id)].get("target_frames")
    chosen = []
    if kind == "null":
        plan = joins.null_plan(parts, target=target)
    else:
        plan = joins.plan(parts, target=target, clean=job["settings"].get("clean_logo"), fixed_k=k, report=chosen)
    _write(out / f"plan_{job_id}.json", plan.to_json())
    mix = MIXES[blend]
    with patch.object(joins, "_mix", mix) if mix else nullcontext():
        info = render.render_plan(plan, out / f"job_{job_id}.mp4", job["settings"])
    info.pop("plan")
    res = {"job": job_id, "plan_kind": kind, "blend": blend, "fixed_k": k, "swap": swap, "handoff": chosen,
           "info": info, "video_sha1": sha1(out / f"job_{job_id}.mp4")}
    if compare:
        plan = joins.null_plan(parts, target=target)
        w, h = info["width"], info["height"]
        new = _frame_hashes(render.plan_frames(plan, w, h, job["settings"].get("clean_logo")))
        detail = render.detail_levels(parts) if len(parts) > 1 else []
        with patch.object(render, "HANDOFF_JOIN_MAX", 0):
            off = _frame_hashes(render._frames(parts, w, h, job["settings"].get("clean_logo"),
                                               {"cleaned_frames": 0}, detail=detail))
        stats = {"cleaned_frames": 0}
        now = _frame_hashes(render._frames(parts, w, h, job["settings"].get("clean_logo"), stats, detail=detail))
        # khác độ dài: khung thừa/thiếu cũng tính là khác
        diff = lambda x: ([k for k, (a, b) in enumerate(zip(new, x)) if a != b]  # noqa: E731
                          + list(range(min(len(new), len(x)), max(len(new), len(x)))))
        res["compare"] = {"frames": len(new), "legacy_frames": len(off), "frame_count": render._frame_count(parts),
                          "differ_vs_no_handoff": diff(off), "differ_vs_current": diff(now),
                          "current_handoff_seams": stats.get("handoff", 0),
                          "plan_frames_sha1": hashlib.sha1("".join(new).encode()).hexdigest()}
    return res


def sharp_dip(lap_w, p, nd=3):
    """Độ nét (Laplacian cả khung) thấp nhất từ khung cuối A tới p+12 so với median đuôi A [p-24, p-5): khung trộn
    hai bản vẽ mềm đi (cùng cửa sổ perception-first/exp.py phần D)."""
    lo, hi = lap_w[max(0, p - 24):max(1, p - 5)], lap_w[max(0, p - 1):p + 13]
    if not len(lo) or not len(hi):
        return None
    return _r(float(np.min(hi)) / max(float(np.median(lo)), 1e-6), nd)


_FACE_MED = {}


def _clip_face_median(path, original, keep):
    """face_median như continuation.analyze (face_curve mỗi FACE_EVERY khung trong keep khung đầu)."""
    key = (str(path), int(keep))
    if key not in _FACE_MED:
        from veo_source import continuation
        curve = continuation.face_curve(path, original, int(keep), lambda: None)
        _FACE_MED[key] = round(float(np.median(curve)), 3) if curve else None
    return _FACE_MED[key]


def _ghosts(seams, video, jdir, used, clip_faces=False, keeps=None):
    """ghost: face_id khung p+4..p+8 so với median face_id (qa.face_median) của hai clip. Không có model/ảnh gốc
    thì để None (không cờ). clip_faces: thiếu qa.face_median thì tính từ clip (ghi ghost_medians = "computed")."""
    original = jdir / "input.jpg"
    want = {s["frame"] + d: None for s in seams for d in sm.GHOST_FRAMES}
    for t, f in enumerate(sm.read_frames(video)):
        if t in want:
            want[t] = f
        if t >= max(want, default=-1):
            break
    byfile = {c["file"]: c for c in used}
    for s in seams:
        ids = sm.face_ids([want[s["frame"] + d] for d in sm.GHOST_FRAMES if want.get(s["frame"] + d) is not None],
                          original if original.exists() else None)
        meds = [(byfile[s[k]]["qa"] or {}).get("face_median") for k in ("clip_a", "clip_b")]
        if clip_faces and ids and None in meds and original.exists():
            keep = dict(zip([c["file"] for c in used], keeps or []))
            meds = [m if m is not None else _clip_face_median(jdir / "clips" / s[k], original,
                                                              keep.get(s[k]) or 192)
                    for m, k in zip(meds, ("clip_a", "clip_b"))]
            s["ghost_medians"] = "computed"
        lo, g = sm.ghost(ids or [], meds)
        s["face_id_min"], s["ghost"] = _r(lo), _r(g)


def extra(s, S):
    """Chẩn đoán thêm (extra.py): tốc độ phát đuôi A / đầu B (khung nguồn mỗi khung xuất), chỗ chậm nhất sau mối
    nối, độ nét B so với A."""
    src, lab = np.array(S["src_idx"]), np.array(S["labels"])
    mag, lap = np.array(S["mag"]), np.array(S["lap_face"])
    n, p = len(src), s["frame"]
    med = np.median(mag)

    def same(i, j):
        return 0 <= i < n and 0 <= j < n and lab[i] == lab[j] and src[i] >= 0 and src[j] >= 0

    sm5 = np.convolve(mag, np.ones(5) / 5, mode="same")
    k = int(np.argmin(sm5[p:p + 24]))
    return {
        "a_tail": _r((src[p - 1] - src[p - 7]) / 6, 4) if same(p - 7, p - 1) else None,
        "b_head": _r((src[p + 5] - src[p]) / 5, 4) if same(p, p + 5) else None,
        "b_late": _r((src[p + 36] - src[p + 12]) / 24, 4) if same(p + 12, p + 36) else None,
        "stall_after_at": k, "stall_after": _r(sm5[p + k] / med, 2),
        "sharp_b0_vs_a": _r(lap[p] / lap[p - 1], 2),
        "sharp_b12_vs_b0": _r(lap[p + 12:p + 18].mean() / lap[p:p + 3].mean(), 2),
    }


# ---------------------------------------------------------------- tổng hợp

def calibrate_jobs(jobs):
    """Phân bố tự nhiên theo J từ các vị trí ngẫu nhiên của các job (seam_metrics.calibrate)."""
    return calibrate([r for j in jobs for r in j["random"]])


SEAM_COLS = ["job", "seam", "frame", "clip_a", "clip_b", "model_a", "model_b", "kind", "join_frames", "jump_whole",
             "jump_face", "jump_at", "d12_face", "field_cos", "speed_ratio", "freeze_n", "slow_min", "sharp_face",
             "sharp_whole", "a_tail", "b_head", "b_late", "stall_after", "sharp_b0_vs_a", "sharp_b12_vs_b0",
             "inner_rev", "inner_at", "pop", "pop_face", "face_id_min", "ghost", "sharp_dip"]


def aggregate(jobs, nat, label="bench"):
    rows = []
    for j in jobs:
        for s in j["seams"]:
            rows.append({**{k: s.get(k) for k in SEAM_COLS}, **judge(s, nat)})
    count = lambda key, names=FLAGS: {f: sum(f in r[key] for r in rows) for f in names}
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
        # cờ mới (inner_rev, pop, ghost) và luật đầy đủ của design §4; tách riêng để số chính vẫn so được với 14/25
        "ext_flag_counts": count("ext_flags", EXT_FLAGS), "ext_strong_counts": count("ext_strong", EXT_FLAGS),
        "full": {"visibly_bad": sum(r["full"]["visibly_bad"] for r in rows),
                 "any_flag": sum(bool(r["full"]["flags"]) for r in rows),
                 "random_visibly_bad": _r(np.mean([r["full"]["visibly_bad"] for r in r0]) if r0 else 0),
                 "random_any": _r(np.mean([bool(r["full"]["flags"]) for r in r0]) if r0 else 0)},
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
    p.add_argument("--raw", action="store_true", help="không làm tròn chỉ số (so với measure.py tới 1e-6)")
    p.add_argument("--no-faces", action="store_true", help="bỏ chấm ghost bằng face_id")
    p = sub.add_parser("run")
    p.add_argument("--jobs", help="mặc định bench_jobs; 'calib' = cả 13 video")
    p.add_argument("--videos", help="thư mục chứa job_<id>.mp4 (video dựng lại); mặc định source.mp4 đã lưu")
    p.add_argument("--plans", help="thư mục chứa plan_<id>.json có frame_map")
    p.add_argument("--align", action="store_true", help="có plan vẫn chạy bộ khớp để đối chiếu")
    p.add_argument("--out", required=True)
    p.add_argument("--natural", help="bảng ngưỡng tự nhiên khác baseline (summary.json/natural.json)")
    p.add_argument("--raw", action="store_true", help="không làm tròn chỉ số (so với measure.py tới 1e-6)")
    p.add_argument("--no-faces", action="store_true", help="bỏ chấm ghost bằng face_id")
    for name in ("aggregate", "calibrate", "contact"):
        p = sub.add_parser(name)
        p.add_argument("--out", required=True)
        p.add_argument("--jobs")
        p.add_argument("--natural", help="bảng ngưỡng tự nhiên khác baseline (summary.json/natural.json)")
        if name == "calibrate":
            p.add_argument("--write-ext", action="store_true",
                           help="ghi ngưỡng chỉ số mới (inner_rev, pop) vào tests/veo_bench/natural_ext.json")
            p.add_argument("--force", action="store_true", help="cho ghi đè natural_ext.json đã có")
    p = sub.add_parser("render")
    p.add_argument("--db", required=True, help="BẢN SAO jobs.db (mở chỉ đọc)")
    p.add_argument("--jobs", help="mặc định bench_jobs")
    p.add_argument("--out", required=True)
    p.add_argument("--compare", action="store_true", help="băm từng khung, so với render._frames hôm nay")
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
    nat_base = natural_table(nat_raw) if nat_raw else None
    nat = natural_table(nat_raw, load_natural_ext()) if nat_raw else None
    if a.cmd == "measure":
        plan = json.loads(Path(a.plan).read_text()) if a.plan else None
        j = measure(a.job, man, a.video, plan, a.align, nd=None if a.raw else 3, faces=not a.no_faces)
        _write(out / f"job_{a.job}.json", j)
        print(a.job, "frames", j["frames"], "bounds", j["bounds"], "positions", j["positions"], "aligner", j["aligner"])
        return 0
    if a.cmd == "render":
        for jid in ids(a.jobs):
            r = render_job(a.db, jid, out, man, a.compare)
            _write(out / f"render_{jid}.json", r)
            c = r.get("compare") or {}
            print(jid, "frames", r["info"]["frames"], "seams_at", r["info"]["seams_at"], "sha1", r["video_sha1"][:12],
                  *(("differ_no_handoff", len(c["differ_vs_no_handoff"]), "differ_current",
                     len(c["differ_vs_current"]), "handoff", c["current_handoff_seams"]) if c else ()), flush=True)
        return 0
    if a.cmd == "run":
        for jid in ids(a.jobs):
            video = Path(a.videos) / f"job_{jid}.mp4" if a.videos else None
            pp = Path(a.plans) / f"plan_{jid}.json" if a.plans else None
            plan = json.loads(pp.read_text()) if pp and pp.exists() else None
            j = measure(jid, man, video, plan, a.align, nd=None if a.raw else 3, faces=not a.no_faces)
            _write(out / f"job_{jid}.json", j)
            print(jid, "frames", j["frames"], "bounds", j["bounds"], j["positions"], flush=True)
        a.cmd = "aggregate"
    jobs = read_jobs(out, ids(getattr(a, "jobs", None)))
    if a.cmd == "calibrate":
        new = calibrate_jobs(read_jobs(out, man["calib_jobs"]))
        res = {"natural": {str(k): v for k, v in new.items()}}
        if nat:
            res["max_abs_diff_vs_baseline"] = {
                str(J): {m: round(max(abs(new[J][m][q] - nat[J][m][q]) for q in new[J][m]), 4)
                         for m in new[J] if m in nat[J]}
                for J in new if J in nat}
        _write(out / "natural.json", res)
        n0, b0 = new[0], (nat or {}).get(0)
        for m, q in [("jump_whole", "p95"), ("field_cos", "p05"), ("slow_min", "p05"), ("freeze_n", "p95"),
                     ("sharp_dev", "p95"), ("d12_face", "p95"), ("speed_dev", "p95"), ("inner_rev", "p05"),
                     ("pop", "p95"), ("pop_face", "p95")]:
            if m in n0:
                print(f"  {m:10s} {q} {n0[m][q]:.4f}" + (f"  baseline {b0[m][q]:.4f}" if b0 and m in b0 else ""))
        if a.write_ext:
            dst = BENCH / "natural_ext.json"
            if dst.exists() and not a.force:
                print("natural_ext.json đã có: thêm --force để ghi đè", file=sys.stderr)
                return 1
            ext = sm.EXT_HI + sm.EXT_LO
            _write(dst, {
                "version": 1,
                "note": "Ngưỡng tự nhiên của chỉ số mới ở bước 1 (inner_rev: p05 là ngưỡng cờ INNER; pop/pop_face "
                        "chỉ để đối chiếu, cờ POP dùng ngưỡng cố định 0.10 trên pop cả khung). Cùng 20 vị trí ngẫu nhiên x %d video "
                        "calib_jobs và cùng công thức như baseline.json." % len(man["calib_jobs"]),
                "natural": {str(J): {m: new[J][m] for m in ext if m in new[J]} for J in sorted(new)},
            })
            print("ghi", dst)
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
            "natural": {str(k): nat_base[k] for k in sorted(nat_base)},
            "bench": summary,
        })
        print("ghi", dst)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
