"""M3: render candidate transitions at 360x640 and measure the rendered result (same metric for every variant).
usage: m3_render.py A i B j rho L [base_i]"""
import sys, numpy as np, cv2
sys.path.insert(0, "/home/render-3090-tk/code/rendervideo")
from veo_source.render import Interpolator
cv2.setNumThreads(4)
BASE = "/home/render-3090-tk/code/rendervideo/uploads/veo"
def clip(name):
    job, c = name.split("_", 1); cap = cv2.VideoCapture(f"{BASE}/{job}/clips/{c}.mp4"); out = []
    while True:
        ok, f = cap.read()
        if not ok: break
        out.append(cv2.resize(f, (360, 640), interpolation=cv2.INTER_AREA))
    return out
IP = Interpolator(360, 640)
def at(F, t):
    """fractional source position: linear flow 'nudge' between neighbours (as even_pace does)"""
    t = min(max(t, 0), len(F) - 1); i0 = int(np.floor(t)); f = t - i0
    if f < 1e-3 or i0 + 1 >= len(F): return F[i0]
    if f > .999: return F[i0 + 1]
    return IP.between(F[i0], F[i0 + 1], f)
def rate_after(rho, n=12):
    """B playback rate eases from rho back to 1 over n output frames"""
    return [rho + (1 - rho) * (0.5 - 0.5 * np.cos(np.pi * min(1, (q + 1) / n))) for q in range(64)]
def seq_cut(A, i, B, j, rho, pre=24, post=36):
    out = [A[x] for x in range(i - pre + 1, i + 1)]; t = j
    for q, r in zip(range(post), rate_after(rho)):
        t += r; out.append(at(B, t))
    return out, pre
def seq_bridge(A, i, B, j, nb, pre=24, post=36):
    """current method: still-to-still 'between' bridge of nb frames from A[i] to B[j], then B (rate 1)"""
    out = [A[x] for x in range(i - pre + 1, i + 1)]
    for q in range(nb):
        out.append(IP.between(A[i], B[j], (q + 1) / (nb + 1)))
    out += [B[j + q] for q in range(post)]
    return out, pre + nb // 2
def seq_xfade(A, i, B, j, rho, L, pre=24, post=36):
    """moving crossfade: pair (A[i+k], B[j+rho k]) for k in [-L/2, L/2), both advancing; motion-aligned blend"""
    h = L // 2; out = [A[x] for x in range(i - h - pre + 1, i - h + 1)]
    for k in range(-h, L - h):
        a = A[min(len(A) - 1, i + k)]; b = at(B, j + rho * k)
        al = (k + h + .5) / L; al = al * al * (3 - 2 * al)
        out.append(IP.between(a, b, al))
    t = j + rho * (L - h - 1)
    for q, r in zip(range(post), rate_after(rho)):
        t += r; out.append(at(B, t))
    return out, pre + h
DIS = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
def metrics(out, seam, nat_step, nat_spd):
    g = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (90, 160), interpolation=cv2.INTER_AREA).astype(np.float32) for f in out]
    st = np.array([np.abs(g[k] - g[k - 1]).mean() for k in range(1, len(g))])
    g2 = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (180, 320), interpolation=cv2.INTER_AREA) for f in out]
    fl = [DIS.calc(g2[k - 1], g2[k], None) for k in range(1, len(g2))]
    box = (slice(40, 300), slice(20, 160))
    spd = np.array([np.percentile(np.linalg.norm(f[box], axis=2), 90) for f in fl])
    vec = np.array([f[box].reshape(-1, 2).mean(0) for f in fl])
    # acceleration of the mean flow vector (jerk proxy), normalised by its natural median
    acc = np.linalg.norm(np.diff(vec, axis=0), axis=1)
    lo, hi = max(0, seam - 14), min(len(st), seam + 20)
    sm = np.convolve(spd, np.ones(5) / 5, "valid")
    lap = [cv2.Laplacian(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)[60:260, 100:260], cv2.CV_64F).var() for f in out]
    nat_acc = np.median(acc[:max(6, seam - 16)])
    return dict(jump=float(st[lo:hi].max() / nat_step), jump_at=int(st[lo:hi].argmax() + lo - seam),
                slow=float(sm[max(0, lo - 2):hi - 2].min() / nat_spd), burst=float(sm[max(0, lo - 2):hi - 2].max() / nat_spd),
                acc=float(acc[lo:hi - 1].max() / max(nat_acc, 1e-6)),
                sharp=float(min(lap[seam:seam + 16]) / np.median(lap[max(0, seam - 16):seam])))
if __name__ == "__main__":
    A_, i, B_, j, rho, L = sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4]), float(sys.argv[5]), int(sys.argv[6])
    bi = int(sys.argv[7]) if len(sys.argv) > 7 else None
    A, B = clip(A_), clip(B_)
    def nat(F):
        g = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (90, 160), interpolation=cv2.INTER_AREA).astype(np.float32) for f in F]
        g2 = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (180, 320), interpolation=cv2.INTER_AREA) for f in F[24:168:2]]
        s = np.median([np.abs(g[k] - g[k - 1]).mean() for k in range(1, len(g))])
        v = np.median([np.percentile(np.linalg.norm(DIS.calc(g2[k - 1], g2[k], None)[40:300, 20:160], axis=2), 90) for k in range(1, len(g2))]) / 2
        return s, v
    (sa, va), (sb, vb) = nat(A), nat(B); ns, nv = (sa + sb) / 2, (va + vb) / 2
    res = {}
    if bi is not None:
        res["current: A[%d] +12 between -> B[0]" % bi] = metrics(*seq_bridge(A, bi, B, 0, 12), ns, nv)
        res["straight cut A[%d] -> B[1]" % bi] = metrics(*seq_cut(A, bi, B, 0, 1.0), ns, nv)
    res[f"searched cut A[{i}] -> B[{j}] rho {rho}"] = metrics(*seq_cut(A, i, B, j, rho), ns, nv)
    res[f"searched + moving xfade L={L}"] = metrics(*seq_xfade(A, i, B, j, rho, L), ns, nv)
    for k, v in res.items():
        print(f"  {k:42s} " + " ".join(f"{a}={b:.2f}" if isinstance(b, float) else f"{a}={b}" for a, b in v.items()))
