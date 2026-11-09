"""Paths, output spec and process environment of the Wan2 engine (FireRed + Wan-Animate-2 through ComfyUI).

Everything heavy lives outside git, next to the other engines (install/setup_wan2.sh builds it):
  checkpoints/wan2/wan-animate-2/   Wan-Animate-2 for ComfyUI: diffusion_models/, text_encoders/, clip_vision/, vae/ (~25GB)
  checkpoints/wan2/                 also firered-image-edit/ + qwen-image-edit/ (clean plates), faceswap/, rvm/, dwpose/,
                                    lama/
  engines/Wan2/ComfyUI              upstream checkout pinned in install/wan2-source.json, unpatched
  engines/Wan2/.venv                ComfyUI's and wan2_render_server.py's interpreter (Python 3.11, torch 2.14+cu130)
  engines/Wan2/.venv-edit           FireRed's interpreter (wan2/edit_worker.py, torch 2.8+cu128)
  wan2_cache/                       clean plates, ComfyUI's per-job work dirs, Triton/Inductor compile results
Each can be moved with an env var: WAN2_CKPT_DIR, WAN2_MODEL_DIR, WAN2_COMFY_DIR, WAN2_EDIT_PYTHON,
WAN2_CACHE_DIR; WAN2_COMFY_PORT changes ComfyUI's port (127.0.0.1 only).
"""

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the rendervideo checkout / install dir

CKPT_DIR = os.environ.get("WAN2_CKPT_DIR") or os.path.join(ROOT, "checkpoints/wan2")
MODEL_DIR = os.environ.get("WAN2_MODEL_DIR") or os.path.join(CKPT_DIR, "wan-animate-2")
ENGINE_DIR = os.environ.get("WAN2_ENGINE_DIR") or os.path.join(ROOT, "engines/Wan2")
COMFY_DIR = os.environ.get("WAN2_COMFY_DIR") or os.path.join(ENGINE_DIR, "ComfyUI")
PYTHON = os.path.join(ENGINE_DIR, ".venv/bin/python")
EDIT_PYTHON = os.environ.get("WAN2_EDIT_PYTHON") or os.path.join(ENGINE_DIR, ".venv-edit/bin/python")
CACHE_DIR = os.environ.get("WAN2_CACHE_DIR") or os.path.join(ROOT, "wan2_cache")
PLATE_CACHE_DIR = os.path.join(CACHE_DIR, "plates")
COMFY_WORK_DIR = os.path.join(CACHE_DIR, "comfy")  # input/ and output/ job dirs, extra_model_paths.yaml
# Not ComfyUI's default 8188: a user's own ComfyUI on this machine would answer our prompts.
COMFY_PORT = int(os.environ.get("WAN2_COMFY_PORT") or 8189)

# Output spec: always 30fps, 720x1280.
FPS = 30
DEFAULT_SEED = 42

# H.264 output as BT.709, tagged: untagged files are encoded with ffmpeg's BT.601 default but players assume BT.709 for
# HD, which shifts and dulls the colours.
# accurate_rnd: swscale's default rounding truncates, each RGB <-> YUV conversion darkened the picture ~1 level.
VIDEO_COLOR_PARAMS = ["-vf", "scale=out_color_matrix=bt709:out_range=tv:flags=accurate_rnd+full_chroma_int",
                      "-colorspace", "bt709",
                      "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]

# Triton compiles its launchers with the system C compiler (gcc, from install/setup.sh's apt step).
# Keep Triton/Inductor compile results across restarts (default is /tmp).
os.environ.setdefault("TORCHINDUCTOR_CACHE_DIR", os.path.join(CACHE_DIR, "compile/inductor"))
os.environ.setdefault("TRITON_CACHE_DIR", os.path.join(CACHE_DIR, "compile/triton"))
