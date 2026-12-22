# Calibrate seam distances: natural lags, direct chain seams, restart seams, loop seams; texture vs structure split.
import numpy as np, cv2, json
from seamgrid import load, z, steps, OMNI_RET, OMNI_START, LITE_START
def lp(fr, sig):
    return fr if sig == 0 else np.array([cv2.GaussianBlur(f, (0, 0), sig) for f in fr])
def prep(name, sig):
    return z(lp(load(name), sig))
def d(a, b):
    return float(np.abs(a - b).mean())
res = {}
for sig in (0, 2.0):
    out = {}
    # natural lag distances (in units of the clip's median 1-step), over all clips of 41-45, middle region
    lags = {k: [] for k in (1, 2, 4, 8, 12)}
    import glob, os
    names = sorted(os.path.basename(p)[:-4] for p in glob.glob('/tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/thumbs/4*_clip_*.npz'))
    norm = {}
    for n in names:
        Z = prep(n, sig); s = float(np.median(steps(Z))); norm[n] = s
        for k in lags:
            lags[k] += [d(Z[i], Z[i + k]) / s for i in range(24, len(Z) - k - 24, 6)]
    out['natural_lag_median'] = {k: round(float(np.median(v)), 2) for k, v in lags.items()}
    out['natural_1step_p95'] = round(float(np.percentile(lags[1], 95)), 2)
    def pair(A, ia, B, jb):
        ZA, ZB = prep(A, sig), prep(B, sig)
        s = float(np.sqrt(norm[A] * norm[B]))
        return round(d(ZA[ia], ZB[jb]) / s, 2)
    # direct Lite->Lite chain seams as stored (A keep-1 vs B frame 1), ungraded
    direct = [('42_clip_01', 190, '42_clip_02'), ('44_clip_01', 140, '44_clip_03'), ('44_clip_06', 133, '44_clip_07'),
              ('45_clip_05', 191, '45_clip_06')]
    out['direct_chain'] = [(a, b, pair(a, k, b, 1)) for a, k, b in direct]
    # restart seams as stored: Omni return at keep-1 -> Lite restart frame 0
    restart = [('42_clip_03', 191, '42_clip_04'), ('43_clip_02', 191, '43_clip_03'), ('44_clip_05', 176, '44_clip_06')]
    out['restart_as_stored'] = [(a, b, pair(a, k, b, 0)) for a, k, b in restart]
    # loop seams Omni end -> Omni start at the trivial cut (A last frame, B frame 1)
    out['loop_oo_trivial'] = [(a, pair(a, -1, '41_clip_01', 1)) for a in OMNI_RET]
    # each clip vs the input image: start frame and (for returns) end frame
    inp = '45_input'
    def vs_input(n, idx):
        Z = prep(n, sig); I = z(lp(load(inp), sig)); return round(d(Z[idx], I[0]) / norm[n], 2)
    out['omni_end_vs_input'] = [(a, vs_input(a, -1)) for a in OMNI_RET]
    out['start_vs_input'] = [(b, vs_input(b, 0)) for b in OMNI_START + LITE_START[:4]]
    res[f'sigma{sig}'] = out
    print(sig, json.dumps(out), flush=True)
json.dump(res, open('/tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/calib.json', 'w'), indent=1)
