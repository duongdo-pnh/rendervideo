"""Chế độ ghép đoạn (veo_source.pool): tìm chỗ hai clip có tư thế giống nhau để nhảy sang, không theo thứ tự."""
import math
import unittest
from unittest import mock

import numpy as np

from veo_source import pool


def _clip_feats(phase, frames=192, speed=0.08, size=64):
    """Khung giả: 'tư thế' là một góc chạy vòng tròn; hai clip cùng góc thì khung giống nhau."""
    rows = []
    for f in range(frames):
        a = phase + speed * f
        rows.append(np.array([math.cos(a + k) for k in np.linspace(0, 3, size)], np.float32) * 4)
    return rows


def _fake_features(phases, frames=192):
    def features(clips, check_cancel=lambda: None):
        rows, index = [], []
        for c, ph in enumerate(phases):
            for f, r in enumerate(_clip_feats(ph, frames)):
                rows.append(r)
                index.append((c, f))
        return np.stack(rows), index
    return features


class PoolTests(unittest.TestCase):
    def test_build_fills_the_target_from_several_clips_with_small_jumps(self):
        # 3 clip bắt đầu cùng ảnh gốc (cùng góc 0), mỗi clip 8 s: cần 20 s -> phải nhảy sang clip khác ở chỗ cùng
        # tư thế, gần như không phát lại đoạn cũ khi còn chất liệu mới.
        clips = [(f"/x/clip_0{k}.mp4", 0, 192) for k in (1, 2, 3)]
        with mock.patch.object(pool, "features", _fake_features([0.0, 0.0, 0.0])), \
                mock.patch.object(pool, "duplicates", return_value=set()):
            parts, report = pool.build(clips, 480)
        frames = sum(p[1] - p[6] + p[5] for p in parts)
        self.assertGreaterEqual(frames, 480)
        self.assertGreater(len({p[0] for p in parts}), 1)
        self.assertLess(report["worst_jump"], pool.JUMP_DIRECT)  # cùng tư thế: cắt thẳng, không nội suy
        self.assertLess(report["reused_seconds"], 2.0)  # còn chất liệu mới: chỉ lặp phần nhỏ ở cuối cho đủ
        self.assertNotIn("fallback", report)
        for path, keep, *_rest, skip in parts:
            self.assertGreaterEqual(keep - skip, pool.MIN_SEGMENT)

    def test_short_material_loops_good_segments(self):
        # Chỉ 1 clip 8 s mà cần 20 s: dùng lại đoạn đã phát ở chỗ nhảy êm (vòng tròn quay lại cùng tư thế).
        clips = [("/x/clip_01.mp4", 0, 192)]
        with mock.patch.object(pool, "features", _fake_features([0.0])), \
                mock.patch.object(pool, "duplicates", return_value=set()):
            parts, report = pool.build(clips, 480)
        self.assertGreaterEqual(sum(p[1] - p[6] + p[5] for p in parts), 480)
        self.assertGreater(report["reused_seconds"], 0)

    def test_duplicate_clip_is_dropped(self):
        feats = np.stack(_clip_feats(0.0, 96) + _clip_feats(0.0, 96) + _clip_feats(1.5, 96))
        index = [(c, f) for c in range(3) for f in range(96)]
        dist = pool.distances(feats)
        self.assertEqual(pool.duplicates(index, dist), {1})

    def test_plan_matches_the_simple_search_on_a_small_case(self):
        index = [(c, f) for c in range(2) for f in range(120)]
        feats = np.stack(_clip_feats(0.0, 120) + _clip_feats(0.0, 120))
        jumps, _ = pool.transitions(index, pool.distances(feats))
        segs, score = pool.plan(index, jumps, 200)
        made = sum(b - a + 1 for a, b, _ in segs) + sum(pool.join_frames(c) for _, _, c in segs[1:])
        self.assertGreaterEqual(made, 200)
        self.assertEqual(segs[0][0], 0)
        for (a, b, _), (c, _, _) in zip(segs, segs[1:]):
            self.assertIn(c, [j for _, j in jumps[b]])  # mỗi lần nhảy là một chỗ nhảy đã tìm thấy
        self.assertLess(score, 5)


if __name__ == "__main__":
    unittest.main()
