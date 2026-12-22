# Seam-local "drop-only" retime: skip real frames where motion is slow, never synthesize, never create a step > JMAX.
import numpy as np, json
from scipy import ndimage
import seamgrid as sg
JMAX, SLOW, W = 1.2, 0.6, 24
def seq(A, ka, B, jb, bridge):
    ZA, ZB = sg.z(sg.load(A)), sg.z(sg.load(B))
    s = float(np.sqrt(np.median(sg.steps(ZA)) * np.median(sg.steps(ZB))))
    a, b = ZA[:ka], ZB[jb:]
    br = [(1 - t) * a[-1] + t * b[0] for t in (np.arange(1, bridge + 1) / (bridge + 1))]
    Z = np.concatenate([a, np.array(br).reshape(-1, *a.shape[1:]), b]) if bridge else np.concatenate([a, b])
    return Z, s, len(a) + bridge / 2
def d(Z, i, j, s): return float(np.abs(Z[i] - Z[j]).mean() / s)
def stats(Z, idx, s):
    st = np.array([d(Z, idx[k], idx[k + 1], s) for k in range(len(idx) - 1)])
    m5 = np.convolve(st, np.ones(5) / 5, mode='valid')
    return dict(slow_min=round(float(m5.min()), 2), max_step=round(float(st.max()), 2),
                frames_below_0p5=int((st < 0.5).sum()))
def retime(Z, lo, hi, s):
    idx, cur = [lo], lo
    while cur < hi:
        nxt = cur + 1
        if d(Z, cur, cur + 1, s) < SLOW and cur + 2 <= hi and d(Z, cur, cur + 2, s) <= JMAX:
            nxt = cur + 2
        idx.append(nxt); cur = nxt
    return idx
def pose_pick(A, B):
    g = sg.grid(A, B); S = ndimage.uniform_filter(g['D'], size=5, mode='nearest')
    i, j = np.unravel_index(np.argmin(S), S.shape); return int(g['ia'][i]) + 1, int(g['jb'][j])
cases = [('direct', '42_clip_01', 191, '42_clip_02', 1, 0), ('direct', '44_clip_06', 134, '44_clip_07', 1, 0),
         ('direct', '45_clip_05', 192, '45_clip_06', 1, 0), ('direct', '45_clip_01', 169, '45_clip_02', 1, 0),
         ('restart12', '42_clip_03', 192, '42_clip_04', 0, 12), ('restart12', '43_clip_02', 192, '43_clip_03', 0, 12)]
for a in sg.OMNI_RET:
    ka, jb = pose_pick(a, '41_clip_01'); cases.append(('loop4', a, ka, '41_clip_01', jb, 4))
out = []
for kind, A, ka, B, jb, br in cases:
    Z, s, at = seq(A, ka, B, jb, br)
    lo, hi = int(at) - W, min(len(Z) - 1, int(at) + W)
    before = stats(Z, list(range(lo, hi + 1)), s)
    idx = retime(Z, lo, hi, s)
    after = stats(Z, idx, s)
    row = dict(kind=kind, seam=f'{A}[:{ka}]>{B}[{jb}:]', before=before, after=after, dropped=(hi - lo + 1) - len(idx))
    out.append(row); print(row, flush=True)
json.dump(out, open('/tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/retime.json', 'w'), indent=1)
