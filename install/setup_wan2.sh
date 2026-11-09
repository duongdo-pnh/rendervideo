#!/usr/bin/env bash
# Installs the optional Wan2 engine (FireRed + Wan-Animate-2) on this machine: ComfyUI (pinned in
# install/wan2-source.json), engines/Wan2/.venv and engines/Wan2/.venv-edit (exact package sets from
# install/wan2-comfy-requirements.lock and wan2-edit-requirements.lock) and ~58GB of models.
# On an older install (the engine ran the Fun-5B model), step 3 migrates the layout (wan2_setup.migrate_layout()).
#
# Started in the background by the app itself (wan2_setup.auto_start(), at backend start-up) when
# an update brought the Wan2 code but the machine has no engine yet; also runnable by hand:
#   install/setup_wan2.sh
# Re-runnable: finished parts are skipped, interrupted model downloads resume. Every venv /
# checkout is built under a *.partial name and renamed only once complete, so the app never sees
# a half-installed engine (wan2_adapter.missing_files() decides availability). No sudo: missing
# system tools are reported, not installed (install/setup.sh owns apt).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
mkdir -p logs
exec 9>"$ROOT/.wan2-setup.lock"
flock -n 9 || { echo "Wan2 setup is already running."; exit 0; }

PROGRESS="$ROOT/logs/wan2-setup-progress"
RESULT="$ROOT/logs/wan2-setup-result"
TOTAL=7
LABEL="Bắt đầu"
rm -f "$RESULT"
progress() {
    LABEL="$2"
    printf '%s|%s|%s\n' "$1" "$TOTAL" "$2" > "$PROGRESS.tmp"
    mv "$PROGRESS.tmp" "$PROGRESS"
    echo
    echo "=== [$1/$TOTAL] $2 ($(date '+%F %T')) ==="
}
result() { printf '%s|%s\n' "$1" "$2" > "$RESULT.tmp"; mv "$RESULT.tmp" "$RESULT"; }
trap 'result failed "Lỗi ở bước: $LABEL — xem logs/wan2-setup.log"' ERR

MAIN_PY="$ROOT/venv/bin/python"
[ -x "$MAIN_PY" ] || { result failed "Chưa có môi trường chính (venv/) — chạy cài đặt app trước"; exit 1; }
PY_VERSION=3.11.15
COMFY_TORCH_INDEX=https://download.pytorch.org/whl/cu130  # torch 2.14 for ComfyUI: NVIDIA driver >= 580
EDIT_TORCH_INDEX=https://download.pytorch.org/whl/cu128   # torch 2.8 for FireRed
ENGINE="${WAN2_ENGINE_DIR:-$ROOT/engines/Wan2}"
WAN2="$ENGINE"
CKPT="${WAN2_CKPT_DIR:-$ROOT/checkpoints/wan2}"
OWN_UV_CACHE="$ROOT/.install-cache/uv"
export UV_CACHE_DIR="${UV_CACHE_DIR:-$OWN_UV_CACHE}"
export TMPDIR="$ROOT/.install-tmp/wan2"
mkdir -p "$TMPDIR" "$ENGINE" "$WAN2"

progress 1 "Kiểm tra GPU, dung lượng và công cụ"
set +e
REASON="$("$MAIN_PY" "$ROOT/wan2_setup.py" preflight)"
rc=$?
set -e
if [ $rc -eq 3 ]; then result skipped "$REASON"; echo "skipped: $REASON"; exit 0; fi
if [ $rc -ne 0 ]; then result failed "$REASON"; echo "$REASON" >&2; exit 1; fi
echo "$REASON"

progress 2 "Chuẩn bị uv và Python $PY_VERSION"
UV="$(command -v uv || true)"
if [ -z "$UV" ] && [ -x "$HOME/.local/bin/uv" ]; then UV="$HOME/.local/bin/uv"; fi
if [ -z "$UV" ]; then  # fleet machines: a pinned uv inside the app's main venv
    [ -x "$ROOT/venv/bin/uv" ] || "$ROOT/venv/bin/pip" install "uv==0.13.0"
    UV="$ROOT/venv/bin/uv"
fi
"$UV" --version
"$UV" python install "$PY_VERSION"

progress 3 "Tải mã nguồn ComfyUI"
read -r COMFY_REPO COMFY_COMMIT < <("$MAIN_PY" -c "import json; s=json.load(open('install/wan2-source.json')); print(s['repo'], s['commit'])")
COMFY="$WAN2/ComfyUI"
if [ "$(git -C "$COMFY" rev-parse HEAD 2>/dev/null || true)" = "$COMFY_COMMIT" ]; then
    echo "already at $COMFY_COMMIT — skipping"
else
    rm -rf "$COMFY.partial"
    git clone --filter=blob:none --no-checkout "$COMFY_REPO" "$COMFY.partial"
    git -C "$COMFY.partial" checkout -q "$COMFY_COMMIT"
    rm -rf "$COMFY"
    mv "$COMFY.partial" "$COMFY"
fi
# ComfyUI loads this file by itself; a stale one (the prototype's) would add model dirs behind the server's back.
rm -f "$COMFY/extra_model_paths.yaml"
# An older install's layout (the engine ran the Fun-5B video model): FireRed, the face swap, RVM/DWPose/LaMa and the
# cached clean plates move into this layout, the old video model, its venv and its sources are deleted.
"$MAIN_PY" "$ROOT/wan2_setup.py" migrate

build_venv() {  # destination lock-file smoke-import torch-index
    local dest=$1 lock=$2 smoke=$3 torch_index=$4
    if [ -x "$dest/bin/python" ] && "$dest/bin/python" -c "$smoke" >/dev/null 2>&1; then
        echo "$dest already installed — skipping"
        return
    fi
    rm -rf "$dest.partial"
    "$UV" venv --relocatable --python "$PY_VERSION" "$dest.partial"
    # --no-deps: the lock is the complete, exact package set of the validated install (it has
    # onnxruntime-gpu but not the CPU onnxruntime rtmlib's requirements would pull in).
    "$UV" pip install --python "$dest.partial/bin/python" --no-deps \
        --index-strategy unsafe-best-match --extra-index-url "$torch_index" -r "$lock"
    "$dest.partial/bin/python" -c "$smoke"
    rm -rf "$dest"
    mv "$dest.partial" "$dest"
}

progress 4 "Cài môi trường ComfyUI (PyTorch, ~8 GB)"
build_venv "$WAN2/.venv" install/wan2-comfy-requirements.lock \
    "import torch, torchvision, torchaudio, sageattention, triton, comfy_kitchen, comfy_aimdo, av, cv2, imageio, aiohttp, scipy, rtmlib, onnxruntime" \
    "$COMFY_TORCH_INDEX"

progress 5 "Cài môi trường vẽ nền FireRed"
build_venv "$ENGINE/.venv-edit" install/wan2-edit-requirements.lock "import torch, diffusers, gguf, transformers" \
    "$EDIT_TORCH_INDEX"

progress 6 "Tải model Wan-Animate-2 và FireRed (~58 GB)"
WAN2_PYTHON="$WAN2/.venv/bin/python" bash install/download_wan2_models.sh

progress 7 "Kiểm tra cài đặt"
"$MAIN_PY" "$ROOT/wan2_setup.py" verify
# CUDA 13 in the ComfyUI venv: this is where a too-old NVIDIA driver fails.
"$WAN2/.venv/bin/python" -c "import torch; assert torch.cuda.is_available(), 'CUDA không dùng được trong engines/Wan2/.venv (driver NVIDIA ≥ 580?)'; print('cuda', torch.version.cuda, torch.cuda.get_device_name(0))"

# The uv cache (torch wheels etc.) is only needed to resume an interrupted install.
rm -rf "$OWN_UV_CACHE" "$TMPDIR"
result ok "Đã cài xong Wan2"
echo "Wan2 setup complete."
