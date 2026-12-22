"""Automatic TBDub install after an update (tbdub_engine/installer.py, install/setup_tbdub.sh, install/tbdub-source.json)."""
import fcntl
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import gpu_info
from tbdub_engine import adapter as tbdub_adapter
from tbdub_engine import installer as ts

ROOT = Path(__file__).resolve().parent.parent


class _TempLogs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for attr, name in (("LOCK", ".lock"), ("PROGRESS", "progress"), ("RESULT", "result"), ("LOG", "setup.log"),
                           ("PAUSED", ".paused")):
            p = patch.object(ts, attr, self.tmp / name)
            p.start()
            self.addCleanup(p.stop)


class AutoStartTests(_TempLogs):
    def test_nothing_happens_when_installed(self):
        with patch.object(ts, "installed", return_value=True), patch.object(ts, "start") as start:
            ts.auto_start()
        start.assert_not_called()

    def test_small_gpu_is_skipped_and_remembered_without_downloading(self):
        with patch.object(ts, "installed", return_value=False), patch.object(ts, "start") as start, \
                patch.object(gpu_info, "gpu_total_gib", return_value=12.0), \
                patch.object(gpu_info, "current_gpu_name", return_value="NVIDIA GeForce RTX 3060"):
            ts.auto_start()
        start.assert_not_called()
        self.assertTrue(ts.RESULT.read_text().startswith("skipped|NVIDIA GeForce RTX 3060 12 GB VRAM chưa chạy"))
        with patch.object(ts, "installed", return_value=False):
            self.assertEqual(ts.status()["state"], "skipped")

    def test_measured_rtx_3080_and_3080_ti_are_not_skipped(self):
        for name, total in (("NVIDIA GeForce RTX 3080", 10.0), ("NVIDIA GeForce RTX 3080 Ti", 12.0)):
            with patch.object(gpu_info, "gpu_total_gib", return_value=total), \
                    patch.object(gpu_info, "current_gpu_name", return_value=name):
                self.assertIsNone(ts.gpu_reason(), name)

    def test_missing_engine_on_a_big_gpu_starts_the_install(self):
        with patch.object(ts, "installed", return_value=False), patch.object(ts, "start") as start, \
                patch.object(ts, "preflight", return_value=(0, "ok")):
            ts.auto_start()
        start.assert_called_once()

    def test_paused_marker_stops_the_automatic_install(self):
        ts.PAUSED.touch()
        with patch.object(ts, "installed", return_value=False), patch.object(ts, "start") as start, \
                patch.object(ts, "preflight", return_value=(0, "ok")):
            ts.auto_start()
        start.assert_not_called()

    def test_a_failing_check_never_breaks_backend_start(self):
        with patch.object(ts, "installed", side_effect=OSError("boom")):
            ts.auto_start()

    def test_not_started_twice_while_running(self):
        with open(ts.LOCK, "a+") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            with patch.object(ts, "installed", return_value=False), patch.object(ts, "start") as start:
                ts.auto_start()
        start.assert_not_called()

    def test_adapter_says_installing_while_the_script_runs(self):
        with patch.object(tbdub_adapter, "missing_files", return_value=["x"]), \
                patch.object(ts, "running", return_value=True):
            reason, _ = tbdub_adapter.unavailable_reason()
        self.assertIn("đang được cài", reason)


class PreflightTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(gpu_info, "driver_version", return_value="595.99.02")
        p.start()
        self.addCleanup(p.stop)

    def test_no_gpu_is_skipped(self):
        with patch.object(gpu_info, "gpu_total_gib", return_value=0.0):
            self.assertEqual(ts.preflight()[0], 3)

    def test_old_driver_is_a_retryable_failure(self):
        with patch.object(gpu_info, "gpu_total_gib", return_value=24.0), \
                patch.object(gpu_info, "driver_version", return_value="560.35.03"):
            code, reason = ts.preflight()
        self.assertEqual(code, 1)
        self.assertIn("570", reason)

    def test_not_enough_disk_is_a_retryable_failure(self):
        with patch.object(gpu_info, "gpu_total_gib", return_value=24.0), \
                patch.object(ts, "bytes_needed", return_value=31e9), \
                patch("wan2.installer.running", return_value=False), \
                patch.object(ts.shutil, "disk_usage", return_value=type("U", (), {"free": 20e9})()):
            code, reason = ts.preflight()
        self.assertEqual(code, 1)
        self.assertIn("cần ~31 GB", reason)

    def test_room_for_a_running_wan2_install_is_kept(self):
        with patch.object(gpu_info, "gpu_total_gib", return_value=24.0), \
                patch.object(ts, "bytes_needed", return_value=31e9), \
                patch("wan2.installer.running", return_value=True), patch("wan2.installer.bytes_needed", return_value=80e9), \
                patch.object(ts.shutil, "disk_usage", return_value=type("U", (), {"free": 100e9})()):
            code, reason = ts.preflight()
        self.assertEqual(code, 1)
        self.assertIn("cần ~111 GB", reason)

    def test_big_gpu_with_room_goes(self):
        with patch.object(gpu_info, "gpu_total_gib", return_value=24.0), \
                patch.object(ts, "bytes_needed", return_value=31e9), \
                patch("wan2.installer.running", return_value=False), \
                patch.object(ts.shutil, "disk_usage", return_value=type("U", (), {"free": 200e9})()):
            self.assertEqual(ts.preflight()[0], 0)


class EngineDirTests(unittest.TestCase):
    """Against an empty TBDUB_DIR: what a fresh machine sees."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for attr, value in (("TBDUB_DIR", self.dir), ("TBDUB_PYTHON", self.dir / ".venv" / "bin" / "python")):
            p = patch.object(tbdub_adapter, attr, value)
            p.start()
            self.addCleanup(p.stop)

    def test_fresh_machine_needs_models_venv_and_work_space(self):
        self.assertFalse(ts.installed())
        self.assertAlmostEqual(ts.bytes_needed(), ts.models_total_bytes() + ts.VENV_BYTES + ts.WORK_BYTES)

    def test_downloaded_models_are_not_counted_again(self):
        part = self.dir / "checkpoints" / ".cache" / "huggingface" / "download" / "x.incomplete"
        part.parent.mkdir(parents=True)
        with open(part, "wb") as f:
            f.truncate(5_000_000)
        self.assertEqual(ts.models_bytes(), 5_000_000)
        self.assertAlmostEqual(ts.bytes_needed(), ts.models_total_bytes() - 5e6 + ts.VENV_BYTES + ts.WORK_BYTES)

    def test_verify_reports_a_truncated_model(self):
        for f in ts.model_files():
            path = self.dir / f["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "wb") as out:
                out.truncate(f["size"] if "student" not in f["path"] else 10)
        for rel in ("inference.py", ".venv/bin/python"):
            (self.dir / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.dir / rel).touch()
        self.assertTrue(ts.installed())  # files are there...
        bad = ts.wrong_size_files()
        self.assertEqual(len(bad), 1)  # ...but the setup's final check catches the truncated one
        self.assertIn("tbdub_student.safetensors", bad[0])
        self.assertEqual(ts.verify(), 1)


class StatusTests(_TempLogs):
    def test_running_reports_step_and_model_download(self):
        ts.PROGRESS.write_text("5|6|Tải model TBDub (~15 GB)\n")
        with open(ts.LOCK, "a+") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            with patch.object(ts, "models_bytes", return_value=7.5e9):
                s = ts.status()
        self.assertEqual((s["state"], s["step"], s["total"], s["downloaded_gb"]), ("running", 5, 6, 7.5))
        self.assertEqual(s["models_gb"], 15.3)

    def test_failed_result_is_shown_until_installed(self):
        ts.RESULT.write_text("failed|Lỗi ở bước: Tải model — xem logs/tbdub-setup.log\n")
        with patch.object(ts, "installed", return_value=False):
            self.assertEqual(ts.status()["state"], "failed")
        with patch.object(ts, "installed", return_value=True):
            self.assertEqual(ts.status()["state"], "installed")


class ManifestTests(unittest.TestCase):
    def test_manifest_covers_every_model_the_adapter_needs(self):
        paths = {f["path"] for f in ts.model_files()}
        for rel in tbdub_adapter.REQUIRED_FILES:
            if rel.startswith("checkpoints/"):
                self.assertIn(rel, paths)

    def test_entries_are_pinned(self):
        for f in ts.model_files():
            self.assertEqual(len(f["sha256"]), 64, f)
            self.assertGreater(f["size"], 0, f)
            if "hf_repo" in f:
                self.assertEqual(len(f["hf_revision"]), 40, f)
                # hf download --local-dir <dirname(path)> writes <hf_file> there
                self.assertEqual(Path(f["path"]).name, f["hf_file"], f)
            else:
                self.assertTrue(f["url"].startswith("https://"), f)
        self.assertEqual(len(ts.source()["commit"]), 40)

    def test_plan_lines_have_seven_fields(self):
        out = subprocess.run([str(ROOT / "venv" / "bin" / "python"), str(ROOT / "tbdub_engine/installer.py"), "plan"],
                             cwd=ROOT, check=True, capture_output=True, text=True).stdout
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), len(ts.model_files()))
        for line in lines:
            self.assertEqual(len(line.split("\t")), 7, line)

    def test_lock_pins_the_validated_torch_and_cudnn(self):
        lock = (ROOT / "install" / "tbdub-requirements.lock").read_text()
        for pin in ("torch==2.9.1+cu128", "nvidia-cudnn-cu12==9.15.1.9", "huggingface_hub==", "mediapipe=="):
            self.assertIn(pin, lock)

    def test_script_parses(self):
        subprocess.run(["bash", "-n", str(ROOT / "install" / "setup_tbdub.sh")], check=True)


class EndpointTests(unittest.TestCase):
    def test_info_and_install_refusals(self):
        from fastapi.testclient import TestClient
        from backend import tbdub
        from fastapi import FastAPI
        app = FastAPI()
        app.include_router(tbdub.router)
        client = TestClient(app)
        with patch.object(tbdub_adapter, "unavailable_reason", return_value=("Chưa cài TBDub", ["x"])), \
                patch.object(ts, "gpu_supported", return_value=True), \
                patch.object(ts, "status", return_value={"state": "not_installed", "step": 0, "total": 6,
                                                         "label": "", "message": None, "downloaded_gb": None,
                                                         "models_gb": 15.3}):
            body = client.get("/api/engines/tbdub").json()
        self.assertEqual((body["available"], body["supported"], body["install"]["state"]),
                         (False, True, "not_installed"))
        with patch.object(ts, "running", return_value=False), patch.object(ts, "installed", return_value=True):
            self.assertEqual(client.post("/api/engines/tbdub/install").status_code, 409)
        with patch.object(ts, "running", return_value=False), patch.object(ts, "installed", return_value=False), \
                patch.object(ts, "preflight", return_value=(3, "GPU nhỏ")), patch.object(ts, "start") as start:
            r = client.post("/api/engines/tbdub/install")
        self.assertEqual(r.status_code, 422)
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
