# Decode every clip of jobs 37-45 into small luma thumbnails (read-only on the repo).
import sys, cv2, numpy as np, pathlib
ROOT = pathlib.Path('/home/render-3090-tk/code/rendervideo/uploads/veo')
OUT = pathlib.Path('/tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/thumbs')
OUT.mkdir(exist_ok=True)
SIZES = {'s90': (90, 160), 's72': (72, 128)}
def lap(img):
    return float(cv2.Laplacian(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
for job in sys.argv[1:]:
    for p in sorted((ROOT / job / 'clips').glob('clip_*.mp4')):
        o = OUT / f'{job}_{p.stem}.npz'
        if o.exists(): continue
        cap = cv2.VideoCapture(str(p)); fr = {k: [] for k in SIZES}; sharp = []; flowg = []
        while True:
            ok, f = cap.read()
            if not ok: break
            g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
            for k, s in SIZES.items():
                fr[k].append(cv2.resize(g, s, interpolation=cv2.INTER_AREA))
            flowg.append(cv2.resize(g, (180, 320), interpolation=cv2.INTER_AREA))
            sharp.append(lap(f))
        cap.release()
        np.savez_compressed(o, **{k: np.array(v) for k, v in fr.items()}, flow=np.array(flowg), sharp=np.array(sharp))
    # original image
    im = cv2.imread(str(ROOT / job / 'input.jpg'))
    im = cv2.resize(im, (720, 1280), interpolation=cv2.INTER_AREA)
    g = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
    np.savez_compressed(OUT / f'{job}_input.npz', **{k: cv2.resize(g, s, interpolation=cv2.INTER_AREA)[None] for k, s in SIZES.items()},
                        flow=cv2.resize(g, (180, 320), interpolation=cv2.INTER_AREA)[None], sharp=np.array([lap(im)]))
    print('done', job, flush=True)
