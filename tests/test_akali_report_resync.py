"""`report` trong /complete và đồng bộ lại Drive — docs/doi-chieu-drive.md mục 4-5."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import akali_bridge as ab
from core import database as db
from tts import db as tts_db


class _DbCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        for mod in (db, tts_db):
            p = patch.object(mod, "DB_PATH", self.tmp / "jobs.db")
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        tts_db.init_db()
        ab._init_batches_table()

    def add_row(self, excel_row, tts_status="done", render=None, file=True, folder="FAQ__job80"):
        """1 dòng tts_jobs của batch-80; render = dict cột bảng jobs (None = chưa có render job)."""
        render_id = None
        if render is not None:
            video = self.tmp / f"r{excel_row}.mp4"
            if file:
                video.write_bytes(b"x")
            render_id = db.add_job(f"r{excel_row}", video, video, "256", drive_folder=folder)
            cols = {"output_path": str(video), **render}
            with db._connect() as con:
                con.execute(f"UPDATE jobs SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?",
                            (*cols.values(), render_id))
        tid = tts_db.enqueue("batch-80", excel_row, "câu trả lời", "autovoice", "v", "sp", "/v.mp4",
                             "tra_loi", "gia")
        with tts_db._connect() as con:
            con.execute("UPDATE tts_jobs SET status=?, render_job_id=?, last_error=? WHERE id=?",
                        (tts_status, render_id, "Vbee 429" if tts_status.startswith("failed") else None, tid))
        return render_id


class ReportTests(_DbCase):
    def test_report_lists_each_failed_row_with_its_stage(self):
        ab._save_batch(80, "tok", "batch-80", "FAQ__job80",
                       [{"row": 4, "error": "question_type không hợp lệ: 'giaa'"}])
        self.add_row(2, render={"status": "done", "drive_link": "L"})
        self.add_row(3, render={"status": "done", "drive_link": "L"})
        self.add_row(5, tts_status="failed_permanent")
        self.add_row(6, render={"status": "failed", "error": "render rc=1"})
        self.add_row(7, render={"status": "done", "drive_error": "HttpError 403 storageQuotaExceeded"})

        report = ab._build_report(80, "batch-80")

        self.assertEqual((report["total"], report["done"]), (6, 2))
        self.assertEqual([(f["row"], f["stage"]) for f in report["failed"]],
                         [(4, "excel"), (5, "tts"), (6, "render"), (7, "upload")])
        self.assertEqual(report["failed"][1]["error"], "Vbee 429")
        self.assertIn("storageQuotaExceeded", report["failed"][3]["error"])

    def test_blank_answer_rows_are_not_reported_as_failures(self):
        # akali đếm dòng trống câu trả lời thành expected_skipped, không phải lỗi.
        errors = ab._report_excel_errors([{"row": 3, "error": "subText rỗng"},
                                          {"row": 4, "error": "Video không tồn tại: None"}])
        self.assertEqual(errors, [{"row": 4, "error": "Video không tồn tại: None"}])

    def test_report_is_capped_and_errors_truncated(self):
        ab._save_batch(80, "tok", "batch-80", "FAQ__job80",
                       [{"row": i, "error": "x" * 500} for i in range(2, 150)])
        report = ab._build_report(80, "batch-80")
        self.assertEqual(report["total"], 148)
        self.assertEqual(len(report["failed"]), 100)
        self.assertEqual(len(report["failed"][0]["error"]), 300)

    def test_complete_sends_report_only_when_given(self):
        with patch.object(ab, "_post") as post:
            ab.complete(80, "tok", "u")
            ab.complete(80, "tok", "u", {"total": 1, "done": 1, "failed": []})
        self.assertNotIn("report", post.call_args_list[0].args[1])
        self.assertEqual(post.call_args_list[1].args[1]["report"]["total"], 1)


class ResyncTests(_DbCase):
    def setUp(self):
        super().setUp()
        ab._save_batch(80, "tok", "batch-80", "FAQ__job80")
        ab._mark_batch(80, "reported")
        self.reports = []
        p = patch.object(ab, "report_resync",
                         side_effect=lambda job_id, status, uploaded=None, error=None:
                         self.reports.append((status, uploaded, error)) and None)
        p.start()
        self.addCleanup(p.stop)

    def test_requeues_only_videos_missing_from_drive_and_reports_done(self):
        on_drive = self.add_row(2, render={"status": "done", "drive_link": "OLD"})
        missing = self.add_row(3, render={"status": "done", "drive_error": "timed out",
                                          "drive_pending": 1, "drive_next_at": "2999-01-01 00:00:00"})

        def worker_uploads(_s):  # hàng chờ của queue_worker đẩy video vừa được đưa lên đầu
            row = db.next_drive_upload()
            self.assertEqual(row["id"], missing)
            db.drive_upload_succeeded(missing, "NEW", 1)

        with patch.object(ab.time, "sleep", side_effect=worker_uploads):
            ab._resync_one({"id": 80})

        self.assertEqual([r[0] for r in self.reports], ["uploading", "done"])
        self.assertEqual(self.reports[-1][1], 1)
        self.assertEqual(db.get_job(on_drive)["drive_link"], "OLD")  # không đẩy lại -> không trùng

    def test_file_gone_reports_unavailable(self):
        self.add_row(2, render={"status": "done"}, file=False)
        ab._resync_one({"id": 80})
        self.assertEqual(self.reports[0][0], "unavailable")

    def test_unknown_batch_reports_unavailable(self):
        ab._resync_one({"id": 999})
        self.assertEqual(self.reports[0][0], "unavailable")

    def test_nothing_missing_reports_done_with_zero(self):
        self.add_row(2, render={"status": "done", "drive_link": "L"})
        self.add_row(3, tts_status="failed_permanent")  # render hỏng: không có gì để đẩy
        ab._resync_one({"id": 80})
        self.assertEqual(self.reports, [("done", 0, None)])

    def test_upload_round_failed_reports_failed(self):
        rid = self.add_row(2, render={"status": "done"})

        def round_fails(_s):
            db.drive_upload_round_failed(rid, "drive down", 4, 5 * 3600)

        with patch.object(ab.time, "sleep", side_effect=round_fails):
            ab._resync_one({"id": 80})
        self.assertEqual(self.reports[-1], ("failed", 0, "drive down"))

    def test_job_running_again_on_this_machine_is_left_alone(self):
        self.add_row(2, render={"status": "done"})
        ab._mark_batch(80, "running")
        ab._resync_one({"id": 80})
        self.assertEqual(self.reports, [])

    def test_resync_loop_runs_on_its_own_and_survives_errors(self):
        calls = []

        def fake_resync():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("akali down")
            ab._RUNNING = False

        self.addCleanup(setattr, ab, "_RUNNING", True)
        with patch.object(ab, "_resync", side_effect=fake_resync), \
                patch.object(ab, "_resync_seconds", return_value=0):
            ab._resync_loop()
        self.assertEqual(len(calls), 2)

    def test_main_loop_no_longer_waits_for_idle_to_resync(self):
        import inspect

        src = inspect.getsource(ab.main)
        self.assertIn("_resync_loop", src)
        self.assertNotIn("_resync()", src)

    def test_old_akali_without_resync_endpoint_is_ignored(self):
        with patch.object(ab.requests, "get", return_value=Mock(status_code=404)):
            self.assertEqual(ab.list_resync_jobs(), [])


class TtsRequeueTests(_DbCase):
    """Voice lỗi trong lúc batch akali còn chạy -> đẩy lại, không để lọt dòng."""

    def age(self, seconds, **cols):
        sets = ", ".join([f"updated_at=datetime('now','localtime','-{seconds} seconds')"]
                         + [f"{k}=?" for k in cols])
        with tts_db._connect() as con:
            con.execute(f"UPDATE tts_jobs SET {sets}", tuple(cols.values()))

    def tts(self):
        with tts_db._connect() as con:
            r = con.execute("SELECT status, attempt_count, bridge_requeues FROM tts_jobs").fetchone()
        return dict(r)

    def test_failed_voice_is_requeued_and_keeps_the_batch_open(self):
        self.add_row(2, render={"status": "done", "drive_link": "L"})
        self.add_row(3, tts_status="failed_permanent")
        with tts_db._connect() as con:
            con.execute("UPDATE tts_jobs SET attempt_count=5 WHERE excel_row=3")
        self.age(120)

        self.assertEqual(ab._batch_snapshot("batch-80")[:2], (2, 1))
        self.assertEqual(ab._requeue_failed_tts(80, "batch-80"), 1)
        with tts_db._connect() as con:
            r = dict(con.execute("SELECT status, attempt_count, bridge_requeues FROM tts_jobs "
                                 "WHERE excel_row=3").fetchone())
        self.assertEqual(r, {"status": "pending", "attempt_count": 0, "bridge_requeues": 1})
        self.assertEqual(ab._batch_snapshot("batch-80")[:2], (2, 1))

    def test_fresh_failure_waits_before_requeue(self):
        self.add_row(3, tts_status="failed_retryable")
        self.assertEqual(ab._requeue_failed_tts(80, "batch-80"), 0)
        self.assertEqual(self.tts()["status"], "failed_retryable")

    def test_after_all_rounds_the_row_is_reported_failed(self):
        self.add_row(3, tts_status="failed_retryable")
        self.age(120, bridge_requeues=ab._TTS_REQUEUE_ROUNDS)

        self.assertEqual(ab._requeue_failed_tts(80, "batch-80"), 0)
        self.assertEqual(ab._batch_snapshot("batch-80")[:2], (1, 1))
        self.assertEqual(ab._build_report(80, "batch-80")["failed"][0]["stage"], "tts")

    def test_other_batches_are_left_alone(self):
        self.add_row(3, tts_status="failed_retryable")
        self.age(120)
        self.assertEqual(tts_db.requeue_failed_in_batch("batch-khac", 3, 60), 0)

    def test_wait_loop_requeues_but_not_after_cancel(self):
        ab._save_batch(80, "tok", "batch-80", "FAQ__job80")
        with patch.object(ab, "_requeue_failed_tts") as rq, \
                patch.object(ab, "_batch_snapshot", return_value=(1, 1, 1, 0, 0)), \
                patch.object(ab, "heartbeat", return_value=None), \
                patch.object(ab, "_early_output_url", return_value=None):
            self.assertEqual(ab._wait_for_batch(80, "tok", "batch-80", "FAQ__job80")[0], "done")
            rq.assert_called_once_with(80, "batch-80")

            rq.reset_mock()
            ab.request_batch_cancel(80)
            self.assertEqual(ab._wait_for_batch(80, "tok", "batch-80", "FAQ__job80")[0],
                             "cancel_requested")
            rq.assert_not_called()


if __name__ == "__main__":
    unittest.main()
