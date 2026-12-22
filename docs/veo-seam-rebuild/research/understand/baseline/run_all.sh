#!/bin/bash
cd /tmp/claude-1000/s/281335608347/scratchpad/understand/baseline
for j in 27 28 29 31 32 37 38 39 41 42 43 44 45; do
  systemd-run --user --scope -q -p MemoryMax=6G -p MemorySwapMax=0 /home/render-3090-tk/code/rendervideo/venv/bin/python measure.py $j jobs_copy.db . 2>&1 | grep -v "^W0000\|^I0000\|WARNING\|INFO:\|warn" 
done
echo ALLDONE
