# Speed profile around loop seams: A = Omni return tail, B = clip starting at the original. Units: clip median step.
import numpy as np, json
import seamgrid as sg
def prof(n):
    Z = sg.z(sg.load(n)); s = sg.steps(Z); return s / np.median(s)
res = {}
for a in sg.OMNI_RET:
    p = prof(a); res[a] = {'tail24_by4': [round(float(p[-24:][k:k+4].mean()), 2) for k in range(0, 24, 4)],
                           'slow_tail_frames(<0.5)': int((p[-24:] < 0.5).sum())}
for b in sg.OMNI_START + sg.LITE_START[:8]:
    p = prof(b); res[b] = {'head24_by4': [round(float(p[:24][k:k+4].mean()), 2) for k in range(0, 24, 4)],
                           'slow_head_frames(<0.5)': int((p[:24] < 0.5).sum())}
for k, v in res.items(): print(k, v)
json.dump(res, open('/tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/valley.json', 'w'), indent=1)
