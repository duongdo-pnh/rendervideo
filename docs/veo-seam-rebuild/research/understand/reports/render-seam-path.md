# How a seam is produced at render time (render.py + seams.py)

## 0. Which path actually runs
- **`smart_seams` is unset for every job from 27 to 45** (DB copy). So every stored result came from **`render.tune_seams`** (veo_worker.py:1016-1017). `seams.plan/verify/retry_output` (veo_worker.py:946, 1062-1066) have never produced a stored job.
- Job 45 used `agent_cuts=True`, so nothing was scored: the clips were joined straight (veo_worker.py:1016) and stall cutting was off.
- **Instability source:** when the job has no `smart_seams` key, the "Re-assemble" checkbox in VeoJobsTab.tsx:80 defaults to **on** (`smart_seams !== false`). Re-assembling any old job from the UI therefore switches it to a different algorithm (`plan`), with different metrics, a different search space and different thresholds.

## 1. The part tuple (render.py:240-242, 436-444)
| idx | meaning |
|---|---|
| p[0] | clip path |
| p[1] | `keep`: number of frames read from the start of the file. The tail cut is `p[1] -= m` (render.py:322, seams.py:240) |
| p[2] | colour ramp `(gain, shift)`, applied gradually with t=i/(keep-1) (`_grade`, render.py:30-46) |
| p[3] | position matrix (`apply_move`), same ramp |
| p[4] | colour of the first frame (Omni repaint); mixed with p[2] |
| p[5] | **`_join`** (render.py:12): number of interpolated frames inserted *before* this clip. 0 = straight join. `restart` = JOIN_FRAMES = 12, `regen`/repaint = 6 (veo_worker.py:141, 244, 252-260) |
| p[6] | **`_head`** (render.py:17): frames dropped at the start. Default is 1 for a straight join (frame 0 duplicates A's anchor) and 0 otherwise. The head cut is `p[6] += n` |

`_frame_count` = Σ(keep − head + join) (render.py:25). Because the ramp is re-normalised to the new `keep`, a tail cut also changes the grading of every remaining frame of A (consistent in `score`/`_preview`).

## 2. `_scan` (render.py:104-135)
One pass over the clip. It returns:
1. the median of `_step` (mean |Δgray| at `small_size`) over the whole kept clip. This becomes `normal`.
2. raw BGR frames for the last `window` frames and frames head..head+window.
3. optionally a per-step p98 of DIS-FAST flow at 180x320, which is **unused** by the scoring.

`tune_seams` uses window = 8+3+2 = **13** (render.py:257). `plan` uses **30** (seams.py:246, 251).

## 3. `_SeamMotion.score(m, n, bridge)` (render.py:221-237)
Let ka = keep_a − m, first = head + n. All frames are graded with `_grade` and **do not** get `adjust_detail` or the handoff.
- `ratio = step(A[ka-1], B[first]) / (bridge+1) / normal`. **The bridge is never rendered.** The raw step is simply divided by bridge+1.
- `va` = flow(A[ka-1-3] → A[ka-1]) / 3, `vb` = flow(B[first] → B[first+3]) / 3, `j` = flow(A[ka-1] → B[first]) / (bridge+1). Flow is DIS-MEDIUM at 360x640.
- `motion = (p98|j−va| + p98|vb−j|) / (2·typical)`. If there are too few frames: `ratio/2·2`.
- `score = max(0, motion−1.5) + max(0, ratio−2.0)`. Returns `(score, motion, ratio)`.

`typical` (render.py:188-206) is the same acceleration measured at 3 centres in A's tail (keep−4, −6, −8) and 3 in B (head+8, +10, +12). Its median is floored at max(.05, 0.25·median p98 speed).

## 4. `tune_seams` search (render.py:240-327)
- **Gate:** a seam is searched only if the base cut has motion > 2.0 **or** ratio > 2.0 (render.py:276). Otherwise it is kept as is.
- **Grid:** m∈0..3, n∈0..8, bridge ∈ `{join} ∪ range(max(join,3), 7)` (render.py:278).
  - For join=0 this is {0,3,4,5,6}. Bridges of 1-2 frames are impossible.
  - **For join=6 or 12 it is only {join}.** Restart and repaint seams can never change their bridge.
- **Cost:** `score + 0.04(m+n) + 0.03(bridge−join)` (render.py:274). The lowest cost wins.
- **Agent:** AGY may pick from up to 4 options whose score is ≤ 1.25·best + 0.25 (render.py:290-301). Options are de-duplicated on (m,n) only, so the bridge count is ignored.

## 5. `_frames` at a seam (render.py:436-485)
For each kept frame, in this order:
1. `_grade` (ramps), then `adjust_detail(detail[k])`.
   - `detail_levels` (render.py:357-393) pulls every clip toward the geometric-mean Laplacian variance when max/min > 1.2.
   - Unsharp mask or Gaussian blur, clamped to ±1.0.
   - It depends on **all** clips, so changing one clip regrades all of them.
2. On B's first kept frame, if join < 12: `_handoff` (render.py:399-413).
   - `carry` warps A's last frame onto B's pose.
   - If min(|moved−B|, |A−B|) > 3·step(prev→last) + 1, the detail handoff starts.
   - `follow` = True means the warp is trusted, i.e. the carry moved A by ≤ 0.5·gap.
3. If join > 0: `join` bridge frames from `_bridge_frame`.
   - With no handoff it uses `Interpolator.between`. That is **not RIFE or any learned model.** It is the Super-SloMo linear flow approximation: DIS-MEDIUM bidirectional flow at half resolution, F_t0 = −t(1−t)F01 + t²F10 (render.py:536), two backward warps and a linear blend. There is no occlusion or visibility mask.
   - With a handoff it uses `carry(last, B, ease(t))` (flow on Gaussian-blurred gray, flow blurred σ=6 at half resolution, render.py:551) or a plain cross-fade.
4. The handoff runs for 18 frames (`_handed`, render.py:429): a blend of `carry(A_last → B_j)` with B_j, weight smoothstep((j+1)/19). The single still frame of A is warped across 0.75 s of B's motion.

**Restart seams (join=12 ≥ HANDOFF_JOIN_MAX):** 12 frames of `between` between two different poses = 0.5 s. This matches the reported ~0.5 s blurry morph.

## 6. Re-timing after the join (render.py:591-795)
- **`stall_map`** (render.py:662-696): drops frames where the 5-frame mean flow is < 0.7·median for ≥ 6 frames (speed-up ≤ 2.5x, total ≤ 10%). Nothing is cut within **±12 frames of a seam** (render.py:689).
- **`pace_map`** (render.py:602-624): cumulative (flow − 0.25·med)+ + 0.15·med, box-smoothed over 25 frames, inverted, shift ≤ 8 frames. **It has no seam protection.**
  - A seam step that is large in flow p98 gets *more* output time.
  - Positions with fractional part in 0.3-0.7 become `nudge` frames (render.py:768-779): the nearer frame is warped toward the other one.
  - So pacing **inserts an unplanned synthetic frame across the seam**, warping A toward B (or the reverse) with flow between two separately generated frames.
  - Observed: 294-332 of ~720 output frames are nudge frames (jobs 41/43/44/45), and max_shift reaches 6.08.
  - It can split a seam pop over 2 frames (verify then reads lower) or create a warp artifact on a face or hand.
- **`seams_at`:** `render` records x = at + join/2 (render.py:817). `even_pace` remaps it as argmin|pos−x| (render.py:747).
  - Jobs ≤ 45 have no `pace.seams_at`, so their stored `seams_at` are pre-pace positions. They are wrong by up to 78 cut frames (job 43).

## 7. seams.py (`plan`), which has not been used yet
- **`_options`** (seams.py:115-164):
  - Pre-filter: raw pixel step for m, n ∈ 0..24, cost `step/normal + .04(m+n)` (seams.py:126), keeping the top 10 pairs plus (0,0).
  - Bridges {0,1,2,3,join}, cost `score + .1·motion + .05(m+n) + .08·bridge` (seams.py:138). Motion is **double counted**, since `score` already contains it.
  - Up to 6 options are previewed. It exits early when the base preview cost is ≤ .55 (seams.py:162).
- **`_preview`** (seams.py:68-112): renders the real tail, bridge, handoff and lead frames.
  - `risk = max(regionStep/3, rawStep/6, motion/3, flowErr/2.5)`, forced to 2 if face similarity < .30.
  - `cost = risk + .035(m+n) + .055·bridge`, valid if risk ≤ 1.
  - `measure` (seams.py:40-52) uses **mean abs pixel diff** at 180x320 per MediaPipe region, normalised by the median of the 4+4 neighbouring deltas, with floors 1.25 (whole image) and 2.5 (regions).
- **`verify`** (seams.py:281-316): same `measure` on the final file, warns at > 3.
- **Budget** (seams.py:256, 266): `allowance = spare // remaining`, and `spare` is reduced by the *maximum* over all valid options, not the chosen one. This makes the result order dependent.
- If AGY rejects everything, or no option is valid, the **original cut is kept**, even when it is the worst one (seams.py:226-230).

## 8. Measured on real clips (graded without p[2..4], DB copy, 6 GB cap)
Job 43 (4 clips, Lite/Omni/restart):

| seam | join | normal | typical w13 / w30 | base (score, motion, ratio) | grid options scoring exactly 0 |
|---|---|---|---|---|---|
| 1 | 0 | .616 | .707 / .712 | 3.53, 1.99, **5.05** | 75 of 252 |
| 2 (restart) | 12 | .622 | **.149 / .195** | **0.0**, 1.42→1.08, 0.42 | – |
| 3 | 0 | .586 | **.453 / .372** | 4.17→**4.69**, 2.40→**2.91**, 5.28 | 99 of 252 |

- **Seam 2:** the restart seam is a raw 5.5x jump (the best straight cut has motion 5.6). Divided by 13 it reads 0.42, so the gate never fires and it is never searched.
- **Seams 1 and 3:** (0,0,3) scores 0 with ratio 5.05/4 = 1.26, so a 3-frame morph "solves" any step.
- **Job 44, keep perturbed by 0/−1/−2/−4 frames:**
  - Deterministic (two identical d=0 runs).
  - Base motion swings 0.96→2.49 on a 4-frame change.
  - Every seam above the gate picks **(0,0,+3)** in every run. Trimming is never chosen.
- **Stored jobs match:** 28, 31, 32, 41 and 43 all show "+3 frames, before≈4×after" (e.g. 4.93→1.23). Job 42 clip_05 kept motion 2.34, because nothing in m≤3, n≤8 could fix the reversal.

## 9. Tunable constants affecting cut choice
- **Gates and search space (render.py):**
  - SEAM_RATIO_MAX 2.0 (job 44: 2.24 not fixed).
  - SEAM_TRIM_MAX 3 (job 19).
  - SEAM_JOIN_RANGE (3,6).
  - SEAM_HEAD_MAX 8, SEAM_HORIZON 3, SEAM_MOTION_MAX 2.0 (job 37 reversals).
  - SEAM_MOTION_OK 1.5 ("division makes interpolation always look better").
  - SEAM_AGENT_SLACK (1.25, .25) (jobs 37/41: agent made seams worse).
  - SEAM_OPTIONS 4.
- **No justification given:**
  - tune_seams cost weights .04/.03.
  - typical floors .25·speed and .05, centre offsets (0,2,4)/(4,6,8).
- **Detail, handoff and bridges:**
  - HANDOFF_FRAMES 18, HANDOFF_GATE (3,1), HANDOFF_TRUST .5, HANDOFF_JOIN_MAX 12 (all job 43).
  - DETAIL_RATIO_MIN 1.2, DETAIL_LIMIT ±1, DETAIL_SAMPLES 6.
  - JOIN_FRAMES 12, REPAINT 6, LOOP 4.
- **Pacing and stalls:**
  - PACE_WINDOW 24, SHIFT_MAX 8, NOISE .25, FLOOR .15, SNAP .3, MIN_ADVANCE .35, STRETCH_MAX 1.06 (job 29/37/42).
  - STALL_RATIO .7, MIN 6, TARGET .9, SPEEDUP 2.5, CUT_MAX .1 (job 29), SEAM_GUARD 12 (job 44).
- **seams.py (no justification given):**
  - pre-filter m,n ≤ 24, top 10.
  - weights .04 / .1 / .05 / .08 and .035 / .055.
  - risk divisors 3/6/3/2.5, face .30, early exit .55, verify > 3.
  - measure floors 1.25/2.5, region radii .44/.29/.38.
  - seam_agent SEAM_TAIL/HEAD 4.

## 10. Weaknesses
1. **The bridge is modelled, not measured.** `ratio/(bridge+1)` and `j/(bridge+1)` reward any morph. Search collapses to "insert 3 frames", the 0.5 s Lite morph is invisible to the score, and `after` values are fictitious.
2. **Restart and repaint seams are effectively unsearchable.** They have a fixed bridge (render.py:278), the gate is masked by the division, and there is no handoff at join ≥ 12.
3. **Search space too narrow.** m ≤ 3 cannot reach an earlier pose or phase to fix a reversal (job 42), and 1-2-frame bridges are excluded. The cut is chosen only locally, never jointly with the anchor or the duration.
4. **Hinge scoring creates massive ties.** 75-99 of 252 options score exactly 0, so the choice is "least intervention under threshold", not the smoothest cut. Near the 1.5 / 2.0 edges a few hundredths flip the decision, and the binary gate means motion 1.99 is never improved.
5. **Inconsistent metrics between stages.**
   - Seven different motion measures: score (pixel diff at small_size, DIS-MEDIUM 360x640), scan (DIS-FAST 180x320), the `_options` pre-filter (pixel), `_preview` (regional pixel diff on real frames), verify (same, on the final file), pace/stall (DIS-FAST p98), pool.
   - Each stage uses its own thresholds (2.0 / 2.0, risk ≤ 1 i.e. 3/6/3/2.5, verify > 3).
   - The score ignores `adjust_detail` and the handoff that render applies. That is precisely the Lite↔Omni detail pop (sharpness ~2300 vs ~1100).
6. **Noisy normaliser.** With window 13 B contributes only 1 of the 6 `typical` samples, and `typical` moves 25-30% between window 13 and 30. The same seam scores differently in `tune_seams` and `plan`.
7. **Pixel-diff metrics favour blur.** `measure` and `ratio` read a blurred morph as smooth; only `same_face` on one middle frame guards against it.
8. **Re-timing alters seams.** `pace_map` has no seam guard and puts `nudge` warps across the seam, and 40% of output frames are synthetic. The seam the cut search optimised is not the seam that is shipped, and verify measures the post-pace version under a different definition.
9. **Instability sources.**
   - The UI default silently switches algorithm (VeoJobsTab.tsx:80).
   - AGY's LLM choice among slack options, judged from 4+4 still frames.
   - Any change in keep_frames (QA or agent review) or in one clip's sharpness regrades every clip and moves base motion by up to ±1.5.
   - Greedy budget order in `plan`, and the batches of 6 sent to AGY.
   - Rejected or invalid seams revert to the original cut.
   - Flow and decoding themselves are deterministic (identical reruns).

Caveat: my reconstruction omits the p[2..4] colour/position ramps, so my absolute straight-cut ratios (≈4-5) are higher than the stored ones (≈0.4-2.3). The structural findings (the bridge division, ties, the w13/w30 drift, the restart gate) do not depend on this.

Scripts are in /tmp/claude-1000/s/281335608347/scratchpad/understand/scripts/ (`seamgrid.py`, `stability.py`).