"""akali_bridge's Wan2 branch (doc_api/AKALI_WAN2.md): engines on claim, folder detection,
params, result folder hygiene, upload retries and the /complete | /fail | /cancel mapping.
akali and Drive are mocked; the render itself is simulated by editing the render job row."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import akali_bridge as ab
from core import database as db
from tts import db as tts_db


class _TempDb(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for target, attr, value in ((db, "DB_PATH", self.tmp / "jobs.db"), (tts_db, "DB_PATH", self.tmp / "jobs.db")):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        tts_db.init_db()
        ab._init_batches_table()

    def folder(self, *names):
        d = self.tmp / "in"
        d.mkdir(exist_ok=True)
        for n in names:
            (d / n).write_bytes(b"x")
        return d


class ClaimEnginesTests(unittest.TestCase):
    def setUp(self):
        from tbdub_engine import adapter as tbdub_adapter

        # Máy test có thể đã cài TBDub: các test wan2 ở đây coi như máy không có TBDub.
        patcher = patch.object(tbdub_adapter, "unavailable_reason", return_value=("Chưa cài TBDub", ["x"]))
        patcher.start()
        self.addCleanup(patcher.stop)
        # Máy test có thể đang đăng nhập Flow: coi như không nhận veo (test riêng ở test_akali_veo.py).
        patcher = patch.object(ab, "_veo_unavailable", return_value="tắt trong test")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_tbdub_declared_when_installed(self):
        from tbdub_engine import adapter as tbdub_adapter
        from wan2 import adapter as wan2_adapter

        with patch.object(ab.gpu_info, "latentsync_blocked", return_value=False), \
                patch.object(wan2_adapter, "unavailable_reason", return_value=("Chưa cài", ["x"])):
            with patch.object(tbdub_adapter, "unavailable_reason", return_value=(None, [])):
                self.assertEqual(ab._claim_engines(), ["musetalk", "latentsync", "tbdub"])
            with patch.object(tbdub_adapter, "unavailable_reason", side_effect=OSError("boom")):
                self.assertEqual(ab._claim_engines(), ["musetalk", "latentsync"])

    def test_wan2_only_when_installed_and_not_installing(self):
        from wan2 import adapter as wan2_adapter
        from wan2 import installer as wan2_setup

        with patch.object(ab.gpu_info, "latentsync_blocked", return_value=False):
            with patch.object(wan2_adapter, "unavailable_reason", return_value=(None, [])), \
                    patch.object(wan2_setup, "running", return_value=False):
                self.assertEqual(ab._claim_engines(), ["musetalk", "latentsync", "wan2"])
            with patch.object(wan2_adapter, "unavailable_reason", return_value=(None, [])), \
                    patch.object(wan2_setup, "running", return_value=True):
                self.assertEqual(ab._claim_engines(), ["musetalk", "latentsync"])
            with patch.object(wan2_adapter, "unavailable_reason", return_value=("Chưa cài", ["x"])):
                self.assertEqual(ab._claim_engines(), ["musetalk", "latentsync"])

    def test_blocked_latentsync_and_broken_checks_never_break_claim(self):
        from wan2 import adapter as wan2_adapter

        with patch.object(ab.gpu_info, "latentsync_blocked", return_value=True), \
                patch.object(wan2_adapter, "unavailable_reason", side_effect=OSError("boom")):
            self.assertEqual(ab._claim_engines(), ["musetalk"])

    def test_claim_sends_engines(self):
        with patch.object(ab, "_claim_engines", return_value=["musetalk", "wan2"]), \
                patch.object(ab, "_base_url", return_value="http://akali"), \
                patch.object(ab, "_worker_key", return_value="k"), \
                patch.object(ab, "_worker_id", return_value="render-01"), \
                patch.object(ab.requests, "post") as post:
            post.return_value.status_code = 204
            self.assertIsNone(ab.claim())
        self.assertEqual(post.call_args.kwargs["json"], {"worker_id": "render-01", "engines": ["musetalk", "wan2"]})


class IdentifyWan2FilesTests(_TempDb):
    def test_akali_names_and_background(self):
        image, video, bg = ab._identify_wan2_files(self.folder("nhan_vat.png", "video_mau.mp4", "background.jpg"))
        self.assertEqual((image.name, video.name, bg.name), ("nhan_vat.png", "video_mau.mp4", "background.jpg"))

    def test_any_names_other_files_ignored(self):
        image, video, bg = ab._identify_wan2_files(self.folder("co gai.JPG", "mau.MOV", "ghi chu.xlsx"))
        self.assertEqual((image.name, video.name, bg), ("co gai.JPG", "mau.MOV", None))

    def test_wrong_counts_are_not_retryable(self):
        for names in (("a.mp4",), ("a.png", "b.png", "c.mp4"), ("a.png",), ("a.png", "b.mp4", "c.mp4"),
                      ("a.png", "b.mp4", "background.png", "background.jpg")):
            with self.subTest(names=names):
                d = self.tmp / "-".join(names)
                d.mkdir()
                for n in names:
                    (d / n).write_bytes(b"x")
                with self.assertRaises(ab.BridgeFailure) as err:
                    ab._identify_wan2_files(d)
                self.assertFalse(err.exception.retryable)


class Wan2OptionsTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(ab._wan2_options({"engine": "wan2"}), {
            "preset": "natural", "seed": 42, "keep_background": True, "auto_background": True,
            "table_line": None, "sharp_hands": True, "face_lock": True, "person_box": None})

    def test_values_and_table_line_percent(self):
        opts = ab._wan2_options({"preset": "fast", "seed": "7", "keep_background": False,
                                  "auto_background": "false", "table_line": 78, "sharp_hands": 1})
        self.assertEqual((opts["preset"], opts["seed"], opts["keep_background"], opts["auto_background"],
                          opts["sharp_hands"]), ("fast", 7, False, False, True))
        self.assertAlmostEqual(opts["table_line"], 0.78)
        self.assertIsNone(ab._wan2_options({"table_line": 0})["table_line"])

    def test_person_box_percent(self):
        self.assertEqual(ab._wan2_options({"person_box": [27, 20, 72, 96]})["person_box"], [0.27, 0.2, 0.72, 0.96])
        self.assertIsNone(ab._wan2_options({"person_box": None})["person_box"])
        both = ab._wan2_options({"person_box": [27, 20, 72, 96], "table_line": 78})
        self.assertEqual((both["person_box"], both["table_line"]), ([0.27, 0.2, 0.72, 0.96], 0.78))
        with self.assertRaises(ab.BridgeFailure) as err:
            ab._wan2_options({"person_box": [80, 10, 20, 90]})  # x0 > x1
        self.assertFalse(err.exception.retryable)
        self.assertIn("person_box phải là [x0, y0, x1, y1] trong 0–100", str(err.exception))

    def test_bad_values_are_not_retryable(self):
        for params in ({"preset": "Tự nhiên"}, {"seed": "abc"}, {"table_line": 100}, {"table_line": "x"},
                       {"person_box": [10, 10, 12, 90]}, {"person_box": [0, 0, 101, 100]}, {"person_box": "abc"},
                       {"person_box": [1, 2, 3]}):
            with self.subTest(params=params), self.assertRaises(ab.BridgeFailure) as err:
                ab._wan2_options(params)
            self.assertFalse(err.exception.retryable)


class PrepareWan2Tests(_TempDb):
    def test_queues_one_render_job_and_cleans_the_result_folder(self):
        folder = self.folder("nhan_vat.png", "video_mau.mp4")
        with patch.object(ab.gdrive, "drive_enabled", return_value=True), \
                patch.object(ab, "_result_folder_id", return_value="FOLDER"), \
                patch.object(ab.gdrive, "trash_folder_contents", return_value=["old.mp4"]) as trash:
            batch_id, folder_name, _errors = ab._prepare_and_submit_wan2(55, folder, {"engine": "wan2", "table_line": 80})
        trash.assert_called_once_with("FOLDER")
        self.assertEqual(folder_name, "wan2__job55")
        row = db.get_job(int(batch_id.removeprefix("wan2:")))
        self.assertEqual((row["engine"], row["drive_folder"], row["status"]), ("wan2", "wan2__job55", "queued"))
        self.assertTrue(row["ref_image_path"].endswith("nhan_vat.png"))
        self.assertAlmostEqual(row["table_line"], 0.8)

    def test_person_box_reaches_the_render_job(self):
        folder = self.folder("nhan_vat.png", "video_mau.mp4")
        with patch.object(ab.gdrive, "drive_enabled", return_value=True), \
                patch.object(ab, "_result_folder_id", return_value="FOLDER"), \
                patch.object(ab.gdrive, "trash_folder_contents", return_value=[]):
            batch_id, _, _ = ab._prepare_and_submit_wan2(
                56, folder, {"engine": "wan2", "person_box": [27, 20, 72, 96], "table_line": 80})
        row = db.get_job(int(batch_id.removeprefix("wan2:")))
        self.assertEqual(json.loads(row["person_box"]), [0.27, 0.2, 0.72, 0.96])
        self.assertAlmostEqual(row["table_line"], 0.8)

    def test_no_drive_means_another_machine_should_take_it(self):
        with patch.object(ab.gdrive, "drive_enabled", return_value=False), \
                self.assertRaises(ab.BridgeFailure) as err:
            ab._prepare_and_submit_wan2(55, self.folder("a.png", "b.mp4"), {})
        self.assertTrue(err.exception.retryable)
        self.assertEqual(db.list_jobs(), [])


class FinishWan2Tests(_TempDb):
    """_finish_wan2 against a render job row in each final state."""

    def setUp(self):
        super().setUp()
        self.job_id = db.add_wan2_job("wan2_job9", "/i.png", "/v.mp4", drive_folder="wan2__job9")
        with ab._connect() as con:
            con.execute("INSERT INTO akali_batches (akali_job_id, claim_token, batch_id, excel_stem) VALUES (9, 't', ?, ?)",
                        (f"wan2:{self.job_id}", "wan2__job9"))
        self.calls = []
        for name in ("complete", "fail", "cancel"):
            p = patch.object(ab, name, side_effect=lambda *a, _n=name, **k: self.calls.append((_n, a, k)))
            p.start()
            self.addCleanup(p.stop)
        for attr, value in (("heartbeat", lambda *a, **k: None), ("_heartbeat_seconds", lambda: 0.01),
                            ("_abandon_batch", lambda *a, **k: self.calls.append(("abandon", a, {})))):
            p = patch.object(ab, attr, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(ab.time, "sleep")
        p.start()
        self.addCleanup(p.stop)

    def run_finish(self):
        ab._finish_wan2(9, "t", f"wan2:{self.job_id}", "wan2__job9")
        with ab._connect() as con:
            return con.execute("SELECT status FROM akali_batches WHERE akali_job_id = 9").fetchone()["status"]

    def set_row(self, **cols):
        with db._connect() as con:
            con.execute(f"UPDATE jobs SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?", (*cols.values(), self.job_id))

    def test_done_cleans_folder_keeping_only_this_video_then_completes(self):
        self.set_row(status="done", output_path="/r/v.mp4", drive_link="https://drive.google.com/file/d/KEEP123/view")
        with patch.object(ab, "_result_folder_id", return_value="FOLDER"), \
                patch.object(ab.gdrive, "trash_folder_contents", return_value=["stray.mp4"]) as trash:
            status = self.run_finish()
        trash.assert_called_once_with("FOLDER", keep_file_id="KEEP123")
        self.assertEqual(self.calls, [("complete", (9, "t", "https://drive.google.com/drive/folders/FOLDER"), {})])
        self.assertEqual(status, "reported")

    def test_folder_cleanup_failure_keeps_lease_and_retries_later(self):
        self.set_row(status="done", drive_link="https://drive.google.com/file/d/K/view")
        with patch.object(ab, "_result_folder_id", side_effect=RuntimeError("drive down")):
            status = self.run_finish()
        self.assertEqual(self.calls, [])
        self.assertEqual(status, "running")

    def test_rejected_input_fails_without_retry(self):
        self.set_row(status="failed", error="[render_job] REJECTED: Không tìm thấy người trong ảnh")
        status = self.run_finish()
        (name, args, kwargs), = self.calls
        self.assertEqual((name, kwargs["retryable"]), ("fail", False))
        self.assertEqual(status, "abandoned")

    def test_other_render_failure_lets_another_machine_try(self):
        self.set_row(status="failed", error="render rc=1; CUDA error")
        self.run_finish()
        self.assertTrue(self.calls[0][2]["retryable"])

    def test_drive_quota_fails_at_once_without_retry(self):
        self.set_row(status="done", drive_error="<HttpError 403 ... The user's Drive storage quota has been exceeded.>")
        status = self.run_finish()
        (name, args, kwargs), = self.calls
        self.assertEqual((name, kwargs["retryable"]), ("fail", False))
        self.assertIn("hết dung lượng", args[2])
        self.assertEqual(status, "abandoned")

    def test_waits_while_video_is_queued_for_drive_then_completes(self):
        self.set_row(status="done", output_path="/r/v.mp4", drive_pending=1)
        turns = {"n": 0}

        def worker_uploads(_seconds):
            turns["n"] += 1
            if turns["n"] == 3:  # hàng chờ của queue_worker tới lượt video này
                db.drive_upload_succeeded(self.job_id, "https://drive.google.com/file/d/NEW/view", 1)

        with patch.object(ab.time, "sleep", side_effect=worker_uploads), \
                patch.object(ab, "_result_folder_id", return_value="F"), \
                patch.object(ab.gdrive, "trash_folder_contents", return_value=[]):
            status = self.run_finish()
        self.assertEqual(turns["n"], 3)
        self.assertEqual(self.calls[0][0], "complete")
        self.assertEqual(status, "reported")

    def test_failed_upload_round_fails_retryable_and_leaves_drive_queue(self):
        # Worker đã thử 1 + 3 lần và hẹn 5 tiếng sau. akali giao máy khác -> phải rút
        # video khỏi hàng chờ, không thì folder có 2 video và akali trừ point 2 lần.
        self.set_row(status="done", output_path="/r/v.mp4", drive_pending=1,
                     drive_error="timed out", drive_next_at="2999-01-01 00:00:00")
        status = self.run_finish()
        (name, args, kwargs), = self.calls
        self.assertEqual((name, kwargs["retryable"]), ("fail", True))
        self.assertFalse(db.is_drive_pending(self.job_id))
        self.assertEqual(status, "abandoned")

    def test_done_without_drive_queue_fails_instead_of_waiting_forever(self):
        self.set_row(status="done", output_path="/r/v.mp4", drive_pending=0)
        self.run_finish()
        self.assertEqual(self.calls[0][0], "fail")

    def test_cancelled_on_render_machine_reports_cancel(self):
        self.set_row(status="cancelled")
        self.run_finish()
        self.assertEqual([c[0] for c in self.calls], ["cancel", "abandon"])

    def test_canceled_on_akali_abandons_without_reporting(self):
        with patch.object(ab, "heartbeat", return_value="canceled"):
            self.run_finish()
        self.assertEqual([c[0] for c in self.calls], ["abandon"])

    def test_lease_lost_stops_render_so_folder_keeps_one_video(self):
        # akali giao job cho máy khác: render của máy này phải dừng, không thì folder
        # wan2__job9 có 2 video (§4.4).
        self.set_row(status="rendering", drive_folder="wan2__job9")
        with patch.object(ab, "heartbeat", return_value="lease_lost"):
            status = self.run_finish()
        self.assertEqual(status, "abandoned")
        self.assertTrue(db.is_cancel_requested(self.job_id))
        self.assertEqual(self.calls, [])  # không /complete, không /fail

    def test_lease_lost_after_render_pulls_video_from_drive_queue(self):
        self.set_row(status="done", output_path="/r/v.mp4", drive_folder="wan2__job9", drive_pending=1)
        with patch.object(ab, "heartbeat", return_value="lease_lost"):
            self.run_finish()
        self.assertFalse(db.is_drive_pending(self.job_id))

    def test_progress_follows_the_render_job(self):
        self.set_row(status="rendering", progress=0.5)
        self.assertEqual(ab._wan2_progress(db.get_job(self.job_id)), 50)
        self.set_row(status="done")
        self.assertEqual(ab._wan2_progress(db.get_job(self.job_id)), ab._WAN2_UPLOADING_PROGRESS)


class DriveHelpersTests(unittest.TestCase):
    def test_file_id_from_link(self):
        g = ab.gdrive
        self.assertEqual(g.file_id_from_link("https://drive.google.com/file/d/1AbC_-9/view?usp=drivesdk"), "1AbC_-9")
        self.assertEqual(g.file_id_from_link("https://drive.google.com/open?id=XYZ"), "XYZ")
        self.assertIsNone(g.file_id_from_link(None))

    def test_trash_keeps_the_given_file(self):
        g = ab.gdrive
        files = [{"id": "A", "name": "a.mp4"}, {"id": "KEEP", "name": "k.mp4"}]
        with patch.object(g, "get_service") as svc, patch.object(g, "list_files", return_value=files):
            self.assertEqual(g.trash_folder_contents("F", keep_file_id="KEEP"), ["a.mp4"])
        svc.return_value.files.return_value.update.assert_called_once_with(
            fileId="A", body={"trashed": True}, supportsAllDrives=True)


if __name__ == "__main__":
    unittest.main()
