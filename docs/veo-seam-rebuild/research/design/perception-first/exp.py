"""Perception-first feasibility: (A) texture handoff on direct seams, (B) seam-aware retime on the speed valley,
(C) loop/restart seam pairs from the shared input image (jobs 41-45). Read-only on uploads/veo."""
import sqlite3, json, sys
sys.path.insert(0, '/home/render-3090-tk/code/rendervideo')
import numpy as np, cv2
from veo_source import continuation as C

ROOT = '/home/render-3090-tk/code/rendervideo/uploads/veo'
db = sqlite3.connect('/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/jobs_copy.db')
W, H = 360, 640
dis_fast = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
dis_med = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
grid = np.stack(np.meshgrid(np.arange(W, dtype=np.float32), np.arange(H, dtype=np.float32)), axis=2)


def read(path, idx):
    idx = set(idx); cap = cv2.VideoCapture(path); out = {}; i = 0
    while i <= max(idx):
        ok, f = cap.read()
        if not ok: break
        if i in idx: out[i] = f
        i += 1
    cap.release(); return out


def small(f): return cv2.cvtColor(cv2.resize(f, (180, 320), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
def g2(f): return cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
def step(a, b): return float(np.abs(small(a) - small(b)).mean())
def speed(a, b):  # same as render.flow_motion: p98 flow length at 180x320
    x = cv2.cvtColor(cv2.resize(a, (180, 320), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    y = cv2.cvtColor(cv2.resize(b, (180, 320), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    return float(np.percentile(np.linalg.norm(dis_fast.calc(x, y, None), axis=2), 98))
def lap(f): return float(cv2.Laplacian(g2(f), cv2.CV_32F).var())
def lowhigh(a, b, s=3.0):
    A = g2(a).astype(np.float32); B = g2(b).astype(np.float32)
    la, lb = cv2.GaussianBlur(A, (0, 0), s), cv2.GaussianBlur(B, (0, 0), s)
    return float(np.abs(la - lb).mean()), float(np.abs((A - la) - (B - lb)).mean())


def carry(a, b):  # warp a onto b's pose (like Interpolator.carry, full res here = 360x640)
    ga = cv2.GaussianBlur(g2(a), (0, 0), 1.5); gb = cv2.GaussianBlur(g2(b), (0, 0), 1.5)
    flow = cv2.GaussianBlur(dis_med.calc(gb, ga, None), (0, 0), 6)
    return cv2.remap(a, grid + flow, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)


def ease(t): return t * t * (3 - 2 * t)


def hp(x, s=2.0):
    x = x.astype(np.float32); return x - cv2.GaussianBlur(x, (0, 0), s)


def handoff(src, Bs, K, mode):
    out = []
    for j, b in enumerate(Bs):
        if j >= K: out.append(b); continue
        w = ease((j + 1) / (K + 1)); m = carry(src, b)
        if mode == 'full':
            out.append(cv2.addWeighted(m, 1 - w, b, w, 0))
        else:  # detail: keep B's low frequencies (pose, light), fade A's high-frequency texture into B's
            o = b.astype(np.float32) + (1 - w) * (hp(m) - hp(b))
            out.append(np.clip(o, 0, 255).astype(np.uint8))
    return out


def seq_metrics(seq, seam, normal):
    st = np.array([step(seq[i], seq[i + 1]) for i in range(len(seq) - 1)]) / normal
    lp = np.array([lap(f) for f in seq])
    w = slice(seam - 2, seam + 14)
    pop = np.abs(np.diff(np.log2(lp)))[w]
    return dict(maxstep=round(float(st[w].max()), 2), at=int(np.argmax(st[w])) - 2,
                excess=round(float(np.maximum(st[w] - 1.3, 0).sum()), 2),
                pop=round(float(pop.max()), 3),
                sharp_dip=round(float(lp[seam:seam + 14].min() / np.median(lp[:seam - 4])), 3),
                steps=[round(x, 2) for x in st[seam - 3:seam + 10]])


def part_A():
    print('=== A: texture handoff on direct Lite->Lite seams (graded like render) ===')
    rows = []
    for jid in (42, 44, 45, 32):
        s, cl, img = db.execute("select settings,clips,image_path from veo_jobs where id=?", (jid,)).fetchone()
        use = [c for c in json.loads(cl) if c.get('use', True)]
        orig = C.read_image(img)
        for a, b in zip(use, use[1:]):
            if b.get('restart') or b.get('regen') or 'omni' in (b.get('model') or '').lower(): continue
            pa = f"{ROOT}/{jid}/clips/{a['file']}"; pb = f"{ROOT}/{jid}/clips/{b['file']}"
            k = a['qa']['keep_frames']
            A = read(pa, range(k - 24, k)); B = read(pb, range(0, 40))
            anc = A[k - 1]
            ramp = C.color_transfer(anc, orig); move = C.body_transform(anc, img)
            gA = lambda f: cv2.resize(C.apply_transfer(C.apply_move(f, move, 1), *ramp, 1), (W, H), interpolation=cv2.INTER_AREA)
            st = C.read_image(b['start'], (anc.shape[1], anc.shape[0]))
            sr = C.color_transfer(B[0], st)
            gB = lambda f: cv2.resize(C.apply_transfer(f, *sr, 1), (W, H), interpolation=cv2.INTER_AREA)
            As = [gA(A[i]) for i in range(k - 24, k)]; Bs = [gB(B[i]) for i in range(1, 40)]
            normal = float(np.median([step(As[i], As[i + 1]) for i in range(len(As) - 1)] +
                                     [step(Bs[i], Bs[i + 1]) for i in range(14, len(Bs) - 1)]))
            lo, hi = lowhigh(As[-1], gB(B[0]))
            # warp residual: is the A_last->B_j texture gap stable over B's slow head?
            resid = [round(step(carry(As[-1], Bs[j]), Bs[j]) / normal, 2) for j in (0, 3, 6, 9, 12)]
            name = f"{jid}/{b['file'][:7]}"
            print(name, 'normal %.2f' % normal, 'B0 vs A_last: lowfreq %.2f highfreq %.2f' % (lo, hi),
                  'warp-resid/normal j=0,3,6,9,12', resid, flush=True)
            seam = len(As) - 1  # index of step A_last -> first B frame
            for label, Bv in [('straight', Bs)] + [(f'{m}{K}', handoff(As[-1], Bs, K, m))
                                                   for m in ('full', 'detail') for K in (6, 10, 16)]:
                r = seq_metrics(As + Bv, seam, normal)
                rows.append((name, label, r))
                print('   %-9s' % label, r, flush=True)
    return rows


def speeds(path, idx):
    F = read(path, idx); ks = sorted(F)
    return [speed(F[ks[i]], F[ks[i + 1]]) for i in range(len(ks) - 1)]


def retime(v, med, seam, zone=18, smax=2.5, smin=0.6, cap_frames=None):
    """Seam-aware: output time per source step = 1/r, r = clip(v_smooth/med, 1/smax.., ) only inside zone.
    Returns output speed series (per output frame, in med units) and frames saved."""
    v = np.asarray(v, float) / med
    vs = np.convolve(np.pad(v, 2, mode='edge'), np.ones(5) / 5, mode='valid')
    cost = np.ones_like(v)  # output frames per source step
    lo, hi = max(0, seam - zone), min(len(v), seam + zone)
    target = 0.9
    cost[lo:hi] = np.clip(vs[lo:hi] / target, 1 / smax, 1 / smin)  # slow -> fewer output frames; burst -> more
    # taper the zone edges so the speed change itself is gradual
    for e in range(4):
        wgt = (e + 1) / 5
        if lo + e < hi: cost[lo + e] = 1 + (cost[lo + e] - 1) * wgt
        if hi - 1 - e >= lo: cost[hi - 1 - e] = 1 + (cost[hi - 1 - e] - 1) * wgt
    t = np.concatenate([[0], np.cumsum(cost)])  # output time at each source frame
    L = np.concatenate([[0], np.cumsum(v)])     # motion arc length at each source frame
    n_out = int(np.floor(t[-1])) + 1
    tau = np.interp(np.arange(n_out), t, np.arange(len(v) + 1))
    Lo = np.interp(tau, np.arange(len(v) + 1), L)
    return np.diff(Lo), len(v) + 1 - n_out


def valley_stats(sp):
    sp = np.asarray(sp); m5 = np.convolve(sp, np.ones(5) / 5, mode='valid')
    return dict(slow_min=round(float(m5.min()), 2), frz=int((sp < 0.25).sum()), slow_frames=int((m5 < 0.5).sum()),
                burst=round(float(m5.max()), 2))


def part_B():
    print('=== B: speed valley at seams and seam-aware retime (flow p98, x median of the two clips) ===')
    seams = []
    for jid in range(37, 46):
        row = db.execute("select clips from veo_jobs where id=?", (jid,)).fetchone()
        if not row or not row[0]: continue
        use = [c for c in json.loads(row[0]) if c.get('use', True)]
        for a, b in zip(use, use[1:]):
            seams.append((jid, a, b))
    out = []
    for jid, a, b in seams:
        pa = f"{ROOT}/{jid}/clips/{a['file']}"; pb = f"{ROOT}/{jid}/clips/{b['file']}"
        k = a['qa']['keep_frames']
        va = speeds(pa, range(max(0, k - 37), k)); vb = speeds(pb, range(1, 50))
        ia = speeds(pa, range(max(0, k - 100), max(0, k - 60)))
        ib = speeds(pb, range(70, 110))
        med = float(np.median(ia + ib))
        jt = 'restart' if b.get('restart') else 'regen' if b.get('regen') else 'direct'
        # seam step: for straight seams approximate by A_last->B1 flow (texture adds some)
        Fa = read(pa, [k - 1]); Fb = read(pb, [1])
        sj = speed(Fa[k - 1], Fb[1])
        v = va + [sj] + vb
        seam = len(va)
        before = valley_stats(np.array(v) / med)
        sp, saved = retime(v, med, seam)
        after = valley_stats(sp)
        a12 = np.mean(va[-12:]) / med; b8 = np.mean(vb[:8]) / med; b8_16 = np.mean(vb[8:16]) / med
        r = dict(seam=f"{jid}/{b['file'][:7]}", type=jt, A_tail12=round(a12, 2), B_head8=round(b8, 2),
                 B_8_16=round(b8_16, 2), before=before, after=after, saved=saved)
        out.append(r); print(r, flush=True)
    return out


def part_C():
    print('=== C: loop/restart pairs, same input image (jobs 41-45) ===')
    R = [(42, 'clip_03.mp4', 192), (43, 'clip_02.mp4', 192), (43, 'clip_05.mp4', 192), (44, 'clip_04.mp4', 182), (44, 'clip_05.mp4', 177)]
    S = [(41, 'clip_01.mp4', 'omni'), (42, 'clip_04.mp4', 'lite'), (43, 'clip_03.mp4', 'lite'), (44, 'clip_06.mp4', 'lite'),
         (45, 'clip_03.mp4', 'lite'), (45, 'clip_05.mp4', 'lite')]
    Sf = {s: read(f"{ROOT}/{s[0]}/clips/{s[1]}", range(0, 24)) for s in S}
    for r in R:
        p = f"{ROOT}/{r[0]}/clips/{r[1]}"
        Rf = read(p, range(r[2] - 72, r[2]))
        ks = sorted(Rf)
        rn = float(np.median([step(Rf[ks[i]], Rf[ks[i + 1]]) for i in range(0, 30)]))
        tail_v = [speed(Rf[ks[i]], Rf[ks[i + 1]]) for i in range(len(ks) - 25, len(ks) - 1)]
        mid = speeds(p, range(80, 110)); vm = float(np.median(mid))
        print(f"R {r[0]}/{r[1][:7]} normal step {rn:.2f} tail24 speed x med {np.mean(tail_v)/vm:.2f} last12 {np.mean(tail_v[-12:])/vm:.2f} lap_end {lap(cv2.resize(Rf[ks[-1]],(W,H))):.0f}")
        for s in S:
            F = Sf[s]
            sn = float(np.median([step(F[i], F[i + 1]) for i in range(10, 23)]))
            nrm = (rn + sn) / 2
            M = np.array([[step(Rf[i], F[j]) for j in range(0, 16)] for i in ks]) / nrm
            i0, j0 = np.unravel_index(np.argmin(M), M.shape)
            lo, hi = lowhigh(cv2.resize(Rf[ks[-1]], (W, H)), cv2.resize(F[1], (W, H)))
            print(f"   ->S {s[0]}/{s[1][:7]} {s[2]:4s} end->S1 {M[-1,1]:.2f}x  best {M[i0,j0]:.2f}x at R-{len(ks)-1-i0} S{j0}"
                  f"  lowfreq {lo:.2f} highfreq {hi:.2f}  sharp S1/Rend {lap(cv2.resize(F[1],(W,H)))/lap(cv2.resize(Rf[ks[-1]],(W,H))):.2f}", flush=True)


if __name__ == '__main__':
    which = sys.argv[1:] or ['A', 'B', 'C']
    res = {}
    if 'A' in which: res['A'] = part_A()
    if 'B' in which: res['B'] = part_B()
    if 'C' in which: part_C()
    json.dump(res, open('/tmp/claude-1000/s/281335608347/scratchpad/design/perception-first/exp_%s.json' % ''.join(which), 'w'), default=str)


def usm(f, amount, s=1.2):
    x = f.astype(np.float32); b = cv2.GaussianBlur(x, (0, 0), s)
    return np.clip(x + amount * (x - b), 0, 255).astype(np.uint8)


def restore(frame, target):
    """smallest unsharp amount (0..2, bisection) that brings Laplacian variance up to target; deterministic"""
    if lap(frame) >= target: return frame
    lo, hi = 0.0, 2.0
    for _ in range(8):
        mid = (lo + hi) / 2
        if lap(usm(frame, mid)) < target: lo = mid
        else: hi = mid
    return usm(frame, hi)


def handoff_sharp(src, Bs, K):
    out = handoff(src, Bs, K, 'full'); la = lap(src)
    for j in range(K):
        w = ease((j + 1) / (K + 1)); tgt = la ** (1 - w) * lap(Bs[j]) ** w
        out[j] = restore(out[j], tgt)
    return out


def part_D():
    print('=== D: full handoff + sharpness restore (direct seams) and loop pairs graded + handoff ===')
    for jid in (42, 44, 45, 32):
        s, cl, img = db.execute("select settings,clips,image_path from veo_jobs where id=?", (jid,)).fetchone()
        use = [c for c in json.loads(cl) if c.get('use', True)]
        orig = C.read_image(img)
        for a, b in zip(use, use[1:]):
            if b.get('restart') or b.get('regen') or 'omni' in (b.get('model') or '').lower(): continue
            pa = f"{ROOT}/{jid}/clips/{a['file']}"; pb = f"{ROOT}/{jid}/clips/{b['file']}"
            k = a['qa']['keep_frames']
            A = read(pa, range(k - 24, k)); B = read(pb, range(0, 40))
            anc = A[k - 1]
            ramp = C.color_transfer(anc, orig); move = C.body_transform(anc, img)
            gA = lambda f: cv2.resize(C.apply_transfer(C.apply_move(f, move, 1), *ramp, 1), (W, H), interpolation=cv2.INTER_AREA)
            st = C.read_image(b['start'], (anc.shape[1], anc.shape[0]))
            sr = C.color_transfer(B[0], st)
            gB = lambda f: cv2.resize(C.apply_transfer(f, *sr, 1), (W, H), interpolation=cv2.INTER_AREA)
            As = [gA(A[i]) for i in range(k - 24, k)]; Bs = [gB(B[i]) for i in range(1, 40)]
            normal = float(np.median([step(As[i], As[i + 1]) for i in range(len(As) - 1)] +
                                     [step(Bs[i], Bs[i + 1]) for i in range(14, len(Bs) - 1)]))
            seam = len(As) - 1
            for K in (8, 12):
                r = seq_metrics(As + handoff_sharp(As[-1], Bs, K), seam, normal)
                print(f"{jid}/{b['file'][:7]} full{K}+sharp", r, flush=True)
    # loop pairs: Omni return end -> Omni start from original (41/01) and -> Lite start, colour matched like _start_ramp
    S = [(41, 'clip_01.mp4'), (45, 'clip_05.mp4')]
    for r in [(42, 'clip_03.mp4', 192), (43, 'clip_02.mp4', 192), (44, 'clip_04.mp4', 182)]:
        Rf = read(f"{ROOT}/{r[0]}/clips/{r[1]}", range(r[2] - 24, r[2])); As0 = [Rf[i] for i in sorted(Rf)]
        orig = C.read_image(f"{ROOT}/{r[0]}/input.jpg")
        ra = C.color_transfer(As0[-1], orig)
        As = [cv2.resize(C.apply_transfer(f, *ra, 1), (W, H), interpolation=cv2.INTER_AREA) for f in As0]
        for s in S:
            F = read(f"{ROOT}/{s[0]}/clips/{s[1]}", range(0, 40)); sr = C.color_transfer(F[0], orig)
            Bs = [cv2.resize(C.apply_transfer(F[i], *sr, 1), (W, H), interpolation=cv2.INTER_AREA) for i in range(1, 40)]
            normal = float(np.median([step(Bs[i], Bs[i + 1]) for i in range(14, len(Bs) - 1)] +
                                     [step(As[i], As[i + 1]) for i in range(0, 12)]))
            lo, hi = lowhigh(As[-1], Bs[0]); seam = len(As) - 1
            print(f"loop R{r[0]}/{r[1][:7]} -> S{s[0]}/{s[1][:7]} graded lowfreq {lo:.2f} highfreq {hi:.2f}", flush=True)
            for label, Bv in [('straight', Bs), ('full8+sharp', handoff_sharp(As[-1], Bs, 8)), ('full12+sharp', handoff_sharp(As[-1], Bs, 12))]:
                print('   %-12s' % label, seq_metrics(As + Bv, seam, normal), flush=True)


if __name__ == '__main__' and 'D' in sys.argv[1:]:
    part_D()
