"""Hub (loop) seams: A ends at the original (Omni return), B starts from the original. Both cuts free.
Joint search over (i in A's last 72 frames, j in B's first 36)."""
import sys, json
sys.path.insert(0, '/home/render-3090-tk/code/rendervideo')
import cv2, numpy as np
from veo_source import continuation as C
ROOT = '/home/render-3090-tk/code/rendervideo/uploads/veo'
W, H = 180, 320
orig = C.read_image(f'{ROOT}/41/input.jpg')
def frames(path):
    cap = cv2.VideoCapture(path); out = []
    while True:
        ok, f = cap.read()
        if not ok: break
        out.append(f)
    cap.release(); return out
def g(f): return cv2.cvtColor(cv2.resize(f, (W, H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
def step(a, b): return float(np.abs(a - b).mean())
def sharp(f):
    s = cv2.cvtColor(cv2.resize(f, (360, 640), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    return float(cv2.Laplacian(s, cv2.CV_64F).var())
cache = {}
def load(spec, tail):
    if spec in cache: return cache[spec]
    job, name = spec.split('/')
    F = frames(f'{ROOT}/{job}/clips/{name}.mp4')
    allg = [g(f) for f in F]
    norm = float(np.median([step(allg[k], allg[k+1]) for k in range(len(F)-1)]))
    ref = F[-1] if tail else F[0]
    gain, shift = C.color_transfer(ref, orig)
    sel = range(len(F)-72, len(F)) if tail else range(0, 40)
    G = {k: g(C.apply_transfer(F[k], gain, shift)) for k in sel}
    sp = {k: step(allg[k-1], allg[k]) / norm for k in sel if k > 0}
    drift = {k: C.drift(F[k], orig) for k in sel if k % 2 == 0}
    sh = sharp(F[-1] if tail else F[3])
    cache[spec] = (len(F), G, sp, norm, drift, sh)
    return cache[spec]
for pair in sys.argv[1:]:
    a, b = pair.split('>')
    nA, GA, sA, normA, drA, shA = load(a, True)
    nB, GB, sB, normB, drB, shB = load(b, False)
    norm = (normA + normB) / 2
    I = sorted(GA); J = sorted(GB)
    D = np.array([[step(GA[i], GB[j]) / norm for j in J] for i in I])
    va = lambda i: np.mean([sA[k] for k in range(i-2, i+1)])
    vb = lambda j: np.mean([sB[k] for k in range(j+1, j+4)])
    # default today: cut A at its last frame, B from frame 1
    r = {'pair': pair, 'normA': round(normA, 2), 'normB': round(normB, 2),
         'sharp_ratio_B/A': round(shB / shA, 2),
         'A_drift_last': round(drA[max(drA)], 3), 'B_drift0': round(drB[0], 3),
         'A_tail_speed_last12': round(float(np.mean([sA[k] for k in range(nA-12, nA)])), 2),
         'B_head_speed_0_12': round(float(np.mean([sB[k] for k in range(1, 13)])), 2),
         'cut_last_to_B1': round(float(D[-1, 1]), 2)}
    # best joint cut: residual <= 2.0 normal steps, maximise the slower side speed (shortest dwell)
    best = []
    for ii, i in enumerate(I[3:], 3):
        for jj, j in enumerate(J[:-4]):
            if jj < 1: continue
            d = D[ii, jj]
            s = min(va(i), vb(j))
            best.append((d, s, i - nA + 1, j))
    ok = [x for x in best if x[0] <= 2.0]
    r['n_pairs_resid<=2'] = len(ok)
    if ok:
        bb = max(ok, key=lambda x: (x[1] - 0.2 * x[0]))
        r['best_moving'] = {'A_frames_before_end': -bb[2], 'B_j': bb[3], 'resid': round(bb[0], 2), 'min_side_speed': round(bb[1], 2)}
    r['min_resid'] = round(float(D.min()), 2)
    # dwell of today's cut: frames < .35 within last 12 of A + first 12 of B
    r['dwell_today'] = sum(sA[k] < .35 for k in range(nA-12, nA)) + sum(sB[k] < .35 for k in range(1, 13))
    print(json.dumps(r)); sys.stdout.flush()
