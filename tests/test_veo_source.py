"""Tạo source Veo 3: prompt, ghép xuôi/ngược, DB, API, worker, và điều khiển Flow trên một trang Flow giả."""
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from veo_source import assemble, prompts, quality  # noqa: E402


def _ffmpeg():
    exe = os.environ.get("FFMPEG_BIN") or shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = _ffmpeg()
HAS_FASTAPI = importlib.util.find_spec("fastapi") is not None and importlib.util.find_spec("multipart") is not None
HAS_PLAYWRIGHT = importlib.util.find_spec("playwright") is not None


def _make_clip(path, seconds=2.0, fps=24, size="32x48", ramp=True):
    """Clip thử: độ sáng tăng dần theo khung (ramp) để kiểm tra thứ tự khung sau khi ghép."""
    lum = "N*4" if ramp else "128"
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"nullsrc=size={size}:rate={fps}:duration={seconds},format=gray,geq=lum='{lum}'",
                    "-f", "lavfi", "-i", f"sine=duration={seconds}",
                    "-c:v", "libx264", "-crf", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   check=True)


def _lumas(path):
    raw = subprocess.run([FFMPEG, "-loglevel", "error", "-i", str(path), "-vf", "scale=1:1:flags=area",
                          "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, check=True).stdout
    return list(raw)


class PromptTests(unittest.TestCase):
    def test_default_template_matches_team_prompt_for_a_standing_woman(self):
        text = prompts.base_prompt(prompts.DEFAULT_TEMPLATE, {"gioi_tinh": "nu", "tu_the": "dung"})
        self.assertIn("Cô nhìn thẳng vào máy quay", text)
        self.assertIn("Hai tay luôn giữ ở ngang ngực", text)
        self.assertIn("Tư thế đứng thoải mái, thanh lịch và duyên dáng.", text)
        self.assertIn("không watermark.", text)
        self.assertNotIn("{", text)
        self.assertEqual(text.count("\n\n"), 2)  # ba đoạn như prompt gốc

    def test_man_sitting_holding_product(self):
        text = prompts.base_prompt(prompts.DEFAULT_TEMPLATE,
                                   {"gioi_tinh": "nam", "tu_the": "ngoi", "cam_san_pham": True})
        self.assertIn("Anh nhìn thẳng", text)
        self.assertIn("luôn cầm sản phẩm trên tay", text)
        self.assertIn("không buông sản phẩm", text)
        self.assertIn("Tư thế ngồi", text)
        self.assertNotIn("Cô ", text)

    def test_sales_template_uses_natural_gestures_and_keeps_the_mouth_closed(self):
        free = prompts.base_prompt(prompts.SALES_TEMPLATE, {"gioi_tinh": "nu", "tu_the": "dung"})
        self.assertIn("Cô đang giới thiệu", free)
        self.assertIn(prompts.GESTURES_FREE, free)
        self.assertIn("môi khép", free)
        self.assertIn("Không nói", free)
        self.assertNotIn("{", free)
        held = prompts.base_prompt(prompts.SALES_TEMPLATE, {"gioi_tinh": "nam", "tu_the": "ngoi", "cam_san_pham": True})
        self.assertIn(prompts.GESTURES_PRODUCT, held)
        self.assertNotIn(prompts.PRODUCT_GUARD, held)  # đoạn cầm sản phẩm đã dặn không buông
        self.assertIn("không đứng dậy", held)

    def test_custom_template_without_hands_placeholder_still_guards_product(self):
        text = prompts.base_prompt("{Nguoi} đứng yên.", {"cam_san_pham": True, "ghi_chu": "Nền trắng."})
        self.assertTrue(text.startswith("Cô đứng yên."))
        self.assertIn(prompts.PRODUCT_GUARD, text)
        self.assertTrue(text.endswith("Nền trắng."))

    def test_unknown_options_fall_back(self):
        o = prompts.options_from({"gioi_tinh": "x", "tu_the": "nam"})
        self.assertEqual((o["gioi_tinh"], o["tu_the"]), ("nu", "dung"))

    def test_policy_note_escalates_and_caps(self):
        self.assertEqual(prompts.policy_level_for({}), 0)
        self.assertEqual(prompts.policy_level_for({"nhay_cam": True}), 1)
        self.assertEqual(prompts.policy_level_for({}, failures=1), 1)
        self.assertEqual(prompts.policy_level_for({"nhay_cam": True}, failures=9), prompts.MAX_POLICY_LEVEL)
        self.assertEqual(prompts.final_prompt("abc", 0), "abc")
        once = prompts.final_prompt("abc", 1)
        self.assertIn(prompts.POLICY_NOTES[0], once)
        self.assertNotIn(prompts.POLICY_NOTES[1], once)
        both = prompts.final_prompt("abc", 2)
        self.assertIn(prompts.POLICY_NOTES[1], both)
        # Người dùng đã tự viết câu đó vào prompt: không lặp lại.
        self.assertEqual(prompts.final_prompt(once, 1), once)



class CreditTextTests(unittest.TestCase):
    def test_low_credit_warning_is_not_out_of_credits(self):
        from veo_source import flow
        rx = flow._rx("out_of_credits")
        self.assertIsNone(rx.search("Bạn sắp dùng hết tín dụng Google Flow. Tín dụng của bạn sẽ được đặt lại"))
        self.assertIsNone(rx.search("You are almost out of credits"))
        self.assertTrue(rx.search("Bạn đã hết tín dụng"))
        self.assertTrue(rx.search("Không đủ tín dụng để tạo video"))
        self.assertTrue(rx.search("You're out of credits"))

class AssembleMathTests(unittest.TestCase):
    def test_capcut_7_19_is_seven_seconds_nineteen_frames_at_30fps(self):
        self.assertAlmostEqual(assemble.KEEP_SECONDS, 7.6333, places=3)

    def test_frame_budget(self):
        self.assertEqual(assemble.pair_frames(183), 365)
        self.assertEqual(assemble.total_frames(3, 183, 2), 3 * 365 - 2 * 2)
        self.assertEqual(assemble.total_frames(3, 183, 0), 3 * 365 - 2)

    def test_auto_turn_estimate_needs_more_clips(self):
        self.assertEqual(assemble.pairs_needed(120, assemble.KEEP_SECONDS, 24, 2), 8)
        self.assertEqual(assemble.pairs_needed(120, assemble.KEEP_SECONDS, 24, 2, assemble.TURN_MIN_SECONDS), 10)
        self.assertEqual(assemble.covered_seconds([183, 183], 24, 2), (365 * 2 - 2) / 24)

    def test_ninety_seconds_needs_six_veo_clips(self):
        n = assemble.pairs_needed(90, assemble.KEEP_SECONDS, 24, 2)
        self.assertEqual(n, 6)
        self.assertGreaterEqual(assemble.total_frames(n, 183, 2), 90 * 24)
        self.assertLess(assemble.total_frames(n - 1, 183, 2), 90 * 24)


@unittest.skipUnless(FFMPEG, "cần ffmpeg")
class AssembleFfmpegTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = mock.patch.dict(os.environ, {"FFMPEG_BIN": FFMPEG})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pair_plays_forward_then_backward_without_a_repeated_turn_frame(self):
        clip = self.tmp / "c.mp4"
        _make_clip(clip, seconds=2.0)
        out = self.tmp / "out.mp4"
        info = assemble.assemble([clip], out, target_seconds=1, keep_seconds=1.0, blend_frames=0)
        self.assertEqual(info["keep_frames"], 24)
        lum = _lumas(out)
        self.assertEqual(len(lum), 47)  # 24 xuôi + 23 ngược
        peak = lum.index(max(lum))
        self.assertEqual(peak, 23)
        self.assertTrue(all(lum[i] < lum[i + 1] for i in range(23)))
        self.assertTrue(all(lum[i] > lum[i + 1] for i in range(23, 46)))
        self.assertLessEqual(abs(lum[0] - lum[-1]), 3)  # kết thúc ở khung ảnh gốc

    def test_join_reaches_target_and_drops_audio(self):
        clips = []
        for i in range(2):
            c = self.tmp / f"c{i}.mp4"
            _make_clip(c, seconds=2.0)
            clips.append(c)
        out = self.tmp / "src.mp4"
        info = assemble.assemble(clips, out, target_seconds=5, keep_seconds=1.0, blend_frames=2)
        lum = _lumas(out)
        self.assertEqual(len(lum), info["frames"])
        self.assertGreaterEqual(len(lum) / 24, 5)
        self.assertEqual(info["pairs"], 3)  # 2 clip không đủ 5s -> quay vòng
        self.assertEqual(info["clips_used"], 2)
        streams = subprocess.run([FFMPEG, "-hide_banner", "-i", str(out)], capture_output=True, text=True).stderr
        self.assertNotIn("Audio:", streams)
        # Không có bước nhảy độ sáng lớn ở mối nối (cặp nào cũng kết thúc/bắt đầu ở khung đầu).
        jumps = [abs(lum[i + 1] - lum[i]) for i in range(len(lum) - 1)]
        self.assertLessEqual(max(jumps), 8)

    def test_mismatched_clip_size_is_scaled_to_the_first(self):
        a, b = self.tmp / "a.mp4", self.tmp / "b.mp4"
        _make_clip(a, size="32x48")
        _make_clip(b, size="64x96")
        out = self.tmp / "o.mp4"
        info = assemble.assemble([a, b], out, target_seconds=3, keep_seconds=1.0)
        self.assertEqual((info["width"], info["height"]), (32, 48))
        self.assertEqual(assemble.probe(out)["width"], 32)


def _pattern(path, lum, seconds=2.0, fps=24, image=False):
    """Clip/ảnh thử 72x128: vằn sáng tối dịch chuyển chậm theo khung (biểu thức geq theo N)."""
    args = [FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi",
            "-i", f"nullsrc=size=72x128:rate={fps}:duration={seconds},format=gray,geq=lum='{lum}'"]
    args += ["-frames:v", "1", str(path)] if image else ["-c:v", "libx264", "-crf", "4", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(args, check=True)


_MOVING = "128+60*sin((X+Y/3+{n}*0.25)/6)"


@unittest.skipUnless(FFMPEG, "cần ffmpeg")
class QualityTests(unittest.TestCase):
    """Tự kiểm clip trên video thật (ffmpeg): đúng ảnh gốc + chuyển động đều thì đạt; lệch / nhảy / đứng thì loại."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.image = cls.tmp / "input.png"
        _pattern(cls.image, _MOVING.format(n=0), image=True)
        cls.clips = {}
        for name, lum in {
            "good": _MOVING.format(n="N"),
            "good2": "128+60*sin((X+Y/3-N*0.3)/6)",  # chuyển động khác, cùng khung đầu
            "late_start": _MOVING.format(n="(N+40)"),  # không bắt đầu từ ảnh gốc
            "cut": f"if(lt(N,24),{_MOVING.format(n='N')},128+60*sin(Y/4))",  # cắt sang cảnh khác ở giây 1
            "still": _MOVING.format(n=0),  # đứng hình
        }.items():
            cls.clips[name] = cls.tmp / f"{name}.mp4"
            _pattern(cls.clips[name], lum)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _check(self, *names):
        res = quality.check_clips([self.clips[n] for n in names], self.image, keep_seconds=7.6)
        return {n: res[i] for i, n in enumerate(names)}

    def test_good_clips_pass(self):
        res = self._check("good", "good2")
        for name, r in res.items():
            self.assertTrue(r["ok"], (name, r))
            self.assertLess(r["start"], quality.START_MAX)

    def test_each_defect_is_caught_with_a_reason(self):
        res = self._check("good", "late_start", "cut", "still")
        self.assertTrue(res["good"]["ok"])
        self.assertIn("Khung đầu lệch", res["late_start"]["problem"])
        self.assertIn("giây 1.0", res["cut"]["problem"])
        self.assertIn("Đứng hình", res["still"]["problem"])

    def test_only_checks_requested_clips(self):
        res = quality.check_clips([self.clips["good"], self.clips["cut"]], self.image, 7.6, only={1})
        self.assertEqual(list(res), [1])
        self.assertFalse(res[1]["ok"])

    def test_reference_follows_the_clips_when_the_image_is_framed_differently(self):
        # Ảnh gốc khác hẳn (ví dụ Flow thêm viền), nhưng các clip giống nhau: không loại oan.
        odd = self.tmp / "odd.png"
        _pattern(odd, "40", image=True)
        res = quality.check_clips([self.clips["good"], self.clips["good2"], self.clips["good"]], odd, 7.6)
        self.assertTrue(all(r["ok"] for r in res.values()), res)

    def test_assembled_source_from_good_clips_has_no_jump(self):
        out = self.tmp / "source.mp4"
        assemble.assemble([self.clips["good"], self.clips["good2"]], out, target_seconds=10, blend_frames=2)
        check = quality.check_source(out)
        self.assertTrue(check["ok"], check)

    def test_source_with_a_cut_clip_is_flagged(self):
        out = self.tmp / "source_cut.mp4"
        assemble.assemble([self.clips["good"], self.clips["cut"]], out, target_seconds=6, blend_frames=2)
        self.assertFalse(quality.check_source(out)["ok"])

    def test_turn_is_picked_at_the_slowest_moment(self):
        fps = 24
        steps = [1.0] * 182
        for i in range(150, 160):
            steps[i] = 0.1  # người mẫu gần đứng yên quanh giây 6,4
        keep = quality.pick_turn(steps, fps, 7.633, 6.0)
        self.assertTrue(150 <= keep - 1 <= 160, keep)
        self.assertEqual(quality.pick_turn(steps, fps, 7.633, 0), 183)  # cắt cứng: giữ hết
        self.assertGreaterEqual(quality.pick_turn([1.0] * 182, fps, 7.633, 6.0), 6 * fps)  # không sớm hơn 6 s

    def test_assemble_turns_each_clip_at_its_own_point(self):
        # Vằn dịch chuyển rồi dừng hẳn ở giây 1,25 -> tự chọn quay đầu ở đó (từ giây 1).
        clip = self.tmp / "pause.mp4"
        _pattern(clip, "128+60*sin((X+Y/3+min(N,30)*0.25)/6)", seconds=2.0)
        out = self.tmp / "turned.mp4"
        info = assemble.assemble([clip], out, target_seconds=1, keep_seconds=2.0, turn_min_seconds=1.0)
        self.assertTrue(1.25 <= info["turn_seconds"][0] <= 2.0, info)
        fixed = assemble.assemble([clip], out, target_seconds=1, keep_seconds=2.0, turn_min_seconds=0)
        self.assertEqual(fixed["turn_seconds"], [2.0])
        given = assemble.assemble([clip], out, target_seconds=1, keep_seconds=2.0, turns=[1.5])
        self.assertEqual(given["keep_frames"], 36)
        self.assertEqual(assemble.probe(out)["duration"] * 24 // 1, 71)  # 2*36-1 khung

    def test_clip_report_has_turn_point(self):
        r = quality.check_clips([self.clips["good"]], self.image, keep_seconds=1.9, turn_min_seconds=1.0)[0]
        self.assertTrue(1.0 <= r["turn"] <= 1.95, r)
        self.assertEqual(r["turn_min"], 1.0)

    def test_small_size_keeps_aspect(self):
        self.assertEqual(quality.small_size(720, 1280), (72, 128))
        self.assertEqual(quality.small_size(1280, 720), (128, 72))


@unittest.skipUnless(FFMPEG and importlib.util.find_spec("cv2"), "cần ffmpeg và OpenCV")
class RenderTests(unittest.TestCase):
    def test_forward_and_interpolation(self):
        from veo_source import render
        with tempfile.TemporaryDirectory() as tmp:
            clip, out = Path(tmp)/"input.mp4", Path(tmp)/"out.mp4"
            _make_clip(clip, seconds=1, size="192x256")
            for interp, rate, count in [(False, 24, 47), (True, 30, 59)]:
                info = render.render([(clip, 24), (clip, 24)], out, {"interpolate":interp}, lambda *_: None)
                self.assertEqual(assemble.probe(out)["fps"], rate)
                self.assertEqual(info["frames"], count)
                self.assertEqual(len(quality.frame_steps(out, (72, 96))), count-1)

    def test_green_guard_and_cancellation(self):
        import numpy as np
        from veo_source import render
        frame = np.full((1280, 720, 3), 200, dtype=np.uint8)
        self.assertFalse(render.clean_green(frame))
        frame[:] = [65, 155, 80]
        frame[-90:-70, -145:-65] = 245
        self.assertTrue(render.clean_green(frame))
        self.assertEqual(int(frame.max()), 155)
        with tempfile.TemporaryDirectory() as tmp:
            clip, out = Path(tmp)/"input.mp4", Path(tmp)/"out.mp4"
            _make_clip(clip, seconds=1, size="192x256")
            out.write_bytes(b"old")
            with self.assertRaisesRegex(RuntimeError, "cancel"):
                render.render([(clip, 24)], out, {}, mock.Mock(side_effect=RuntimeError("cancel")))
            self.assertEqual(out.read_bytes(), b"old")
            self.assertFalse(out.with_suffix(".part.mp4").exists())


class _TempDb:
    """jobs.db tạm cho veo_source.db."""

    def __enter__(self):
        from veo_source import db as vdb
        self.tmp = Path(tempfile.mkdtemp())
        self.patch = mock.patch.object(vdb, "DB_PATH", self.tmp / "jobs.db")
        self.patch.start()
        vdb.init_db()
        return vdb

    def __exit__(self, *exc):
        self.patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)


class DbTests(unittest.TestCase):
    def test_existing_job_table_gets_the_drive_columns(self):
        import sqlite3
        from veo_source import db as vdb
        tmp = Path(tempfile.mkdtemp())
        try:
            with sqlite3.connect(tmp / "jobs.db") as con:
                con.execute("CREATE TABLE veo_jobs (id INTEGER PRIMARY KEY, name TEXT NOT NULL, status TEXT, "
                            "image_path TEXT NOT NULL, options TEXT, prompt TEXT NOT NULL, template_id INTEGER, "
                            "target_seconds REAL NOT NULL, settings TEXT, clips_needed INTEGER NOT NULL, "
                            "clips TEXT, output_path TEXT, output_info TEXT, policy_failures INTEGER DEFAULT 0, "
                            "generations INTEGER DEFAULT 0, cancel_requested INTEGER DEFAULT 0, message TEXT, "
                            "error TEXT, debug TEXT, created_at TEXT, updated_at TEXT)")
                con.execute("INSERT INTO veo_jobs(name, status, image_path, prompt, target_seconds, clips_needed) "
                            "VALUES ('cũ', 'done', 'a.png', 'p', 60, 8)")
            with mock.patch.object(vdb, "DB_PATH", tmp / "jobs.db"):
                vdb.init_db()
                job = vdb.get_job(1)
            self.assertEqual(job["drive_pending"], 0)
            self.assertIsNone(job["drive_link"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_default_template_is_seeded_once(self):
        with _TempDb() as vdb:
            vdb.init_db()
            rows = vdb.list_prompts()
            self.assertEqual([r["body"] for r in rows], [prompts.SALES_TEMPLATE, prompts.DEFAULT_TEMPLATE])
            self.assertEqual(vdb.default_prompt()["name"], prompts.SALES_TEMPLATE_NAME)  # mẫu bán hàng (Omni)
            self.assertTrue(vdb.delete_prompt(rows[0]["id"]))
            self.assertFalse(vdb.delete_prompt(rows[1]["id"]))  # luôn còn ít nhất một mẫu
            other = vdb.save_prompt("Nam ngồi", "{Nguoi} ngồi.", is_default=True)
            vdb.init_db()  # khởi động lại: mẫu đã xoá không quay lại, mặc định của team giữ nguyên
            self.assertEqual([r["name"] for r in vdb.list_prompts()], ["Nam ngồi", prompts.DEFAULT_TEMPLATE_NAME])
            self.assertEqual(vdb.default_prompt()["id"], other["id"])
            self.assertTrue(vdb.delete_prompt(other["id"]))
            self.assertEqual(vdb.default_prompt()["is_default"], 1)

    def test_claim_prefers_reassemble_and_recovers_after_restart(self):
        with _TempDb() as vdb:
            a = vdb.create_job("a", "/x/a.png", {}, "p", None, 90, {}, 6)
            b = vdb.create_job("b", "/x/b.png", {}, "p", None, 90, {}, 6)
            vdb.update(b["id"], status="reassemble")
            first = vdb.claim_next()
            self.assertEqual((first["id"], first["status"]), (b["id"], "assembling"))
            second = vdb.claim_next()
            self.assertEqual((second["id"], second["status"]), (a["id"], "running"))
            self.assertIsNone(vdb.claim_next())
            vdb.recover_interrupted()
            self.assertEqual(vdb.get_job(a["id"])["status"], "pending")
            self.assertEqual(vdb.get_job(b["id"])["status"], "reassemble")

    def test_cancel_pending_is_immediate_running_is_flagged(self):
        with _TempDb() as vdb:
            a = vdb.create_job("a", "/x/a.png", {}, "p", None, 90, {}, 6)
            b = vdb.create_job("b", "/x/b.png", {}, "p", None, 90, {}, 6)
            vdb.update(b["id"], status="running")
            self.assertEqual(vdb.request_cancel(a["id"])["status"], "cancelled")
            self.assertEqual(vdb.request_cancel(b["id"])["status"], "running")
            self.assertTrue(vdb.cancel_requested(b["id"]))


class _FakeSession:
    """Thay FlowSession: mỗi lượt trả `outputs` video; lượt nằm trong `policy_on` thì báo vi phạm."""

    prompts_sent = []
    end_frames = []
    starts = []
    models = []
    policy_on = set()

    def __init__(self, debug_dir, log=print):
        self.calls = 0
        self.ui = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def open_project(self):
        pass

    def frame_attached(self):
        return False

    def choose_frames_mode(self):
        pass

    def apply_settings(self, **kw):
        _FakeSession.models.append(kw.get("model"))
        return {"model": "Omni 1.2 Flash"} if kw.get("model") == "omni" else {}

    def generate(self, prompt, image_path, expected, timeout=None, on_wait=None, end_image_path=None):
        from veo_source import flow
        _FakeSession.prompts_sent.append(prompt)
        _FakeSession.end_frames.append(end_image_path)
        _FakeSession.starts.append(Path(image_path).name)
        n = len(_FakeSession.prompts_sent)
        if on_wait:
            on_wait(5, 0)
        if n in _FakeSession.policy_on:
            raise flow.PolicyRejected(debug="policy-1.png")
        return [f"https://fake/{n}-{i}.mp4" for i in range(expected)]

    def download(self, src, dst):
        Path(dst).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 100)
        return dst


class WorkerTests(unittest.TestCase):
    def setUp(self):
        import veo_worker
        self.w = veo_worker
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(veo_worker, "JOBS_DIR", self.tmp / "veo"),
                        mock.patch.object(veo_worker.flow, "FlowSession", _FakeSession),
                        mock.patch.object(veo_worker.time, "sleep", lambda s: None),
                        mock.patch.object(veo_worker, "_check_size", return_value=None),
                        # render.render bị giả trong các test này (không ghi video) -> bỏ lượt làm đều nhịp
                        mock.patch.object(veo_worker.render, "even_pace", return_value={"max_shift": 0}),
                        mock.patch.object(veo_worker.seam_agent, "available", return_value=False)]
        for p in self.patches:
            p.start()
        self.db = _TempDb()
        self.vdb = self.db.__enter__()
        _FakeSession.prompts_sent = []
        _FakeSession.end_frames = []
        _FakeSession.starts = []
        _FakeSession.models = []
        _FakeSession.policy_on = set()
        self.assembled = []

        self.assemble_kw = []

        def fake_assemble(clips, output, **kw):
            self.assembled.append([Path(c).name for c in clips])
            self.assemble_kw.append(kw)
            Path(output).write_bytes(b"x")
            return {"duration": 91.2, "clips_used": len(clips), "pairs": len(clips)}

        self.patches.append(mock.patch.object(veo_worker.assemble, "assemble", fake_assemble))
        self.patches[-1].start()

        # Tự kiểm giả: clip có tên trong self.bad_files bị coi là lỗi (file giả không phải video thật).
        self.bad_files = set()
        self.checked = []
        self.turn_at = 7.6

        def fake_check(paths, image, keep_seconds, only=None, turn_min_seconds=None):
            out = {}
            for i, p in enumerate(paths):
                if only is None or i in only:
                    name = Path(p).name
                    self.checked.append(name)
                    bad = name in self.bad_files
                    out[i] = {"ok": not bad, "problem": "Nhảy hình / cắt cảnh ở giây 3.0" if bad else None,
                              "turn": self.turn_at, "turn_min": float(turn_min_seconds or 0)}
            return out

        self.source_check = {"ok": True, "problem": None, "jump": 2.0, "jump_at": 1.0, "motion": 0.7}
        for name, fn in (("check_clips", fake_check), ("check_source", lambda path: dict(self.source_check))):
            self.patches.append(mock.patch.object(veo_worker.quality, name, fn))
            self.patches[-1].start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.db.__exit__()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _job(self, options=None, needed=5, outputs=2):
        job = self.vdb.create_job("j", str(self.tmp / "in.png"), options or {}, "PROMPT", None, 10,
                                  {"outputs": outputs}, needed)
        return self.vdb.claim_next()

    def test_original_mode_starts_every_clip_from_the_image_and_joins_by_interpolation(self):
        # 20 s: mọi lượt gửi ảnh gốc, prompt nhắc về lại tư thế ảnh gốc (chuyển động đổi theo lượt); clip không
        # trở về gần ảnh gốc bị loại và tạo bù; ghép bằng render với đoạn nội suy giữa các clip.
        job = self._job(needed=3, outputs=1)
        settings = {"mode": "original", "outputs": 1, "interpolate": True}
        self.vdb.update(job["id"], settings=settings, target_seconds=20)
        job.update(settings=settings, target_seconds=20)
        images = []
        def check(path, original, check_cancel):
            self.assertEqual(Path(original).name, "in.png")
            ok = path.name != "clip_02.mp4"
            return {"ok": ok, "problem": None if ok else "Không trở về gần ảnh gốc", "keep_frames": 168}
        real_generate = _FakeSession.generate
        def generate(session, prompt, image_path, expected, **kw):
            images.append(Path(image_path).name)
            return real_generate(session, prompt, image_path, expected, **kw)
        with mock.patch.object(self.w.continuation, "anchor_check", check), \
                mock.patch.object(_FakeSession, "generate", generate), \
                mock.patch.object(self.w, "_ramps", return_value=("end", None)), \
                mock.patch.object(self.w, "_start_ramp", return_value="start") as start, \
                mock.patch.object(self.w.render, "render",
                                  return_value={"duration": 22.5, "clips_used": 3, "pairs": 0}) as encode:
            self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done", done["message"])
        self.assertEqual(images, ["in.png"] * 4)  # 3 clip đạt + 1 clip bù
        self.assertEqual(len({p.split("\n")[0] for p in _FakeSession.prompts_sent}), 4)  # chuyển động khác nhau
        for sent in _FakeSession.prompts_sent:
            self.assertIn("trở về gần đúng tư thế", sent)
            self.assertTrue(sent.endswith("PROMPT"))
        self.assertEqual(_FakeSession.end_frames, [None] * 4)
        parts = encode.call_args.args[0]
        self.assertEqual([Path(p[0]).name for p in parts], ["clip_01.mp4", "clip_03.mp4", "clip_04.mp4"])
        self.assertEqual(parts[0][1:], (168, "end", None, "start"))
        self.assertEqual(encode.call_args.kwargs, {"join_frames": self.w.JOIN_FRAMES})  # không nội suy về đầu
        self.assertEqual(start.call_args.kwargs, {"default": str(self.tmp / "in.png")})
        self.assertEqual(self.w._covered(done["clips"], settings), (3 * 168 + 2 * self.w.JOIN_FRAMES) / 24)
        self.assertEqual(self.assembled, [])

    def test_loop_mode_uses_the_image_as_start_and_end_and_joins_with_few_frames(self):
        # Vòng Omni: mỗi lượt 2 video Omni, Bắt đầu = Kết thúc = ảnh gốc; clip agy thấy hỏng giữa chừng bị loại (không
        # cắt giữa clip được) và tạo bù; ghép theo thứ tự với LOOP_JOIN_FRAMES khung chuyển tiếp.
        job = self._job(needed=2, outputs=2)
        settings = {"mode": "loop", "outputs": 2, "model": "omni"}
        self.vdb.update(job["id"], settings=settings, target_seconds=20)
        job.update(settings=settings, target_seconds=20)
        sent = []
        real_generate = _FakeSession.generate
        def generate(session, prompt, image_path, expected, **kw):
            sent.append((Path(image_path).name, Path(kw["end_image_path"]).name))
            return real_generate(session, prompt, image_path, expected, **kw)
        checks = []
        def check(path, original, check_cancel, **kw):
            checks.append(kw)
            return {"ok": True, "problem": None, "keep_frames": 190, "drift": 0.05}
        def review(work_dir, path, original, log, fps=24):
            good = 60 if Path(path).name == "clip_02.mp4" else 192
            return {"good_until": good, "cut": good, "frames": 192, "motion": "", "closest": good,
                    "restart": False, "problem": "đổi mặt" if good < 192 else None, "reason": ""}
        with mock.patch.object(_FakeSession, "generate", generate), \
                mock.patch.object(self.w.continuation, "anchor_check", check), \
                mock.patch.object(self.w.seam_agent, "available", return_value=True), \
                mock.patch.object(self.w.seam_agent, "review_clip", review), \
                mock.patch.object(self.w, "_ramps", return_value=("end", None)), \
                mock.patch.object(self.w, "_start_ramp", return_value="start"), \
                mock.patch.object(self.w.render, "render",
                                  return_value={"duration": 23.9, "clips_used": 3, "pairs": 0}) as encode:
            self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done", done["message"])
        self.assertEqual(set(sent), {("in.png", "in.png")})  # khung đầu và khung kết thúc đều là ảnh gốc
        self.assertTrue(_FakeSession.models and set(_FakeSession.models) == {"omni"})
        for prompt in _FakeSession.prompts_sent:
            self.assertIn("kết thúc đúng như ảnh khung kết thúc", prompt)
        self.assertEqual(checks[0], {"start_max": self.w.LOOP_START_MAX, "earliest": self.w.LOOP_EARLIEST,
                                     "drift_max": self.w.LOOP_DRIFT_MAX})
        bad = next(c for c in done["clips"] if c["file"] == "clip_02.mp4")
        self.assertFalse(bad["use"])
        self.assertIn("đổi mặt", bad["qa"]["problem"])
        parts = encode.call_args.args[0]
        self.assertNotIn("clip_02.mp4", [Path(p[0]).name for p in parts])
        self.assertEqual(len(parts), 3)  # 3 x 190 + 2 x 4 khung >= 20 s
        self.assertEqual(encode.call_args.kwargs, {"join_frames": self.w.LOOP_JOIN_FRAMES})

    def test_pool_mode_generates_from_the_image_and_assembles_segments_out_of_order(self):
        # Ghép đoạn: mỗi lượt 2 video từ ảnh gốc, prompt dặn hay về lại tư thế gốc; agy cắt phần hỏng; ghép bằng
        # pool.build (không theo thứ tự), rồi render + làm đều nhịp tới đủ thời lượng.
        job = self._job(needed=2, outputs=2)
        settings = {"mode": "pool", "outputs": 2, "model": "lite", "seam_agent": True}
        self.vdb.update(job["id"], settings=settings, target_seconds=12)
        job.update(settings=settings, target_seconds=12)
        images = []
        real_generate = _FakeSession.generate
        def generate(session, prompt, image_path, expected, **kw):
            images.append(Path(image_path).name)
            return real_generate(session, prompt, image_path, expected, **kw)
        reviews = {"clip_01.mp4": 100, "clip_02.mp4": 30}  # clip_02 hỏng từ giây 1.2 -> loại
        def review(work_dir, path, original, log, fps=24):
            good = reviews.get(Path(path).name, 192)
            return {"good_until": good, "cut": good, "frames": 192, "motion": "", "closest": good,
                    "restart": False, "problem": "méo tay" if good < 192 else None, "reason": ""}
        built = []
        def build(clips, target, check_cancel):
            built.append(([(Path(p).name, lo, hi) for p, lo, hi in clips], target))
            return [(clips[-1][0], 192, None, None, None, 0, 0), (clips[0][0], 100, None, None, None, 6, 0)], \
                {"segments": [{}, {}], "worst_jump": 3.0, "reused_seconds": 0.0, "duplicates": []}
        with mock.patch.object(_FakeSession, "generate", generate), \
                mock.patch.object(self.w.seam_agent, "available", return_value=True), \
                mock.patch.object(self.w.seam_agent, "review_clip", review), \
                mock.patch.object(self.w, "_frame_total", return_value=192), \
                mock.patch.object(self.w.pool, "build", build), \
                mock.patch.object(self.w.render, "render",
                                  return_value={"duration": 12.0, "clips_used": 2, "pairs": 0,
                                                "seams_at": [192]}) as encode, \
                mock.patch.object(self.w.render, "even_pace", return_value={"frames": 288, "duration": 12.0}) as pace:
            self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done", done["message"])
        self.assertEqual(set(images), {"in.png"})  # mọi lượt từ ảnh gốc
        for sent in _FakeSession.prompts_sent:
            self.assertIn("lặp lại vài lần trong đoạn", sent)
            self.assertTrue(sent.endswith("PROMPT"))
        files, target = built[-1]
        self.assertNotIn("clip_02.mp4", [f for f, _, _ in files])
        self.assertIn(("clip_01.mp4", 0, 100), files)  # chỉ phần agy cho là dùng được
        self.assertEqual(target, 288)
        self.assertEqual([Path(p[0]).name for p in encode.call_args.args[0]][1], "clip_01.mp4")  # không theo thứ tự
        self.assertTrue(encode.call_args.kwargs.get("intermediate"))
        self.assertEqual(pace.call_args.kwargs["seams"], [192])
        self.assertEqual(pace.call_args.kwargs["min_frames"], 288)
        bad = next(c for c in done["clips"] if c["file"] == "clip_02.mp4")
        self.assertFalse(bad["use"])

    def test_flow_ui_is_switched_after_repeated_failures_and_the_job_continues(self):
        from veo_source import flow
        job = self._job(needed=1, outputs=1)
        uis = []
        real_open = _FakeSession.open_project
        def open_project(session):
            if flow.preferred_ui() == "classic":
                raise flow.FlowError("Mở dự án Flow nhưng không thấy ô nhập prompt.", step="open")
            session.ui = "agent"
            uis.append(session.ui)
            return real_open(session)
        with mock.patch.object(flow, "STATE_FILE", self.tmp / "state.json"), \
                mock.patch.object(_FakeSession, "open_project", open_project), \
                mock.patch.dict(os.environ, {"VEO_MAX_ERRORS": "3"}):
            os.environ.pop("VEO_FLOW_UI", None)
            self.w.run_job(job)
            self.assertEqual(flow.preferred_ui(), "agent")
            self.assertEqual(json.loads((self.tmp / "state.json").read_text())["ui_fails"]["agent"], 0)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done", done["message"])
        self.assertEqual(uis, ["agent"])

    def test_open_mouth_join_image_returns_with_omni_even_without_a_cycle(self):
        # Ảnh nối vẫn há miệng sau khi sửa (job 31: mặt dài dần qua các chỗ nối): nối tiếp suốt video cũng quay về
        # ảnh gốc bằng Omni như khi có chu kỳ (trước 21/12: nhảy về ảnh gốc rồi nội suy, mặt bị "nắn" — job 38).
        job = self._job(needed=2)
        settings = {"mode": "continuation", "outputs": 1, "model": "lite"}
        self.vdb.update(job["id"], settings=settings)
        job["settings"] = settings
        refs = []
        def inspect(path, ref, check_cancel, original=None, repaint=False, advisor=None, **kw):
            refs.append(Path(ref).name)
            self.w.continuation.anchor(path).touch()
            return {"ok": True, "keep_frames": 180, "next_prompt": "Motion " + path.name}
        def prepare(path, reference):
            out = self.w.continuation.next_image(path)
            out.touch()
            return out
        with mock.patch.object(self.w.continuation, "analyze", inspect), \
                mock.patch.object(self.w.continuation, "prepare_next", prepare), \
                mock.patch.object(self.w.continuation, "return_cut", return_value=(178, 0.05)), \
                mock.patch.object(self.w.continuation, "start_face_problem",
                                  return_value="miệng đang há 0.15 (ảnh gốc 0.03)") as face, \
                mock.patch.object(self.w, "_ramps", return_value=(None, None)), mock.patch.object(
                self.w.render, "render", return_value={"duration": 15, "clips_used": 2, "pairs": 0}) as encode:
            self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done", done["message"])
        self.assertEqual(refs, ["in.png", "clip_01.next.png"])
        self.assertEqual(Path(face.call_args.args[0]).name, "clip_01.next.png")
        self.assertEqual(_FakeSession.models, ["lite", "omni"])
        self.assertEqual([p and Path(p).name for p in _FakeSession.end_frames], [None, "in.png"])
        self.assertIn(self.w.continuation.RETURN_LINE, _FakeSession.prompts_sent[1])
        self.assertIn("returns", done["clips"][1])
        self.assertNotIn("restart", done["clips"][1])
        self.assertEqual(encode.call_args.args[0][1][1], 178)

    def test_chain_without_a_cycle_never_sends_an_end_frame(self):
        # 10 s: clip 1 từ ảnh gốc, clip 2 từ ảnh nối đã xử lý; clip lỗi được tạo bù. Video không lặp lại: không
        # khung "Kết thúc", không đổi model, không nội suy về khung đầu.
        job = self._job(needed=2)
        settings = {"mode": "continuation", "outputs": 2, "interpolate": True, "model": "lite"}
        self.vdb.update(job["id"], settings=settings)
        job["settings"] = settings
        refs = []
        def inspect(path, ref, check_cancel, original=None, repaint=False, advisor=None, **kw):
            refs.append(Path(ref).name)
            self.assertFalse(repaint)
            self.assertEqual(Path(original).name, "in.png")
            self.w.continuation.anchor(path).touch()
            return {"ok": path.name != "clip_02.mp4", "keep_frames": 180, "next_prompt": "Motion " + path.name}
        def prepare(path, reference):
            out = self.w.continuation.next_image(path)
            out.touch()
            return out
        with mock.patch.object(self.w.continuation, "analyze", inspect), \
                mock.patch.object(self.w.continuation, "prepare_next", prepare), \
                mock.patch.object(self.w.continuation, "return_cut") as cut, \
                mock.patch.object(self.w, "_ramps", return_value=(None, None)), mock.patch.object(
                self.w.render, "render", return_value={"duration": 15, "clips_used": 2, "pairs": 0}) as encode:
            self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done", done["message"])
        self.assertEqual(refs, ["in.png", "clip_01.next.png", "clip_01.next.png"])
        self.assertEqual(_FakeSession.end_frames, [None] * 3)
        self.assertEqual(_FakeSession.models, ["lite"] * 3)
        cut.assert_not_called()
        self.assertEqual(_FakeSession.prompts_sent[0], self.w.continuation.PACE_LINE + "\n"
                         + self.w.continuation.FACE_LINE + "\n\nPROMPT")
        self.assertIn("Motion clip_01.mp4", _FakeSession.prompts_sent[1])
        self.assertIn(self.w.continuation.PACE_LINE, _FakeSession.prompts_sent[1])
        parts = encode.call_args.args[0]
        self.assertEqual([p[0].name for p in parts], ["clip_01.mp4", "clip_03.mp4"])
        self.assertEqual(parts[-1][1], 180)
        self.assertEqual(encode.call_args.kwargs, {"intermediate": True})
        self.assertTrue(all(c["prepared"] for c in done["clips"]))
        self.assertFalse(any("returns" in c or "restart" in c for c in done["clips"]))
        self.assertFalse(self.assembled)

    def _run_cycle(self, clip_seconds, bad_return=(), bad_face=(), reset_every=3, faces=None, reviews=None,
                   lite_only=False, face_points=None, agent_cuts=False):
        """Job nối tiếp 10 s, cứ 3 clip quay về ảnh gốc; mỗi clip giữ 72 khung (clip quay về: 70). bad_face: ảnh nối
        há miệng / mặt dài. faces: {clip: (giống mặt gốc cả clip, ở ảnh nối)}."""
        job = self._job(needed=4)
        settings = {"mode": "continuation", "outputs": 1, "model": "lite", "final_model": "omni",
                    "reset_every": reset_every}
        if lite_only:
            settings = {"mode": "continuation", "outputs": 1, "model": "lite", "lite_only": True,
                        "reset_every": reset_every}
        if agent_cuts:
            settings["agent_cuts"] = True
        self.vdb.update(job["id"], settings=settings)
        job["settings"] = settings
        refs, cuts, self.repaints, self.advisors, self.limits = [], [], [], [], {}
        self.loop_cuts = []
        def loop_cut(path, original, keep, fps=24, move=None, early=None):
            self.loop_cuts.append((Path(path).name, keep))
            return keep - 10, 0.12
        repaints = self.repaints
        def inspect(path, ref, check_cancel, original=None, repaint=False, advisor=None, **kw):
            refs.append(Path(ref).name)
            repaints.append(repaint)
            self.advisors.append(advisor)
            self.limits[path.name] = (kw.get("until"), kw.get("motion"))
            self.w.continuation.anchor(path).touch()
            median, face = (faces or {}).get(path.name, (None, None))
            return {"ok": True, "problem": None, "keep_frames": 72, "next_prompt": "Motion " + path.name,
                    "face_median": median, "face": face}
        def return_cut(path, target, check_cancel):
            cuts.append((path.name, Path(target).name))
            return 70, (0.5 if path.name in bad_return else 0.1)
        def prepare(path, reference):
            out = self.w.continuation.next_image(path)
            out.touch()
            return out
        face = lambda image, original: "mặt dài 1.339 (ảnh gốc 1.280)" if Path(image).name in bad_face else None
        with mock.patch.object(self.w.continuation, "analyze", inspect), \
                mock.patch.object(self.w.continuation, "return_cut", return_cut), \
                mock.patch.object(self.w.continuation, "prepare_next", prepare), \
                mock.patch.object(self.w.continuation, "start_face_problem", face), \
                mock.patch.object(self.w, "CHAIN_CLIP_SECONDS", clip_seconds), \
                mock.patch.object(self.w.seam_agent, "review_clip",
                                  lambda work, path, original, log=None: (reviews or {}).get(Path(path).name)), \
                mock.patch.object(self.w.continuation, "loop_cut", loop_cut), \
                mock.patch.object(self.w.continuation, "restore_anchor",
                                  lambda path, keep: self.w.continuation.anchor(path).touch()), \
                mock.patch.object(self.w.continuation, "face_points",
                                  lambda path, original, keep, check, every=6: (face_points or {}).get(
                                      Path(path).name, [])), \
                mock.patch.object(self.w, "_ramps", return_value=(None, None)), mock.patch.object(
                self.w.render, "render", return_value={"duration": 12, "clips_used": 4, "pairs": 0}) as encode:
            self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done", done["message"])
        return done, refs, cuts, encode.call_args.args[0]

    def test_chain_returns_to_the_original_every_third_clip_and_restarts_from_it(self):
        # Clip 1, 2 nối tiếp (Lite), clip 3 dùng Omni kết thúc bằng ảnh gốc (clip không về gần ảnh gốc bị loại và
        # tạo lại), clip sau bắt đầu lại từ ảnh gốc bằng Lite.
        done, refs, cuts, parts = self._run_cycle(3.0, bad_return={"clip_03.mp4"})
        self.assertEqual(_FakeSession.models, ["lite", "lite", "omni", "omni", "lite"])
        self.assertEqual([p and Path(p).name for p in _FakeSession.end_frames],
                         [None, None, "in.png", "in.png", None])
        self.assertEqual(refs, ["in.png", "clip_01.next.png", "clip_02.next.png", "clip_02.next.png", "in.png"])
        self.assertEqual(cuts, [("clip_03.mp4", "in.png"), ("clip_04.mp4", "in.png")])
        self.assertEqual(self.repaints, [False, False, True, True, False])  # khung đầu Omni đo theo bố cục
        sent = _FakeSession.prompts_sent
        for prompt in sent[2:4]:
            self.assertIn(self.w.continuation.RETURN_LINE, prompt)
        self.assertIn(self.w.continuation.restart_hint(1), sent[4])
        self.assertNotIn(self.w.continuation.RETURN_LINE, sent[4])
        for i in (0, 1, 4):  # clip thường (cả clip đầu): giữ nhịp đều, không khựng đầu/cuối
            self.assertIn(self.w.continuation.PACE_LINE, sent[i])
        for prompt in sent:
            self.assertNotIn("giảm tốc", prompt)
        self.assertNotIn("Motion clip_04", sent[4])  # chu kỳ mới không kế thừa chuyển động clip trước
        clips = {c["file"]: c for c in done["clips"]}
        self.assertFalse(clips["clip_03.mp4"]["use"])
        self.assertIn("Không quay về gần ảnh gốc", clips["clip_03.mp4"]["qa"]["problem"])
        self.assertEqual(clips["clip_04.mp4"]["qa"]["keep_frames"], 70)
        self.assertTrue(clips["clip_05.mp4"]["restart"])
        self.assertEqual([p[0].name for p in parts], ["clip_01.mp4", "clip_02.mp4", "clip_04.mp4", "clip_05.mp4"])
        self.assertEqual([p[5] for p in parts], [0, 0, 0, self.w.JOIN_FRAMES])  # nội suy chỗ bắt đầu lại
        self.assertEqual(parts[-1][1], 72)  # clip cuối giữ nguyên điểm cắt, không quay về khung đầu

    def test_bad_face_join_returns_with_omni_instead_of_jumping_to_the_original(self):
        # Job 38: ảnh nối mặt dài -> nhảy về ảnh gốc rồi nội suy, mặt bị "nắn" ở chỗ nối. Có chu kỳ quay về: clip đó
        # quay về ảnh gốc luôn bằng Omni (mặt về đúng trong clip), chu kỳ mới đếm từ đó.
        done, refs, cuts, parts = self._run_cycle(3.0, bad_face={"clip_01.next.png"})
        self.assertEqual(_FakeSession.models[:3], ["lite", "omni", "lite"])
        self.assertEqual([p and Path(p).name for p in _FakeSession.end_frames[:3]], [None, "in.png", None])
        self.assertEqual(refs[:3], ["in.png", "clip_01.next.png", "in.png"])  # clip 3: chu kỳ mới từ ảnh gốc
        self.assertEqual(cuts[0], ("clip_02.mp4", "in.png"))
        self.assertIn(self.w.continuation.RETURN_LINE, _FakeSession.prompts_sent[1])
        clips = {c["file"]: c for c in done["clips"]}
        self.assertEqual(clips["clip_02.mp4"]["returns"], str(self.w.Path(done["image_path"])))
        self.assertTrue(clips["clip_03.mp4"]["restart"])
        self.assertNotIn("restart", clips["clip_02.mp4"])  # chỗ nối vào clip Omni: nối thẳng, không nhảy về ảnh gốc

    def test_continuous_chain_returns_with_omni_when_the_face_drifts(self):
        # Nối tiếp suốt video (tắt chu kỳ): mặt ở ảnh nối clip 2 chỉ còn 0,35 so với 0,6 của clip đầu -> clip 3
        # quay về ảnh gốc bằng Omni, clip 4 nối tiếp lại từ ảnh gốc.
        faces = {"clip_01.mp4": (0.6, 0.58), "clip_02.mp4": (0.45, 0.35), "clip_03.mp4": (0.5, 0.6)}
        with mock.patch.object(self.w.seam_agent, "available", return_value=False):
            done, refs, cuts, parts = self._run_cycle(3.0, reset_every=0, faces=faces)
        self.assertEqual(_FakeSession.models[:4], ["lite", "lite", "omni", "lite"])
        self.assertEqual([p and Path(p).name for p in _FakeSession.end_frames[:4]], [None, None, "in.png", None])
        self.assertEqual(refs[:4], ["in.png", "clip_01.next.png", "clip_02.next.png", "in.png"])
        clips = {c["file"]: c for c in done["clips"]}
        self.assertIn("returns", clips["clip_03.mp4"])
        self.assertTrue(clips["clip_04.mp4"]["restart"])
        ok = lambda median, face: {"qa": {"ok": True, "face_median": median, "face": face}}
        self.assertIsNone(self.w._face_drifted([ok(0.6, 0.58), ok(0.5, 0.52)]))  # sàn 0,36 + 0,15
        self.assertIn("0.45", self.w._face_drifted([ok(0.6, 0.58), ok(0.5, 0.45)]))

    def test_chained_clip_whose_face_drifts_below_the_floor_is_replaced_by_an_omni_return(self):
        # Job 42 clip 2 (Lite nối tiếp): giống mặt gốc 0,26 với clip đầu 0,6 -> loại; lượt bù quay về ảnh gốc bằng
        # Omni từ cùng ảnh nối (tạo lại Lite từ ảnh nối đó thì mặt lại trôi).
        faces = {"clip_01.mp4": (0.6, 0.58), "clip_02.mp4": (0.26, 0.27), "clip_03.mp4": (0.55, 0.6),
                 "clip_04.mp4": (0.55, 0.6)}
        with mock.patch.object(self.w.seam_agent, "available", return_value=False):
            done, refs, cuts, parts = self._run_cycle(3.0, reset_every=0, faces=faces)
        clips = {c["file"]: c for c in done["clips"]}
        self.assertFalse(clips["clip_02.mp4"]["use"])
        self.assertTrue(clips["clip_02.mp4"]["qa"]["face_low"])
        self.assertIn("dưới sàn 0.36", clips["clip_02.mp4"]["qa"]["problem"])
        self.assertEqual(_FakeSession.models[:4], ["lite", "lite", "omni", "lite"])
        self.assertEqual(refs[:4], ["in.png", "clip_01.next.png", "clip_01.next.png", "in.png"])
        self.assertIn("returns", clips["clip_03.mp4"])
        self.assertTrue(clips["clip_04.mp4"]["restart"])

    def test_anchor_agent_is_asked_only_when_the_next_clip_needs_the_frame(self):
        with mock.patch.object(self.w.seam_agent, "available", return_value=True):
            self._run_cycle(3.0, bad_return={"clip_03.mp4"})
        # clip 3, 4: quay về ảnh gốc (clip sau bắt đầu từ ảnh gốc); clip 5: clip cuối video
        self.assertEqual([a is not None for a in self.advisors], [True, True, False, False, False])

    def test_agent_review_limits_the_cut_and_rejects_a_clip_that_breaks_early(self):
        # Agent duyệt cả clip: clip 1 đúng tới khung 150, nên cắt ở 120 -> máy chỉ xét tới khung 123, prompt clip sau
        # dùng lời tả của agent, không hỏi thêm ảnh nối. Clip 2 hỏng từ giây 2 (< 4 s) -> loại, tạo lại.
        review = lambda good, cut, problem="": {"good_until": good, "cut": cut, "frames": 192, "problem": problem,
                                                "motion": "Tay ở bên phải khung hình đang hạ xuống.", "reason": "r"}
        reviews = {"clip_01.mp4": review(150, 120), "clip_02.mp4": review(49, 40, "ngón tay méo ở giây 2,3")}
        with mock.patch.object(self.w.seam_agent, "available", return_value=True):
            done, refs, cuts, parts = self._run_cycle(3.0, reviews=reviews)
        self.assertEqual(self.limits["clip_01.mp4"], (123, "Tay ở bên phải khung hình đang hạ xuống."))
        self.assertIsNone(self.advisors[0])
        clips = {c["file"]: c for c in done["clips"]}
        self.assertEqual(clips["clip_01.mp4"]["qa"]["review"]["cut"], 4.96)
        self.assertFalse(clips["clip_02.mp4"]["use"])
        self.assertIn("Agent thấy clip hỏng từ giây 2.0: ngón tay méo", clips["clip_02.mp4"]["qa"]["problem"])
        self.assertEqual(self.limits["clip_02.mp4"], (None, None))
        self.assertEqual(refs[:3], ["in.png", "clip_01.next.png", "clip_01.next.png"])  # tạo lại từ ảnh nối cũ

    def test_lite_only_restarts_from_the_original_instead_of_an_omni_return(self):
        # Toàn bộ Lite: hết chu kỳ 3 clip thì không tạo clip Omni quay về; clip 2 cắt ở khung gần ảnh gốc nhất và clip
        # 3 bắt đầu lại từ ảnh gốc bằng Lite, nối bằng nội suy.
        done, refs, cuts, parts = self._run_cycle(3.0, lite_only=True)
        self.assertEqual(set(_FakeSession.models), {"lite"})
        self.assertEqual(set(_FakeSession.end_frames), {None})
        self.assertEqual(refs[:3], ["in.png", "clip_01.next.png", "in.png"])
        self.assertEqual(self.loop_cuts[0], ("clip_02.mp4", 72))
        clips = {c["file"]: c for c in done["clips"]}
        self.assertTrue(clips["clip_02.mp4"]["restart_cut"])
        self.assertEqual(clips["clip_02.mp4"]["qa"]["keep_frames"], 62)
        self.assertTrue(clips["clip_03.mp4"]["restart"])
        self.assertEqual(cuts, [])
        for prompt in _FakeSession.prompts_sent:
            self.assertNotIn(self.w.continuation.RETURN_LINE, prompt)
        self.assertEqual(parts[2][5], self.w.JOIN_FRAMES)

    def test_lite_only_cuts_a_clip_before_its_face_drifts_and_drops_one_that_drifts_early(self):
        # Clip đầu giống mặt gốc 0,6 -> sàn 0,48. Clip 2 tụt dưới sàn từ khung 120 (5 s): chỉ dùng tới đó. Clip 3 tụt
        # từ khung 30: loại (mặt trôi), clip bù bắt đầu lại từ ảnh gốc.
        faces = {"clip_01.mp4": (0.6, 0.6), "clip_02.mp4": (0.55, 0.55), "clip_03.mp4": (0.4, 0.4),
                 "clip_04.mp4": (0.6, 0.6), "clip_05.mp4": (0.6, 0.6)}
        points = {"clip_02.mp4": [(f, 0.6 if f < 120 else 0.4) for f in range(0, 192, 6)],
                  "clip_03.mp4": [(f, 0.6 if f < 30 else 0.3) for f in range(0, 192, 6)]}
        with mock.patch.object(self.w.seam_agent, "available", return_value=False):
            done, refs, cuts, parts = self._run_cycle(3.0, reset_every=0, faces=faces, lite_only=True,
                                                      face_points=points)
        clips = {c["file"]: c for c in done["clips"]}
        self.assertEqual(self.limits["clip_02.mp4"][0], 120)
        self.assertEqual(clips["clip_02.mp4"]["qa"]["face_cut"], {"at": 5.0, "floor": 0.48})
        self.assertFalse(clips["clip_03.mp4"]["use"])
        self.assertTrue(clips["clip_03.mp4"]["qa"]["face_low"])
        self.assertIn("Mặt trôi khỏi mặt gốc từ giây 1.2", clips["clip_03.mp4"]["qa"]["problem"])
        self.assertEqual(refs[3], "in.png")  # clip bù bắt đầu lại từ ảnh gốc, Lite
        self.assertEqual(set(_FakeSession.models), {"lite"})
        self.assertTrue(clips["clip_04.mp4"]["restart"])

    def test_agent_decides_every_cut_and_when_to_restart(self):
        # Thử nghiệm agent_cuts: không phân tích trên máy (analyze không được gọi), chỗ cắt/động tác/loại clip/bắt đầu
        # lại từ ảnh gốc theo agent; khi ghép không chấm chỗ nối, không cắt đoạn khựng.
        def review(good, cut, closest, restart=False, problem=""):
            return {"good_until": good, "cut": cut, "closest": closest, "restart": restart, "frames": 192,
                    "motion": "Tay ở bên phải khung hình đang hạ xuống.", "problem": problem, "reason": "r"}
        reviews = {"clip_01.mp4": review(150, 100, 96), "clip_02.mp4": review(160, 100, 97, restart=True),
                   "clip_03.mp4": review(50, 40, 30, problem="ngón tay méo"),
                   "clip_04.mp4": review(192, 150, 140), "clip_05.mp4": review(192, 150, 140),
                   "clip_06.mp4": review(192, 150, 140)}
        with mock.patch.object(self.w.seam_agent, "available", return_value=True), \
                mock.patch.object(self.w.render, "tune_seams", side_effect=AssertionError("không chấm chỗ nối")):
            done, refs, cuts, parts = self._run_cycle(3.0, reset_every=0, lite_only=True, agent_cuts=True,
                                                      reviews=reviews)
        self.assertEqual(refs, [])  # analyze (MediaPipe, điểm mặt) không chạy
        clips = {c["file"]: c for c in done["clips"]}
        self.assertEqual(clips["clip_01.mp4"]["qa"]["keep_frames"], 100)
        self.assertIn("Tay ở bên phải khung hình đang hạ xuống.", _FakeSession.prompts_sent[1])
        # clip 2: agent bảo bắt đầu lại -> cắt ở khung giống ảnh gốc nhất (97); clip 3 (loại) và clip bù từ ảnh gốc
        self.assertEqual(clips["clip_02.mp4"]["qa"]["keep_frames"], 97)
        self.assertTrue(clips["clip_02.mp4"]["restart_cut"])
        self.assertEqual(_FakeSession.starts[:4], ["in.png", "clip_01.next.png", "in.png", "in.png"])
        self.assertTrue(clips["clip_04.mp4"]["restart"])
        self.assertFalse(clips["clip_03.mp4"]["use"])
        self.assertIn("Agent: clip hỏng từ giây 2.0: ngón tay méo", clips["clip_03.mp4"]["qa"]["problem"])
        self.assertEqual(set(_FakeSession.models), {"lite"})
        self.assertEqual(self.loop_cuts, [])

    def test_last_clip_of_the_video_does_not_return_to_the_original(self):
        # Clip 3 được dự tính là clip cuối video: không có clip sau nên không cần Omni quay về ảnh gốc.
        done, refs, cuts, parts = self._run_cycle(5.0)
        self.assertEqual(_FakeSession.models[:3], ["lite"] * 3)
        self.assertEqual(_FakeSession.end_frames[:3], [None] * 3)
        self.assertEqual(cuts, [])

    def test_repainted_omni_start_is_joined_smoothly(self):
        omni = {"model": "Omni 1.2 Flash", "qa": {"keep_frames": 192, "start": 4.3}}
        lite = {"model": "Veo 3.1 - Lite", "qa": {"keep_frames": 192, "start": 4.3}}
        clean = {"model": "Omni 1.2 Flash", "qa": {"keep_frames": 192, "start": 1.5}}
        self.assertEqual([self.w._join_for(c) for c in (omni, lite, clean)], [self.w.REPAINT_JOIN_FRAMES, 0, 0])
        clips = [{"qa": {"keep_frames": 192}}, omni]
        self.assertEqual(self.w._covered(clips, {"mode": "continuation"}),
                         (2 * 192 + self.w.REPAINT_JOIN_FRAMES) / 24)

    def test_chain_counts_restart_joins(self):
        clips = [{"qa": {"keep_frames": 192}}, {"qa": {"keep_frames": 192}}, {"qa": {"keep_frames": 192},
                                                                             "restart": True}]
        self.assertEqual(self.w._covered(clips, {"mode": "continuation"}),
                         (3 * 192 - 1 + self.w.JOIN_FRAMES) / 24)

    def _fake_drive(self, enabled=True, fail=False):
        drive = mock.MagicMock()
        drive.drive_enabled.return_value = enabled
        if fail:
            drive.upload_file.side_effect = RuntimeError("mạng lỗi")
        else:
            drive.upload_file.return_value = {"webViewLink": "https://drive/x"}
        return mock.patch.object(self.w, "gdrive", drive), drive

    def test_finished_source_is_queued_and_pushed_to_drive_like_renders(self):
        from datetime import datetime
        patch, drive = self._fake_drive()
        with patch:
            job = self._job()
            self.w.run_job(job)
            queued = self.vdb.next_drive_upload()
            self.assertEqual(queued["id"], job["id"])
            self.assertEqual(queued["drive_folder"], datetime.now().strftime("%d-%m-%Y"))  # thư mục ngày, như render
            self.w._upload_one(queued, lambda: True)
        drive.upload_file.assert_called_once()
        self.assertEqual(drive.upload_file.call_args.kwargs["name"], f"j_veo{job['id']}.mp4")
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["drive_link"], "https://drive/x")
        self.assertFalse(done["drive_pending"])
        self.assertIsNone(self.vdb.next_drive_upload())

    def test_failed_drive_upload_is_retried_later(self):
        patch, drive = self._fake_drive(fail=True)
        with patch, mock.patch.object(self.w, "_sleep_while", return_value=True):
            job = self._job()
            self.w.run_job(job)
            self.w._upload_one(self.vdb.next_drive_upload(), lambda: True)
        self.assertEqual(drive.upload_file.call_count, 1 + len(self.w.DRIVE_RETRY_DELAYS))
        done = self.vdb.get_job(job["id"])
        self.assertTrue(done["drive_pending"])
        self.assertIn("mạng lỗi", done["drive_error"])
        self.assertIsNotNone(done["drive_next_at"])
        self.assertIsNone(self.vdb.next_drive_upload())  # chưa tới giờ thử lại (5 tiếng)

    def test_akali_job_source_goes_to_its_result_folder(self):
        patch, drive = self._fake_drive()
        with patch:
            job = self._job()
            self.vdb.update(job["id"], drive_folder="veo__job77")
            job["drive_folder"] = "veo__job77"
            self.w.run_job(job)
        self.assertEqual(self.vdb.get_job(job["id"])["drive_folder"], "veo__job77")

    def test_policy_failure_is_marked_not_retryable_for_akali(self):
        _FakeSession.policy_on = set(range(1, 20))
        job = self._job()
        self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual((done["status"], done["error_retryable"]), ("failed", 0))

    def test_out_of_credits_is_remembered_and_another_machine_may_retry(self):
        from veo_source import flow
        def broke(*a, **k):
            raise flow.OutOfCredits()
        with mock.patch.object(_FakeSession, "generate", broke), \
                mock.patch.object(self.w.flow, "remember_credits") as remember:
            job = self._job()
            self.w.run_job(job)
        remember.assert_called_with(True)
        done = self.vdb.get_job(job["id"])
        self.assertEqual((done["status"], done["error_retryable"]), ("failed", 1))

    def test_source_is_not_queued_when_drive_is_off(self):
        patch, drive = self._fake_drive(enabled=False)
        with patch:
            job = self._job()
            self.w.run_job(job)
        self.assertFalse(self.vdb.get_job(job["id"])["drive_pending"])
        self.assertIsNone(self.vdb.next_drive_upload())

    def test_drive_file_name_is_ascii(self):
        self.assertEqual(self.w._drive_name({"name": "Người mẫu áo đỏ!", "id": 5}), "Nguoi_mau_ao_do_veo5.mp4")

    def test_chain_counts_distinct_frames(self):
        clips = [{"qa": {"keep_frames": 192}} for _ in range(3)]
        self.assertEqual(self.w._covered(clips, {"mode": "continuation"}), 574 / 24)

    def test_generates_until_enough_clips_then_assembles(self):
        job = self._job()
        self.assertTrue(self.w.run_job(job))
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done", done["message"])
        self.assertEqual(len(done["clips"]), 6)  # 3 lượt x 2 video (thừa 1 vẫn giữ)
        self.assertEqual(len(_FakeSession.prompts_sent), 3)
        self.assertEqual(self.assembled[0], [f"clip_{i:02d}.mp4" for i in range(1, 7)])
        self.assertEqual(_FakeSession.prompts_sent[0], "PROMPT")

    def test_bad_clips_are_dropped_and_replaced(self):
        self.bad_files = {"clip_02.mp4", "clip_03.mp4"}
        job = self._job(needed=4)
        self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done", done["message"])
        self.assertEqual(len(_FakeSession.prompts_sent), 3)  # 2 clip lỗi -> thêm 1 lượt
        used = [c["file"] for c in done["clips"] if c["use"]]
        self.assertEqual(used, ["clip_01.mp4", "clip_04.mp4", "clip_05.mp4", "clip_06.mp4"])
        self.assertEqual(self.assembled[0], used)
        self.assertFalse(done["clips"][1]["qa"]["ok"])
        self.assertIn("Nhảy hình", done["clips"][1]["qa"]["problem"])
        self.assertIn("đã tự loại 2 clip lỗi", done["message"])
        self.assertEqual(sorted(self.checked), [f"clip_{i:02d}.mp4" for i in range(1, 7)])  # mỗi clip kiểm 1 lần

    def test_too_many_bad_clips_stops_generating_and_uses_the_good_ones(self):
        self.bad_files = {f"clip_{i:02d}.mp4" for i in range(2, 50)}
        job = self._job(needed=4)
        with mock.patch.dict(os.environ, {"VEO_MAX_BAD_CLIPS": "3"}):
            self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done", done["message"])
        self.assertEqual(len(_FakeSession.prompts_sent), 2)  # 4 clip: 1 đạt, 3 lỗi -> dừng
        self.assertEqual(self.assembled[0], ["clip_01.mp4"])

    def test_all_clips_bad_fails_without_burning_more_credits(self):
        self.bad_files = {f"clip_{i:02d}.mp4" for i in range(1, 50)}
        job = self._job(needed=4)
        with mock.patch.dict(os.environ, {"VEO_MAX_BAD_CLIPS": "4"}):
            self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "failed")
        self.assertIn("đều lỗi", done["error"])
        self.assertEqual(len(_FakeSession.prompts_sent), 2)
        self.assertEqual(self.assembled, [])

    def test_source_jump_is_reported(self):
        self.source_check = {"ok": False, "problem": "Nhảy hình / cắt cảnh ở giây 57.5", "jump": 9.0, "jump_at": 57.5}
        job = self._job(needed=2)
        self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done")
        self.assertIn("CẦN XEM LẠI: Nhảy hình / cắt cảnh ở giây 57.5", done["message"])
        self.assertFalse(done["output_info"]["check"]["ok"])

    def test_early_turn_points_add_clips_until_the_duration_is_covered(self):
        # Clip quay đầu sớm (3 s) -> mỗi cặp ~6 s: 3 clip dự tính không đủ 30 s -> tự tăng số clip cần.
        self.turn_at = 3.0
        job = self.vdb.create_job("j", str(self.tmp / "in.png"), {}, "PROMPT", None, 30,
                                  {"outputs": 2, "turn_min_seconds": 3.0, "keep_seconds": 7.6}, 3)
        self.w.run_job(self.vdb.claim_next())
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done", done["message"])
        self.assertGreaterEqual(done["clips_needed"], 5)
        used = [c for c in done["clips"] if c["use"]]
        self.assertGreaterEqual(self.w._covered(used, done["settings"]), 30)
        self.assertEqual(self.assemble_kw[-1]["turns"], [3.0] * len(used))

    def test_fixed_cut_ignores_turns_measured_in_auto_mode(self):
        clips = [{"file": "a", "use": True, "qa": {"turn": 6.2, "turn_min": 6.0}}]
        self.assertEqual(self.w._turns(clips, {"turn_min_seconds": 6.0}), [6.2])
        self.assertEqual(self.w._turns(clips, {"turn_min_seconds": 0}), [None])

    def test_manual_choice_is_not_overridden_on_reassemble(self):
        self.bad_files = {"clip_02.mp4"}
        job = self._job(needed=2)
        self.w.run_job(job)
        clips = self.vdb.get_job(job["id"])["clips"]
        # Người dùng xem lại, thấy clip_02 vẫn dùng được -> chọn lại cả 3 clip rồi ghép lại.
        self.vdb.update(job["id"], clips=[dict(c, use=True) for c in clips], status="reassemble")
        self.w.run_job(self.vdb.claim_next())
        self.assertEqual(self.assembled[-1], [c["file"] for c in clips])

    def test_sensitive_product_sends_disclaimer_from_the_first_try(self):
        job = self._job(options={"nhay_cam": True}, needed=1)
        self.w.run_job(job)
        self.assertIn(prompts.POLICY_NOTES[0], _FakeSession.prompts_sent[0])

    def test_policy_rejection_escalates_the_note_and_retries(self):
        _FakeSession.policy_on = {1, 2}
        job = self._job(needed=2)
        self.w.run_job(job)
        sent = _FakeSession.prompts_sent
        self.assertEqual(sent[0], "PROMPT")
        self.assertIn(prompts.POLICY_NOTES[0], sent[1])
        self.assertIn(prompts.POLICY_NOTES[1], sent[2])
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["policy_failures"], 2)
        self.assertEqual(done["clips"][0]["policy_level"], 2)

    def test_gives_up_after_repeated_policy_rejections(self):
        _FakeSession.policy_on = set(range(1, 50))
        job = self._job(needed=2)
        with mock.patch.dict(os.environ, {"VEO_MAX_POLICY_RETRIES": "3"}):
            self.w.run_job(job)
        done = self.vdb.get_job(job["id"])
        self.assertEqual(done["status"], "failed")
        self.assertIn("chính sách", done["error"])
        self.assertEqual(len(_FakeSession.prompts_sent), 3)

    def test_not_logged_in_puts_the_job_back_in_the_queue(self):
        from veo_source import flow

        class NoLogin(_FakeSession):
            def open_project(self):
                raise flow.NotLoggedIn()

        job = self._job()
        with mock.patch.object(self.w.flow, "FlowSession", NoLogin):
            self.assertFalse(self.w.run_job(job))
        self.assertEqual(self.vdb.get_job(job["id"])["status"], "pending")

    def test_resume_keeps_downloaded_clips(self):
        job = self._job(needed=4)
        clips_dir = self.tmp / "veo" / str(job["id"]) / "clips"
        clips_dir.mkdir(parents=True)
        (clips_dir / "clip_01.mp4").write_bytes(b"x")
        (clips_dir / "clip_02.mp4").write_bytes(b"x")
        self.vdb.update(job["id"], clips=[{"file": "clip_01.mp4", "use": True}, {"file": "clip_02.mp4", "use": True},
                                          {"file": "clip_03.mp4", "use": True}])  # clip_03 đã mất file
        self.w.run_job(self.vdb.get_job(job["id"]))
        done = self.vdb.get_job(job["id"])
        self.assertEqual([c["file"] for c in done["clips"]], ["clip_01.mp4", "clip_02.mp4", "clip_03.mp4", "clip_04.mp4"])
        self.assertEqual(len(_FakeSession.prompts_sent), 1)

    def test_reassemble_uses_only_selected_clips_and_does_not_generate(self):
        job = self._job(needed=2)
        self.w.run_job(job)
        clips = self.vdb.get_job(job["id"])["clips"]
        self.vdb.update(job["id"], clips=[dict(c, use=(i == 1)) for i, c in enumerate(clips)], status="reassemble")
        sent = len(_FakeSession.prompts_sent)
        again = self.vdb.claim_next()
        self.w.run_job(again)
        self.assertEqual(self.assembled[-1], ["clip_02.mp4"])
        self.assertEqual(len(_FakeSession.prompts_sent), sent)

    def test_cancel_during_generation(self):
        job = self._job(needed=10)
        orig = _FakeSession.generate

        def cancel_then_generate(s, *a, **kw):
            self.vdb.request_cancel(job["id"])
            return orig(s, *a, **kw)

        with mock.patch.object(_FakeSession, "generate", cancel_then_generate):
            self.w.run_job(job)
        self.assertEqual(self.vdb.get_job(job["id"])["status"], "cancelled")


@unittest.skipUnless(HAS_FASTAPI, "cần fastapi + python-multipart")
class ApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend import veo

        self.tmp = Path(tempfile.mkdtemp())
        self.db = _TempDb()
        self.vdb = self.db.__enter__()
        self.patches = [mock.patch.object(veo, "JOBS_DIR", self.tmp / "veo"), mock.patch.object(veo, "_db_ready", True)]
        for p in self.patches:
            p.start()
        app = FastAPI()
        app.include_router(veo.router)
        self.c = TestClient(app)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.db.__exit__()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _create(self, **fields):
        data = {"name": "Mẫu A", "target_seconds": "90", "options": json.dumps({"gioi_tinh": "nam"})}
        data.update(fields)
        return self.c.post("/api/veo/jobs", data=data, files={"image": ("anh.png", b"\x89PNG....", "image/png")})

    def test_create_builds_prompt_from_the_default_template(self):
        r = self._create()
        self.assertEqual(r.status_code, 201, r.text)
        job = r.json()
        self.assertEqual(job["clips_needed"], 12)  # nối tiếp: đủ 90 s, clip 191 khung
        self.assertEqual(job["settings"]["mode"], "continuation")
        self.assertIn("Anh đang giới thiệu sản phẩm", job["prompt"])  # mẫu mặc định: bán hàng (Omni)
        self.assertEqual(job["status"], "pending")
        img = self.c.get(job["image_url"])
        self.assertEqual(img.status_code, 200)
        self.assertEqual(img.content, b"\x89PNG....")
        self.assertEqual(len(self.c.get("/api/veo/jobs").json()["jobs"]), 1)

    def test_new_jobs_ignore_obsolete_assembly_options(self):
        for mode, count in (("continuation", 12), ("loop", 12), ("pool", 15)):
            with self.subTest(mode=mode):
                response = self._create(mode=mode, keep_seconds="0", turn_min_seconds="1",
                                        blend_frames="20", interpolate="true")
                self.assertEqual(response.status_code, 201, response.text)
                job = response.json()
                self.assertEqual(job["clips_needed"], count)
                self.assertFalse(job["settings"]["interpolate"])
                self.assertTrue({"keep_seconds", "turn_min_seconds", "blend_frames"}.isdisjoint(job["settings"]))

    def test_continuation_settings(self):
        job = self._create(mode="continuation", outputs="4", interpolate="true", clean_logo="true").json()
        self.assertEqual(job["clips_needed"], 12)  # đủ 90 s (không lặp source), clip 191 khung
        self.assertEqual(job["settings"]["outputs"], 1)
        self.assertFalse(job["settings"]["interpolate"])  # đã bỏ nội suy 30 FPS: luôn 24 FPS
        self.assertTrue(job["settings"]["clean_logo"])
        for mode in ("unknown", "original", "reverse", "hybrid"):
            self.assertEqual(self._create(mode=mode).status_code, 422, mode)

    def test_smart_seams_toggle_without_generating(self):
        for mode in ("loop", "pool", "continuation"):
            job = self._create(mode=mode).json()
            self.assertTrue(job["settings"]["smart_seams"])
            self.vdb.update(job["id"], status="done", clips=[{"file": "one.mp4", "use": True}])
            response = self.c.post(f"/api/veo/jobs/{job['id']}/assemble",
                                   json={"use": ["one.mp4"], "smart_seams": True, "seam_agent": False})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["status"], "reassemble")
            self.assertTrue(response.json()["settings"]["smart_seams"])
            self.assertFalse(response.json()["settings"]["seam_agent"])

    def test_loop_settings(self):
        job = self._create(mode="loop", outputs="2", model="lite").json()
        self.assertEqual(job["settings"]["mode"], "loop")
        self.assertEqual(job["settings"]["model"], "omni")  # Lite bỏ qua khung "Kết thúc"
        self.assertEqual(job["clips_needed"], 12)  # 90 s / 7,9 s

    def test_pool_settings(self):
        job = self._create(mode="pool", outputs="2").json()
        self.assertEqual(job["settings"]["mode"], "pool")
        self.assertEqual(job["settings"]["outputs"], 2)  # mỗi lượt 2 video: nhiều chất liệu để ghép
        self.assertEqual(job["clips_needed"], 15)  # 90 s / 6 s dùng được mỗi clip

    def test_finished_source_can_be_queued_for_drive_again(self):
        job = self._create().json()
        self.assertEqual(self.c.post(f"/api/veo/jobs/{job['id']}/drive").status_code, 409)  # chưa có source
        out = self.tmp / "source.mp4"
        out.write_bytes(b"x")
        self.vdb.update(job["id"], status="done", output_path=str(out), drive_error="hỏng", drive_pending=0)
        with mock.patch("core.google_drive_upload.drive_enabled", return_value=True):
            r = self.c.post(f"/api/veo/jobs/{job['id']}/drive")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["drive_pending"])
        self.assertIsNone(r.json()["drive_error"])
        with mock.patch("core.google_drive_upload.drive_enabled", return_value=False):
            self.assertEqual(self.c.post(f"/api/veo/jobs/{job['id']}/drive").status_code, 409)

    def test_continuation_cycle_returns_with_omni(self):
        job = self._create(mode="continuation", reset_every="3").json()
        self.assertEqual(job["settings"]["reset_every"], 3)
        self.assertEqual(job["settings"]["final_model"], "omni")  # Lite bỏ qua khung "Kết thúc"
        plain = self._create(mode="continuation").json()["settings"]
        self.assertNotIn("reset_every", plain)
        self.assertEqual(plain["final_model"], "omni")  # tắt chu kỳ vẫn có thể quay về khi mặt trôi xa
        self.assertNotIn("seam_agent", plain)
        self.assertFalse(self._create(mode="continuation", seam_agent="false").json()["settings"]["seam_agent"])
        self.assertEqual(self._create(mode="continuation", reset_every="1").status_code, 422)
        lite = self._create(mode="continuation", reset_every="3", lite_only="true").json()["settings"]
        self.assertTrue(lite["lite_only"])  # toàn bộ Lite: không đổi sang Omni cho clip quay về
        self.assertNotIn("final_model", lite)

    def test_old_hybrid_job_can_still_be_reassembled_with_postprocessing(self):
        job = self.vdb.create_job("cũ", str(self.tmp / "a.png"), {}, "p", None, 60,
                                  {"mode": "hybrid", "turn_min_seconds": 4.0, "keep_seconds": 8.0}, 4)
        self.vdb.update(job["id"], status="done", clips=[{"file":"x.mp4", "use":True}])
        response = self.c.post(f"/api/veo/jobs/{job['id']}/assemble",
                               json={"use":["x.mp4"], "interpolate":True, "clean_logo":True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["settings"]["clean_logo"])
        self.assertFalse(response.json()["settings"]["interpolate"])  # ghép lại cũng ra 24 FPS

    def test_edited_prompt_is_kept_verbatim(self):
        job = self._create(prompt="Prompt tự viết").json()
        self.assertEqual(job["prompt"], "Prompt tự viết")

    def test_validation(self):
        self.assertEqual(self._create(target_seconds="5").status_code, 422)
        self.assertEqual(self._create(aspect="4:3").status_code, 422)
        self.assertEqual(self._create(outputs="9").status_code, 422)
        r = self.c.post("/api/veo/jobs", data={}, files={"image": ("a.gif", b"GIF", "image/gif")})
        self.assertEqual(r.status_code, 422)

    def test_preview_shows_first_send_with_disclaimer_for_sensitive(self):
        r = self.c.post("/api/veo/prompt/preview", json={"options": {"nhay_cam": True, "cam_san_pham": True}})
        body = r.json()
        self.assertIn("cầm sản phẩm", body["prompt"])
        self.assertNotIn(prompts.POLICY_NOTES[0], body["prompt"])
        self.assertIn(prompts.POLICY_NOTES[0], body["first_send"])

    def test_prompt_templates_crud(self):
        r = self.c.post("/api/veo/prompts", json={"name": "Ngồi", "body": "{Nguoi} ngồi."})
        pid = r.json()["id"]
        prev = self.c.post("/api/veo/prompt/preview", json={"template_id": pid, "options": {}}).json()
        self.assertEqual(prev["prompt"], "Cô ngồi.")
        self.assertEqual(len(self.c.get("/api/veo/prompts").json()["prompts"]), 3)  # 2 mẫu có sẵn + mẫu mới
        self.assertEqual(self.c.delete(f"/api/veo/prompts/{pid}").status_code, 200)
        first, only = [p["id"] for p in self.c.get("/api/veo/prompts").json()["prompts"]]
        self.assertEqual(self.c.delete(f"/api/veo/prompts/{first}").status_code, 200)
        self.assertEqual(self.c.delete(f"/api/veo/prompts/{only}").status_code, 409)

    def test_files_cannot_escape_the_job_folder(self):
        job = self._create().json()
        for bad in ("..%2F..%2Fjobs.db", ".hidden", "source.mp4"):
            self.assertEqual(self.c.get(f"/api/veo/jobs/{job['id']}/files/clip/{bad}").status_code, 404)
        self.assertEqual(self.c.get(f"/api/veo/jobs/{job['id']}/files/other/x.mp4").status_code, 404)
        self.assertEqual(self.c.get(f"/api/veo/jobs/{job['id']}/files/image/input.jpg").status_code, 404)

    def test_reassemble_and_more_only_after_the_job_stopped(self):
        job = self._create().json()
        self.assertEqual(self.c.post(f"/api/veo/jobs/{job['id']}/assemble", json={"use": []}).status_code, 409)
        clips_dir = self.tmp / "veo" / str(job["id"]) / "clips"
        clips_dir.mkdir(parents=True)
        (clips_dir / "clip_01.mp4").write_bytes(b"x")
        self.vdb.update(job["id"], status="done", clips=[{"file": "clip_01.mp4", "use": True}])
        self.assertEqual(self.c.post(f"/api/veo/jobs/{job['id']}/assemble", json={"use": ["nope.mp4"]}).status_code, 422)
        r = self.c.post(f"/api/veo/jobs/{job['id']}/assemble", json={"use": ["clip_01.mp4"], "target_seconds": 60})
        self.assertEqual(r.json()["status"], "reassemble")
        self.assertEqual(r.json()["target_seconds"], 60)
        self.vdb.update(job["id"], status="done")
        r = self.c.post(f"/api/veo/jobs/{job['id']}/more", json={"count": 3})
        self.assertEqual((r.json()["status"], r.json()["clips_needed"]), ("pending", 4))

    def test_delete_removes_files(self):
        job = self._create().json()
        self.assertEqual(self.c.delete(f"/api/veo/jobs/{job['id']}").status_code, 200)
        self.assertFalse((self.tmp / "veo" / str(job["id"])).exists())


class FlowHelpersTests(unittest.TestCase):
    def test_ui_switches_after_three_failures_in_a_row(self):
        from veo_source import flow
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(flow, "STATE_FILE", tmp / "s.json"), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VEO_FLOW_UI", None)
            self.assertEqual(flow.preferred_ui(), "classic")  # mặc định: tắt Tác nhân Flow mới
            self.assertIsNone(flow.ui_result("classic", False))
            self.assertIsNone(flow.ui_result("classic", True))  # thành công: đếm lại từ đầu
            self.assertIsNone(flow.ui_result("classic", False))
            self.assertIsNone(flow.ui_result("classic", False))
            self.assertEqual(flow.ui_result("classic", False), "agent")
            self.assertEqual(flow.preferred_ui(), "agent")
            # Giao diện mới cũng hỏng 3 lần -> quay lại giao diện cũ.
            for _ in range(2):
                self.assertIsNone(flow.ui_result("agent", False))
            self.assertEqual(flow.ui_result("agent", False), "classic")
            self.assertEqual(flow.preferred_ui(), "classic")
            # Lỗi ở giao diện không ưu tiên không làm đổi.
            for _ in range(4):
                self.assertIsNone(flow.ui_result("agent", False))
            self.assertEqual(flow.preferred_ui(), "classic")
            self.assertIsNone(flow.ui_result("unknown", False))

    def test_display_env_from_systemd_when_the_worker_has_none(self):
        from veo_source import flow
        out = "HOME=/h\nDISPLAY=:0\nXAUTHORITY=/run/user/1000/gdm/Xauthority\n"
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(flow.subprocess, "run", return_value=mock.Mock(stdout=out)):
            env = flow.display_env()
        self.assertEqual({k: env[k] for k in ("DISPLAY", "XAUTHORITY")},
                         {"DISPLAY": ":0", "XAUTHORITY": "/run/user/1000/gdm/Xauthority"})
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(flow.subprocess, "run", return_value=mock.Mock(stdout="HOME=/h\n")):
            self.assertEqual(flow.display_env(), {})

    def test_session_env_finds_dbus_without_any_session_variables(self):
        # Worker chỉ có HOME/LANG/USER/PATH: phải tự tìm /run/user/<uid> và D-Bus (keyring giữ cookie Google).
        from veo_source import flow
        run = Path(tempfile.mkdtemp())
        (run / "bus").touch()
        calls = []
        def fake_run(cmd, **kw):
            calls.append(kw["env"])
            return mock.Mock(stdout="DISPLAY=:1\n")
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(run)}, clear=True), \
                mock.patch.object(flow.subprocess, "run", fake_run):
            env = flow.session_env()
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], f"unix:path={run / 'bus'}")
        self.assertEqual(env["DISPLAY"], ":1")
        self.assertEqual(calls[0]["DBUS_SESSION_BUS_ADDRESS"], env["DBUS_SESSION_BUS_ADDRESS"])
        shutil.rmtree(run, ignore_errors=True)

    def test_final_clip_can_use_its_own_model(self):
        import veo_worker as w
        settings = {"model": "lite", "final_model": "omni"}
        self.assertEqual(w._model_for(settings, final=False), "lite")
        self.assertEqual(w._model_for(settings, final=True), "omni")
        self.assertEqual(w._model_for({"model": "lite"}, final=True), "omni")  # Lite bỏ qua khung "Kết thúc"
        self.assertEqual(w._model_for({"model": "fast"}, final=True), "fast")

    def test_visible_browser_needs_a_screen(self):
        from veo_source import flow
        with mock.patch.object(flow, "browser_info", return_value=None), \
                mock.patch.object(flow, "find_chrome", return_value="/usr/bin/google-chrome"), \
                mock.patch.object(flow, "display_env", return_value={}):
            with self.assertRaises(flow.FlowError) as ctx:
                flow.ensure_browser(visible=True)
        self.assertIn("màn hình", str(ctx.exception))


    def _launch_args(self, visible, env=None, display=None):
        from veo_source import flow
        tmp = Path(tempfile.mkdtemp())
        (tmp / "profile").mkdir()
        (tmp / "profile" / flow.STORE_MARKER).write_text("1")
        seen = {}
        def popen(args, **kw):
            seen["args"], seen["env"] = args, kw["env"]
            return mock.Mock(pid=4242, poll=lambda: None)
        infos = iter([None] + [{"Browser": "x"}] * 5)
        with mock.patch.object(flow, "PROFILE_DIR", tmp / "profile"), \
                mock.patch.object(flow, "STATE_FILE", tmp / "s.json"), \
                mock.patch.object(flow, "LOG_FILE", tmp / "c.log"), \
                mock.patch.dict(os.environ, env or {}), \
                mock.patch.object(flow, "browser_info", lambda: next(infos)), \
                mock.patch.object(flow, "find_chrome", return_value="/usr/bin/google-chrome"), \
                mock.patch.object(flow, "display_env", return_value=display or {"DISPLAY": ":1"}), \
                mock.patch.object(flow, "session_env", return_value=display or {"DISPLAY": ":1"}), \
                mock.patch.object(flow.subprocess, "run",
                                  return_value=mock.Mock(stdout="Google Chrome 143.0.7499.40 \n")), \
                mock.patch.object(flow.subprocess, "Popen", popen):
            mode = flow.ensure_browser(visible=visible)
        shutil.rmtree(tmp, ignore_errors=True)
        return mode, seen["args"], seen["env"]

    def test_jobs_run_chrome_in_the_background_with_its_own_login_store(self):
        mode, args, env = self._launch_args(visible=False)
        self.assertEqual(mode, "headless")
        self.assertIn("--headless=new", args)
        self.assertIn("--password-store=basic", args)  # đăng nhập không phụ thuộc keyring/màn hình
        ua = next(a for a in args if a.startswith("--user-agent="))
        self.assertIn("Chrome/143.0.0.0", ua)
        self.assertNotIn("Headless", ua)
        self.assertNotIn("DISPLAY", env)

    def test_login_window_is_visible_and_uses_the_same_store(self):
        mode, args, env = self._launch_args(visible=True)
        self.assertEqual(mode, "visible")
        self.assertNotIn("--headless=new", args)
        self.assertIn("--password-store=basic", args)
        self.assertEqual(env["DISPLAY"], ":1")

    def test_old_profile_switches_store_once_and_asks_to_log_in_again(self):
        from veo_source import flow
        tmp = Path(tempfile.mkdtemp())
        state = tmp / "s.json"
        state.write_text(json.dumps({"logged_in": True, "checked_at": 1}))
        with mock.patch.object(flow, "PROFILE_DIR", tmp / "p"), mock.patch.object(flow, "STATE_FILE", state):
            flow._use_basic_store()
            self.assertTrue((tmp / "p" / flow.STORE_MARKER).exists())
            self.assertIsNone(flow.browser_status()["logged_in"])  # giao diện báo “chưa kiểm tra”
            flow._remember_login(True)
            flow._use_basic_store()  # lần 2: giữ nguyên
            self.assertTrue(flow.browser_status()["logged_in"])
        shutil.rmtree(tmp, ignore_errors=True)

# ---------------------------------------------------------------- Flow giả + Chrome thật

FAKE_FLOW = """<!doctype html><html><head><meta charset="utf-8"></head><body>
<!-- Mô phỏng giao diện Flow thật (flow.google.com, 17/12/2026): cùng chữ, vai trò và cấu trúc ô kết quả. -->
<div id="home">
  <button role="tab" onclick="show('projlist')">grid_view Dự án</button>
  <div id="projlist" style="display:none"><button onclick="openProject()">add Dự án mới</button></div>
</div>
<div id="proj" style="display:none">
  <div id="grid"></div>
  <div id="pop" style="display:none">
    <button role="radio" onclick="set('kind','image')">image Hình ảnh</button>
    <button role="radio" onclick="set('kind','video')">videocam Video</button>
    <button role="radio" onclick="set('mode','frames')">crop_free Khung hình</button>
    <button role="radio" onclick="set('mode','ingredients')">chrome_extension Thành phần</button>
    <button role="radio" onclick="set('aspect','16:9')">crop_16_9 16:9</button>
    <button role="radio" onclick="set('aspect','9:16')">crop_9_16 9:16</button>
    <button aria-label="Chọn nhóm mô hình" id="modelbtn" onclick="show('models')">Omni 1.2 Flash arrow_drop_down</button>
    <div id="models" style="display:none">
      <button role="menuitem" onclick="set('model','Omni 1.2 Flash')">Omni 1.2 Flash</button>
      <button role="menuitem" onclick="set('model','Veo 3.1 - Lite')">Veo 3.1 - Lite</button>
    </div>
    <button role="radio" onclick="set('res','720p')">720p</button>
    <button role="radio" onclick="set('outputs',1)">x1</button><button role="radio" onclick="set('outputs',2)">x2</button>
    <button role="radio" onclick="set('outputs',3)">x3</button><button role="radio" onclick="set('outputs',4)">x4</button>
    <div>Quá trình tạo sẽ tốn <span id="cost">48</span> tín dụng</div>
  </div>
  <div id="dialog" style="display:none">
    <button onclick="document.getElementById('file').click()">upload Tải nội dung nghe nhìn lên</button>
    <input type="file" id="file" style="display:none" onchange="uploaded(this)">
    <div role="listbox" id="assets"></div>
    <img id="preview" alt="">
    <button id="addbtn" style="display:none" onclick="attach()">Thêm vào câu lệnh</button>
  </div>
  <div id="composer">
    <div id="slots" style="display:none"><button id="start" onclick="state.slot='start'; show('dialog')">Bắt đầu</button><button id="end" onclick="state.slot='end'; show('dialog')">Kết thúc</button></div>
    <div role="textbox" contenteditable="true" aria-label="Bạn muốn tạo những gì?" id="box"></div>
    <button aria-label="Điều kiện kích hoạt cài đặt" id="trigger" onclick="show('pop')">🍌 Nano Banana 3 crop_16_9 x2</button>
    <button type="submit" aria-label="Bắt đầu tạo" onclick="create()">arrow_forward</button>
  </div>
</div>
<script>
window.state = {kind: 'image', mode: null, aspect: '16:9', model: 'Nano Banana 3', res: null, outputs: 2,
                prompts: [], uploads: 0, picked: null, slot: null, attached: {}};
let round = 0, tileSeq = 0;
function show(id) { document.getElementById(id).style.display = 'block'; }
function openProject() { history.pushState({}, '', location.pathname + '/project/abc');
  document.getElementById('home').style.display = 'none'; document.getElementById('proj').style.display = 'block'; }
function set(k, v) {
  state[k] = v;
  if (k === 'model') { document.getElementById('modelbtn').textContent = v + ' arrow_drop_down';
                       document.getElementById('models').style.display = 'none'; }
  if (k === 'mode') document.getElementById('slots').style.display = v === 'frames' ? 'block' : 'none';
  document.getElementById('cost').textContent = state.model.startsWith('Veo') ? 10 * state.outputs : 24 * state.outputs;
  const kind = state.kind === 'video' ? 'Video · 720p · 8 giây' : '🍌 Nano Banana 3';
  document.getElementById('trigger').textContent = kind + ' crop_' + state.aspect.replace(':', '_') + ' x' + state.outputs;
}
document.addEventListener('keydown', e => { if (e.key === 'Escape') for (const id of ['pop','models','dialog'])
  document.getElementById(id).style.display = 'none'; });
// Như Flow thật: đang chọn ảnh khác thì ảnh vừa tải chỉ hiện trong danh sách, KHÔNG tự được chọn.
function uploaded(input) {
  state.uploads++; const name = input.files[0].name, n = state.uploads;
  const row = document.createElement('button'); row.setAttribute('role', 'option');
  row.setAttribute('aria-selected', 'false'); row.textContent = name;
  row.onclick = () => {
    document.querySelectorAll('#assets [role=option]').forEach(o => o.setAttribute('aria-selected', 'false'));
    row.setAttribute('aria-selected', 'true'); state.picked = name;
    const p = document.getElementById('preview'); p.alt = 'Bản xem trước của ' + name; p.src = '/asb/up' + n;
  };
  setTimeout(() => { document.getElementById('assets').prepend(row);
                     document.getElementById('addbtn').style.display = 'block';
                     // chưa chọn ảnh nào (ô Bắt đầu của dự án mới): Flow tự gắn ảnh vừa tải và đóng hộp
                     if (!state.picked) { row.click(); attach(); } }, 300);
}
function attach() {  // gắn ảnh ĐANG CHỌN trong hộp (không phải ảnh vừa tải nếu chưa bấm chọn nó)
  document.getElementById('dialog').style.display = 'none';
  const c = document.createElement('canvas'); c.width = 64; c.height = 64;
  c.getContext('2d').fillText(state.picked || '', 2, 30);
  const img = new Image(); img.src = c.toDataURL(); img.alt = 'Hình ảnh thành phần';
  state.attached[state.slot] = state.picked;
  const s = document.getElementById(state.slot); s.textContent = ''; s.appendChild(img);
}
function tile(text, thumb) {
  const t = document.createElement('flow-video-tile');
  t.innerHTML = (thumb ? '<img alt="Hình thu nhỏ của video đã tạo" src="/asb/thumb' + thumb + '">' : '') +
                '<span>' + text + '</span>';
  return t;
}
function create() {
  const p = document.getElementById('box').innerText; state.prompts.push(p); round++;
  const grid = document.getElementById('grid'), r = round;
  const tiles = [];
  for (let i = 0; i < state.outputs; i++) { const t = tile('12%'); grid.prepend(t); tiles.push(t); }
  setTimeout(() => tiles.forEach((t, i) => {
    if (p.includes('BLOCKME') && !p.includes('quảng cáo')) {
      t.replaceWith(tile('Không thành công: có thể vi phạm chính sách của chúng tôi')); return;
    }
    // Angular vẽ lại ô khi xong: thay bằng phần tử mới, chưa có data-veo-*
    const done = tile('play_circle Woman smiling', r + '_' + i);
    done.addEventListener('mouseenter', () => { if (!done.querySelector('video')) {
      const v = document.createElement('video'); v.src = '/asb/clip' + r + '_' + i + '.mp4'; done.appendChild(v); } });
    t.replaceWith(done);
  }), 1500);
}
</script></body></html>"""


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(HAS_PLAYWRIGHT and FFMPEG, "cần playwright + ffmpeg")
class FakeFlowTests(unittest.TestCase):
    """Chạy FlowSession thật (Chrome + Playwright) trên một trang giả có cùng chữ với Flow."""

    @classmethod
    def setUpClass(cls):
        from veo_source import flow
        if not flow.find_chrome():
            raise unittest.SkipTest("cần Chrome/Chromium")
        cls.tmp = Path(tempfile.mkdtemp())
        site = cls.tmp / "site"
        (site / "fx" / "tools").mkdir(parents=True)
        (site / "fx" / "tools" / "flow").write_text(FAKE_FLOW)
        os.environ["FFMPEG_BIN"] = FFMPEG
        (site / "asb").mkdir()
        _make_clip(site / "clip.mp4", seconds=1.0)
        for r in range(1, 6):
            for i in range(4):
                shutil.copy(site / "clip.mp4", site / "asb" / f"clip{r}_{i}.mp4")

        class Handler(SimpleHTTPRequestHandler):
            def guess_type(self, path):
                return "text/html" if path.rstrip("/").endswith("flow") else super().guess_type(path)

            def translate_path(self, path):
                return super().translate_path(path.split("?")[0])

            def log_message(self, *a):
                pass

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(site)))
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}/fx/tools/flow"
        cls.patches = [
            mock.patch.object(flow, "FLOW_URL", cls.url),
            mock.patch.object(flow, "PROFILE_DIR", cls.tmp / "profile"),
            mock.patch.object(flow, "STATE_FILE", cls.tmp / "state.json"),
            mock.patch.object(flow, "LOG_FILE", cls.tmp / "chrome.log"),
            mock.patch.dict(os.environ, {"VEO_CDP_PORT": str(_free_port()), "VEO_HEADLESS": "1"}),
            mock.patch.object(flow, "display_env", return_value={}),
        ]
        for p in cls.patches:
            p.start()
        cls.flow = flow
        cls.image = cls.tmp / "in.png"
        subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=64x64",
                        "-frames:v", "1", str(cls.image)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.flow.stop_browser()
        for p in reversed(cls.patches):
            p.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_full_round_and_policy_rejection(self):
        flow = self.flow
        with flow.FlowSession(self.tmp / "debug", log=lambda m: None) as s:
            s.open_project()
            self.assertIn("/project/", s.page.url)
            info = s.apply_settings(aspect="9:16", outputs=2, model="fast")
            state = s.page.evaluate("state")
            self.assertEqual((state["kind"], state["mode"], state["aspect"], state["res"], state["outputs"]),
                             ("video", "frames", "9:16", "720p", 2))
            self.assertEqual(info["model"], "Veo 3.1 - Lite")  # không có Fast -> lấy Lite
            self.assertEqual(info["credits"], 20)
            self.assertIn("x2", info["summary"])
            # Model chọn ngoài form: Omni cho clip cuối, Lite cho các clip khác.
            self.assertEqual(s.apply_settings(aspect="9:16", outputs=1, model="omni")["model"], "Omni 1.2 Flash")
            self.assertEqual(s.apply_settings(aspect="9:16", outputs=2, model="lite")["model"], "Veo 3.1 - Lite")

            srcs = s.generate("Cô mỉm cười", self.image, expected=2, timeout=60)
            self.assertEqual(len(srcs), 2)
            self.assertEqual(len(set(srcs)), 2)
            dst = self.tmp / "c1.mp4"
            s.download(srcs[0], dst)
            self.assertEqual(assemble.probe(dst)["fps"], 24)

            with self.assertRaises(flow.PolicyRejected):
                s.generate("BLOCKME", self.image, expected=2, timeout=60)
            again = s.generate(prompts.final_prompt("BLOCKME", 1), self.image, expected=2, timeout=60)
            self.assertEqual(len(again), 2)
            self.assertFalse(set(again) & set(srcs))  # không lấy lại video của lượt trước

            state = s.page.evaluate("state")
            self.assertEqual(state["uploads"], 1)  # ảnh đã gắn thì không tải lại
            self.assertEqual(state["prompts"][0], "Cô mỉm cười")
            self.assertTrue(state["attached"]["start"].startswith("start-"))
        self.assertTrue(self.flow.browser_info())  # Chrome vẫn mở cho job sau

    def test_end_frame_gets_the_end_image_not_the_selected_start(self):
        # Flow giữ chọn ảnh Bắt đầu sau khi tải ảnh Kết thúc (job 17): phải bấm chọn đúng ảnh vừa tải.
        flow = self.flow
        with flow.FlowSession(self.tmp / "debug4", log=lambda m: None) as s:
            s.open_project()
            s.apply_settings(aspect="9:16", outputs=1, model="omni")
            s.generate("Quay về ảnh gốc", self.image, expected=1, timeout=60, end_image_path=self.image)
            state = s.page.evaluate("state")
            self.assertTrue(state["attached"]["start"].startswith("start-"), state)
            self.assertTrue(state["attached"]["end"].startswith("end-"), state)
            self.assertEqual(len(set(s.attached_sources())), 2)

    def test_account_without_veo_fails_clearly(self):
        flow = self.flow
        with flow.FlowSession(self.tmp / "debug3", log=lambda m: None) as s:
            s.open_project()
            s.page.evaluate("document.querySelector('#models').innerHTML = "
                            "'<button role=\"menuitem\">Omni 1.2 Flash</button>'")
            with self.assertRaises(flow.FlowError) as ctx:
                s.apply_settings()
            self.assertFalse(ctx.exception.retryable)
            self.assertIn("không có model Veo", str(ctx.exception))

    def test_missing_button_saves_a_screenshot(self):
        flow = self.flow
        with flow.FlowSession(self.tmp / "debug2", log=lambda m: None) as s:
            s.page.goto(self.url)
            with self.assertRaises(flow.FlowError) as ctx:
                s.upload_first_frame(self.image)
            self.assertTrue((self.tmp / "debug2" / ctx.exception.debug).is_file())


if __name__ == "__main__":
    unittest.main()
