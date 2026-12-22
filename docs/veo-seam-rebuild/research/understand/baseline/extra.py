"""Extra per-seam diagnostics from job_*.json: playback speed of A tail / B head (source frames per output frame),
position of the peak step, sharpness trend after the seam."""
import glob, json, csv
import numpy as np
rows = []
for f in sorted(glob.glob('/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/job_*.json'), key=lambda f: int(f.split('_')[-1][:-5])):
    d = json.load(open(f)); S = d['series']
    src = np.array(S['src_idx']); lab = np.array(S['labels']); mag = np.array(S['mag']); lap = np.array(S['lap_face'])
    med = np.median(mag)
    for s in d['seams']:
        p = s['frame']
        a_tail = (src[p - 1] - src[p - 7]) / 6 if lab[p - 7] == lab[p - 1] else None
        b_head = (src[p + 5] - src[p]) / 5 if lab[p + 5] == lab[p] else None
        # B's own speed later (frames p+12..p+36), source frames / output frame
        b_late = (src[p + 36] - src[p + 12]) / 24 if lab[p + 36] == lab[p] else None
        # lowest 5-step motion in the 24 frames after the seam, and where
        sm = np.convolve(mag, np.ones(5) / 5, mode='same')
        k = int(np.argmin(sm[p:p + 24]))
        rows.append(dict(job=d['job'], seam=s['seam'], kind=s['kind'], models=s['model_a'][0] + '>' + s['model_b'][0],
                         a_tail=a_tail, b_head=b_head, b_late=b_late, jump_at=s['jump_at'],
                         stall_after_at=k, stall_after=round(float(sm[p + k] / med), 2),
                         sharp_b0_vs_a=round(float(lap[p] / lap[p - 1]), 2),
                         sharp_b12_vs_b0=round(float(lap[p + 12:p + 18].mean() / lap[p:p + 3].mean()), 2)))
w = csv.DictWriter(open('/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/seams_extra.csv', 'w', newline=''), fieldnames=list(rows[0]))
w.writeheader(); w.writerows(rows)
for r in rows: print(r)
ja = np.array([r['jump_at'] for r in rows])
print('jump_at hist', {int(v): int((ja == v).sum()) for v in np.unique(ja)})
bh = [r['b_head'] for r in rows if r['b_head'] is not None]; at = [r['a_tail'] for r in rows if r['a_tail'] is not None]; bl = [r['b_late'] for r in rows if r['b_late'] is not None]
print('src frames/out frame: A tail median', np.median(at), ' B head median', np.median(bh), ' B later median', np.median(bl))
print('B head >=1.6x:', sum(x >= 1.6 for x in bh), '/', len(bh))
sa = [r['stall_after'] for r in rows]; print('stall within 24 frames after seam: median', np.median(sa), ' <0.3:', sum(x < 0.3 for x in sa), ' position median', np.median([r['stall_after_at'] for r in rows]))
for m in ('l>l', 'l>o', 'o>l', 'o>o'):
    v = [r['sharp_b0_vs_a'] for r in rows if r['models'] == m]
    v2 = [r['sharp_b12_vs_b0'] for r in rows if r['models'] == m]
    print(m, 'sharp B0/A-1 median', np.median(v) if v else None, 'n', len(v), ' B12-18/B0-2 median', np.median(v2) if v2 else None)
