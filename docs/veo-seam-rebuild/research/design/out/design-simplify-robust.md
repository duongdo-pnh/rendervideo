## title
One seam primitive: choose the cut by pose only (box-smoothed), compensate motion with a drop-only retime, keep two modes, and gate every change on a frozen jobs 37-45 benchmark

## summary
The cut choice flip-flops because the motion terms in the cost flip-flop, not because the search is too small. On 260 real seam pairs from jobs 41-45 (same input image), I perturbed each pair 4 ways: thumbnail size, a slight blur on B, a gamma change on A, and noise. A pose-only cost, box-filtered 5x5 before the argmin, moved the cut by 0.11 frames on average (max 3, 0.4% of cases moved more than 2 frames). Adding today's kind of speed and stall-count terms raised that to 1.9 frames on average (max 18, 31% moved more than 2 frames). So the design separates the jobs: the cut position comes from pose distance alone, with smoothing and hysteresis; the motion valley is fixed afterwards by one seam-local retime that only drops real frames; the bridge length comes from the measured, undivided residual through wide bins. AGY can only veto whole clips, using cached verdicts, and never ranks anything. In loop mode the search lands at A's last 1-4 frames and B's first 1-3 frames every time, so "which moment" is almost settled by construction. What remains is a residual of 3.3-4.3 normal steps. Blurring does not reduce it (σ=2 gives 3.6-4.2) and the whole-frame shift is under 1 px, so it is a small pose and hand difference that a 4-frame bridge spreads out, not texture. In continuation, A's cut is fixed when B is generated, so the only real lever is generating 2 Lite outputs and picking the better B. The plan deletes seams.py, tune_seams, the AGY seam and anchor rankers, handoff, pace_map/stall_map/nudge, pool, regen, agent_cuts, lite_only restarts and the original mode. It keeps two UI modes: Loop (Omni, default) and Continuation (Lite, economy). Any change must pass a fixed offline benchmark with determinism, stability, quality and duration gates.

## design
## 0. Principles (each one comes from a measured failure)
1. **Measure only what is rendered. Never divide by bridge+1.** Fact 4 shows the +3 "fixes" were bookkeeping.
2. **Only pose decides the cut position.** Motion terms make the argmin jump (measured below, section 6). Motion is fixed with time (the retime) instead of a different cut.
3. **Every quantity a cut depends on is local to its own clip pair.** detail_levels, grading and other clips must not move a cut. Thumbnails are z-scored luma, so grade and detail changes cancel out; the blur and gamma perturbations confirm this.
4. **One code path and one metric for all modes.** No algorithm switch on re-assemble (today VeoJobsTab.tsx:80 silently switches to `plan`).
5. **Deterministic, with hysteresis against the stored plan.** Every tie has a lexicographic tie-break.

## 1. New module `veo_source/stitch.py` (~350 lines). It replaces tune_seams, seams.py, pool.py and even_pace
Data structures:
```
Thumbs(clip_sha1): Z[n,160,90] float32 (z-scored luma, INTER_AREA), s = median_k |Z[k+1]-Z[k]|
                   cached in work/thumbs/<sha1>.npz
Segment(clip, start, end)            # real frames [start, end)
Seam(i_a, j_b, R, bridge, S_min, veto)
Plan(segments, seams, drops[], frame_map[], target_frames, version)
                                     # JSON, stored in output_info.plan
```
`plan(clips, mode, target_frames, prev_plan=None) -> Plan` is a pure function: the same clip bytes give the same plan. `render(plan)` grades, bridges and encodes once.

### 1a. Candidate windows (the only thing that differs between modes)
| mode / seam | A side i (last kept frame index) | B side j (first used frame) |
|---|---|---|
| loop (Omni start=end=original) | [len_A-24, len_A-1] | [0, 23] |
| continuation, direct | fixed: keep_A-1 (B was generated from it) | [1, 8] |
| last clip of the video | free (sets the duration, see 1e) | n/a |

### 1b. Cut selection (monotone and robust)
- D(i,j) = mean|Z_A[i] − Z_B[j]| / sqrt(s_A·s_B), on the ungraded z-scored thumbnails.
- S = uniform_filter(D, size=5, mode='nearest'). In continuation the grid is 1-D, so use a size-5 1-D filter.
- (i*, j*) = argmin S. Ties go to the larger i, then the smaller j.
- **Hysteresis:** if prev_plan has this clip pair and S[prev] − S[new] < 0.25 normal steps, keep prev. Re-assembly then never flips on tiny metric changes. The measured cost of keeping the old cut is ≤ 0.04 steps.
- Do **not** use plateau-centre (distance-transform) selection. I measured it as worse than box-smoothing: mean 1.15-1.75 frames, max 25. The δ-component grows and shrinks across long still stretches.

### 1c. Bridge from the measured residual (wide bins, no division)
R = D(i*, j*), undivided. The bridge length b is set by these bins:

| R | b |
|---|---|
| < 1.6 | 0 |
| < 3.0 | 2 |
| < 6.0 | 4 |
| ≥ 6.0 | VETO |

- The measured bands fall well inside the bins: direct Lite→Lite 1.9-2.65 gives b=2; loop Omni→Omni 3.3-4.3 gives b=4; restart Omni-return→Lite 4.6-5.7 is a seam type that is deleted.
- On re-assembly, reuse the stored b unless R has moved more than 0.3 past a bin edge.
- Bridge frames are `Interpolator.between` with b ≤ 4. This never goes back to the 12-frame morph (fact 8).

### 1d. One retime: seam-local and drop-only (replaces pace_map, stall_map, nudge and the ±12 guard)
- Window: ±24 output frames around each seam. Bridge frames are never dropped.
- A frame k+1 is a drop candidate if d(k,k+1) < 0.6 and d(k,k+2) ≤ 1.2, where d is the real distance between the two frames, so a drop can never create a jump.
- No two adjacent frames are dropped, so speed-up is capped at 2x.
- Candidates are ranked by d(k,k+1) ascending, ties by output index. They are accepted until the duration excess E is used up.
- No synthetic frames anywhere except the b ≤ 4 bridge frames. Today 294-332 of about 720 output frames are nudge warps.

### 1e. Duration is exact without touching any seam
- total = Σ segments + Σ b − drops.
- The retime takes drops from the excess E = total − target, slowest frames first.
- The last segment's end = target − (everything before it). The last clip's tail is free because nothing follows it.
- Generation keeps the current `_covered` loop, with a margin of +0.5 s per seam so the drops do not leave the video short.
- If it is still short: report "shorter than target", as today. No 1.06 stretch.

### 1f. Render
- Keep `_grade` ramps (render.py:30-46), `_ramps` and `_start_ramp`, `detail_levels`/`adjust_detail` (per clip; they no longer affect cuts), `clean_green` and `_encoder`.
- One encode only. Today the code encodes an intermediate and then even_pace re-encodes.
- Record `frame_map[k] = (clip, src) | ('bridge', seam, t)` in the plan, so verification needs no alignment. baseline-measure found recorded seam positions off by up to 39 frames.

### 1g. Verify
- Decode the output once and compute the benchmark metrics (section 5) at the exact seam positions from the frame map. Store them per seam.
- No retry_output and no backup options.

## 2. Loop mode (default): generation is unchanged except as noted
- Keep: Omni with start = end = original, 2 outputs per generation, end drift ≤ 0.10, the AGY `review_clip` veto (veo_worker.py:489-509).
- Clip order: generation order.
- Optional (off by default, about 20 lines): exact Held-Karp ordering of ≤12 clips to minimise Σ R + 0.5·[siblings from the same generation are adjacent]. It is deterministic. The measured R spread is only 3.3-4.3, so the gain is small; the sibling term is mainly against visible repetition.
- A VETO on a seam (R ≥ 6) means that pairing is skipped (use the next clip), never forced.
- Replace `anchor_check`'s cut (veo_worker.py:489-497, LOOP_EARLIEST 7 s) with stitch's 2-D pose search. The two pick the same region; on the 5 pairs the search returned A 187-190 of 192.

## 3. Continuation (economy, Lite): simplified to the same primitive
- Every seam becomes direct, so there is one seam type:
  - Remove the restart-from-original seams. They measure 4.6-5.7 steps and caused 1 strong flag in 5.
  - After `reset_every` Lite hops, the closing clip is Omni (start = next.png, end = original), as today.
  - The **next Lite clip continues from the Omni clip's last frame**, prepared with prepare_next like any other anchor, not from the original image. Identity is still restored, because the Omni end drift is about 0.05.
- Remove `_regen_start` (Nano Banana, join 6). Regen seams had 8 strong flags in 17.
- Remove `ask_anchor` and its judge re-check (continuation.py:713-722).
- Keep `analyze()`'s candidate window and costs (continuation.py:626-659), but pick the anchor by argmin of the box-3-smoothed cost, so a 1-frame wobble does not move it. Do not reward stillness beyond what is there today; the retime compresses the slow stretch.
- **outputs=2 for Lite chain clips** (today `outputs = 1 if chain`, veo_worker.py:672). Pick B by R + 0.5·max(0, −cos(ΔA, ΔB)), with a margin of 0.2. If the margin is not met, use output 1. This is the only real "which moment" lever for a locked seam.
  - Offline evidence: 44_clip_02 and 44_clip_03 were both generated from clip_01's anchor.
  - 44_clip_02: R 2.05, diff-cos −0.04.
  - 44_clip_03: R 2.35, diff-cos −0.30, with a burst at frames +8..+16 (head speed by 4 frames: .58, .91, 1.62).

## 4. AGY: veto only
- **Keep** `review_clip` (seam_agent.py:516-578) as a clip-level filter that sets use = False.
  - Its verdict is cached in `clip.qa.review` (already stored), so `plan()` never calls AGY and re-assembly stays deterministic.
  - Cap vetoes at 2 per job, so false positives cannot burn credits.
- **Delete** `ask`, `seam_sheet`, `seam_facts`, `ask_anchor` and `anchor_sheet` (seam_agent.py:289-372, 414-488). The seam ranker picked option 1 in 100% of cases.
- Optional seam-level veto:
  - Input: one contact sheet of each rendered seam (±12 frames).
  - Question: "is there a face change, a hand morph or a product warp? yes/no + seam number".
  - Allowed effect in loop mode only: skip that clip. It is never a choice among cut options.
  - Cached by plan hash.

## 5. Files to change or delete
- **New:**
  - `veo_source/stitch.py`.
  - `scripts/veo_bench.py`: reuses `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/measure.py` metrics, minus the aligner.
  - `tests/veo_bench/manifest.json`: frozen clip lists, keeps and settings for jobs 37-45, copied from the DB.
  - `tests/veo_bench/baseline.json`.
  - `tests/test_veo_stitch.py`: fast synthetic tests for the tie-break, bins, hysteresis, that drops never hit bridge frames, that no drop makes a step > 1.2, and that duration is exact.
- **Delete:**
  - `veo_source/seams.py` (374 lines) and `tests/test_veo_seams.py`.
  - `veo_source/pool.py` (264) and `tests/test_veo_pool.py`. Pool was never used on a job; measured cross-clip jumps are 6-9x.
  - In render.py:
    - `_SeamMotion`, `tune_seams`, `_agent_views` and the SEAM_* constants (render.py:47-65, 138-327).
    - `_handoff`, `_handed` and `HANDOFF_*` (399-433).
    - `pace_map`, `flow_motion`, `stall_map`, `even_pace` and the nudge frames (591-795).
    - The 30-fps interpolation in `render` (`interpolate` is forced False anyway).
  - assemble.py ping-pong: `make_pair`, `join_pairs`, `assemble`, `pairs_needed`, `covered_seconds`, `expected_keep_seconds`. Keep `probe`, `fit_size`, `ffmpeg_bin` and `source_seconds`.
  - veo_worker:
    - `choose` and smart_seams (930-951).
    - The pool branch (952-971).
    - The tune_seams/advisor/even_pace block (1000-1044).
    - The legacy `else` (1046-1058).
    - `_agent_cuts`, `_agent_clip`, `_agent_restart`, `_cut_for_restart`, `_lite_only`, `_regen_start` and `_anchor_advisor`.
    - The 'original' mode.
  - After this, `assemble_job` is about 40 lines: build the segments, call stitch.plan, call stitch.render, then verify.
- **UI:**
  - CreateVeoTab.tsx:185-188 offers two modes: "Vòng Omni" (loop, default) and "Nối tiếp – tiết kiệm" (continuation).
  - Remove pool and the smart_seams, agent_cuts, regen_frames and lite_only toggles.
  - Rename seam_agent to "AGY kiểm lỗi clip" (veto).
  - VeoJobsTab re-assemble has no algorithm checkbox; it re-uses the stored plan with hysteresis.
  - jobs.MODES (jobs.py:19) becomes ("continuation", "loop"). Old jobs re-assemble through the same stitch path.

## 6. Measured basis for 1b and 1d (scripts in /tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/)
- `stab2.py` and `seamgrid.py`: 65 pairs (5 Omni returns → 13 clips that start from the original) × 4 perturbations (72x128 thumbnails, B blur σ0.8, A gamma 0.9, noise σ1.5). Cut displacement in frames:

| cost | mean | max | share > 2 frames | changes under hysteresis 0.25 |
|---|---|---|---|---|
| pose, raw argmin | 0.44 | 4 | 0.8% | 0% |
| pose, box3 | 0.28 | 2 | 0% | 0% |
| **pose, box5 (chosen)** | **0.11** | 3 | 0.4% | 0% |
| pose + speed + stall count (today's style) | 1.87-1.92 | 16-18 | 30-31% | 12-21% |
| pose + continuous speed/slow terms | 1.37-1.75 | 16-24 | 19-21% | 4-7% |

- `calib.py` gives the scale in natural-step units (90x160 z-luma):

| quantity | value (normal steps) |
|---|---|
| natural lag 1 | 1.0 |
| natural lag 2 | 1.84 |
| natural lag 4 | 3.21 |
| natural lag 8 | 4.92 |
| natural one-step p95 | 1.98 |
| direct chain seams | 1.9-2.53 |
| loop Omni→Omni, trivial cut | 3.32-4.12 |
| restart as stored | 4.64-5.35 |

  The grid minimum over 72×36 candidates equals the trivial loop cut (median 3.71 vs 3.7), so searching deeper gains nothing in loop mode.
- `valley.py`, speed relative to each clip's median step:
  - Omni return tails: 0.3-0.6x over the last second (8-16 slow frames).
  - Heads from the original: 0.3-0.5x for the first 4-12 frames.
- `retime.py`: drop-only retime on 10 real or constructed seams. I dropped the 45_01→45_02 row because the keep was mis-specified.
  - slow_min went from 0.30-0.58 to 0.54-0.71.
  - Frames below 0.5x went from 2-28 to 0-4.
  - It dropped 3-17 frames per seam, never added a step, and max_step was unchanged.

## expected_effect
Baseline: 14 of 25 seams in jobs 37-45 are visibly bad. The failures counted are jump 10, sharpness 10, stall 7, freeze 5 and reversal 4.

- **Flip-flop (the user's complaint).** Cut position now depends only on pose. Under realistic upstream perturbations it moves 0.11 frames on average (max 3) instead of 1.9 (max 18). With hysteresis against the stored plan, re-assembly changed the cut in 0% of perturbed cases. No algorithm switch on re-assemble, no AGY choice, and no greedy order-dependent budget. Same clips give the same plan.
- **Stall and freeze (12 flags).** These come from the seam valley: A's tail at 0.5-0.9x, B's head at 0.25-0.8x, and the ±12 stall guard that protected them.
  - Measured with the drop-only retime: slow_min 0.30-0.58 → 0.54-0.71, all above the natural p05 of 0.34. Frames below 0.5x: 2-28 → 0-4 per seam.
  - The dropped frames (3-17 per seam) also pay for the duration excess (measured spare is 64-94 frames per job), so no 1.06 stretch is needed.
  - I expect most stall and freeze flags to clear.
- **Burst-then-stall inside B.** This was mostly caused by pace_map speeding up B's head and then meeting B's own pause, plus nudge warps across the seam. Both are removed: no synthetic frames outside bridges, instead of about 40%.
- **Jump (10 flags).**
  - Regen seams (J=6, 8 strong flags in 17) and restart seams (4.6-5.7 steps) are gone as seam types.
  - Direct seams (R 1.9-2.65) get a measured 2-frame bridge, giving about 0.65-0.9 per step. This replaces a single-frame texture pop at about the natural p95 of 2.2.
  - Loop seams (R 3.3-4.3) get 4 frames, about 0.7-0.9 per step. In the simulation the max step stayed ≤ 1.97, inside the natural one-step p95 (1.98).
  - Remaining risk: a 2-frame texture cross-blend on direct seams. It is a blend between near-identical poses, which is the one case where cross-fading works.
- **Sharpness pop (10 flags).**
  - Loop mode has no mixed-model seams, and mixed seams were 4/4 flagged.
  - In continuation, the Lite→Omni-return seam keeps the pop. detail_levels stays, but cut choice cannot fix it. The design does not claim to fix it.
  - Omni's frame-0 repaint (sharp, then 20-30% softer by frame 12) is partly avoided, because j* lands at frames 1-3.
- **Reversal (4 flags).** Cut choice at assembly cannot fix these (fact 3). The only lever is the 2-output B choice in continuation; 44_02 vs 44_03 shows a real difference (diff-cos −0.04 vs −0.30). In loop mode both sides are slow, near the home pose, so reversals there are much less visible.
- **My estimate:**
  - Re-assembled continuation jobs 37-45: 14/25 bad → roughly 6-9/25. Remaining failures are sharpness on mixed seams and reversals baked into B.
  - Loop jobs: 0-1 bad seams per job.
  - Both numbers must be confirmed by the benchmark gates and a 1x eye check.

## offline_validation
**Already measured** (no credits; scripts and JSON in /tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/):
- `extract.py` (thumbnails)
- `seamgrid.py` (2-D grid and selection)
- `stab2.py` (stability table)
- `calib.py` (scales)
- `align.py` (global shift < 1 px, so the loop residual is not position)
- `valley.py` (speed profiles)
- `retime.py` (drop-only retime effect)
- `twoB.py` (two Bs from one anchor)

**Harness** `scripts/veo_bench.py`. It runs serially, each run inside `systemd-run --user --scope -p MemoryMax=6G -p MemorySwapMax=0`, CPU only, writing to the scratch or `work/bench`. It never writes into job dirs or the DB.
1. **Frozen inputs.** `tests/veo_bench/manifest.json` holds:
   - Jobs 37-45: clip files, keeps, settings, target.
   - L1: 5 loop seams (Omni returns 42_03, 43_02, 43_05, 44_04, 44_05 → 41_01, same input image).
   - L2: 60 Omni-return → Lite-from-original pairs, used for stability only.
   - C2B: 44_01 → {44_02, 44_03}.
2. **For each job:** `stitch.plan` + `stitch.render` at full resolution, then metrics at the exact frame-map seam positions. The metrics are the ones in baseline measure.py:
   - jump_whole: max step in [s−3−b, s+3+b] / median of 12 steps on each side
   - slow_min
   - freeze_n
   - face sharpness ratio
   - DIS field_cos
   - share of synthetic frames
   - duration error

   Thresholds are the natural p95/p05 from baseline summary.json: jump 2.20, slow 0.34, freeze ≤ 1, |log2 sharp| 0.29, cos −0.28. "Bad" means 2 or more flags, or one flag more than 1.5x past its limit.
3. **Gates** (any failure blocks the change):
   - G1 determinism: two runs give byte-identical plan JSON and frame_map hash.
   - G2 stability: under the 4 perturbations, plus keep_A −1 on continuation, the cut moves ≤ 2 frames on ≥ 98% of seams and b is unchanged on ≥ 95%.
   - G3 quality: bad seams on jobs 37-45 ≤ the locked baseline (14/25) and no seam's severity worse by more than 10%. Target ≤ 9/25, with 0 seams below slow_min 0.34.
   - G4: output frames == round(target·24) exactly.
   - G5: synthetic frames ≤ 2% (bridges only).
   - G6: all 5 L1 loop seams have jump ≤ 2.2 and slow_min ≥ 0.5.
   - G7: C2B picks 44_02.
4. **Baseline updates.** `--update` rewrites baseline.json only together with a generated `seams_contact.mp4` (each seam ±1 s, labelled), which a person must eye-check at 1x.

`tests/test_veo_stitch.py` runs in about 1 s on synthetic arrays and goes in the normal test suite.

**Cannot be proven offline:**
- A full loop job (all clips Omni with start = end = original). No such job exists. I only have single loop seams, because only one Omni clip starts from the original (41_01) and none both starts and ends there.
- Whether the 4-frame bridge at R ≈ 4.3 is invisible to the eye.
- How perceptible the 8 s return-to-home rhythm is.
- The real distribution of 2-output Lite B choices. One natural pair exists.
- The Omni-end→Lite continuation that replaces restarts.
- Perceptual thresholds in general. The metrics are proxies.

## credit_cost
The rebuild itself, the harness, all stability and quality gates on jobs 37-45 and the L1/L2 seam sets cost 0 credits.

Two small validation runs are needed after the offline gates pass:
1. **One 30 s loop job.** About 4 Omni clips, which is 2 generations × 2 outputs. That is 48 credits if 24 credits buys one generation with 2 outputs, as the task states. My memory notes estimated about 24 per clip (about 290 for 90 s); on that pricing it is about 96 credits.
2. **One 30 s continuation job** with outputs=2 Lite chain clips and an Omni closing clip continued from its last frame. About 4 Lite generations at the cheap Lite price, plus 1 Omni generation (24-48).

Production cost:
- Loop mode stays at its current cost.
- Continuation with outputs=2 roughly doubles the Lite spend, which is cheap, and removes the Nano Banana regen calls.

## risks
- **Loop seams need the bridge.** The residual of 3.3-4.3 steps equals about 4-5 frames of natural motion compressed into one step. Blurring does not reduce it, so it is pose or hand detail, not texture. Without the 4-frame bridge it would be a visible jump. 4.3 is near the "small residual" limit (fact 8). If eye checks show a soft morph, the fallback is b=3 plus the retime, not a longer bridge.
- **Repetition.** Loop returns to the home pose every ~8 s. That is a content risk, not a seam risk (job 13 lesson). Omni Extend is still untested.
- **The continuation floor stays.** Direct seams carry a 1.9-2.65-step re-render floor, and the Lite→Omni sharpness pop is not fixed. Continuation is labelled economy and should not get more tuning.
- **The retime can shorten a natural slow gesture near a seam.** Mitigations: ±24 window only, slowest frames only, never adjacent drops, d(k,k+2) ≤ 1.2.
- **Hysteresis needs a stored plan.** On first assembly there is none, so stability then rests on box-smoothing alone (measured 0.11-frame mean displacement).
- **Bin edges.** A seam with R near 1.6, 3.0 or 6.0 can change b by 2 frames when the clips change. The 0.3 margin on re-assembly covers repeated runs, not new clips.
- **Breaking changes.** Deleting pool, original, agent_cuts, regen and lite_only breaks re-assembly of jobs that relied on them. Old jobs must map to continuation through stitch. The DB settings keys stay but are ignored.
- **AGY false vetoes in loop mode** cost Omni credits; cap them at 2 per job.
- **The benchmark is weighted towards one input image** (jobs 41-45 share it). Add the first new real job to the manifest as soon as it exists.
- **The metrics are pixel proxies** and slightly favour blur, so G3 must be paired with the contact-video eye check.

## effort
About 3-4 working days.

New code:
- `veo_source/stitch.py`: ~350 lines.
- `scripts/veo_bench.py`: ~300 lines, adapting the existing baseline measure.py and dropping its aligner.
- `tests/test_veo_stitch.py`: ~150 lines.
- `tests/veo_bench/manifest.json` and `baseline.json`.

Edits:
- veo_worker.py: about −450 / +60 (assemble_job shrinks to ~40 lines; generation loses regen, restart, agent_cuts and outputs=1).
- continuation.py: about −120 (ask_anchor, judge recheck, smoothed anchor pick).
- seam_agent.py: about −250.
- render.py: about −650.
- assemble.py: about −150.
- CreateVeoTab.tsx and VeoJobsTab.tsx: about −80 / +10.
- jobs.py: small changes.

Deletions:
- seams.py (374 lines) and pool.py (264 lines), with their tests (~180 lines).

Net: about −2,300 lines.

Order of work:
1. Day 1: harness, then lock the baseline.
2. Day 2: stitch.py plus unit tests, then pass G1/G2/G4/G5.
3. Day 3: rewire the worker, delete the dead code, pass G3/G6/G7 on jobs 37-45 (CPU, serial, 6 GB cap).
4. Day 4: UI changes, then one paid loop job and one paid continuation job, each with a contact-video eye check.