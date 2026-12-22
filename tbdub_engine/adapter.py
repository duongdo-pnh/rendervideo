"""TBDub lip-sync engine (key "tbdub"): TaoLiveAIGC/TBDub student model (Wan2.2 VAE + DiT, 2 steps).

The engine (TBDub checkout pinned in install/tbdub-source.json, its .venv and ~15 GB of checkpoints) lives
in engines/TBDub (TBDUB_DIR overrides), installed by install/setup_tbdub.sh (tbdub_setup.auto_start() runs
it in the background when an update brought this code but the machine has no engine). The app's own
patches in tbdub_engine/ (shipped with every update) run it:

- audio shift 3 frames with output compensation (TBDUB_AUDIO_SHIFT=3): SyncNet LSE-C 4.7 -> 6.7 on 34 s;
- lower-face ROI decode, streaming post-processing, parallel MediaPipe: 382 s -> 188 s for 34 s of video
  on the RTX 3090, peak ~16.8 GiB VRAM, ~8.5 GB RAM.
- low-VRAM mode, only on the cards measured in LOW_VRAM_PROFILES (RTX 3080 10 GB, RTX 3080 Ti 12 GB): the 12.6 GB DiT stays in
  system RAM and DiffSynth streams its layers to the GPU, keeping as many resident as TBDUB_VRAM_LIMIT allows
  (tbdub_fast._patch_low_vram). Same bf16 weights and maths as the resident mode, only slower; ~13 GB more RAM.

Nothing here imports torch: core/render_job.py calls render() inside its GPU lock, the backend only asks
unavailable_reason().
"""
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TBDUB_DIR = Path(os.environ.get("TBDUB_DIR") or ROOT / "engines" / "TBDub")
TBDUB_PYTHON = TBDUB_DIR / ".venv" / "bin" / "python"
TBDUB_ENTRY = ROOT / "tbdub_engine" / "tbdub_fast.py"
REQUIRED_FILES = (
    "checkpoints/config.json",
    "checkpoints/tbdub_student.safetensors",
    "checkpoints/Wan2.2_VAE.safetensors",
    "checkpoints/null_prompt_emb.pt",
    "checkpoints/face_landmarker.task",
    "checkpoints/hubert-large-ll60k/pytorch_model.bin",
    "inference.py",
    ".venv/bin/python",
)
RESIDENT_VRAM_GIB = 20  # resident mode peaks at 16.3 GiB (512x512, 34 s): any card from 20 GB runs it

# Cards under RESIDENT_VRAM_GIB run TBDub only when listed here, each with its own measured setting: nvidia-smi
# name -> (the card's VRAM in GiB, TBDUB_VRAM_LIMIT in GiB). Exact name and size: a 12 GB RTX 3080 or any other card
# stays refused until a real render on it gives its own entry.
LOW_VRAM_PROFILES = {
    # 2026-12-05, 35 s audio, 720x1280: limit 6.0 -> 281 s, peak 6.1 GB; 7.5 -> 290 s, 7.6 GB; 8.0 -> 298 s, 8.7 GB
    "NVIDIA GeForce RTX 3080": (10, 6.0),
    # 2026-12-05, same 35 s / 720x1280 test: limit 6.0 -> 417 s, peak 6.3 GB; 7.0 -> 473 s, 7.6 GB; 8.0 -> 253 s and
    # 454 s, 8.3-8.6 GB; 8.5 -> 460 s, 8.8 GB; 9.5 -> 469 s, 9.8 GB (peaks incl. ~0.6 GB desktop). The time barely
    # depends on the limit (host->GPU copies at ~4.7 GB/s pinned on this machine dominate); 8.0 leaves ~3.5 GB free.
    "NVIDIA GeForce RTX 3080 Ti": (12, 8.0),
}

# Settings measured on this machine (docs: tbdub_fast.py); the env overrides are for testing only.
DEFAULT_ENV = {
    "TBDUB_AUDIO_SHIFT": "3",
    "PYTORCH_ALLOC_CONF": "expandable_segments:True",
}
STUDENT_ARGS = ["--inference-mode", "student", "--num-student-steps", "2", "--sigma-shift", "1.0",
                "--motion-from-latents"]


def missing_files():
    """Engine files render() needs that are not there (the setup script's goal is an empty list)."""
    missing = [str(TBDUB_DIR / p) for p in REQUIRED_FILES if not (TBDUB_DIR / p).exists()]
    if not TBDUB_ENTRY.exists():
        missing.append(str(TBDUB_ENTRY))
    return missing


def unavailable_reason():
    """(reason, missing files): reason None = the engine can run here."""
    missing = missing_files()
    if missing:
        try:
            from tbdub_engine import installer as tbdub_setup
            if tbdub_setup.running():
                return "TBDub đang được cài trên máy này.", missing
        except Exception:  # noqa: BLE001
            pass
        return f"Chưa cài TBDub ở {TBDUB_DIR} (thiếu {len(missing)} file).", missing
    name, total = _gpu()
    if total > 0 and (reason := gpu_refusal(name, total)):  # no GPU info: let the render itself fail loudly
        return reason, []
    return None, []


def _gpu():
    try:
        from core import gpu_info
        return gpu_info.current_gpu_name(), gpu_info.gpu_total_gib()
    except Exception:  # noqa: BLE001
        return "", 0


def low_vram_limit(name=None, total_gib=None):
    """TBDUB_VRAM_LIMIT (GiB, whole device as nvidia-smi counts it) of this card's LOW_VRAM_PROFILES entry, or None:
    a card from RESIDENT_VRAM_GIB (resident mode), an unknown GPU, or a card without its own entry."""
    if name is None or total_gib is None:
        name, total_gib = _gpu()
    if not 0 < total_gib < RESIDENT_VRAM_GIB:
        return None
    profile = LOW_VRAM_PROFILES.get(name.strip())
    if profile is None or round(total_gib) != profile[0]:
        return None
    return profile[1]


def gpu_refusal(name, total_gib):
    """Why a card with this name and VRAM (GiB, > 0) cannot run TBDub, or None."""
    if total_gib >= RESIDENT_VRAM_GIB or low_vram_limit(name, total_gib) is not None:
        return None
    cards = ", ".join(f"{n.replace('NVIDIA GeForce ', '')} {gib} GB" for n, (gib, _) in LOW_VRAM_PROFILES.items())
    return (f"{name or 'GPU'} {total_gib:.0f} GB VRAM chưa chạy được TBDub: cần GPU từ {RESIDENT_VRAM_GIB} GB, "
            f"hoặc card đã có cấu hình đo riêng ({cards}).")


def command(video_path, audio_path, out_dir, seed=42, low_vram=False):
    # --cpu-offload: HuBERT goes back to the CPU after feature extraction (the DiT/VAE placement is
    # tbdub_fast's, from TBDUB_VRAM_LIMIT)
    return [str(TBDUB_PYTHON), "-u", str(TBDUB_ENTRY), "--video", str(video_path), "--audio", str(audio_path),
            *STUDENT_ARGS, *(["--cpu-offload"] if low_vram else []),
            "--seed", str(int(seed)), "--output-dir", str(out_dir), "--sample-name", "out"]


def finalize_command(raw_path, output_path):
    """TBDub's own encode converts RGB->YUV with the BT.601 matrix but tags the stream BT.709; re-encode
    with the BT.709 matrix so every player shows the colours TBDub produced. Audio is copied."""
    return ["ffmpeg", "-y", "-loglevel", "error", "-nostdin", "-i", str(raw_path),
            "-vf", "scale=in_color_matrix=bt601:out_color_matrix=bt709,format=yuv420p",
            "-c:v", "libx264", "-crf", "16", "-preset", "medium",
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-c:a", "copy", "-movflags", "+faststart", str(output_path)]


def render(video_path, audio_path, output_path, work_dir, seed=42):
    """Render with TBDub (the caller holds the GPU lock). The video must be 25 fps; the audio is any
    format ffmpeg/librosa reads (16 kHz mono from queue_worker). TBDub loops a short video back and
    forth to cover the audio."""
    reason, missing = unavailable_reason()
    if reason:
        raise RuntimeError(reason + (f" {missing[:3]}" if missing else ""))
    out_dir = Path(work_dir) / "tbdub_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    for key, value in DEFAULT_ENV.items():
        env.setdefault(key, value)
    limit = low_vram_limit()
    if limit is not None:
        env.setdefault("TBDUB_VRAM_LIMIT", str(limit))
    env["TBDUB_DIR"] = str(TBDUB_DIR)
    env["PYTHONPATH"] = str(TBDUB_DIR)  # TBDub's modules only: the app's own packages must not shadow them
    proc = subprocess.run(command(video_path, audio_path, out_dir, seed, low_vram=limit is not None),
                          cwd=str(TBDUB_DIR), env=env, stdin=subprocess.DEVNULL)
    raw = out_dir / "out_tbdub.mp4"
    if proc.returncode != 0 or not raw.exists():
        raise RuntimeError(f"TBDub exited {proc.returncode}; output {'missing' if not raw.exists() else raw}")
    subprocess.run(finalize_command(raw, output_path), check=True)
    if not Path(output_path).exists():
        raise RuntimeError(f"TBDub finalize produced no output: {output_path}")
