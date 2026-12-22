"""Feasibility: windowed pose/velocity transition distance on jobs 41-45 clips."""
import numpy as np, sys, json
from scipy.signal import savgol_filter
FEAT = "/tmp/claude-1000/s/281335608347/scratchpad/design/transition-search/feat"
W = np.array([1.5, .5, .5, .5, .5, 1, 1, 1.5, 1.5, 2, 2, .5, .5, .5, .5, .5, .5, .5, .5] + [.4]*10)

def load(name):
    z = np.load(f"{FEAT}/{name}.npz")
    lm = z["lm"].astype(np.float64)                      # (N,29,2) px @360x640
    vis = z["vis"]
    lm[:19][vis[:19] < .5] = np.nan if False else lm[:19][vis[:19] < .5]
    for k in range(19):                                   # low-visibility body points -> nan
        lm[vis[:, k] < .5, k] = np.nan
    sh = lm[:, 5:7]                                       # shoulders
    mid = np.nanmean(sh, 1); sw = np.linalg.norm(sh[:, 0] - sh[:, 1], axis=1)
    def fill(x):
        x = x.copy(); idx = np.arange(len(x)); ok = np.isfinite(x)
        x[~ok] = np.interp(idx[~ok], idx[ok], x[ok]); return x
    mid = np.stack([savgol_filter(fill(mid[:, d]), 15, 2) for d in (0, 1)], 1)
    sw = savgol_filter(fill(sw), 15, 2)
    P = (lm - mid[:, None]) / sw[:, None, None]           # shoulder-normalised pose
    # SG smoothing per coordinate where finite runs exist
    Ps = P.copy(); V = np.full_like(P, np.nan)
    for k in range(P.shape[1]):
        for d in (0, 1):
            x = P[:, k, d]; ok = np.isfinite(x)
            if ok.sum() < 9: continue
            xf = fill(x)
            Ps[:, k, d] = np.where(ok, savgol_filter(xf, 7, 2), np.nan)
            V[:, k, d] = np.where(ok, savgol_filter(xf, 7, 2, deriv=1), np.nan)
    spd = z["spd"].astype(np.float64); spd[0] = spd[1]
    return dict(P=Ps, V=V, spd=spd, lap=z["lap"], gray=z["gray"].astype(np.float32), n=len(P))

def wrms(X, Y):
    """weighted RMS landmark distance over broadcasting (...,29,2)"""
    d = np.linalg.norm(X - Y, axis=-1)                   # (...,29)
    ok = np.isfinite(d); w = W * ok
    return np.sqrt((np.where(ok, d, 0)**2 * w).sum(-1) / np.maximum(w.sum(-1), 1e-9))

def natural(c):
    """per-clip natural scales: median pose step, median |V|"""
    st = wrms(c["P"][1:], c["P"][:-1]); vv = wrms(c["V"], 0*c["V"])
    return np.nanpercentile(st, 75), np.nanmedian(vv), np.nanmedian(c["spd"])

def interp(X, t):
    t = np.clip(t, 0, len(X) - 1); i0 = np.floor(t).astype(int); i1 = np.minimum(i0 + 1, len(X) - 1)
    f = (t - i0)[(...,) + (None,) * (X.ndim - 1)]
    return X[i0] * (1 - f) + X[i1] * f
