#!/usr/bin/env bash
# Download every model the Wan2 engine (FireRed + Wan-Animate-2) uses (~58GB on disk): Wan-Animate-2 for
# ComfyUI into checkpoints/wan2/wan-animate-2/, the rest into checkpoints/wan2/. Pinned to the Hugging Face commits
# the RTX 3090 install was validated with. Safe to re-run: complete files are skipped, so an interrupted
# download resumes. Needs engines/Wan2/.venv (for the `hf` CLI). Called by install/setup_wan2.sh.
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${WAN2_PYTHON:-engines/Wan2/.venv/bin/python}"
[ -x "$PY" ] || { echo "missing $PY: create engines/Wan2/.venv first (install/setup_wan2.sh)"; exit 1; }
# The `hf` CLI through the venv's python, not bin/hf: a venv that was moved (this app's first install was moved
# out of the temo repo) keeps the old absolute path in its scripts' shebang lines.
HF() { "$PY" -c 'import sys; from huggingface_hub.cli.hf import main; sys.argv[0] = "hf"; sys.exit(main())' "$@"; }
# hf_transfer stalled at ~95% of big files twice on this network; the default downloader resumes.
export HF_HUB_ENABLE_HF_TRANSFER=0
C="${WAN2_CKPT_DIR:-checkpoints/wan2}"
W="${WAN2_MODEL_DIR:-$C/wan-animate-2}"

hf_get() {  # repo revision local_dir [hf download args...] — 3 tries; the last one without Xet
  local repo=$1 rev=$2 dir=$3; shift 3
  for try in 1 2 3; do
    if [ "$try" = 3 ]; then export HF_HUB_DISABLE_XET=1; fi
    HF download "$repo" "$@" --revision "$rev" --local-dir "$dir" && return 0
    echo "download of $repo failed (try $try/3); retrying in 20s" >&2
    sleep 20
  done
  return 1
}

fetch() {  # url destination md5
  if [ -f "$2" ] && [ "$(md5sum "$2" | cut -d' ' -f1)" = "$3" ]; then return; fi
  mkdir -p "$(dirname "$2")"
  curl -L --fail --retry 3 --connect-timeout 30 -C - -o "$2.part" "$1"
  mv "$2.part" "$2"
  [ "$(md5sum "$2" | cut -d' ' -f1)" = "$3" ] || { rm -f "$2"; echo "md5 mismatch: $2"; exit 1; }
}

# ComfyUI's model folder layout (the server points ComfyUI at $W through its extra_model_paths.yaml).
echo "[models] Wan-Animate-2 (25GB): distilled int8 transformer, UMT5 fp8 text encoder, CLIP vision, Wan2.1 VAE"
hf_get Comfy-Org/Wan-Animate-2 e7181fe1896b7f2ce34120d1a3663413548240d7 "$W" \
  diffusion_models/wan_animate_2_distill_int8_convrot.safetensors \
  text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors \
  clip_vision/clip_vision_h.safetensors \
  vae/Wan2_1_VAE_bf16.safetensors
echo "[models] DWPose"
hf_get yzd-v/DWPose 1a7144101628d69ee7a3768d1ee3a094070dc388 "$C/dwpose" yolox_l.onnx dw-ll_ucoco_384.onnx
echo "[models] Big-LaMa"
fetch https://github.com/Sanster/models/releases/download/add_big_lama/big-lama.pt "$C/lama/big-lama.pt" \
  e3aa4aaa15225a33ec84f9f4bc47e500
echo "[models] Robust Video Matting"
if [ ! -f "$C/rvm/hub/PeterL1n_RobustVideoMatting_master/hubconf.py" ]; then
  mkdir -p "$C/rvm/hub"
  rm -rf "$C/rvm/hub/RobustVideoMatting-master"
  curl -L --fail --retry 3 https://github.com/PeterL1n/RobustVideoMatting/archive/refs/heads/master.tar.gz \
    | tar -xz -C "$C/rvm/hub"
  mv "$C/rvm/hub/RobustVideoMatting-master" "$C/rvm/hub/PeterL1n_RobustVideoMatting_master"
fi
fetch https://github.com/PeterL1n/RobustVideoMatting/releases/download/v1.0.0/rvm_resnet50.pth \
  "$C/rvm/hub/checkpoints/rvm_resnet50.pth" 04da1044ab32202b73a164f679824f39

# Clean background editor: FireRed-Image-Edit-1.1 (GGUF Q5_K_M, 14GB) with Qwen-Image-Edit's text
# encoder and VAE (16GB), shared through symlinks.
echo "[models] Qwen-Image-Edit text encoder + VAE (16GB)"
Q="$C/qwen-image-edit"
hf_get Qwen/Qwen-Image-Edit ac7f9318f633fc4b5778c59367c8128225f1e3de "$Q" --include "text_encoder/*" --include "vae/*"
echo "[models] FireRed-Image-Edit-1.1 (14GB)"
R="$C/firered-image-edit"
hf_get vantagewithai/FireRed-Image-Edit-1.1-GGUF 6882be7fafd594a3655d9fbcf5474ef141c34a86 "$R" \
  FireRed-Image-Edit-1.1-Q5_K_M.gguf
hf_get FireRedTeam/FireRed-Image-Edit-1.1 3bc3f2a12722fd9883eb6357500de191d56baaf5 "$R" \
  --include model_index.json --include "scheduler/*" --include "processor/*" --include "tokenizer/*" \
  --include transformer/config.json
for part in text_encoder vae; do
  [ -e "$R/$part" ] || ln -s "../qwen-image-edit/$part" "$R/$part"
done
# Face identity lock (wan2/faceswap.py, runs in the app's main venv): InsightFace inswapper_128.
# NON-COMMERCIAL licence (InsightFace) — chosen knowingly for this app.
echo "[models] inswapper_128 (face lock)"
hf_get ezioruan/inswapper_128.onnx 6ffdf0e83c5996cc425e77b59913fc48d79441be "$C/faceswap" inswapper_128.onnx
[ "$(sha256sum "$C/faceswap/inswapper_128.onnx" | cut -d' ' -f1)" = \
  e4a3f08c753cb72d04e10aa0f7dbe3deebbf39567d4ead6dce08e98aa49e16af ] || { echo "sha256 mismatch: inswapper_128.onnx"; exit 1; }
echo "[models] ready:"
du -shL "$C" "$W"
