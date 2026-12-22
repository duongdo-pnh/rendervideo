"""TBDub engine wiring: adapter (availability, commands), DB job, render_job CLI, engine choices."""
import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import database as db
from tbdub_engine import adapter as tbdub_adapter


class TbdubAdapterTests(unittest.TestCase):
    def test_missing_install_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"TBDUB_DIR": tmp}):
            adapter = importlib.reload(tbdub_adapter)
            try:
                reason, missing = adapter.unavailable_reason()
            finally:
                os.environ.pop("TBDUB_DIR", None)
                importlib.reload(tbdub_adapter)
        self.assertIn("Chưa cài TBDub", reason)
        self.assertTrue(any(m.endswith("tbdub_student.safetensors") for m in missing))
        self.assertTrue(any(m.endswith(".venv/bin/python") for m in missing))

    def test_small_gpu_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"TBDUB_DIR": tmp}):
            adapter = importlib.reload(tbdub_adapter)
            try:
                for rel in (*adapter.REQUIRED_FILES, ".venv/bin/python", "tbdub_fast.py"):
                    path = Path(tmp) / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                refused = [("NVIDIA GeForce RTX 3060", 12.0),     # no measured profile
                           ("NVIDIA GeForce RTX 3080", 12.0),     # the 12 GB RTX 3080 is not the measured card
                           ("NVIDIA GeForce RTX 3070", 8.0)]
                for name, total in refused:
                    with mock.patch("core.gpu_info.gpu_total_gib", return_value=total), \
                            mock.patch("core.gpu_info.current_gpu_name", return_value=name):
                        reason, missing = adapter.unavailable_reason()
                    self.assertIn("20 GB", reason, name)
                    self.assertEqual(missing, [])
                for name, total in (("NVIDIA GeForce RTX 3080", 10.0), ("NVIDIA GeForce RTX 3080 Ti", 12.0),
                                    ("NVIDIA GeForce RTX 3090", 24.0)):
                    with mock.patch("core.gpu_info.gpu_total_gib", return_value=total), \
                            mock.patch("core.gpu_info.current_gpu_name", return_value=name):
                        self.assertEqual(adapter.unavailable_reason(), (None, []))
            finally:
                os.environ.pop("TBDUB_DIR", None)
                importlib.reload(tbdub_adapter)

    def test_command_uses_the_measured_student_settings(self):
        cmd = tbdub_adapter.command("/w/v.mp4", "/w/a.wav", "/w/out", seed=7)
        self.assertEqual(cmd[:3], [str(tbdub_adapter.TBDUB_PYTHON), "-u", str(tbdub_adapter.TBDUB_ENTRY)])
        joined = " ".join(cmd)
        for part in ("--inference-mode student", "--num-student-steps 2", "--sigma-shift 1.0",
                     "--motion-from-latents", "--seed 7", "--output-dir /w/out", "--sample-name out",
                     "--video /w/v.mp4", "--audio /w/a.wav"):
            self.assertIn(part, joined)
        self.assertEqual(tbdub_adapter.DEFAULT_ENV["TBDUB_AUDIO_SHIFT"], "3")

    def test_low_vram_mode_below_the_resident_size(self):
        self.assertEqual(tbdub_adapter.low_vram_limit("NVIDIA GeForce RTX 3080", 10.0), 6.0)
        self.assertEqual(tbdub_adapter.low_vram_limit("NVIDIA GeForce RTX 3080 Ti", 12.0), 8.0)
        self.assertIsNone(tbdub_adapter.low_vram_limit("NVIDIA GeForce RTX 3080 Ti", 10.0))  # size must match too
        self.assertIsNone(tbdub_adapter.low_vram_limit("NVIDIA GeForce RTX 3060", 12.0))
        self.assertIsNone(tbdub_adapter.low_vram_limit("NVIDIA GeForce RTX 3090", 24.0))
        self.assertIsNone(tbdub_adapter.low_vram_limit("", 0.0))  # unknown GPU: resident, let the render fail loudly
        cmd = tbdub_adapter.command("/w/v.mp4", "/w/a.wav", "/w/out", low_vram=True)
        self.assertIn("--cpu-offload", cmd)
        self.assertNotIn("--cpu-offload", tbdub_adapter.command("/w/v.mp4", "/w/a.wav", "/w/out"))

    def test_render_passes_the_vram_limit_on_a_small_card(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(tbdub_adapter, "unavailable_reason", return_value=(None, [])), \
                mock.patch("core.gpu_info.gpu_total_gib", return_value=10.0), \
                mock.patch("core.gpu_info.current_gpu_name", return_value="NVIDIA GeForce RTX 3080"), \
                mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch("subprocess.run") as run:
            os.environ.pop("TBDUB_VRAM_LIMIT", None)
            def fake_run(cmd, **kw):
                if cmd[0] != "ffmpeg":
                    (Path(tmp) / "tbdub_out" / "out_tbdub.mp4").touch()
                else:
                    Path(cmd[-1]).touch()
                return mock.Mock(returncode=0)
            run.side_effect = fake_run
            tbdub_adapter.render("v.mp4", "a.wav", str(Path(tmp) / "o.mp4"), tmp)
        first = run.call_args_list[0]
        self.assertEqual(first.kwargs["env"]["TBDUB_VRAM_LIMIT"], "6.0")
        self.assertIn("--cpu-offload", first.args[0])

    def test_finalize_fixes_the_colour_matrix_and_copies_audio(self):
        cmd = " ".join(tbdub_adapter.finalize_command("raw.mp4", "out.mp4"))
        self.assertIn("in_color_matrix=bt601:out_color_matrix=bt709", cmd)
        self.assertIn("-c:a copy", cmd)
        self.assertTrue(cmd.endswith("out.mp4"))


class TbdubJobTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(db, "DB_PATH", Path(tmp.name) / "jobs.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()

    def test_add_job_accepts_tbdub_at_512(self):
        job_id = db.add_job("x", "/v.mp4", "/a.wav", "256", engine="tbdub")
        job = db.get_job(job_id)
        self.assertEqual(job["engine"], "tbdub")
        self.assertEqual(job["model_res"], "512")

    def test_unknown_engine_still_rejected(self):
        with self.assertRaises(ValueError):
            db.add_job("x", "/v.mp4", "/a.wav", "512", engine="nope")


class TbdubWiringTests(unittest.TestCase):
    def test_render_job_cli_accepts_tbdub(self):
        from core import render_job
        with mock.patch.object(render_job, "render") as render, \
                mock.patch("sys.argv", ["core/render_job.py", "--video", "v.mp4", "--audio", "a.wav", "--output", "o.mp4",
                                        "--config", "c.yaml", "--checkpoint", "k.pt", "--engine", "tbdub"]):
            render_job.main()
        self.assertEqual(render.call_args.args[-1], "tbdub")

    def test_engine_choices_list_tbdub_only_when_available(self):
        from backend import jobs
        with mock.patch.object(tbdub_adapter, "unavailable_reason", return_value=(None, [])):
            self.assertIn("tbdub", [c.value for c in jobs.engine_choices()])
        with mock.patch.object(tbdub_adapter, "unavailable_reason", return_value=("thiếu", ["x"])):
            self.assertNotIn("tbdub", [c.value for c in jobs.engine_choices()])


if __name__ == "__main__":
    unittest.main()
