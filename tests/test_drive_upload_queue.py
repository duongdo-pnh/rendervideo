"""Hàng chờ đẩy Drive của queue_worker: lần lượt theo thứ tự render xong, hỏng thì
thử lại 3 lần, vẫn hỏng thì hẹn 5 tiếng sau."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from core import database as db
import queue_worker as qw


class DriveUploadQueueTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        p = patch.object(db, "DB_PATH", self.tmp / "jobs.db")
        p.start()
        self.addCleanup(p.stop)
        db.init_db()
        self.gdrive = Mock()
        self.gdrive.drive_enabled.return_value = True
        p = patch.object(qw, "gdrive", self.gdrive)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(qw, "_sleep_while", lambda is_running, _s: is_running())  # bỏ chờ giữa các lần thử lại
        p.start()
        self.addCleanup(p.stop)

    def make_done(self, name, finished_at, folder="batch__job1"):
        video = self.tmp / f"{name}.mp4"
        video.write_bytes(b"x")
        job_id = db.add_job(name, video, video, "256", drive_folder=folder)
        db.mark_done(job_id, video, drive_subfolder=folder)
        with db._connect() as con:
            con.execute("UPDATE jobs SET finished_at=? WHERE id=?", (finished_at, job_id))
        return job_id

    def run_queue(self):
        """Chạy vòng hàng chờ tới khi không còn video nào tới lượt."""
        while (job := db.next_drive_upload()) is not None:
            qw._upload_one(job, lambda: True)

    def test_uploads_one_by_one_in_finish_order(self):
        late = self.make_done("late", "2026-11-18 10:05:00")
        early = self.make_done("early", "2026-11-18 10:00:00")
        order = []
        self.gdrive.upload_file.side_effect = lambda path, **k: order.append(Path(path).stem) or {
            "webViewLink": f"https://d/{Path(path).stem}"}

        self.run_queue()

        self.assertEqual(order, ["early", "late"])
        self.assertEqual(db.get_job(early)["drive_link"], "https://d/early")
        self.assertFalse(db.get_job(late)["drive_pending"])

    def test_succeeds_on_third_retry(self):
        job_id = self.make_done("a", "2026-11-18 10:00:00")
        self.gdrive.upload_file.side_effect = [RuntimeError("x")] * 3 + [{"webViewLink": "L"}]

        self.run_queue()

        row = db.get_job(job_id)
        self.assertEqual((row["drive_link"], row["drive_error"], row["drive_attempts"]), ("L", None, 4))

    def test_round_of_four_failures_waits_five_hours_without_blocking_others(self):
        bad = self.make_done("bad", "2026-11-18 10:00:00")
        good = self.make_done("good", "2026-11-18 10:01:00")
        self.gdrive.upload_file.side_effect = lambda path, **k: (
            (_ for _ in ()).throw(RuntimeError("drive down")) if Path(path).stem == "bad"
            else {"webViewLink": "G"})

        self.run_queue()

        self.assertEqual(self.gdrive.upload_file.call_count, 1 + len(qw.DRIVE_RETRY_DELAYS) + 1)
        row = db.get_job(bad)
        self.assertTrue(row["drive_pending"])
        self.assertEqual(row["drive_attempts"], 4)
        self.assertIn("drive down", row["drive_error"])
        with db._connect() as con:
            hours = con.execute(
                "SELECT (julianday(drive_next_at) - julianday('now','localtime')) * 24 FROM jobs WHERE id=?",
                (bad,)).fetchone()[0]
        self.assertAlmostEqual(hours, 5, delta=0.05)
        self.assertEqual(db.get_job(good)["drive_link"], "G")

        # Tới giờ hẹn -> vào lại hàng chờ và lên được.
        with db._connect() as con:
            con.execute("UPDATE jobs SET drive_next_at=datetime('now','localtime','-1 seconds') WHERE id=?", (bad,))
        self.gdrive.upload_file.side_effect = None
        self.gdrive.upload_file.return_value = {"webViewLink": "B"}
        self.run_queue()
        row = db.get_job(bad)
        self.assertEqual((row["drive_link"], row["drive_error"], row["drive_pending"]), ("B", None, 0))

    def test_missing_file_gives_up(self):
        job_id = self.make_done("gone", "2026-11-18 10:00:00")
        Path(db.get_job(job_id)["output_path"]).unlink()

        self.run_queue()

        self.gdrive.upload_file.assert_not_called()
        self.assertFalse(db.get_job(job_id)["drive_pending"])

    def test_cancelled_batch_is_not_uploaded(self):
        job_id = self.make_done("a", "2026-11-18 10:00:00", folder="huy__job9")
        self.assertEqual(db.cancel_drive_upload(drive_folder="huy__job9"), 1)

        self.run_queue()

        self.gdrive.upload_file.assert_not_called()
        self.assertFalse(db.get_job(job_id)["drive_pending"])

    def test_cancel_during_retry_wait_stops_the_round(self):
        job_id = self.make_done("a", "2026-11-18 10:00:00")

        def fail_then_cancel(path, **k):
            db.cancel_drive_upload(job_id=job_id)
            raise RuntimeError("x")

        self.gdrive.upload_file.side_effect = fail_then_cancel
        qw._upload_one(db.next_drive_upload(), lambda: True)

        self.assertEqual(self.gdrive.upload_file.call_count, 1)
        self.assertFalse(db.get_job(job_id)["drive_pending"])

    def test_manual_job_gets_render_date_folder_and_drive_off_skips_queue(self):
        self.assertRegex(qw._drive_subfolder({"drive_folder": None}), r"^\d{2}-\d{2}-\d{4}$")
        self.assertEqual(qw._drive_subfolder({"drive_folder": "x__job1"}), "x__job1")
        self.gdrive.drive_enabled.return_value = False
        self.assertIsNone(qw._drive_subfolder({"drive_folder": "x"}))


if __name__ == "__main__":
    unittest.main()
