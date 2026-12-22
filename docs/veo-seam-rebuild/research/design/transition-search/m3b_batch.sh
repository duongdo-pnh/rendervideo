#!/bin/bash
cd /tmp/claude-1000/s/281335608347/scratchpad/design/transition-search
PY="systemd-run --user --scope -q -p MemoryMax=4G -p MemorySwapMax=0 /home/render-3090-tk/code/rendervideo/venv/bin/python"
run(){ echo "### $*"; $PY m3b.py "$@" 2>&1 | grep -v -i warn; }
run 44_clip_05 164 41_clip_01 4 1.0 8 s
run 43_clip_02 134 43_clip_03 4 1.0 8 s
run 43_clip_05 181 43_clip_01 4 1.0 8
run 45_clip_06 142 42_clip_01 38 1.0 8 s
run 44_clip_03 191 44_clip_06 27 1.0 8 s
run 45_clip_02 106 43_clip_03 48 1.0 8
run 44_clip_01 146 44_clip_03 6 1.0 12 s
run 44_clip_06 139 44_clip_07 6 1.0 12
