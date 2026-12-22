#!/bin/bash
cd /tmp/claude-1000/s/281335608347/scratchpad/design/transition-search
PY=/home/render-3090-tk/code/rendervideo/venv/bin/python
R="systemd-run --user --scope -q -p MemoryMax=4G -p MemorySwapMax=0"
$R $PY features.py feat 41/clip_01 41/clip_02 41/clip_03 41/clip_04 42/clip_01 42/clip_02 > log1.txt 2>&1 &
$R $PY features.py feat 42/clip_03 42/clip_04 42/clip_05 43/clip_01 43/clip_02 43/clip_03 > log2.txt 2>&1 &
$R $PY features.py feat 43/clip_04 43/clip_05 44/clip_02 44/clip_03 44/clip_04 44/clip_05 > log3.txt 2>&1 &
$R $PY features.py feat 44/clip_06 44/clip_07 45/clip_01 45/clip_02 45/clip_03 45/clip_04 45/clip_05 45/clip_06 > log4.txt 2>&1 &
wait
echo ALLDONE
