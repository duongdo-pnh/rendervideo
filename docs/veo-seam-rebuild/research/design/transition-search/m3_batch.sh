#!/bin/bash
cd /tmp/claude-1000/s/281335608347/scratchpad/design/transition-search
PY="systemd-run --user --scope -q -p MemoryMax=4G -p MemorySwapMax=0 /home/render-3090-tk/code/rendervideo/venv/bin/python"
run(){ echo "### $*"; $PY m3_render.py "$@" 2>&1 | grep -v -i warn; }
# loop-like (Omni return -> start from original)
run 44_clip_05 164 41_clip_01 4 1.0 8 168
run 43_clip_02 134 43_clip_03 4 1.0 8 131
run 42_clip_03 173 41_clip_01 4 1.0 8 172
run 43_clip_05 181 43_clip_01 4 1.0 8 179
# chain clip -> restart clip, entering B mid-clip (vs current: closest frame + 12 between to B0)
run 45_clip_06 142 42_clip_01 38 1.0 8 120
run 44_clip_03 191 44_clip_06 27 1.0 8 131
run 45_clip_02 106 43_clip_03 48 1.0 8 131
run 45_clip_06 120 43_clip_04 28 1.0 8 120
# direct seams with overlap past the anchor: moving crossfade A[a+k] x B[k] (i=a+h, j=h)
run 44_clip_01 146 44_clip_03 6 1.0 12 140
run 44_clip_01 146 44_clip_02 6 1.0 12 140
run 44_clip_06 139 44_clip_07 6 1.0 12 133
