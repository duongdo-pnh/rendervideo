"""`report` trong /complete và đồng bộ lại Drive — docs/doi-chieu-drive.md mục 4-5."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import akali_bridge as ab
import database as db
import tts_db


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

    def test_old_akali_without_resync_endpoint_is_ignored(self):
        with patch.object(ab.requests, "get", return_value=Mock(status_code=404)):
            self.assertEqual(ab.list_resync_jobs(), [])


if __name__ == "__main__":
    unittest.main()
