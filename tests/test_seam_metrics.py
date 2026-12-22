"""Bộ chỉ số mối nối dùng chung (veo_source/seam_metrics.py): kiểm trên mảng/khung tổng hợp, không đọc video thật.
Độ khớp với baseline measure.py trên 13 video đã kiểm ở cổng bước 1 (tools/seam_bench.py measure --raw)."""
import json
import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from veo_source import seam_metrics as sm  # noqa: E402

BENCH = ROOT / "tests" / "veo_bench"


def _series(n=120, seed=0, flip_at=None, slow=(), lap_jump=None, spike=None):
    """Chuỗi tổng hợp: người đi đều sang phải; flip_at = bước bắt đầu đi ngược; slow = các bước gần đứng yên;
    lap_jump = (khung, hệ số) độ nét đổi từ khung đó; spike = bước có chênh lệch xám lớn."""
    rng = np.random.default_rng(seed)
    m = n - 1
    fields = np.zeros((m, 8, 6, 2), np.float16)
    fields[..., 0] = 1.0
    if flip_at is not None:
        fields[flip_at:, ..., 0] = -1.0
    mag = 2.0 + 0.05 * rng.standard_normal(m)
    for k in slow:
        mag[k] = 0.1
        fields[k] = 0.0
    d = 1.0 + 0.05 * rng.standard_normal(m)
    if spike is not None:
        d[spike] = 4.0
    lap = 400.0 * (1 + 0.005 * rng.standard_normal(n))
    if lap_jump is not None:
        lap[lap_jump[0]:] *= lap_jump[1]
    Gf = (rng.random((n, 10, 8)) * 10).astype(np.float32)
    return sm.Series(n=n, face=(0.3, 0.1, 0.7, 0.4), person=(0.1, 0.0, 0.9, 0.97), face_src="given",
                     detect_frac=None, d_whole=d, d_face=d.copy(), Gf=Gf, mag=mag,
                     mvec=np.tile([1.0, 0.0], (m, 1)), fields=fields, lap_w=lap, lap_f=lap.copy())


def _nat():
    q = lambda p50, p95: {"p50": p50, "p95": p95, "p99": p95 * 1.2}
    lo = lambda p50, p05: {"p50": p50, "p05": p05, "p01": p05 * .8}
    row = {"jump_whole": q(1.36, 2.2), "jump_face": q(1.66, 4.94), "d12_face": q(1., 1.8), "freeze_n": q(0, 1),
           "speed_dev": q(.4, 1.41), "sharp_dev": q(.08, .29), "field_cos": lo(.47, -.28), "slow_min": lo(.62, .34),
           "inner_rev": lo(.3, -.6)}
    return {0: row, 6: row}


def _row(**kw):
    r = {"jump_whole": 1.0, "jump_face": 1.0, "d12_face": 1.0, "field_cos": 0.5, "speed_ratio": 1.0, "freeze_n": 0,
         "slow_min": 0.6, "sharp_face": 1.0, "join_frames": 0, "inner_rev": 0.5, "pop": 0.03, "ghost": 0.02}
    r.update(kw)
    return r


class SeamMetricsTests(unittest.TestCase):
    def test_clean_series_has_no_reversal_and_small_jump(self):
        r = sm.metrics(_series(), 60)
        self.assertLess(r["jump_whole"], 1.3)
        self.assertAlmostEqual(r["field_cos"], 1.0, places=3)
        self.assertAlmostEqual(r["inner_rev"], 1.0, places=3)
        self.assertEqual(r["freeze_n"], 0)
        self.assertLess(r["pop"], 0.05)

    def test_jump_and_reversal_at_cut(self):
        s = _series(flip_at=60, spike=59)       # bước cắt s = p-1 = 59
        r = sm.metrics(s, 60)
        self.assertGreater(r["jump_whole"], 3.5)
        self.assertEqual(r["jump_at"], 0)
        self.assertAlmostEqual(r["field_cos"], -1.0, places=3)
        # đảo chiều đúng ở chỗ cắt không phải đảo chiều *bên trong* B
        self.assertAlmostEqual(r["inner_rev"], 1.0, places=3)

    def test_inner_rev_finds_reversal_inside_b(self):
        r = sm.metrics(_series(flip_at=70), 60)  # B đổi hướng 11 bước sau chỗ cắt
        self.assertAlmostEqual(r["inner_rev"], -1.0, places=3)
        self.assertGreaterEqual(r["inner_at"], sm.INNER_FROM)
        self.assertLessEqual(r["inner_at"], sm.INNER_TO)
        self.assertAlmostEqual(r["field_cos"], 1.0, places=3)
        # sau s+24 thì ngoài cửa sổ
        self.assertAlmostEqual(sm.metrics(_series(flip_at=95), 60)["inner_rev"], 1.0, places=3)

    def test_inner_rev_ignores_slow_windows(self):
        # đổi hướng giữa đoạn gần đứng yên: hai phía chậm hơn 0.5 median thì không chấm
        s = _series(flip_at=70, slow=range(64, 77))
        self.assertGreater(sm.inner_rev(s, 60)[0], 0.9)
        s = _series(slow=range(59, 90))
        self.assertEqual(sm.inner_rev(s, 60), (None, None))
        self.assertEqual(sm.metrics(s, 60)["field_cos"], None)

    def test_pop_sees_single_frame_texture_change(self):
        s = _series(lap_jump=(64, 0.8))          # độ nét giảm 20% ở một khung trong cửa sổ
        r = sm.metrics(s, 60)
        self.assertAlmostEqual(r["pop"], abs(np.log2(0.8)), delta=0.02)
        self.assertAlmostEqual(r["pop_face"], r["pop"], places=6)
        # ngoài cửa sổ [p-2, p+14] thì không tính
        self.assertLess(sm.metrics(_series(lap_jump=(80, 0.8)), 60)["pop"], 0.05)
        # cầu J khung nằm trước p: cửa sổ nới về trước
        self.assertLess(sm.pop(_series(lap_jump=(56, 0.8)).lap_w, 60), 0.05)
        self.assertGreater(sm.pop(_series(lap_jump=(56, 0.8)).lap_w, 60, J=3), 0.3)

    def test_raw_values_round_to_json_values(self):
        s = _series(seed=3, flip_at=75)
        raw, out = sm.metrics(s, 50, 3, nd=None), sm.metrics(s, 50, 3)
        for k, v in out.items():
            if isinstance(v, float):
                nd = 2 if k in ("freeze_exp", "freeze_x") else 3
                self.assertEqual(round(raw[k], nd), v, k)

    def test_ghost(self):
        self.assertEqual(sm.ghost([0.40, None, 0.35], [0.5, 0.42]), (0.35, 0.35 - 0.42))
        self.assertEqual(sm.ghost([None], [0.5]), (None, None))
        self.assertEqual(sm.ghost([0.3], [None, None]), (None, None))

    def test_judge_keeps_baseline_rule_and_adds_full_rule(self):
        nat = _nat()
        clean = sm.judge(_row(), nat)
        self.assertEqual((clean["flags"], clean["ext_flags"], clean["full"]["visibly_bad"]), ([], [], False))
        # cờ mới không đổi luật cũ (để so được với baseline 14/25) nhưng vào luật đầy đủ
        j = sm.judge(_row(inner_rev=-0.7, pop=0.12), nat)
        self.assertEqual((j["flags"], j["visibly_bad"]), ([], False))
        self.assertEqual(j["ext_flags"], ["INNER", "POP"])
        self.assertTrue(j["full"]["visibly_bad"])
        self.assertEqual(sm.judge(_row(pop=0.16), nat)["full"]["strong"], ["POP"])
        g = sm.judge(_row(ghost=-0.07), nat)
        self.assertEqual((g["ext_flags"], g["ext_strong"]), (["GHOST"], []))
        self.assertEqual(sm.judge(_row(ghost=-0.11), nat)["ext_strong"], ["GHOST"])
        # thiếu số (không có face_id / không đủ nhanh) thì không chấm
        x = sm.judge(_row(inner_rev=None, ghost=None), nat)["ext_ratios"]
        self.assertEqual(sorted(x), ["POP"])
        self.assertGreater(sm.severity(_row(jump_whole=3.0), nat), 1.0)

    def test_calibrate_adds_new_metrics(self):
        rows = [dict(_row(inner_rev=v, pop=0.01 * i), J=0) for i, v in enumerate(np.linspace(-1, 1, 41))]
        nat = sm.calibrate(rows)
        self.assertAlmostEqual(nat[0]["inner_rev"]["p05"], -0.9, places=6)
        self.assertIn("pop", nat[0])
        self.assertAlmostEqual(nat[0]["jump_whole"]["p95"], 1.0)

    def test_frozen_natural_constant_matches_bench_fixtures(self):
        base = json.loads((BENCH / "baseline.json").read_text())["natural"]
        ext = json.loads((BENCH / "natural_ext.json").read_text())["natural"]
        self.assertEqual(sorted(sm.NATURAL), sorted(int(k) for k in base))
        for J, row in sm.NATURAL.items():
            for k in sm.HI:
                self.assertEqual(row[k], base[str(J)][k]["p95"], (J, k))
            for k in sm.LO:
                self.assertEqual(row[k], base[str(J)][k]["p05"], (J, k))
            self.assertEqual(row["inner_rev"], ext[str(J)]["inner_rev"]["p05"], J)
        # bảng gọn chấm giống bảng đầy đủ
        full = {int(J): {**base[J], **ext[J]} for J in base}
        r = _row(jump_whole=2.6, slow_min=0.3, inner_rev=-0.95, join_frames=3)
        self.assertEqual(sm.judge(r, full), sm.judge(r, sm.NATURAL))

    def test_primitives(self):
        rng = np.random.default_rng(1)
        T = rng.random((90, 32, 18)).astype(np.float32) * 50
        self.assertAlmostEqual(sm.step(T[0], T[0]), 0.0)
        self.assertAlmostEqual(sm.step(T[0], T[0] + 2), 2.0, places=5)
        self.assertGreater(sm.local_med(T, 45), 0)
        # ảnh tư thế không đổi khi đổi độ sáng/tương phản (grade)
        Z1, Z2 = sm.pose_image(T[:3]), sm.pose_image(T[:3] * 1.3 + 10)
        self.assertLess(float(np.abs(Z1 - Z2).max()), 1e-3)
        self.assertEqual(Z1.shape[1:], (sm.GH // 2, sm.GW // 2))

    def test_flow_speed_replaces_cut_step(self):
        frames = []
        for t in range(12):
            g = np.zeros((sm.GH, sm.GW), np.uint8)
            x = 40 + 3 * t + (40 if t >= 6 else 0)   # bước 5 -> 6 nhảy 43 px: chỗ cắt giữa hai render
            g[100:160, x:x + 30] = 220
            frames.append(g)
        raw = sm.flow_speed(frames)
        cut = sm.flow_speed(frames, cuts=(5,))
        self.assertGreater(raw[5], 2 * np.median(raw))
        self.assertAlmostEqual(cut[5] * 1.0, (cut[4] + cut[6]) / 2, places=5)
        np.testing.assert_array_equal(cut, sm.flow_speed(frames, cuts=(5,)))  # xác định

    def test_analyse_on_synthetic_frames_is_deterministic(self):
        def frames():
            for t in range(30):
                f = np.full((128, 72, 3), 40, np.uint8)
                f[30:60, 10 + t:30 + t] = 200
                f[::4, :, 1] = 90                     # chút texture để Laplacian khác 0
                yield f
        a = sm.analyse(frames, face_box=(0.2, 0.2, 0.5, 0.3))
        b = sm.analyse(frames, face_box=(0.2, 0.2, 0.5, 0.3))
        self.assertEqual((a.n, len(a.mag), len(a.lap_f), a.face_src), (30, 29, 30, "given"))
        np.testing.assert_array_equal(a.mag, b.mag)
        np.testing.assert_array_equal(a.lap_w, b.lap_w)
        self.assertEqual(sm.metrics(a, 15), sm.metrics(b, 15))
        self.assertGreater(float(np.median(a.mag)), 0.5)   # khối sáng đi 1 px/khung ở 72 px -> có flow


if __name__ == "__main__":
    unittest.main()
