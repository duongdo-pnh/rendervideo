"""TBDub lip-sync engine (key "tbdub"): TaoLiveAIGC/TBDub student model (Wan2.2 VAE + DiT, 2 steps).

The engine (TBDub checkout pinned in install/tbdub-source.json, its .venv and ~15 GB of checkpoints) lives
in engines/TBDub (TBDUB_DIR overrides), installed by install/setup_tbdub.sh (tbdub_setup.auto_start() runs
it in the background when an update brought this code but the machine has no engine). The app's own
patches in tbdub_engine/ (shipped with every update) run it:

- audio shift 3 frames with output compensation (TBDUB_AUDIO_SHIFT=3): SyncNet LSE-C 4.7 -> 6.7 on 34 s;
- lower-face ROI decode, streaming post-processing, parallel MediaPipe: 382 s -> 188 s for 34 s of video
  on the RTX 3090, peak ~16.8 GiB VRAM, ~8.5 GB RAM.

Nothing here imports torch: render_job.py calls render() inside its GPU lock, the backend only asks
unavailable_reason().
"""
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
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
MIN_VRAM_GIB = 20  # peak 16.3 GiB at 512x512 on 34 s; a 12 GB card cannot run it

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
            import tbdub_setup
            if tbdub_setup.running():
                return "TBDub đang được cài trên máy này.", missing
        except Exception:  # noqa: BLE001
            pass
        return f"Chưa cài TBDub ở {TBDUB_DIR} (thiếu {len(missing)} file).", missing
    try:
        import gpu_info
        total = gpu_info.gpu_total_gib()
    except Exception:  # noqa: BLE001 - no GPU info: let the render itself fail loudly
        total = 0
    if 0 < total < MIN_VRAM_GIB:
        return f"TBDub cần GPU từ {MIN_VRAM_GIB} GB VRAM (máy này {total:.0f} GB).", []
    return None, []


def command(video_path, audio_path, out_dir, seed=42):
    return [str(TBDUB_PYTHON), "-u", str(TBDUB_ENTRY), "--video", str(video_path), "--audio", str(audio_path),
            *STUDENT_ARGS, "--seed", str(int(seed)), "--output-dir", str(out_dir), "--sample-name", "out"]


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
    env["TBDUB_DIR"] = str(TBDUB_DIR)
    env["PYTHONPATH"] = str(TBDUB_DIR)  # TBDub's modules only: the app's own packages must not shadow them
    proc = subprocess.run(command(video_path, audio_path, out_dir, seed), cwd=str(TBDUB_DIR), env=env,
                          stdin=subprocess.DEVNULL)
    raw = out_dir / "out_tbdub.mp4"
    if proc.returncode != 0 or not raw.exists():
        raise RuntimeError(f"TBDub exited {proc.returncode}; output {'missing' if not raw.exists() else raw}")
    subprocess.run(finalize_command(raw, output_path), check=True)
    if not Path(output_path).exists():
        raise RuntimeError(f"TBDub finalize produced no output: {output_path}")
