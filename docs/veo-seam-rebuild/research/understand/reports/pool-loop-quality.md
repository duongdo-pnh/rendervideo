# Slice report: pool.py, assemble.py, quality.py, face_id.py, and the loop/pool branches of veo_worker

## 0. Is any of this used in production?
I read a DB copy (`/tmp/claude-1000/s/281335608347/scratchpad/pool_slice.db`). Jobs 12–45 contain **no `pool` job and no `loop` job**: 2 are `original` (jobs 12, 13) and the rest are `continuation`. Only tests exercise `pool.py` (`tests/test_veo_pool.py`). `jobs.MODES = ("continuation","pool","loop")` (veo_source/jobs.py:19), so the forward+reverse path in `assemble.assemble` can only be reached by legacy jobs (veo_worker.py:1046-1057).

## 1. pool.py: a "video textures" prototype
- **Features** (pool.py:32-52). Each frame becomes a gray image resized with INTER_AREA to 72x128, then Gaussian-blurred with σ=1, giving a 9216-d vector. There is no luma/color normalisation, no position alignment and no face weighting. The render-time color/position ramps are not applied either, so graded seams are scored on raw frames.
- **Distances** (pool.py:55-60). A full N×N matrix of RMS gray distances. For 30 clips × 192 frames (5760 frames) that is about 265 MB float64 plus a 133 MB Gram matrix, which fits under a 6 GB cap.
- **Transitions** (pool.py:63-112). The cost of playing frame i and then jumping to frame j is mean_{k∈[-2,1]} d(i+1+k, j+k) / median_step, which needs at least 3 of the 4 pairs.
  - The window is a 4-frame box (about 83 ms) with no weighting and no explicit velocity term. So "dynamics preserving" is weak: at most ~2 steps separate same-pose/opposite-direction pairs, against typical pose gaps of 6–9 steps.
  - It forbids jumps within the same clip closer than `NEAR=48` frames.
  - For each i it keeps the `PER_CLIP=2` best targets per clip with cost ≤ `JUMP_MAX=12`.
  - The vectorised `shift` trick (pool.py:75-85) is worth keeping.
- **Blind spot.** The window needs frames i+1..i+2, so a cut at a clip's last frame cannot be scored. My probe returned `inf` for 4 of the 10 real seams.
- **Inserted frames** (pool.py:115-117, 146). 0 interpolated frames if cost ≤ 1.5. Otherwise `min(12, ceil(1.5·cost))`, so any cost ≥ 8 gets 12 frames (0.5 s). The frames come from `render._frames` (render.py:470-473) via `Interpolator.between` (render.py:523-537): DIS flow, bidirectional warp, then a linear cross-dissolve. **This is the "0.5 s blurry morph" mechanism.**
- **Chain search** (`plan`, pool.py:131-186). This is a beam search, not a DP.
  - Beam size is `BEAM=200`, deduplicated by (entry row, output second) and ranked by score per output frame.
  - Score = jump cost + `REUSE_PENALTY` 4 per reused second + a short-segment penalty (1 at 48 frames, falling linearly to 0 at 96). `MIN_SEGMENT=48`.
  - Once the rest of the current clip covers the target, it is forced to finish (pool.py:154-157) and never explores jumping out of it.
  - It reruns once per clip start (pool.py:233-239).
- **`duplicates`** (pool.py:198-214) drops a clip when its mean frame-by-frame distance to an earlier clip is below 0.6× the median step.
- **The worker can undo pool's choice.** After `pool.build`, it passes the parts through `choose` → `seams.plan`, which may re-trim and re-bridge them, and then through `even_pace`, which retimes (veo_worker.py:960-969).

### Measured with pool's own code on real clips
Script: `/tmp/claude-1000/s/281335608347/scratchpad/understand/pool_probe.py`. Costs are in multiples of the median step.

| Seam | A[cut] vs B[0] | 4-frame window at actual cut | Best window, A last 3 s × B first 2 s |
|---|---|---|---|
| 44 c01→c03 | 1.97 | 2.15 | 2.14 |
| 44 c03→c05 | 1.72 | inf | 2.52 |
| 44 c05→c06 | 3.07 | 2.92 | **1.90** |
| 44 c06→c07 | 1.74 | 2.29 | 2.10 |
| 45 c01→c02 | 1.37 | inf | 1.94 |
| 45 c02→c05 (Lite restart) | **13.47** | 13.35 | 10.77 |
| 45 c05→c06 | 1.39 | inf | 2.18 |
| 41 (Omni), 3 seams | 2.85–2.98 | 2.92–3.18 / inf | 2.87–3.00 |

The table excludes self-overlap, so "best window" is only ever a different cut, not a better copy of the same one.

**What the numbers say:**
- **Continuation seams are already 1.4–3.1× a normal step at the raw anchor.** No candidate in the searched neighbourhood gets under 1.5 (the direct-cut level).
- **Searching cut points afterwards gains little.** It improves the seam by ≤0.3× in most cases and by 1.0× in one case. Clip B is generated from A's cut frame, so the real cut decision happens when the anchor is chosen (continuation.anchor), before B exists.
- **Measured across clips, there are almost no clean cross-clip transitions.** Outside the first second, no frame has any cross-clip jump ≤ 1.5. The median best cross-clip jump is 6.9–8.8× (frames 24–96) and 6.2–7.2× (frames 96–192). As pool is written, nearly every jump would therefore get the 11–12-frame morph. This matches the job-12 note at pool.py:16-18.

## 2. assemble.py
- **Legacy ping-pong.** `make_pair` (assemble.py:169-179) trims to `keep`, reverses, drops the duplicated turn frame and concatenates. `join_pairs` (assemble.py:182-207) joins pairs with an ffmpeg `xfade=fade` of `BLEND_FRAMES=2`, or with a plain concat. `assemble` (assemble.py:223-277) cycles through the clips until the target length is reached. There is no seam selection beyond `pick_turn`.
- **Still-live utilities:** `probe`, `ffmpeg_bin`, `target_size`, `fit_size` (lanczos, CRF 12), `source_seconds`, `AssembleError`.
- **`loop_to`** (`-stream_loop`) only runs for non-chain, non-pool/loop/original modes (veo_worker.py:1074-1081), which in practice means legacy jobs only.

## 3. quality.py
- **Measurement.** Everything runs on gray frames resized to 72x128 (`small_size`, quality.py:41-47) and scored as mean absolute difference (0–255).
  - `diff` (quality.py:66-68) is a pure-Python loop over bytes.
  - `frame_steps` (quality.py:74-85) uses ffmpeg `tblend=difference` + `signalstats` YAVG.
- **Thresholds** (quality.py:34-37):
  - `START_MAX=3`
  - a cut is flagged if peak ≥ max(`CUT_MIN=5`, `CUT_RATIO=6`×median)
  - `STILL_MAX=0.08`
- **`check_source` cannot see morphs** (quality.py:196-204). All 22 finished jobs report `ok`, with peak 1.13–3.49 (below 5). Job 45's seam is 13.5× in pool units, yet the reported peak was 2.21. The 12-frame bridge spreads the change into roughly 1× per frame, so a per-frame step test can never catch a morph.
  - It is also the only gate in `seams.retry_output` (seams.py:368).
- **`pick_turn`** (quality.py:123-135) picks the frame with the lowest smoothed speed in [6.0, 7.63] s. The idea (cut at low velocity) is sound; it is used only by legacy assemble and `check_clips`.
- **`judge_steps`** is reused by continuation (continuation.py:676, 835).
- **Three incompatible "step" units exist:**
  - quality: mean-abs, unblurred
  - pool: RMS, blurred, normalised by median
  - `render._step` (render.py:77-79): mean-abs float on `_small`

  On top of these, `continuation.drift` (continuation.py:108-117) is a z-scored Lab-L measure. Thresholds therefore cannot be compared across modules.

## 4. face_id.py
- **Model.** ArcFace buffalo_l on CPU, detector at 320×320, about 0.2 s per 720x1280 frame. It scores the largest face. The reference embedding is cached by (path, mtime), and every function returns `None` when no face or no model is found (face_id.py:226-277).
- **Where it is used:**
  - Anchor ranking: `(best_face − face)/FACE_STEP(0.03)` is added to the cost, and a frame with no face gets 3.0 (continuation.py:643-656).
  - Clip rejection: base − median > `FACE_DROP_MAX` 0.3 **and** median < 0.45 (continuation.py:690-705, sampled every 12 frames).
  - Worker `_face_cut`: score below 0.8× the first clip's median for 12 frames, sampled every 6 (veo_worker.py:414-435).
  - Seam risk is forced to 2 if same-face < 0.30 (seams.py:90-97).
  - Face crops for AGY (seam_agent.py:377, 551).
- **Cost.** A dense N×N face term is out of reach (~38 s per clip if every frame is scored). Sampling every 6 frames (≈6 s per clip) and interpolating is affordable as a per-frame cost.

## 5. Verdict for a principled rebuild

**Reusable building blocks:**
1. **`pool.features` + `distances`.** Keep the matrix machinery, but compute it on *render-graded* frames, apply `drift`-style luma normalisation, and add a face/hand-region weight.
2. **`pool.transitions`' vectorised window.** Replace the 4-frame box with a weighted window (Schödl-style, about ±4 frames). Add an explicit velocity term, using DIS flow already available as `render._flow_step` / `_motion_gray`. Add a backward-only window so that cuts at a clip's end can be scored.
3. **`pool.duplicates`**, unchanged.
4. **Replace `plan` with an exact DP** over (row, frames_out) under the duration constraint. With N≈960 rows, T≈720 output frames and ≤2·C sparse edges per row, that is about 0.7 M states: exact and fast, with none of the beam's forced-finish bias.
5. **`face_id.similarity`**, sampled, as a per-frame identity cost.
6. **`quality.frame_steps`/`judge_steps`** to detect cuts inside a clip, and **`pick_turn`'s low-speed idea** as a per-frame "good cut moment" cost.
7. **`assemble.probe`, `fit_size`, `ffmpeg_bin`.**

**Dead weight or harmful:**
- The ping-pong code in assemble.py: `make_pair`, `join_pairs`, `pairs_needed`, `total_frames`, `clip_keep`, `assemble`, `covered_seconds`, `expected_keep_seconds`.
- The voting reference in `quality.check_clips`, which serves the old original mode.
- **`check_source` as an acceptance gate**: it is structurally blind to bridged seams.
- **Pool's bridging policy** (`JUMP_MAX=12`, `JOIN_MAX=12`, `ceil(1.5·cost)`): it produces exactly the cross-dissolve morph the user complains about.

**Design implication:** for continuation, the measured seam floor is 1.4–3× a step at the anchor, and searching afterwards cannot get below it. A rebuild should score cut candidates *before* generating the next clip (anchor = transition target), using the same windowed and velocity-aware distance, and keep afterwards only small trim/bridge adjustments around that anchor.
