# Free-seam feasibility + cut-selection stability on jobs 41-45 (same input image).
import numpy as np, cv2, json, itertools, pathlib
from scipy import ndimage
T = pathlib.Path('/tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/thumbs')
def load(name, key='s90'):
    return np.load(T / f'{name}.npz')[key].astype(np.float32)
def z(fr):
    m = fr.mean(axis=(1, 2), keepdims=True); s = fr.std(axis=(1, 2), keepdims=True) + 1e-6
    return (fr - m) / s
def steps(Z):
    return np.abs(np.diff(Z, axis=0)).mean(axis=(1, 2))
def dmat(ZA, ZB):
    a = ZA.reshape(len(ZA), -1); b = ZB.reshape(len(ZB), -1)
    # mean abs diff matrix (chunked, small sizes)
    return np.array([np.abs(a[i][None] - b).mean(axis=1) for i in range(len(a))])

OMNI_RET = ['42_clip_03', '43_clip_02', '43_clip_05', '44_clip_04', '44_clip_05']
OMNI_START = ['41_clip_01']
LITE_START = ['42_clip_01', '43_clip_01', '44_clip_01', '45_clip_01', '42_clip_04', '42_clip_05', '43_clip_03',
              '43_clip_04', '44_clip_06', '45_clip_03', '45_clip_04', '45_clip_05']
A_LO, B_HI, WIN = 120, 36, 12

def prep(name, key='s90', pert=None, role=None):
    fr = load(name, key)
    if pert == 'blurB' and role == 'B':
        fr = np.array([cv2.GaussianBlur(f, (0, 0), 0.8) for f in fr])
    if pert == 'gammaA' and role == 'A':
        fr = 255 * (fr / 255) ** 0.9
    if pert == 'noise':
        rng = np.random.default_rng(abs(hash(name)) % 2**32 if False else 7)
        fr = fr + rng.normal(0, 1.5, fr.shape).astype(np.float32)
    return z(fr)

def grid(A, B, pert=None, key='s90'):
    ZA, ZB = prep(A, key, pert, 'A'), prep(B, key, pert, 'B')
    sA, sB = steps(ZA), steps(ZB)
    s = float(np.sqrt(np.median(sA) * np.median(sB)))
    ia = np.arange(A_LO, len(ZA)); jb = np.arange(0, B_HI)
    D = dmat(ZA[ia], ZB[jb]) / s
    # speed into A[i] over last 4 steps, out of B[j] over next 4 steps (units of normal step)
    vA = np.array([sA[max(0, i - 4):i].mean() for i in ia]) / s
    vB = np.array([sB[j:j + 4].mean() for j in jb]) / s
    slowA = np.array([(sA[max(0, i - WIN):i] < 0.35 * s).sum() for i in ia])
    slowB = np.array([(sB[j:j + WIN] < 0.35 * s).sum() for j in jb])
    spd = np.abs(np.log2((vA[:, None] + .15) / (vB[None, :] + .15)))
    dwell = slowA[:, None] + slowB[None, :]
    return dict(D=D, spd=spd, dwell=dwell, ia=ia, jb=jb, s=s, sA=sA / s, sB=sB / s, ZA=ZA, ZB=ZB)

def cost(g, kind):
    if kind == 'pose':
        return g['D']
    return g['D'] + 1.0 * g['spd'] + 0.1 * g['dwell']

def pick_argmin(C):
    return np.unravel_index(np.argmin(C), C.shape)
def pick_smooth(C, k=5):
    S = ndimage.uniform_filter(C, size=k, mode='nearest')
    return np.unravel_index(np.argmin(S), C.shape)
def pick_plateau(C, k=5):
    S = ndimage.uniform_filter(C, size=3, mode='nearest')
    c0 = S.min(); delta = max(0.3, 0.1 * c0)
    G = S <= c0 + delta
    lab, n = ndimage.label(G)
    seed = np.unravel_index(np.argmin(S), S.shape)
    comp = lab == lab[seed]
    dt = ndimage.distance_transform_cdt(np.pad(comp, 1), metric='chessboard')[1:-1, 1:-1]
    best = np.argwhere(dt == dt.max())
    # tie: lowest smoothed cost, then lexicographic
    vals = [(S[tuple(b)], tuple(b)) for b in best]
    return min(vals)[1]

PICKERS = {'argmin': pick_argmin, 'smooth5': pick_smooth, 'plateau': pick_plateau}
PERTS = [None, 's72', 'blurB', 'gammaA', 'noise']

def run(pairs, kind):
    disp = {p: [] for p in PICKERS}; quality = []
    for A, B in pairs:
        base = {}
        for pert in PERTS:
            g = grid(A, B, pert=None if pert == 's72' else pert, key='s72' if pert == 's72' else 's90')
            C = cost(g, kind)
            for pn, pf in PICKERS.items():
                i, j = pf(C)
                if pert is None:
                    base[pn] = (i, j)
                    if pn == 'plateau':
                        quality.append(dict(A=A, B=B, i=int(g['ia'][i]), j=int(g['jb'][j]), D=float(g['D'][i, j]),
                                            Dmin=float(g['D'].min()), dwell=int(g['dwell'][i, j]),
                                            spd=float(g['spd'][i, j])))
                else:
                    bi, bj = base[pn]
                    disp[pn].append(max(abs(int(i) - int(bi)), abs(int(j) - int(bj))))
    return disp, quality

def summarize(disp):
    out = {}
    for pn, d in disp.items():
        d = np.array(d)
        out[pn] = dict(n=len(d), mean=round(float(d.mean()), 2), p90=float(np.percentile(d, 90)), max=int(d.max()),
                       moved_gt2=round(float((d > 2).mean()), 2))
    return out

if __name__ == '__main__':
    import sys
    res = {}
    oo = [(a, b) for a in OMNI_RET for b in OMNI_START]
    ol = [(a, b) for a in OMNI_RET for b in LITE_START]
    for kind in ('pose', 'full'):
        for name, pairs in (('omni>omni', oo), ('omni>lite', ol)):
            disp, q = run(pairs, kind)
            res[f'{kind}/{name}'] = dict(stability=summarize(disp),
                                         D_at_pick=dict(med=round(float(np.median([x['D'] for x in q])), 2),
                                                        p90=round(float(np.percentile([x['D'] for x in q], 90)), 2)),
                                         Dmin_med=round(float(np.median([x['Dmin'] for x in q])), 2),
                                         dwell_med=float(np.median([x['dwell'] for x in q])),
                                         picks=[(x['A'], x['B'], x['i'], x['j'], round(x['D'], 2), x['dwell']) for x in q][:6])
            print(kind, name, json.dumps(res[f'{kind}/{name}'], indent=None), flush=True)
    json.dump(res, open('/tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/seamgrid.json', 'w'), indent=1)
