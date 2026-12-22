"""Texture handover at a same-pose seam: B's motion, A's texture fading to B's over L frames.
Compares hard cut vs handover on real seams. usage: handover.py JOB A B [L]"""
import sys, json
sys.path.insert(0, '/home/render-3090-tk/code/rendervideo')
import cv2, numpy as np
from veo_source import continuation as C
ROOT = '/home/render-3090-tk/code/rendervideo/uploads/veo'
job, a_name, b_name = sys.argv[1:4]; L = int(sys.argv[4]) if len(sys.argv) > 4 else 8
clips = f'{ROOT}/{job}/clips'; original = f'{ROOT}/{job}/input.jpg'
WW, HH = 360, 640
def frames(path, upto=None):
    cap = cv2.VideoCapture(path); out = []
    while True:
        ok, f = cap.read()
        if not ok or (upto and len(out) >= upto): break
        out.append(f)
    cap.release(); return out
A = frames(f'{clips}/{a_name}.mp4'); B = frames(f'{clips}/{b_name}.mp4', 48)
end = cv2.imread(f'{clips}/{a_name}.end.png'); nxt = cv2.imread(f'{clips}/{a_name}.next.png')
a = int(np.argmin([np.abs(f.astype(np.float32) - end).mean() for f in A[-60:]])) + len(A) - 60
M = C.body_transform(A[a], original); gain, shift = C.color_transfer(A[a], C.read_image(original))
small = lambda f: cv2.resize(f, (WW, HH), interpolation=cv2.INTER_AREA)
Ap = [small(C.apply_transfer(C.apply_move(A[k], M), gain, shift)) for k in range(a - 16, a + 1)]
bg, bs = C.color_transfer(B[0], nxt)
Bp = [small(C.apply_transfer(f, bg, bs)) for f in B]
gray = lambda f: cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
def warp_to(src, dst):
    """warp src onto dst's geometry (backward flow dst->src)."""
    fl = dis.calc(gray(dst), gray(src), None)
    h, w = fl.shape[:2]; gx, gy = np.meshgrid(np.arange(w), np.arange(h))
    return cv2.remap(src, (gx + fl[..., 0]).astype(np.float32), (gy + fl[..., 1]).astype(np.float32),
                     cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
def smooth(t): return t * t * (3 - 2 * t)
def build(n, L):
    seq = list(Ap)
    for k in range(n + 1, n + 31):
        f = Bp[k]
        i = k - (n + 1)
        if L and i < L:
            w = smooth((i + 1) / (L + 1))
            f = cv2.addWeighted(warp_to(Ap[-1], Bp[k]), 1 - w, Bp[k], w, 0)
        seq.append(f)
    return seq
g180 = lambda f: cv2.cvtColor(cv2.resize(f, (180, 320), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
lo = lambda x: cv2.GaussianBlur(x, (0, 0), 3)
def metrics(seq):
    G = [g180(f) for f in seq]
    st = np.array([np.abs(G[k+1] - G[k]).mean() for k in range(len(G)-1)])
    hp = np.array([np.abs((G[k+1]-lo(G[k+1])) - (G[k]-lo(G[k]))).mean() for k in range(len(G)-1)])
    lp = np.array([np.abs(lo(G[k+1]) - lo(G[k])).mean() for k in range(len(G)-1)])
    ref = np.median(st[:12]); refh = np.median(hp[:12]); refl = np.median(lp[:12])
    s = 16  # index of step A_last -> first B frame
    sh = [cv2.Laplacian(gray(f), cv2.CV_64F).var() for f in seq]
    return {'seam_step': round(st[s] / ref, 2), 'max_step_seam..+12': round(float(st[s:s+13].max() / ref), 2),
            'hp_seam': round(hp[s] / refh, 2), 'hp_max..+12': round(float(hp[s:s+13].max() / refh), 2),
            'lp_seam': round(lp[s] / refl, 2), 'lp_max..+12': round(float(lp[s:s+13].max() / refl), 2),
            'sharp_min_ratio_in_window': round(float(min(sh[s+1:s+13]) / np.median(sh[:16])), 2),
            'sharp_B12_ratio': round(float(sh[s+13] / np.median(sh[:16])), 2),
            'steps_seam-2..+10': [round(float(x / ref), 2) for x in st[s-2:s+11]]}
out = {'seam': f'{job} {a_name}@{a} -> {b_name}', 'L': L}
for n in (0, 3):
    out[f'hard_n{n}'] = metrics(build(n, 0)); out[f'handover_n{n}'] = metrics(build(n, L))
print(json.dumps(out, default=float))
