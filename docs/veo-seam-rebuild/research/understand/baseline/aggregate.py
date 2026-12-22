#!/usr/bin/env python
"""Aggregate job_*.json from measure.py -> seams.csv, random.csv, summary.json, printed tables."""
import csv
import glob
import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np

D = Path(__file__).resolve().parent
jobs = [json.loads(Path(f).read_text()) for f in sorted(glob.glob(str(D / "job_*.json")), key=lambda f: int(f.split("_")[-1][:-5]))]

HI = ["jump_whole", "jump_face", "d12_face", "freeze_n", "speed_dev", "sharp_dev"]
LO = ["field_cos", "slow_min"]


def derived(r):
    r = dict(r)
    r["speed_dev"] = abs(math.log2(max(r["speed_ratio"], 1e-3)))
    r["sharp_dev"] = abs(math.log2(max(r["sharp_face"], 1e-3)))
    return r


rand = defaultdict(list)
for j in jobs:
    for r in j["random"]:
        rand[r["J"]].append(derived(r))

nat = {}
for J, rows in rand.items():
    nat[J] = {}
    for k in HI:
        v = np.array([r[k] for r in rows if r[k] is not None], float)
        nat[J][k] = {"p50": float(np.percentile(v, 50)), "p95": float(np.percentile(v, 95)), "p99": float(np.percentile(v, 99))}
    for k in LO:
        v = np.array([r[k] for r in rows if r[k] is not None], float)
        nat[J][k] = {"p50": float(np.percentile(v, 50)), "p05": float(np.percentile(v, 5)), "p01": float(np.percentile(v, 1))}


def nearestJ(J):
    return min(nat, key=lambda x: (abs(x - J), x))


seams = []
for j in jobs:
    st = j["settings"]
    for s in j["seams"]:
        s = derived(s)
        n = nat[nearestJ(s["join_frames"])]
        flags, strong, sev = [], [], 0.0
        tests = [("JUMP", max(s["jump_face"] / n["jump_face"]["p95"], s["jump_whole"] / n["jump_whole"]["p95"])),
                 ("MORPH", s["d12_face"] / n["d12_face"]["p95"]),
                 ("SPEED", s["speed_dev"] / max(n["speed_dev"]["p95"], 1e-3)),
                 ("SHARP", s["sharp_dev"] / max(n["sharp_dev"]["p95"], 1e-3)),
                 ("FREEZE", s["freeze_n"] / max(n["freeze_n"]["p95"], 1.0) if s["freeze_n"] else 0.0)]
        if s["field_cos"] is not None:
            # reversal: below natural 5th percentile; ratio expressed as how far below (1 = at p05)
            p05 = n["field_cos"]["p05"]
            tests.append(("REVERSE", (1 - s["field_cos"]) / max(1 - p05, 1e-3)))
        tests.append(("STALL", n["slow_min"]["p05"] / max(s["slow_min"], 1e-3)))
        for name, x in tests:
            if x > 1.0:
                flags.append(name)
            if x > 1.5:
                strong.append(name)
            sev = max(sev, x)
        s.update(flags="|".join(flags), strong="|".join(strong), severity=round(sev, 2),
                 model=st.get("model"), final_model=st.get("final_model"), agent_cuts=bool(st.get("agent_cuts")),
                 lite_only=bool(st.get("lite_only")))
        seams.append(s)

cols = ["job", "seam", "frame", "time", "p_first", "p_motion", "hold", "clip_a", "clip_b", "model_a", "model_b", "kind", "join_frames", "by",
        "agent_rejected", "cut_tail", "cut_head", "added_frames", "rec_before", "rec_after", "a_end_src", "a_keep",
        "b_start_src", "recorded_seams_at_prepace", "jump_whole", "jump_face", "jump_at", "d12_face", "field_cos",
        "field_cos_raw", "vec_cos", "speed_ratio", "speed_before", "speed_after", "freeze_n", "freeze_exp", "slow_min",
        "sharp_face", "sharp_whole", "flags", "strong", "severity", "model", "final_model", "agent_cuts"]
with open(D / "seams.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    w.writerows(seams)
rcols = ["job", "frame", "J", "jump_whole", "jump_face", "d12_face", "field_cos", "speed_ratio", "freeze_n", "slow_min",
         "sharp_face", "sharp_whole"]
with open(D / "random.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=rcols, extrasaction="ignore")
    w.writeheader()
    for J in sorted(rand):
        w.writerows(rand[J])

print("natural distribution J=0 (n=%d):" % len(rand[0]))
for k, v in nat[0].items():
    print(f"  {k:12s} " + " ".join(f"{a}={b:.3f}" for a, b in v.items()))
for J in sorted(nat):
    print(f"  J={J:2d} jump_face p95={nat[J]['jump_face']['p95']:.2f} jump_whole p95={nat[J]['jump_whole']['p95']:.2f} d12 p95={nat[J]['d12_face']['p95']:.2f} cos p05={nat[J]['field_cos']['p05']:.2f}")

print("\nper-video natural J=0 medians / p95:")
for j in jobs:
    r0 = [r for r in j["random"] if r["J"] == 0]
    jf = np.array([r["jump_face"] for r in r0])
    print(f"  job {j['job']}: jump_face p50={np.median(jf):.2f} p95={np.percentile(jf, 95):.2f}  face={j['face_src']} "
          f"det={j['face_detect_frac']} match_min={j['match_min']} zero_rate={j['zero_rate']} lapF={j['lap_face_median']}"
          f" bounds={j['bounds']} rec={j['seams_at_recorded']}")

print("\nall seams sorted by severity:")
for s in sorted(seams, key=lambda s: -s["severity"]):
    print(f"  j{s['job']} s{s['seam']} t={s['time']:6.2f} {s['kind']:7s} J={s['join_frames']:2d} {s['model_a'][0]}>{s['model_b'][0]} "
          f"by={s['by'] or '-':5s} ct={s['cut_tail']} ch={s['cut_head']} add={s['added_frames']} | jf={s['jump_face']:.2f}@{s['jump_at']:+d} "
          f"jw={s['jump_whole']:.2f} d12={s['d12_face']:.2f} cos={s['field_cos']} spd={s['speed_ratio']:.2f} "
          f"frz={s['freeze_n']} slow={s['slow_min']:.2f} shp={s['sharp_face']:.2f} | {s['flags']} [{s['strong']}] sev={s['severity']}")

# aggregates
def agg(key):
    g = defaultdict(list)
    for s in seams:
        g[key(s)].append(s)
    out = {}
    for k, v in sorted(g.items(), key=lambda kv: str(kv[0])):
        out[str(k)] = {"n": len(v), "flagged": sum(bool(s["flags"]) for s in v), "strong": sum(bool(s["strong"]) for s in v),
                       "jump_face_med": round(float(np.median([s["jump_face"] for s in v])), 2),
                       "d12_med": round(float(np.median([s["d12_face"] for s in v])), 2),
                       "sev_med": round(float(np.median([s["severity"] for s in v])), 2)}
    return out


summary = {"n_seams": len(seams), "n_random_per_J": len(rand[0]), "natural": nat,
           "flag_counts": {f: sum(f in s["flags"].split("|") for s in seams) for f in
                           ["JUMP", "MORPH", "REVERSE", "SPEED", "SHARP", "FREEZE", "STALL"]},
           "strong_counts": {f: sum(f in s["strong"].split("|") for s in seams) for f in
                             ["JUMP", "MORPH", "REVERSE", "SPEED", "SHARP", "FREEZE", "STALL"]},
           "flagged": sum(bool(s["flags"]) for s in seams), "strong": sum(bool(s["strong"]) for s in seams),
           "by_kind": agg(lambda s: s["kind"]), "by_join": agg(lambda s: s["join_frames"]),
           "by_agent": agg(lambda s: s["by"] or ("rejected" if s["agent_rejected"] else "none")),
           "by_models": agg(lambda s: s["model_a"] + ">" + s["model_b"]),
           "by_cut_head": agg(lambda s: "cut_head>0" if (s["cut_head"] or 0) > 0 else "no head cut"),
           "by_job_era": agg(lambda s: "27-32" if s["job"] <= 32 else "37-39" if s["job"] <= 39 else "41-44" if s["job"] <= 44 else "45 agent_cuts"),
           "by_job": agg(lambda s: s["job"])}
(D / "summary.json").write_text(json.dumps(summary, indent=1))
print("\nflagged", summary["flagged"], "/", len(seams), " strong", summary["strong"])
print("flag counts", summary["flag_counts"])
print("strong counts", summary["strong_counts"])
for k in ["by_kind", "by_join", "by_agent", "by_models", "by_cut_head", "by_job_era", "by_job"]:
    print(k, json.dumps(summary[k]))
# random false-positive rate with the same rules (sanity): fraction of random J=0 positions that would be flagged
fp = 0
for r in rand[0]:
    n = nat[0]
    x = [r["jump_face"] / n["jump_face"]["p95"], r["jump_whole"] / n["jump_whole"]["p95"], r["d12_face"] / n["d12_face"]["p95"],
         r["speed_dev"] / n["speed_dev"]["p95"], r["sharp_dev"] / n["sharp_dev"]["p95"], n["slow_min"]["p05"] / max(r["slow_min"], 1e-3)]
    if r["field_cos"] is not None:
        x.append((1 - r["field_cos"]) / (1 - n["field_cos"]["p05"]))
    fp += max(x) > 1.0
print(f"random positions flagged by same rule: {fp}/{len(rand[0])}")
fp15 = 0


# ---- per-metric exceedance vs the 5% expected by chance, and multi-flag rule false-positive rates
def flag_vec(r, n):
    x = {"JUMP": max(r["jump_face"] / n["jump_face"]["p95"], r["jump_whole"] / n["jump_whole"]["p95"]),
         "MORPH": r["d12_face"] / n["d12_face"]["p95"],
         "SPEED": r["speed_dev"] / max(n["speed_dev"]["p95"], 1e-3),
         "SHARP": r["sharp_dev"] / max(n["sharp_dev"]["p95"], 1e-3),
         "FREEZE": r["freeze_n"] / max(n["freeze_n"]["p95"], 1.0) if r["freeze_n"] else 0.0,
         "STALL": n["slow_min"]["p05"] / max(r["slow_min"], 1e-3)}
    if r["field_cos"] is not None:
        x["REVERSE"] = (1 - r["field_cos"]) / max(1 - n["field_cos"]["p05"], 1e-3)
    return x


def rule_rates(rows, getn):
    any1 = two = strong = 0
    for r in rows:
        x = flag_vec(r, getn(r))
        k = sum(v > 1 for v in x.values())
        any1 += k >= 1
        two += k >= 2
        strong += any(v > 1.5 for v in x.values())
    return any1, two, strong


allrand = [r for J in rand for r in rand[J]]
ra = rule_rates(allrand, lambda r: nat[r["J"]])
sa = rule_rates(seams, lambda s: nat[nearestJ(s["join_frames"])])
print(f"\nrule rates  random(all J, n={len(allrand)}): any={ra[0]/len(allrand):.0%} >=2flags={ra[1]/len(allrand):.0%} strong={ra[2]/len(allrand):.0%}")
print(f"            seams (n={len(seams)}): any={sa[0]/len(seams):.0%} >=2flags={sa[1]/len(seams):.0%} strong={sa[2]/len(seams):.0%}")
print("\nper-metric exceedance (seams beyond natural p95 / p05; 5% expected by chance) and medians seam vs random J=0:")
for name, key, lo in [("JUMP whole", "jump_whole", False), ("JUMP face", "jump_face", False), ("MORPH d12", "d12_face", False),
                      ("SPEED |log2|", "speed_dev", False), ("SHARP |log2|", "sharp_dev", False), ("FREEZE n", "freeze_n", False),
                      ("STALL slow_min", "slow_min", True), ("REVERSE field_cos", "field_cos", True)]:
    vals = [(s[key], nat[nearestJ(s["join_frames"])][key]) for s in seams if s[key] is not None]
    if lo:
        ex = sum(v < t["p05"] for v, t in vals)
    else:
        ex = sum(v > t["p95"] for v, t in vals)
    sm = np.median([v for v, _ in vals])
    rm = nat[0][key]["p50"]
    print(f"  {name:18s} {ex:2d}/{len(vals)} ({ex/len(vals):.0%})  median seam={sm:.2f} random={rm:.2f}")
summary["rule_rates"] = {"random": [x / len(allrand) for x in ra], "seams": [x / len(seams) for x in sa]}
(D / "summary.json").write_text(json.dumps(summary, indent=1))

print("\nexceedance, jobs 37-45 only (current pipeline; seam location reliable):")
new = [s for s in seams if s["job"] >= 37]
for name, key, lo in [("JUMP whole", "jump_whole", False), ("SPEED", "speed_dev", False), ("SHARP", "sharp_dev", False),
                      ("FREEZE", "freeze_n", False), ("STALL", "slow_min", True), ("REVERSE", "field_cos", True), ("MORPH", "d12_face", False)]:
    vals = [(s[key], nat[nearestJ(s["join_frames"])][key]) for s in new if s[key] is not None]
    ex = sum((v < t["p05"]) if lo else (v > t["p95"]) for v, t in vals)
    print(f"  {name:10s} {ex}/{len(vals)}")
sn = rule_rates(new, lambda s: nat[nearestJ(s["join_frames"])])
print(f"  any={sn[0]}/{len(new)} >=2flags={sn[1]}/{len(new)} strong={sn[2]}/{len(new)}")
