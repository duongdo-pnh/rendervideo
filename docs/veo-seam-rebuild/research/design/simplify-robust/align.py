# How much of a loop/restart seam is global position (fixable by a ramped warp) vs real pose/texture?
import numpy as np, cv2, json
from seamgrid import load, z, steps, OMNI_RET, LITE_START
def residual(A, ia, B, jb, key='flow'):
    a = load(A, key)[ia]; b = load(B, key)[jb]
    za, zb = z(a[None])[0], z(b[None])[0]
    sA = np.median(steps(z(load(A, key)))); sB = np.median(steps(z(load(B, key)))); s = np.sqrt(sA * sB)
    raw = np.abs(za - zb).mean() / s
    out = {'raw': round(float(raw), 2)}
    for name, mode in (('trans', cv2.MOTION_TRANSLATION), ('affine', cv2.MOTION_AFFINE)):
        W = np.eye(2, 3, dtype=np.float32)
        try:
            _, W = cv2.findTransformECC(zb.astype(np.float32), za.astype(np.float32), W, mode,
                                        (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 200, 1e-5), None, 5)
            wa = cv2.warpAffine(za, W, (za.shape[1], za.shape[0]), flags=cv2.INTER_LINEAR + cv2.WARP_INVERSE_MAP,
                                borderMode=cv2.BORDER_REFLECT)
            m = 8
            out[name] = round(float(np.abs(wa - zb)[m:-m, m:-m].mean() / s), 2)
            out[name + '_shift_px720'] = [round(float(W[0, 2]) * 4, 1), round(float(W[1, 2]) * 4, 1)]
        except cv2.error:
            out[name] = None
    # same for a natural 1-step and 4-step pair, cropped the same way, for reference
    return out
res = {}
res['loop_oo'] = {a: residual(a, -1, '41_clip_01', 1) for a in OMNI_RET}
res['restart'] = {f'{a}>{b}': residual(a, k, b, 0) for a, k, b in
                  [('42_clip_03', 191, '42_clip_04'), ('43_clip_02', 191, '43_clip_03'), ('44_clip_05', 176, '44_clip_06')]}
res['direct'] = {f'{a}>{b}': residual(a, k, b, 1) for a, k, b in
                 [('42_clip_01', 190, '42_clip_02'), ('44_clip_06', 133, '44_clip_07'), ('45_clip_05', 191, '45_clip_06')]}
# natural reference: within 44_clip_04 frames 100->101 and 100->104 with the same crop
def nat(n, i, k):
    return residual(n, i, n, i + k)
res['natural'] = {f'44_04 lag{k}': nat('44_clip_04', 100, k) for k in (1, 2, 4)}
print(json.dumps(res, indent=1))
