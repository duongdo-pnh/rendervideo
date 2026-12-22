#!/usr/bin/env python
"""Seam-quality baseline for one Veo job (read-only).

Usage: measure.py <job_id> <db_copy> <out_dir>

1. Locates every seam in the FINAL uploads/veo/<job>/source.mp4 by matching each output frame to the frames of the
   used raw clips (normalised 36x64 thumbnails, monotone DP over clip order). This works for every job, also the
   ones without output_info.seams_at, and it already includes the even_pace re-timing.
2. For each seam and 20 random non-seam positions computes:
   jump_whole / jump_face  peak per-step mean-abs gray diff in steps [s-3, s+3] / median of 12 steps outside on each side
   d12_face                mean-abs diff frame p-6 vs p+6 in face box / video median of all 12-frame diffs (morph size)
   field_cos               cosine between summed DIS flow fields of 3 steps before and 3 after (person box)
   vec_cos                 cosine between mean flow vectors (moving pixels) before / after
   speed_ratio             person-box mean flow magnitude after / before (3 steps each)
   freeze_n / freeze_x     near-zero-motion steps within +-12 of the seam, and ratio to the rate elsewhere
   slow_min                min of 5-step moving mean speed within +-12 / video median speed (stop-and-go depth)
   sharp_face / sharp_whole  Laplacian variance mean of 3 frames after / 3 before
"""
import json
import math
import sqlite3
import sys
from pathlib import Path

import cv2
import numpy as np

cv2.setNumThreads(2)
REPO = Path("/home/render-3090-tk/code/rendervideo")
GW, GH = 180, 320          # analysis gray size (portrait)
TW, TH = 54, 96            # matching thumbnails
WIN = 3                    # seam window half-width in steps
REF = 12                   # reference steps each side
NRAND = 20


def thumb(frame):
    g = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (TW, TH), interpolation=cv2.INTER_AREA).astype(np.float32)
    g -= g.mean()
    return (g / (g.std() + 1e-6)).ravel()


def read_clip_thumbs(path, limit):
    cap = cv2.VideoCapture(str(path))
    out = []
    while len(out) < limit:
        ok, f = cap.read()
        if not ok:
            break
        out.append(thumb(f))
    cap.release()
    return np.array(out, dtype=np.float32)


def join_for(c):
    """Mirror of veo_worker._join_for (veo_worker.py:252)."""
    if c.get("restart"):
        return 12
    if c.get("regen"):
        return 6
    start = (c.get("qa") or {}).get("start")
    return 6 if "omni" in str(c.get("model") or "").lower() and start and start > 3.0 else 0


def segment(scores):
    """scores: (n_out, K) best NCC of each output frame against clip k. Monotone labels 0..K-1, each clip used.
    Returns boundaries b_1..b_{K-1} (first output frame of clip k)."""
    n, K = scores.shape
    cum = np.vstack([np.zeros((1, K)), np.cumsum(scores, axis=0)])
    # dp[k][t] = best total for frames [0,t) using clips 0..k with clip k ending at t
    dp = np.full((K, n + 1), -np.inf)
    arg = np.zeros((K, n + 1), dtype=int)
    dp[0, 1:] = cum[1:, 0]
    for k in range(1, K):
        for t in range(k + 1, n + 1):
            # previous clip ended at u (k <= u < t)
            u = np.arange(k, t)
            vals = dp[k - 1, u] + (cum[t, k] - cum[u, k])
            i = int(np.argmax(vals))
            dp[k, t], arg[k, t] = vals[i], u[i]
    b, t = [], n
    for k in range(K - 1, 0, -1):
        t = arg[k, t]
        b.append(int(t))
    return b[::-1]


def main():
    job, dbp, outdir = int(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
    con = sqlite3.connect(dbp)
    row = con.execute("select settings, clips, output_info from veo_jobs where id=?", (job,)).fetchone()
    settings, clips, info = json.loads(row[0]), json.loads(row[1]), json.loads(row[2] or "{}")
    used = [c for c in clips if c.get("use", True)]
    jdir = REPO / "uploads" / "veo" / str(job)
    src = jdir / "source.mp4"

    # ---- pass 1 over output: thumbs, analysis gray, face detection
    import mediapipe as mp
    fd = mp.solutions.face_detection.FaceDetection(model_selection=1, min_detection_confidence=0.5)
    cap = cv2.VideoCapture(str(src))
    thumbs, grays, boxes = [], [], []
    W = H = None
    while True:
        ok, f = cap.read()
        if not ok:
            break
        H, W = f.shape[:2]
        thumbs.append(thumb(f))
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
        return int(box[0] * ww), int(box[1] * hh), max(int(box[2] * ww), int(box[0] * ww) + 2), max(int(box[3] * hh), int(box[1] * hh) + 2)

    fx0, fy0, fx1, fy1 = px(face, GW, GH)
    qx0, qy0, qx1, qy1 = px(person, GW, GH)

    # ---- per-step gray diffs
    D = np.abs(np.diff(G, axis=0))
    d_whole = D.mean(axis=(1, 2))
    d_face = D[:, fy0:fy1, fx0:fx1].mean(axis=(1, 2))
    del D
    Gf = G[:, fy0:fy1, fx0:fx1]

    # ---- flow per step (DIS on 180x320), person box
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    G8 = G.astype(np.uint8)
    fields, mvec, mag = [], [], []
    for t in range(n - 1):
        fl = dis.calc(G8[t], G8[t + 1], None)[qy0:qy1, qx0:qx1]
        m = np.linalg.norm(fl, axis=2)
        mag.append(float(np.percentile(m, 90)))  # moving part of the person, not the static box
        mov = m > 0.2
        mvec.append(fl[mov].mean(axis=0) if mov.sum() > 20 else np.zeros(2))
        fields.append(cv2.resize(fl, (fl.shape[1] // 2, fl.shape[0] // 2)).astype(np.float16))
    mag, mvec = np.array(mag), np.array(mvec)
    fields = np.array(fields)
    mag_med = float(np.median(mag))
    zero = (mag < 0.25 * mag_med) | (d_whole < 0.15)
    speed5 = np.convolve(mag, np.ones(5) / 5, mode="same")

    # ---- pass 2: sharpness (full res)
    fX0, fY0, fX1, fY1 = px(face, W, H)
    cap = cv2.VideoCapture(str(src))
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

    # ---- locate seams: monotone alignment of output frames onto the concatenated used clips (DTW-like).
    # Within a clip the source index advances 0..MAXADV per output frame (pace repeats / stall cut / speed-up);
    # clip k -> k+1 only from the last TAIL frames of k to the first HEADN frames of k+1 (head cut, bridge).
    MAXADV, TAIL_FROM, HEADN = 6, 60, 25  # clip k may end anywhere after frame TAIL_FROM
    K = len(used)
    cts, clip_len, owner, local = [], [], [], []
    for k, c in enumerate(used):
        keep = int((c.get("qa") or {}).get("keep_frames") or 192)
        ct = read_clip_thumbs(jdir / "clips" / c["file"], keep + 2)
        cts.append(ct)
        clip_len.append(len(ct))
        owner += [k] * len(ct)
        local += list(range(len(ct)))
    C = np.vstack(cts)
    del cts
    owner, local = np.array(owner), np.array(local)
    N = len(C)
    sim = (thumbs @ C.T / C.shape[1]).astype(np.float32)  # (n, N)
    del C
    starts = np.r_[0, np.cumsum(clip_len)[:-1]]
    lens = np.array(clip_len)
    NEG = -1e9
    score = np.full(N, NEG, dtype=np.float64)
    score[:6] = sim[0, :6]
    back = np.zeros((n, N), dtype=np.int32)
    is_head = local < HEADN
    for t in range(1, n):
        best_prev = np.full(N, NEG)
        arg_prev = np.arange(N)
        for d in range(MAXADV + 1):
            src_i = np.arange(N) - d
            ok = (src_i >= 0)
            ok[ok] &= owner[src_i[ok]] == owner[ok]
            cand = np.where(ok, score[np.clip(src_i, 0, N - 1)], NEG) - 0.003 * max(0, d - 2)
            better = cand > best_prev
            best_prev[better], arg_prev[better] = cand[better], src_i[better]
        for k in range(1, K):  # cross into clip k from the tail of clip k-1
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
    del sim, back
    bounds = [int(np.argmax(labels >= k)) for k in range(1, K)]
    match_mean, match_min = float(msim.mean()), float(msim.min())

    d12_med = {}

    def gap_med(g):
        if g not in d12_med:
            d12_med[g] = float(np.median(np.abs(Gf[g:] - Gf[:-g]).mean(axis=(1, 2))))
        return d12_med[g]

    def metrics(p, J=0):
        """p = first output frame of clip B (DP boundary). J = bridge frames: the boundary lies somewhere inside the
        bridge, so the jump window is widened by J each side and before/after motion is taken outside +-J."""
        s = p - 1  # seam step: between frame p-1 and p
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
            "jump_whole": round(float(d_whole[lo:hi + 1].max() / max(rw, 1e-3)), 3),
            "jump_face": round(float(d_face[lo:hi + 1].max() / max(rf, 1e-3)), 3),
            "jump_at": int(lo + np.argmax(d_face[lo:hi + 1]) - s),
            "d12_face": round(float(np.abs(Gf[pb] - Gf[pa]).mean() / max(gap_med(pb - pa), 1e-3)), 3),
            "field_cos": round(fcos, 3) if valid else None,
            "vec_cos": round(vcos, 3) if valid else None,
            "field_cos_raw": round(fcos, 3),
            "speed_ratio": round(float(ma / max(mb, 1e-4)), 3),
            "speed_before": round(float(mb / mag_med), 3), "speed_after": round(float(ma / mag_med), 3),
            "freeze_n": fz, "freeze_exp": round(float(exp), 2),
            "freeze_x": round(float(fz / max(exp, 0.5)), 2),
            "slow_min": round(float(speed5[z0:z1].min() / max(mag_med, 1e-4)), 3),
            "sharp_face": round(float(la / max(lb, 1e-3)), 3),
            "sharp_whole": round(float(wa / max(wb, 1e-3)), 3),
        }

    recs = {r.get("clip"): r for r in info.get("seams") or []}
    seams = []
    for k, p_first in enumerate(bounds):
        a, b = used[k], used[k + 1]
        r = recs.get(b["file"], {})
        J = join_for(b) + int(r.get("added_frames") or 0)
        # Old jobs (27-32) pull the tail of clip A towards B's first frame for seconds (position/colour ramps): the
        # aligner then assigns warped A frames to "B frame 0". The visible seam is where B starts to move.
        seg = np.where(labels == k + 1)[0]
        adv = seg[srcidx[seg] >= srcidx[p_first] + 3]
        p_motion = int(adv[0]) if len(adv) else p_first
        p = p_first if p_motion - p_first <= J + 4 else p_motion - 2
        la = srcidx[p - 3:p]
        lb = srcidx[p:p + 3]
        rec_at = (info.get("seams_at") or [None] * K)[k] if info.get("seams_at") else None
        seams.append({
            "job": job, "seam": k + 1, "frame": int(p), "time": round(p / 24, 3),
            "p_first": int(p_first), "p_motion": p_motion, "hold": int(p_motion - p_first),
            "clip_a": a["file"], "clip_b": b["file"],
            "model_a": "omni" if "omni" in a.get("model", "").lower() else "lite",
            "model_b": "omni" if "omni" in b.get("model", "").lower() else "lite",
            "kind": "restart" if b.get("restart") else "regen" if b.get("regen") else "direct",
            "join_frames": J,
            "by": r.get("by"), "cut_tail": r.get("cut_tail"), "cut_head": r.get("cut_head"),
            "added_frames": r.get("added_frames"), "rec_before": r.get("before"), "rec_after": r.get("after"),
            "agent_rejected": bool(r.get("agent_rejected")),
            "a_end_src": int(la[-1]) if len(la) else None, "a_keep": clip_len[k],
            "b_start_src": int(lb[0]) if len(lb) else None,
            "match_a": round(float(msim[p - 1]), 3), "match_b": round(float(msim[p]), 3),
            "recorded_seams_at_prepace": rec_at,
            **metrics(p, J),
        })
    rng = np.random.default_rng(job)
    seam_frames = [x["frame"] for x in seams] + list(bounds)
    cand = [t for t in range(40, n - 40) if all(abs(t - p) > 40 for p in seam_frames)]
    rand = [{"job": job, "frame": int(t), "J": J, **metrics(int(t), J)}
            for t in sorted(rng.choice(cand, NRAND, replace=False)) for J in (0, 3, 6, 9, 12, 15, 18)]
    out = {
        "job": job, "frames": n, "fps": 24, "settings": settings, "face_src": face_src,
        "face_box": [round(v, 3) for v in face], "person_box": [round(v, 3) for v in person],
        "face_detect_frac": round(len(boxes) / max(1, n / 2), 2),
        "bounds": bounds, "match_mean": round(match_mean, 3), "match_min": round(match_min, 3),
        "seams_at_recorded": info.get("seams_at"), "pace": {k: v for k, v in (info.get("pace") or {}).items() if k != "stalls"},
        "median_step_whole": round(float(np.median(d_whole)), 3), "median_flow_mag": round(mag_med, 3),
        "zero_rate": round(float(zero.mean()), 3), "lap_face_median": round(float(np.median(lap_f)), 1),
        "seams": seams, "random": rand,
        "series": {"d_face": np.round(d_face, 3).tolist(), "mag": np.round(mag, 3).tolist(),
                   "lap_face": np.round(lap_f, 1).tolist(), "labels": labels.tolist(),
                   "src_idx": srcidx.tolist(),
                   "match": np.round(msim, 3).tolist()},
    }
    (outdir / f"job_{job}.json").write_text(json.dumps(out))
    print(job, "frames", n, "bounds", bounds, "rec", info.get("seams_at"), "match", round(match_mean, 3), round(match_min, 3), face_src)


if __name__ == "__main__":
    main()
