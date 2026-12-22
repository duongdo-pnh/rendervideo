# Two B clips generated from the same anchor (44 clip_02 and clip_03 both start from clip_01.next): how different are their seams?
import numpy as np, sys
sys.argv=['x']
import seamgrid as sg
ZA = sg.z(sg.load('44_clip_01')); sA = np.median(sg.steps(ZA))
for B in ('44_clip_02', '44_clip_03'):
    ZB = sg.z(sg.load(B)); st = sg.steps(ZB); s = np.sqrt(sA * np.median(st))
    R = np.abs(ZA[140] - ZB[1]).mean() / s
    head = st[:24] / np.median(st)
    # direction continuity proxy: correlation of frame-difference images across the seam
    dA = (ZA[140] - ZA[137]).ravel(); dB = (ZB[4] - ZB[1]).ravel()
    cos = float(dA @ dB / (np.linalg.norm(dA) * np.linalg.norm(dB) + 1e-9))
    print(B, 'R', round(float(R), 2), 'head speed by 4', [round(float(head[k:k+4].mean()), 2) for k in range(0, 24, 4)],
          'diff-cos', round(cos, 2))
