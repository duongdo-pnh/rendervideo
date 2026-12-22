"""Seam valley + arc-length retime simulation. One sequential decode per clip at 180x320; caches speeds."""
import sqlite3, json, sys, os
import numpy as np, cv2
ROOT = '/home/render-3090-tk/code/rendervideo/uploads/veo'
OUT = '/tmp/claude-1000/s/281335608347/scratchpad/design/perception-first/speeds.json'
db = sqlite3.connect('/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/jobs_copy.db')
dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)

def clip_speeds(path):
    cap = cv2.VideoCapture(path); prev = None; v = []; first = None
    while True:
        ok, f = cap.read()
        if not ok: break
        g = cv2.cvtColor(cv2.resize(f, (180, 320), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        if prev is not None: v.append(float(np.percentile(np.linalg.norm(dis.calc(prev, g, None), axis=2), 98)))
        else: first = g
        prev = g
    cap.release(); return v

cache = json.load(open(OUT)) if os.path.exists(OUT) else {}
seams = []
for jid in range(37, 46):
    row = db.execute("select clips from veo_jobs where id=?", (jid,)).fetchone()
    if not row or not row[0]: continue
    use = [c for c in json.loads(row[0]) if c.get('use', True)]
    for c in use:
        key = f"{jid}/{c['file']}"
        if key not in cache:
            cache[key] = clip_speeds(f"{ROOT}/{jid}/clips/{c['file']}"); json.dump(cache, open(OUT, 'w'))
    for a, b in zip(use, use[1:]):
        jt = 'restart' if b.get('restart') else 'regen' if b.get('regen') else 'omni-ret' if b.get('returns') else 'direct'
        seams.append((jid, a, b, jt))

def m5(x): return np.convolve(x, np.ones(5) / 5, mode='valid')

def arc_retime(v, seam, before=12, after=24, vmin_frac=0.6):
    """Re-parameterise source time in [seam-before, seam+after] by motion arc length so that output speed ramps
    linearly from A's interior speed to B's interior speed. Output frame count of the window is free within
    [0.6, 1.4] x source count (duration handled globally). Returns output speeds, frames delta, tau steps."""
    v = np.asarray(v, float)
    lo, hi = seam - before, seam + after
    L = np.concatenate([[0], np.cumsum(v[lo:hi])])
    va = np.median(v[max(0, lo - 48):lo]); vb = np.median(v[hi:hi + 48])
    n_src = hi - lo
    vbar = (va + vb) / 2
    n_out = int(round(np.clip(L[-1] / vbar, 0.6 * n_src, 1.4 * n_src)))
    # linear speed ramp va->vb scaled to cover L[-1] in n_out steps
    ramp = np.linspace(va, vb, n_out); ramp *= L[-1] / ramp.sum()
    Lout = np.concatenate([[0], np.cumsum(ramp)])
    tau = np.interp(Lout, L, np.arange(n_src + 1))  # source position per output frame
    dtau = np.diff(tau)
    full = np.concatenate([v[:lo], ramp, v[hi:]])
    return full, lo + n_out, n_out - n_src, dtau

rows = []
for jid, a, b, jt in seams:
    va = cache[f"{jid}/{a['file']}"]; vb = cache[f"{jid}/{b['file']}"]
    k = a['qa']['keep_frames']; head = 1 if jt == 'direct' else 0
    A = va[:k - 1]; B = vb[head:]
    if len(A) < 80 or len(B) < 80: print("skip", jid, b["file"], len(A), len(B)); continue
    med = float(np.median(A[-96:] + B[:96] if len(A) > 96 else A + B[:96]))
    seam = len(A)
    v = np.array(A + [np.nan] + B) / med  # seam step unknown in flow (cross-render): leave out of valley stats
    v[seam] = (v[seam - 1] + v[seam + 1]) / 2
    win = slice(seam - 24, seam + 24)
    s5 = m5(v[win])
    full, s_out, dn, dtau = arc_retime(v, seam)
    o5 = m5(full[s_out - 36 - 12: s_out + 12 + 12]) if True else None
    w2 = full[seam - 24: seam - 12 + (36 + dn) + 12]
    r = dict(seam=f"{jid}/{b['file'][:7]}", type=jt,
             A_last12=round(float(np.mean(v[seam - 12:seam])), 2), B_first8=round(float(np.mean(v[seam + 1:seam + 9])), 2),
             B_8_24=round(float(np.mean(v[seam + 9:seam + 25])), 2),
             B_max5=round(float(m5(v[seam + 1:seam + 25]).max()), 2),
             slow_min=round(float(s5.min()), 2), slow_frames=int((s5 < 0.5).sum()), burst_max5=round(float(s5.max()), 2),
             after_slow_min=round(float(m5(w2).min()), 2), after_burst=round(float(m5(w2).max()), 2),
             frames_delta=dn, dtau_max=round(float(dtau.max()), 2), dtau_min=round(float(dtau.min()), 2))
    rows.append(r); print(r, flush=True)
json.dump(rows, open(OUT.replace('speeds', 'retime_rows'), 'w'))
# random-position natural comparison: same stats at positions >=40 frames from seams inside clips
nat = []
for key, v in cache.items():
    v = np.array(v); med = np.median(v)
    for c in range(48, len(v) - 48, 24):
        s5 = m5(v[c - 24:c + 24] / med); nat.append((s5.min(), s5.max(), (s5 < .5).sum()))
nat = np.array(nat)
print('natural n=%d slow_min p05 %.2f p50 %.2f | burst p95 %.2f p50 %.2f | slow_frames p95 %.0f' % (
    len(nat), np.percentile(nat[:, 0], 5), np.median(nat[:, 0]), np.percentile(nat[:, 1], 95), np.median(nat[:, 1]), np.percentile(nat[:, 2], 95)))
