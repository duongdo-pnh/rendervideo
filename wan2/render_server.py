"""Persistent character-animation render server (engine key "wan2") for the rendervideo queue.

FireRed paints the person out of the reference (clean plate, cached per picture), Wan-Animate-2 (Distilled int8,
through a ComfyUI child process) animates the reference with the driving video's motion on a person-centric crop,
and the crop is composited back onto the 720x1280 plate with RVM (wan2.crop). The face swap runs afterwards
in core/render_job.py, as before.

Runs in engines/Wan2/.venv with cwd = the app root, spawned by wan2_adapter._ensure_server(). Owns the
ComfyUI child (same process group: stopping the server stops it), the RVM matting model and the DWPose detector.
ComfyUI is stopped while FireRed paints (it needs ~19GB) and started again afterwards.

Protocol over a UNIX socket, one JSON object per line:
  -> {"op": "status"}                      <- {"ok": true, "loaded": .., "busy": .., "vram_mb": ..}
  -> {"op": "render", "job_id": .., "image": .., "video": .., "out": .., "preset": "natural",
      "seed": 42, "keep_background": true, "auto_background": true, "background": null,
      "table_line": null, "person_box": null, "sharp_hands": true}
  person_box: [x0, y0, x1, y1] fractions of the 5:9 frame (null = the whole picture): only the person inside it is
  animated, everything outside (a mannequin, a statue, other people) stays as in the picture.
  <- {"event": "progress", "stage": "load|plate|pose|render", "progress": 0.42, "message": ".."}  (many)
  <- {"event": "done", "frames": 901}  or  {"event": "error", "message": "..", "retryable": false}
A render is cancelled when its client sends {"op": "cancel"} or simply disconnects (core/render_job.py
killed by queue_worker on a user cancel): checked between frames and segments, and a running ComfyUI prompt is
interrupted.
"""
if __name__ == "__main__":  # chạy trực tiếp: import package từ gốc repo, không từ thư mục wan2/
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path[0] = str(_Path(__file__).resolve().parents[1])

import atexit
import ctypes
import gc
import json
import os
import shutil
import signal
import socket
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))
SOCKET_PATH = Path(os.environ.get("WAN2_SOCKET", str(APP_ROOT / ".wan2.sock")))

import numpy as np  # noqa: E402
import torch  # noqa: E402
from PIL import Image  # noqa: E402

from wan2 import config  # noqa: E402
from wan2 import plate as clean_plate  # noqa: E402
from wan2 import crop as X  # noqa: E402
from wan2 import graph as G  # noqa: E402
from wan2.comfy import ComfyClient, ComfyError, ComfyGraphError, ComfyInterrupted, ComfyProcess  # noqa: E402

COMFY_DIR = Path(os.environ.get("WAN2_COMFY_DIR") or config.COMFY_DIR)
MODEL_DIR = Path(os.environ.get("WAN2_MODEL_DIR") or config.MODEL_DIR)
COMFY_WORK = Path(os.environ.get("WAN2_COMFY_WORK") or config.COMFY_WORK_DIR)
COMFY_LOG = Path(os.environ.get("WAN2_COMFY_LOG") or APP_ROOT / "logs" / "wan2_comfy.log")
COMFY_PORT = int(os.environ.get("WAN2_COMFY_PORT") or config.COMFY_PORT)
RENDER_SHARE = 0.9  # progress: sampling up to here, the composite after

_LIBC = ctypes.CDLL("libc.so.6")
STATE = {"comfy": None, "client": None, "matting": None, "detector": None}
RENDER_LOCK = threading.Lock()  # one render at a time
BUSY = {"job_id": None}


Cancelled = X.Cancelled


def _log(msg):
    print(f"[wan2-server] {msg}", flush=True)


def _release():
    gc.collect()
    torch.cuda.empty_cache()
    _LIBC.malloc_trim(0)  # hand freed frame buffers back to the OS


def _comfy():
    if STATE["comfy"] is None:
        STATE["comfy"] = ComfyProcess(sys.executable, COMFY_DIR, COMFY_PORT, MODEL_DIR, COMFY_WORK, COMFY_LOG)
        STATE["client"] = ComfyClient(COMFY_PORT)
    return STATE["comfy"]


def _ensure_comfy(emit):
    comfy = _comfy()
    if not comfy.alive():
        emit("load", 0.0, "Đang khởi động Wan-Animate-2 (ComfyUI)…")
        tic = time.time()
        comfy.start()
        _log(f"ComfyUI up in {time.time() - tic:.0f}s (port {COMFY_PORT})")


def _load(emit):
    _ensure_comfy(emit)
    if STATE["matting"] is None:
        STATE["matting"] = X.rvm_matting()
    if STATE["detector"] is None:
        from wan2.dwpose import PoseDetector

        STATE["detector"] = PoseDetector()


def _plate(req, image, ref720, emit, cancelled):
    """The 720x1280 clean plate: the uploaded background as it is; else FireRed's picture (cached per reference,
    painted on a miss with ComfyUI stopped, ~8.5 min); else, or when FireRed fails, LaMa."""
    matting, person = STATE["matting"], X.person_box(req.get("person_box"))
    if req.get("background"):
        emit("plate", 0.0, "Dùng nền sạch đã tải lên")
        return X.make_plate(ref720, matting, background=Image.open(req["background"]).convert("RGB"))
    if req.get("auto_background", True) and clean_plate.available():
        ref640 = X.fit_render(image)
        raw = clean_plate.cached(ref640)
        if raw is None:
            emit("plate", 0.0, "Đang vẽ nền sạch bằng FireRed (lần đầu với ảnh này, ~8 phút)…")
            _comfy().stop()  # FireRed needs ~19GB
            _release()
            try:
                raw = clean_plate.make(ref640, cancel=cancelled, source_name=Path(req["image"]).name)
            except clean_plate.EditCancelled:
                raise Cancelled from None
            except Exception as e:  # noqa: BLE001 - LaMa paints the person out instead
                _log(f"clean plate failed, using LaMa: {e!r}")
                emit("plate", 0.0, f"Vẽ nền sạch lỗi, dùng LaMa: {e}")
                raw = None
            finally:
                _release()
        else:
            emit("plate", 0.0, "Dùng lại nền sạch đã lưu")
        if raw is not None:
            return X.make_plate(ref720, matting, raw=raw, person=person)
    else:
        emit("plate", 0.0, "Xoá người khỏi nền bằng LaMa")
    return X.make_plate(ref720, matting, table_line=req.get("table_line"), person=person)


def _prepare(req, image, ref720, plate, job_in, cancelled):
    """Write the model's inputs into `job_in`: the reference crop (arms painted out) and each segment's driver crop.
    Returns (box, (W, H), segments)."""
    video = req["video"]
    total = X.count_driver_frames(video)
    if total < 1:
        raise ValueError("Không đọc được khung hình nào từ video mẫu.")
    segs = G.segments(total)
    matting, detector = STATE["matting"], STATE["detector"]
    person = X.person_box(req.get("person_box"))
    if plate is not None:
        drv_box = X.driver_box(matting, X.driver_frames(video), cancelled)
        if cancelled():
            raise Cancelled
        ref_box = X.reference_box(matting, ref720, person)
        if ref_box is None:
            raise ValueError("Không tìm thấy người trong khung nhân vật đã chọn." if person
                             else "Không tìm thấy người trong ảnh nhân vật.")
        ref640 = X.fit_render(image)
        wanted = set(X.EYE_FRAMES)
        samples = [f for i, f in zip(range(max(wanted) + 1), X.driver_frames(video)) if i in wanted]
        sim = X.eye_similarity(detector, ref640, samples, person)
        if sim is None:
            _log("no eyes found: aligning by the person's box")
            sim = X.person_similarity(drv_box, X.to_render(ref_box))
        s, tx, ty = sim
        box = X.crop_box(s, tx, ty, drv_box, ref_box)
        # the reference's spread arms painted out of what the model draws from (hers, not a mannequin's)
        region = X.box_px(person, (X.RENDER_W, X.RENDER_H))
        pose = detector(ref640) if region is None else detector(ref640, region=region)
        model_ref = X.hide_arms(ref720, plate, pose) if pose is not None else ref720
        size = (box[2], box[3])
    else:  # the model draws the whole frame, its own background
        s, tx, ty = 1.0, 0.0, 0.0
        box = X.FULL_BOX
        model_ref, size = ref720, (X.FULL_W, X.FULL_H)
    _log(f"crop box {box} size {size} similarity s={s:.3f} t=({tx:.1f},{ty:.1f}) frames {total} segments {len(segs)}")
    X.write_reference(job_in / "ref.png", model_ref, box, size=size)
    pending = {seg["seg"]: [] for seg in segs}
    for i, frame in enumerate(X.driver_frames(video)):
        if i % 16 == 0 and cancelled():
            raise Cancelled
        for seg in segs:
            if seg["start"] <= i < seg["start"] + seg["length"]:
                pending[seg["seg"]].append(frame)
                if len(pending[seg["seg"]]) == seg["length"]:
                    X.write_driver_segment(job_in / f"drive_{seg['seg']:03d}.mp4", pending.pop(seg["seg"]), box,
                                           s, tx, ty, size=size)
    for k, frames in pending.items():  # the last segment runs past the clip's end (4k+1 padding)
        if frames:
            X.write_driver_segment(job_in / f"drive_{k:03d}.mp4", frames, box, s, tx, ty, size=size)
    return box, size, segs


def _alpha(frame):
    """RVM's alpha (HxWx1) of one frame on its own; the recurrent state of a video being matted is kept."""
    matting, rec = STATE["matting"], STATE["matting"].rec
    matting.reset()
    try:
        for _ in range(X.SETTLE):
            _, alpha = matting(frame)
        return alpha
    finally:
        matting.rec = rec


def _sample(req, segs, size, job, emit, cancelled, steps, look=None):
    """Run the segments through ComfyUI in order; returns the kept frames' paths (output dir) in order."""
    client = STATE["client"]
    out_root, kept, cont, steady = COMFY_WORK / "output", [], None, None
    seed = int(req.get("seed", config.DEFAULT_SEED))
    total_steps = len(segs) * steps
    for seg in segs:
        if cancelled():
            raise Cancelled
        prompt = G.build_prompt(f"{job}/ref.png", f"{job}/drive_{seg['seg']:03d}.mp4", size[0], size[1],
                                seg["length"], seg["offset"], cont, seed + seg["seg"], steps,
                                f"{job}/s{seg['seg']:03d}")
        base = seg["seg"] * steps

        def on_step(value, maximum, base=base):
            emit("render", RENDER_SHARE * min((base + value) / total_steps, 0.999), None)

        pid = client.submit(prompt, client_id=str(uuid.uuid4()))
        client.wait(pid, cancelled, on_step=on_step, node=G.SAMPLER_NODE)
        files = [out_root / f for f in client.output_images(pid)]
        keep = (files[1:] if seg["cont"] else files)[: seg["new"]]
        if not keep:
            raise ComfyError(f"segment {seg['seg']}: ComfyUI saved no frames")
        last = COMFY_WORK / "input" / job / f"last_{seg['seg']:03d}.png"
        frame = np.asarray(Image.open(keep[-1]).convert("RGB"))
        alpha = _alpha(frame)
        steady = steady or X.Steady(frame, alpha, look)  # later segments start at the first one's look, see Steady
        Image.fromarray(steady(frame, alpha)).save(last)
        cont = f"{job}/last_{seg['seg']:03d}.png"
        kept.extend(keep)
        emit("render", RENDER_SHARE * (base + steps) / total_steps, None)
        _log(f"segment {seg['seg'] + 1}/{len(segs)}: {len(kept)} frames")
    return kept


def _render(req, emit, cancelled):
    preset_key = req.get("preset") or "natural"
    if preset_key not in G.PRESET_STEPS:
        raise ValueError(f"preset không hợp lệ: {preset_key!r}")
    steps = G.PRESET_STEPS[preset_key]
    image = Image.open(req["image"]).convert("RGB")
    ref720 = X.fit_out(image)
    keep_background = bool(req.get("keep_background", True))
    job = f"job_{req.get('job_id') or uuid.uuid4().hex[:8]}"
    job_in, job_out = COMFY_WORK / "input" / job, COMFY_WORK / "output" / job
    shutil.rmtree(job_in, ignore_errors=True)
    shutil.rmtree(job_out, ignore_errors=True)
    job_in.mkdir(parents=True)
    try:
        _load(emit)
        plate = _plate(req, image, ref720, emit, cancelled) if keep_background else None
        if cancelled():
            raise Cancelled
        emit("pose", 0.0, "Đang căn khung nhân vật theo video mẫu…")
        box, size, segs = _prepare(req, image, ref720, plate, job_in, cancelled)
        person = X.person_box(req.get("person_box"))
        look = X.reference_look(STATE["matting"], ref720, box, size, person)  # her colour in the picture, see X.Look
        _release()
        _ensure_comfy(emit)  # stopped while FireRed painted
        emit("render", 0.0, "Đang render…")
        kept = _sample(req, segs, size, job, emit, cancelled, steps, look)
        STATE["client"].free()  # the composite and the face swap need the GPU memory
        n = len(kept)

        def frames():
            compositor = X.Compositor(plate, ref720, box, STATE["matting"], req.get("table_line"), person) \
                if plate is not None else None
            for i, path in enumerate(kept):
                if i % 16 == 0:
                    if cancelled():
                        raise Cancelled
                    emit("render", RENDER_SHARE + (1 - RENDER_SHARE) * i / n, None)
                img = np.asarray(Image.open(path).convert("RGB"))
                if compositor is not None:
                    yield compositor.frame(img, look)
                else:
                    yield X.upscale(img)

        X.write_video(frames(), req["out"])
        return n
    except BaseException:
        if os.path.exists(req["out"]):
            os.remove(req["out"])
        raise
    finally:
        shutil.rmtree(job_in, ignore_errors=True)
        shutil.rmtree(job_out, ignore_errors=True)
        _release()


def _send(conn, obj):
    conn.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))


def _handle_render(conn, req, rest):
    cancel = threading.Event()

    def watch():  # a "cancel" line or the client going away (render_job killed) cancels the render
        buf = rest
        try:
            while not cancel.is_set():
                if b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if json.loads(line or b"{}").get("op") == "cancel":
                        break
                    continue
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
        except (OSError, ValueError):
            pass
        cancel.set()

    last = {"t": 0.0, "stage": None}

    def emit(stage, progress, message):
        now = time.monotonic()
        if message is None and stage == last["stage"] and now - last["t"] < 3:
            return  # step progress: at most one line every 3s
        last.update(t=now, stage=stage)
        try:
            _send(conn, {"event": "progress", "stage": stage, "progress": round(progress, 4), "message": message})
        except OSError:
            cancel.set()

    if not RENDER_LOCK.acquire(blocking=False):
        _send(conn, {"event": "error", "message": f"server đang render job #{BUSY['job_id']}", "retryable": True,
                     "busy": True})
        return
    threading.Thread(target=watch, daemon=True).start()
    BUSY["job_id"] = req.get("job_id")
    tic = time.time()
    try:
        if req.get("sharp_hands") is not None:
            _log("sharp_hands is accepted and ignored (Wan-Animate-2 draws fast hands solid)")
        _log(f"job #{req.get('job_id')} start preset={req.get('preset')} keep_bg={req.get('keep_background')}")
        frames = _render(req, emit, cancel.is_set)
        _log(f"job #{req.get('job_id')} done: {frames} frames in {time.time() - tic:.0f}s")
        _try_send(conn, {"event": "done", "frames": frames})
    except (Cancelled, ComfyInterrupted, clean_plate.EditCancelled):
        _log(f"job #{req.get('job_id')} cancelled after {time.time() - tic:.0f}s")
        _try_send(conn, {"event": "error", "message": "cancelled", "cancelled": True, "retryable": False})
    except (ValueError, ComfyGraphError) as e:  # no person in the image/video, bad preset or graph: no retry
        _log(f"job #{req.get('job_id')} rejected: {e}")
        _try_send(conn, {"event": "error", "message": str(e), "retryable": False})
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        message = f"{type(e).__name__}: {e}"
        _try_send(conn, {"event": "error", "message": message, "retryable": True,
                         "cuda": isinstance(e, (torch.OutOfMemoryError, ComfyError)) or "CUDA" in message
                         or "out of memory" in message.lower()})
    finally:
        BUSY["job_id"] = None
        RENDER_LOCK.release()


def _try_send(conn, obj):
    try:
        _send(conn, obj)
    except OSError:
        pass


def _handle(conn):
    with conn:
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(65536)
            if not chunk:
                return
            buf += chunk
        line, rest = buf.split(b"\n", 1)
        try:
            req = json.loads(line)
        except ValueError:
            _try_send(conn, {"ok": False, "error": "bad json"})
            return
        op = req.get("op")
        if op == "status":
            free, total = torch.cuda.mem_get_info() if torch.cuda.is_available() else (0, 0)
            comfy = STATE["comfy"]
            _try_send(conn, {"ok": True, "loaded": bool(comfy and comfy.alive()), "busy": BUSY["job_id"] is not None,
                             "job_id": BUSY["job_id"], "pid": os.getpid(),
                             "vram_mb": round((total - free) / 2**20),
                             "gpu_free_mb": round(free / 2**20), "gpu_total_mb": round(total / 2**20)})
        elif op == "render":
            _handle_render(conn, req, rest)
        else:
            _try_send(conn, {"ok": False, "error": f"unknown op {op!r}"})


def _socket_is_live():
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(SOCKET_PATH))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _shutdown(*_):
    comfy = STATE.get("comfy")
    if comfy is not None:
        try:
            comfy.stop()
        except Exception:  # noqa: BLE001
            pass


def main():
    if _socket_is_live():  # another server already owns the GPU models: leave it alone
        _log(f"already running on {SOCKET_PATH}; exiting")
        return
    if SOCKET_PATH.exists():
        SOCKET_PATH.unlink()
    atexit.register(_shutdown)
    signal.signal(signal.SIGTERM, lambda *a: (_shutdown(), os._exit(0)))
    # Start ComfyUI and the small models before listening: a status probe never reports a server that cannot render.
    _load(lambda *a: None)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(SOCKET_PATH))
    server.listen(8)
    _log(f"listening {SOCKET_PATH} pid={os.getpid()}")
    while True:
        conn, _ = server.accept()
        threading.Thread(target=_handle, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
