"""Motion-direction continuity across direct seams: A's flow into the anchor vs B's flow out of its start.
Also B-head defect stats. Output JSON lines."""
import sys, json
import cv2, numpy as np
ROOT = '/home/render-3090-tk/code/rendervideo/uploads/veo'
W, H = 180, 320
dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)

def grey(path, idx=None):
    cap = cv2.VideoCapture(path); out = []
    while True:
        ok, f = cap.read()
        if not ok: break
        out.append(cv2.cvtColor(cv2.resize(f, (W, H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY))
    cap.release(); return out

def flow(a, b): return dis.calc(a, b, None)
def fcos(f1, f2, thr=0.4):
    m1 = np.linalg.norm(f1, axis=2); m2 = np.linalg.norm(f2, axis=2)
    mask = np.maximum(m1, m2) > thr
    if mask.sum() < 50: return None
    a, b = f1[mask], f2[mask]
    return float((a * b).sum() / np.sqrt((a * a).sum() * (b * b).sum() + 1e-9))
def mag(f): return float(np.percentile(np.linalg.norm(f, axis=2), 98))

def anchor_of(A, end_png):
    e = cv2.cvtColor(cv2.resize(cv2.imread(end_png), (W, H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
    d = [np.abs(f.astype(np.float32) - e).mean() for f in A]
    return int(np.argmin(d)), float(min(d))

def head_stats(B, med):
    sp = [mag(flow(B[k], B[k+1])) / med for k in range(20)]
    rev = []
    for k in range(4, 17, 2):
        c = fcos(flow(B[k-4], B[k]), flow(B[k], B[k+4]))
        rev.append(None if c is None else round(c, 2))
    move = next((k for k in range(20) if np.mean(sp[k:k+3]) >= .7), 20)
    return {'speed': [round(x, 2) for x in sp[:16]], 'frames_to_0.7': move,
            'min_inner_cos': min([c for c in rev if c is not None], default=None), 'inner_cos': rev,
            'burst': round(max(np.mean(sp[k:k+3]) for k in range(16)), 2)}

out = []
for spec in sys.argv[1:]:
    job, a, b = spec.split(':')
    A = grey(f'{ROOT}/{job}/clips/{a}.mp4')
    B = grey(f'{ROOT}/{job}/clips/{b}.mp4')
    anc, match = anchor_of(A, f'{ROOT}/{job}/clips/{a}.end.png')
    medA = np.median([mag(flow(A[k], A[k+1])) for k in range(0, len(A)-1, 3)])
    medB = np.median([mag(flow(B[k], B[k+1])) for k in range(0, len(B)-1, 3)])
    fa = flow(A[anc-4], A[anc])
    r = {'seam': spec, 'anchor': anc, 'match': round(match, 2), 'A_in_speed': round(mag(fa)/4/medA, 2)}
    for k in (0, 4, 8, 12):
        fb = flow(B[k], B[k+4])
        c = fcos(fa, fb)
        r[f'cos_B{k}'] = None if c is None else round(c, 2)
        r[f'spd_B{k}'] = round(mag(fb)/4/medB, 2)
    # what A itself would have done after the anchor (natural continuation), if frames exist
    if anc + 4 < len(A):
        c = fcos(fa, flow(A[anc], A[anc+4])); r['cos_Acont'] = None if c is None else round(c, 2)
    # natural in-clip baseline for A
    nat = [fcos(flow(A[t-4], A[t]), flow(A[t], A[t+4])) for t in range(30, len(A)-5, 12)]
    nat = [x for x in nat if x is not None]
    r['A_nat_cos_median'] = round(float(np.median(nat)), 2) if nat else None
    r['B_head'] = head_stats(B, medB)
    print(json.dumps(r)); sys.stdout.flush()
