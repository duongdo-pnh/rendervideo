"""M1: direct seams where A has frames past the anchor. Does A's own continuation agree with B (time-warped)?"""
import numpy as np, sys, os
sys.path.insert(0, "/tmp/claude-1000/s/281335608347/scratchpad/design/transition-search")
from tsearch import *
pairs = [p for p in [("44_clip_01", 140, "44_clip_02"), ("44_clip_01", 140, "44_clip_03"), ("44_clip_06", 133, "44_clip_07"),
         ("43_clip_01", 179, "43_clip_02"), ("45_clip_05", 180, "45_clip_06"), ("42_clip_05", 176, None)] if os.path.exists(f"{FEAT}/{p[0]}.npz") and (p[2] is None or os.path.exists(f"{FEAT}/{p[2]}.npz"))]
def path_dp(M, maxstep=3):
    K, G = M.shape; INF = 1e18
    cost = np.full((K, G), INF); back = np.zeros((K, G), int)
    cost[0, :4] = M[0, :4] + np.arange(4) * .5
    for k in range(1, K):
        for g in range(G):
            best, bb = INF, 0
            for s in range(0, maxstep + 1):
                if g - s < 0: break
                c = cost[k-1, g-s] + (.3 * abs(s - 1))
                if c < best: best, bb = c, g - s
            cost[k, g] = best + M[k, g]; back[k, g] = bb
    g = int(np.argmin(cost[-1])); path = [g]
    for k in range(K - 1, 0, -1):
        g = back[k, g]; path.append(g)
    return path[::-1]
for A, a, B in pairs:
    ca = load(A); sP, sV, sS = natural(ca)
    K = min(40, ca["n"] - 1 - a)
    print(f"\n== {A} anchor {a} -> {B}  overlap {ca['n']-1-a} frames; sigmaP {sP:.4f} (shoulder widths/frame)")
    # self reference: A vs A shifted by d
    for d in (1, 2, 4):
        r = wrms(ca["P"][a:a+K-d], ca["P"][a+d:a+K]) / sP
        print(f"   self shift {d}: median {np.nanmedian(r):.2f}")
    # speed profile of A after anchor (flow, relative to clip median)
    print("   A speed after anchor (x median):", np.round(ca["spd"][a:a+K:2] / sS, 2))
    if B is None: continue
    cb = load(B); sPb, _, sSb = natural(cb)
    M = wrms(ca["P"][a:a+K, None], cb["P"][None, :72]) / sP
    print(f"   B0 vs A[anchor]: {M[0,0]:.2f} sigma;  B speed first 24 (x its median):", np.round(cb["spd"][1:25:2] / sSb, 2))
    diag = np.array([M[k, k] for k in range(K)])
    print("   rho=1 diagonal residual k=0..:", np.round(diag[:24:2], 1))
    p = path_dp(M)
    res = np.array([M[k, p[k]] for k in range(K)])
    print("   DTW path B idx       :", p[:24:2])
    print("   DTW residual (sigma)  :", np.round(res[:24:2], 1))
    ok = np.where(res > 3)[0]
    print(f"   frames with residual<=3 from start: {ok[0] if len(ok) else K}   min over k in 6..K of residual {res[6:].min():.2f}")
    # velocity agreement along path
    VA = ca["V"][a:a+K]; VB = np.array([cb["V"][g] for g in p])
    dv = wrms(VA, VB) / sP
    print("   vel diff along path (sigma/frame):", np.round(dv[:24:2], 1))
