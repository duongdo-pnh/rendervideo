import sys, json, itertools
import cv2, numpy as np
sys.argv = sys.argv
exec(open('/tmp/claude-1000/s/281335608347/scratchpad/design/generation-overlap/direction.py').read().split('\nout = []')[0])
res = {}
for c in sys.argv[1:]:
    B = grey(f'{ROOT}/{c}.mp4')
    med = np.median([mag(flow(B[k], B[k+1])) for k in range(0, len(B)-1, 3)])
    h = head_stats(B, med); f0 = flow(B[0], B[8])
    res[c] = (h, f0)
    print(c, 'ft0.7', h['frames_to_0.7'], 'burst', h['burst'], 'min_inner', h['min_inner_cos'], 'spd', h['speed'][:10]); sys.stdout.flush()
cs = [fcos(res[a][1], res[b][1]) for a, b in itertools.combinations(res, 2)]
cs = [c for c in cs if c is not None]
print('pairwise initial-direction cos between outputs from the SAME image: q10/50/90',
      [round(float(np.percentile(cs, p)), 2) for p in (10, 50, 90)], 'n', len(cs))
