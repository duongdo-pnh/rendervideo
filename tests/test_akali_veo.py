"""akali_bridge's Veo branch (doc_api/AKALI_VEO.md): when the machine declares `veo`, image detection, params,
the Veo job it creates, and the /complete | /fail | /cancel mapping. akali, Drive and Google Flow are mocked; the
Veo job is simulated by editing its row (veo_worker is not run)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import akali_bridge as ab
import database as db
import tts_db
from veo_source import db as vdb
from veo_source import flow


class _TempDb(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for target, attr, value in ((db, "DB_PATH", self.tmp / "jobs.db"), (tts_db, "DB_PATH", self.tmp / "jobs.db"),
                                    (vdb, "DB_PATH", self.tmp / "jobs.db"), (ab, "_veo_jobs_dir", lambda: self.tmp / "veo")):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        tts_db.init_db()
        vdb.init_db()
        ab._init_batches_table()

    def folder(self, *names):
        d = self.tmp / "in"
        d.mkdir(exist_ok=True)
        for n in names:
            (d / n).write_bytes(b"\x89PNG....")
        return d


class VeoAvailabilityTests(_TempDb):
    """§1: `veo` chỉ khai báo khi bật, có Chrome + Playwright, worker chạy, đã đăng nhập Flow, còn tín dụng, bật Drive
    và hàng chờ Veo trống."""

    def setUp(self):
        super().setUp()
        ab.set_veo_enabled(True)
        self.browser = {"chrome": True, "logged_in": True}
        for target, attr, value in (
                (ab, "_veo_worker_running", lambda: self.worker),
                (flow, "browser_status", lambda: dict(self.browser)),
                (flow, "credits_out", lambda: self.credits_out),
                (ab.gdrive, "drive_enabled", lambda: self.drive)):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.worker, self.credits_out, self.drive = True, False, True

    def test_ready_machine_declares_veo(self):
        self.assertIsNone(ab._veo_unavailable())
        with patch.object(ab.gpu_info, "latentsync_blocked", return_value=True), \
                patch("wan2_adapter.unavailable_reason", return_value=("x", [])), \
                patch("tbdub_adapter.unavailable_reason", return_value=("x", [])):
            self.assertEqual(ab._claim_engines(), ["musetalk", "veo"])

    def test_off_until_the_operator_turns_it_on_in_the_app(self):
        with db._connect() as con:
            con.execute("DELETE FROM app_config WHERE key=?", (ab.VEO_CONFIG_KEY,))
        self.assertFalse(ab.veo_enabled())  # máy mới cài: tắt
        self.assertIn("chưa bật", ab._veo_unavailable())
        ab.set_veo_enabled(False)
        self.assertIsNotNone(ab._veo_unavailable())
        ab.set_veo_enabled(True)  # lưu trong jobs.db, không cần .env
        self.assertTrue(ab.veo_enabled())
        self.assertIsNone(ab._veo_unavailable())

    def test_each_missing_condition_keeps_veo_out(self):
        cases = {
            "worker": lambda: setattr(self, "worker", False),
            "login": lambda: self.browser.update(logged_in=False),
            "never checked": lambda: self.browser.update(logged_in=None),
            "chrome": lambda: self.browser.update(chrome=False),
            "credits": lambda: setattr(self, "credits_out", True),
            "drive": lambda: setattr(self, "drive", False),
        }
        for name, breaks in cases.items():
            with self.subTest(name):
                self.worker, self.credits_out, self.drive = True, False, True
                self.browser = {"chrome": True, "logged_in": True}
                breaks()
                self.assertIsNotNone(ab._veo_unavailable())

    def test_busy_veo_queue_keeps_veo_out(self):
        vdb.create_job("tay", "/a.png", {}, "p", None, 60, {"mode": "continuation"}, 8)
        self.assertIn("hàng chờ Veo", ab._veo_unavailable())


class IdentifyVeoImageTests(_TempDb):
    def test_any_image_name_other_files_ignored(self):
        self.assertEqual(ab._identify_veo_image(self.folder("Mẫu Linh.JPG", "ghi chu.txt")).name, "Mẫu Linh.JPG")

    def test_zero_or_many_images_are_not_retryable(self):
        for names in (("a.txt",), ("a.png", "b.jpg")):
            with self.subTest(names=names):
                d = self.tmp / "-".join(names)
                d.mkdir()
                for n in names:
                    (d / n).write_bytes(b"x")
                with self.assertRaises(ab.BridgeFailure) as err:
                    ab._identify_veo_image(d)
                self.assertFalse(err.exception.retryable)


class VeoOptionsTests(unittest.TestCase):
    def test_defaults_are_the_render_machine_way(self):
        opts = ab._veo_options({"engine": "veo", "target_seconds": 90})
        self.assertEqual({k: opts[k] for k in ("mode", "reset_every", "model", "final_model", "interpolate")},
                         {"mode": "continuation", "reset_every": 3, "model": "lite", "final_model": "omni",
                          "interpolate": False})
        self.assertTrue(opts["seam_agent"])
        self.assertTrue(opts["lite_only"])  # mặc định toàn Lite: final_model không dùng
        self.assertFalse(ab._veo_options({"target_seconds": 90, "lite_only": "false"})["lite_only"])
        self.assertFalse(ab._veo_options({"target_seconds": 90, "model": "omni"})["lite_only"])
        self.assertFalse(opts["regen_frames"])  # sửa ảnh nối đổi mặt ở chỗ nối: nhìn như biến hình (job 38)
        self.assertEqual(opts["target_seconds"], 90)

    def test_prompt_options_pass_through(self):
        opts = ab._veo_options({"target_seconds": "60", "gioi_tinh": "nam", "cam_san_pham": True, "ghi_chu": "cười",
                                "aspect": "16:9", "reset_every": "0", "interpolate": "false"})
        self.assertEqual(opts["options"]["gioi_tinh"], "nam")
        self.assertTrue(opts["options"]["cam_san_pham"])
        self.assertEqual((opts["aspect"], opts["reset_every"], opts["interpolate"]), ("16:9", 0, False))
        self.assertFalse(ab._veo_options({"target_seconds": 60, "cam_san_pham": "false"})["options"]["cam_san_pham"])

    def test_missing_or_bad_values_are_not_retryable(self):
        for params in ({}, {"target_seconds": "abc"}, {"target_seconds": 90, "reset_every": "x"}):
            with self.subTest(params=params), self.assertRaises(ab.BridgeFailure) as err:
                ab._veo_options(params)
            self.assertFalse(err.exception.retryable)


class PrepareVeoTests(_TempDb):
    def submit(self, params, *names):
        with patch.object(ab.gdrive, "drive_enabled", return_value=True), \
                patch.object(ab, "_result_folder_id", return_value="FOLDER"), \
                patch.object(ab.gdrive, "trash_folder_contents", return_value=["old.mp4"]) as trash:
            result = ab._prepare_and_submit_veo(55, self.folder(*(names or ("anh.jpg",))), params)
        return result, trash

    def test_creates_one_veo_job_that_uploads_to_the_akali_folder(self):
        (batch_id, folder_name, errors), trash = self.submit({"engine": "veo", "target_seconds": 60,
                                                              "gioi_tinh": "nam"})
        trash.assert_called_once_with("FOLDER")  # "Chạy lại" cùng id: folder chỉ còn source mới (§4.5)
        self.assertEqual((folder_name, errors), ("veo__job55", None))
        job = vdb.get_job(int(batch_id.removeprefix("veo:")))
        self.assertEqual((job["status"], job["drive_folder"], job["name"]), ("pending", "veo__job55", "veo_job55"))
        self.assertEqual(job["settings"]["reset_every"], 3)  # 2 clip nối tiếp + 1 clip quay về ảnh gốc
        self.assertEqual(job["settings"]["model"], "lite")  # Lite nối tiếp: khung đầu sát ảnh nối (job 41)
        self.assertTrue(job["settings"]["lite_only"])  # mặc định toàn Lite: không clip Omni quay về
        self.assertNotIn("final_model", job["settings"])
        self.assertNotIn("regen_frames", job["settings"])
        self.assertEqual(job["options"]["gioi_tinh"], "nam")
        self.assertTrue(Path(job["image_path"]).is_file())

    def test_bad_params_are_not_retryable_and_create_nothing(self):
        with self.assertRaises(ab.BridgeFailure) as err:
            self.submit({"engine": "veo", "target_seconds": 5})
        self.assertFalse(err.exception.retryable)
        self.assertEqual(vdb.list_jobs(), [])

    def test_no_drive_means_another_machine_should_take_it(self):
        with patch.object(ab.gdrive, "drive_enabled", return_value=False), \
                self.assertRaises(ab.BridgeFailure) as err:
            ab._prepare_and_submit_veo(55, self.folder("a.png"), {"target_seconds": 60})
        self.assertTrue(err.exception.retryable)
        self.assertEqual(vdb.list_jobs(), [])


class FinishVeoTests(_TempDb):
    """_finish_veo against a Veo job row in each final state."""

    def setUp(self):
        super().setUp()
        job = vdb.create_job("veo_job9", "/i.png", {}, "p", None, 60, {"mode": "continuation", "model": "lite"}, 8)
        self.veo_id = job["id"]
        vdb.update(self.veo_id, drive_folder="veo__job9")
        with ab._connect() as con:
            con.execute("INSERT INTO akali_batches (akali_job_id, claim_token, batch_id, excel_stem) "
                        "VALUES (9, 't', ?, ?)", (f"veo:{self.veo_id}", "veo__job9"))
        self.calls = []
        for name in ("complete", "fail", "cancel"):
            p = patch.object(ab, name, side_effect=lambda *a, _n=name, **k: self.calls.append((_n, a, k)))
            p.start()
            self.addCleanup(p.stop)
        for attr, value in (("heartbeat", lambda *a, **k: None), ("_heartbeat_seconds", lambda: 0.01),
                            ("_veo_worker_running", lambda: True),
                            ("_abandon_batch", lambda *a, **k: self.calls.append(("abandon", a, {})))):
            p = patch.object(ab, attr, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(ab.time, "sleep")
        p.start()
        self.addCleanup(p.stop)

    def run_finish(self):
        ab._finish_veo(9, "t", f"veo:{self.veo_id}", "veo__job9")
        with ab._connect() as con:
            return con.execute("SELECT status FROM akali_batches WHERE akali_job_id = 9").fetchone()["status"]

    def test_done_cleans_folder_keeping_only_the_source_then_completes_with_report(self):
        clips = [{"file": "clip_01.mp4", "use": True, "qa": {"ok": True}},
                 {"file": "clip_02.mp4", "use": False, "qa": {"ok": False}}]
        vdb.update(self.veo_id, status="done", output_path="/s.mp4", clips=clips, generations=3, policy_failures=1,
                   output_info={"duration": 61.5, "width": 720, "height": 1280, "check": {"ok": True}},
                   drive_link="https://drive.google.com/file/d/KEEP1/view")
        with patch.object(ab, "_result_folder_id", return_value="FOLDER"), \
                patch.object(ab.gdrive, "trash_folder_contents", return_value=[]) as trash:
            status = self.run_finish()
        trash.assert_called_once_with("FOLDER", keep_file_id="KEEP1")
        (name, args, kwargs), = self.calls
        self.assertEqual((name, args[2]), ("complete", "https://drive.google.com/drive/folders/FOLDER"))
        report = kwargs["report"]
        self.assertEqual((report["engine"], report["duration"], report["clips_generated"], report["clips_used"],
                          report["clips_rejected"], report["generations"], report["policy_rejections"]),
                         ("veo", 61.5, 2, 1, 1, 3, 1))
        json.dumps(report)  # gửi được qua HTTP
        self.assertEqual(status, "reported")

    def test_policy_or_quality_failure_is_not_retryable(self):
        vdb.update(self.veo_id, status="failed", error="Veo 3 từ chối 4 lần", error_retryable=0)
        self.assertEqual(self.run_finish(), "abandoned")
        (name, args, kwargs), = self.calls
        self.assertEqual((name, kwargs["retryable"]), ("fail", False))

    def test_flow_failure_lets_another_machine_try(self):
        vdb.update(self.veo_id, status="failed", error="Không thấy nút", error_retryable=1)
        self.run_finish()
        self.assertTrue(self.calls[0][2]["retryable"])

    def test_lost_login_fails_retryable(self):
        with patch.object(flow, "browser_status", return_value={"logged_in": False}):
            self.run_finish()
        (name, args, kwargs), = self.calls
        self.assertEqual(name, "fail")
        self.assertTrue(kwargs["retryable"])
        self.assertEqual(vdb.get_job(self.veo_id)["status"], "cancelled")  # máy này không tạo tiếp

    def test_failed_upload_round_fails_and_leaves_drive_queue(self):
        vdb.update(self.veo_id, status="done", output_path="/s.mp4", drive_pending=1, drive_error="timed out",
                   drive_next_at="2999-01-01 00:00:00")
        self.assertEqual(self.run_finish(), "abandoned")
        self.assertEqual(self.calls[0][0], "fail")
        self.assertFalse(vdb.get_job(self.veo_id)["drive_pending"])  # folder không nhận thêm source về muộn

    def test_cancelled_on_render_machine_reports_cancel(self):
        vdb.update(self.veo_id, status="cancelled")
        self.run_finish()
        self.assertEqual([c[0] for c in self.calls], ["cancel", "abandon"])

    def test_progress_follows_the_veo_job(self):
        job = vdb.get_job(self.veo_id)
        self.assertEqual(ab._veo_progress(job), 1)
        job.update(status="running", clips=[{"file": "a", "use": True, "qa": {"ok": True}}] * 4, clips_needed=8)
        self.assertEqual(ab._veo_progress(job), 2 + 44)
        job["status"] = "assembling"
        self.assertEqual(ab._veo_progress(job), 93)
        job["status"] = "done"
        self.assertEqual(ab._veo_progress(job), ab._VEO_UPLOADING_PROGRESS)


class AppToggleTests(_TempDb):
    """Công tắc ở tab Tạo source Veo3 (POST /api/veo/akali) — bản app cài từ .deb không sửa được .env."""

    def test_toggle_is_saved_in_the_app_and_status_says_why_not_ready(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend import veo

        app = FastAPI()
        app.include_router(veo.router)
        c = TestClient(app)
        with patch.object(veo, "_db_ready", True), patch.object(ab, "_veo_worker_running", return_value=False):
            self.assertEqual(c.get("/api/veo/status").json()["akali"]["enabled"], False)
            r = c.post("/api/veo/akali", json={"enabled": True})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["akali"]["enabled"])
            self.assertTrue(ab.veo_enabled())
            self.assertIsNotNone(r.json()["akali"]["reason"])  # worker không chạy: chưa nhận được, giao diện báo lý do
            c.post("/api/veo/akali", json={"enabled": False})
        self.assertFalse(ab.veo_enabled())


class FlowCreditsTests(unittest.TestCase):
    def test_out_of_credits_is_remembered_until_a_video_is_made(self):
        with tempfile.TemporaryDirectory() as d, patch.object(flow, "STATE_FILE", Path(d) / "s.json"):
            self.assertFalse(flow.credits_out())
            flow.remember_credits(True)
            self.assertTrue(flow.credits_out())
            flow.remember_credits(False)
            self.assertFalse(flow.credits_out())


if __name__ == "__main__":
    unittest.main()
