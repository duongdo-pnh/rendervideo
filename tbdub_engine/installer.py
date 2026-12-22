"""Automatic install of the TBDub lip-sync engine on machines that got its code through an update.

An app update ships tbdub_engine/adapter.py and tbdub_engine/ but not the engine itself (bundle-source.sh never carries
engines/ or checkpoints/): the TBDub checkout, its .venv (~8 GB) and ~15 GB of models. backend/workers.start_all()
calls auto_start() on every backend start-up: when the engine is missing and this machine can run it (NVIDIA GPU
from tbdub_adapter.RESIDENT_VRAM_GIB, or a card in tbdub_adapter.LOW_VRAM_PROFILES), install/setup_tbdub.sh starts
in the background (detached, survives the window closing, resumes on the next start if interrupted). While it runs, tbdub_adapter.unavailable_reason() says so and the
akali bridge does not declare "tbdub", so the machine is never handed a TBDub job it cannot render yet.

Everything installed is pinned in install/tbdub-source.json (checkout commit, Python, every model file with its size
and sha256) and install/tbdub-requirements.lock (the venv's exact packages).
The UI reads status(); POST /api/engines/tbdub/install calls start() to retry by hand.

Also the setup script's own steps:  venv/bin/python tbdub_engine/installer.py preflight|verify|plan|source
"""
if __name__ == "__main__":  # chạy trực tiếp: import package từ gốc repo, không từ thư mục tbdub_engine/
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[0] = str(_Path(__file__).resolve().parents[1])

import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from tbdub_engine import adapter as tbdub_adapter

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install" / "setup_tbdub.sh"
SOURCE = ROOT / "install" / "tbdub-source.json"
LOCK = ROOT / ".tbdub-setup.lock"
LOG = ROOT / "logs" / "tbdub-setup.log"
PROGRESS = ROOT / "logs" / "tbdub-setup-progress"
RESULT = ROOT / "logs" / "tbdub-setup-result"
PAUSED = ROOT / ".tbdub-no-auto-install"  # this file present: auto_start() does not reinstall a removed engine
VENV_BYTES = 8.5e9  # engines/TBDub/.venv built from the lock (7.9 GB measured)
WORK_BYTES = 8e9  # uv cache (torch + CUDA wheels) and temp files while installing (deleted at the end)
REQUIRED_TOOLS = ("git", "curl", "sha256sum", "flock")
MIN_DRIVER_MAJOR = 570  # torch cu128 needs a CUDA 12.8 driver; an older one fails only at the first render
TOTAL_STEPS = 6


def source():
    return json.loads(SOURCE.read_text(encoding="utf-8"))


def model_files():
    """The manifest's model files: dicts with path (under the engine dir), size, sha256 and their source."""
    return source()["files"]


def models_total_bytes():
    return sum(f["size"] for f in model_files())


def installed():
    """Every file render() needs is there (the setup script's goal). Files only appear complete: models are
    downloaded under temporary names, the venv is built as .venv.partial and renamed."""
    return not tbdub_adapter.missing_files()


def running():
    """The setup script holds LOCK for its whole run."""
    try:
        with open(LOCK, "a+") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def _dir_bytes(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def models_bytes():
    """Model bytes on disk, the download in progress included (Hugging Face keeps it under checkpoints/.cache)."""
    ckpt = tbdub_adapter.TBDUB_DIR / "checkpoints"
    return _dir_bytes(os.path.realpath(ckpt)) if ckpt.exists() else 0


def bytes_needed():
    """Free disk the remaining install needs: what is already there is not counted again."""
    need = max(0.0, models_total_bytes() - models_bytes()) + WORK_BYTES
    if not tbdub_adapter.TBDUB_PYTHON.is_file():
        need += VENV_BYTES
    return need


def gpu_reason():
    """Why this machine's GPU can never run TBDub (no NVIDIA GPU, or under tbdub_adapter.RESIDENT_VRAM_GIB without
    its own tbdub_adapter.LOW_VRAM_PROFILES entry), or None. Such a machine never downloads anything."""
    from core import gpu_info

    total = gpu_info.gpu_total_gib()
    if total <= 0:
        return "Không tìm thấy GPU NVIDIA — TBDub không chạy được trên máy này."
    reason = tbdub_adapter.gpu_refusal(gpu_info.current_gpu_name(), total)
    return f"{reason} Bỏ qua cài đặt." if reason else None


def gpu_supported():
    return gpu_reason() is None


def driver_reason():
    """Why the NVIDIA driver is too old for the engine's torch (cu128), or None (unknown version: None)."""
    from core import gpu_info

    major = gpu_info.driver_major()
    if 0 < major < MIN_DRIVER_MAJOR:
        return (f"Driver NVIDIA {gpu_info.driver_version()} quá cũ, TBDub cần ≥ {MIN_DRIVER_MAJOR} "
                "(cập nhật driver rồi khởi động lại máy).")
    return None


def preflight():
    """(code, reason): 0 = go, 3 = this machine cannot run TBDub (do not install), 1 = fix and retry."""
    gpu = gpu_reason()
    if gpu:
        return 3, gpu
    driver = driver_reason()
    if driver:  # 1, not 3: a driver upgrade fixes it
        return 1, driver
    missing = [t for t in REQUIRED_TOOLS if not shutil.which(t)]
    if missing:
        return 1, f"Thiếu công cụ hệ thống: {', '.join(missing)} (sudo apt install git curl coreutils util-linux)."
    engine_parent = tbdub_adapter.TBDUB_DIR.parent
    free = shutil.disk_usage(engine_parent if engine_parent.exists() else ROOT).free
    need = bytes_needed()
    try:  # both engines install at once after the update that brings them: leave Wan2 the room it still needs
        from wan2 import installer as wan2_setup
        if wan2_setup.running():
            need += wan2_setup.bytes_needed()
    except Exception:  # noqa: BLE001
        pass
    if free < need:
        return 1, f"Không đủ dung lượng ổ đĩa: còn {free / 1e9:.0f} GB, cần ~{need / 1e9:.0f} GB cho TBDub."
    from core import gpu_info

    return 0, f"GPU {gpu_info.gpu_total_gib():.0f} GB, ổ đĩa còn {free / 1e9:.0f} GB (cần ~{need / 1e9:.0f} GB)."


def _read(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def status():
    """What the UI shows: state is installed | running | failed | skipped | not_installed."""
    step, total, label = 0, TOTAL_STEPS, ""
    parts = _read(PROGRESS).split("|", 2)
    if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
        step, total, label = int(parts[0]), int(parts[1]), parts[2]
    result, _, message = _read(RESULT).partition("|")
    if running():
        state = "running"
    elif installed():
        state, message = "installed", ""
    elif result in ("failed", "skipped"):
        state = result
    else:
        state = "not_installed"
    models_gb = round(models_total_bytes() / 1e9, 1)
    info = {"state": state, "step": step, "total": total, "label": label, "message": message or None,
            "downloaded_gb": None, "models_gb": models_gb}
    if state == "running" and step >= total - 1:  # the model download: show how far it got
        info["downloaded_gb"] = round(min(models_bytes() / 1e9, models_gb), 1)
    return info


def _env():
    env = {k: os.environ[k] for k in ("HOME", "LANG", "LC_ALL", "TZ", "USER", "TBDUB_DIR", "HF_TOKEN")
           if k in os.environ}
    env["PATH"] = f"{ROOT / 'venv' / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}"
    return env


def start():
    """Start install/setup_tbdub.sh detached (no-op while it already runs). Returns status()."""
    if not running():
        LOG.parent.mkdir(parents=True, exist_ok=True)
        RESULT.unlink(missing_ok=True)
        with open(LOG, "a") as log:
            log.write(f"\n===== TBDub setup started {time.strftime('%F %T')} =====\n")
            log.flush()
            subprocess.Popen(["bash", str(SCRIPT)], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True, env=_env())
        for _ in range(20):  # until the script took its lock, so status() says "running"
            if running():
                break
            time.sleep(0.1)
    return status()


def auto_start():
    """Backend start-up hook: install TBDub in the background when it is missing and this machine can run it.
    Never raises: a failed check must not stop the app from starting."""
    try:
        if running() or installed():
            return
        if PAUSED.exists():  # removed on purpose (disk space), see PAUSED
            print(f"[tbdub-setup] engine missing, auto install paused ({PAUSED.name})", flush=True)
            return
        code, reason = preflight()
        if code == 3:  # never going to run here: remember why, do not download 23 GB
            RESULT.parent.mkdir(parents=True, exist_ok=True)
            RESULT.write_text(f"skipped|{reason}\n", encoding="utf-8")
            return
        print(f"[tbdub-setup] engine missing — installing in the background ({reason})", flush=True)
        start()
    except Exception as e:  # noqa: BLE001
        print(f"[tbdub-setup] auto start failed: {e}", flush=True)


def wrong_size_files():
    """Manifest model files present with a size other than the manifest's (a truncated or replaced file)."""
    bad = []
    for f in model_files():
        path = tbdub_adapter.TBDUB_DIR / f["path"]
        if path.exists() and path.stat().st_size != f["size"]:
            bad.append(f"{path} ({path.stat().st_size} byte, cần {f['size']})")
    return bad


def verify():
    """Setup script's final check: every file the adapter needs, models at their manifest size."""
    problems = tbdub_adapter.missing_files() + wrong_size_files()
    problems += [str(tbdub_adapter.TBDUB_DIR / f["path"]) for f in model_files()
                 if not (tbdub_adapter.TBDUB_DIR / f["path"]).exists()]
    problems = list(dict.fromkeys(problems))
    if problems:
        print("TBDub vẫn thiếu / sai:\n  - " + "\n  - ".join(problems))
        return 1
    print("TBDub: đủ file.")
    return 0


def plan():
    """One tab-separated line per model file for install/setup_tbdub.sh:
    path size sha256 kind source revision  (kind hf: source = repo/file; kind url: source = the URL)."""
    for f in model_files():
        if "hf_repo" in f:
            print("\t".join([f["path"], str(f["size"]), f["sha256"], "hf", f"{f['hf_repo']}\t{f['hf_file']}",
                             f["hf_revision"]]))
        else:
            print("\t".join([f["path"], str(f["size"]), f["sha256"], "url", f["url"], "-", "-"]))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "preflight":
        code, reason = preflight()
        print(reason)
        sys.exit(code)
    if cmd == "verify":
        sys.exit(verify())
    if cmd == "plan":
        plan()
        sys.exit(0)
    if cmd == "source":  # repo commit python torch_index (one line, for the setup script)
        s = source()
        print(s["repo"], s["commit"], s["python"], s["torch_index"])
        sys.exit(0)
    print(__doc__)
    sys.exit(2)
