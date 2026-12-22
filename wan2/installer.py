"""Automatic install of the optional Wan2 engine on machines that got its code through an update.

An app update ships wan2/ but not its ~58GB of models, ComfyUI and two venvs (bundle-source.sh never
carries engines/ or checkpoints/). backend/workers.start_all() calls auto_start() on every backend
start-up: when the engine is missing and this machine can run it, install/setup_wan2.sh starts in
the background (detached, survives the window closing, resumes on the next start if interrupted).
A machine with the engine's older layout (when it ran the Fun-5B video model) is migrated first (migrate_layout():
FireRed, the face swap and the cached clean plates are kept, the old video model deleted).
The UI reads status(); POST /api/engines/wan2/install calls start() to retry by hand.

Also the setup script's own steps:  venv/bin/python wan2/installer.py preflight|verify|migrate
"""
if __name__ == "__main__":  # chạy trực tiếp: import package từ gốc repo, không từ thư mục wan2/
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[0] = str(_Path(__file__).resolve().parents[1])

import fcntl
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from wan2 import adapter as wan2_adapter

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install" / "setup_wan2.sh"
LOCK = ROOT / ".wan2-setup.lock"
LOG = ROOT / "logs" / "wan2-setup.log"
PROGRESS = ROOT / "logs" / "wan2-setup-progress"
RESULT = ROOT / "logs" / "wan2-setup-result"
PAUSED = ROOT / ".wan2-no-auto-install"  # this file present: auto_start() does not reinstall a removed engine
MODELS_BYTES = 58.0e9  # checkpoints/wan2 of the validated install (Wan-Animate-2 24.9GB, FireRed + the rest 33GB)
COMFY_VENV_BYTES = 8.5e9  # engines/Wan2/.venv built from its lock (~7.9GB) + the ComfyUI checkout
EDIT_VENV_BYTES = 4.5e9  # engines/Wan2/.venv-edit (FireRed)
WORK_BYTES = 10e9  # uv cache + temp files while installing (deleted at the end)
REQUIRED_TOOLS = ("git", "curl", "tar", "md5sum", "sha256sum", "gcc")  # gcc: Triton compiles its launchers
# torch cu130 (engines/Wan2/.venv) needs a CUDA 13 driver. Older drivers fail only at the first render.
MIN_DRIVER_MAJOR = 580


def installed():
    """Engine, FireRed and the face-lock model all complete (the setup script's goal). A machine that
    misses a part is "not installed", so auto_start() fetches only what is missing (every finished part of the
    setup is skipped)."""
    return (not wan2_adapter.missing_files() and wan2_adapter.plate_available()
            and wan2_adapter.face_lock_available())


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


_LEGACY = "fun" + "5b"


def legacy_moves():
    """(old, new) pairs: moved when new is missing."""
    a, old_ckpt = wan2_adapter, ROOT / "checkpoints" / _LEGACY
    aux = old_ckpt / "wan22-fun-5b"
    return (
        (old_ckpt / "firered-image-edit", a.CKPT_DIR / "firered-image-edit"),
        (old_ckpt / "qwen-image-edit", a.CKPT_DIR / "qwen-image-edit"),
        (old_ckpt / "faceswap", a.CKPT_DIR / "faceswap"),
        (aux / "rvm", a.CKPT_DIR / "rvm"),
        (aux / "DWPose", a.CKPT_DIR / "dwpose"),
        (aux / "lama", a.CKPT_DIR / "lama"),
        (ROOT / "checkpoints" / "wan-animate-2", a.MODEL_DIR),
        (ROOT / "engines" / "WanAnimate2" / "ComfyUI", a.COMFY_DIR),
        (ROOT / "engines" / "WanAnimate2" / ".venv", a.PYTHON.parent.parent),
        (ROOT / "engines" / "Fun5B" / ".venv-edit", a.EDIT_PYTHON.parent.parent),
        (ROOT / f"{_LEGACY}_cache" / "plates", a.PLATE_DIR),
    )


def legacy_remove():
    """Deleted once the moves are done: the old video model, its venv and sources, old caches."""
    return (ROOT / "checkpoints" / _LEGACY, ROOT / "engines" / "Fun5B", ROOT / "engines" / "WanAnimate2",
            ROOT / "engines" / "VideoX-Fun", ROOT / f"{_LEGACY}_cache")


def legacy_files():
    return tuple(ROOT / f".{_LEGACY}{suffix}" for suffix in (".sock", "_start.lock", "_active.lock", "-setup.lock",
                                                             "-no-auto-install"))


# The layout of the engine before it was renamed wan2 (it ran the Fun-5B video model): where an older install keeps
# what this engine still uses (legacy_moves) and the old model's parts it does not use (legacy_remove).
def migrate_layout(log=print):
    """Move an older install's files into this engine's layout and delete what it no longer uses; returns the bytes
    freed. Safe to run every start: a no-op once done. Never deletes the legacy folders while something listed in
    legacy_moves() is still inside them (a failed move keeps everything for the next try)."""
    moved_all = True
    for old, new in legacy_moves():
        if not old.exists() or not _owned(old):
            continue
        if new.exists():
            log(f"[wan2-setup] giữ {new} (đã có), bỏ qua {old}")
            continue
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old), str(new))
            log(f"[wan2-setup] chuyển {old} -> {new}")
        except OSError as e:
            moved_all = False
            log(f"[wan2-setup] không chuyển được {old}: {e}")
    freed = 0
    if moved_all:
        for path in legacy_remove():
            if path.is_symlink():
                path.unlink()
            elif path.exists() and _owned(path):
                freed += _dir_bytes(path)
                shutil.rmtree(path, ignore_errors=True)
                log(f"[wan2-setup] xoá {path}")
        for path in legacy_files():
            path.unlink(missing_ok=True)
    return freed


def _owned(path):
    """`path` really lies inside ROOT: no symlink on the way to it. A dev checkout links checkpoints/ and engines/ to
    the install's; moving through those links moved the install's FireRed, venvs and plates into the checkout."""
    try:
        rel = path.relative_to(ROOT)
    except ValueError:
        return False
    return os.path.realpath(path) == os.path.join(os.path.realpath(ROOT), str(rel))


def legacy_bytes():
    """Bytes migrate_layout() would free: the legacy folders minus what it moves out of them."""
    total = sum(_dir_bytes(p) for p in legacy_remove() if p.exists() and _owned(p))
    return max(0, total - sum(_dir_bytes(old) for old, new in legacy_moves()
                              if old.exists() and _owned(old) and not new.exists()))


def models_bytes():
    """Models of this engine on disk (checkpoints/wan2, the Wan-Animate-2 models inside it)."""
    return _dir_bytes(wan2_adapter.CKPT_DIR.resolve()) if wan2_adapter.CKPT_DIR.exists() else 0


def bytes_needed():
    """Free disk the remaining install needs: what is already there is not counted again, and what step 3 deletes
    is credited back."""
    need = max(0.0, MODELS_BYTES - models_bytes()) + WORK_BYTES
    if not wan2_adapter.PYTHON.is_file():
        need += COMFY_VENV_BYTES
    if not wan2_adapter.EDIT_PYTHON.is_file():
        need += EDIT_VENV_BYTES
    return max(WORK_BYTES, need - legacy_bytes())


def driver_reason():
    """Why the NVIDIA driver cannot run the engine (Vietnamese, for the UI), or None. An unknown version is None:
    without nvidia-smi there is no GPU either, which the VRAM checks report. Also used by
    wan2_adapter.unavailable_reason(), so a machine with an old driver never claims Wan2 jobs."""
    from core import gpu_info

    major = gpu_info.driver_major()
    if 0 < major < MIN_DRIVER_MAJOR:
        return (f"Driver NVIDIA {gpu_info.driver_version()} quá cũ, cần ≥ {MIN_DRIVER_MAJOR} cho CUDA 13 "
                "(cập nhật driver rồi khởi động lại máy).")
    return None


def gpu_reason():
    """Why this machine's GPU can never run Wan2 (no NVIDIA GPU, or under MIN_VRAM_GIB, e.g. RTX 3080 /
    3080 Ti), or None. Such a machine never downloads the models and the UI hides the engine's tab."""
    from core import gpu_info

    total = gpu_info.gpu_total_gib()
    if total <= 0:
        return "Không tìm thấy GPU NVIDIA — Wan2 không chạy được trên máy này."
    if total < wan2_adapter.MIN_VRAM_GIB:
        name = gpu_info.current_gpu_name() or "GPU"
        return f"{name} chỉ có {total:.0f} GB VRAM, Wan2 cần ~{wan2_adapter.MIN_VRAM_GIB} GB — bỏ qua cài đặt."
    return None


def gpu_supported():
    return gpu_reason() is None


def preflight():
    """(code, reason): 0 = go, 3 = this machine cannot run Wan2 (do not install), 1 = fix and retry."""
    gpu = gpu_reason()
    if gpu:
        return 3, gpu
    from core import gpu_info

    total = gpu_info.gpu_total_gib()
    driver = driver_reason()
    if driver:  # 1, not 3: an apt driver upgrade fixes it
        return 1, driver
    missing = [t for t in REQUIRED_TOOLS if not shutil.which(t)]
    if missing:
        return 1, f"Thiếu công cụ hệ thống: {', '.join(missing)} (sudo apt install git curl build-essential)."
    free = shutil.disk_usage(ROOT).free
    need = bytes_needed()
    if free < need:
        return 1, f"Không đủ dung lượng ổ đĩa: còn {free / 1e9:.0f} GB, cần ~{need / 1e9:.0f} GB cho Wan2."
    return 0, f"GPU {total:.0f} GB, ổ đĩa còn {free / 1e9:.0f} GB (cần ~{need / 1e9:.0f} GB)."


def _read(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def status():
    """What the UI shows: state is installed | running | failed | skipped | not_installed."""
    step, total, label = 0, 7, ""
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
    info = {"state": state, "step": step, "total": total, "label": label, "message": message or None,
            "downloaded_gb": None, "models_gb": round(MODELS_BYTES / 1e9, 1)}
    if state == "running" and step >= total - 1:  # the model download: show how far it got
        info["downloaded_gb"] = round(models_bytes() / 1e9, 1)
    return info


def _env():
    env = {k: os.environ[k] for k in ("HOME", "LANG", "LC_ALL", "TZ", "USER") if k in os.environ}
    env["PATH"] = f"{ROOT / 'venv' / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}"
    return env


def start():
    """Start install/setup_wan2.sh detached (no-op while it already runs). Returns status()."""
    if not running():
        LOG.parent.mkdir(parents=True, exist_ok=True)
        RESULT.unlink(missing_ok=True)
        with open(LOG, "a") as log:
            log.write(f"\n===== Wan2 setup started {time.strftime('%F %T')} =====\n")
            log.flush()
            subprocess.Popen(["bash", str(SCRIPT)], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True, env=_env())
        for _ in range(20):  # until the script took its lock, so status() says "running"
            if running():
                break
            time.sleep(0.1)
    return status()


def auto_start():
    """Backend start-up hook: install Wan2 in the background when it is missing and this machine
    can run it. Never raises: a failed check must not stop the app from starting."""
    try:
        if running():
            return
        # An older install's layout first: FireRed and the plates move, the old model goes. Never in a git checkout
        # (a developer's tree, its checkpoints/ and engines/ link to an install's).
        freed = 0 if (ROOT / ".git").exists() else migrate_layout()
        if freed:
            print(f"[wan2-setup] old engine layout migrated, {freed / 1e9:.1f} GB freed", flush=True)
        if installed():
            return
        if PAUSED.exists():  # removed on purpose (disk space), see PAUSED
            print(f"[wan2-setup] engine missing, auto install paused ({PAUSED.name})", flush=True)
            return
        code, reason = preflight()
        if code == 3:  # never going to run here: remember why, do not download 58GB
            RESULT.parent.mkdir(parents=True, exist_ok=True)
            RESULT.write_text(f"skipped|{reason}\n", encoding="utf-8")
            return
        print(f"[wan2-setup] engine missing — installing in the background ({reason})", flush=True)
        start()
    except Exception as e:  # noqa: BLE001
        print(f"[wan2-setup] auto start failed: {e}", flush=True)


def verify():
    """Setup script's final check: every file the adapter needs, FireRed included."""
    missing = wan2_adapter.missing_files()
    if not wan2_adapter.plate_available():
        missing.append("FireRed (checkpoints/wan2/firered-image-edit, engines/Wan2/.venv-edit)")
    if not wan2_adapter.face_lock_available():
        missing.append("checkpoints/wan2/faceswap/inswapper_128.onnx (giữ khuôn mặt)")
    if missing:
        print("Wan2 vẫn thiếu:\n  - " + "\n  - ".join(missing))
        return 1
    print("Wan2: đủ file.")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "preflight":
        code, reason = preflight()
        print(reason)
        sys.exit(code)
    if cmd == "verify":
        sys.exit(verify())
    if cmd == "migrate":
        freed = migrate_layout()
        print(f"migrated ({freed / 1e9:.1f} GB freed)")
        sys.exit(0)
    print(__doc__)
    sys.exit(2)
