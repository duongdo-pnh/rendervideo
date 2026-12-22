"""Decompose seam residual into low-pass (pose/shading) and high-pass (texture) parts, before/after ECC alignment.
Normalised by the clip's own per-frame step in the same band."""
import sys, json
sys.path.insert(0, '/home/render-3090-tk/code/rendervideo')
import cv2, numpy as np
from veo_source import continuation as C
ROOT = '/home/render-3090-tk/code/rendervideo/uploads/veo'
W, H = 180, 320
orig = C.read_image(f'{ROOT}/41/input.jpg')
def frames(path, idx):
    cap = cv2.VideoCapture(path); out = {}; k = 0
    while True:
        ok, f = cap.read()
        if not ok: break
        if k in idx or (-1 in idx): out[k] = f
        k += 1
    cap.release(); return out
def g(f): return cv2.cvtColor(cv2.resize(f, (W, H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
lo = lambda x: cv2.GaussianBlur(x, (0, 0), 3)
def bands(a, b):
    return float(np.abs(lo(a) - lo(b)).mean()), float(np.abs((a - lo(a)) - (b - lo(b))).mean())
def ecc(a, b):
    w = np.eye(2, 3, dtype=np.float32)
    try:
        _, w = cv2.findTransformECC(lo(b), lo(a), w, cv2.MOTION_AFFINE, (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 100, 1e-5), None, 1)
    except cv2.error: pass
    return cv2.warpAffine(a, w, (W, H), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
for spec in sys.argv[1:]:
    a, b = spec.split('>')
    ja, na, ia = a.split('/'); jb, nb, ib = b.split('/')
    FA = frames(f'{ROOT}/{ja}/clips/{na}.mp4', {-1}); FB = frames(f'{ROOT}/{jb}/clips/{nb}.mp4', {-1})
    ia = int(ia) if ia != 'L' else max(FA); ib = int(ib)
    gA, sA = C.color_transfer(FA[ia], orig); gB, sB = C.color_transfer(FB[ib], orig)
    A = g(C.apply_transfer(FA[ia], gA, sA)); B = g(C.apply_transfer(FB[ib], gB, sB))
    # per-frame steps of each clip in both bands (median over clip)
    def norms(F):
        ks = sorted(F); G = [g(F[k]) for k in ks]
        l = [bands(G[k], G[k+1]) for k in range(len(G)-1)]
        return np.median([x[0] for x in l]), np.median([x[1] for x in l])
    nAl, nAh = norms(FA); nBl, nBh = norms(FB)
    nl, nh = (nAl + nBl) / 2, (nAh + nBh) / 2
    l0, h0 = bands(A, B); Aw = ecc(A, B); l1, h1 = bands(Aw, B)
    print(json.dumps({'seam': spec, 'lowpass_steps': round(l0/nl, 2), 'highpass_steps': round(h0/nh, 2),
                      'lowpass_after_ecc': round(l1/nl, 2), 'highpass_after_ecc': round(h1/nh, 2),
                      'full_steps': round(float(np.abs(A-B).mean()) / float(np.median([np.abs(g(FA[k])-g(FA[k+1])).mean() for k in sorted(FA)[:-1]])), 2)}))
    sys.stdout.flush()
