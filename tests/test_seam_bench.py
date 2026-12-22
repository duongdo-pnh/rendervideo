"""Bộ đo mối nối cố định (tools/seam_bench.py): kiểm trên mảng tổng hợp, không đọc video."""
import json
import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import seam_bench as sb  # noqa: E402


def _nat():
    q = lambda p50, p95: {"p50": p50, "p95": p95, "p99": p95 * 1.2}
    lo = lambda p50, p05: {"p50": p50, "p05": p05, "p01": p05 * .8}
    row = {"jump_whole": q(1.36, 2.2), "jump_face": q(1.66, 4.94), "d12_face": q(1., 1.8), "freeze_n": q(0, 1),
           "speed_dev": q(.4, 1.41), "sharp_dev": q(.08, .29), "field_cos": lo(.47, -.28), "slow_min": lo(.62, .34)}
    return {0: row, 6: row, 12: row}


def _seam(**kw):
    r = {"jump_whole": 1.0, "jump_face": 1.0, "d12_face": 1.0, "field_cos": 0.5, "speed_ratio": 1.0, "freeze_n": 0,
         "slow_min": 0.6, "sharp_face": 1.0, "join_frames": 0}
    r.update(kw)
    return r


class SeamBenchTests(unittest.TestCase):
    def test_flag_rule_two_flags_or_one_strong(self):
        nat = _nat()
        clean = sb.judge(_seam(), nat)
        self.assertEqual((clean["flags"], clean["visibly_bad"]), ([], False))
        one = sb.judge(_seam(jump_whole=2.5), nat)  # 1.14x ngưỡng: một cờ thường thì chưa "thấy được"
        self.assertEqual((one["flags"], one["strong"], one["visibly_bad"]), (["JUMP"], [], False))
        strong = sb.judge(_seam(sharp_face=0.5), nat)  # |log2| = 1 > 1.5 x 0.29
        self.assertEqual((strong["strong"], strong["visibly_bad"]), (["SHARP"], True))
        two = sb.judge(_seam(jump_whole=2.5, slow_min=0.3), nat)
        self.assertTrue(two["two_flags"] and two["visibly_bad"])
        # field_cos None (một bên quá chậm) thì không chấm đảo chiều
        self.assertNotIn("REVERSE", sb.judge(_seam(field_cos=None), nat)["ratios"])

    def test_plan_positions_and_bridges_come_from_frame_map(self):
        fm = [[0, i] for i in range(10)] + [["bridge", 1, q] for q in range(2)] + [["clip_b.mp4", i] for i in range(8)]
        labels, src, bounds, bridges = sb.from_plan({"frame_map": fm}, ["clip_a.mp4", "clip_b.mp4"], len(fm))
        self.assertEqual(bounds, [12])
        self.assertEqual(bridges, [2])
        self.assertEqual(int(labels[11]), 0)
        self.assertEqual(int(src[11]), -1)
        _, _, bounds, _ = sb.from_plan({"frame_map": fm, "seams": [{"out": 11}]}, ["clip_a.mp4", "clip_b.mp4"],
                                       len(fm))
        self.assertEqual(bounds, [11])
        with self.assertRaises(ValueError):
            sb.from_plan({"frame_map": fm}, ["clip_a.mp4", "clip_b.mp4"], len(fm) + 1)

    def test_aligner_finds_cut_between_two_clips(self):
        rng = np.random.default_rng(0)
        z = lambda x: ((x - x.mean(1, keepdims=True)) / x.std(1, keepdims=True)).astype(np.float32)
        A, B = z(rng.standard_normal((100, 64))), z(rng.standard_normal((80, 64)))
        out = np.vstack([A[:90], B[2:60]])  # A tới khung 89, B vào từ khung 2
        labels, src, match, bounds = sb.align(out, [A, B])
        self.assertEqual(bounds, [90])
        self.assertEqual((int(src[89]), int(src[90])), (89, 2))
        self.assertGreater(float(match.min()), 0.99)

    def test_aggregate_is_byte_stable(self):
        job = {"job": 1, "frames": 720, "target_frames": 720, "positions": "plan", "bridge_frames": 0,
               "seams": [{**_seam(jump_whole=3.5), "job": 1, "seam": 1, "frame": 100, "clip_a": "a", "clip_b": "b",
                          "model_a": "lite", "model_b": "lite", "kind": "direct", "b_head": 1.2}],
               "random": [{**_seam(), "J": 0}]}
        a = sb._dump(sb.aggregate([job], _nat()))
        b = sb._dump(sb.aggregate([json.loads(json.dumps(job))], _nat()))
        self.assertEqual(a, b)
        s = json.loads(a)
        self.assertEqual((s["visibly_bad"], s["flag_counts"]["JUMP"], s["duration"]["1"]["error"]), (1, 1, 0))

    def test_manifest_pair_sets_are_frozen(self):
        man = sb.load_manifest()
        sizes = {k: len(v) for k, v in man["pairs"].items()}
        self.assertEqual(sizes, {"D": 8, "M": 2, "L1": 5, "L2": 25, "R": 65})
        self.assertEqual(man["bench_jobs"], [37, 38, 39, 41, 42, 43, 44, 45])
        n_seams = sum(sum(c["use"] for c in man["jobs"][str(j)]["clips"]) - 1 for j in man["bench_jobs"])
        self.assertEqual(n_seams, 25)
        base = sb.load_baseline()
        self.assertEqual(base["bench"]["n_seams"], 25)
        self.assertAlmostEqual(base["natural"]["0"]["jump_whole"]["p95"], 2.2035, places=3)


if __name__ == "__main__":
    unittest.main()
