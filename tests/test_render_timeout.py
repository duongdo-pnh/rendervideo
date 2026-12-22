"""Each video's render has its own time limit (render_limits: engine, GPU card, video length).
Past it the worker stops the render's process group, resets that engine's server and fails the
video without a retry. Successful renders feed the average the next limits use."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from core import database as db
from core import job_files
from musetalk_engine import adapter as musetalk_adapter
import queue_worker
from core import render_limits as rl
from tts import db as tts_db
from wan2 import adapter as wan2_adapter


class ComputeLimitTests(unittest.TestCase):
    def test_engines_get_different_limits_for_the_same_video(self):
        got = {e: rl.compute(e, 120, "RTX 3090", 24, []).seconds for e in ("musetalk", "tbdub", "latentsync", "wan2")}
        self.assertEqual(got["musetalk"], 3 * 6 * 120)       # 36 min
        self.assertEqual(got["tbdub"], 3 * 8 * 120)          # 48 min
        self.assertEqual(got["latentsync"], 3 * 30 * 120)    # 3 h
        self.assertEqual(got["wan2"], rl.MAX_SECONDS)        # 7.5 h, capped at 6 h

    def test_low_vram_card_gets_twice_the_default(self):
        big = rl.compute("tbdub", 120, "RTX 3090", 24, []).seconds
        small = rl.compute("tbdub", 120, "RTX 3080 Ti", 12, []).seconds
        self.assertEqual(small, 2 * big)

    def test_machine_average_replaces_the_default_once_there_are_enough_samples(self):
        few = rl.compute("latentsync", 100, "RTX 3090", 24, [20.0] * (rl.MIN_SAMPLES - 1))
        self.assertEqual(few.rate, 30.0)
        self.assertIn("mặc định", few.source)
        enough = rl.compute("latentsync", 100, "RTX 3090", 24, [20.0, 30.0] * 3)
        self.assertEqual(enough.rate, 25.0)
        self.assertEqual(enough.seconds, int(3 * 25 * 100))
        self.assertIn("TB 6 video", enough.source)

    def test_floor_ceiling_and_unknown_length(self):
        self.assertEqual(rl.compute("musetalk", 5, "g", 24, []).seconds, rl.MIN_SECONDS)
        self.assertEqual(rl.compute("latentsync", 3600, "g", 24, []).seconds, rl.MAX_SECONDS)
        self.assertEqual(rl.compute("tbdub", 0, "g", 24, []).seconds, rl.FALLBACK_SECONDS)


class RunRenderTimeoutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        patcher = patch.object(queue_worker, "RENDER_POLL_SECONDS", 0.05)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _alive(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        # A killed child may linger as a zombie until init reaps it: that is not running work.
        try:
            return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
        except OSError:
            return False

    def test_still_logging_render_is_stopped_with_its_children_past_the_limit(self):
        pid_file = self.tmp / "child.pid"
        # Keeps printing (so the stall check never fires) and owns a child, like render_job -> TBDub.
        script = (
            "import subprocess, sys, time\n"
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(c.pid))\n"
            "while True:\n    print('step', flush=True); time.sleep(0.05)\n"
        )
        started = time.monotonic()
        with self.assertRaises(queue_worker.JobTimedOut) as ctx:
            queue_worker._run_render([sys.executable, "-c", script], self.tmp / "job.log", max_seconds=1)
        self.assertLess(time.monotonic() - started, 15)
        self.assertIn("quá", str(ctx.exception))
        child = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while self._alive(child) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(self._alive(child), "the render's child process must be stopped too")

    def test_render_finishing_in_time_returns_its_exit_code(self):
        rc = queue_worker._run_render([sys.executable, "-c", "print('ok')"], self.tmp / "job.log", max_seconds=30)
        self.assertEqual(rc, 0)


class _TempDb(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for target, attr, value in ((db, "DB_PATH", self.tmp / "jobs.db"), (tts_db, "DB_PATH", self.tmp / "jobs.db"),
                                    (job_files, "UPLOADS_DIR", self.tmp / "uploads"),
                                    (queue_worker, "WORK_DIR", self.tmp / "work"), (queue_worker, "LOGS_DIR", self.tmp)):
            patcher = patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        db.init_db()
        tts_db.init_db()

    def _done_job(self, engine, media, render, gpu):
        job_id = db.add_job("a", "/u/v.mp4", "/u/a.wav", "256", engine=engine)
        db.record_render_timing(job_id, media, render, gpu)
        db.mark_done(job_id, "/out.mp4")
        return job_id


class RenderHistoryTests(_TempDb):
    def test_rates_come_only_from_done_jobs_of_the_same_engine_and_card(self):
        self._done_job("tbdub", 100, 650, "RTX 3090")
        self._done_job("tbdub", 50, 400, "RTX 3090")
        self._done_job("tbdub", 100, 1300, "RTX 3080 Ti")   # other card
        self._done_job("latentsync", 100, 2500, "RTX 3090")  # other engine
        failed = db.add_job("a", "/u/v.mp4", "/u/a.wav", "256", engine="tbdub")
        db.record_render_timing(failed, 100, 9999, "RTX 3090")
        db.mark_failed(failed, "x")
        self.assertEqual(sorted(db.render_rates("tbdub", "RTX 3090")), [6.5, 8.0])
        self.assertEqual(db.render_rates("tbdub", "RTX 3080 Ti"), [13.0])

    def test_successful_render_is_recorded_with_its_length_and_card(self):
        job_id = db.add_job("a", "/u/v.mp4", "/u/a.wav", "256", engine="tbdub")
        job = db.claim_next_job()
        out = self.tmp / "out.mp4"
        out.write_bytes(b"x")
        with patch.object(queue_worker, "_run_render", return_value=0) as run, \
                patch.object(queue_worker.gpu_info, "current_gpu_name", return_value="RTX 3090"), \
                patch.object(queue_worker.gpu_info, "gpu_total_gib", return_value=24.0):
            rc = queue_worker._timed_render(job, ["render"], self.tmp / "job.log", out, 120.0)
        self.assertEqual(rc, 0)
        self.assertEqual(run.call_args.kwargs["max_seconds"], 3 * 8 * 120)
        self.assertEqual(run.call_args.kwargs["env"]["MUSETALK_MAX_RENDER_SECONDS"], str(3 * 8 * 120 + 600))
        row = db.get_job(job_id)
        self.assertEqual((row["media_seconds"], row["gpu_name"]), (120.0, "RTX 3090"))
        self.assertIsNotNone(row["render_seconds"])

    def test_limit_follows_this_machines_average(self):
        for _ in range(rl.MIN_SAMPLES):
            self._done_job("tbdub", 100, 1000, "RTX 3080 Ti")  # 10 s per video second on this card
        job = {"id": 99, "engine": "tbdub"}
        with patch.object(queue_worker, "_run_render", return_value=1) as run, \
                patch.object(queue_worker.gpu_info, "current_gpu_name", return_value="RTX 3080 Ti"), \
                patch.object(queue_worker.gpu_info, "gpu_total_gib", return_value=12.0):
            queue_worker._timed_render(job, ["render"], self.tmp / "job.log", self.tmp / "none.mp4", 120.0)
        self.assertEqual(run.call_args.kwargs["max_seconds"], 3 * 10 * 120)


class TimedOutJobTests(_TempDb):
    def _time_out(self, engine, kill_musetalk_effect=None):
        job_id = db.add_job("a", "/u/video.mp4", "/u/audio.wav", "256", engine=engine)
        job = db.claim_next_job()
        with patch.object(queue_worker, "process_job", side_effect=queue_worker.JobTimedOut("render quá 36 phút")), \
                patch.object(musetalk_adapter, "_kill_server", side_effect=kill_musetalk_effect) as km, \
                patch.object(wan2_adapter, "_kill_server") as kw:
            queue_worker._process_claimed_job(job)
        return db.get_job(job_id), km, kw

    def test_timed_out_musetalk_video_fails_without_retry_and_resets_only_musetalk(self):
        row, km, kw = self._time_out("musetalk")
        self.assertEqual((row["status"], row["retries"]), (db.STATUS_FAILED, 0))
        self.assertIn("quá 36 phút", row["error"])
        km.assert_called_once_with(reason="timeout")
        kw.assert_not_called()

    def test_tbdub_timeout_touches_no_server(self):
        row, km, kw = self._time_out("tbdub")
        self.assertEqual(row["status"], db.STATUS_FAILED)
        km.assert_not_called()
        kw.assert_not_called()

    def test_a_failing_server_reset_still_fails_the_video(self):
        row, km, _ = self._time_out("musetalk", kill_musetalk_effect=OSError("boom"))
        self.assertEqual(row["status"], db.STATUS_FAILED)

    def test_other_render_errors_are_still_retried(self):
        job_id = db.add_job("a", "/u/video.mp4", "/u/audio.wav", "256", engine="musetalk")
        job = db.claim_next_job()
        with patch.object(queue_worker, "process_job", side_effect=RuntimeError("render rc=1")), \
                patch.object(musetalk_adapter, "_kill_server") as km:
            queue_worker._process_claimed_job(job)
        row = db.get_job(job_id)
        self.assertEqual((row["status"], row["retries"]), (db.STATUS_QUEUED, 1))
        km.assert_not_called()


if __name__ == "__main__":
    unittest.main()
