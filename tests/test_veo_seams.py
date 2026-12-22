"""Rà mối nối trên CPU, AGY giả, không truy cập mạng."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from veo_source import render, seam_agent, seams


class SeamReviewTests(unittest.TestCase):
    def test_agy_reject_is_distinct_from_missing_and_bad_answers(self):
        with tempfile.TemporaryDirectory() as d, patch.object(seam_agent, "binary", return_value="fake"), \
                patch.object(seam_agent, "seam_sheet"), patch.object(seam_agent, "_run") as run:
            run.return_value = {"joins": [
                {"image": "seam_01.png", "option": 0, "reason": "méo tay"},
                {"image": "seam_02.png", "option": 2, "reason": "khớp"},
                {"image": "seam_03.png", "option": False, "reason": "lỗi"}]}
            choices = [{}, {}]
            answers = seam_agent.ask(Path(d), {i: choices for i in range(1, 5)})
            self.assertEqual(seams.decide(choices, answers[1]), (None, "rejected"))
            self.assertEqual(seams.decide(choices, answers[2]), (1, "agent"))
            for i in (3, 4):
                self.assertEqual(seams.decide(choices, answers.get(i)), (0, "cpu"))
            self.assertEqual(seams.decide([], None), (None, "none"))

    def test_region_detects_local_jump_with_static_background(self):
        a = np.zeros((320, 180, 3), np.uint8)
        b = a.copy()
        b[80:100, 45:65] = 100
        values = seams.measure([a]*4, [b], [a]*4, {"ảnh": (0, 0, 1, 1), "tay": (.25, .25, .4, .35)})
        self.assertLess(values["ảnh"], 1)
        self.assertGreater(values["tay"], 3)

    def _plan(self, advisor, count=2):
        base = {"cut_head": 0, "bridge": 1, "valid": True, "regions": {"ảnh": 1}, "motion": 1}
        options = [dict(base, cost=i, cut_tail=i, view={"id": i}) for i in range(count)]
        parts = [("a", 96, None, None, None, 0, 2), ("b", 96, None, None, None, 4, 6)]
        with patch.object(render, "_scan", return_value=(1, {95: None, 6: None}, [])), \
                patch.object(render, "detail_levels", return_value=[]), patch.object(seams, "_options", return_value=options), \
                patch.object(seams, "regions", return_value={}), patch.dict("sys.modules", {"mediapipe": None}):
            return seams.plan(parts, {"mode": "pool"}, 150, lambda: None, advisor)

    def test_agent_overrides_cpu_preserving_pool_head(self):
        parts, report = self._plan(lambda _: {1: {"option": 1}})
        self.assertEqual(parts[0][1], 95)
        self.assertEqual(parts[1][5:], (1, 6))
        self.assertEqual(report[0]["by"], "agent")
        self.assertEqual(report[0]["cpu"]["cut_tail"], 0)

    def test_no_agent_uses_best_but_rejection_preserves_original(self):
        parts, report = self._plan(lambda _: {})
        self.assertEqual(report[0]["by"], "cpu")
        self.assertEqual(parts[1][5], 1)
        parts, report = self._plan(lambda _: {1: {"reject": True, "reason": "lệch mặt"}})
        self.assertEqual(report[0]["by"], "rejected")
        self.assertTrue(report[0]["warning"])
        self.assertEqual(parts[1][5], 4)

    def test_retry_only_unseen_cuts(self):
        calls = []
        def advisor(views):
            calls.append([v["id"] for v in views[1]])
            return {1: {"reject": True, "reason": "méo"}} if len(calls) == 1 else {1: {"option": 0}}
        parts, report = self._plan(advisor, 6)
        self.assertEqual(calls, [[0, 1, 2, 3], [4, 5]])
        self.assertEqual(parts[0][1], 92)
        self.assertEqual(report[0]["by"], "agent")

    def test_final_check_uses_retimed_timestamp(self):
        info = {"seams": [{"bridge": 0, "boxes": {"ảnh": (0, 0, 1, 1)}}],
                "seams_at": [30], "pace": {"seams_at": [24]}, "fps": 24}
        with patch.object(cv2, "VideoCapture") as capture:
            capture.return_value.read.return_value = True, np.zeros((90, 160, 3), np.uint8)
            seams.verify("file", info, lambda: None)
        self.assertEqual(info["seams"][0]["seconds"], 1)
        self.assertNotIn("warning", info["seams"][0])

    def test_retry_uses_other_candidate_and_preserves_original_on_failure(self):
        parts, rows = self._plan(lambda _: {1: {"option": 1}})
        self.assertIsNone(seams.alternative(parts, rows))
        rows[0]["warning"] = "lỗi sau khi xuất"
        other, retry = seams.alternative(parts, rows)
        self.assertEqual(other[0][1], 96)
        self.assertEqual(parts[0][1], 95)
        self.assertNotIn("warning", retry[0])
        with tempfile.TemporaryDirectory() as d, patch.object(render, "render") as encode, \
                patch.object(seams, "verify") as verify, patch("veo_source.quality.check_source", return_value={"ok": True}):
            path = Path(d)/"source.mp4"
            path.write_bytes(b"old")
            def write(p, out, *args, **kwargs):
                out.write_bytes(b"new")
                return {"duration": 8}
            encode.side_effect = write
            info = {"duration": 8, "seams": rows}
            def run():
                return seams.retry_output(parts, info, path, {}, lambda: None, lambda *_: None, 180)
            verify.side_effect = lambda _, result, check: result["seams"][0].update(warning="bad")
            self.assertIs(run(), info)
            self.assertEqual(path.read_bytes(), b"old")
            verify.side_effect = None
            self.assertTrue(run()["retried"])
            self.assertEqual(path.read_bytes(), b"new")
