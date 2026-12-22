"""Tốc độ đọc theo từng job: akali params.tts_speed -> tts_jobs.tts_speed -> client TTS
(doc_api/doc-api-md, bước 8 "Tốc độ đọc")."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import akali_bridge as ab
from core import database as db
from tts import excel_import as xi
from tts import db as tts_db
from latentsync.tts import factory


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


class BridgeSpeedTests(unittest.TestCase):
    def test_parses_and_clamps(self):
        cases = [({"tts_speed": 1.5}, 1.5), ({"tts_speed": "1.234"}, 1.23), ({"tts_speed": 3}, 2.0),
                 ({"tts_speed": 0.5}, 1.0), ({}, None), ({"tts_speed": None}, None),
                 ({"tts_speed": "nhanh"}, None), ({"tts_speed": float("nan")}, None)]
        for params, want in cases:
            self.assertEqual(ab._tts_speed(params), want, params)

    def test_every_row_gets_the_job_speed(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "avatar.mp4").write_bytes(b"v")
            pd.DataFrame([{"product_name": "sp1", "subText": "Xin chao", "video_type": "gioi_thieu"},
                          {"product_name": "sp1", "subText": "Tam biet", "video_type": "gioi_thieu"}]
                         ).to_excel(folder / "faq.xlsx", index=False)
            captured = {}

            def fake_submit(rows, **kw):
                captured["rows"] = rows
                return [], [], kw["batch_id"], []

            params = {"tts_provider": "autovoice", "voice_id": "pv-1", "tts_speed": 1.5}
            with patch.object(xi, "submit_jobs", side_effect=fake_submit):
                ab._prepare_and_submit(80, folder, params)
            self.assertEqual([r["tts_speed"] for r in captured["rows"]], [1.5, 1.5])

            captured.clear()
            (folder / "faq__job80.xlsx").rename(folder / "faq.xlsx")
            with patch.object(xi, "submit_jobs", side_effect=fake_submit):
                ab._prepare_and_submit(80, folder, {"tts_provider": "autovoice", "voice_id": "pv-1"})
            self.assertEqual([r["tts_speed"] for r in captured["rows"]], [None, None])


class QueueSpeedTests(_DbCase):
    def _row(self, n, speed):
        return {"row": n, "text": f"cau {n}", "tts_provider": "autovoice", "tts_voice": "pv-1",
                "product": "sp", "video_path": "/v.mp4", "video_type": "gioi_thieu",
                "question_type": None, "tts_speed": speed}

    def test_submit_jobs_stores_speed_per_row_and_claim_returns_it(self):
        with patch.object(xi, "normalize_voice", lambda provider, voice: (voice, None)), \
                patch.object(xi, "TTS_AUDIO_DIR", self.tmp / "audio"):
            xi.submit_jobs([self._row(2, 1.75), self._row(3, None)], batch_id="b1")
        first, second = tts_db.claim_next(), tts_db.claim_next()
        self.assertEqual((first["excel_row"], first["tts_speed"]), (2, 1.75))
        self.assertEqual((second["excel_row"], second["tts_speed"]), (3, None))

    def test_worker_passes_the_row_speed_to_synthesize(self):
        import tts_worker

        tts_db.enqueue("b1", 2, "cau", "autovoice", "pv-1", "sp", "/v.mp4", "gioi_thieu", None,
                       tts_speed=1.5)
        job = tts_db.claim_next()
        calls = []

        def fake_synth(**kw):
            calls.append(kw)
            raise ValueError("stop here")

        with patch.object(tts_worker, "_gate", return_value=True), \
                patch.object(tts_worker.factory, "reload_config"), \
                patch.object(tts_worker.factory, "synthesize", side_effect=fake_synth), \
                patch.object(tts_worker.xi, "TTS_AUDIO_DIR", self.tmp):
            tts_worker._process(job)
        self.assertEqual(calls[0]["speed"], 1.5)


class FactorySpeedTests(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(factory, "reload_config"), patch.dict(factory._instances, clear=True),
                  patch.dict("os.environ", {"TTS_SPEED": "1.2", "AUTOVOICE_SPEED": "", "VBEE_SPEED": ""})):
            p.start()
            self.addCleanup(p.stop)

    def test_job_speed_gets_its_own_instance_and_never_touches_the_shared_one(self):
        shared = factory.get_provider("autovoice")
        fast = factory.get_provider("autovoice", 1.5)
        self.assertEqual((shared.speed, fast.speed), (1.2, 1.5))
        self.assertIs(factory.get_provider("autovoice", 1.5), fast)
        self.assertIs(factory.get_provider("autovoice"), shared)
        self.assertEqual(factory.get_provider("vbee", 1.75).speed, 1.75)

    def test_providers_without_speed_ignore_it(self):
        self.assertIs(factory.get_provider("local", 1.5), factory.get_provider("local"))


if __name__ == "__main__":
    unittest.main()
