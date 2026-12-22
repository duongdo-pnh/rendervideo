import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

import akali_bridge as ab
from core import database as db
from tts import excel_import as xi
from tts import db as tts_db


class RowFinishedTests(unittest.TestCase):
    def test_tts_terminal_failures_are_finished(self):
        self.assertTrue(ab._row_finished("failed_permanent", None, None))
        self.assertTrue(ab._row_finished("failed_retryable", None, None))

    def test_tts_failure_with_requeue_rounds_left_is_not_finished(self):
        self.assertFalse(ab._row_finished("failed_permanent", None, None, tts_rounds_left=1))

    def test_render_failed_is_finished(self):
        self.assertTrue(ab._row_finished("done", "failed", None))

    def test_render_done_without_drive_result_still_waiting(self):
        # mark_done() chạy trước _start_drive_upload() (thread nền) — render_status
        # có thể là 'done' trong khi drive_link/drive_error vẫn còn None một lúc.
        self.assertFalse(ab._row_finished("done", "done",
                                          {"drive_link": None, "drive_error": None, "drive_pending": 1}))

    def test_render_done_with_drive_link_or_error_is_finished(self):
        self.assertTrue(ab._row_finished("done", "done", {"drive_link": "x", "drive_error": None}))
        # drive_error = cả đợt đẩy hỏng, worker hẹn 5 tiếng sau — không giữ lease chờ.
        self.assertTrue(ab._row_finished("done", "done",
                                         {"drive_link": None, "drive_error": "boom", "drive_pending": 1}))

    def test_render_done_not_queued_for_drive_is_finished(self):
        # Máy không bật Drive lúc job xong -> video không bao giờ lên, đừng đợi mãi.
        self.assertTrue(ab._row_finished("done", "done",
                                         {"drive_link": None, "drive_error": None, "drive_pending": 0}))

    def test_still_in_progress_is_not_finished(self):
        self.assertFalse(ab._row_finished("pending", None, None))
        self.assertFalse(ab._row_finished("submitting", None, None))

    def test_cancelled_render_is_finished(self):
        # Thiếu nhánh này thì một dòng bị huỷ giữ finished < total vĩnh viễn và
        # bridge treo trên batch đó cho tới khi mất lease.
        self.assertTrue(ab._row_finished("done", "cancelled", None))


class ConflictReasonTests(unittest.TestCase):
    @staticmethod
    def _error(status, body=None, bad_json=False):
        response = Mock()
        response.status_code = status
        response.json = Mock(side_effect=ValueError) if bad_json else Mock(return_value=body)
        return Mock(response=response)

    def test_reads_reason_from_409_body(self):
        err = self._error(409, {"error": "job da bi huy", "reason": "canceled"})
        self.assertEqual(ab._conflict_reason(err), "canceled")
        self.assertEqual(ab._conflict_reason(self._error(409, {"reason": "lease_lost"})), "lease_lost")

    def test_non_409_returns_none(self):
        self.assertIsNone(ab._conflict_reason(self._error(500, {"reason": "canceled"})))

    def test_409_without_usable_body_is_unknown(self):
        self.assertEqual(ab._conflict_reason(self._error(409, bad_json=True)), "unknown")
        self.assertEqual(ab._conflict_reason(self._error(409, {})), "unknown")


class DeleteUnstartedInBatchTests(unittest.TestCase):
    def test_removes_only_rows_that_would_still_generate_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(tts_db, "DB_PATH", Path(tmp) / "jobs.db"):
                tts_db.init_db()
                ids = {}
                for status in ("pending", "submitting", "retry_wait", "done", "failed_permanent"):
                    ids[status] = tts_db.enqueue(
                        "batch-x", 2, "text", "autovoice", "voice", "sp", "/v.mp4",
                        "gioi_thieu", "", render_config=None,
                    )
                    with tts_db._connect() as con:
                        con.execute("UPDATE tts_jobs SET status=? WHERE id=?", (status, ids[status]))
                other = tts_db.enqueue("batch-khac", 2, "t", "autovoice", "v", "sp", "/v.mp4",
                                       "gioi_thieu", "", render_config=None)

                removed = tts_db.delete_unstarted_in_batch("batch-x")

                self.assertEqual(removed, 3)
                with tts_db._connect() as con:
                    left = {r["id"] for r in con.execute("SELECT id FROM tts_jobs")}
                self.assertEqual(left, {ids["done"], ids["failed_permanent"], other})


class RequestCancelByDriveFolderTests(unittest.TestCase):
    def test_queued_cancelled_outright_rendering_flagged_done_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(db, "DB_PATH", Path(tmp) / "jobs.db"):
                db.init_db()

                def make(name, folder, status):
                    job_id = db.add_job(name, "/v.mp4", "/a.wav", "512", drive_folder=folder)
                    with db._connect() as con:
                        con.execute("UPDATE jobs SET status=? WHERE id=?", (status, job_id))
                    return job_id

                queued = make("q", "FAQ__job9", "queued")
                rendering = make("r", "FAQ__job9", "rendering")
                finished = make("d", "FAQ__job9", "done")
                other = make("o", "FAQ__job10", "queued")

                touched = db.request_cancel_by_drive_folder("FAQ__job9")

                self.assertEqual(set(touched), {queued, rendering})
                self.assertEqual(db.get_job(queued)["status"], "cancelled")
                self.assertEqual(db.get_job(rendering)["status"], "rendering")
                self.assertEqual(db.get_job(rendering)["cancel_requested"], 1)
                self.assertEqual(db.get_job(finished)["status"], "done")
                self.assertEqual(db.get_job(other)["status"], "queued")

    def test_no_matching_batch_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(db, "DB_PATH", Path(tmp) / "jobs.db"):
                db.init_db()
                self.assertEqual(db.request_cancel_by_drive_folder("khong-co"), [])


class BatchCancelFlagTests(unittest.TestCase):
    """Cờ huỷ cấp batch — tín hiệu để bridge biết 'huỷ cả batch' thay vì phải đoán
    từ trạng thái từng dòng."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = patch.object(db, "DB_PATH", Path(self._tmp.name) / "jobs.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        ab._init_batches_table()

    def test_flag_is_off_until_requested_then_only_for_that_batch(self):
        ab._save_batch(80, "tok-80", "batch-80", "FAQ__job80")
        ab._save_batch(81, "tok-81", "batch-81", "FAQ__job81")
        self.assertFalse(ab._batch_cancel_requested(80))

        marked = ab.request_batch_cancel(80)

        self.assertEqual(marked, [(80, "FAQ__job80")])
        self.assertTrue(ab._batch_cancel_requested(80))
        self.assertFalse(ab._batch_cancel_requested(81))

    def test_request_all_covers_every_running_batch_but_not_finished_ones(self):
        ab._save_batch(80, "tok-80", "batch-80", "FAQ__job80")
        ab._save_batch(81, "tok-81", "batch-81", "FAQ__job81")
        ab._mark_batch(81, "reported")

        marked = ab.request_batch_cancel()

        self.assertEqual([job_id for job_id, _ in marked], [80])
        self.assertFalse(ab._batch_cancel_requested(81))

    def test_requeued_job_starts_with_a_clean_flag(self):
        # akali giao lại cùng akali_job_id sau khi lượt trước bị huỷ. Không xoá cờ
        # thì lượt mới bị huỷ oan ngay vòng lặp đầu.
        ab._save_batch(80, "tok-cu", "batch-cu", "FAQ__job80")
        ab.request_batch_cancel(80)
        ab._mark_batch(80, "abandoned")

        ab._save_batch(80, "tok-moi", "batch-moi", "FAQ__job80")

        self.assertFalse(ab._batch_cancel_requested(80))
        self.assertEqual(ab._get_batch(80)["batch_id"], "batch-moi")

    def test_migration_adds_column_to_an_older_table(self):
        # DB cũ tạo trước khi có cột -> _init_batches_table() phải ALTER thêm vào,
        # không được bỏ qua im lặng rồi vỡ lúc đọc cờ.
        with ab._connect() as con:
            con.execute("DROP TABLE akali_batches")
            con.execute("""CREATE TABLE akali_batches (
                akali_job_id INTEGER PRIMARY KEY, claim_token TEXT NOT NULL,
                batch_id TEXT NOT NULL, excel_stem TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))""")

        ab._init_batches_table()

        ab._save_batch(80, "tok", "batch-80", "FAQ__job80")
        self.assertFalse(ab._batch_cancel_requested(80))
        ab.request_batch_cancel(80)
        self.assertTrue(ab._batch_cancel_requested(80))
        ab._set_batch_output_url(80, "https://d/folders/F")
        self.assertEqual(ab._batch_output_url(80), "https://d/folders/F")


def _http_409(reason):
    import requests

    resp = Mock(status_code=409)
    resp.json.return_value = {"error": "x", "reason": reason}
    return requests.HTTPError(response=resp)


class ConflictOnReportTests(unittest.TestCase):
    """409 ở /complete, /fail, /cancel (docs/RENDER_SERVER_INTEGRATION.md mục 3.2-3.5)
    phải được xử ngay theo reason, không để batch kẹt 'running' rồi raise."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = patch.object(db, "DB_PATH", Path(self._tmp.name) / "jobs.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        ab._init_batches_table()
        ab._save_batch(80, "tok", "batch-80", "FAQ__job80")

    def test_endpoints_return_reason_on_409_and_raise_on_other_errors(self):
        import requests

        with patch.object(ab, "_post", side_effect=_http_409("canceled")):
            self.assertEqual(ab.complete(80, "tok", "u"), "canceled")
            self.assertEqual(ab.fail(80, "tok", "e", True), "canceled")
            self.assertEqual(ab.cancel(80, "tok", "r"), "canceled")
        boom = requests.HTTPError(response=Mock(status_code=500))
        with patch.object(ab, "_post", side_effect=boom), self.assertRaises(requests.HTTPError):
            ab.complete(80, "tok", "u")

    def test_complete_409_canceled_runs_full_abandon(self):
        with patch.object(ab, "complete", return_value="canceled"), \
                patch.object(ab, "_abandon_batch") as abandon:
            ab._report_complete(80, "tok", "batch-80", "FAQ__job80", "u")
        abandon.assert_called_once()
        self.assertEqual(abandon.call_args.args[:3], (80, "batch-80", "FAQ__job80"))

    def test_complete_409_lease_lost_only_marks_abandoned(self):
        with patch.object(ab, "complete", return_value="lease_lost"), \
                patch.object(ab, "_abandon_batch") as abandon:
            ab._report_complete(80, "tok", "batch-80", "FAQ__job80", "u")
        abandon.assert_not_called()
        self.assertEqual(ab._get_batch(80)["status"], "abandoned")

    def test_complete_ok_marks_reported(self):
        with patch.object(ab, "complete", return_value=None):
            ab._report_complete(80, "tok", "batch-80", "FAQ__job80", "u")
        self.assertEqual(ab._get_batch(80)["status"], "reported")


class ReclaimAndBusyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = patch.object(db, "DB_PATH", Path(self._tmp.name) / "jobs.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        ab._init_batches_table()

    def test_reclaimed_running_batch_stores_new_claim_token(self):
        # Lease cũ hết hạn, akali giao lại cùng job cho máy này với token mới. Không
        # lưu token mới thì restart xong heartbeat bằng token cũ -> 409 oan.
        ab._save_batch(80, "tok-cu", "batch-80", "FAQ__job80")
        with patch.object(ab, "_finish_batch") as finish:
            ab._handle_job({"id": 80, "claim_token": "tok-moi", "params": {}})
        self.assertEqual(ab._get_batch(80)["claim_token"], "tok-moi")
        self.assertEqual(finish.call_args.args[1], "tok-moi")

    def test_has_running_batches_ignores_finished_ones(self):
        self.assertFalse(ab._has_running_batches())
        ab._save_batch(80, "tok", "batch-80", "FAQ__job80")
        self.assertTrue(ab._has_running_batches())
        ab._mark_batch(80, "reported")
        self.assertFalse(ab._has_running_batches())


class HeartbeatPayloadTests(unittest.TestCase):
    def test_output_url_only_sent_when_present(self):
        with patch.object(ab, "_post") as post:
            ab.heartbeat(80, "tok", 40)
            ab.heartbeat(80, "tok", 40, "")
            ab.heartbeat(80, "tok", 140, "https://drive.google.com/drive/folders/F")
        payloads = [c.args[1] for c in post.call_args_list]
        self.assertNotIn("output_url", payloads[0])
        self.assertNotIn("output_url", payloads[1])
        self.assertEqual(payloads[2], {"claim_token": "tok", "progress": 100,
                                       "output_url": "https://drive.google.com/drive/folders/F"})


class EarlyOutputUrlTests(unittest.TestCase):
    """Link thư mục Drive gửi sớm qua heartbeat (docs/early-output-url.md)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = patch.object(db, "DB_PATH", Path(self._tmp.name) / "jobs.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        ab._init_batches_table()
        ab._save_batch(80, "tok", "batch-80", "FAQ__job80")

    def test_nothing_uploaded_yet_sends_no_link_and_skips_drive(self):
        with patch.object(ab, "_batch_folder_url") as build:
            self.assertIsNone(ab._early_output_url(80, "FAQ__job80", uploaded=0))
        build.assert_not_called()

    def test_first_upload_builds_link_once_then_reuses_stored_one(self):
        with patch.object(ab, "_batch_folder_url", return_value="https://d/folders/F") as build:
            self.assertEqual(ab._early_output_url(80, "FAQ__job80", uploaded=1), "https://d/folders/F")
            self.assertEqual(ab._early_output_url(80, "FAQ__job80", uploaded=2), "https://d/folders/F")
        build.assert_called_once_with("FAQ__job80")
        self.assertEqual(ab._get_batch(80)["output_url"], "https://d/folders/F")

    def test_drive_error_does_not_raise_and_retries_next_tick(self):
        with patch.object(ab, "_batch_folder_url", side_effect=RuntimeError("drive down")):
            self.assertIsNone(ab._early_output_url(80, "FAQ__job80", uploaded=1))
        with patch.object(ab, "_batch_folder_url", return_value="https://d/folders/F"):
            self.assertEqual(ab._early_output_url(80, "FAQ__job80", uploaded=1), "https://d/folders/F")

    def test_requeued_job_starts_without_a_link(self):
        ab._set_batch_output_url(80, "https://d/folders/F")
        ab._mark_batch(80, "abandoned")
        ab._save_batch(80, "tok-moi", "batch-moi", "FAQ__job80")
        self.assertIsNone(ab._batch_output_url(80))

    def test_wait_for_batch_sends_link_once_a_row_is_on_drive(self):
        snapshots = iter([(3, 0, 0, 0, 0), (3, 1, 1, 0, 1), (3, 3, 3, 0, 3)])
        sent = []

        def fake_heartbeat(job_id, token, progress, output_url=None):
            sent.append(output_url)

        with patch.object(ab, "_batch_snapshot", side_effect=lambda _b: next(snapshots)), \
                patch.object(ab, "_requeue_failed_tts"), \
                patch.object(ab, "heartbeat", side_effect=fake_heartbeat), \
                patch.object(ab, "_heartbeat_seconds", return_value=0), \
                patch.object(ab, "_batch_folder_url", return_value="https://d/folders/F"), \
                patch.object(ab.time, "sleep"):
            outcome, succeeded, _ = ab._wait_for_batch(80, "tok", "batch-80", "FAQ__job80")

        self.assertEqual((outcome, succeeded), ("done", 3))
        self.assertEqual(sent, [None, "https://d/folders/F", "https://d/folders/F"])


class IdentifyFilesTests(unittest.TestCase):
    def test_empty_folder_raises_not_retryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ab.BridgeFailure) as ctx:
                ab._identify_files(Path(tmp))
            self.assertFalse(ctx.exception.retryable)

    def test_exactly_one_xlsx_and_one_video_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "a.xlsx").write_bytes(b"x")
            (folder / "video.mp4").write_bytes(b"x")
            xlsx, video = ab._identify_files(folder)
            self.assertEqual(xlsx.name, "a.xlsx")
            self.assertEqual(video.name, "video.mp4")

    def test_two_excel_files_raises_not_retryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "a.xlsx").write_bytes(b"x")
            (folder / "b.xlsx").write_bytes(b"x")
            (folder / "video.mp4").write_bytes(b"x")
            with self.assertRaises(ab.BridgeFailure) as ctx:
                ab._identify_files(folder)
            self.assertFalse(ctx.exception.retryable)


class FillVoicePlaceholdersTests(unittest.TestCase):
    def test_blank_cells_get_a_non_empty_placeholder_without_touching_filled_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = Path(tmp) / "batch.xlsx"
            pd.DataFrame([
                {"product_name": "sp1", "subText": "hi", "video_type": "gioi_thieu",
                 "tts_provider": "", "tts_voice": None, "video_path": ""},
                {"product_name": "sp1", "subText": "hi2", "video_type": "gioi_thieu",
                 "tts_provider": "vbee", "tts_voice": "some_voice", "video_path": ""},
            ]).to_excel(xlsx_path, index=False)

            ab._fill_voice_placeholders(xlsx_path)

            reloaded = pd.read_excel(xlsx_path)
            self.assertTrue(str(reloaded.loc[0, "tts_provider"]).strip())
            self.assertTrue(str(reloaded.loc[0, "tts_voice"]).strip())
            self.assertEqual(reloaded.loc[1, "tts_provider"], "vbee")
            self.assertEqual(reloaded.loc[1, "tts_voice"], "some_voice")


class PrepareAndSubmitIntegrationTests(unittest.TestCase):
    """process_excel() thật (không mock) với default_videos + placeholder — đây là
    đúng cặp bước 6-8 của doc_api/APi_RENDER_QUEUE.md mục 5, chỉ dừng lại trước
    submit_jobs() (không đụng DB thật)."""

    def test_process_excel_accepts_blank_voice_columns_after_fill(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            video_path = folder / "avatar_sp1.mp4"
            video_path.write_bytes(b"fake video bytes")

            xlsx_path = folder / "batch_from_akali.xlsx"
            pd.DataFrame([
                {"product_name": "sp1", "subText": "Xin chao", "video_type": "gioi_thieu",
                 "tts_provider": "", "tts_voice": None, "video_path": ""},
            ]).to_excel(xlsx_path, index=False)

            ab._fill_voice_placeholders(xlsx_path)
            ready_rows, errors = xi.process_excel(
                str(xlsx_path),
                default_videos=[{"name": video_path.stem, "path": str(video_path)}],
            )

            self.assertEqual(errors, [])
            self.assertEqual(len(ready_rows), 1)
            self.assertEqual(ready_rows[0]["video_path"], str(video_path))

            params = {"tts_provider": "autovoice", "voice_id": "pv-real-voice-123"}
            for r in ready_rows:
                r["tts_provider"] = params["tts_provider"]
                r["tts_voice"] = params["voice_id"]
            self.assertEqual(ready_rows[0]["tts_provider"], "autovoice")
            self.assertEqual(ready_rows[0]["tts_voice"], "pv-real-voice-123")


if __name__ == "__main__":
    unittest.main()
