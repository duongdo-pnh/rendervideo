import sys; sys.path.insert(0, "/tmp/claude-1000/s/281335608347/scratchpad/design/transition-search")
from m3_render import *
import numpy as np
rows = []
for name in sys.argv[1:]:
    A = clip(name)
    g = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (90, 160), interpolation=cv2.INTER_AREA).astype(np.float32) for f in A]
    g2 = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (180, 320), interpolation=cv2.INTER_AREA) for f in A[24:168:2]]
    ns = np.median([np.abs(g[k] - g[k - 1]).mean() for k in range(1, len(g))])
    nv = np.median([np.percentile(np.linalg.norm(DIS.calc(g2[k - 1], g2[k], None)[40:300, 20:160], axis=2), 90) for k in range(1, len(g2))]) / 2
    for i in (50, 80, 110, 140):
        m = metrics(*seq_cut(A, i, A, i, 1.0), ns, nv); rows.append(m)
        print(name, i, " ".join(f"{a}={b:.2f}" for a, b in m.items() if isinstance(b, float)), flush=True)
import json
for key in ("jump", "slow", "burst", "acc", "sharp"):
    v = np.array([r[key] for r in rows]); print(key, "p05 %.2f p50 %.2f p95 %.2f" % tuple(np.percentile(v, [5, 50, 95])))
