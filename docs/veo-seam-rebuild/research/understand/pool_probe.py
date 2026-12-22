import sys, json, sqlite3
sys.dont_write_bytecode = True
sys.path.insert(0, "/home/render-3090-tk/code/rendervideo")
import numpy as np, cv2
from veo_source import pool
DB = "/tmp/claude-1000/s/281335608347/scratchpad/pool_slice.db"
jid = int(sys.argv[1])
root = f"/home/render-3090-tk/code/rendervideo/uploads/veo/{jid}/clips/"
cl = json.loads(sqlite3.connect(DB).execute("select clips from veo_jobs where id=?", (jid,)).fetchone()[0])
use = [c for c in cl if c.get("use", True)]
clips = []
for c in use:
    cap = cv2.VideoCapture(root + c["file"]); n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)); cap.release()
    clips.append((root + c["file"], 0, n))
feats, index = pool.features(clips)
dist = pool.distances(feats)
jumps, step = pool.transitions(index, dist)
cid = np.array([c for c, _ in index]); fr = np.array([f for _, f in index])
row = {(c, f): k for k, (c, f) in enumerate(index)}
print(f"job {jid}: frames {len(index)} median step {step:.3f} jump_points {len(jumps)}")
def wcost(i, j):  # pool-style: play row i then row j (j aligned with i+1)
    a = i + 1 if (i + 1 < len(index) and cid[i + 1] == cid[i]) else None
    tot = cnt = 0
    for k in range(-2, 2):
        ak, jk = (a + k if a is not None else None), j + k
        if ak is None or ak < 0 or ak >= len(index) or cid[ak] != cid[i]: continue
        if jk < 0 or jk >= len(index) or cid[jk] != cid[j]: continue
        tot += dist[ak, jk]; cnt += 1
    return tot / cnt / step if cnt >= 3 else np.inf
for k in range(len(use) - 1):
    A, B = k, k + 1
    keep = use[A]["qa"]["keep_frames"]; nA = clips[A][2]
    i = row[(A, keep - 1)]; j1 = row[(B, 1)]; j0 = row[(B, 0)]
    one = dist[i, j1] / step; anchor = dist[i, j0] / step
    best = (np.inf, None, None)
    for fa in range(max(0, nA - 72), nA - 1):
        for fb in range(1, 48):
            c = wcost(row[(A, fa)], row[(B, fb)])
            if c < best[0]: best = (c, fa, fb)
    # cross-clip transitions that pool itself kept (cost<=JUMP_MAX) from A into B
    kept = [(cst, index[jj][1]) for ii in range(len(index)) if cid[ii] == A for cst, jj in jumps.get(ii, []) if cid[jj] == B]
    print(f" seam {use[A]['file']}@{keep}/{nA} -> {use[B]['file']}: 1-frame {one:.2f}x, A[keep-1]vsB[0] {anchor:.2f}x, "
          f"window(actual) {wcost(i, j1):.2f}x | best window in A last3s x B first2s: {best[0]:.2f}x at A{best[1]}->B{best[2]} "
          f"| pool kept {len(kept)} jumps A->B, min {min(kept)[0] if kept else None}")
# global cross-clip structure: for each frame, best cost into ANY other clip
other = []
for ii in range(len(index)):
    c = [cst for cst, jj in jumps.get(ii, []) if cid[jj] != cid[ii]]
    if c: other.append((fr[ii], min(c)))
o = np.array(other) if other else np.zeros((0, 2))
for lo, hi in ((0, 24), (24, 96), (96, 192)):
    m = o[(o[:, 0] >= lo) & (o[:, 0] < hi)][:, 1] if len(o) else []
    print(f" frames {lo}-{hi}: rows with any cross-clip jump<=12: {len(m)}; <=1.5: {int((np.array(m) <= 1.5).sum()) if len(m) else 0}; median {np.median(m) if len(m) else None}")
