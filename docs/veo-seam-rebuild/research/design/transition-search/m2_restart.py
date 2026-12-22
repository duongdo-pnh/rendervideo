"""M2: restart / loop seams (B starts at the original image). Joint search over A exit i, B entry j, B rate rho."""
import numpy as np, sys, json
sys.path.insert(0, "/tmp/claude-1000/s/281335608347/scratchpad/design/transition-search")
from tsearch import *
RET = ["42_clip_03", "43_clip_02", "43_clip_05", "44_clip_04", "44_clip_05"]          # Omni, end ~ original
CHAIN = ["42_clip_02", "44_clip_03", "45_clip_02", "45_clip_06", "41_clip_04"]         # chain clips (no return)
STARTS = ["41_clip_01", "42_clip_01", "42_clip_04", "42_clip_05", "43_clip_01", "43_clip_03", "43_clip_04",
          "44_clip_01", "44_clip_06", "45_clip_01", "45_clip_03", "45_clip_04", "45_clip_05"]
OMNI = {"41_clip_01", "41_clip_02", "41_clip_03", "41_clip_04"} | set(RET)
KW = np.arange(-4, 5); HANN = np.hanning(len(KW) + 2)[1:-1]
RHOS = [1.0, 1.25, 1.5, 2.0]
C = {}
def get(n):
    if n not in C: C[n] = load(n)
    return C[n]
def search(A, B, imin=96, jmax=48):
    ca, cb = get(A), get(B)
    sA, _, sSA = natural(ca); sB, _, sSB = natural(cb); s = (sA + sB) / 2
    NA = ca["n"]; I = np.arange(imin, NA); J = np.arange(0, jmax + 1)
    best = None; table = {}
    for rho in RHOS:
        num = np.zeros((len(I), len(J))); den = np.zeros_like(num); vel = None
        for kk, k in enumerate(KW):
            ia = I + k; okA = ia <= NA - 1
            tb = J * 1.0 + rho * k; okB = tb >= 0
            Pa = ca["P"][np.clip(ia, 0, NA - 1)]; Pb = interp(cb["P"], tb)
            d = wrms(Pa[:, None], Pb[None]) / s
            m = okA[:, None] & okB[None] & np.isfinite(d)
            num += np.where(m, d, 0) * HANN[kk]; den += m * HANN[kk]
        Cw = np.where(den >= 2.5, num / np.maximum(den, 1e-9), np.inf)
        dv = wrms(ca["V"][I][:, None], rho * cb["V"][J][None]) / s
        d0 = wrms(ca["P"][I][:, None], cb["P"][J][None]) / s
        # look-ahead into B: lowest 5-frame mean speed (flow, x its median) over the next 12 output frames, times rho
        la = np.array([rho * np.convolve(cb["spd"][j:j + int(12 * rho) + 5], np.ones(5) / 5, "valid").min()
                       / sSB for j in J])
        stallpen = np.maximum(0, .45 - la) * 6
        # time warp penalty: entering B faster than 1x costs a little, and penalise skipping B (j)
        total = Cw + .5 * dv + stallpen[None] + .15 * (rho - 1) + .01 * J[None]
        table[rho] = (total, Cw, dv, d0, la)
        k = np.unravel_index(np.argmin(total), total.shape)
        if best is None or total[k] < best[0]:
            best = (total[k], rho, I[k[0]], J[k[1]], Cw[k], dv[k], d0[k], la[k[1]])
    # baseline: current return_cut-like choice = A frame (last 72) closest to B[0], B from 0, rho 1
    tot1, Cw1, dv1, d01, la1 = table[1.0]
    lo = max(0, NA - 72 - imin)
    ib = lo + int(np.nanargmin(d01[lo:, 0]))
    base = (I[ib], d01[ib, 0], Cw1[ib, 0], dv1[ib, 0], la1[0])
    # constrained: best with j=0 (A's exit free, B from its first frame)
    k0 = int(np.argmin(tot1[:, 0]))
    return dict(s=s, best=best, base=base, j0=(I[k0], d01[k0, 0], Cw1[k0, 0], dv1[k0, 0]))
rows = []
for group, As in (("RETURN(Omni)->start", RET), ("CHAIN->start", CHAIN)):
    print(f"\n######## {group}")
    print("A          B          | base: i  d@cut  Cwin  dV  B-la | j=0 free i: i d Cw | BEST: rho  i   j   d@cut Cwin dV  B-la")
    for A in As:
        for B in STARTS:
            if A[:2] == B[:2] and int(A[-2:]) + 1 == int(B[-2:]) and False: pass
            r = search(A, B); b = r["base"]; x = r["best"]; z = r["j0"]
            pair = ("O" if A in OMNI else "L") + ">" + ("O" if B in OMNI else "L")
            print(f"{A} {B} {pair} | {b[0]:3d} {b[1]:5.2f} {b[2]:5.2f} {b[3]:4.2f} {b[4]:4.2f} | {z[0]:3d} {z[1]:5.2f} {z[2]:5.2f} |"
                  f" {x[1]:.2f} {x[2]:3d} {x[3]:3d} {x[6]:5.2f} {x[4]:5.2f} {x[5]:4.2f} {x[7]:4.2f}")
            rows.append(dict(group=group, A=A, B=B, pair=pair, base=[float(v) for v in b], best=[float(v) for v in x],
                             j0=[float(v) for v in z]))
json.dump(rows, open("/tmp/claude-1000/s/281335608347/scratchpad/design/transition-search/m2.json", "w"), indent=1)
