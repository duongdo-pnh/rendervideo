#!/usr/bin/env bash
# Installs the TBDub lip-sync engine on this machine into engines/TBDub (TBDUB_DIR overrides): the TBDub checkout
# (commit pinned in install/tbdub-source.json), its .venv (exact package set of install/tbdub-requirements.lock,
# ~8 GB) and ~15 GB of models (every file pinned by revision, size and sha256 in install/tbdub-source.json).
#
# Started in the background by the app itself (tbdub_setup.auto_start(), at backend start-up) when an update brought
# the TBDub code but the machine has no engine yet; also runnable by hand:
#   install/setup_tbdub.sh
# Re-runnable: finished parts are skipped, interrupted model downloads resume. The venv is built as .venv.partial and
# renamed once complete, models are downloaded under temporary names, so the app never sees a half-installed engine
# (tbdub_adapter.missing_files() decides availability). No sudo: missing system tools are reported, not installed.
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
mkdir -p logs
exec 9>"$ROOT/.tbdub-setup.lock"
flock -n 9 || { echo "TBDub setup is already running."; exit 0; }

PROGRESS="$ROOT/logs/tbdub-setup-progress"
RESULT="$ROOT/logs/tbdub-setup-result"
TOTAL=6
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
trap 'result failed "Lỗi ở bước: $LABEL — xem logs/tbdub-setup.log"' ERR

MAIN_PY="$ROOT/venv/bin/python"
[ -x "$MAIN_PY" ] || { result failed "Chưa có môi trường chính (venv/) — chạy cài đặt app trước"; exit 1; }
ENGINE="${TBDUB_DIR:-$ROOT/engines/TBDub}"
OWN_UV_CACHE="$ROOT/.install-cache/uv-tbdub"  # its own: setup_wan2.sh may run at the same time and deletes its cache
export UV_CACHE_DIR="${UV_CACHE_DIR:-$OWN_UV_CACHE}"
export TMPDIR="$ROOT/.install-tmp/tbdub"
mkdir -p "$TMPDIR" "$ENGINE"
read -r REPO COMMIT PY_VERSION TORCH_INDEX < <("$MAIN_PY" "$ROOT/tbdub_setup.py" source)

progress 1 "Kiểm tra GPU, dung lượng và công cụ"
set +e
REASON="$("$MAIN_PY" "$ROOT/tbdub_setup.py" preflight)"
rc=$?
set -e
if [ $rc -eq 3 ]; then result skipped "$REASON"; echo "skipped: $REASON"; exit 0; fi
if [ $rc -ne 0 ]; then result failed "$REASON"; echo "$REASON" >&2; exit 1; fi
echo "$REASON"

progress 2 "Chuẩn bị uv và Python $PY_VERSION"
# Always the pinned uv inside the app's main venv: an older uv already on the machine (0.12.1 seen) has no
# download for the pinned Python and fails here.
UV_VERSION="0.13.0"
UV="$ROOT/venv/bin/uv"
if ! [ -x "$UV" ] || [ "$("$UV" --version 2>/dev/null | cut -d' ' -f2)" != "$UV_VERSION" ]; then
    "$ROOT/venv/bin/pip" install "uv==$UV_VERSION"
fi
"$UV" --version
"$UV" python install "$PY_VERSION"

progress 3 "Tải mã nguồn TBDub"
# In place, not as a .partial copy: checkpoints/ (untracked, possibly a resumed download) lives inside the checkout.
# The .git test matters: without its own .git, `git -C` would answer for the app's repo around engines/.
if [ -e "$ENGINE/.git" ] && [ "$(git -C "$ENGINE" rev-parse HEAD 2>/dev/null || true)" = "$COMMIT" ] \
        && [ -f "$ENGINE/inference.py" ]; then
    echo "already at $COMMIT — skipping"
else
    [ -e "$ENGINE/.git" ] || git -C "$ENGINE" init -q
    git -C "$ENGINE" remote remove origin 2>/dev/null || true
    git -C "$ENGINE" remote add origin "$REPO"
    git -C "$ENGINE" fetch -q --depth 1 origin "$COMMIT" || git -C "$ENGINE" fetch -q origin
    git -C "$ENGINE" checkout -q -f "$COMMIT"
    git -C "$ENGINE" rev-parse HEAD
fi

progress 4 "Cài môi trường TBDub (PyTorch, ~8 GB)"
# cuDNN >= 9.15: torch's own pin (9.10) runs the Wan2.2 VAE's bf16 conv3d on a slow fallback (see the lock file).
SMOKE="import torch, torchvision, mediapipe, diffusers, transformers, cv2, safetensors, huggingface_hub; \
assert torch.backends.cudnn.version() >= 91500, torch.backends.cudnn.version()"
VENV="$ENGINE/.venv"
if [ -x "$VENV/bin/python" ] && "$VENV/bin/python" -c "$SMOKE" >/dev/null 2>&1; then
    echo "$VENV already installed — skipping"
else
    rm -rf "$VENV.partial"
    "$UV" venv --relocatable --python "$PY_VERSION" "$VENV.partial"
    # --no-deps: the lock is the complete, exact package set of the validated install (cuDNN newer than torch's pin).
    "$UV" pip install --python "$VENV.partial/bin/python" --no-deps \
        --index-strategy unsafe-best-match --extra-index-url "$TORCH_INDEX" -r install/tbdub-requirements.lock
    "$VENV.partial/bin/python" -c "$SMOKE"
    rm -rf "$VENV"
    mv "$VENV.partial" "$VENV"
fi

progress 5 "Tải model TBDub (~15 GB)"
PY="$VENV/bin/python"
# The `hf` CLI through the venv's python, not bin/hf (a moved venv keeps old absolute paths in its scripts).
HF() { "$PY" -c 'import sys; from huggingface_hub.cli.hf import main; sys.argv[0] = "hf"; sys.exit(main())' "$@"; }
export HF_HUB_ENABLE_HF_TRANSFER=0  # the default downloader resumes; hf_transfer stalled on this network before
hf_get() {  # repo revision local_dir file — 3 tries; the last one without Xet
    local repo=$1 rev=$2 dir=$3 file=$4
    for try in 1 2 3; do
        if [ "$try" = 3 ]; then export HF_HUB_DISABLE_XET=1; fi
        HF download "$repo" "$file" --revision "$rev" --local-dir "$dir" && return 0
        echo "download of $repo/$file failed (try $try/3); retrying in 20s" >&2
        sleep 20
    done
    return 1
}
file_ok() {  # path size sha256
    [ -f "$1" ] && [ "$(stat -c %s "$1")" = "$2" ] && [ "$(sha256sum "$1" | cut -d' ' -f1)" = "$3" ]
}
# fd 3: hf / curl inside the loop must not read the file list from stdin.
while IFS=$'\t' read -r -u 3 rel size sha kind src1 src2 rev; do
    dest="$ENGINE/$rel"
    if file_ok "$dest" "$size" "$sha"; then
        echo "[models] $rel — ok, skipping"
        continue
    fi
    echo "[models] $rel ($((size / 1000000)) MB)"
    rm -f "$dest"  # wrong size or checksum: fetch again (a resumable partial download is kept elsewhere)
    mkdir -p "$(dirname "$dest")"
    if [ "$kind" = hf ]; then
        hf_get "$src1" "$rev" "$(dirname "$dest")" "$src2"
    else
        curl -L --fail --retry 3 --connect-timeout 30 -C - -o "$dest.part" "$src1"
        mv "$dest.part" "$dest"
    fi
    file_ok "$dest" "$size" "$sha" || { rm -f "$dest"; echo "size/sha256 mismatch: $rel" >&2; false; }
done 3< <("$MAIN_PY" "$ROOT/tbdub_setup.py" plan)

progress 6 "Kiểm tra cài đặt"
"$MAIN_PY" "$ROOT/tbdub_setup.py" verify
# torch cu128 needs a CUDA 12.8 driver: this is where a too-old NVIDIA driver fails.
"$PY" -c "import torch; assert torch.cuda.is_available(), 'CUDA không dùng được trong engines/TBDub/.venv (driver NVIDIA ≥ 570?)'; print('cuda', torch.version.cuda, 'cudnn', torch.backends.cudnn.version(), torch.cuda.get_device_name(0))"

# The uv cache (torch wheels etc.) is only needed to resume an interrupted install.
rm -rf "$OWN_UV_CACHE" "$TMPDIR"
result ok "Đã cài xong TBDub"
echo "TBDub setup complete."
