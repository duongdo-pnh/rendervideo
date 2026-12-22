"""Natural turning points inside clips: direction cosine across them and valley width; vs random frames."""
import sys, json
import cv2, numpy as np
W, H = 180, 320
dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
def fcos(f1, f2, thr=0.4):
    m = np.maximum(np.linalg.norm(f1, axis=2), np.linalg.norm(f2, axis=2)) > thr
    if m.sum() < 50: return None
    a, b = f1[m], f2[m]; return float((a*b).sum() / np.sqrt((a*a).sum()*(b*b).sum() + 1e-9))
res = {'tp_cos': [], 'rand_cos': [], 'tp_width': [], 'tp_v': []}
for path in sys.argv[1:]:
    cap = cv2.VideoCapture(path); G = []
    while True:
        ok, f = cap.read()
        if not ok: break
        G.append(cv2.cvtColor(cv2.resize(f, (W, H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY))
    cap.release()
    s = np.array([np.percentile(np.linalg.norm(dis.calc(G[k], G[k+1], None), axis=2), 98) for k in range(len(G)-1)])
    v = np.convolve(s / np.median(s), np.ones(5)/5, mode='same')
    tps = [i for i in range(12, len(v)-12) if v[i] <= .6 and v[i] == v[i-3:i+4].min()]
    for i in tps:
        t = i + 1
        c = fcos(dis.calc(G[t-4], G[t], None), dis.calc(G[t], G[t+4], None), thr=0.2)
        if c is not None: res['tp_cos'].append(round(c, 2))
        l = i
        while l > 0 and v[l-1] < .7: l -= 1
        r = i
        while r < len(v)-1 and v[r+1] < .7: r += 1
        res['tp_width'].append(r - l + 1); res['tp_v'].append(round(float(v[i]), 2))
    for t in range(20, len(G)-6, 16):
        c = fcos(dis.calc(G[t-4], G[t], None), dis.calc(G[t], G[t+4], None), thr=0.2)
        if c is not None: res['rand_cos'].append(round(c, 2))
q = lambda x: [round(float(np.percentile(x, p)), 2) for p in (10, 25, 50, 75, 90)]
print(json.dumps({'n_tp': len(res['tp_cos']), 'tp_cos_q10_25_50_75_90': q(res['tp_cos']),
                  'frac_tp_cos<0': round(float(np.mean(np.array(res['tp_cos']) < 0)), 2),
                  'rand_cos_q': q(res['rand_cos']), 'frac_rand_cos<0': round(float(np.mean(np.array(res['rand_cos']) < 0)), 2),
                  'tp_width_q': q(res['tp_width']), 'tp_v_q': q(res['tp_v'])}))
