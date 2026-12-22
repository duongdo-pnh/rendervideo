"""Overlap-window feasibility: A continues past its anchor; B starts from prepare_next(A[anchor]).
usage: overlap.py JOB A_CLIP B_CLIP [B_CLIP2 ...]"""
import sys, json
sys.path.insert(0, '/home/render-3090-tk/code/rendervideo')
import cv2, numpy as np
from veo_source import continuation as C

ROOT = '/home/render-3090-tk/code/rendervideo/uploads/veo'
job, a_name, b_names = sys.argv[1], sys.argv[2], sys.argv[3:]
clips = f'{ROOT}/{job}/clips'
original = f'{ROOT}/{job}/input.jpg'
W, H = 180, 320

def read_all(path, size=(360, 640)):
    cap = cv2.VideoCapture(path); out = []
    while True:
        ok, f = cap.read()
        if not ok: break
        out.append(f)
    cap.release()
    return out

def g(f):
    return cv2.cvtColor(cv2.resize(f, (W, H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
def pose(gr):
    return cv2.GaussianBlur(gr, (0, 0), 3)
def step(x, y): return float(np.abs(x - y).mean())
def sharp(f):
    s = cv2.cvtColor(cv2.resize(f, (360, 640), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    return float(cv2.Laplacian(s, cv2.CV_64F).var())

A = read_all(f'{clips}/{a_name}.mp4')
end = cv2.imread(f'{clips}/{a_name}.end.png')
nxt = cv2.imread(f'{clips}/{a_name}.next.png')
ge = g(end)
d = [step(g(f), ge) for f in A]
anchor = int(np.argmin(d))
res = {'job': job, 'A': a_name, 'nA': len(A), 'anchor': anchor, 'anchor_match': round(d[anchor], 3),
       'overlap_frames': len(A) - 1 - anchor}
# transform A frames exactly as prepare_next did on the anchor (constant from the anchor on)
M = C.body_transform(A[anchor], original)
gain, shift = C.color_transfer(A[anchor], C.read_image(original))
prep = lambda f: C.apply_transfer(C.apply_move(f, M), gain, shift)
res['recon_vs_next'] = round(step(g(prep(C.clean_watermark(A[anchor].copy()))), g(nxt)), 3)
Ag = [g(f) for f in A]
normA = float(np.median([step(Ag[k], Ag[k+1]) for k in range(len(A)-1)]))
lo = max(0, anchor - 24)
Ap = {k: prep(A[k]) for k in range(lo, len(A))}
Apg = {k: g(f) for k, f in Ap.items()}
App = {k: pose(v) for k, v in Apg.items()}
normA_pose = float(np.median([step(pose(Ag[k]), pose(Ag[k+1])) for k in range(len(A)-1)]))
res['normA'] = round(normA, 3); res['normA_pose'] = round(normA_pose, 3)
tailA = [step(Ag[k], Ag[k+1]) / normA for k in range(anchor - 12, anchor)]
res['A_speed_before_anchor'] = round(float(np.mean(tailA)), 2)
res['A_speed_after_anchor'] = round(float(np.mean([step(Ag[k], Ag[k+1]) / normA
                                                   for k in range(anchor, min(len(A)-1, anchor+24))] or [0])), 2)
res['B'] = []
for bn in b_names:
    B = read_all(f'{clips}/{bn}.mp4')[:96]
    bg_, bs_ = C.color_transfer(B[0], nxt)
    Bp = [C.apply_transfer(f, bg_, bs_) for f in B]
    Bg = [g(f) for f in Bp]; Bpp = [pose(x) for x in Bg]
    Ball = [g(f) for f in read_all(f'{clips}/{bn}.mp4')]
    normB = float(np.median([step(Ball[k], Ball[k+1]) for k in range(len(Ball)-1)]))
    r = {'B': bn, 'normB': round(normB, 3)}
    r['B_head_speed'] = [round(step(Bg[k], Bg[k+1]) / normB, 2) for k in range(16)]
    # today's direct seam: A'[anchor] -> B[1]
    r['seam_today_full'] = round(step(Apg[anchor], Bg[1]) / normA, 2)
    r['seam_today_pose'] = round(step(App[anchor], Bpp[1]) / normA_pose, 2)
    r['texture_floor_B0'] = round(step(Apg[anchor], Bg[0]) / normA, 2)
    I = list(range(anchor, len(A))); J = list(range(len(B)))
    Dp = np.array([[step(App[i], Bpp[j]) for j in J] for i in I]) / normA_pose
    Df = np.array([[step(Apg[i], Bg[j]) for j in J] for i in I]) / normA
    # tracking: for B frame j, closest A frame after anchor
    r['track'] = {j: (int(I[int(np.argmin(Dp[:, j]))] - anchor), round(float(Dp[:, j].min()), 2),
                      round(float(Df[int(np.argmin(Dp[:, j])), j]), 2))
                  for j in (0, 2, 4, 6, 8, 10, 12, 16, 20, 24, 32, 40, 48) if j < len(J)}
    # same-time divergence: A'[anchor+t] vs B[t]
    r['same_t_pose'] = {t: round(float(Dp[t, t]), 2) for t in (0, 4, 8, 12, 16, 24, 32, 48) if t < len(I) and t < len(J)}
    # best windowed transition (Schodl-style, dynamics-preserving): window k=-3..3, i>=anchor+3, j>=3
    best = None; K = 3
    for ii in range(K, len(I) - K):
        for jj in range(K, len(J) - K):
            c = float(np.mean([Dp[ii+k, jj+k] for k in range(-K, K+1)]))
            if best is None or c < best[0]: best = (c, ii, jj)
    if best:
        c, ii, jj = best
        r['best'] = {'i_after_anchor': ii, 'j': jj, 'win_pose_cost': round(c, 2),
                     'point_pose': round(float(Dp[ii, jj]), 2), 'point_full': round(float(Df[ii, jj]), 2),
                     'hardcut_full': round(float(Df[ii, jj+1]), 2) if jj+1 < len(J) else None}
        # constrained: j >= 8 (past B's slow start)
        best8 = min(((float(np.mean([Dp[i2+k, j2+k] for k in range(-K, K+1)])), i2, j2)
                     for i2 in range(K, len(I)-K) for j2 in range(8, len(J)-K)), default=None)
        if best8:
            r['best_j8'] = {'i_after_anchor': best8[1], 'j': best8[2], 'win_pose_cost': round(best8[0], 2),
                            'point_full': round(float(Df[best8[1], best8[2]]), 2)}
    np.save(f'/tmp/claude-1000/s/281335608347/scratchpad/design/generation-overlap/Dp_{job}_{a_name}_{bn}.npy', Dp)
    np.save(f'/tmp/claude-1000/s/281335608347/scratchpad/design/generation-overlap/Df_{job}_{a_name}_{bn}.npy', Df)
    res['B'].append(r)
print(json.dumps(res, indent=1))
