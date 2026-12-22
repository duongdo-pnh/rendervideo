"""Wan2 engine wiring: DB rows, the worker's command line, the adapter and the API.

The engine itself (wan2/, engines/Wan2/.venv) is not exercised here — it needs the GPU and
~54GB of models; see docs/WAN2_INTEGRATION_PLAN.md for the manual end-to-end check.
"""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from core import database as db
from wan2 import adapter as wan2_adapter
from core import job_files
import queue_worker
from tts import db as tts_db
from wan2 import plate_key


class _TempDb(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for target, attr, value in ((db, "DB_PATH", self.tmp / "jobs.db"), (tts_db, "DB_PATH", self.tmp / "jobs.db"),
                                    (job_files, "UPLOADS_DIR", self.tmp / "uploads")):
            patcher = patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        db.init_db()
        tts_db.init_db()


class Wan2JobRowTests(_TempDb):
    def test_add_wan2_job_stores_its_options_and_neutral_lipsync_columns(self):
        job_id = db.add_wan2_job("a", "/x/image.png", "/x/video.mp4", preset="fast", seed=7,
                                  keep_background=False, auto_background=False, table_line=0.8,
                                  sharp_hands=True, background_path="/x/background.png")
        row = db.get_job(job_id)
        self.assertEqual(row["engine"], "wan2")
        self.assertEqual((row["ref_image_path"], row["video_path"], row["audio_path"]),
                         ("/x/image.png", "/x/video.mp4", ""))
        self.assertEqual((row["wan2_preset"], row["seed"], row["keep_background"], row["auto_background"],
                          row["table_line"], row["sharp_hands"], row["background_path"]),
                         ("fast", 7, 0, 0, 0.8, 1, "/x/background.png"))

    def test_rejects_unknown_preset_and_out_of_range_table_line(self):
        with self.assertRaises(ValueError):
            db.add_wan2_job("a", "i.png", "v.mp4", preset="Tự nhiên")
        with self.assertRaises(ValueError):
            db.add_wan2_job("a", "i.png", "v.mp4", table_line=1.0)

    def test_person_box_is_stored_as_json_fractions(self):
        job_id = db.add_wan2_job("a", "i.png", "v.mp4", person_box=[0.27, 0.2, 0.72, 0.96])
        self.assertEqual(json.loads(db.get_job(job_id)["person_box"]), [0.27, 0.2, 0.72, 0.96])
        self.assertIsNone(db.get_job(db.add_wan2_job("b", "i.png", "v.mp4"))["person_box"])
        for bad in ([0.8, 0.1, 0.2, 0.9], [0.1, 0.1, 0.12, 0.9], [0, 0, 1.2, 1], [0.1, 0.2, 0.3]):
            with self.assertRaises(ValueError):
                db.add_wan2_job("c", "i.png", "v.mp4", person_box=bad)

    def test_person_box_from_percent(self):
        self.assertEqual(db.person_box_from_percent([27, 20, 72, 96]), [0.27, 0.2, 0.72, 0.96])
        # a side of exactly 5% is valid (akali allows it), although 15% - 10% is 0.0499.. in floats
        self.assertEqual(db.person_box_from_percent([10, 10, 15, 90]), [0.1, 0.1, 0.15, 0.9])
        self.assertEqual(db.person_box_from_percent([27, 20, 32, 25]), [0.27, 0.2, 0.32, 0.25])
        for empty in (None, "", []):
            self.assertIsNone(db.person_box_from_percent(empty))
        for bad in ([80, 10, 20, 90], [10, 10, 12, 90], [0, 0, 101, 100], [1, 2, 3], ["a", 1, 2, 3], 42):
            with self.assertRaises(ValueError):
                db.person_box_from_percent(bad)
        with self.assertRaisesRegex(ValueError, "x0 < x1"):
            db.person_box_from_percent([80, 10, 20, 90])

    def test_add_job_refuses_wan2(self):
        # The Excel/TTS path calls add_job(**render_config): a wan2 engine there must fail loudly.
        with self.assertRaises(ValueError):
            db.add_job("a", "v.mp4", "a.wav", "512", engine="wan2")

    def test_progress_is_cleared_on_claim_and_retry_and_full_on_done(self):
        job_id = db.add_wan2_job("a", "i.png", "v.mp4")
        db.claim_next_job()
        db.set_progress(job_id, 0.4)
        self.assertAlmostEqual(db.get_job(job_id)["progress"], 0.4)
        db.requeue_for_retry(job_id, "boom")
        self.assertIsNone(db.get_job(job_id)["progress"])
        db.claim_next_job()
        db.set_progress(job_id, 1.7)
        self.assertEqual(db.get_job(job_id)["progress"], 1.0)
        db.mark_done(job_id, "/out.mp4")
        self.assertEqual(db.get_job(job_id)["progress"], 1.0)


class WorkerCommandTests(_TempDb):
    def test_command_carries_every_option(self):
        job_id = db.add_wan2_job("a", "/u/image.png", "/u/video.mp4", preset="balanced", seed=3,
                                  table_line=0.75, background_path="/u/background.png", sharp_hands=True)
        cmd = queue_worker._wan2_command(db.get_job(job_id), Path("/w/out.mp4"))
        args = dict(zip(cmd[2::2], cmd[3::2]))
        self.assertEqual(args["--engine"], "wan2")
        self.assertEqual(args["--job-id"], str(job_id))
        self.assertEqual((args["--ref-image"], args["--video"], args["--output"]),
                         ("/u/image.png", "/u/video.mp4", "/w/out.mp4"))
        self.assertEqual((args["--preset"], args["--seed"], args["--table-line"], args["--sharp-hands"]),
                         ("balanced", "3", "0.75", "1"))
        self.assertEqual(args["--background"], "/u/background.png")

    def test_person_box_goes_to_the_cli_as_json(self):
        job_id = db.add_wan2_job("a", "/u/image.png", "/u/video.mp4", person_box=[0.27, 0.2, 0.72, 0.96])
        cmd = queue_worker._wan2_command(db.get_job(job_id), Path("/w/out.mp4"))
        self.assertEqual(json.loads(cmd[cmd.index("--person-box") + 1]), [0.27, 0.2, 0.72, 0.96])

    def test_automatic_table_line_and_no_background_are_left_out(self):
        job_id = db.add_wan2_job("a", "/u/image.png", "/u/video.mp4")
        cmd = queue_worker._wan2_command(db.get_job(job_id), Path("/w/out.mp4"))
        self.assertNotIn("--table-line", cmd)
        self.assertNotIn("--person-box", cmd)
        self.assertNotIn("--background", cmd)

    def test_rejected_render_fails_without_retry(self):
        job_id = db.add_wan2_job("a", "/u/image.png", "/u/video.mp4")
        job = db.claim_next_job()
        with patch.object(queue_worker, "_run_render", return_value=queue_worker.RENDER_EXIT_REJECTED), \
                patch.object(queue_worker, "WORK_DIR", self.tmp / "work"), \
                patch.object(queue_worker, "LOGS_DIR", self.tmp):
            (self.tmp / f"job_{job_id}.log").write_text("[render_job] REJECTED: Không tìm thấy người\n")
            queue_worker._process_claimed_job(job)
        row = db.get_job(job_id)
        self.assertEqual(row["status"], db.STATUS_FAILED)
        self.assertEqual(row["retries"], 0)
        self.assertIn("Không tìm thấy người", row["error"])


class RenderJobCliTests(unittest.TestCase):
    def test_wan2_engine_goes_to_its_own_cli(self):
        from core import render_job

        argv = ["core/render_job.py", "--engine", "wan2", "--job-id", "5", "--ref-image", "i.png",
                "--video", "v.mp4", "--output", "o.mp4", "--table-line", "0.5"]
        with patch("sys.argv", argv), patch.object(render_job, "render_wan2") as render:
            render_job.main()
        args = render.call_args.args
        self.assertEqual(args[:4], (5, "i.png", "v.mp4", "o.mp4"))
        self.assertEqual(args[8], 0.5)  # table_line

    def test_rejected_input_exits_with_the_no_retry_code(self):
        from core import render_job

        argv = ["core/render_job.py", "--engine", "wan2", "--job-id", "5", "--ref-image", "i.png",
                "--video", "v.mp4", "--output", "o.mp4"]
        with patch("sys.argv", argv), \
                patch.object(render_job, "render_wan2", side_effect=wan2_adapter.RenderRejected("no person")), \
                self.assertRaises(SystemExit) as exit_:
            render_job.main()
        self.assertEqual(exit_.exception.code, render_job.EXIT_REJECTED)
        self.assertEqual(render_job.EXIT_REJECTED, queue_worker.RENDER_EXIT_REJECTED)


class ServerSegmentTests(unittest.TestCase):
    def test_server_runs_the_graph_segments(self):
        # wan2_render_server needs torch; check it splits the clip with wan2.graph and keeps the frames it
        # names (the segment maths itself: tests/test_wan2_graph.py).
        src = (Path(__file__).resolve().parent.parent / "wan2/render_server.py").read_text()
        self.assertIn("G.segments(total)", src)
        self.assertIn('keep = (files[1:] if seg["cont"] else files)[: seg["new"]]', src)


class AdapterTests(unittest.TestCase):
    def test_render_refuses_when_not_installed(self):
        with patch.object(wan2_adapter, "missing_files", return_value=["engines/Wan2/.venv/bin/python"]):
            with self.assertRaises(wan2_adapter.RenderRejected):
                wan2_adapter.render(1, "i.png", "v.mp4", "o.mp4")

    def test_error_events_map_to_exceptions(self):
        cases = [({"event": "error", "message": "x", "cancelled": True}, wan2_adapter.RenderCancelled),
                 ({"event": "error", "message": "no person", "retryable": False}, wan2_adapter.RenderRejected),
                 ({"event": "error", "message": "boom", "retryable": True}, RuntimeError)]
        for event, exc in cases:
            with self.subTest(event=event), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(wan2_adapter, "missing_files", return_value=[]), \
                    patch.object(wan2_adapter, "ACTIVE_LOCK", Path(tmp) / "a.lock"), \
                    patch.object(wan2_adapter, "_ensure_server"), \
                    patch.object(wan2_adapter, "_connect"), \
                    patch.object(wan2_adapter, "_read_events", return_value=event):
                with self.assertRaises(exc):
                    wan2_adapter.render(1, "i.png", "v.mp4", str(Path(tmp) / "o.mp4"))

    def test_busy_server_is_waited_for(self):
        # A cancelled job keeps the server busy until its current chunk ends: the next job waits, it does not fail.
        busy = {"event": "error", "message": "server đang render job #7", "retryable": True, "busy": True}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(wan2_adapter, "missing_files", return_value=[]), \
                patch.object(wan2_adapter, "ACTIVE_LOCK", Path(tmp) / "a.lock"), \
                patch.object(wan2_adapter, "_ensure_server"), \
                patch.object(wan2_adapter, "_connect"), \
                patch.object(wan2_adapter.time, "sleep") as sleep, \
                patch.object(wan2_adapter, "_read_events", side_effect=[busy, busy, {"event": "done", "frames": 3}]):
            out = Path(tmp) / "o.mp4"
            out.write_bytes(b"x")
            self.assertEqual(wan2_adapter.render(1, "i.png", "v.mp4", str(out))["frames"], 3)
        self.assertEqual(sleep.call_count, 2)

    def test_ensure_stopped_is_a_noop_without_a_server(self):
        with patch.object(wan2_adapter, "_server_pids", return_value=[]), \
                patch.object(wan2_adapter, "_comfy_pids", return_value=[]), \
                patch.object(wan2_adapter, "_kill_server") as kill:
            wan2_adapter.ensure_stopped()
        kill.assert_not_called()

    def test_ensure_stopped_stops_an_orphan_comfyui(self):
        with patch.object(wan2_adapter, "_server_pids", return_value=[]), \
                patch.object(wan2_adapter, "_comfy_pids", return_value=[4242]), \
                patch.object(wan2_adapter, "_kill_server", return_value=True) as kill:
            wan2_adapter.ensure_stopped()
        kill.assert_called_once()

    def test_required_files_are_the_wan_animate_2_engine(self):
        names = {p.name for p in wan2_adapter.REQUIRED_FILES}
        self.assertIn("wan_animate_2_distill_int8_convrot.safetensors", names)
        self.assertIn("main.py", names)
        self.assertNotIn("diffusion_pytorch_model.safetensors", names)  # the old Fun-5B model
        self.assertTrue(str(wan2_adapter.PYTHON).endswith("engines/Wan2/.venv/bin/python"))


def _png(size=(400, 700), colour=(200, 30, 30)):
    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, "PNG")
    return buf.getvalue()


class ApiTests(_TempDb):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient

        from core import dashboard_reporter
        from backend import app as app_module, engines, jobs

        self.plates = self.tmp / "plates"
        self.plates.mkdir()
        for target, attr, value in ((dashboard_reporter, "dashboard_enabled", lambda: True),
                                    (jobs, "unavailable_reason", lambda: (None, [])),
                                    (engines, "unavailable_reason", lambda: (None, [])),
                                    (wan2_adapter, "PLATE_DIR", self.plates)):
            patcher = patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app_module.app)  # no `with`: the lifespan (worker start-up) never runs

    def _submit(self, **form):
        files = {"image": ("nv.png", _png(), "image/png"), "video": ("motion.mp4", b"fake-mp4", "video/mp4")}
        data = {"product": "ao", "kind": "VIDEO_DEMO", **form}
        return self.client.post("/api/jobs/animate", files=files, data=data)

    def test_animate_creates_a_queued_wan2_job_with_its_uploads(self):
        r = self._submit(preset="fast", seed="9", table_line="80", sharp_hands="true")
        self.assertEqual(r.status_code, 201, r.text)
        row = db.get_job(r.json()["job_id"])
        self.assertEqual((row["engine"], row["status"], row["wan2_preset"], row["seed"]),
                         ("wan2", "queued", "fast", 9))
        self.assertAlmostEqual(row["table_line"], 0.8)
        self.assertTrue(Path(row["ref_image_path"]).is_file())
        self.assertEqual(Path(row["ref_image_path"]).parent, Path(row["video_path"]).parent)
        listed = self.client.get("/api/jobs").json()[0]
        self.assertEqual((listed["engine"], listed["wan2_preset"], listed["sharp_hands"]), ("wan2", "fast", True))
        self.assertEqual(self.client.get(f"/api/jobs/{row['id']}/ref-image").status_code, 200)

    def test_animate_person_box_in_percent(self):
        r = self._submit(person_box="[27, 20, 72, 96]")
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(json.loads(db.get_job(r.json()["job_id"])["person_box"]), [0.27, 0.2, 0.72, 0.96])
        self.assertEqual(self.client.get("/api/jobs").json()[0]["person_box"], [0.27, 0.2, 0.72, 0.96])
        r = self._submit(person_box="")
        self.assertIsNone(db.get_job(r.json()["job_id"])["person_box"])
        for bad in ("[80, 10, 20, 90]", "[1, 2]", "khung", "[0, 0, 100, 103]"):
            r = self._submit(person_box=bad)
            self.assertEqual(r.status_code, 422, bad)
            self.assertIn("Khung nhân vật", r.json()["detail"])

    def test_animate_without_naming_fields_is_named_after_its_files(self):
        r = self.client.post("/api/jobs/animate", files={"image": ("nv ao.png", _png(), "image/png"),
                                                         "video": ("mau 1.mp4", b"x", "video/mp4")})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["name"], "nv ao_mau 1")

    def test_animate_validates_inputs(self):
        self.assertEqual(self._submit(preset="nope").status_code, 422)
        self.assertEqual(self._submit(table_line="120").status_code, 422)
        bad = self.client.post("/api/jobs/animate", data={"kind": "VIDEO_DEMO"},
                               files={"image": ("a.gif", b"x", "image/gif"), "video": ("v.mp4", b"x", "video/mp4")})
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(db.list_jobs(), [])

    def test_animate_refused_when_engine_unavailable(self):
        from backend import jobs

        with patch.object(jobs, "unavailable_reason", lambda: ("Chưa cài Wan2", ["x"])):
            r = self._submit()
        self.assertEqual(r.status_code, 422)
        self.assertIn("Chưa cài", r.json()["detail"])

    def test_info_lists_presets(self):
        info = self.client.get("/api/engines/wan2").json()
        self.assertTrue(info["available"])
        # Only the validated Wan-Animate-2 preset is offered; every old key stays accepted by the DB.
        self.assertEqual([(p["key"], p["steps"]) for p in info["presets"]], [("natural", 6)])
        self.assertEqual(info["defaults"]["preset"], "natural")
        self.assertEqual(db.WAN2_PRESETS, ("fast", "balanced", "natural", "natural_light"))

    def test_info_says_whether_this_gpu_can_ever_run_wan2(self):
        from core import gpu_info

        for gib, supported in ((10.0, False), (12.0, False), (0.0, False), (24.0, True)):
            with patch.object(gpu_info, "gpu_total_gib", return_value=gib):
                self.assertIs(self.client.get("/api/engines/wan2").json()["supported"], supported, gib)

    def test_plates_list_lookup_and_delete(self):
        from PIL import ImageOps

        image = Image.open(io.BytesIO(_png()))
        fitted = np.asarray(ImageOps.fit(image.convert("RGB"), (640, 1152), Image.LANCZOS))
        key = plate_key.cache_key(fitted.tobytes())
        self.assertFalse(self.client.post("/api/engines/wan2/plates/lookup",
                                          files={"image": ("a.png", _png(), "image/png")}).json()["cached"])
        Image.new("RGB", (640, 1152)).save(self.plates / f"{key}.png")
        (self.plates / f"{key}.json").write_text(json.dumps({"source_name": "nv.png", "last_used": "2026-10-30 10:00:00"}))
        lookup = self.client.post("/api/engines/wan2/plates/lookup", files={"image": ("a.png", _png(), "image/png")})
        self.assertEqual(lookup.json(), {"id": key, "cached": True})
        plates = self.client.get("/api/engines/wan2/plates").json()
        self.assertEqual([(p["id"], p["source_name"], p["has_source"]) for p in plates], [(key, "nv.png", False)])
        self.assertEqual(self.client.get(f"/api/engines/wan2/plates/{key}/image").status_code, 200)
        self.assertEqual(self.client.get("/api/engines/wan2/plates/..jobs/image").status_code, 404)
        self.assertEqual(self.client.delete("/api/engines/wan2/plates/not-a-plate-id").status_code, 404)
        self.assertEqual(self.client.delete(f"/api/engines/wan2/plates/{key}").status_code, 200)
        self.assertEqual(self.client.get("/api/engines/wan2/plates").json(), [])

    def test_server_status_when_not_running(self):
        with patch.object(wan2_adapter, "server_status", return_value=None):
            self.assertEqual(self.client.get("/api/engines/wan2/server").json()["running"], False)


if __name__ == "__main__":
    unittest.main()
