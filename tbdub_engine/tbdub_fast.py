"""Speed and lip-sync patches for TBDub inference (TaoLiveAIGC/TBDub, not upstream), shipped with the app.

Run from the TBDub checkout (tbdub_adapter does this):  cd <TBDub dir> && <TBDub venv python> tbdub_fast.py <args>
The TBDub dir is taken from TBDUB_DIR, else the working directory, and put on sys.path / PYTHONPATH
(the parallel MediaPipe workers import TBDub's preprocessing too).

- color_correction_lab on the GPU: same per-frame Lab mean/std transfer as video_utils
  (skimage sRGB/D65 formulas), in float32 torch instead of float64 skimage on one CPU core.
- ROI decode of the lower face, threaded post stages, streaming tail (decode || post || x264),
  parallel MediaPipe from one raw decode, model load overlapped with preprocessing.
- run():   inference.main() with the patches applied; use instead of `python inference.py`.
"""
import numpy as np
import torch
from PIL import Image
from pathlib import Path

_M = torch.tensor([[0.412453, 0.357580, 0.180423],
                   [0.212671, 0.715160, 0.072169],
                   [0.019334, 0.119193, 0.950227]], dtype=torch.float32)
_WHITE = torch.tensor([0.95047, 1.0, 1.08883], dtype=torch.float32)


def _rgb2lab(rgb):
    lin = torch.where(rgb > 0.04045, ((rgb + 0.055) / 1.055) ** 2.4, rgb / 12.92)
    xyz = lin @ _M.to(rgb).T / _WHITE.to(rgb)
    f = torch.where(xyz > 0.008856, xyz.clamp_min(1e-12) ** (1 / 3), 7.787 * xyz + 16 / 116)
    fx, fy, fz = f.unbind(-1)
    return torch.stack([116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)], -1)


def _lab2rgb(lab):
    L, a, b = lab.unbind(-1)
    fy = (L + 16) / 116
    fx = a / 500 + fy
    fz = (fy - b / 200).clamp_min(0)
    f = torch.stack([fx, fy, fz], -1)
    xyz = torch.where(f > 0.2068966, f ** 3, (f - 16 / 116) / 7.787) * _WHITE.to(lab)
    lin = xyz @ torch.linalg.inv(_M).to(lab).T
    lin = lin.clamp_min(0)
    rgb = torch.where(lin > 0.0031308, 1.055 * lin ** (1 / 2.4) - 0.055, 12.92 * lin)
    return rgb.clamp(0, 1)


@torch.no_grad()
def color_correction_lab_gpu(generated_video, source_video, strength=1.0, batch=32):
    if strength == 0.0:
        return generated_video
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    out = []
    for s in range(0, len(generated_video), batch):
        gen = torch.from_numpy(np.stack([np.asarray(f.convert("RGB")) for f in generated_video[s:s + batch]]))
        ref = torch.from_numpy(np.stack([np.asarray(f.convert("RGB")) for f in source_video[s:s + batch]]))
        gen = gen.to(dev, torch.float32) / 255.0
        ref = ref.to(dev, torch.float32) / 255.0
        gl, rl = _rgb2lab(gen), _rgb2lab(ref)
        gm, gs = gl.mean((1, 2), keepdim=True), gl.std((1, 2), keepdim=True, unbiased=False)
        rm, rs = rl.mean((1, 2), keepdim=True), rl.std((1, 2), keepdim=True, unbiased=False)
        corr = torch.where(gs == 0, rm.expand_as(gl), (gl - gm) * (rs / gs.clamp_min(1e-12)) + rm)
        rgb = _lab2rgb(corr)
        rgb = ((1 - strength) * gen + strength * rgb).clamp(0, 1)
        arr = (rgb * 255).to(torch.uint8).cpu().numpy()   # truncation, like .astype(np.uint8)
        out.extend(Image.fromarray(x) for x in arr)
    return out


def _patch_resident_decode():
    """Resident mode (no --cpu-offload): the 12.6 GB DiT stays on the GPU for every clip (no
    per-clip CPU<->GPU weight shuffling), but the final whole-video VAE decode does not fit next
    to it on a 24 GB card. run_inference calls load_models_to_device(["vae"]) right before that
    decode: park the DiT on the CPU there (one move), and bring it back on the next pipeline call."""
    import sys
    from diffsynth.pipelines.tbdub import TBDubPipeline

    orig_load = TBDubPipeline.load_models_to_device
    orig_call = TBDubPipeline.__call__

    def load_models_to_device(self, model_names):
        frame, callers = sys._getframe(1), set()
        for _ in range(4):                       # tolerate thin wrappers (profilers) in between
            if frame is None:
                break
            callers.add(frame.f_code.co_name)
            frame = frame.f_back
        if "run_inference" in callers and list(model_names) == ["vae"] and self.dit is not None:
            import os
            if os.environ.get("TBDUB_KEEP_DIT") != "1":
                # one-shot CLI run: the DiT is not needed after the clip loop -> free it outright
                # (no 12 s copy, no 12.6 GB of host RAM)
                self.dit = None
                torch.cuda.empty_cache()
            elif next(self.dit.parameters()).device.type == "cuda":
                self.dit.to("cpu")            # resident server: park, re-onload on the next call
                self._tbdub_fast_parked = True
                torch.cuda.empty_cache()
        return orig_load(self, model_names)

    def call(self, *a, **k):
        if getattr(self, "_tbdub_fast_parked", False):
            self.dit.to(self.device)
            self._tbdub_fast_parked = False
        import os
        acfg = os.environ.get("TBDUB_STUDENT_ACFG")
        if acfg and not k.get("cfg_merge", True):
            # Student is distilled without CFG. Re-enable audio guidance only: with ref scale 1 the
            # unconditional branch drops out and pred = pred_ref + s * (pred_ref_audio - pred_ref).
            k.update(cfg_merge=True, use_dynamic_cfg=False, ref_cfg_scale=1.0,
                     audio_cfg_scale=float(acfg))
            if os.environ.get("TBDUB_ACFG_3BRANCH") != "1" and not getattr(self, "_orig_model_fn", None):
                self._orig_model_fn = self.model_fn
                self.model_fn = _two_branch_model_fn.__get__(self)
        return orig_call(self, *a, **k)

    def _two_branch_model_fn(self, **kw):
        # cfg_merge stacks [uncond, ref, ref+audio]; with ref scale 1.0 the uncond branch has a
        # zero coefficient, so skip computing it (1/3 less DiT work) and hand back a copy of ref.
        if kw.get("context") is not None and kw["context"].shape[0] == 3:
            for name in ("ref_latents", "context", "audio_feats"):
                if kw.get(name) is not None and kw[name].shape[0] == 3:
                    kw[name] = kw[name][1:]
            out = self._orig_model_fn(**kw)
            return torch.cat([out[:1], out], 0)
        return self._orig_model_fn(**kw)


    TBDubPipeline.load_models_to_device = load_models_to_device
    TBDubPipeline.__call__ = call


def _patch_streaming_vae_decode():
    """VideoVAE38_.decode grows `out` with torch.cat on the GPU for every latent frame, so a long
    video's decoded frames (and fragmentation from the repeated cats) pile up in VRAM until a
    6.75 GiB conv3d allocation fails (~34 s of video). Same causal loop and cache, but each
    decoded piece is moved to the CPU as it is produced; the result is identical."""
    from diffsynth.models import wan_video_vae as wv

    def decode(self, z, scale):
        self.clear_cache()
        if isinstance(scale[0], torch.Tensor):
            scale = [s.to(dtype=z.dtype, device=z.device) for s in scale]
            z = z / scale[1].view(1, self.z_dim, 1, 1, 1) + scale[0].view(1, self.z_dim, 1, 1, 1)
        else:
            scale = scale.to(dtype=z.dtype, device=z.device)
            z = z / scale[1] + scale[0]
        roi = _ROI.get("lat")
        if roi is not None:   # TBDUB_DECODE_ROI: decode only these latent rows/cols
            r0, c0, c1 = roi
            z = z[:, :, :, r0:, c0:c1]
        x = self.conv2(z)
        pieces = []
        for i in range(z.shape[2]):
            self._conv_idx = [0]
            out_, self._feat_map, self._conv_idx = self.decoder(
                x[:, :, i:i + 1, :, :], feat_cache=self._feat_map, feat_idx=self._conv_idx,
                **({"first_chunk": True} if i == 0 else {}))
            pieces.append(out_.to("cpu", non_blocking=False))
            del out_
        self.clear_cache()
        return wv.unpatchify(torch.cat(pieces, 2), patch_size=2)

    wv.VideoVAE38_.decode = decode


_SHIFT = {"n": 0}   # output frames to show earlier (TBDUB_AUDIO_SHIFT compensation)


def _patch_audio_shift():
    """TBDUB_AUDIO_SHIFT=k (video frames, may be negative): frame f is driven by the audio of
    frame f-k. SyncNet measured the mouth leading the audio by 1-2 frames; k>0 delays it.
    HuBERT runs at 50 Hz = 2 feature rows per 25 fps frame."""
    import os
    k = int(round(2 * float(os.environ.get("TBDUB_AUDIO_SHIFT", "0"))))
    if not k:
        return
    from diffsynth.thirdparties.audio_processor import HubertProcessor
    orig = HubertProcessor.audio2feat   # whole-file path (the pipeline reads it from a disk cache)

    def audio2feat(self, audio_path, use_cache=False):
        f = orig(self, audio_path, use_cache=use_cache)
        if k > 0:
            return torch.cat([f[:1].repeat(k, 1, 1), f[:-k]], 0)
        return torch.cat([f[-k:], f[-1:].repeat(-k, 1, 1)], 0)

    HubertProcessor.audio2feat = audio2feat

    # Frame f was driven by the audio of f-k: show it k frames earlier so the mouth lines up
    # with the untouched output audio (drop the first k frames, hold the last one for k frames).
    if k > 0 and os.environ.get("TBDUB_SHIFT_COMPENSATE", "1") != "0":
        import inference
        orig_save = inference.save_video_with_audio
        n = k // 2
        _SHIFT["n"] = n

        def save_video_with_audio(output_video, *a, **kw):
            output_video = list(output_video)
            if len(output_video) > n:
                output_video = output_video[n:] + [output_video[-1]] * n
            return orig_save(output_video, *a, **kw)

        inference.save_video_with_audio = save_video_with_audio


def _patch_ref_mouth():
    """TBDUB_REF_MOUTH=blur[:sigma]: blur the mouth in the MODEL's reference clip only (output
    paste-back is untouched). The reference is the unmasked source face, so a carrier who is
    talking shows the model a different mouth than the new audio wants; blurring hides the old
    mouth shapes while keeping colour and position. Ellipse in aligned 512 crop coordinates."""
    import os
    spec = os.environ.get("TBDUB_REF_MOUTH", "")
    if not spec.startswith("blur"):
        return
    sigma = float(spec.split(":")[1]) if ":" in spec else 12.0
    cx, cy, ax, ay = (float(v) for v in os.environ.get("TBDUB_REF_MOUTH_ELLIPSE", "256,368,100,55").split(","))
    import numpy as np
    import cv2
    from PIL import Image
    from diffsynth.pipelines import tbdub as tbp

    yy, xx = np.mgrid[0:512, 0:512].astype(np.float32)
    d = ((xx - cx) / ax) ** 2 + ((yy - cy) / ay) ** 2
    mask = np.clip((1.3 - d) / 0.6, 0, 1)[..., None]   # 1 inside, feathered edge
    orig_call = tbp.TBDubPipeline.__call__

    def _blur(img):
        a = np.asarray(img.convert("RGB"), np.float32)
        b = cv2.GaussianBlur(a, (0, 0), sigma)
        return Image.fromarray(np.clip(a * (1 - mask) + b * mask, 0, 255).astype(np.uint8))

    def __call__(self, *args, ref_video=None, **kw):
        if isinstance(ref_video, list) and ref_video and isinstance(ref_video[0], Image.Image) \
                and ref_video[0].size == (512, 512):
            ref_video = [_blur(f) for f in ref_video]
        return orig_call(self, *args, ref_video=ref_video, **kw)

    tbp.TBDubPipeline.__call__ = __call__



# ---------------------------------------------------------------- parallel MediaPipe preprocessing
def _patch_parallel_mediapipe():
    """TBDUB_MP_WORKERS=N (default 16; 34 s clip: 8 -> 25.6 s detect, 16 -> 8.7 s, 24/32 no better): run preprocess_video_with_mediapipe's CPU worker as N
    processes over frame ranges (each still isolated from the CUDA process). Falls back to the
    original single worker on any failure."""
    import os
    workers = int(os.environ.get("TBDUB_MP_WORKERS", "16"))
    if workers <= 1:
        return
    import json, pickle, shutil, subprocess, sys, tempfile, time
    from pathlib import Path
    import imageio.v2 as imageio
    import numpy as np
    import preprocessing_mediapipe as pm
    orig = pm.preprocess_video_with_mediapipe

    def preprocess_video_with_mediapipe(video_path, model_path, report_path=None):
        started = time.perf_counter()
        procs = []
        try:
            with imageio.get_reader(video_path) as reader:
                meta = reader.get_meta_data()
                h, w = np.asarray(reader.get_data(0)).shape[:2]   # as decoded (after any rotation)
            fps = float(meta.get("fps", 25.0))
            if not np.isfinite(fps) or fps <= 0:
                return orig(video_path, model_path, report_path)
            model_path = str(Path(model_path).expanduser().resolve())
            here = str(Path(__file__).resolve().parent)
            threads = "1"   # MediaPipe/TFLite runs 2x faster per frame single-threaded on one core
            env = dict(os.environ, CUDA_VISIBLE_DEVICES="", TBDUB_MP_WORKERS="1", OMP_NUM_THREADS=threads,
                       OPENBLAS_NUM_THREADS=threads, MKL_NUM_THREADS=threads, TBDUB_MP_THREADS=threads)
            cpus = sorted(os.sched_getaffinity(0))
            # one logical CPU per physical core first (hyperthread siblings last)
            def _core(c):
                try:
                    base = f"/sys/devices/system/cpu/cpu{c}/topology/"
                    return (int(open(base + "physical_package_id").read()), int(open(base + "core_id").read()))
                except OSError:
                    return (0, c)
            seen, firsts, siblings = set(), [], []
            for c in cpus:
                (siblings if _core(c) in seen else firsts).append(c)
                seen.add(_core(c))
            cpus = firsts + siblings
            shm = "/dev/shm" if os.path.isdir("/dev/shm") else None
            n_est = int(float(meta.get("duration") or 0) * fps * 1.05) + 16
            need = n_est * w * h * 3
            free = shutil.disk_usage(shm or tempfile.gettempdir()).free
            if not meta.get("duration") or need > min(8 << 30, free // 2):
                print(f"[tbdub_fast] {need >> 20} MiB of frames is too big for the shared buffer; "
                      "serial MediaPipe", flush=True)
                return orig(video_path, model_path, report_path)
            with tempfile.TemporaryDirectory(prefix="tbdub-mp-", dir=shm) as tmp:
                # decode once, straight into a raw buffer (same ffmpeg binary and rgb24 output as
                # imageio's reader, so the frames are identical); workers read their frame range
                # from it, and the PIL frames the rest of TBDub uses are copied out of it
                frames_path = os.path.join(tmp, "frames.u8")
                import imageio_ffmpeg
                subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-filter_threads", "8", "-i", str(video_path),
                                "-map", "0:v:0", "-pix_fmt", "rgb24", "-vcodec", "rawvideo", "-f", "rawvideo",
                                "-y", frames_path], check=True, stdin=subprocess.DEVNULL)
                n = os.path.getsize(frames_path) // (w * h * 3)
                if n < 4 * workers:
                    return orig(video_path, model_path, report_path)
                if os.path.getsize(frames_path) != n * w * h * 3:
                    raise RuntimeError("raw frame buffer size is not a whole number of frames")
                shape = (n, h, w, 3)
                t_decode = time.perf_counter()
                # PIL frames for the rest of TBDub, made BEFORE the workers start (1.6 s alone,
                # 20 s when it competes with them for memory bandwidth)
                buf = np.memmap(frames_path, dtype=np.uint8, mode="r", shape=shape)
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(4) as ex:
                    frames = list(ex.map(lambda i: Image.frombuffer("RGB", (w, h), buf[i], "raw", "RGB", 0, 1),
                                         range(n)))
                del buf
                t_shm = time.perf_counter()
                bounds = [n * i // workers for i in range(workers + 1)]
                for i in range(workers):
                    out = os.path.join(tmp, f"{i}.pkl")
                    cmd = [sys.executable, str(Path(__file__).resolve().parent / "tbdub_mp_worker.py"), frames_path,
                           "x".join(map(str, shape)), model_path, str(bounds[i]), str(bounds[i + 1]), out]
                    wenv = dict(env, TBDUB_MP_CORES=str(cpus[i % len(cpus)]))
                    procs.append((subprocess.Popen(cmd, env=wenv, cwd=here, stdout=subprocess.DEVNULL), out))
                landmarks, rows = [], []
                for proc, out in procs:
                    if proc.wait() != 0:
                        raise RuntimeError(f"MediaPipe segment worker exited {proc.returncode}")
                    with open(out, "rb") as fh:
                        seg_landmarks, seg_rows = pickle.load(fh)
                    landmarks += seg_landmarks
                    rows += seg_rows
            if len(landmarks) != n:
                raise RuntimeError(f"segments returned {len(landmarks)} of {n} frames")
        except Exception as exc:  # noqa: BLE001
            for proc, _ in procs:
                if proc.poll() is None:
                    proc.kill()
            print(f"[tbdub_fast] parallel MediaPipe failed ({exc}); running the original worker", flush=True)
            return orig(video_path, model_path, report_path)
        t_workers = time.perf_counter()
        points, interpolated = pm.fill_short_gaps(landmarks, max_gap_frames=max(1, round(fps * 0.4)))
        width, height = frames[0].size
        boxes = pm.build_face_bbox_from_landmarks(points, width, height)
        boxes, case_flag = pm.process_bbox(boxes, width, height, force_fix=False)
        from concurrent.futures import ThreadPoolExecutor  # PIL crop/resize releases the GIL
        step = max(1, n // 16)
        with ThreadPoolExecutor(16) as ex:
            parts = ex.map(lambda i: pm.crop_and_resize_frames(frames[i:i + step], boxes[i:i + step]),
                           range(0, n, step))
            crops = [c for part in parts for c in part]
        detected = sum(r["detected_faces"] > 0 for r in rows)
        print(f"[MediaPipe] detected={detected}/{n}, landmarks={sum(p is not None for p in landmarks)}/{n}, "
              f"interpolated={len(interpolated)}, crop_mode={case_flag} ({workers} workers: decode "
              f"{t_decode - started:.1f}s, to PIL {t_shm - t_decode:.1f}s, detect {t_workers - t_shm:.1f}s, "
              f"crop {time.perf_counter() - t_workers:.1f}s)", flush=True)
        if report_path:
            target = Path(report_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps({"success": True, "frames": n, "frame_diagnostics": rows,
                                          "interpolated_frames": interpolated, "crop_mode": case_flag,
                                          "bboxes": boxes, "execution": f"parallel_cpu_{workers}"}, indent=2))
        return frames, crops, boxes, case_flag

    pm.preprocess_video_with_mediapipe = preprocess_video_with_mediapipe



def _patch_low_vram():
    """Cards under 20 GB (TBDUB_VRAM_LIMIT = GiB, set by tbdub_adapter): the bf16 DiT (12.6 GB) and the VAE stay in
    system RAM and DiffSynth's own VRAM management moves them layer by layer: a layer used while the device has
    less than TBDUB_VRAM_LIMIT GiB in use is kept on the GPU, the rest is copied up for each forward and dropped.
    Same weights, dtype and maths as the resident mode. --cpu-offload (HuBERT back to the CPU) goes with it."""
    import os
    limit = os.environ.get("TBDUB_VRAM_LIMIT")
    if not limit:
        return
    limit = float(limit)
    from diffsynth.pipelines.tbdub import TBDubPipeline
    orig = TBDubPipeline.from_pretrained

    def from_pretrained(*a, model_configs=(), device="cuda", vram_limit=None, **kw):
        for cfg in model_configs:
            cfg.offload_device = cfg.onload_device = "cpu"
            cfg.preparing_device = cfg.computation_device = device
            cfg.offload_dtype = cfg.onload_dtype = cfg.preparing_dtype = cfg.computation_dtype = torch.bfloat16
        print(f"[tbdub_fast] low-VRAM mode: DiT/VAE in system RAM, up to {limit:g} GiB resident on the GPU",
              flush=True)
        return orig(*a, model_configs=list(model_configs), device=device, vram_limit=limit, **kw)

    TBDubPipeline.from_pretrained = staticmethod(from_pretrained)


def _patch_overlap_model_load():
    """Load the models on a background thread while face preprocessing (CPU subprocesses) runs.
    TBDUB_OVERLAP_LOAD=0 disables."""
    import os
    if os.environ.get("TBDUB_OVERLAP_LOAD", "1") == "0":
        return
    import threading
    import inference
    orig_pre, orig_build = inference.preprocess_inputs, inference.build_pipeline
    state = {}

    def _load(args):
        try:
            state["result"] = orig_build(args)
        except BaseException as exc:  # noqa: BLE001  (re-raised on the main thread)
            state["error"] = exc

    def preprocess_inputs(video_path, audio_path, args):
        if not getattr(args, "preprocess_only", False) and "thread" not in state:
            state["args"] = args
            state["thread"] = threading.Thread(target=_load, args=(args,), daemon=True)
            state["thread"].start()
        return orig_pre(video_path, audio_path, args)

    def build_pipeline(args):
        thread = state.get("thread")
        if thread is None or state.get("args") is not args:
            return orig_build(args)
        thread.join()
        if "error" in state:
            raise state["error"]
        return state["result"]

    inference.preprocess_inputs = preprocess_inputs
    inference.build_pipeline = build_pipeline


def _patch_save_preset():
    """TBDUB_SAVE_PRESET (default veryfast): x264 preset of TBDub's own CRF-10 output encode
    (upstream: medium). The file is an intermediate; the render app re-encodes it."""
    import os
    preset = os.environ.get("TBDUB_SAVE_PRESET", "veryfast")
    if preset == "medium":
        return
    import video_utils
    real = video_utils.imageio

    class _Proxy:
        def __getattr__(self, name):
            return getattr(real, name)

        @staticmethod
        def mimsave(*a, **kw):
            params = list(kw.get("ffmpeg_params") or [])
            if "-preset" in params:
                params[params.index("-preset") + 1] = preset
                kw["ffmpeg_params"] = params
            return real.mimsave(*a, **kw)

    video_utils.imageio = _Proxy()


# --- ROI decode -------------------------------------------------------------------------------
_ROI = {}


def _roi_mask(h, w, seam, side, device):
    """Composite weight of the generated face in full-crop pixel coords: 0 above seam[0], smooth
    ramp to 1 at seam[1]; horizontally 0 outside side[0]/side[3], ramps over side[0..1] and
    side[2..3]."""
    ys = torch.arange(h, device=device, dtype=torch.float32)
    xs = torch.arange(w, device=device, dtype=torch.float32)
    def ramp(v, a, b):
        t = ((v - a) / max(b - a, 1)).clamp(0, 1)
        return t * t * (3 - 2 * t)
    my = ramp(ys, *seam)
    mx = ramp(xs, side[0], side[1]) * (1 - ramp(xs, side[2], side[3]))
    return my[:, None] * mx[None, :]


@torch.no_grad()
def color_correction_roi(generated_video, source_video, strength=1.0, batch=32):
    """color_correction_lab_gpu for ROI-decoded frames: Lab statistics are matched against the
    same region of the source crop, then the corrected region is blended onto the source crop
    with the seam mask. Full-size frames go to color_correction_lab_gpu unchanged."""
    if not generated_video or generated_video[0].size == source_video[0].size or "px" not in _ROI:
        return color_correction_lab_gpu(generated_video, source_video, strength, batch)
    y0, x0 = _ROI["px"]
    gw, gh = generated_video[0].size
    W, H = source_video[0].size
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    mask = _roi_mask(H, W, _ROI["seam"], _ROI["side"], dev)[y0:y0 + gh, x0:x0 + gw, None]
    out = []
    for s in range(0, len(generated_video), batch):
        gen = torch.from_numpy(np.stack([np.asarray(f.convert("RGB")) for f in generated_video[s:s + batch]]))
        full = torch.from_numpy(np.stack([np.asarray(f.convert("RGB")) for f in source_video[s:s + batch]]))
        gen = gen.to(dev, torch.float32) / 255.0
        full = full.to(dev, torch.float32) / 255.0
        ref = full[:, y0:y0 + gh, x0:x0 + gw]
        if strength:
            gl, rl = _rgb2lab(gen), _rgb2lab(ref)
            gm, gs = gl.mean((1, 2), keepdim=True), gl.std((1, 2), keepdim=True, unbiased=False)
            rm, rs = rl.mean((1, 2), keepdim=True), rl.std((1, 2), keepdim=True, unbiased=False)
            corr = torch.where(gs == 0, rm.expand_as(gl), (gl - gm) * (rs / gs.clamp_min(1e-12)) + rm)
            gen = ((1 - strength) * gen + strength * _lab2rgb(corr)).clamp(0, 1)
        full[:, y0:y0 + gh, x0:x0 + gw] = mask * gen + (1 - mask) * ref
        arr = (full * 255).to(torch.uint8).cpu().numpy()
        out.extend(Image.fromarray(x) for x in arr)
    return out


def _patch_roi_decode():
    """TBDUB_DECODE_ROI=r0,c0,c1 (default 10,2,30; 0 = off; latent rows r0.. / cols c0..c1 of
    the 32x32 crop latent). 34 s clip: decode 81 s -> 50 s, LSE-C unchanged (12 s: 7.71 / 7.71):
    the final VAE decode (the slowest stage) runs only on the lower face; the rest of the crop
    comes from the source crop through a smooth seam (TBDUB_ROI_SEAM=y0,y1 pixels, default
    224,272: below the eyes, above the highest upper lip seen; TBDUB_ROI_SIDE=x0,x1,x2,x3,
    default 88,128,384,424). Decoding a crop of the latent is ~lossless away from its edge
    (63 dB vs full decode with >=2 latent rows of margin); decode cost scales with the area."""
    import os
    spec = os.environ.get("TBDUB_DECODE_ROI", "10,2,30")
    if not spec or spec == "0" or int(os.environ.get("TBDUB_RES", "512") or 512) != 512:
        return
    r0, c0, c1 = (int(v) for v in spec.split(","))
    seam = tuple(float(v) for v in os.environ.get("TBDUB_ROI_SEAM", "224,272").split(","))
    side = tuple(float(v) for v in os.environ.get("TBDUB_ROI_SIDE", "88,128,384,424").split(","))
    assert seam[0] >= (r0 + 2) * 16 and side[0] >= (c0 + 2) * 16 and side[3] <= (c1 - 2) * 16, \
        "TBDUB_DECODE_ROI needs >= 2 latent rows/cols of margin around the blended region"
    _ROI.update(lat=(r0, c0, c1), px=(r0 * 16, c0 * 16), seam=seam, side=side)
    print(f"[tbdub_fast] ROI decode: latent rows {r0}-31, cols {c0}-{c1 - 1}; seam {seam}, side {side}")


# --- threaded per-frame post stages -----------------------------------------------------------
def _patch_threaded_post():
    """blend_crop_video_with_ref and the colour transfer are independent per frame, so they run
    over frame chunks in a small thread pool (TBDUB_POST_THREADS, default 4; 0/1 = off). Same
    per-frame code, so the output is identical. Measured on 300 frames: blend 3.2 s -> 1.8 s with
    4 threads but slower again with 8-12 (GIL); paste_video_back gains nothing, so it stays serial."""
    import os
    threads = int(os.environ.get("TBDUB_POST_THREADS", "4"))
    if threads <= 1:
        return
    from concurrent.futures import ThreadPoolExecutor
    import inference
    import video_utils

    def chunked(fn, size):
        def run(video, other, *rest, **kw):
            n = min(len(video), len(other))
            if n < 2 * size:
                return fn(video, other, *rest, **kw)
            def part(i):
                extra = [r[i:i + size] if isinstance(r, list) else r for r in rest]
                return fn(video[i:i + size], other[i:i + size], *extra, **kw)
            with ThreadPoolExecutor(threads) as ex:
                return [f for chunk in ex.map(part, range(0, n, size)) for f in chunk]
        run.__wrapped__ = fn
        return run

    for name, size in (("blend_crop_video_with_ref", 32), ("color_correction_lab", 32)):
        fn = getattr(inference, name)
        wrapped = chunked(fn, size)
        setattr(inference, name, wrapped)
        if getattr(video_utils, name, None) is fn:
            setattr(video_utils, name, wrapped)

# --- generation resolution --------------------------------------------------------------------
def _patch_resolution():
    """TBDUB_RES=N (multiple of 32, default 512 = upstream): generate the face crop at NxN. The
    crops are re-cut from the source frames at N (bilinear, as upstream does for 512)."""
    import os
    res = int(os.environ.get("TBDUB_RES", "512") or 512)
    if res == 512:
        return
    assert res % 32 == 0, "TBDUB_RES must be a multiple of 32"
    import inference
    from concurrent.futures import ThreadPoolExecutor
    orig = inference.validate_sample
    inference.HEIGHT = inference.WIDTH = res

    def validate_sample(sample):
        orig(sample)
        if sample.reference_video[0].size != (res, res):
            def cut(i):
                x1, y1, x2, y2 = sample.bboxes[i]
                return sample.raw_video[i].crop((x1, y1, x2, y2)).resize((res, res), Image.Resampling.BILINEAR)
            with ThreadPoolExecutor(8) as ex:
                sample.reference_video[:] = list(ex.map(cut, range(len(sample.raw_video))))
            print(f"[tbdub_fast] generating at {res}x{res}", flush=True)

    inference.validate_sample = validate_sample


# --- streaming tail: post-process and encode while the VAE decodes ---------------------------
def _decode_frames(model, z, scale, device):
    """Same causal decode loop (and ROI crop) as the streaming VideoVAE38_.decode above, yielding
    each latent frame's pixels (CPU, as WanVideoVAE38.single_decode + vae_output_to_video would
    produce them: unpatchify, clamp, (x+1)*127.5, clip, uint8) as soon as it is decoded."""
    from diffsynth.models import wan_video_vae as wv
    model.clear_cache()
    z = z.to(device)
    if isinstance(scale[0], torch.Tensor):
        scale = [sc.to(dtype=z.dtype, device=z.device) for sc in scale]
        z = z / scale[1].view(1, model.z_dim, 1, 1, 1) + scale[0].view(1, model.z_dim, 1, 1, 1)
    else:
        scale = scale.to(dtype=z.dtype, device=z.device)
        z = z / scale[1] + scale[0]
    roi = _ROI.get("lat")
    if roi is not None:
        r0, c0, c1 = roi
        z = z[:, :, :, r0:, c0:c1]
    x = model.conv2(z)
    for i in range(z.shape[2]):
        model._conv_idx = [0]
        out_, model._feat_map, model._conv_idx = model.decoder(
            x[:, :, i:i + 1, :, :], feat_cache=model._feat_map, feat_idx=model._conv_idx,
            **({"first_chunk": True} if i == 0 else {}))
        v = wv.unpatchify(out_.to("cpu", non_blocking=False), patch_size=2).clamp_(-1, 1)[0]  # C t H W
        del out_
        v = v.permute(1, 2, 3, 0)                       # t H W C
        img = ((v - (-1)) * (255 / (1 - (-1)))).clip(0, 255).to(dtype=torch.uint8)
        yield img.numpy()
    model.clear_cache()


def _streaming_tail(pipeline, latent_segments, preroll, real_length, reference_video, raw_video,
                    bboxes, sample, sample_name, args):
    """The end of inference.run_inference (decode, colour, blend, paste, save) as a pipeline: a
    thread decodes latent frames on the GPU while this thread colour-corrects, blends, pastes
    and feeds x264 chunk by chunk. Same per-frame functions and encode settings as upstream."""
    import os, queue, subprocess, threading, time
    import inference
    import video_utils
    t0 = time.perf_counter()
    output_latents = torch.cat(latent_segments, dim=2)
    pipeline.load_models_to_device(["vae"])
    vae = pipeline.vae
    skip = inference.MOTION_NUM_FRAMES if preroll else 0
    q = queue.Queue(maxsize=16)
    stop = threading.Event()

    def producer():
        try:
            with torch.no_grad():
                for frames in _decode_frames(vae.model, output_latents, vae.scale, pipeline.device):
                    while not stop.is_set():
                        try:
                            q.put(frames, timeout=0.5)
                            break
                        except queue.Full:
                            pass
                    if stop.is_set():
                        return
            q.put(None)
        except BaseException as exc:  # noqa: BLE001
            q.put(exc)

    th = threading.Thread(target=producer, name="tbdub-decode", daemon=True)
    th.start()

    output_dir = Path(args.output_dir)
    os.makedirs(output_dir, exist_ok=True)
    output_name = f"{sample_name}_tbdub"
    temp_path = f"{output_dir}/{output_name}_tmp.mp4"
    final_path = f"{output_dir}/{output_name}.mp4"
    preset = os.environ.get("TBDUB_SAVE_PRESET", "veryfast")
    writer = None
    n_shift = _SHIFT["n"]
    written = 0
    last = None
    chunk = int(os.environ.get("TBDUB_TAIL_CHUNK", "32"))
    pending, idx, t_post = [], 0, 0.0   # idx = output frame index of pending[0]
    seen = 0                             # decoded frames so far (incl. preroll)
    side = torch.cuda.Stream() if torch.cuda.is_available() else None

    def flush(frames, start):
        nonlocal writer, written, last, t_post
        t = time.perf_counter()
        gen = [Image.fromarray(f) for f in frames]
        ref = reference_video[start:start + len(gen)]
        if side is not None:   # own CUDA stream: don't queue behind the decode's kernels
            with torch.cuda.stream(side):
                gen = inference.color_correction_lab(gen, ref)
        else:
            gen = inference.color_correction_lab(gen, ref)
        gen = inference.blend_crop_video_with_ref(gen, ref, replace_border_latents_width=1)
        gen = inference.paste_video_back(gen, raw_video[start:start + len(gen)], bboxes[start:start + len(gen)])
        for j, frame in enumerate(gen):
            if start + j < n_shift:
                continue          # audio-shift compensation: show everything n frames earlier
            arr = np.array(frame.convert("RGB"))
            h, w = arr.shape[:2]
            if h % 2 or w % 2:
                arr = np.pad(arr, ((0, h % 2), (0, w % 2), (0, 0)), mode="edge")
            if writer is None:
                writer = video_utils.imageio.get_writer(
                    temp_path, fps=25, codec="libx264", macro_block_size=None,
                    ffmpeg_params=["-crf", "10", "-preset", preset, "-pix_fmt", "yuv420p",
                                   "-x264-params", "colorprim=bt709:transfer=bt709:colormatrix=bt709"])
            writer.append_data(arr)
            last = arr
            written += 1
        t_post += time.perf_counter() - t

    try:
        while True:
            item = q.get()
            if item is None:
                break
            if isinstance(item, BaseException):
                raise item
            for f in item:
                if seen >= skip and idx + len(pending) < real_length:
                    pending.append(f)
                seen += 1
            if len(pending) >= chunk:
                flush(pending, idx)
                idx += len(pending)
                pending = []
        if pending:
            flush(pending, idx)
            idx += len(pending)
        if idx < real_length:
            raise RuntimeError(f"decoded {idx} of {real_length} output frames")
        if n_shift and written:
            for _ in range(min(n_shift, idx)):
                writer.append_data(last)
                written += 1
    except BaseException:
        stop.set()
        raise
    finally:
        if writer is not None:
            writer.close()
        th.join(timeout=60)
    t_dec = time.perf_counter() - t0
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", temp_path, "-i", sample.audio_path,
                    "-c:v", "copy", "-c:a", "aac", "-shortest", final_path], check=True)
    if os.path.exists(temp_path):
        os.remove(temp_path)
    print(f"[tbdub_fast] streaming tail: {written} frames, decode+post+encode {t_dec:.1f}s "
          f"(post on this thread {t_post:.1f}s), mux {time.perf_counter() - t0 - t_dec:.1f}s", flush=True)
    output_path = output_dir / f"{output_name}.mp4"
    print(f"[TBDub] output saved to {output_path}")
    return output_path


def _patch_streaming_tail():
    """TBDUB_STREAM_TAIL=0 disables. Rewrites inference.run_inference so that, after the clip
    loop, the common case (full-frame input, no comparison videos, student/teacher alike) goes to
    _streaming_tail; the original tail stays for the other cases."""
    import inspect, os, sys
    if os.environ.get("TBDUB_STREAM_TAIL", "1") == "0":
        return
    import inference
    src = inspect.getsource(inference.run_inference)
    anchor = "    output_latents = torch.cat(latent_segments, dim=2)\n"
    if src.count(anchor) != 1:
        print("[tbdub_fast] run_inference changed; streaming tail disabled", flush=True)
        return
    hook = ("    if not args.cropped_input and not args.save_comparison:\n"
            "        return _tbdub_fast._streaming_tail(pipeline, latent_segments, first_clip_preroll, "
            "real_length, reference_video, raw_video, bboxes, sample, sample_name, args)\n")
    src = src.replace(anchor, hook + anchor)
    inference.__dict__["_tbdub_fast"] = sys.modules[__name__]
    code = compile(src, inference.__file__, "exec")
    ns = {}
    exec(code, inference.__dict__, ns)
    inference.run_inference = ns["run_inference"]


def apply():
    import os
    import inference
    import video_utils
    _patch_streaming_vae_decode()
    _patch_audio_shift()
    _patch_ref_mouth()
    _patch_parallel_mediapipe()
    _patch_low_vram()
    _patch_overlap_model_load()
    _patch_save_preset()
    _patch_roi_decode()
    _patch_resolution()
    if os.environ.get("TBDUB_CUDNN_BENCHMARK") == "1":
        torch.backends.cudnn.benchmark = True   # VAE conv3d: let cuDNN pick the fastest kernels
    torch.backends.cuda.matmul.allow_tf32 = True
    torch.backends.cudnn.allow_tf32 = True
    video_utils.color_correction_lab = color_correction_roi
    inference.color_correction_lab = color_correction_roi
    _patch_resident_decode()
    _patch_threaded_post()
    _patch_streaming_tail()


def run():
    apply()
    import inference
    inference.main()


if __name__ == "__main__":
    import os
    import sys
    _dir = os.path.abspath(os.environ.get("TBDUB_DIR") or os.getcwd())
    sys.path.insert(0, _dir)
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (_dir, os.environ.get("PYTHONPATH")) if p)
    run()
