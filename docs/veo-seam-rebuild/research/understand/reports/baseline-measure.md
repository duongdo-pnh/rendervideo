## Seam-quality baseline for the existing Veo outputs (jobs 27-45)

I measured 40 seams in 13 finished `source.mp4` files. The two strongest seam-specific signals are a stall or freeze in the first 0.5 s of clip B (it follows a 2x speed burst) and a sharpness pop. Clean cut-point jumps are not the main problem. The repo was not changed, only a copy of the DB was read, and every heavy run went through `systemd-run` with a 6 GB cap, one video at a time.

**Files** (all in `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/`):
- Measurement script, one job per run: `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/measure.py` (usage: `measure.py <job> <db_copy> <out_dir>`)
- Runner for all jobs: `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/run_all.sh`
- Tables and flags: `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/aggregate.py`
- Speed and sharpness extras: `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/extra.py`
- Per-seam results: `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/seams.csv`
- Random-position results: `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/random.csv`
- Extra per-seam columns: `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/seams_extra.csv`
- Aggregates and thresholds: `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/summary.json`
- Raw per-job data (per-frame series, alignment, metrics): `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/job_<id>.json`
- DB copy: `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/jobs_copy.db`

### 1. What the DB holds (13 done jobs)
- **Common settings:** all jobs are `mode=continuation`, 24 fps, 720x1280, 684-759 frames, 4 clips (job 44 has 5).
- **Models:** job 41 is all Omni. Jobs 42-44 are Lite with `final_model=omni`. Job 45 is the only one with `agent_cuts` and `lite_only`.
- **`seams_at`:** only jobs 38+ have it, and it is the position before re-timing (`render.py:819`). No job stores `pace.seams_at`; that key is added at `render.py:747` but every row predates it.
- **Recorded vs measured positions:** the recorded values are off by up to 39 frames from the real positions in the final file (job 39: recorded 586, actual 547). Re-timing shortens everything after the stall cuts.
- **Per-seam records:** these are in `seams.csv` (`by`, `cut_tail`/`cut_head`, `added_frames`, `rec_before`/`rec_after`). Agent head cuts happened only in jobs 37-38: 6, 5, 8 and 6 frames. Added bridges were +3 frames, 7 times.

### 2. Method
- **Finding the seams.** Each output frame is matched to a frame of the used raw clips: normalised 54x96 grey thumbnails, a monotone alignment where the source frame advances 0-6 per output frame, and a jump to the next clip allowed only from frame 60 onward. For jobs 37-45 the mean match is 0.999 or higher and the cut is clear (for example A src 191 followed by B src 5). For the old jobs 27-32 the alignment is ambiguous; see the caveats.
- **Bridge length J:** copied from `_join_for` (`veo_worker.py:252`): restart 12, regen 6, Omni repaint 6, plus `added_frames`.
- **Metrics** (person box from the median MediaPipe face box; face detected in 98-100% of frames in every video):
  - `jump_whole` / `jump_face`: largest step in [s-3-J, s+3+J] divided by the median of 12 steps on each side.
  - `d12_face`: morph size, frame p-6 vs p+6.
  - `field_cos`: DIS flow, 3 steps before vs 3 steps after, outside ±J. Treated as missing when either side is below half the median speed.
  - `speed_ratio`, `freeze_n`: steps with speed below 0.25x median within ±(12+J).
  - `slow_min`: lowest 5-step mean speed within ±(12+J).
  - `sharp_face`: Laplacian variance of the face crop at full resolution, after / before.
- **Natural distribution:** 20 random positions per video, at least 40 frames from any seam, each computed for J in {0,3,…,18}. That gives 260 samples per J.

**Natural thresholds (J=0):**

| Metric | Threshold |
|---|---|
| `jump_whole` p95 | 2.20 |
| `jump_face` p95 | 4.94 |
| `d12` p95 | 1.80 |
| `field_cos` p05 | -0.28 |
| `slow_min` p05 | 0.34 |
| `freeze_n` p95 | 1 |
| abs(log2 speed) p95 | 1.41 |
| abs(log2 sharp) p95 | 0.29 |

The face is naturally very jerky: the median random `jump_face` is 1.66 and some videos reach a p95 of 5.9.

### 3. Worst 15 seams
J = bridge frames; frz = number of near-frozen steps.

| job·seam | t (s) | type, J | models | jump whole / face (peak at) | d12 | cos | speed | frz | slow | sharp | flags |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 37·1 | 6.58 | regen 6, agent cut 6 head | L>L | 3.71 / 2.97 (+3) | 1.34 | – | 0.30 | 6 | 0.19 | 0.72 | JUMP SPEED **FREEZE STALL** |
| 39·3 | 22.79 | regen 6 | L>L | 1.77 / 2.51 (+3) | 1.23 | -0.03 | 1.57 | 5 | 0.22 | 1.34 | **FREEZE** STALL |
| 39·2 | 14.67 | regen 6 | L>L | 1.94 / 2.19 (+2) | 1.10 | **-0.68** | 1.72 | 4 | 0.27 | 0.72 | **FREEZE** REVERSE STALL |
| 44·2 | 13.50 | direct 6 | L>O | 1.42 / 2.23 | 1.34 | 0.19 | 1.09 | 0 | 0.59 | **0.36** | **SHARP** |
| 43·3 | 23.21 | +3 bridge | L>O | 2.84 / 1.29 | 0.88 | 0.21 | 0.93 | 0 | 0.65 | **0.46** | JUMP **SHARP** |
| 44·1 | 5.83 | direct 0 | L>L | 3.04 / 4.27 | 0.65 | -0.18 | 1.26 | 2 | 0.37 | 1.01 | JUMP **FREEZE** |
| 29·1* | 7.62 | regen 6 | L>L | 1.36 / 1.03 | 0.84 | – | 8.9 | 1 | 0.45 | 1.12 | **SPEED** |
| 29·2* | 15.12 | regen 6 | L>L | 0.64 / 0.47 | 0.29 | – | 4.85 | 2 | 0.42 | 1.07 | SPEED **FREEZE** |
| 32·1* | 7.96 | regen 6 | L>L | 1.80 / 5.73 | 1.54 | – | 8.13 | 2 | 0.30 | 0.61 | **SPEED** SHARP **FREEZE** STALL |
| 37·2 | 14.21 | regen 6, agent cut 5 head | L>L | 3.01 / 5.54 (+3) | 0.61 | – | 0.39 | 2 | 0.28 | 0.90 | JUMP **FREEZE** STALL |
| 45·3 | 23.58 | direct 0 | L>L | **3.63** / 2.18 | 0.61 | – | 1.05 | 0 | 0.38 | **0.70** | **JUMP SHARP** |
| 27·2* | 16.46 | regen 6 | L>L | 1.23 / 0.28 | 0.58 | -0.06 | 6.12 | 0 | 0.76 | 1.31 | **SPEED** |
| 38·2 | 15.67 | restart 12, agent cut 6 head | L>L | **4.60** / 1.94 (-8) | 1.66 | -0.02 | 1.11 | 0 | 0.57 | 1.92 | **JUMP** SHARP |
| 38·1 | 7.67 | regen 6 | L>L | 3.66 / 2.46 | 0.98 | -0.11 | 1.30 | 1 | 0.61 | 0.65 | JUMP SHARP |
| 44·4 | 26.62 | direct 0 | L>L | 2.83 / 4.83 | 1.11 | **-0.62** | 1.06 | 0 | 0.35 | 0.86 | JUMP REVERSE |

Bold = more than 1.5x past the natural threshold ("strong"). \* = old job; seam position uncertain (see caveats).

### 4. Aggregates
- **Flag rule check.** Seams vs random positions under the same rule: any flag 75% vs 28%; two or more flags 40% vs 8%; any strong flag 32% vs 6%. "Any flag" fires at random 28% of the time, so read "two or more flags or a strong flag" as **visibly bad**. That is about **13-16 of 40 seams, and 14 of 25 in jobs 37-45**.
- **Share of seams past the natural limit** (5% expected by chance; seam median vs random median in brackets):

| Metric | Share past limit | Seam median | Random median |
|---|---|---|---|
| `jump_whole` | **32%** | 1.95 | 1.36 |
| Sharpness pop | **32%** | 0.34 | 0.08 |
| Stall (`slow_min` < p05) | **22%** | 0.46 | 0.62 |
| Freeze | **18%** | – | – |
| Direction reversal | 14% (4/29) | `field_cos` -0.06 | 0.47 |
| Speed | 12% | – | – |
| Morph (d12) | 2% | – | – |
| `jump_face` | 0% | – | – |

- **Which failure dominates.** In jobs 37-45 the leading failures are jump (10/25), sharpness (10/25), stall (7/25) and freeze (5/25). Most of the jumps belong to the same burst-then-stall mechanism:
  - The peak step is usually **2-3 frames after the cut, inside clip B**, not at the cut itself: 14 of 40 seams have the peak at +2 or +3.
  - Clip B's head plays at a median of 1.2 source frames per output frame, and 10 of 40 seams reach 1.6x or more (job 45 seam 1: 2.2x). Clip A's tail plays at 0.83, and B settles to 1.0 later on.
  - The source indices show `even_pace` speeding up B's slow Veo start, after which B's own pause appears about 6-9 frames past the seam. Example, job 37 seam 1: B src 5, 7, 9, 11, 12, 12, 13, 13, 13, with speed falling to 0.05x median.
  - `STALL_SEAM_GUARD` (`render.py:659`) stops stall cutting within ±12 frames of a seam, so those post-seam pauses stay in the video.
- **Direction.** The motion after the cut is uncorrelated with the motion before it (median `field_cos` -0.06 vs 0.47 naturally). Only the extreme reversals are flagged: 39·2, 44·4, 31·1 (-0.83) and 37·3.
- **Sharpness by model pair** (face sharpness of B's first frame / A's last frame, median):

| Pair | Ratio | n |
|---|---|---|
| L>L | 0.91 | 30 |
| L>O | 0.855 | 4 |
| O>L | 1.06 | 3 |
| O>O | 0.92 | 3 |

  B's first frames are softer than A's last and recover about +17% within 12-18 frames on L>L. In other words, the frame clip B starts from is a softer, re-encoded copy. The worst cases are Lite to Omni (0.36 and 0.46) and Omni to Lite restarts (1.7-1.85).
- **Correlation with settings** (small n, treat as a hint):

| Group | Bad (2+ flags or strong) |
|---|---|
| Agent head cut > 0 | 4/4 flagged, 3 strong (jobs 37-38) |
| No head cut | 26/36 flagged, 10 strong |
| Agent-chosen seams | 6 strong of 13 |
| Seams without the agent | 7 strong of 25 |
| Regen (J=6) | 8 strong of 17 |
| Direct | 4 strong of 18 |
| Restart (J=12) | 1 strong of 5 |
| +3-frame bridges (`added_frames`) | 1 strong of 7, the cleanest group (median severity 0.91) |
| Job 45 (`agent_cuts`, no stall cutting) | 3/3 flagged, 1 strong (seam 3: jump 3.63 plus sharpness 0.70) |

- **Mixed models.** Seams that mix Lite and Omni were all flagged, mostly for sharpness (lite>omni 4/4).
- **Morphs.** Restart morphs barely register on d12 (only job 45 seam 2 at 2.16 vs p95 1.80). 12-frame bridges spread the change out, so they read as a soft drift rather than a jump.

### 5. Caveats on reliability
- **Old jobs 27-32: seam position uncertain.** Clip A's tail is pulled toward B's first frame for 32-93 frames, and the aligner calls those warped A frames "B frame 0" while motion stays normal. I place the seam where B starts moving (`p_motion`-2). Their `hold` column and the 8.9x / 6.1x speed ratios are artefacts of that ramp, not proven defects. Base conclusions on jobs 37-45 (25 seams).
- **Bridge length is assumed, not measured.** In jobs 37-45 no repeated in-between frames are visible at regen seams (A 189 is followed directly by B 3), so the regen J=6 may not exist in the output, or re-timing absorbed it. Restart bridges are visible (job 38: A frame 191 repeated 7 times).
- **The face metric is noisy.** `jump_face` p95 of 4.9 is driven by Veo's natural jerkiness and by re-timed frames. Whole-frame jump, stall, freeze and sharpness separate seams from random positions much better.
- **The natural baseline is the same re-timed video,** so it already contains pace artefacts. Thresholds are pooled over 13 videos; per-video p95 for `jump_face` ranges from 2.3 to 5.9.
- **`field_cos` was usable for only 29 of 40 seams.** The rest have one side slower than half the median speed.
- **Sharpness is measured on the 1.4x face crop.** Absolute values (178-1095) are not comparable with the earlier whole-frame figures (about 2300).
- **None of this is a perception test.** "Visibly bad" means two or more flags or a strong flag, a rule that fires at 6-8% of random positions.

To re-run against a future rebuild: run `run_all.sh`, then `aggregate.py` and `extra.py`. Compare seams that are two or more flags or strong, `jump_whole` past the 2.20 p95, the share of seams with a stall within 24 frames, and the B-head playback rate (target about 1.0).