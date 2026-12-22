import sys, json, sqlite3
sys.path.insert(0, '/home/render-3090-tk/code/rendervideo')
import cv2; cv2.setNumThreads(1)
from veo_source import render
jid = int(sys.argv[1])
c = sqlite3.connect('/tmp/claude-1000/s/281335608347/scratchpad/render_slice.db')
use = [x for x in json.loads(c.execute("select clips from veo_jobs where id=?", (jid,)).fetchone()[0]) if x.get('use', True)]
base = [(f"/home/render-3090-tk/code/rendervideo/uploads/veo/{jid}/clips/{x['file']}", x['qa']['keep_frames'], None, None, None,
         (12 if x.get('restart') else 0) if i else 0) for i, x in enumerate(use)]
for d in (0, -1, -2, -4, 0):
    parts = [(p[0], p[1] + (d if k < len(base) - 1 else 0), *p[2:]) for k, p in enumerate(base)]
    tuned, rep = render.tune_seams(parts)
    print(d, [(r['clip'], r.get('cut_tail', 0), r.get('cut_head', 0), r.get('added_frames', 0), r['before'], r['motion_before'], r['after'], r['motion_after']) for r in rep], flush=True)
