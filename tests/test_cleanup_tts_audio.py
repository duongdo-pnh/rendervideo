import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from core import database as db
import queue_worker as qw


class CleanupTtsAudioTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.audio = self.tmp / "tts"
        self.audio.mkdir()
        for p in (patch.object(db, "DB_PATH", self.tmp / "jobs.db"),
                  patch.object(qw, "TTS_AUDIO_DIR", self.audio)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)
        db.init_db()

    def _wav(self, name, age_days):
        f = self.audio / name
        f.write_bytes(b"RIFF")
        t = time.time() - age_days * 86400
        os.utime(f, (t, t))
        return f

    def test_old_voices_go_new_ones_stay(self):
        old, new = self._wav("old.wav", 2.1), self._wav("new.wav", 1.5)
        qw.cleanup_old_tts_audio()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_voice_of_a_waiting_or_running_job_is_kept(self):
        queued, rendering, done = (self._wav(n, 5) for n in ("q.wav", "r.wav", "d.wav"))
        for name, wav in (("q", queued), ("r", rendering), ("d", done)):
            db.add_job(name, "/v.mp4", str(wav), 256)
        with db._connect() as con:
            con.execute("UPDATE jobs SET status='rendering' WHERE name='r'")
            con.execute("UPDATE jobs SET status='done' WHERE name='d'")
        qw.cleanup_old_tts_audio()
        self.assertTrue(queued.exists())
        self.assertTrue(rendering.exists())
        self.assertFalse(done.exists())

    def test_missing_dir_is_fine(self):
        with patch.object(qw, "TTS_AUDIO_DIR", self.tmp / "nope"):
            qw.cleanup_old_tts_audio()

    def test_tbdub_cache_older_than_a_day_goes(self):
        cache = self.tmp / "tbdub_audio"
        cache.mkdir()
        files = {}
        for name, age in (("old.npy", 1.2), ("new.npy", 0.5), ("keep.txt", 5)):
            f = cache / name
            f.write_bytes(b"x")
            t = time.time() - age * 86400
            os.utime(f, (t, t))
            files[name] = f
        with patch.object(qw, "TBDUB_AUDIO_CACHE_DIR", cache):
            qw.cleanup_old_tbdub_audio_cache()
        self.assertFalse(files["old.npy"].exists())
        self.assertTrue(files["new.npy"].exists())
        self.assertTrue(files["keep.txt"].exists())
        with patch.object(qw, "TBDUB_AUDIO_CACHE_DIR", self.tmp / "nope"):
            qw.cleanup_old_tbdub_audio_cache()

    def test_tbdub_cache_is_the_engines_default_and_kept_one_day(self):
        if not os.environ.get("TBDUB_CACHE_DIR"):
            self.assertEqual(qw.TBDUB_AUDIO_CACHE_DIR, Path.home() / ".cache" / "tbdub" / "audio")
        self.assertEqual(qw.TBDUB_AUDIO_CACHE_RETENTION_DAYS, 1)
        self.assertLessEqual(qw.RENDER_CLEANUP_INTERVAL, 6 * 3600)

    def test_every_limit_is_two_days(self):
        for name in ("RENDER_RETENTION_DAYS", "UPLOAD_RETENTION_DAYS", "TTS_AUDIO_RETENTION_DAYS",
                     "MUSETALK_CACHE_RETENTION_DAYS", "OS_DOWNLOADS_RETENTION_DAYS", "TRASH_RETENTION_DAYS"):
            self.assertEqual(getattr(qw, name), 2, name)


if __name__ == "__main__":
    unittest.main()
