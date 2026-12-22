"""Adapter between the render queue and the persistent character-animation server (wan2/render_server.py;
engine key "wan2": FireRed clean plate + Wan-Animate-2 through ComfyUI).

Mirrors musetalk_engine/adapter.py: core/render_job.py calls render() in-process (main venv); the server runs
in engines/Wan2/.venv, owns a ComfyUI child process (same process group), is started lazily
on the first job and stays resident. It is stopped (server and ComfyUI) — never its models deleted —
when a MuseTalk/LatentSync job needs the GPU (ensure_stopped()), and started again by the next job.
FireRed still runs in engines/Wan2/.venv-edit.
"""
import contextlib
import fcntl
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE_ROOT = Path(os.environ.get("WAN2_ENGINE_DIR") or ROOT / "engines" / "Wan2")
PYTHON = ENGINE_ROOT / ".venv" / "bin" / "python"  # the server's (and ComfyUI's) interpreter
EDIT_PYTHON = ENGINE_ROOT / ".venv-edit" / "bin" / "python"  # FireRed's
COMFY_DIR = ENGINE_ROOT / "ComfyUI"
SERVER_SCRIPT = ROOT / "wan2" / "render_server.py"
# Before the code moved into packages the server lived at the repo root; a machine that just updated may still run it.
LEGACY_SERVER_SCRIPT = ROOT / "wan2_render_server.py"
CKPT_DIR = ROOT / "checkpoints" / "wan2"
MODEL_DIR = Path(os.environ.get("WAN2_MODEL_DIR") or CKPT_DIR / "wan-animate-2")
CACHE_DIR = ROOT / "wan2_cache"
COMFY_WORK = CACHE_DIR / "comfy"
COMFY_PORT = int(os.environ.get("WAN2_COMFY_PORT", "8189"))  # 127.0.0.1 only
PLATE_DIR = CACHE_DIR / "plates"
SOCKET_PATH = ROOT / ".wan2.sock"
SERVER_START_LOCK = ROOT / ".wan2_start.lock"
# Wan2 renders hold ACTIVE_LOCK shared; paused() takes it exclusive to stop the server
# between renders, never during one.
ACTIVE_LOCK = ROOT / ".wan2_active.lock"
SERVER_LOG = ROOT / "logs" / "wan2_server.log"
COMFY_LOG = ROOT / "logs" / "wan2_comfy.log"
REQUIRED_FILES = (
    SERVER_SCRIPT,
    COMFY_DIR / "main.py",
    COMFY_DIR / "comfy_extras" / "nodes_wan.py",
    MODEL_DIR / "diffusion_models" / "wan_animate_2_distill_int8_convrot.safetensors",
    MODEL_DIR / "text_encoders" / "umt5_xxl_fp8_e4m3fn_scaled.safetensors",
    MODEL_DIR / "clip_vision" / "clip_vision_h.safetensors",
    MODEL_DIR / "vae" / "Wan2_1_VAE_bf16.safetensors",
    CKPT_DIR / "dwpose" / "yolox_l.onnx",
    CKPT_DIR / "dwpose" / "dw-ll_ucoco_384.onnx",
    CKPT_DIR / "lama" / "big-lama.pt",
    CKPT_DIR / "rvm" / "hub" / "checkpoints" / "rvm_resnet50.pth",
    CKPT_DIR / "rvm" / "hub" / "PeterL1n_RobustVideoMatting_master" / "hubconf.py",
)
FIRERED_GGUF = CKPT_DIR / "firered-image-edit" / "FireRed-Image-Edit-1.1-Q5_K_M.gguf"
MIN_VRAM_GIB = 20  # FireRed peaks at ~19GB; Wan-Animate-2 int8 (~16GB of weights + cache) validated on 24GB
START_TIMEOUT = float(os.environ.get("WAN2_START_TIMEOUT", "600"))  # ComfyUI start ~20-30s; weights load lazily
HEARTBEAT_SECONDS = 30
BUSY_WAIT_SECONDS = 600  # a cancelled render stops within a sampler step (ComfyUI /interrupt); generous ceiling
BUSY_RETRY_SECONDS = 10
MAX_RENDER_SECONDS = float(os.environ.get("WAN2_MAX_RENDER_SECONDS", str(6 * 60 * 60)))
MEMORY_MAX = os.environ.get("WAN2_MEMORY_MAX", "26G")  # server + ComfyUI (pins ~10GB) + FireRed while painting


class RenderRejected(Exception):
    """The job itself is bad (no person found, unreadable file): retrying cannot help."""


class RenderCancelled(Exception):
    pass


def missing_files():
    missing = [str(p.relative_to(ROOT)) for p in REQUIRED_FILES if not p.is_file()]
    if not PYTHON.is_file():
        missing.insert(0, str(PYTHON.relative_to(ROOT)))
    return missing


def unavailable_reason():
    """(reason, missing files): why Wan2 cannot run here, reason None when it can. Shared by
    the UI (backend/engines.py) and the engines akali_bridge declares when claiming jobs."""
    missing = missing_files()
    if missing:
        return "Chưa cài Wan2 (thiếu model hoặc môi trường Python).", missing
    reason = _driver_reason()
    if reason:
        return reason, []
    from core import gpu_info

    total = gpu_info.gpu_total_gib()
    if 0 < total < MIN_VRAM_GIB:
        return f"GPU chỉ có {total:.0f} GB VRAM, Wan2 cần ~{MIN_VRAM_GIB} GB.", []
    return None, []


def _driver_reason():
    """Why the NVIDIA driver cannot run the engine's PyTorch (CUDA 13 needs driver >= 580), or None."""
    try:
        from wan2 import installer as wan2_setup

        check = getattr(wan2_setup, "driver_reason", None)
        return check() if check else None
    except Exception:  # noqa: BLE001 - never block on a failed probe
        return None


FACE_LOCK_MODEL = CKPT_DIR / "faceswap" / "inswapper_128.onnx"


def face_lock_available():
    """inswapper_128 downloaded (wan2/faceswap.py; it also needs GFPGAN + buffalo_l, shipped with the app)."""
    return FACE_LOCK_MODEL.is_file()


def plate_available():
    """FireRed (clean background painting) installed: its weights and its own venv."""
    return FIRERED_GGUF.is_file() and EDIT_PYTHON.is_file()


def _connect(timeout=2):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    client.connect(str(SOCKET_PATH))
    return client


def server_status(timeout=2):
    """The server's status dict, or None when it is not running."""
    try:
        with _connect(timeout) as client:
            client.sendall(b'{"op": "status"}\n')
            buf = b""
            while b"\n" not in buf:
                chunk = client.recv(4096)
                if not chunk:
                    return None
                buf += chunk
        return json.loads(buf.split(b"\n", 1)[0])
    except (OSError, ValueError):
        return None


def _server_env():
    env = {k: os.environ[k] for k in ("HOME", "LANG", "LC_ALL", "TZ", "USER", "PATH") if k in os.environ}
    env.update({
        "WAN2_SOCKET": str(SOCKET_PATH),
        "PYTHONUNBUFFERED": "1",
        "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
        # glibc maps every frame-sized buffer on its own: with the adaptive default the freed
        # frames of each job stayed in the heap and the process grew by GBs per job.
        "MALLOC_MMAP_THRESHOLD_": "1048576",
        "WAN2_COMFY_DIR": str(COMFY_DIR), "WAN2_MODEL_DIR": str(MODEL_DIR),
        "WAN2_COMFY_WORK": str(COMFY_WORK), "WAN2_COMFY_LOG": str(COMFY_LOG), "WAN2_COMFY_PORT": str(COMFY_PORT),
        "PATH": f"{PYTHON.parent}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}",
    })
    return env


def _memory_capped(cmd):
    """Run under a systemd user scope with MemoryMax (an OOM kill then takes only this server,
    never the desktop or the queue worker); plain command where there is no user systemd."""
    runtime = f"/run/user/{os.getuid()}"
    if not shutil.which("systemd-run") or not os.path.isdir(runtime):
        return cmd, {}
    extra = {"XDG_RUNTIME_DIR": runtime, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus"}
    probe = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "true"],
                           env={**os.environ, **extra}, capture_output=True, timeout=15)
    if probe.returncode != 0:
        return cmd, {}
    return ["systemd-run", "--user", "--scope", "--quiet", "-p", f"MemoryMax={MEMORY_MAX}",
            "-p", "OOMPolicy=continue", "--", *cmd], extra


def _ensure_server():
    """Start the render server unless one is already listening (flock: one spawner at a time)."""
    if server_status() is not None:
        return
    with open(SERVER_START_LOCK, "a+") as start_lock:
        fcntl.flock(start_lock.fileno(), fcntl.LOCK_EX)
        if server_status() is not None:
            return
        _kill_server(reason="stale")
        SERVER_LOG.parent.mkdir(parents=True, exist_ok=True)
        log = open(SERVER_LOG, "a", buffering=1)
        cmd, extra_env = _memory_capped([str(PYTHON), "-u", str(SERVER_SCRIPT)])
        print("[wan2] starting render server (ComfyUI / Wan-Animate-2)…", flush=True)
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True, close_fds=True, env={**_server_env(), **extra_env})
        started = time.monotonic()
        while time.monotonic() - started < START_TIMEOUT:
            time.sleep(2)
            if server_status() is not None:
                print(f"[wan2] server ready in {time.monotonic() - started:.0f}s", flush=True)
                return
            if proc.poll() is not None:
                raise RuntimeError(f"Wan2 server exited (rc={proc.returncode}); see {SERVER_LOG}")
            if int(time.monotonic() - started) % HEARTBEAT_SECONDS < 2:
                print(f"[wan2] waiting for server… {time.monotonic() - started:.0f}s", flush=True)
        raise RuntimeError(f"Wan2 server did not start in {START_TIMEOUT:.0f}s; see {SERVER_LOG}")


def _server_pids():
    scripts = {str(SERVER_SCRIPT).encode(), str(LEGACY_SERVER_SCRIPT).encode()}
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            argv = entry.joinpath("cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        # The python process itself (argv[0] is the venv python), not a systemd-run wrapper.
        if len(argv) > 2 and argv[0].endswith(b"python") and scripts & set(argv[1:3]):
            pids.append(int(entry.name))
    return pids


def _comfy_pids():
    """ComfyUI processes of this install's checkout (the server's child; an orphan after a crash)."""
    main = str(COMFY_DIR / "main.py").encode()
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            argv = entry.joinpath("cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if len(argv) > 2 and argv[0].endswith(b"python") and any(a == main or a.endswith(main) for a in argv[1:3]):
            pids.append(int(entry.name))
    return pids


def _kill_server(timeout=15, reason="stop"):
    """Stop the server and its ComfyUI child; models stay on disk, the next job starts them again."""
    pids = _server_pids()
    for pid in pids:
        try:
            if os.getpgid(pid) == pid:  # its own session (start_new_session): ComfyUI and FireRed go with it
                os.killpg(pid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
            print(f"[wan2] stopped {reason} server pid={pid}", flush=True)
        except OSError:
            pass
    comfy = [pid for pid in _comfy_pids() if pid not in pids]
    for pid in comfy:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
    pids = pids + comfy
    deadline = time.monotonic() + timeout
    for pid in pids:
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(0.2)
        else:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
    if SOCKET_PATH.exists() and server_status() is None:
        SOCKET_PATH.unlink(missing_ok=True)
    return bool(pids)


def _flock_with_heartbeat(handle, mode, waiting_msg, nonblocking=False):
    try:
        fcntl.flock(handle.fileno(), mode | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        if nonblocking:
            return False
    print(waiting_msg, flush=True)
    waited = 0
    while True:
        try:
            fcntl.flock(handle.fileno(), mode | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            time.sleep(1)
            waited += 1
            if waited % HEARTBEAT_SECONDS == 0:
                print(f"{waiting_msg} ({waited}s)", flush=True)


def ensure_stopped():
    """Stop the server (and ComfyUI) before another engine renders (~16GB VRAM / 20+GB RAM).
    Waits for a running Wan2 render to finish first; no-op when the server is not running.
    The lock is released right away: queue_worker claims one job (or one MuseTalk pair) at a time,
    so no Wan2 job can start before this engine's render is over, and holding it would serialize
    a concurrent MuseTalk pair."""
    if not _server_pids() and not _comfy_pids():
        return
    with open(ACTIVE_LOCK, "a+") as active:
        _flock_with_heartbeat(active, fcntl.LOCK_EX, "[wan2] waiting for the Wan2 render to finish…")
        try:
            if _kill_server(reason="paused"):
                print("[wan2] server stopped to free the GPU; restarts on the next Wan2 job", flush=True)
        finally:
            fcntl.flock(active.fileno(), fcntl.LOCK_UN)


def stop_server():
    """Stop the server now (UI button). False when a render is running (nothing is stopped)."""
    with open(ACTIVE_LOCK, "a+") as active:
        if not _flock_with_heartbeat(active, fcntl.LOCK_EX, "", nonblocking=True):
            return False
        try:
            _kill_server(reason="manual")
            return True
        finally:
            fcntl.flock(active.fileno(), fcntl.LOCK_UN)


def _read_events(client, on_progress):
    """Yield the server's progress events to on_progress; return the final done/error event."""
    started = time.monotonic()
    buf = b""
    client.setblocking(False)
    while True:
        elapsed = time.monotonic() - started
        if elapsed > MAX_RENDER_SECONDS:
            raise TimeoutError(f"Wan2 render exceeded {MAX_RENDER_SECONDS / 3600:g} hours")
        ready, _, _ = select.select([client], [], [], HEARTBEAT_SECONDS)
        if not ready:
            print(f"[wan2] still rendering elapsed={int(elapsed)}s", flush=True)
            continue
        chunk = client.recv(65536)
        if not chunk:
            raise RuntimeError(f"Wan2 server disconnected without a result (crashed? see {SERVER_LOG}, {COMFY_LOG})")
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            event = json.loads(line)
            if event.get("event") == "progress":
                on_progress(event)
            else:
                return event


def render(job_id, image_path, video_path, output_path, preset="natural", seed=42, keep_background=True,
           auto_background=True, table_line=None, sharp_hands=True, background_path=None, on_progress=None,
           person_box=None):
    """Render one Wan2 job through the persistent server (started if needed); raises
    RenderRejected (bad input, do not retry) / RenderCancelled / RuntimeError (retryable)."""
    missing = missing_files()
    if missing:
        raise RenderRejected("Wan2 chưa cài đủ:\n  - " + "\n  - ".join(missing))
    with open(ACTIVE_LOCK, "a+") as active:
        _flock_with_heartbeat(active, fcntl.LOCK_SH, "[wan2] waiting for the server to be free…")
        _ensure_server()
        request = {
            "op": "render", "job_id": job_id,
            "image": str(Path(image_path).resolve()), "video": str(Path(video_path).resolve()),
            "out": str(Path(output_path).resolve()), "preset": preset, "seed": int(seed),
            "keep_background": bool(keep_background), "auto_background": bool(auto_background),
            "table_line": table_line, "sharp_hands": bool(sharp_hands),
            "person_box": list(person_box) if person_box else None,
            "background": str(Path(background_path).resolve()) if background_path else None,
        }
        last_message = [None]

        def progress(event):
            if event.get("message") and event["message"] != last_message[0]:
                last_message[0] = event["message"]
                print(f"[wan2] {event['message']}", flush=True)
            if event.get("stage") == "render":
                print(f"[wan2] render {event.get('progress', 0) * 100:.1f}%", flush=True)
            if on_progress:
                on_progress(event)

        # Busy = a cancelled job still winding down (its current chunk/composite): wait for it rather than fail.
        busy_until = time.monotonic() + BUSY_WAIT_SECONDS
        while True:
            client = _connect(timeout=30)
            with client:
                client.sendall((json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"))
                result = _read_events(client, progress)
            if not result.get("busy") or time.monotonic() > busy_until:
                break
            print(f"[wan2] {result.get('message')}; chờ server rảnh…", flush=True)
            time.sleep(BUSY_RETRY_SECONDS)
    if result.get("event") == "done":
        if not Path(output_path).is_file():
            raise RuntimeError(f"Wan2 server output missing: {output_path}")
        print(f"[wan2] done: {result.get('frames')} frames", flush=True)
        return result
    message = result.get("message", "unknown error")
    if result.get("cancelled"):
        raise RenderCancelled(message)
    if result.get("cuda"):
        print(f"[wan2] CUDA error; restarting the server on the next job: {message}", flush=True)
        _kill_server(reason="wedged")
    if result.get("retryable") is False:
        raise RenderRejected(message)
    raise RuntimeError(f"Wan2 server error: {message}")
