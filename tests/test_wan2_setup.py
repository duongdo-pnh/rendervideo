"""Automatic Wan2 install after an update (wan2/installer.py, install/setup_wan2.sh)."""
import fcntl
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wan2 import installer as fs
from core import gpu_info


class _TempLogs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        # PAUSED: máy dev có file .wan2-no-auto-install thật ở gốc repo; test không được phụ thuộc vào nó.
        for attr, name in (("LOCK", ".lock"), ("PROGRESS", "progress"), ("RESULT", "result"), ("LOG", "setup.log"),
                           ("PAUSED", "paused")):
            p = patch.object(fs, attr, self.tmp / name)
            p.start()
            self.addCleanup(p.stop)


class AutoStartTests(_TempLogs):
    def setUp(self):
        super().setUp()
        # auto_start() migrates an older layout first: never against the real checkout here (it links checkpoints/
        # and engines/ to the install; a migration through those links once moved the install's models into it).
        p = patch.object(fs, "migrate_layout", return_value=0)
        self.migrate = p.start()
        self.addCleanup(p.stop)

    def test_migration_never_runs_in_a_git_checkout(self):
        with patch.object(fs, "installed", return_value=True):
            fs.auto_start()
        self.migrate.assert_not_called()  # ROOT is this repo, a git checkout

    def test_nothing_happens_when_installed(self):
        with patch.object(fs, "installed", return_value=True), patch.object(fs, "start") as start:
            fs.auto_start()
        start.assert_not_called()

    def test_small_gpu_is_skipped_and_remembered_without_downloading(self):
        with patch.object(fs, "installed", return_value=False), patch.object(fs, "start") as start, \
                patch.object(gpu_info, "gpu_total_gib", return_value=12.0), \
                patch.object(gpu_info, "current_gpu_name", return_value="RTX 3080 Ti"):
            fs.auto_start()
            status = fs.status()
        start.assert_not_called()
        self.assertEqual(status["state"], "skipped")
        self.assertIn("RTX 3080 Ti", status["message"])

    def test_missing_engine_on_a_big_gpu_starts_the_install(self):
        with patch.object(fs, "installed", return_value=False), patch.object(fs, "start") as start, \
                patch.object(fs, "preflight", return_value=(0, "ok")):
            fs.auto_start()
        start.assert_called_once()

    def test_a_failing_check_never_breaks_backend_start(self):
        with patch.object(fs, "installed", side_effect=OSError("boom")):
            fs.auto_start()  # must not raise

    def test_not_started_twice_while_running(self):
        with open(fs.LOCK, "a+") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            with patch.object(fs, "installed", return_value=False), patch.object(fs, "start") as start:
                fs.auto_start()
            start.assert_not_called()


class PreflightTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(gpu_info, "driver_version", return_value="595.99.02")
        p.start()
        self.addCleanup(p.stop)

    def test_not_enough_disk_is_a_retryable_failure(self):
        with patch.object(gpu_info, "gpu_total_gib", return_value=24.0), \
                patch.object(fs, "bytes_needed", return_value=80e9), \
                patch.object(fs.shutil, "disk_usage", return_value=type("U", (), {"free": 30e9})()):
            code, reason = fs.preflight()
        self.assertEqual(code, 1)
        self.assertIn("30 GB", reason)

    def test_no_gpu_is_skipped(self):
        with patch.object(gpu_info, "gpu_total_gib", return_value=0.0):
            self.assertEqual(fs.preflight()[0], 3)

    def test_small_gpu_is_skipped_whatever_the_driver(self):
        with patch.object(gpu_info, "gpu_total_gib", return_value=12.0), \
                patch.object(gpu_info, "driver_version", return_value="535.183.01"):
            self.assertEqual(fs.preflight()[0], 3)

    def test_old_driver_is_a_retryable_failure(self):
        """torch cu130 needs a CUDA 13 driver; an apt upgrade fixes it, so 1 (retry), never 3 (skip for good)."""
        with patch.object(gpu_info, "gpu_total_gib", return_value=24.0), \
                patch.object(gpu_info, "driver_version", return_value="570.172.08"):
            code, reason = fs.preflight()
        self.assertEqual(code, 1)
        self.assertIn("570.172.08", reason)
        self.assertIn("580", reason)

    def test_driver_reason(self):
        for version, bad in (("570.172.08", True), ("580.65.06", False), ("595.99.02", False), ("", False)):
            with patch.object(gpu_info, "driver_version", return_value=version):
                self.assertEqual(fs.driver_reason() is not None, bad, version)


class DriverVersionTests(unittest.TestCase):
    def test_major(self):
        for version, major in (("580.95.05", 580), ("595.99.02", 595), ("", 0), ("N/A", 0)):
            with patch.object(gpu_info, "driver_version", return_value=version):
                self.assertEqual(gpu_info.driver_major(), major, version)


def _write(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * size)


class BytesTests(unittest.TestCase):
    """Disk accounting and the legacy layout migration in a fake install."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ckpt = self.root / "checkpoints" / "wan2"
        self.models = self.ckpt / "wan-animate-2"
        self.engine = self.root / "engines" / "Wan2"
        self.python = self.engine / ".venv" / "bin" / "python"
        self.edit_python = self.engine / ".venv-edit" / "bin" / "python"
        self.plates = self.root / "wan2_cache" / "plates"
        for obj, attr, value in ((fs, "ROOT", self.root), (fs.wan2_adapter, "CKPT_DIR", self.ckpt),
                                 (fs.wan2_adapter, "MODEL_DIR", self.models),
                                 (fs.wan2_adapter, "COMFY_DIR", self.engine / "ComfyUI"),
                                 (fs.wan2_adapter, "PYTHON", self.python),
                                 (fs.wan2_adapter, "EDIT_PYTHON", self.edit_python),
                                 (fs.wan2_adapter, "PLATE_DIR", self.plates),
                                 (fs, "MODELS_BYTES", 10_000), (fs, "WORK_BYTES", 100),
                                 (fs, "COMFY_VENV_BYTES", 1_000), (fs, "EDIT_VENV_BYTES", 500)):
            p = patch.object(obj, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.legacy = "fun" + "5b"  # the engine's old name, as an older install has it on disk

    def test_models_bytes_counts_the_checkpoint_dir(self):
        _write(self.ckpt / "dwpose" / "yolox_l.onnx", 30)
        _write(self.ckpt / "firered-image-edit" / "model.gguf", 20)
        _write(self.models / "vae" / "Wan2_1_VAE_bf16.safetensors", 50)
        self.assertEqual(fs.models_bytes(), 100)

    def test_a_symlinked_checkpoint_dir_is_followed(self):
        """The dev checkout's checkpoints/wan2 is a symlink to the install's."""
        real = self.root / "elsewhere"
        _write(real / "wan-animate-2" / "clip_vision" / "clip_vision_h.safetensors", 40)
        self.ckpt.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(real, self.ckpt)
        self.assertEqual(fs.models_bytes(), 40)

    def test_fresh_machine_needs_models_venvs_and_work_space(self):
        self.assertEqual(fs.bytes_needed(), 10_000 + 100 + 1_000 + 500)

    def test_each_venv_is_counted_only_while_missing(self):
        _write(self.python, 1)
        self.assertEqual(fs.bytes_needed(), 10_000 + 100 + 500)
        _write(self.edit_python, 1)
        self.assertEqual(fs.bytes_needed(), 10_000 + 100)

    def test_downloaded_models_are_not_counted_again(self):
        _write(self.models / "diffusion_models" / "w.safetensors", 4_000)
        _write(self.python, 1)
        _write(self.edit_python, 1)
        self.assertEqual(fs.bytes_needed(), 6_000 + 100)

    def old_install(self):
        """An older install: FireRed, the face swap, RVM and plates under the old names, plus the old video model."""
        old = self.root / "checkpoints" / self.legacy
        _write(old / "firered-image-edit" / "f.gguf", 300)
        _write(old / "faceswap" / "inswapper_128.onnx", 30)
        _write(old / "wan22-fun-5b" / "rvm" / "hub" / "checkpoints" / "rvm_resnet50.pth", 20)
        _write(old / "wan22-fun-5b" / "DWPose" / "yolox_l.onnx", 10)
        _write(old / "wan22-fun-5b" / "Wan2.2-Fun-5B-Control" / "model.safetensors", 4_000)  # the old video model
        _write(self.root / f"{self.legacy}_cache" / "plates" / "abc.png", 5)
        _write(self.root / f"{self.legacy}_cache" / "poses" / "p.npz", 70)
        _write(self.root / "engines" / "VideoX-Fun" / "x.py", 200)
        _write(self.root / "engines" / "Fun5B" / ".venv" / "lib" / "torch.so", 3_000)
        _write(self.root / "engines" / "Fun5B" / ".venv-edit" / "bin" / "python", 1)
        (self.root / f".{self.legacy}_active.lock").write_text("")
        return old

    def test_migration_keeps_what_the_engine_uses_and_deletes_the_old_model(self):
        old = self.old_install()
        freed = fs.migrate_layout(log=lambda *a: None)
        self.assertTrue((self.ckpt / "firered-image-edit" / "f.gguf").is_file())
        self.assertTrue((self.ckpt / "faceswap" / "inswapper_128.onnx").is_file())
        self.assertTrue((self.ckpt / "rvm" / "hub" / "checkpoints" / "rvm_resnet50.pth").is_file())
        self.assertTrue((self.ckpt / "dwpose" / "yolox_l.onnx").is_file())
        self.assertTrue((self.plates / "abc.png").is_file())
        self.assertTrue(self.edit_python.is_file())
        for gone in (old, self.root / "engines" / "VideoX-Fun", self.root / "engines" / "Fun5B",
                     self.root / f"{self.legacy}_cache", self.root / f".{self.legacy}_active.lock"):
            self.assertFalse(gone.exists(), gone)
        self.assertEqual(freed, 4_000 + 70 + 200 + 3_000)
        self.assertEqual(fs.migrate_layout(log=lambda *a: None), 0)  # a no-op once done

    def test_legacy_bytes_are_credited_before_the_download(self):
        self.old_install()
        self.assertEqual(fs.legacy_bytes(), 4_000 + 70 + 200 + 3_000)
        self.assertEqual(fs.bytes_needed(), 11_600 - 7_270)

    def test_an_existing_new_folder_is_kept(self):
        old = self.old_install()
        _write(self.ckpt / "faceswap" / "inswapper_128.onnx", 31)  # already in the new place
        fs.migrate_layout(log=lambda *a: None)
        self.assertEqual((self.ckpt / "faceswap" / "inswapper_128.onnx").stat().st_size, 31)
        self.assertFalse(old.exists())

    def test_nothing_reached_through_a_symlink_is_moved_or_deleted(self):
        """A dev checkout: checkpoints/<old> is a link to the install's folder, which must stay where it is."""
        install = self.root / "install"
        _write(install / "firered-image-edit" / "f.gguf", 300)
        (self.root / "checkpoints").mkdir(parents=True, exist_ok=True)
        os.symlink(install, self.root / "checkpoints" / self.legacy)
        fs.migrate_layout(log=lambda *a: None)
        self.assertTrue((install / "firered-image-edit" / "f.gguf").is_file())
        self.assertFalse((self.ckpt / "firered-image-edit").exists())
        self.assertFalse((self.root / "checkpoints" / self.legacy).exists())  # only the link itself is removed

    def test_never_less_than_the_work_space(self):
        _write(self.python, 1)
        _write(self.edit_python, 1)
        _write(self.models / "w.safetensors", 10_000)
        self.assertEqual(fs.bytes_needed(), 100)

class StatusTests(_TempLogs):
    def test_running_reports_step_and_model_download(self):
        fs.PROGRESS.write_text("6|7|Tải model Wan-Animate-2 và FireRed (~58 GB)\n")
        with open(fs.LOCK, "a+") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            with patch.object(fs, "models_bytes", return_value=20e9):
                s = fs.status()
        self.assertEqual((s["state"], s["step"], s["total"], s["downloaded_gb"]), ("running", 6, 7, 20.0))
        self.assertEqual(s["label"], "Tải model Wan-Animate-2 và FireRed (~58 GB)")

    def test_no_download_size_before_the_download_step(self):
        fs.PROGRESS.write_text("4|7|Cài môi trường ComfyUI (PyTorch, ~8 GB)\n")
        with open(fs.LOCK, "a+") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            s = fs.status()
        self.assertEqual((s["state"], s["step"], s["downloaded_gb"]), ("running", 4, None))

    def test_failed_result_is_shown_until_installed(self):
        fs.RESULT.write_text("failed|Lỗi ở bước: Tải model — xem logs/wan2-setup.log\n")
        with patch.object(fs, "installed", return_value=False):
            self.assertEqual(fs.status()["state"], "failed")
        with patch.object(fs, "installed", return_value=True):
            self.assertEqual(fs.status()["state"], "installed")


class ScriptTests(unittest.TestCase):
    ROOT = Path(__file__).resolve().parent.parent

    def test_scripts_parse(self):
        for script in ("install/setup_wan2.sh", "install/download_wan2_models.sh"):
            subprocess.run(["bash", "-n", str(self.ROOT / script)], check=True)

    def _packages(self, lock):
        lines = [line for line in (self.ROOT / lock).read_text().splitlines() if line and not line.startswith("#")]
        return dict(line.split("==", 1) for line in lines if "==" in line), lines

    def test_locks_pin_every_package(self):
        for lock in ("install/wan2-comfy-requirements.lock", "install/wan2-edit-requirements.lock"):
            packages, lines = self._packages(lock)
            self.assertTrue(lines)
            self.assertEqual(len(packages), len(lines), lock)

    def test_comfy_lock_has_no_packages_that_overwrite_each_other(self):
        """Wheels that unpack into the same folder: which one wins depends on install order."""
        packages, _ = self._packages("install/wan2-comfy-requirements.lock")
        self.assertNotIn("onnxruntime", packages)  # onnxruntime-gpu's onnxruntime/
        self.assertEqual([p for p in packages if p.startswith("opencv")], ["opencv-python-headless"])
        self.assertEqual([p for p in packages if p.startswith("nvidia-") and p.endswith("-cu12")], [])

    def test_comfy_lock_has_what_the_server_imports(self):
        packages, _ = self._packages("install/wan2-comfy-requirements.lock")
        for name in ("torch", "sageattention", "comfy-kitchen", "comfy-aimdo", "aiohttp", "imageio", "scipy", "av",
                     "rtmlib", "onnxruntime-gpu", "matplotlib", "huggingface-hub"):
            self.assertIn(name, packages)
        self.assertTrue(packages["torch"].endswith("+cu130"))

    def test_comfyui_is_pinned_to_a_commit(self):
        source = json.loads((self.ROOT / "install" / "wan2-source.json").read_text())
        self.assertIn("ComfyUI", source["repo"])
        self.assertRegex(source["commit"], r"^[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
