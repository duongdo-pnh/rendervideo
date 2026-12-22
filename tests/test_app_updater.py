"""Tự cập nhật app từ thư mục Drive công khai (app_updater.py)."""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app_updater as up

LISTING = """
<div class="flip-entries">
<div class="flip-entry" id="entry-1AbCdeF_old" tabindex="0" role="link">
 <div class="flip-entry-info"><a href="https://drive.google.com/file/d/1AbCdeF_old/view?usp=drive_web">
 <div class="flip-entry-title">byscom-render-desktop_1.4.0_amd64.deb</div></a></div></div>
<div class="flip-entry" id="entry-2XyZ-new" tabindex="0" role="link">
 <div class="flip-entry-info"><a href="https://drive.google.com/file/d/2XyZ-new/view?usp=drive_web">
 <div class="flip-entry-thumb"><img src="x"></div>
 <div class="flip-entry-title">byscom-render-desktop_1.4.2_amd64.deb</div></a></div></div>
<div class="flip-entry" id="entry-3notes" tabindex="0" role="link">
 <div class="flip-entry-title">ghi ch&uacute; 1.4.9.txt</div></div>
</div>
"""

SOURCE_FILES = {name: f"# {name}\n" for name in up.REQUIRED_IN_SRC}
SOURCE_FILES["requirements.txt"] = "torch==2.1.0\nrequests==2.31.0\n"


def make_source_tar(path, files=SOURCE_FILES):
    with tarfile.open(path, "w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


def make_deb(path, version, files=SOURCE_FILES):
    """.deb thật (dpkg-deb -b) giống bản Tauri build: mã nguồn nằm ở resources/."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "pkg"
        res = root / "usr/lib/byscom-render-desktop/resources"
        res.mkdir(parents=True)
        make_source_tar(res / "rendervideo-src.tar.gz", files)
        (root / "DEBIAN").mkdir()
        (root / "DEBIAN/control").write_text(
            f"Package: byscom-render-desktop\nVersion: {version}\nArchitecture: amd64\n"
            "Maintainer: test <t@example.com>\nDescription: test\n")
        subprocess.run(["dpkg-deb", "-b", "--root-owner-group", str(root), str(path)],
                       check=True, capture_output=True)
    return path


class _TempRoot(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        paths = {"ROOT": self.root, "VERSION_MARKER": self.root / ".bundled-version",
                 "PENDING_FLAG": self.root / ".update-pending",
                 "UPLOADING_MARKER": self.root / ".drive-uploading",
                 "STATE_FILE": self.root / ".update-state.json", "STAGING": self.root / ".update",
                 "BACKEND_PID_FILE": self.root / ".backend_run.pid"}
        for name, value in paths.items():
            p = patch.object(up, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(up, "_env", side_effect=lambda name, default="": default)
        p.start()
        self.addCleanup(p.stop)
        up.VERSION_MARKER.write_text("1.4.1")


class ListingTests(unittest.TestCase):
    def test_parses_embedded_folder_view(self):
        self.assertEqual(up.parse_folder_listing(LISTING), [
            ("1AbCdeF_old", "byscom-render-desktop_1.4.0_amd64.deb"),
            ("2XyZ-new", "byscom-render-desktop_1.4.2_amd64.deb"),
            ("3notes", "ghi chú 1.4.9.txt"),
        ])

    def test_empty_folder_is_not_an_error_but_a_private_one_is(self):
        empty = ('<html><head><title>byscom-server-render</title></head><body class="flip-embedded">'
                 '<div id="flip-contents"><div class="flip-entries"></div></div></body></html>')
        with patch("requests.get", return_value=Mock(status_code=200, text=empty)):
            self.assertEqual(up._list_public("F"), [])
        with patch("requests.get", return_value=Mock(status_code=404, text="Error 404")):
            with self.assertRaisesRegex(RuntimeError, "ai có link"):
                up._list_public("F")

    def test_picks_the_highest_newer_deb_only(self):
        files = up.parse_folder_listing(LISTING) + [("4odd", "byscom-render-desktop_1.10.0_amd64.deb (1)")]
        self.assertEqual(up.pick_update(files, "1.4.1"), ("1.4.2", "2XyZ-new",
                                                          "byscom-render-desktop_1.4.2_amd64.deb"))
        self.assertIsNone(up.pick_update(files, "1.4.2"))
        self.assertIsNone(up.pick_update(files, "1.4.1", skip={"1.4.2"}))
        self.assertEqual(up.pick_update([("a", "byscom-render-desktop_1.10.0_amd64.deb")], "1.9.9")[0],
                         "1.10.0")

    def test_folder_id_from_link_or_id(self):
        for raw, want in (("https://drive.google.com/drive/folders/1Ab-c_D?usp=sharing", "1Ab-c_D"),
                          ("https://drive.google.com/open?id=XYZ", "XYZ"), (" 1Ab-c_D ", "1Ab-c_D")):
            with patch.object(up, "UPDATE_FOLDER", raw):
                self.assertEqual(up.folder_id(), want)

    def test_folder_is_written_in_the_source(self):
        with patch.object(up, "_env", return_value="https://drive.google.com/drive/folders/OTHER"):
            self.assertEqual(up.folder_id(), "1ShUXQzzGuAKN2WAlpNPOD8DkNSAp4anD")


class FlagTests(_TempRoot):
    def test_pending_only_while_the_updater_is_alive(self):
        self.assertFalse(up.update_pending())
        up._set_pending("1.4.2")
        self.assertTrue(up.update_pending())
        up.PENDING_FLAG.write_text(json.dumps({"pid": 999999999, "version": "1.4.2"}))
        self.assertFalse(up.update_pending())  # updater chết: máy không đứng nhận việc mãi

    def test_drive_uploading_marker(self):
        self.assertFalse(up._upload_in_progress())
        with up.drive_uploading():
            self.assertTrue(up._upload_in_progress())
        self.assertFalse(up._upload_in_progress())

    def test_disabled_in_a_git_checkout(self):
        self.assertTrue(up.enabled()[0])
        (self.root / ".git").mkdir()
        self.assertFalse(up.enabled()[0])
        self.assertEqual(up.status()["state"], "disabled")


@unittest.skipUnless(shutil.which("dpkg-deb"), "needs dpkg-deb")
class PackageTests(_TempRoot):
    def test_extracts_source_from_a_real_deb(self):
        deb = make_deb(self.root / "a.deb", "1.4.2")
        src = up.extract_source(deb, "1.4.2", self.root / "x")
        with tarfile.open(src) as tar:
            self.assertIn("backend/app.py", tar.getnames())

    def test_rejects_version_mismatch_and_incomplete_source(self):
        deb = make_deb(self.root / "a.deb", "1.4.0")
        with self.assertRaisesRegex(RuntimeError, "Version"):
            up.extract_source(deb, "1.4.2", self.root / "x")
        files = {k: v for k, v in SOURCE_FILES.items() if k != "backend/app.py"}
        deb = make_deb(self.root / "b.deb", "1.4.2", files)
        with self.assertRaisesRegex(RuntimeError, "thiếu"):
            up.extract_source(deb, "1.4.2", self.root / "x")
        (self.root / "c.deb").write_bytes(b"<html>quota</html>")
        with self.assertRaisesRegex(RuntimeError, "hỏng"):
            up.extract_source(self.root / "c.deb", "1.4.2", self.root / "x")

    def test_requirements_changed(self):
        src = self.root / "src.tar.gz"
        make_source_tar(src)
        work = self.root / "w"
        work.mkdir()
        (self.root / "requirements.txt").write_text(SOURCE_FILES["requirements.txt"])
        self.assertIsNone(up.requirements_changed(src, work))
        (self.root / "requirements.txt").write_text("requests==2.0\n")
        self.assertEqual(up.requirements_changed(src, work).read_text(), SOURCE_FILES["requirements.txt"])


class EnsureRequirementsTests(_TempRoot):
    """Cài .deb bằng tay chỉ thay mã nguồn: backend tự pip khi requirements.txt đổi (vd. Playwright cho Veo)."""

    def setUp(self):
        super().setUp()
        for name, value in {"MAIN_PYTHON": self.root / "venv/bin/python",
                            "REQUIREMENTS_STAMP": self.root / ".requirements-installed"}.items():
            p = patch.object(up, name, value)
            p.start()
            self.addCleanup(p.stop)
        up.MAIN_PYTHON.parent.mkdir(parents=True)
        up.MAIN_PYTHON.write_text("")
        (self.root / "requirements.txt").write_text("torch==2.0\nplaywright==1.66.0\n")

    def test_installs_once_per_requirements_file(self):
        with patch.object(up, "pip_install") as pip:
            self.assertTrue(up.ensure_requirements())       # chưa có dấu (máy cũ / .deb mới): pip
            self.assertFalse(up.ensure_requirements())      # đã cài đúng file này: thôi
            (self.root / "requirements.txt").write_text("playwright==1.67.0\n")
            self.assertTrue(up.ensure_requirements())       # file đổi: pip lại
        self.assertEqual(pip.call_count, 2)
        self.assertEqual(pip.call_args.args[0].read_text(), "playwright==1.67.0\n")

    def test_failed_pip_is_retried_next_start(self):
        with patch.object(up, "pip_install", side_effect=RuntimeError("pip install lỗi")):
            with self.assertRaises(RuntimeError):
                up.ensure_requirements()
        self.assertFalse(up.REQUIREMENTS_STAMP.exists())

    def test_skips_shared_dev_venv_and_running_setup(self):
        with patch.object(up, "pip_install") as pip:
            (self.root / ".setup-in-progress").write_text("installing")
            self.assertFalse(up.ensure_requirements())
            (self.root / ".setup-in-progress").unlink()
            shutil.move(str(self.root / "venv"), str(self.root / "real-venv"))
            (self.root / "venv").symlink_to(self.root / "real-venv")
            self.assertFalse(up.ensure_requirements())
        pip.assert_not_called()


@unittest.skipUnless(shutil.which("dpkg-deb"), "needs dpkg-deb")
class RunOnceTests(_TempRoot):
    def setUp(self):
        super().setUp()
        self.deb = make_deb(self.root / "release.deb", "1.4.2")
        (self.root / "requirements.txt").write_text(SOURCE_FILES["requirements.txt"])
        self.listing = [("2XyZ-new", "byscom-render-desktop_1.4.2_amd64.deb")]

    def _download(self, file_id, dest):
        shutil.copy(self.deb, dest)
        return dest

    def test_waits_for_idle_then_applies(self):
        idle = iter([False, False, True])
        seen = {}

        def fake_idle():
            seen.setdefault("pending", []).append(up.update_pending())
            return next(idle)

        with patch.object(up, "list_folder", return_value=self.listing), \
                patch.object(up, "download", side_effect=self._download), \
                patch.object(up, "machine_idle", side_effect=fake_idle), \
                patch.object(up.time, "sleep"), \
                patch.object(up, "apply") as apply:
            self.assertTrue(up.run_once(set()))
        self.assertEqual(seen["pending"], [True, True, True])  # ngừng nhận việc trong lúc chờ
        src, version, new_req, deb = apply.call_args.args
        self.assertEqual((version, new_req, deb.name), ("1.4.2", None, "byscom-render-desktop_1.4.2_amd64.deb"))

    def test_broken_release_is_skipped_until_a_newer_one(self):
        skip = set()
        with patch.object(up, "list_folder", return_value=self.listing), \
                patch.object(up, "download", side_effect=RuntimeError("Drive trả trang HTML")), \
                patch.object(up, "apply") as apply:
            self.assertFalse(up.run_once(skip))
            self.assertFalse(up.run_once(skip))
        apply.assert_not_called()
        self.assertEqual(skip, {"1.4.2"})
        self.assertEqual(up.status()["state"], "idle")  # vòng 2 không thấy gì mới
        self.assertFalse(up.update_pending())

    def test_failed_apply_keeps_the_running_version(self):
        with patch.object(up, "list_folder", return_value=self.listing), \
                patch.object(up, "download", side_effect=self._download), \
                patch.object(up, "machine_idle", return_value=True), \
                patch.object(up, "apply", side_effect=RuntimeError("pip install lỗi")):
            self.assertFalse(up.run_once(set()))
        self.assertEqual(up.status()["state"], "failed")
        self.assertFalse(up.update_pending())
        self.assertEqual(up.installed_version(), "1.4.1")

    def test_apply_replaces_source_and_restarts(self):
        src = self.root / "src.tar.gz"
        make_source_tar(src)
        up._set_pending("1.4.2")
        stopped = []
        with patch.object(up, "_terminate", side_effect=lambda pid, label, timeout=30: stopped.append(label)), \
                patch.object(up, "stop_engine_servers"), patch.object(up, "_port_free"), \
                patch.object(up, "_spawn_backend") as spawn, patch.object(up, "pip_install") as pip:
            up.BACKEND_PID_FILE.write_text(str(os.getpid()))
            up.apply(src, "1.4.2")
        self.assertEqual((self.root / "backend/app.py").read_text(), "# backend/app.py\n")
        self.assertEqual(up.installed_version(), "1.4.2")
        self.assertFalse(up.PENDING_FLAG.exists())
        self.assertEqual(stopped[-1], "backend.run")
        spawn.assert_called_once()
        pip.assert_not_called()


class WorkerGateTests(unittest.TestCase):
    def test_drive_queue_starts_nothing_while_update_pending(self):
        import queue_worker as qw

        ticks = iter([True, True, False])
        with patch.object(qw.app_updater, "update_pending", return_value=True), \
                patch.object(qw.db, "next_drive_upload") as nxt, \
                patch.object(qw, "_sleep_while"):
            qw.drive_upload_loop(lambda: next(ticks))
        nxt.assert_not_called()


class StaleWorkerTests(unittest.TestCase):
    """Cài .deb tay giữa lúc đang render: worker cũ chạy nốt job rồi mới được thay — trước đây
    worker mới thấy khoá còn giữ nên thoát, worker cũ xong việc cũng thoát, hàng chờ đứng."""

    def setUp(self):
        from backend import workers

        self.w = workers
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        p = patch.object(workers, "ROOT", root)
        p.start()
        self.addCleanup(p.stop)
        (root / ".queue_worker.lock").write_text("4242")
        os.utime(root / ".queue_worker.lock", (1, 1))
        (root / ".bundled-version").write_text("1.4.2")

    def test_busy_stale_worker_is_replaced_after_it_exits(self):
        alive = {"n": 0}

        def pid_alive(pid):  # còn sống suốt thời gian chờ ân hạn, rồi render xong thì thoát
            alive["n"] += 1
            return alive["n"] <= 14

        with patch.object(self.w, "_pid_alive", side_effect=pid_alive), \
                patch.object(self.w.os, "kill"), patch.object(self.w.time, "sleep"):
            self.assertEqual(self.w._kill_stale_worker("queue_worker.py"), 4242)
            with patch.object(self.w, "_spawn") as spawn, \
                    patch("app_updater.stop_engine_servers") as stop_servers:
                self.w._spawn_after_exit("queue_worker.py", 4242, poll_seconds=0)
        spawn.assert_called_once_with("queue_worker.py")
        stop_servers.assert_called_once()

    def test_start_all_waits_instead_of_spawning_into_a_held_lock(self):
        started = []
        with patch.object(self.w, "MAIN_PYTHON", Path(sys.executable)), \
                patch.object(self.w, "_ensure_pkg_resources"), \
                patch.object(self.w, "_WORKER_SCRIPTS", ("queue_worker.py",)), \
                patch.object(self.w, "_kill_stale_worker", return_value=4242), \
                patch.object(self.w.threading, "Thread") as thread, \
                patch.object(self.w, "_spawn", side_effect=started.append), \
                patch("wan2.installer.auto_start"):
            self.w.start_all()
        self.assertEqual(started, [])
        self.assertEqual(thread.call_args.kwargs["args"], ("queue_worker.py", 4242))


class ShellUpdateTests(_TempRoot):
    def _run(self, code, stderr=""):
        return subprocess.CompletedProcess([], code, stdout="", stderr=stderr)

    def test_install_shell_outcomes(self):
        helper = self.root / "install-update"
        with patch.object(up, "SHELL_HELPER", helper):
            self.assertIn("cài tay", up.install_shell("x.deb"))  # chưa có helper
            helper.write_text("#!/bin/sh\n")
            for code, err, ok in ((0, "", True), (up.SHELL_NOT_NEWER, "", True),
                                  (1, "sudo: a password is required", False), (3, "refused", False)):
                with patch.object(up.subprocess, "run", return_value=self._run(code, err)) as run:
                    result = up.install_shell(self.root / "u.deb")
                self.assertEqual(result is None, ok, (code, result))
                self.assertEqual(run.call_args.args[0][:3], ["sudo", "-n", str(helper)])
            with patch.object(up.subprocess, "run", return_value=self._run(1, "a password is required")):
                self.assertIn("admin", up.install_shell("u.deb"))

    def _apply(self, problem):
        src = self.root / "src.tar.gz"
        make_source_tar(src)
        order = []
        with patch.object(up, "_terminate"), patch.object(up, "stop_engine_servers"), \
                patch.object(up, "_port_free"), \
                patch.object(up, "_spawn_backend", side_effect=lambda: order.append("backend")), \
                patch.object(up, "install_shell", side_effect=lambda deb: order.append("shell") or problem):
            up.apply(src, "1.4.2", deb=self.root / "u.deb")
        return order

    def test_shell_is_installed_after_the_backend_restarted(self):
        self.assertEqual(self._apply(None), ["backend", "shell"])
        self.assertEqual(up.status()["state"], "idle")

    def test_shell_failure_keeps_the_new_source_and_is_reported(self):
        self._apply("tài khoản chạy app không phải admin")
        self.assertEqual(up.installed_version(), "1.4.2")
        st = up.status()
        self.assertEqual((st["state"], st["version"]), ("partial", "1.4.2"))
        with patch.object(up, "list_folder", return_value=[]):
            up.run_once(set())  # vòng sau không có gì mới: vẫn còn báo vỏ chưa cập nhật
        self.assertEqual(up.status()["state"], "partial")


@unittest.skipUnless(shutil.which("dpkg-deb"), "needs dpkg-deb")
class InstallHelperScriptTests(unittest.TestCase):
    """desktop/deb/install-update chạy bằng root: phải từ chối mọi thứ không phải gói của app."""
    HELPER = Path(__file__).resolve().parents[1] / "desktop" / "deb" / "install-update"

    def run_helper(self, arg, tmp):
        log = Path(tmp) / "update.log"
        out = subprocess.run(["bash", str(self.HELPER), str(arg)], capture_output=True, text=True,
                             env={**os.environ, "BYSCOM_UPDATE_LOG": str(log)})
        return out.returncode, log.read_text()

    def test_refuses_non_deb_and_other_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, log = self.run_helper(Path(tmp) / "x.txt", tmp)
            self.assertEqual(code, 2, log)
            other = Path(tmp) / "pkg"
            (other / "DEBIAN").mkdir(parents=True)
            (other / "DEBIAN/control").write_text(
                "Package: evil\nVersion: 99.0.0\nArchitecture: amd64\nMaintainer: x <x@x>\nDescription: x\n")
            deb = Path(tmp) / "evil.deb"
            subprocess.run(["dpkg-deb", "-b", "--root-owner-group", str(other), str(deb)], check=True,
                           capture_output=True)
            code, log = self.run_helper(deb, tmp)
            self.assertEqual(code, 3, log)
            self.assertIn("refused: package evil", log)


class BootServiceTests(_TempRoot):
    def test_backend_under_systemd_is_restarted_by_systemd_not_spawned_twice(self):
        src = self.root / "src.tar.gz"
        make_source_tar(src)
        up.BACKEND_PID_FILE.write_text("4242")
        with patch.object(up, "_terminate") as term, patch.object(up, "stop_engine_servers"), \
                patch.object(up, "_backend_managed", return_value=True), \
                patch.object(up, "_port_up", return_value=True), \
                patch.object(up, "_spawn_backend") as spawn:
            up.apply(src, "1.4.2")
        self.assertEqual(term.call_args_list[-1].args[:2], (4242, "backend.run"))
        spawn.assert_not_called()

    def test_systemd_never_bringing_it_back_falls_back_to_spawning(self):
        src = self.root / "src.tar.gz"
        make_source_tar(src)
        up.BACKEND_PID_FILE.write_text("4242")
        with patch.object(up, "_terminate"), patch.object(up, "stop_engine_servers"), \
                patch.object(up, "_backend_managed", return_value=True), \
                patch.object(up, "_port_up", return_value=False), \
                patch.object(up, "_spawn_backend") as spawn:
            up.apply(src, "1.4.2")
        spawn.assert_called_once()

    def test_managed_detection_reads_the_cgroup(self):
        self.assertFalse(up._backend_managed(os.getpid()))
        self.assertFalse(up._backend_managed("nope"))

    def test_linger_is_turned_on_once_for_packaged_installs(self):
        from backend import workers

        unit = self.root / "byscom-render-backend.service"
        unit.write_text("[Unit]\n")
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd[:2])
            return subprocess.CompletedProcess(cmd, 0, stdout="no\n" if "show-user" in cmd else "", stderr="")

        with patch.object(workers, "BOOT_UNIT", unit), patch.object(workers, "ROOT", self.root), \
                patch.object(workers.subprocess, "run", side_effect=fake_run):
            workers.ensure_boot_start()
            self.assertEqual(calls, [["loginctl", "show-user"], ["loginctl", "enable-linger"]])
            calls.clear()
            (self.root / ".git").mkdir()
            workers.ensure_boot_start()  # máy dev: không đụng tới
            self.assertEqual(calls, [])


@unittest.skipUnless(shutil.which("dpkg-deb"), "needs dpkg-deb")
class AutoToggleTests(_TempRoot):
    def setUp(self):
        super().setUp()
        self.deb = make_deb(self.root / "release.deb", "1.4.2")
        (self.root / "requirements.txt").write_text(SOURCE_FILES["requirements.txt"])
        self.listing = [("old", "byscom-render-desktop_1.4.0_amd64.deb"),
                        ("2XyZ-new", "byscom-render-desktop_1.4.2_amd64.deb")]
        self.auto = True
        p = patch.object(up, "auto_enabled", side_effect=lambda: self.auto)
        p.start()
        self.addCleanup(p.stop)

    def _download(self, file_id, dest):
        shutil.copy(self.deb, dest)
        return dest

    def test_auto_off_only_reports_the_new_release(self):
        self.auto = False
        with patch.object(up, "list_folder", return_value=self.listing), \
                patch.object(up, "download") as dl, patch.object(up, "apply") as apply:
            self.assertFalse(up.run_once(set()))
        dl.assert_not_called()
        apply.assert_not_called()
        st = up.status()
        self.assertEqual((st["state"], st["version"], st["latest"]), ("available", "1.4.2", "1.4.2"))
        self.assertIsNotNone(st["checked_at"])

    def test_update_now_installs_even_with_auto_off(self):
        self.auto = False
        with patch.object(up, "list_folder", return_value=self.listing), \
                patch.object(up, "download", side_effect=self._download), \
                patch.object(up, "machine_idle", return_value=True), patch.object(up, "apply") as apply:
            self.assertTrue(up.run_once(set(), manual=True))
        self.assertEqual(apply.call_args.args[1], "1.4.2")

    def test_turning_auto_off_while_waiting_gives_the_machine_back(self):
        def idle():
            self.auto = False  # người dùng tắt tự động trong lúc máy đang chờ render xong
            return False

        with patch.object(up, "list_folder", return_value=self.listing), \
                patch.object(up, "download", side_effect=self._download), \
                patch.object(up, "machine_idle", side_effect=idle), \
                patch.object(up.time, "sleep"), patch.object(up, "apply") as apply:
            self.assertFalse(up.run_once(set()))
        apply.assert_not_called()
        self.assertFalse(up.update_pending())
        self.assertEqual(up.status()["state"], "available")

    def test_up_to_date_still_shows_the_latest_on_drive(self):
        up.VERSION_MARKER.write_text("1.4.2")
        with patch.object(up, "list_folder", return_value=self.listing):
            up.run_once(set())
        st = up.status()
        self.assertEqual((st["state"], st["latest"], st["installed"]), ("idle", "1.4.2", "1.4.2"))

    def test_requests_are_consumed_once(self):
        self.assertIsNone(up._take_request())
        with patch.object(up, "REQUEST_FILE", self.root / ".update-request"):
            up.request("install")
            self.assertEqual(up._take_request(), "install")
            self.assertIsNone(up._take_request())


class UpdateApiTests(_TempRoot):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient

        from core import dashboard_reporter
        from backend import app as app_module

        p = patch.object(dashboard_reporter, "dashboard_enabled", lambda: True)
        p.start()
        self.addCleanup(p.stop)
        self.client = TestClient(app_module.app)  # no `with`: the lifespan (worker start-up) never runs
        p = patch.object(up, "REQUEST_FILE", self.root / ".update-request")
        p.start()
        self.addCleanup(p.stop)

    def test_status_and_toggle(self):
        with patch.object(up, "set_auto") as set_auto:
            r = self.client.post("/api/update/settings", json={"auto": False})
        self.assertEqual(r.status_code, 200, r.text)
        set_auto.assert_called_once_with(False)
        st = self.client.get("/api/update").json()
        self.assertEqual(st["installed"], "1.4.1")
        self.assertIn("1ShUXQzzGuAKN2WAlpNPOD8DkNSAp4anD", st["folder_url"])

    def test_check_and_install_need_a_running_updater(self):
        with patch.object(up, "updater_running", return_value=False):
            self.assertEqual(self.client.post("/api/update/check").status_code, 409)
        with patch.object(up, "updater_running", return_value=True):
            self.assertEqual(self.client.post("/api/update/install").status_code, 200)
        self.assertEqual(up._take_request(), "install")

    def test_dev_checkout_refuses(self):
        (self.root / ".git").mkdir()
        r = self.client.post("/api/update/check")
        self.assertEqual(r.status_code, 409)
        self.assertIn("git checkout", r.json()["detail"])


if __name__ == "__main__":
    unittest.main()
