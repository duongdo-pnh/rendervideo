"""Where are natural rest points (velocity minima) inside each clip? DIS p98 flow speed, 5-frame mean, / clip median."""
import sys, json, glob, os
import cv2, numpy as np
W, H = 180, 320
dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
def speeds(path):
    cap = cv2.VideoCapture(path); prev = None; s = []
    while True:
        ok, f = cap.read()
        if not ok: break
        gr = cv2.cvtColor(cv2.resize(f, (W, H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        if prev is not None:
            fl = dis.calc(prev, gr, None); s.append(float(np.percentile(np.linalg.norm(fl, axis=2), 98)))
        prev = gr
    cap.release(); return np.array(s)
for path in sys.argv[1:]:
    s = speeds(path); med = np.median(s); v = np.convolve(s / med, np.ones(5) / 5, mode='same')
    n = len(v) + 1
    # rest episode: run of frames with v <= .4 ; record its minimum frame
    eps = []; k = 0
    while k < len(v):
        if v[k] <= .4:
            e = k
            while e + 1 < len(v) and v[e+1] <= .4: e += 1
            m = k + int(np.argmin(v[k:e+1])); eps.append((m + 1, e - k + 1, round(float(v[m]), 2))); k = e + 1
        else: k += 1
    # local minima of v (turning points) below .6 with rise on both sides
    tp = [i + 1 for i in range(3, len(v) - 3) if v[i] <= .6 and v[i] == v[i-3:i+4].min()]
    print(json.dumps({'clip': path.split('veo/')[1], 'n': n, 'rest_eps': eps,
                      'turning_pts': tp, 'tail_v_last12': round(float(v[-12:].mean()), 2)}))
    sys.stdout.flush()
