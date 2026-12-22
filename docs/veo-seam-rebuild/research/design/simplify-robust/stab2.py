# Stability of cut choice: hinge/count terms vs continuous terms, and the effect of a hysteresis margin.
import numpy as np, json
from scipy import ndimage
import seamgrid as sg
PAIRS = [(a, b) for a in sg.OMNI_RET for b in sg.OMNI_START + sg.LITE_START]
def costs(g):
    soft = lambda v: np.clip(0.6 - v, 0, None)
    # continuous slow-motion penalty: mean shortfall below 0.6x over 12 steps each side
    ia, jb, sA, sB = g['ia'], g['jb'], g['sA'], g['sB']
    slA = np.array([soft(sA[max(0, i - 12):i]).mean() for i in ia])
    slB = np.array([soft(sB[j:j + 12]).mean() for j in jb])
    return {
        'pose': g['D'],
        'pose+count': g['D'] + 1.0 * g['spd'] + 0.1 * g['dwell'],           # discrete count term (current style)
        'pose+cont': g['D'] + 0.5 * g['spd'] + 2.0 * (slA[:, None] + slB[None, :]),  # continuous only
    }
def pick(C, k):
    S = C if k == 1 else ndimage.uniform_filter(C, size=k, mode='nearest')
    return np.unravel_index(np.argmin(S), C.shape), S
out = {}
for kind in ('pose', 'pose+count', 'pose+cont'):
    for k in (1, 3, 5):
        disp, hyst, loss = [], [], []
        for A, B in PAIRS:
            Cb = costs(sg.grid(A, B))[kind]
            (bi, bj), Sb = pick(Cb, k)
            for pert in ('s72', 'blurB', 'gammaA', 'noise'):
                g = sg.grid(A, B, pert=None if pert == 's72' else pert, key='s72' if pert == 's72' else 's90')
                C = costs(g)[kind]
                (i, j), S = pick(C, k)
                disp.append(max(abs(int(i) - int(bi)), abs(int(j) - int(bj))))
                # hysteresis: keep previous cut unless new optimum beats it by >= 0.25 normal steps
                keep_old = S[bi, bj] - S[i, j] < 0.25
                hyst.append(0 if keep_old else disp[-1])
                loss.append(float(C[bi, bj] - C[i, j]) if keep_old else 0.0)  # price of keeping the old cut
        d, h = np.array(disp), np.array(hyst)
        out[f'{kind} box{k}'] = dict(mean=round(float(d.mean()), 2), max=int(d.max()), gt2=round(float((d > 2).mean()), 3),
                                     hyst_changed=round(float((h > 0).mean()), 3), hyst_max=int(h.max()),
                                     hyst_cost_paid_max=round(max(loss), 3))
        print(kind, k, out[f'{kind} box{k}'], flush=True)
json.dump(out, open('/tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/stab2.json', 'w'), indent=1)
