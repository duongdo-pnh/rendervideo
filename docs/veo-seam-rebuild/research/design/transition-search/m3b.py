"""M3b: moving crossfade with (1) flow alignment to the midpoint on blurred gray, (2) two-band blend with
high-band energy compensation (keeps sharpness), vs plain 'between' xfade. usage like m3_render.py"""
import sys; sys.path.insert(0, "/tmp/claude-1000/s/281335608347/scratchpad/design/transition-search")
from m3_render import *
D2 = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
GRID = np.stack(np.meshgrid(np.arange(360, dtype=np.float32), np.arange(640, dtype=np.float32)), 2)
def blur_gray(f): return cv2.GaussianBlur(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (0, 0), 1.5)
def blend2(a, b, al):
    fab = cv2.GaussianBlur(D2.calc(blur_gray(a), blur_gray(b), None), (0, 0), 4)   # a->b
    fba = cv2.GaussianBlur(D2.calc(blur_gray(b), blur_gray(a), None), (0, 0), 4)
    wa = cv2.remap(a, GRID - al * fba * 1.0 * 0 + al * (-fba) * 0 + (-al) * fab * 0 + al * fba, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    wb = cv2.remap(b, GRID + (1 - al) * fab, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    wa, wb = wa.astype(np.float32), wb.astype(np.float32)
    la, lb = cv2.GaussianBlur(wa, (0, 0), 3), cv2.GaussianBlur(wb, (0, 0), 3)
    ha, hb = wa - la, wb - lb
    low = (1 - al) * la + al * lb; high = (1 - al) * ha + al * hb
    ea = cv2.GaussianBlur((ha ** 2).mean(2), (0, 0), 8); eb = cv2.GaussianBlur((hb ** 2).mean(2), (0, 0), 8)
    eh = cv2.GaussianBlur((high ** 2).mean(2), (0, 0), 8)
    g = np.clip(np.sqrt(((1 - al) * ea + al * eb) / np.maximum(eh, 1e-3)), 1, 1.6)[..., None]
    return np.clip(low + g * high, 0, 255).astype(np.uint8)
def seq_xfade2(A, i, B, j, rho, L, pre=24, post=36):
    h = L // 2; out = [A[x] for x in range(i - h - pre + 1, i - h + 1)]
    for k in range(-h, L - h):
        a = A[min(len(A) - 1, i + k)]; b = at(B, j + rho * k)
        al = (k + h + .5) / L; al = al * al * (3 - 2 * al)
        out.append(blend2(a, b, al))
    t = j + rho * (L - h - 1)
    for q, r in zip(range(post), rate_after(rho)):
        t += r; out.append(at(B, t))
    return out, pre + h
if __name__ == "__main__":
    A_, i, B_, j, rho, L = sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4]), float(sys.argv[5]), int(sys.argv[6])
    A, B = clip(A_), clip(B_)
    def nat(F):
        g = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (90, 160), interpolation=cv2.INTER_AREA).astype(np.float32) for f in F]
        g2 = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (180, 320), interpolation=cv2.INTER_AREA) for f in F[24:168:2]]
        s = np.median([np.abs(g[k] - g[k - 1]).mean() for k in range(1, len(g))])
        v = np.median([np.percentile(np.linalg.norm(DIS.calc(g2[k - 1], g2[k], None)[40:300, 20:160], axis=2), 90) for k in range(1, len(g2))]) / 2
        return s, v
    (sa, va), (sb, vb) = nat(A), nat(B); ns, nv = (sa + sb) / 2, (va + vb) / 2
    for LL in sorted({L, 12, 16}):
        m = metrics(*seq_xfade2(A, i, B, j, rho, LL), ns, nv)
        print(f"  two-band aligned xfade L={LL:2d}  " + " ".join(f"{a}={b:.2f}" if isinstance(b, float) else f"{a}={b}" for a, b in m.items()))
    if len(sys.argv) > 7:
        out, s = seq_xfade2(A, i, B, j, rho, L)
        import os; os.makedirs("strips", exist_ok=True)
        sel = [out[s + d] for d in range(-6, 10, 2)]
        cv2.imwrite(f"strips/{A_}_{B_}.jpg", np.hstack([cv2.resize(f, (180, 320)) for f in sel]))
