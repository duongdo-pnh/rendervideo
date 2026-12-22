import sys, json, sqlite3, math
sys.path.insert(0, '/home/render-3090-tk/code/rendervideo')
import cv2; cv2.setNumThreads(1)
from pathlib import Path
from veo_source import render
jid = int(sys.argv[1])
c = sqlite3.connect('/tmp/claude-1000/s/281335608347/scratchpad/render_slice.db')
clips = json.loads(c.execute("select clips from veo_jobs where id=?", (jid,)).fetchone()[0])
use = [x for x in clips if x.get('use', True)]
JOIN = {'restart': 12}
parts = []
for i, x in enumerate(use):
    join = 12 if x.get('restart') else (6 if x.get('regen') else 0)
    parts.append((f"/home/render-3090-tk/code/rendervideo/uploads/veo/{jid}/clips/{x['file']}", x['qa']['keep_frames'], None, None, None, join if i else 0, None))
parts = [tuple(p) for p in parts]
out = {}
for W in (13, 30):
    scans = [render._scan(p, i, lambda: None, W, flow=True) for i, p in enumerate(parts)]
    for i in range(1, len(parts)):
        head = render._head(parts[i], i)
        seam = render._SeamMotion(parts[i-1], parts[i], scans[i-1], scans[i], head)
        join = render._join(parts[i])
        base = seam.score(0, 0, join)
        row = dict(window=W, seam=i, join=join, normal=round(seam.normal, 3), typical=None if seam.typical is None else round(seam.typical, 3), base=[round(v, 2) for v in base] if base else None)
        if W == 13:
            grid = []
            bridges = sorted({join, *range(max(join, 3), 7)}) if join < 7 else [join]
            for m in range(4):
                for n in range(9):
                    for b in sorted(set([0, 1, 2, 3, 4, 5, 6, join])):
                        s = seam.score(m, n, b)
                        if s: grid.append((m, n, b, round(s[0], 3), round(s[1], 2), round(s[2], 2)))
            zero = [g for g in grid if g[3] == 0]
            row['n_grid'] = len(grid); row['n_zero_score'] = len(zero)
            row['best_direct'] = sorted([g for g in grid if g[2] == 0], key=lambda g: (g[4]))[:3]
            row['motion_range_direct'] = [min(g[4] for g in grid if g[2] == 0), max(g[4] for g in grid if g[2] == 0)]
            row['b3'] = [g for g in grid if (g[0], g[1], g[2]) == (0, 0, 3)]
            row['tune_space_bridges'] = bridges
        print(json.dumps(row), flush=True)
