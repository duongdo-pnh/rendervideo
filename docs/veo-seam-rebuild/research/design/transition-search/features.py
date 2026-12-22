"""Per-clip features for transition search (read-only on clips).
Out: feat/<job>_<clip>.npz with
  lm   (N,K,2) pose+hand landmarks in pixels of the 360x640 frame (nan if missing)
  vis  (N,K)
  gray (N,160,90) uint8 gray thumbnails (full frame, INTER_AREA)
  spd  (N,) p90 DIS-FAST flow magnitude (px @180x320) between frame i-1 and i, inside person box
  flow (N,4,2) mean flow per region [face, lhand, rhand, torso] (frame i-1 -> i)
  lap  (N,) laplacian variance of face crop at 360x640
"""
import sys, os, numpy as np, cv2
import mediapipe as mp
cv2.setNumThreads(4)
POSE = [0, 2, 5, 7, 8, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24]
HAND = [0, 4, 8, 12, 20]  # wrist + 4 tips per hand

def run(path, out):
    cap = cv2.VideoCapture(path)
    lm, vis, gray, spd, flw, lap = [], [], [], [], [], []
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
    prev = None
    with mp.solutions.holistic.Holistic(model_complexity=1, refine_face_landmarks=False) as hol:
        while True:
            ok, f = cap.read()
            if not ok:
                break
            s = cv2.resize(f, (360, 640), interpolation=cv2.INTER_AREA)
            r = hol.process(cv2.cvtColor(s, cv2.COLOR_BGR2RGB))
            pts, vv = [], []
            for k in POSE:
                p = r.pose_landmarks.landmark[k] if r.pose_landmarks else None
                pts.append([p.x*360, p.y*640] if p else [np.nan]*2); vv.append(p.visibility if p else 0)
            for h in (r.left_hand_landmarks, r.right_hand_landmarks):
                for k in HAND:
                    p = h.landmark[k] if h else None
                    pts.append([p.x*360, p.y*640] if p else [np.nan]*2); vv.append(1.0 if p else 0)
            lm.append(pts); vis.append(vv)
            g = cv2.cvtColor(s, cv2.COLOR_BGR2GRAY)
            gray.append(cv2.resize(g, (90, 160), interpolation=cv2.INTER_AREA))
            P = np.array(pts)
            # face crop
            nose = P[0]; sw = np.linalg.norm(P[5]-P[6]) if np.isfinite(P[5:7]).all() else 80
            if np.isfinite(nose).all():
                r0 = int(max(8, .45*sw)); x, y = int(nose[0]), int(nose[1])
                c = g[max(0,y-r0):y+r0, max(0,x-r0):x+r0]
                lap.append(cv2.Laplacian(c, cv2.CV_64F).var() if c.size > 50 else np.nan)
            else:
                lap.append(np.nan)
            g2 = cv2.resize(g, (180, 320), interpolation=cv2.INTER_AREA)
            if prev is None:
                spd.append(np.nan); flw.append(np.full((4, 2), np.nan))
            else:
                F = dis.calc(prev, g2, None)
                Q = P / 2.0
                fin = Q[np.isfinite(Q).all(1)]
                if len(fin):
                    x0, y0 = np.clip(fin.min(0) - 15, 0, [179, 319]).astype(int)
                    x1, y1 = np.clip(fin.max(0) + 15, 0, [179, 319]).astype(int)
                    m = np.linalg.norm(F[y0:y1+1, x0:x1+1], axis=2)
                    spd.append(float(np.percentile(m, 90)))
                else:
                    spd.append(float(np.percentile(np.linalg.norm(F, axis=2), 90)))
                regs = []
                for idx in ([0, 1, 2], [9], [10], [5, 6, 17, 18]):
                    q = Q[idx]; q = q[np.isfinite(q).all(1)]
                    if len(q) == 0:
                        regs.append([np.nan]*2); continue
                    cx, cy = q.mean(0).astype(int); rr = 12
                    patch = F[max(0,cy-rr):cy+rr, max(0,cx-rr):cx+rr].reshape(-1, 2)
                    regs.append(np.median(patch, 0) if len(patch) else [np.nan]*2)
                flw.append(regs)
            prev = g2
    np.savez_compressed(out, lm=np.array(lm, np.float32), vis=np.array(vis, np.float32),
                        gray=np.array(gray, np.uint8), spd=np.array(spd, np.float32),
                        flow=np.array(flw, np.float32), lap=np.array(lap, np.float32))

if __name__ == "__main__":
    base = "/home/render-3090-tk/code/rendervideo/uploads/veo"
    outd = sys.argv[1]
    for item in sys.argv[2:]:
        job, clip = item.split("/")
        out = f"{outd}/{job}_{clip}.npz"
        if os.path.exists(out):
            continue
        run(f"{base}/{job}/clips/{clip}.mp4", out)
        print("done", item, flush=True)
