import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import app_updater

ROOT = Path(__file__).resolve().parents[1]


class ObsoleteFilesTests(unittest.TestCase):
    def _install(self, tmp):
        root = Path(tmp)
        (root / "core").mkdir()
        (root / "core" / "database.py").write_text("")
        (root / "database.py").write_text("old")
        (root / "musetalk_streaming").mkdir()
        (root / "musetalk_streaming" / "models.py").write_text("old")
        (root / "queue_worker.py").write_text("new")
        (root / "jobs.db").write_text("data")
        return root

    def test_old_root_code_is_removed_on_an_installed_machine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._install(tmp)
            self.assertEqual(app_updater.remove_obsolete_files(root), 2)
            self.assertFalse((root / "database.py").exists())
            self.assertFalse((root / "musetalk_streaming").exists())
            for keep in ("core/database.py", "queue_worker.py", "jobs.db"):
                self.assertTrue((root / keep).exists(), keep)

    def test_git_checkout_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._install(tmp)
            (root / ".git").mkdir()
            self.assertEqual(app_updater.remove_obsolete_files(root), 0)
            self.assertTrue((root / "database.py").exists())

    def test_old_tree_without_packages_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._install(tmp)
            (root / "core" / "database.py").unlink()
            self.assertEqual(app_updater.remove_obsolete_files(root), 0)

    def test_nothing_in_the_repo_is_on_the_removal_list(self):
        tracked = set(subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True,
                                     check=True).stdout.split())
        for rel in app_updater.OBSOLETE_FILES:
            self.assertNotIn(rel, tracked)
        for rel in app_updater.OBSOLETE_DIRS:
            self.assertFalse(any(t.startswith(rel + "/") for t in tracked), rel)

    def test_entry_points_the_old_updater_needs_stay_at_the_root(self):
        for rel in app_updater.REQUIRED_IN_SRC[:-1] + app_updater.WORKER_SCRIPTS:
            self.assertTrue((ROOT / rel).is_file(), rel)



class ScriptPathTests(unittest.TestCase):
    """Scripts started by file path (ROOT / "pkg" / "x.py") must exist: a wrong path only shows up as a
    failed render on the machine."""

    PATH_RE = re.compile(r"""\b(?:ROOT|APP_ROOT)\s*/\s*((?:["'][\w.-]+["']\s*/\s*)*["'][\w./-]+\.py["'])""")

    def test_every_script_path_built_from_the_repo_root_exists(self):
        tracked = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True, text=True,
                                 check=True).stdout.split()
        checked = 0
        for rel in tracked:
            if rel.startswith(("latentsync/", "eval/")) or rel == "tests/test_repo_layout.py":
                continue
            for line in (ROOT / rel).read_text(encoding="utf-8").splitlines():
                if "LEGACY_" in line or line.lstrip().startswith("#"):
                    continue
                for m in self.PATH_RE.finditer(line):
                    parts = re.findall(r"""["']([\w./-]+)["']""", m.group(1))
                    target = ROOT.joinpath(*parts)
                    if parts[0] in ("venv", "engines", "checkpoints"):
                        continue
                    checked += 1
                    self.assertTrue(target.is_file(), f"{rel}: {m.group(0)} -> {target}")
        self.assertGreater(checked, 3)

    def test_render_command_points_at_render_job(self):
        import queue_worker as qw
        job = {"id": 1, "ref_image_path": "i.png", "video_path": "v.mp4", "seed": 1}
        cmd = qw._wan2_command(job, "o.mp4")
        self.assertTrue(Path(cmd[1]).is_file(), cmd[1])


if __name__ == "__main__":
    unittest.main()
