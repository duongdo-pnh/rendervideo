"""Plan ghép clip (veo_source/joins.py) và render.render_plan: clip tổng hợp nhỏ, chỉ CPU, không mạng.
Bước 2 của đợt làm lại cách nối: null_plan phải cho đúng từng bit khung của render._frames hiện tại (khi không
chuyển chi tiết), frame_map ghi đúng chỗ nối, xuất hai lần giống từng byte."""
import dataclasses
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from veo_source import assemble, joins, render  # noqa: E402

W, H = 64, 96


def _clip(path, n, seed, dx=1.0):
    """Nền dốc màu + hình tròn đi ngang (luồng quang học có cái để bám), mã hoá gần như không mất."""
    rng = np.random.default_rng(seed)
    base = rng.integers(40, 200, 3)
    yy, xx = np.mgrid[0:H, 0:W]
    frames = []
    for i in range(n):
        f = np.empty((H, W, 3), np.uint8)
        for c in range(3):
            f[..., c] = np.clip(base[c] + 0.6 * xx - 0.3 * yy + 5 * c, 0, 255)
        cv2.circle(f, (int(12 + dx * i) % W, 40 + (i % 7)), 9, (250, 240, 30), -1)
        frames.append(f)
    cmd = [assemble.ffmpeg_bin(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
           "-s", f"{W}x{H}", "-r", "24", "-i", "-", "-c:v", "libx264", "-crf", "1", "-pix_fmt", "yuv444p", str(path)]
    subprocess.run(cmd, input=b"".join(f.tobytes() for f in frames), check=True)
    return path


def _hashes(frames):
    return [hashlib.sha1(np.ascontiguousarray(f).tobytes()).hexdigest() for f in frames]


def _ramp(g, s):
    return np.float32([g, 1.0, 1.0]), np.float32([s, -1.5, 0.5])


class JoinsPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cv2.setNumThreads(1)
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        a, b, c, e = (_clip(d / f"clip_0{i}.mp4", 30, i, dx=1.0 + i / 2) for i in range(1, 5))
        move = np.float32([[1.01, 0, -0.4], [0, 1.01, 0.7]])
        # A nối thẳng sang B (bỏ khung đầu B), C bắt đầu lại (3 khung bắc cầu, giữ khung đầu), D kiểu ghép đoạn
        # (2 khung bắc cầu, bỏ 4 khung đầu)
        cls.parts = [(a, 24, _ramp(1.05, 2.0), move, None),
                     (b, 26, _ramp(0.97, -1.0), None, _ramp(1.02, 1.0), 0),
                     (c, 20, None, move, None, 3),
                     (e, 28, None, None, None, 2, 4)]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _legacy(self, parts, detail):
        # _frames hôm nay, tắt chuyển chi tiết (null plan không có bước đó)
        with patch.object(render, "HANDOFF_JOIN_MAX", 0):
            return list(render._frames(parts, W, H, False, {"cleaned_frames": 0}, detail=detail))

    def test_null_plan_frames_equal_legacy_frames(self):
        plan = joins.null_plan(self.parts)
        detail = render.detail_levels(self.parts)
        self.assertEqual([c.detail for c in plan.cuts], detail or [0.0] * 4)
        new = list(render.plan_frames(plan, W, H))
        self.assertEqual(len(new), render._frame_count(self.parts))
        self.assertEqual(_hashes(new), _hashes(self._legacy(self.parts, detail)))

    def test_frame_map_records_cuts_bridges_and_seam_positions(self):
        plan = joins.null_plan(self.parts)
        fm = plan.frame_map
        self.assertEqual(fm[0], (0, 0))
        self.assertEqual(fm[23], (0, 23))
        self.assertEqual(fm[24], (1, 1))                      # khung đầu B trùng khung cuối A: bỏ
        self.assertEqual(fm[49:52], (("bridge", 2, 0), ("bridge", 2, 1), ("bridge", 2, 2)))
        self.assertEqual(fm[52], (2, 0))
        self.assertEqual(fm[72:75], (("bridge", 3, 0), ("bridge", 3, 1), (3, 4)))
        self.assertEqual(plan.outs(), [24, 52, 74])
        self.assertEqual([(s.kind, s.bridge) for s in plan.seams], [("direct", 0), ("free", 3), ("free", 2)])
        self.assertEqual(len(fm), 24 + 25 + 3 + 20 + 2 + 24)

    def test_plan_is_frozen_and_round_trips_through_json(self):
        plan = joins.null_plan(self.parts, target=90)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            plan.cuts[0].keep = 3
        data = json.loads(json.dumps(plan.to_json(), sort_keys=True))
        self.assertEqual(joins.Plan.from_json(data), plan)
        self.assertEqual(data["version"], joins.PLAN_VERSION)
        self.assertEqual(data["clips"], ["clip_01.mp4", "clip_02.mp4", "clip_03.mp4", "clip_04.mp4"])
        self.assertEqual([s["out"] for s in data["seams"]], [24, 52, 74])
        # màu/vị trí qua JSON vẫn cho đúng từng bit khung
        again = joins.Plan.from_json(data)
        self.assertEqual(_hashes(render.plan_frames(again, W, H)), _hashes(render.plan_frames(plan, W, H)))
        with self.assertRaises(ValueError):
            joins.Plan.from_json(dict(data, version=joins.PLAN_VERSION + 1))

    def test_frames_left_out_of_frame_map_are_skipped(self):
        plan = joins.null_plan(self.parts)
        full = _hashes(render.plan_frames(plan, W, H))
        keep = [k for k in range(len(plan.frame_map)) if k not in (5, 6, 30, 60, len(plan.frame_map) - 1)]
        cut = dataclasses.replace(plan, frame_map=tuple(plan.frame_map[k] for k in keep))
        self.assertEqual(_hashes(render.plan_frames(cut, W, H)), [full[k] for k in keep])
        self.assertEqual(cut.outs(), [22, 49, 70])  # vị trí chỗ nối dịch theo số khung bỏ phía trước

    def test_frame_map_out_of_order_is_an_error(self):
        plan = joins.null_plan(self.parts)
        fm = list(plan.frame_map)
        fm[10], fm[11] = fm[11], fm[10]
        with self.assertRaises(assemble.AssembleError):
            list(render.plan_frames(dataclasses.replace(plan, frame_map=tuple(fm)), W, H))
        with self.assertRaises(assemble.AssembleError):
            joins.null_plan([(self.parts[0][0], 1), (self.parts[1][0], 1)])  # clip sau không còn khung nào

    def test_render_plan_encodes_once_and_is_byte_identical(self):
        plan = joins.null_plan(self.parts)
        with tempfile.TemporaryDirectory() as d:
            outs = [Path(d) / "a.mp4", Path(d) / "b.mp4"]
            infos = []
            for out in outs:
                with patch.object(render, "_encoder", wraps=render._encoder) as enc:
                    infos.append(render.render_plan(plan, out, {}))
                self.assertEqual(enc.call_count, 1)
                self.assertNotIn("yuv444p", enc.call_args.args)  # bản cuối, không bản trung gian
            self.assertEqual(outs[0].read_bytes(), outs[1].read_bytes())
            info = infos[0]
            self.assertEqual(info["frames"], len(plan.frame_map))
            self.assertEqual(info["seams_at"], plan.outs())
            self.assertEqual(info["plan"], plan.to_json())
            cap = cv2.VideoCapture(str(outs[0]))
            n = 0
            while cap.read()[0]:
                n += 1
            cap.release()
            self.assertEqual(n, len(plan.frame_map))


if __name__ == "__main__":
    unittest.main()
